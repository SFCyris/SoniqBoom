# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Audio streaming — serves native-browser formats directly; transcodes the rest via ffmpeg.

Also supports rendered (instruction-based) formats: SID, MIDI, and tracker modules.
These are converted to PCM/WAV on-the-fly via external CLI tools (sidplayfp,
FluidSynth, openmpt123).

On-demand ingestion: if a track_id isn't in the store but a ``path`` query
parameter is provided, the file is ingested on the fly (metadata extracted,
track upserted to store) so that playback succeeds immediately — even before
a full library scan has processed the file.
"""
from __future__ import annotations

import array
import asyncio
import contextlib
import contextvars
import functools
import heapq
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid as _uuid
import zipfile
import weakref as _weakref
from collections import OrderedDict
from pathlib import Path

from fastapi import APIRouter, Body, Cookie, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask


# ── Internal auth-bypass context ─────────────────────────────────────────────
# Set to True by ``cast_stream.cast_stream`` AFTER it has verified the
# signed token in the URL path, and by the Subsonic byte routes
# (``subsonic._stream_preauthed``) after their own auth — which spares a
# ``p=`` client a second scrypt per request.  ``stream_track`` reads this,
# skips its own _require_stream_auth and serves a still-rendering file only
# when its length is exact up front (SID, SNDH — never the web player's
# provisional or stored-length ones; another codec asked for is encoded from
# any growing render).  Critically, this CANNOT be set by any
# external request — FastAPI does NOT bind module-level ContextVars to
# query / header / body / cookie inputs, so the previous "bool kwarg"
# approach (which FastAPI happily exposed as a query parameter, opening
# a trivial anonymous-stream bypass) is replaced.
_cast_internal_bypass_ctx: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "soniqboom_cast_internal_bypass_auth", default=False,
)


# Subsonic ``estimateContentLength=true`` for a live transcode: None (the
# default) = no estimate, answer chunked; otherwise the source's length in
# seconds (0 = unknown — a rendered WAV's own header then says).  Set only by
# in-process callers (``estimated_content_length``), never from a query.
_estimate_len_ctx: "contextvars.ContextVar[float | None]" = contextvars.ContextVar(
    "soniqboom_estimate_content_length", default=None,
)


@contextlib.contextmanager
def estimated_content_length(duration_s: float | None):
    """Around an in-process ``stream_track`` call (the /rest stream route) for
    a client that sent ``estimateContentLength=true``: a live MP3 transcode is
    then answered with an estimated ``Content-Length`` (and exactly that many
    bytes) instead of chunked.  ``duration_s`` is the source's length in
    seconds (a subsong's own when known); 0/None = unknown."""
    tok = _estimate_len_ctx.set(max(0.0, float(duration_s or 0.0)))
    try:
        yield
    finally:
        _estimate_len_ctx.reset(tok)


# A share link visitor's request (api/shares.py sets it around its in-process
# call of the stream route — never from a request; the render tasks that call
# starts inherit it): the WebKit WAV layout as for the web player
# (``_webkit_pad_wanted``), renders at background priority in a pool of their
# own (``_RenderSlots.acquire``, ``_SHARE_SID_SLOTS``), and no Voices source or
# VU-meter pass (``_spawn_sid_vu`` …): a visitor never competes with the
# owner's plays for a slot or evicts the owner's mixer source.
_SHARE_PLAYER: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "soniqboom_share_player", default=False)
# ... whose player asked for the finished file (``?whole=1``: a seek, or a
# stream that broke off): never a render that is still running.
_SHARE_WHOLE: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "share_whole", default=False)
# A channel's player (core/channel_stream.py sets it, with ``_SHARE_PLAYER``,
# in its feeder's context): everything a share visitor's play is, except that
# it is live listening, already capped by ``channels.MAX_RUNNING`` /
# ``MAX_RUNNING_PER_USER`` — its renders take none of the visitors' turns
# (``_share_turn_acquire``) and wait at ``PRIO_CHANNEL``, and its progressive
# SID renders count in a pool of their own (``_SID_CHANNEL_ACTIVE``).
_CHANNEL_PLAYER: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "soniqboom_channel_player", default=False)


def _set_cast_internal_bypass(value: bool):
    """Used ONLY by in-process callers that authenticated the request
    themselves (cast_stream.py, subsonic.py) — set the bypass flag in the
    current Task's context.  Returns the token so the caller can reset it."""
    return _cast_internal_bypass_ctx.set(bool(value))


def _reset_cast_internal_bypass(token) -> None:
    try:
        _cast_internal_bypass_ctx.reset(token)
    except (LookupError, ValueError):
        pass


from soniqboom.config import settings
from soniqboom.core import forksafe
from soniqboom.core.conversion_cache import _cache_key as _ck
from soniqboom.core.silence import AudibilityMeter as _AudibilityMeter
from soniqboom.core.data import get_track
from soniqboom.core import access as _access
from soniqboom.core import remote_zip as _remote_zip
from soniqboom.core.filesource import is_remote_path

log = logging.getLogger(__name__)


# ── Playback I/O threads ────────────────────────────────────────────────────
# Every blocking file call a listener's response waits on runs on the
# playback threads (``core.playback_io``: their own pool, one turn per mount),
# never on the event loop or the loop's default executor, which also carries
# remote scans' transfers.
from soniqboom.core import playback_io as _playback_io
from soniqboom.core import procinfo as _procinfo
from soniqboom.core import render_options as _render_options
from soniqboom.core import render_tmp as _render_tmp
from soniqboom.core import unplayable as _unplayable
from soniqboom.core import oktalyzer as _oktalyzer
from soniqboom.core import dsf_render as _dsf

# Renders' and transcodes' temp files go in this server image's own temp
# folder (``core.render_tmp``): the stop removes it once its renderers are
# stopped, and a start removes those of images that are gone.
_rtmp = _render_tmp.tmp_dir


def _playback_roots() -> list:
    """The folders that tell a path's mount (``playback_io.mount_key``): the
    library's scan roots, the data, cache and temp folders — from settings
    and the store only, no filesystem call."""
    from soniqboom.config import APP_DIR
    roots = [str(settings.data_dir or APP_DIR),
             str(settings.conversion_cache_dir or (APP_DIR / "cache")),
             tempfile.gettempdir()]
    try:
        from soniqboom.core.store import get_store
        roots += [sd.get("path") or "" for sd in get_store().list_scan_dirs()]
    except Exception:                                   # noqa: BLE001 — store not up yet
        pass
    return roots


_playback_io.set_roots(_playback_roots)


def _pb_submit(fn, *args):
    """``fn(*args)`` on the playback pool, as a ``concurrent.futures.Future``
    (no mount turn: for a job that holds one already, or never touches a
    mount)."""
    return _playback_io.submit(fn, *args)


async def _pb(fn, *args):
    """Await ``fn(*args)`` on the playback pool, after a turn on the mount of
    its first argument when that is a path (``playback_io.run``)."""
    first = args[0] if args else getattr(fn, "__self__", None)
    key = _playback_io.mount_key(first) if isinstance(first, (str, os.PathLike)) else ""
    return await _playback_io.run(key, fn, *args)


async def _pb_at(path, fn, *args):
    """``_pb`` with the mount turn of ``path`` (``fn`` reads it, closure-style)."""
    return await _playback_io.run(_playback_io.mount_key(path), fn, *args)


_close_fd_quiet = _playback_io.close_quiet


def _close_fd_detached(fd: int) -> None:
    _playback_io.close_detached(fd)


def _close_if_opened(fut) -> None:
    """Done-callback of an ``os.open`` whose caller went away: close the
    descriptor it produced, if it produced one."""
    if not fut.cancelled() and fut.exception() is None:
        _close_fd_detached(fut.result())


async def _open_fd_handle(path) -> "_FdHandle":
    """A read-only ``_FdHandle`` on ``path``, opened on the playback pool.
    Cancelled while it waits for its mount's turn or while the open is
    queued, the open never runs; cancelled while it runs (or between its end
    and our resumption), the descriptor it produces is closed — an
    ``await asyncio.to_thread(os.open)`` dropped it."""
    key = _playback_io.mount_key(path)
    release = await _playback_io.turn(key)
    try:
        fut = _pb_submit(os.open, str(path), os.O_RDONLY)
    except BaseException:
        release()
        raise
    _playback_io.hold_until_done(fut, release)
    try:
        fd = await asyncio.wrap_future(fut)
    except BaseException:
        fut.add_done_callback(_close_if_opened)
        raise
    return _FdHandle(fd, mount=key)


# ── Range-aware file serving ────────────────────────────────────────────────
# Browsers rely on Range for audio seeking (audio.currentTime = X triggers a
# Range: bytes=X- request).  ``_range_file_response`` answers a single range
# itself (RFC 9110 §14: suffix ranges, 416 with ``bytes */size``, If-Range)
# and hands everything else — no Range, an ignored one, several ranges — to
# Starlette's FileResponse with the same validators.

# Per-file stat cache: a single browser audio element issues 5–20 Range
# requests per playback (preload, seek, mid-track top-up).  On a slow SMB /
# NFS data dir a stat costs ~5–30 ms under load.  A short TTL (file size only
# changes when the file is rewritten, which is exceedingly rare during the
# playback lifetime) eliminates that cost on hot paths without forcing
# operators to manually invalidate.  Bounded: expired entries are dropped
# once it holds ``_STAT_CACHE_MAX``.
_STAT_CACHE: "dict[str, tuple[os.stat_result, float]]" = {}
_STAT_CACHE_TTL = 5.0  # seconds
_STAT_CACHE_MAX = 4096


def _prune_stat_cache(now: float) -> None:
    for k in [k for k, (_st, t) in _STAT_CACHE.items() if now - t >= _STAT_CACHE_TTL]:
        _STAT_CACHE.pop(k, None)
    if len(_STAT_CACHE) >= _STAT_CACHE_MAX:          # all fresh: drop the older half
        for k in list(_STAT_CACHE)[:len(_STAT_CACHE) // 2]:
            _STAT_CACHE.pop(k, None)


async def _cached_stat_result(file_path: "Path | str") -> os.stat_result:
    """``os.stat(file_path)`` (on the playback pool) with a per-path TTL
    cache: Range requests within ``_STAT_CACHE_TTL`` reuse the result."""
    key = str(file_path)
    now = time.monotonic()
    entry = _STAT_CACHE.get(key)
    if entry is not None and (now - entry[1]) < _STAT_CACHE_TTL:
        return entry[0]
    st = await _pb(os.stat, key)
    if len(_STAT_CACHE) >= _STAT_CACHE_MAX:
        _prune_stat_cache(now)
    _STAT_CACHE[key] = (st, now)
    return st


async def _fresh_stat_result(file_path: "Path | str") -> os.stat_result:
    """``os.stat`` now (playback pool), refreshing the stat cache."""
    st = await _pb(os.stat, str(file_path))
    now = time.monotonic()
    if len(_STAT_CACHE) >= _STAT_CACHE_MAX:
        _prune_stat_cache(now)
    _STAT_CACHE[str(file_path)] = (st, now)
    return st


async def _cached_stat(file_path: Path) -> tuple[int, float]:
    """``(st_size, st_mtime)`` of ``file_path`` — ``_cached_stat_result``."""
    st = await _cached_stat_result(file_path)
    return st.st_size, st.st_mtime


def _file_validators(st: os.stat_result) -> tuple[str, str]:
    """``(ETag, Last-Modified)`` of a file — exactly the values Starlette's
    FileResponse sends for it, so a validator a client took from a 200
    matches the 206s (and ``If-Range``) for the same file."""
    import hashlib
    from email.utils import formatdate
    etag_base = str(st.st_mtime) + "-" + str(st.st_size)
    etag = f'"{hashlib.md5(etag_base.encode(), usedforsecurity=False).hexdigest()}"'
    return etag, formatdate(st.st_mtime, usegmt=True)


def _if_range_holds(request: "Request | None", etag: "str | None",
                    last_modified: "str | None") -> bool:
    """RFC 9110 §13.1.5: may a Range be honoured under the request's
    ``If-Range``?  True without one.  An entity-tag must match the current
    one strongly (a weak tag never does); a date must equal the current
    Last-Modified.  A resource without that validator never matches."""
    if request is None:
        return True
    cond = (request.headers.get("if-range") or "").strip()
    if not cond:
        return True
    if cond.startswith('"') or cond.startswith("W/"):
        return bool(etag) and not cond.startswith("W/") and cond == etag
    if not last_modified:
        return False
    if cond == last_modified:
        return True
    # The same instant in another HTTP-date form (RFC 850 / asctime).
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(cond) == parsedate_to_datetime(last_modified)
    except (TypeError, ValueError, IndexError, OverflowError):
        return False


_MAX_RANGES = 100       # more parts than this in one Range header: ignored
# A byte position with more significant digits than this is past the end of
# any representation (10**18 bytes): read as ``_RANGE_HUGE`` rather than
# converted (``int()`` refuses strings of more than 4,300 digits).
_RANGE_MAX_DIGITS = 18
_RANGE_HUGE = 10 ** _RANGE_MAX_DIGITS


def _range_pos(digits: str) -> int:
    """A Range header's decimal byte position or suffix length: exact up to
    ``_RANGE_MAX_DIGITS`` significant digits, ``_RANGE_HUGE`` beyond (leading
    zeros don't count)."""
    s = digits.lstrip("0")
    if len(s) > _RANGE_MAX_DIGITS:
        return _RANGE_HUGE
    return int(s) if s else 0


def _digits_less(a: str, b: str) -> bool:
    """``int(a) < int(b)`` for decimal strings of any length, without
    converting them."""
    a, b = a.lstrip("0"), b.lstrip("0")
    return (len(a), a) < (len(b), b)


def _byte_range_set(range_header: "str | None", total: int):
    """Every range of a ``Range`` header against ``total`` bytes (RFC 9110
    §14.1.1–14.2): None when the header is to be ignored (another unit, any
    invalid range-spec, more than ``_MAX_RANGES`` parts), ``"unsatisfiable"``
    when no range overlaps the representation, else the satisfiable ranges
    as ``[(start, end_exclusive), …]`` — sorted, overlapping or adjacent
    ones coalesced (§14.2 allows it), unsatisfiable ones left out."""
    rh = (range_header or "").strip()
    unit, sep, spec = rh.partition("=")
    if not sep or unit.strip().lower() != "bytes":
        return None
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    if not parts or len(parts) > _MAX_RANGES:
        return None
    out = []
    for part in parts:
        m = re.fullmatch(r"(\d*)\s*-\s*(\d*)", part)
        if m is None or (not m.group(1) and not m.group(2)):
            return None
        if not m.group(1):                                # suffix: bytes=-N
            n = _range_pos(m.group(2))
            if n > 0 and total > 0:
                out.append((max(0, total - n), total))
            continue
        start = _range_pos(m.group(1))
        last = _range_pos(m.group(2)) if m.group(2) else None
        if last is not None and _digits_less(m.group(2), m.group(1)):
            return None                                   # invalid → ignored
        end_excl = min(last + 1, total) if last is not None else total
        if start < total:
            out.append((start, end_excl))
    if not out:
        return "unsatisfiable"
    out.sort()
    merged = [out[0]]
    for a, b in out[1:]:
        if a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


class _RangeSetFileResponse(FileResponse):
    """Starlette's multipart/byteranges answer for ``ranges`` (all
    satisfiable, from ``_byte_range_set``), whatever the request's own Range
    header said (its If-Range was checked already)."""

    def __init__(self, *a, ranges, **kw) -> None:
        super().__init__(*a, **kw)
        self._range_value = ("bytes=" + ",".join(f"{s}-{e - 1}" for s, e in ranges)).encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            scope = dict(scope)
            scope["headers"] = [(k, v) for k, v in scope.get("headers", [])
                                if k.lower() not in (b"range", b"if-range")]
            scope["headers"].append((b"range", self._range_value))
        await super().__call__(scope, receive, send)


# Range slices larger than this stream chunked via ``os.pread`` rather than
# materialising the whole slice in RAM.  Below the threshold the simpler
# single-read path stays — small slices (browser HEAD probes, the initial
# 256 KB preflight) finish faster as a single bytes object than as a
# StreamingResponse.
_RANGE_STREAMING_THRESHOLD = 256 * 1024
# 1 MB chunks: a 30 MB range is 30 os.pread hops through the playback pool
# instead of 482 at 64 KB (16x fewer), and OS readahead makes the larger
# reads near-free.  Working set stays a few MB — trivial next to the track.
_RANGE_STREAMING_CHUNK = 1024 * 1024


def _read_file_slice(path: str, start: int, length: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(start)
        return f.read(length)


def _whole_file_response(request, file_path: Path, media_type: str, headers: dict,
                         background, size: int) -> Response:
    """The whole file (200) — ``size`` bytes, read on the playback pool in
    ``_RANGE_STREAMING_CHUNK`` reads (a HEAD: the headers only)."""
    headers = dict(headers)
    headers["Content-Length"] = str(size)
    if request is not None and getattr(request, "method", "GET") == "HEAD":
        return Response(status_code=200, media_type=media_type, headers=headers,
                        background=background)

    async def _body():
        handle = await _open_fd_handle(file_path)
        try:
            pos = 0
            while pos < size:
                chunk = await handle.pread(min(_RANGE_STREAMING_CHUNK, size - pos), pos)
                if not chunk:
                    break
                yield chunk
                pos += len(chunk)
        finally:
            handle.close()
    return _CleanupStreamingResponse(_body(), status_code=200, media_type=media_type,
                                     headers=headers, background=background)


async def _range_file_response(
    request: Request,
    file_path: Path | str,
    media_type: str,
    headers: dict[str, str] | None = None,
    background: BackgroundTask | None = None,
) -> Response:
    """Serve a file with HTTP Range support.

    One range is answered here (206 with ``Content-Range``; a suffix
    ``bytes=-N`` is the last N bytes; a start at or past the end is a 416
    with ``Content-Range: bytes */size``), its body read on the playback
    pool.  Every answer carries the file's ``ETag`` / ``Last-Modified``
    (FileResponse's values), and a Range under an ``If-Range`` that no
    longer matches is ignored.  No Range, an ignored one (invalid, another
    unit) — the whole file (also read on the playback pool); several ranges
    — the satisfiable ones, coalesced (one left: a plain 206; more:
    Starlette's multipart/byteranges, read on its own threads).

    The size comes from a short-lived stat cache (``_STAT_CACHE_TTL``), except
    where a stale one could answer wrongly: a request with ``If-Range`` and
    every whole-file answer use a fresh stat."""
    file_path = Path(file_path)
    range_hdr = request.headers.get("range") if request is not None else None
    if_range = bool(range_hdr and request is not None
                    and (request.headers.get("if-range") or "").strip())
    if if_range or not range_hdr:
        st = await _fresh_stat_result(file_path)
    else:
        st = await _cached_stat_result(file_path)
    total = st.st_size
    etag, last_modified = _file_validators(st)
    rng = _byte_range_set(range_hdr, total)
    if rng is not None and not _if_range_holds(request, etag, last_modified):
        rng = None
    if (rng is None or (isinstance(rng, list) and len(rng) > 1)) and not (if_range or not range_hdr):
        # FileResponse reads the file to the length stated up front: from a
        # fresh stat, not the TTL cache.
        st = await _fresh_stat_result(file_path)
        etag, last_modified = _file_validators(st)
        total = st.st_size
        if rng is not None:
            rng = _byte_range_set(range_hdr, total)
    extra = dict(headers or {})
    extra["Accept-Ranges"] = "bytes"
    extra.setdefault("ETag", etag)
    extra.setdefault("Last-Modified", last_modified)
    if rng is None:
        return _whole_file_response(request, file_path, media_type, extra, background,
                                    st.st_size)
    if rng == "unsatisfiable":
        extra["Content-Range"] = f"bytes */{total}"
        return Response(status_code=416, headers=extra, background=background)
    if len(rng) > 1:
        return _RangeSetFileResponse(file_path, media_type=media_type, headers=extra,
                                     background=background, stat_result=st, ranges=rng)
    start, end_excl = rng[0]
    length = end_excl - start
    extra["Content-Range"] = f"bytes {start}-{end_excl - 1}/{total}"
    extra["Content-Length"] = str(length)

    # Large slice → stream in ``_RANGE_STREAMING_CHUNK`` (1 MB) reads so we
    # never hold the whole slice in RAM.  Five concurrent users seeking
    # around in 30 MB FLACs used to peak the worker at 150 MB of transient
    # buffers; chunked pread keeps the working set to a few MB.
    if length >= _RANGE_STREAMING_THRESHOLD:
        async def _stream_range():
            # The descriptor is closed exactly once whichever way the body
            # ends — also when the client goes away mid-read (the close then
            # waits for that read; see ``_FdHandle``).
            handle = await _open_fd_handle(file_path)
            try:
                pos = start
                remaining = length
                while remaining > 0:
                    chunk = await handle.pread(min(_RANGE_STREAMING_CHUNK, remaining), pos)
                    if not chunk:
                        break
                    yield chunk
                    pos += len(chunk)
                    remaining -= len(chunk)
            finally:
                handle.close()

        return _CleanupStreamingResponse(
            _stream_range(),
            status_code=206,
            media_type=media_type,
            headers=extra,
            background=background,
        )

    # Small slice: single read stays simpler and avoids the per-chunk
    # thread-hop overhead that dominates at small sizes.  (The file object
    # is opened and closed inside the job: nothing to leak on a cancel.)
    data = await _pb(_read_file_slice, str(file_path), start, length)

    return Response(
        content=data,
        status_code=206,
        media_type=media_type,
        headers=extra,
        background=background,
    )

router = APIRouter(prefix="/stream", tags=["stream"])

# Formats ALL major browsers can decode natively (Chrome, Firefox, Safari) by
# extension alone.  ``.m4a``/``.aac`` are NOT here because the extension can't
# tell AAC (universal) from ALAC (Safari-only) — the stream handler probes the
# real codec (``_probe_codec``) and then direct-serves AAC to everyone and ALAC
# to Safari, transcoding only ALAC-on-non-Safari (see the "probe codec first"
# branch in ``stream_track``).  Ogg is native here but gated away from Safari
# < 18.4 at serve time (``_safari_lacks_ogg``), which can't decode Opus/Vorbis.
NATIVE: dict[str, str] = {
    ".mp3":  "audio/mpeg",
    ".flac": "audio/flac",
    ".wav":  "audio/wav",
    ".ogg":  "audio/ogg",
    ".opus": "audio/ogg; codecs=opus",
}

TRANSCODE_MIME = {
    "flac": "audio/flac",
    "mp3":  "audio/mpeg",
    "ogg":  "audio/ogg",
}

# Formats that need transcoding (ALAC, AIFF, WavPack, Musepack, M4A/AAC, …)
# Anything not in NATIVE ends up here automatically.

# MPEG audio under the Amiga ``.mpg`` name (Aminet's music uploads — the only
# way a ``.mpg`` track exists: a local ``.mpg`` is video, never scanned).
_MPEG_AUDIO_EXTS = frozenset({".mpg"})

# ── Rendered format extension sets ────────────────────────────────────────────
from soniqboom.core.metadata import SID_EXTS as _SID_EXTS   # .sid / .psid / .rsid
from soniqboom.core import metadata as _md_exts              # (the scan's suffix tables)
# The MIDI family: Standard MIDI files (also ``.kar`` / RIFF ``.rmi``) and the
# game formats midirender plays (XMI, HMI / HMP, GMF, KLM; a DMX MUS — its
# ``.mus`` is uade's and the C64 Sidplayer's too — by the record's format, as
# ``_DMXMUS_ROUTE``).  The synth each plays on: ``midi_synth_for``.
_DMXMUS_ROUTE = ".dmxmus"
_MIDI_EXTS = {*_md_exts._MIDI_EXTS, *_md_exts.GAME_MIDI_EXTS, _DMXMUS_ROUTE}
# Tracker formats decoded by openmpt123.  AHX (.ahx) and Hively (.hvl)
# used to live here but openmpt123 doesn't decode them — they now route
# through uade123 via the _UADE_EXTS set + _render_uade (see below).
_TRACKER_EXTS = {
    ".mod", ".s3m", ".xm", ".it", ".mtm", ".med", ".oct",
    ".669", ".dbm", ".ult", ".stm", ".far",
    ".amf", ".gdm", ".imf", ".okt", ".sfx", ".wow", ".dsm",
}
# (and the ones the installed libopenmpt reads — ``metadata._OPENMPT_OPTIONAL``
# — and the other names it reads: .ptm, OctaMED's / ChipTracker's)
from soniqboom.core.metadata import (OPENMPT_EXTRA_EXTS as _OPENMPT_EXTRA_EXTS,  # noqa: E402
                                     _TRACKER_ALT_EXTS)
_TRACKER_EXTS |= _OPENMPT_EXTRA_EXTS | set(_TRACKER_ALT_EXTS)
# DSD containers — transcoded to PCM via ffmpeg, downsampled so the FLAC
# stream is reasonable for browser playback.  176.4 kHz output would be
# audiophile-pure but ~30 MB/min; 96 kHz is the practical sweet spot
# (already above CD, preserves all audible content).
_DSD_EXTS = {".dsf", ".dff", ".wsd"}
_DSD_OUTPUT_RATE = 96000


def _find_renderer(configured_path: str, binary_name: str) -> str | None:
    """Find a renderer binary: config path -> PATH lookup -> None."""
    if configured_path:
        p = Path(configured_path)
        if p.is_file():
            return str(p)
    return shutil.which(binary_name)


def _gme_variant(ext: str) -> "str | None":
    """The cache variant of a ``gme`` render of a file with suffix ``ext``: a
    KSS file kssrender plays (``_render_kss`` — with the MSX FM chips libgme
    lacks) is another render than libgme's, so a libgme render cached before
    is not reused.  A VGM / VGZ (one without a loop ends where its data ends,
    no fade over silence after it) and an NSFe (the fade its ``fade`` chunk
    states — ``gme_render.tune_fade``) render otherwise since 2.3.0: "e1";
    a VGM / VGZ since 2.5.1, when one ZXTune plays is no longer cut at the
    chiptune default length: "e2"."""
    if ext == ".kss" and _find_renderer(settings.kssrender_path, "kssrender"):
        return "kss1"
    if ext in (".vgm", ".vgz"):
        return "e2"
    if ext == ".nsfe":
        return "e1"
    return None


def _gme_renderer_name(ext: str) -> str:
    """``X-Rendered`` / the renderer key of a ``gme``-family play."""
    return "kssrender" if _gme_variant(ext) == "kss1" else "gme"


async def _gme_rendered_by(track_id: str, path, ext: str) -> str:
    """``_gme_renderer_name`` of a play or prewarm of ``path`` — zxtune123
    for a VGM using a chip libgme lacks (``_render_gme`` hands it on),
    remembered then for ``renderer_key_for`` (an export's About names it).
    Reads the file's header."""
    who = _gme_renderer_name(ext)
    if ext in (".vgm", ".vgz"):
        from soniqboom.core import gme_render
        if await _pb(gme_render.vgm_needs_other_engine, path):
            who = "zxtune123"
            _note_rendered_by(track_id, who)
    return who


def _cleanup_paths(*paths: Path | None):
    """Remove temp files after response is sent."""
    for p in paths:
        if p is not None:
            Path(p).unlink(missing_ok=True)


def _is_file_not_found(exc: BaseException) -> bool:
    """Detect "file is missing on the source" across backends.

    The remote-fetch path raises a grab-bag of exception types depending
    on the protocol:

    * FTP ``ftplib.error_perm`` with a "550 ... No such file or directory"
      reply (the most common case — peer is alive but the path is gone)
    * Generic :class:`FileNotFoundError` for local-FS sources after a
      mid-playback ``rm``
    * SMB ``smbprotocol.exceptions.SMBOSError`` (often surfaced as the
      builtin ``FileNotFoundError`` subclass on macOS) or messages
      containing ``STATUS_OBJECT_NAME_NOT_FOUND``

    Returns True if the exception is best mapped to HTTP 404 rather than
    502 — i.e. the caller should rescan, not retry.
    """
    if isinstance(exc, FileNotFoundError):
        return True
    # ftplib subclasses Exception; ``error_perm`` (550 ...) carries the
    # numeric reply at the start of str(exc).  We avoid importing ftplib
    # here so this module stays import-light on platforms without it.
    msg = str(exc)
    if "550 " in msg or msg.startswith("550 "):
        # 550 = "Requested action not taken: File unavailable"
        # The most common cause is genuine file-not-found, but it can
        # also mean permission denied.  Either way the right user
        # action is "rescan and retry", not "we'll auto-retry".
        if "no such file" in msg.lower() or "not found" in msg.lower():
            return True
    if "STATUS_OBJECT_NAME_NOT_FOUND" in msg:
        return True
    return False


def _cache_key_for(
    format_type: str, track_id: str,
    codec: str | None = None, target_rate: int | None = None,
    subsong: int = 0, duration: int | None = None,
) -> str:
    """Thin wrapper around ``conversion_cache._cache_key`` for callers in
    this module that need the same key the cache will use internally — e.g.
    pinning the currently-playing entry, or building a stable identifier
    for the prewarm queue."""
    return _ck(track_id, format_type, subsong=subsong,
               duration=duration, codec=codec, target_rate=target_rate)


# Global cap on concurrent renderer subprocesses so a render-status poll
# storm + several user-driven plays can't stack ffmpeg/sidplayfp/fluidsynth/
# openmpt123 to CPU saturation on a 4-core box.  Sized at half the CPU
# count, min 2 — Perf #1 flagged the stacking risk under the 5-user load.
# The usable CPUs (a container's limit, GitHub #21); SONIQBOOM_RENDER_SLOTS sets
# the count outright (min 2: background renders are capped one below it).
from soniqboom.core import procinfo as _procinfo


def _default_render_slots() -> int:
    return _procinfo.env_count("SONIQBOOM_RENDER_SLOTS", max(2, _procinfo.usable_cpus() // 2),
                               minimum=2, maximum=64)


_RENDER_SLOTS = _default_render_slots()


# ── Renders nobody wants any more give their slot up ───────────────────────
# A live render (``_LiveWav``: Amiga, PSF, MIDI, AdLib, SNDH, libgme …) or an
# in-flight transcode pump (DSD, ALAC, …) goes on after its listener leaves —
# a skip, a seek elsewhere, a closed tab — to fill the cache.  It kept its
# render slot meanwhile, so two skips on a 2-slot host left the next play
# waiting for a whole render (8 s for a Dreamcast PSF).
#
# Such a render registers here (``_register_preemptible``).  It is ABANDONED —
# stoppable — when nobody wants it: no request or prewarm waits for it
# (``conversion_cache.wanted``), no listener has a body of it open
# (``listening``), and its last listener stopped reading either more than
# ``_ABANDON_GRACE_S`` ago or has since started playing another track on the
# same device (``_CLIENT_PLAYS``, tagged per session/user + address + player;
# a play start is a GET with no Range or ``bytes=0-``, and it counts only when
# it came about when the old body closed — ``_MOVED_ON_SLACK_S`` — not a
# prefetch made while the old track was still being read).  So a skip frees
# the slot at once and a player between two Range requests of the same track
# keeps it.  A render nobody ever read (a retired prewarm, bookkeeping) is
# abandoned as soon as nobody wants it.
#
# A play that has to wait for a slot (``_RenderSlots.acquire``) stops
# abandoned renders: every one still queued for a slot, and, of those holding
# one, the one started last (the least work lost), whose slot is handed to
# that play when it frees.  A next-track prewarm stops only renders no
# listener ever read — never one a listener is part-way through.  A waiting play
# looks again whenever a listener leaves, a client starts another track or a
# grace period runs out (``_poke_slot_waiters``), not only when it starts
# waiting.  Stopping cancels the render's task: its renderer is killed, its
# temp file deleted, nothing reaches the cache; its entry is marked
# ``stopped`` at once, so a request arriving meanwhile starts a fresh render
# instead of attaching to the dying one.  With a slot free, an abandoned
# render still finishes into the cache — unless it is still running
# ``_IDLE_STOP_GRACE_S`` after its last listener left (``_reap_idle_renders``,
# below).  (Progressive SID has its own pool and eviction:
# ``_evict_oldest_detached``.)
_ABANDON_GRACE_S = 12.0
_PREEMPTIBLE: "dict[asyncio.Task, dict]" = {}
# The background priority of the work in this context (``_PriorityGate``
# sets it); None = a listener's request.
# A prewarm a WebKit page asked for (its task inherits it): the play it prepares
# needs the render's length known (``_sidplayer_measure``).
_WEBKIT_PREWARM: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "sb_webkit_prewarm", default=False)
_BG_PRIO: "contextvars.ContextVar[int | None]" = contextvars.ContextVar(
    "soniqboom_bg_render_priority", default=None)
# The listener a request plays for (``stream_track``: an opaque tag of its
# session / user / address) — a render records the listeners that read it.
_CLIENT_TAG: "contextvars.ContextVar[str | None]" = contextvars.ContextVar(
    "soniqboom_stream_client", default=None)
# Listener tag → (the track it started playing last, when) (bounded).
_CLIENT_PLAYS: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
# A play of another track counts as "moved on" from a render whose last
# reader left at most this long after the play began (a skip: the old body
# closes about when the new request arrives); a prefetch made earlier, while
# the old track was still being read, does not.
_MOVED_ON_SLACK_S = 2.0
_CLIENT_PLAYS_MAX = 4096
# Listener tags of web player pages (a ``pg`` on their requests — the main
# page, the phone page, multi-room members: player.js), bounded like
# ``_CLIENT_PLAYS``.  Such a page says when it plays another track (its next
# play start) and when it goes away (``page_gone``); while it does neither, a
# render it left is its paused track (``_idle_left``).
_PAGED_TAGS: "OrderedDict[str, None]" = OrderedDict()


def _current_task_or_none():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


# The web player's per-page-load id (``pg=`` on its stream URLs, player.js
# ``PREWARM_PAGE_ID``): what it may look like.
_PAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _client_tag(request, sb_session: "str | None", u: "str | None") -> str:
    """An opaque tag of the listening device behind a request (never the raw
    session token)."""
    import hashlib
    client = getattr(request, "client", None)
    hdrs = getattr(request, "headers", None) or {}
    # One device of one listener: the session / user, its address and its
    # player (two devices of one user are two listeners) — and, for the web
    # player, its page (``pg``): two tabs of one browser share all the rest,
    # and a play in one must not count as the other moving on (its paused
    # render keeps its slot for ``_ABANDON_GRACE_S``, like another device's).
    # A page going away says so (``page_gone``).  Clients without ``pg``
    # (Subsonic apps, DLNA, cast devices) keep the device tag.
    try:
        page = request.query_params.get("pg") or ""
    except Exception:                                   # noqa: BLE001
        page = ""
    if page and not _PAGE_ID_RE.fullmatch(page):
        page = ""
    raw = "|".join((f"s:{sb_session}" if sb_session else f"u:{u}" if u else "",
                    getattr(client, "host", "") or "", hdrs.get("user-agent", "") or "")
                   + ((f"pg:{page}",) if page else ()))
    tag = hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    if page:
        _PAGED_TAGS[tag] = None
        _PAGED_TAGS.move_to_end(tag)
        while len(_PAGED_TAGS) > _CLIENT_PLAYS_MAX:
            _PAGED_TAGS.popitem(last=False)
    return tag


_FIRST_RANGE_RE = re.compile(r"bytes=0-(\d*)")


def _is_play_start(request) -> bool:
    """Does this GET start playing its track?  No Range, or a single range
    from byte 0: ``bytes=0-`` (Chromium, Firefox), the ``bytes=0-1`` /
    ``bytes=0-0`` probe a player sends first (WebKit / AVFoundation, the
    web player's own error probe) — and, from the web player's media
    element (``pg``), any ``bytes=0-N`` (WebKit reads the file as closed
    ranges).  A closed range from 0 without ``pg`` (the web player's
    256 KB warmup of the NEXT track, a client's own prefetch) is not."""
    if getattr(request, "method", "GET") != "GET":
        return False
    rh = (request.headers.get("range") or "").replace(" ", "").lower()
    if not rh:
        return True
    m = _FIRST_RANGE_RE.fullmatch(rh)
    if m is None:
        return False
    last = m.group(1)
    if not last or last.lstrip("0") in ("", "1"):
        return True
    try:
        page = request.query_params.get("pg") or ""
    except Exception:                                   # noqa: BLE001
        page = ""
    return bool(page) and _PAGE_ID_RE.fullmatch(page) is not None


def _note_client_play(tag: "str | None", track_id: str) -> bool:
    """``tag`` now plays ``track_id`` (a GET of its stream).  True when that
    is another track than the one it played before (a new play)."""
    if not tag:
        return False
    prev = _CLIENT_PLAYS.get(tag)
    _CLIENT_PLAYS[tag] = (track_id, time.monotonic())
    _CLIENT_PLAYS.move_to_end(tag)
    while len(_CLIENT_PLAYS) > _CLIENT_PLAYS_MAX:
        _CLIENT_PLAYS.popitem(last=False)
    if prev is not None and prev[0] != track_id:
        _poke_slot_waiters()
    return prev is None or prev[0] != track_id


def _moved_on(tag: str, track_id: str, last_read: float) -> bool:
    """Has listener ``tag`` started playing another track than ``track_id``
    since it stopped reading it (``_MOVED_ON_SLACK_S``)?"""
    rec = _CLIENT_PLAYS.get(tag)
    return (rec is not None and rec[0] != track_id
            and rec[1] >= last_read - _MOVED_ON_SLACK_S)


def _listen_state() -> dict:
    """The listener bookkeeping a render keeps (``owners``: tags of the
    listeners that read it; ``last_read``: when the last one stopped)."""
    return {"owners": set(), "last_read": None}


def _note_listener(state: dict) -> None:
    tag = _CLIENT_TAG.get()
    if tag:
        state["owners"].add(tag)


def _note_listener_gone(state: dict) -> None:
    state["last_read"] = time.monotonic()
    _poke_slot_waiters()


def _register_preemptible(task, *, key: str, track_id: str, kind: str, wanted,
                          listening, state: dict, on_stop=None,
                          want_key: "str | None" = None) -> "dict | None":
    """Make ``task`` (running a render that holds or will take a render
    slot) stoppable once abandoned (see above).  ``wanted(by_play=False)``:
    a request or prewarm waits for it (``by_play``: a request — prewarms
    don't count); ``listening()``: a listener's body is open; ``state``:
    ``_listen_state``; ``on_stop()``: marks its live entry stopped (runs
    before the cancel); ``want_key``: the interest key its waiters register
    on, when not ``key``."""
    if task is None or task.done():
        return None
    entry = {"key": key, "track_id": track_id, "kind": kind, "wanted": wanted,
             "listening": listening, "state": state, "on_stop": on_stop,
             "t": time.monotonic(), "stopped": False, "want_key": want_key}
    _PREEMPTIBLE[task] = entry

    def _gone(t, e=entry) -> None:
        if _PREEMPTIBLE.get(t) is e:
            _PREEMPTIBLE.pop(t, None)
    task.add_done_callback(_gone)
    return entry


def _unregister_preemptible(task, entry) -> None:
    if task is not None and entry is not None and _PREEMPTIBLE.get(task) is entry:
        _PREEMPTIBLE.pop(task, None)


def _may_preempt() -> bool:
    """A listener's request, or the next-track / lookahead prewarm — not a
    duration probe or a VU pass — may stop an abandoned render."""
    prio = _BG_PRIO.get()
    return prio is None or prio <= PRIO_AHEAD


def _entry_wanted(entry: dict, by_play: bool) -> bool:
    """``entry["wanted"]`` — as a play waiting for a slot sees it when
    ``by_play`` (prewarms don't count: ``conversion_cache.wanted``)."""
    fn = entry["wanted"]
    if by_play:
        try:
            return bool(fn(by_play=True))
        except TypeError:                               # a ``wanted()`` without it
            pass
    return bool(fn())


def _abandon_state(entry: dict, now: float, *, by_play: bool = False) -> "tuple[bool, float | None]":
    """``(abandoned, seconds until it may become so)`` — the second is None
    when nothing but a listener leaving or a request ending can change it.
    ``by_play``: as a listener's play waiting for a slot sees it — a render
    only prewarms want (none reads it, no request waits for it) counts as
    abandoned then."""
    try:
        if _entry_wanted(entry, by_play) or entry["listening"]():
            return False, None
    except Exception:                                   # noqa: BLE001
        return False, None                              # can't tell: keep it
    st = entry["state"]
    last = st.get("last_read")
    if last is None:
        return True, None                               # never read by anyone
    left = _ABANDON_GRACE_S - (now - last)
    if left <= 0:
        return True, None
    owners = st.get("owners") or ()
    if owners and all(_moved_on(o, entry["track_id"], last) for o in owners):
        return True, None                               # every listener moved on
    return False, left


def _stop_render(task, entry: dict, why: str, *, for_play: bool = False,
                 tag: str = "render slot") -> None:
    """Stop the render ``task`` runs (``entry``).  ``for_play``: a play
    needed its slot — the prewarms that wanted it are retired, so none
    renders it again behind that play (``conversion_cache.retire_prewarm_wants``).
    ``tag``: what the log line says stopped it."""
    entry["stopped"] = True
    if for_play:
        try:
            from soniqboom.core.conversion_cache import retire_prewarm_wants
            retire_prewarm_wants(entry.get("want_key") or entry["key"])
        except Exception:                               # noqa: BLE001
            pass
    if entry.get("on_stop") is not None:
        try:
            entry["on_stop"]()
        except Exception:                               # noqa: BLE001
            pass
    log.info("%s: stopping the %s render of %s — %s",
             tag, entry["kind"], entry["key"], why)
    task.cancel()


def _preempt_abandoned_render(slots: "_RenderSlots", waiter: "dict | None" = None) -> "float | None":
    """Stop the abandoned renders that stand between ``waiter`` (a play
    waiting for a slot) and a slot.  Synchronous: the checks and the cancels
    happen in one step of the loop, so no listener attaches in between.
    Returns the seconds until another render may become abandoned (when to
    look again), or None."""
    now = time.monotonic()
    queued, holding, soonest = [], [], None
    # A prewarm (background work) stops only renders no listener ever read —
    # retired prewarms, bookkeeping — never one a listener is part-way
    # through (paused, between two requests); a listener's play may.
    # A listener's play also stops, of the renders HOLDING a slot, one that
    # only prewarms want (speculative work never keeps a slot from a play) —
    # when no render is abandoned outright.
    by_prewarm = waiter is not None and waiter.get("bg")
    by_play = waiter is not None and not by_prewarm
    speculative = []
    for task, entry in list(_PREEMPTIBLE.items()):
        if task.done() or entry["stopped"]:
            continue
        if by_prewarm and (entry["state"].get("last_read") is not None
                           or entry["state"].get("owners")):
            continue
        ab, left = _abandon_state(entry, now)
        if ab:
            (holding if slots.held_by(task) else queued).append((task, entry))
        else:
            if left is not None:
                soonest = left if soonest is None else min(soonest, left)
            if by_play and slots.held_by(task) and _abandon_state(entry, now, by_play=True)[0]:
                speculative.append((task, entry))
    for task, entry in queued:
        _stop_render(task, entry, "nobody is listening to it and it hadn't started yet")
    already = waiter is not None and any(w is waiter for w in slots._reserved.values())
    if (holding or speculative) and slots.free() == 0 and not already:
        pool, why = ((holding, "nobody is listening to it and a new render needs the slot")
                     if holding else
                     (speculative, "only a prewarm wants it and a play needs the slot"))
        task, entry = max(pool, key=lambda te: te[1]["t"])
        if waiter is not None:
            slots._reserved[task] = waiter          # its slot goes to this play
        _stop_render(task, entry, why, for_play=by_play)
    return soonest


def _poke_slot_waiters() -> None:
    """A listener left, a client moved on, a waiter or prewarm stopped
    wanting a render: plays waiting for a slot look again, and so does the
    idle stop (``_reap_idle_renders``)."""
    sem = globals().get("_render_sem")
    poke = getattr(sem, "poke", None)
    if poke is not None:
        poke()
    _schedule_idle_reap(0.0)


# ── Renders nobody listens to any more stop (GitHub #52) ───────────────────
# Above, an abandoned render is stopped only when a play needs its slot; with
# a slot free it went on to its end — for a tune that never ends (or one
# capped at 10 minutes) a renderer busy on a core, and its temp WAV growing,
# long after the listener left.  So a render a LISTENER read (``last_read``
# set: a stream body was open on it) and that, for ``_IDLE_STOP_GRACE_S``
# since its last listener left, nobody reads (``listening``) and nobody waits
# for (``conversion_cache.wanted`` — a prewarm, a blocking client, Track
# Info, an export … all count) is stopped the same way (``_stop_render``:
# its process group killed, temp file deleted, nothing cached).  A listener
# coming back within the grace — a seek, a Range re-request, a reconnect, a
# quick re-select of the track — attaches to it and keeps it.  A client that
# moved on to another track does not shorten the grace (it may come straight
# back): it counts from the later of the last read and the move.  A render
# nobody ever read (a prewarm, a blocking client's) is never stopped here.
#
# A PAUSED web player holds no connection: Chromium closes a paused
# ``<audio>``'s request ~15 s into the pause and resumes with
# ``Range: bytes=N-``; WebKit reads in separate ranges with gaps of 10 s and
# more even while playing.  So while a web player page that read the render
# (``_PAGED_TAGS``) still has it as its latest play (``_CLIENT_PLAYS``) — it
# hasn't started another track or gone away (``page_gone``) — the render is
# kept up to ``_IDLE_PAUSED_BACKSTOP_S`` after the last read (a pause, or a
# page that died without a word); the 20 s grace applies once every such page
# has moved on.  Other clients (Subsonic, DLNA, cast, a bare GET) say neither:
# for them the 20 s grace is all.
_IDLE_STOP_GRACE_S = 20.0
_IDLE_PAUSED_BACKSTOP_S = 600.0
# The pending reap: ``(loop, TimerHandle, when on the loop's clock)``.
_IDLE_REAP: "list" = [None, None, 0.0]


def _idle_left(entry: dict, now: float) -> "float | None":
    """Seconds until ``entry``'s render may be stopped as idle (<= 0: now);
    None when it isn't a candidate: no listener ever read it, or someone
    reads it or waits for it now."""
    last = entry["state"].get("last_read")
    if last is None:
        return None
    try:
        if entry["listening"]() or _entry_wanted(entry, False):
            return None
    except Exception:                                   # noqa: BLE001
        return None                                     # can't tell: keep it
    since = last
    for tag in list(entry["state"].get("owners") or ()):
        rec = _CLIENT_PLAYS.get(tag)
        if rec is None:
            continue
        if rec[0] == entry["track_id"]:
            if tag in _PAGED_TAGS:                      # a page still on this track: paused
                return _IDLE_PAUSED_BACKSTOP_S - (now - last)
        else:
            since = max(since, rec[1])                  # moved on then
    return _IDLE_STOP_GRACE_S - (now - since)


def _reap_idle_renders() -> None:
    """Stop every render past its idle grace (see above); look again when
    the next one may be — or, while a render a listener read is still read
    or wanted by a waiter or prewarm, once a grace from now (a want may
    lapse, a body may go, without a word).  Synchronous: checks and cancels
    in one loop step."""
    _IDLE_REAP[0] = _IDLE_REAP[1] = None
    now = time.monotonic()
    soonest = None
    loop = asyncio.get_running_loop()
    for task, entry in list(_PREEMPTIBLE.items()):
        if task.done() or entry["stopped"] or task.get_loop() is not loop:
            continue
        left = _idle_left(entry, now)
        if left is None:
            if entry["state"].get("last_read") is None:
                continue                           # no listener has left it yet
            left = _IDLE_STOP_GRACE_S              # read or wanted: look again later
        elif left <= 0:
            try:
                _stop_render(task, entry, f"no listener for {_IDLE_STOP_GRACE_S:g}s "
                                          "and nobody waits for it", tag="idle render")
            except Exception:                           # noqa: BLE001
                log.warning("idle render: stopping %s failed", entry.get("key"),
                            exc_info=True)
            continue
        soonest = left if soonest is None else min(soonest, left)
    if soonest is not None:
        _schedule_idle_reap(soonest)


def _schedule_idle_reap(delay: float) -> None:
    """Run ``_reap_idle_renders`` in ``delay`` s (or sooner, if one is due
    sooner already).  On the running loop only (a no-op elsewhere)."""
    if not _PREEMPTIBLE:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    when = loop.time() + max(0.0, delay) + 0.05
    old_loop, handle, at = _IDLE_REAP
    if handle is not None and old_loop is loop and not handle.cancelled() and at <= when:
        return
    if handle is not None:
        handle.cancel()
    _IDLE_REAP[:] = [loop, loop.call_at(when, _reap_idle_renders), when]


class _RenderSlots:
    """``_render_sem``: the render slots (an asyncio semaphore that knows the
    task holding each slot).  A play that has to wait stops abandoned renders
    (``_preempt_abandoned_render``) and takes the slot a stopped one frees;
    it looks again on ``poke`` and when a grace period runs out.  A slot is
    held by the task that acquired it (``async with``, or
    ``acquire(timeout=)`` — never ``wait_for(acquire())``, which runs the
    acquire in a task of its own on Python 3.11) and released by it."""

    def __init__(self, value: int) -> None:
        self._value = int(value)
        self._waiters: "list[dict]" = []
        self._holders: "dict[asyncio.Task, int]" = {}
        self._reserved: "dict[asyncio.Task, dict]" = {}   # stopped holder → waiter
        # share visitors' and channels' slots (``acquire``): per task, a
        # stack of "was it a channel's turn" for ``_share_turn_release``
        self._share_holders: "dict[asyncio.Task, list]" = {}

    # -- introspection -------------------------------------------------------
    def held_by(self, task) -> bool:
        return task in self._holders

    def free(self) -> int:
        return self._value

    def locked(self) -> bool:
        return self._value == 0 or any(not w["fut"].done() for w in self._waiters)

    # -- bookkeeping ---------------------------------------------------------
    def _hold(self, task) -> None:
        if task is not None:
            self._holders[task] = self._holders.get(task, 0) + 1

    def _unhold(self, task) -> None:
        n = self._holders.get(task) if task is not None else None
        if n is None:
            # Released by another task than the holder (not done here; a
            # safety net): forget a holder that has ended.
            for t in list(self._holders):
                if t.done():
                    self._holders.pop(t, None)
                    break
            return
        if n <= 1:
            self._holders.pop(task, None)
        else:
            self._holders[task] = n - 1

    def _grant(self, w: dict) -> None:
        try:
            self._waiters.remove(w)
        except ValueError:
            pass
        w["fut"].set_result(True)

    def _pass_on(self) -> None:
        for w in list(self._waiters):
            if not w["fut"].done():
                self._grant(w)
                return
        self._value += 1

    def poke(self) -> None:
        for w in self._waiters:
            p = w.get("poke")
            if p is not None and not p.done():
                p.set_result(None)

    # -- acquire / release ---------------------------------------------------
    async def acquire(self, timeout: "float | None" = None) -> bool:
        task = _current_task_or_none()
        # A share link's visitor (``_SHARE_PLAYER``, inherited by the render
        # tasks its request starts) renders at background priority: first a
        # turn of the visitors' own gate (``_SHARE_RENDER_SLOTS``), then one
        # of ``_bg_render_sem`` (with every other background render, so they
        # hold at most ``_RENDER_SLOTS - 1`` slots together and a listener's
        # play always finds one), then the slot.
        # A channel's render (``_CHANNEL_PLAYER``) takes only the background
        # gate, at ``PRIO_CHANNEL``.
        share = (_SHARE_PLAYER.get() and _BG_PRIO.get() is None
                 and task is not None and task not in self._holders)
        chan = bool(share and _CHANNEL_PLAYER.get())
        if share:
            # (False: a listener waits for this very render — it goes on at
            # the listener's priority, holding no visitor turn)
            share = await _share_turn_acquire(timeout, channel=chan)
        try:
            got = await self._acquire_slot(task, timeout)
        except BaseException:
            if share:
                _share_turn_release(channel=chan)
            raise
        if share:
            self._share_holders.setdefault(task, []).append(chan)
        return got

    async def _acquire_slot(self, task, timeout: "float | None") -> bool:
        if self._value > 0 and not any(not w["fut"].done() for w in self._waiters):
            self._value -= 1
            self._hold(task)
            return True
        loop = asyncio.get_running_loop()
        w = {"fut": loop.create_future(), "task": task, "pre": _may_preempt(),
             "bg": _BG_PRIO.get() is not None, "poke": None}
        self._waiters.append(w)
        deadline = None if timeout is None else loop.time() + timeout
        try:
            while not w["fut"].done():
                again = _preempt_abandoned_render(self, w) if w["pre"] else None
                wait_s = 5.0 if again is None else max(0.05, min(5.0, again + 0.01))
                if deadline is not None:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                    wait_s = min(wait_s, remaining)
                w["poke"] = loop.create_future()
                await asyncio.wait({w["fut"], w["poke"]}, timeout=wait_s,
                                   return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            for t, rw in list(self._reserved.items()):
                if rw is w:
                    self._reserved.pop(t, None)
            if w["fut"].done() and not w["fut"].cancelled():
                self._pass_on()                 # granted just as we gave up — pass it on
            else:
                w["fut"].cancel()
                try:
                    self._waiters.remove(w)
                except ValueError:
                    pass
            raise
        self._hold(task)
        return True

    def release(self) -> None:
        task = _current_task_or_none()
        kinds = self._share_holders.get(task) if task is not None else None
        if kinds:
            chan = kinds.pop()
            if not kinds:
                self._share_holders.pop(task, None)
            _share_turn_release(channel=chan)
        self._unhold(task)
        w = self._reserved.pop(task, None) if task is not None else None
        if w is not None and not w["fut"].done():
            self._grant(w)                      # the play this render was stopped for
            return
        self._pass_on()

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *exc):
        self.release()


async def _acquire_slot(sem, timeout: float) -> None:
    """``sem.acquire()`` with a timeout (asyncio.TimeoutError), in the
    calling task (see ``_RenderSlots``)."""
    if isinstance(sem, _RenderSlots):
        await sem.acquire(timeout=timeout)
    else:
        await asyncio.wait_for(sem.acquire(), timeout=timeout)


_render_sem = _RenderSlots(_RENDER_SLOTS)
# A request or prewarm that stops waiting for a render: plays waiting for a
# slot look again (``_preempt_abandoned_render``).
from soniqboom.core import conversion_cache as _conversion_cache_mod  # noqa: E402
_conversion_cache_mod.on_interest_dropped = _poke_slot_waiters
# (a share visitor's interest in a render lifts nothing — _share_turn_acquire)
_conversion_cache_mod.is_share_request = lambda: bool(_SHARE_PLAYER.get())
# A render landing in the cache is measured for loudness (``core/loudness``).
from soniqboom.core import loudness as _loudness  # noqa: E402
_conversion_cache_mod.on_stored = _loudness.note_render_stored
_conversion_cache_mod.on_hit = _loudness.note_render_stored

# ALL speculative/background renders — web N+1/N+2 prewarm AND the AdLib
# duration-probe batch — share this single low-priority gate so their COMBINED
# concurrency can never occupy the render slot a live play needs.  Capped one
# below the total: a background render holds this WHILE it waits for and holds
# ``_render_sem``, so at most ``_RENDER_SLOTS - 1`` render slots are ever held
# by background work in aggregate, leaving ≥1 permit free for the foreground
# stream path (which never touches ``_bg_render_sem``).  No deadlock: foreground
# never acquires ``_bg_render_sem``, so there is no circular wait.  ONE shared
# gate, not one-per-pool: two independent ``Semaphore(N-1)`` pools could each
# "leave 1 free" yet together take every slot, so the reservation must be global.
#
# The Cast lookahead prewarm (core/cast_session.py ``_start_gated_render``)
# takes this gate too — before its render registers as in flight, so a
# foreground play of that track never waits on a render still queued here.
#
# NOTE: a prewarm or probe cancelled while its render runs (FIFO cap,
# /prewarm/retain, a client leaving) keeps its slot here until that render ends
# (``_hold_until_done``): the render — detached by ``get_or_render``, or the
# shared DSD/transcode pump — goes on to fill the cache anyway, and releasing
# the slot early let background work take every render slot.  One still
# queued for a slot is cancelled at once.
class _PriorityGate:
    """A counting semaphore that hands a freed slot to the most URGENT waiter
    (lowest ``priority``; FIFO within one priority) instead of the oldest.

    Background renders are not equally useful: the track that plays NEXT must
    not queue behind a folder's duration probes or a VU-meter pass.  ``async
    with gate:`` takes the default priority; ``async with gate.slot(p):``
    picks one."""

    def __init__(self, slots: int) -> None:
        self._free = slots
        self._waiters: list = []          # heap of (priority, seq, future)
        self._seq = 0

    async def acquire(self, priority: int = 1) -> None:
        if self._free > 0 and not any(not f.done() for _, _, f in self._waiters):
            self._free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (priority, self._seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()            # granted just as we were cancelled — pass it on
            else:
                fut.cancel()              # lazily skipped by release()
            raise

    def release(self) -> None:
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(True)
                return
        self._free += 1

    def waiting(self, max_priority: int | None = None) -> int:
        """Waiters at or above ``max_priority`` urgency (all when None)."""
        return sum(1 for p, _, f in self._waiters
                   if not f.done() and (max_priority is None or p <= max_priority))

    def slot(self, priority: int = 1):
        gate = self

        class _Slot:
            async def __aenter__(self_inner):
                await gate.acquire(priority)
                # (The work under the slot knows its priority: ``_may_preempt``.)
                self_inner._tok = _BG_PRIO.set(priority)

            async def __aexit__(self_inner, *exc):
                tok = getattr(self_inner, "_tok", None)
                if tok is not None:
                    with contextlib.suppress(ValueError, LookupError):
                        _BG_PRIO.reset(tok)
                gate.release()
        return _Slot()

    async def __aenter__(self):
        await self.acquire(1)

    async def __aexit__(self, *exc):
        self.release()


# Background priorities (lower = sooner).
PRIO_NEXT = 0      # the track that plays next (queue N+1)
PRIO_AHEAD = 1     # further lookahead (N+2 / N+3) and hover-to-click
PRIO_PROBE = 2     # duration probes for rows on screen
PRIO_VU = 3        # per-voice VU sidecars (cosmetic)
# A channel's track (``_CHANNEL_PLAYER``): live listening — after the owner's
# next track, before lookahead and Save audio / stems exports (``PRIO_AHEAD``),
# probes, VU passes and share visitors, so a queue of exports never holds a
# channel past its start limit (``channel_stream.OPEN_STALL_S``).
PRIO_CHANNEL = 0.5

_BG_SLOTS = max(1, _RENDER_SLOTS - 1)
_bg_render_sem = _PriorityGate(_BG_SLOTS)

# A share link visitor's renders (``_RenderSlots.acquire``): at most this many
# at once, each also under ``_bg_render_sem`` at ``PRIO_SHARE`` — the lowest
# priority, below every background render of the owner's (next track,
# lookahead, probes, VU passes).  A visitor's render that a LISTENER also
# waits for (``conversion_cache.listener_waits`` on its ``rendering_key``)
# leaves the visitors' queue at once and takes the listener's priority
# (priority inheritance): the owner never waits behind a visitor's queue.
_SHARE_RENDER_SLOTS = 2
PRIO_SHARE = 4
_SHARE_BOOST_POLL_S = 0.05
_share_gate: "asyncio.Semaphore | None" = None


def _share_gate_sem() -> "asyncio.Semaphore":
    global _share_gate
    if _share_gate is None:
        _share_gate = asyncio.Semaphore(_SHARE_RENDER_SLOTS)
    return _share_gate


async def _turn_or_boost(acquire, release, key, deadline) -> bool:
    """Await ``acquire()`` (a semaphore turn) — True once it is held; False
    (nothing held) as soon as a listener waits for ``key``'s render.
    ``deadline``: asyncio.TimeoutError past it."""
    loop = asyncio.get_running_loop()
    if _conversion_cache_mod.listener_waits(key):
        return False
    t = asyncio.ensure_future(acquire())
    try:
        while True:
            wait_s = _SHARE_BOOST_POLL_S
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                wait_s = min(wait_s, remaining)
            done, _ = await asyncio.wait({t}, timeout=wait_s)
            if done:
                t.result()
                return True
            if _conversion_cache_mod.listener_waits(key):
                return False
    except BaseException:
        if not t.done():
            t.cancel()
        raise
    finally:
        if not t.done():
            t.cancel()
            try:
                await t
            except BaseException:                       # noqa: BLE001
                pass
            if t.done() and not t.cancelled() and t.exception() is None:
                release()                               # (granted as we gave up)


async def _share_turn_acquire(timeout: "float | None", channel: bool = False) -> bool:
    """A share visitor's render waits for a turn of the visitors' gate and of
    the background gate (``timeout``: for both together).  True: both held;
    False: a listener waits for this render — it goes on at the listener's
    priority, holding neither.  ``channel``: a channel's render, which takes
    only the background gate, at ``PRIO_CHANNEL`` (no visitor's turn)."""
    key = _conversion_cache_mod.rendering_key.get()
    gate = _share_gate_sem()
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    if channel:
        return await _turn_or_boost(lambda: _bg_render_sem.acquire(PRIO_CHANNEL),
                                    _bg_render_sem.release, key, deadline)
    if not await _turn_or_boost(gate.acquire, gate.release, key, deadline):
        return False
    try:
        if not await _turn_or_boost(lambda: _bg_render_sem.acquire(PRIO_SHARE),
                                    _bg_render_sem.release, key, deadline):
            gate.release()
            return False
    except BaseException:
        gate.release()
        raise
    return True


def _share_turn_release(channel: bool = False) -> None:
    _bg_render_sem.release()
    if not channel:
        _share_gate_sem().release()


def _renders_busy() -> bool:
    """Is any render running or waiting — a play's slot or a background one?
    The render cache's packer runs only while this says no
    (``conversion_cache.renders_busy``) and stops a pack when it says yes."""
    return (_render_sem.free() < _RENDER_SLOTS or _render_sem.locked()
            or _bg_render_sem._free < _BG_SLOTS or _bg_render_sem.waiting() > 0
            or any(not lv["complete"].is_set() for lv in list(_UADE_LIVE.values()))
            or any(not rd["done_ev"].is_set() for rd in list(_SID_PROG_RENDERS.values())))


_conversion_cache_mod.renders_busy = _renders_busy


async def _hold_until_done(aw, on_cancel=None):
    """Await ``aw`` (a coroutine or future) so that cancelling the caller
    neither stops it nor returns before it has ended: the caller's
    ``CancelledError`` is re-raised only once ``aw`` is done.

    For background work under a ``_bg_render_sem`` slot whose render goes on
    after a cancel anyway (a render detached by ``get_or_render``, a shared
    pump, a download in a worker thread): the slot — or a per-share download
    turn — is then held for exactly as long as that work really runs.
    ``on_cancel()`` runs at the cancel, before the wait (a prewarm stops
    wanting its render there: it may then be stopped for another)."""
    inner = asyncio.ensure_future(aw)
    inner.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        if on_cancel is not None:
            with contextlib.suppress(Exception):
                on_cancel()
        # Wait it out, also through further cancels (Starlette / anyio cancel
        # again and again): the caller's cancel is re-raised once it ended.
        while not inner.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait({inner})
        raise


def _renderer_failure(kind: str, binary: str, returncode, err_text: str, *,
                      module_path: "Path | None" = None, audio: bool = False,
                      tiny: bool = False) -> HTTPException:
    """Map a renderer's non-zero exit + stderr to the HTTP error the player shows.

    A failure that says the file can't be played by this renderer
    (``core/unplayable.classify``; ``audio``: it wrote audio before it
    failed — then it is never that; ``tiny``: less than a second of it) is a
    ``RenderRefusal``: the same status and text; when a second render refuses
    it the same way, the track may be marked (``unplayable.render_checked`` —
    a render of the file's default tune, of a file the library lists as it
    is, by a renderer that hasn't refused everything).

    uade prints "module check failed" to stderr ONLY when the input isn't a
    real Amiga module — e.g. a PC ``.dat`` misindexed as PaulRobotham by
    extension.  Surface that as a clear 422 the frontend shows in the toast,
    instead of a cryptic "uade renderer exited with status 1" 502.  Do NOT
    match the generic "Can not play <name>" line — uade prints it for a legit
    module whose companion sample half is missing too ("score died"), which
    would be mislabelled as PC data.

    ``module_path`` (uade only; the file uade was given): when the module
    "died" and none of its companion halves (``smpl.X`` / ``smp.X`` …) is
    beside it, say that the sample file is probably missing (422) — checked
    only on this failure path (one directory listing).
    """
    low = (err_text or "").lower()
    if kind == "uade" and "please depack" in low:
        # uade names the packer ("The file is SQSH packed") — a packed file
        # the server couldn't unpack before handing it over.
        return _unplayable.refusal(
            kind, 422,
            "This Amiga module is packed with a cruncher that can't be "
            "unpacked here — unpack it first (e.g. with amigadepacker).",
            returncode, err_text, audio=audio, tiny=tiny)
    if kind == "uade" and "module check failed" in low:
        return _unplayable.refusal(
            kind, 422,
            "This file isn't a playable Amiga module — it looks "
            "like non-module data (e.g. a PC/DOS file) indexed by "
            "mistake.",
            returncode, err_text, audio=audio, tiny=tiny)
    if kind == "DSIK" and "damaged dsik module:" in low:
        # milkyrender names what is wrong ("pattern 5 is cut short").
        why = _unplayable.dsik_damage(err_text)
        return _unplayable.refusal(
            kind, 422, f"This DSIK module is damaged ({why})." if why
            else "This DSIK module is damaged.", returncode, err_text, audio=audio, tiny=tiny)
    if kind == "Musicline" and "damaged musicline editor module:" in low:
        # mlrender names what is wrong ("sample 3's data runs past the end").
        why = _unplayable.ml_damage(err_text)
        return _unplayable.refusal(
            kind, 422, f"This Musicline Editor module is damaged ({why})." if why
            else "This Musicline Editor module is damaged.", returncode, err_text,
            audio=audio, tiny=tiny)
    if (kind == "uade" and module_path is not None
            and ("score died" in low or "can not play" in low or "score crashed" in low)):
        missing = _missing_companion_names(Path(module_path))
        if missing is not None:
            log.info("uade render of %s failed without its companion file "
                     "(exit %s): %s", Path(module_path).name, returncode,
                     (err_text or "").strip()[:300])
            eg = f" (e.g. {' / '.join(missing)})" if missing else ""
            return HTTPException(
                422,
                "This Amiga module couldn't be played — it probably needs a "
                f"companion sample file{eg} that isn't next to it.",
            )
    # A dynamic-LOADER failure: the binary is present but can't start
    # because a shared library was upgraded out from under it (e.g.
    # Homebrew bumped boost under a from-source zxtune123 → dyld
    # "Symbol not found").  An install/setup problem, not bad input —
    # give an actionable message, not a cryptic "exited with status -6".
    if any(m in low for m in (
        "dyld", "symbol not found", "error while loading shared librar",
        "image not found", "cannot open shared object",
    )):
        log.error(
            "%s renderer at %s FAILS TO LOAD (exit %s): %s — a system "
            "library upgrade likely orphaned it; re-run install.sh",
            kind, binary, returncode, (err_text or "").strip()[:300])
        return HTTPException(
            501,
            f"The {kind} renderer is installed but can't run — a shared "
            f"library was upgraded out from under it. Reinstall or "
            f"rebuild the renderer to fix it.",
        )
    if (err_text or "").strip():
        log.warning(
            "%s renderer failed (exit %s): %s", kind,
            returncode, err_text.strip()[:500])
    return _unplayable.refusal(kind, 502, f"{kind} renderer exited with status {returncode}",
                               returncode, err_text, audio=audio, tiny=tiny)


def _uade_companion_failure(module_path: Path) -> "HTTPException | None":
    """The 422 for a uade module whose companion half isn't beside it
    (``_missing_companion_names``), else None.  One directory listing."""
    missing = _missing_companion_names(Path(module_path))
    if missing is None:
        return None
    eg = f" (e.g. {' / '.join(missing)})" if missing else ""
    return HTTPException(
        422,
        "This Amiga module couldn't be played — it probably needs a "
        f"companion sample file{eg} that isn't next to it.",
    )


def _missing_companion_names(module_path: Path) -> "list[str] | None":
    """For a module whose player needs a separate sample half (TFMX
    ``mdat.X`` + ``smpl.X``, RJP, UFO, …) when NO companion candidate — nor
    a shared ``smp.set`` / ``mdtest.ssd`` bank — is in its folder: the usual
    names of that half (possibly empty).  None otherwise (a single-file
    player, or a companion is there).  One directory listing; an unreadable
    folder counts as empty."""
    name = module_path.name
    expected = _uade_formats.expected_companions(name)
    if expected is None:
        return None
    try:
        here = {n.lower() for n in os.listdir(module_path.parent)}
    except OSError:
        here = set()
    if any(c.lower() in here for c in _uade_formats.companion_sibling_names(name)):
        return None
    return list(expected)


def _render_has_audio(path: Path) -> bool:
    """Does a renderer's output file hold any audio: for a RIFF/WAVE file, a
    byte past its ``data`` chunk header (a renderer that failed quietly can
    leave a header with no frames — openmpt's is 88 bytes) — and, once its
    writer finished it (the RIFF size is the file's), a ``data`` chunk that
    isn't empty: zxtune finishes a render of nothing as ``data`` of length 0
    followed by a ``LIST`` chunk.  A header still being written (a
    placeholder size) goes by the bytes past it.  For anything else (RF64,
    FLAC, MP3 …) only a size check, more than 44 bytes — a header-only file
    of a larger format passes.  A missing file holds none."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return size > _WAV_HEADER_LEN
    finished = int.from_bytes(head[4:8], "little") + 8 in (size, size - 1)   # (a pad byte)
    pos = 12
    while pos + 8 <= len(head):
        chunk, length = head[pos:pos + 4], int.from_bytes(head[pos + 4:pos + 8], "little")
        if chunk == b"data":
            return size > pos + 8 and (length > 0 or not finished)
        pos += 8 + length + (length & 1)
    return size > len(head)               # a data chunk past 4 KB of header


def _kill_render_proc(proc) -> None:
    """SIGKILL a renderer process — and, for one leading a group of its own
    (every ``forksafe.spawn`` on the server's loop; ``new_session`` asks for
    it elsewhere too: a shell pipeline, ``_adlib_cmd``), every process in
    that group: killing only the shell leaves the pipeline's commands
    running, killing only ``uade123`` its ``uadecore``."""
    if getattr(proc, "_sb_group", False):
        import signal
        # (also once it has ended: sidmix's forked branches outlive it in its group)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()


async def _spawn_render(cmd: list[str], *, new_session: bool = False, **kw):
    """``forksafe.spawn`` of a renderer; ``new_session``: in a process group
    of its own, which ``_kill_render_proc`` kills whole."""
    if new_session:
        kw["start_new_session"] = True
    proc = await forksafe.spawn(*cmd, **kw)
    if new_session:
        proc._sb_group = True
    return proc


async def _await_renderer(
    cmd: list[str], tmp_path: Path, *, timeout: float, kind: str,
    require_audio: bool = True, new_session: bool = False,
) -> None:
    """Run a renderer subprocess with a timeout and check its exit status.

    Without this guard, the previous code awaited ``proc.wait()`` unbounded —
    a hung renderer (e.g. ``fluidsynth`` blocked on a malformed input) parks
    the HTTP request forever — and ignored the return code, so a renderer
    failure produced an empty WAV that played as silence with no error.

    The outer ``try/finally`` also handles ``asyncio.CancelledError`` so
    when a prewarm is cancelled by the FIFO cap (or the request is closed),
    the subprocess gets ``SIGKILL`` and the temp file is unlinked — without
    this, "user mashes Next 30 times" can leave 30 orphan ffmpeg processes
    pegging CPU.

    An exit 0 with no audio in ``tmp_path`` (``_render_has_audio``) is a 422
    too — unless ``require_audio`` is False, for a caller that inspects an
    empty result itself (AdLib tells a missing bank from a corrupt file).
    ``new_session``: ``cmd`` is a pipeline, killed as a group
    (``_kill_render_proc``).
    """
    async with _render_sem:
        # Capture stderr (was DEVNULL): a renderer's own diagnostics are the
        # only way to tell "the file isn't a valid module" (a clear 4xx the
        # listener can act on) apart from "the renderer/infra broke" (a 502).
        # ``communicate`` drains the pipe concurrently so a chatty renderer
        # (ffmpeg) can't deadlock on a full 64K stderr buffer.
        proc = await _spawn_render(
            cmd, new_session=new_session,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stderr_data = b""
            try:
                _, stderr_data = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                Path(tmp_path).unlink(missing_ok=True)
                raise HTTPException(504, f"{kind} render timed out after {int(timeout)}s")
            if proc.returncode != 0:
                had_audio = _render_has_audio(Path(tmp_path))
                Path(tmp_path).unlink(missing_ok=True)
                err_text = (stderr_data or b"").decode("utf-8", "replace")
                raise _renderer_failure(kind, cmd[0], proc.returncode, err_text,
                                        audio=had_audio)
            # Exit 0 is not proof of audio: zxtune exits 0 without writing
            # anything when a PSF's library is missing.  No output (or a bare
            # WAV header) is a failure the listener is told about, not a
            # missing temp file the cache trips over later.
            if require_audio and not _render_has_audio(Path(tmp_path)):
                Path(tmp_path).unlink(missing_ok=True)
                err_text = (stderr_data or b"").decode("utf-8", "replace").strip()
                log.warning("%s renderer exited 0 without audio for %s: %s",
                            kind, cmd[-1], err_text[:300])
                raise _unplayable.no_audio(kind, err_text)
        finally:
            # If we got here on cancel/timeout/error, make sure the subprocess
            # is dead and the temp file is gone.  Idempotent — successful
            # runs are no-ops (proc already exited, tmp_path is the cache
            # source that ``store_cached`` will have already moved).
            if proc.returncode is None:
                try:
                    _kill_render_proc(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except (asyncio.TimeoutError, Exception):
                        pass
                except ProcessLookupError:
                    pass
                Path(tmp_path).unlink(missing_ok=True)


# ── SID rendering ─────────────────────────────────────────────────────────────

# sidplayfp's fixed WAV output format (verified: `sidplayfp -w` writes mono,
# 44100 Hz, 16-bit signed PCM).  Used to synthesise a full-length header for the
# progressive stream (sidplayfp itself only writes a header sized to what it has
# rendered so far, so its own header can't be streamed byte-0 for a growing file).
_SID_WAV_RATE = 44100
_SID_WAV_CHANNELS = 1
_SID_WAV_BITS = 16

# Strong refs to the detached progressive-SID finaliser tasks.  Each owns a
# render's reap+cache lifecycle independently of the response, so a client
# disconnect can't abort it; without a live ref asyncio may GC a bare task.
_SID_PROG_FINALISERS: set = set()

# Cap on concurrent progressive-SID render PROCESSES — live streams AND
# detached (abandoned-but-finishing, see below) renders share one pool, sized
# by the ``sid_render_parallel`` setting (default 3; each sidplayfp holds a CPU
# core at ~15x realtime plus a growing temp file).  Admission is live-first:
# a new play evicts the oldest detached render when the pool is full, and only
# falls back to the blocking path when every slot is a live stream.  A
# 1-element list so the generator / finaliser can mutate the count without a
# ``global`` declaration.  (A killed victim's slot is released synchronously at
# eviction; its finaliser's own release is idempotent.)
_SID_PROG_ACTIVE = [0]
# A share link's visitor (api/shares.py — ``_SHARE_PLAYER``) renders in a pool
# of its own beside this one: at most ``_SHARE_SID_SLOTS`` progressive SID
# renders (live or finishing for the cache), never counted in nor taken from
# the listeners' pool — a visitor stepping through a multi-tune share evicts
# only the visitors' own finishing renders, and when theirs are all live the
# visitor gets a 429 ("busy"), never the blocking render the listeners'
# overflow uses.  The owner's plays never wait behind a visitor's.
_SHARE_SID_SLOTS = 2
_SID_SHARE_ACTIVE = [0]
# A channel's (``_CHANNEL_PLAYER``) progressive SID renders count here, in
# neither pool above: channels are capped by ``channels.MAX_RUNNING``, one
# track at a time each, so this pool holds at most that many (plus a stopped
# channel's render finishing for the cache).  Full (never in practice), a
# channel's play gets the visitors' 429, which the channel waits out.
_SID_CHANNEL_ACTIVE = [0]


def _sid_channel_slots() -> int:
    from soniqboom.core import channels as _ch
    return 2 * _ch.MAX_RUNNING

# Detached renders: a listener skipped away mid-tune, but the render is left
# to FINISH and be cached — previously the temp was discarded on disconnect,
# so a tune you never played to the end could never become warm ("came back
# and it wasn't cached", measured live).  Keyed by cache key so (a) eviction
# can pick the oldest, (b) a comeback play for the same tune kills its own
# now-redundant duplicate instead of rendering twice.
# value: {"proc": Process, "release": slot-release fn, "t": monotonic start}
_SID_DETACHED: dict[str, dict] = {}

# Every in-flight progressive render tagged with a monotonic admission id, so a
# render can tell whether a NEWER render for the same key has superseded it — a
# browser seek aborts the old request and issues a new range GET near-
# simultaneously, and if the new admission runs before the old generator's
# disconnect handler, the old one would detach into a duplicate.  The old render
# instead sees it's no longer the latest for its key and bows out (terminates)
# rather than detaching.
_SID_PROG_GEN = [0]                        # monotonic admission counter
_SID_PROG_INFLIGHT: dict[str, int] = {}    # full_key → latest admission id
# Set once a progressive render's result is settled (cached, or discarded):
# lets the waveform request ATTACH to a progressive render and /render-status
# report it, exactly like a blocking render's in-flight event.  Keyed by
# full_key; the entry is dropped by its finaliser.
_SID_PROG_DONE: dict[str, asyncio.Event] = {}
# Progressive SID renders in progress, by full_key: the render's shared state
# (temp, process, verdict, readers…).  A second GET for the same tune — a DLNA
# renderer's second connection, a ``Range: bytes=N-`` reconnect after a seek,
# a cast receiver while the web UI plays it — attaches to it as another reader
# instead of starting another sidplayfp (or killing an 80 %-done render to
# start again).  Dropped by the render's finaliser.
_SID_PROG_RENDERS: dict[str, dict] = {}
# SID prewarms rendering right now: full_key → the render task
# (``get_or_render``'s detached one).  A play of that tune retires it before
# its own progressive render starts (``_retire_sid_prewarm``), so a click
# during a prewarm never runs a second sidplayfp beside it.
_SID_PREWARM_RENDERS: dict[str, asyncio.Task] = {}


def _sid_render_cap() -> int:
    """The live+detached render-pool size (``sid_render_parallel``, min 1)."""
    try:
        return max(1, int(getattr(settings, "sid_render_parallel", 3)))
    except (TypeError, ValueError):
        return 3


def _kill_detached(entry: dict) -> None:
    """Kill one detached render and free its pool slot NOW.  Its finaliser
    still runs (reaps the proc, unlinks the temp — rc != 0 fails the cache
    gate) and its own slot release is an idempotent no-op."""
    try:
        if entry["proc"].returncode is None:
            entry["proc"].kill()
    except ProcessLookupError:
        pass
    entry["release"]()


def _evict_oldest_detached(share: "bool | str" = False) -> bool:
    """Free a pool slot for a LIVE play by sacrificing the oldest detached
    render (a background cache-warm loses to a person listening, always).
    False when there is nothing detached to evict — every slot is live.
    ``share``: a share visitor's play (True), which frees only the visitors'
    pool (``_SHARE_SID_SLOTS``); a channel's ("channel"), only the channels'
    (``_SID_CHANNEL_ACTIVE``) — a render is evicted only for its own pool."""
    keys = [k for k, e in _SID_DETACHED.items() if (e.get("share") or False) == share]
    if not keys:
        return False
    key = min(keys, key=lambda k: _SID_DETACHED[k]["t"])
    _kill_detached(_SID_DETACHED.pop(key))
    return True


# The BLOCKING SID render path (Subsonic / DLNA / cast, and web plays that spill
# past the progressive pool) is used by callers that can't stream a
# still-rendering WAV, so it awaits the whole render.  It was globally
# UNBOUNDED: N distinct cold plays span N concurrent sidplayfp (get_or_render
# only dedups the SAME key).  Gate it behind a semaphore sized to
# ``sid_render_parallel`` so it can't spawn an unbounded fleet.  Separate from
# the progressive pool's live-first counter (that one needs non-blocking
# try/evict semantics), so the two SID render paths are each capped at the
# setting — worst case 2×sid_render_parallel audio renders + the VU pool.  Sized
# once on first use (a cap change takes effect on restart, like most settings).
_SID_BLOCKING_SEM: "asyncio.Semaphore | None" = None


def _sid_blocking_sem() -> "asyncio.Semaphore":
    global _SID_BLOCKING_SEM
    if _SID_BLOCKING_SEM is None:
        _SID_BLOCKING_SEM = asyncio.Semaphore(_sid_render_cap())
    return _SID_BLOCKING_SEM


# How long a progressive SID for our web UI waits for sidplayfp's first PCM
# bytes, and then for its first AUDIBLE ones, before it streams anyway
# (``_await_sid_audible``) — every other caller waits for sound or the end of
# the render: a render that dies first falls back to the blocking render (so
# an immediate failure surfaces as a real error), one that ends silent is the
# cache's 422.
_SID_PROG_FIRST_BYTE_TIMEOUT = 3.0
_SID_PROG_AUDIBLE_WAIT = 20.0


def _synth_wav_header(rate: int, channels: int, bits: int, data_bytes: int) -> bytes:
    """A canonical 44-byte PCM WAV header declaring ``data_bytes`` of audio."""
    byte_rate = rate * channels * bits // 8
    block_align = channels * bits // 8
    u16 = lambda v: int(v).to_bytes(2, "little")
    u32 = lambda v: int(v).to_bytes(4, "little")
    return (b"RIFF" + u32(36 + data_bytes) + b"WAVE"
            + b"fmt " + u32(16) + u16(1) + u16(channels) + u32(rate)
            + u32(byte_rate) + u16(block_align) + u16(bits)
            + b"data" + u32(data_bytes))


# ── Multi-tune files: wire index → tune ─────────────────────────────────────
# ``?subsong=`` carries the WIRE index, shared with the web player (utils.js
# ``subsongWireToTune``, the WASM worker) and the Subsonic tune ids
# (``subsonic_index.wire_tune``): wire 0 is the file's DEFAULT tune — its
# header's start song ``s`` (1-based) — and, when that isn't tune 1, wire
# ``s-1`` is tune 1; every other wire ``w`` is tune ``w+1``.  A start song
# outside 1..count counts as 1.  So every tune has exactly one wire, and the
# bare id plays what the file plays by default.

def sid_wire_tune(wire: int, start: int = 1, count: int = 0) -> int:
    """The 1-based tune wire ``wire`` selects in a file whose default tune is
    ``start`` (1-based) of ``count`` (0 = unknown) — see above."""
    try:
        s = int(start)
    except (TypeError, ValueError):
        s = 1
    if not (s >= 1 and (int(count or 0) <= 0 or s <= int(count))):
        s = 1
    w = max(0, int(wire or 0))
    if w == 0:
        return s
    if s != 1 and w == s - 1:
        return 1
    return w + 1


def _psid_count_start(path) -> tuple[int, int]:
    """(song count, 1-based start song) from a PSID/RSID header; ``(0, 1)``
    when the file is unreadable or not a C64 SID.  Blocking (18 bytes)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(0x12)
    except OSError:
        return 0, 1
    if len(head) < 0x12 or head[:4] not in (b"PSID", b"RSID"):
        return 0, 1
    count = int.from_bytes(head[0x0E:0x10], "big")
    start = int.from_bytes(head[0x10:0x12], "big")
    return count, (start if 1 <= start and (count <= 0 or start <= count) else 1)


async def _psid_start_song(path) -> int:
    """The 1-based start song of the local SID ``path`` (1 when unknown), read
    in a worker thread."""
    try:
        _count, start = await asyncio.wait_for(
            asyncio.to_thread(_psid_count_start, path), timeout=5.0)
    except Exception:
        return 1
    return start


# Track id → the 1-based start song read from that SID file's header, for the
# SID paths that only have the track (the render length / cache key must use
# the same tune as the renderer).  Filled wherever the file itself is at hand
# (a play, a prewarm, the track-info request); bounded.
_SID_START_SONG: "OrderedDict[str, int]" = OrderedDict()
_SID_START_SONG_MAX = 8192


def _note_sid_start_song(track_id: str, start: int) -> None:
    _SID_START_SONG[track_id] = int(start)
    _SID_START_SONG.move_to_end(track_id)
    while len(_SID_START_SONG) > _SID_START_SONG_MAX:
        _SID_START_SONG.popitem(last=False)


# Start songs learnt from file headers, waiting to be written back to their
# track records (track id → the fields to write) — batched, so a listener
# skipping through a SID collection costs one store write (and one catalogue
# refresh) per ``_START_SONG_FLUSH_S``, not one per file.
_START_SONG_PENDING: dict[str, dict] = {}
_START_SONG_FLUSH_S = 15.0
_start_song_flush: "asyncio.TimerHandle | None" = None


def _persist_start_song(track_id: str, start: int, count: int) -> None:
    """Write a multi-tune file's header start song (1-based ``start``) back to
    its track record as the scan's 0-based ``start_subsong`` — with the
    record's ``duration`` set to that tune's HVSC length when it has one, as a
    fresh scan records it — so listings (Subsonic tune numbering and lengths)
    are right without the file.  Only for a record that carries no start
    song yet, and only when ``start`` is above 1 and within both the header's
    ``count`` and the record's ``subsongs``: a missing value already means
    tune 1.  Event loop only (the store isn't thread-safe);
    O(1) — the write itself is batched (``_flush_start_songs``)."""
    global _start_song_flush
    try:
        start, count = int(start), int(count)
        if not (count > 1 and 1 < start <= count) or track_id in _START_SONG_PENDING:
            return
        from soniqboom.core.store import get_store
        rec = get_store().get_track(track_id)
        if (not isinstance(rec, dict) or rec.get("start_subsong") is not None
                or not isinstance(rec.get("subsongs"), int)
                or not 1 < start <= rec["subsongs"]):
            return
        fields: dict = {"start_subsong": start - 1}
        lengths = rec.get("hvsc_lengths")
        if isinstance(lengths, list) and start - 1 < len(lengths) and lengths[start - 1]:
            fields["duration"] = lengths[start - 1]
        _START_SONG_PENDING[track_id] = fields
        if _start_song_flush is None:
            try:
                _start_song_flush = asyncio.get_running_loop().call_later(
                    _START_SONG_FLUSH_S, _flush_start_songs)
            except RuntimeError:           # no loop (a sync caller): write now
                _flush_start_songs()
    except Exception:
        log.debug("start song write-back skipped for %s", track_id, exc_info=True)


def _flush_start_songs() -> None:
    """Write the pending start songs in one batched store update."""
    global _start_song_flush
    _start_song_flush = None
    items = list(_START_SONG_PENDING.items())
    _START_SONG_PENDING.clear()
    if not items:
        return
    try:
        from soniqboom.core.store import get_store
        get_store().update_track_fields_batch(items)
    except Exception:
        log.debug("start song write-back failed", exc_info=True)


def _recorded_start_song(track) -> int | None:
    """The 1-based start song the track record carries (the scan's 0-based
    ``start_subsong``), else None."""
    meta = track if isinstance(track, dict) else getattr(track, "__dict__", {}) or {}
    z = meta.get("start_subsong")
    if z is None and not isinstance(track, dict):
        z = getattr(track, "start_subsong", None)
    if isinstance(z, int) and not isinstance(z, bool) and z >= 0:
        return z + 1
    return None


def sid_start_song_known(track_id: str, track) -> int:
    """The SID start song (1-based) as known without touching the file: the
    track record's, else one read from the file earlier, else 1.  O(1)."""
    rec = _recorded_start_song(track) if track is not None else None
    if rec is not None:
        return rec
    return _SID_START_SONG.get(track_id, 1)


async def sid_start_song(track_id: str, track, path: "Path | None" = None) -> int:
    """``sid_start_song_known``, reading (and remembering) the header of the
    local file ``path`` — or of the track's own path when that is a plain
    local file — when neither the record nor an earlier read knows it."""
    rec = _recorded_start_song(track) if track is not None else None
    if rec is not None:
        return rec
    got = _SID_START_SONG.get(track_id)
    if got is not None:
        return got
    if path is None:
        p = str(getattr(track, "path", "") or "") if track is not None else ""
        if not p or "::" in p or "://" in p:
            return 1
        path = Path(p)
    try:
        count, start = await asyncio.wait_for(
            asyncio.to_thread(_psid_count_start, path), timeout=5.0)
    except Exception:
        return 1
    if count > 0:                       # a real header: remember it
        _note_sid_start_song(track_id, start)
        _persist_start_song(track_id, start, count)
    return start


# ── Default tune of the other multi-tune files ──────────────────────────────
# SID and SNDH name their default tune in the header (above) and their
# renderers map the wire themselves.  Every other renderer takes the tune
# INDEX, and for them the wire IS the index: ``?subsong=N`` / ``<id>~N`` /
# a playlist's ``{id, subsong: N}`` always play tune N + 1, so stored ids
# never change meaning.  Cache keys, VU sidecars and waveforms are keyed by
# that index (uade: 0 = its default "cur" tune = its first, N = the module's
# first subsong + N).
#
# Only a BARE play — no tune asked for: the bare id on the web, Subsonic or a
# cast receiver, a prewarm of it — picks a tune itself.  For the families
# whose first tune is often an empty stub (uade custom players: an init or
# sound-effect slot; libgme rips; sc68 disks) that is the FIRST TUNE THAT
# ISN'T EMPTY: at least ``silence.MIN_TUNE_SECONDS`` with audible sound,
# learnt once by short probe renders (``ensure_default_tune``) and recorded
# as the track's ``default_subsong`` (0 when the first tune is fine, so
# "probed" is remembered too).  The track's stored ``duration`` describes
# that tune.  ``tune_index`` turns what a request named into the index
# (O(1)); entry points that have the file run ``ensure_default_tune`` first
# for a bare play.

_PROBE_FAMILIES = frozenset({"uade", "gme", "sc68"})
# track id → (file version, 0-based default tune) decided in this process — a
# fallback when the record can't take the write; the version
# (``_file_version``: the record's mtime and size) ties it to the file it was
# learnt from.  Bounded, oldest dropped.
_DEFAULT_TUNE: "OrderedDict[str, tuple[tuple, int]]" = OrderedDict()
_DEFAULT_TUNE_MAX = 8192
# track id → an UNDECIDED probe's state for one file version (never written to
# the record): {"v": version, "next": the first candidate not judged yet —
# every one before it was judged not to be a tune (a definite verdict, kept:
# the next probe resumes there), "pick": the tune a bare play plays
# meanwhile, "retry": monotonic time before which no new probe starts (after
# a candidate that couldn't be told or no render slot; 0 = go on at once)}.
# A bare play waits for a file's probe once; while its state stands, later
# bare plays play the pick at once and the probe goes on in the background
# (``_start_default_probe``).  Bounded, oldest dropped.
_DEFAULT_PROBE_STATE: "OrderedDict[str, dict]" = OrderedDict()
_DEFAULT_TUNE_RETRY_S = 120.0       # after an undecided candidate / no slot
_DEFAULT_PROBES: "dict[str, asyncio.Future]" = {}
_DEFAULT_PROBE_MAX_TUNES = 16       # candidates tried, in order
_DEFAULT_PROBE_BUDGET_S = 8.0       # wall time per probe run, from the render slot on
_DEFAULT_PROBE_SLOT_WAIT_S = 30.0   # at most this long waiting for that slot
_PROBE_MAX_AUDIO_S = 30.0           # audio judged per candidate (uade ends silence at 20 s)
_PROBE_WALL_S = 10.0                # one candidate's renderer run


def _tfield(track, name: str):
    """Field ``name`` of a track model or a store record dict (None if absent)."""
    if track is None:
        return None
    if isinstance(track, dict):
        return track.get(name)
    return getattr(track, name, None)


def _header_tuned(track) -> bool:
    """Do this track's renderer and record map the wire with the file's own
    start song (C64 SID, Atari SNDH)?  Then a request's wire is passed on as
    it is, and a bare play is wire 0."""
    fam = str(_tfield(track, "format") or "").split("/")[0].strip().upper()
    return fam in ("SID", "SNDH")


def _tune_count(track) -> int:
    n = _tfield(track, "subsongs")
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 1 else 0


def _file_version(track) -> tuple:
    """What ties an in-process default-tune memo to one version of the file:
    the record's mtime and size (a file replaced keeping its mtime has
    another size)."""
    return (_tfield(track, "mtime"), _tfield(track, "file_size"))


def explicit_wire(subsong: "int | None", request: "Request | None" = None) -> "int | None":
    """The tune a request names, or None for a bare play.  ``?subsong=N``
    names tune N — also ``?subsong=0`` (the web player's pick of the first
    tune); an in-process caller's 0 (Subsonic's bare id, the cast byte
    server) is a bare play unless its own request carries ``subsong``."""
    if subsong is None:
        return None
    s = max(0, int(subsong))
    if s > 0:
        return s
    try:
        named = request is not None and "subsong" in request.query_params
    except Exception:
        named = False
    return 0 if named else None


def _default_tune_decided(track_id: str, track) -> "int | None":
    """The default tune a probe DECIDED for this file version: the record's
    ``default_subsong``, else this process's memo (``_DEFAULT_TUNE``) — or
    None.  O(1)."""
    if track is None or _header_tuned(track):
        return None
    n = _tune_count(track)
    z = _tfield(track, "default_subsong")
    if isinstance(z, int) and not isinstance(z, bool) and 0 <= z and (not n or z < n):
        return z
    got = _DEFAULT_TUNE.get(track_id)
    if got is not None and got[0] == _file_version(track):
        return got[1]
    return None


def _probe_state(track_id: str, track) -> "dict | None":
    """This file version's undecided-probe state (``_DEFAULT_PROBE_STATE``)."""
    st = _DEFAULT_PROBE_STATE.get(track_id)
    if st is not None and st["v"] != _file_version(track):
        return None
    return st


def default_tune_known(track_id: str, track) -> "int | None":
    """The 0-based tune a bare play of a multi-tune file whose renderer takes
    a tune index plays, as known without touching the file: the decided
    default (``_default_tune_decided``), else an undecided probe's pick for
    this file version (``_DEFAULT_PROBE_STATE``) — or None (not probed yet).
    O(1)."""
    got = _default_tune_decided(track_id, track)
    if got is not None or track is None or _header_tuned(track):
        return got
    st = _probe_state(track_id, track)
    return st["pick"] if st is not None else None


def tune_index(track_id: str, track, wire: "int | None") -> int:
    """The tune index a request plays: the wire it named (SID / SNDH: the
    wire, which their renderers map), or for a bare play (``None``) the
    file's default tune — 0 for SID / SNDH and while it isn't known.  O(1)."""
    if wire is not None:
        return max(0, int(wire))
    return default_tune_known(track_id, track) or 0


def default_tune_index(track_id: str, track) -> int:
    """The index of the tune a track's stored ``duration`` describes: the
    decided default tune (what a bare play renders, ``tune_index(…, None)``)
    — 0 while undecided: an undecided probe's pick plays, but its length is
    neither promised from the record nor written to it."""
    return _default_tune_decided(track_id, track) or 0


def _probe_family(ext: str, uade_named: bool, path: "Path | None" = None, *,
                  c64: "bool | None" = None) -> "str | None":
    """Which default-tune probe applies to a play routed like this:
    ``"uade"`` / ``"gme"`` / ``"sc68"``, else None — in the order playback
    routes (a verified Amiga module goes to uade whatever its suffix).
    ``c64``: the PSID/RSID verdict for a ``.sid`` when already known (else
    read from ``path``; with neither, a ``.sid`` is undecided — None)."""
    if ext in _UADE_EXTS or uade_named:
        return "uade"
    if ext in _GME_EXTS_STREAM:
        return "gme"
    if ext in _SC68_EXTS:
        return "sc68"
    if ext in _SID_EXTS:
        if c64 is None:
            if path is None:
                return None
            c64 = _is_c64_sid(path)
        return None if c64 else "uade"
    return None


def _set_probe_state(track_id: str, track, nxt: int, pick: int, retry: float) -> None:
    _DEFAULT_PROBE_STATE[track_id] = {"v": _file_version(track), "next": int(nxt),
                                      "pick": int(pick), "retry": float(retry)}
    _DEFAULT_PROBE_STATE.move_to_end(track_id)
    while len(_DEFAULT_PROBE_STATE) > _DEFAULT_TUNE_MAX:
        _DEFAULT_PROBE_STATE.popitem(last=False)


def _note_default_tune(track_id: str, track, index: int, family: str) -> None:
    """Record the probed default tune on the track at once (event loop only).
    A default past the first tune also resets the stored length — it was the
    first tune's — to what the scan stores for the family, so the next bare
    render measures it, and blanks the stored scrubber waveform (recomputed
    from that render)."""
    _DEFAULT_PROBE_STATE.pop(track_id, None)
    _DEFAULT_TUNE[track_id] = (_file_version(track), int(index))
    _DEFAULT_TUNE.move_to_end(track_id)
    while len(_DEFAULT_TUNE) > _DEFAULT_TUNE_MAX:
        _DEFAULT_TUNE.popitem(last=False)
    fields: dict = {"default_subsong": int(index)}
    if index:
        fields["duration"] = (float(settings.sid_default_duration)
                              if family == "gme" else 0.0)
    try:
        from soniqboom.core.store import get_store
        store = get_store()
        rec = store.get_track(track_id)
        if rec is None or _file_version(rec) != _file_version(track):
            return                       # gone, or another file version by now
        store.update_track_fields(track_id, fields)
        if index and store.get_waveform(track_id):
            store.store_waveform(track_id, [])
    except Exception:
        log.debug("default tune write-back skipped for %s", track_id, exc_info=True)


async def _pcm_probe(cmd: list[str], *, cwd: "str | None" = None,
                     env: "dict | None" = None, wav_header: bool,
                     os_pipe: bool = False) -> "bool | None":
    """Run a renderer that writes 44.1 kHz stereo s16 PCM to stdout (behind a
    WAV header when ``wav_header``) and judge the tune: True once it has
    played ``MIN_TUNE_SECONDS`` and was audible; False when it ended shorter
    or stayed silent through ``_PROBE_MAX_AUDIO_S``; None when the run
    failed to start or took longer than ``_PROBE_WALL_S`` (undecided).  The
    process is killed as soon as the verdict is in.  ``os_pipe``: stdout is
    a real pipe (``forksafe.spawn_pipe_stdout``), for a renderer that
    reopens ``/dev/stdout`` (``uade123 -c``)."""
    from soniqboom.core.silence import MIN_TUNE_SECONDS
    try:
        if os_pipe:
            proc = await forksafe.spawn_pipe_stdout(
                *cmd, stderr=asyncio.subprocess.DEVNULL, cwd=cwd, env=env)
        else:
            proc = await forksafe.spawn(*cmd, stdout=asyncio.subprocess.PIPE,
                                        stderr=asyncio.subprocess.DEVNULL, cwd=cwd, env=env)
    except OSError:
        return None
    meter = _AudibilityMeter(2, 44100)

    async def _judge() -> bool:
        head = b""
        header_done = not wav_header
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                return meter.audible and meter.seconds >= MIN_TUNE_SECONDS
            if not header_done:
                head += chunk
                i = head.find(b"data")
                if i < 0 or len(head) < i + 8:
                    if len(head) > 4096:
                        return False
                    continue
                chunk, header_done = head[i + 8:], True
            meter.feed(chunk)
            if meter.audible and meter.seconds >= MIN_TUNE_SECONDS:
                return True
            if meter.seconds >= _PROBE_MAX_AUDIO_S:
                return meter.audible

    try:
        verdict = await asyncio.wait_for(_judge(), timeout=_PROBE_WALL_S)
    except asyncio.TimeoutError:
        verdict = None
    finally:
        try:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        finally:
            forksafe.close_stdout(proc)
    return verdict


async def _tune_audible(family: str, path: Path, index: int, *, base: int = 0,
                        gme_data: "bytes | None" = None) -> "bool | None":
    """Is 0-based tune ``index`` of the local file ``path`` a real tune
    (``_pcm_probe``)?  None when it can't be told (the caller then keeps it)
    — also when the file is gone by then (a temporary copy a later probe run
    outlived: the renderer's silence is then no verdict).  The caller holds
    the render slot (``_probe_default_tune``)."""
    verdict = await _tune_audible_run(family, path, index, base=base, gme_data=gme_data)
    if (verdict is False and family != "gme"
            and not await asyncio.to_thread(os.path.exists, str(path))):
        return None
    return verdict


async def _tune_audible_run(family: str, path: Path, index: int, *, base: int = 0,
                            gme_data: "bytes | None" = None) -> "bool | None":
    if family == "gme":
        from soniqboom.core import gme_render
        if not gme_render.is_available() or gme_data is None:
            return None
        return await asyncio.to_thread(gme_render.tune_audible, gme_data, index,
                                       max_seconds=_PROBE_MAX_AUDIO_S)
    if family == "uade":
        if not _find_renderer(settings.uade123_path, "uade123"):
            return None
        try:
            async with _xpk_unpacked(path) as src:
                if await _pb(_soundmon1_route, src):
                    # (soundmonrender's: each tune starts at a position the
                    # tunes before it never reach, the first at position 0)
                    return True
                # (a Musicline tune uade renders as silence is mlrender's)
                ml, plays = await _musicline_route(src, index, base, slot_held=True)
                if ml:
                    return await _pcm_probe(_musicline.render_command(ml, src, "-", index),
                                            wav_header=True)
                if plays is not None:
                    return plays
                return await _uade_pcm_verdict(src, index, base)
        except HTTPException:
            return None
    if family == "sc68":
        binary = _find_renderer(settings.sc68_path, "sc68")
        if not binary:
            return None
        home = await asyncio.get_running_loop().run_in_executor(None, _sc68_home)
        env = dict(os.environ, SC68_HOME=str(home), HOME=str(home))
        return await _pcm_probe([binary, str(path), f"--track={index + 1}"],
                                env=env, wav_header=False)
    return None


async def _uade_pcm_verdict(src: Path, index: int, base: int = 0) -> "bool | None":
    """``_pcm_probe`` of uade123 on tune ``index`` of the module ``src`` as
    uade gets it (``_xpk_unpacked``); None without uade123.  The caller holds
    the render slot."""
    binary = _find_renderer(settings.uade123_path, "uade123")
    if not binary:
        return None
    return await _pcm_probe(
        [binary, "-1", "-c", *_uade_formats.player_args(src, binary),
         *_uade_subsong_arg(index, base), "--", src.name],
        cwd=_uade_cwd(src), wav_header=True, os_pipe=True)


# ── Musicline Editor through mlrender ────────────────────────────────────────
from soniqboom.core import musicline as _musicline  # noqa: E402


async def _musicline_route(src: Path, index: int, base: int = 0, *,
                           slot_held: bool = False) -> "tuple[str | None, bool | None]":
    """``(mlrender, uade_plays)`` for tune ``index`` of the module ``src``
    as uade gets it (``_xpk_unpacked``).  ``mlrender``: the mlrender binary
    when ``src`` is a Musicline Editor module whose tune uade123 doesn't play
    (its probe hears no second of sound: only silence, or nothing) — mlrender
    renders it then — else None.
    ``uade_plays``: what a uade probe of the tune found (``_uade_pcm_verdict``,
    learnt once per file content and tune — ``core.musicline``), None when
    there was none (no mlrender, not a Musicline module, undecided).  The
    probe takes a render slot unless ``slot_held``."""
    ml = _find_renderer(settings.mlrender_path, "mlrender")
    if not ml:
        return None, None
    sha = await _pb(_musicline.digest, src)
    if sha is None:
        return None, None
    plays = _musicline.uade_verdict(sha, index, base)
    if plays is None:
        if slot_held:
            plays = await _uade_pcm_verdict(src, index, base)
        else:
            async with _render_sem:
                plays = await _uade_pcm_verdict(src, index, base)
        if plays is False and not await asyncio.to_thread(os.path.exists, str(src)):
            plays = None                  # the file went away: no verdict
        _musicline.remember(sha, index, base, plays)
        if plays is False:
            log.info("uade123 renders tune %d of %s as silence: mlrender plays it",
                     index, src.name)
    return (ml if plays is False else None), plays


async def _render_mlrender(binary: str, src: Path, subsong: int = 0, *,
                           live_key: "str | None" = None,
                           expected_seconds: float = 0.0) -> Path:
    """Render tune ``subsong`` (0-based) of the Musicline Editor module
    ``src`` with ``mlrender`` (soniqboom/native/mlrender) to a temp WAV,
    44.1 kHz stereo (``core.musicline.render_command``); ``live_key``: as a
    live render (``_tail_render``), played while it renders.  The render
    names mlrender as its renderer (``unplayable.renderer_ran``): one stored
    and audible proves mlrender, not uade123."""
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    out = Path(tmp_wav.name)
    cmd = _musicline.render_command(binary, Path(src).absolute(), out, subsong)
    timeout = _musicline.MAX_S + 60
    _unplayable.renderer_ran("mlrender", "uade")
    if live_key:
        return await _tail_render(cmd, out, live_key, kind="Musicline", timeout=timeout,
                                  expected_seconds=expected_seconds)
    await _await_renderer(cmd, out, timeout=timeout, kind="Musicline")
    return out


async def _cached_default_ok(track_id: str, family: str, ext: str = "") -> bool:
    """Is the first tune's render already cached, long enough and audible —
    a real tune, no probe needed?  (A render cached before silent renders
    were refused may be silence, so it is judged here too: one read of the
    file, stopping at its first audible block.)"""
    from soniqboom.core.conversion_cache import get_cached
    from soniqboom.core.silence import MIN_TUNE_SECONDS, wav_audible
    key = (uade_cache_key(track_id, 0) if family == "uade"
           else _ck(track_id, family, subsong=0,
                    variant=_gme_variant(ext) if family == "gme" else None))
    wav = await get_cached(key)
    if wav is None:
        return False

    def _judge() -> bool:
        return (_wav_audio_seconds(wav) >= MIN_TUNE_SECONDS
                and wav_audible(wav) is not False)
    try:
        return await asyncio.to_thread(_judge)
    except Exception:
        return False


async def _probe_default_tune(track_id: str, track, path: Path, family: str) -> int:
    """Find (and record) a file's default tune: the first tune, in order,
    that is a real tune — of the first ``_DEFAULT_PROBE_MAX_TUNES``.  One
    render slot is held per run (a renderer runs per candidate); the run's
    budget (``_DEFAULT_PROBE_BUDGET_S``) starts once it holds the slot —
    waiting for one (all busy rendering) costs no candidate — and that wait
    is bounded (``_DEFAULT_PROBE_SLOT_WAIT_S``).  Recorded on the track
    (``_note_default_tune``) once decided: a candidate is a real tune, or
    every candidate was judged not to be one (then the first tune — a silent
    file is reported when it renders).  Otherwise the run leaves the file's
    state (``_DEFAULT_PROBE_STATE``, never the record): candidates judged
    not to be tunes stay judged — the next run resumes after them (the
    budget ran out: at once, in the background) — and the pick a bare play
    plays meanwhile is the first candidate not judged yet; a candidate that
    can't be told (a renderer that timed out, a file gone meanwhile) or no
    slot waits ``_DEFAULT_TUNE_RETRY_S`` for the next run.  Returns the tune
    a bare play plays now."""
    count = _tune_count(track)
    end = min(count, _DEFAULT_PROBE_MAX_TUNES)
    st = _probe_state(track_id, track)
    start = st["next"] if st is not None else 0
    base: "int | None" = None           # uade: resolved only for a tune past the first
    gme_data = None
    if family == "gme":
        from soniqboom.core import gme_render
        try:
            raw = await asyncio.to_thread(path.read_bytes)
            gme_data = await asyncio.to_thread(gme_render.unpack_gym, raw)
        except (OSError, ValueError):
            gme_data = None
    nxt = start                         # the first candidate not judged yet
    chosen: "int | None" = None         # decided
    unsure: "int | None" = None         # a candidate that can't be told
    no_slot = False
    t_wait = time.monotonic()
    if start == 0 and await _cached_default_ok(track_id, family, path.suffix.lower()):
        chosen = 0                                      # the first tune's render is music
    else:
        slot = _render_sem if family != "gme" else None
        held = False
        try:
            if slot is not None:
                try:
                    await _acquire_slot(slot, _DEFAULT_PROBE_SLOT_WAIT_S)
                    held = True
                except asyncio.TimeoutError:
                    no_slot = True
            if not no_slot:
                t0 = time.monotonic()
                for i in range(start, end):
                    if time.monotonic() - t0 > _DEFAULT_PROBE_BUDGET_S:
                        break
                    if family == "uade" and i and base is None:
                        base = await _uade_resolve_base(track_id, track, path, i)
                    verdict = await _tune_audible(
                        family, path, gme_slot(track, i) if family == "gme" else i,
                        base=base or 0, gme_data=gme_data)
                    if verdict is True:
                        chosen = i
                        break
                    if verdict is None:
                        unsure = i
                        break
                    nxt = i + 1                 # judged: not a tune
                else:
                    chosen = 0                  # every candidate: not a tune
        finally:
            if held:
                slot.release()
    if chosen is not None:
        log.debug("Default tune of %s (%s, %d tunes): %d — %.0f ms", track_id, family,
                  count, chosen, (time.monotonic() - t_wait) * 1000)
        _note_default_tune(track_id, track, chosen, family)
        return chosen
    pick = unsure if unsure is not None else nxt
    stuck = unsure is not None or no_slot
    log.debug("Default tune of %s (%s, %d tunes): undecided after %d, playing %d%s — %.0f ms",
              track_id, family, count, nxt, pick, " (retried later)" if stuck else "",
              (time.monotonic() - t_wait) * 1000)
    _set_probe_state(track_id, track, nxt, pick,
                     time.monotonic() + _DEFAULT_TUNE_RETRY_S if stuck else 0.0)
    return pick


def _start_default_probe(track_id: str, track, path: Path, family: str, *,
                         background: bool) -> "asyncio.Future":
    """Start a probe run of ``track_id`` (``_probe_default_tune``), shared
    through ``_DEFAULT_PROBES``; ``background``: behind ``_bg_render_sem`` at
    ``PRIO_PROBE``, as the other probes.  A run that ends undecided with its
    budget spent (state ``retry`` 0) is followed by a background run at once,
    so the file settles without any play waiting for it; one that failed
    waits ``_DEFAULT_TUNE_RETRY_S``."""
    async def _run() -> int:
        if background:
            async with _bg_render_sem.slot(PRIO_PROBE):
                return await _probe_default_tune(track_id, track, path, family)
        return await _probe_default_tune(track_id, track, path, family)

    fut = asyncio.ensure_future(_run())
    _DEFAULT_PROBES[track_id] = fut

    def _done(f: "asyncio.Future") -> None:
        if _DEFAULT_PROBES.get(track_id) is f:
            _DEFAULT_PROBES.pop(track_id, None)
        if f.cancelled():
            return
        if f.exception() is not None:
            st = _probe_state(track_id, track)
            _set_probe_state(track_id, track, st["next"] if st else 0,
                             st["pick"] if st else 0, time.monotonic() + _DEFAULT_TUNE_RETRY_S)
            return
        st = _probe_state(track_id, track)
        if (st is not None and st["retry"] == 0.0 and track_id not in _DEFAULT_PROBES
                and _default_tune_decided(track_id, track) is None):
            try:
                _start_default_probe(track_id, track, path, family, background=True)
            except RuntimeError:
                pass                                    # the loop is closing
    fut.add_done_callback(_done)
    return fut


def default_probe_running(track_id: str) -> bool:
    """Is a default-tune probe of ``track_id`` under way?"""
    fut = _DEFAULT_PROBES.get(track_id)
    return fut is not None and not fut.done()


async def await_default_probe(track_id: str, timeout: float) -> "int | None":
    """Wait (at most ``timeout`` s) for a default-tune probe already under way
    (started by a play or a prewarm); its result, or None."""
    fut = _DEFAULT_PROBES.get(track_id)
    if fut is None:
        return None
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout)
    except Exception:
        return None


async def ensure_default_tune(track_id: str, track, path: Path,
                              family: "str | None", *,
                              background: bool = False) -> "int | None":
    """The 0-based tune a bare play of a multi-tune file of a probed family
    plays: its decided default tune; else, the first time, the outcome of a
    probe of the local file ``path`` (``_probe_default_tune`` — concurrent
    callers share one run); once a run ended undecided, the best pick so far
    at once, while the probe goes on in the background (a bare play waits
    for a file's probe once).  None for a single-tune file or another family
    (and SID / SNDH, whose header names it).  ``background``: a first run
    started here waits behind the background render gate (a Track Info open,
    not a play)."""
    if (family not in _PROBE_FAMILIES or track is None or _tune_count(track) <= 1
            or _header_tuned(track)):
        return None
    known = _default_tune_decided(track_id, track)
    if known is not None:
        return known
    fut = _DEFAULT_PROBES.get(track_id)
    st = _probe_state(track_id, track)
    if st is not None:
        if fut is None and time.monotonic() >= st["retry"]:
            _start_default_probe(track_id, track, path, family, background=True)
        return st["pick"]
    if fut is None:
        fut = _start_default_probe(track_id, track, path, family, background=background)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("Default-tune probe of %s failed", track_id, exc_info=True)
        return default_tune_known(track_id, track) or 0


async def _bare_play_track(track_id: str, track, path: Path, family: "str | None"):
    """For a bare play of a multi-tune file: make sure its default tune is
    known (``ensure_default_tune``) and return the track as the store has it
    now — the probe may have moved the default and reset the stored length,
    which the caller's copy predates.  A libgme rip scanned before tune
    counts were read gets its count first (``_gme_backfill_tune_count``)."""
    if family == "gme" and not _tune_count(track):
        track = await _gme_backfill_tune_count(track_id, track, path)
    if (family is None or _tune_count(track) <= 1 or _header_tuned(track)
            or _tfield(track, "default_subsong") is not None):
        return track                     # nothing to probe, or the copy is current
    if _default_tune_decided(track_id, track) is None:
        await ensure_default_tune(track_id, track, path, family)
    return await get_track(track_id) or track


_GME_COUNTED_EXTS = (".nsf", ".nsfe", ".gbs", ".ay", ".sap")
# (track id, mtime) of files whose header was read and holds one tune (or
# none readable): not read again on every play.  Bounded.
_GME_COUNT_READ: "OrderedDict[tuple, bool]" = OrderedDict()


async def _gme_backfill_tune_count(track_id: str, track, path: "Path | None"):
    """A libgme rip's tune count read from its header (NSF / NSFe / GBS / AY
    / SAP) for a record scanned before the count was recorded: written to the
    record and returned on a copy of ``track`` (unchanged when there is
    nothing to add or the file can't be read)."""
    if track is None or _tune_count(track) or path is None:
        return track
    if not str(path).lower().endswith(_GME_COUNTED_EXTS):
        return track
    seen = (track_id, _tfield(track, "mtime"))
    if seen in _GME_COUNT_READ:
        return track

    def _read() -> bytes:
        with open(path, "rb") as fh:
            return fh.read(64 * 1024)
    try:
        head = await asyncio.wait_for(asyncio.to_thread(_read), timeout=5.0)
    except Exception:
        return track
    from soniqboom.core.gme_render import header_tunes
    n, _ = header_tunes(head)
    if not n or n < 2:
        _GME_COUNT_READ[seen] = True
        while len(_GME_COUNT_READ) > 4096:
            _GME_COUNT_READ.popitem(last=False)
        return track
    try:
        from soniqboom.core.store import get_store
        get_store().update_track_fields(track_id, {"subsongs": n})
    except Exception:
        log.debug("tune count write-back skipped for %s", track_id, exc_info=True)
    if isinstance(track, dict):
        return {**track, "subsongs": n}
    if hasattr(track, "model_copy"):
        return track.model_copy(update={"subsongs": n})
    import copy
    out = copy.copy(track)
    out.subsongs = n
    return out


# ── Tune lists read on play / Track Info ────────────────────────────────────
# Records scanned before their family's tunes were counted — a tracker
# module's libopenmpt subsongs, a GoatTracker song's subtunes, a FamiTracker
# module's tracks, a libgme rip's header count — learn them from the file at
# hand: a play's local copy, or Track Info's plain local file (an online
# collection's tune: only once its play / Track Info fetched it).  HES / KSS,
# whose files state no count, are probed tune by tune (``_hes_kss_tune_list``,
# in the background).  (track id, mtime, size) read and found to hold one
# tune: not read again in this run.  Bounded.
_TUNE_LIST_READ: "OrderedDict[tuple, bool]" = OrderedDict()
_TUNE_LIST_TASKS: "dict[str, asyncio.Task]" = {}


def _tune_list_family(ext: str) -> "str | None":
    """Which tune list ``tune_list_backfill`` reads for a play routed as
    ``ext`` (``_render_ident``'s): "gme" (a header count), "hes_kss"
    (probed), "tracker", "goat", "fami", "xmidi" — else None."""
    if ext == ".xmi":
        return "xmidi"
    if ext in _GME_COUNTED_EXTS:
        return "gme"
    if ext in (".hes", ".kss"):
        return "hes_kss"
    if ext in _TRACKER_EXTS and ext != ".imf":
        return "tracker"
    if ext == _GOAT_ROUTE:
        return "goat"
    if ext == _FAMI_ROUTE:
        return "fami"
    return None


def _read_tune_list(family: str, path: Path) -> "dict | None":
    """The fields a record of ``family`` takes from the local file ``path``:
    ``{"subsongs": n}`` (a tracker module also its ``tune_lengths`` and its
    first tune's ``duration`` — ``openmpt_vu.subsong_lengths``), or None for
    a file with one tune / one that can't be read — an XMIDI file's
    ``metadata.xmidi_tune_fields`` also for one tune.  Blocking."""
    from soniqboom.core import metadata as _md
    if family == "tracker":
        from soniqboom.core import openmpt_vu
        try:
            data = path.read_bytes()
        except OSError:
            return None
        lens = openmpt_vu.subsong_lengths(data)
        if not lens or len(lens) < 2:
            return None
        return {"subsongs": len(lens), "tune_lengths": lens, "duration": lens[0]}
    if family == "goat":
        head = _md.goattracker_header(_md._read_head(path, 128)) or {}
        n = int(head.get("tunes") or 1)
        return {"subsongs": n} if n > 1 else None
    if family == "fami":
        head = _md.famitracker_header(_md._read_head(path, _md._FAMI_HEAD_MAX)) or {}
        n = int(head.get("tracks") or 1)
        return {"subsongs": n} if n > 1 else None
    if family == "xmidi":
        # (its songs that play a note; ``tune_slots`` also when one: the mark "read")
        return _md.xmidi_tune_fields(path) or None
    return None


def _with_fields(track, fields: dict):
    """A copy of ``track`` (a model or a record dict) with ``fields`` set."""
    if isinstance(track, dict):
        return {**track, **fields}
    if hasattr(track, "model_copy"):
        return track.model_copy(update=fields)
    import copy
    out = copy.copy(track)
    for k, v in fields.items():
        setattr(out, k, v)
    return out


async def tune_list_backfill(track_id: str, track, path: "Path | None", ext: "str | None" = None):
    """Read the tune list of a record that has none yet from the local file
    ``path`` (see above), write it to the record (journaled) and return the
    track with it — unchanged when there is nothing to add.  HES / KSS: the
    probe starts in the background and this returns at once.  Never raises."""
    try:
        if track is None or path is None or _tune_count(track):
            return track
        if ext is None:
            ext = _render_ident(str(_tfield(track, "path") or path), track)[0]
        family = _tune_list_family(ext)
        if family is None or (family == "xmidi" and _tfield(track, "tune_slots") is not None):
            return track
        if family == "gme":
            return await _gme_backfill_tune_count(track_id, track, path)
        if family == "hes_kss":
            _start_hes_kss_tune_list(track_id, track, path)
            return track
        seen = (track_id, _tfield(track, "mtime"), _tfield(track, "file_size"), family)
        if seen in _TUNE_LIST_READ:
            return track
        try:
            fields = await asyncio.wait_for(
                asyncio.to_thread(_read_tune_list, family, Path(path)),
                timeout=30.0 if family == "xmidi" else 10.0)
        except asyncio.TimeoutError:
            # (not waited for again by every play of it: the start-up pass
            # reads it — ``repair.fill_tune_lengths``)
            log.debug("tune list read timed out for %s", track_id)
            fields = None
        if not fields:
            _TUNE_LIST_READ[seen] = True
            while len(_TUNE_LIST_READ) > 8192:
                _TUNE_LIST_READ.popitem(last=False)
            return track
        from soniqboom.core.store import get_store
        if family == "xmidi":
            await xmidi_list_found([(track_id, fields)])
        get_store().update_track_fields(track_id, fields)
        if family == "xmidi":
            xmidi_list_written(track_id, fields)
        return _with_fields(track, fields)
    except Exception:                                   # noqa: BLE001
        log.debug("tune list backfill skipped for %s", track_id, exc_info=True)
        return track


def _start_tune_list_backfill(track_id: str, track, path: Path, ext: str) -> None:
    """``tune_list_backfill`` in the background (a play: it never waits —
    but for an XMIDI file's songs, which its play reads first: ``xmidi_tunes``)."""
    family = _tune_list_family(ext)
    if track is None or _tune_count(track) or family in (None, "xmidi"):
        return
    if family == "hes_kss":
        _start_hes_kss_tune_list(track_id, track, path)   # (its own task)
        return
    if ((track_id, _tfield(track, "mtime"), _tfield(track, "file_size"), family)
            in _TUNE_LIST_READ):
        return                          # (read in this run: one tune — every Range request)
    if track_id in _TUNE_LIST_TASKS and not _TUNE_LIST_TASKS[track_id].done():
        return
    task = asyncio.ensure_future(tune_list_backfill(track_id, track, path, ext))
    _TUNE_LIST_TASKS[track_id] = task
    task.add_done_callback(lambda t, k=track_id: _TUNE_LIST_TASKS.pop(k, None)
                           if _TUNE_LIST_TASKS.get(k) is t else None)
    _bg_keep(task)


# HES and KSS files state no tune count: libgme gives a HES file — and a KSS
# without the KSSX header — 256 song slots, most of them silent or a sound
# effect.  Their tune list is found by playing each slot briefly (on play /
# Track Info only — an online collection's file is fetched for nothing
# else): kssrender's info mode for a KSS when it is installed (it plays the
# MSX FM chips libgme lacks; a song falling silent for 3 s stops there, so
# its "seconds" is the tune's played length), else libgme
# (``gme_render.tune_sounds``, the same test).  A slot that makes sound for
# at least ``silence.MIN_TUNE_SECONDS`` before 3 s of silence is a tune (a
# sound effect is not).  The record keeps the count
# (``subsongs``), the slot each tune plays (``tune_slots``), kssrender's lengths (``tune_lengths``) and its default tune
# (``default_subsong`` 0: the first slot that sounds).  Every tune index —
# the wire, the cache keys, the lengths — stays dense; only the renderer is
# handed the slot (``gme_slot``) — renders of the file made before the list
# (a bare play renders slot 0) are dropped when tune 0 isn't slot 0.  The
# slots are played ``_HES_KSS_SLOTS_PER_TURN`` per background-gate turn at
# ``PRIO_PROBE``, each tune's kssrender length in a turn of its own.
_HES_KSS_SLOTS = 256
_HES_KSS_PROBE_S = 30.0            # libgme: audio judged per slot
_HES_KSS_SLOTS_PER_TURN = 16       # slots looked at per background-gate turn (≲ 0.5 s)
_HES_KSS_MAX_LENGTHS = 64          # tunes whose length kssrender measures
_KSS_LOOK_S = 5                    # kssrender's quick look at a slot
_KSS_SILENT_TAIL_S = 3.0           # kssrender stops a song after 3 s of silence


def gme_slot(track_or_id, index: int) -> int:
    """The libgme / KSS song slot tune ``index`` of a HES / KSS file plays —
    its ``tune_slots`` entry, else the index itself.  O(1)."""
    t = track_or_id
    i = max(0, int(index or 0))
    if isinstance(t, str):
        try:
            from soniqboom.core.store import get_store
            t = get_store().get_track(t)
        except Exception:                               # noqa: BLE001 — never fails a render
            return i
    slots = _tfield(t, "tune_slots")
    if isinstance(slots, list) and i < len(slots) and isinstance(slots[i], int) \
            and not isinstance(slots[i], bool) and 0 <= slots[i] < _HES_KSS_SLOTS:
        return slots[i]
    return i


def _kss_slot_seconds(binary: str, path: Path, slot: int, cap: int, *,
                      quick: bool = False) -> "float | None":
    """kssrender's played length of KSS song ``slot`` (``-i``: the render's
    options, the cap ``cap``), or None when it can't tell; ``quick``: a look
    at a low rate and quality, no fade (does it sound?).  Blocking."""
    opts = (["-r", "8000", "-q", "0", "-f", "0"] if quick
            else ["-r", "44100", "-f", str(_KSS_FADE_MS)])
    try:
        r = forksafe.run([binary, "-i", "-s", str(slot), "-m", str(cap), *opts, str(path)],
                         capture_output=True, timeout=cap + 30)
    except Exception:                                   # noqa: BLE001
        return None
    m = re.search(rb"seconds=([0-9.]+)", r.stdout or b"")
    return float(m.group(1)) if r.returncode == 0 and m else None


async def _hes_kss_tune_list(track_id: str, track, path: Path) -> "dict | None":
    """Probe the song slots of the HES / KSS file ``path`` (see above) and
    return the fields to store — None when it can't be read or no slot
    sounds.  Under ``_bg_render_sem`` turns at ``PRIO_PROBE``."""
    from soniqboom.core import gme_render
    from soniqboom.core.silence import MIN_TUNE_SECONDS
    try:
        data = await asyncio.to_thread(Path(path).read_bytes)
    except OSError:
        return None
    count = await asyncio.to_thread(gme_render.track_count, data)
    count = max(1, min(int(count or _HES_KSS_SLOTS), _HES_KSS_SLOTS))
    kss = (_find_renderer(settings.kssrender_path, "kssrender")
           if Path(path).suffix.lower() == ".kss" else None)
    cap = max(5, min(int(settings.sid_default_duration), 3600))
    slots: list[int] = []
    for first in range(0, count, _HES_KSS_SLOTS_PER_TURN):
        async with _bg_render_sem.slot(PRIO_PROBE):
            for slot in range(first, min(count, first + _HES_KSS_SLOTS_PER_TURN)):
                if kss:
                    # (a quick look: 5 s at a low rate — a silent slot stops at 3 s)
                    secs = await asyncio.to_thread(_kss_slot_seconds, kss, Path(path), slot,
                                                   _KSS_LOOK_S, quick=True)
                    sounds = secs is not None and secs >= _KSS_SILENT_TAIL_S + MIN_TUNE_SECONDS
                else:
                    sounds = bool(await asyncio.to_thread(
                        gme_render.tune_sounds, data, slot, min_sound_s=MIN_TUNE_SECONDS,
                        silence_s=_KSS_SILENT_TAIL_S, max_seconds=_HES_KSS_PROBE_S))
                if sounds:
                    slots.append(slot)
    if not slots:
        return None
    lengths: list[float] = []
    if kss and len(slots) > 1:
        # Each tune's played length, as its render plays it (the same options).
        for slot in slots[:_HES_KSS_MAX_LENGTHS]:
            async with _bg_render_sem.slot(PRIO_PROBE):
                secs = await asyncio.to_thread(_kss_slot_seconds, kss, Path(path), slot, cap)
            if secs is None:
                lengths = []
                break
            # (a song that stopped: its sound, not the 3 s of silence after it)
            lengths.append(round(secs if secs >= cap - 0.05
                                 else max(MIN_TUNE_SECONDS, secs - _KSS_SILENT_TAIL_S), 2))
    fields: dict = {"default_subsong": 0}
    if len(slots) > 1:
        fields["subsongs"] = len(slots)
    fields["tune_slots"] = slots                 # (also the mark "probed")
    if lengths and len(slots) > 1:
        fields["tune_lengths"] = lengths + [0.0] * (len(slots) - len(lengths))
    return fields


async def purge_gme_renders(track_id: str) -> int:
    """Drop every libgme render of ``track_id`` (all its tunes), their
    per-voice VU sidecars and the Save audio stems made from them — what a
    remap of its song slots (``tune_slots``) made wrong.  (The Voices tab's
    mixer runs and jobs give way by themselves: they carry the slot they
    render, ``voices._gme_slot``.)  How many entries went."""
    from soniqboom.core.conversion_cache import purge_entries_for
    return (await purge_entries_for([track_id], "gme", sidecars=True)
            + await purge_entries_for([track_id], "stem"))


def _start_hes_kss_tune_list(track_id: str, track, path: Path) -> None:
    """``_hes_kss_tune_list`` in the background, once per file version in this
    run; its result is written to the record (journaled).  The bare play
    under way plays slot 0 meanwhile."""
    seen = (track_id, _tfield(track, "mtime"), _tfield(track, "file_size"), "hes_kss")
    if seen in _TUNE_LIST_READ or _tfield(track, "tune_slots") is not None:
        return
    if track_id in _TUNE_LIST_TASKS and not _TUNE_LIST_TASKS[track_id].done():
        return
    _TUNE_LIST_READ[seen] = True
    while len(_TUNE_LIST_READ) > 8192:
        _TUNE_LIST_READ.popitem(last=False)

    async def _run():
        try:
            fields = await _hes_kss_tune_list(track_id, track, path)
        except Exception:                               # noqa: BLE001
            log.debug("HES / KSS tune list failed for %s", track_id, exc_info=True)
            return
        if fields:
            from soniqboom.core.store import get_store
            slots = fields.get("tune_slots")
            remapped = bool(slots and slots[0] != 0)
            if remapped:
                rec = get_store().get_track(track_id) or {}
                if isinstance(rec.get("loudness"), dict):
                    fields["loudness"] = {k: v for k, v in rec["loudness"].items()
                                          if not (k.isdigit() and int(k) < len(slots)
                                                  and slots[int(k)] != int(k))} or None
            get_store().update_track_fields(track_id, fields)
            if remapped:
                # A render (and its measurement) made before the list — a bare
                # play renders slot 0 — is not tune 0's: dropped, once the
                # record names the slots (a render asked for from now on is
                # of the right one).
                with contextlib.suppress(Exception):
                    await purge_gme_renders(track_id)
            log.info("Tune list of %s: %d tune(s)%s", Path(path).name,
                     int(fields.get("subsongs") or 1),
                     f", slots {fields['tune_slots']}" if "tune_slots" in fields else "")
    task = asyncio.ensure_future(_run())
    _TUNE_LIST_TASKS[track_id] = task
    task.add_done_callback(lambda t, k=track_id: _TUNE_LIST_TASKS.pop(k, None)
                           if _TUNE_LIST_TASKS.get(k) is t else None)
    _bg_keep(task)


def sid_stereo(track) -> bool:
    """Does the C64 SID ``track`` render in stereo: a tune for two or three
    SID chips (its stored ``channels`` — the chip count the scan read from
    the PSID header, ``metadata.psid_chip_count``)?  sidplayfp plays such a
    tune in stereo; a single-chip tune stays mono, as before 2.3.0.  The
    stored field is the one source of the decision, so the cache key
    (``_sid_key_variant``) and the render always agree."""
    try:
        return int(getattr(track, "channels", 1) or 1) >= 2
    except (TypeError, ValueError):
        return False


def _sid_key_variant(track) -> "str | None":
    """The SID cache-key variant of ``track``: "st" for a stereo (2SID /
    3SID) render, else None (the key before 2.3.0)."""
    return "st" if track is not None and sid_stereo(track) else None


def sid_stereo_by_id(track_id: str) -> bool:
    """``sid_stereo`` of the stored track ``track_id`` (False when unknown) —
    for the cast paths that hold only the id."""
    try:
        from soniqboom.core.store import get_store
        t = get_store().get_track(track_id)
    except Exception:                                   # noqa: BLE001
        return False
    return t is not None and sid_stereo(t)


def sid_chips(track) -> int:
    """SID chips of ``track`` (1..3) — its stored ``channels``."""
    try:
        return max(1, min(3, int(getattr(track, "channels", 1) or 1)))
    except (TypeError, ValueError):
        return 1


def _sid_channels(stereo: bool) -> int:
    """Channels of a SID render: 2 for a stereo (multi-chip) tune, else
    ``_SID_WAV_CHANNELS`` (mono)."""
    return 2 if stereo else _SID_WAV_CHANNELS


_SIDLITE_OK: "dict[str, bool]" = {}


def sidlite_ok(binary: str) -> bool:
    """Does ``binary`` (sidplayfp) render with its light sidlite engine — for
    the voice-isolation passes that are only seen (``_sid_render_cmd``
    ``light``)?  A one-second render of a made one-voice tune, once per
    binary (cached): a build without sidlite (an older sidplayfp, a Debian
    package) answers False, and those passes stay on reSIDfp.  Blocking."""
    if binary in _SIDLITE_OK:
        return _SIDLITE_OK[binary]
    ok = _sid_probe_render(binary, "--sidlite", prefix="sidlite-")
    _SIDLITE_OK[binary] = ok
    log.info("sidplayfp %s: the per-voice passes use %s", binary,
             "sidlite" if ok else "reSIDfp (no sidlite)")
    return ok


def _sid_probe_render(binary: str, *flags: str, prefix: str) -> bool:
    """Does ``binary`` (sidplayfp) render a made one-voice tune for a second
    with ``flags``?  Blocking."""
    import struct
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=_rtmp()))
    try:
        code = bytes([0xA9, 0x0F, 0x8D, 0x18, 0xD4, 0xA9, 0x1D, 0x8D, 0x01, 0xD4,
                      0xA9, 0xF0, 0x8D, 0x06, 0xD4, 0xA9, 0x11, 0x8D, 0x04, 0xD4, 0x60, 0x60])
        h = bytearray(0x7C)
        h[0:4] = b"PSID"
        struct.pack_into(">HHHHHHHI", h, 4, 2, 0x7C, 0, 0x1000, 0x1000 + len(code) - 1, 1, 1, 0)
        sid = work / "probe.sid"
        sid.write_bytes(bytes(h) + struct.pack("<H", 0x1000) + code)
        out = work / "probe.wav"
        r = forksafe.run([binary, *flags, "-t1", f"-f{_SID_WAV_RATE}", "-m",
                          f"-w{out}", str(sid)], capture_output=True, timeout=15)
        return r.returncode == 0 and _render_has_audio(out) and out.stat().st_size > 44 + 4410
    except Exception:                                   # noqa: BLE001
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)


_SID_DELAY_OK: "dict[str, bool]" = {}
_SID_DELAY_FAILED: "dict[str, float]" = {}  # binary → when its probe couldn't render (monotonic)
_SID_DELAY_RETRY_S = 600.0                  # … asked again after this long
_SID_DELAY_WAIT_S = 2.0                     # renders wait this long at most for a probe, from its start
_SID_DELAY_PROBES: "dict[str, tuple[threading.Event, float]]" = {}   # probes running: (set when
                                            # they end, started — monotonic)
_SID_DELAY_LOCK = threading.Lock()


def _sid_delay_known(binary: str) -> bool:
    """Is there an answer for ``binary`` now: a probe's, or a failed probe
    not yet ``_SID_DELAY_RETRY_S`` old?"""
    if binary in _SID_DELAY_OK:
        return True
    failed = _SID_DELAY_FAILED.get(binary)
    return failed is not None and time.monotonic() - failed < _SID_DELAY_RETRY_S


def _sid_delay_probe_event(binary: str) -> "tuple[threading.Event, float, bool]":
    """The Event and start time of ``binary``'s probe in progress, or a new
    one (True: the caller runs the probe, ``_sid_delay_probe``)."""
    with _SID_DELAY_LOCK:
        got = _SID_DELAY_PROBES.get(binary)
        if got is not None:
            return got[0], got[1], False
        ev, started = threading.Event(), time.monotonic()
        _SID_DELAY_PROBES[binary] = (ev, started)
        return ev, started, True


def _sid_delay_probe(binary: str, ev: "threading.Event") -> bool:
    try:
        ok = _sid_probe_render(binary, "--delay=0", prefix="siddelay-")
        if not ok and not _sid_probe_render(binary, prefix="siddelay-"):
            _SID_DELAY_FAILED[binary] = time.monotonic()
            log.info("sidplayfp %s: the power-on delay probe could not render — asked again "
                     "in %d minutes", binary, int(_SID_DELAY_RETRY_S // 60))
            return False
        _SID_DELAY_FAILED.pop(binary, None)
        _SID_DELAY_OK[binary] = ok
        log.info("sidplayfp %s: renders %s", binary,
                 "with a fixed power-on delay" if ok else "with sidplayfp's random power-on delay")
        return ok
    finally:
        with _SID_DELAY_LOCK:
            got = _SID_DELAY_PROBES.get(binary)
            if got is not None and got[0] is ev:
                _SID_DELAY_PROBES.pop(binary, None)
        ev.set()


def sid_delay_ok(binary: str) -> bool:
    """Does ``binary`` (sidplayfp) take ``--delay=<cycles>``, a fixed C64
    power-on delay?  Without it sidplayfp waits a RANDOM number of cycles
    (0–8191) before the tune: each render of a tune then sits up to ~8 ms
    from the last, and a Mute / Solo mix (sidmix, ``api/voices.py``, always
    ``--delay=0``) from the saved render it replaces.  Probed once per
    binary (the server's start, ``main``; ``_sid_render_cmd`` starts one for
    a binary it hasn't seen — a path set in Settings — ``_sid_delay_soon``);
    ``_sid_render_cmd`` passes ``--delay=0`` only once the probe said yes.
    A "no" is kept only when the binary renders without the flag; a probe
    that couldn't render at all answers "no" for ``_SID_DELAY_RETRY_S``,
    then the binary is probed again.  One probe per binary at a time (a
    second caller waits for it).  Blocking (a 1 s render, ~0.2 s)."""
    if binary in _SID_DELAY_OK:
        return _SID_DELAY_OK[binary]
    if _sid_delay_known(binary):
        return False
    ev, _started, mine = _sid_delay_probe_event(binary)
    if not mine:
        ev.wait(40.0)                   # (the probe's two renders: 15 s each at most)
        return _SID_DELAY_OK.get(binary, False)
    return _sid_delay_probe(binary, ev)


def _sid_delay_soon(binary: str) -> None:
    """``_sid_render_cmd``'s probe of a binary without an answer (it runs on
    the event loop): in a thread, waited for until ``_SID_DELAY_WAIT_S``
    after the probe STARTED — a sidplayfp that answers (~0.2 s) has its
    first render with the fixed delay; one that hangs or fails holds the
    loop that long in all, once per ``_SID_DELAY_RETRY_S`` (a render asked
    while the probe runs on past that — the 3–9 per-voice passes of one
    tune — doesn't wait again).  A render made before the answer has
    sidplayfp's random power-on delay (DEVELOPER-REFERENCE)."""
    if _sid_delay_known(binary):
        return
    ev, started, mine = _sid_delay_probe_event(binary)
    if mine:
        threading.Thread(target=_sid_delay_probe, args=(binary, ev), daemon=True,
                         name="sid-delay-probe").start()
    left = started + _SID_DELAY_WAIT_S - time.monotonic()
    if left > 0:
        ev.wait(left)


def _sid_render_cmd(binary: str, path: Path, subsong: int, dur: int, out_wav: str,
                    mute: "tuple[int, ...]" = (), start: int = 1,
                    stereo: bool = False, isolate: "bool | None" = None,
                    light: bool = False) -> list[str]:
    """Build the sidplayfp argv shared by the blocking and progressive renders,
    so the two paths never drift on chip-model / filter / digiboost flags.

    ``subsong`` is the wire index and ``start`` the file's 1-based start song
    (``sid_wire_tune``); sidplayfp's ``-o<num>`` is the 1-based tune.  Wire 0
    passes no flag: sidplayfp then plays the tune's own start song (PSID
    header).

    ``mute`` is a tuple of 1-indexed voices to silence via ``-u<n>`` — used by
    the per-voice VU pass (sid_vu) to isolate one voice per render, and by
    the voice mixer (api/voices.py) to play the tune with voices muted.
    ``isolate`` (default: any ``mute``) marks a per-voice isolation pass —
    always mono, no fade; ``isolate=False`` keeps the reference render's
    channels (``stereo``) and fade with voices muted (the mixer's mix, so an
    all-voices-on mix is the reference render's command).

    ``light`` (an isolation pass only — ``sidlite_ok``): sidplayfp's light
    sidlite engine instead of reSIDfp.  Those passes are only ever SEEN — the
    per-voice meter and the Voices tab's scopes — never heard, and sidlite
    renders them ~11x faster, so a 2SID / 3SID tune's 6 / 9 passes take
    seconds; everything heard (playback, the mixer's Mute / Solo mix) stays on
    reSIDfp.

    SID chip-model / filter overrides (settings; defaults = no flags, i.e.
    sidplayfp honours the tune's own PSID header).  Flags verified against
    sidplayfp --help: -m<o|n>[f], -nf, --fcurve=<num>, --digiboost, -u<n> mute
    voice; no space between a short flag and its value."""
    if isolate is None:
        isolate = bool(mute)
    cmd = [binary]
    if binary not in _SID_DELAY_OK and "sidmix" not in Path(binary).name:
        _sid_delay_soon(binary)         # (once per binary; sidmix: always --delay=0 itself)
    if _SID_DELAY_OK.get(binary):
        # (the same start every render: a render of a tune, its per-voice
        # passes and a Mute / Solo mix line up sample for sample — sid_delay_ok)
        cmd.append("--delay=0")
    if light and isolate:
        cmd.append("--sidlite")
    if subsong > 0:
        cmd.append(f"-o{sid_wire_tune(subsong, start)}")
    for _v in mute:
        cmd.append(f"-u{int(_v)}")
    _model = (settings.sid_model or "auto").lower()
    if _model in ("6581", "8580"):
        _mflag = "-mo" if _model == "6581" else "-mn"
        if settings.sid_model_force:
            _mflag += "f"
        cmd.append(_mflag)
    if not settings.sid_filter:
        cmd.append("-nf")
    _curve = float(getattr(settings, "sid_filter_curve", -1.0))
    if 0.0 <= _curve <= 1.0:
        cmd.append(f"--fcurve={_curve:g}")
    if settings.sid_digiboost:
        cmd.append("--digiboost")
    # Pin the output rate: sidplayfp's default changed (44100 → 48000 in newer
    # builds), and the progressive path synthesizes its WAV header from
    # ``_SID_WAV_RATE`` before the file exists — a mismatch plays at the wrong pitch.
    cmd.append(f"-f{_SID_WAV_RATE}")
    # …and the channels: a tune for two or three SID chips (``stereo`` —
    # ``sid_stereo``, known before the render starts, so the progressive
    # stream's header can say it) is forced to stereo, every other tune to
    # mono (``_SID_WAV_CHANNELS``) — a per-voice isolation pass (``isolate``)
    # always mono.
    cmd.append("-s" if stereo and not isolate else "-m")
    # A fade over the end of the length (``render_options.sid_fade_s``):
    # sidplayfp's "-fob", within the length — HVSC's length stays the length.
    _fade = _render_options.sid_fade_s()
    if _fade > 0 and not isolate:
        cmd.append(f"-fob{_fade:g}")
    cmd.extend([f"-t{int(dur)}", f"-w{out_wav}", str(path)])
    return cmd


async def _render_sid(path: Path, subsong: int = 0, duration: int | None = None,
                      stereo: bool = False) -> Path:
    """Render SID file to a temp WAV via sidplayfp and return the path.

    ``duration`` overrides the default — HVSC supplies the actual
    per-tune length (often shorter than the 5 min default), so without
    this override every SID would render to the safety-cap duration.
    Falls back to ``settings.sid_default_duration`` when HVSC has no
    entry for the file.  ``stereo``: a multi-chip tune (``sid_stereo``),
    rendered in stereo."""
    binary = _find_renderer(settings.sidplayfp_path, "sidplayfp")
    if not binary:
        raise HTTPException(501, "sidplayfp not installed")

    dur = int(duration if duration is not None else settings.sid_default_duration)
    # Bound concurrent blocking renders (see _sid_blocking_sem).  Create the
    # temp INSIDE the semaphore so a CancelledError while WAITING to acquire
    # (all slots busy, client hangs up) can't leak a 0-byte temp — nothing is
    # created until we hold a permit.
    start = await _psid_start_song(path) if subsong > 0 else 1
    async with _sid_blocking_sem():
        tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp_wav.close()
        cmd = _sid_render_cmd(binary, path, subsong, dur, tmp_wav.name, start=start,
                              stereo=stereo)
        try:
            await _await_renderer(cmd, Path(tmp_wav.name), timeout=dur + 30, kind="SID")
            # Exactly ``dur`` seconds, like a progressive render of the tune
            # (``_normalize_sid_wav``): one size per cache key, whichever
            # path rendered it — what HEAD and a progressive answer promise.
            ch = _sid_channels(stereo)
            await asyncio.to_thread(
                _normalize_sid_wav, Path(tmp_wav.name),
                dur * _SID_WAV_RATE * ch * (_SID_WAV_BITS // 8), ch)
        except BaseException:
            # Also when cancelled while still waiting for a render slot (a
            # retired prewarm): the temp exists before the renderer does.
            Path(tmp_wav.name).unlink(missing_ok=True)
            raise
    return Path(tmp_wav.name)


# ── SID per-voice VU (retro 3-voice meter, DeepSID-style) ────────────────────
# The meter is built from 3 extra "isolation" renders (one per SID voice, the
# other two muted).  That's ~3× a SID render, so it runs ONCE per tune in the
# background, best-effort, capped + semaphore-bounded, and the result is cached
# forever as a ``.vu`` sidecar next to the audio WAV — the same VUMR format the
# tracker/uade meters use, so the frontend needs no changes.
_SID_VU_MAX_DURATION = 600          # don't spend 3× on very long tunes
_SID_VU_INFLIGHT: set = set()       # full_keys queued or generating (deduped)
# One tune's VU gen at a time — each runs its 3 isolation passes concurrently, each
# behind the background gate at PRIO_VU (``_sid_vu_pass``, GitHub #32): at most
# ``_RENDER_SLOTS - 1`` background renders in all, playback keeps one slot, the
# next-track prewarm goes first.  More tunes queue behind it (bounded by
# _SID_VU_MAX_QUEUED).
_SID_VU_SEM = asyncio.Semaphore(1)
_SID_VU_MAX_QUEUED = 8              # bound the TOTAL backlog — a burst of many
                                    # distinct SIDs can't pile up unbounded VU
                                    # work; skipped tunes generate on a later play
# Client-VU offload: a browser plays a SID, renders its per-voice VU with the
# libsidplayfp+reSIDfp WASM core, and POSTs it to /api/tracks/{id}/vu.  The VU
# sidecar is consumed ONLY by the browser meter, so we hold the server's own
# 3-pass render for this grace window to let a capable client upload first
# (true offload).  If no upload lands (cast/Subsonic play, or a WASM-incapable
# browser), the server renders as the fallback.  The client upload and this
# render both short-circuit on the ".vu exists" check, so whoever finishes
# first wins and the other skips.  0 disables the delay (always render at once).
#
# 8s, not 30s: the grace window is a BET that a browser uploads first, and only
# Blink can win it.  Measured on the same 92s tune: Chromium finishes its WASM
# render in 8.2s (~13x realtime) and uploads; Firefox manages 900 of 2760 frames
# in 22s (~1.4x realtime) and would need ~67s — so on Gecko the server sat idle
# for 30s waiting for an upload that never came, then took ~23s more to render,
# leaving the listener on the FFT fallback for ~84s (measured: WAV cached 21:16,
# sidecar written 21:17:24).  8s still lets a fast client win the race while
# bounding the worst case to roughly the render itself.
#
# Known, accepted race: on tunes ≥ ~90 s even Blink needs longer than 8 s, so
# the server may start (and complete) a redundant 3-pass render alongside the
# client's upload.  Deliberate: a short flat grace optimises for the clients
# that can't upload at all (Gecko), where every extra grace-second is an extra
# second of FFT fallback; the loser of the race only wastes CPU, never
# correctness (the worker skips the write when a sidecar landed mid-render).
_SID_VU_SERVER_DELAY = 8.0


async def _sid_vu_pass(cmd: list[str], tmp: Path, dur: int) -> None:
    """One voice-isolation render of the SID VU pass, behind the background
    priority gate at ``PRIO_VU`` like the Amiga per-voice pass (GitHub #32):
    cosmetic work counts toward the background cap (a render slot always
    left for playback) and yields to the next-track prewarm.  With one
    background slot (2 render slots) the three passes run one by one."""
    async with _bg_render_sem.slot(PRIO_VU):
        await _await_renderer(cmd, tmp, timeout=dur + 30, kind="SID-VU")


async def _sid_vu_worker(full_key: str, cached_wav: Path, sid_path: Path,
                         subsong: int, dur: int, chips: int = 1) -> None:
    """Render the voice-isolation passes (3 per SID chip — ``chips``, 2 / 3
    for a multi-SID tune) and write the per-voice VUMR sidecar next to
    ``cached_wav``.  Best-effort — any failure leaves the FFT fallback."""
    from soniqboom.core import sid_vu, openmpt_vu
    binary = _find_renderer(settings.sidplayfp_path, "sidplayfp")
    tmps: list[Path] = []
    no_result = False                   # (the pass ran and wrote nothing: say so — _SID_VU_NO_RESULT)
    try:
        if not binary:
            return
        async with _SID_VU_SEM:
            # Re-check under the semaphore — another play may have finished it
            # while we queued.
            if cached_wav.with_suffix(".vu").exists():
                return
            # The voice-isolation renders (one per voice, 3 per SID chip) are the
            # Voices tab's scope renders: shared with it (``voices.sid_voice_renders``
            # — joined when the tab started them, started here for the tab to
            # find), so a listener watching the scopes doesn't run them twice
            # and the scopes show from the meter's renders.
            from soniqboom.api import voices as _voices
            from types import SimpleNamespace
            track_id = full_key.split("__sub", 1)[0]
            shared = await _voices.sid_voice_renders(
                SimpleNamespace(channels=chips, format="SID"), track_id, subsong, sid_path, dur)
            if shared is not None:
                try:
                    result = await asyncio.to_thread(
                        sid_vu.build_vu, [f[0] for f in shared.files], float(dur))
                finally:
                    shared.pins -= 1
            else:
                # (no shared renders for this length: renders of its own)
                # Run the voice-isolation renders concurrently when the background
                # gate has the slots (total gen time ~one render, not three — a 6-min
                # tune drops from ~68 s to ~23 s); each takes a PRIO_VU background
                # slot, so they never hold the slot playback needs (GitHub #32).
                voice_wavs: list[Path] = []
                render_coros = []
                start = await _psid_start_song(sid_path) if subsong > 0 else 1
                light = await asyncio.to_thread(sidlite_ok, binary)   # (only seen, never heard)
                for mute in sid_vu.voice_mutes(chips):
                    tf = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", prefix="sidvu-",
                                                     delete=False)
                    tf.close()
                    tp = Path(tf.name)
                    tmps.append(tp)
                    cmd = _sid_render_cmd(binary, sid_path, subsong, dur, tf.name, mute=mute,
                                          start=start, light=light)
                    render_coros.append(_sid_vu_pass(cmd, tp, dur))
                    voice_wavs.append(tp)
                await asyncio.gather(*render_coros)
                result = await asyncio.to_thread(sid_vu.build_vu, voice_wavs, float(dur))
            if result is not None:
                vu_path = cached_wav.with_suffix(".vu")
                # A client upload may have landed while our 3 passes rendered
                # (on tunes ≥ ~90 s a fast Blink client finishes AFTER the 8 s
                # grace, so both sides race deliberately — see
                # _SID_VU_SERVER_DELAY).  Client and server sidecars are
                # equivalent (0.97-1.0 measured correlation), so keep theirs
                # rather than overwrite.
                if vu_path.exists():
                    return
                # The shard dir may not exist: the sidecar can now be written
                # for a SID whose audio was never cached (see
                # ``ensure_sid_vu_sidecar``), so nothing else has created it.
                vu_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(openmpt_vu.write_sidecar, vu_path, result)
                _SID_VU_NO_RESULT.pop(full_key, None)
                log.info("SID VU: wrote %d-voice sidecar for %s",
                         result.channels, cached_wav.name)
            else:
                no_result = True        # (every voice silent, or the renders unreadable)
    except Exception:
        no_result = True
        log.debug("SID VU pass failed for %s", sid_path, exc_info=True)
    finally:
        if no_result:
            _note_sid_vu_no_result(full_key)
        for tp in tmps:
            try:
                tp.unlink(missing_ok=True)
            except OSError:
                pass
        _SID_VU_INFLIGHT.discard(full_key)


def _spawn_sid_vu(full_key: str, cached_wav: Path, sid_path: Path,
                  subsong: int, dur: int, chips: int = 1) -> None:
    """Dedup + cap + fire-and-forget the 3-pass VU generation, writing the
    sidecar beside ``cached_wav``.

    ``cached_wav`` is only an ANCHOR for the sidecar's name — the render reads
    the source ``sid_path``, so the WAV need not exist (``ensure_sid_vu_sidecar``
    passes the cache key's would-be path for a SID whose audio isn't cached).
    No-op if too long, already present, or in flight — and for a share link's
    visitor (``_SHARE_PLAYER``: its player has no meter)."""
    if dur <= 0 or dur > _SID_VU_MAX_DURATION or _SHARE_PLAYER.get():
        return
    if full_key in _SID_VU_INFLIGHT or _sid_vu_no_result(full_key):
        return
    if len(_SID_VU_INFLIGHT) >= _SID_VU_MAX_QUEUED:
        return                                  # backlog full — retry on a later play
    if cached_wav.with_suffix(".vu").exists():
        return
    _SID_VU_INFLIGHT.add(full_key)
    task = asyncio.create_task(
        _sid_vu_worker_delayed(full_key, cached_wav, sid_path, subsong, dur, chips),
        name=f"sid_vu[{full_key}]",
    )
    _SID_PROG_FINALISERS.add(task)              # strong ref; reuse the ref set
    task.add_done_callback(_SID_PROG_FINALISERS.discard)


async def _sid_vu_worker_delayed(full_key: str, cached_wav: Path, sid_path: Path,
                                 subsong: int, dur: int, chips: int = 1) -> None:
    """Hold ``_SID_VU_SERVER_DELAY`` seconds so a browser client can upload its
    WASM-rendered sidecar first (offload), then generate server-side only if the
    ``.vu`` still doesn't exist.  A 2SID / 3SID tune (``chips`` ≥ 2) starts at
    once: the browser's core renders one chip, and its upload is refused.  Owns the inflight-slot release for the skip
    path; ``_sid_vu_worker`` releases it for the render path (both idempotent)."""
    try:
        # (a tune for two or three SID chips: the browser's WASM core renders
        # one chip — its meter comes from this pass alone, so it starts at once)
        if _SID_VU_SERVER_DELAY > 0 and chips < 2:
            await asyncio.sleep(_SID_VU_SERVER_DELAY)
        if cached_wav.with_suffix(".vu").exists():
            return                              # client (or a prior play) won — skip the render
        await _sid_vu_worker(full_key, cached_wav, sid_path, subsong, dur, chips)
    finally:
        _SID_VU_INFLIGHT.discard(full_key)      # idempotent; covers the skip/sleep-cancel paths


def ensure_sid_vu_sidecar(track_id: str, sid_path: Path, subsong: int, dur: int,
                          chips: int = 1) -> None:
    """Fire-and-forget: ensure a per-voice VU sidecar exists for a SID.

    The VU pass renders the 3 voice-isolation passes from the SOURCE ``.sid``;
    the cached WAV was only ever used to derive the sidecar's NAME.  So resolve
    that name from the cache key directly and spawn regardless of whether the
    audio is cached.

    This used to bail out ("audio not cached yet — skip") on exactly the COLD
    play that needs the meter most, deferring it to a later play.  Combined with
    the progressive finaliser discarding the render whenever a listener skips
    away mid-tune (so no WAV is ever committed, and the "later play" is another
    cold play), that made the sidecar unreachable indefinitely — a permanent FFT
    fallback.  Writing it from the source breaks that loop: the meter is ready
    for the rest of THIS play and instant on every later one, cached or not.

    Safe to call from every SID play path — dedups on the cache key and
    short-circuits once the sidecar exists.
    """
    if dur <= 0 or dur > _SID_VU_MAX_DURATION:
        return
    from soniqboom.core.conversion_cache import _cache_key, _cache_path
    full_key = _cache_key(track_id, "sid", subsong, duration=dur,
                          variant="st" if chips >= 2 else None)
    # The would-be WAV path: _spawn_sid_vu only reads ``.with_suffix(".vu")``
    # off it, so it need not exist.
    _spawn_sid_vu(full_key, _cache_path(full_key, "sid"), sid_path, subsong, dur, chips)


# A SID render key whose per-voice pass ran and wrote no sidecar (every voice
# silent — a digi-only tune —, or the renders failed) → when.  Its meter isn't
# coming: GET /vu says so (``sid_vu_unavailable_reason`` → "skipped", the
# player stops asking) and no play or ask starts the pass again for an hour —
# a 3SID tune's is 9 full renders.
_SID_VU_NO_RESULT: "dict[str, float]" = {}
_SID_VU_NO_RESULT_TTL = 3600.0
_SID_VU_NO_RESULT_MAX = 512


def _note_sid_vu_no_result(full_key: str) -> None:
    now = time.monotonic()
    for k in [k for k, t in _SID_VU_NO_RESULT.items() if now - t > _SID_VU_NO_RESULT_TTL]:
        _SID_VU_NO_RESULT.pop(k, None)
    while len(_SID_VU_NO_RESULT) >= _SID_VU_NO_RESULT_MAX:
        _SID_VU_NO_RESULT.pop(next(iter(_SID_VU_NO_RESULT)))
    _SID_VU_NO_RESULT[full_key] = now


def _sid_vu_no_result(full_key: str) -> bool:
    t = _SID_VU_NO_RESULT.get(full_key)
    return t is not None and time.monotonic() - t < _SID_VU_NO_RESULT_TTL


def sid_vu_unavailable_reason(track_id: str, subsong: int) -> "str | None":
    """Why the SID tune this server is playing gets no per-voice meter
    ("skipped": its pass ran without a result, or it is longer than the pass
    takes — ``_SID_VU_MAX_DURATION``), or None (one may come)."""
    from soniqboom.api import voices as _voices
    src = _voices._SOURCES.get((track_id, int(subsong)))
    if not src or src.get("family") != "sid":
        return None
    if int(src.get("duration") or 0) > _SID_VU_MAX_DURATION:
        return "skipped"
    return "skipped" if _sid_vu_no_result(str(src.get("cache_key") or "")) else None


def forget_sid_vu_no_result(track_id: str) -> None:
    """A changed file (the scanner): its tunes' passes may run again."""
    for k in [k for k in _SID_VU_NO_RESULT if k.startswith(f"{track_id}__")]:
        _SID_VU_NO_RESULT.pop(k, None)


def request_sid_vu(track, track_id: str, subsong: int) -> None:
    """``ensure_sid_vu_sidecar`` for the SID tune this server is playing
    (GET /vu on a miss): from the source and length its play rendered
    (``voices.note_voice_source``).  Nothing when it isn't being played, or
    when its pass already ran without a result (``_SID_VU_NO_RESULT``)."""
    try:
        from soniqboom.api import voices as _voices
        src = _voices._SOURCES.get((track_id, int(subsong)))
        if not src or src.get("family") != "sid" or not src.get("duration"):
            return
        if _sid_vu_no_result(str(src.get("cache_key") or "")):
            return
        ensure_sid_vu_sidecar(track_id, Path(src["src"]), int(subsong),
                              int(src["duration"]), chips=sid_chips(track))
    except Exception:                                   # noqa: BLE001
        log.debug("request_sid_vu failed for %s", track_id, exc_info=True)


async def _sid_prewarm_render(full_key: str, path: Path, subsong: int, dur: int,
                             stereo: bool = False) -> Path:
    """``_render_sid`` for a prewarm, registered in ``_SID_PREWARM_RENDERS``
    while it runs so a play of the same tune can retire it.  Ends as retired
    (cancelled) at once when a progressive play of the tune was admitted
    first — the check and the registration are one synchronous step, and so
    are that play's admission and its retire, so one of them always sees the
    other."""
    prog = _SID_PROG_DONE.get(full_key)
    if prog is not None and not prog.is_set():
        raise asyncio.CancelledError()
    me = asyncio.current_task()
    if me is not None:
        _SID_PREWARM_RENDERS[full_key] = me
    try:
        return await _render_sid(path, subsong=subsong, duration=dur, stereo=stereo)
    finally:
        if me is not None and _SID_PREWARM_RENDERS.get(full_key) is me:
            _SID_PREWARM_RENDERS.pop(full_key, None)


async def _retire_sid_prewarm(full_key: str) -> bool:
    """Stop a prewarm's blocking render of ``full_key`` because a listener is
    about to play the tune progressively (audio in ~0.2 s instead of waiting
    for the prewarm's whole render).  Cancelling its task kills its sidplayfp
    and drops its temp (``_await_renderer``); we wait for that, so at most one
    render of the tune is ever running.  True when one was retired."""
    task = _SID_PREWARM_RENDERS.pop(full_key, None)
    if task is None or task.done():
        return False
    task.cancel()
    with contextlib.suppress(BaseException):
        await asyncio.wait({task}, timeout=5.0)
    log.info("progressive SID: retired the prewarm render of %s for a play", full_key)
    return True


async def _progressive_render_silent(key: str, format_type: str, wav: Path) -> bool:
    """For a render that was streamed while it ran (judged only now): True —
    having dropped the file and recorded the failure, so ``/render-status``
    says why and the next play renders blocking and gets the 422 — when it is
    silent (``conversion_cache.refuse_silent``)."""
    from soniqboom.core.conversion_cache import refuse_silent, note_render_failure
    try:
        await refuse_silent(key, format_type, wav)
    except HTTPException as exc:
        note_render_failure(key, exc.status_code, exc.detail)
        return True
    return False


async def _await_sid_audible(proc, tmp: Path, *,
                             first_byte_timeout: "float | None" = None,
                             audible_timeout: "float | None" = None,
                             hard_timeout: "float | None" = None,
                             channels: int = _SID_WAV_CHANNELS) -> str:
    """Wait for sidplayfp's first AUDIBLE PCM in ``tmp`` (``core.silence``)
    before a progressive SID answers — a tune that plays only silence must
    reach the player as the cache's 422, not as minutes of streamed silence,
    and an immediate render failure (bad tune, missing ROM) as a real error:

      "audible" — sound is in: stream;
      "stream"  — only with a timeout given (our web UI): the render is alive
                  but nothing audible after ``audible_timeout`` s (a long
                  silent intro — sidplayfp renders ~15x realtime, so that is
                  minutes of tune), or no byte at all after
                  ``first_byte_timeout`` s (the generator's idle timeout
                  handles a stuck render): stream anyway;
      "failed"  — exited without PCM, or with an error, or still alive after
                  ``hard_timeout`` s: the caller falls back to the blocking
                  render, which surfaces the error;
      "silent"  — exited cleanly having rendered only silence.
    Without timeouts (every other client) the answer waits for sound or the
    end of the render: "stream" never comes."""
    meter = _AudibilityMeter(channels, _SID_WAV_RATE)
    st = {"fd": -1, "pos": _WAV_HEADER_LEN, "closed": False}
    read_lock = threading.Lock()         # see ``_tail_render``'s step lock

    def _read() -> bool:
        with read_lock:
            return False if st["closed"] else _read_locked()

    def _read_locked() -> bool:
        # Worker thread: judge the PCM that is new since the last look.
        if st["fd"] < 0:
            try:
                st["fd"] = os.open(str(tmp), os.O_RDONLY)
            except OSError:
                return False
        size = os.fstat(st["fd"]).st_size
        while st["pos"] < size:
            buf = os.pread(st["fd"], min(size - st["pos"], 1 << 20), st["pos"])
            if not buf:
                break
            st["pos"] += len(buf)
            if meter.feed(buf):
                return True
        return False

    t0 = time.monotonic()
    try:
        while True:
            exited = proc.returncode is not None
            if await asyncio.to_thread(_read):
                return "audible"
            if exited:
                if st["pos"] <= _WAV_HEADER_LEN or proc.returncode != 0:
                    return "failed"
                return "silent"
            waited = time.monotonic() - t0
            if (audible_timeout is not None and waited >= audible_timeout) or (
                    first_byte_timeout is not None and st["pos"] <= _WAV_HEADER_LEN
                    and waited >= first_byte_timeout):
                return "stream"
            if hard_timeout is not None and waited >= hard_timeout:
                return "failed"
            await asyncio.sleep(_TAIL_POLL_S)
    finally:
        with read_lock:
            st["closed"] = True
            if st["fd"] >= 0:
                os.close(st["fd"])
                st["fd"] = -1


def _normalize_sid_wav(path: Path, data_bytes: int,
                       channels: int = _SID_WAV_CHANNELS) -> None:
    """Make a finished sidplayfp WAV exactly the resource the progressive
    stream and HEAD promise: ``data_bytes`` of PCM under the synthesized
    header.  sidplayfp renders a few milliseconds past ``-t``; within a
    second either way the tail is cut / padded with silence, a bigger
    difference (or a layout that isn't sidplayfp's 44-byte 16-bit header
    with ``channels`` — mono, or stereo for a multi-chip tune) is left
    alone.  Blocking."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            head = fh.read(_WAV_HEADER_LEN)
    except OSError:
        return
    lay = _tail_fmt(head)
    if (lay is None or lay[1] != _WAV_HEADER_LEN or lay[0]["tag"] != 1
            or lay[0]["bits"] != _SID_WAV_BITS or lay[0]["channels"] != channels
            or lay[0]["rate"] != _SID_WAV_RATE):
        return
    pcm = size - _WAV_HEADER_LEN
    one_sec = _SID_WAV_RATE * channels * (_SID_WAV_BITS // 8)
    if abs(pcm - data_bytes) > one_sec:
        return
    want = _synth_wav_header(_SID_WAV_RATE, channels, _SID_WAV_BITS, data_bytes)
    if pcm == data_bytes and head == want:
        return
    try:
        with open(path, "r+b") as fh:
            if pcm > data_bytes:
                fh.truncate(_WAV_HEADER_LEN + data_bytes)
            elif pcm < data_bytes:
                fh.seek(_WAV_HEADER_LEN + pcm)
                fh.write(b"\x00" * (data_bytes - pcm))
            fh.seek(0)
            fh.write(want)
    except OSError:
        pass


def _parse_audio_range(range_header: "str | None", total: int):
    """A ``Range: bytes=…`` header against a known ``total`` size, for the
    responders that answer one range at most (growing files, progressive
    SID, a WAV from an offset, far seeks).  Returns ``(start, end_exclusive,
    is_range)``:
      • no header, one to ignore (another unit, an invalid range-spec — RFC
        9110 §14.2) or several ranges that don't coalesce into one →
        ``(0, total, False)`` (the whole: 200);
      • one satisfiable range (a suffix ``bytes=-N`` is the last N bytes, an
        end past the size is clamped) → ``(start, end_exclusive, True)`` (206);
      • nothing satisfiable (a start at or past the end, ``bytes=-0``) →
        ``None`` (the caller answers 416 with ``bytes */total``).
    Same reading as ``_byte_range_set``, which ``_range_file_response`` uses."""
    rs = _byte_range_set(range_header, total)
    if rs is None:
        return (0, total, False)
    if rs == "unsatisfiable":
        return None
    if len(rs) > 1:
        return (0, total, False)
    return (rs[0][0], rs[0][1], True)


def _request_audio_range(request, total: int):
    """``_parse_audio_range`` of a request's Range header — the whole
    representation (``(0, total, False)``) when it carries an ``If-Range``:
    these answers (a growing file, a progressive SID, a WAV from an offset,
    a far seek) state no validator, so none can match (RFC 9110 §13.1.5)."""
    hdrs = getattr(request, "headers", None) if request is not None else None
    if hdrs is None:
        return _parse_audio_range(None, total)
    if (hdrs.get("if-range") or "").strip():
        return (0, total, False)
    return _parse_audio_range(hdrs.get("range"), total)


async def _serve_sid_progressive(
    request: Request,
    sid_path: Path,
    subsong: int,
    duration: int,
    full_key: str,
    base_headers: dict[str, str],
    background,
    *,
    web: bool = True,
    stereo: bool = False,
    chips: int = 0,
) -> "Response | None":
    """Cold-play a SID with ~instant start: spawn sidplayfp and stream its
    STILL-RENDERING WAV instead of awaiting the whole render.

    sidplayfp renders ~15x realtime, so the first ~1 s of audio is on disk in
    ~0.2 s; we ship a synthesised full-length WAV header immediately, then relay
    sidplayfp's PCM (skipping its own 44-byte header) as the file grows.  As soon
    as the render finishes cleanly (full length, exit 0) the WAV is promoted to
    the conversion cache under ``full_key`` — even while the listener is still
    reading it — so the next play, the waveform and /render-status see it at
    once; ``_SID_PROG_DONE`` lets them attach to it while it renders.

    Returns ``None`` (having cleaned up) when the render fails to start or the
    pool is full — the caller must then use the blocking path so the error
    surfaces as a real 5xx rather than a silent full-length-silence 200.

    Answers Range/seek requests with a proper 206 + Content-Range against the
    known full length (``44 + data_bytes``), and serves header-only probes
    (Safari's ``bytes=0-1``) straight from the synthesised header with no render.
    That exact length is what lets every GET client take it — the web UI,
    Subsonic, DLNA and the cast byte-server alike; cache hits are served from
    the file.  A request for a tune whose render is already running attaches
    to it as another reader (``_SID_PROG_RENDERS``).

    Nothing is sent before the render is audible (``_await_sid_audible``) —
    except, for our web UI (``web``), once ~20 s of rendering produced
    nothing audible (a long silent intro; a tune that turns out silent is
    then reported from its next play on).  Every other caller waits for sound
    or the end of the render: a tune that plays only silence is the cache's
    422 (``HTTPException``), never streamed silence.  ``web`` also decides a
    render that stops producing output for a minute: the web UI's body is
    padded to its length with silence (an ``<audio>`` element rejects a short
    one), anyone else's is aborted.  ``request`` only supplies the Range
    header (an object with ``headers`` will do; None: the whole file).
    ``stereo``: a tune for two or three SID chips (``sid_stereo``) — the
    render and its header are stereo."""
    from soniqboom.core.conversion_cache import get_cached, store_cached

    binary = _find_renderer(settings.sidplayfp_path, "sidplayfp")
    if not binary:
        raise HTTPException(501, "sidplayfp not installed")

    channels = _sid_channels(stereo)
    chips = chips or (2 if stereo else 1)          # (the per-voice meter's chips)
    data_bytes = int(duration) * _SID_WAV_RATE * channels * (_SID_WAV_BITS // 8)
    header = _synth_wav_header(_SID_WAV_RATE, channels, _SID_WAV_BITS, data_bytes)
    total = _WAV_HEADER_LEN + data_bytes

    # The progressive WAV is EXACTLY ``total`` bytes even before it's rendered
    # (synthesised header + fixed-length PCM), so a Range/seek request can be
    # answered with a proper ``206`` + ``Content-Range`` against the known total.
    # This is what makes progressive SID safe in WebKit/Safari — which probes a
    # media element with ``Range: bytes=0-1`` and requires a 206 — and lets an
    # early seek stream from the requested offset instead of dropping to a full
    # blocking render.
    rng = _request_audio_range(request, total)
    if rng is None:                                   # unsatisfiable range
        return Response(status_code=416, media_type="audio/wav",
                        headers={"Content-Range": f"bytes */{total}",
                                 "Accept-Ranges": "bytes"},
                        background=background)
    start, end_excl, is_range = rng

    # Header-only range (Safari's ``bytes=0-1`` probe, or any range fully inside
    # the 44-byte header) — serve straight from the synthesised header with NO
    # render and NO concurrency slot.  Satisfies the probe so WebKit learns the
    # length + range support, then issues the real playback request below.
    if end_excl <= _WAV_HEADER_LEN:
        body = header[start:end_excl]
        hdrs = dict(base_headers or {})
        hdrs["Accept-Ranges"] = "bytes"
        hdrs["X-Stream-Mode"] = "sid-progressive-head"
        hdrs["Content-Range"] = f"bytes {start}-{end_excl - 1}/{total}"
        hdrs["Content-Length"] = str(len(body))
        return Response(content=body, status_code=206, media_type="audio/wav",
                        headers=hdrs, background=background)

    # A render of this tune already running: be another reader of it.
    rd = _SID_PROG_RENDERS.get(full_key)
    if rd is not None and rd["data_bytes"] == data_bytes:
        handle = await _sid_attach(rd, web)
        if handle is not None:
            return _sid_reader_response(rd, handle, start, end_excl, is_range,
                                        base_headers, background, web)
        if (rd["verdict"] in ("audible", "stream") and not rd["stalled"]
                and rd["proc"] is not None
                and (rd["proc"].returncode is None or rd["proc"].returncode == 0)):
            # A healthy render this caller can't read live (it isn't audible
            # for it yet, or its file is being cached): never a second
            # sidplayfp beside it — wait for its result, then the caller's
            # blocking path finds the cached file (or the silent tune's 422).
            try:
                await asyncio.wait_for(rd["done_ev"].wait(),
                                       timeout=int(duration) + 90)
            except asyncio.TimeoutError:
                pass
            return None

    # Data range → we must render.  Concurrency cap: reserve a slot in the SAME
    # synchronous block as the check so a simultaneous burst can't all pass
    # "< cap" before any of them increments (asyncio runs this prefix to the
    # first ``await`` uninterrupted, so the count is authoritative here).
    #
    # A detached duplicate that could not be attached to (it stalled or
    # failed) is retired: the fresh live render supersedes it, and killing it
    # frees a slot before the cap check.
    dup = _SID_DETACHED.pop(full_key, None)
    if dup is not None:
        _kill_detached(dup)
    # Live-first admission: a full pool evicts the oldest DETACHED render (a
    # background cache-warm) to make room; only when every slot is a live
    # stream does the cold play fall back to the blocking render (None).
    # (``_share``: False, True for a share visitor, "channel" for a channel)
    _share = "channel" if _CHANNEL_PLAYER.get() else bool(_SHARE_PLAYER.get())
    _pool = (_SID_CHANNEL_ACTIVE if _share == "channel"
             else _SID_SHARE_ACTIVE if _share else _SID_PROG_ACTIVE)
    if _share:
        _cap = _sid_channel_slots() if _share == "channel" else _SHARE_SID_SLOTS
        if _pool[0] >= _cap and not _evict_oldest_detached(share=_share):
            raise HTTPException(429, "Busy — try again in a moment.",
                                headers={"Retry-After": "5"})
    elif _pool[0] >= _sid_render_cap() and not _evict_oldest_detached():
        return None
    _pool[0] += 1
    _SID_PROG_GEN[0] += 1
    _my_gen = _SID_PROG_GEN[0]
    _SID_PROG_INFLIGHT[full_key] = _my_gen     # I am now the latest render for this key
    _done_ev = asyncio.Event()
    _SID_PROG_DONE[full_key] = _done_ev
    _slot_released = {"v": False}

    def _release_slot() -> None:
        if not _slot_released["v"]:
            _slot_released["v"] = True
            _pool[0] -= 1

    # The render's shared state (see ``_SID_PROG_RENDERS``).  ``readers``:
    # bodies being iterated now; ``started``: one ever was (else the response
    # was never sent); ``streamed_all``: one delivered the declared end;
    # ``stalled``: output stopped for a minute (not cacheable, not worth
    # finishing); ``detached``: the registry entry of a render left finishing
    # for the cache after its last reader left; ``fd_open``: a reader holds its
    # own descriptor (from then on the temp may be moved into the cache under
    # it); ``promoted``: the cache decision was made; ``verdict``: what
    # ``_await_sid_audible`` said (None while it is still listening).
    rd = {"key": full_key, "gen": _my_gen, "data_bytes": data_bytes, "header": header,
          "channels": channels, "total": total, "binary": binary, "tmp": None, "proc": None,
          "readers": 0, "started": False, "streamed_all": False, "stalled": False,
          "detached": None, "fd_open": False, "promoted": False,
          "verdict": None, "verdict_ev": asyncio.Event(), "wake": asyncio.Event(),
          "release": _release_slot, "done_ev": _done_ev, "share": _share}
    _SID_PROG_RENDERS[full_key] = rd

    def _drop_inflight() -> None:
        # Identity-guarded so we never remove a newer render's entries.
        if _SID_PROG_INFLIGHT.get(full_key) == _my_gen:
            _SID_PROG_INFLIGHT.pop(full_key, None)
        _done_ev.set()
        if _SID_PROG_DONE.get(full_key) is _done_ev:
            _SID_PROG_DONE.pop(full_key, None)
        if _SID_PROG_RENDERS.get(full_key) is rd:
            _SID_PROG_RENDERS.pop(full_key, None)

    tmp: "Path | None" = None
    proc = None
    handle = None
    try:
        # A prewarm of this tune still rendering: stop it first (this render
        # supersedes it — audio now, not after its whole render).
        await _retire_sid_prewarm(full_key)
        tune_start = await _psid_start_song(sid_path) if subsong > 0 else 1
        # Create the temp + spawn together; if the spawn itself raises (FD
        # exhaustion, binary vanished mid-flight) unlink the orphaned temp — the
        # finaliser that normally owns cleanup isn't created until after this.
        fd, name = tempfile.mkstemp(dir=_rtmp(), suffix=".wav", prefix="sidprog-")
        os.close(fd)                         # sidplayfp opens the file itself (GitHub #20)
        tmp = Path(name)
        rd["tmp"] = tmp
        cmd = _sid_render_cmd(binary, sid_path, subsong, int(duration), str(tmp),
                              start=tune_start, stereo=stereo)
        proc = await forksafe.spawn(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        rd["proc"] = proc

        # Detect an immediate render failure — and a tune that plays only
        # silence — before committing to the streaming response.  If sidplayfp
        # dies without writing PCM, reap it, drop the temp, and signal the
        # caller to fall back to the blocking render.  A clean render that
        # held nothing audible is judged like the cache judges it: its 422
        # (raised here, the handler below cleans up), recorded so the next
        # play answers at once.  Only the web UI ever streams before sound
        # (``_await_sid_audible``'s "stream"); others wait for sound or the
        # end, bounded like the blocking render.
        if web:
            verdict = await _await_sid_audible(
                proc, tmp, first_byte_timeout=_SID_PROG_FIRST_BYTE_TIMEOUT,
                audible_timeout=_SID_PROG_AUDIBLE_WAIT, channels=channels)
        else:
            verdict = await _await_sid_audible(proc, tmp, hard_timeout=int(duration) + 30,
                                               channels=channels)
        if verdict == "silent":
            await asyncio.to_thread(_normalize_sid_wav, tmp, data_bytes, channels)
            if await _progressive_render_silent(full_key, "sid", tmp):
                from soniqboom.core.conversion_cache import SILENT_RENDER_DETAIL
                raise HTTPException(422, SILENT_RENDER_DETAIL)
            verdict = "audible"       # the whole-file judgement differs: play it
        if verdict == "failed":
            try:
                if proc.returncode is None:
                    proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass
            tmp.unlink(missing_ok=True)
            log.info("progressive SID: no audible output (rc=%s) for %s — "
                     "falling back to blocking render", proc.returncode, full_key)
            rd["verdict"] = "failed"
            rd["verdict_ev"].set()
            _drop_inflight()          # finaliser (the usual popper) is never created here
            _release_slot()
            return None
        # Our own descriptor, opened before anything can move the temp.
        handle = _FdHandle(os.open(str(tmp), os.O_RDONLY))
        rd["fd_open"] = True
        rd["verdict"] = verdict
        rd["verdict_ev"].set()
    except BaseException:
        # Any failure before the finaliser exists (including CancelledError on
        # server shutdown mid-probe) must clean up itself — the finaliser that
        # normally owns the proc + temp isn't created until below.  ``kill`` is
        # synchronous so it runs even while the task is being cancelled; the
        # asyncio child watcher reaps the killed proc.
        if handle is not None:
            handle.close()
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        rd["verdict"] = rd["verdict"] or "failed"
        rd["verdict_ev"].set()        # readers waiting to attach: not to this one
        _drop_inflight()              # finaliser never created on this path
        _release_slot()
        raise

    async def _finalise() -> None:
        # Owns the render's lifecycle INDEPENDENTLY of the response tasks, so a
        # client disconnect (which cancels a generator) can't abort the
        # reap/cache: awaiting ``proc.wait()`` inside the generator's finally
        # was being CancelledError'd on disconnect, leaking a zombie sidplayfp.
        _one_sec = _SID_WAV_RATE * channels * (_SID_WAV_BITS // 8)
        _min_file = _WAV_HEADER_LEN + max(0, data_bytes - _one_sec)

        async def _promote() -> None:
            # Cache admission is RENDER integrity, nothing about the client:
            # exit 0 plus an essentially full-length temp (1 s of slack absorbs
            # sidplayfp's sub-second rounding; it normally renders slightly
            # PAST ``-t``).  What the CLIENT consumed is deliberately not a
            # condition: sidplayfp runs ~15x realtime, so most real skips
            # happen AFTER the render already finished — the first gate here
            # (``streamed_all or detached``) threw a COMPLETE rc-0 render away
            # in exactly that window (QA-reproduced live: a finished 26 MB
            # temp unlinked because the listener left at 6% consumed).  Every
            # kill path stays rejected by rc alone: evicted → -9, stalled and
            # terminated → -15, reap-timeout kill → nonzero.  Runs once.
            if rd["promoted"]:
                return
            rd["promoted"] = True
            try:
                _tmp_size = os.path.getsize(tmp) if tmp.exists() else 0
            except OSError:
                _tmp_size = 0
            good = (proc.returncode == 0 and _tmp_size >= _min_file and not rd["stalled"])
            if good:
                # Exactly the resource this stream promised (``total``): a
                # later Range request against the cached file sees the same
                # size (sidplayfp renders a few ms past ``-t``).  Readers read
                # below ``total`` only, through their own descriptors.
                await asyncio.to_thread(_normalize_sid_wav, tmp, data_bytes, channels)
                # Re-check: a concurrent render (another cold play, or a
                # blocking Subsonic play) may have cached this key first.  If
                # so, just drop our temp — store_cached is idempotent now, but
                # skipping avoids a redundant move + LRU touch.
                existing = await get_cached(full_key)
                if existing is not None:
                    tmp.unlink(missing_ok=True)
                    _unplayable.rendered_ok("sid")          # (ours was good too: below)
                    _spawn_sid_vu(full_key, existing, sid_path, subsong, int(duration), chips)
                elif await _progressive_render_silent(full_key, "sid", tmp):
                    pass          # streamed once, never cached; the next play reports it
                else:
                    dest = await store_cached(full_key, "sid", tmp)   # MOVES tmp into cache
                    # A good render, as the cache's own render paths judge
                    # it: sidplayfp is proven (its refusal streak / breaker
                    # ends) and, for a play that set its context before this
                    # task was created (``stream_track``'s
                    # ``_unplayable.set_play``), the track loses an automatic
                    # mark.  A caller without one (the cast feed) only proves
                    # sidplayfp.
                    _unplayable.rendered_ok("sid")
                    log.info("progressive SID: cached %s (%d s)%s", full_key,
                             int(duration),
                             " — finished after the listener left"
                             if rd["detached"] is not None else "")
                    # Kick off the retro per-voice VU meter in the background —
                    # ready for the next play; this one used the FFT fallback.
                    _spawn_sid_vu(full_key, dest, sid_path, subsong, int(duration), chips)
            else:
                tmp.unlink(missing_ok=True)
            _done_ev.set()          # waveform / render-status: settled

        proc_wait = asyncio.ensure_future(proc.wait())
        try:
            # Wait until every reader has reached its final state — but cache
            # the render the moment it has finished cleanly, NOT when the
            # listeners have read it all: a slow reader held a finished tune
            # out of the cache (no waveform, "idle" render status, a
            # re-render on replay) for the whole play.  That is safe: every
            # reader holds its own open descriptor (it survives the move).
            #
            # A response the SERVER NEVER ITERATES (client vanished before the
            # body streamed) never starts a reader, so give it a short window
            # to START; if none has, don't pin a live pool slot for the whole
            # render — with the pool at 3, three such stuck slots would disable
            # the progressive path for everyone for ~duration s.  A reader that
            # HAS started is a genuinely slow client; wait the rest of the
            # budget for it.
            t0 = time.monotonic()
            start_by = t0 + 15
            hard_end = start_by + int(duration) + 45
            while not (rd["started"] and rd["readers"] == 0):
                if proc.returncode is not None and not rd["promoted"]:
                    # The pool caps sidplayfp processes: one that ended
                    # holds none, however long its readers go on reading
                    # (each through its own descriptor) — a channel or a
                    # slow player read a tune at real time for minutes.
                    _release_slot()
                    await _promote()
                    continue
                now = time.monotonic()
                if now >= (hard_end if rd["started"] else start_by):
                    break          # never iterated → abandoned; or out of budget
                rd["wake"].clear()
                wake = asyncio.ensure_future(rd["wake"].wait())
                try:
                    await asyncio.wait({wake} if proc_wait.done() else {wake, proc_wait},
                                       timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
            # If no reader consumed the whole stream the render is normally
            # DETACHED to finish for the cache (see the readers' finally).
            # Kill it only when nothing detached it: a stalled render, an older
            # same-key duplicate, or a response the server never iterated
            # (client vanished before the body streamed).
            detached = rd["detached"] is not None
            if not rd["streamed_all"] and not detached and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # A detached render legitimately keeps running for its remaining
            # render time (~duration/15 plus margin); a live-completed or
            # killed one reaps in seconds.
            _reap_s = int(duration) + 60 if detached else 15
            try:
                await asyncio.wait_for(asyncio.shield(proc_wait), timeout=_reap_s)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc_wait
                except Exception:
                    pass
            await _promote()
        except asyncio.CancelledError:
            # Server shutdown cancels finalisers — don't orphan a (possibly
            # detached, minutes-long) sidplayfp past this process's lifetime.
            try:
                if proc.returncode is None:
                    proc.kill()
            except ProcessLookupError:
                pass
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except Exception:
            log.warning("progressive SID: finalise failed for %s", full_key, exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            if not proc_wait.done():
                proc_wait.cancel()
            # Drop OUR registry entries (a comeback/eviction/newer render may
            # already have replaced them — never pop someone else's).
            _ent = rd["detached"]
            if _ent is not None and _SID_DETACHED.get(full_key) is _ent:
                _SID_DETACHED.pop(full_key, None)
            _drop_inflight()
            _release_slot()          # idempotent — releases the concurrency slot
            _SID_PROG_FINALISERS.discard(fin_task)

    fin_task = asyncio.create_task(_finalise())
    _SID_PROG_FINALISERS.add(fin_task)          # strong ref so it isn't GC'd
    return _sid_reader_response(rd, handle, start, end_excl, is_range,
                                base_headers, background, web)


async def _sid_attach(rd: dict, web: bool) -> "_FdHandle | None":
    """Join the progressive SID render ``rd`` as another reader: its open
    descriptor once the render is audible for this caller, else None.  Waits
    for the first request's audibility verdict; a render the web UI streams
    before sound (a long silent intro) is judged again for anyone else, who
    never streams before sound.  A render that was left finishing for the
    cache (detached) is taken back — it is not evicted while it has a reader."""
    secs = rd["data_bytes"] // (_SID_WAV_RATE * rd.get("channels", _SID_WAV_CHANNELS)
                                * (_SID_WAV_BITS // 8))
    try:
        await asyncio.wait_for(rd["verdict_ev"].wait(), timeout=secs + 60)
    except asyncio.TimeoutError:
        return None
    proc, tmp = rd["proc"], rd["tmp"]
    if rd["verdict"] == "stream" and not web:
        if await _await_sid_audible(proc, tmp, hard_timeout=secs + 30) != "audible":
            return None
    elif rd["verdict"] not in ("audible", "stream"):
        return None
    # Synchronous from here: nothing can promote / evict in between.
    if (_SID_PROG_RENDERS.get(rd["key"]) is not rd or rd["promoted"] or rd["stalled"]
            or (proc.returncode is not None and proc.returncode != 0)):
        return None
    try:
        handle = _FdHandle(os.open(str(tmp), os.O_RDONLY))
    except OSError:
        return None
    ent = rd["detached"]
    if ent is not None:
        if _SID_DETACHED.get(rd["key"]) is ent:
            _SID_DETACHED.pop(rd["key"], None)
        rd["detached"] = None
        log.info("progressive SID: a listener came back — %s streams again", rd["key"])
    return handle


def _sid_reader_response(rd: dict, handle: "_FdHandle", start: int, end_excl: int,
                         is_range: bool, base_headers, background, web: bool) -> Response:
    """One reader of the progressive SID render ``rd``: the requested byte range
    ``[start, end_excl)`` of the virtual file — header region served from the
    synthesised header, data region read through ``handle`` from the growing
    temp at (pos - 44)."""
    header, data_bytes, total = rd["header"], rd["data_bytes"], rd["total"]
    proc, full_key = rd["proc"], rd["key"]
    h_lo, h_hi = start, min(end_excl, _WAV_HEADER_LEN)
    d_lo, d_hi = max(start, _WAV_HEADER_LEN) - _WAV_HEADER_LEN, end_excl - _WAV_HEADER_LEN

    async def _gen():
        rd["started"] = True        # the server is iterating us → not an abandoned response
        rd["readers"] += 1
        ent = rd["detached"]
        if ent is not None and proc.returncode is None:
            # Attached while another reader was still here, started after it
            # left the render finishing for the cache: take it back, so it is
            # not evicted under us.
            if _SID_DETACHED.get(full_key) is ent:
                _SID_DETACHED.pop(full_key, None)
            rd["detached"] = None
        streamed_all = False
        try:
            if h_lo < h_hi:
                yield header[h_lo:h_hi]
            magic = await handle.pread(4, 0)
            if magic != b"RIFF":
                # One-time defensive check: sidplayfp really wrote a RIFF/WAVE
                # header of the length we skip.  If a future binary emits a
                # different container the offset-44 skip would desync — log it
                # rather than ship garbage silently.
                log.warning("progressive SID: temp header %r not RIFF for %s — "
                            "streaming anyway", magic, full_key)
            pos = d_lo
            idle = 0.0
            while pos < d_hi:
                want = min(_RANGE_STREAMING_CHUNK, d_hi - pos)
                buf = await handle.pread(want, _WAV_HEADER_LEN + pos)
                if buf:
                    yield buf
                    pos += len(buf)
                    idle = 0.0
                    continue
                # No new bytes right now.
                if proc.returncode is not None:
                    if proc.returncode != 0:
                        # The render died part-way (crash, kill): abort the
                        # body — the player gets an error and asks why —
                        # instead of padding the rest of the tune with silence
                        # as if it ended normally.  Nothing is cached (the
                        # finaliser's rc gate).
                        log.warning("progressive SID: render of %s failed (rc=%s) "
                                    "at %d/%d bytes — aborting the stream",
                                    full_key, proc.returncode, pos, d_hi)
                        # /render-status then says why (the player asks).
                        from soniqboom.core.conversion_cache import note_render_failure
                        _exc = _renderer_failure("SID", rd["binary"], proc.returncode, "")
                        note_render_failure(full_key, _exc.status_code, _exc.detail)
                        raise _RenderAborted(f"render failed after {pos} bytes")
                    # Render finished: pad any rounding shortfall so the declared
                    # Content-Length is satisfied exactly.
                    pad = d_hi - pos
                    while pad > 0:
                        n = min(_RANGE_STREAMING_CHUNK, pad)
                        yield b"\x00" * n
                        pad -= n
                    streamed_all = d_hi >= data_bytes
                    return
                await asyncio.sleep(_GROWING_POLL_INTERVAL)
                idle += _GROWING_POLL_INTERVAL
                if idle >= _GROWING_READ_TIMEOUT:
                    # Render stalled: not cacheable, not worth finishing.  The
                    # web UI gets the remainder as silence — a valid,
                    # declared-length WAV rather than a short read the <audio>
                    # element rejects; anyone else (Subsonic, DLNA, an encode
                    # for cast) an aborted body: never silence passed off as
                    # the tune, never an encode of it cached.
                    log.warning("progressive SID: no new bytes in %.0fs for %s — "
                                "%s at %d/%d", idle, full_key,
                                "padding to declared length" if web else "aborting",
                                pos, d_hi)
                    rd["stalled"] = True
                    if not web:
                        raise _RenderAborted(f"render stalled after {pos} bytes")
                    pad = d_hi - pos
                    while pad > 0:
                        n = min(_RANGE_STREAMING_CHUNK, pad)
                        yield b"\x00" * n
                        pad -= n
                    return
            streamed_all = d_hi >= data_bytes   # delivered the full range
        finally:
            # Sync-only cleanup (survives task cancellation): close our fd,
            # then — as the last reader — decide the render's fate.  The
            # detached finaliser reaps it and decides caching — never blocked
            # here.  (The finaliser may already have moved a finished temp into
            # the cache while we held the descriptor open; reads through it are
            # unaffected.)
            handle.close()
            rd["readers"] -= 1
            if streamed_all:
                rd["streamed_all"] = True
            # NB: when the render ALREADY exited (returncode set) there is
            # nothing to kill or detach — the finaliser's integrity gate
            # (rc 0 + full-length) caches a finished temp regardless of how
            # much the clients consumed.
            if (rd["readers"] == 0 and not rd["streamed_all"]
                    and proc.returncode is None and rd["detached"] is None):
                # The last listener skipped away mid-tune.  DETACH the healthy
                # render — let it finish and be cached — instead of killing it:
                # discarding an already-mostly-paid-for render meant a tune you
                # never played to the end could NEVER become warm (each replay
                # re-entered the same discard loop).  It keeps holding its pool
                # slot until its finaliser runs, so total sidplayfp processes
                # stay bounded by _sid_render_cap(); a live play can reclaim
                # the slot at admission (oldest-detached eviction), and a
                # listener coming back takes it back (``_sid_attach``).
                # Exceptions, all "this render is redundant, don't detach a
                # duplicate": a STALLED render isn't worth finishing; an older
                # detached render of this key is already finishing; or a NEWER
                # render for this key was admitted.
                superseded = _SID_PROG_INFLIGHT.get(full_key) != rd["gen"]
                if rd["stalled"] or full_key in _SID_DETACHED or superseded:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                else:
                    entry = {"proc": proc, "release": rd["release"],
                             "t": time.monotonic(), "share": rd.get("share") or False}
                    _SID_DETACHED[full_key] = entry
                    rd["detached"] = entry
                    log.info("progressive SID: listener left — finishing %s in "
                             "the background for the cache", full_key)
            rd["wake"].set()        # the finaliser re-checks

    extra = _accel_off(dict(base_headers or {}))
    extra["Accept-Ranges"] = "bytes"
    extra["X-Stream-Mode"] = "sid-progressive"
    # We know the exact byte count we will deliver (the range is padded to fill
    # it), so always send a real Content-Length — WebKit/Safari media loading
    # prefers a known length over an open-ended chunked stream.  A Range request
    # gets 206 + Content-Range; a bare GET gets 200 with the full length.
    extra["Content-Length"] = str(end_excl - start)
    if is_range:
        extra["Content-Range"] = f"bytes {start}-{end_excl - 1}/{total}"
    # (A body aborted by a failed render still runs ``background``; the
    # descriptor of a body that never started is closed by it too.)
    return _CleanupStreamingResponse(
        _gen(), status_code=206 if is_range else 200, media_type="audio/wav",
        headers=extra,
        background=_compose_backgrounds(BackgroundTask(handle.close), background),
    )


# ── libgme rendering (NSF/SPC/GBS/VGM/AY/KSS/SAP/HES/GYM) — E-14 ─────────────

_GME_EXTS_STREAM = {".nsf", ".nsfe", ".spc", ".gbs", ".vgm", ".vgz",
                    ".ay", ".kss", ".sap", ".gym", ".hes"}


async def _render_gme(path: Path, subsong: int = 0, *,
                      live_key: str | None = None,
                      expected_seconds: float = 0.0) -> Path:
    """Render a libgme chiptune file to a temp WAV (a VGM using a chip libgme
    can't play goes to ZXTune instead).

    Prefers an explicit ``gme`` CLI when configured.  Falls back to
    ffmpeg's built-in gme demuxer (``ffmpeg -i file.nsf -t N output.wav``)
    when the helper isn't available — that path works on standard Homebrew
    ffmpeg builds with libgme.

    ``live_key``: the in-process libgme render is a live render
    (``_LiveWav``), played while it runs — FM chips are slow to emulate (a
    3-minute Mega Drive VGM takes ~9 s).  ``expected_seconds``: the tune's
    stored length, when known."""
    duration = settings.sid_default_duration   # shares the chiptune default
    from soniqboom.core import gme_render
    loop = asyncio.get_event_loop()
    if path.suffix.lower() == ".kss":
        kss = _find_renderer(settings.kssrender_path, "kssrender")
        if kss:
            # libkss plays the MSX sound chips libgme lacks (FM-PAC / OPLL,
            # MSX-AUDIO) and the KSCC / KSSX files it renders as silence.
            return await _render_kss(kss, path, subsong, duration, live_key=live_key,
                                     expected_seconds=expected_seconds)
    if (path.suffix.lower() in (".vgm", ".vgz")
            and await _pb(gme_render.vgm_needs_other_engine, path)):
        # A chip libgme can't play would render silence (GitHub #27).
        # (to the end its header states, however long)
        stated = gme_render.vgm_seconds(await _pb(path.read_bytes))
        return await _render_zxtune_capped(path, kind="VGM", stated_s=stated)
    data = None
    unpacked = False                  # ``data`` is an inflated GYMX, not the file
    if path.suffix.lower() == ".gym":
        # A packed GYMX is inflated first (libgme refuses it), and a GYM —
        # a register dump with a known length — renders to its own end: the
        # cap is its length plus the 8 s fade, so the fade only ever touches
        # a loop played past the end, never the music.
        raw = await _pb(path.read_bytes)
        try:
            data = await loop.run_in_executor(_playback_io.pool(), gme_render.unpack_gym, raw)
        except ValueError as exc:
            log.info("GYM %s can't be unpacked: %s", path.name, exc)
            raise HTTPException(
                422, "This GYM file is packed, but its packed data is damaged.") from exc
        secs = await loop.run_in_executor(_playback_io.pool(), gme_render.gym_seconds, data)
        if secs:
            duration = min(3600, int(secs) + 1 + 8)
        unpacked = data is not raw
    fade_at = None
    if path.suffix.lower() != ".gym" and gme_render.is_available():
        # The length the file states (SPC ID666, NSFe, VGM loop) + its fade,
        # instead of the default for every tune (GitHub #38).
        if data is None:
            data = await _pb(path.read_bytes)
        duration, fade_at = await loop.run_in_executor(
            _playback_io.pool(), gme_render.render_plan, data, subsong, duration)
    # The fade: what follows the stated length, else the fade set over the
    # end of the default length (``render_options.chip_fade_s``).
    fade_len = gme_render.reference_fade_len_s(duration, fade_at)
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    out = Path(tmp_wav.name)

    # Preferred path: in-process libgme via ctypes.  Homebrew ffmpeg ships
    # without --enable-libgme and there is no standalone gme CLI, so on a stock
    # macOS/Linux box this is the ONLY working renderer for NSF/SPC/GBS/... —
    # the CLI / ffmpeg branches below stay as fallbacks for hosts that have them.
    if gme_render.is_available():
        if data is None:
            data = await _pb(path.read_bytes)
        if live_key:
            try:
                got = await _render_gme_live(data, subsong, duration, live_key,
                                             expected_seconds, fade_at=fade_at,
                                             fade_len=fade_len)
            except BaseException:
                out.unlink(missing_ok=True)
                raise
            if got is not None:
                out.unlink(missing_ok=True)
                return got
        else:
            async with _render_sem:
                fut = loop.run_in_executor(
                    _playback_io.pool(), functools.partial(gme_render.render_wav, data, subsong, duration,
                                            fade_at_s=fade_at, fade_len_s=fade_len),
                )
                # The slot is held while the render runs, also when this
                # caller is cancelled (the thread can't be stopped).
                wav = await _hold_until_done(fut)
            if wav:
                out.write_bytes(wav)
                return out
        log.info("libgme produced no audio for %s — trying gme CLI / ffmpeg", path.name)
    # The external renderers get the inflated GYMX too (they refuse a packed one).
    unpacked_tmp: Path | None = None
    if unpacked:
        fd, name = tempfile.mkstemp(dir=_rtmp(), suffix=".gym")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        unpacked_tmp = Path(name)
    try:
        return await _render_gme_external(unpacked_tmp or path, out, subsong, duration)
    finally:
        if unpacked_tmp is not None:
            unpacked_tmp.unlink(missing_ok=True)


# A KSS song plays until libkss sees it loop (or it falls silent for 3 s), at
# most the chiptune default length, and ends with this fade (as libgme's).
_KSS_FADE_MS = 8000


def _kss_fade_ms() -> int:
    """kssrender's ``-f``: the fade set (``render_options.chip_fade_s``), by
    default ``_KSS_FADE_MS``."""
    return int(round(_render_options.chip_fade_s() * 1000))


async def _render_kss(binary: str, path: Path, subsong: int, duration: float, *,
                      live_key: "str | None" = None,
                      expected_seconds: float = 0.0) -> Path:
    """Render KSS song ``subsong`` (the tune number libgme counts, which is
    the KSS song number) with ``kssrender`` (libkss — soniqboom/native/
    kssrender) to a temp WAV, 44.1 kHz stereo; ``live_key``: as a live render
    (``_tail_render``), played while it renders."""
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    max_s = max(5, min(int(duration or 0) or 180, 3600))
    cmd = [binary, "-s", str(max(0, min(int(subsong), 255))), "-r", "44100",
           "-m", str(max_s), "-f", str(_kss_fade_ms()), str(path), tmp_wav.name]
    if _render_options.loops("chip"):
        # (the loop count set; kssrender's own: once)
        cmd[-2:-2] = ["-l", str(_render_options.loops("chip"))]
    if live_key:
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="KSS",
                                  timeout=max_s + 60, expected_seconds=expected_seconds)
    await _await_renderer(cmd, Path(tmp_wav.name), timeout=max_s + 60, kind="KSS")
    return Path(tmp_wav.name)


async def _render_gme_live(data: bytes, subsong: int, duration: float, live_key: str,
                           expected_seconds: float, *,
                           fade_at: float | None = None,
                           fade_len: float | None = None) -> "Path | None":
    """The libgme render of ``_render_gme`` as a live render: ``render_pcm``
    runs in a worker thread and appends each block to a ``_LiveWav`` (its
    listeners told on the loop every 128 KB).  The finished file, or None
    when libgme produced nothing (the caller falls back to the CLI)."""
    from soniqboom.core import gme_render
    loop = asyncio.get_running_loop()
    lw = _LiveWav(live_key, expected_seconds=expected_seconds)
    stop = threading.Event()
    st = {"since": 0}

    def _sink(chunk: bytes):
        if stop.is_set():
            return False
        lw.write(chunk)
        st["since"] += len(chunk)
        if st["since"] >= 128 * 1024:
            n, st["since"] = st["since"], 0
            loop.call_soon_threadsafe(lw.account, n)
        return True

    try:
        # Under a render slot like every other renderer: libgme's emulation
        # is as CPU-heavy as theirs, and a skipped one is then stopped for a
        # new render like theirs (``_preempt_abandoned_render``).
        async with _render_sem:
            fut = loop.run_in_executor(_playback_io.pool(), functools.partial(
                gme_render.render_pcm, data, subsong, duration, _sink, fade_at_s=fade_at,
                fade_len_s=fade_len))
            try:
                total = await asyncio.shield(fut)
            except BaseException:
                # Cancelled: the render stops at its next block — wait for
                # that, so the file is never closed under the worker thread.
                stop.set()
                with contextlib.suppress(BaseException):
                    await asyncio.wait({fut}, timeout=10)
                raise
        # The thread is done and its queued notices have run: the remainder.
        lw.account(st["since"])
        if total <= 0:
            lw.abandon()
            return None
        return lw.finish()
    finally:
        lw.close()


async def _render_gme_external(path: Path, out: Path, subsong: int, duration) -> Path:
    """The ``gme`` CLI / ffmpeg-with-libgme fallback of ``_render_gme``."""
    gme_bin = _find_renderer(settings.gme_path, "gme")
    if gme_bin:
        # gme CLI signature: ``gme <input> <output.wav> [track=N] [length=Nms]``
        cmd = [gme_bin, str(path), str(out)]
        if subsong > 0:
            cmd.append(f"track={subsong}")
        cmd.append(f"length={int(duration * 1000)}")
    else:
        # ffmpeg fallback — works if the build has --enable-libgme.
        ff = settings.ffmpeg_path or "ffmpeg"
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-t", str(duration),
        ]
        if subsong > 0:
            cmd += ["-track_index", str(subsong)]
        cmd += ["-i", str(path), "-y", str(out)]
    # (ffmpeg's failure is not libgme's: never a can't-play mark — core/unplayable)
    await _await_renderer(cmd, out, timeout=duration + 30, kind="GME" if gme_bin else "GME-ffmpeg")
    return out


# ── AdLib / OPL2 FM rendering (AdPlug) ────────────────────────────────────────
# AdPlug decodes id Software / Apogee IMF (Wolfenstein 3D, Commander Keen, …)
# plus the wider AdLib/OPL family — ROL, CMF, D00, RAD, LucasArts LAA, Sierra
# SCI, DOSBox DRO, HSC, RIX, …  Rendered to WAV via its ``adplay`` disk writer,
# the same subprocess pattern as sidplayfp / openmpt123 / uade123.
#
# ``.imf`` is deliberately NOT in this set: the extension is shared with the
# Imago Orpheus *tracker* format (decoded by openmpt123).  ``_render_imf``
# disambiguates the two by content signature.  The scan's set
# (``metadata._ADLIB_EXTS``: also the formats AdPlug reads by its verdict),
# plus ``_ADLIB_ROUTE``: an AdLib tune whose suffix another engine owns
# (``metadata.ADLIB_SHARED_FORMATS`` — ``.mus`` / ``.ims`` / ``.sng`` /
# ``.dtm``), named by the record's format (``_render_ident``); adplay renders
# it by its real suffix.
_ADLIB_ROUTE = ".adplug"
_ADLIB_EXTS = {*_md_exts._ADLIB_EXTS, _ADLIB_ROUTE}


def _render_ident(path_str: str, track=None) -> tuple[str, bool]:
    """Return ``(effective_ext, is_uade_named)`` for render routing.

    Keeps the renderer's uade-vs-AdLib decision in lockstep with what the
    scanner (``metadata.extract``) indexed:

      * A known AdLib extension is AdLib, never uade — even when the file
        NAME collides with a uade token.  AMUSIC ``star.amd`` files (Modland
        ``Ad Lib/…``) collide with uade's ProWizard ``star`` prefix; uade's
        ``-g`` rejects them ("module check failed") while AdPlug plays them.
      * Archive members reach us with a routing suffix appended
        (``STAR.AMD.star``); strip it when the stem is an AdLib file so the
        real ``.amd`` extension drives routing (mirrors
        ``scanner._extract_from_zip``).
      * A uade PREFIX token never overrides an extension another engine owns
        (``One.wav``, ``P10.mp3``, ``UFO.XM``, ``ONE.IT``, C64 ``Fred.sid``)
        — see ``_uade_name_routes``.  ``track`` (optional) lets the scanner's
        content verdict keep a verified Amiga module on uade — also an Amiga
        SoundFactory module saved as ``.psf`` (no PSF magic; see
        ``_psf_has_magic``).
    """
    from soniqboom.core.metadata import _UADE_SUFFIX_EXTS
    member = Path(path_str.split("::")[-1]).name
    ext = Path(member).suffix.lower()
    if ext in _MPEG_AUDIO_EXTS:
        # An Aminet MPEG audio upload (``core/online_aminet``): MP3 once its
        # first play read the layer (served as is), transcoded until then.
        fmt = track.get("format") if isinstance(track, dict) else getattr(track, "format", None)
        return (".mp3" if fmt == "MP3" else ext), False
    if "." in member:
        stem, _, last = member.rpartition(".")
        if (f".{last.lower()}" in _UADE_SUFFIX_EXTS
                and Path(stem).suffix.lower() in _ADLIB_EXTS):
            ext, member = Path(stem).suffix.lower(), stem
    if ext == ".ksm":
        # Ken Silverman's AdLib suffix, and Kefrens Sound Machine's: the scan
        # names a Kefrens module by its uade player (``metadata.extract``)
        from soniqboom.core.metadata import FORMAT_NAMES as _FN
        fmt = _tfield(track, "format")
        if fmt and fmt != _FN[".ksm"]:
            return ext, True
    if ext == ".mus":
        from soniqboom.core.metadata import C64_SIDPLAYER_FORMAT
        if _tfield(track, "format") == C64_SIDPLAYER_FORMAT:
            return _SIDPLAYER_ROUTE, False   # (a C64 Sidplayer song: the PSF route)
        if _tfield(track, "format") in (_md_exts.DMX_MUS_FORMAT, _md_exts.GAME_MIDI_FORMATS[".gmf"]):
            return _DMXMUS_ROUTE, False      # (a DMX MUS song, a GMF song named .mus: the MIDI route)
    if ext in _md_exts.ADLIB_SHARED_FORMATS:
        if _tfield(track, "format") in _md_exts.ADLIB_SHARED_FORMAT_NAMES:
            return _ADLIB_ROUTE, False       # (an AdLib tune AdPlug reads)
    if ext in _md_exts.ZX_SHARED_EXTS:
        if _tfield(track, "format") in _md_exts.ZX_FORMAT_NAMES:
            return _ZX_ROUTE, False          # (a ZX Spectrum module: the PSF route)
    if ext in _ADLIB_EXTS or ext == ".imf":
        return ext, False
    if ext == ".dmf":
        from soniqboom.core.metadata import DEFLEMASK_FORMAT
        if _tfield(track, "format") == DEFLEMASK_FORMAT:
            return _DEFLE_ROUTE, False   # (a DefleMask module: the PSF route)
    if ext == ".st":
        from soniqboom.core.metadata import SAWTEETH_FORMAT
        if _tfield(track, "format") == SAWTEETH_FORMAT:
            return _SAWTEETH_ROUTE, False   # (a Sawteeth song: the PSF route)
    if ext in (".sng", ".ftm"):
        from soniqboom.core.metadata import FAMITRACKER_FORMAT, GOATTRACKER_FORMAT
        fmt = _tfield(track, "format")
        if ext == ".sng" and fmt == GOATTRACKER_FORMAT:
            return _GOAT_ROUTE, False   # (a GoatTracker song: the PSF route)
        if ext == ".ftm" and fmt == FAMITRACKER_FORMAT:
            return _FAMI_ROUTE, False   # (a FamiTracker module: the PSF route)
    if ext == ".psf" and (_track_is_amiga_module(track)
                          or _local_psf_is_amiga(path_str, track)):
        return ext, True
    uade = _uade_name_routes(member, ext, track)
    if uade and _oktalyzer.named(member) and (_oktalyzer.record_cut(track)
                                              or _local_okt_cut(path_str, track)):
        # An Oktalyzer module cut short (core/oktalyzer.py, GitHub #49): uade
        # never starts playing one — libopenmpt plays it as an ``.okt``.  The
        # record says so once the scan or a play found it (a share's file,
        # an archive member); a plain local file is read (``_local_okt_cut``).
        return ".okt", False
    return ext, uade


def okt_cut_route(ext: str, uade_named: bool, path: Path) -> "_oktalyzer.Cut | None":
    """The ``Cut`` of the file ``path`` a play is about to render when it is
    an Oktalyzer module cut short (``ext`` / ``uade_named``: the route
    ``_render_ident`` gave — uade, or ``.okt`` once it read the local
    file); its play renders it as an ``.okt`` with libopenmpt (or, with no
    sample data at all, answers 415).  None for any other file.  Blocking
    (reads the chunk headers): for a play's local copy — a share's or an
    online collection's file too, which ``_render_ident`` can't read."""
    if not (uade_named or ext == ".okt") or not _oktalyzer.named(path.name):
        return None
    return _oktalyzer.file_damage(path)


async def okt_cut_note(track_id: str, cut: "_oktalyzer.Cut", path: Path) -> "float | None":
    """What the scan now stores, put on a track indexed before (a scan
    re-reads only changed files) whose file ``path`` is a cut Oktalyzer
    module: its badge (``partial``, or ``corrupt`` when none of its sample
    data is in it — never over another defect or a mark) and, for one stored
    without a length, libopenmpt's.  Open pages are told.  Returns the
    track's length now (None when unknown).  Best-effort."""
    try:
        from soniqboom.core.store import get_store
        store = get_store()
        t = store.get_track(track_id)
        if t is None:
            return None
        if t.get("defect"):
            return float(t.get("duration") or 0) or None
        if not await _pb_at(path, _okt_copy_is_the_file, t, path):
            return None                         # (not the listed file: never badged from it)
        facts = (t.get("mtime"), t.get("file_size"))
        fields = {"defect": "corrupt" if cut.silent else "partial",
                  "defect_detail": cut.detail()}
        if not cut.silent and not float(t.get("duration") or 0):
            d = await _pb_at(path, functools.partial(
                _md_exts._extract_tracker, path, track_id, as_ext=".okt"))
            if float(d.get("duration") or 0) > 0:
                fields["duration"] = round(float(d["duration"]), 3)
        t = store.get_track(track_id)           # (again: a mark or a scan meanwhile wins)
        if t is None or t.get("defect") or (t.get("mtime"), t.get("file_size")) != facts:
            return None if t is None else (float(t.get("duration") or 0) or None)
        if float(t.get("duration") or 0):
            fields.pop("duration", None)
        store.update_track_fields(track_id, fields)
        try:
            from soniqboom.core import skip_rules
            skip_rules.bump()
        except Exception:                               # noqa: BLE001
            pass
        _unplayable._broadcast(track_id)
        return float(fields.get("duration") or t.get("duration") or 0) or None
    except Exception:                                   # noqa: BLE001 — best-effort
        log.debug("Oktalyzer defect backfill failed for %s", track_id, exc_info=True)
        return None


def _okt_copy_is_the_file(t: dict, path: Path) -> bool:
    """Is ``path`` (a play's copy) the file the record lists — its size as
    the library knows it (a share's or a collection's loosely, as
    ``unplayable`` checks before a mark)?  Blocking (a stat)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    return _unplayable._size_ok(t.get("file_size"), size,
                                is_remote_path(str(t.get("path") or "")))


async def okt_cut_clear(track_id: str, path: Path) -> bool:
    """The record says its file is a cut Oktalyzer module but the play's
    copy ``path`` — the listed file — reads whole (replaced, repaired): the
    badge goes, open pages are told.  True when it went."""
    try:
        from soniqboom.core.store import get_store
        store = get_store()
        t = store.get_track(track_id)
        if t is None or not _oktalyzer.record_cut(t):
            return False
        # (the plain local file the record lists is the file, whatever its
        # size now — repaired; a share's or a member's copy must match it)
        listed = str(t.get("path") or "") == str(path)
        if not listed and not await _pb_at(path, _okt_copy_is_the_file, t, path):
            return False
        t2 = store.get_track(track_id)          # (again: a mark or a scan meanwhile wins)
        if t2 is None or not _oktalyzer.record_cut(t2) or (
                (t2.get("mtime"), t2.get("file_size")) != (t.get("mtime"), t.get("file_size"))):
            return False
        store.update_track_fields(track_id, {"defect": None, "defect_detail": None})
        if str(t.get("path") or "") == str(path):
            _okt_cut_remember((str(path), t.get("mtime")), None)    # (the routing reads it whole too)
        _RENDERED_BY.pop(str(track_id), None)
        try:
            from soniqboom.core import cast_render       # (cast's remembered tracker key goes too)
            for k in [k for k in list(cast_render._CHIP_KEYS) if k[0] == track_id]:
                cast_render._CHIP_KEYS.pop(k, None)
        except Exception:                               # noqa: BLE001
            pass
        try:
            from soniqboom.core import skip_rules
            skip_rules.bump()
        except Exception:                               # noqa: BLE001
            pass
        _unplayable._broadcast(track_id)
        return True
    except Exception:                                   # noqa: BLE001 — best-effort
        log.debug("Oktalyzer defect clear failed for %s", track_id, exc_info=True)
        return False


async def okt_cut_answer(track_id: str, cut: "_oktalyzer.Cut", path: Path) -> None:
    """For a play of a cut Oktalyzer module at ``path``: ``okt_cut_note``,
    then the 415 of one with nothing to play; the renderer it plays with
    named (``renderer_key_for``)."""
    await okt_cut_note(track_id, cut, path)
    if not cut.silent:
        _note_rendered_by(track_id, "openmpt123")
    if cut.silent:
        raise HTTPException(
            415, "This Oktalyzer module is incomplete: none of its samples are in the "
                 "file, so there is nothing to play.")


# Plain local Oktalyzer module path (+ the record's mtime) → its ``Cut`` (or
# None: whole), so the O(1) routing paths (HEAD, waveform, VU) send a cut one
# to libopenmpt too.  As ``_local_psf_is_amiga``: read off the loop, in a
# daemon thread waited for ``_PSF_AMIGA_WAIT_S``.  Bounded.
_OKT_CUT_MEMO: "OrderedDict[tuple, object]" = OrderedDict()
_OKT_CUT_READING: set = set()
_OKT_CUT_LOCK = threading.Lock()
_OKT_CUT_READERS = threading.BoundedSemaphore(4)
_OKT_UNREAD = object()


def _okt_cut_remember(key, got) -> None:
    with _OKT_CUT_LOCK:
        _OKT_CUT_MEMO[key] = got
        _OKT_CUT_MEMO.move_to_end(key)
        while len(_OKT_CUT_MEMO) > _PSF_AMIGA_MEMO_MAX:
            _OKT_CUT_MEMO.popitem(last=False)


def _local_okt_cut(path_str: str, track=None) -> "_oktalyzer.Cut | None":
    """The ``Cut`` of the plain local Oktalyzer module at ``path_str`` (None
    when it is whole, can't be read yet, or is an archive member or a remote
    file — the play reads its local copy, ``okt_cut_route``).  Remembered
    per path and record mtime; never read on the event loop."""
    if not path_str or "::" in path_str or "://" in path_str:
        return None
    key = (path_str, _tfield(track, "mtime"))
    with _OKT_CUT_LOCK:
        got = _OKT_CUT_MEMO.get(key, _OKT_UNREAD)
    if got is not _OKT_UNREAD:
        return got
    try:
        asyncio.get_running_loop()
    except RuntimeError:                                # a worker thread: read here
        got = _oktalyzer.file_damage(path_str)
        _okt_cut_remember(key, got)
        return got
    with _OKT_CUT_LOCK:
        if key in _OKT_CUT_READING:
            return None                                 # read already hanging
        if not _OKT_CUT_READERS.acquire(blocking=False):
            return None                                 # enough reads hang already
        _OKT_CUT_READING.add(key)
    done = threading.Event()

    def _read() -> None:
        try:
            _okt_cut_remember(key, _oktalyzer.file_damage(path_str))
        except Exception:                               # noqa: BLE001 — counted as whole
            pass
        finally:
            with _OKT_CUT_LOCK:
                _OKT_CUT_READING.discard(key)
            _OKT_CUT_READERS.release()
            done.set()
    try:
        threading.Thread(target=_read, daemon=True, name="okt-sniff").start()
    except BaseException:
        with _OKT_CUT_LOCK:
            _OKT_CUT_READING.discard(key)
        _OKT_CUT_READERS.release()
        raise
    done.wait(_PSF_AMIGA_WAIT_S)
    with _OKT_CUT_LOCK:
        got = _OKT_CUT_MEMO.get(key, _OKT_UNREAD)
    return None if got is _OKT_UNREAD else got


# Plain local ``.psf`` path (+ the record's mtime) → "no PSF magic" (an Amiga
# SoundFactory module), so a record scanned before content routing still
# routes to uade on the O(1) paths (HEAD, waveform, VU).  Bounded.
_PSF_AMIGA_MEMO: "OrderedDict[tuple, bool]" = OrderedDict()
_PSF_AMIGA_MEMO_MAX = 4096
_PSF_AMIGA_READING: set = set()     # keys whose read runs (in a daemon thread)
_PSF_AMIGA_LOCK = threading.Lock()
_PSF_AMIGA_READERS = threading.BoundedSemaphore(4)   # reads blocked on a mount at once
_PSF_AMIGA_WAIT_S = 0.25            # how long the loop waits for one read


def _psf_amiga_read(path_str: str) -> bool:
    """The file read behind ``_local_psf_is_amiga`` (blocking)."""
    p = Path(path_str)
    return p.is_file() and not _psf_has_magic(p)


def _psf_amiga_remember(key: tuple, got: bool) -> None:
    with _PSF_AMIGA_LOCK:
        _PSF_AMIGA_MEMO[key] = got
        while len(_PSF_AMIGA_MEMO) > _PSF_AMIGA_MEMO_MAX:
            _PSF_AMIGA_MEMO.popitem(last=False)


def _local_psf_is_amiga(path_str: str, track=None) -> bool:
    """Is the plain local ``.psf`` file at ``path_str`` without the PSF magic?
    A 3-byte read, remembered per path and record mtime; False for archive
    members and remote files (playback sniffs their local copy).  Never read
    on the event loop (a mount that stopped answering froze it on a HEAD /
    waveform / VU request): there the read runs in a daemon thread, waited
    for ``_PSF_AMIGA_WAIT_S`` — a disk that answers routes the first request
    right; one that doesn't counts as a PSF rip until its read is in (the
    play itself sniffs its file off the loop, ``stream_track``)."""
    if not path_str or "::" in path_str or "://" in path_str:
        return False
    key = (path_str, _tfield(track, "mtime"))
    got = _PSF_AMIGA_MEMO.get(key)
    if got is not None:
        return got
    try:
        asyncio.get_running_loop()
    except RuntimeError:                                # a worker thread: read here
        got = _psf_amiga_read(path_str)
        _psf_amiga_remember(key, got)
        return got
    with _PSF_AMIGA_LOCK:
        if key in _PSF_AMIGA_READING:
            return False                                # read already hanging
        if not _PSF_AMIGA_READERS.acquire(blocking=False):
            return False                                # enough reads hang already
        _PSF_AMIGA_READING.add(key)
    done = threading.Event()

    def _read() -> None:
        try:
            _psf_amiga_remember(key, _psf_amiga_read(path_str))
        except Exception:                               # noqa: BLE001 — counted as PSF
            pass
        finally:
            with _PSF_AMIGA_LOCK:
                _PSF_AMIGA_READING.discard(key)
            _PSF_AMIGA_READERS.release()
            done.set()
    try:
        threading.Thread(target=_read, daemon=True, name="psf-sniff").start()
    except BaseException:                               # (no thread: nothing read)
        with _PSF_AMIGA_LOCK:
            _PSF_AMIGA_READING.discard(key)
        _PSF_AMIGA_READERS.release()
        raise
    done.wait(_PSF_AMIGA_WAIT_S)
    return _PSF_AMIGA_MEMO.get(key, False)


def _track_is_amiga_module(track) -> bool:
    """Did the scanner verify this track's content as an Amiga module?
    (``uade123 -g`` accepted it — ``metadata._extract_uade`` stores the
    genre ``["Amiga", "Module"]``.)  Record fields only, no file IO."""
    if track is None:
        return False
    g = track.get("genre") if isinstance(track, dict) else getattr(track, "genre", None)
    if not g:
        return False
    if isinstance(g, str):
        g = [g]
    low = {str(x).strip().lower() for x in g}
    return "amiga" in low and "module" in low


def _uade_name_routes(member: str, ext: str, track=None) -> bool:
    """Does this (AdLib-free) member name send the file to uade?

    A uade name match (``mdat.song``, ``song.fc13``) routes — except that a
    PREFIX token never overrides an extension another engine owns, the
    scanner's rule too ("core, non-uade extensions win"): ``One.wav`` /
    ``P10.mp3`` are audio, ``ONE.IT`` / ``UFO.XM`` tracker modules, a C64
    ``Fred.sid`` goes by its PSID magic.  The one exception is a track the
    scanner verified as an Amiga module (``bp.song.mod``, a SidMon
    ``fred.sid``) — only for a tracker extension or ``.sid``, never plain
    audio.  O(1), no file IO."""
    if _uade_formats.classify(member) is None:
        # A suffix the scanner never takes as music on its own (``.ma``,
        # ``.md`` …) on a track known to be an Amiga module — a catalogue
        # tune in its player's folder (``modland_catalog.folder_player_token``).
        tok = ext.lstrip(".")
        return (tok in _uade_formats._SUFFIX_REGISTRATION_DENY
                and tok in _uade_formats.player_map()
                and _track_is_amiga_module(track))
    if ext in _UADE_EXTS or not _uade_formats.ext_owned_elsewhere(ext):
        return True
    return (_uade_formats.owned_ext_can_be_amiga(ext)
            and _track_is_amiga_module(track))
_ADLIB_DEFAULT_TIMEOUT_S = 8 * 60
# The longest an AdLib render plays: a tune whose player never reports its end
# (Debian AdPlug 2.3.3's Westwood ADL player loops Dune II forever) stops here,
# its last ``_ADLIB_CAP_FADE_S`` faded out.  adplay renders ~50x real time, so
# the cap — not the timeout — is what bounds an endless tune's CPU and temp
# file (GitHub #52).  Real tunes end well before it.
_ADLIB_MAX_S = 10 * 60.0
_ADLIB_CAP_FADE_S = 8.0
# The length the scan stores for every AdLib tune (it can't know one).
from soniqboom.core.metadata import _ADLIB_DEFAULT_DURATION as _ADLIB_PLACEHOLDER_S
# AdPlug OPL emulator core.  adplay defaults to "woody" (DOSBox WoodyOPL — fast
# but approximate); we pin "nuked" (Nuked OPL3, reverse-engineered from the
# YMF262 die) so the render is cycle-accurate to real OPL3 hardware.  ~3x slower
# than woody, but renders are cached so it's a one-time per-tune cost.  adplay's
# other cores: satoh, ken, woody, nuked.  See internal/OPL-ENHANCEMENT-OPTIONS.md.
_ADLIB_OPL_EMULATOR = "nuked"
# A rendered subsong shorter than this is treated as empty (an empty Westwood
# .adl subsong renders as ~0.01 s).  Kept LOW so a legitimately short tune / SFX
# still passes; the amplitude test below is what catches long-but-silent subsongs.
_ADLIB_MIN_AUDIO_S = 0.1
# Peak 16-bit sample at/below this (~ -60 dBFS) ⇒ the subsong is effectively
# silent.  Duration alone isn't enough: Westwood .adl files have subsongs that
# render LONG but silent (Dune II song 1 is 2.3 s at -91 dB) while the real
# theme is a later subsong — we must check actual amplitude.
_ADLIB_SILENCE_PEAK = 32
# Multi-song AdLib files can put the music well past subsong 0 (Dune II's theme
# is subsong 6); probe up to this many for the first that is AUDIBLE.
_ADLIB_MAX_SUBSONG_PROBE = 16
# When a loose AdLib tune's own directory has no companion bank, walk up this
# many parent dirs looking for one.  Collections keep a single standard.bnk at a
# root with the ROLs in subfolders (…/Visual Composer/standard.bnk with tunes
# under …/Visual Composer/OPLx/LARIX/).  Without the bank AdPlug can't even
# DETECT a ROL — it reports "unknown filetype", not a missing-bank error.
_ADLIB_BANK_PARENT_LEVELS = 4


# The OPL chips run at 49,716 Hz (14.318 MHz / 288).  Nuked OPL3 asked for
# 44.1 kHz interpolates its native output linearly, which dulls the top octave
# and adds images (measured: −24.8 dB error against a high-quality resample of
# the native render, vs −53.5 dB rendered native and resampled — ALLOYRUN.A2M,
# 2026-10-28).  So adplay renders at the chip's rate and ffmpeg resamples to
# 44.1 kHz with the best resampler it has (soxr when built in, else its own at
# a long filter), TPDF-dithered back to 16 bits.
_OPL_NATIVE_RATE = 49716
_SOXR_OK: "bool | None" = None


def _ffmpeg_has_soxr() -> bool:
    """Does this ffmpeg build carry the SoX resampler?  Probed once.
    Blocking."""
    global _SOXR_OK
    if _SOXR_OK is None:
        try:
            r = forksafe.run(
                [settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-nostdin", "-f", "lavfi", "-i", "sine=f=1000:sample_rate=49716:d=0.1",
                 "-af", "aresample=44100:resampler=soxr", "-f", "null", "-"],
                capture_output=True, timeout=15)
            _SOXR_OK = r.returncode == 0
        except Exception:
            _SOXR_OK = False
    return _SOXR_OK


def _opl_resample_filter() -> str:
    """The ffmpeg filter that takes a native-rate OPL render to 44.1 kHz."""
    if _ffmpeg_has_soxr():
        return "aresample=44100:resampler=soxr:precision=28:dither_method=triangular_hp"
    return "aresample=44100:filter_size=64:phase_shift=10:dither_method=triangular_hp"


# adplay's disk writer patches its WAV header's two sizes when it closes; into
# a pipe it can't seek, so it writes them (data size, RIFF size — 8 bytes)
# after the audio, where they play as a click (measured: a peak of -18 dBFS on
# a -29 dBFS tune).  This filter passes the stream on as it comes and leaves
# out its last 8 bytes when they are exactly those sizes.
ADPLAY_TAIL_FILTER = (
    "import os,struct\n"
    "def w(x):\n"
    " while x: x=x[os.write(1,x):]\n"
    "n=0;h=b''\n"
    "while True:\n"
    " b=os.read(0,65536)\n"
    " if not b: break\n"
    " h+=b;n+=len(b)\n"
    " if len(h)>8: w(h[:-8]);h=h[-8:]\n"
    "d=n-52\n"
    "if not(len(h)==8 and d>=0 and h in (struct.pack('<II',d,d+36),"
    "struct.pack('<II',d+36,d))): w(h)\n")


# The oplvoices that renders AdLib tunes (soniqboom/native/oplvoices): 1.3 has
# an AdPlug of its own, with the fixes of its ``patches/`` folder.
_OPLVOICES_RENDERS = (1, 3)


def _is_oplvoices(binary: str) -> bool:
    return Path(binary).name == "oplvoices"


def _adlib_player() -> "str | None":
    """The program AdLib tunes are rendered with: the adplay Settings names,
    else oplvoices 1.3 or later — adplay's player and output, sample for
    sample, without AdPlug 2.4's crashes — else adplay.  Blocking the first
    time (oplvoices' ``--version``)."""
    named = settings.adplay_path
    if not (named and Path(named).is_file()):
        from soniqboom.api import voices
        own = voices._oplvoices_binary()
        if own and voices._oplvoices_version(own) >= _OPLVOICES_RENDERS:
            return own
    return _find_renderer(named, "adplay")


def _adlib_status_file(out: "str | Path") -> Path:
    return Path(f"{out}.status")


# The signals that say a player crashed: ILL, ABRT, BUS (7 on Linux, 10 on
# macOS), FPE, SEGV.
_CRASH_SIGNUMS = frozenset((4, 6, 7, 8, 10, 11))


def _adlib_crash(out: "str | Path") -> int:
    """The signal the player of an ``_adlib_cmd`` pipeline to ``out`` crashed
    with (0: it didn't): the pipeline's own exit status is ffmpeg's, so the
    shell writes the player's beside ``out`` — 128 + the signal.  Removes that
    file.  Blocking."""
    f = _adlib_status_file(out)
    try:
        code = int(f.read_text().strip() or 0)
    except (OSError, ValueError):
        code = 0
    f.unlink(missing_ok=True)
    return code - 128 if code - 128 in _CRASH_SIGNUMS else 0


def _adlib_cmd(binary: str, path: Path, subsong: int, out: str) -> list[str]:
    """The command that renders one AdLib subsong to the 44.1 kHz WAV ``out``
    with ``_adlib_player``'s program, whose exit status it writes to
    ``_adlib_status_file(out)``.  oplvoices: its WAV on stdout, at the OPL
    chip's own rate, into ffmpeg's resampler.  adplay: the same through
    ``ADPLAY_TAIL_FILTER``, into
    that resampler (run as a process group of its own — ``new_session`` —
    so stopping the render kills them all; killing the shell alone would leave
    them running.  adplay ending — a tune it can't read included — ends
    ffmpeg's input).  adplay writes the WAV to ``/dev/fd/3`` — the pipe — and its own
    stdout goes nowhere: Debian's adplay 1.8 prints blank lines to stdout even
    with ``-q``, which would land in the WAV.  With no ffmpeg found, or in the
    macOS app (no interpreter for the filter), the player alone at 44.1 kHz,
    in a shell that writes its status all the same."""
    import shlex
    import shutil
    import sys
    own = _is_oplvoices(binary)
    if own:                              # (its -t past the cap: _tail_render ends it there, faded)
        play = [binary, "-t", str(int(_ADLIB_MAX_S) + 10)]
    else:
        play = [binary, "-q", "-O", "disk", "-e", _ADLIB_OPL_EMULATOR, "--stereo"]
    if subsong > 0:
        play += ["-s", str(subsong)]     # multi-song AdLib formats (RAD, .adl, …)
    q = shlex.quote
    status = "echo $? >" + q(str(_adlib_status_file(out)))
    ffmpeg = shutil.which(settings.ffmpeg_path or "ffmpeg")
    from soniqboom.core.merger import _is_bundled
    if not ffmpeg or _is_bundled():
        # (the macOS app has no Python interpreter to run the tail filter:
        # ``sys.executable`` is the app itself)
        play += ["-r", "44100", "-w", out] if own else ["-d", out, "-f", "44100"]
        return ["/bin/sh", "-c", " ".join(q(a) for a in play + [str(path)]) + "; " + status]
    resample = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-f", "wav", "-ignore_length", "1", "-i", "pipe:0",
                "-af", _opl_resample_filter(), "-c:a", "pcm_s16le", "-map_metadata", "-1",
                "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "wav", out]
    if own:
        play += ["-r", str(_OPL_NATIVE_RATE), "-w", "-", str(path)]
        redir, tail = "2>/dev/null", ""
    else:
        play += ["-d", "/dev/fd/3", "-f", str(_OPL_NATIVE_RATE), str(path)]
        redir = "3>&1 >/dev/null 2>&1"
        tail = " | " + q(sys.executable) + " -I -c " + q(ADPLAY_TAIL_FILTER)
    # (the group ends — ffmpeg's input with it — once the status is written)
    script = ("{ " + " ".join(q(a) for a in play) + f" {redir}; {status}; }}" + tail
              + " | exec " + " ".join(q(a) for a in resample))
    return ["/bin/sh", "-c", script]


async def _render_adlib_one(binary: str, path: Path, subsong: int,
                            live_key: str | None = None, *,
                            expected_seconds: float = 0.0,
                            min_audible_seconds: float = 0.0,
                            ended: "dict | None" = None) -> Path:
    """Render a single AdLib/OPL subsong to a fresh temp WAV (no audio check),
    at the chip's own rate resampled to 44.1 kHz (``_adlib_cmd``), through
    ``_tail_render`` whether or not anyone listens: a tune still playing at
    ``_ADLIB_MAX_S`` is stopped there, its last ``_ADLIB_CAP_FADE_S`` faded.
    ``live_key``: as a live render, copied into a live WAV as it is written
    (``expected_seconds`` / ``min_audible_seconds`` as ``_tail_render``'s).
    ``ended["crash"]``: the signal the player crashed with, 0 when it ended
    by itself — the WAV then holds what it played up to there."""
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    if _SOXR_OK is None:
        await asyncio.to_thread(_ffmpeg_has_soxr)
    cmd = _adlib_cmd(binary, path, subsong, tmp_wav.name)
    try:
        return await _tail_render(cmd, Path(tmp_wav.name), live_key or None, kind="adlib",
                                  timeout=_ADLIB_DEFAULT_TIMEOUT_S,
                                  # ``_render_adlib`` tells a missing bank from a corrupt file
                                  require_audio=False,
                                  expected_seconds=expected_seconds if live_key else 0.0,
                                  min_audible_seconds=min_audible_seconds if live_key else 0.0,
                                  stop_after_s=_ADLIB_MAX_S, fade_s=_ADLIB_CAP_FADE_S,
                                  new_session=True)
    except HTTPException as exc:
        # A tune the player decoded nothing of (a missing bank, an unsupported
        # variant) or crashed on at once fails in ffmpeg, or leaves no WAV that
        # can be followed: answer a header-only one, so ``_render_adlib`` says
        # why.  A timeout stays a timeout.
        if exc.status_code == 504:
            raise
        empty = Path(tmp_wav.name)
        empty.write_bytes(_build_wav_header(44100, 2, 0, bits_per_sample=16))
        return empty
    finally:
        crash = await asyncio.to_thread(_adlib_crash, tmp_wav.name)
        if ended is not None:
            ended["crash"] = crash


def _wav_audio_seconds(wav_path: Path) -> float:
    """Real audio length of a WAV from its header (cheap); 0.0 if unreadable.

    Parses the RIFF chunks by hand rather than via the stdlib ``wave`` module:
    uade123 writes WAVE_FORMAT_EXTENSIBLE (format tag 0xFFFE / 65534), which
    ``wave.open`` rejects with "unknown format" — that would silently break the
    AHX/HVL duration backfill.  Duration = data-chunk bytes / average-bytes-per-
    second, which is format-tag-agnostic and works for plain PCM (adplay /
    sidplayfp / openmpt123) too.
    """
    import struct
    try:
        with open(wav_path, "rb") as f:
            riff = f.read(12)
            if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
                return 0.0
            avg_bps = rate = channels = bits = data_bytes = 0
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                cid, size = hdr[:4], struct.unpack("<I", hdr[4:8])[0]
                if cid == b"fmt ":
                    fmt = f.read(size)
                    if len(fmt) >= 16:
                        channels = struct.unpack("<H", fmt[2:4])[0]
                        rate = struct.unpack("<I", fmt[4:8])[0]
                        avg_bps = struct.unpack("<I", fmt[8:12])[0]
                        bits = struct.unpack("<H", fmt[14:16])[0]
                    if size % 2:
                        f.seek(1, 1)             # chunks are word-aligned
                elif cid == b"data":
                    pos = f.tell()
                    f.seek(0, 2)
                    avail = f.tell() - pos        # bytes actually on disk
                    data_bytes = size if 0 < size <= avail else avail
                    break
                else:
                    f.seek(size + (size & 1), 1)
            if data_bytes <= 0:
                return 0.0
            if avg_bps <= 0:                       # derive it if the writer left it 0
                if rate and channels and bits:
                    avg_bps = rate * channels * (bits // 8)
                else:
                    return 0.0
            return data_bytes / float(avg_bps)
    except Exception:
        return 0.0


def _wav_peak_amplitude(wav_path: Path) -> int:
    """Peak |sample| sampled across several ~1 s windows of a 16-bit WAV.

    Sampling 5 windows (not just start+middle) avoids a false "silent" verdict on
    a tune with a quiet intro AND a quiet midpoint but audio elsewhere.  Stops as
    soon as audibility is proven.  Returns 32767 (treat as audible) if the file
    isn't readable as 16-bit PCM — a probe heuristic must never suppress a tune we
    could otherwise play.
    """
    import wave, array, sys
    try:
        with wave.open(str(wav_path), "rb") as w:
            if w.getsampwidth() != 2:
                return 32767
            rate = w.getframerate() or 44100
            total = w.getnframes()
            if total <= 0:
                return 0
            win = min(total, rate)                 # ~1 s per window
            peak = 0
            for frac in (0.0, 0.2, 0.4, 0.6, 0.8):
                pos = min(max(0, int(total * frac)), max(0, total - win))
                w.setpos(pos)
                raw = w.readframes(win)
                if not raw:
                    continue
                a = array.array("h")
                a.frombytes(raw[: (len(raw) // 2) * 2])
                if sys.byteorder == "big":         # WAV PCM is little-endian; array uses host order
                    a.byteswap()
                if len(a):
                    peak = max(peak, max(a), -min(a))
                    if peak > _ADLIB_SILENCE_PEAK:  # proven audible — no need to scan further
                        break
            return peak
    except Exception:
        return 32767


def _wav_is_audible(wav_path: Path) -> bool:
    """True if a render has real, non-silent audio of meaningful length."""
    if _wav_audio_seconds(wav_path) < _ADLIB_MIN_AUDIO_S:
        return False
    return _wav_peak_amplitude(wav_path) > _ADLIB_SILENCE_PEAK


def _dro_is_v2(data: bytes) -> bool:
    """True if *data* is a DRO v2 capture (which adplay decodes natively)."""
    return len(data) >= 12 and data[:8] == b"DBRAWOPL" and data[8:12] == b"\x02\x00\x00\x00"


def _dro_v1_to_v2(data: bytes) -> bytes:
    """Rewrite a DRO v1 (DOSBox Raw OPL) capture as DRO v2.

    adplay/AdPlug auto-detect only recognises DRO **v2**; older v1 captures are
    rejected as "unknown filetype".  We re-encode the SAME OPL register-write
    stream into the v2 container (codemap + short/long delay codes), so this is a
    lossless transcode — the rendered audio is identical to the original capture.

    DRO v1 has two header variants: the early "no version field" layout
    (``DBRAWOPL`` + lengthMs + lengthBytes + hwType, data @17 — what melcom's
    captures use) and a later versioned layout (version + lengthMs + lengthBytes
    + hwType[+pad], data @21 or @24).  We pick whichever places
    ``data_start + lengthBytes`` exactly on EOF.
    """
    import struct
    if len(data) < 17 or data[:8] != b"DBRAWOPL":
        raise ValueError("not a DRO file")
    n = len(data)
    data_start = 17
    for lb_off, d_off in ((12, 17), (16, 21), (16, 24)):
        if lb_off + 4 <= n and d_off + struct.unpack_from("<I", data, lb_off)[0] == n:
            data_start = d_off
            break
    pos, end, bank = data_start, n, 0
    events: "list[tuple]" = []
    while pos < end:
        cmd = data[pos]; pos += 1
        if cmd == 0x00:                       # 1-byte delay
            if pos >= end: break
            events.append(("d", data[pos] + 1)); pos += 1
        elif cmd == 0x01:                     # 2-byte delay
            if pos + 1 >= end: break
            events.append(("d", struct.unpack_from("<H", data, pos)[0] + 1)); pos += 2
        elif cmd == 0x02:                     # low register bank
            bank = 0
        elif cmd == 0x03:                     # high register bank (OPL3)
            bank = 1
        elif cmd == 0x04:                     # escape: write to register 0x00-0x04
            if pos + 1 >= end: break
            events.append(("w", bank, data[pos], data[pos + 1])); pos += 2
        else:                                 # cmd is the register, next byte the value
            if pos >= end: break
            events.append(("w", bank, cmd, data[pos])); pos += 1

    regs: "list[int]" = []
    seen: "set[int]" = set()
    for e in events:
        if e[0] == "w" and e[2] not in seen:
            seen.add(e[2]); regs.append(e[2])
    if len(regs) > 126:                       # codes are 7-bit; leave room for 2 delay codes
        raise ValueError(f"too many distinct OPL registers ({len(regs)}) for a DRO v2 codemap")
    code = {r: i for i, r in enumerate(regs)}
    short_code, long_code = len(regs), len(regs) + 1

    body = bytearray(); pairs = 0; total_ms = 0
    for e in events:
        if e[0] == "d":
            d = e[1]; total_ms += d
            full = d // 256
            while full > 0:                   # long delay encodes (val+1)*256 ms
                chunk = min(256, full)
                body += bytes([long_code, chunk - 1]); pairs += 1; full -= chunk
            rem = d % 256
            if rem:                           # short delay encodes (val+1) ms
                body += bytes([short_code, rem - 1]); pairs += 1
        else:
            _, b, reg, val = e
            body += bytes([code[reg] | (0x80 if b else 0), val]); pairs += 1

    hdr = bytearray(b"DBRAWOPL")
    hdr += struct.pack("<HH", 2, 0)                       # version 2.0
    hdr += struct.pack("<I", pairs)                       # iLengthPairs
    hdr += struct.pack("<I", total_ms)                    # iLengthMS
    # hwType / format / compression / shortDelayCode / longDelayCode / codemapLen.
    # adplay derives OPL2-vs-OPL3 from the register stream, so hwType is moot.
    hdr += bytes([0, 0, 0, short_code, long_code, len(regs)])
    hdr += bytes(regs)                                    # codemap
    return bytes(hdr) + bytes(body)


async def _render_adlib(path: Path, subsong: int = 0, *,
                        live_key: str | None = None,
                        expected_seconds: float = 0.0) -> Path:
    """Render an AdLib / OPL2 FM tune to WAV with AdPlug (``_adlib_player``:
    oplvoices, or ``adplay``'s disk writer).

    A player that crashes ends the render: with music up to there, that is
    the render and the track is marked partial (``unplayable.note_cut``);
    without, a 422 says the player crashed on the tune — no other subsong is
    tried.

    Output: 44.1 kHz / stereo / 16-bit signed LE — matches the other rendered
    formats so the cache + cast pipeline treat them uniformly.  adplay renders
    the tune once (AdPlug reports the song's end) then exits; a tune whose
    player never reports an end is stopped at ``_ADLIB_MAX_S`` with a fade.

    Multi-song AdLib formats (notably Westwood ``.adl`` — Dune II, Kyrandia)
    have an EMPTY subsong 0, with the music in a later subsong.  When the caller
    doesn't pin a subsong we render subsong 0 and, if it's silent, probe the next
    few subsongs for the first that actually produces audio — otherwise the
    server would stream a ~0.01 s silent clip that "plays" but is useless.

    ``live_key``: the asked subsong renders as a live render (``_LiveWav``,
    the Nuked OPL3 core needs ~2 s for 3 minutes), played while adplay
    writes it once it proves audible; a subsong that turns out empty stops
    being offered and the probe of the next ones runs as before (no
    listener is attached to silence).  ``expected_seconds``: the tune's
    stored length, when known (the header is then exact from byte 0).
    """
    binary = await asyncio.to_thread(_adlib_player)
    if not binary:
        raise HTTPException(
            501,
            "adplay (AdPlug) not installed — AdLib/OPL formats (id IMF, ROL, "
            "CMF, D00, RAD, …) require it.  Run SoniqBoom's install.sh, which "
            "installs AdPlug 2.4 (or 'brew install adplay' on macOS, 'apt install "
            "adplay' on Debian/Ubuntu).",
        )

    # DOSBox Raw OPL: adplay's auto-detect only handles DRO v2; the older DRO v1
    # (no version field) it rejects as "unknown filetype".  Losslessly rewrite a
    # v1 capture as v2 (OPL register stream preserved verbatim) and render that.
    def _dro_prepare() -> "tuple[Path, Path | None]":
        """(what adplay renders, the v2 rewrite to remove or None) — reads the
        source: on the playback pool, never on the loop (a network drive)."""
        try:
            with open(path, "rb") as fh:
                head = fh.read(12)
        except OSError:
            head = b""
        if head[:8] != b"DBRAWOPL" or _dro_is_v2(head):
            return path, None
        tmp = None
        try:
            v2 = _dro_v1_to_v2(path.read_bytes())   # may raise — no temp file created yet
            with tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".dro", delete=False) as t:
                tmp = Path(t.name)                  # register NOW so the finally always cleans up
                t.write(v2)
            return tmp, tmp
        except Exception as exc:        # noqa: BLE001 — fall back to raw file
            log.warning("DRO v1→v2 transcode failed for %s: %s", path, exc)
            return path, tmp
    render_path, dro_tmp = await _pb_at(path, _dro_prepare)

    try:
        # adplay exits 0 even when AdPlug can't decode the tune (e.g. a Sierra
        # .sci whose <prefix>patch.003 bank is missing → header-only ~44-byte WAV)
        # or when the requested subsong is empty (~2 KB / 0.01 s).  Both used to
        # slip past the old ``size < 1024`` guard or stream as silence; gate on
        # real audio LENGTH + amplitude instead.
        # Unpinned (subsong 0), a split-second stub is not the music: no
        # listener before ``_ADLIB_MIN_AUDIO_S`` of sound (``_wav_is_audible``).
        kind = "oplvoices" if _is_oplvoices(binary) else "adlib"
        fmt = "imf" if path.suffix.lower() == ".imf" else "adlib"
        if kind == "oplvoices":
            _unplayable.renderer_ran(kind, fmt)
        ended: dict = {}

        async def played(wav: Path) -> Path:
            """``wav`` is the render: a cut one is noted, a whole one ends the note."""
            if ended.get("crash"):
                await _unplayable.note_cut(kind, _wav_audio_seconds(wav), fmt)
            else:
                _unplayable.clear_cut()
            return wav

        out = await _render_adlib_one(
            binary, render_path, subsong, live_key, expected_seconds=expected_seconds,
            min_audible_seconds=_ADLIB_MIN_AUDIO_S if subsong == 0 else 0.0, ended=ended)
        if _wav_is_audible(out):
            return await played(out)

        size0 = 0
        try:
            size0 = out.stat().st_size
        except OSError:
            pass
        out.unlink(missing_ok=True)

        # Header-only (< 1 KB) ⇒ AdPlug decoded nothing at all (missing bank /
        # unsupported) — probing other subsongs won't help.  A tiny non-header
        # clip ⇒ an empty subsong of a multi-song file — probe the next few.
        if subsong == 0 and size0 >= 1024 and not ended.get("crash"):
            for ss in range(1, _ADLIB_MAX_SUBSONG_PROBE + 1):
                cand = await _render_adlib_one(binary, render_path, ss, ended=ended)
                if _wav_is_audible(cand):
                    return await played(cand)
                cand.unlink(missing_ok=True)
                if ended.get("crash"):
                    break
        if ended.get("crash"):
            log.warning("%s crashed (signal %d) on %s", Path(binary).name, ended["crash"], path)
            raise _unplayable.refusal(
                kind, 422, "The AdLib player (AdPlug) crashed on this tune, so it can’t be "
                "played here. The file itself may be fine.", -ended["crash"])

        # Human-readable reason, distinguished by what adplay produced:
        #   size0 < 1 KB  → adplay decoded NOTHING (header-only WAV): a missing
        #                   companion bank (for bank formats) or an undecodable
        #                   / corrupt file (for the rest).
        #   size0 ≥ 1 KB  → adplay decoded the tune but it's silent/near-empty:
        #                   an empty or corrupt tune (or an all-empty multi-song).
        if size0 < 1024:
            if path.suffix.lower() in _ADLIB_COMPANION_GLOBS:
                detail = ("This file needs a companion instrument bank (e.g. "
                          "standard.bnk / patch.003 / insts.dat) that wasn't "
                          "found next to it in the archive or folder.")
            else:
                detail = ("This file couldn't be decoded — it looks corrupt or "
                          "is an unsupported AdLib variant.")
        else:
            detail = "This file is empty or corrupt — it contains no audio."
        raise HTTPException(422, detail)
    finally:
        if dro_tmp is not None:
            dro_tmp.unlink(missing_ok=True)


async def _render_imf(path: Path, subsong: int = 0, *,
                      live_key: str | None = None,
                      expected_seconds: float = 0.0) -> Path:
    """Render a ``.imf`` file, disambiguating the overloaded extension.

    Two unrelated formats share ``.imf``:
      * **Imago Orpheus** — a PC tracker module (decoded by openmpt123).
      * **id Software / Apogee IMF** — an OPL2 FM register dump (Wolfenstein 3D,
        Commander Keen, Duke Nukem …) decoded by AdPlug.

    Imago Orpheus carries an ``IM10`` signature at offset 0x3C (60); id IMF does
    not — so we read that signature and route to the right renderer.
    ``live_key`` / ``expected_seconds`` go to the AdLib render (openmpt123
    renders a module in a fraction of a second — never live).
    """
    # Sniff the 64-byte header off the event-loop thread.  _render_imf is
    # awaited inline by the conversion-cache render path (conversion_cache
    # does ``await render_fn()`` on the loop), so even a sub-millisecond
    # synchronous file read belongs in an executor — blocking the loop is
    # exactly the failure class hardened against elsewhere this release.
    def _sniff() -> bytes:
        try:
            with open(path, "rb") as fh:
                return fh.read(64)
        except OSError:
            return b""
    head = await asyncio.get_running_loop().run_in_executor(None, _sniff)
    if len(head) >= 64 and head[60:64] == b"IM10":
        return await _render_tracker(path, subsong=subsong)   # Imago Orpheus
    return await _render_adlib(path, subsong=subsong,          # id/Apogee AdLib IMF
                               live_key=live_key, expected_seconds=expected_seconds)


def _tell_track_updated(track_id: str) -> None:
    """Open pages re-read the track (``track_updated``), in the background: a
    render stored its length after they took the placeholder — their queue,
    playlist and Track Info would keep it.  Best-effort; needs the loop."""
    try:
        from soniqboom.api import library
        _bg_keep(asyncio.get_running_loop().create_task(
            library.broadcast_track_updated(track_id), name=f"track-updated[{track_id}]"))
    except Exception:                                       # noqa: BLE001
        log.debug("track-updated broadcast failed", exc_info=True)


async def _backfill_rendered_duration(track_id: str, track, wav_path,
                                      placeholder: float | None = None, *,
                                      subsong: int = 0,
                                      authoritative: bool = False,
                                      sink: "list | None" = None,
                                      rev: "int | None" = None) -> float | None:
    """Persist a render-only tune's REAL length once we've rendered it; return it.

    The scanner can't know a render-only format's length without rendering, so it
    stores a per-format placeholder and the library list shows e.g. "3:00"/"5:00".
    But the renderer runs to the song's natural end, so the served/probed WAV
    carries the true length — read it from the WAV header (cheap, header-only) and
    write it back via the store (AOF-journalled, so it survives restart; a rescan
    that resets the placeholder simply re-triggers this).

    Covers AdLib (180s placeholder), GME/chiptune — NSF/SPC/GBS/VGM/… —
    (``settings.sid_default_duration``), and tracker (pass ``placeholder=0`` so it
    only backfills when the scan's openmpt123 probe returned nothing).
    ``placeholder`` defaults to the AdLib 180s.  Gated on it, so the WRITE is a
    no-op once a real duration is stored (``stored<=0`` always backfills).

    ``subsong`` (the tune index rendered): the track's duration describes its
    DEFAULT tune (``default_tune_index``), so a render of any other tune is
    never written (returns None).  ``authoritative`` (uade:
    the render is the only length source) also corrects an already-stored value
    that is off by ≥ 0.5 s.  ``sink``: collect ``(track_id, fields)`` instead of
    writing, so a batch caller can write them in one store update.  ``rev``
    (uade: its render revision): stored with the length as ``duration_rev``,
    also when the length itself is unchanged.  A changed length written here
    (no ``sink``) is told to the open pages (``_tell_track_updated``).
    Returns the real length in seconds, or None.  Best-effort — a duration
    cosmetic must never break playback.
    """
    try:
        if track is None or subsong != default_tune_index(track_id, track):
            return None
        if placeholder is None:
            from soniqboom.core.metadata import _ADLIB_DEFAULT_DURATION
            placeholder = float(_ADLIB_DEFAULT_DURATION)
        meta = track.__dict__ if hasattr(track, "__dict__") else {}
        stored = float(meta.get("duration") or 0)
        if (not authoritative and stored > 0
                and abs(stored - float(placeholder)) > 0.01):
            return stored  # already carries a real, non-placeholder duration
        real = round(_wav_audio_seconds(wav_path), 2)
        if real <= 0:
            return None
        fields: dict = {}
        if abs(real - stored) >= 0.5:
            fields["duration"] = real
        if rev is not None and meta.get("duration_rev") != rev:
            fields["duration_rev"] = rev
        if fields:
            if sink is not None:
                sink.append((track_id, fields))
            else:
                from soniqboom.core.store import get_store
                get_store().update_track_fields(track_id, fields)
                if "duration" in fields and stored > 0:
                    # (a stored scrubber waveform is that of the old length)
                    get_store().forget_waveforms([track_id])
                if "duration" in fields:
                    _tell_track_updated(track_id)
            if "duration" in fields:
                log.debug("Rendered duration backfilled: %s -> %.2fs", track_id, real)
        return real
    except Exception:
        return None


async def _backfill_tune_length(track_id: str, tune: int, wav_path) -> "float | None":
    """Write tune ``tune``'s rendered length into the record's
    ``tune_lengths`` (0 = unknown for the tunes not rendered yet) — a
    GoatTracker song's / FamiTracker module's tunes, whose lengths only their
    render tells.  Journaled; best-effort; returns the length."""
    try:
        from soniqboom.core.store import get_store
        rec = get_store().get_track(track_id)
        n = _tune_count(rec)
        if not n or not 0 <= int(tune) < n:
            return None
        real = round(await asyncio.to_thread(_wav_audio_seconds, wav_path), 2)
        if real <= 0:
            return None
        cur = rec.get("tune_lengths")
        lens = ([float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
                 for v in cur[:n]] if isinstance(cur, list) else [])
        lens += [0.0] * (n - len(lens))
        if abs(lens[tune] - real) >= 0.5:
            lens[tune] = real
            get_store().update_track_fields(track_id, {"tune_lengths": lens})
        return real
    except Exception:                                   # noqa: BLE001
        return None


async def _resolve_adlib_local_path(track_id: str, path_str: str, *,
                                    lane: str = "stream",
                                    uade: bool | None = None) -> Path | None:
    """Resolve a (possibly remote, possibly zip-member) AdLib track to a local
    renderable file path — the subset of ``stream_track``'s resolution that
    AdLib tunes need.  AdLib files are tiny, so fetching a remote one purely to
    probe its length is cheap (unlike big media, which prewarm deliberately
    skips).  Returns the local Path, or None if it couldn't be resolved.
    ``lane`` is the remote-read priority lane of every fetch (the duration
    probe passes ``"scan"``, never the lane a listener's play waits on).
    ``uade`` is ``_render_ident``'s verdict for the track (a loose remote
    Amiga module is fetched with its companion halves); None decides by name.
    """
    loop = asyncio.get_running_loop()
    is_remote = is_remote_path(path_str)
    from soniqboom.core.filesource import is_member_path, split_member
    if is_remote and is_member_path(path_str):
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        zip_rel, member = split_member(remote_path) or remote_path.split("::", 1)
        source = get_source(scan_root)
        local_zip = await loop.run_in_executor(
            None, functools.partial(
                _remote_zip.archive_for_member, scan_root, zip_rel, member, source,
                lane=lane, companion=_archive_companion_filter(member)),
        )
        return await _get_or_extract_zip_member(
            f"{local_zip}::{member}", track_id,
            bank_fallback=_make_zip_bank_fallback(remote=(zip_rel, source), lane=lane),
        )
    if is_remote:
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        source = get_source(scan_root)
        # uade Amiga modules: fetch module + companion halves into one dir.
        if uade is None:
            uade = _render_ident(path_str)[1]
        if source is not None and uade:
            mat = await _materialize_loose_remote_uade(
                track_id, scan_root, remote_path, source, lane=lane,
            )
            if mat is not None:
                return mat
        globs = _ADLIB_COMPANION_GLOBS.get(Path(remote_path).suffix.lower())
        if globs and source is not None:
            mat = await _materialize_loose_remote_adlib(
                track_id, scan_root, remote_path, source, globs, lane=lane,
            )
            if mat is not None:
                return mat
        local = await loop.run_in_executor(
            None, functools.partial(get_cache().fetch, scan_root, remote_path, source,
                                    lane=lane),
        )
        return Path(local) if local else None
    if "::" in path_str:
        return await _get_or_extract_zip_member(
            path_str, track_id,
            bank_fallback=_make_zip_bank_fallback(local_zip=path_str.split("::")[0]),
        )
    return Path(path_str)


async def _materialize_loose_remote_uade(
    track_id: str, scan_root: str, remote_path: str, source, *,
    lane: str = "stream",
) -> Path | None:
    """A loose uade Amiga module on a remote share, materialized WITH its
    companion halves (TFMX ``smpl.X`` etc.) in one local dir — the per-file
    remote cache would otherwise split the pair apart.  Same-directory,
    case-insensitive sibling matching (eagleplayers resolve companions
    case-insensitively themselves).  Returns None → caller falls back to a
    plain single-file fetch (fine for the many companion-less formats).
    """
    import posixpath
    loop = asyncio.get_running_loop()
    rp = remote_path.replace("\\", "/")
    tune_base = posixpath.basename(rp)
    rdir = posixpath.dirname(rp)
    wanted = {s.lower() for s in _uade_formats.companion_sibling_names(tune_base)}
    out_dir = _zip_extract_dir() / f"{track_id}.uade"
    tune_out = out_dir / tune_base
    try:
        st = await loop.run_in_executor(None, source.stat, remote_path)
        # (":c2" — the companions a module names inside itself are fetched
        # too; a folder made before that is made again.  ":b1" — a Hippel
        # COSO song's shared instrument file is fetched too, so such a
        # song's folder made before that is made again.)
        marker_val = f"{getattr(st, 'size', '')}:{getattr(st, 'mtime', '')}:c2"
        if _uade_formats.coso_bank_for(tune_base):
            marker_val += ":b1"
    except Exception:
        marker_val = ""
    lock = await _zip_lock_for(track_id)
    marker = out_dir / ".loose_marker"

    def _fresh() -> bool:
        if not (tune_out.exists() and marker.exists()):
            return False
        text = marker.read_text()
        if text == marker_val:
            return True
        # A folder a companion couldn't be fetched for is used as it is for
        # an hour, then made again (``_install``): not re-fetched on every play.
        head, sep, at = text.rpartition("|partial|")
        try:
            return bool(sep) and head == marker_val and time.time() - float(at) < 3600
        except ValueError:
            return False

    async with lock:
        if _fresh():
            _register_adlib_extract(track_id, out_dir)   # same budget/LRU pool
            return tune_out

    def _fetch() -> "tuple[Path, list[tuple[str, Path]], int] | None":
        # The network part runs WITHOUT the extract lock: a play must never
        # queue behind a prewarm's (scan-lane) download of the same tune.
        # The remote cache dedupes the downloads themselves.
        from soniqboom.core.remote_cache import get_cache
        try:
            entries = source.list_dir(rdir)
        except Exception:
            entries = []
        sibs = []
        for e in entries:
            if getattr(e, "is_dir", False):
                continue
            base = posixpath.basename(
                (getattr(e, "name", "") or "").replace("\\", "/"))
            if base and base.lower() in wanted:
                sibs.append(
                    (base, getattr(e, "path", None) or posixpath.join(rdir, base)))
        try:
            local = get_cache().fetch(scan_root, remote_path, source, lane=lane)
        except Exception:
            return None
        # A companion the module names inside itself (a YM-ST replay routine,
        # spelled otherwise in the folder) — ``xpk.stage_for_uade`` links it
        # under the name the module asks for.
        try:
            with open(local, "rb") as fh:
                named = _uade_formats.embedded_companions(
                    fh.read(_uade_formats._EMBEDDED_SCAN))
        except OSError:
            named = ()
        if named:
            keys = {_uade_formats.companion_key(n) for n in named}
            have = {b.lower() for b, _ in sibs}
            for e in entries:
                if getattr(e, "is_dir", False):
                    continue
                base = posixpath.basename(
                    (getattr(e, "name", "") or "").replace("\\", "/"))
                if (base and base.lower() not in have
                        and _uade_formats.companion_key(base) in keys):
                    sibs.append(
                        (base, getattr(e, "path", None) or posixpath.join(rdir, base)))
                    have.add(base.lower())
        # The sample folder the player loads from (a Sonix score's
        # ``Instruments``, ZoundMonitor's ``Samples`` up to two folders above
        # — ``uade_formats.companion_dirs``): its files go into that folder
        # beside the module (``Instruments/x.instr``).
        try:
            lp = Path(local)
            body = lp.read_bytes() if lp.stat().st_size <= 4_000_000 else b""
        except OSError:
            body = b""
        for want, up, stems in _uade_formats.companion_dirs(tune_base, body):
            d, d_entries = rdir, entries
            for level in range(up + 1):
                hit = next((e for e in d_entries if getattr(e, "is_dir", False)
                            and posixpath.basename((getattr(e, "name", "") or "")
                                                   .replace("\\", "/").rstrip("/")).lower()
                            == want.lower()), None)
                if hit is not None:
                    sub = getattr(hit, "path", None) or posixpath.join(
                        d, posixpath.basename(getattr(hit, "name", "")))
                    try:
                        files = [f for f in source.list_dir(sub)
                                 if not getattr(f, "is_dir", False)]
                    except Exception:
                        files = []
                    picked = []
                    for f in files:
                        base = posixpath.basename(
                            (getattr(f, "name", "") or "").replace("\\", "/"))
                        stem = base.rsplit(".", 1)[0].lower() if "." in base else base.lower()
                        if base and (stems is None or stem in stems or base.lower() in stems):
                            picked.append((base, getattr(f, "path", None)
                                           or posixpath.join(sub, base),
                                           int(getattr(f, "size", 0) or 0)))
                    if stems is None and (
                            len(picked) > _uade_formats._FOLDER_ALL_MAX_FILES
                            or any(p[2] <= 0 for p in picked)        # (size unknown)
                            or sum(p[2] for p in picked) > _uade_formats._FOLDER_ALL_MAX_BYTES):
                        picked = []              # (not a sample folder this size)
                    sibs += [(f"{want}/{b}", rp) for b, rp, _ in picked]
                    break
                parent = posixpath.dirname(d) or "/"
                if level == up or parent == d:
                    break
                d = parent
                try:
                    d_entries = source.list_dir(d)
                except Exception:
                    d_entries = []
        got, missed = [], 0
        for base, sib_path in sibs:
            for attempt in (1, 2):          # (a dropped FTP transfer: once more)
                try:
                    got.append((base, get_cache().fetch(scan_root, sib_path, source,
                                                        lane=lane)))
                    break
                except Exception as exc:
                    if attempt == 2:
                        missed += 1
                        log.info("Companion %s of %s not fetched: %s",
                                 sib_path, remote_path, exc)
        return local, got, missed

    fetched = await loop.run_in_executor(None, _fetch)
    if fetched is None:
        return None
    async with lock:
        if _fresh():                  # another caller installed it meanwhile
            _register_adlib_extract(track_id, out_dir)
            return tune_out

        def _install() -> Path | None:
            import shutil
            local, got, missed = fetched
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copyfile(local, tune_out)
            except Exception:
                shutil.rmtree(out_dir, ignore_errors=True)
                return None
            for base, lp in got:
                try:
                    dest = out_dir / base                  # (``Instruments/x``: a folder)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(lp, dest)
                except Exception:
                    missed += 1
            # A companion the folder lists but that couldn't be fetched: the
            # folder is used, but marked complete only for an hour (``_fresh``)
            # — a later play fetches again instead of every play failing on it.
            marker.write_text(marker_val if not missed
                              else f"{marker_val}|partial|{time.time():.0f}")
            return tune_out

        tune = await loop.run_in_executor(None, _install)
        if tune is not None:
            _register_adlib_extract(track_id, out_dir)
            try:
                await asyncio.to_thread(_zip_evict_until_under_budget)
            except Exception:
                log.exception("UADE loose-remote eviction failed")
        return tune


async def _materialize_loose_remote_adlib(
    track_id: str, scan_root: str, remote_path: str, source, globs, *,
    lane: str = "stream",
) -> Path | None:
    """A loose (non-zip) AdLib tune on a remote share needs its companion bank in
    the SAME directory (Sierra .sci → patch.003, ROL .bnk, KSM insts.dat), but
    the per-file remote cache pulls siblings to separate hash-keyed paths, so
    adplay can't find the bank.  Fetch the tune + every matching sibling bank
    from the remote directory into one local ``{track_id}.adlib`` dir and return
    the tune's path there.  Returns None (caller falls back to a plain fetch) if
    no matching companion sibling is present.  An MDX song fetches only the PDX
    file its header names (none: None, nothing but the song is read).
    """
    import fnmatch
    import posixpath
    loop = asyncio.get_running_loop()
    out_dir = _zip_extract_dir() / f"{track_id}.adlib"
    rp = remote_path.replace("\\", "/")
    tune_base = posixpath.basename(rp)
    rdir = posixpath.dirname(rp)
    tune_out = out_dir / tune_base
    try:
        st = await loop.run_in_executor(None, source.stat, remote_path)
        marker_val = f"{getattr(st, 'size', '')}:{getattr(st, 'mtime', '')}"
    except Exception:
        marker_val = ""
    lock = await _zip_lock_for(track_id)
    marker = out_dir / ".loose_marker"

    def _fresh() -> bool:
        return (tune_out.exists() and marker.exists()
                and marker.read_text() == marker_val)

    async with lock:
        if _fresh():
            # Cache hit — re-account (post-restart the in-memory budget is empty
            # though the dir persists) + bump LRU recency, mirroring the flat path.
            _register_adlib_extract(track_id, out_dir)
            return tune_out

    # An MDX song needs only the PDX file it names (a Modland folder holds up
    # to 60 of them): set from the song's header in ``_fetch``.
    want: "dict[str, str | None]" = {"name": None}

    def _scan_companions(d: str, exclude_base: "str | None") -> list:
        try:
            entries = source.list_dir(d)
        except Exception:
            return []
        found = []
        for e in entries:
            if getattr(e, "is_dir", False):
                continue
            base = posixpath.basename((getattr(e, "name", "") or "").replace("\\", "/"))
            if base and base != exclude_base and any(
                fnmatch.fnmatch(base.lower(), g.lower()) for g in globs
            ) and (want["name"] is None or base.lower() == want["name"]):
                found.append((base, getattr(e, "path", None) or posixpath.join(d, base)))
        return found

    def _fetch() -> "tuple[bytes, list[tuple[str, bytes]]] | None":
        # Network reads WITHOUT the extract lock (AdLib tunes and banks are
        # tiny): a play must never queue behind a prewarm's (scan-lane) read.
        from soniqboom.core.remote_cache import get_cache
        tune_bytes = None
        if tune_base.lower().endswith(tuple(_MDX_STREAM_EXTS)):
            from soniqboom.core.metadata import mdx_header
            tune_bytes = Path(get_cache().fetch(scan_root, remote_path, source,
                                                lane=lane)).read_bytes()
            head = mdx_header(tune_bytes[:8192])
            if not head or not head[1]:
                return None             # names no PDX: the plain fetch serves it
            want["name"] = head[1].lower()
        sibs = _scan_companions(rdir, tune_base)
        # If the tune's own dir has no companion bank, walk up a few parents
        # and use the closest one found — collections keep one standard.bnk at
        # a root with the ROLs in subfolders (see _ADLIB_BANK_PARENT_LEVELS).
        if not sibs:
            parent = rdir
            for _ in range(_ADLIB_BANK_PARENT_LEVELS):
                parent = posixpath.dirname(parent)
                if not parent or parent in ("/", "."):
                    break
                sibs = _scan_companions(parent, None)
                if sibs:
                    break
        if not sibs:
            return None
        # Through the remote cache: a bank / PSF lib shared by a whole game's
        # tunes is downloaded once, and a replay whose extract dir was evicted
        # needs no network (a catalogue tune — core/catalogue.py — may be read
        # only from the cache outside a play).
        if tune_bytes is None:
            tune_bytes = Path(get_cache().fetch(scan_root, remote_path, source,
                                                lane=lane)).read_bytes()
        got = []
        for base, sib_remote in sibs:
            try:
                got.append((base, Path(get_cache().fetch(scan_root, sib_remote, source,
                                                         lane=lane)).read_bytes()))
            except Exception:
                continue
        return tune_bytes, got

    fetched = await loop.run_in_executor(None, _fetch)
    if fetched is None:
        return None
    async with lock:
        if _fresh():                  # another caller installed it meanwhile
            _register_adlib_extract(track_id, out_dir)
            return tune_out

        def _install() -> Path:
            import shutil
            tune_bytes, got = fetched
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            tune_out.write_bytes(tune_bytes)
            for base, data in got:
                try:
                    (out_dir / base).write_bytes(data)
                except Exception:
                    continue
            marker.write_text(marker_val)
            return tune_out

        tune = await loop.run_in_executor(None, _install)
        if tune is not None:
            _register_adlib_extract(track_id, out_dir)
            try:
                await asyncio.to_thread(_zip_evict_until_under_budget)
            except Exception:
                log.exception("AdLib loose-extract eviction failed")
        return tune


# A uade duration probe renders the whole tune at full quality anyway, so it
# keeps that render in the conversion cache (the first play of a probed row is
# then an instant hit, and a click DURING the probe attaches to the live
# render instead of starting a second one) — while the cache has room: past
# this fraction of ``conversion_cache_max_bytes`` it stays a throw-away probe,
# so browsing a big folder can't flush the renders people actually play.
_UADE_PROBE_KEEP_FRACTION = 0.5
_UADE_PROBE_EST_BYTES = 64 * 1024 * 1024      # ≈ 6 min of 44.1 kHz stereo WAV


def _uade_probe_can_keep() -> bool:
    from soniqboom.core import conversion_cache as _cc
    try:
        limit = int(settings.conversion_cache_max_bytes) * _UADE_PROBE_KEEP_FRACTION
    except (TypeError, ValueError):
        return False
    return _cc._total_bytes + _UADE_PROBE_EST_BYTES < limit


async def _probe_one_rendered_duration(track_id: str, *,
                                       sink: "list | None" = None,
                                       allow_full_render: "bool | None" = None,
                                       ) -> float | None:
    """Render a render-only tune once, JUST to learn its length, persist it, and
    return it.  Covers AdLib/id-IMF, GME chiptunes (NSF/SPC/GBS/VGM/AY/KSS/…),
    HVL, PSF, SC68 and the uade (Amiga) family.  The WAV is thrown away (a
    probe, not a play, so it never pollutes the conversion cache with multi-MB
    renders) — except for uade while the cache has headroom and "Prepare
    upcoming tracks" (``render_prewarm``) is on, where the render IS the
    play's render (see ``_UADE_PROBE_KEEP_FRACTION``), registered at the
    eviction end of the cache so it never pushes out a played render.
    Without headroom a uade probe still renders nothing when the tune's
    render is in the cache or under way (a play, a prewarm): it reads that
    one's length — after waiting for it, holding no slot (a share visitor's
    render waits for a ``_bg_render_sem`` turn itself).
    Returns None for other formats, already-known durations, or render
    failures (e.g. a missing companion bank → 422, which just leaves the
    placeholder in place).  ``sink`` collects the duration write for a
    batched store update.

    ``allow_full_render`` (default: the ``render_prewarm`` setting) False
    skips the families whose length only a full render can tell — Amiga
    (uade, incl. SidMon ``.sid``), HVL, SC68, PSF (incl. Dreamcast ``.dsf``):
    they return None and learn their length on first play.

    The source is resolved BEFORE a background render slot is taken — a
    download must never sit on one — and remote reads go on the ``"scan"``
    lane, one probe download per share at a time; a remote archive member is
    probed only when its archive is already cached locally (a row's length is
    not worth pulling a whole archive across the share).  Only the renderer
    run holds the ``PRIO_PROBE`` slot.
    """
    track = await get_track(track_id)
    if track is None:
        return None
    path_str = getattr(track, "path", "") or ""
    ext, _uade_named = _render_ident(path_str, track)
    is_adlib = ext in _ADLIB_EXTS or ext == ".imf"
    is_gme = ext in _GME_EXTS_STREAM
    is_uade = ext in _UADE_EXTS or _uade_named
    is_hvl = ext in _HVL_EXTS
    is_sc68 = ext in _SC68_EXTS
    # Bare .dsf might be a Dreamcast rip — decidable only once local.
    is_psf = ext in _PSF_STREAM_EXTS
    maybe_dreamcast = ext == ".dsf"
    # A bare .sid may be Amiga SidMon (no PSID magic) — probe-eligible, but
    # only decidable after the file is local; real C64 PSID bails below.
    maybe_sidmon = ext in _SID_EXTS and not is_uade
    if not (is_adlib or is_gme or is_uade or is_hvl or is_sc68 or is_psf
            or maybe_sidmon or maybe_dreamcast):
        return None
    if allow_full_render is None:
        allow_full_render = _prewarm_enabled()
    if not allow_full_render and (is_uade or is_hvl or is_sc68 or is_psf
                                  or maybe_sidmon or maybe_dreamcast):
        return None        # low-power: no full renders just to learn a length
    if is_gme:
        placeholder = float(settings.sid_default_duration)
    elif (is_uade or is_hvl or is_sc68 or is_psf
            or maybe_sidmon or maybe_dreamcast):
        placeholder = 0.0   # render-only formats carry no scan-time duration
    else:
        from soniqboom.core.metadata import _ADLIB_DEFAULT_DURATION
        placeholder = float(_ADLIB_DEFAULT_DURATION)
    meta = track.__dict__ if hasattr(track, "__dict__") else {}
    stored = float(meta.get("duration") or 0)
    if stored > 0 and abs(stored - placeholder) > 0.01:
        return stored  # already a real duration — nothing to probe
    share_gate = _remote_prewarm_gate(path_str)
    if share_gate is not None and "::" in path_str and not _remote_bytes_local(path_str):
        return None           # never fetch a whole remote archive for one length
    from soniqboom.core import catalogue
    if not catalogue.fetch_ok(path_str, "scan"):
        return None           # a catalogue tune is fetched only when played
    wav = None
    key = None
    cached_path = None
    under_way = None
    pinned = False
    try:
        try:
            if share_gate is not None:
                # One probe download per share; a cancelled probe keeps the
                # share's turn until its (unstoppable) download ends.
                async with share_gate:
                    local = await _hold_until_done(_resolve_adlib_local_path(
                        track_id, path_str, lane="scan", uade=_uade_named))
            else:
                local = await _resolve_adlib_local_path(track_id, path_str, lane="scan",
                                                        uade=_uade_named)
        except Exception:
            return None
        if local is None:
            return None
        if "::" in path_str or share_gate is not None:
            _zip_pin(track_id)    # the extract / materialized dir outlives the render
            pinned = True
        if maybe_sidmon:
            if await asyncio.to_thread(_is_c64_sid, local):
                return None       # real C64 — HVSC owns those durations
            is_uade = True
        if maybe_dreamcast and not is_psf:
            if not await asyncio.to_thread(_dsf_is_dreamcast, local):
                return None       # Sony DSD stream — not render-only
            is_psf = True
        if (is_psf and ext == ".psf"
                and not await asyncio.to_thread(_psf_has_magic, local)):
            is_psf, is_uade = False, True     # Amiga SoundFactory module
        _cut = await asyncio.to_thread(okt_cut_route, ext, True, local) if is_uade else None
        if _cut is not None:  # a cut Oktalyzer module: libopenmpt's length, never a uade render
            return await okt_cut_note(track_id, _cut, local)
        # ``keep``: rendered under the PLAY's key and as a live render — a
        # click meanwhile attaches (and streams it), the first play after is a
        # cache hit.  Kept alive, so a cancelled probe request can't fail a
        # play already waiting on this render — the probe then keeps its slot
        # until the render ends.  ``cold``: a probe is not a play — the new
        # entry sits at the eviction end until someone plays it.  Pinned until
        # its length is read, so that cold slot can't be evicted before the
        # backfill reads it.
        keep = is_uade and allow_full_render and _uade_probe_can_keep()
        async with _bg_render_sem.slot(PRIO_PROBE):
            # The length stored is the DEFAULT tune's: a multi-tune file's
            # first tune that isn't empty (probed once, ``ensure_default_tune``).
            fam = "gme" if is_gme else "sc68" if is_sc68 else "uade" if is_uade else None
            track = await _bare_play_track(track_id, track, local, fam)
            d = default_tune_index(track_id, track)
            base = await _uade_resolve_base(track_id, track, local, d) if is_uade else 0
            if keep:
                from soniqboom.core.conversion_cache import pin
                key = uade_cache_key(track_id, d, base)
                pin(key)
            if is_gme:
                wav = await _render_gme(local, subsong=gme_slot(track, d))
            elif ext == ".imf":
                wav = await _render_imf(local)
            elif is_hvl:
                wav = await _render_hvl(local)
            elif is_psf:
                wav = await _render_psf(local)
            elif is_sc68:
                wav = await _render_sc68(local, subsong=d)
            elif keep:
                from soniqboom.core.conversion_cache import get_or_render
                task = asyncio.ensure_future(get_or_render(
                    track_id=track_id, format_type="uade", subsong=d,
                    render_fn=lambda: _render_uade(local, subsong=d, live_key=key,
                                                   subsong_base=base),
                    variant=uade_cache_variant(d, base), cold=True))
                task.add_done_callback(lambda f: f.cancelled() or f.exception())
                _bg_keep(task)
                cached_path, _hit = await _hold_until_done(task)
            elif is_uade:
                # No room to keep a render — but the play's render of this
                # tune, cached or under way right now (waited for below), is
                # read instead of rendering it a second time.  Pinned like a
                # kept one until its length is read; ``touch=False``: a probe
                # is not a play.
                from soniqboom.core.conversion_cache import (
                    get_cached, inflight_event, pin)
                key = uade_cache_key(track_id, d, base)
                pin(key)
                under_way = inflight_event(key)
                if under_way is None:
                    cached_path = await get_cached(key, touch=False)
                    if cached_path is None:
                        wav = await _render_uade(local, subsong=d, with_vu=False,
                                                 subsong_base=base)
            else:
                wav = await _render_adlib(local)
        if under_way is not None:
            # Outside the slot: the render waited for may itself be waiting
            # for one (a share visitor's, a channel's).  It stored nothing
            # (failed, stopped): the probe's own throw-away render after all.
            await under_way.wait()
            cached_path = await get_cached(key, touch=False)
            if cached_path is None:
                async with _bg_render_sem.slot(PRIO_PROBE):
                    wav = await _render_uade(local, subsong=d, with_vu=False,
                                             subsong_base=base)
        # Reading the length and the store write happen outside the slot.
        _rev = _uade_render_rev() if is_uade else None
        if keep or cached_path is not None:
            return await _backfill_rendered_duration(
                track_id, track, cached_path, placeholder, subsong=d,
                authoritative=True, sink=sink, rev=_rev)
        return await _backfill_rendered_duration(track_id, track, wav, placeholder,
                                                 subsong=d, sink=sink, rev=_rev)
    except HTTPException:
        return None      # undecodable / missing bank — leave the placeholder
    except Exception:
        return None
    finally:
        if key is not None:
            from soniqboom.core.conversion_cache import unpin
            unpin(key)
        if pinned:
            try:
                _zip_unpin(track_id)
            except Exception:
                pass
        if wav is not None:
            try:
                Path(wav).unlink()
            except OSError:
                pass


# ── MIDI rendering ────────────────────────────────────────────────────────────
# A MIDI-family song plays on one of four synths (``midi_synth_for``): the
# SoundFont through FluidSynth (Standard MIDI files only), or through
# midirender (soniqboom/native/midirender) an OPL3 (libADLMIDI, Nuked OPL3),
# an OPN2 (libOPNMIDI, Nuked OPN2) or an MT-32 / CM-32L (libmt32emu, with the
# user's ROMs — ``settings.mt32_rom_dir``).  The synth and its settings are
# part of the render's cache key (``midi_variant``: the SoundFont's path, as
# before, for FluidSynth's).

MIDIRENDER_REV = 1                  # renders made before a change are made again
_GAME_MIDI_RENDER_EXTS = frozenset({*_md_exts.GAME_MIDI_EXTS, ".mus", _DMXMUS_ROUTE})
# The OPL3 FM bank (libADLMIDI's embedded banks, by the start of their name —
# ``midirender -L``) a game format's songs were written for: AIL's for XMI and
# GMF, HMI's for HMI / HMP, DMXOPL3 (a free remake of Doom's instruments — the
# originals aren't included) for DMX MUS; Standard MIDI on OPL3: the Fat Man's
# General MIDI set of the Windows 9x OPL3 driver.
# (A GMF song named ``.mus`` is rendered with ``.gmf``'s bank under the
# ``.mus`` cache variant — ``_midirender_song_args``: a change of ``.gmf``'s
# bank needs ``MIDIRENDER_REV`` bumped to reach those renders.)
_OPL3_BANKS = {".xmi": "AIL (The Fat Man 2op set, default AIL)",
               ".gmf": "AIL (The Fat Man 2op set, default AIL)",
               ".klm": "AIL (The Fat Man 2op set, default AIL)",
               ".hmi": "HMI (Descent, Asterix)", ".hmp": "HMI (Descent, Asterix)",
               ".mus": "WOPL (DMXOPL3 bank by Sneakernets)",
               _DMXMUS_ROUTE: "WOPL (DMXOPL3 bank by Sneakernets)"}
_OPL3_GM_BANK = "WOPL (The Fat Man 2op set; Win9x)"
_MIDI_SYNTH_NAMES = {"opl3": "OPL3", "opn2": "OPN2", "mt32": "MT-32"}


_MIDIRENDER_SMF: "dict[tuple, bool]" = {}


def midirender_smf_ok() -> bool:
    """Does the installed midirender write a song as a Standard MIDI File
    (``-s midi``: 1.1 and later — ``midirender -L`` names it among its
    synths)?  Blocking; asked once per binary."""
    binary = _find_renderer(settings.midirender_path, "midirender")
    if not binary:
        return False
    try:
        st = os.stat(binary)
        key = (binary, st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    got = _MIDIRENDER_SMF.get(key)
    if got is None:
        got = False
        try:
            r = forksafe.run([binary, "-L"], capture_output=True, timeout=20)
            first = (r.stdout or b"").decode("utf-8", "replace").split("\n", 1)[0]
            got = first.startswith("synths=") and "midi" in first[7:].strip().split(",")
        except (OSError, subprocess.SubprocessError):
            got = False
        _MIDIRENDER_SMF.clear()
        _MIDIRENDER_SMF[key] = got
    return got


def midi_synth_for(path) -> str:
    """The synth the MIDI-family file ``path`` (a path or a suffix) plays on
    now: "soundfont", "opl3", "opn2" or "mt32" — ``settings.midi_synth`` for
    a Standard MIDI file, ``settings.game_midi_synth`` for a game format
    (never the SoundFont: FluidSynth reads Standard MIDI files only); a KLM
    song (OPL register writes) always OPL3."""
    s = str(path)
    ext = s.lower() if s.startswith(".") and "/" not in s else Path(s).suffix.lower()
    if ext == ".klm":
        return "opl3"
    if ext in _GAME_MIDI_RENDER_EXTS:
        synth = str(getattr(settings, "game_midi_synth", "opl3") or "opl3").lower()
        return synth if synth in ("opl3", "opn2", "mt32") else "opl3"
    synth = str(getattr(settings, "midi_synth", "soundfont") or "soundfont").lower()
    return synth if synth in ("soundfont", "opl3", "opn2", "mt32") else "soundfont"


def _midirender_args(path, synth: str) -> list[str]:
    """midirender's synth options for ``path`` on ``synth``: OPL3 with the
    format's bank (``_OPL3_BANKS``), OPN2 with its own, one chip for a game
    format (the one card its music was written for), two for a Standard MIDI
    file; the MT-32 with the ROM folder."""
    s = str(path)
    ext = s.lower() if s.startswith(".") and "/" not in s else Path(s).suffix.lower()
    chips = "1" if ext in _GAME_MIDI_RENDER_EXTS else "2"
    if synth == "opl3":
        return ["-s", "opl3", "-b", _OPL3_BANKS.get(ext, _OPL3_GM_BANK), "-c", chips]
    if synth == "opn2":
        return ["-s", "opn2", "-c", chips]
    return ["-s", "mt32", "-R", str(getattr(settings, "mt32_rom_dir", "") or "")]


def _midirender_song_args(path: Path, synth: str) -> list[str]:
    """``_midirender_args`` for the render of the file ``path`` itself: a GMF
    song named ``.mus`` (Simon the Sorcerer's ``MOD<n>.MUS``) plays with the
    bank GMF songs play with, not DMX MUS's.  (Its cache key stays the
    ``.mus`` one — ``midi_variant`` goes by the name, which is all some of
    its callers have: the track is part of the key.)  Blocking (a 16-byte
    read)."""
    if Path(path).suffix.lower() == ".mus":
        try:
            with open(path, "rb") as fh:
                head = fh.read(16)
        except OSError:
            head = b""
        if _md_exts.is_gmf_song(head):
            return _midirender_args(".gmf", synth)
    return _midirender_args(path, synth)


def _mt32_rom_tag(folder: str) -> str:
    """What ties an MT-32 render to the ROMs it was made with: the folder and
    its modification time (ROMs swapped in it change it).  Blocking (a
    stat)."""
    import hashlib
    if not folder:
        return ""
    try:
        return f"{hashlib.sha256(folder.encode()).hexdigest()[:8]}:{os.stat(folder).st_mtime_ns}"
    except OSError:
        return ""


def midi_variant(path) -> str:
    """The cache variant of a render of the MIDI-family file ``path`` now
    (``conversion_cache._cache_key``'s ``soundfont_path``): the SoundFont's
    path for FluidSynth (the key every MIDI render had before), else
    midirender's synth options, its revision and — for the MT-32 — its ROMs
    (``_mt32_rom_tag``).  Blocking (the SoundFont / ROM folder stat)."""
    synth = midi_synth_for(path)
    if synth == "soundfont":
        from soniqboom.config import get_active_soundfont
        sf = get_active_soundfont()
        return str(sf) if sf else ""
    args = [a for a in _midirender_args(path, synth) if a != "-R"]
    if synth == "mt32":
        args = ["-s", "mt32", _mt32_rom_tag(str(getattr(settings, "mt32_rom_dir", "") or ""))]
    return "midirender:" + " ".join(args) + f" r{MIDIRENDER_REV}"


async def midi_variant_async(path) -> str:
    """``midi_variant`` off the event loop (the SoundFont's stat is
    ``config.active_soundfont_async``'s, as before)."""
    if midi_synth_for(path) == "soundfont":
        from soniqboom.config import active_soundfont_async
        sf = await active_soundfont_async()
        return str(sf) if sf else ""
    return await _pb(midi_variant, path)


def midi_renderer_name(path) -> str:
    """The renderer a MIDI-family file plays through now (X-Rendered):
    "fluidsynth" or "midirender"."""
    return "fluidsynth" if midi_synth_for(path) == "soundfont" else "midirender"


# An XMIDI file holding several songs (``metadata.xmidi_tune_fields``): each
# song that plays a note is a tune of its own — the record's ``subsongs``, the
# song each tune plays ``tune_slots`` (midirender ``-n``).  Its renders are
# keyed per tune (``midi_cache_key``); every other MIDI-family file keeps the
# one key it always had, and renders with the command it always had.

def _midi_tuned(track) -> bool:
    """Is ``track`` a MIDI-family file played tune by tune (several songs)?"""
    return _tune_count(track) > 1


def _midi_tune(track, index: "int | None") -> int:
    """The tune a render of ``index`` of the MIDI-family file ``track`` is
    (and is keyed as): 0 but for a file played tune by tune, where an index
    past its last tune is the last (as ``midi_song_args`` plays it)."""
    n = _tune_count(track)
    return min(max(0, int(index or 0)), n - 1) if n > 1 else 0


def midi_cache_key(track_id: str, track, subsong: int, variant: "str | None") -> str:
    """The conversion-cache key of tune ``subsong`` (an index) of the MIDI-family
    file ``track_id`` on the synth ``variant`` (``midi_variant``) names."""
    return _ck(track_id, "midi", _midi_tune(track, subsong), variant,
               tuned=_midi_tuned(track))


def midi_song_args(track, index: int) -> "list[str]":
    """midirender's ``["-n", song]`` for tune ``index`` of an XMIDI file whose
    record lists its songs (``tune_slots``) — none for one whose single tune
    is its first song, nor for any other file.  ``track``: the record, or its
    id (read from the store).  O(1)."""
    if isinstance(track, str):
        try:
            from soniqboom.core.store import get_store
            track = get_store().get_track(track)
        except Exception:                               # noqa: BLE001 — never fails a render
            return []
    slots = _tfield(track, "tune_slots")
    if not isinstance(slots, list) or not slots or slots == [0]:
        return []
    song = slots[min(max(0, int(index or 0)), len(slots) - 1)]   # (past the last tune: the last)
    return ["-n", str(song)] if isinstance(song, int) else []


async def xmidi_tunes(track_id: str, track, path: "Path | None", ext: str):
    """An XMIDI file's songs read from the local file ``path`` before it is
    rendered, for a record scanned before they were listed
    (``tune_list_backfill``): a play of it renders a tune that plays.  The
    track as it is now; unchanged for another format or a record that lists
    them."""
    if ext != ".xmi" or track is None or _tfield(track, "tune_slots") is not None:
        return track
    return await tune_list_backfill(track_id, track, path, ext)


async def xmidi_list_found(items: "list[tuple[str, dict]]") -> None:
    """Before XMIDI song lists (``(track id, fields)``) are written: the
    renders of the files that hold several tunes made under the file's one
    key (song 0) are dropped — ``key_matches`` would take them for every
    tune's from then on.  Renders already keyed per tune stay."""
    multi = [tid for tid, f in items if int(f.get("subsongs") or 0) > 1]
    if multi:
        from soniqboom.core.conversion_cache import purge_untuned_entries_for
        with contextlib.suppress(Exception):
            await purge_untuned_entries_for(multi, "midi")


def xmidi_list_written(track_id: str, fields: dict) -> None:
    """After an XMIDI song list was written: a can't-play mark its bare play
    earned before (its song 0, a song without a note, "played nothing") is
    taken off when its tune 1 is another song."""
    slots = fields.get("tune_slots")
    if isinstance(slots, list) and slots and slots[0] != 0:
        with contextlib.suppress(Exception):
            _unplayable.clear(track_id, "its songs were listed: tune 1 is a song that plays")


async def midi_tune_plan(track_id: str, track, path: "Path | None", ext: str,
                         index: "int | None") -> tuple:
    """``(track, tune, tuned, song_args)`` of a render of tune ``index`` of
    the MIDI-family file ``path`` (routed as ``ext``): the track after
    ``xmidi_tunes``, the tune its key names (0 but for an XMIDI file
    holding several songs — ``tuned``) and midirender's ``-n`` for it."""
    track = await xmidi_tunes(track_id, track, path, ext)
    tune = _midi_tune(track, index)
    return track, tune, _midi_tuned(track), midi_song_args(track, tune)


_MT32_STATE: "dict[tuple, dict]" = {}
_MT32_STATE_MAX = 16


def mt32_rom_state(folder: "str | None" = None) -> dict:
    """The MT-32 ROM folder's state: ``{"state": "not_set"}`` (empty),
    ``{"state": "invalid", "error": …}`` (not a folder, no midirender, or
    libmt32emu finds no usable control + PCM ROM pair in it) or ``{"state":
    "ok", "machine", "control", "pcm"}`` — midirender's ``-V``
    (libmt32emu identifies the images by content).  Remembered per folder
    and modification time.  Blocking (a short subprocess)."""
    folder = str(folder if folder is not None else getattr(settings, "mt32_rom_dir", "") or "")
    if not folder.strip():
        return {"state": "not_set"}
    try:
        st = os.stat(folder)
    except OSError:
        return {"state": "invalid", "error": "The folder can't be found."}
    import stat as _stat
    if not _stat.S_ISDIR(st.st_mode):
        return {"state": "invalid", "error": "That is not a folder."}
    binary = _find_renderer(settings.midirender_path, "midirender")
    if not binary:
        return {"state": "invalid", "error": "midirender is not installed."}
    memo_key = (folder, st.st_mtime_ns, binary)
    hit = _MT32_STATE.get(memo_key)
    if hit is not None:
        return dict(hit)
    try:
        r = forksafe.run([binary, "-V", folder], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return {"state": "invalid", "error": "midirender didn't answer."}
    info = {}
    for line in (r.stdout or b"").decode("utf-8", "replace").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            info.setdefault(k.strip(), v.strip())
    if r.returncode == 0 and info.get("machine"):
        out = {"state": "ok", "machine": info["machine"], "control": info.get("control", ""),
               "pcm": info.get("pcm", "")}
    elif r.returncode == 4:
        out = {"state": "invalid", "error": "This midirender was built without MT-32."}
    else:
        why = {"no PCM ROM": "There is a control ROM but no PCM ROM.",
               "no control ROM": "There is a PCM ROM but no control ROM.",
               "no MT-32 ROMs": "No MT-32 or CM-32L ROM image is in the folder.",
               "the control and PCM ROMs are of different machines":
                   "The control and PCM ROMs are of different machines."}
        out = {"state": "invalid",
               "error": why.get(info.get("error", ""), "No usable MT-32 ROMs are in the folder.")}
    if len(_MT32_STATE) >= _MT32_STATE_MAX:
        _MT32_STATE.clear()
    _MT32_STATE[memo_key] = dict(out)
    return out


async def _render_midirender(path: Path, synth: str, *, live_key: "str | None" = None,
                             expected_seconds: float = 0.0,
                             song_args: "list[str] | tuple" = ()) -> Path:
    """Render the MIDI-family file ``path`` on ``synth`` ("opl3" / "opn2" /
    "mt32") with midirender to a temp WAV, 44.1 kHz stereo: the song once to
    its end, then its release / reverb tail until silence (at most 6 s).  It
    writes as it renders: ``live_key`` plays it meanwhile.  ``song_args``:
    the song of a file holding several (``midi_song_args``).  No midirender: a
    501; the MT-32 with no ROM folder set: a 501, with one libmt32emu finds
    no ROMs in: a 503 (``mt32_rom_state``)."""
    kind = f"{_MIDI_SYNTH_NAMES[synth]} MIDI"
    binary = _find_renderer(settings.midirender_path, "midirender")
    if not binary:
        raise HTTPException(501, "midirender not installed — game MIDI songs (XMI, MUS, HMI) "
                                 "and the OPL3 / OPN2 / MT-32 synths require it. Re-run "
                                 "install.sh, or set renderers.midirender_path.")
    if synth == "mt32":
        state = await _pb(mt32_rom_state)
        if state["state"] == "not_set":
            raise HTTPException(501, "MT-32 ROMs not set — an administrator chooses the folder "
                                     "holding the MT-32 control and PCM ROMs in Settings › "
                                     "Renderers › MIDI synths.")
        if state["state"] != "ok":
            raise HTTPException(503, f"MT-32 ROMs not usable: {state.get('error', '')} Check "
                                     "the MT-32 ROM folder in Settings › Renderers › MIDI "
                                     "synths.")
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, *await _pb(_midirender_song_args, path, synth), *song_args, str(path),
           tmp_wav.name]
    _unplayable.renderer_ran("midirender", "midi")
    if live_key:
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind=kind, timeout=600,
                                  expected_seconds=expected_seconds)
    await _await_renderer(cmd, Path(tmp_wav.name), timeout=600, kind=kind)
    return Path(tmp_wav.name)


async def _render_midi(path: Path, *, live_key: str | None = None,
                       song_args: "list[str] | tuple" = ()) -> Path:
    """Render MIDI file to a temp WAV via FluidSynth and return the path —
    or through midirender, on the synth the file plays on now
    (``midi_synth_for``: ``_render_midirender``; ``song_args``: the song of
    an XMIDI file holding several — a game format, never FluidSynth's).

    ``live_key``: a live render (``_LiveWav``) — fluidsynth writes its WAV
    as it renders (first audio ~0.2 s in, a 3-minute song in ~1.5 s), and
    the growing file plays meanwhile.  Its length is unknown until the end
    (the song plus the instruments' release tail).  A RIFF MIDI file is
    given to FluidSynth as the Standard MIDI file it holds."""
    synth = midi_synth_for(path)
    if synth != "soundfont":
        return await _render_midirender(Path(path), synth, live_key=live_key,
                                        song_args=song_args)
    binary = _find_renderer(settings.fluidsynth_path, "fluidsynth")
    if not binary:
        raise HTTPException(501, "FluidSynth not installed")

    from soniqboom.config import get_active_soundfont, missing_soundfont

    def _soundfont():
        # (stats — the SoundFont may be on an external or network drive: off
        # the loop, and looked up once)
        sf = get_active_soundfont()
        return sf, (None if sf else missing_soundfont())
    soundfont, gone = await _pb(_soundfont)
    if not soundfont:
        if gone:
            # (the name only: every listener reads this, the server's path is
            # the admin's — Renderers → Soundfonts says where it was)
            raise HTTPException(503, f"The chosen SoundFont “{Path(gone).name}” can't be "
                                     "found — reconnect its drive, or choose another one "
                                     "under Settings › Renderers › Soundfonts.")
        raise HTTPException(501, "No soundfont available — upload one in Settings › Renderers › Soundfonts")

    smf = None
    if Path(path).suffix.lower() == ".rmi":
        def _unwrap() -> Path:
            raw = _md_exts.riff_midi_data(_md_exts._read_head(Path(path), _md_exts._RMI_MAX))
            if raw is None:
                raise HTTPException(422, "This RIFF MIDI file holds no Standard MIDI file.")
            with tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".mid", delete=False) as t:
                t.write(raw)
            return Path(t.name)
        smf = await _pb_at(path, _unwrap)

    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()

    cmd = [
        binary,
        "-ni",                # no interactive shell
        "-a", "file",         # file audio driver
        "-T", "wav",          # output format
        "-F", tmp_wav.name,   # write to temp file
        str(soundfont),
        str(smf or path),
    ]

    try:
        if live_key:
            return await _tail_render(cmd, Path(tmp_wav.name), live_key,
                                      kind="MIDI", timeout=600)
        await _await_renderer(cmd, Path(tmp_wav.name), timeout=600, kind="MIDI")
        return Path(tmp_wav.name)
    finally:
        if smf is not None:
            smf.unlink(missing_ok=True)


# ── Tracker module rendering ─────────────────────────────────────────────────

def _old_med(head: bytes) -> bool:
    """MED 2 / 3 / 4 (``MED\\x02``–``MED\\x04``): the pre-OctaMED format
    libopenmpt can't read (it reads MMD0–MMD3) — zxtune plays it."""
    return head[:3] == b"MED" and head[3:4] in (b"\x02", b"\x03", b"\x04")


# An early Digital Sound Interface Kit module (``DSM\x10``): milkyrender
# (MilkyPlay) plays it (``_render_dsik_v1``); without it no installed engine
# reads it (libopenmpt, uade, zxtune all refuse it).
_DSM_EARLY_MAGIC = b"DSM\x10"
_DSM_EARLY_DETAIL = ("This Digital Sound Interface Kit module is an early DSM variant "
                     "that only milkyrender plays, and milkyrender isn't installed. With "
                     "Docker, pull the current SoniqBoom image (it includes milkyrender); "
                     "on a native install, re-run install.sh (it builds milkyrender) or "
                     "set its path under Settings › Renderers › Advanced: engine paths.")


def _dsik_v1_milky(path: Path) -> bool:
    """Does milkyrender render the file at ``path`` (an early DSIK module —
    ``DSM\\x10`` — with milkyrender installed: ``_render_tracker``)?
    Blocking (reads 4 bytes)."""
    try:
        with open(path, "rb") as fh:
            if fh.read(4) != _DSM_EARLY_MAGIC:
                return False
    except OSError:
        return False
    return bool(_find_renderer(settings.milkyrender_path, "milkyrender"))


async def _render_dsik_v1(binary: str, path: Path, *,
                          live_key: "str | None" = None) -> Path:
    """Render DSIK v1 module ``path`` with ``milkyrender`` (MilkyPlay —
    soniqboom/native/milkyrender, ``core/milkyrender.render_cmd``) to a temp
    WAV, 48 kHz 16-bit stereo: to the song's natural end, with a 100 ms
    fade where it jumps back.  The render's length is known before it starts
    (``milkyrender --length``, run with mixing off) and is the exact length
    the live WAV states; ``live_key``: as a live render (``_tail_render``),
    played while it renders.  A module milkyrender refuses ("damaged DSIK
    module: …") is a 422 naming the damage, a diagnosed refusal
    (``_renderer_failure``, ``core/unplayable``)."""
    from soniqboom.core import milkyrender as _milky
    expected = await _pb_at(path, _milky.length_seconds, binary, path) or 0.0
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    out = await _tail_render(_milky.render_cmd(binary, path, tmp_wav.name),
                             Path(tmp_wav.name), live_key, kind="DSIK", timeout=600,
                             expected_seconds=expected, exact=expected > 0,
                             rate=_milky.RATE)
    _unplayable.renderer_ran("milkyrender", "tracker")   # (the tracker render that plays is its)
    return out


# What openmpt123 writes: 32-bit float at 48 kHz (its own default, named so
# a change of default can't change it) — libopenmpt mixes in float and a
# loud module goes past full scale without clipping; the live WAV a
# listener plays while the render runs is float too (``_LiveWav``).
_TRACKER_RATE = 48000
_TRACKER_RENDER_ARGS = ("--float", "--samplerate", str(_TRACKER_RATE))
# libopenmpt fades a song out over 100 ms where it ends (``play.at_end`` =
# fadeout): a render runs this much past the length it reports — the length
# a render is promised includes it, so the fade is never cut off.
_OPENMPT_END_FADE_S = 0.1
# A module length libopenmpt computed is believed up to this long (a WAV
# holds 4 GiB: 3.1 hours of float stereo at 48 kHz).
_TRACKER_MAX_EXPECTED_S = 3 * 3600.0


async def tracker_render_plan(path: Path, subsong: int = 0,
                              data: "bytes | None" = None) -> dict:
    """What ``_render_tracker`` asks openmpt123 for, for tune ``subsong`` of
    the module at ``path`` (``data``: its bytes, read here when None) — the
    voice mixer's tracker runs (``api/voices.py``) render from the same plan:

    ``data`` (the bytes), ``args`` (openmpt123's options after
    ``_TRACKER_RENDER_ARGS``: the Amiga resampler ctls, ``--subsong``,
    ``--end-time`` / ``--repeat``), ``cut_kw`` (the capture's
    ``stop_after_s`` / ``fade_s``), ``expected_s`` (the render's length, 0
    unknown), ``vu_repeat`` / ``vu_total`` (the VU pass of a looped render)
    and ``end_at`` (where a song-end loop first repeats, or None)."""
    if data is None:
        try:
            data = await _pb_at(path, path.read_bytes)
        except OSError:
            data = b""
    plan = None
    if data:
        from soniqboom.core import openmpt_vu
        plan = await asyncio.to_thread(openmpt_vu.plan, data, subsong)
    play_s, end_at, n_subsongs = plan if plan else (0.0, None, 0)
    # A loop count / fade set (``render_options.tracker_ending``): the song's
    # passes are planned in-process (its restart position as a time).
    n_loops, fade_s = _render_options.tracker_ending()
    loop_plan = None
    if n_loops and end_at is None and data:
        from soniqboom.core import openmpt_vu
        loop_plan = await asyncio.to_thread(openmpt_vu.loop_plan, data, subsong)

    # (the Amiga resampler setting — ``render_options.openmpt_ctl_args`` —
    # changes only the modules libopenmpt treats as Amiga ones)
    args = list(_render_options.openmpt_ctl_args())
    if subsong > 0 or n_subsongs > 1:
        # Each subsong of a module with several is a tune of its own — tune 0
        # its first (openmpt123 without ``--subsong`` plays them all in turn).
        args.extend(["--subsong", str(subsong)])
    cut_kw: dict = {}
    expected_s = play_s + _OPENMPT_END_FADE_S if play_s > 0 else 0.0
    vu_repeat, vu_total = 0, 0.0
    if end_at is not None:
        # Ended as libopenmpt ends a song that jumps back: the music up to
        # the loop point, then its 100 ms fade over what follows (or the fade
        # set).  openmpt123 is stopped a little after that (``--end-time``) —
        # the capture stops it at the fade's end anyway.
        end_fade = fade_s if n_loops else _OPENMPT_END_FADE_S
        stop = end_at + end_fade
        args.extend(["--end-time", f"{stop + 0.5:.3f}"])
        cut_kw = {"stop_after_s": stop, "fade_s": end_fade}
        expected_s = stop
    elif loop_plan is not None:
        # ``n_loops`` passes, then the fade over the start of the next one
        # (``--repeat n_loops`` plays that pass; the capture cuts it).
        once, restart = loop_plan
        stop = once + (n_loops - 1) * (once - restart) + fade_s
        if 0 < stop <= _TRACKER_MAX_EXPECTED_S:
            args.extend(["--repeat", str(n_loops)])
            cut_kw = {"stop_after_s": stop, "fade_s": fade_s}
            expected_s = stop
            vu_repeat, vu_total = n_loops, stop
    # The length is exact: libopenmpt's own computed length, and the capture
    # is cut there (``stop_after_s`` — the render lands within milliseconds of
    # it; ``_LiveWav.finish`` pads a few ms short).  So every client may play
    # the growing file, not only the web player: a Subsonic / DLNA ``raw``
    # first play starts on the render's first audio instead of its end — which
    # matters since the Amiga resampler (2.3.0) renders about 12× slower than
    # libopenmpt's own interpolation (a 96 s module: 1.25 s instead of 0.1 s).
    if expected_s > 0 and not cut_kw:
        cut_kw = {"stop_after_s": expected_s, "fade_s": 0.0}
    return {"data": data, "args": args, "cut_kw": cut_kw, "expected_s": expected_s,
            "vu_repeat": vu_repeat, "vu_total": vu_total, "end_at": end_at}


async def _render_tracker(path: Path, subsong: int = 0, *,
                          live_key: "str | None" = None) -> Path:
    """Render tracker module to a temp WAV via openmpt123 and return the path.

    Routed by content first: an old MED module (``_old_med``) renders through
    zxtune (``_render_zxtune_capped``); an early DSIK module (``DSM\\x10``)
    through milkyrender (``_render_dsik_v1``) — a 422 naming it
    (``_DSM_EARLY_DETAIL``) when milkyrender isn't installed.

    Tune ``subsong`` is libopenmpt subsong N; in a module with several
    subsongs each is a tune of its own, tune 0 its first (``openmpt_vu.plan``
    — ``openmpt123`` alone would play them all one after another).

    The render's length is libopenmpt's (``openmpt_vu.plan``) plus
    the 100 ms fade libopenmpt ends a song with (``_OPENMPT_END_FADE_S``), but
    a module that ends in a song-end loop (``openmpt_vu.song_end_loop``: one
    closing block repeated sample for sample 8 or more times) stops where
    the loop first repeats, faded out over the next 100 ms as libopenmpt
    ends a song that jumps back.

    openmpt123 writes its WAV (32-bit float, 48 kHz) as it renders; the
    audio is copied into our own float WAV as it comes (``_tail_render``).
    ``live_key``: a live render (``_LiveWav``) — the growing file plays
    meanwhile, under the planned length (the web player alone is given it before the end: it is
    libopenmpt's computed length, which the render lands within a few
    milliseconds of, not a length openmpt123 itself guarantees).

    Side effect: in parallel with the audio render, we kick off a VU
    extraction pass that produces a ``.vu`` sidecar via the in-process
    libopenmpt ctypes binding.  The sidecar lands next to the returned WAV
    (the conversion cache moves the WAV from temp to its final home; the VU
    sidecar follows it).  See ``soniqboom/core/openmpt_vu.py`` and
    ``docs/vu-cache-format.md``.

    The VU pass is best-effort: failures (lib not loaded, malformed
    module, unsupported format) are swallowed and the frontend falls
    back to its FFT-spectrum visualiser.
    """
    def _head() -> bytes:
        try:
            with open(path, "rb") as fh:
                return fh.read(4)
        except OSError:
            return b""
    head = await _pb_at(path, _head)
    if head == _DSM_EARLY_MAGIC:
        milky = _find_renderer(settings.milkyrender_path, "milkyrender")
        if not milky:
            raise HTTPException(422, _DSM_EARLY_DETAIL)
        return await _render_dsik_v1(milky, path, live_key=live_key)
    if _old_med(head):
        return await _render_zxtune_capped(path, kind="MED")
    binary = _find_renderer(settings.openmpt123_path, "openmpt123")
    if not binary:
        raise HTTPException(501, "openmpt123 not installed")

    # The module's bytes, read ONCE (a flaky network share / ZIP virtual
    # path), for the length plan and the VU pass — both in-process libopenmpt.
    plan = await tracker_render_plan(path, subsong)
    data, cut_kw, expected_s = plan["data"], plan["cut_kw"], plan["expected_s"]
    vu_repeat, vu_total = plan["vu_repeat"], plan["vu_total"]
    if plan["end_at"] is not None:
        log.info("Tracker %s ends in a loop repeated note for note — rendered to "
                 "%.3f s, where the loop first repeats", path.name, plan["end_at"])

    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    tmp = Path(tmp_wav.name)
    vu_tmp = tmp.with_suffix(".vu")

    cmd = [binary, "--batch", "--quiet", "--force", *_TRACKER_RENDER_ARGS, *plan["args"],
           "-o", str(tmp), "--", str(path)]
    exact = expected_s > 0

    # Kick off the VU extraction concurrently — it runs against the
    # source module bytes via libopenmpt directly and doesn't share I/O
    # with the openmpt123 subprocess.
    vu_task: asyncio.Task | None = None
    if data:
        try:
            vu_task = asyncio.create_task(
                _extract_vu_sidecar(path, subsong, tmp, data=data,
                                    repeat=vu_repeat, total_seconds=vu_total),
                name=f"vu_extract[{path.name}]",
            )
        except Exception:
            log.debug("VU extract task scheduling failed", exc_info=True)

    out: "Path | None" = None
    try:
        # Copied as it renders into our own WAV — listened to (``live_key``)
        # or not, the same file: a cast's or Subsonic's render of the key is
        # the web player's.
        out = await _tail_render(cmd, tmp, live_key, kind="tracker", timeout=600,
                                 expected_seconds=expected_s, exact=exact,
                                 max_expected_s=_TRACKER_MAX_EXPECTED_S,
                                 float_out=True, rate=_TRACKER_RATE, **cut_kw)
    finally:
        # Let the VU pass finish (bounded), but don't block scan-complete
        # forever if libopenmpt hangs on a malformed file.
        if vu_task is not None:
            try:
                await asyncio.wait_for(vu_task, timeout=30)
            except (asyncio.TimeoutError, Exception):
                vu_task.cancel()
        # The sidecar follows the WAV the render returns (a live render's
        # is its own file); a failed render leaves none behind.
        try:
            if out is not None and out != tmp and vu_tmp.exists():
                os.replace(vu_tmp, out.with_suffix(".vu"))
            elif out is None:
                vu_tmp.unlink(missing_ok=True)
                tmp.unlink(missing_ok=True)
        except OSError:
            log.debug("VU sidecar move failed for %s", path.name, exc_info=True)
    return out


# zxtune123 has no length option, and its loop detection can run away (an
# old MED module it renders as 1:03:40 of looping, written at ~360 MB/s):
# the render is cut at the chiptune default length (``sid_default_duration``)
# with an 8 s fade, like libgme's capped tunes.  A module that ends earlier
# keeps its own end, and one that states a longer length (a VGM) is played to
# that (``_zxtune_cap_s``).
_ZXTUNE_POLL_S = 0.02
_ZXTUNE_FADE_S = 8
_ZXTUNE_WALL_S = 120.0
# zxtune123 sometimes renders nothing: for an old MED module it exited 0 after
# ~0.04 s with an empty (finished) WAV in 20 of 40 runs from the command line
# and 22 of 32 in the server, and played it in full on the others.  A run
# that ends like that is run again, in the render slot the first one took —
# up to ``_ZXTUNE_TRIES`` runs in all, none started once ``_ZXTUNE_RETRY_S``
# have passed since that slot was taken (a module that never renders, in
# quick empty runs, fails within about that); one that fails or times out is
# not.
_ZXTUNE_TRIES = 32
_ZXTUNE_RETRY_S = 4.0


def _fade_pcm16(buf: bytes, first: int, total: int, channels: int = 2) -> bytes:
    """Fade little-endian s16 PCM ``buf`` (whole frames of ``channels``) as
    frames ``first``… of a ``total``-frame linear fade-out: frame ``k`` of
    the fade is scaled by ``(total - k) / total``.  Pure."""
    import array as _array
    import sys
    a = _array.array("h")
    a.frombytes(buf)
    if sys.byteorder == "big":
        a.byteswap()
    ch = max(1, int(channels))
    for i in range(len(a) // ch):
        g = max(0.0, (total - (first + i)) / total)
        for c in range(ch):
            a[ch * i + c] = int(a[ch * i + c] * g)
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def _fade_pcm(buf: bytes, first: int, total: int, channels: int = 2, *,
              float_: bool = False) -> bytes:
    """``_fade_pcm16`` for 16-bit PCM, or the same fade of little-endian
    32-bit float frames (``float_``).  Pure."""
    if not float_:
        return _fade_pcm16(buf, first, total, channels)
    import array as _array
    import sys
    a = _array.array("f")
    a.frombytes(buf)
    if sys.byteorder == "big":
        a.byteswap()
    ch = max(1, int(channels))
    for i in range(len(a) // ch):
        g = max(0.0, (total - (first + i)) / total)
        for c in range(ch):
            a[ch * i + c] *= g
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def _cap_and_fade_wav(wav: Path, data_bytes: int, fade_s: float) -> None:
    """Cut the 44.1 kHz stereo s16 WAV ``wav`` (a canonical 44-byte header)
    to ``data_bytes`` of audio, fade its last ``fade_s`` seconds out and
    rewrite the header sizes.  Blocking."""
    frame = 4
    data_bytes -= data_bytes % frame
    with open(wav, "r+b") as fh:
        fh.truncate(_WAV_HEADER_LEN + data_bytes)
        n = min(data_bytes, int(round(fade_s * 44100)) * frame)
        if n:
            fh.seek(_WAV_HEADER_LEN + data_bytes - n)
            faded = _fade_pcm16(fh.read(n), 0, n // frame)
            fh.seek(_WAV_HEADER_LEN + data_bytes - n)
            fh.write(faded)
        fh.seek(0)
        fh.write(_build_wav_header(44100, 2, data_bytes // frame, bits_per_sample=16))


async def _run_zxtune_to_cap(cmd: list[str], out: Path, cap_bytes: int, *,
                             kind: str, wall_s: float, slot: bool = True) -> bool:
    """Run zxtune123 ``cmd``, which writes the WAV ``out``, until it exits or
    ``out`` holds ``cap_bytes`` of audio (then it is killed).  True when the
    cap was reached; a run past ``wall_s`` is a 504, a failed one a 502.
    ``slot``: take a render slot for the run (False: the caller holds one)."""
    capped = False
    # (its stderr to a file: a refusal is classified by it — core/unplayable)
    err_f = tempfile.TemporaryFile(dir=_rtmp())
    try:
        async with (_render_sem if slot else contextlib.nullcontext()):
            proc = await forksafe.spawn(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=err_f)
            try:
                deadline = time.monotonic() + wall_s
                while proc.returncode is None:
                    try:
                        size = out.stat().st_size
                    except OSError:
                        size = 0
                    if size >= _WAV_HEADER_LEN + cap_bytes:
                        capped = True
                        break
                    if time.monotonic() > deadline:
                        raise HTTPException(504, f"{kind} render timed out")
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=_ZXTUNE_POLL_S)
                    except asyncio.TimeoutError:
                        pass
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
        try:
            err_f.seek(0)
            err_text = err_f.read(8192).decode("utf-8", "replace")
        except OSError:
            err_text = ""
    finally:
        err_f.close()
    if not capped and proc.returncode != 0:
        raise _unplayable.refusal(kind, 502, f"{kind} renderer exited with status {proc.returncode}",
                                  proc.returncode, err_text, audio=_render_has_audio(out))
    return capped


def _zxtune_cap_s(stated_s: "float | None" = None) -> int:
    """Where a zxtune123 render is cut, in seconds: the chiptune default
    length, or just past the length the file states when that is longer (the
    tune then ends by itself)."""
    cap = max(5, int(settings.sid_default_duration))
    if stated_s:
        cap = max(cap, math.ceil(stated_s) + 1)
    return min(cap, 3600)


async def _render_zxtune_capped(path: Path, *, kind: str,
                                stated_s: "float | None" = None) -> Path:
    """Render ``path`` with zxtune123 to a temp WAV, cut at
    ``sid_default_duration`` seconds (see above) or at the longer length
    ``stated_s`` the file states.  zxtune writes the file
    itself (it refuses an existing one, so the temp name is freed before each
    run); the size is watched and the process killed once the cap is reached.
    A run that ends with no audio is tried again (``_ZXTUNE_TRIES``)."""
    binary = _find_renderer(settings.zxtune123_path, "zxtune123")
    if not binary:
        raise HTTPException(501, f"zxtune123 not installed — {kind} modules require it. "
                                 "Re-run install.sh, or set renderers.zxtune123_path.")
    cap_s = _zxtune_cap_s(stated_s)
    cap_bytes = cap_s * 44100 * 4
    wall_s = _ZXTUNE_WALL_S * max(1.0, cap_s / 600)      # (a long one gets longer)
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    out = Path(tmp_wav.name)
    ok = False
    try:
        async with _render_sem:              # (one slot for every try: a retry doesn't queue)
            started = time.monotonic()
            for attempt in range(1, _ZXTUNE_TRIES + 1):
                out.unlink(missing_ok=True)
                capped = await _run_zxtune_to_cap(
                    [binary, "--silent", "--wav", f"filename={out}", str(path)], out, cap_bytes,
                    kind=kind, wall_s=wall_s, slot=False)
                if capped or _render_has_audio(out):
                    if attempt > 1:
                        log.debug("zxtune123 rendered %s on try %d", path.name, attempt)
                    break
                log.debug("zxtune123 rendered nothing for %s (try %d)", path.name, attempt)
                if time.monotonic() - started > _ZXTUNE_RETRY_S:
                    break
        if capped:
            await asyncio.wrap_future(_pb_submit(_cap_and_fade_wav, out, cap_bytes, _ZXTUNE_FADE_S))
        if not _render_has_audio(out):
            raise _unplayable.no_audio(kind)
        ok = True
        return out
    finally:
        if not ok:
            out.unlink(missing_ok=True)


async def _extract_vu_sidecar(
    src_path: Path, subsong: int, wav_path: Path, *, data: "bytes | None" = None,
    repeat: int = 0, total_seconds: float = 0.0,
) -> None:
    """Background helper: run the VU extraction pass and write the
    ``.vu`` sidecar next to *wav_path*.  Best-effort; logs on failure
    but never raises.  ``data``: the module's bytes when the caller has
    them already (else read from *src_path*).

    Runs the libopenmpt call in a thread (the ctypes calls release the
    GIL, but the whole pass is bounded and short) to avoid stalling
    the event loop on a very long module.
    """
    try:
        from soniqboom.core import openmpt_vu
        if not openmpt_vu.is_available():
            return
        loop = asyncio.get_event_loop()
        file_bytes = (data if data is not None
                      else await loop.run_in_executor(None, src_path.read_bytes))
        result = await loop.run_in_executor(
            None,
            lambda: openmpt_vu.extract_vu(
                file_bytes,
                subsong=subsong if subsong > 0 else -1,
                repeat=repeat, total_seconds=total_seconds,
            ),
        )
        if result is None or result.frames == 0:
            log.debug("VU extract for %s: no result", src_path)
            return
        # Sidecar path: same stem as the WAV with .vu extension.
        vu_path = wav_path.with_suffix(".vu")
        await loop.run_in_executor(
            None, openmpt_vu.write_sidecar, vu_path, result,
        )
        log.info(
            "VU sidecar written for %s: %d channels × %d frames @ %d Hz",
            src_path.name, result.channels, result.frames, result.sample_rate,
        )
    except Exception:
        log.warning("VU extract failed for %s", src_path, exc_info=True)


# ── UADE renderer (AHX / Hively / ~200 other Amiga formats) ───────────────
# openmpt123 doesn't decode AHX (AbyssHighestExperience) or Hively
# tracker.  uade123 — Unix Amiga Delitracker Emulator — runs the
# original Amiga player binaries through libuae and renders to WAV.
# Optional dep (``brew install uade`` on macOS, ``apt-get install uade``
# on Debian/Ubuntu); fall back to a clear 501 when missing so the UI
# can surface an install hint instead of swallowing the silence.

# AHX stays on uade123 (its AbyssHighestExperience replay works).  HVL
# (HivelyTracker, AHX's multi-channel successor) is NOT in the Homebrew uade
# player set and libopenmpt can't load it either, so it has its own renderer
# below (bundled HivelyTracker replay → hvl2wav).
from soniqboom.core import rip_repairs as _rip_repairs
from soniqboom.core import soundmon1 as _soundmon1
from soniqboom.core import uade_formats as _uade_formats
from soniqboom.core import xpk as _xpk

# .ahx plus every registered uade suffix token (song.fc13, tune.dm2, …) and
# the archive layer's appended routing extensions (mdat.X → display X.mdat).
# Amiga PREFIX-form loose files (mdat.song) don't have a token extension —
# they're caught by ``_uade_formats.classify`` at the routing sites instead.
_UADE_EXTS = {".ahx"} | {f".{_t}" for _t in _uade_formats.new_suffix_tokens()}
_HVL_EXTS = {".hvl"}


def _is_c64_sid(path: Path) -> bool:
    """True if a ``.sid`` file is a real C64 tune (PSID/RSID magic).

    Modland stores Amiga SidMon modules as ``*.sid`` too — those carry no
    PSID header and must render via uade, not sidplayfp.  Unreadable files
    return True so the legacy sidplayfp path keeps ownership of errors.
    """
    try:
        with open(path, "rb") as fh:
            return fh.read(4) in (b"PSID", b"RSID")
    except OSError:
        return True
_hvl2wav_bin: "Path | None" = None
# One lock per bundled build — two concurrent FIRST plays of different
# tracks could otherwise compile to the same output path simultaneously
# and exec a half-written binary (QA MN6).
_native_build_locks: dict[str, asyncio.Lock] = {}


def _native_build_lock(name: str) -> asyncio.Lock:
    lock = _native_build_locks.get(name)
    if lock is None:
        lock = _native_build_locks.setdefault(name, asyncio.Lock())
    return lock

# uade123 has no native "render exactly N seconds" mode — it relies on
# the player binary's end-detection.  Most AHX tunes are < 5 minutes;
# we cap at 8 to bound the worst case while leaving plenty of headroom
# for the rare longer arrangement.
_UADE_DEFAULT_TIMEOUT_S = 8 * 60
# A uade render that has produced no audio at all this long after it started
# is stopped: its player never starts (uade's Oktalyzer player on a module
# cut short ran wild for the whole ``_UADE_DEFAULT_TIMEOUT_S`` — GitHub #49;
# a render's first audio is normally there within a second).  A refusal
# (``unplayable.RenderRefusal``, ``slow``): the same on the track's next play
# marks it "can't play".
_UADE_FIRST_SOUND_S = 20.0


# Live (still-rendering) WAVs, keyed by conversion-cache key — uade's (PCM
# from a pipe) and every other renderer ``_LiveWav`` follows (fluidsynth,
# adplay, psgplay, zxtune, libgme).  Their first audio is on disk ~0.1 s in,
# so while a render runs its growing temp WAV can already be played — see
# ``_serve_live``.
#   {"path", "expected_size" (0 = length unknown), "exact" (the renderer was
#    told that length and produces it), "complete" Event, "data" Event (set
#    on the first bytes, the first audible ones, then every ~256 KB, and at
#    the end), "clean_exit" bool|None, "bytes", "audible", "bytes_per_sec"}
_UADE_LIVE: dict[str, dict] = {}
# Set (and dropped) when a render registers the live entry a waiting
# ``_await_uade_live`` asked for.
_UADE_LIVE_REGISTERED: dict[str, asyncio.Event] = {}
_UADE_RATE, _UADE_CH, _UADE_BPS = 44100, 2, 2          # uade123 -c: s16le stereo 44.1 kHz
_UADE_BYTES_PER_SEC = _UADE_RATE * _UADE_CH * _UADE_BPS
# Live renders that finished and were cached, newest last: key → bytes per
# second of their WAV, so /render-status can give a finished render's exact
# length (``duration_seconds``).  Bounded.
_LIVE_FINISHED: "OrderedDict[str, int]" = OrderedDict()
_LIVE_FINISHED_MAX = 256


class _LiveWav:
    """The canonical WAV a render writes while a listener may already play it.

    Our own 44-byte header comes first (16-bit PCM, or 32-bit float with
    ``float_``): exact when a length is
    known (``expected_seconds``; ``exact`` when the renderer itself was told
    that length and produces it, so any client may stream it — otherwise a
    stored length the render normally matches, which only the web player,
    which corrects a wrong one, is given), else — for a live render — the
    "read to the end" streaming header.  ``feed`` (or ``write`` from a worker
    thread, then ``account`` on the loop) appends PCM; with a ``live_key``
    the file is registered in ``_UADE_LIVE`` and ``audible`` is set once the
    PCM holds sound (``core.silence``) — a listener is attached only then, so
    a tune that plays only silence ends as the cache's 422, never streamed.
    ``finish`` aligns a render that lands within a second (``align_s``) of a
    promised length to it exactly — so the cached file is byte for byte the resource
    a live reader was told about — and writes the real header; ``close``
    settles the live entry and, unless the render finished, deletes the
    file."""

    def __init__(self, live_key: "str | None", *, rate: int = 44100,
                 channels: int = 2, expected_seconds: float = 0.0,
                 exact: bool = False, min_audible_seconds: float = 0.0,
                 max_expected_s: "float | None" = None, float_: bool = False,
                 align_s: float = 1.0) -> None:
        self.key = live_key
        # How far from a promised length a finished render may land and still
        # be aligned to it (``finish``).
        self._align_s = max(0.0, float(align_s))
        self.rate, self.channels = int(rate), int(channels)
        # ``float_``: 32-bit IEEE float samples (the tracker renders keep
        # libopenmpt's float output: no clipping, as it mixes) — else 16-bit.
        self.float_ = bool(float_)
        self.bits = 32 if self.float_ else 16
        self.frame_bytes = (self.bits // 8) * self.channels
        self.bytes_per_sec = self.rate * self.frame_bytes
        try:
            secs = float(expected_seconds or 0)
        except (TypeError, ValueError):
            secs = 0.0
        # ``max_expected_s``: the longest length believed (default
        # ``_UADE_MAX_EXPECTED_S``) — a renderer whose own engine computes the
        # length (libopenmpt) is believed further.
        top = _UADE_MAX_EXPECTED_S if max_expected_s is None else float(max_expected_s)
        if not (math.isfinite(secs) and 0 < secs <= top):
            secs = 0.0               # no length (or an absurd one): unknown
        self.exp_frames = (int(round(secs * self.rate))
                           if secs > (0 if exact else 1) else 0)
        self.expected_size = (_WAV_HEADER_LEN + self.exp_frames * self.frame_bytes
                              if self.exp_frames else 0)
        # ``min_audible_seconds``: sound counts only once this much audio is
        # in (an AdLib default subsong of a split second is a stub, not the
        # music — ``_render_adlib``).
        self._min_audible_bytes = int(max(0.0, min_audible_seconds) * self.bytes_per_sec)
        self.written = 0
        self.clean = False
        self._since = 0
        self._heard = False
        self.live = None
        self._meter = None
        self._pre_task = self._pre = None
        tmp = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp.close()
        self.path = Path(tmp.name)
        try:
            with open(self.path, "wb") as hf:
                if self.exp_frames or not live_key:
                    hf.write(_build_wav_header(self.rate, self.channels, self.exp_frames,
                                               bits_per_sample=self.bits, float_=self.float_))
                else:
                    # Length unknown but a listener may stream this file while
                    # it grows: RIFF and data sizes 0xFFFFFFFF = play to the
                    # end of the stream (a 0-frame header would say there is
                    # no audio).
                    hf.write(_streaming_wav_header(self.rate, self.channels, self.bits,
                                                   float_=self.float_))
            self._fh = open(self.path, "ab")
        except BaseException:
            self.path.unlink(missing_ok=True)
            raise
        if live_key:
            # Registered last: nothing below can fail, so an entry never
            # outlives a half-made file (the renderer's ``close`` settles it).
            self._meter = _AudibilityMeter(self.channels, self.rate,
                                           kind="f" if self.float_ else "h")
            self.live = {"path": self.path, "expected_size": self.expected_size,
                         "exact": bool(exact and self.exp_frames),
                         "complete": asyncio.Event(), "data": asyncio.Event(),
                         "clean_exit": None, "bytes": 0, "no_pad_on_failure": True,
                         "subscribers": 0, "audible": False,
                         "bytes_per_sec": self.bytes_per_sec,
                         "rate": self.rate, "channels": self.channels,
                         "bits": self.bits, "float": self.float_,
                         # listeners' open descriptors (``_live_open_audible``)
                         "handles": _weakref.WeakSet(), "listen": _listen_state(),
                         "stopped": False}
            _UADE_LIVE[live_key] = self.live
            reg = _UADE_LIVE_REGISTERED.pop(live_key, None)
            if reg is not None:
                reg.set()
            # Run by ``get_or_render`` for this key: stoppable once nobody
            # reads it or waits for it (``_preempt_abandoned_render``).
            from soniqboom.core import conversion_cache as _cc
            if _cc.rendering_key.get() == live_key:
                live, key = self.live, live_key
                self._pre_task = _current_task_or_none()
                self._pre = _register_preemptible(
                    self._pre_task, key=key, track_id=key.split("__", 1)[0], kind="live",
                    wanted=lambda by_play=False: _cc.wanted(key, by_play=by_play),
                    listening=lambda: any(h.fd >= 0 for h in list(live["handles"])),
                    state=live["listen"], on_stop=lambda: live.update(stopped=True))

    def _wake(self) -> None:
        if self.live is not None:
            ev = self.live["data"]
            ev.set()
            ev.clear()

    def write(self, chunk: bytes) -> None:
        """Append PCM and judge it (blocking — one thread at a time, any
        thread; ``account`` it on the loop afterwards)."""
        self._fh.write(chunk)
        self._fh.flush()
        self.written += len(chunk)
        if self._meter is not None and not self._heard and self._meter.feed(chunk):
            self._heard = True

    def account(self, nbytes: int) -> None:
        """Tell listeners about ``nbytes`` of PCM ``write`` appended (event
        loop only): wake them on the first audio and the first audible audio
        (a waiting first play answers at once), then every 256 KB."""
        if self.live is None or nbytes <= 0:
            return
        first = self.live["bytes"] == 0
        self.live["bytes"] += nbytes
        self._since += nbytes
        heard = False
        if (self._heard and not self.live["audible"]
                and self.live["bytes"] >= self._min_audible_bytes):
            self.live["audible"] = heard = True
        if heard or first or self._since >= 256 * 1024:
            self._since = 0
            self._wake()

    def feed(self, chunk: bytes) -> None:
        """``write`` + ``account`` (event loop)."""
        self.write(chunk)
        self.account(len(chunk))

    def finish(self) -> Path:
        """The render ended cleanly: align it to a promised length it lands
        within ``align_s`` of, write the real header, and return the file."""
        self._fh.close()
        written = self.written
        fb = self.frame_bytes
        if self.exp_frames:
            exp_bytes = self.exp_frames * fb
            if 0 < abs(written - exp_bytes) <= self._align_s * self.bytes_per_sec:
                with open(self.path, "r+b") as hf:
                    if written > exp_bytes:
                        hf.truncate(_WAV_HEADER_LEN + exp_bytes)
                    else:
                        hf.seek(_WAV_HEADER_LEN + written)
                        hf.write(b"\x00" * (exp_bytes - written))
                written = exp_bytes
        frames = written // fb
        with open(self.path, "r+b") as hf:
            if frames * fb != written:
                hf.truncate(_WAV_HEADER_LEN + frames * fb)
            hf.seek(0)
            hf.write(_build_wav_header(self.rate, self.channels, frames,
                                       bits_per_sample=self.bits, float_=self.float_))
        self.written = frames * fb
        if self.live is not None:
            self.live["bytes"] = self.written
        self.clean = True
        return self.path

    def abandon(self) -> None:
        """Stop offering this file to listeners (nobody is reading it: it
        never became audible) while the render goes on another way."""
        if self.live is not None:
            self.live["clean_exit"] = False
            self.live["complete"].set()
            self.live["data"].set()
            if _UADE_LIVE.get(self.key) is self.live:
                _UADE_LIVE.pop(self.key, None)
            self.live = None

    def close(self) -> None:
        """Settle the live entry (complete; dropped now when the render
        failed, once the cache holds the file when it finished) and delete
        the file of a render that didn't finish.  Idempotent."""
        _unregister_preemptible(self._pre_task, self._pre)
        try:
            self._fh.close()
        except Exception:
            pass
        if self.live is not None:
            live, self.live = self.live, None
            live["clean_exit"] = self.clean
            live["complete"].set()
            live["data"].set()
            if not self.clean:
                if _UADE_LIVE.get(self.key) is live:
                    _UADE_LIVE.pop(self.key, None)
            else:
                _LIVE_FINISHED[self.key] = self.bytes_per_sec
                _LIVE_FINISHED.move_to_end(self.key)
                while len(_LIVE_FINISHED) > _LIVE_FINISHED_MAX:
                    _LIVE_FINISHED.popitem(last=False)
                _drop_live_after_store(self.key, live)
        if not self.clean:
            self.path.unlink(missing_ok=True)


# How often ``_tail_render`` looks for new output, and how much of the
# renderer's growing file it holds back while the renderer runs: a writer may
# append a trailing chunk (zxtune's 128-byte tag block) as it closes, before
# it patches its header's data size — one of up to this size is never copied
# as audio (after the exit the patched data size bounds the copy).
_TAIL_POLL_S = 0.02
_TAIL_HOLDBACK = 8192


def _tail_fmt(head: bytes) -> "tuple[dict, int] | None":
    """``({"tag", "channels", "rate", "bits"}, data_offset)`` from the start
    of a renderer's RIFF/WAVE output, or None until its data chunk header is
    in (a header may still be being written)."""
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, fmt = 12, None
    while pos + 8 <= len(head):
        cid = head[pos:pos + 4]
        size = int.from_bytes(head[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"fmt " and body + 16 <= len(head):
            tag = int.from_bytes(head[body:body + 2], "little")
            if tag == 0xFFFE and size >= 26 and body + 26 <= len(head):
                tag = int.from_bytes(head[body + 24:body + 26], "little")
            fmt = {"tag": tag,
                   "channels": int.from_bytes(head[body + 2:body + 4], "little"),
                   "rate": int.from_bytes(head[body + 4:body + 8], "little"),
                   "bits": int.from_bytes(head[body + 14:body + 16], "little")}
        elif cid == b"data":
            return (fmt, body) if fmt is not None else None
        pos = body + size + (size & 1)
    return None


async def _tail_render(cmd: list[str], src: Path, live_key: "str | None", *, kind: str,
                       timeout: float, require_audio: bool = True,
                       env: "dict | None" = None, expected_seconds: float = 0.0,
                       exact: bool = False, min_audible_seconds: float = 0.0,
                       stop_after_s: float = 0.0, fade_s: float = 0.0,
                       max_expected_s: "float | None" = None,
                       float_out: bool = False, rate: int = 44100,
                       new_session: bool = False, stop_on_silence_s: float = 0.0,
                       align_s: float = 1.0, planned: bool = False) -> Path:
    """Run renderer ``cmd``, which writes a WAV (16-bit PCM, or 32-bit float
    with ``float_out``) to ``src`` as it
    renders, and copy its audio into a live WAV (``_LiveWav`` registered
    under ``live_key``, made with ``expected_seconds`` / ``exact`` /
    ``min_audible_seconds``; ``planned``: a looping render cut at just that
    length, which a share link's page may be told) while it does — polled every ``_TAIL_POLL_S`` —
    so a listener can play the render before it ends.

    Returns the live WAV's finished file (``src`` is deleted).  A renderer whose
    output isn't what ``live`` declares (another rate / channel count /
    sample format) is never offered live: the render completes and its own
    file is returned, exactly as without a listener.  A non-zero exit is the
    usual ``_renderer_failure``; an exit 0 without audio a 422 (unless
    ``require_audio`` is False: the caller judges the empty result).  On any
    failure ``src`` and the live file are deleted and the live entry says
    the render failed (a listener's stream is aborted, not padded).

    While the renderer runs, the last ``_TAIL_HOLDBACK`` bytes of its file
    are not copied: a trailing chunk of up to that size it appends at close
    (zxtune's tag block), before patching its header's data size, is never
    taken for audio; at the end the patched data size bounds the copy.

    ``stop_after_s``: a renderer told to play on (zxtune ``--loop``) is
    stopped once that much audio is copied, and the last ``fade_s`` seconds
    of it fade out; its output must then be followable live (a 502 if not —
    it would otherwise play on until ``timeout``).

    ``live_key`` None: nobody listens — the same capture, unregistered (one
    render makes the same file whether or not a listener plays it).
    ``max_expected_s``: see ``_LiveWav``.  ``float_out`` / ``rate``: the
    renderer writes 32-bit IEEE float (format 3, or EXTENSIBLE with the
    float sub-format) at ``rate`` — the live WAV is float too; otherwise
    16-bit PCM.

    ``stop_on_silence_s`` (16-bit output only): once audio has been heard, a
    run of that many seconds at most ``_SILENCE_PEAK`` ends the render there
    — the copy keeps the run, the renderer is stopped (a song whose player
    stops at its end, which the renderer doesn't report: C64 Sidplayer)."""
    state = {"fd": -1, "pos": None, "fmt": None, "ok": True, "closed": False,
             "cap_end": None, "capped": False, "data_off": None,
             "heard": False, "quiet": 0}
    live: "_LiveWav | None" = None
    # Held by a worker-thread step and by the close below: a step still
    # running when the render is cancelled must never read a descriptor
    # number that has been closed (and maybe reused) or write a closed file.
    step_lock = threading.Lock()

    def _step(final: bool) -> int:
        with step_lock:
            return 0 if state["closed"] else _step_locked(final)

    def _step_locked(final: bool) -> int:
        # Worker thread: append what's new in ``src`` to ``live``; returns
        # the byte count.
        if state["fd"] < 0:
            try:
                state["fd"] = os.open(str(src), os.O_RDONLY)
            except OSError:
                return 0
        fd = state["fd"]
        size = os.fstat(fd).st_size
        if state["pos"] is None:
            parsed = _tail_fmt(os.pread(fd, min(size, 65536), 0))
            if parsed is None:
                if size > 65536 or final:
                    state["ok"] = False      # no header we can follow
                    if stop_after_s > 0:
                        state["capped"] = True   # never followed: stop it now
                return 0
            fmt, off = parsed
            if not final and size - _TAIL_HOLDBACK <= off:
                # Nothing to copy yet — and the header may still change: a
                # renderer may write a bare one first and rewrite it before
                # its first sample, moving the audio (openmpt123 adds its
                # LIST chunk, the audio moving behind it).  The data offset
                # counts once audio follows it.
                return 0
            state["fmt"], state["pos"], state["data_off"] = fmt, off, off
            if not (fmt["tag"] == (3 if live.float_ else 1) and fmt["bits"] == live.bits
                    and fmt["channels"] == live.channels and fmt["rate"] == live.rate):
                state["ok"] = False
                if stop_after_s > 0:
                    state["capped"] = True   # never followed: stop it now
                return 0
            if stop_after_s > 0:
                state["cap_end"] = off + int(round(stop_after_s * live.rate)) * live.frame_bytes
        if not state["ok"]:
            if stop_after_s > 0:
                state["capped"] = True
            return 0
        if final:
            # The renderer patched its header: its data size bounds the audio
            # (anything after it — a tag chunk — is not audio).
            end = size
            head = os.pread(fd, min(size, 65536), 0)
            p = _tail_fmt(head)
            if p is not None and p[1] != state["data_off"]:
                # The audio moved after we started copying it: what was
                # copied is not the audio.  The renderer's own file is the
                # render (a listener's stream is aborted, not corrupted).
                log.warning("%s renderer moved its audio from byte %d to %d while "
                            "rendering %s — not offered live", kind, state["data_off"],
                            p[1], cmd[-1])
                state["ok"] = False
                return 0
            if p is not None:
                dsize = int.from_bytes(head[p[1] - 4:p[1]], "little")
                if 0 < dsize < 0xFFFFFFFF and p[1] + dsize <= size:
                    end = p[1] + dsize
        else:
            end = size - _TAIL_HOLDBACK
        pos = state["pos"]
        cap_end = state["cap_end"]
        if cap_end is not None:
            # Whole frames only, so the fade scales every sample in place.
            end = min(end, cap_end)
            end -= (end - (cap_end % live.frame_bytes)) % live.frame_bytes
        if end <= pos:
            return 0
        # A step holds ``step_lock``: with a stop, fading work keeps each one
        # short (1 MB ≈ 0.1 s of fading).
        buf = os.pread(fd, min(end - pos, (1 if cap_end is not None else 4) * 1024 * 1024), pos)
        if cap_end is not None:
            buf = buf[:len(buf) - len(buf) % live.frame_bytes]
            fade_frames = int(round(max(0.0, fade_s) * live.rate))
            fade_start = cap_end - fade_frames * live.frame_bytes
            if fade_frames and pos + len(buf) > fade_start:
                cut = max(0, fade_start - pos)
                first = (pos + cut - fade_start) // live.frame_bytes
                buf = buf[:cut] + _fade_pcm(buf[cut:], first, fade_frames, live.channels,
                                            float_=live.float_)
            if pos + len(buf) >= cap_end:
                state["capped"] = True
        if stop_on_silence_s > 0 and buf and not live.float_:
            cut = _silence_end(buf, state, live.channels, live.rate, stop_on_silence_s)
            if cut is not None:
                buf = buf[:cut]
                state["capped"] = True
        if buf:
            live.write(buf)
            state["pos"] = pos + len(buf)
        return len(buf)

    err_ring = bytearray()
    ok = False
    try:
        live = _LiveWav(live_key, expected_seconds=expected_seconds, exact=exact,
                        min_audible_seconds=min_audible_seconds,
                        max_expected_s=max_expected_s, float_=float_out, rate=rate,
                        align_s=align_s)
        if planned and live.live is not None and live.expected_size > 0:
            live.live["planned"] = True
        async with _render_sem:
            proc = await _spawn_render(
                cmd, new_session=new_session,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=env)

            async def _drain_stderr():
                try:
                    while True:
                        raw = await proc.stderr.read(4096)
                        if not raw:
                            return
                        err_ring.extend(raw)
                        if len(err_ring) > 8192:
                            del err_ring[:len(err_ring) - 8192]
                except Exception:
                    pass

            err_task = asyncio.create_task(_drain_stderr())
            # One exit waiter for the whole render (a ``wait_for`` per poll
            # would leave a cancelled waiter behind every 20 ms).
            proc_wait = asyncio.ensure_future(proc.wait())
            try:
                deadline = time.monotonic() + timeout
                while True:
                    final = proc.returncode is not None
                    while True:
                        # On the playback pool (never the default executor, which
                        # remote scans and downloads fill): a listener waits on it.
                        n = await asyncio.wrap_future(_pb_submit(_step, final))
                        if not n:
                            break
                        live.account(n)
                        if not final:
                            break
                    if final or state["capped"]:
                        break
                    if time.monotonic() > deadline:
                        raise HTTPException(504, f"{kind} render timed out after {int(timeout)}s")
                    await asyncio.wait({proc_wait}, timeout=_TAIL_POLL_S)
            finally:
                if not proc_wait.done():
                    proc_wait.cancel()
                if proc.returncode is None:
                    try:
                        _kill_render_proc(proc)
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(err_task, timeout=2.0)
                except Exception:
                    err_task.cancel()
                with step_lock:          # a step still in its thread finishes first
                    state["closed"] = True
                    if state["fd"] >= 0:
                        os.close(state["fd"])
                        state["fd"] = -1
        if proc.returncode != 0 and not (state["capped"] and state["ok"]):
            if state["capped"]:
                raise HTTPException(502, f"{kind} renderer wrote audio that can't be cut")
            raise _renderer_failure(kind, cmd[0], proc.returncode,
                                    bytes(err_ring).decode("utf-8", "replace"),
                                    audio=(live.written > 0 or _render_has_audio(src)))
        if not state["ok"]:
            # Not followable live: the renderer's own file is the render.
            live.abandon()
            if require_audio and not _render_has_audio(src):
                raise _unplayable.no_audio(kind, bytes(err_ring).decode("utf-8", "replace"))
            ok = True
            return src
        out = live.finish()
        if require_audio and live.written <= 0:
            log.warning("%s renderer exited 0 without audio for %s: %s", kind, cmd[-1],
                        bytes(err_ring).decode("utf-8", "replace").strip()[:300])
            live.clean = False
            raise _unplayable.no_audio(kind, bytes(err_ring).decode("utf-8", "replace"))
        ok = True
        src.unlink(missing_ok=True)
        return out
    finally:
        if not ok:
            src.unlink(missing_ok=True)
        if live is not None:
            live.close()


def _uade_subsong_arg(subsong: int, base: int = 0) -> list[str]:
    """uade123 arguments selecting picker index ``subsong``.

    Index 0 is the module's default tune: no flag at all (uade's "cur" tune —
    its first one on every module checked).  Index N > 0 is tune
    ``base + N``, where ``base``
    is the module's first subsong number (``uade123 -g`` "min"): 0 for most
    formats, 1 for e.g. every Jochen Hippel family — rendering ``--subsong=N``
    there played the default tune again at index 1 and never the last one."""
    if subsong <= 0:
        return []
    return [f"--subsong={max(0, int(base)) + int(subsong)}"]


# Subsong bases learnt from a ``uade123 -g`` probe for tracks whose record
# carries no ``subsong_base``.  track_id → base.  Bounded, oldest dropped.
_UADE_BASE_MEMO: "OrderedDict[str, int]" = OrderedDict()
_UADE_BASE_MEMO_MAX = 4096


def _uade_base_known(track_id: str, track=None) -> int | None:
    """A uade track's subsong base when already known — the track record's
    ``subsong_base``, else one probed earlier in this process — or None."""
    b = getattr(track, "subsong_base", None) if track is not None else None
    if b is None:
        b = _UADE_BASE_MEMO.get(track_id)
    try:
        return max(0, int(b)) if b is not None else None
    except (TypeError, ValueError):
        return None


def _remember_uade_base(track_id: str, base: int) -> None:
    _UADE_BASE_MEMO[track_id] = int(base)
    _UADE_BASE_MEMO.move_to_end(track_id)
    while len(_UADE_BASE_MEMO) > _UADE_BASE_MEMO_MAX:
        _UADE_BASE_MEMO.popitem(last=False)


def uade_cache_variant(subsong: int, base: int) -> str | None:
    """The cache-key variant of a uade render: tune index N > 0 of a module
    numbered from ``base`` ≥ 1 gets its own key (``b<base>``) — an older
    entry under the plain key rendered the wrong tune.  None otherwise, so
    every other key is unchanged."""
    return f"b{int(base)}" if base > 0 and subsong > 0 else None


def uade_cache_key(track_id: str, subsong: int = 0, base: int = 0) -> str:
    return _ck(track_id, "uade", subsong=subsong, variant=uade_cache_variant(subsong, base))


def uade_cache_key_known(track_id: str, subsong: int = 0, track=None) -> str:
    """The uade cache key under the base known right now (no probing) — for
    lookups that must stay synchronous and O(1)."""
    return uade_cache_key(track_id, subsong, _uade_base_known(track_id, track) or 0)


def _uade_cwd(path: Path) -> str:
    """Working directory for a uade123 run on ``path``, which is then passed
    by its bare name (``path.name``): uade's players look for companion
    halves beside the module, and some (Musicline Editor) crash — "score
    crashed", no audio — on a module path longer than 127 characters."""
    return str(Path(path).absolute().parent)


async def _probe_uade_base(path: Path) -> int | None:
    """``_probe_uade_base_file`` on ``path`` — unpacked first when XPK-packed;
    None when it can't be unpacked."""
    try:
        async with _xpk_unpacked(path) as src:
            return await _probe_uade_base_file(src)
    except HTTPException:
        return None


async def _probe_uade_base_file(path: Path) -> int | None:
    """The module's first subsong number from ``uade123 -g`` ("subsongs: cur
    C min M max X"), or None when uade can't tell.  ~0.1 s, off the loop's
    CPU (a subprocess), bounded by a timeout."""
    binary = _find_renderer(settings.uade123_path, "uade123")
    if not binary:
        return None
    try:
        proc = await forksafe.spawn(
            binary, "-g", *_uade_formats.player_args(path, binary), "--", path.name,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            cwd=_uade_cwd(path))
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        return None
    import re as _re
    m = _re.search(r"subsongs:.*?\bmin\s+(-?\d+)", (out or b"").decode("utf-8", "replace"))
    return max(0, int(m.group(1))) if m else None


async def _uade_resolve_base(track_id: str, track, path: Path, subsong: int) -> int:
    """Subsong base to render picker index ``subsong`` with: 0 for the
    default tune (it needs none); otherwise the track's stored base, or a
    one-time ``uade123 -g`` probe of the local module (remembered per
    track for this process — a failed probe as 0, so the Range requests of
    one play never re-probe).  0 when uade can't tell."""
    if subsong <= 0:
        return 0
    b = _uade_base_known(track_id, track)
    if b is None and track is None:
        try:
            b = _uade_base_known(track_id, await get_track(track_id))
        except Exception:
            b = None
    if b is None:
        b = await _probe_uade_base(Path(path)) or 0
    _remember_uade_base(track_id, b)
    return b


class _SonixInstrumentsMissing(Exception):
    """A loose Sonix score's ``Instruments`` folder beside it lacks
    instruments it names (``uade_formats.sonix_local_missing``): ``names``."""

    def __init__(self, names: "list[str]"):
        super().__init__(", ".join(names))
        self.names = names


class _CosoBankMissing(Exception):
    """A Hippel COSO song's shared instrument file isn't beside it
    (``rip_repairs.coso_bank_missing``): ``bank`` names it."""

    def __init__(self, bank: str):
        super().__init__(bank)
        self.bank = bank


def _sonix_missing_here(path: Path) -> "list[str]":
    """The instruments a loose Sonix score ``path`` names that the
    ``Instruments`` folder beside it lacks (``uade_formats.sonix_local_missing``);
    [] for any other file.  Blocking."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:4] != b"FORM" or head[8:12] != b"SMUS":
                return []
            data = head + fh.read(4_000_000)
    except OSError:
        return []
    return _uade_formats.sonix_local_missing(path, data)


@contextlib.asynccontextmanager
async def _xpk_unpacked(path: Path):
    """``path`` for uade — or, when uade can't play it as it is, a copy in a
    temp folder that it plays (``xpk.stage_for_uade``), removed afterwards:
    the module unpacked when it is XPK-packed (uade: "The file is SQSH packed.
    Please depack first") or PowerPacker-packed (uade: "module check
    failed"), padded when it is a PumaTracker module cut short, named for the
    player that plays it (an Atari ST ``.soc``), with links to its companion
    halves (``smpl.X`` …), to a replay routine it names spelled otherwise
    beside it (YM-ST) and to its player's sample folder (Sonix
    ``Instruments``, ZoundMonitor ``Samples``), repaired when it is a known
    damaged rip (``rip_repairs``).  The staging and the choice of
    player (``uade_formats.player_args``) run on the playback pool, under
    the file's mount turn; the module's own folder is never written to.  A
    method other than SQSH, or damaged packed data, is a 422 saying so; a
    Synth Dream tune whose sample bank is missing
    (``rip_repairs.synthdream_refusal``) a refusal (``RenderRefusal``, 422);
    a Hippel COSO song whose shared instrument file isn't beside it
    (``rip_repairs.coso_bank_missing``) a 503, neither rendered nor marked;
    a Sonix score whose ``Instruments`` folder lacks instruments it names a
    422 naming them, neither rendered nor marked; an unreadable file a
    502."""
    binary = _find_renderer(settings.uade123_path, "uade123")

    def _prepare():
        # Staged and the player settled together: a cancelled play still gets
        # the folder removed (``_cleanup`` when the result arrives late).
        staged = _xpk.stage_for_uade(Path(path), binary)
        why = _rip_repairs.synthdream_refusal(staged or Path(path))
        if why:
            if staged is not None:
                shutil.rmtree(staged.parent, ignore_errors=True)
            raise _rip_repairs.Unplayable(why)
        bank = _rip_repairs.coso_bank_missing(staged or Path(path), Path(path).name)
        if bank:
            if staged is not None:
                shutil.rmtree(staged.parent, ignore_errors=True)
            raise _CosoBankMissing(bank)
        missing = _sonix_missing_here(Path(path))
        if missing:
            if staged is not None:
                shutil.rmtree(staged.parent, ignore_errors=True)
            raise _SonixInstrumentsMissing(missing)
        try:
            _uade_formats.player_args(staged or Path(path), binary)
        except Exception:
            pass
        return staged

    def _cleanup(fut) -> None:
        if not fut.cancelled() and fut.exception() is None and fut.result() is not None:
            shutil.rmtree(fut.result().parent, ignore_errors=True)

    fut = asyncio.ensure_future(_pb_at(path, _prepare))
    try:
        out = await asyncio.shield(fut)
    except asyncio.CancelledError:
        fut.add_done_callback(_cleanup)
        raise
    except _CosoBankMissing as exc:
        # (not rendered — a render without the instruments would be cached —
        # and no refusal: the file may arrive with the next fetch)
        raise HTTPException(
            503, f"This tune's instrument file ({exc.bank}) isn't available yet; "
                 "try again in a moment.") from exc
    except _SonixInstrumentsMissing as exc:
        # (not rendered — silent stand-ins would be cached and outlive the
        # instruments being added — and not marked: a missing companion)
        n = len(exc.names)
        shown = ", ".join(exc.names[:3]) + ("…" if n > 3 else "")
        raise HTTPException(
            422, f"This Sonix song's instrument file{'s' if n != 1 else ''} ({shown}) "
                 f"{'are' if n != 1 else 'is'} missing from the Instruments folder beside "
                 f"it.") from exc
    except _rip_repairs.Unplayable as exc:
        # (a refusal: rendered once more, and the same again marks the track)
        raise _unplayable.RenderRefusal(
            422, f"This module can't be played: {exc.why}.", renderer="uade123",
            why=f"can't play this file: {exc.why}", diagnosed=True) from exc
    except _xpk.XpkUnsupported as exc:
        raise HTTPException(
            422,
            "This PowerPacker module is too large to unpack here."
            if exc.method.startswith("PP20") else
            f"This module is packed with XPK-{exc.method}, which can't be "
            "unpacked here.",
        ) from exc
    except _xpk.XpkError as exc:
        raise HTTPException(
            422,
            "This module is packed (XPK-SQSH or PowerPacker), but the packed "
            "data is damaged and can't be unpacked.",
        ) from exc
    except OSError as exc:
        log.warning("Preparing %s for uade failed: %s", path, exc)
        raise HTTPException(502, "This module couldn't be read or unpacked.") from exc
    # (Which player a file plays with — ``uade_formats.player_args``, a
    # short ``-g`` probe the first time — was settled in ``_prepare``, off the
    # loop; the uade commands then read the remembered answer.)
    if out is None:
        yield path
        return
    try:
        yield out
    finally:
        # Synchronous on purpose: a cancelled render must still clean up (one
        # small file and a few links).
        shutil.rmtree(out.parent, ignore_errors=True)


async def _render_uade(path: Path, *args, **kwargs) -> Path:
    """``_render_uade_file`` on ``path`` — unpacked first when XPK-packed
    (``_xpk_unpacked``).  An AHX module stops where its song ends
    (``_ahx_play_seconds``), not at uade's subsong timeout (GitHub #38); a
    Delta Music 2 module where all four voices have started over
    (``dm2_length.song_seconds``; uade plays it with ``-n``,
    ``uade_formats.player_args``).  A SoundMon 1.0 module, which uade's
    SoundMon players refuse, is rendered by soundmonrender
    (``_render_soundmon1``).  A Musicline Editor tune uade renders only
    as silence is rendered by mlrender (``_musicline_route``); when its probe
    couldn't decide (``_musicline_after_uade``), a uade render that fails or
    comes out silent is rendered by mlrender instead."""
    async with _xpk_unpacked(path) as src:
        subsong = args[0] if args else kwargs.get("subsong", 0)
        if await _pb(_soundmon1_route, src):
            return await _render_soundmon1(src, int(subsong or 0),
                                           live_key=kwargs.get("live_key"))
        ml_base = int(kwargs.get("subsong_base", 0) or 0)
        ml, ml_plays = await _musicline_route(src, int(subsong or 0), ml_base)
        if ml:
            return await _render_mlrender(
                ml, src, int(subsong or 0), live_key=kwargs.get("live_key"),
                expected_seconds=float(kwargs.get("expected_seconds") or 0.0))
        if ml_plays is None and _find_renderer(settings.mlrender_path, "mlrender") \
                and await _pb(_musicline.digest, src):
            return await _musicline_after_uade(src, int(subsong or 0), ml_base,
                                               _render_uade_tune(src, *args, **kwargs))
        return await _render_uade_tune(src, *args, **kwargs)


async def _render_uade_tune(src: Path, *args, **kwargs) -> Path:
    """``_render_uade_file`` on the (unpacked) module ``src``, stopped where
    an AHX or Delta Music 2 song ends (``_render_uade``)."""
    subsong = args[0] if args else kwargs.get("subsong", 0)
    if kwargs.get("stop_after_s") is None:
        tune = int(kwargs.get("subsong_base", 0) or 0) + int(subsong or 0)
        secs = await _ahx_play_seconds(src, tune)
        if secs:
            kwargs["stop_after_s"] = secs
            # uade stops on a whole second: the exact length lets the
            # finished render be trimmed to the song end (``_LiveWav``).  A
            # song with a long silence in it ends there instead: only a length
            # an earlier render had (shorter than the song) is declared.
            known = float(kwargs.get("expected_seconds") or 0.0)
            if (not known or known > secs - 1.0) and \
                    await _ahx_ends_in_silence(src, tune, secs):
                kwargs["expected_seconds"] = 0.0
            elif not known:
                kwargs["expected_seconds"] = secs
        else:
            from soniqboom.core import dm2_length as _dm2
            secs = await _pb(_dm2.song_seconds, src, tune)
            if secs:
                kwargs["stop_after_s"] = kwargs["expected_seconds"] = secs
    return await _render_uade_file(src, *args, **kwargs)


async def _musicline_after_uade(src: Path, index: int, base: int, uade_render) -> Path:
    """Await ``uade_render`` (a coroutine: uade123's render of tune ``index``
    of the Musicline Editor module ``src``, whose probe couldn't decide —
    ``_musicline_route``); when it fails or comes out silent, render the tune
    with mlrender instead (no live render: a play waiting on the silent live
    one gets the finished file) and return that.  A silent uade render is
    remembered as uade's verdict (``musicline.remember``); after a failed
    one only that mlrender made this render (``musicline.note_mlrender_made``:
    the play is named mlrender, the probe is asked again).  A cancelled
    render stays cancelled."""
    from soniqboom.core.silence import wav_audible
    silent = False
    try:
        out = await uade_render
    except HTTPException as exc:
        why = f"uade123 failed ({exc.status_code})"
    else:
        if await asyncio.to_thread(wav_audible, out) is not False:
            return out
        Path(out).unlink(missing_ok=True)
        why, silent = "uade123 rendered only silence", True
    ml = _find_renderer(settings.mlrender_path, "mlrender")
    if not ml:
        raise HTTPException(422, "The Amiga player (uade) rendered no audio for this tune.")
    log.info("%s on tune %d of %s: mlrender renders it", why, index, src.name)
    out = await _render_mlrender(ml, src, index)
    sha = await _pb(_musicline.digest, src)
    if sha:
        if silent:
            _musicline.remember(sha, index, base, False)
        else:
            _musicline.note_mlrender_made(sha, index, base)
    return out


def _soundmon1_route(src: Path) -> bool:
    """Is ``src`` (a module as uade gets it, ``_xpk_unpacked``; a packed one
    is unpacked to look) a SoundMon 1.0 module under a SoundMon name —
    soundmonrender's, not uade's (``core/soundmon1.py``)?  Blocking (reads
    30 bytes)."""
    return _soundmon1.is_soundmon_name(src.name) and _soundmon1.file_is_module(src)


async def _render_soundmon1(src: Path, subsong: int = 0, *,
                            live_key: "str | None" = None) -> Path:
    """Render tune ``subsong`` (0-based) of the SoundMon 1.0 module ``src``
    with ``soundmonrender`` (soniqboom/native/soundmonrender) to a temp WAV,
    44.1 kHz stereo: to its end, cut at ``soundmon1.MAX_S`` with a fade
    (``soundmon1.render_args``; ``soundmon1.info`` measures it first, so a
    live render declares its exact length).  A module soundmonrender can't
    load is a 422 refusal under its name, a tune the module hasn't a 404; no
    soundmonrender a 501.  The render names soundmonrender as its renderer
    (``unplayable.renderer_ran``): one stored and audible proves it, not
    uade123."""
    binary = _renderer_or_501(_soundmon1.SETTING, _soundmon1.RENDERER, "SoundMon 1.0 modules")
    secs = _md_exts._info_seconds(await _pb(_soundmon1.info, src, binary, subsong))
    if secs <= 0 and subsong > 0 and _md_exts._info_seconds(
            await _pb(_soundmon1.info, src, binary, 0)) > 0:
        # (the request, never the file: a tune the module hasn't)
        raise HTTPException(404, f"This SoundMon module has no tune {subsong + 1}.")
    if secs <= 0:
        raise _unplayable.RenderRefusal(
            422, "soundmonrender can't play this SoundMon 1.0 module.",
            renderer=_soundmon1.RENDERER, why="can't load this module", diagnosed=False)
    frames = int(round(secs * 44100))
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, *_soundmon1.render_args(subsong), str(src), tmp_wav.name]
    _unplayable.renderer_ran(_soundmon1.RENDERER, "uade")
    return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind=_soundmon1.FORMAT,
                              timeout=_soundmon1.MAX_S + 120,
                              expected_seconds=frames / 44100, exact=frames > 0)


def _is_ahx(path: Path) -> bool:
    """An AHX module (``THX`` magic) — whatever its name or prefix form."""
    try:
        with open(path, "rb") as fh:
            return fh.read(3) == b"THX"
    except OSError:
        return False


# uade replays AHX at the Amiga's PAL frame rate (≈49.92 Hz, measured against
# hvl2wav's 50 Hz: 0.2 s behind after 104 s), so the song end in a uade render
# is hvl2wav's frame count at that rate.
_AHX_UADE_HZ = 49.92


def _hvl_length(binary: str, path: Path, tune: int, hz: float = _AHX_UADE_HZ) -> float | None:
    """``hvl2wav -l``: the song length in seconds (its frame count at ``hz``)
    when the replayer reached the song end; None otherwise.  The output name is in
    a scratch directory, so an ``hvl2wav`` without ``-l`` (which would
    convert instead) never writes beside the module.  Blocking."""
    import subprocess as _sp
    tmpd = tempfile.mkdtemp(dir=_rtmp(), prefix="sq_hvl_len_")
    try:
        r = forksafe.run([binary, "-l", f"-s{max(0, int(tune))}",
                          f"-o{os.path.join(tmpd, 'x.wav')}", str(Path(path).absolute())],
                         capture_output=True, timeout=20)
        for line in (r.stdout or b"").decode("ascii", "replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == "length":
                frames, ended = int(parts[1]), parts[2] == "1"
                return round(frames / hz, 2) if ended and frames > 0 else None
        return None
    except (_sp.TimeoutExpired, OSError, ValueError):
        return None
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


# uade ends a render after 20 s of silence (its default ``silence_timeout``)
# and judges it by the sample: an AHX song whose last pattern stays quiet for
# minutes before it loops ends there, well before its song end.  The check
# below looks for less quiet than that and calls more of it quiet: it errs
# towards finding one, which only leaves the first play's length unknown.
_AHX_QUIET_S = 15.0
_AHX_QUIET_PEAK = 656                # 2 % of full scale (uade: 1 %)


def _ahx_has_long_silence(binary: str, path: Path, tune: int) -> bool:
    """Does AHX tune ``tune`` stay quiet for ``_AHX_QUIET_S`` seconds before
    it loops?  Read from a small ``hvl2wav`` render (8 kHz, to the song end:
    ~0.1 s for six minutes).  True when it can't be told.  Blocking."""
    import subprocess as _sp
    import wave as _wave
    tmpd = tempfile.mkdtemp(dir=_rtmp(), prefix="sq_hvl_quiet_")
    try:
        out = os.path.join(tmpd, "x.wav")
        forksafe.run([binary, "-f8000", f"-s{max(0, int(tune))}", f"-o{out}",
                      str(Path(path).absolute())], capture_output=True, timeout=20)
        with _wave.open(out, "rb") as wf:
            block = wf.getframerate() // 4            # a quarter of a second
            need, quiet = math.ceil(_AHX_QUIET_S * 4), 0
            while buf := wf.readframes(block):
                a = array.array("h", buf)
                if sys.byteorder == "big":
                    a.byteswap()
                quiet = quiet + 1 if max(a) < _AHX_QUIET_PEAK > -min(a) else 0
                if quiet >= need:
                    return True
        return False
    except (_sp.TimeoutExpired, OSError, ValueError, EOFError, _wave.Error):
        return True
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


async def _ahx_ends_in_silence(path: Path, tune: int, seconds: float) -> bool:
    """May uade end its render of AHX tune ``tune`` (``seconds`` long) before
    the song end, on silence (``_ahx_has_long_silence``)?"""
    if seconds < _AHX_QUIET_S:
        return False
    binary = await _hvl2wav_with_length()
    if not binary:
        return True
    return await _pb_at(path, _ahx_has_long_silence, binary, path, tune)


async def _ahx_play_seconds(path: Path, tune: int = 0) -> float | None:
    """How long AHX tune ``tune`` (uade's numbering: 0 = the main song) plays
    before it loops, from the bundled HivelyTracker replayer — which replays
    AHX too and detects the song end; uade's AHX player loops for ever and
    stops only at its ~512 s subsong timeout.  uade stays the renderer; this
    only says where to stop it.  None for anything else (or no replayer)."""
    loop = asyncio.get_running_loop()
    if not await _pb(_is_ahx, path):
        return None
    binary = await _hvl2wav_with_length()
    if not binary:
        return None
    return await loop.run_in_executor(None, _hvl_length, binary, path, tune)


_HVL_LENGTH_OK: dict[str, bool] = {}


def _hvl_has_length_option(binary: str) -> bool:
    """Does this ``hvl2wav`` know ``-l`` (its usage lists it)?  Blocking."""
    if binary not in _HVL_LENGTH_OK:
        try:
            r = forksafe.run([binary], capture_output=True, timeout=10)
            _HVL_LENGTH_OK[binary] = b"-l " in (r.stdout or b"")
        except Exception:                               # noqa: BLE001
            _HVL_LENGTH_OK[binary] = False
    return _HVL_LENGTH_OK[binary]


async def _hvl2wav_with_length() -> str | None:
    """An ``hvl2wav`` that has ``-l``: the usual one, else the bundled source
    built into the data dir (an older prebuilt one on PATH lacks it)."""
    loop = asyncio.get_running_loop()
    b = await _ensure_hvl2wav()
    if b and await loop.run_in_executor(None, _hvl_has_length_option, str(b)):
        return str(b)
    async with _native_build_lock("hvl2wav"):
        built = await _build_hvl2wav()
    if built and await loop.run_in_executor(None, _hvl_has_length_option, str(built)):
        return str(built)
    return None


async def _render_uade_file(path: Path, subsong: int = 0, with_vu: bool = True, *,
                       live_key: str | None = None,
                       expected_seconds: float = 0.0,
                       subsong_base: int = 0,
                       stop_after_s: float | None = None) -> Path:
    """Render an AHX / Hively / Amiga-tracker module to WAV via uade123.

    Returns the temp-file path; caller (``conversion_cache.get_or_render``)
    moves it into the on-disk cache and unlinks the temp.

    Output spec: 44.1 kHz / stereo / 16-bit signed LE.  Matches what
    sidplayfp + openmpt123 produce so the downstream cast pipeline
    can treat all rendered formats uniformly.

    ``subsong`` is the picker index (0 = the default tune); ``subsong_base``
    is the module's first subsong number, so index N renders tune
    ``subsong_base + N`` (see ``_uade_subsong_arg``) — modules whose tunes
    are numbered from 1 need that translation.

    uade123 streams to stdout (``-c``, byte-identical PCM to its ``-e wav``
    file output) and we write our own canonical header: with ``live_key`` the
    growing temp WAV is registered in ``_UADE_LIVE`` so a listener can start
    hearing it while the rest renders.  ``expected_seconds`` (a length learnt
    from an earlier render or a duration probe) makes the header exact from
    the first byte, which is what lets a browser play and seek it early (a
    render that lands within a second of that length is trimmed / padded to
    it exactly); with no length a live file starts with a "read to the end"
    streaming header, and the header is patched once the render ends.

    ``with_vu`` is kept for callers' compatibility: the per-voice VU sidecar
    is no longer produced here (it doubled the wait before the first byte) —
    ``_spawn_uade_vu`` builds it in the background, from the cached WAV,
    when the now-playing meter asks for it (``request_uade_vu``).

    ``stop_after_s`` (an AHX or Delta Music 2 song's length, ``_render_uade``)
    ends the render there — uade's ``-w`` subsong timeout takes whole
    seconds, so it is rounded up — instead of at uade's default ~512 s.
    """
    binary = _find_renderer(settings.uade123_path, "uade123")
    if not binary:
        raise HTTPException(
            501,
            "uade123 not installed — Amiga formats (AHX, TFMX, Future "
            "Composer, SidMon, …) require it. Install via 'brew install "
            "uade' (macOS) or 'apt install uade' (Debian/Ubuntu).",
        )

    # ``--filter=A1200`` picks the Amiga 1200 LED-filter model (the
    # default A500 sounds muffled on modern listeners).  Paula's own stereo
    # (``render_options.UADE_STEREO_ARGS``: no pan effect, no headphone
    # crossfeed — until 2.3.0 uade's default 0.7 pan and ``--headphones``
    # narrowed every render): the stereo width setting applies at playback.
    # ``-c`` writes the audio to stdout.  ``-1``
    # (--one) is ESSENTIAL: without it uade plays the start subsong and
    # every FOLLOWING one concatenated into a single render (QA M1).
    cmd = [binary, "-1", "--filter=A1200", *_render_options.UADE_STEREO_ARGS, "-c",
           *_uade_formats.player_args(path, binary)]
    cmd += _uade_subsong_arg(subsong, subsong_base)
    if stop_after_s and stop_after_s > 0:
        cmd += ["-w", str(min(3600, math.ceil(stop_after_s)))]
    # uade runs IN the module's folder and gets its bare name: some players
    # (Musicline Editor) crash on a module path longer than 127 characters,
    # which a deep library folder or the extract dir easily reaches.
    # Companion halves (smpl.X) are still found — they sit beside it.
    cmd += ["--", path.name]

    # Our canonical header is in place before the first sample: exact for a
    # known length, else (live) a streaming one; the end-of-render rewrite
    # (``_LiveWav.finish``) sets the real sizes.  A listener is attached
    # only once the render is audible (``_serve_live``): a silent tune ends
    # without ever being streamed, and the cache refuses it (422).
    lw = _LiveWav(live_key, rate=_UADE_RATE, channels=_UADE_CH,
                  expected_seconds=expected_seconds)
    try:
        async with _render_sem:
            # A real pipe: ``-c`` reopens /dev/stdout, which fails on
            # uvloop's socketpair on Linux (GitHub #22).
            proc = await forksafe.spawn_pipe_stdout(
                *cmd, stderr=asyncio.subprocess.PIPE, cwd=_uade_cwd(path))
            err_ring = bytearray()

            async def _drain_stderr():
                try:
                    while True:
                        raw = await proc.stderr.read(4096)
                        if not raw:
                            return
                        err_ring.extend(raw)
                        if len(err_ring) > 8192:
                            del err_ring[:len(err_ring) - 8192]
                except Exception:
                    pass

            err_task = asyncio.create_task(_drain_stderr())
            no_sound: list = []

            async def _first_sound_watch():
                await asyncio.sleep(_UADE_FIRST_SOUND_S)
                if lw.written <= 0 and proc.returncode is None:
                    no_sound.append(True)
                    try:
                        proc.kill()             # (its whole group: forksafe)
                    except ProcessLookupError:
                        pass
                    # (and its output read no further: a process it started
                    # that the kill can't reach — the standard asyncio loop on
                    # macOS starts no group — would hold the pipe open)
                    forksafe.close_stdout(proc)
            watch_task = asyncio.create_task(_first_sound_watch())

            async def _pump():
                head = b""
                header_done = False
                while True:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        return
                    if not header_done:
                        # uade's own WAV header (sizes unknown on a pipe):
                        # drop everything up to the end of its data chunk
                        # header; ours is already in place.
                        head += chunk
                        i = head.find(b"data")
                        if i < 0 or len(head) < i + 8:
                            if len(head) > 4096:
                                raise HTTPException(502, "uade123 produced no WAV data")
                            continue
                        chunk = head[i + 8:]
                        header_done = True
                        if not chunk:
                            continue
                    lw.feed(chunk)

            try:
                await asyncio.wait_for(_pump(), timeout=_UADE_DEFAULT_TIMEOUT_S)
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                if not no_sound:            # (stopped for no sound: its refusal below)
                    raise HTTPException(
                        504, f"uade render timed out after {int(_UADE_DEFAULT_TIMEOUT_S)}s")
            finally:
                watch_task.cancel()
                try:
                    if proc.returncode is None:
                        try:
                            proc.kill()
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(err_task, timeout=2.0)
                    except Exception:
                        err_task.cancel()
                finally:
                    forksafe.close_stdout(proc)
            err = bytes(err_ring).decode("utf-8", "replace")
            if no_sound:
                log.info("uade123 produced no audio in %d s for %s — stopped: %s",
                         int(_UADE_FIRST_SOUND_S), path.name, err.strip()[-300:])
                companion = _uade_companion_failure(path)
                if companion is not None:
                    raise companion         # (a missing companion file: said, never a refusal)
                raise _unplayable.RenderRefusal(
                    502, f"The Amiga player didn't start playing this module (no sound "
                         f"after {int(_UADE_FIRST_SOUND_S)} seconds).",
                    renderer="uade123", why="never starts playing this file",
                    diagnosed=False, slow=True)
            # (under a second of output from a player that crashed is no tune)
            tiny = 0 < lw.written < _UADE_BYTES_PER_SEC
            if proc.returncode != 0:
                raise _renderer_failure("uade", binary, proc.returncode, err,
                                        module_path=path, audio=lw.written > 0, tiny=tiny)
            if lw.written <= 0:
                # uade exited cleanly but its player crashed before the first
                # sample ("score crashed"): a listener-facing reason, the raw
                # text in the log.  (A module whose companion half is missing
                # says that instead — never a refusal of the file.)
                log.info("uade123 produced no audio for %s: %s", path.name,
                         err.strip()[-300:])
                companion = _uade_companion_failure(path)
                if companion is not None:
                    raise companion
                raise _unplayable.refusal("uade", 502,
                                          "The Amiga player couldn't render this module.", 0, err)
            crashed = (_unplayable.refusal("uade", 502,
                                           "The Amiga player couldn't render this module.",
                                           0, err, audio=True, tiny=True) if tiny else None)
        if isinstance(crashed, _unplayable.RenderRefusal):
            # Under a second of output from a player that crashed: when it
            # holds nothing audible (no listener was ever attached to it —
            # ``_LiveWav`` attaches one only once it is audible) it is no
            # tune but the crash.
            from soniqboom.core.silence import wav_audible
            out = lw.finish()
            try:
                audible = await asyncio.to_thread(wav_audible, out)
            except Exception:                           # noqa: BLE001
                audible = None
            if audible is False and _uade_companion_failure(path) is None:
                out.unlink(missing_ok=True)
                log.info("uade123 crashed after %d silent bytes of %s: %s", lw.written,
                         path.name, err.strip()[-300:])
                raise crashed
            return out
        # The file is self-consistent whatever the real length turned out to
        # be: the header is rewritten to the bytes that actually landed.  When
        # a length was promised up front and the render lands within a second
        # of it (the stored duration is rounded to 10 ms), the tail is
        # trimmed/padded to EXACTLY the promised size, so the cached file is
        # byte-for-byte the resource a live reader was told about (same
        # Content-Range total on the next Range request) and the stored
        # duration stays stable.  A larger mismatch (a stale stored length)
        # keeps the real render; the duration backfill then corrects the
        # stored value.
        return lw.finish()
    finally:
        lw.close()


def _drop_live_after_store(key: str, live: dict) -> None:
    """Forget a finished live render once the conversion cache has taken the
    file over (its in-flight event fires after the move) — until then a new
    request that sees the entry must wait for the cache, not open the temp."""
    from soniqboom.core.conversion_cache import inflight_event

    async def _later():
        ev = inflight_event(key)
        if ev is not None:
            try:
                await asyncio.wait_for(ev.wait(), timeout=120)
            except asyncio.TimeoutError:
                pass
        if _UADE_LIVE.get(key) is live:
            _UADE_LIVE.pop(key, None)
    _bg_keep(asyncio.ensure_future(_later()))


_BG_TASKS: set = set()


def _bg_keep(task: "asyncio.Future") -> None:
    """Hold a strong reference to a fire-and-forget task until it ends."""
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


# Upper bound on a stored uade length trusted for an exact up-front header —
# an audio-length sanity cap (the same 1 h clamp SID lengths get), NOT the
# render's wall-clock timeout: uade123's own subsong timeout ends looping tunes
# at ~512 s (3 of the 19 local test modules), and those get an exact header too.
_UADE_MAX_EXPECTED_S = 3600.0


def _uade_expected_seconds(track, subsong: int = 0, track_id: "str | None" = None) -> float:
    """A uade track's length when one is already known (an earlier render or a
    duration probe stored it); 0 = unknown (the scan stores 0 for uade).

    The stored duration describes the DEFAULT tune only (tune index
    ``default_tune_index`` — 0, no ``--subsong`` flag, unless a probe found the
    first tune empty), so any other tune is "unknown": trusting it made a
    short tune's header claim the default tune's length (seconds of padded
    silence) or cut a longer one short.  A length read from a render of an
    earlier uade render revision (``duration_rev``) is "unknown" too: the
    render of the current revision may be longer, and a promised length is
    where the first play ends."""
    if getattr(track, "duration_rev", None) != _uade_render_rev():
        return 0.0
    return _stored_render_seconds(track, subsong, track_id)


def _uade_render_rev() -> int:
    """The current uade render revision (``conversion_cache._RENDER_REVS``)."""
    from soniqboom.core.conversion_cache import _RENDER_REVS
    return int(_RENDER_REVS.get("uade", 0))


def _stored_render_seconds(track, subsong: int = 0, track_id: "str | None" = None,
                           placeholder: "float | None" = None) -> float:
    """A render-only track's stored length, when it can stand for the render
    of tune index ``subsong`` (``_uade_expected_seconds`` explains why only
    the default tune's); 0 = unknown.  ``placeholder``: the value the scan
    stores for this format when it doesn't know the length (AdLib's 180 s,
    the chiptune default) — never a length."""
    if track is None or subsong != (default_tune_index(track_id, track) if track_id else 0):
        return 0.0
    try:
        d = float(getattr(track, "duration", 0) or 0)
    except (TypeError, ValueError):
        d = 0.0
    if placeholder is not None and abs(d - float(placeholder)) <= 0.01:
        return 0.0
    return d if 1.0 < d <= _UADE_MAX_EXPECTED_S else 0.0


_UADE_VU_INFLIGHT: set[str] = set()
_UADE_VU_UNSUPPORTED = False     # latched when this uade build can't --write-audio
_UADE_VU_UNSUPPORTED_AT = 0.0    # monotonic time of the latch
# A latch is re-tested after this long (a rebuilt/upgraded uade123 needs no
# restart; a build that still lacks the feature costs one instant-exit pass).
_UADE_VU_RELATCH_S = 6 * 3600.0
# uade renders whose per-voice VU sidecar may be wanted: ``_ck(id, "uade",
# subsong)`` → (source, subsong, zip pin id, first-served monotonic time, the
# render's cache key, subsong base).  Every uade serve registers here (a dict
# write); the pass itself only starts when GET /api/tracks/{id}/vu asks for the
# sidecar — the web now-playing meter, while the track is current and the meter
# is on — and only once the track was first served ``_UADE_VU_MIN_PLAYED_S``
# ago.  A queued pass is dropped (re-asked later if still wanted) unless the
# meter polled within ``_UADE_VU_POLL_FRESH_S`` — checked after the start delay
# and again once it holds a slot.  So skipped tracks, Subsonic / DLNA / cast
# plays and sessions with the meter off never pay for the second full uade
# pass.  Bounded, oldest dropped.
from collections import OrderedDict as _VUOrderedDict
_UADE_VU_WANTED: "_VUOrderedDict[str, tuple]" = _VUOrderedDict()
_UADE_VU_WANTED_MAX = 64
# Last time (monotonic) the meter asked for each wanted key.
_UADE_VU_LAST_POLL: "_VUOrderedDict[str, float]" = _VUOrderedDict()
# Tunes whose pass ran but made no sidecar (longer than _UADE_VU_MAX_TUNE_S,
# no disk headroom on the file fallback, or uade failed on it): key → the
# monotonic time.  GET /vu answers "skipped" for them — the meter stops
# asking — until _UADE_VU_SKIP_TTL_S has passed (then one new try).  Bounded.
_UADE_VU_SKIPPED: "_VUOrderedDict[str, float]" = _VUOrderedDict()
_UADE_VU_SKIP_TTL_S = 3600.0
_UADE_VU_MIN_PLAYED_S = 3.0
# The web player's Amiga VU re-ask ladder (frontend/js/app.js
# _AMIGA_VU_RETRY_MS) must keep every rung at least 5 s under this window
# (fetch latency + timer drift); tests/js/frontend_contracts.test.mjs checks
# the two against each other.
_UADE_VU_POLL_FRESH_S = 20.0
# Seconds a requested VU pass waits before queueing for a background slot:
# the player asks for the NEXT track's prewarm ~3 s into playback, and a
# running VU pass (seconds of uade) can't be pre-empted — so let the prewarm
# reach the priority gate first.
_UADE_VU_START_DELAY = 4.0


def uade_vu_unavailable_reason() -> str | None:
    """Why Amiga per-voice meters can't be produced right now: ``"unsupported"``
    while this uade build is latched as unable to dump voices (re-tested after
    ``_UADE_VU_RELATCH_S``), ``"off"`` when the ``uade_vu_meters`` setting is
    off, else None.  GET /vu sends it as ``X-VU-Unavailable`` so the player
    stops asking."""
    global _UADE_VU_UNSUPPORTED
    if _UADE_VU_UNSUPPORTED:
        if time.monotonic() - _UADE_VU_UNSUPPORTED_AT < _UADE_VU_RELATCH_S:
            return "unsupported"
        _UADE_VU_UNSUPPORTED = False
    try:
        from soniqboom.core.data import get_store
        if not get_store().get_config("uade_vu_meters", True):
            return "off"
    except Exception:
        pass
    return None


def _uade_vu_enabled() -> bool:
    return uade_vu_unavailable_reason() is None


def uade_vu_skipped_reason(track_id: str, subsong: int = 0) -> str | None:
    """``"skipped"`` when this tune's per-voice pass already ran without making
    a sidecar (too long, no disk headroom, uade failed on it) within
    ``_UADE_VU_SKIP_TTL_S``, else None.  GET /vu sends it as
    ``X-VU-Unavailable`` so the player stops asking."""
    key = _ck(track_id, "uade", subsong=subsong)
    t = _UADE_VU_SKIPPED.get(key)
    if t is None:
        return None
    if time.monotonic() - t >= _UADE_VU_SKIP_TTL_S:
        _UADE_VU_SKIPPED.pop(key, None)
        return None
    return "skipped"


def _note_uade_vu_skipped(key: str) -> None:
    _UADE_VU_SKIPPED[key] = time.monotonic()
    _UADE_VU_SKIPPED.move_to_end(key)
    while len(_UADE_VU_SKIPPED) > 256:
        _UADE_VU_SKIPPED.popitem(last=False)


def is_uade_routed(path_str: str, track=None) -> bool:
    """Does playback route this track through uade (Amiga)?  Name-only, no
    file IO: a uade suffix token / prefix-form name — AdLib names and owned
    extensions excluded, exactly as ``_render_ident`` decides (pass ``track``
    so a scanner-verified Amiga module counts).  (A magic-less ``.sid`` —
    SidMon — is otherwise decidable only from the file, so it doesn't count
    here.)"""
    ext, uade_named = _render_ident(path_str or "", track)
    return bool(uade_named) or ext in _UADE_EXTS


def reset_uade_vu_latch() -> None:
    """Forget a "this uade123 can't dump voices" verdict (e.g. when the
    ``uade_vu_meters`` setting is saved) so the next request tries again."""
    global _UADE_VU_UNSUPPORTED
    _UADE_VU_UNSUPPORTED = False


def _note_uade_vu_wanted(key: str, src_path: Path, subsong: int,
                         zip_pin_id: str | None, *, cache_key: str | None = None,
                         base: int = 0) -> None:
    if _SHARE_PLAYER.get():               # (a share visitor's player has no meter)
        return
    prev = _UADE_VU_WANTED.get(key)
    served_at = prev[3] if prev is not None else time.monotonic()
    _UADE_VU_WANTED[key] = (Path(src_path), int(subsong), zip_pin_id, served_at,
                            cache_key or key, int(base))
    _UADE_VU_WANTED.move_to_end(key)
    while len(_UADE_VU_WANTED) > _UADE_VU_WANTED_MAX:
        _UADE_VU_WANTED.popitem(last=False)


def _uade_vu_still_wanted(key: str) -> bool:
    """Did the meter ask for ``key`` recently (the listener is still on it)?"""
    t = _UADE_VU_LAST_POLL.get(key)
    return t is not None and time.monotonic() - t <= _UADE_VU_POLL_FRESH_S


def request_uade_vu(track_id: str, subsong: int = 0) -> bool:
    """Start the per-voice VU pass for a uade render this server has served
    (GET /vu calls it on a sidecar miss).  False when nothing was served for
    that track/subsong or the meters are off.  True otherwise — the pass is
    started (deduped; it waits for a render still in progress), or, within
    ``_UADE_VU_MIN_PLAYED_S`` of the first serve, left for the next ask so a
    track skipped right away never costs it.  Every call marks the track as
    still wanted (see ``_uade_vu_still_wanted``)."""
    key = _ck(track_id, "uade", subsong=subsong)
    ent = _UADE_VU_WANTED.get(key)
    if (ent is None or not _uade_vu_enabled()
            or uade_vu_skipped_reason(track_id, subsong) is not None):
        return False
    now = time.monotonic()
    _UADE_VU_LAST_POLL[key] = now
    _UADE_VU_LAST_POLL.move_to_end(key)
    while len(_UADE_VU_LAST_POLL) > _UADE_VU_WANTED_MAX:
        _UADE_VU_LAST_POLL.popitem(last=False)
    src, ss, pin_id, served_at, cache_key, base = ent
    if now - served_at < _UADE_VU_MIN_PLAYED_S:
        return True
    _spawn_uade_vu(cache_key, src, ss, pin_id, base=base, poll_key=key)
    return True


def _spawn_uade_vu(key: str, src_path: Path, subsong: int,
                   zip_pin_id: str | None = None, *, base: int = 0,
                   poll_key: str | None = None) -> None:
    """Build the per-voice VU sidecar for a cached uade WAV in the background.

    A second full uade pass plus a dump parse, so it never delays audio: it
    waits for the render, then ``_UADE_VU_START_DELAY``, then the LOWEST
    background priority, once per key — and is dropped (not marked done, so a
    later ask starts it again) when the meter stopped asking for ``poll_key``
    (default ``key``) before it got going.  Only the uade run holds the
    background slot; the dump parse and the sidecar write happen after it is
    released, off the event loop.  Holds the zip-extract pin so the source
    module isn't evicted mid-pass, and the cache pin so the WAV isn't.
    """
    if key in _UADE_VU_INFLIGHT or not _uade_vu_enabled():
        return
    binary = _find_renderer(settings.uade123_path, "uade123")
    if not binary:
        return
    poll_key = poll_key or key
    _UADE_VU_INFLIGHT.add(key)
    if zip_pin_id:
        _zip_pin(zip_pin_id)

    async def _run():
        global _UADE_VU_UNSUPPORTED, _UADE_VU_UNSUPPORTED_AT
        from soniqboom.core.conversion_cache import (
            inflight_event, get_cached, pin as _pin, unpin as _unpin,
        )
        pinned = attempted = wrote = unsupported = False
        dump = None
        try:
            ev = inflight_event(key)
            if ev is not None:
                await ev.wait()
            wav = await get_cached(key)

            def _vu_wanted() -> bool:
                # (stats — the source may be on a network drive: off the loop)
                return not wav.with_suffix(".vu").exists() and Path(src_path).exists()
            if wav is None or not await _pb_at(src_path, _vu_wanted):
                return
            _pin(key)
            pinned = True
            if _UADE_VU_START_DELAY > 0:
                await asyncio.sleep(_UADE_VU_START_DELAY)
            if not _uade_vu_still_wanted(poll_key):
                return                    # the listener moved on
            async with _bg_render_sem.slot(PRIO_VU):
                # Re-check after the (possibly long) wait for a slot: another
                # pass may have written it, the listener may have moved on, or
                # the source may be gone (an unpinned remote-cache entry, a
                # moved file) — a vanished source must not read as "this uade
                # build can't dump".
                if (not _uade_vu_still_wanted(poll_key)
                        or not await _pb_at(src_path, _vu_wanted)):
                    return
                attempted = True
                dump = await _uade_vu_dump(binary, Path(src_path), subsong, wav, base=base)
            # The slot is free again: write (a dump file: parse) outside it.
            if dump is False:
                unsupported = True
                _UADE_VU_UNSUPPORTED = True
                _UADE_VU_UNSUPPORTED_AT = time.monotonic()
                log.info("uade123 has no --write-audio support — Amiga VU meters "
                         "fall back to the spectrum view")
            elif dump is not None:
                done, dump = dump, None   # _uade_vu_finish owns (and removes) a file
                wrote = bool(await _uade_vu_finish(done, wav, Path(src_path).name))
        except Exception:
            log.debug("UADE VU background pass failed for %s", key, exc_info=True)
        finally:
            if isinstance(dump, tuple):
                Path(dump[0]).unlink(missing_ok=True)
            if pinned:
                _unpin(key)
            if zip_pin_id:
                try:
                    _zip_unpin(zip_pin_id)
                except Exception:
                    pass
            if attempted:
                # Done (sidecar written, skipped for length/disk, or failed):
                # later polls must not re-run the pass.  A new play re-registers.
                _UADE_VU_WANTED.pop(poll_key, None)
                # No sidecar and not the build-wide latch: tell the meter this
                # tune's won't come (GET /vu → X-VU-Unavailable: skipped).
                if not wrote and not unsupported:
                    _note_uade_vu_skipped(poll_key)
            _UADE_VU_INFLIGHT.discard(key)

    _bg_keep(asyncio.ensure_future(_run()))


async def _serve_uade(request: Request, track_id: str, track, path: Path,
                      subsong: int, *, web_session: bool, background,
                      zip_pin_id: str | None, xf: "_Xform | None" = None) -> Response:
    """Serve a uade-rendered track through ``_serve_live``: uade123 pipes its
    PCM, so the growing WAV plays while it renders.  The length promised up
    front is a stored one (``_uade_expected_seconds``) — never exact — so
    only our web UI gets the growing file; Subsonic, DLNA and cast wait for
    the finished one."""
    base = await _uade_resolve_base(track_id, track, path, subsong)
    key = uade_cache_key(track_id, subsong, base)
    expected = _uade_expected_seconds(track, subsong, track_id)
    _note_uade_vu_wanted(_ck(track_id, "uade", subsong=subsong), path, subsong,
                         zip_pin_id, cache_key=key, base=base)

    async def _after(cached_path):
        # uade formats are render-only: the scan stored duration 0 — uade123
        # renders to the tune's natural end, so persist the WAV's real length
        # (default tune only; the render is the authority, so a stale stored
        # value is corrected too).
        await _backfill_rendered_duration(track_id, track, cached_path, 0.0,
                                          subsong=subsong, authoritative=True,
                                          rev=_uade_render_rev())

    return await _serve_live(
        request, track_id=track_id, format_type="uade", subsong=subsong, key=key,
        render_fn=lambda: _render_uade(path, subsong=subsong, live_key=key,
                                       expected_seconds=expected, subsong_base=base),
        cache_kw={"variant": uade_cache_variant(subsong, base)},
        web_session=web_session, background=background, xf=xf,
        rendered=lambda: (_soundmon1.RENDERER if _tfield(track, "format") == _soundmon1.FORMAT
                          else _uade_rendered_by(track_id, path, subsong, base)),
        after_render=_after)


def _uade_rendered_by(track_id: str, path: Path, subsong: int, base: int) -> str:
    """``X-Rendered`` of a uade play of tune ``subsong`` of ``path``:
    mlrender for a Musicline Editor tune this run learnt uade doesn't play
    (``musicline.mlrender_plays``), else uade123 — remembered for
    ``renderer_key_for`` when the file is a Musicline module.  A render
    cached in an earlier run is named by this run's verdicts.  Reads
    nothing."""
    key = "mlrender" if _musicline.mlrender_plays(path, subsong, base) else "uade123"
    if _musicline.known_digest(path):
        _note_rendered_by(track_id, key)
    return key


async def _live_attach(*, track_id: str, format_type: str, subsong: int, key: str,
                       render_fn, cache_kw: "dict | None" = None
                       ) -> "tuple[asyncio.Future | None, Path | None, dict | None]":
    """``(task, cached, live)`` for a live-capable render of ``key``: the
    cached file, else the live entry of the render in progress — started
    here (``task``, the ``get_or_render`` future) unless one is running."""
    from soniqboom.core.conversion_cache import get_or_render, get_cached, NO_INTEREST
    cached = await get_cached(key)
    if cached is not None:
        return None, cached, None
    live = _UADE_LIVE.get(key)
    task = None
    stopping = live is not None and bool(live.get("stopped"))
    if live is None or live["complete"].is_set() or stopping:
        # (A render being stopped — nobody listened — is never attached to:
        # a fresh one starts once it has ended, ``get_or_render``'s re-entry.)
        # (This task only starts the render and holds its result: the caller
        # says itself whether it wants the render — ``conversion_cache.interest``.)
        task = asyncio.ensure_future(get_or_render(
            track_id=track_id, format_type=format_type, subsong=subsong,
            render_fn=render_fn, interest=NO_INTEREST, **(cache_kw or {})))
        task.add_done_callback(lambda f: f.cancelled() or f.exception())
        _bg_keep(task)
        # The render registers its live entry before it waits for a slot.
        live = await _await_uade_live(key, task, timeout=6.0 if stopping else 2.0)
    return task, None, live


async def _live_open_audible(live: dict, timeout: float = 45.0) -> "_FdHandle | None":
    """Wait until the live render ``live`` is audible, then open its growing
    file — or None when it ended first (failed, silent, or simply short: the
    cache then has it) or stayed silent for ``timeout`` s.

    Never answer before audible audio is in: a file the renderer rejects, or
    a tune that plays only silence, must reach the player as an error, not
    as silence.  The render wakes ``data`` on its first bytes, its first
    audible ones and when it ends.  The descriptor is opened NOW: it
    survives the move into the cache, a lazy open did not."""
    deadline = time.monotonic() + timeout
    while not live.get("audible") and not live["complete"].is_set():
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            await asyncio.wait_for(live["data"].wait(), rem)
        except asyncio.TimeoutError:
            break
    if not live.get("audible") or live["complete"].is_set():
        return None
    try:
        h = await _open_fd_handle(live["path"])
    except OSError:
        return None                     # (moved into the cache meanwhile: it serves)
    # A listener reads the render while this descriptor is open: it is never
    # stopped for another render then (nor within the grace after it closes).
    handles = live.get("handles")
    st = live.get("listen")
    if st is not None:
        h._on_closing = lambda: st.__setitem__("last_read", time.monotonic())
        h._on_close = lambda: _note_listener_gone(st)
        _note_listener(st)
    if handles is not None:
        handles.add(h)
    return h


async def _serve_live(request: Request, *, key: str, **kw) -> Response:
    """``_serve_live_body`` — the request wanting the render of ``key`` for as
    long as it prepares its answer; a listener reading the growing file
    wants it afterwards (``_live_open_audible``)."""
    from soniqboom.core.conversion_cache import interest
    with interest(key):
        return await _serve_live_body(request, key=key, **kw)


async def _serve_live_body(request: Request, *, track_id: str, format_type: str,
                           subsong: int, key: str, render_fn,
                           cache_kw: "dict | None" = None, web_session: bool,
                           background, xf: "_Xform | None", rendered,
                           after_render=None) -> Response:
    """Serve a track whose render can be played while it runs (a live render:
    ``_LiveWav``): cache hit → the file with Range; otherwise attach to (or
    start) the render and, once it is audible, play the growing WAV — first
    audio in well under a second instead of after the whole render.

    Who gets the growing file:
      • our web UI (``web_session``): with a known length (``expected_size``
        — exact, or a stored length the player corrects once the render is
        complete) every request (no Range, probes, seeks) is served against
        the final size; with an unknown length an open-ended first request
        (no Range / ``bytes=0-``) streams under a provisional "read to the
        end" header — except to Safari, whose media stack needs real
        byte-range answers: it waits for the finished file.  A range probe
        (``bytes=0-1`` — any WebKit, including home-screen apps and in-app
        web views whose UA lacks "Safari") waits for it too, then gets a real
        206;
      • a share link's page (``visitor``): with a length the render keeps
        (``exact`` / ``planned``) as our web UI; else an open-ended first
        request streams "to the end" — nothing corrects a stored length that
        turns out wrong there (Chrome waits for the missing end for good,
        WebKit asks for it without pause).  Safari, and a request for the
        whole file (``_SHARE_WHOLE``), wait;
      • any other GET client (Subsonic, DLNA, the cast byte-server) only when
        the length is EXACT (``live["exact"]``: the renderer was told it and
        produces it): they need a true Content-Length, and nothing corrects
        a stored length that turns out wrong for them.
    A request for another codec / a bitrate cap (``xf.codec``) without a time
    offset gets a live encode of the growing file (``_transcode_growing_render``;
    with an estimated Content-Length asked for, only when the length is
    exact).  Everyone else, and a time offset, waits for the finished file.

    ``render_fn`` renders with ``live_key=key``; ``cache_kw`` are the
    ``get_or_render`` arguments beyond the subsong that make ``key``
    (soundfont, variant).  ``after_render(cached_path)`` (a coroutine
    function: the duration backfill) runs once the render is cached — before
    the answer on the blocking path, in the background after a progressive
    start.  ``rendered`` names the renderer (``X-Rendered``) — or is a function
    naming it, called when the answer's headers are made (the render has
    chosen its renderer by then, or the cached one is answered).  WebKit reads the
    end of a WAV's audio before it plays: the stream route lays its WAVs out
    so that read is answered at once (``_WEBKIT_ALIGN``)."""
    from soniqboom.core.conversion_cache import known_silent
    transform = xf is not None and xf.active
    visitor = _SHARE_PLAYER.get() and not _CHANNEL_PLAYER.get()

    def _rname() -> str:
        return rendered() if callable(rendered) else rendered
    # Cached packed: answered from its decode while it is written.
    if not transform and _conversion_cache_mod.is_packed(key):
        _packed = await _serve_packed_hit(
            request, key, headers={"X-Rendered": _rname(), "X-Cache": "hit"},
            background=background, xf=xf, after=after_render)
        if _packed is not None:
            return _packed
    task, cached, live = await _live_attach(
        track_id=track_id, format_type=format_type, subsong=subsong, key=key,
        render_fn=render_fn, cache_kw=cache_kw)

    range_hdr = (request.headers.get("range") or "").strip()
    open_ended = not range_hdr or range_hdr == "bytes=0-"
    # (the length told: 0 = "to the end")
    told = live["expected_size"] if live is not None else 0
    if visitor and live is not None and not (live.get("exact") or live.get("planned")):
        told = 0
    if (not transform and cached is None and live is not None
            and request.method == "GET"
            and not live["complete"].is_set() and not known_silent(key)
            and ((visitor and not _SHARE_WHOLE.get()
                  and (told > 0 or (open_ended and not _is_safari(request))))
                 or (web_session and (live["expected_size"] > 0
                                   or (open_ended and not _is_safari(request))))
                 or (not web_session and live.get("exact")
                     and live["expected_size"] > 0))):
        handle = await _live_open_audible(live)
        # None: a short tune finished while we waited (the cache below serves
        # the complete file), or the render failed / came out silent (the
        # task below raises its error).
        if handle is not None:
            _live_finish_later(
                task, after_render,
                lambda: _live_attach_task(track_id, format_type, subsong, render_fn,
                                          cache_kw, weak=True))
            headers = {"X-Rendered": _rname(), "X-Cache": "miss-progressive"}
            if told <= 0:
                headers["X-Render-Length"] = "unknown"
                # (a file that states a length gets the "to the end" header)
                own = {} if live["expected_size"] <= 0 else dict(
                    head=_streaming_wav_header(
                        live.get("rate", _UADE_RATE), live.get("channels", _UADE_CH),
                        live.get("bits", 16), float_=bool(live.get("float"))),
                    data_start=_WAV_HEADER_LEN)
                return await _chunked_growing_file_response(
                    request, live["path"], 0, live["complete"],
                    media_type="audio/wav", headers=headers,
                    data_event=live["data"], inflight=live,
                    unpin_key=None, background_task=background, fd=handle, **own,
                )
            # Known length: exact Content-Length (no Range), or a 206 against
            # the final size — a ``bytes=0-1`` probe gets its 2 bytes, not
            # the whole growing file.
            return await _growing_file_range_response(
                request, live["path"], live["expected_size"], live["complete"],
                media_type="audio/wav", headers=headers,
                data_event=live["data"], inflight=live,
                unpin_key=None, background_task=background, fd=handle,
            )

    # Another codec (Subsonic ``format=`` / a bitrate cap, no time offset) of
    # a render still running: a live encode of the growing file, whatever
    # its length (the encode is chunked) — unless the client wants an
    # estimated Content-Length, which needs the exact one.
    if (xf is not None and xf.codec and not xf.seek and request.method == "GET"
            and cached is None and live is not None
            and not live["complete"].is_set() and not known_silent(key)
            and (_estimate_len_ctx.get() is None
                 or (live.get("exact") and live["expected_size"] > 0))):
        done = await _cached_rendered_transcode(track_id, xf, key)
        if done is not None:
            return await _serve_rendered_transcode_hit(
                request, done, xf, {"X-Rendered": _rname()}, background)
        feed = await _live_feed_of(live)
        if feed is not None:
            attach = (lambda: _live_attach_task(track_id, format_type, subsong,
                                                render_fn, cache_kw, weak=True))
            _live_finish_later(task, after_render, attach)
            rendered_task = task if task is not None else asyncio.ensure_future(attach())
            if task is None:
                rendered_task.add_done_callback(lambda f: f.cancelled() or f.exception())
            exact_s = ((live["expected_size"] - _WAV_HEADER_LEN)
                       / live.get("bytes_per_sec", _UADE_BYTES_PER_SEC)
                       if live.get("exact") and live["expected_size"] > 0 else None)
            return await _transcode_growing_render(
                request, track_id=track_id, feed=feed, xf=xf, source_key=key,
                rendered=lambda: asyncio.shield(rendered_task),
                headers={"X-Rendered": _rname(), "X-Cache": "miss-progressive"},
                background=background, src_seconds=exact_s)

    if task is None:
        task = _live_attach_task(track_id, format_type, subsong, render_fn, cache_kw)
    cached_path, hit = await task
    if after_render is not None:
        await after_render(cached_path)
    return await _serve_rendered(
        request, cached_path,
        headers={"X-Rendered": _rname(), "X-Cache": "hit" if hit else "miss"},
        background=background, xf=xf, track_id=track_id, source_key=key,
    )


async def _live_feed_of(live: dict):
    """The growing file of the live render ``live`` as an async iterator of a
    whole WAV, once it is audible — or None (``_live_open_audible``).  Ends
    with the render; raises ``_RenderAborted`` when the render fails
    part-way.  Its header is the file's own only when the length is EXACT;
    otherwise a "read to the end" one: a consumer (ffmpeg) honours a header's
    length, and a stored length that turned out wrong must never cut an
    encode short of the render (or leave it padded)."""
    handle = await _live_open_audible(live)
    if handle is None:
        return None
    if live.get("exact") and live["expected_size"] > 0:
        resp = await _chunked_growing_file_response(
            None, live["path"], live["expected_size"], live["complete"],
            media_type="audio/wav", data_event=live["data"], inflight=live, fd=handle)
    else:
        resp = await _chunked_growing_file_response(
            None, live["path"], 0, live["complete"], media_type="audio/wav",
            data_event=live["data"], inflight=live, fd=handle,
            head=_streaming_wav_header(live.get("rate", _UADE_RATE),
                                       live.get("channels", _UADE_CH), live.get("bits", 16),
                                       float_=bool(live.get("float"))),
            data_start=_WAV_HEADER_LEN)
    return resp.body_iterator


def _live_attach_task(track_id: str, format_type: str, subsong: int, render_fn,
                      cache_kw: "dict | None", *, weak: bool = False):
    """A ``get_or_render`` call for a live-capable render: a cache hit, an
    attach to the render in progress, or (nothing running) a new render.
    ``weak``: bookkeeping that follows the render, never a reason to keep it."""
    from soniqboom.core.conversion_cache import get_or_render, NO_INTEREST
    return get_or_render(track_id=track_id, format_type=format_type,
                         subsong=subsong, render_fn=render_fn,
                         interest=NO_INTEREST if weak else None, **(cache_kw or {}))


async def _await_uade_live(key: str, task: "asyncio.Future",
                           timeout: float = 2.0) -> "dict | None":
    """The live entry of the render ``task`` is starting for ``key`` — woken
    the moment the render registers it (``_LiveWav``; or the task ends, e.g.
    it attached to another render), at most ``timeout`` s."""
    def _usable(lv):
        return lv if (lv is not None and not lv.get("stopped")) else None
    live = _UADE_LIVE.get(key)
    if (live is not None and not live["complete"].is_set() and not live.get("stopped")) \
            or task.done():
        return _usable(live)
    ev = _UADE_LIVE_REGISTERED.setdefault(key, asyncio.Event())
    waiter = asyncio.ensure_future(ev.wait())
    try:
        await asyncio.wait({waiter, task}, timeout=timeout,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
        if _UADE_LIVE_REGISTERED.get(key) is ev:
            _UADE_LIVE_REGISTERED.pop(key, None)
    return _usable(_UADE_LIVE.get(key))


def _live_finish_later(task, after_render, attach) -> None:
    """After a progressive start: once the render is cached, run
    ``after_render`` on it (the response is already streaming).  ``attach()``
    gives the render's result when this request didn't start it."""
    if after_render is None:
        return

    async def _after():
        try:
            cached_path, _ = await (task if task is not None else attach())
            await after_render(cached_path)
        except Exception:
            log.debug("post-render bookkeeping failed", exc_info=True)
    _bg_keep(asyncio.ensure_future(_after()))


async def live_wav_feed(track_id: str, *, format_type: str, subsong: int, key: str,
                        render_fn, cache_kw: "dict | None" = None):
    """For an in-process consumer that reads a rendered WAV from its first byte
    (the cast pipeline's ffmpeg): an async iterator over the growing file of
    the live render of ``key`` — attached to, or started with ``render_fn``
    (as ``_serve_live`` does) — once it is audible; it ends with the render
    and raises (``_RenderAborted``) when the render fails part-way.  None
    when there is nothing live to read: already cached, a tune that just
    rendered silent, or a render that ended (or failed) before it was
    audible — the caller then takes the cached file or the render's error
    through ``get_or_render``, which attaches to the same render."""
    from soniqboom.core.conversion_cache import known_silent, interest
    if known_silent(key):
        return None
    with interest(key):              # (the feed's reader wants it from then on)
        task, cached, live = await _live_attach(
            track_id=track_id, format_type=format_type, subsong=subsong, key=key,
            render_fn=render_fn, cache_kw=cache_kw)
        if cached is not None or live is None or live["complete"].is_set():
            return None
        return await _live_feed_of(live)


async def sid_wav_feed(sid_path: Path, subsong: int, duration: int, full_key: str,
                       stereo: bool = False):
    """``live_wav_feed`` for a C64 SID: the progressive render's whole WAV
    (``_serve_sid_progressive`` as a non-web caller — the same render pool,
    caching and attach-to-a-running-render as a progressive play) as an async
    iterator, once the render is audible; it raises (``_RenderAborted``) when
    the render dies or stalls part-way.  None when it can't start (pool full,
    the render failed at once, or it ended before this caller could read it
    live): the caller renders blocking, which surfaces the error or finds the
    cached file.  A tune that plays only silence raises the cache's 422.
    ``stereo``: a multi-chip tune (``sid_stereo``)."""
    from soniqboom.core.conversion_cache import known_silent
    if known_silent(full_key):
        return None
    resp = await _serve_sid_progressive(None, sid_path, subsong, duration, full_key,
                                        base_headers={}, background=None, web=False,
                                        stereo=stereo)
    return resp.body_iterator if resp is not None else None


# The Paula dump grows at ~2.5 MB per tune-second (measured).  The VU pass
# runs AFTER the main render, only when the now-known duration is within this
# cap (a runaway looping tune is cut at ~512 s by uade itself).  Where
# ``os.mkfifo`` exists uade writes the dump into a FIFO that is parsed as it
# arrives (``uade_vu.parse_stream``): nothing is stored.  Elsewhere it goes to
# a temp file, and only with disk headroom.
_UADE_VU_MAX_TUNE_S = 420
_UADE_VU_MIN_FREE_BYTES = 4 * 1024**3


def _uade_vu_cmd(binary: str, path: Path, subsong: int, base: int, dump: str,
                 duration: float = 0.0) -> list[str]:
    """uade123 argv for a VU pass — run it with ``cwd=_uade_cwd(path)`` (the
    module goes by its bare name, like ``_render_uade``; ``dump`` stays an
    absolute path).  ``duration`` (the cached render's length) ends the pass
    just after it — the meters need no more, and a looping tune would
    otherwise run to uade's ~512 s subsong timeout."""
    cmd = [binary, "-1", "--filter=A1200", "--headphones",
           f"--write-audio={dump}", "-e", "wav", "-f", os.devnull,
           *_uade_formats.player_args(path, binary)]
    cmd += _uade_subsong_arg(subsong, base)
    if duration > 0:
        cmd += ["-w", str(min(3600, math.ceil(duration) + 1))]
    return cmd + ["--", path.name]


def _uade_vu_cannot_dump(err: bytes | None) -> bool:
    """Does uade's stderr say this BUILD can't dump voices (no write-audio
    support, or the option is unknown) — rather than this tune failing?"""
    low = (err or b"")[:4096].decode("utf-8", "replace").lower()
    return any(m in low for m in ("write audio", "write-audio", "writeaudio",
                                  "unrecognized option", "unknown option",
                                  "invalid option"))


async def _uade_vu_dump(
    binary: str, path: Path, subsong: int, wav_path: Path, *, base: int = 0,
) -> "object | tuple[Path, float] | bool | None":
    """``_uade_vu_dump_file`` on ``path`` — unpacked first when XPK-packed
    (``_xpk_unpacked``); None (no meters for this tune) when it can't be, or
    when mlrender renders the tune (``_musicline_route``).  A SoundMon 1.0
    module's are soundmonrender's (``soundmon1.vu_result``: no uade run)."""
    try:
        async with _xpk_unpacked(path) as src:
            if await _pb(_soundmon1_route, src):
                # (soundmonrender renders it: its levels, ``soundmon1.vu_result``)
                return await _pb(_soundmon1.vu_result, src, subsong)
            if (await _musicline_route(src, subsong, base))[0]:
                return None               # rendered by mlrender: no uade voices
            return await _uade_vu_dump_file(binary, src, subsong, wav_path, base=base)
    except HTTPException:
        return None


async def _uade_vu_dump_file(
    binary: str, path: Path, subsong: int, wav_path: Path, *, base: int = 0,
) -> "object | tuple[Path, float] | bool | None":
    """The uade run of a per-voice VU pass (the part that needs a render
    slot).  Where ``os.mkfifo`` exists the dump is parsed while uade writes
    it and the ``VUResult`` is returned (``_uade_vu_dump_fifo``); elsewhere
    uade writes a temp file and ``(dump_path, duration)`` is returned for
    ``_uade_vu_parse`` — the caller then owns the dump file.  False when this
    uade build cannot dump voices at all (no dump and uade's stderr names the
    missing write-audio support or rejects the option), None when skipped or
    failed for this tune only — including a source that vanished, which must
    never switch the meters off for every tune.  Holds a render slot while
    uade runs, like every other renderer.
    """
    duration = _wav_audio_seconds(wav_path)
    if not (0 < duration <= _UADE_VU_MAX_TUNE_S):
        log.debug("UADE VU skipped for %s: duration %.0fs out of range",
                  path.name, duration)
        return None
    if hasattr(os, "mkfifo"):
        return await _uade_vu_dump_fifo(binary, path, subsong, duration, base=base)
    dump_tmp: Path | None = None
    keep = False
    try:
        import shutil as _sh
        if _sh.disk_usage(tempfile.gettempdir()).free < (
                _UADE_VU_MIN_FREE_BYTES + int(duration * 3 * 1024 * 1024)):
            log.info("UADE VU skipped for %s: low disk", path.name)
            return None
        _d = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".uadedump", delete=False)
        _d.close()
        dump_tmp = Path(_d.name)
        cmd = _uade_vu_cmd(binary, path, subsong, base, str(dump_tmp), duration)
        async with _render_sem:
            if not await asyncio.to_thread(path.exists):
                return None
            proc = await forksafe.spawn(
                *cmd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, cwd=_uade_cwd(path),
            )
            try:
                _, err = await asyncio.wait_for(
                    proc.communicate(), timeout=min(duration * 2 + 60, 600))
            except asyncio.TimeoutError:
                proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
                return None
        if dump_tmp.stat().st_size == 0:
            if not await asyncio.to_thread(path.exists):
                return None                      # the source went away mid-pass
            if _uade_vu_cannot_dump(err):
                return False                     # this build can't dump voices
            return None                          # this tune only
        keep = True
        return dump_tmp, duration
    except Exception:
        log.warning("UADE VU extraction failed for %s", path, exc_info=True)
        return None
    finally:
        if dump_tmp is not None and not keep:
            try:
                dump_tmp.unlink(missing_ok=True)
            except OSError:
                pass


async def _uade_vu_dump_fifo(
    binary: str, path: Path, subsong: int, duration: float, *, base: int = 0,
) -> "object | bool | None":
    """``_uade_vu_dump`` through a FIFO: uade writes the dump into it and a
    worker thread parses it as it arrives (``uade_vu.parse_stream``), so the
    dump (~2.6 MB per tune-second) never touches the disk and no free-space
    headroom is needed.  Returns the ``VUResult``, False (this build can't
    dump voices) or None (skipped / failed for this tune).

    We hold our own write end of the FIFO from before uade starts until it has
    ended: nothing ever blocks opening it, and the reader sees EOF only then —
    also when uade never opens it (a build without the option, a spawn that
    failed).  uade is killed on timeout or cancellation; the reader always
    drains to EOF, so uade never stalls on a full pipe.
    """
    from soniqboom.core import uade_vu
    loop = asyncio.get_running_loop()
    d = tempfile.mkdtemp(dir=_rtmp(), prefix="uadevu-")
    fifo = os.path.join(d, "dump")
    rfd = wfd = -1
    reader = None
    proc = None
    stats: dict = {}
    err = b""
    try:
        try:
            os.mkfifo(fifo, 0o600)
            rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            wfd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.set_blocking(rfd, True)
        except OSError:
            log.warning("UADE VU: could not set up a FIFO in %s", d, exc_info=True)
            return None

        def _read(fd: int = rfd) -> "object | None":
            with os.fdopen(fd, "rb", buffering=0) as fh:
                try:
                    return uade_vu.parse_stream(fh, duration, stats=stats)
                except Exception:
                    log.debug("UADE VU stream parse failed", exc_info=True)
                    while fh.read(1 << 16):      # never leave the writer blocked
                        pass
                    return None
        reader = loop.run_in_executor(None, _read)
        rfd = -1                                 # the reader owns (and closes) it
        cmd = _uade_vu_cmd(binary, path, subsong, base, fifo, duration)
        async with _render_sem:
            if not await asyncio.to_thread(path.exists):
                return None
            proc = await forksafe.spawn(
                *cmd, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, cwd=_uade_cwd(path),
            )
            try:
                _, err = await asyncio.wait_for(
                    proc.communicate(), timeout=min(duration * 2 + 60, 600))
            except asyncio.TimeoutError:
                proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                return None
        os.close(wfd)
        wfd = -1
        result = await reader
        reader = None
        if not stats.get("bytes"):
            if not await asyncio.to_thread(path.exists):
                return None                      # the source went away mid-pass
            if _uade_vu_cannot_dump(err):
                return False                     # this build can't dump voices
            return None                          # this tune only
        return result
    except Exception:
        log.warning("UADE VU extraction failed for %s", path, exc_info=True)
        return None
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        if wfd >= 0:
            os.close(wfd)                        # → EOF for the reader
        if rfd >= 0:
            os.close(rfd)
        if reader is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(reader), timeout=10.0)
        shutil.rmtree(d, ignore_errors=True)


async def _uade_vu_write(result, wav_path: Path, name: str = "") -> bool | None:
    """Write a parsed VU result as the sidecar next to ``wav_path`` (in a
    worker thread).  True when written, else None."""
    if result is None or result.frames <= 0:
        return None
    from soniqboom.core import openmpt_vu
    vu_path = wav_path.with_suffix(".vu")
    await asyncio.get_running_loop().run_in_executor(
        None, openmpt_vu.write_sidecar, vu_path, result,
    )
    log.info("UADE VU sidecar for %s: %d ch × %d frames @ %d Hz",
             name or wav_path.name, result.channels, result.frames,
             result.sample_rate)
    return True


async def _uade_vu_parse(dump_tmp: Path, duration: float, wav_path: Path,
                         name: str = "") -> bool | None:
    """Parse a VU dump file and write the sidecar next to ``wav_path`` — both
    in a worker thread (the chunked parser keeps its GIL holds to a few ms).
    True when a sidecar was written, else None.  Always removes the dump."""
    try:
        from soniqboom.core import uade_vu
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, lambda: uade_vu.parse_dump(dump_tmp, duration),
        )
        return await _uade_vu_write(result, wav_path, name)
    except Exception:
        log.warning("UADE VU parse failed for %s", name or wav_path, exc_info=True)
        return None
    finally:
        try:
            Path(dump_tmp).unlink(missing_ok=True)
        except OSError:
            pass


async def _uade_vu_finish(dump, wav_path: Path, name: str = "") -> bool | None:
    """Turn what ``_uade_vu_dump`` returned into the sidecar: a ``VUResult``
    is written, a ``(dump_path, duration)`` file is parsed first (and
    removed).  True when a sidecar was written, else None."""
    if isinstance(dump, tuple):
        return await _uade_vu_parse(dump[0], dump[1], wav_path, name)
    try:
        return await _uade_vu_write(dump, wav_path, name)
    except Exception:
        log.warning("UADE VU sidecar write failed for %s", name or wav_path, exc_info=True)
        return None


async def _uade_vu_pass(
    binary: str, path: Path, subsong: int, wav_path: Path, *, base: int = 0,
) -> bool | None:
    """Best-effort per-voice VU sidecar via a second, dump-only uade run.

    Kept OUT of the main render so the dump is bounded by the already-known
    tune duration — a VU failure or skip never affects the audio render.
    ``_uade_vu_dump`` then ``_uade_vu_finish``: True when a sidecar was
    written, False when this uade build cannot dump voices at all, None when
    skipped or failed for this tune only.  (``_spawn_uade_vu`` runs the two
    halves itself so the sidecar write happens outside the background slot.)
    """
    dump = await _uade_vu_dump(binary, path, subsong, wav_path, base=base)
    if dump is None or dump is False:
        return dump
    return await _uade_vu_finish(dump, wav_path, path.name)


# ── Hively (HVL) renderer ─────────────────────────────────────────────────
# HivelyTracker (.hvl) is AHX's multi-channel successor.  The Homebrew uade123
# build ships no Hively replay and libopenmpt can't load HVL either, so we
# bundle the HivelyTracker project's self-contained replay (BSD, vendored under
# ``soniqboom/native/hvl``) and compile a tiny ``hvl2wav`` converter once, on
# first use, into the writable data dir (so it works from a read-only app too).
async def _ensure_hvl2wav() -> "Path | None":
    """Return a built ``hvl2wav`` path, compiling it once if needed.

    Returns None when no C compiler is available — the caller raises a clear
    501 rather than the cryptic generic render failure.
    """
    global _hvl2wav_bin
    if _hvl2wav_bin and _hvl2wav_bin.exists():
        return _hvl2wav_bin
    # A pre-built hvl2wav on PATH (e.g. baked into a multi-stage Docker image by
    # the builder stage) wins — no C compiler is needed at runtime.
    _pre = shutil.which("hvl2wav")
    if _pre:
        _hvl2wav_bin = Path(_pre)
        return _hvl2wav_bin
    async with _native_build_lock("hvl2wav"):
        if _hvl2wav_bin and _hvl2wav_bin.exists():
            return _hvl2wav_bin
        return await _build_hvl2wav()


async def _build_hvl2wav() -> "Path | None":
    global _hvl2wav_bin
    src_dir = Path(__file__).resolve().parent.parent / "native" / "hvl"
    csrc = [src_dir / "hvl2wav.c", src_dir / "replay.c"]
    if not all(p.exists() for p in csrc):
        log.warning("HVL: bundled replay source missing under %s", src_dir)
        return None
    from soniqboom.config import get_data_dir
    out_dir = get_data_dir() / "native"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    binp = out_dir / "hvl2wav"
    newest_src = max(p.stat().st_mtime for p in csrc)
    if binp.exists() and binp.stat().st_mtime >= newest_src:
        _hvl2wav_bin = binp
        return binp
    cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if not cc:
        log.warning("HVL: no C compiler (cc/clang/gcc) — cannot build hvl2wav")
        return None
    try:
        _tmp_out = binp.with_suffix(".building")
        proc = await forksafe.spawn(
            cc, "-O2", "-w", str(csrc[0]), str(csrc[1]), "-o", str(_tmp_out), "-lm",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=120)
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("HVL: hvl2wav build failed to launch: %s", exc)
        return None
    if proc.returncode != 0 or not _tmp_out.exists():
        log.warning("HVL: hvl2wav build failed: %s", (err or b"").decode("utf-8", "replace")[:300])
        _tmp_out.unlink(missing_ok=True)
        return None
    os.replace(_tmp_out, binp)     # atomic — no truncated binary on interrupt
    try:
        binp.chmod(0o755)
    except OSError:
        pass
    log.info("HVL: built hvl2wav at %s", binp)
    _hvl2wav_bin = binp
    return binp


async def _render_hvl(path: Path, subsong: int = 0) -> Path:
    """Render a HivelyTracker (.hvl) module to WAV via the bundled hvl2wav.

    44.1 kHz / stereo / 16-bit signed LE — matches the other renderers so the
    cache + cast pipeline treats every rendered format uniformly.
    """
    binary = await _ensure_hvl2wav()
    if not binary:
        raise HTTPException(
            501,
            "HivelyTracker (HVL) decoder unavailable — a C compiler (cc / clang / "
            "gcc) is required to build the bundled replay.",
        )
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    # hvl2wav takes ATTACHED args: -f<freq>, -o<out>, -s<subsong>.  It writes
    # ``<out>.tmp`` then copies to ``<out>`` (overwriting our 0-byte temp).
    cmd = [str(binary), "-f44100", f"-o{tmp_wav.name}"]
    if subsong > 0:
        cmd.append(f"-s{subsong}")
    cmd.append(str(path))
    await _await_renderer(cmd, Path(tmp_wav.name), timeout=300, kind="HVL")
    return Path(tmp_wav.name)


# ── PSF console-music family (PSF/PSF2/USF/GSF/2SF/SSF/DSF/NCSF) ──────────
# Rendered via zxtune123 — the only cross-format CLI that bundles the
# reference cores (Highly Experimental, Highly Theoretical, lazyusf2, mGBA,
# vio2sf).  Linux: prebuilt from storage.zxtune.ru; macOS: built from source
# (see install.sh).  Absent binary → clear 501.

# S98 register dumps and Farbrausch V2 songs render through the same route:
# zxtune123, one tune per file, to the song's end — with no ``[TAG]`` block
# or library to read (``_psf_render_plan`` takes their length from the file,
# as the scan does: ``metadata.s98_seconds`` / ``v2m_seconds``).
_ZXTUNE_OWN_EXTS = {".s98", ".v2m"}
# Sharp X68000 MDX songs take the route too, rendered by mdxrender
# (``_render_mdx``: MXDRV + X68Sound, with the PDX sample file beside them).
_MDX_STREAM_EXTS = {".mdx"}
# …and four more one-tune formats, each with its own engine: SunVox projects
# (sunvoxrender), MSX MGSDRV songs (kssrender), GoatTracker 2 songs (gt2reloc
# converts them to a .sid, sidplayfp plays it) and FamiTracker modules
# (Furnace).  A GoatTracker ``.sng`` / FamiTracker ``.ftm`` shares its suffix
# with another engine's format: ``_render_ident`` names it by the record's
# format (``metadata.GOATTRACKER_FORMAT`` / ``FAMITRACKER_FORMAT``, set by the
# scan from the file's header) as ``_GOAT_ROUTE`` / ``_FAMI_ROUTE``, so every
# suffix-keyed route below sends it here; the renders go by the real suffix.
_SUNVOX_STREAM_EXTS = {".sunvox"}
_MGS_STREAM_EXTS = {".mgs"}
_GOAT_ROUTE = ".goattracker"
_FAMI_ROUTE = ".famitracker"
# …and DefleMask modules (Furnace too), whose ``.dmf`` is also libopenmpt's
# X-Tracker / DSMI / Software Visions suffix: named ``_DEFLE_ROUTE`` the same way.
_DEFLE_ROUTE = ".deflemask"
# …the modules xmprender (libxmp) plays — their own suffixes, and the packed
# modules ``core.prowizard`` converts to ProTracker for it — and C64
# Sidplayer songs (sidplayfp plays the ``.mus``, its ``.str`` beside it):
# a ``.mus`` is also uade's Amiga UFO suffix, so a Sidplayer song is named
# ``_SIDPLAYER_ROUTE`` by the record's format, as GoatTracker's is.
from soniqboom.core.metadata import (XMP_EXT_NAMES as _XMP_EXT_NAMES,  # noqa: E402
                                     PW_EXT_NAMES as _PW_EXT_NAMES)
_XMP_STREAM_EXTS = set(_XMP_EXT_NAMES) | set(_PW_EXT_NAMES)
_SIDPLAYER_ROUTE = ".sidplayer"
# …and Sawteeth songs (sawteethrender), whose ``.st`` is also uade's
# SynTracker suffix: named ``_SAWTEETH_ROUTE`` by the record's format.
_SAWTEETH_ROUTE = ".sawteeth"
# …and the ZX Spectrum (SAM Coupé, Amstrad CPC) tracker modules zxtune123
# plays (``metadata.ZX_FORMATS``): one tune per file, played to its end (no
# length to read here: the scan's, zxtune's, is the render's).  One whose
# suffix another engine has too (``metadata.ZX_SHARED_EXTS``: uade's ``.stp``
# / ``.sqt``, libopenmpt's ``.psm``, ``.str``) is named ``_ZX_ROUTE`` by the
# record's format (``_render_ident``).  Furnace modules (``.fur``) play
# through Furnace, as FamiTracker modules do.
_ZX_ROUTE = ".zxspectrum"
_ZX_STREAM_EXTS = {*(_md_exts.ZX_EXTS - _md_exts.ZX_SHARED_EXTS), _ZX_ROUTE}
_ZX_RENDER_EXTS = frozenset(_md_exts.ZX_EXTS)       # (by real suffix: a render's)
_ZX_MAX_S = 3600.0                  # a ZX render past this is a runaway: cut there
_FUR_STREAM_EXTS = {".fur"}
_PSF_STREAM_EXTS = {
    ".psf", ".minipsf", ".psf2", ".minipsf2", ".usf", ".miniusf",
    ".gsf", ".minigsf", ".2sf", ".mini2sf", ".ssf", ".minissf",
    ".minidsf", ".ncsf", ".minincsf",
    *_ZXTUNE_OWN_EXTS, *_MDX_STREAM_EXTS, *_SUNVOX_STREAM_EXTS, *_MGS_STREAM_EXTS,
    _GOAT_ROUTE, _FAMI_ROUTE, _DEFLE_ROUTE, *_XMP_STREAM_EXTS, _SIDPLAYER_ROUTE,
    _SAWTEETH_ROUTE, *_ZX_STREAM_EXTS, *_FUR_STREAM_EXTS,
}
# The PSF-route files a renderer of their own plays (not zxtune123 /
# dsfrender): routing name or real suffix → (kind, renderer key, format word).
_OWN_ENGINE = {
    ".mdx": ("mdx", "mdxrender", "MDX"),
    ".sunvox": ("sunvox", "sunvoxrender", "SunVox"),
    ".mgs": ("mgs", "kssrender", "MGSDRV"),
    ".sng": ("goat", "gt2reloc", "GoatTracker"),
    _GOAT_ROUTE: ("goat", "gt2reloc", "GoatTracker"),
    ".ftm": ("fami", "furnace", "FamiTracker"),
    _FAMI_ROUTE: ("fami", "furnace", "FamiTracker"),
    ".dmf": ("fami", "furnace", "DefleMask"),
    _DEFLE_ROUTE: ("fami", "furnace", "DefleMask"),
    ".fur": ("fami", "furnace", "Furnace"),
    ".mus": ("sidplayer", "sidplayfp", "C64 Sidplayer"),
    _SIDPLAYER_ROUTE: ("sidplayer", "sidplayfp", "C64 Sidplayer"),
    ".st": ("sawteeth", "sawteethrender", "Sawteeth"),
    _SAWTEETH_ROUTE: ("sawteeth", "sawteethrender", "Sawteeth"),
    **{e: ("xmp", "xmprender", n) for e, n in {**_XMP_EXT_NAMES, **_PW_EXT_NAMES}.items()},
}


def _own_engine(path_or_ext) -> "tuple[str, str, str] | None":
    """``(kind, renderer key, format word)`` of a PSF-route file whose own
    renderer plays it (``_OWN_ENGINE``), by its suffix or routing name; None
    for a PSF rip / S98 / V2M file (zxtune123, dsfrender).  A ``.sng`` /
    ``.ftm`` reaches the PSF route only as a GoatTracker song / FamiTracker
    module (``_render_ident``)."""
    s = str(path_or_ext)
    ext = s.lower() if s.startswith(".") and "/" not in s else Path(s).suffix.lower()
    return _OWN_ENGINE.get(ext)


# The PSF-route files whose own renderer plays one of several tunes: a
# GoatTracker song's subtunes, a FamiTracker module's tracks.  With more than
# one (the record's ``subsongs``) each is a tune of its own, keyed per tune
# (``_psf_tuned``; ``conversion_cache._cache_key(tuned=True)``).
_TUNED_KINDS = frozenset({"goat", "fami"})


def _psf_tuned(path_or_ext, track) -> bool:
    """Is this PSF-route play of ``track`` one tune of several — a GoatTracker
    song / FamiTracker module whose record counts more than one tune?  Then
    its renders are keyed per tune (``sub{N}``).  O(1)."""
    own = _own_engine(path_or_ext)
    return bool(own and own[0] in _TUNED_KINDS and _tune_count(track) > 1)


def _zxtune_kind(path: Path) -> str:
    """The format word a PSF-route render's messages name: "S98" / "V2M" /
    "MDX" / "SunVox" / "MGSDRV" / "GoatTracker" / "FamiTracker" for those
    files, "ZX Spectrum" for a ZX tracker module, else "PSF"."""
    own = _own_engine(path)
    if own:
        return own[2]
    if Path(path).suffix.lower() in _ZX_RENDER_EXTS:
        return "ZX Spectrum"
    return {".s98": "S98", ".v2m": "V2M"}.get(Path(path).suffix.lower(), "PSF")


def _sid_fidelity_tag() -> str:
    """The SID fidelity settings a GoatTracker render is made with
    (``_sid_render_cmd``: chip model, filter, filter curve, digiboost), as the
    SID cache key spells a non-default one (``conversion_cache._cache_key``);
    "" at the defaults."""
    tag = ""
    model = (getattr(settings, "sid_model", "auto") or "auto").lower()
    if model in ("6581", "8580"):
        tag += f"m{model}{'f' if getattr(settings, 'sid_model_force', False) else ''}"
    if not getattr(settings, "sid_filter", True):
        tag += "nf"
    curve = float(getattr(settings, "sid_filter_curve", -1.0))
    if 0.0 <= curve <= 1.0:
        tag += f"fc{curve:g}"
    if getattr(settings, "sid_digiboost", False):
        tag += "db"
    return tag


def _own_variant(kind: str) -> str:
    """The cache variant of a render by a PSF-route file's own renderer
    (``_own_engine``): a looping song's cap (MDX, MGSDRV, GoatTracker — the
    SID duration setting, which a longer song is played past since 2.5.1: "l";
    a changed setting renders the song again; for
    GoatTracker also the SID fidelity settings it plays with,
    ``_sid_fidelity_tag``), else the renderer's revision (SunVox, FamiTracker
    play to their end)."""
    cap = max(5, min(int(settings.sid_default_duration), 3600))
    return {"mdx": f"mdx{cap}l", "mgs": f"mgs{cap}l",
            "goat": f"gt{cap}l{_sid_fidelity_tag()}",
            "sunvox": "sv1", "fami": "ft1", "xmp": "xm1", "sawteeth": "sw1",
            "sidplayer": f"mu2{_sid_fidelity_tag()}"}[kind]


def _route_variant(path: Path) -> "str | None":
    """The cache variant a PSF-route play of ``path`` renders under now: a
    file its own renderer plays its variant (``_own_variant``: an MDX song's
    cap …), dsfrender's for a Dreamcast rip it plays
    (``dsf_render.cache_variant_for``), else None (zxtune123's).  Blocking (a
    Dreamcast rip's header)."""
    own = _own_engine(path)
    if own:
        return _own_variant(own[0])
    return _dsf.cache_variant_for(Path(path))


def _route_renderer(path: Path, dsf: bool = False) -> str:
    """The Settings → Renderers key of the renderer a PSF-route file plays
    through: its own (``_own_engine``: mdxrender for an MDX song …),
    dsfrender for a Dreamcast rip it renders (``dsf``), else zxtune123."""
    own = _own_engine(path)
    if own:
        return own[1]
    return _dsf.RENDERER if dsf else "zxtune123"


def _psf_has_magic(path: Path) -> bool:
    """Content sniff for the ``.psf`` extension collision: a PSF rip starts
    with 'PSF' + its version byte; Amiga SoundFactory modules (Modland's
    ``SoundFactory/*.psf``) don't — uade plays those.  An unreadable file
    counts as PSF (the PSF path then reports it)."""
    try:
        with open(path, "rb") as fh:
            return fh.read(3) == b"PSF"
    except OSError:
        return True


def _dsf_is_dreamcast(path: Path) -> bool:
    """Content sniff for the ``.dsf`` extension collision: 'PSF\\x12' =
    Sega Dreamcast rip (sequenced); 'DSD ' = Sony DSD audio stream."""
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"PSF\x12"
    except OSError:
        return False


_PSF_LIB_TAG_RE = re.compile(r"^_lib\d*$", re.IGNORECASE)


_PSF_TAG_MAX = 50_000        # the PSF spec's cap on the [TAG] block


def _psf_lib_present(folder: Path, name: str) -> bool:
    """Is library ``name`` (a path relative to the rip, "/" or "\\"
    separated) there — its folders as written, its file name in any case, or
    at least a file of that name beside the rip."""
    rel = name.replace("\\", "/").strip("/")
    sub, _, base = rel.rpartition("/")
    for where in ((folder / sub) if sub else folder, folder):
        try:
            if base.lower() in {n.lower() for n in os.listdir(where)}:
                return True
        except OSError:
            pass
    return False


def _psf_tag_lines(path: Path) -> list[str]:
    """The lines of a PSF-family rip's ``[TAG]`` block; empty when it has
    none or the file can't be read.  Reads only the header and the tag
    block."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
            if len(head) < 16 or head[:3] != b"PSF":
                return []
            fh.seek(16 + int.from_bytes(head[4:8], "little")
                    + int.from_bytes(head[8:12], "little"))
            tag = fh.read(5 + _PSF_TAG_MAX)
    except (OSError, ValueError, OverflowError):
        return []
    if tag[:5] != b"[TAG]":
        return []
    from soniqboom.core.metadata import _psf_tag_text
    return _psf_tag_text(tag[5:]).splitlines()


def _psf_missing_libs(path: Path) -> list[str]:
    """The libraries a PSF-family rip names in its ``[TAG]`` block
    (``_lib=driver.psflib``, ``_lib2=…``) that aren't there
    (``_psf_lib_present``); empty when none is missing or the file can't be
    read.  Reads only the header and the tag block."""
    libs: list[str] = []
    for line in _psf_tag_lines(path):
        key, sep, val = line.partition("=")
        if sep and _PSF_LIB_TAG_RE.match(key.strip()) and val.strip():
            libs.append(val.strip())
    return [n for n in libs if not _psf_lib_present(path.parent, n)]


def _psf_render_plan(path: Path) -> "tuple[float, float]":
    """``(seconds, fade)``: how long a PSF-family rip renders and how much of
    its end fades out — ``metadata.psf_play_plan`` of its ``[TAG]`` block,
    the same length + fade the scan stores as its duration; ``(length, 0)``
    with no fade, ``(0, 0)`` with no length.  Blocking (header + tag
    block).  An S98 / V2M file: ``(its length, 0)`` read from the file
    (``metadata.s98_seconds`` / ``v2m_seconds``, as the scan stores it); an
    MDX song ``(0, 0)`` — its render measures it (``_render_mdx``), as does
    every file its own renderer plays (``_own_engine``)."""
    from soniqboom.core.metadata import psf_play_plan
    ext = Path(path).suffix.lower()
    if _own_engine(path) or ext in _ZX_RENDER_EXTS:
        return 0.0, 0.0             # (its render measures the song itself)
    if ext in _ZXTUNE_OWN_EXTS:
        from soniqboom.core import metadata as _md
        try:
            with open(path, "rb") as fh:
                raw = fh.read(_md._ZXTUNE_FILE_MAX)
        except OSError:
            return 0.0, 0.0
        return (_md.s98_seconds(raw) if ext == ".s98" else _md.v2m_seconds(raw)), 0.0
    tags: dict[str, str] = {}
    for line in _psf_tag_lines(path):
        key, sep, val = line.partition("=")
        if sep:
            tags.setdefault(key.strip().lower(), val.strip())
    return psf_play_plan(tags)


def _psf_render_seconds(path: Path) -> float:
    """The length a PSF-family rip renders (``_psf_render_plan``); 0 when
    untagged.  Blocking."""
    return _psf_render_plan(path)[0]


def _sidplayer_seconds(track) -> float:
    """A C64 Sidplayer song's length when an earlier render stored it (the
    scan stores 0); 0 = unknown, or another kind of track.  A few seconds
    count as unknown: renders before 2.5.1 could end there, on a quiet intro
    (``_silence_end``), and the length declared is where the play ends."""
    from soniqboom.core.metadata import C64_SIDPLAYER_FORMAT
    if track is None or _tfield(track, "format") != C64_SIDPLAYER_FORMAT:
        return 0.0
    try:
        secs = float(_tfield(track, "duration") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return secs if secs > 5.0 else 0.0


async def _render_psf(path: Path, subsong: int = 0, *,
                      live_key: str | None = None,
                      expected_seconds: float = 0.0,
                      dsf_key: "bool | None" = None) -> Path:
    """Render a PSF-family file to WAV via zxtune123.

    PSF rips are one-track-per-file (minipsf per song, shared *lib beside
    it) — ``subsong`` is unused for them; a GoatTracker song / FamiTracker
    module plays its tune ``subsong`` (``_TUNED_KINDS``).  zxtune
    stops at the ``length`` tag, fading out inside it; a rip with a ``fade``
    tag is instead rendered with ``--loop`` (it plays on, unfaded), stopped
    at length + fade, and its last ``fade`` seconds faded out here
    (``_psf_render_plan``) — the full length, then the fade, as the
    duration the scan stores says.  A library the
    rip names (``_lib=…``) that isn't beside it is a 422 naming it
    (``_psf_missing_libs``) — zxtune would render nothing, exit 0.

    ``live_key``: a live render (``_LiveWav``) played while zxtune writes it
    — the console emulators are slow for some systems (a 3-minute Dreamcast
    rip takes ~9 s, a GBA one ~2 s).  ``expected_seconds``: the length it
    will render, when tagged (``_psf_render_seconds``).

    A Dreamcast rip dsfrender plays (``core/dsf_render.binary_for``: a
    ``.minidsf`` or ``.dsf`` with a Dreamcast header) renders through it
    instead (``dsf_render.render``) — zxtune123 is then not needed.  When
    dsfrender refuses it, renders no audio or only silence
    (``_dsf_falls_back``; not a timeout or a renderer we stopped) and
    zxtune123 is installed, the rip is routed to zxtune123 from then on
    (``dsf_render.note_failed``) and rendered by it at once.

    ``dsf_key``: the cache key the render is for — True: dsfrender's (a
    failure is then raised as a plain HTTP error, never a refusal that marks
    the track, and the caller renders again under zxtune123's key —
    ``_serve_psf``; a rip no longer routed to dsfrender is a plain 503 the
    caller answers the same way); False: zxtune123's (dsfrender is not
    used); None: whichever renders it (no cache key).

    An MDX song renders through mdxrender instead (``_render_mdx``), and
    every other file its own renderer plays through that (``_own_engine``:
    ``_render_sunvox``, ``_render_mgs``, ``_render_goattracker``,
    ``_render_famitracker``).
    """
    own = _own_engine(path)
    if own:
        fn = {"mdx": _render_mdx, "sunvox": _render_sunvox, "mgs": _render_mgs,
              "goat": _render_goattracker, "fami": _render_famitracker,
              "xmp": _render_xmp, "sidplayer": _render_sidplayer,
              "sawteeth": _render_sawteeth}[own[0]]
        if own[0] in _TUNED_KINDS:          # (their tunes: ``_psf_tuned``)
            return await fn(Path(path), subsong=max(0, int(subsong or 0)), live_key=live_key)
        if own[0] == "sidplayer":           # (its length is known from a render only)
            return await fn(Path(path), live_key=live_key, expected_seconds=expected_seconds)
        return await fn(Path(path), live_key=live_key)
    binary = _find_renderer(settings.zxtune123_path, "zxtune123")
    dsf = None if dsf_key is False else await _pb(_dsf.binary_for, Path(path))
    if dsf_key and not dsf:
        raise HTTPException(503, "This rip's renderer changed while its play started — "
                                 "try again.")
    zx = Path(path).suffix.lower() in _ZX_RENDER_EXTS
    if not binary and not dsf:
        raise HTTPException(
            501,
            "zxtune123 not installed — ZX Spectrum tracker modules require it. Re-run "
            "install.sh without --slim, or set renderers.zxtune123_path." if zx else
            "zxtune123 not installed — console music rips (PSF/USF/GSF/2SF/"
            "SSF/DSF), S98 and V2M files require it. Re-run install.sh, or set "
            "renderers.zxtune123_path.",
        )
    missing = await _pb(_psf_missing_libs, Path(path))
    if missing:
        names = " and ".join(missing) if len(missing) < 3 else ", ".join(missing)
        raise HTTPException(
            422,
            f"This PSF rip needs {names} next to it, and "
            f"{'it is' if len(missing) == 1 else 'they are'} missing.",
        )
    if dsf:
        if not binary:
            return await _dsf.render(dsf, Path(path), live_key=live_key,
                                     expected_seconds=expected_seconds)
        try:
            out = await _dsf.render(dsf, Path(path), live_key=live_key,
                                    expected_seconds=expected_seconds)
        except HTTPException as exc:
            if not _dsf_falls_back(exc):
                raise
            failure = exc
        else:
            from soniqboom.core.silence import wav_audible
            if await asyncio.to_thread(wav_audible, out) is not False:
                return out
            Path(out).unlink(missing_ok=True)
            failure = HTTPException(422, "dsfrender rendered only silence")
        await _pb(_dsf.note_failed, Path(path))
        log.info("dsfrender failed on %s (%s %s): zxtune123 renders it", Path(path).name,
                 failure.status_code, str(failure.detail)[:200])
        if dsf_key:
            raise HTTPException(failure.status_code, failure.detail)
        _unplayable.renderer_ran("zxtune123", "psf")
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    # zxtune REFUSES to overwrite an existing file yet still exits 0
    # ("File already exists", rc=0 — verified), which cached the pre-created
    # empty temp as a "successful" render.  Unlink the placeholder first.
    Path(tmp_wav.name).unlink(missing_ok=True)
    total, fade = await _pb(_psf_render_plan, Path(path))
    out = Path(tmp_wav.name)
    # File-based WAV backend: ``--wav filename=<out>``.  No display needed.
    loop = ["--loop"] if fade > 0 else []
    cmd = [binary, "--silent", *loop, "--wav", f"filename={out}", str(path)]
    if zx:
        # (a ZX module plays to its end: a render past ``_ZX_MAX_S`` — at
        # zxtune's speed, gigabytes — is a runaway, cut there)
        total = _ZX_MAX_S
    if live_key:
        return await _tail_render(
            cmd, out, live_key, kind=_zxtune_kind(path), timeout=600,
            expected_seconds=total if fade > 0 else expected_seconds,
            stop_after_s=total if fade > 0 or zx else 0.0, fade_s=fade, planned=fade > 0)
    if not fade and not zx:
        await _await_renderer(cmd, out, timeout=600, kind=_zxtune_kind(path))
        return out
    cap_bytes = int(round(total * 44100)) * 4
    ok = False
    try:
        if await _run_zxtune_to_cap(cmd, out, cap_bytes, kind=_zxtune_kind(path), wall_s=600):
            await asyncio.wrap_future(_pb_submit(_cap_and_fade_wav, out, cap_bytes, fade))
        if not _render_has_audio(out):
            raise _unplayable.no_audio(_zxtune_kind(path))
        ok = True
        return out
    finally:
        if not ok:
            out.unlink(missing_ok=True)


_MDX_FADE_MS = 8000          # the fade of an endless MDX song, cut at the SID duration


async def _render_mdx(path: Path, *, live_key: "str | None" = None) -> Path:
    """Render the MDX song ``path`` with ``mdxrender`` (portable_mdx: MXDRV
    + X68Sound — soniqboom/native/mdxrender) to a temp WAV, 44.1 kHz stereo:
    ``metadata.MDX_LOOPS`` loops, then MXDRV's fade-out (a song that doesn't
    loop to its end), 2 s for the release; one that never ends is cut at the
    SID duration setting with an 8 s fade (``metadata.mdx_cap``).  The length is measured first (``mdxrender -i``), so a
    live render (``live_key``) declares its exact length.  A PDX sample file
    the song names that isn't beside it is a 422 naming it; no mdxrender a
    501."""
    from soniqboom.core import metadata as _md
    binary = _find_renderer(settings.mdxrender_path, "mdxrender")
    if not binary:
        raise HTTPException(501, "mdxrender not installed — MDX files require it. "
                                 "Re-run install.sh, or set renderers.mdxrender_path.")
    info = await _pb(_md.mdx_info, path, binary)
    if info.get("pdx") and info.get("pdx_found") == "0":
        raise HTTPException(422, f"This MDX song needs {info['pdx']} next to it, "
                                 "and it is missing.")
    cap_s = _md.mdx_cap(info)
    # (the frames mdxrender writes: its measure in whole ms, floored to frames)
    frames = int(round(_md.mdx_seconds(info) * 1000)) * 44100 // 1000
    secs = frames / 44100
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, "-r", "44100", "-l", str(_md.MDX_LOOPS), "-m", str(cap_s),
           "-f", str(_MDX_FADE_MS), str(path), tmp_wav.name]
    _unplayable.renderer_ran("mdxrender", "psf")
    if live_key:
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="MDX",
                                  timeout=cap_s + 60, expected_seconds=secs,
                                  exact=secs > 0)
    await _await_renderer(cmd, Path(tmp_wav.name), timeout=cap_s + 60, kind="MDX")
    return Path(tmp_wav.name)


def _renderer_or_501(setting: str, binary: str, what: str) -> str:
    """The renderer ``binary`` (the ``setting`` path, else on PATH), or a 501
    naming the files that need it (``what``)."""
    found = _find_renderer(getattr(settings, setting, ""), binary)
    if not found:
        raise HTTPException(501, f"{binary} not installed — {what} require it. "
                                 f"Re-run install.sh, or set renderers.{setting}.")
    return found


async def _render_sunvox(path: Path, *, live_key: "str | None" = None) -> Path:
    """Render the SunVox project ``path`` with ``sunvoxrender`` (the SunVox
    Library — soniqboom/native/sunvoxrender) to a temp WAV, 44.1 kHz stereo:
    the project once, to its end (``metadata.sunvox_info`` measures it first,
    so a live render declares its exact length), cut at
    ``metadata._SUNVOX_MAX_S`` with an 8 s fade.  No sunvoxrender: a 501."""
    from soniqboom.core import metadata as _md
    binary = _renderer_or_501("sunvoxrender_path", "sunvoxrender", "SunVox projects")
    secs = _md.sunvox_seconds(await _pb(_md.sunvox_info, path, binary))
    frames = int(round(secs * 44100))
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, "-r", "44100", "-m", str(_md._SUNVOX_MAX_S), "-f", str(_MDX_FADE_MS),
           str(path), tmp_wav.name]
    _unplayable.renderer_ran("sunvoxrender", "psf")
    return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="SunVox",
                              timeout=_md._SUNVOX_MAX_S + 120, env=_md.sunvox_env(),
                              expected_seconds=frames / 44100, exact=frames > 0)


_KSS_MGS_OK: "dict[tuple, bool]" = {}


def _kss_plays_mgs(binary: str) -> bool:
    """Is ``binary`` a kssrender that plays MGSDRV songs — 1.2 or newer
    (built with the MGSDRV driver, with ``-i``)?  Its ``--version``, asked
    once per binary file (path, size, mtime)."""
    try:
        st = os.stat(binary)
    except OSError:
        return False
    key = (binary, st.st_size, st.st_mtime_ns)
    hit = _KSS_MGS_OK.get(key)
    if hit is not None:
        return hit
    try:
        r = forksafe.run([binary, "--version"], capture_output=True, timeout=10)
        m = re.search(rb"kssrender\s+(\d+)\.(\d+)", r.stdout or b"")
        ok = bool(m) and (int(m.group(1)), int(m.group(2))) >= (1, 2)
    except (OSError, subprocess.SubprocessError):
        ok = False
    _KSS_MGS_OK[key] = ok
    return ok


async def _render_mgs(path: Path, *, live_key: "str | None" = None) -> Path:
    """Render the MGSDRV song ``path`` with ``kssrender`` (libkss and its
    MGSDRV driver) to a temp WAV, 44.1 kHz stereo: ``metadata.MGS_LOOPS``
    loops then an 8 s fade; one that never ends is cut at the SID duration
    setting (``metadata.mgs_render_args`` — measured first, so a live render
    declares its exact length).  No kssrender: a 501."""
    from soniqboom.core import metadata as _md
    binary = _renderer_or_501("kssrender_path", "kssrender", "MGSDRV songs")
    if not await asyncio.to_thread(_kss_plays_mgs, binary):
        raise HTTPException(501, "This kssrender is older than 1.2 and can't play MGSDRV "
                                 "songs. Re-run install.sh, or set renderers.kssrender_path.")
    secs = _md._info_seconds(await _pb(_md.mgs_info, path, binary))
    args = _md.mgs_render_args(secs)
    frames = int(round(secs * 44100))
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, *args, str(path), tmp_wav.name]
    _unplayable.renderer_ran("kssrender", "psf")
    return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="MGSDRV",
                              timeout=_md._song_cap(secs) + 60,
                              expected_seconds=frames / 44100, exact=frames > 0)


# gt2reloc copies its argument into a 60-byte buffer (GoatTracker's
# MAX_FILENAME) — a longer path overflows it.  Its input and output live in a
# folder of their own under a short base, the song named "s.sng".
_GOAT_NAME_MAX = 59
_GOAT_TMP_BASES = ("/tmp",)


_GOAT_STALE_S = 3600.0


def _sweep_goat_workdirs(base: str) -> None:
    """Remove this user's gt2reloc folders under ``base`` older than an hour —
    left by a server that was stopped mid-conversion (a conversion takes
    well under a second; the folder is removed after its render)."""
    now = time.time()
    try:
        names = [n for n in os.listdir(base) if n.startswith("sbgt")]
    except OSError:
        return
    for n in names:
        d = os.path.join(base, n)
        try:
            st = os.lstat(d)
        except OSError:
            continue
        import stat as _stat
        if (_stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
                and now - st.st_mtime > _GOAT_STALE_S):
            shutil.rmtree(d, ignore_errors=True)


def _goat_workdir() -> Path:
    """A new, empty folder for one gt2reloc conversion whose path (with
    "/s.sng") fits gt2reloc's file-name buffer: under ``/tmp`` when it can,
    else the render temp folder.  Raises OSError when neither is short
    enough or writable."""
    for base in (*_GOAT_TMP_BASES, str(_rtmp())):
        try:
            if not os.path.isdir(base):
                continue
            _sweep_goat_workdirs(base)
            d = Path(tempfile.mkdtemp(prefix="sbgt", dir=base))
        except OSError:
            continue
        if len(str(d / "s.sng").encode()) <= _GOAT_NAME_MAX:
            return d
        shutil.rmtree(d, ignore_errors=True)
    raise OSError("no temp folder with a path short enough for gt2reloc")


async def _render_goattracker(path: Path, *, subsong: int = 0,
                              live_key: "str | None" = None) -> Path:
    """Render subtune ``subsong`` (0-based) of the GoatTracker 2 song ``path``:
    ``gt2reloc`` (GoatTracker's own packer — soniqboom/native/goattracker)
    converts it to a C64 PSID holding every subtune (its start song the
    first), and ``sidplayfp`` plays the subtune (``-o``) with
    the SID settings every SID play uses (``_sid_render_cmd``), in stereo,
    for the SID duration setting — a GoatTracker song loops — or the whole
    song once when that is longer (``metadata.goattracker_play_s``), its last
    8 s faded out (``_tail_render``'s cut and fade).  A song without a note
    (``metadata.goattracker_has_notes`` — gt2reloc would pack it into a SID
    tune of near-silence) and a song gt2reloc can't convert are refusals
    (422, under gt2reloc's name: the song is refused at its conversion); no
    gt2reloc or no sidplayfp a 501; no short temp folder or an unreadable
    song a 503."""
    from soniqboom.core import metadata as _md
    gt = _renderer_or_501("gt2reloc_path", "gt2reloc", "GoatTracker songs")
    sid = _renderer_or_501("sidplayfp_path", "sidplayfp", "GoatTracker songs")
    try:
        work = await asyncio.to_thread(_goat_workdir)
    except OSError as exc:
        raise HTTPException(503, f"No temp folder for the GoatTracker conversion: {exc}")
    try:
        song, out_sid = work / "s.sng", work / "s.sid"
        try:
            await _pb_at(path, shutil.copyfile, path, song)
            raw = await asyncio.to_thread(song.read_bytes)
        except OSError as exc:
            raise HTTPException(503, f"The GoatTracker song couldn't be read: {exc}")
        if not _md.goattracker_has_notes(raw):
            # gt2reloc packs any file starting "GTS…" — an empty or damaged
            # song too, as a SID tune that plays near-silence
            raise _unplayable.RenderRefusal(
                422, "This GoatTracker song has no notes to play.",
                renderer="gt2reloc", why="finds nothing to play in this song",
                diagnosed=True)
        cap = await asyncio.to_thread(_md.goattracker_play_s, raw, max(0, int(subsong)))
        try:
            r = await asyncio.to_thread(
                functools.partial(forksafe.run, [gt, str(song), str(out_sid)],
                                  capture_output=True, timeout=60))
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "gt2reloc didn't finish converting the GoatTracker song")
        _unplayable.renderer_ran("gt2reloc", "psf")
        head = out_sid.read_bytes()[:4] if out_sid.is_file() else b""
        if r.returncode != 0 or head != b"PSID":
            log.info("gt2reloc failed on %s: rc=%s %s", Path(path).name, r.returncode,
                     (r.stderr or r.stdout or b"")[-300:])
            raise _unplayable.RenderRefusal(
                422, "gt2reloc couldn't convert this GoatTracker song to a SID tune.",
                renderer="gt2reloc", why="can't convert this song to a SID tune",
                diagnosed=False)
        tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp_wav.close()
        # (sidplayfp plays a second past the cap; the copy stops at the cap
        # and fades its last 8 s — sidplayfp's own fade option is 2.15 on)
        # (the PSID's start song is 1: wire N is subtune N + 1 — ``sid_wire_tune``)
        cmd = [("-s" if a == "-m" else a)
               for a in _sid_render_cmd(sid, out_sid, max(0, int(subsong)), cap + 1,
                                        tmp_wav.name, start=1)]
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="GoatTracker",
                                  timeout=cap + 90, expected_seconds=float(cap),
                                  exact=True, stop_after_s=float(cap), fade_s=_md.GOAT_FADE_S)
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)


_FURNACE_LOOPS = 1                   # a FamiTracker song's loop plays once more
_FURNACE_TIMEOUT_S = 600


async def _render_famitracker(path: Path, *, subsong: int = 0,
                              live_key: "str | None" = None) -> Path:
    """Render song ``subsong`` (0-based; ``-subsong``) of the FamiTracker /
    DefleMask module ``path`` with Furnace's headless player
    (soniqboom/native/furnace: ``furnace -output OUT.wav -loops 1``) to a
    temp WAV, 44.1 kHz stereo: the song to its end, its loop once more.  Furnace writes a config folder under HOME: it runs with a HOME of
    its own (a temp folder, removed after).  The length is the render's (the
    scan stores 0 — backfilled).  No Furnace: a 501."""
    kind = (_own_engine(path) or ("", "", "FamiTracker"))[2]
    binary = (_find_renderer(settings.furnace_path, "furnace-headless")
              or shutil.which("furnace"))
    if not binary:
        raise HTTPException(501, f"furnace not installed — {kind} modules require it. "
                                 "Re-run install.sh, or set renderers.furnace_path.")
    home = Path(await asyncio.to_thread(tempfile.mkdtemp, "", "sbfurnace", str(_rtmp())))
    try:
        tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp_wav.close()
        # (Furnace writes its output file itself: no placeholder in its way)
        Path(tmp_wav.name).unlink(missing_ok=True)
        cmd = [binary, "-output", tmp_wav.name, "-loops", str(_FURNACE_LOOPS),
               *(["-subsong", str(int(subsong))] if subsong and subsong > 0 else []), str(path)]
        _unplayable.renderer_ran("furnace", "psf")
        # (Furnace puts its config folder in XDG_CONFIG_HOME before HOME; on
        # macOS CFFIXED_USER_HOME too: a folder macOS names — Application
        # Support — follows it, not HOME)
        env = {**{k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"},
               "HOME": str(home), "CFFIXED_USER_HOME": str(home)}
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind=kind,
                                  timeout=_FURNACE_TIMEOUT_S, env=env)
    finally:
        await asyncio.to_thread(shutil.rmtree, home, True)


async def _render_xmp(path: Path, *, live_key: "str | None" = None) -> Path:
    """Render a module with ``xmprender`` (libxmp — soniqboom/native/xmprender)
    to a temp WAV, 44.1 kHz stereo: its first sequence once, to its end
    (``metadata.xmp_info`` measures it first, so a live render declares its
    exact length), cut at ``metadata.XMP_MAX_S`` with an 8 s fade.  A packed
    module ``core.prowizard`` converts (its suffix in ``metadata.PW_EXTS``)
    is converted to a ProTracker module in a temp file first, which
    xmprender plays.  A module the converter or libxmp refuses is a 422
    refusal under xmprender's name; no xmprender a 501."""
    from soniqboom.core import metadata as _md
    binary = _renderer_or_501("xmprender_path", "xmprender", "these modules")
    kind = (_own_engine(path) or ("", "", "module"))[2]
    src, converted = Path(path), None
    if src.suffix.lower() in _md.PW_EXTS:
        pw = await _pb_at(path, _md.prowizard_module, path)
        if pw is None:
            raise _unplayable.RenderRefusal(
                422, f"This {kind} module couldn't be converted to a ProTracker module.",
                renderer="xmprender", why="can't convert this packed module", diagnosed=True)
        fd, name = tempfile.mkstemp(suffix=".mod", dir=str(_rtmp()))
        with os.fdopen(fd, "wb") as fh:
            fh.write(pw[1])
        src = converted = Path(name)
    try:
        secs = _md._info_seconds(await _pb(_md.xmp_info, src, binary))
        if secs <= 0:
            raise _unplayable.RenderRefusal(
                422, f"xmprender can't play this {kind} module.",
                renderer="xmprender", why="can't load this module", diagnosed=False)
        frames = int(round(secs * 44100))
        tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp_wav.close()
        cmd = [binary, *_md.xmp_render_args(), str(src), tmp_wav.name]
        _unplayable.renderer_ran("xmprender", "psf")
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind=kind,
                                  timeout=_md.XMP_MAX_S + 120,
                                  expected_seconds=frames / 44100, exact=frames > 0)
    finally:
        if converted is not None:
            await asyncio.to_thread(converted.unlink, True)


async def _render_sawteeth(path: Path, *, live_key: "str | None" = None) -> Path:
    """Render the Sawteeth song ``path`` with ``sawteethrender``
    (soniqboom/native/sawteethrender) to a temp WAV, 44.1 kHz stereo: to its
    end, cut at ``metadata.SAWTEETH_MAX_S`` with an 8 s fade
    (``metadata.sawteeth_render_args``; ``sawteeth_info`` measures it
    first, so a live render declares its exact length).  A song
    sawteethrender can't load is a 422 refusal under its name; no
    sawteethrender a 501."""
    from soniqboom.core import metadata as _md
    binary = _renderer_or_501("sawteethrender_path", "sawteethrender", "Sawteeth songs")
    secs = _md._info_seconds(await _pb(_md.sawteeth_info, path, binary))
    if secs <= 0:
        raise _unplayable.RenderRefusal(
            422, "sawteethrender can't play this Sawteeth song.",
            renderer="sawteethrender", why="can't load this song", diagnosed=False)
    frames = int(round(secs * 44100))
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, *_md.sawteeth_render_args(), str(path), tmp_wav.name]
    _unplayable.renderer_ran("sawteethrender", "psf")
    return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="Sawteeth",
                              timeout=_md.SAWTEETH_MAX_S + 120,
                              expected_seconds=frames / 44100, exact=frames > 0)


_SIDPLAYER_SILENCE_S = 3.0           # a Sidplayer song has ended after this much silence
# A render this close to its declared length is cut or padded to it: less than
# the silence it ends in, so no music is lost (``_sidplayer_measure``).
_SIDPLAYER_ALIGN_S = 2.5


async def _render_sidplayer(path: Path, *, live_key: "str | None" = None,
                            expected_seconds: float = 0.0) -> Path:
    """Render the C64 Sidplayer song ``path`` (``.mus``) with ``sidplayfp``,
    which reads the Sidplayer format itself — with the SID settings every SID
    play uses (``_sid_render_cmd``), in stereo, to the song's end: the player
    stops at it and sidplayfp doesn't say so, so the render ends after
    ``_SIDPLAYER_SILENCE_S`` of silence (``_tail_render``'s
    ``stop_on_silence_s``) — at most ``metadata.SIDPLAYER_MAX_S``, its last
    8 s faded out.  The render's length is the song's (the scan stores 0;
    the play backfills it): a live render declares ``expected_seconds``, the
    length an earlier render had or the one ``_sidplayer_measure`` found,
    else none.  The song is copied into a temp folder with its
    ``.str`` (a Stereo Sidplayer song's second SID: the same name beside it,
    any case), which sidplayfp loads with it.  No sidplayfp: a 501; an
    unreadable song a 503."""
    from soniqboom.core import metadata as _md
    sid = _renderer_or_501("sidplayfp_path", "sidplayfp", "C64 Sidplayer songs")
    cap = _md.SIDPLAYER_MAX_S
    async with _sidplayer_staged(path) as song:
        tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
        tmp_wav.close()
        cmd = [("-s" if a == "-m" else a)
               for a in _sid_render_cmd(sid, song, 0, cap + 1, tmp_wav.name)]
        _unplayable.renderer_ran("sidplayfp", "psf")
        return await _tail_render(cmd, Path(tmp_wav.name), live_key, kind="C64 Sidplayer",
                                  timeout=cap + 90, expected_seconds=expected_seconds,
                                  exact=False, stop_after_s=float(cap), fade_s=_md.GOAT_FADE_S,
                                  stop_on_silence_s=_SIDPLAYER_SILENCE_S,
                                  align_s=_SIDPLAYER_ALIGN_S)


@contextlib.asynccontextmanager
async def _sidplayer_staged(path: Path):
    """The C64 Sidplayer song ``path`` copied into a temp folder with its
    ``.str``, under a plain name; an unreadable song is a 503."""
    work = Path(await asyncio.to_thread(tempfile.mkdtemp, "", "sbmus", str(_rtmp())))
    try:
        song = work / "s.mus"
        try:
            await _pb_at(path, shutil.copyfile, path, song)
            stereo = await _pb_at(path, _sidplayer_str_beside, Path(path))
            if stereo is not None:
                await _pb_at(path, shutil.copyfile, stereo, work / "s.str")
        except OSError as exc:
            raise HTTPException(503, f"The C64 Sidplayer song couldn't be read: {exc}")
        yield song
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)


# How long finding a Sidplayer song's end beforehand may take, and the output
# rate it renders at (the lowest sidplayfp has).
_SIDPLAYER_MEASURE_TIMEOUT_S = 8.0
_SIDPLAYER_MEASURE_HZ = 8000


async def _sidplayer_measure(path: Path) -> float:
    """The length C64 Sidplayer song ``path`` will render to, found with
    sidplayfp's light sidlite engine (``sidlite_ok``) — ~2 s for four
    minutes, where the render itself takes 12–24 s; 0 = not found.  It ends a
    song up to 1.8 s before the render does (the release of the last notes),
    which the render makes good (``_SIDPLAYER_ALIGN_S``)."""
    from soniqboom.core import metadata as _md
    import wave as _wave
    sid = _find_renderer(settings.sidplayfp_path, "sidplayfp")
    if not sid or not await asyncio.to_thread(sidlite_ok, sid):
        return 0.0
    out = None
    try:
        async with _sidplayer_staged(path) as song:
            tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
            tmp_wav.close()
            cmd = [{"-m": "-s", f"-f{_SID_WAV_RATE}": f"-f{_SIDPLAYER_MEASURE_HZ}"}.get(a, a)
                   for a in _sid_render_cmd(sid, song, 0, _md.SIDPLAYER_MAX_S + 1, tmp_wav.name)]
            cmd.insert(1, "--sidlite")
            out = await _tail_render(cmd, Path(tmp_wav.name), None, kind="C64 Sidplayer",
                                     timeout=_SIDPLAYER_MEASURE_TIMEOUT_S,
                                     rate=_SIDPLAYER_MEASURE_HZ,
                                     stop_after_s=float(_md.SIDPLAYER_MAX_S),
                                     stop_on_silence_s=_SIDPLAYER_SILENCE_S)

        def _secs() -> float:
            with _wave.open(str(out), "rb") as wf:
                return wf.getnframes() / wf.getframerate()
        return await asyncio.to_thread(_secs)
    except (HTTPException, OSError, EOFError, _wave.Error) as exc:
        log.debug("measuring the Sidplayer song %s failed: %s", path, exc)
        return 0.0
    finally:
        if out is not None:
            await asyncio.to_thread(Path(out).unlink, True)


# A block swinging this little (16-bit, per channel) is silence: above
# libresidfp 1.3's background noise (it replaced the dither: a silent SID
# swings 35–40 per block, measured on 1 and 2 chips, 6581 / 8580, mono /
# stereo; 1.2's dither swung ≤ ~4), far below any music (−54 dBFS).
_SILENCE_PEAK = 64
_SILENCE_BLOCK = 1024                # frames judged together


# Less sound than this so far may be no music yet — the chip's start-up click and
# the DC offset it settles from (an 8580's, before a quiet intro): the song then
# ends only after this many times the silence.
_SILENCE_MIN_SOUND_S = 1.0
_SILENCE_EARLY_FACTOR = 4


def _silence_end(buf: bytes, state: dict, channels: int, rate: int, need_s: float) -> "int | None":
    """For ``_tail_render``'s ``stop_on_silence_s``: walk the 16-bit PCM
    ``buf`` in blocks; a block is silent when no channel swings more than
    ``_SILENCE_PEAK`` in it (a constant level — a second SID's DC offset —
    is silence too).  Once audio was heard (``state["heard"]``), count the
    silent frames that follow (``state["quiet"]``, across calls).  Returns
    the byte offset in ``buf`` where the run reaches ``need_s`` seconds —
    ``_SILENCE_EARLY_FACTOR`` times that before ``_SILENCE_MIN_SOUND_S`` of
    sound (``state["loud"]``) was heard — (the copy ends there), else None."""
    frame = 2 * channels
    a = array.array("h")
    a.frombytes(buf[:len(buf) - len(buf) % frame])
    if sys.byteorder == "big":
        a.byteswap()
    step = _SILENCE_BLOCK * channels
    for i in range(0, len(a), step):
        block = a[i:i + step]
        loud = any(max(c) - min(c) > _SILENCE_PEAK
                   for c in (block[k::channels] for k in range(channels)) if c)
        if loud:
            state["heard"], state["quiet"] = True, 0
            state["loud"] = state.get("loud", 0) + len(block) // channels
        elif state["heard"]:
            state["quiet"] += len(block) // channels
            early = state.get("loud", 0) < _SILENCE_MIN_SOUND_S * rate
            if state["quiet"] >= int(need_s * rate) * (_SILENCE_EARLY_FACTOR if early else 1):
                return (i + len(block)) * 2
    return None


def _sidplayer_str_beside(path: Path) -> "Path | None":
    """The ``.str`` file of the same name beside the Sidplayer song ``path``
    (any case of the suffix), else None."""
    want = f"{path.stem}.str".lower()
    try:
        for entry in os.scandir(path.parent):
            if entry.name.lower() == want and entry.is_file():
                return Path(entry.path)
    except OSError:
        pass
    return None


def _dsf_falls_back(exc: HTTPException) -> bool:
    """Does dsfrender's failure ``exc`` hand the rip to zxtune123: a refusal
    of the file (``unplayable.RenderRefusal``) or a render without audio
    (422) — never a timeout, a renderer stopped by a signal or another
    transient failure."""
    return isinstance(exc, _unplayable.RenderRefusal) or exc.status_code == 422


async def _serve_psf(request: Request, track_id: str, track, path: Path, subsong: int, *,
                     web_session: bool, background, xf: "_Xform | None") -> Response:
    """Serve a PSF-family rip through ``_serve_live``: under dsfrender's cache
    key when dsfrender renders it (``dsf_render.cache_variant_for``), a file
    its own renderer plays (MDX, SunVox, MGSDRV, GoatTracker, FamiTracker —
    ``_own_engine``) under that renderer's (``_route_variant``), else
    zxtune123's.  A dsfrender render that fails (``_render_psf`` then routes
    the rip to zxtune123) is served again at once, rendered by zxtune123
    under its key — the failure of dsfrender's key is forgotten (a play that
    already received dsfrender audio before it failed keeps that error)."""
    from soniqboom.core.conversion_cache import _clear_render_failure, get_cached
    own = (_own_engine(path) or ("",))[0]
    exp = await _pb(_psf_render_seconds, path)
    if not exp and Path(path).suffix.lower() in _ZX_RENDER_EXTS:
        # (a ZX module's: the scan's — zxtune123's, the render's own length)
        exp = float(_tfield(track, "duration") or 0.0)
    exp = exp or _sidplayer_seconds(track)

    async def _after(cached_path):
        # Duration normally comes from the length/fade tags at scan; rips
        # without tags stored 0 — persist the rendered WAV's real length.  An
        # MDX render is the length (its cap may differ from the scan's).
        await _backfill_rendered_duration(
            track_id, track, cached_path, 0.0, subsong=subsong,
            authoritative=bool(own))
        if tuned:
            # (each tune's own length — the render's — for the tune lists)
            await _backfill_tune_length(track_id, tune, cached_path)

    # (a GoatTracker song / FamiTracker module with several tunes: per tune)
    tuned = _psf_tuned(path, track)
    tune = max(0, int(subsong or 0)) if tuned else 0

    async def _serve(var: "str | None") -> Response:
        key = _ck(track_id, "psf", subsong=tune, variant=var, tuned=tuned)
        _who = _route_renderer(path, bool(var))
        _note_rendered_by(track_id, _who)
        ckw = {**({"variant": var} if var else {}), **({"tuned": True} if tuned else {})}
        play_s = exp
        if (not exp and web_session and request.method == "GET" and own == "sidplayer"
                and (_is_safari(request) or request.headers.get("range") == "bytes=0-1")
                and _UADE_LIVE.get(key) is None
                and not (xf is not None and xf.active) and await get_cached(key) is None):
            # WebKit plays a growing render only under a known length
            # (``_serve_live_body``), and this one takes 12–24 s: find the
            # song's end first.
            play_s = await _sidplayer_measure(path)
        return await _serve_live(
            request, track_id=track_id, format_type="psf", subsong=tune, key=key,
            render_fn=lambda: _render_psf(path, tune, live_key=key, expected_seconds=play_s,
                                          dsf_key=bool(var)),
            cache_kw=ckw or None,
            web_session=web_session, background=background, xf=xf,
            rendered="zxtune" if _who == "zxtune123" else _who,
            after_render=_after)

    var = await _pb(_route_variant, path)
    if var is None:
        return await _serve(None)
    try:
        return await _serve(var)
    except HTTPException:
        if await _pb(_route_variant, path) is not None:
            raise                       # (not a failure zxtune123 takes over)
        _clear_render_failure(_ck(track_id, "psf", subsong=0, variant=var))
    return await _serve(None)


async def _psf_variants_known(ext: str, path_str: str, plain_local: bool) -> tuple:
    """The cache variants a lookup (HEAD, the waveform) tries for a ``psf``
    render of the file ``path_str``: for a plain local file the one a play
    renders now (``dsf_render.cache_variant_for``), else every one its suffix
    may have (``dsf_render.cache_variants``); a file its own renderer plays
    (``_own_engine``) the one it renders under now (``_own_variant``: an MDX
    song's that of the current SID-duration cap …)."""
    own = _own_engine(ext)
    if own:
        return (_own_variant(own[0]),)
    if plain_local and ext.lower() in _dsf.DSF_EXTS:
        return (await _pb(_dsf.cache_variant_for, Path(path_str)),)
    return _dsf.cache_variants(ext)


# ── Atari ST renderers (SNDH / YM / SC68) ─────────────────────────────────
# Three engines, chosen for accuracy (2026-07 research + head-to-head tests):
#   .sndh → psgplay   (modern 68000+YM2149+MFP+STE-DMA emulation; rendered
#                      10/10 test files incl. every one brew's sc68 2.2.1
#                      rejects; built from source by install.sh)
#   .ym   → StSound   (Arnaud Carré's reference engine — he CREATED the YM
#                      format; BSD, vendored under soniqboom/native/stsound
#                      and compiled on first use like hvl2wav; handles the
#                      LHA wrapper + every YM variant; mono 44.1 kHz out)
#   .sc68 → sc68      (only available player for native .sc68 disks; 2.2.1
#                      CLI quirks handled: options AFTER the filename, raw
#                      PCM on stdout, config via an isolated SC68_HOME)

_SNDH_EXTS = {".sndh"}
_YM_EXTS = {".ym"}
_SC68_EXTS = {".sc68"}


# track id → the renderer (Settings → Renderers key) its last play in this
# run was served by, where that is decided by the file's content or a
# fallback: dsfrender / zxtune123 for a Dreamcast rip, milkyrender for an
# early DSIK module, mlrender for a Musicline tune uade renders as silence.
# In memory, bounded.
_RENDERED_BY: "OrderedDict[str, str]" = OrderedDict()
_RENDERED_BY_MAX = 4096


def _note_rendered_by(track_id: str, key: str) -> None:
    """Remember ``key`` as the renderer of ``track_id``'s play
    (``renderer_key_for`` names it)."""
    if not track_id or not key:
        return
    _RENDERED_BY[str(track_id)] = key
    _RENDERED_BY.move_to_end(str(track_id))
    while len(_RENDERED_BY) > _RENDERED_BY_MAX:
        _RENDERED_BY.popitem(last=False)


def renderer_key_for(track: "dict | None") -> "str | None":
    """The renderer (its Settings → Renderers key) that plays ``track``: the
    one its last play in this run was served by when the file's content or a
    fallback chose it (``_note_rendered_by``: dsfrender or zxtune123,
    milkyrender, mlrender); else by its file's suffix in the order ``stream``
    tries them; None for a file the browser plays itself (or through
    ffmpeg).  Best effort, from the routing ``_render_ident`` gives: a
    magic-less ``.sid`` / ``.psf`` that uade plays instead is named by its
    suffix.  Reads no file; blocking the first time (``_adlib_player``)."""
    if not isinstance(track, dict):
        return None
    played = _RENDERED_BY.get(str(track.get("id") or ""))
    if played:
        return played
    try:
        ext, uade_named = _render_ident(str(track.get("path") or ""), track)
    except Exception:                                   # noqa: BLE001
        return None
    if uade_named:
        return (_soundmon1.RENDERER if track.get("format") == _soundmon1.FORMAT
                else "uade123")
    if ext == ".minidsf":
        return _dsf.RENDERER if _dsf.binary() else "zxtune123"
    if _own_engine(ext) and ext in _PSF_STREAM_EXTS:
        return _own_engine(ext)[1]
    if ext in _MIDI_EXTS:
        # (the synth it plays on now: FluidSynth or midirender)
        real = Path(str(track.get("path") or "").split("::")[-1]).suffix.lower()
        return midi_renderer_name(real if ext == _DMXMUS_ROUTE else ext)
    for exts, key in ((_SID_EXTS, "sidplayfp"), (_MIDI_EXTS, "fluidsynth"),
                      (_HVL_EXTS, "hvl2wav"), (_PSF_STREAM_EXTS, "zxtune123"),
                      (_SNDH_EXTS, "psgplay"), (_YM_EXTS, "ym2wav"),
                      (_SC68_EXTS, "sc68"), (_UADE_EXTS, "uade123"),
                      (_ADLIB_EXTS | {".imf"}, "adplay"), (_TRACKER_EXTS, "openmpt123"),
                      (_GME_EXTS_STREAM, _gme_renderer_name(ext))):
        if ext in exts:
            return "oplvoices" if key == "adplay" and _is_oplvoices(_adlib_player() or "") else key
    if ext == ".dsf" and str(track.get("format") or "").upper().startswith("DSF (DREAMCAST"):
        return _dsf.RENDERER if _dsf.binary() else "zxtune123"
    return None
_ATARI_DEFAULT_S = 180        # SNDH stating no length (FRMS / TIME) → render this long
_ym2wav_bin: "Path | None" = None


async def _ensure_ym2wav() -> "Path | None":
    """Return a built StSound ``ym2wav`` path, compiling once if needed."""
    global _ym2wav_bin
    if _ym2wav_bin and _ym2wav_bin.exists():
        return _ym2wav_bin
    # A pre-built ym2wav on PATH (e.g. baked into a multi-stage Docker image by
    # the builder stage) wins — no C++ compiler is needed at runtime.
    _pre = shutil.which("ym2wav")
    if _pre:
        _ym2wav_bin = Path(_pre)
        return _ym2wav_bin
    async with _native_build_lock("ym2wav"):
        if _ym2wav_bin and _ym2wav_bin.exists():
            return _ym2wav_bin
        return await _build_ym2wav()


async def _build_ym2wav() -> "Path | None":
    global _ym2wav_bin
    src_dir = Path(__file__).resolve().parent.parent / "native" / "stsound"
    main_cpp = src_dir / "Ym2Wav" / "Ym2Wav.cpp"
    lib_dir = src_dir / "StSoundLibrary"
    if not main_cpp.exists() or not lib_dir.is_dir():
        log.warning("YM: vendored StSound source missing under %s", src_dir)
        return None
    srcs = [main_cpp] + sorted(lib_dir.glob("*.cpp")) + sorted(
        (lib_dir / "LZH").glob("*.cpp"))
    from soniqboom.config import get_data_dir
    out_dir = get_data_dir() / "native"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    binp = out_dir / "ym2wav"
    newest = max(p.stat().st_mtime for p in srcs)
    if binp.exists() and binp.stat().st_mtime >= newest:
        _ym2wav_bin = binp
        return binp
    cxx = shutil.which("c++") or shutil.which("clang++") or shutil.which("g++")
    if not cxx:
        log.warning("YM: no C++ compiler — cannot build StSound ym2wav")
        return None
    _tmp_out = binp.with_suffix(".building")
    cmd = [cxx, "-O2", "-w", "-o", str(_tmp_out),
           *[str(p) for p in srcs],
           "-I", str(lib_dir), "-I", str(lib_dir / "LZH")]
    try:
        proc = await forksafe.spawn(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
    except (OSError, asyncio.TimeoutError) as exc:
        log.warning("YM: ym2wav build failed to launch: %s", exc)
        return None
    if proc.returncode != 0 or not _tmp_out.exists():
        log.warning("YM: ym2wav build failed: %s",
                    (err or b"").decode("utf-8", "replace")[:300])
        _tmp_out.unlink(missing_ok=True)
        return None
    os.replace(_tmp_out, binp)     # atomic — no truncated binary on interrupt
    try:
        binp.chmod(0o755)
    except OSError:
        pass
    log.info("YM: built StSound ym2wav at %s", binp)
    _ym2wav_bin = binp
    return binp


# Raw YM register-dump magics StSound's YmMusic::ymDecode accepts (see
# soniqboom/native/stsound/StSoundLibrary/Ymload.cpp).  Anything else with a
# .ym extension is either a foreign Atari format mislabelled .ym (e.g. the
# Dyter-07 "YMST" native-module dumps) or a corrupt file — no bundled engine
# (StSound, zxtune123, sc68, openmpt123) can decode them.
# The decodability pre-flight (``ym_is_decodable`` + ``_YM_RAW_MAGICS``) lives in
# core.metadata — shared with the scanner, which uses the SAME predicate to stamp
# ``defect="corrupt"`` at scan (and at play, for tracks scanned before — 
# ``_ym_defect_backfill``), so the badge appears iff play returns 415.


def _ym_magic(path: Path) -> "bytes | None":
    """A ``.ym``'s register-dump magic: its first 4 bytes, or its LHA
    payload's.  Blocking (reads the file; may unpack it)."""
    from soniqboom.core.metadata import _ym_payload_magic
    with open(path, "rb") as fh:
        raw = fh.read(4)
    return raw if raw[:2] == b"YM" else _ym_payload_magic(path)


async def _ym_defect_backfill(track_id: str, path: Path) -> None:
    """Stamp the scan's ``corrupt`` defect on a track indexed before its file
    was known to be undecodable (a YM4 scanned by an older version) — a scan
    re-reads only changed files.  Idempotent; best-effort.  The file is read
    on the playback pool, never on the event loop."""
    try:
        from soniqboom.core.store import get_store
        store = get_store()
        t = store.get_track(track_id)
        if t is None or t.get("defect") == "corrupt":
            return
        magic = await _pb(_ym_magic, path)
        store.update_track_fields(track_id, {
            "defect": "corrupt",
            "defect_detail": (
                "YM4 file — the YM player plays YM2, YM3, YM5, YM6, MIX and YMT files"
                if magic == b"YM4!" else
                "Not a YM register dump any available engine can decode "
                "(foreign Atari format or corrupt LHA wrapper)"),
        })
    except Exception:
        log.debug("YM defect backfill failed for %s", track_id, exc_info=True)


async def _render_ym(path: Path, subsong: int = 0, track_id: str | None = None) -> Path:
    """Render an Atari ST ``.ym`` register dump via StSound's Ym2Wav.

    YM files are single-tune (no subsongs).  Output is mono 16-bit
    44.1 kHz WAV — browsers and the transcode pipeline handle mono fine.
    """
    from soniqboom.core.metadata import ym_is_decodable
    if not await _pb(ym_is_decodable, path):    # (may unpack the LHA wrapper)
        if track_id:
            await _ym_defect_backfill(track_id, path)
        raise HTTPException(
            415,
            "This .ym file isn't a YM register dump StSound can decode — it's "
            "a YM4 file, a foreign Atari format mislabelled .ym or a corrupt "
            "LHA-wrapped file. No available engine can render it.",
        )
    binary = await _ensure_ym2wav()
    if not binary:
        raise HTTPException(
            501,
            "YM decoder unavailable — a C++ compiler is required to build "
            "the bundled StSound engine.",
        )
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [str(binary), str(path), tmp_wav.name]     # exactly two args
    await _await_renderer(cmd, Path(tmp_wav.name), timeout=300, kind="YM")
    return Path(tmp_wav.name)


def _sndh_info(path: Path) -> tuple[int, dict[int, float], int]:
    """(default_track, {track: seconds}, track count) from ``psgplay -i``
    (``metadata.parse_sndh_info``: FRMS / TIME lengths, ``!#``, ``##``).
    default_track falls back to 1, the count to 0 (unknown)."""
    from soniqboom.core.metadata import sndh_info
    binary = _find_renderer(settings.psgplay_path, "psgplay")
    info = sndh_info(path, binary) if binary else None      # a worker thread: never a fork
    if not info:
        return 1, {}, 0
    return info["default_track"], info["lengths"], info["count"]


def _secs_arg(seconds: float) -> str:
    """``50`` / ``268.63`` — a length for a CLI that takes ``ss.ss``."""
    return f"{float(seconds):.2f}".rstrip("0").rstrip(".")


async def _render_sndh(path: Path, subsong: int = 0, *,
                       track_id: str | None = None,
                       live_key: str | None = None) -> Path:
    """Render an Atari ST SNDH file via psgplay (stereo 16-bit 44.1 kHz).

    Subsong semantics mirror SID: the param is the wire index and the
    file's default track (SNDH ``!#`` tag) its start song, so wire 0 plays
    that track and the rest follow ``sid_wire_tune``; psgplay's ``-t`` is
    the 1-based track.  psgplay
    hard-errors on ``--stop=auto`` when a tune states no length, so a
    ``--length`` is ALWAYS passed: the FRMS / TIME length when present
    (``_sndh_info``), else the Atari default cap.  ``track_id`` (optional) gets the start song
    written back to its record (``_persist_start_song``).

    ``live_key``: a live render (``_LiveWav``) played while psgplay writes
    it (a 3-minute tune takes ~1.3 s).  psgplay renders exactly the
    ``--length`` it is given, so the length is EXACT from byte 0 and every
    client may stream it.
    """
    binary = _find_renderer(settings.psgplay_path, "psgplay")
    if not binary:
        raise HTTPException(
            501,
            "psgplay not installed — Atari ST SNDH requires it. Re-run "
            "install.sh (it builds psgplay from source) or set "
            "renderers.psgplay_path.",
        )
    loop = asyncio.get_running_loop()
    default_track, times, count = await _pb(_sndh_info, path)
    if track_id:
        _persist_start_song(track_id, sid_wire_tune(0, default_track, count), count)
    track = sid_wire_tune(subsong, default_track, count)
    secs = times.get(track, 0)
    # Hard-cap the length: an untrusted TIME tag ("TIME 1 999999999") would
    # otherwise drive an unbounded render + timeout — filling the disk and
    # pinning a render slot forever (QA C1, 2026-07-02).
    length = min(secs if secs > 0 else _ATARI_DEFAULT_S, 3600)
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    cmd = [binary, "-t", str(track), "-f", "44100",
           f"--length={_secs_arg(length)}", "-o", tmp_wav.name, str(path)]
    if live_key:
        return await _tail_render(
            cmd, Path(tmp_wav.name), live_key, kind="SNDH",
            timeout=max(60, length + 60), expected_seconds=length, exact=True)
    await _await_renderer(
        cmd, Path(tmp_wav.name), timeout=max(60, length + 60), kind="SNDH")
    return Path(tmp_wav.name)


def _sc68_home() -> Path:
    """An isolated SC68_HOME with our config (44.1 kHz), created once.

    sc68 2.2.1 has no sample-rate CLI flag — the rate lives in
    ``config.txt``.  A private home keeps us off the user's ~/.sc68 and
    pins the output format the WAV wrapper below assumes.
    """
    from soniqboom.config import get_data_dir
    home = get_data_dir() / "sc68_home"
    d = home / ".sc68"
    d.mkdir(parents=True, exist_ok=True)
    conf = d / "config.txt"
    if not conf.exists():
        conf.write_text(
            "# SoniqBoom-managed sc68 config\n"
            "sampling_rate=44100\n"
            f"default_time={_ATARI_DEFAULT_S}\n"
        )
    return home


async def _render_sc68(path: Path, subsong: int = 0) -> Path:
    """Render a native ``.sc68`` disk via the sc68 CLI.

    sc68 2.2.1 quirks (verified empirically): options must come AFTER the
    filename; output is RAW stereo signed 16-bit machine-endian PCM on
    stdout at the config-file sample rate — wrapped into a WAV here.
    Embedded per-track durations are honoured by sc68 itself.
    """
    binary = _find_renderer(settings.sc68_path, "sc68")
    if not binary:
        raise HTTPException(
            501,
            "sc68 not installed — native .sc68 files require it. "
            "Install via 'brew install sc68' (macOS) or from sc68.atari.org.",
        )
    # Subsong semantics mirror SID (``sid_wire_tune``) with the first track as
    # the default: param = wire index, ``--track`` is 1-based, so wire N plays
    # track N+1.  0 = the first track: sc68 2.2.1's "--track=0 = all tracks"
    # would concatenate, so it is resolved explicitly.
    track = sid_wire_tune(subsong, 1)
    tmp_raw = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".raw", delete=False)
    tmp_raw.close()
    tmp_wav = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=".wav", delete=False)
    tmp_wav.close()
    home = await asyncio.get_running_loop().run_in_executor(None, _sc68_home)
    import os as _os
    env = dict(_os.environ, SC68_HOME=str(home), HOME=str(home))
    ok = False
    try:
        # NOTE: no --quiet — sc68 2.2.1's option parser rejects it (verified);
        # info chatter goes to stderr anyway, PCM alone arrives on stdout.
        with open(tmp_raw.name, "wb") as _raw_out:      # QA MN3: close the fd
            proc = await forksafe.spawn(
                binary, str(path), f"--track={track}",
                stdout=_raw_out, stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=300)
            except asyncio.TimeoutError:
                proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)  # reap
                except asyncio.TimeoutError:
                    pass
                raise HTTPException(504, "sc68 render timed out")
        raw_size = Path(tmp_raw.name).stat().st_size
        if proc.returncode != 0 or raw_size < 8820:   # <0.05 s → failed
            raise _unplayable.refusal(
                "sc68", 422,
                "This .sc68 file couldn't be decoded — it may be corrupt or "
                "use an unsupported variant.",
                proc.returncode, "", audio=raw_size >= 8820)
        # RIFF sizes are uint32 — a runaway/looping disk that outrendered the
        # timeout budget would overflow struct.pack into an unclean 500
        # (QA C1).  2 GB ≈ 3.4 h of audio: nothing legitimate.
        if raw_size > 2 * 1024**3:
            raise HTTPException(
                422, "This .sc68 file rendered implausibly long output — "
                     "it looks like an endless loop.")
        # Wrap raw stereo s16le PCM into a WAV container.  (sc68's output is
        # machine-endian; every supported host is little-endian, matching
        # the LE header written here.)
        import struct as _struct
        with open(tmp_wav.name, "wb") as w:
            w.write(b"RIFF" + _struct.pack("<I", 36 + raw_size) + b"WAVE")
            w.write(b"fmt " + _struct.pack("<IHHIIHH", 16, 1, 2, 44100,
                                           44100 * 4, 4, 16))
            w.write(b"data" + _struct.pack("<I", raw_size))
            with open(tmp_raw.name, "rb") as r:
                shutil.copyfileobj(r, w, 1024 * 1024)
        ok = True
        return Path(tmp_wav.name)
    finally:
        Path(tmp_raw.name).unlink(missing_ok=True)
        if not ok:
            # QA C2: every failure path (504/422/wrap error) previously
            # orphaned the pre-created output temp file.
            Path(tmp_wav.name).unlink(missing_ok=True)


def _is_safari(request: Request) -> bool:
    """True for desktop/iOS Safari but not Chrome, Edge, or other Chromium UAs.

    Chrome's UA also contains "Safari"; Edge contains "Edg/"; Chromium forks
    add "Chrome" or their own token. Require "Safari" and absence of those.
    """
    ua = request.headers.get("user-agent", "")
    if "Safari" not in ua:
        return False
    return not any(t in ua for t in ("Chrome", "Chromium", "Edg/", "OPR/"))


# ── WebKit: an aligned WAV ────────────────────────────────────────────────────
# Before it plays a WAV, WebKit's media stack reads from the 16 KB boundary at
# or before the end of the ``data`` chunk to the end of the file (the chunks
# after the audio).  A render still running can't answer that until it ends
# (a cold SID waited ~9 s), and WebKit gives up on a file whose answer takes
# much longer.  So the web player in WebKit is served every rendered /
# transcoded WAV with two ``JUNK`` chunks added: one after the 12-byte RIFF
# preamble, sized so the audio ends on a ``_WEBKIT_ALIGN`` boundary, and
# ``_WEBKIT_TRAILER`` bytes after the audio (an empty one is refused).  That
# read then starts where the audio ends and asks for the trailer alone, which
# is answered at once.  The RIFF size counts both; the ``data`` chunk — and
# so the duration — is unchanged.  The layout depends on the WAV's size
# alone, so every answer for one URL (the growing render's, the finished
# file's) describes the same file.
_WEBKIT_ALIGN = 64 * 1024
_WEBKIT_TRAILER = 8 * 1024
_RIFF_PREAMBLE = 12
# Stream URL → the size of the WAV last served for it (most recent last).
_webkit_totals: "OrderedDict[str, int]" = OrderedDict()
_WEBKIT_TOTALS_MAX = 1024


def _is_webkit(request: Request) -> bool:
    """True for a WebKit browser or web view — Safari, every iOS / iPadOS
    browser, a home-screen web app (whose UA lacks "Safari") — not Chrome,
    Edge, Opera or Firefox on other systems."""
    ua = request.headers.get("user-agent", "")
    return "AppleWebKit" in ua and not any(
        t in ua for t in ("Chrome", "Chromium", "Edg/", "OPR/", "Android"))


def _webkit_layout(total: int) -> "tuple[int, int]":
    """``(junk, padded_total)`` for a WAV of ``total`` bytes (even): the size
    of the ``JUNK`` chunk after the preamble, and the served size."""
    junk = 8 + (-(total + 8)) % _WEBKIT_ALIGN
    return junk, total + junk + _WEBKIT_TRAILER


def _junk_chunk(size: int) -> bytes:
    return b"JUNK" + (size - 8).to_bytes(4, "little") + bytes(size - 8)


class _WebKitWavMap:
    """The bytes ``first``–``last`` (inclusive) of the WebKit layout of a WAV
    of ``total`` bytes, from that WAV's own bytes read from ``real_start``
    on: ``feed`` each piece read, then ``finish``.  The preamble's RIFF size
    is raised by the added chunks (when it states a size)."""

    def __init__(self, total: int, first: int, last: int, real_start: int) -> None:
        self.total = total
        self.junk, self.padded = _webkit_layout(total)
        self.last = last
        self.vpos = first                 # next byte of the layout to give
        self.rpos = real_start            # the WAV's offset of the next byte fed
        self.head = bytearray()           # the preamble, held for the RIFF size

    def _added(self, lo: int, hi: int) -> bytes:
        """The layout's bytes ``lo``–``hi - 1`` that the added chunks hold."""
        out = bytearray()
        a, b = _RIFF_PREAMBLE, _RIFF_PREAMBLE + self.junk
        if lo < b and hi > a:
            out += _junk_chunk(self.junk)[max(lo, a) - a:min(hi, b) - a]
        t = self.total + self.junk
        if hi > t:
            out += _junk_chunk(_WEBKIT_TRAILER)[max(lo, t) - t:hi - t]
        return bytes(out)

    def _give(self, v0: int, data: bytes) -> bytes:
        """``data`` (the layout's bytes from ``v0``), clipped to what is
        still to give."""
        lo, hi = max(self.vpos, v0), min(self.last + 1, v0 + len(data))
        if hi <= lo:
            return b""
        self.vpos = hi
        return data[lo - v0:hi - v0]

    def _flush_head(self) -> bytes:
        head = bytes(self.head)
        self.head = bytearray()
        if len(head) >= 8 and head[:4] == b"RIFF":
            riff = int.from_bytes(head[4:8], "little")
            if 0 < riff < 0xFFFFFFFF:
                riff = min(riff + self.junk + _WEBKIT_TRAILER, 0xFFFFFFFE)
                head = head[:4] + riff.to_bytes(4, "little") + head[8:]
        return self._give(0, head)

    def feed(self, data: bytes) -> bytes:
        out = bytearray()
        if self.rpos < _RIFF_PREAMBLE:
            k = min(len(data), _RIFF_PREAMBLE - self.rpos)
            self.head += data[:k]
            self.rpos += k
            data = data[k:]
            if self.rpos < _RIFF_PREAMBLE:
                return b""
            out += self._flush_head()
        if data:
            v0 = self.rpos + self.junk
            if self.vpos < v0:            # the added chunk before these bytes
                out += self._give(self.vpos, self._added(self.vpos, min(v0, self.last + 1)))
            out += self._give(v0, data)
            self.rpos += len(data)
        return bytes(out)

    def finish(self) -> bytes:
        """The rest: the held preamble of a short read, and the added bytes
        after the last ones fed — when the WAV's own bytes ended short (a
        render that ended early), only the JUNK chunk before them, never the
        trailer in their place (the answer is short, as without the layout)."""
        out = bytearray(self._flush_head() if self.head else b"")
        if self.vpos <= self.last:
            hi = self.last + 1
            if self.rpos < self.total:
                hi = min(hi, max(self.rpos, _RIFF_PREAMBLE) + self.junk)
            if hi > self.vpos:
                out += self._give(self.vpos, self._added(self.vpos, hi))
        return bytes(out)


def _webkit_real_range(first: int, last: int, total: int) -> "tuple[int, int] | None":
    """The WAV's own bytes (inclusive) the layout's ``first``–``last`` need —
    the whole preamble when its RIFF size (bytes 4–7) is among them, as that
    is rewritten; None when the added chunks alone hold them."""
    junk, _ = _webkit_layout(total)
    lo = hi = None
    if first < _RIFF_PREAMBLE:
        lo, hi = 0, (last if last < 4 else _RIFF_PREAMBLE - 1)
    s, e = max(first, _RIFF_PREAMBLE + junk), min(last, total + junk - 1)
    if s <= e:
        lo = s - junk if lo is None else lo
        hi = e - junk
    return None if lo is None else (lo, hi)



def _webkit_pad_wanted(request: Request) -> bool:
    """A GET of the web player (session cookie, no Subsonic auth) or of a
    share page's player in WebKit."""
    try:
        q = request.query_params
        return (request.method == "GET" and _is_webkit(request)
                and (_SHARE_PLAYER.get()
                     or (bool(request.cookies.get("sb_session"))
                         and not (q.get("u") or q.get("s") or q.get("t")))))
    except Exception:                                   # noqa: BLE001 — a stand-in request
        return False


def _webkit_url_key(request: Request) -> str:
    return f"{request.url.path}?{request.url.query}"


def _webkit_note_total(key: str, total: int) -> None:
    _webkit_totals[key] = total
    _webkit_totals.move_to_end(key)
    while len(_webkit_totals) > _WEBKIT_TOTALS_MAX:
        _webkit_totals.popitem(last=False)


def _single_range(range_hdr: str) -> "tuple[int | None, int | None] | None":
    """``(first, last)`` of a one-range ``bytes=`` header (``first`` None:
    a suffix of ``last`` bytes; ``last`` None: open-ended) — None for
    another unit, several ranges or an invalid one."""
    m = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", range_hdr or "")
    if m is None or (not m.group(1) and not m.group(2)):
        return None
    first = int(m.group(1)) if m.group(1) else None
    last = int(m.group(2)) if m.group(2) else None
    if first is not None and last is not None and last < first:
        return None
    return first, last


def _set_request_header(request: Request, name: bytes, value: str) -> None:
    """Replace a request header (the handlers read them from
    ``request.headers``, rebuilt from the scope)."""
    request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                if k.lower() != name] + [(name, value.encode())]
    request.__dict__.pop("_headers", None)


def _set_request_range(request: Request, value: str) -> None:
    _set_request_header(request, b"range", value)


class _WebKitAlignedWav(Response):
    """``inner`` (an answer of the stream route) in the WebKit layout, for
    the layout's bytes ``first``–``last`` (None: to the end; ``ranged``: the
    client asked for a range).  Only a 200 / 206 ``audio/wav`` answer of a
    renderer or transcoder (``X-Rendered`` / ``X-Transcoded``) that states
    its size and starts where it was asked to (``real_start``), of the size
    the request was planned for (``total``, None: not known yet), is
    rewritten; any other passes unchanged."""

    def __init__(self, inner: Response, key: str, *, first: int, last: "int | None",
                 ranged: bool, real_start: int, total: "int | None") -> None:
        self.inner = inner
        self.key = key
        self.first, self.last, self.ranged = first, last, ranged
        self.real_start, self.total = real_start, total
        self.status_code = getattr(inner, "status_code", 200)
        self.raw_headers = getattr(inner, "raw_headers", [])
        self.background = None

    async def __call__(self, scope, receive, send) -> None:
        st: dict = {"map": None}

        async def _send(msg):
            if msg["type"] == "http.response.start":
                st["map"] = self._start(msg)
                await send(msg)
                return
            m = st["map"]
            if m is None or msg["type"] != "http.response.body":
                await send(msg)
                return
            more = msg.get("more_body", False)
            body = m.feed(bytes(msg.get("body", b"")))
            if not more:
                body += m.finish()
            await send({"type": "http.response.body", "body": body, "more_body": more})

        await self.inner(scope, receive, _send)

    def _start(self, msg: dict) -> "_WebKitWavMap | None":
        hdrs = {k.lower(): v for k, v in msg.get("headers", [])}
        status = msg.get("status")
        if (status not in (200, 206)
                or not hdrs.get(b"content-type", b"").startswith(b"audio/wav")
                or not (b"x-rendered" in hdrs or b"x-transcoded" in hdrs)
                or b"content-length" not in hdrs):
            return None
        try:
            length = int(hdrs[b"content-length"])
            if status == 206:
                m = re.fullmatch(rb"bytes (\d+)-(\d+)/(\d+)", hdrs.get(b"content-range", b""))
                rstart, rend, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                rstart, rend, total = 0, length - 1, length
        except (TypeError, ValueError, AttributeError):
            return None
        if total % 2 or total < 64:
            return None                   # a RIFF chunk starts on an even byte
        _webkit_note_total(self.key, total)
        if ((self.total is not None and total != self.total)
                or rstart != self.real_start or (status == 206) != self.ranged):
            return None                   # not the answer planned for: as it is
        junk, padded = _webkit_layout(total)
        last = padded - 1 if self.last is None else min(self.last, padded - 1)
        # As far as the bytes read reach (the added chunks after the WAV's end
        # are known), never past them.
        if rend < total - 1:              # (the whole preamble: its JUNK too)
            last = min(last, rend + junk if rend >= _RIFF_PREAMBLE - 1 else rend)
        if last < self.first:
            return None
        new = []
        for k, v in msg["headers"]:
            lk = k.lower()
            if lk in (b"content-length", b"content-range"):
                continue
            if lk == b"etag" and v.endswith(b'"'):
                v = v[:-1] + b'-wk"'            # other bytes than the file's: another tag
            new.append((k, v))
        new.append((b"content-length", str(last - self.first + 1).encode()))
        if self.ranged:
            new.append((b"content-range", f"bytes {self.first}-{last}/{padded}".encode()))
        new.append((b"x-webkit-layout", b"1"))
        msg["headers"] = new
        return _WebKitWavMap(total, self.first, last, rstart)


def _webkit_aligned(handler):
    """Decorator of the stream route: its WAV answers in the WebKit layout
    for the web player in WebKit (see ``_WEBKIT_ALIGN``)."""
    @functools.wraps(handler)
    async def wrapper(*args, **kwargs):
        request = kwargs.get("request")
        if request is None or not _webkit_pad_wanted(request):
            return await handler(*args, **kwargs)
        key = _webkit_url_key(request)
        total = _webkit_totals.get(key)
        if_range = (request.headers.get("if-range") or "").strip()
        if if_range.endswith('-wk"'):        # our tag for the layout: the file's own
            _set_request_header(request, b"if-range", if_range[:-4] + '"')
        hdr = request.headers.get("range")
        rng = _single_range(hdr) if hdr else None
        if hdr and rng is None:
            return await handler(*args, **kwargs)      # several ranges: as they are
        if total is None:
            # The first answer for this URL tells the size; only a read from
            # the start can be laid out before it is known.
            if rng is not None and rng[0] != 0:
                return await handler(*args, **kwargs)
            if rng is not None and rng[1] is not None and 4 <= rng[1] < _RIFF_PREAMBLE - 1:
                _set_request_range(request, f"bytes=0-{_RIFF_PREAMBLE - 1}")
            resp = await handler(*args, **kwargs)
            if not isinstance(resp, Response):
                return resp
            return _WebKitAlignedWav(resp, key, first=0, last=rng[1] if rng else None,
                                     ranged=rng is not None, real_start=0, total=None)
        junk, padded = _webkit_layout(total)
        if rng is None:
            first, last = 0, padded - 1
        else:
            first, last = rng
            if first is None:                           # bytes=-N
                first, last = max(0, padded - last), padded - 1
            last = padded - 1 if last is None else min(last, padded - 1)
        if first >= padded:
            if not _cast_internal_bypass_ctx.get():
                await _require_stream_auth(request, kwargs.get("sb_session"),
                                           None, None, None, None)
            if _hidden_from_account(str(kwargs.get("track_id") or "")):
                raise _track_missing(str(kwargs.get("track_id") or ""))
            return Response(status_code=416, headers={"Content-Range": f"bytes */{padded}"})
        real = _webkit_real_range(first, last, total)
        if real is None:                                # the added chunks alone
            if not _cast_internal_bypass_ctx.get():
                await _require_stream_auth(request, kwargs.get("sb_session"),
                                           None, None, None, None)
            if _hidden_from_account(str(kwargs.get("track_id") or "")):
                raise _track_missing(str(kwargs.get("track_id") or ""))
            m = _WebKitWavMap(total, first, last, total)
            body = m.finish()
            return Response(content=body, status_code=206, media_type="audio/wav", headers={
                "Content-Range": f"bytes {first}-{last}/{padded}",
                "Accept-Ranges": "bytes", "X-WebKit-Layout": "1"})
        if rng is not None:
            _set_request_range(request, f"bytes={real[0]}-{real[1]}")
        resp = await handler(*args, **kwargs)
        if not isinstance(resp, Response):
            return resp
        return _WebKitAlignedWav(resp, key, first=first, last=last, ranged=rng is not None,
                                 real_start=real[0] if rng is not None else 0, total=total)
    return wrapper


def _safari_lacks_ogg(request: Request) -> bool:
    """True for Safari older than 18.4.  WebKit only added Opus/Vorbis-in-Ogg
    ``<audio>`` playback in Safari 18.4 (2025); serving native ``.ogg``/``.opus``
    to an older Safari fails silently (the element just never plays).  Such
    clients are routed through the transcoder to WAV instead.  Non-Safari and
    Safari >= 18.4 return False.  Version is parsed from the UA's ``Version/x.y``
    token (no regex); a Safari UA with no parseable version is treated as old
    (the conservative choice — transcoding always plays)."""
    if not _is_safari(request):
        return False
    ua = request.headers.get("user-agent", "")
    tok = "Version/"
    i = ua.find(tok)
    if i < 0:
        return True
    ver = ua[i + len(tok):].split()[0]          # e.g. "18.3.1"
    parts = ver.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return True
    return (major, minor) < (18, 4)


def _client_caps(request: Request) -> "set[str] | None":
    """Parse the ``sb_caps`` cookie the web UI sets from the browser's own
    ``HTMLMediaElement.canPlayType`` probe — a dot-separated list of codec
    tokens the browser reported it can decode (e.g. ``aac.alac.opus.flac``).

    Returns the set of client-playable codecs, or ``None`` when the cookie is
    absent (Subsonic/DLNA/Cast, or a web client that hasn't booted the probe
    yet) → the caller falls back to UA heuristics.  This is authoritative and
    FUTURE-PROOF: when a browser gains a codec, its ``canPlayType`` starts
    reporting it and the server direct-serves it with no code change."""
    raw = request.cookies.get("sb_caps")
    if raw is None:
        return None
    caps = {t for t in raw.split(".") if t}
    # An empty set (probe glitch, or a browser that reported nothing) is treated
    # as "undeclared" → UA fallback, never "supports nothing" (which would
    # needlessly transcode for everyone).
    return caps or None


def _client_supports(codec: str, request: Request) -> "bool | None":
    """True/False when the client has DECLARED capabilities covering ``codec``;
    ``None`` when it hasn't declared any (caller uses a UA fallback)."""
    caps = _client_caps(request)
    if caps is None:
        return None
    return codec in caps


# The codec ffprobe found in a file, by the file's identity: ``(path, size,
# mtime_ns, inode)`` → codec name.  A play sends 5–20 Range requests and each
# one ran ffprobe (~20 ms, more in a container) before its first byte.  The
# key changes whenever the file does — a remote copy downloaded again, an
# archive member extracted again, a file replaced — and remote and archive
# tracks are keyed by their local copy, the file ffprobe reads.  Only a probe
# that named a codec is kept (a failed or timed-out one runs again next
# time).  Bounded (least recently used out).
_CODEC_MEMO: "OrderedDict[tuple, str]" = OrderedDict()
_CODEC_MEMO_MAX = 8192
# Probes running now, by the same key: concurrent requests share one.
_CODEC_PROBES: "dict[tuple, asyncio.Future]" = {}


def _remember_codec(key: tuple, fut: "asyncio.Future") -> None:
    if _CODEC_PROBES.get(key) is fut:
        _CODEC_PROBES.pop(key, None)
    if fut.cancelled() or fut.exception() is not None:
        return
    codec = fut.result()
    if codec:
        _CODEC_MEMO[key] = codec
        _CODEC_MEMO.move_to_end(key)
        while len(_CODEC_MEMO) > _CODEC_MEMO_MAX:
            _CODEC_MEMO.popitem(last=False)


async def _probe_codec(path: Path) -> str | None:
    """The audio codec of ``path`` (ffprobe's name, lower case), or None when
    it can't be told — probed once per version of the file (``_CODEC_MEMO``)."""
    try:
        st = await _pb(os.stat, str(path))
    except OSError:
        return None                       # (ffprobe couldn't open it either)
    key = (str(path), st.st_size, st.st_mtime_ns, st.st_ino)
    codec = _CODEC_MEMO.get(key)
    if codec is not None:
        _CODEC_MEMO.move_to_end(key)
        return codec
    fut = _CODEC_PROBES.get(key)
    if fut is None:
        fut = asyncio.ensure_future(_ffprobe_codec(path))
        _CODEC_PROBES[key] = fut
        fut.add_done_callback(functools.partial(_remember_codec, key))
    # Shielded: a request that goes away never stops a probe another request
    # (or the memo) is waiting for.
    return await asyncio.shield(fut)


async def _ffprobe_codec(path: Path) -> str | None:
    """Return the audio codec name via ffprobe, or None on failure.

    Uses forksafe.spawn (no fork) so the event loop is never blocked
    while ffprobe inspects the file.  Bounded by a timeout so a slow SMB
    share or pathological file can't park the stream endpoint forever.
    """
    try:
        proc = await forksafe.spawn(
            "ffprobe", "-v", "quiet",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            log.warning("ffprobe timed out after 15s on %s", path)
            return None
        return stdout.decode().strip().lower() or None
    except Exception:
        return None


# ── ZIP extraction cache ────────────────────────────────────────────────────
# Per-track stable disk path for archive-contained files.  Each HTTP Range
# request used to re-extract the full member; with audio elements issuing
# 5–20 range requests per playback this was the single biggest source of
# perceived latency for any track inside a ZIP.  Now extracted once,
# served via the standard Range path on every subsequent request.
#
# Invalidation: outer-zip mtime is checked on every cache hit.  Any change
# (re-zip, edit, replace) triggers a fresh extraction.  The cache lives in
# ``data_dir/zip-extracts/`` so an admin can blow it away wholesale.
_ZIP_EXTRACT_CACHE: dict[str, dict] = {}
# Per-track locks rather than a single global ``asyncio.Lock``.  Under the
# old global lock, an extraction in progress for track A serialised every
# concurrent request for track B/C/D — meaning a single big-FLAC extract
# could stall every other user's playback start until it finished.
_zip_locks: dict[str, asyncio.Lock] = {}
_zip_locks_guard = asyncio.Lock()

# Disk budget for extracted ZIP members.  Mirrors the conversion-cache
# pattern but uses a smaller slice (1/4 of conversion cache) — extractions
# are easy to reproduce on cache miss, so eviction here is cheaper than
# eviction of a transcoded WAV.
_ZIP_EXTRACT_TOTAL_BYTES = 0


def _zip_extract_max_bytes() -> int:
    """Budget for the ZIP-extract cache.

    Priority order:
      1. ``settings.zip_extract_cache_max_mb`` when explicitly set (the
         operator-controlled value surfaced by the admin Settings panel).
      2. Implicit derivation from ``conversion_cache_max_bytes`` (1/4
         share, capped at 2 GB) — preserves the previous default-budget
         behaviour for installs that haven't customised it.
    """
    cfg_mb = getattr(settings, "zip_extract_cache_max_mb", 0) or 0
    if cfg_mb > 0:
        return cfg_mb * 1024 * 1024
    base = getattr(settings, "conversion_cache_max_bytes", 0) or 0
    return max(512 * 1024 * 1024, min(2 * 1024 * 1024 * 1024, base // 4 or 2 * 1024 * 1024 * 1024))


def _zip_extract_dir() -> Path:
    from soniqboom.config import get_data_dir
    d = get_data_dir() / "zip-extracts"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def _zip_lock_for(track_id: str) -> asyncio.Lock:
    """Lazily allocate (and return) the per-track lock.

    A short critical section under a guard avoids two concurrent extracts
    racing on lock allocation for the same track — both would get
    different lock objects and neither would serialise correctly.
    """
    lock = _zip_locks.get(track_id)
    if lock is not None:
        return lock
    async with _zip_locks_guard:
        lock = _zip_locks.get(track_id)
        if lock is None:
            lock = asyncio.Lock()
            _zip_locks[track_id] = lock
        return lock


# Refcounted pins for in-flight readers of ZIP extracts.  Mirrors the
# conversion_cache pin mechanism — without this, LRU eviction could
# unlink a file while a FileResponse is mid-Range, leaking the inode
# on Linux/macOS and outright failing on Windows (R2/R3 finding).
_zip_pin_refs: dict[str, int] = {}
_zip_pending_purge: dict[str, str] = {}  # tid -> path-to-unlink-on-zero-refs

# Guards every mutation of the four shared structures above + below
# (_ZIP_EXTRACT_CACHE / _ZIP_EXTRACT_TOTAL_BYTES / _zip_pin_refs /
# _zip_pending_purge).  Must be a *threading* lock, not asyncio: eviction runs
# in a worker thread (``to_thread(_zip_evict_until_under_budget)``) concurrently
# with the event-loop mutators (extract / pin / unpin / clear).  CRITICAL: never
# hold it across an ``await`` — that would block the whole loop thread on any
# other coroutine's acquire.  Every critical section here is a tiny synchronous
# block; file I/O (unlink) is always done AFTER releasing the lock.
_zip_state_lock = threading.Lock()


def _zip_pin(track_id: str) -> None:
    with _zip_state_lock:
        _zip_pin_refs[track_id] = _zip_pin_refs.get(track_id, 0) + 1


def _zip_unpin(track_id: str) -> None:
    pending = None
    with _zip_state_lock:
        cur = _zip_pin_refs.get(track_id, 0)
        if cur <= 1:
            _zip_pin_refs.pop(track_id, None)
            # If eviction queued an unlink while pinned, take it to run below.
            pending = _zip_pending_purge.pop(track_id, None)
        else:
            _zip_pin_refs[track_id] = cur - 1
    if pending:                              # remove outside the lock (file or dir)
        _zip_drop_path(pending)


def _zip_evict_until_under_budget() -> None:
    """LRU evict ZIP-extract entries until under the configured budget.

    Pinned entries (currently being streamed) defer their unlink until
    the last reader unpins — the file is removed from the in-memory
    cache immediately so a new extraction takes over the cache slot,
    but its on-disk bytes survive until the active stream finishes.

    Runs in a worker thread.  The index/counter walk happens under
    ``_zip_state_lock``; the actual unlinks are collected and performed
    after the lock is released so file I/O never blocks other mutators.
    """
    global _ZIP_EXTRACT_TOTAL_BYTES
    max_bytes = _zip_extract_max_bytes()
    to_unlink: list[str] = []
    with _zip_state_lock:
        while _ZIP_EXTRACT_TOTAL_BYTES > max_bytes and _ZIP_EXTRACT_CACHE:
            oldest_tid = min(
                _ZIP_EXTRACT_CACHE,
                key=lambda k: _ZIP_EXTRACT_CACHE[k].get("extracted_at", 0),
            )
            entry = _ZIP_EXTRACT_CACHE.pop(oldest_tid, None)
            if not entry:
                break
            size = entry.get("size", 0)
            _ZIP_EXTRACT_TOTAL_BYTES = max(0, _ZIP_EXTRACT_TOTAL_BYTES - size)
            path_to_drop = entry.get("path")
            if oldest_tid in _zip_pin_refs:
                # Defer — last reader will unlink in _zip_unpin.
                if path_to_drop:
                    _zip_pending_purge[oldest_tid] = path_to_drop
                continue
            if path_to_drop:
                to_unlink.append(path_to_drop)
    for p in to_unlink:                      # remove outside the lock (file or dir)
        _zip_drop_path(p)


def _zip_drop_path(p: str) -> None:
    """Remove a cache entry's on-disk artifact — a flat extracted FILE or an
    AdLib ``.adlib`` companion DIRECTORY (tune + bank).  Silent, best-effort;
    the plain ``unlink`` the budget paths used before would raise on a dir."""
    import shutil
    try:
        path = Path(p)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _register_adlib_extract(track_id: str, out_dir: Path) -> None:
    """Account a materialized ``.adlib`` directory (tune + companion bank) in the
    SAME LRU byte budget as flat extracts, so it's bounded + LRU-evictable
    instead of accumulating until restart.  Idempotent: replaces any prior entry
    for this track_id (the dir is rewritten in place on a fresh materialization).
    """
    global _ZIP_EXTRACT_TOTAL_BYTES
    try:
        # ``rglob`` (not ``iterdir``) so a nested payload counts too — Sonix
        # keeps its bulk in an ``Instruments/`` subdir; a flat ``iterdir`` would
        # register only the top-level module + a few companions and let the LRU
        # byte budget overshoot ~365× before eviction fires.
        size = sum(f.stat().st_size for f in out_dir.rglob("*") if f.is_file())
    except OSError:
        size = 0
    with _zip_state_lock:
        prev = _ZIP_EXTRACT_CACHE.get(track_id)
        if prev:
            _ZIP_EXTRACT_TOTAL_BYTES = max(0, _ZIP_EXTRACT_TOTAL_BYTES - prev.get("size", 0))
        _ZIP_EXTRACT_CACHE[track_id] = {
            "path": str(out_dir),
            "extracted_at": time.time(),
            "size": size,
        }
        _ZIP_EXTRACT_TOTAL_BYTES += size


async def clear_zip_extract_cache() -> dict:
    """Clear the extracted-from-ZIP audio cache wholesale.

    Owns both halves of the cache: the in-memory index (``_ZIP_EXTRACT_CACHE``
    + ``_ZIP_EXTRACT_TOTAL_BYTES``) and the on-disk files under
    ``data_dir/zip-extracts/``.  Honours read pins exactly like LRU eviction —
    a member currently being streamed has its on-disk bytes deferred until the
    last reader unpins (tracked in ``_zip_pending_purge``), so clearing the
    cache never yanks an in-flight Range read out from under a player.

    Returns ``{"cleared", "deferred", "path"}`` (+ ``"failed"`` /
    ``"failed_samples"`` when some files resisted removal).
    """
    import shutil
    global _ZIP_EXTRACT_TOTAL_BYTES
    cleared = 0
    deferred = 0
    errors: list[str] = []
    to_unlink: list[str] = []
    extract_dir = _zip_extract_dir()

    # 1. Drain the in-memory index under _zip_state_lock (atomic vs the
    #    worker-thread evictor).  Collect non-pinned files to unlink after the
    #    lock drops; pinned tracks defer their unlink to _zip_unpin.  No await
    #    runs anywhere in this function, so no other coroutine (extract / unpin)
    #    can interleave between the drain and the unlinks — the clear is atomic
    #    against the event loop too.
    with _zip_state_lock:
        for tid in list(_ZIP_EXTRACT_CACHE.keys()):
            entry = _ZIP_EXTRACT_CACHE.pop(tid, None)
            if not entry:
                continue
            path_to_drop = entry.get("path")
            if tid in _zip_pin_refs:
                if path_to_drop:
                    _zip_pending_purge[tid] = path_to_drop
                deferred += 1
                continue
            if path_to_drop:
                to_unlink.append(path_to_drop)
        _ZIP_EXTRACT_TOTAL_BYTES = 0
        protected = set(_zip_pending_purge.values())
        # Also protect the .adlib dir of any track currently pinned (mid-render),
        # even if it isn't a registered/deferred cache entry — so a clear can't
        # rmtree a companion bank out from under an in-flight adplay render.
        for tid in list(_zip_pin_refs):
            protected.add(str(extract_dir / f"{tid}.adlib"))

    for p in to_unlink:
        try:
            pp = Path(p)
            if pp.is_dir():                  # an AdLib .adlib companion dir
                shutil.rmtree(pp)
            else:
                pp.unlink(missing_ok=True)
            cleared += 1
        except OSError as exc:
            errors.append(f"{Path(p).name}: {exc.strerror or 'error'}")

    # 2. Sweep any orphan files left on disk (entries already evicted from the
    #    index, partial extracts, …) — but never touch a file an active stream
    #    still owns (pinned → in `protected`).
    try:
        for de in os.scandir(extract_dir):
            if de.path in protected:
                continue
            try:
                # AdLib companion materialization makes a "<track_id>.adlib" DIRECTORY (the
                # tune + its bank/patch); everything else is a flat file.
                if de.is_dir(follow_symlinks=False):
                    shutil.rmtree(de.path, ignore_errors=True)
                elif de.is_file(follow_symlinks=False):
                    os.unlink(de.path)
                else:
                    continue
                cleared += 1
            except OSError as exc:
                errors.append(f"{de.name}: {exc.strerror or 'error'}")
    except (FileNotFoundError, PermissionError, OSError):
        pass

    out: dict = {"cleared": cleared, "deferred": deferred, "path": str(extract_dir)}
    if errors:
        out["failed"] = len(errors)
        out["failed_samples"] = errors[:5]
        log.warning(
            "clear-zip-extract: %d files could not be removed (e.g. %s)",
            len(errors), "; ".join(errors[:5]),
        )
    return out


@_access.library_wide
async def reap_orphan_zip_extracts() -> int:
    """Drop any on-disk extract whose track_id is no longer in the store
    (the whole library's: library-wide, core/access.py — a track one account
    can't see is not an orphan).

    Run at startup so a long-uptime install doesn't accumulate extracts
    of files that have been deleted from the library.  Returns the count
    removed for the log line.
    """
    from soniqboom.core.data import get_track as _get_track
    extract_dir = _zip_extract_dir()
    removed = 0
    if not extract_dir.exists():
        return 0
    for child in extract_dir.iterdir():
        # Filename is "<track_id><suffix>" — recover the track_id by
        # stripping the suffix.
        tid = child.stem
        try:
            track = await _get_track(tid)
        except Exception:
            track = None
        if track is None:
            try:
                if child.is_dir():           # AdLib "<track_id>.adlib" extract dir
                    import shutil
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink()
                removed += 1
            except OSError:
                pass
    return removed


# AdLib / OPL2 formats whose AdPlug player needs companion instrument-bank /
# patch files in the SAME directory as the tune.  Map: extension -> filename
# globs (case-insensitive) to materialize alongside it.  Confirmed empirically
# against adplay (AdPlug) 1.9 — without these, adplay exits 0 but writes a
# silent, header-only WAV.  Every other AdLib format AdPlug handles is
# self-contained (.laa/.d00/.cmf/.rad/.hsc/.a2m/.bam/.dro/.rix/...).
_ADLIB_COMPANION_GLOBS = {
    ".sci": ("*patch.003",),   # Sierra On-Line  (kq1patch.003, icepatch.003, ...)
    ".rol": ("*.bnk",),        # AdLib Visual Composer  (standard.bnk)
    ".ksm": ("insts.dat",),    # Ken Silverman's Music Format
    # PSF family: mini files reference shared driver/sample libs via _lib
    # tags; the near-universal rip convention keeps them in the same dir.
    # Materializing every same-family lib is a safe superset (multi-_lib
    # sets exist).  NOTE ``.dsf`` (Dreamcast minis) is deliberately absent —
    # the extension collides with Sony DSD; its zip/remote lib fetch is
    # handled by the ``.minidsf`` entry + local-loose sibling presence, and
    # a big DSD .dsf must never be routed through companion extraction.
    ".psf": ("*.psflib",), ".minipsf": ("*.psflib",),
    ".psf2": ("*.psf2lib",), ".minipsf2": ("*.psf2lib",),
    ".usf": ("*.usflib",), ".miniusf": ("*.usflib",),
    ".gsf": ("*.gsflib",), ".minigsf": ("*.gsflib",),
    ".2sf": ("*.2sflib",), ".mini2sf": ("*.2sflib",),
    ".ssf": ("*.ssflib",), ".minissf": ("*.ssflib",),
    ".minidsf": ("*.dsflib",),
    ".ncsf": ("*.ncsflib",), ".minincsf": ("*.ncsflib",),
    # Sharp X68000 MDX: the PDX ADPCM sample bank the song names, beside it.
    ".mdx": ("*.pdx",),
}


def _adlib_companion_names(path_str: str, member_dir: str, globs) -> list[str]:
    """Member names (as stored, ready to read back) in ``member_dir`` of the
    INNERMOST archive on ``path_str`` matching any of ``globs`` — the bank/patch
    siblings an AdLib tune needs beside it.

    Names are pulled from the SAME reader the extractor reads them back with —
    ``archive.list_members`` for a single-level local archive (handles ZIP *and*
    LHA/LZH), the inner zip's own namelist when nested — so the returned name
    always resolves via ``_read_from_zip_path``, even for DOS backslash
    separators or an LHA container.  Matching is on a slash-normalised copy; the
    ORIGINAL stored name is returned.
    """
    import fnmatch
    import io
    import os as _os
    import zipfile
    found: list[str] = []
    parts = path_str.split("::")
    if len(parts) < 2:
        return found
    try:
        if len(parts) == 2:
            # Single-level local archive — format-aware (ZIP + LHA/LZH).  Use the
            # UNFILTERED namelist (list_members drops non-playable banks); the
            # names it yields round-trip back through archive.read_member.
            from soniqboom.core import archive as _archive
            names = _archive.raw_namelist(parts[0])
        else:
            # Nested: read the innermost archive's bytes with the same walker the
            # extractor uses, then list it (inner archives are zips in practice).
            from soniqboom.core.scanner import _read_from_zip_path
            inner_bytes, _ = _read_from_zip_path("::".join(parts[:-1]))
            with zipfile.ZipFile(io.BytesIO(inner_bytes)) as zf:
                names = zf.namelist()
        # Group matching banks by their dir inside the archive, then take the
        # member's own dir — else the CLOSEST ancestor dir that holds one (a
        # zipped collection may keep a single standard.bnk at a root with the
        # tunes in subfolders, mirroring the loose-file parent-walk).
        by_dir: "dict[str, list[str]]" = {}
        for n in names:
            norm = n.replace("\\", "/")        # match on a normalised copy …
            base = _os.path.basename(norm)
            if any(fnmatch.fnmatch(base.lower(), g.lower()) for g in globs):
                by_dir.setdefault(_os.path.dirname(norm), []).append(n)  # keep ORIGINAL
        d = member_dir
        seen: "set[str]" = set()
        while d not in seen:
            seen.add(d)
            if d in by_dir:
                for n in by_dir[d]:
                    if n not in found:
                        found.append(n)
                break
            nd = _os.path.dirname(d)
            if nd == d:
                break
            d = nd
    except Exception:
        pass
    return found


def _dir_has_companion(d: Path, globs) -> bool:
    """True if directory *d* already holds a file matching any of *globs*."""
    import fnmatch
    try:
        return any(f.is_file() and any(fnmatch.fnmatch(f.name.lower(), g.lower()) for g in globs)
                   for f in d.iterdir())
    except OSError:
        return False


def _make_zip_bank_fallback(*, remote=None, local_zip=None, lane: str = "stream"):
    """Build a sync ``fn(out_dir, globs)`` for a bank-dependent AdLib tune zipped
    WITHOUT its bank: if *out_dir* has no companion bank, walk the .zip's
    container dir + a few parents on the share/FS for a loose one and drop it in.
    ``remote`` is ``(zip_rel, source)``; ``local_zip`` is the on-disk .zip path.
    Returns None if neither is supplied (nowhere to look)."""
    import fnmatch, os as _os, posixpath
    if remote is not None:
        zip_rel, source = remote
        start = posixpath.dirname(str(zip_rel).replace("\\", "/"))
        def _list(d):
            try:
                entries = source.list_dir(d)
            except Exception:
                return []
            out = []
            for e in entries:
                if getattr(e, "is_dir", False):
                    continue
                b = posixpath.basename((getattr(e, "name", "") or "").replace("\\", "/"))
                if b:
                    out.append((b, getattr(e, "path", None) or posixpath.join(d, b)))
            return out
        def _read(ref):
            return source.read_file(ref, lane=lane)
        _up = posixpath.dirname
    elif local_zip is not None:
        start = _os.path.dirname(str(local_zip))
        def _list(d):
            try:
                names = _os.listdir(d)
            except OSError:
                return []
            return [(n, _os.path.join(d, n)) for n in names
                    if _os.path.isfile(_os.path.join(d, n))]
        def _read(ref):
            with open(ref, "rb") as fh:        # explicit close, not GC-dependent
                return fh.read()
        _up = _os.path.dirname
    else:
        return None

    def _fb(out_dir: Path, globs) -> None:
        if _dir_has_companion(out_dir, globs):
            return                             # the zip already supplied a bank
        # Walk the .zip's container dir + a few parents; materialize EVERY bank in
        # the FIRST dir that has one (AdPlug needs the exact bank NAME it derives,
        # so drop them all and let it pick the right one), then stop.  Never lists
        # the share root — the upward walk halts before "" / "/" / ".".
        d, seen = start, set()
        for _ in range(_ADLIB_BANK_PARENT_LEVELS + 1):
            if not d or d in seen or d in ("/", "."):
                break
            seen.add(d)
            wrote = False
            for base, ref in _list(d):
                if any(fnmatch.fnmatch(base.lower(), g.lower()) for g in globs):
                    try:
                        (out_dir / base).write_bytes(_read(ref))
                        wrote = True
                    except Exception:
                        continue
            if wrote:
                return
            d = _up(d)
    return _fb


async def _extract_adlib_with_companions(
    path_str: str, track_id: str, outer_zip: Path, globs, bank_fallback=None,
) -> Path | None:
    """Materialize an AdLib tune that needs companion bank/patch files so adplay
    can decode it (Sierra ``.sci`` -> ``patch.003``, ROL ``.bnk``, KSM
    ``insts.dat``).  The generic extractor pulls the tune out alone under a
    track-id name, so AdPlug can't find its bank and silently writes a
    header-only WAV.  Here we drop the tune (under its ORIGINAL name) plus every
    matching companion into a per-track directory.  Idempotent; re-extracts if
    the archive changed.
    """
    import os as _os
    from soniqboom.core.scanner import _read_from_zip_path
    parts = path_str.split("::")
    member = parts[-1].replace("\\", "/")          # DOS-era zips can use backslashes
    music_base = _os.path.basename(member)
    member_dir = _os.path.dirname(member)
    out_dir = _zip_extract_dir() / f"{track_id}.adlib"
    music_out = out_dir / music_base
    try:
        zip_mtime = str((await _pb(os.stat, str(outer_zip))).st_mtime)
    except OSError:
        return None
    lock = await _zip_lock_for(track_id)
    async with lock:
        marker = out_dir / ".zip_mtime"

        def _hit() -> bool:              # (file checks: on the playback pool)
            return (music_out.exists() and marker.exists()
                    and marker.read_text() == zip_mtime
                    and _dir_has_companion(out_dir, globs))
        if await _pb_at(outer_zip, _hit):
            # Cache hit WITH the bank present — re-account (post-restart the
            # in-memory budget is empty though the dir persists) + bump LRU recency.
            # If a prior extraction cached the tune BANKLESS (the bank was
            # unreachable then), fall through and re-extract so the in-zip walk /
            # cross-zip fallback gets another chance instead of latching broken.
            _register_adlib_extract(track_id, out_dir)
            return music_out

        def _extract() -> Path | None:
            import shutil
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                music_bytes, _ = _read_from_zip_path(path_str)
            except Exception:
                shutil.rmtree(out_dir, ignore_errors=True)
                return None
            music_out.write_bytes(music_bytes)
            # Drop EVERY matching companion beside the tune so adplay finds the
            # exact bank/patch name AdPlug derives (names vary per format/title).
            # ``comp_member`` is the FULL stored name (incl. dir + native
            # separators), so it reads back across DOS-backslash / LHA archives;
            # the on-disk filename is its clean basename.
            for comp_member in _adlib_companion_names(path_str, member_dir, globs):
                comp_vpath = "::".join(parts[:-1] + [comp_member])
                try:
                    comp_bytes, _ = _read_from_zip_path(comp_vpath)
                except Exception:
                    continue
                out_name = _os.path.basename(comp_member.replace("\\", "/"))
                (out_dir / out_name).write_bytes(comp_bytes)
            # Tune zipped WITHOUT its bank → pull a loose one from the share/FS.
            if bank_fallback is not None:
                try:
                    bank_fallback(out_dir, globs)
                except Exception:
                    log.debug("AdLib zip bank fallback failed", exc_info=True)
            marker.write_text(zip_mtime)
            return music_out

        music = await asyncio.get_running_loop().run_in_executor(None, _extract)
        if music is not None:
            _register_adlib_extract(track_id, out_dir)
            try:
                await asyncio.to_thread(_zip_evict_until_under_budget)
            except Exception:
                log.exception("AdLib companion-extract eviction failed")
        return music


def _uade_member_real_name(member_base: str) -> str | None:
    """The uade-detectable filename for an archive member, or None.

    The archive layer appends a routing extension to prefix-named members
    (``mdat.song`` is listed as ``mdat.song.mdat``) so the suffix-keyed
    pipeline recognises them — strip it back off for uade itself, whose
    detection needs the ORIGINAL Amiga name.

    ORDER MATTERS (QA C2, 2026-07-02): the strip check must run FIRST.
    ``classify("mdat.acieed1.mdat")`` matches via the *prefix* token, so a
    classify-first implementation never stripped — uade then derived the
    companion as ``smpl.acieed1.mdat`` (nonexistent) and every archived
    prefix-form TFMX/RJP module failed to play.  Strip when the last
    segment is itself a uade routing extension AND the stripped name still
    classifies.
    """
    if "." in member_base:
        stem, _, last = member_base.rpartition(".")
        # A routing extension: a uade suffix, or the member's own prefix token
        # appended again (``md.mercs`` → ``md.mercs.md`` — ``md`` is no suffix).
        if ((f".{last.lower()}" in _UADE_EXTS
                or last.lower() == stem.partition(".")[0].lower())
                and _uade_formats.classify(stem) is not None):
            return stem
    if _uade_formats.classify(member_base) is not None:
        return member_base
    return None


def _member_is_goattracker(path_str: str) -> bool:
    """Is the archive member ``path_str`` a GoatTracker song (its "GTS"
    header)?  A GoatTracker song named in Amiga prefix form (``sng.NAME``,
    listed with the routing suffix as ``sng.NAME.sng``) is then extracted
    under its ``.sng`` name, not uade's — as the scan read it
    (``scanner._extract_from_zip``).  False when the member can't be read."""
    from soniqboom.core.metadata import is_goattracker_song
    from soniqboom.core.scanner import _read_from_zip_path
    try:
        data, _name = _read_from_zip_path(path_str)
    except Exception:                                       # noqa: BLE001
        return False
    return is_goattracker_song(data[:4])


# ── Sonix Music Driver instrument-subdir handling ──────────────────────────
# Aegis Sonix (.smus/.snx) modules keep their samples in a sibling
# ``Instruments/`` SUBDIRECTORY, referenced by arbitrary names embedded in the
# module's INS1 chunks — NOT by the name-transform rule the TFMX/RJP companion
# logic encodes.  uade's SonixMusicDriver requests ``Instruments/<name>.instr``
# (and ``Instruments/<name>.ss`` synth-sound halves) at InitPlayer time, and a
# SINGLE missing instrument makes it abort fatally ("ExtLoad failed → score
# died" → our 502).  So we must (a) pull the whole sibling Instruments/ subdir
# next to the module and (b) synthesize a silent 8SVX stub for any instrument
# the module references but the rip omits.  ``SONIX_PLAYERS`` and
# ``sonix_instrument_names`` live in core.uade_formats — shared with the scanner
# so the play-time stub and the scan-time ``partial`` badge agree on "missing".


def _svx8_silence(nbytes: int = 32) -> bytes:
    """A minimal valid IFF 8SVX one-shot sample of ``nbytes`` silence
    (``uade_formats.svx8_silence``): the stand-in for a Sonix instrument the
    rip is missing."""
    return _uade_formats.svx8_silence(nbytes)


def _extract_sonix_instruments(
    parts: list[str], member_dir: str, outer_zip: Path,
    out_dir: Path, music_out: Path,
) -> list[str]:
    """Populate ``out_dir/Instruments`` for a Sonix module extracted to
    ``music_out``: pull every sibling ``<member_dir>/Instruments/*`` member,
    then stub any instrument the module references but the archive lacks.
    Returns the list of instrument names that had to be stubbed (silent) — the
    caller backfills a ``partial`` defect from it.  Best-effort — a failure
    here just leaves the module to fail the render as before, never raises.
    """
    import os as _os
    from soniqboom.core import archive as _archive
    from soniqboom.core.scanner import _read_from_zip_path
    try:
        instr_dir_prefix = (
            f"{member_dir}/Instruments/" if member_dir else "Instruments/")
        instr_out = out_dir / "Instruments"
        instr_out.mkdir(parents=True, exist_ok=True)
        have: set[str] = set()
        for raw in _archive.raw_namelist(outer_zip):
            clean = raw.replace("\\", "/")
            low = clean.lower()
            if not low.startswith(instr_dir_prefix.lower()):
                continue
            base = _os.path.basename(clean)
            if not base:            # directory entry
                continue
            comp_vpath = "::".join(parts[:-1] + [raw])
            try:
                comp_bytes, _ = _read_from_zip_path(comp_vpath)
                (instr_out / base).write_bytes(comp_bytes)
                have.add(base.lower())
            except Exception:
                continue
        # Stub instruments the .smus references but the rip omits — one
        # missing file otherwise aborts the whole SonixMusicDriver score.
        try:
            names = _uade_formats.sonix_instrument_names(music_out.read_bytes())
        except Exception:
            names = []
        stubbed: list[str] = []
        for nm in names:
            # SECURITY: the INS1 name is module-controlled.  uade only ever
            # requests ``Instruments/<basename>.instr`` and legit Sonix names
            # are already bare, so reduce to a basename before building the
            # path — otherwise a crafted name like ``/etc/cron.d/x`` or
            # ``../../x`` would escape ``instr_out`` and write the silent stub
            # to an arbitrary location.  Mirrors the basename the sibling
            # extraction loop above already applies (``have`` is basename-keyed).
            safe = _os.path.basename(nm.replace("\\", "/")).strip()
            if not safe or safe in (".", ".."):
                continue
            fn = f"{safe}.instr"
            if fn.lower() not in have:
                try:
                    (instr_out / fn).write_bytes(_svx8_silence())
                    have.add(fn.lower())
                    stubbed.append(safe)
                except Exception:
                    continue
        return stubbed
    except Exception:
        log.warning("Sonix instrument extraction failed for %s",
                    music_out, exc_info=True)
        return []


async def _extract_uade_with_companions(
    path_str: str, track_id: str, outer_zip: Path, uade_name: str,
) -> Path | None:
    """Materialize a uade Amiga module + its companion halves from an archive.

    TFMX (``mdat.X`` + ``smpl.X``), Richard Joseph (``X.sng`` + ``X.ins``) and
    friends resolve their sample file by NAME in the module's own directory —
    so the flat per-track extraction (track-id filename, no siblings) can
    never play them.  Drops the module under its REAL Amiga name plus any
    same-body companion siblings into a per-track dir.  Companion matching is
    case-insensitive against the archive's raw member list (Amiga rips mix
    SMPL./smpl.).  Sonix modules additionally get their sibling
    ``Instruments/`` subdir (see ``_extract_sonix_instruments``).  Mirrors
    ``_extract_adlib_with_companions``.
    """
    import os as _os
    from soniqboom.core import archive as _archive
    from soniqboom.core.scanner import _read_from_zip_path
    parts = path_str.split("::")
    member = parts[-1].replace("\\", "/")
    member_dir = _os.path.dirname(member)
    out_dir = _zip_extract_dir() / f"{track_id}.uade"
    music_out = out_dir / uade_name
    try:
        zip_mtime = str((await _pb(os.stat, str(outer_zip))).st_mtime)
    except OSError:
        return None
    lock = await _zip_lock_for(track_id)
    async with lock:
        wanted = {s.lower() for s in
                  _uade_formats.companion_sibling_names(uade_name)}
        _player = (_uade_formats.classify(uade_name) or (None,))[0]
        _is_sonix = _player in _uade_formats.SONIX_PLAYERS
        marker = out_dir / ".zip_mtime"

        def _hit() -> bool:              # (file checks: on the playback pool)
            if not (music_out.exists() and marker.exists()
                    and marker.read_text() == zip_mtime
                    # Sonix caches from before the Instruments/ fix have the
                    # module but no samples — force a re-extract for those.
                    and not (_is_sonix and not (out_dir / "Instruments").exists())):
                return False
            # QA m1: don't latch a companion-LESS extract forever.  If the
            # archive holds a wanted sibling that the cached dir lacks
            # (earlier partial read), fall through and re-extract.
            try:
                from soniqboom.core import archive as _arc
                _in_zip = {
                    _os.path.basename(r.replace("\\", "/")).lower()
                    for r in _arc.raw_namelist(outer_zip)
                    if _os.path.dirname(r.replace("\\", "/")) == member_dir
                }
                _have = {p.name.lower() for p in out_dir.glob("*")}
                _missing = (wanted & _in_zip) - _have
            except Exception:
                _missing = set()
            return not _missing
        if await _pb_at(outer_zip, _hit):
            _register_adlib_extract(track_id, out_dir)  # same budget/LRU pool
            return music_out

        _sonix_stubbed: list[str] = []   # instruments silently substituted (Sonix)

        def _extract() -> Path | None:
            import shutil
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                music_bytes, _ = _read_from_zip_path(path_str)
            except Exception:
                shutil.rmtree(out_dir, ignore_errors=True)
                return None
            music_out.write_bytes(music_bytes)
            # Case-insensitive same-dir sibling match against RAW member names
            # (companion halves are filtered out of the playable map, so the
            # display-name map never lists them).
            for raw in _archive.raw_namelist(outer_zip):
                clean = raw.replace("\\", "/")
                if _os.path.dirname(clean) != member_dir:
                    continue
                base = _os.path.basename(clean)
                if base.lower() in wanted:
                    comp_vpath = "::".join(parts[:-1] + [raw])
                    try:
                        comp_bytes, _ = _read_from_zip_path(comp_vpath)
                        (out_dir / base).write_bytes(comp_bytes)
                    except Exception:
                        continue
            # Sonix keeps its samples in a sibling Instruments/ subdir keyed
            # by arbitrary INS1 names (invisible to the companion-sibling
            # rule above) — pull the whole subdir + stub any missing halves.
            if _is_sonix:
                _sonix_stubbed[:] = _extract_sonix_instruments(
                    parts, member_dir, outer_zip, out_dir, music_out) or []
            marker.write_text(zip_mtime)
            return music_out

        music = await asyncio.get_running_loop().run_in_executor(None, _extract)
        if music is not None:
            _register_adlib_extract(track_id, out_dir)
            # Backfill a ``partial`` defect for the existing library — the scan
            # sets this for freshly-scanned Sonix modules, but tracks indexed
            # before the feature only learn they're degraded when first played.
            # Idempotent; only fires on a cold extract that actually stubbed.
            if _sonix_stubbed:
                try:
                    from soniqboom.core.store import get_store
                    _flag = _uade_formats.sonix_defect(music.read_bytes(), _sonix_stubbed)
                    if _flag:
                        get_store().update_track_fields(track_id, {
                            "defect": _flag[0], "defect_detail": _flag[1]})
                except Exception:
                    log.debug("Sonix defect backfill failed for %s", track_id,
                              exc_info=True)
            try:
                await asyncio.to_thread(_zip_evict_until_under_budget)
            except Exception:
                log.exception("UADE companion-extract eviction failed")
        return music


def _archive_companion_filter(member_chain: str):
    """``companion(basename_lower) -> bool`` for an archive member: the
    sibling files its renderer needs beside it (uade companion halves,
    AdLib / PSF banks) — what a ranged subset of a remote archive must carry
    (``core.remote_zip``).  None when the member needs none of these."""
    import fnmatch
    base = member_chain.split("::")[-1].replace("\\", "/").rsplit("/", 1)[-1]
    real = _uade_member_real_name(base)
    wanted = ({s.lower() for s in _uade_formats.companion_sibling_names(real)}
              if real else set())
    globs = tuple(g.lower() for g in _ADLIB_COMPANION_GLOBS.get(Path(base).suffix.lower(), ()))
    if not wanted and not globs:
        return None
    return lambda b: b in wanted or any(fnmatch.fnmatch(b, g) for g in globs)


async def _get_or_extract_zip_member(path_str: str, track_id: str, bank_fallback=None) -> Path | None:
    """Return a stable on-disk path for a ZIP-contained track.

    Extracts on first request, caches on disk, reuses on every subsequent
    Range request.  Outer-zip mtime gates invalidation: if the archive is
    rewritten the cached extraction is dropped and we re-extract.
    """
    global _ZIP_EXTRACT_TOTAL_BYTES
    parts = path_str.split("::")
    outer_zip = Path(parts[0])
    # (Every Range request of a member comes through here: the archive's
    # stat runs on the playback pool, never on the loop.)
    try:
        zip_mtime = (await _pb(os.stat, str(outer_zip))).st_mtime
    except OSError:
        return None
    # uade Amiga modules may need companion halves + their REAL name — route
    # them to the dedicated materializer (before the flat path renames them).
    _member_base = Path(parts[-1].replace("\\", "/")).name
    _uade_real = _uade_member_real_name(_member_base)
    if (_uade_real is not None and _member_base.lower().endswith(".sng")
            and await _pb(_member_is_goattracker, path_str)):
        _uade_real = None       # (a GoatTracker song named ``sng.NAME``: extracted as .sng)
    if _uade_real is not None:
        return await _extract_uade_with_companions(
            path_str, track_id, outer_zip, _uade_real,
        )
    # Some AdLib formats (Sierra .sci, ROL .bnk, KSM insts.dat) need a companion
    # instrument-bank/patch file in the same dir, which the flat per-track
    # extraction below can't provide — route them to the dedicated materializer.
    _adlib_ext = Path(parts[-1]).suffix.lower()
    if _adlib_ext in _ADLIB_COMPANION_GLOBS:
        return await _extract_adlib_with_companions(
            path_str, track_id, outer_zip, _ADLIB_COMPANION_GLOBS[_adlib_ext],
            bank_fallback=bank_fallback,
        )
    lock = await _zip_lock_for(track_id)
    async with lock:
        entry = _ZIP_EXTRACT_CACHE.get(track_id)
        if entry is not None:
            cached_path = Path(entry["path"])
            if (entry.get("zip_mtime") == zip_mtime
                    and entry.get("zip_path") == str(outer_zip)
                    and await _pb(cached_path.exists)):
                # Refresh LRU recency.
                entry["extracted_at"] = time.time()
                return cached_path
            # Stale or missing — drop and re-extract.
            with _zip_state_lock:
                _ZIP_EXTRACT_TOTAL_BYTES = max(
                    0, _ZIP_EXTRACT_TOTAL_BYTES - entry.get("size", 0),
                )
                _ZIP_EXTRACT_CACHE.pop(track_id, None)
            try: cached_path.unlink()        # I/O outside the lock
            except OSError: pass

        member_name = parts[-1]
        suffix = Path(member_name).suffix.lower()
        dest = _zip_extract_dir() / f"{track_id}{suffix}"

        def _extract() -> Path:
            from soniqboom.core.scanner import _read_from_zip_path
            data, _name = _read_from_zip_path(path_str)
            # Write atomically — .partial then rename — so a crash mid-write
            # doesn't leave a half-extracted file that we'd serve as if
            # complete on the next request.
            tmp = dest.with_suffix(dest.suffix + ".partial")
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(str(tmp), str(dest))
            return dest

        try:
            path = await asyncio.to_thread(_extract)
        except Exception as exc:
            log.warning("ZIP extract failed for %s: %s", path_str, exc)
            return None

        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        with _zip_state_lock:
            _ZIP_EXTRACT_CACHE[track_id] = {
                "path": str(path),
                "zip_path": str(outer_zip),
                "zip_mtime": zip_mtime,
                "extracted_at": time.time(),
                "size": size,
            }
            _ZIP_EXTRACT_TOTAL_BYTES += size
        # Run eviction off the lock so a slow disk on the unlink doesn't
        # block the next extraction in the queue.
        try:
            await asyncio.to_thread(_zip_evict_until_under_budget)
        except Exception:
            log.exception("ZIP-extract eviction failed")
        return path


# ── In-flight WAV cache (adaptive cold start, PERC-8) ───────────────────────
# Why WAV: it's the only format whose total byte size is computable from
# (duration × sample_rate × channels × bytes_per_sample) BEFORE encoding,
# which is the property we need to serve Range requests against a file
# that's still being written.  ffmpeg's WAV muxer writes placeholder
# chunk sizes (0xFFFFFFFF) at the start and patches them at the end —
# unusable mid-render — so we pre-write our own correct header here and
# feed ffmpeg's raw PCM output ("-f s16le") into the file directly.
#
# The render outruns the play-head at ~5–10× realtime on modern hardware,
# so by the time the browser has read 1 s of audio, the cache file
# already has 5–10 s queued.  Seek-ahead within the rendered portion is
# instant; seek-ahead beyond it blocks the response generator until
# ffmpeg catches up (bounded by ``_GROWING_READ_TIMEOUT``).
#
# Indexed by track_id — at most one render runs per track via the
# conversion-cache per-key lock, so collisions between concurrent
# subscribers are physically impossible.
#
# Format choice: 16-bit / source-channel-count / target-sample-rate.
# 16 bit is well below the audible noise floor of any DSD source and
# halves the wire bytes vs 24-bit; the user explicitly licensed disk
# overhead so we don't optimise for compression.
_INFLIGHT_TRANSCODES: dict[str, dict] = {}
_INFLIGHT_LOCK = asyncio.Lock()
_GROWING_READ_TIMEOUT = 60.0   # seconds to block on bytes beyond current size
_GROWING_POLL_INTERVAL = 0.08  # how often the response generator re-stats
                               # the cache file when waiting on ffmpeg


def _build_wav_header(sample_rate: int, channels: int, total_samples: int,
                      bits_per_sample: int = 24, *, float_: bool = False) -> bytes:
    """Build a 44-byte canonical RIFF/WAVE PCM header with EXACT chunk sizes.

    Browsers compute audio.duration from (data chunk size) / (byte rate)
    when reading the WAV header.  Pre-computing both up front means the
    duration is correct from the very first read — the seek bar shows
    the right total immediately, no "Infinity" placeholder, no late
    correction once the file finishes writing.

    Default depth is 24-bit so DSD / hi-res ALAC sources keep their full
    dynamic range through the cache; the conversion path used to flatten
    everything to 16-bit, dropping audible detail near the noise floor.

    ``float_``: IEEE float samples (format 3 — 32-bit, the tracker renders),
    still in the same 44 bytes.  Sizes past 4 GiB are written as the most
    the fields hold.
    """
    bytes_per_sample = bits_per_sample // 8
    byte_rate = sample_rate * channels * bytes_per_sample
    block_align = channels * bytes_per_sample
    data_size = min(total_samples * block_align,
                    (0xFFFFFFFF - 36) // max(1, block_align) * block_align)
    riff_chunk_size = 36 + data_size
    # struct-pack equivalents inlined for clarity — the header is tiny
    # and the spec is rigid, so a hand-built bytestring is clearer than
    # struct.pack with eight format codes.
    return (
        b"RIFF"
        + riff_chunk_size.to_bytes(4, "little")
        + b"WAVE"
        + b"fmt "
        + (16).to_bytes(4, "little")            # fmt chunk size
        + (3 if float_ else 1).to_bytes(2, "little")   # PCM = 1, IEEE float = 3
        + channels.to_bytes(2, "little")
        + sample_rate.to_bytes(4, "little")
        + byte_rate.to_bytes(4, "little")
        + block_align.to_bytes(2, "little")
        + bits_per_sample.to_bytes(2, "little")
        + b"data"
        + data_size.to_bytes(4, "little")
    )


_WAV_HEADER_LEN = 44


def _streaming_wav_header(sample_rate: int, channels: int,
                          bits_per_sample: int = 16, *, float_: bool = False) -> bytes:
    """A 44-byte PCM header for a WAV whose length is not known yet: RIFF and
    data sizes 0xFFFFFFFF, the conventional "read to the end of the stream"
    marker (what ffmpeg writes to a pipe)."""
    h = bytearray(_build_wav_header(sample_rate, channels, 0, bits_per_sample, float_=float_))
    h[4:8] = b"\xff\xff\xff\xff"
    h[40:44] = b"\xff\xff\xff\xff"
    return bytes(h)


def _wav_layout(path: "Path | str") -> "dict | None":
    """Header facts of a finished WAV: ``{"fmt_tag", "channels", "rate",
    "bits", "block_align", "data_offset", "data_size"}`` (tag unwrapped from
    WAVE_FORMAT_EXTENSIBLE), or None when unreadable.  Header-only read."""
    import struct
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
            fsize = os.fstat(fh.fileno()).st_size
    except OSError:
        return None
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, fmt = 12, None
    while pos + 8 <= len(head):
        cid = head[pos:pos + 4]
        size = struct.unpack_from("<I", head, pos + 4)[0]
        body = pos + 8
        if cid == b"fmt " and body + 16 <= len(head):
            tag, ch, rate, _br, align, bits = struct.unpack_from("<HHIIHH", head, body)
            if tag == 0xFFFE and size >= 26 and body + 26 <= len(head):
                tag = struct.unpack_from("<H", head, body + 24)[0]
            fmt = {"fmt_tag": tag, "channels": ch, "rate": rate,
                   "bits": bits, "block_align": align or max(1, ch * bits // 8)}
        elif cid == b"data":
            if fmt is None:
                return None
            avail = max(0, fsize - body)
            dsize = avail if size in (0, 0xFFFFFFFF) else min(size, avail)
            return {**fmt, "data_offset": body, "data_size": dsize}
        pos = body + size + (size & 1)
    return None


def _wav_header_for(layout: dict, data_bytes: int) -> bytes:
    """A canonical 44-byte header matching ``layout``'s sample format and
    declaring ``data_bytes`` of audio (PCM or IEEE-float)."""
    h = bytearray(_build_wav_header(layout["rate"], layout["channels"],
                                    data_bytes // max(1, layout["block_align"]),
                                    bits_per_sample=layout["bits"]))
    if layout.get("fmt_tag") == 3:
        h[20:22] = (3).to_bytes(2, "little")
    return bytes(h)


def _write_flush(f, data: bytes) -> None:
    f.write(data)
    f.flush()


def _write_at(path: Path, pos: int, data: bytes) -> None:
    with open(path, "r+b") as hf:
        hf.seek(pos)
        hf.write(data)
        hf.flush()


def _write_new(path: Path, data: bytes) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _own_inflight(track_id: str) -> "dict | None":
    """The in-flight entry of ``track_id`` when it belongs to the pump task
    calling (a stopped pump's track may already have its successor's)."""
    inflight = _INFLIGHT_TRANSCODES.get(track_id)
    if inflight is None:
        return None
    pump = inflight.get("pump_task")
    if pump is not None and pump is not _current_task_or_none():
        return None
    if pump is None and inflight.get("stopped") is None:
        return None                       # a successor still in its setup
    return inflight


async def _pump_pcm_to_wav(
    track_id: str,
    src_path: Path,
    wav_path: Path,
    sample_rate: int,
    channels: int,
    source_duration: float,
    cache_key: str,
    format_type: str,
    on_complete=None,
) -> None:
    """Run ffmpeg → raw PCM → append to a pre-headered WAV file.

    Updates ``_TRANSCODE_PROGRESS`` so the determinate badge keeps
    working during the very short window before audio actually starts
    (modern hardware renders the first second in well under that).

    On clean exit: rename ``.partial`` to the final cache name + invoke
    ``on_complete`` so the conversion cache picks it up.  On failure
    (ffmpeg non-zero, cancellation, or aborted pump): unlink the
    ``.partial`` file so it isn't adopted by ``warmup_from_disk`` at
    next boot.
    """
    bytes_per_sample = 3  # s24le — preserves hi-res / DSD source detail
    total_samples = int(round(source_duration * sample_rate))
    expected_data_bytes = total_samples * channels * bytes_per_sample
    expected_size = _WAV_HEADER_LEN + expected_data_bytes

    started_at = time.time()
    _TRANSCODE_PROGRESS[track_id] = {
        "percent": 0.0,
        "eta_seconds": None,
        "started_at": started_at,
        "target_duration": source_duration,
        "ready": False,
        "finished_at": 0.0,
    }

    src_ext = src_path.suffix.lower()
    is_dsd_source = src_ext in _DSD_EXTS

    cmd = [
        settings.ffmpeg_path or "ffmpeg",
        "-hide_banner", "-loglevel", "error",
        "-nostats",
        "-i", str(src_path),
        "-vn",
        "-threads", "0",
        "-ar", str(sample_rate),
        "-ac", str(channels),
    ]
    # DSD sources: low-pass at 40 kHz to suppress noise-shaped ultrasonic
    # energy before the rate conversion, then use the SoX resampler at high
    # precision with TPDF dither so the 24-bit PCM faithfully captures the
    # audible band without ringing artefacts at the cut-off.  Plain ffmpeg
    # ``aresample`` defaults to a fast linear-phase polyphase filter that
    # leaves audible aliasing at 88.2→96 kHz on dense material.
    #
    # Non-DSD sources: dither only on the 24→16 reduction path.  Since the
    # cache file is now 24-bit (see ``bytes_per_sample`` above) this branch
    # currently has no effect — kept here so that a future config knob that
    # lowers the target depth picks up dither automatically.
    if is_dsd_source:
        # DSD → PCM: lowpass at 40 kHz before decimation suppresses the
        # DSD modulator noise that lives in 30–90 kHz from leaking into
        # the audible band as IM distortion.  We deliberately do NOT
        # request the ``soxr`` resampler engine — many ffmpeg builds
        # (notably Homebrew's default + some Linux distro builds) ship
        # without ``--enable-libsoxr``, which makes the filter chain
        # fail with "Requested resampling engine is unavailable" and
        # the pump writes only the WAV header + silence padding.
        # ffmpeg's built-in swresample is the safe default and is
        # transparent at 24-bit output.
        #
        # Full DSD → PCM filter chain (verified 2026-05-23 on the user's
        # Setsuna Ogiso DSF whose 0:17 segment was previously a -1.0 DC
        # rail-peg the browser silenced as speaker-protection):
        #
        #   highpass=f=20  — strips DC bias the delta-sigma demodulator
        #                    leaves on certain SACD-authored DSD chunks.
        #                    Without this, segments of the source that
        #                    represent "near-silence" in DSD's bit
        #                    pattern decode to a constant -8388578 PCM
        #                    value (full negative rail), not zero.  The
        #                    OS audio driver / browser output stage
        #                    correctly identifies that as a DC offset
        #                    and mutes it for speaker protection — the
        #                    user hears the "silent gaps aligning with
        #                    the waveform's tall peaks".
        #   lowpass=f=40000 — suppresses noise-shaped ultrasonic content
        #                    above the audible band so it doesn't
        #                    intermodulate inside the encoder.
        #   volume=-6dB    — headroom for remaining transients now that
        #                    the highpass has restored proper bipolar
        #                    swing.  Without this the s24le encoder
        #                    still clips on percussion peaks.
        cmd += ["-af", "highpass=f=20,lowpass=f=40000,volume=-6dB"]
    elif bytes_per_sample == 2:
        # 24 → 16 bit reduction: ask for TPDF dither.  swresample
        # honours ``dither_method`` directly without needing soxr.
        cmd += ["-af", "aresample=dither_method=triangular_hp"]
    elif src_ext == ".flac":
        # A damaged FLAC (core/flac_damage.py): its missing stretches play as
        # silence where they are in the file, instead of the rest moving up
        # and the transcode ending early (the player then went on to the next
        # track minutes before the song's end).  A whole file is unchanged.
        from soniqboom.core import flac_damage as _flac_damage
        cmd += ["-af", _flac_damage.filters(source_duration)]
    cmd += [
        "-f", "s24le",
        "-acodec", "pcm_s24le",
        "-progress", "pipe:2",
        "pipe:1",
    ]

    # Cap the wait on the render semaphore — if the box is so overloaded
    # that all render slots have been busy for 30 s, returning 503 is far
    # kinder than parking the request forever (the client would otherwise
    # see the audio element silently stall).
    try:
        await _acquire_slot(_render_sem, 30)
    except BaseException as exc:
        # Never started (busy, or stopped while queued for a slot): its
        # header-only ``.partial`` goes too.
        with contextlib.suppress(OSError):
            wav_path.unlink()
        _TRANSCODE_PROGRESS.pop(track_id, None)
        inflight = _own_inflight(track_id)
        if inflight is not None and inflight.get("wav_path") == wav_path:
            inflight["clean_exit"] = False          # (a reader must not wait on it)
            for ev_name in ("complete_event", "data_event"):
                ev = inflight.get(ev_name)
                if ev is not None:
                    ev.set()
        if isinstance(exc, asyncio.TimeoutError):
            raise HTTPException(503, "Server busy, retry shortly")
        raise
    try:
        proc = await forksafe.spawn(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Ring buffer of the last 4 KB of stderr — when ffmpeg exits with a
        # non-zero status the operator deserves to see *why*, not just the
        # return code.  We keep only the tail to avoid pinning megabytes of
        # error spam for a misbehaving encoder.
        stderr_ring = bytearray()
        _STDERR_RING_LIMIT = 4096

        async def _consume_progress() -> None:
            assert proc.stderr is not None
            last_broadcast_sec = -1
            try:
                while True:
                    raw = await proc.stderr.readline()
                    if not raw:
                        return
                    # Buffer the raw bytes for the failure path.
                    stderr_ring.extend(raw)
                    if len(stderr_ring) > _STDERR_RING_LIMIT:
                        del stderr_ring[: len(stderr_ring) - _STDERR_RING_LIMIT]
                    line = raw.decode("ascii", "replace").strip()
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k in ("out_time_us", "out_time_ms"):
                        try:
                            sec = int(v) / 1_000_000.0
                        except ValueError:
                            continue
                        pct = max(0.0, min(99.5, sec / source_duration * 100.0))
                        elapsed = time.time() - started_at
                        eta = max(0.0, elapsed * (100.0 - pct) / pct) if pct > 1.0 else None
                        entry = _TRANSCODE_PROGRESS.get(track_id)
                        if entry is not None and not entry.get("ready"):
                            entry["percent"] = pct
                            entry["eta_seconds"] = eta
                            # WS push (throttled ~1 Hz) so the determinate bar
                            # updates without the old per-tick HTTP poll; the
                            # poll endpoint still reads the entry every tick.
                            cur_sec = int(elapsed)
                            if cur_sec != last_broadcast_sec:
                                last_broadcast_sec = cur_sec
                                try:
                                    await _broadcast_transcode_progress({
                                        "event": "transcode_progress",
                                        "track_id": track_id,
                                        "percent": pct,
                                        "eta_seconds": eta,
                                        "ready": False,
                                    })
                                except Exception:
                                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        progress_task = asyncio.create_task(_consume_progress())

        # Open the partial file in append-binary mode — the header was
        # already written by the caller, so we just glue PCM frames on
        # the end.  ``f.flush() + os.fsync()`` isn't required because
        # response readers stat() the file's apparent size, which the
        # kernel updates as soon as bytes hit the page cache.
        bytes_written = 0
        clean_exit = False
        try:
            # (The file is written on the playback threads: the cache may be
            # on a NAS data dir.)
            f = await _pb(open, str(wav_path), "ab")
            try:
                # Track bytes since the last wakeup — fire the event every
                # ≥256 KB written.  Readers ``await`` this with a short
                # timeout so they wake on real progress rather than polling
                # the file size every 80 ms.
                bytes_since_event = 0
                inflight_for_event = _own_inflight(track_id)
                while True:
                    try:
                        chunk = await proc.stdout.read(65536)
                    except asyncio.CancelledError:
                        raise
                    if not chunk:
                        break
                    await _pb_at(wav_path, _write_flush, f, chunk)
                    bytes_written += len(chunk)
                    bytes_since_event += len(chunk)
                    # ≥256 KB of fresh data → wake any growing-file readers.
                    if bytes_since_event >= 256 * 1024:
                        if inflight_for_event is None:
                            inflight_for_event = _own_inflight(track_id)
                        if inflight_for_event is not None:
                            ev = inflight_for_event.get("data_event")
                            if ev is not None:
                                ev.set()
                                ev.clear()
                        bytes_since_event = 0

                # Top up to expected_data_bytes when ffmpeg's output is a
                # few hundred bytes short of the (duration × sample_rate)
                # estimate.  Routine off-by-N samples from rounding —
                # padding here keeps the in-flight wire response from
                # tripping NS_ERROR_NET_PARTIAL_TRANSFER on Firefox.
                shortfall = expected_data_bytes - bytes_written
                if 0 < shortfall <= 1_048_576:
                    await _pb_at(wav_path, _write_flush, f, b"\x00" * shortfall)
                    bytes_written += shortfall
            finally:
                # (Never awaited: a cancelled pump still closes it.  Every
                # write above was flushed.)
                _pb_submit(f.close)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

            # Always rewrite the WAV header to match the ACTUAL bytes we
            # wrote.  The pre-computed header assumed source_duration was
            # exactly right; in practice it can drift for a host of
            # reasons (DFF metadata quirks via the iff demuxer, a stale
            # store-side duration from an older ingest, ffmpeg's decoder
            # producing fewer samples than headline duration implies, or
            # the decoder exiting on a non-fatal warning).  An advertised
            # length that exceeds the real PCM is the source of the
            # "audio cuts off, seek shows silence" symptom — the browser
            # trusts the data chunk size, the timeline shows a longer
            # track than exists, range requests past real EOF return
            # nothing, and the user hears silence.  Patching the header
            # in place after we know how many bytes really landed makes
            # the file self-consistent.
            try:
                actual_data_bytes = bytes_written
                bps = bytes_per_sample
                actual_total_samples = actual_data_bytes // (channels * bps)
                correct_header = _build_wav_header(
                    sample_rate, channels, actual_total_samples,
                )
                await _pb_at(wav_path, _write_at, wav_path, 0, correct_header)
            except OSError:
                log.warning("Could not patch WAV header on %s", wav_path)

            # Clean exit if ffmpeg returned success AND we got at least
            # ~5 s of audio.  With the header now patched, the cache file
            # is self-consistent whatever the actual length turned out to
            # be — so we no longer need the old 95 %-of-estimate gate
            # that wrongly rejected renders when the source_duration
            # estimate was a hair too generous (the common path for
            # DSD/DFF files where ffprobe duration is brittle).
            min_acceptable = 5 * sample_rate * channels * bytes_per_sample
            clean_exit = (proc.returncode == 0 and bytes_written >= min_acceptable)
            if proc.returncode is not None and proc.returncode != 0:
                # Decode the stderr ring buffer for the operator log.  Cap the
                # log payload so a flood of warnings (e.g. corrupt-frame
                # spam) can't blow up disk or journald.
                tail = bytes(stderr_ring).decode("utf-8", errors="replace").strip()
                last_line = tail.splitlines()[-1] if tail else ""
                log.error(
                    "ffmpeg pump exit=%s for %s (cmd: %s)\nstderr tail:\n%s",
                    proc.returncode, src_path, " ".join(cmd), tail[-4096:],
                )
                # Surface the failure to the caller so the foreground stream
                # path returns a clean 502 instead of silently producing an
                # incomplete cache file.
                raise HTTPException(
                    502,
                    detail=f"ffmpeg failed (exit {proc.returncode}): {last_line}",
                )
        except asyncio.CancelledError:
            clean_exit = False
            raise
        finally:
            # From here on the pump only settles its result (header patch,
            # cache promotion): no longer stoppable for another render.
            _PREEMPTIBLE.pop(_current_task_or_none(), None)
            if proc.returncode is None:
                try:
                    proc.kill()
                    try: await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except (asyncio.TimeoutError, Exception): pass
                except ProcessLookupError:
                    pass
            if not progress_task.done():
                progress_task.cancel()
                try: await progress_task
                except (asyncio.CancelledError, Exception): pass

            # Wake any reader parked on more-data BEFORE we touch the
            # progress flag — those readers don't care whether the cache
            # has been promoted yet, only that no more bytes are coming.
            inflight = _own_inflight(track_id)
            if inflight is not None:
                inflight["complete_event"].set()
                inflight["clean_exit"] = clean_exit
                ev = inflight.get("data_event")
                if ev is not None:
                    ev.set()

            # Promote the .partial to its final cache name BEFORE marking
            # the progress entry ready.  The frontend polls
            # ``/transcode-status`` and the moment it sees ``ready: True``
            # it fires ``transcode-ready`` → app.js re-fetches the
            # waveform.  Previously the rename happened AFTER ready=True,
            # so the refresh hit ``get_cached(cache_key)`` → None → fell
            # back to ``_compute_waveform(path_str)`` where ``path_str``
            # for an FTP track is ``ftp://host/scan:/relative`` — ffmpeg
            # can't decode that pseudo-URL, returned empty stdout, the
            # waveform endpoint stored all-zeros, and the next call hit
            # the (now-poisoned) waveform fast-path forever.  Doing the
            # rename first means by the time ready=True propagates, the
            # cached WAV is at the path waveform computation looks up.
            if clean_exit and on_complete is not None:
                try:
                    await on_complete(wav_path)
                except Exception:
                    log.exception("on_complete failed for in-flight WAV pump")
            elif not clean_exit:
                try: wav_path.unlink()
                except OSError: pass

            entry = _TRANSCODE_PROGRESS.get(track_id)
            if entry is not None:
                if clean_exit:
                    entry["percent"] = 100.0
                    entry["eta_seconds"] = 0.0
                    entry["ready"] = True
                    entry["finished_at"] = time.time()
                else:
                    _TRANSCODE_PROGRESS.pop(track_id, None)
                # Terminal WS push — the client no longer continuously polls,
                # so it must learn ready/error over the socket: ready → 100% +
                # transcode-ready (PERC-9 waveform refresh); failure → badge
                # torn down.  The fallback watchdog only fires when NO push
                # arrives, so this terminal is required for the pump path.
                try:
                    if clean_exit:
                        await _broadcast_transcode_progress({
                            "event": "transcode_progress", "track_id": track_id,
                            "percent": 100.0, "eta_seconds": 0.0, "ready": True,
                        })
                    else:
                        await _broadcast_transcode_progress({
                            "event": "transcode_progress", "track_id": track_id,
                            "percent": 0.0, "eta_seconds": None,
                            "ready": False, "error": True,
                        })
                except Exception:
                    pass
    finally:
        _render_sem.release()


_INFLIGHT_CACHE_CODEC = "wav"
_INFLIGHT_CACHE_MIME = "audio/wav"


def _inflight_interest_key(track_id: str) -> str:
    """The key a request or prewarm waiting for a track's in-flight pump
    declares interest on (``conversion_cache.interest``).  Per track, like
    ``_INFLIGHT_TRANSCODES``: a request at another rate attaches to the
    track's running pump and keeps it wanted."""
    return f"{track_id}::inflight-pump"


def _inflight_cache_key(track_id: str, target_rate: int | None) -> str:
    """Cache key for the adaptive in-flight WAV path.

    Pinned to ``codec="wav"`` so a future Subsonic ``?format=flac`` request
    gets its own slot and never collides with the WAV entry.  Target rate
    is part of the key so DSD-96 kHz and ALAC-source-rate cache to
    distinct files just like they did under the previous FLAC layout.
    """
    return _ck(track_id, "transcoded", subsong=0,
               codec=_INFLIGHT_CACHE_CODEC, target_rate=target_rate)


# How often a play looks again for an in-flight setup to attach to after the
# one it waited for was cancelled half-way (``_get_or_start_inflight_wav``).
_INFLIGHT_SETUP_ROUNDS = 4


async def _get_or_start_inflight_wav(
    track_id: str,
    src_path: Path,
    track,
    target_rate: int | None,
    target_channels_hint: int | None,
) -> dict:
    """Return the in-flight dict for this track, starting a new render if
    none is running.  Shared by the foreground stream path and the
    prewarm path so both populate the same cache slot.

    The caller is responsible for incrementing ``subscribers`` if it
    intends to stream the file — prewarm doesn't, foreground does.
    """
    from soniqboom.core.conversion_cache import (
        store_cached, _cache_path as _ccp,
    )

    # First critical section — claim the slot quickly.  We hold the lock
    # only long enough to either find an existing entry or insert a
    # placeholder.  All slow work (ffprobe, header write, pump_task
    # spawn) happens OUTSIDE the lock so other tracks' cold starts aren't
    # serialised behind this one's 200-500 ms ffprobe.
    for _round in range(_INFLIGHT_SETUP_ROUNDS):
        we_own_setup = False
        stopping = None              # a pump being stopped (nobody listened): its task
        async with _INFLIGHT_LOCK:
            existing = _INFLIGHT_TRANSCODES.get(track_id)
            if existing is not None and existing.get("stopped"):
                # Never attach to a pump being stopped: a fresh one replaces it
                # once it has ended (and deleted its ``.partial``).
                stopping = existing.get("pump_task")
                existing = None
            if existing is not None:
                inflight = existing
            else:
                inflight = {"setup_ready": asyncio.Event()}
                _INFLIGHT_TRANSCODES[track_id] = inflight
                we_own_setup = True
        if we_own_setup:
            break
        # Another coroutine owns the cold-start: wait for its setup.  Only a
        # fully set-up entry is ever returned — a setup that failed gives
        # every waiter its error (the same status and reason); one that was
        # cancelled half-way left nothing behind, so look again (attach to
        # the next one, or set it up here).
        ready = inflight.get("setup_ready")
        if ready is not None and not ready.is_set():
            await ready.wait()
        err = inflight.get("setup_error")
        if isinstance(err, HTTPException):
            raise HTTPException(err.status_code, err.detail, headers=err.headers)
        if err is not None and err != "cancelled":
            raise HTTPException(500, "Could not start the transcode of this track")
        if err is None and "wav_path" in inflight:
            return inflight
    else:
        raise HTTPException(503, "The transcode of this track could not be started — try again")

    setup_ready = inflight["setup_ready"]
    try:
        if stopping is not None and not stopping.done():
            # (Same ``.partial`` path: the stopped pump deletes it on its way out.)
            await asyncio.wait({stopping}, timeout=10.0)
        # Cold start — derive output params, pre-write the header,
        # spawn the pump task.  All I/O is OUTSIDE _INFLIGHT_LOCK now so
        # other tracks' cold starts don't block on this track's 200-500 ms
        # ffprobe + header write.
        #
        # ALWAYS ffprobe up front, even when track.duration looks
        # plausible.  A stale or buggy stored value (especially for DSD
        # ingested before the _extract_dsd fallback chain landed) leads
        # to a WAV header that lies about the data chunk size; the
        # browser then plays the (correctly-rendered) PCM until the
        # advertised length elapses and substitutes silence for the
        # rest, regardless of seek.  Patching the header after render
        # makes the cache file self-consistent for subsequent plays,
        # but the *first* response has already sent the wrong header.
        # Probing the source once up front (~ a few hundred ms on a
        # local file) keeps the first play honest too.
        info = await _probe_source_info(src_path)
        probed_dur = info.get("duration") if info else None
        stored_dur = float(getattr(track, "duration", 0) or 0) or None
        # Prefer the probe.  Fall back to the stored value only if the
        # probe failed outright — except for a raw Dolby / DTS / TrueHD
        # stream, whose header states no length or only a bitrate estimate
        # and whose scan measured it (``metadata._extract_surround_stream``).
        from soniqboom.core.metadata import _SURROUND_STREAM_EXTS
        if stored_dur and src_path.suffix.lower() in _SURROUND_STREAM_EXTS:
            src_dur = stored_dur
        else:
            src_dur = probed_dur or stored_dur
        src_sample_rate = info.get("sample_rate") if info else None
        src_channels = info.get("channels") if info else None
        if not src_dur or src_dur <= 0:
            # Last-ditch probe: try opening with ffmpeg in null-mux mode
            # so it walks the entire file and reports a duration.  This
            # is slow (decodes the whole stream) but recovers DSF files
            # whose container header omits or lies about duration.  We
            # bound the wait at 30 s — long enough for a full DSD walk
            # at ~160× realtime up to a 3-hour SACD, fast enough that a
            # genuinely corrupt file (TABIJI.dff in the user's library:
            # "Invalid data found when processing input") still surfaces
            # a clear error inside the request timeout.
            try:
                proc = await forksafe.spawn(
                    settings.ffmpeg_path or "ffmpeg",
                    "-hide_banner", "-loglevel", "error",
                    "-nostats",
                    "-i", str(src_path),
                    "-vn", "-f", "null", "-",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    _, stderr_bytes = await asyncio.wait_for(
                        proc.communicate(), timeout=30,
                    )
                except asyncio.TimeoutError:
                    try: proc.kill()
                    except ProcessLookupError: pass
                    stderr_bytes = b""
                # ffmpeg writes a final "size= ... time=HH:MM:SS.ms ..."
                # status line when -loglevel info, but we're at error.
                # Re-run with stats enabled if the first probe failed.
                if stderr_bytes:
                    import re as _re
                    m = _re.search(
                        rb"time=(\d+):(\d{2}):(\d{2})(?:\.(\d+))?",
                        stderr_bytes,
                    )
                    if m:
                        h, mi, s, frac = m.groups()
                        src_dur = int(h) * 3600 + int(mi) * 60 + int(s)
                        if frac:
                            src_dur += float(f"0.{frac.decode()}")
            except Exception:
                log.exception("Duration last-ditch probe failed for %s", src_path)
        # If the probe failed but ffmpeg-walk recovered a duration, use it.
        # If both failed AND ffmpeg can't open the file (corrupt source),
        # surface a 415 with the file path so the user can investigate
        # rather than seeing an opaque 500.
        if not src_dur or src_dur <= 0:
            raise HTTPException(
                415,
                f"Cannot determine duration for {Path(src_path).name} — "
                "the file may be corrupt or use an unsupported variant. "
                "Try ffmpeg on it directly to confirm.",
            )

        eff_rate = target_rate or src_sample_rate or 48000
        eff_channels = target_channels_hint or src_channels or 2

        cache_key = _inflight_cache_key(track_id, target_rate)
        final_path = _ccp(cache_key, "transcoded")
        # This pump's own placeholder (a stopped predecessor may still be
        # deleting its own): ``<key>.<id>.partial.wav`` — the ``.partial.wav``
        # suffix is what start-up sweeps, never adopts.
        partial_path = final_path.with_name(
            f"{final_path.stem}.{_uuid.uuid4().hex[:10]}.partial.wav")

        total_samples = int(round(src_dur * eff_rate))
        header_bytes = _build_wav_header(eff_rate, eff_channels, total_samples)
        await _pb_at(partial_path, _write_new, partial_path, header_bytes)
        # 3 bytes per sample (s24le) — matches _pump_pcm_to_wav's
        # bytes_per_sample.  Mismatched accounting here was the source of
        # mid-track "audio cuts off, seek to silence" symptoms when the
        # cache file was 16-bit but the header advertised 24-bit, or
        # vice versa.
        expected_size = _WAV_HEADER_LEN + total_samples * eff_channels * 3

        complete_event = asyncio.Event()
        data_event = asyncio.Event()

        async def _on_complete(wav_path: Path) -> None:
            try:
                await store_cached(cache_key, "transcoded", wav_path)
            except Exception:
                log.exception("store_cached failed for in-flight WAV %s", track_id)

        pump_task = asyncio.create_task(_pump_pcm_to_wav(
            track_id=track_id,
            src_path=src_path,
            wav_path=partial_path,
            sample_rate=eff_rate,
            channels=eff_channels,
            source_duration=src_dur,
            cache_key=cache_key,
            format_type="transcoded",
            on_complete=_on_complete,
        ))
        # Stoppable once no listener streams it and nobody waits for it (a
        # stopped pump deletes its ``.partial``; nothing is cached).
        from soniqboom.core import conversion_cache as _cc
        inflight["bodies"] = _weakref.WeakSet()   # listeners' response bodies
        inflight["listen"] = _listen_state()
        inflight["stopped"] = False

        def _bodies_open() -> bool:
            # An async generator not finished (``ag_frame`` set) is a body
            # being — or about to be — sent; one dropped unsent vanishes.
            return any(getattr(g, "ag_frame", None) is not None
                       for g in list(inflight["bodies"]))
        _register_preemptible(
            pump_task, key=cache_key, track_id=track_id, kind="transcode",
            wanted=lambda by_play=False: _cc.wanted(_inflight_interest_key(track_id),
                                                    by_play=by_play),
            listening=_bodies_open, want_key=_inflight_interest_key(track_id),
            state=inflight["listen"], on_stop=lambda: inflight.update(stopped=True))

        # Second lock — publish the fully-populated inflight dict so other
        # subscribers can start reading.  Cheap critical section: just a
        # dict.update + Event.set().
        async with _INFLIGHT_LOCK:
            inflight.update({
                "wav_path": partial_path,
                "expected_size": expected_size,
                "pump_task": pump_task,
                "complete_event": complete_event,
                "data_event": data_event,
                "sample_rate": eff_rate,
                "channels": eff_channels,
                "source_duration": src_dur,
                "started_at": time.time(),
                "subscribers": 0,
                "clean_exit": False,
            })

        def _on_pump_done(_t: asyncio.Task) -> None:
            # _INFLIGHT_TRANSCODES mutation must be serialised against
            # other coroutines reading / inserting under _INFLIGHT_LOCK.
            # Schedule the pop as a task instead of doing it lock-free in
            # the callback — the previous implementation raced against a
            # subscriber-counter increment in _serve_inflight_wav and
            # could leak inflight entries (or orphan subscribers).
            async def _cleanup() -> None:
                async with _INFLIGHT_LOCK:
                    if _INFLIGHT_TRANSCODES.get(track_id) is inflight:
                        _INFLIGHT_TRANSCODES.pop(track_id, None)
            try:
                asyncio.create_task(_cleanup())
            except RuntimeError:
                # Loop already closed (interpreter shutdown) — best
                # effort lock-free pop.
                if _INFLIGHT_TRANSCODES.get(track_id) is inflight:
                    _INFLIGHT_TRANSCODES.pop(track_id, None)
        pump_task.add_done_callback(_on_pump_done)

        setup_ready.set()
        return inflight
    except BaseException as exc:
        # Setup failed or was cancelled — clear the sentinel slot, tell the
        # waiters why (``setup_error``) and propagate.  Without this a failed
        # cold start would leave a half-populated dict in
        # _INFLIGHT_TRANSCODES that the next caller would treat as live, and
        # a cancelled one a stub every later play waited on forever.
        # Synchronous (no await: a repeated cancel can't interrupt it).
        inflight["setup_error"] = (
            exc if isinstance(exc, HTTPException)
            else "cancelled" if isinstance(exc, asyncio.CancelledError) else repr(exc))
        if _INFLIGHT_TRANSCODES.get(track_id) is inflight:
            _INFLIGHT_TRANSCODES.pop(track_id, None)
        setup_ready.set()
        raise


def _compose_backgrounds(*tasks) -> BackgroundTask | None:
    """Combine several Starlette ``BackgroundTask`` objects (None-safe) into one
    runnable that AWAITS each.

    Needed because ``BackgroundTask.__call__`` is a coroutine — calling it
    synchronously (e.g. the old ``prior_task()``) only creates an un-awaited
    coroutine, so the wrapped func never runs.  Returns the single task when
    there's only one, a wrapper ``BackgroundTask`` that awaits each (isolated, so
    one failing doesn't strand the rest) for several, or ``None`` when empty.
    """
    present = [t for t in tasks if t is not None]
    if not present:
        return None
    if len(present) == 1:
        return present[0]

    # Run each task isolated: starlette's BackgroundTasks has NO per-task
    # try/except, so a raise in one would strand the rest (e.g. the inflight
    # unpin failing would skip the zip-pin cleanup).  Awaiting each under its own
    # guard makes exactly-once cleanup independent of order or raise-safety.
    async def _run_all():
        for t in present:
            try:
                await t()
            except Exception:
                log.debug("composed background task failed", exc_info=True)

    return BackgroundTask(_run_all)


class _RenderAborted(RuntimeError):
    """A live render failed mid-stream: the growing-file body is aborted (no
    terminating chunk / short of its Content-Length), so the player gets a
    network error and asks why, instead of a normal end of track."""


class _CleanupStreamingResponse(StreamingResponse):
    """``StreamingResponse`` whose background cleanup (cache unpin, archive
    extract unpin, descriptor close) runs exactly once however the body ends
    — Starlette skips it when the body raises (``_RenderAborted``) or the
    server rejects a body short of its Content-Length."""

    async def __call__(self, scope, receive, send) -> None:
        bg, self.background = self.background, None
        cancelled = None
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A client that goes away while ``send`` is blocked (it stopped
            # reading: TCP back-pressure) cancels Starlette's sender with the
            # body generator suspended at its ``yield`` — nobody closes it, so
            # its ``finally`` (descriptor close, subscriber count, pins) ran
            # only at a later cyclic GC pass.  Close it now, shielded from a
            # repeated cancel; the cancel is passed on afterwards.
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                try:
                    await asyncio.shield(asyncio.ensure_future(aclose()))
                except asyncio.CancelledError as exc:
                    cancelled = exc
                except Exception:                       # noqa: BLE001
                    log.debug("stream body close failed", exc_info=True)
            if bg is not None:
                try:
                    await bg()
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                except Exception:
                    log.debug("stream cleanup failed", exc_info=True)
        if cancelled is not None:
            raise cancelled


async def _drop_short_flac_wav(track, src_path: Path, track_id: str,
                               target_rate: int | None) -> None:
    """Drop a cached in-flight WAV of a FLAC that is over 3 s shorter than the
    file: one made before damaged FLACs kept their gaps (core/flac_damage.py)
    squeezed the missing stretches out, so it ended early every play."""
    if Path(src_path).suffix.lower() != ".flac":
        return
    want = float(getattr(track, "duration", 0) or 0)
    if want <= 0:
        return
    from soniqboom.core import conversion_cache as _cc
    key = _inflight_cache_key(track_id, target_rate)
    cached = await _cc.get_cached(key)
    if cached is None:
        return
    got = await asyncio.to_thread(_wav_audio_seconds, cached)
    if 0 < got < want - 3:
        log.info("Dropping the cached transcode of %s: %.1f s of %.1f s (made before "
                 "damaged FLACs kept their gaps)", track_id, got, want)
        await asyncio.to_thread(_cc._purge_entry, key)


async def _serve_inflight_wav(request: Request, track, src_path: Path, track_id: str,
                              target_rate: int | None, target_channels_hint: int | None,
                              original_codec_label: str, background_task, *,
                              seek: float = 0.0) -> Response:
    """``_serve_inflight_wav_body`` — the request wanting the in-flight WAV
    until its body is registered with the pump (``_track_pump_body``)."""
    from soniqboom.core.conversion_cache import interest as _interest
    await _drop_short_flac_wav(track, src_path, track_id, target_rate)
    with _interest(_inflight_interest_key(track_id)):
        return await _serve_inflight_wav_body(
            request, track, src_path, track_id, target_rate, target_channels_hint,
            original_codec_label, background_task, seek=seek)


def _track_pump_body(inflight: dict, resp: Response) -> Response:
    """Count ``resp``'s body as a listener of the in-flight pump while it is
    unfinished (``inflight["bodies"]``; see ``_get_or_start_inflight_wav``)."""
    bodies = inflight.get("bodies")
    it = getattr(resp, "body_iterator", None)
    if bodies is not None and it is not None:
        try:
            bodies.add(it)
        except TypeError:
            pass
    st = inflight.get("listen")
    if st is not None:
        _note_listener(st)
    return resp


async def _serve_inflight_wav_body(
    request: Request,
    track,
    src_path: Path,
    track_id: str,
    target_rate: int | None,
    target_channels_hint: int | None,
    original_codec_label: str,
    background_task,
    *,
    seek: float = 0.0,
) -> Response:
    """Adaptive cold-start dispatcher.

    States, in priority order:
      1. Cache hit         → serve final WAV with Range. Zero penalty.
      2. In-flight attach  → growing-file Range response against the
                              partial WAV that an earlier subscriber or
                              the prewarm path is already producing.
      3. Cold start        → kick off a new render via _get_or_start_inflight_wav
                              then attach as state 2.

    ``seek`` > 0 (a Subsonic time offset) serves the WAV from that point on
    under a header sized to the rest: from the cached file (O(1)), or — while
    it is still rendering — streamed from the growing file.
    """
    from soniqboom.core.conversion_cache import get_cached, PinHold

    cache_key = _inflight_cache_key(track_id, target_rate)

    # Build a unpin-on-response-close background task that composes with
    # any existing cleanup the caller passed in.  Pinning at response
    # start + unpinning when the response closes is what makes the
    # conversion-cache's refcounted pin model actually work — without
    # the matching unpin every play permanently anchored its cache entry
    # and LRU eviction silently became a no-op (R2/R3 finding).
    def _make_unpin_task(prior_task, hold):
        # Compose the inflight-cache unpin AND the caller's zip-extract cleanup
        # (``prior_task``, e.g. the zip-pin _bg) so BOTH run, awaited, on response
        # close.  The old ``prior_task()`` ran a BackgroundTask synchronously,
        # which only made an un-awaited coroutine — so the zip pin leaked.
        return _compose_backgrounds(BackgroundTask(hold.release), prior_task)

    # Every pin below is a ``PinHold`` taken right before the response that
    # releases it is built: an error or a cancel on the way releases it at
    # once (``with``), the response's own cleanup (body ``finally`` and
    # background, whichever runs) otherwise — once.
    cached_path = await get_cached(cache_key)
    if cached_path is not None:
        with PinHold(cache_key) as hold:
            _hit_headers = {"X-Transcoded": "1", "X-Original-Codec": original_codec_label,
                            "X-Target-Codec": _INFLIGHT_CACHE_CODEC, "X-Cache": "hit"}
            if seek > 0:
                return await _wav_offset_response(
                    request, cached_path, seek, _hit_headers,
                    _make_unpin_task(background_task, hold))
            return await _range_file_response(
                request, cached_path, media_type=_INFLIGHT_CACHE_MIME,
                headers=_hit_headers,
                background=_make_unpin_task(background_task, hold),
            )

    inflight = await _get_or_start_inflight_wav(
        track_id=track_id, src_path=src_path, track=track,
        target_rate=target_rate, target_channels_hint=target_channels_hint,
    )
    # Track foreground subscribers only — the prewarm path attaches but
    # doesn't count, so this header reflects "active listeners".  Dropped
    # once by the response (``_once_drop_subscriber``), or here on an error.
    inflight["subscribers"] = inflight.get("subscribers", 0) + 1
    sub = _SubscriberHold(inflight)
    try:
        with PinHold(cache_key) as hold:
            return await _serve_inflight_attached(
                request, inflight, hold, sub, cache_key=cache_key,
                original_codec_label=original_codec_label,
                background_task=background_task, seek=seek)
    except BaseException:
        sub.release()
        raise


class _SubscriberHold:
    """One counted subscriber of an in-flight / live entry, dropped exactly
    once (``_drop_inflight_subscriber``) by whichever cleanup runs first."""

    __slots__ = ("_inflight", "_done")

    def __init__(self, inflight: dict) -> None:
        self._inflight = inflight
        self._done = False

    def release(self) -> None:
        if self._done:
            return
        self._done = True
        _drop_inflight_subscriber(self._inflight)


async def _serve_inflight_attached(request: Request, inflight: dict, hold, sub, *,
                                   cache_key: str, original_codec_label: str,
                                   background_task, seek: float) -> Response:
    """The answer from the in-flight entry ``inflight`` (counted subscriber
    ``sub``, pin ``hold`` — both handed to the response)."""
    headers = {
        "X-Transcoded": "1",
        "X-Original-Codec": original_codec_label,
        "X-Target-Codec": _INFLIGHT_CACHE_CODEC,
        "X-Cache": "miss-inflight",
        "X-Inflight-Subscribers": str(inflight["subscribers"]),
    }
    if original_codec_label == "dsd":
        headers["X-DSD-Output-Rate"] = str(inflight["sample_rate"])

    # ── PERC-9: hybrid chunked first-play vs Range path ───────────────
    # The chunked path is gated on (a) the request being an initial
    # open-ended GET and (b) the request coming from our own web UI
    # (identified by the session cookie).  Why scope it?
    #
    #   • Subsonic clients (Amperfy, DSub, Symfonium, play:Sub) flow
    #     through this same _serve_inflight_wav via subsonic.py
    #     forwarding to stream_track.  Many of them require
    #     ``Content-Length`` for their seek bar + offline-download UI,
    #     and some choke on chunked transfer-encoding.  Keeping their
    #     responses on the Range path means: byte-accurate Content-
    #     Length, no Subsonic regression.
    #
    #   • DLNA renderers (LG WebOS TV, Sonos S2, strict Samsung) that
    #     pull a DSD through /cast/{token}/ also reach stream_track →
    #     _serve_inflight_wav for the inflight-WAV format.  DLNA
    #     Networked Device Guidelines §7.4 explicitly call out
    #     Content-Length as required for certain transferMode values.
    #     Chunked would silently break Sonos.
    #
    # Detection: the SoniqBoom browser UI authenticates via the
    # ``sb_session`` cookie.  Subsonic clients authenticate via
    # ``?u=&p=`` (or ``?u=&s=&t=``), no cookie.  DLNA cast tokens
    # authenticate via the path-embedded JWT, no cookie either.  So a
    # session-cookie presence is the cleanest signal for "this is our
    # web UI" without an explicit User-Agent sniff.
    if seek > 0:
        # Time-offset start into the still-rendering WAV: a header sized to
        # the rest of the track, then the growing file from that frame.
        _block = inflight["channels"] * 3               # s24le frames
        _frames = max(0, (inflight["expected_size"] - _WAV_HEADER_LEN) // _block)
        _skip = min(_frames, int(round(seek * inflight["sample_rate"])))
        headers["X-Time-Offset"] = f"{_skip / inflight['sample_rate']:.3f}"
        return _track_pump_body(inflight, await _chunked_growing_file_response(
            request, inflight["wav_path"], inflight["expected_size"],
            inflight["complete_event"], media_type=_INFLIGHT_CACHE_MIME,
            headers=headers, data_event=inflight.get("data_event"),
            inflight=inflight, unpin_key=hold, subscriber=sub,
            background_task=background_task,
            head=_build_wav_header(inflight["sample_rate"], inflight["channels"],
                                   _frames - _skip),
            data_start=_WAV_HEADER_LEN + _skip * _block,
        ))

    is_web_ui = bool(request.cookies.get("sb_session"))
    range_hdr = (request.headers.get("range") or "").strip()
    # Only an open-ended first request streams chunked.  A header probe
    # (WebKit's ``bytes=0-1``, ``bytes=0-0``) gets its exact bytes as a 206
    # against the known final size below — never the whole growing file.
    is_initial_get = not range_hdr or range_hdr == "bytes=0-"
    if is_web_ui and is_initial_get:
        return _track_pump_body(inflight, await _chunked_growing_file_response(
            request,
            inflight["wav_path"],
            inflight["expected_size"],
            inflight["complete_event"],
            media_type=_INFLIGHT_CACHE_MIME,
            headers=headers,
            data_event=inflight.get("data_event"),
            inflight=inflight,
            unpin_key=hold, subscriber=sub,
            background_task=background_task,
        ))
    return _track_pump_body(inflight, await _growing_file_range_response(
        request,
        inflight["wav_path"],
        inflight["expected_size"],
        inflight["complete_event"],
        media_type=_INFLIGHT_CACHE_MIME,
        headers=headers,
        data_event=inflight.get("data_event"),
        inflight=inflight,
        unpin_key=hold, subscriber=sub,
        background_task=background_task,
    ))


class _FdHandle:
    """An already-open read descriptor handed to a streaming responder.

    Opening the growing file BEFORE the response is returned closes the
    window in which a short render finishes and ``store_cached`` moves the
    temp away (the responder's own lazy open then failed and the client got
    an empty 200).  An open descriptor keeps the inode readable through
    ``os.replace`` / ``shutil.move`` and later LRU unlinks.  ``close`` is
    idempotent: the generator's ``finally``, the response's background task
    and (for a response whose body never started) garbage collection all
    call it, whichever comes first wins.

    ``pread`` / ``fstat`` run on the playback pool, with a turn on ``mount``
    (``playback_io.mount_key`` of the file, when the opener gave it — a
    temp file's handle shares the default turn).  A request cancelled while a
    read runs leaves that read running in its thread; ``close`` then closes
    the descriptor once the read has returned (never under it).  ``close``
    never blocks and never awaits: the ``os.close`` itself runs on the
    playback close threads (a close on a network mount is a round trip), so
    a cancelled body can't cancel it and the loop never waits for it.  It may
    be called from any thread (Starlette runs a plain-function background
    task in a worker): ``on_closing`` runs at once, in that thread, before
    the descriptor reads as closed; ``on_close`` then runs on the loop that
    made the handle — each exactly once."""

    __slots__ = ("fd", "_rd", "_on_close", "_on_closing", "_mount", "_lock", "_loop",
                 "__weakref__")

    def __init__(self, fd: int, on_close=None, *, mount: str = "", on_closing=None) -> None:
        self.fd = fd
        self._rd = None            # the read in flight (concurrent.futures.Future)
        self._on_close = on_close  # called once, at the close, on ``_loop``
        self._on_closing = on_closing  # called once, at the close, in any thread
        self._mount = mount
        self._lock = threading.Lock()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    async def _job(self, fn, *args):
        release = await _playback_io.turn(self._mount)
        try:
            with self._lock:             # (a close from another thread sees this read)
                fd = self.fd
                if fd < 0:
                    raise OSError(9, "read from a closed descriptor")
                rd = _pb_submit(fn, fd, *args)
                self._rd = rd
        except BaseException:
            release()
            raise
        _playback_io.hold_until_done(rd, release)
        return await asyncio.wrap_future(rd)

    async def pread(self, n: int, pos: int) -> bytes:
        return await self._job(os.pread, n, pos)

    async def fstat(self) -> os.stat_result:
        return await self._job(os.fstat)

    def close(self) -> None:
        with self._lock:
            if self.fd >= 0 and self._on_closing is not None:
                pre, self._on_closing = self._on_closing, None
                try:
                    pre()
                except Exception:                       # noqa: BLE001
                    pass
            fd, self.fd = self.fd, -1
            cb, self._on_close = self._on_close, None
            rd, self._rd = self._rd, None
        if fd < 0:
            return
        if cb is not None:
            loop = self._loop
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            try:
                if loop is None or running is loop or loop.is_closed():
                    cb()
                else:
                    loop.call_soon_threadsafe(cb)
            except Exception:                           # noqa: BLE001
                pass
        if rd is not None and not rd.done():
            rd.add_done_callback(lambda _f, fd=fd: _close_fd_quiet(fd))
        else:
            _close_fd_detached(fd)

    def __del__(self):
        self.close()


def _drop_inflight_subscriber(inflight: dict) -> None:
    """One listener of an in-flight / live file stopped reading (event loop)."""
    inflight["subscribers"] = max(0, inflight.get("subscribers", 1) - 1)
    st = inflight.get("listen")
    if st is not None:
        _note_listener_gone(st)


def _accel_off(headers: dict) -> dict:
    """Ask a reverse proxy (nginx) not to buffer a response that is still
    being produced — without it the listener hears nothing until nginx's
    buffers fill.  Merged into the caller's headers."""
    headers.setdefault("X-Accel-Buffering", "no")
    return headers


def _pin_releaser(unpin_key):
    """A once-only release of ``unpin_key`` — a cache key (unpinned) or a
    ``conversion_cache.PinHold`` (released); a no-op for None."""
    if unpin_key is None:
        return lambda: None
    from soniqboom.core.conversion_cache import PinHold
    if isinstance(unpin_key, PinHold):
        return unpin_key.release
    done = [False]
    lock = threading.Lock()

    def _release() -> None:
        with lock:
            if done[0]:
                return
            done[0] = True
        try:
            from soniqboom.core.conversion_cache import unpin
            unpin(unpin_key)
        except Exception:                               # noqa: BLE001
            pass
    return _release


def _subscriber_dropper(inflight: "dict | None", subscriber: "_SubscriberHold | None"):
    """A once-only drop of a response's subscriber: ``subscriber`` (counted
    by the caller), else one of ``inflight``'s; a no-op without either.
    Runs on the event loop (a background task of a function runs in a
    worker thread: it hands the drop to the loop)."""
    if subscriber is None and inflight is None:
        return lambda: None
    sub = subscriber if subscriber is not None else _SubscriberHold(inflight)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def _drop() -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or running is loop or loop.is_closed():
            sub.release()
        else:
            loop.call_soon_threadsafe(sub.release)
    return _drop


async def _chunked_growing_file_response(
    request: Request,
    file_path: Path,
    expected_size: int,
    complete_event: asyncio.Event,
    media_type: str,
    headers: dict[str, str] | None = None,
    data_event: asyncio.Event | None = None,
    inflight: dict | None = None,
    unpin_key: str | None = None,
    background_task=None,
    *,
    fd: "_FdHandle | None" = None,
    head: bytes | None = None,
    data_start: int = 0,
    subscriber: "_SubscriberHold | None" = None,
) -> Response:
    """Serve a growing inflight WAV via chunked transfer-encoding.

    Differs from ``_growing_file_range_response``:

      • No ``Content-Length`` → ``Transfer-Encoding: chunked`` implied
        by Starlette.  Browsers don't gate on HAVE_FUTURE_DATA at all;
        playback starts as soon as the WAV header is read and the
        first PCM chunk arrives.
      • Starts from offset 0 — or, with ``head``, sends ``head`` (a WAV
        header built by the caller) and then the file from ``data_start``
        (a time-offset start into a growing render).  This is the "first
        play, cold cache" path — subsequent Range requests from the same
        browser (seeks, prefetches) are routed to the Range-served path
        which DOES handle byte ranges.
      • Reads via ``os.pread`` so this response and any concurrent
        Range readers don't fight over a shared file offset.

    ``expected_size`` is the file's final size; ``<= 0`` means unknown (the
    body simply ends with the render, never padded).  ``fd`` is an already
    open descriptor for ``file_path`` the response takes ownership of.
    ``unpin_key``: a cache key — or a ``conversion_cache.PinHold`` — whose
    pin the response releases; ``subscriber``: the counted subscriber of
    ``inflight`` it drops (else it drops one of ``inflight``'s itself).
    Both, and ``fd``, are released once, by the body's end or — a body cut
    off before it ran — the response's cleanup.

    The trade-off is no seeking during this single response — but the
    moment the file is promoted to the conversion cache (post-pump
    completion), the next request goes to the cache-hit fast path
    with full Range support.
    """
    extra = _accel_off(dict(headers or {}))
    # KEEP Accept-Ranges: bytes even though THIS response is chunked.
    # The header signals to the browser "the resource supports byte
    # ranges" — it doesn't claim THIS specific response does.  When the
    # user seeks, the browser tears down the chunked connection and
    # issues a new GET with a Range header; the dispatcher routes that
    # to ``_growing_file_range_response`` (against the still-growing
    # partial WAV) or the cache-hit fast path if the transcode has
    # finished.  Without this header, Chrome / Safari permanently
    # disable seeking on the resource because the FIRST response said
    # it wasn't seekable — even after the cache populates, the audio
    # element refuses to issue further range requests for that URL.
    # (Verified 2026-05-23 against the user's DSD playback regression.)
    # Not while the length is unknown: a range of such a render is answered
    # only once it is complete (``_serve_live_body``), and a browser told
    # "bytes" counts on getting one at once.  Firefox closes the connection
    # when it has buffered enough (after the first 128 KB of a start) and asks
    # for the rest with ``bytes=N-``: the tune stopped at 0.74 s until its
    # render was done.  With "none" it keeps the connection and reads on; the
    # player moves to the finished file under another URL, which seeks.
    extra["Accept-Ranges"] = "bytes" if expected_size > 0 else "none"
    extra["X-Stream-Mode"] = "chunked-inflight"

    _release_pin_once = _pin_releaser(unpin_key)
    _drop_sub_once = _subscriber_dropper(inflight, subscriber)

    async def _stream_pcm():
        handle = fd
        try:
            if handle is None:
                try:
                    handle = await _open_fd_handle(file_path)
                except OSError as exc:
                    log.warning("chunked-inflight: open failed for %s: %s",
                                file_path, exc)
                    return
            async with contextlib.aclosing(_stream_pcm_from(handle)) as body:
                async for chunk in body:
                    yield chunk
        finally:
            if handle is not None:
                handle.close()
            # Decrement subscriber counter symmetrically with the
            # Range-served path; the pump_task's own cleanup handles
            # the inflight dict eviction.  Synchronous (one step of the
            # loop — no lock, nothing a repeated cancel can interrupt).
            _drop_sub_once()
            _release_pin_once()

    async def _stream_pcm_from(handle):
        pos = 0
        # With a caller-built header the body must match what it declares:
        # never send bytes past the promised end (a render may overshoot it).
        limit = expected_size if (head is not None and expected_size > 0) else None
        if head is not None:
            yield head
            pos = max(0, int(data_start))
        while True:
            if limit is not None and pos >= limit:
                return
            # Read whatever is currently available.  pread doesn't
            # advance a shared offset, so concurrent Range readers
            # against the same fd-target don't interfere.
            try:
                chunk = await handle.pread(
                    _RANGE_STREAMING_CHUNK if limit is None
                    else min(_RANGE_STREAMING_CHUNK, limit - pos), pos,
                )
            except OSError as exc:
                log.warning("chunked-inflight: pread failed at %d: %s",
                            pos, exc)
                break
            if chunk:
                yield chunk
                pos += len(chunk)
                continue
            # No new bytes — either ffmpeg is still writing or it's done.
            if complete_event.is_set():
                # A render that FAILED must not turn into minutes of
                # silence (uade live renders opt in via this flag; the
                # ffmpeg pump keeps its rounding-gap padding).
                no_pad = inflight is not None and inflight.get("no_pad_on_failure")
                if no_pad and inflight.get("clean_exit") is False:
                    # Abort, don't end: a normal end would play the
                    # fragment as the whole track and move on silently.
                    log.warning("chunked-inflight: render failed at %d bytes, "
                                "aborting stream", pos)
                    raise _RenderAborted(f"render failed after {pos} bytes")
                # ffmpeg has finished.  If we've sent everything, exit
                # (a length that was never known is never padded).
                # If ffmpeg under-wrote vs the WAV header's stated
                # data-chunk size (rounding on DSF duration), pad
                # with silence so the browser's WAV duration check
                # doesn't trip NS_ERROR_NET_PARTIAL_TRANSFER on
                # Firefox or a silent cut-off on Chrome.
                if expected_size <= 0 or pos >= expected_size:
                    return
                # uade renders align to the promised length themselves
                # when they land within a second of it; a bigger gap
                # means the promised length was wrong — end the body
                # rather than append that much silence.
                if no_pad and expected_size - pos > inflight.get("bytes_per_sec",
                                                                 _UADE_BYTES_PER_SEC):
                    return
                pad_left = expected_size - pos
                while pad_left > 0:
                    n = min(_RANGE_STREAMING_CHUNK, pad_left)
                    yield b"\x00" * n
                    pad_left -= n
                return
            # Wait for the pump to signal new data (or short-poll
            # if the inflight wiring didn't expose data_event).
            if data_event is not None:
                try:
                    await asyncio.wait_for(
                        data_event.wait(),
                        timeout=_GROWING_READ_TIMEOUT,
                    )
                    data_event.clear()
                except asyncio.TimeoutError:
                    # No data in 60 s — assume the pump is stuck.
                    log.warning(
                        "chunked-inflight: no data in %ds, ending stream at %d",
                        int(_GROWING_READ_TIMEOUT), pos,
                    )
                    break
            else:
                await asyncio.sleep(_GROWING_POLL_INTERVAL)

    return _CleanupStreamingResponse(
        _stream_pcm(),
        status_code=200,
        media_type=media_type,
        headers=extra,
        # The body's ``finally`` releases the pin, the subscriber and the
        # descriptor; so does this (once each), should the body have been
        # cut off before it ran — plus the caller's zip-extract pin.
        background=_compose_backgrounds(
            BackgroundTask(fd.close) if fd is not None else None,
            BackgroundTask(_drop_sub_once), BackgroundTask(_release_pin_once),
            background_task),
    )


async def _growing_file_range_response(
    request: Request,
    file_path: Path,
    expected_size: int,
    complete_event: asyncio.Event,
    media_type: str,
    headers: dict[str, str] | None = None,
    data_event: asyncio.Event | None = None,
    inflight: dict | None = None,
    unpin_key: str | None = None,
    background_task=None,
    *,
    fd: "_FdHandle | None" = None,
    subscriber: "_SubscriberHold | None" = None,
) -> Response:
    """Serve a file that's still being written.

    ``expected_size`` is the FINAL size — known up front because the WAV
    header carries duration × byte-rate.  Range requests against bytes
    that haven't been written yet wait on ``data_event`` (fired by the
    pump every ≥256 KB written) with a short timeout — wake-on-progress
    instead of the 80 ms poll loop that pre-dated this change.

    Crucially: ``Content-Length`` is the final expected size, not the
    current size.  Browsers compute ``audio.duration`` and the seek
    range from this value — getting it right is what makes the timeline
    correct from the very first byte of header.

    ``fd``: an already open descriptor for ``file_path`` (see ``_FdHandle``)
    the response takes ownership of; otherwise the path is opened lazily.

    A single ``Range`` is answered as ``_parse_audio_range`` reads it against
    the final size — a suffix range (``bytes=-N``) is the last N bytes, a
    start past the end is a 416.  A live render (``no_pad_on_failure``) is
    never padded with more than a second of silence: a body more than that
    short of its length ends short instead (its promised length was wrong,
    or the render stopped).
    """
    extra = _accel_off(dict(headers or {}))
    extra["Accept-Ranges"] = "bytes"

    # Symmetric with whoever counted this response as a subscriber / took
    # the pin (``unpin_key``: a key or a ``PinHold``): each released once,
    # by the body's end or the response's cleanup, whichever runs first.
    _drop_sub_once = _subscriber_dropper(inflight, subscriber)

    async def _drop_subscriber():
        _drop_sub_once()

    _release_pin_once = _pin_releaser(unpin_key)
    bg = BackgroundTask(_release_pin_once) if unpin_key is not None else None

    rng = _request_audio_range(request, expected_size)
    if rng is None:
        extra["Content-Range"] = f"bytes */{expected_size}"
        return Response(
            status_code=416, media_type=media_type, headers=extra,
            background=_compose_backgrounds(
                bg, BackgroundTask(fd.close) if fd is not None else None,
                BackgroundTask(_drop_subscriber), background_task))
    start, end_excl, is_range = rng
    end = end_excl - 1
    if is_range:
        status_code = 206
        extra["Content-Range"] = f"bytes {start}-{end}/{expected_size}"
    else:
        status_code = 200
    length = end - start + 1
    extra["Content-Length"] = str(length)

    # Generate silent PCM padding lazily in 64 KB chunks — used when
    # ffmpeg's output undershoots the expected_size we promised in
    # Content-Length.  Routine off-by-N samples from duration-vs-actual
    # rounding would otherwise truncate the response and trip
    # NS_ERROR_NET_PARTIAL_TRANSFER on Firefox (silent cut-off on Chrome).
    _SILENT_CHUNK = b"\x00" * 65536

    async def _yield_silent_padding(pos: int, end: int):
        if inflight is not None and inflight.get("never_pad"):
            return      # compressed audio (a remote file): end short, never zeros
        if (inflight is not None and inflight.get("no_pad_on_failure")
                and end - pos + 1 > inflight.get("bytes_per_sec", _UADE_BYTES_PER_SEC)):
            # A live render more than a second short of what was promised:
            # end short (see the docstring), never seconds of silence.
            log.info("growing file: render ended %d bytes short of its promised "
                     "length — ending the body short", end - pos + 1)
            return
        remaining = end - pos + 1
        while remaining > 0:
            sz = min(len(_SILENT_CHUNK), remaining)
            yield _SILENT_CHUNK if sz == len(_SILENT_CHUNK) else _SILENT_CHUNK[:sz]
            remaining -= sz

    async def _yield_growing_range():
        pos = start
        handle = fd
        try:
            # One descriptor for the whole response, sized with ``fstat`` —
            # NOT a stat of ``file_path``: when the pump's on_complete runs
            # ``store_cached`` does ``os.replace(partial, final)``, which
            # removes the file at ``file_path`` from the namespace.  The
            # inode is still alive (our descriptor holds it) and reads /
            # fstat go on working; a path stat failed there and padded the
            # rest with silence ("audio plays for ~the browser's
            # buffer-ahead window then goes silent").  Every read and fstat
            # runs on the playback pool, never on the loop.
            if handle is None:
                handle = await _open_fd_handle(file_path)

            async def _size() -> "int | None":
                try:
                    return (await handle.fstat()).st_size
                except OSError:
                    return None
            while pos <= end:
                current_size = await _size()
                if current_size is None:
                    async for buf in _yield_silent_padding(pos, end):
                        yield buf
                    return
                available_end = min(current_size, end + 1)
                if pos < available_end:
                    to_read = min(_RANGE_STREAMING_CHUNK, available_end - pos)
                    chunk = await handle.pread(to_read, pos)
                    if not chunk:
                        async for buf in _yield_silent_padding(pos, end):
                            yield buf
                        return
                    yield chunk
                    pos += len(chunk)
                    continue

                # Pending: bytes for ``pos`` haven't been written.
                if complete_event.is_set():
                    if (inflight is not None and inflight.get("no_pad_on_failure")
                            and inflight.get("clean_exit") is False):
                        return
                    # The writer has exited.  Any shortfall here is the
                    # expected duration-vs-actual rounding gap — pad to
                    # satisfy Content-Length so Firefox doesn't raise
                    # NS_ERROR_NET_PARTIAL_TRANSFER.
                    async for buf in _yield_silent_padding(pos, end):
                        yield buf
                    return

                deadline = time.time() + _GROWING_READ_TIMEOUT
                while pos >= available_end:
                    # Event-driven wake: wait for the writer to signal fresh
                    # data (≥256 KB since last wake) OR for the poll-interval
                    # safety timeout in case the event was missed.
                    if data_event is not None:
                        try:
                            await asyncio.wait_for(data_event.wait(), timeout=0.2)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(_GROWING_POLL_INTERVAL)
                    if complete_event.is_set():
                        break
                    if time.time() > deadline:
                        cur = await _size()
                        log.warning(
                            "Growing-file response timed out waiting "
                            "for bytes >= %d (file size = %s, expected %d)",
                            pos, cur if cur is not None else -1, expected_size,
                        )
                        async for buf in _yield_silent_padding(pos, end):
                            yield buf
                        return
                    current_size = await _size()
                    if current_size is None:
                        async for buf in _yield_silent_padding(pos, end):
                            yield buf
                        return
                    available_end = min(current_size, end + 1)
        finally:
            if handle is not None:
                handle.close()
            # Decrement subscriber count on response end (success, error,
            # or client disconnect).  The X-Inflight-Subscribers header
            # was set at response start so its value stays informational,
            # but the internal counter now stays accurate across the
            # full subscriber lifecycle.
            await _drop_subscriber()

    # The unpin (``bg``, above) runs as a BackgroundTask so the cache entry's
    # refcount drops as soon as the client closes the response — without this
    # every play would permanently anchor its cache entry and LRU eviction
    # would silently stop working (R2/R3 finding).
    return _CleanupStreamingResponse(
        _yield_growing_range(),
        status_code=status_code,
        media_type=media_type,
        headers=extra,
        # Run BOTH the inflight-cache unpin and the caller's zip-extract cleanup
        # (background_task) when the response closes — each awaited + isolated.
        background=_compose_backgrounds(
            bg, BackgroundTask(fd.close) if fd is not None else None,
            BackgroundTask(_drop_subscriber), background_task),
    )


# ── Transcode progress tracking ──────────────────────────────────────────────
# Indexed by track_id (not the cache key) so the frontend can poll without
# knowing the codec/sample-rate the server picked.  Cache invariants
# (per-key lock in conversion_cache + render semaphore here) guarantee at
# most one transcode runs per track at a time, so track_id is unambiguous.
#
# Each entry carries percent (0..100), eta_seconds (float | None), the
# wall-clock start time, the source duration, and ``ready`` (true once
# ffmpeg exits cleanly).  Stale entries get pruned on read so the dict
# stays bounded by "tracks currently transcoding".
_TRANSCODE_PROGRESS: dict[str, dict] = {}
_TRANSCODE_PROGRESS_TTL = 60.0   # seconds an entry survives after "ready"


def _prune_transcode_progress(now: float | None = None) -> None:
    """Drop progress entries older than TTL.  Cheap O(N) sweep; N is bounded
    by ``_RENDER_SLOTS`` × a small fan-out so we never need a heap."""
    now = now or time.time()
    stale = [
        k for k, v in _TRANSCODE_PROGRESS.items()
        if v.get("ready") and (now - v.get("finished_at", now)) > _TRANSCODE_PROGRESS_TTL
    ]
    for k in stale:
        _TRANSCODE_PROGRESS.pop(k, None)


async def _broadcast_transcode_progress(payload: dict) -> None:
    """Push a ``transcode_progress`` event to the library WebSocket fan-out.

    The WS connection manager and its ``_broadcast`` coroutine live in
    :mod:`soniqboom.api.library`.  We import it **lazily, inside this
    function body** rather than at module top so the two modules can keep
    importing each other without a load-order cycle (library.py imports
    stream-side state on connect; stream.py emits via library here).

    Best-effort: a failure to reach the WS layer (e.g. library not yet
    imported, no clients) must never break or stall the transcode itself.
    """
    try:
        from soniqboom.api.library import _broadcast
    except Exception as exc:  # pragma: no cover — import wiring only
        log.debug("transcode_progress broadcast import failed: %s", exc)
        return
    try:
        await _broadcast(payload)
    except Exception as exc:  # pragma: no cover — WS fan-out is best-effort
        log.debug("transcode_progress broadcast failed: %s", exc)


async def _probe_source_duration(path: Path) -> float | None:
    """Cheap ffprobe call for source duration (seconds), or None on failure.

    Bounded at 10 s — slow SMB shares occasionally hang ffprobe forever.
    Result feeds the determinate progress UI; on None, the badge stays
    indeterminate (legacy behaviour) — graceful degradation.
    """
    info = await _probe_source_info(path)
    return info.get("duration") if info else None


async def _probe_source_info(path: Path) -> dict | None:
    """Pull duration + sample_rate + channels in one ffprobe roundtrip.

    Returns ``{"duration": float, "sample_rate": int, "channels": int}``
    — without ``duration`` when the stream states none (a raw TrueHD / MLP
    stream: the caller then uses the scanned length) — or None on failure.
    Used by the in-flight WAV-cache path to size
    the response Content-Length exactly — no estimation — so the
    audio element can compute ``duration`` and serve Range requests
    against arbitrary positions from the moment the header is read.
    """
    bin_ = settings.ffmpeg_path
    probe = (str(Path(bin_).parent / "ffprobe") if bin_ else "ffprobe")
    if bin_ and not Path(probe).exists():
        probe = "ffprobe"
    try:
        proc = await forksafe.spawn(
            probe, "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=sample_rate,channels:format=duration",
            "-of", "default=noprint_wrappers=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return None
        out = stdout.decode("ascii", "replace")
        info: dict = {}
        for line in out.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == "duration" and v and v != "N/A":
                try: info["duration"] = float(v)
                except ValueError: pass
            elif k == "sample_rate" and v and v != "N/A":
                try: info["sample_rate"] = int(v)
                except ValueError: pass
            elif k == "channels" and v and v != "N/A":
                try: info["channels"] = int(v)
                except ValueError: pass
        return info or None
    except Exception:
        return None


async def _render_to_transcoded_flac(
    path: Path, target_rate: int | None = None,
    codec: str | None = None, bitrate_kbps: int | None = None,
    progress_key: str | None = None,
    source_duration: float | None = None,
    gain: float = 1.0,
    width: int = 100,
) -> Path:
    """Run ffmpeg to produce a cached transcode for non-native sources.

    Writes to a real file so the result can be range-served, prewarmed by
    the N+1/N+2 path, and replayed without re-running ffmpeg.  Caller
    (``get_or_render``) handles the cache placement.

    ``codec`` overrides ``settings.transcode_format`` (used by the
    OpenSubsonic transcoding extension — client asks for mp3 instead
    of flac, etc.).  ``bitrate_kbps`` caps the output bitrate for
    lossy codecs.  ``target_rate`` sets the output sample rate.  ``gain``
    (< 1): an overloaded render's ``render_gain``.  ``width``: a retro
    tune's stereo width for a non-web client, percent
    (``render_options.ffmpeg_width_filter``; 100 = as rendered).

    ``progress_key`` and ``source_duration`` together enable live
    progress reporting — ffmpeg's ``-progress pipe:1`` output is parsed
    into ``_TRANSCODE_PROGRESS`` so the UI can surface a determinate
    progress bar with ETA instead of an opaque spinner.  PhD-UX rationale
    (Hofman 2009; Card 1983; Nielsen): an indeterminate wait > 3 s
    *increases* perceived wait; a determinate one with a visible ETA
    consistently reads as faster than even no indicator at all.
    """
    fmt   = (codec or settings.transcode_format).lower()
    if fmt not in TRANSCODE_MIME:
        fmt = settings.transcode_format
    # Codec, rate clamp, bitrate, the DSD filter chain and FLAC level — the
    # same arguments the live time-offset pipe uses (``_ffmpeg_encode_args``).
    # Built before the temp exists, so a cancel here can't leak one.
    enc_args = _render_options.width_af_args(_gain_args(await _ffmpeg_encode_args(
        fmt, bitrate_kbps=bitrate_kbps, target_rate=target_rate,
        src_is_dsd=path.suffix.lower() in _DSD_EXTS, label=path.name), gain), width)
    tmp_out = tempfile.NamedTemporaryFile(dir=_rtmp(), suffix=f".{fmt}", delete=False)
    tmp_out.close()
    out = Path(tmp_out.name)

    cmd = [settings.ffmpeg_path or "ffmpeg",
           "-hide_banner", "-loglevel", "error",
           "-nostats",
           "-y",
           "-i", str(path),
           # -threads 0 → ffmpeg picks max-useful (typically cpu_count).
           # The FLAC encoder used to run single-threaded with the old
           # default, leaving most of the box idle during a render.
           "-threads", "0",
           "-vn"]

    cmd += enc_args
    if progress_key and source_duration:
        cmd += ["-progress", "pipe:1"]
    cmd += ["-f", fmt, str(out)]

    # Derive timeout from source duration when possible.  The size proxy
    # used here previously was wildly inaccurate for high-compression
    # codecs (a 4 MB Opus track might be 60 minutes long).  Source
    # duration ÷ realtime gives a far more honest worst-case wait.
    # Fall back to a generous size estimate only when the probe failed.
    if source_duration and source_duration > 0:
        timeout_s = min(3600, max(180, int(source_duration * 3)))
    else:
        timeout_s = 180
        try:
            st = await asyncio.to_thread(Path(path).stat)
            approx_secs = max(60, int(st.st_size / 32_000))
            timeout_s = min(3600, max(180, approx_secs * 2))
        except (OSError, AttributeError):
            pass

    # Fast path: no progress requested → reuse the shared renderer helper
    # so the standard semaphore + cancel cleanup applies unchanged.
    if not (progress_key and source_duration):
        await _await_renderer(cmd, out, timeout=timeout_s, kind="Transcode",
                              require_audio=False)     # checked just below
        # Sanity-check the output: a zero-byte ffmpeg result is poison
        # for the cache (next call serves an empty WAV/MP3/FLAC and the
        # client plays silence forever).  Most common cause: an encoder
        # parameter the source isn't compatible with (DSD→MP3 at 96 kHz
        # before the rate clamp; an opaque container ffmpeg can't open).
        # Unlink + raise so the caller surfaces 502 instead of caching
        # the bad output.
        try:
            sz = await asyncio.to_thread(out.stat)
            if sz.st_size == 0:
                try:
                    await asyncio.to_thread(out.unlink, missing_ok=True)
                except OSError:
                    pass
                raise HTTPException(
                    502,
                    f"Transcode produced no audio for {path.name} "
                    f"(codec={fmt}, target_rate={target_rate}); "
                    "check the server log for ffmpeg's error message.",
                )
        except FileNotFoundError:
            raise HTTPException(502, "Transcode produced no output.")
        return out

    # Progress path: spawn ffmpeg ourselves so we can read its
    # ``-progress`` pipe concurrently with waiting for the process to
    # exit.  Shares ``_render_sem`` with the standard helper so the box
    # never runs more concurrent transcodes than CPU/2.
    started_at = time.time()
    _TRANSCODE_PROGRESS[progress_key] = {
        "percent": 0.0,
        "eta_seconds": None,
        "started_at": started_at,
        "target_duration": float(source_duration),
        "ready": False,
        "finished_at": 0.0,
    }

    async with _render_sem:
        proc = await forksafe.spawn(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        # Throttle WS pushes to ~1 Hz: ffmpeg emits ``out_time_*`` every
        # frame (tens of ticks/sec), but the badge only needs ~1 update/sec
        # to read as continuous motion.  We broadcast only when the whole
        # second of *elapsed wall-clock* changes; the in-memory entry is
        # still updated every tick so the back-compat HTTP poll stays fresh.
        last_broadcast_sec = -1

        async def _consume_progress() -> None:
            nonlocal last_broadcast_sec
            assert proc.stdout is not None
            try:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        return
                    line = raw.decode("ascii", "replace").strip()
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k in ("out_time_us", "out_time_ms"):
                        # Both keys are microseconds in modern ffmpeg
                        # despite the historical ``_ms`` naming.
                        try:
                            sec = int(v) / 1_000_000.0
                        except ValueError:
                            continue
                        if source_duration <= 0:
                            continue
                        pct = max(0.0, min(99.5, sec / source_duration * 100.0))
                        elapsed = time.time() - started_at
                        if pct > 1.0:
                            eta = max(0.0, elapsed * (100.0 - pct) / pct)
                        else:
                            eta = None
                        entry = _TRANSCODE_PROGRESS.get(progress_key)
                        if entry is not None and not entry.get("ready"):
                            entry["percent"] = pct
                            entry["eta_seconds"] = eta
                            cur_sec = int(elapsed)
                            if cur_sec != last_broadcast_sec:
                                last_broadcast_sec = cur_sec
                                await _broadcast_transcode_progress({
                                    "event": "transcode_progress",
                                    "track_id": progress_key,
                                    "percent": pct,
                                    "eta_seconds": eta,
                                    "ready": False,
                                })
                    elif k == "progress" and v == "end":
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Progress reader exited on %s: %s", progress_key, exc)

        progress_task = asyncio.create_task(_consume_progress())

        try:
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                Path(out).unlink(missing_ok=True)
                raise HTTPException(
                    504, f"Transcode render timed out after {int(timeout_s)}s",
                )
            if proc.returncode != 0:
                Path(out).unlink(missing_ok=True)
                raise HTTPException(
                    502, f"Transcode exited with status {proc.returncode}",
                )
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except (asyncio.TimeoutError, Exception):
                        pass
                except ProcessLookupError:
                    pass
                Path(out).unlink(missing_ok=True)
            if not progress_task.done():
                progress_task.cancel()
                try:
                    await progress_task
                except (asyncio.CancelledError, Exception):
                    pass
            entry = _TRANSCODE_PROGRESS.get(progress_key)
            if entry is not None:
                if proc.returncode == 0:
                    entry["percent"] = 100.0
                    entry["eta_seconds"] = 0.0
                    entry["ready"] = True
                    entry["finished_at"] = time.time()
                    # Terminal event — always pushed (not throttled) so the
                    # badge flips to "ready" the instant the render lands.
                    await _broadcast_transcode_progress({
                        "event": "transcode_progress",
                        "track_id": progress_key,
                        "percent": 100.0,
                        "eta_seconds": 0.0,
                        "ready": True,
                    })
                else:
                    # Drop failed entries straight away so the frontend
                    # falls back to the indeterminate badge instead of
                    # spinning on a "stuck at 47 %" reading.
                    _TRANSCODE_PROGRESS.pop(progress_key, None)
                    # Terminal failure — tell clients to stop showing a
                    # determinate bar and fall back gracefully.
                    await _broadcast_transcode_progress({
                        "event": "transcode_progress",
                        "track_id": progress_key,
                        "percent": float(entry.get("percent") or 0.0),
                        "eta_seconds": None,
                        "ready": False,
                        "error": True,
                    })
    return out


async def _transcode_stream(path: Path, seek_sec: float = 0.0,
                            target_rate: int | None = None, *,
                            codec: str | None = None,
                            bitrate_kbps: int | None = None,
                            copy: bool = False, src_feed=None, gain: float = 1.0,
                            width: int = 100):
    """Yield chunks from a live ffmpeg transcode of ``path`` (``gain`` < 1:
    an overloaded render's ``render_gain``; ``width``: a retro tune's stereo
    width, percent — ``render_options.ffmpeg_width_filter``).

    seek_sec > 0 uses a fast pre-input seek (-ss before -i) so a client can
    start a transcoded stream at any position (Subsonic ``timeOffset``)
    without waiting for — or re-decoding — everything before it.

    ``codec`` / ``bitrate_kbps`` / ``target_rate`` are honoured exactly like
    the cached transcode (shared ``_ffmpeg_encode_args``; the codec defaults
    to ``settings.transcode_format``).  ``copy`` remuxes an input that is
    already in the target codec (a cached transcode) instead of re-encoding.

    ``src_feed``: the input is a rendered WAV still rendering, as an async
    iterator of its bytes from byte 0 (``sid_wav_feed`` / the growing file
    of a live render), written to ffmpeg's stdin as it arrives (``path``
    only names it; no seek).  A feed that fails part-way aborts the body
    (``_RenderAborted``) after ffmpeg's last bytes, so the client sees an
    error, not a short track.
    """
    fmt = (codec or settings.transcode_format).lower()
    if fmt not in TRANSCODE_MIME:
        fmt = settings.transcode_format
    cmd = [settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
           "-nostdin"]
    if src_feed is not None:
        cmd += ["-f", "wav", "-i", "pipe:0", "-vn"]
    else:
        if seek_sec > 0:
            # Place -ss before -i for a fast input seek
            cmd += ["-ss", f"{seek_sec:.3f}"]
        cmd += [
            "-i", str(path),
            "-vn",           # drop video/cover art
        ]
    if copy:
        cmd += ["-c:a", "copy"]
    else:
        enc = _render_options.width_af_args(_gain_args(await _ffmpeg_encode_args(
            fmt, bitrate_kbps=bitrate_kbps, target_rate=target_rate,
            src_is_dsd=Path(path).suffix.lower() in _DSD_EXTS, label=Path(path).name), gain),
            width)
        if src_feed is None and Path(path).suffix.lower() == ".flac":
            # A damaged FLAC's missing stretches stay silence in place
            # (core/flac_damage.py) — first in the chain, before any resample.
            from soniqboom.core import flac_damage as _flac_damage
            if "-af" in enc:
                i = enc.index("-af") + 1
                enc[i] = f"{_flac_damage.GAP_FILTER},{enc[i]}"
            else:
                enc = ["-af", _flac_damage.GAP_FILTER] + enc
        cmd += enc
    cmd += ["-f", fmt, "pipe:1"]
    proc = await forksafe.spawn(
        *cmd,
        **({"stdin": asyncio.subprocess.PIPE} if src_feed is not None else {}),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    feed_failed = False

    async def _feed_stdin():
        nonlocal feed_failed
        try:
            async for piece in src_feed:
                proc.stdin.write(piece)
                await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass                      # ffmpeg is gone
        except asyncio.CancelledError:
            raise
        except Exception:
            feed_failed = True
            log.warning("live transcode: the render of %s failed part-way", Path(path).name)
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                await src_feed.aclose()
            except Exception:
                pass

    feeder = asyncio.ensure_future(_feed_stdin()) if src_feed is not None else None
    # Per-read timeout — if ffmpeg blocks on a pathological input we don't
    # want the response generator to park indefinitely with the client still
    # holding the connection (the renderer-helper got this fix already; the
    # inline transcoder needed the same guard).
    try:
        # The previous 30s timeout was too aggressive: when the user pauses
        # playback, the browser stops reading from the connection, ffmpeg's
        # stdout pipe fills, ffmpeg blocks on its write, and no new chunks
        # arrive on this side — a legitimate pause looked like a hang.
        # 300s catches truly stuck renders while leaving room for the
        # normal "user wandered off" pattern.
        idle_timeout = 300
        while True:
            try:
                chunk = await asyncio.wait_for(
                    proc.stdout.read(65536), timeout=idle_timeout,
                )
            except asyncio.TimeoutError:
                log.warning(
                    "Transcode stream idle for %ds on %s — stream truncated",
                    idle_timeout, path,
                )
                break
            if not chunk:
                break
            yield chunk
        if feeder is not None:
            # ffmpeg's output ended (or went idle): the feeder ends with it —
            # bounded, a source still waiting on a stuck render is cancelled.
            try:
                await asyncio.wait_for(asyncio.shield(feeder), timeout=10)
            except asyncio.TimeoutError:
                feeder.cancel()
                feed_failed = True
            if feed_failed:
                raise _RenderAborted(f"the render of {Path(path).name} failed part-way")
    finally:
        if feeder is not None and not feeder.done():
            feeder.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(feeder, timeout=2.0)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


@router.get("/{track_id}/render-status")
async def render_status(
    track_id: str,
    subsong: int | None = Query(default=None, ge=0),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
    request: Request = None,
):
    """Render state of a track, for every rendered format.

    ``state`` — ``idle`` (nothing cached or running), ``queued`` (a prewarm is
    waiting for a render slot or fetching its source), ``rendering``,
    ``ready_for_playback`` (still rendering, but a growing file can already be
    played), ``complete`` (a rendered WAV is cached), ``failed`` (the last
    render failed, within the last minute: ``error`` says why and
    ``error_status`` is its HTTP status).  The player uses it to keep
    "Rendering…" up instead of reporting a failure while the server is still
    working, never to treat a started prewarm as playable audio, and to report
    a failed render's reason without requesting the stream again.

    Live renders (Amiga / uade, MIDI, AdLib, SNDH, PSF, libgme chiptunes)
    also carry ``provisional`` — true while a render of unknown length is
    streaming under a "read to the end" header — and, once the render is
    cached, ``duration_seconds``: the exact length of that subsong's render.

    The SID fields (per-track target duration honouring HVSC Songlengths,
    what's cached, whether the full-duration version is ready) are unchanged.
    Same sign-in as the stream itself.
    """
    await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id):           # (library access)
        raise _track_missing(track_id)
    from soniqboom.core.conversion_cache import (
        is_cache_ready, _cache_key, find_shorter_sid_entry, sid_warm_eligible,
        key_matches,
    )
    # A collection tune that plays a library file reports that file's render.
    track_id = _library_twin(track_id) or track_id
    # The same per-tune length (and so the same cache key) as the SID stream
    # branch, so the UI never reads a stale global default while playback
    # honours HVSC.  O(1): the start song as already known (never a file read
    # on a status poll).
    track = await get_track(track_id)
    wire = explicit_wire(subsong, request)
    subsong = wire or 0                 # SID: the wire (wire 0 = its default)
    target_dur = (_sid_target_seconds(track, subsong) if track is not None
                  else max(5, min(int(settings.sid_default_duration), 3600)))

    full_key = _cache_key(track_id, "sid", subsong, duration=target_dur,
                          variant=_sid_key_variant(track))
    full_ready = await is_cache_ready(full_key)

    cached_dur = target_dur if full_ready else 0
    partial = False

    if not full_ready:
        shorter = await find_shorter_sid_entry(
            track_id, subsong, target_dur, full_key.split(f"__dur{target_dur}", 1)[1])
        if shorter:
            cached_dur = shorter[1]
            partial = True

    # The renders are keyed by tune index (SID / SNDH: the wire itself); a
    # bare play renders the default tune — while its probe runs, that is
    # "rendering" whatever tune 1's state is.
    idx = tune_index(track_id, track, wire) if track is not None else subsong
    if wire is None and default_probe_running(track_id):
        state = "rendering"
    else:
        state = _render_state(track_id, idx, wire=wire)
    out = {
        "state": state,
        "ready": full_ready,
        "partial": partial,
        "cached_seconds": cached_dur,
        "target_seconds": target_dur,
        # (a multi-chip tune renders in stereo; the browser's WASM core can't)
        "warm_eligible": sid_warm_eligible() and not (track is not None and sid_stereo(track)),
        "track_id": track_id,
        # The SID fidelity chip model (sidplayfp -mo / -mn [f], _sid_render_cmd):
        # the Track Info Piano tab plays the tune in the browser's engine on
        # the same chips, so its registers are the heard render's.
        "sid_model": (settings.sid_model or "auto").lower(),
        "sid_model_force": bool(settings.sid_model_force),
    }
    if state == "failed":
        from soniqboom.core.conversion_cache import recent_failure
        fail = recent_failure(track_id, idx)
        if fail is not None:
            out["error"] = fail["detail"]
            out["error_status"] = fail["status"]
    if state == "failed" and track is not None:
        from soniqboom.core.conversion_cache import recent_refusal
        refused = recent_refusal(track_id, idx)
        if refused is not None and getattr(track, "defect", None) == _unplayable.DEFECT:
            # This render ended in a verified refusal (its renderer refused the
            # file twice — core/unplayable.py): the player says why — once,
            # with no "Mark broken" — and every copy it holds takes the mark.
            out["error"], out["error_status"] = refused.detail, refused.status_code
            for f in _unplayable.PUBLIC_FIELDS:
                out[f] = getattr(track, f, None)
    # Live renders (uade and the others) are keyed per subsong, so tune N
    # never reports tune 0's length.  A scan of a tiny map, O(1) lookups.
    out["provisional"] = any(
        not lv["complete"].is_set() and lv["expected_size"] <= 0
        for k, lv in list(_UADE_LIVE.items()) if key_matches(k, track_id, idx))
    if state == "complete":
        uade_key = uade_cache_key_known(track_id, idx, track)
        size = _peek_cached_size(uade_key)
        bps = _UADE_BYTES_PER_SEC
        if not size:
            # Another live render's finished file (newest first).
            for k in reversed(list(_LIVE_FINISHED)):
                if key_matches(k, track_id, idx):
                    size, bps = _peek_cached_size(k), _LIVE_FINISHED.get(k) or bps
                    if size:
                        break
        if size and size > _WAV_HEADER_LEN:
            out["duration_seconds"] = (size - _WAV_HEADER_LEN) / bps
        # A tracker render's true peak (32-bit float may pass full scale): the
        # player turns an overloaded one down by exactly its overshoot.
        tpath = _peek_cached_path(_ck(track_id, "tracker", subsong=idx))
        if tpath is not None:
            peak = await asyncio.to_thread(render_peak, tpath)
            if peak is not None:
                out["peak"] = round(peak, 6)
    # The tune's measured loudness (``core/loudness``): the player levels by
    # it (``utils.js levelingGain``) — a file with ReplayGain tags has one
    # only when a player that ignores the tags asked for it.
    if track is not None:
        le = _loudness.entry_for(track_id, track, idx)
        if le is not None:
            out["loudness"] = le
        sc = await _soundcheck_of_track(track_id, track)
        if sc == "pending":
            out["soundcheck_pending"] = True
        elif sc is not None:
            out["soundcheck"] = sc
    return out


# Tracks whose file is being / was read for an iTunes Sound Check tag this
# run; the reads run on their own two threads (a dead network mount stalls
# them, never the default pool).
_SC_CHECKED: set = set()
_SC_EXTS = frozenset((".mp3", ".m4a", ".m4b", ".mp4"))
_SC_POOL: "concurrent.futures.ThreadPoolExecutor | None" = None
_SC_TASKS: set = set()


async def _soundcheck_of_track(track_id: str, track) -> "list | str | None":
    """``[gain dB, peak]`` of the track's iTunes Sound Check tag
    (``iTunNORM``), for a file without ReplayGain.  A track scanned before
    Sound Check was read (no ``soundcheck_read``) gets it here: its file (a
    local or OS-mounted one; a remote share's only from the copy a play
    cached of that file version — nothing is fetched for it — and again on a
    later play while there is none; never an archive member or an online
    tune) is read once, in the background — ``"pending"`` — and what it finds
    is stored with ``soundcheck_read`` (the next play levels by it).  Never
    reads a file on the request itself, never raises."""
    global _SC_POOL
    try:
        if _loudness.has_tag_gain(track):
            return None
        g = getattr(track, "soundcheck_gain", None)
        if isinstance(g, (int, float)) and not isinstance(g, bool):
            pk = getattr(track, "soundcheck_peak", None)
            return [float(g), float(pk) if isinstance(pk, (int, float)) else None]
        p = str(getattr(track, "path", "") or "")
        if (getattr(track, "soundcheck_read", None) or not p or "::" in p
                or track_id in _SC_CHECKED or Path(p).suffix.lower() not in _SC_EXTS):
            return None
        from soniqboom.core import catalogue
        if catalogue.is_catalogue_path(p):
            return None
        if len(_SC_CHECKED) >= 100_000:
            _SC_CHECKED.clear()
        _SC_CHECKED.add(track_id)
        if _SC_POOL is None:
            import concurrent.futures
            _SC_POOL = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix="soundcheck")
        ident = None
        if "://" in p:
            size = int(getattr(track, "file_size", 0) or 0)
            ident = (size, getattr(track, "mtime", None)) if size else None
            if ident is None:
                return None                     # (no version to match a cached copy to)
        task = asyncio.get_running_loop().create_task(_soundcheck_backfill(track_id, p, ident))
        _SC_TASKS.add(task)                     # (a reference: never collected mid-way)
        task.add_done_callback(_SC_TASKS.discard)
        return "pending"
    except Exception:                                   # noqa: BLE001
        log.debug("soundcheck check failed for %s", track_id, exc_info=True)
        return None


def _soundcheck_read_any(p: str, ident) -> "dict | None":
    """The Sound Check fields of ``p`` — a remote one (``ident`` its version)
    from its cached copy, None when there is none.  Blocking."""
    from soniqboom.core.metadata import _soundcheck_file_read
    if ident is not None:
        from soniqboom.core.filesource import parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, rel = parse_remote_path(p)
        cached = get_cache().get_cached(scan_root, rel, ident=ident) if rel else None
        if cached is None:
            return None
        p = str(cached)
    return _soundcheck_file_read(p)


async def _soundcheck_backfill(track_id: str, p: str, ident=None) -> None:
    try:
        fields = await asyncio.get_running_loop().run_in_executor(
            _SC_POOL, _soundcheck_read_any, p, ident)
        if fields is None:
            _SC_CHECKED.discard(track_id)       # (no cached copy yet: a later play reads it)
            return
        if fields:
            from soniqboom.core.store import get_store
            get_store().update_track_fields(track_id, fields)
    except Exception:                                   # noqa: BLE001
        log.debug("soundcheck read failed for %s", track_id, exc_info=True)


def _render_state(track_id: str, subsong: int = 0, *, wire: "int | None" = -1) -> str:
    """The ``state`` of /render-status for one track + subsong (see there).
    ``subsong`` is the tune index renders are keyed by (``tune_index``);
    ``wire`` what the request named — None for a bare play — which queued
    prewarms are keyed by (``_prewarm_key``; default: ``subsong``).

    Covers every render kind: live uade pipes, progressive SID streams, the
    adaptive in-flight WAV transcodes (DSD / ALAC / AIFF …), conversion-cache
    renders, queued prewarms and — only when none of those — a render that
    failed within the last minute.  Keys are matched per subsong
    (``conversion_cache.key_matches``) so recovery for tune 3 never reads
    tune 0's state.  Each check is a dict lookup or a scan of a tiny map."""
    from soniqboom.core.conversion_cache import render_state, key_matches
    for k, live in list(_UADE_LIVE.items()):
        if key_matches(k, track_id, subsong) and not live["complete"].is_set():
            # Both known- and unknown-length renders stream to the web UI —
            # once a second of audio is in and it is audible.
            playable = (live.get("audible")
                        and live["bytes"] >= live.get("bytes_per_sec", _UADE_BYTES_PER_SEC))
            return "ready_for_playback" if playable else "rendering"
    # Adaptive in-flight WAV transcode: once set up, the growing file already
    # plays.  Checked before the cache: a ``transcoded`` entry cached at
    # another target rate must not read as "complete" while this one runs.
    inflight = _INFLIGHT_TRANSCODES.get(track_id)
    if inflight is not None:
        ready = inflight.get("setup_ready")
        pump = inflight.get("pump_task")
        if ready is None or not ready.is_set():
            return "rendering"
        if pump is not None and not pump.done():
            return "ready_for_playback"
    # A progressive SID stream: rendering until its result is cached.
    for k, ev in list(_SID_PROG_DONE.items()):
        if not ev.is_set() and key_matches(k, track_id, subsong):
            return "rendering"
    state = render_state(track_id, subsong)
    if state != "idle":
        return state
    want = _prewarm_sub(subsong if wire == -1 else wire)
    for k, task in list(_prewarm_tasks.items()):
        tid, _, rest = k.partition("::")
        if tid == track_id and rest.rpartition("::")[2] == want and not task.done():
            return "queued"
    from soniqboom.core.conversion_cache import recent_failure
    if recent_failure(track_id, subsong) is not None:
        return "failed"
    return "idle"


@router.get("/{track_id}/transcode-status")
async def transcode_status(
    track_id: str,
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
    request: Request = None,
):
    """Determinate progress for an in-flight transcode (DSD / ALAC / AIFF / …).

    Returns ``{ready, in_progress, percent, eta_seconds, target_duration}``.
    Frontend polls this while the converting badge is up so the indeterminate
    spinner can be swapped for a determinate bar with a visible ETA — the
    single biggest perceived-latency lever once the wait genuinely exceeds
    ~3 s (Hofman 2009; Card 1983).  Same sign-in as the stream itself.
    """
    await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id):           # (library access)
        raise _track_missing(track_id)
    _prune_transcode_progress()
    entry = _TRANSCODE_PROGRESS.get(track_id)
    if entry is None:
        return {
            "ready": False,
            "in_progress": False,
            "percent": 0.0,
            "eta_seconds": None,
            "target_duration": 0.0,
            "track_id": track_id,
        }
    return {
        "ready": bool(entry.get("ready")),
        "in_progress": not entry.get("ready"),
        "percent": float(entry.get("percent") or 0.0),
        "eta_seconds": entry.get("eta_seconds"),
        "target_duration": float(entry.get("target_duration") or 0.0),
        "track_id": track_id,
    }


# ── Prewarm queue (lookahead transcode/render) ──────────────────────────────
# Bounded set of in-flight prewarm tasks.  The frontend asks us to prepare
# the next 1–2 tracks before they're needed; we kick off a background render
# of each so playback of N+1/N+2 is instant when the user (or `ended` event)
# advances.  Cap prevents runaway CPU when the user mashes Next: when the
# cap is reached, the oldest task is cancelled — preserves the most
# recently-requested (most relevant) prewarms.
from collections import OrderedDict as _OrderedDict
_prewarm_tasks: "_OrderedDict[str, asyncio.Task]" = _OrderedDict()
# Who asked for each prewarm (``_prewarm_requester`` tags) — /prewarm/retain
# may only cancel work no OTHER listener still wants.
_prewarm_owner: dict[str, set] = {}
# Sized for ~5 active users × N+2 prewarm = 10, plus a little headroom for
# rapid-skip bursts where multiple tracks-ahead get queued before any
# completes.  Previously 4 was too tight — a 5-user playlist could push
# beyond cap and cancel still-relevant prewarms before they finished.
_PREWARM_CAP = 12

# Currently-streaming key, set by the stream handler and consulted by the
# prewarm FIFO so it never cancels the playing track's prewarm task (in the
# unlikely case the player asks us to prewarm the track it's already on,
# e.g. after a network blip / track reload).
_active_stream_keys: set[str] = set()


def _prewarm_sub(subsong: "int | None") -> str:
    """A prewarm key's tune part: the wire, or ``d`` for a bare play."""
    return "d" if subsong is None else str(int(subsong))


def _prewarm_key(track_id: str, fmt: str, subsong: "int | None" = None) -> str:
    return f"{track_id}::{fmt}::{_prewarm_sub(subsong)}"


# One prewarm download at a time per remote share (see ``_do_prewarm``).
_REMOTE_PREWARM_GATES: dict[str, asyncio.Semaphore] = {}


def _remote_share_and_rel(path_str: str) -> "tuple[str, str] | None":
    """``(share, path of the file to fetch)`` for a remote track — the OUTER
    archive for a ``::member`` path — or None for a local one."""
    if not is_remote_path(path_str):
        return None
    from soniqboom.core.filesource import parse_remote_path
    scan_root, remote_path = parse_remote_path(path_str)
    if not remote_path:
        return None
    return scan_root, remote_path.split("::", 1)[0]


def _remote_prewarm_gate(path_str: str) -> "asyncio.Semaphore | None":
    sr = _remote_share_and_rel(path_str)
    if sr is None:
        return None
    gate = _REMOTE_PREWARM_GATES.get(sr[0])
    if gate is None:
        gate = _REMOTE_PREWARM_GATES.setdefault(sr[0], asyncio.Semaphore(1))
    return gate


def _remote_bytes_local(path_str: str) -> bool:
    """A remote track whose file (or outer archive) is already in the local
    remote cache — or, for a member of a remote ZIP, the subset a play of it
    left there (``core.remote_zip``) — a prewarm then fetches nothing over
    the network."""
    sr = _remote_share_and_rel(path_str)
    if sr is None:
        return True
    try:
        from soniqboom.core.remote_cache import get_cache
        if get_cache().get_cached(*sr) is not None:
            return True
        from soniqboom.core.filesource import parse_remote_path
        member = parse_remote_path(path_str)[1].partition("::")[2]
        return bool(member) and _remote_zip.cached_subset(sr[0], sr[1], member) is not None
    except Exception:
        return False


async def _resolve_for_prewarm(track_id: str, track) -> tuple[Path, str, bool, str | None]:
    """``_resolve_play_source`` for a prewarm: every remote read on the
    ``"scan"`` lane, and at most one prewarm download per remote share at a
    time.  A prewarm cancelled while its download runs (a download in a
    worker thread can't be stopped) keeps the share's turn until that
    download ends — so the next queued one never starts a second download
    beside it — and releases what it resolved (the extract pin)."""
    gate = _remote_prewarm_gate(getattr(track, "path", "") or "")
    if gate is None:
        return await _resolve_play_source(track_id, track, lane="scan")
    async with gate:
        inner = asyncio.ensure_future(_resolve_play_source(track_id, track, lane="scan"))
        try:
            return await asyncio.shield(inner)
        except asyncio.CancelledError:
            def _drop(f: "asyncio.Future") -> None:
                if f.cancelled() or f.exception() is not None:
                    return
                pin = f.result()[3]
                if pin:
                    try:
                        _zip_unpin(pin)
                    except Exception:
                        pass
            inner.add_done_callback(_drop)
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({inner})
            raise


async def _do_prewarm(
    track_id: str, track, subsong: "int | None", priority: int = PRIO_AHEAD,
    *, serve: "dict | None" = None, want=None,
) -> None:
    """Background-render one track under the low-priority prewarm gate.

    ``_bg_render_sem`` caps ALL background renders (this prewarm + the AdLib
    probe batch) at ``_RENDER_SLOTS - 1`` in aggregate and is held across the
    inner render (which itself acquires ``_render_sem``), so a speculative
    render never starves the foreground stream path of its reserved slot.  A
    FIFO-cap cancellation that fires while we're still waiting on the gate
    raises ``CancelledError`` straight out of the ``async with`` — the inner
    render never starts; one cancelled while its render runs keeps the slot
    until that render (which fills the cache regardless) ends.

    The source is resolved exactly like playback (remote fetch, archive member
    with its Amiga name + companions) BEFORE taking a render slot — a network
    fetch must not sit on CPU slots — and the gate serves the track that plays
    NEXT before further lookahead, duration probes and VU passes.

    Remote sources are fetched on the ``"scan"`` lane (never the one a
    listener's play waits on) and one prewarm fetch at a time per share: a
    queued one waits on an asyncio primitive, so the FIFO cap and
    /prewarm/retain really cancel it (only a download already running can't
    be stopped — see ``_resolve_for_prewarm``)."""
    pin_id = None
    try:
        try:
            file_path, ext, uade_named, pin_id = await _resolve_for_prewarm(track_id, track)
        except HTTPException as exc:
            log.info("Prewarm skipped for %s: %s", track_id, exc.detail)
            return
        native = ext in NATIVE and not uade_named
        if native and not _prewarm_serve_tag(serve):
            return                  # served as is: nothing to prepare
        # The prewarm wants its render until it is cancelled (FIFO cap,
        # /prewarm/retain, a hover prewarm's expiry, a skip in its page) or
        # its render is stopped for a play: from then on the render goes on
        # only while nobody else needs its slot (``_preempt_abandoned_render``).
        # A play that needs a slot never counts it (``PrewarmWant``).
        from soniqboom.core.conversion_cache import render_interest, PrewarmWant
        if want is None:
            want = PrewarmWant()
        tok = render_interest.set(want)
        try:
            async with _bg_render_sem.slot(priority):
                if native:
                    # A ``format`` / ``maxBitRate`` play of a native file:
                    # the transcode it will read (or nothing, ``_serve_plan``).
                    work = _prewarm_conversion(track_id, file_path, ext, serve)
                elif serve is None:
                    work = _do_prewarm_render(track_id, file_path, ext, subsong,
                                              uade_named=uade_named, track=track)
                else:
                    work = _prewarm_render_then_encode(
                        track_id, file_path, ext, subsong, uade_named, track, serve)
                await _hold_until_done(
                    work, on_cancel=lambda: (want.retire(), _poke_slot_waiters()))
        finally:
            render_interest.reset(tok)
    finally:
        if pin_id:
            try:
                _zip_unpin(pin_id)
            except Exception:
                pass


async def chip_family(ext: str, file_path: Path, uade_named: bool = False, track=None,
                      *, c64: "bool | None" = None) -> "str | None":
    """Which replayer family ``render_chip_family`` renders this source with,
    in ``stream_track``'s routing order: "psf" (the PSF route, a Dreamcast
    ``.dsf`` rip included), "sndh", "ym", "sc68", "uade" (suffix tokens,
    Amiga prefix-form names, a magic-less ``.sid`` — SidMon), "adlib"
    (AdLib, and ``.imf`` — told apart by content in ``_render_imf``); None
    for a C64 SID, MIDI, HVL, a tracker module, libgme, or a file nothing
    renders.  ``ext`` / ``uade_named``: ``_render_ident``'s; ``c64``: whether
    it is a C64 SID, when the caller knows.  Reads the file's magic (off the
    loop) for ``.sid`` / ``.psf`` / ``.dsf``."""
    if c64 is None:
        c64 = ext in _SID_EXTS and await asyncio.to_thread(_is_c64_sid, file_path)
    if c64 or ext in _MIDI_EXTS or ext in _HVL_EXTS:
        return None
    if (ext == ".psf" and not uade_named
            and not await asyncio.to_thread(_psf_has_magic, file_path)):
        uade_named = True              # Amiga SoundFactory, as in stream_track
    if await asyncio.to_thread(okt_cut_route, ext, uade_named, file_path) is not None:
        return None                    # (a cut Oktalyzer module: libopenmpt's, as in stream_track)
    if (ext in _PSF_STREAM_EXTS and not uade_named) or (
            ext == ".dsf" and await asyncio.to_thread(_dsf_is_dreamcast, file_path)):
        return "psf"
    if ext in _SNDH_EXTS:
        return "sndh"
    if ext in _YM_EXTS:
        return "ym"
    if ext in _SC68_EXTS:
        return "sc68"
    if (ext not in _ADLIB_EXTS and ext != ".imf"
            and (ext in _UADE_EXTS or ext in _SID_EXTS or uade_named
                 or _uade_name_routes(file_path.name, file_path.suffix.lower(), track))):
        # uade family: suffix tokens, Amiga prefix-form names, and magic-less
        # .sid (SidMon — a real C64 PSID returned above).  AdLib extensions
        # are excluded so an AMUSIC ``star.amd`` (uade ``star`` prefix
        # collision) plays via AdPlug, matching playback.
        return "uade"
    if ext == ".imf" or ext in _ADLIB_EXTS:
        return "adlib"
    return None


def chip_family_key(family: str, track_id: str, ext: str, subsong: int,
                    variant: "str | None" = None, *, track=None) -> str:
    """The conversion-cache key ``render_chip_family`` renders ``family``
    under — tune ``subsong`` (an index, ``tune_index``), a PSF-route render's
    ``variant`` (``_route_variant``), a uade render's subsong base as known
    now (``uade_cache_key_known``)."""
    if family == "psf":
        tuned = _psf_tuned(ext, track)
        return _ck(track_id, "psf", subsong=subsong if tuned else 0, variant=variant,
                   tuned=tuned)
    if family == "ym":
        return _ck(track_id, "ym", subsong=0)
    if family == "uade":
        return uade_cache_key_known(track_id, subsong, track)
    if family == "adlib":
        return _ck(track_id, "imf" if ext == ".imf" else "adlib", subsong=subsong)
    return _ck(track_id, family, subsong=subsong)          # sndh, sc68


async def render_chip_family(family: str, track_id: str, file_path: Path, ext: str,
                             subsong: int, *, track=None) -> "tuple[Path, str]":
    """Render one source of a ``chip_family`` family into the conversion
    cache — the dispatch ``stream_track``'s plays, the web prewarm
    (``_do_prewarm_render``) and the cast pipeline
    (``cast_render.prepare_source_for_stream``) share — and answer
    ``(cached WAV, its cache key)``.  ``subsong``: the tune index.  Live
    renders: a play arriving meanwhile attaches to the growing file.  Raises
    what the render raises (``HTTPException`` 501 for a missing replayer, a
    render failure)."""
    from soniqboom.core.conversion_cache import get_cached, get_or_render
    if family == "psf":
        _exp = (await asyncio.to_thread(_psf_render_seconds, file_path)
                or _sidplayer_seconds(track))
        # (a rip dsfrender fails on is rendered again by zxtune123 under its
        # own key — ``_serve_psf``)
        _tuned = _psf_tuned(ext, track)
        _tune = max(0, int(subsong or 0)) if _tuned else 0
        for _try in range(2):
            _var = await asyncio.to_thread(_route_variant, file_path)
            _key = _ck(track_id, "psf", subsong=_tune, variant=_var, tuned=_tuned)
            if (not _exp and _WEBKIT_PREWARM.get()
                    and (_own_engine(ext) or ("",))[0] == "sidplayer"
                    and _UADE_LIVE.get(_key) is None and await get_cached(_key) is None):
                # (a WebKit play attaches only to a length it knows — ``_serve_psf``)
                _exp = await _sidplayer_measure(file_path)
            try:
                path, _hit = await get_or_render(
                    track_id=track_id, format_type="psf", subsong=_tune, variant=_var,
                    tuned=_tuned,
                    render_fn=lambda: _render_psf(file_path, _tune, live_key=_key,
                                                  expected_seconds=_exp,
                                                  dsf_key=bool(_var)),
                )
            except HTTPException:
                if _try or (_var is None or await asyncio.to_thread(
                        _route_variant, file_path) is not None):
                    raise
                from soniqboom.core.conversion_cache import _clear_render_failure
                _clear_render_failure(_key)
                continue
            return path, _key
    if family == "sndh":
        _key = _ck(track_id, "sndh", subsong=subsong)
        path, _hit = await get_or_render(
            track_id=track_id, format_type="sndh", subsong=subsong,
            render_fn=lambda: _render_sndh(file_path, subsong=subsong,
                                           track_id=track_id, live_key=_key),
        )
        return path, _key
    if family == "ym":
        path, _hit = await get_or_render(
            track_id=track_id, format_type="ym", subsong=0,
            render_fn=lambda: _render_ym(file_path, track_id=track_id),
        )
        return path, _ck(track_id, "ym", subsong=0)
    if family == "sc68":
        path, _hit = await get_or_render(
            track_id=track_id, format_type="sc68", subsong=subsong,
            render_fn=lambda: _render_sc68(file_path, subsong=subsong),
        )
        return path, _ck(track_id, "sc68", subsong=subsong)
    if family == "uade":
        # Registered as a LIVE render: a click while it is still running
        # attaches and starts playing from the growing file.
        _base = await _uade_resolve_base(track_id, track, file_path, subsong)
        _ukey = uade_cache_key(track_id, subsong, _base)
        _exp = (_uade_expected_seconds(track, subsong, track_id)
                if track is not None else 0.0)
        path, _hit = await get_or_render(
            track_id=track_id, format_type="uade", subsong=subsong,
            render_fn=lambda: _render_uade(file_path, subsong=subsong,
                                           live_key=_ukey, expected_seconds=_exp,
                                           subsong_base=_base),
            variant=uade_cache_variant(subsong, _base),
        )
        return path, _ukey
    if family == "adlib":
        _fmt = "imf" if ext == ".imf" else "adlib"
        _key = _ck(track_id, _fmt, subsong=subsong)
        _exp = _stored_render_seconds(track, subsong, track_id,
                                      placeholder=_ADLIB_PLACEHOLDER_S)
        _rfn = _render_imf if ext == ".imf" else _render_adlib
        path, _hit = await get_or_render(
            track_id=track_id, format_type=_fmt, subsong=subsong,
            render_fn=lambda: _rfn(file_path, subsong=subsong, live_key=_key,
                                   expected_seconds=_exp),
        )
        return path, _key
    raise ValueError(f"not a chip family: {family!r}")


async def _prewarm_store_length(track_id: str, track, wav, kind: str, ext: str,
                                subsong: int) -> None:
    """Store the length a prewarm's render ``wav`` found, by the rules the
    play of its ``kind`` uses (``stream_track``'s ``after_render``): the
    queue shows the next tune's real length before it plays.  ``kind``: a
    ``chip_family``, "midi", "hvl", "tracker" or "gme"; a YM states its own."""
    if kind == "adlib":
        kw = {"authoritative": True}
    elif kind == "gme":
        kw = {"placeholder": float(settings.sid_default_duration), "authoritative": True}
    elif kind == "uade":
        kw = {"placeholder": 0.0, "authoritative": True, "rev": _uade_render_rev()}
    elif kind == "tracker":
        kw = {"placeholder": 0.0, "authoritative": True}
    elif kind == "sndh":
        kw = {"placeholder": float(_ATARI_DEFAULT_S)}
    elif kind == "psf":
        kw = {"placeholder": 0.0, "authoritative": bool((_own_engine(ext) or ("",))[0])}
    elif kind in ("midi", "hvl", "sc68"):
        kw = {"placeholder": 0.0}
    else:
        return
    await _backfill_rendered_duration(track_id, track, wav, subsong=subsong, **kw)
    if kind == "psf" and _psf_tuned(ext, track):
        await _backfill_tune_length(track_id, max(0, int(subsong or 0)), wav)


async def _do_prewarm_render(
    track_id: str, file_path: Path, ext: str, subsong: "int | None",
    *, uade_named: bool = False, track=None, serve: "dict | None" = None,
) -> None:
    """Run the format-appropriate cached render for one track in the
    background.  Mirrors the routing in ``stream_track`` so the cache key
    matches exactly what playback will request later — the tune asked for
    (``subsong``), or None for the file's default tune, after the same
    default-tune probe (which a prewarm usually runs first, in the
    background).  ``serve``: the client and transcode hints of the play
    this prepares (``_prewarm_conversion``)."""
    from soniqboom.core.conversion_cache import get_or_render
    try:
        c64 = ext in _SID_EXTS and await asyncio.to_thread(_is_c64_sid, file_path)
        if (ext == ".psf" and not uade_named
                and not await asyncio.to_thread(_psf_has_magic, file_path)):
            uade_named = True              # Amiga SoundFactory, as in stream_track
        _cut = await asyncio.to_thread(okt_cut_route, ext, uade_named, file_path)
        if _cut is not None:               # (a cut Oktalyzer module, as in stream_track)
            if _cut.silent:
                return                     # (nothing to play: its play answers 415)
            ext, uade_named = ".okt", False
        bare = subsong is None
        if subsong is None:              # the file's default tune (probed once)
            track = await _bare_play_track(
                track_id, track, file_path, _probe_family(ext, uade_named, file_path, c64=c64))
        subsong = tune_index(track_id, track, subsong)
        _unplayable.set_play(               # (as stream_track: core/unplayable.py)
            track_id, file_path, bare=bare or subsong == tune_index(track_id, track, None),
            remote=is_remote_path(str(getattr(track, "path", "") or "")), prewarm=True)
        if c64:
            # Honour HVSC per-tune duration so the prewarm caches under the
            # same key the streaming path uses.
            track = await get_track(track_id)
            if track is not None:
                await sid_start_song(track_id, track, file_path)
            target_dur = (_sid_target_seconds(track, subsong) if track is not None
                          else max(5, min(int(settings.sid_default_duration), 3600)))
            _sv = _sid_key_variant(track)
            full_key = _ck(track_id, "sid", subsong=subsong, duration=target_dur,
                           variant=_sv)
            prog = _SID_PROG_DONE.get(full_key)
            if prog is not None and not prog.is_set():
                return      # a play is rendering it progressively — and caches it
            # Registered while it renders: a click on this tune retires it and
            # plays progressively instead of starting a second render beside it.
            await get_or_render(
                track_id=track_id, format_type="sid", subsong=subsong,
                duration=target_dur, variant=_sv,
                render_fn=lambda: _sid_prewarm_render(full_key, file_path, subsong,
                                                      target_dur, stereo=_sv is not None),
            )
        elif ext in _MIDI_EXTS:
            # Live renders from here on (MIDI, PSF, SNDH, AdLib, libgme, uade):
            # a click while one is still running attaches and plays the
            # growing file.
            _sfp = await midi_variant_async(file_path)
            # (tune ``subsong`` of an XMIDI file holding several, as stream_track)
            track, _mt, _tuned, _song = await midi_tune_plan(track_id, track, file_path, ext,
                                                             subsong)
            _key = midi_cache_key(track_id, track, _mt, _sfp)
            _wav, _hit = await get_or_render(
                track_id=track_id, format_type="midi", subsong=_mt,
                soundfont_path=_sfp, tuned=_tuned,
                render_fn=lambda: _render_midi(file_path, live_key=_key, song_args=_song),
            )
            await _prewarm_store_length(track_id, track, _wav, "midi", ext, _mt)
        elif ext in _HVL_EXTS:
            _wav, _hit = await get_or_render(
                track_id=track_id, format_type="hvl", subsong=subsong,
                render_fn=lambda: _render_hvl(file_path, subsong=subsong),
            )
            await _prewarm_store_length(track_id, track, _wav, "hvl", ext, subsong)
        elif (_fam := await chip_family(ext, file_path, uade_named, track, c64=c64)) is not None:
            # PSF route (+ Dreamcast .dsf), SNDH, YM, SC68, the uade family,
            # AdLib / IMF — the dispatch cast renders through too.
            if _fam == "psf" and not _prewarm_enabled():
                return      # a Dreamcast rip is a render ("Prepare upcoming" off)
            _wav, _rkey = await render_chip_family(_fam, track_id, file_path, ext, subsong,
                                                   track=track)
            await _prewarm_store_length(track_id, track, _wav, _fam, ext, subsong)
        elif ext in _TRACKER_EXTS:
            # A live render: a click while it is still running attaches and
            # plays the growing file.
            _key = _ck(track_id, "tracker", subsong=subsong)
            _wav, _hit = await get_or_render(
                track_id=track_id, format_type="tracker", subsong=subsong,
                render_fn=lambda: _render_tracker(file_path, subsong=subsong,
                                                  live_key=_key),
            )
            await _prewarm_store_length(track_id, track, _wav, "tracker", ext, subsong)
        elif ext in _GME_EXTS_STREAM:
            _var = _gme_variant(ext)
            _key = _ck(track_id, "gme", subsong=subsong, variant=_var)
            await _gme_rendered_by(track_id, file_path, ext)
            _exp = (0.0 if ext == ".gym" else _stored_render_seconds(
                track, subsong, track_id, placeholder=float(settings.sid_default_duration)))
            _wav, _hit = await get_or_render(
                track_id=track_id, format_type="gme", subsong=subsong, variant=_var,
                render_fn=lambda: _render_gme(file_path, subsong=gme_slot(track, subsong),
                                              live_key=_key, expected_seconds=_exp),
            )
            await _prewarm_store_length(track_id, track, _wav, "gme", ext, subsong)
        elif ext in _DSD_EXTS or ext not in NATIVE:
            # DSD, ALAC, AIFF, WavPack, MPC, … — what ``stream_track`` will
            # serve this client: nothing for a file it plays as is (AAC; ALAC
            # to Safari), else the in-flight WAV or the transcode it will read.
            await _prewarm_conversion(track_id, file_path, ext, serve)
        # Native formats need no prewarm — the browser HTTP cache + our
        # range handler handle it; the original 256 KB-Range trick in the
        # frontend covers them.
    except asyncio.CancelledError:
        log.debug("Prewarm cancelled for %s", track_id)
        raise
    except Exception as exc:
        log.info("Prewarm failed for %s (%s) — will render on demand: %s",
                 track_id, ext, exc)


def _prewarm_serve(request, *, target_format: "str | None" = None,
                   max_bitrate_kbps: int = 0, target_sample_rate: int = 0) -> dict:
    """The client and transcode hints a prewarm prepares for: the play that
    follows comes from the same client (``request``) with the same hints."""
    return {"client": _ClientView(request), "target_format": target_format or None,
            "max_bitrate_kbps": int(max_bitrate_kbps or 0),
            "target_sample_rate": int(target_sample_rate or 0)}


def _prewarm_serve_tag(serve: "dict | None") -> str:
    """The transcode hints of ``serve`` for a prewarm's registry key ("" when
    there are none): two clients asking for different encodes of one track
    are two prewarms."""
    if not serve:
        return ""
    f, br, sr = (serve.get("target_format") or "", serve.get("max_bitrate_kbps") or 0,
                 serve.get("target_sample_rate") or 0)
    return f"@{f}/{br}/{sr}" if (f or br or sr) else ""


def _prewarm_client_tag(serve: "dict | None") -> str:
    """What of the client decides how a file is served (``_serve_plan``: the
    declared ``sb_caps``, else Safari and its Ogg support) — part of a
    prewarm's registry key, so a Safari prewarm that prepares nothing for
    ALAC never stands in for a Chrome one that needs the WAV."""
    view = (serve or {}).get("client")
    if view is None:
        return ""
    caps = _client_caps(view)
    if caps is not None:
        return "#caps:" + ".".join(sorted(caps))
    if _is_safari(view):
        return "#safari-old" if _safari_lacks_ogg(view) else "#safari"
    return ""


async def _prewarm_conversion(track_id: str, file_path: Path, ext: str,
                              serve: "dict | None") -> None:
    """Prepare a file ``stream_track`` converts rather than renders, exactly
    as the coming play will read it (``_serve_plan`` for the same client and
    hints): nothing for a file served as is (AAC to everyone, ALAC to a
    client that decodes it); the in-flight WAV (at the play's rate) for a
    plain play; the transcode cache entry for a ``format`` / ``maxBitRate``
    play.  Without ``serve`` (no client known): the plain play's WAV."""
    from soniqboom.core.conversion_cache import (
        get_cached as _gc, get_or_render, interest as _interest)
    tr = await get_track(track_id)
    if tr is None:
        return
    serve = serve or {}
    plan = await _serve_plan(
        serve.get("client") or _ClientView(None), tr, file_path, ext,
        target_format=serve.get("target_format"),
        max_bitrate_kbps=int(serve.get("max_bitrate_kbps") or 0),
        target_sample_rate=int(serve.get("target_sample_rate") or 0),
        force_transcode=False)
    if plan.kind == "direct":
        log.debug("Prewarm of %s skipped: served as is (%s)", track_id, plan.media_type)
        return
    if plan.kind == "inflight":
        await _drop_short_flac_wav(tr, file_path, track_id, plan.eff_rate)
        cache_key = _inflight_cache_key(track_id, plan.eff_rate)
        if await _gc(cache_key) is not None:
            return                       # already cached — prewarm is a no-op
        with _interest(_inflight_interest_key(track_id)):
            inflight = await _get_or_start_inflight_wav(
                track_id=track_id, src_path=file_path, track=tr,
                target_rate=plan.eff_rate, target_channels_hint=plan.channels_hint,
            )
            # Shielded: the pump is SHARED — a listener may be streaming the
            # growing file right now.  Cancelling this prewarm (FIFO cap,
            # /prewarm/retain) must only end the prewarm, never the pump
            # (which then finishes and caches, like every other prewarm —
            # unless a render needs its slot first).
            await asyncio.shield(inflight["pump_task"])
        return
    # Another codec / a bitrate cap: the very entry the play's background
    # fill would write (``stream_track``: same key, same encode).
    src_dur = float(getattr(tr, "duration", 0) or 0) or None
    await get_or_render(
        track_id=track_id, format_type="transcoded", subsong=0,
        codec=plan.eff_codec, target_rate=plan.eff_rate, bitrate=plan.eff_br or None,
        render_fn=lambda: _render_to_transcoded_flac(
            file_path, target_rate=plan.eff_rate, codec=plan.eff_codec,
            bitrate_kbps=plan.eff_br or None, source_duration=src_dur))


async def _prewarm_render_then_encode(track_id: str, file_path: Path, ext: str,
                                     subsong: "int | None", uade_named: bool, track,
                                     serve: dict) -> None:
    """``_do_prewarm_render``, then — for a rendered format the client plays
    in another codec / under a bitrate cap (Subsonic ``format=mp3``) — the
    transcode of that render it will read: the entry ``_serve_rendered``'s
    background fill writes (same key, same encode)."""
    from soniqboom.core import conversion_cache as _cc
    results: list = []
    tok = _cc.render_results.set(results)
    try:
        await _do_prewarm_render(track_id, file_path, ext, subsong,
                                 uade_named=uade_named, track=track, serve=serve)
    finally:
        _cc.render_results.reset(tok)
    if not (_is_rendered_ext(ext, uade_named)
            or (ext == ".dsf" and await _pb(_dsf_is_dreamcast, file_path))):
        return                          # a conversion: ``_prewarm_conversion`` did it
    xf = _rendered_xform(serve.get("target_format"),
                         int(serve.get("max_bitrate_kbps") or 0), 0.0)
    renders = [(k, p) for k, ft, p in results if ft != "transcoded"]
    if not xf.codec or not renders:
        return
    source_key, wav = renders[-1]
    variant, gain = await _rendered_transcode_variant(source_key, wav)
    _cc.pin(source_key)                 # (the WAV stays while it is encoded)
    try:
        await _cc.get_or_render(
            track_id=track_id, format_type="transcoded", subsong=0,
            codec=xf.codec, bitrate=xf.bitrate or None, variant=variant,
            render_fn=lambda: _render_to_transcoded_flac(
                Path(wav), codec=xf.codec, bitrate_kbps=xf.bitrate or None, gain=gain))
    finally:
        _cc.unpin(source_key)


def _prewarm_requester(request: Request, sb_session: str | None, u: str | None,
                       pw: str | None = None) -> str:
    """Opaque per-listener tag so ``/prewarm/retain`` only drops the CALLER's
    own speculative work, never another listener's.  ``pw`` is a per-page id
    the player sends, so two tabs of one browser (one session cookie) are two
    owners; a caller without one keeps the per-session tag."""
    import hashlib
    raw = (sb_session or (f"u:{u}" if u else "")
           or (request.client.host if request is not None and request.client else ""))
    if isinstance(pw, str) and pw:       # (a direct call may pass the Query default)
        raw = f"{raw}:{pw}"
    return hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _prewarm_enabled() -> bool:
    try:
        from soniqboom.core.data import get_store
        return bool(get_store().get_config("render_prewarm", True))
    except Exception:
        return True


def _is_rendered_ext(ext: str, uade_named: bool = False) -> bool:
    """Is this a RENDERED format (a replayer turns it into audio: SID, Amiga,
    trackers, chip formats, MIDI, AdLib …) rather than a native file or one
    ffmpeg converts (DSD, ALAC, AIFF, WavPack, Musepack …)?  ``ext`` is
    ``_render_ident``'s.  A bare ``.dsf`` counts as DSD — a Dreamcast rip is
    only known once the file is local (``_dsf_is_dreamcast`` reads its
    magic: ``PSF`` vs ``DSD ``).  Name-only, O(1)."""
    return bool(uade_named) or ext == ".imf" or any(ext in s for s in (
        _SID_EXTS, _MIDI_EXTS, _HVL_EXTS, _PSF_STREAM_EXTS, _SNDH_EXTS,
        _YM_EXTS, _SC68_EXTS, _UADE_EXTS, _ADLIB_EXTS, _TRACKER_EXTS,
        _GME_EXTS_STREAM))


def _prewarm_allowed(ext: str, uade_named: bool = False) -> bool:
    """May a track with this ``_render_ident`` verdict be prepared ahead?
    "Prepare upcoming tracks" (``render_prewarm``) gates the rendered
    formats only; conversions (DSD, ALAC, AIFF, …) are always prepared."""
    return _prewarm_enabled() or not _is_rendered_ext(ext, uade_named)


@router.post("/{track_id}/prewarm")
async def prewarm(
    track_id: str,
    subsong: int | None = Query(default=None, ge=0),
    priority: str = Query(default="ahead", pattern="^(next|ahead)$"),
    file_path: str | None = Query(default=None, alias="path"),
    pw: str | None = Query(default=None, max_length=64),
    hover: bool = Query(default=False),
    target_format: str | None = Query(default=None, alias="format", max_length=16),
    max_bitrate_kbps: int = Query(default=0, alias="maxBitRate", ge=0, le=2_500_000),
    level: str | None = Query(default=None, pattern="^measured$"),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
    request: Request = None,
):
    """Speculatively prepare a track's cached render in the background.

    Used by the player's look-ahead (the track that plays next, as soon as the
    current one is under way) and by hover-to-click.  ``priority=next`` jumps
    the background queue ahead of further lookahead and duration probes;
    hover-to-click sends the default ``ahead``, so it waits behind the next
    track and never fetches a remote file that isn't cached yet.
    Returns immediately with a status summary; the render happens off-request.
    Remote and archive-contained tracks are fetched/extracted exactly like
    playback would — a remote file not in the local cache yet only for
    ``priority=next``.  ``pw`` tags the calling page (see ``prewarm_retain``;
    a play of another track in that page retires its other prewarms).
    ``hover=1`` (the library's hover-to-click): the prewarm lapses after
    ``_HOVER_PREWARM_TTL_S`` unless a play or a look-ahead prewarm of the
    track took it over.
    With the ``render_prewarm`` setting off, rendered formats (retro, Amiga)
    are skipped; conversions (DSD, ALAC, AIFF, …) are still prepared.
    ``format`` / ``maxBitRate``: the play will ask for that conversion (the
    web player's streaming-quality setting) — prepared for a file the browser
    plays as it is too.
    ``level=measured``: the player levels without loudness tags ("Use
    loudness tags" off) — the next track is measured even when its file
    carries ReplayGain.
    """
    await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id, file_path):  # (library access)
        raise _track_missing(track_id)
    track_id = _library_twin(track_id) or track_id     # a collection tune that is a library file
    track = await get_track(track_id)
    if not track:
        if file_path:
            track = await _ingest_on_demand(track_id, file_path)
        if not track:
            raise _track_missing(track_id)

    ext, uade_named = _render_ident(track.path, track)
    # (called as a function — Subsonic, tests — the hints keep their defaults)
    target_format = target_format if isinstance(target_format, str) else None
    max_bitrate_kbps = max_bitrate_kbps if isinstance(max_bitrate_kbps, int) else 0
    want = (target_format or "").strip().lower()
    constrained = bool(max_bitrate_kbps) or (want not in ("", "raw"))
    if priority == "next" and not _is_rendered_ext(ext, uade_named):
        # The next track, a local file without ReplayGain (with it too, for
        # a player that ignores the tags): its loudness is measured now
        # (``core/loudness``), so it plays levelled.
        _loudness.request_native(track_id, tagged=isinstance(level, str) and level == "measured")
    # Native formats need no server-side prewarm — unless the play asks for a
    # conversion (``_do_prewarm`` → ``_serve_plan``: nothing for a file that
    # is served as it is all the same).
    if ext in NATIVE and not uade_named and not constrained:
        return {"status": "skipped", "reason": "native (no transcode needed)"}
    if getattr(track, "defect", None) == _unplayable.DEFECT and subsong is None:
        # Its renderer refused it twice (core/unplayable.py): nothing to
        # prepare — a click renders it again.
        return {"status": "skipped", "reason": "renderer refused it"}
    if not _prewarm_allowed(ext, uade_named):
        return {"status": "skipped", "reason": "prewarm disabled in settings"}
    # A remote file not yet in the local cache is fetched only for the track
    # that plays NEXT: hover and further lookahead must not pull whole
    # multi-hundred-MB archives or DSD files across the share.
    if priority != "next" and not _remote_bytes_local(track.path or ""):
        return {"status": "skipped", "reason": "remote lookahead"}

    prio = PRIO_NEXT if priority == "next" else PRIO_AHEAD
    who = _prewarm_requester(request, sb_session, u, pw)
    _WEBKIT_PREWARM.set(request is not None and _is_webkit(request))
    from soniqboom.core import catalogue
    if catalogue.is_catalogue_path(track.path) and not catalogue.is_cached(track.path):
        # A catalogue tune is fetched for ONE next-track prewarm per listener
        # (a newer one replaces it) — never for further lookahead, nor while
        # its archive is unreachable, nor when that would download a big file
        # whole (its play does).
        if _too_big_to_fetch_whole(track.path, track):
            return {"status": "skipped", "reason": "too large to prepare ahead"}
        from soniqboom.core.filesource import get_source as _get_source
        _croot = catalogue.root_of(track.path)
        if _croot and _get_source(_croot) is None:
            return {"status": "skipped", "reason": "source offline"}
        if not catalogue.permit_prewarm(track.path, who):
            return {"status": "skipped", "reason": "catalogue download limit"}
    return _schedule_prewarm(track_id, track, explicit_wire(subsong, request), prio, who,
                             ext, named=True,
                             serve=_prewarm_serve(request, target_format=target_format,
                                                  max_bitrate_kbps=max_bitrate_kbps),
                             hover=bool(hover))


# A hover-to-click prewarm (``POST /prewarm?hover=1``) lapses this long after
# it was asked for: cancelled, its render no longer wanted (it goes on only
# while no play needs its slot) — unless a look-ahead prewarm of the same
# track joined it.
_HOVER_PREWARM_TTL_S = 10.0
# The registry keys whose every request was a hover prewarm.
_prewarm_hover_only: set = set()


def _schedule_prewarm(track_id: str, track, subsong: "int | None", prio: int, who: str,
                      ext: str | None = None, *, named: bool = False,
                      serve: "dict | None" = None, hover: bool = False) -> dict:
    """Register one prewarm in the shared registry (the web player's
    ``POST /prewarm`` and Subsonic's next-track prewarm): join a task already
    running for the same (track, format, tune) — refreshing its recency and
    adding ``who`` as an owner — else start ``_do_prewarm``; then keep the
    registry within ``_PREWARM_CAP``, cancelling the oldest task whose track
    isn't pinned (recently played) first.  ``ext`` defaults to
    ``_render_ident``'s.  Callers apply their own gates (setting, native,
    remote lookahead) first.  Plain work on the event loop, no awaits.
    ``subsong``: the tune asked for, None for the file's default; without
    ``named`` (Subsonic, whose ``<id>~0`` is the bare id) a 0 is the default
    too.  ``serve`` (``_prewarm_serve``): the client and transcode hints of
    the coming play, for a file that is converted rather than rendered.
    Returns the endpoint's status summary."""
    if ext is None:
        ext = _render_ident(getattr(track, "path", "") or "", track)[0]
    if not named:
        subsong = subsong or None
    client_tag = "" if _is_rendered_ext(ext) else _prewarm_client_tag(serve)
    key = _prewarm_key(track_id, ext + _prewarm_serve_tag(serve) + client_tag, subsong)
    existing = _prewarm_tasks.get(key)
    if existing is not None and not existing.done():
        # Refresh recency — keep this task alive when capacity pressure hits.
        _prewarm_tasks.move_to_end(key)
        _prewarm_owner.setdefault(key, set()).add(who)
        if not hover:
            _prewarm_hover_only.discard(key)     # a look-ahead wants it now: no expiry
        return {"status": "already_running", "key": key}

    task = asyncio.create_task(
        _do_prewarm(track_id, track, subsong, prio) if serve is None
        else _do_prewarm(track_id, track, subsong, prio, serve=serve))
    _prewarm_tasks[key] = task
    _prewarm_owner[key] = {who}
    if hover:
        _prewarm_hover_only.add(key)

        def _expire(t=task) -> None:
            if _prewarm_tasks.get(key) is t and key in _prewarm_hover_only and not t.done():
                _prewarm_tasks.pop(key, None)
                _prewarm_owner.pop(key, None)
                _prewarm_hover_only.discard(key)
                t.cancel()
                log.debug("Hover prewarm %s lapsed", key)
        asyncio.get_running_loop().call_later(_HOVER_PREWARM_TTL_S, _expire)

    def _on_done(t: asyncio.Task) -> None:
        # Identity check: only pop if the registry still points at *this*
        # task.  A fresh prewarm for the same key may have arrived between
        # this task's completion and the callback running — popping
        # unconditionally would remove the SUCCESSOR (orphaning it from
        # the cap accounting + shutdown cleanup).
        if _prewarm_tasks.get(key) is t:
            _prewarm_tasks.pop(key, None)
            _prewarm_owner.pop(key, None)
            _prewarm_hover_only.discard(key)
    task.add_done_callback(_on_done)

    # FIFO cap: cancel the oldest in-flight prewarm if we're over budget.
    # Skip any prewarm whose track_id is currently pinned in the cache
    # (i.e. recently played) — those represent work the user is likely
    # still consuming, and cancelling them would force the next play to
    # re-render.  Falls back to plain FIFO if every task is pinned.
    from soniqboom.core.conversion_cache import _pin_refs as _cache_pinned
    while len(_prewarm_tasks) > _PREWARM_CAP:
        evict_key: str | None = None
        for k in _prewarm_tasks:
            # Prewarm key is ``"{track_id}::{ext}::{subsong}"``.
            # ``_pin_refs`` is a dict { cache_key -> refcount }; we iterate
            # the keys to mirror the legacy ``_pinned`` set semantics.
            tid = k.split("::", 1)[0]
            if not any(p.startswith(tid) for p in _cache_pinned):
                evict_key = k
                break
        if evict_key is None:
            # Everything left is pinned — fall back to oldest.
            evict_key = next(iter(_prewarm_tasks))
            log.debug("Prewarm cap reached + all pinned — cancelling %s anyway", evict_key)
        old_task = _prewarm_tasks.pop(evict_key)
        _prewarm_owner.pop(evict_key, None)
        _prewarm_hover_only.discard(evict_key)
        if not old_task.done():
            old_task.cancel()
            log.debug("Prewarm cap reached — cancelled %s", evict_key)

    return {"status": "queued", "key": key, "in_flight": len(_prewarm_tasks)}


@router.post("/prewarm/retain")
async def prewarm_retain(
    payload: dict = Body(...),
    pw: str | None = Query(default=None, max_length=64),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
    request: Request = None,
):
    """Drop the CALLER's queued prewarms for tracks no longer coming up.

    The player calls this when the listener skips or the queue changes, with
    the ids it still expects to play.  A prewarm still waiting for a slot (or
    fetching its source) is cancelled so CPU goes to what will actually play;
    one that is already rendering keeps going — its result is cached anyway.
    Ownership is per page (``pw``, one per tab): another listener's — or
    another tab's — prewarms are never touched."""
    await _require_stream_auth(request, sb_session, u, p, s, t)
    keep = payload.get("ids") if isinstance(payload, dict) else None
    if not isinstance(keep, list):
        return {"cancelled": 0}
    keep_ids = {str(x) for x in keep[:50]}
    who = _prewarm_requester(request, sb_session, u, pw)
    return {"cancelled": _retire_prewarms(who, keep_ids)}


def _retire_prewarms(who: str, keep_ids) -> int:
    """Drop owner ``who``'s prewarms of every track not in ``keep_ids``:
    cancel each no other owner still wants.  Returns how many were
    cancelled.  Plain work on the event loop, no awaits."""
    cancelled = 0
    for k in list(_prewarm_tasks):
        owners = _prewarm_owner.get(k) or set()
        if who not in owners or k.split("::", 1)[0] in keep_ids:
            continue
        owners.discard(who)
        if owners:                       # someone else still wants it
            continue
        task = _prewarm_tasks.pop(k, None)
        _prewarm_owner.pop(k, None)
        _prewarm_hover_only.discard(k)
        if task is not None and not task.done():
            task.cancel()
            cancelled += 1
    return cancelled


def _retire_page_prewarms(request, sb_session: "str | None", u: "str | None",
                          track_id: str) -> int:
    """A web player page (``pg``) started playing ``track_id``, another track
    than it played before: its prewarms for every other track — the
    look-ahead of the track it left, rows it hovered — are retired
    (``_retire_prewarms``; another page's or listener's never).  The player
    asks for the next look-ahead once this track is under way."""
    try:
        page = request.query_params.get("pg") or ""
    except Exception:                                   # noqa: BLE001
        return 0
    if not page or not _PAGE_ID_RE.fullmatch(page):
        return 0
    n = _retire_prewarms(_prewarm_requester(request, sb_session, u, page), {track_id})
    if n:
        log.debug("Play of %s retired %d prewarm(s) of its page", track_id, n)
    return n


# What a page that went away (``POST /stream/page-gone``) "plays" in
# ``_CLIENT_PLAYS``: no track, so every render it read counts as moved on.
_PAGE_GONE = "\x00page-gone"


@router.post("/page-gone")
async def page_gone(
    request: Request,
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
):
    """The web player's page is going away (closed, reloaded, navigated —
    player.js sends this on ``pagehide`` with its ``pg``): the renders it was
    reading count as moved on at once, as a skip in that page would — a
    reloaded page gets a new page id, and its old render must not hold a slot
    for the grace period — and its prewarms are retired (the player sends the
    same id as ``pw``).  204 always (a beacon reads no answer)."""
    await _require_stream_auth(request, sb_session, u, p, s, t)
    page = request.query_params.get("pg") or ""
    if _PAGE_ID_RE.fullmatch(page):
        _note_client_play(_client_tag(request, sb_session, u), _PAGE_GONE)
        # Nobody in that page wants its look-ahead any more — nor the prewarm
        # that started the track it was playing (kept while it played): a
        # render it read stops once nobody reads it (``_reap_idle_renders``).
        if _retire_prewarms(_prewarm_requester(request, sb_session, u, page), set()):
            _poke_slot_waiters()
    return Response(status_code=204)


@router.post("/probe-durations")
async def probe_durations(
    payload: dict = Body(...),
    sb_session: str | None = Cookie(default=None),
    request: Request = None,
):
    """Fill in real lengths for render-only tracks shown in the UI that still
    carry their default-duration placeholder — AdLib/id-IMF (180s) and GME
    chiptunes (NSF/SPC/GBS/VGM/… at sid_default_duration) — WITHOUT the user
    having to play them.

    The library calls this in the background for the placeholder rows currently
    on screen (any view — folder, search, smart, galaxy).  Each tune is rendered
    once (throwaway) to learn its length, which is persisted; the real seconds
    are returned as ``{track_id: seconds}`` so the client patches the rows in
    place.  Concurrency-limited so a big result set can't spike CPU, and naturally
    one-time (a probed/played track is no longer a placeholder, so it's skipped).
    With "Prepare upcoming tracks" (``render_prewarm``) off, rows whose length
    only a full render can tell (Amiga, HVL, SC68, PSF) are skipped — they get
    their length on first play — and are absent from the answer.
    """
    await _require_stream_auth(request, sb_session, None, None)
    ids = payload.get("track_ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list):
        return {}
    ids = _access.filter_ids([str(x) for x in ids][:200])   # cap the batch
    # Share the single low-priority background gate with web prewarm so probes
    # + prewarms in AGGREGATE never occupy the render slot reserved for a live
    # play (``_bg_render_sem`` = _RENDER_SLOTS-1; foreground never acquires it).
    pending: list[tuple[str, dict]] = []
    # "Prepare upcoming tracks" off = low power: no full renders (Amiga, HVL,
    # SC68, PSF) just to learn a length — those learn it on first play.
    full = _prewarm_enabled()

    async def _one(tid: str):
        # Each probe takes its own PRIO_PROBE slot around the render only —
        # resolving (and any download) happens before it.
        try:
            return tid, await _probe_one_rendered_duration(
                tid, sink=pending, allow_full_render=full)
        except Exception:
            return tid, None

    out = await asyncio.gather(*[_one(t) for t in ids])
    if pending:
        # ONE store write for the whole batch (one AOF record, one mutation
        # bump) instead of one per probed row.  Cosmetic: never fail on it.
        try:
            from soniqboom.core.store import get_store
            get_store().update_track_fields_batch(pending)
        except Exception:
            log.debug("probe-durations batch write failed", exc_info=True)
    return {tid: dur for tid, dur in out if dur and dur > 0}


async def _ingest_on_demand(track_id: str, file_path: str):
    """Extract metadata for a single file and upsert to store on-the-fly.

    Called when the stream endpoint receives a track_id that isn't in the
    store yet, but a ``path`` query parameter was provided (e.g. from the
    fstree browser).  This lets users play files immediately without waiting
    for a full library scan.

    Security: TWO gates protect against arbitrary file access.
    1. The path must hash to the expected ``track_id`` (uuid5).  Defeats
       a casual ``?path=/etc/passwd&track_id=fake-uuid`` attack.
    2. The path must resolve under one of the configured scan dirs.
       Defeats the more sophisticated attack where the caller computes
       ``uuid5(NAMESPACE_URL, "/etc/passwd")`` themselves and supplies a
       matching ``track_id`` — uuid5 is deterministic, so step 1 alone
       can be bypassed by anyone who reads the source.
    """
    from soniqboom.core.data import list_scan_dirs, path_hash, upsert_track
    from soniqboom.core.metadata import extract
    from soniqboom.models.track import Track

    # Verify the path produces the expected track_id
    expected_id = str(_uuid.uuid5(_uuid.NAMESPACE_URL, file_path))
    if expected_id != track_id:
        log.warning("On-demand ingest: path hash mismatch for %s", track_id)
        return None
    # Only a plain path (no ``.`` / ``..`` / empty segment): its row is filed
    # under the root its text names — ``<root A>/../<root B>/x`` would put a
    # second row of B's file under A, shown to the accounts that see only A
    # (library access, core/access.py).
    if not _access.is_plain(file_path):
        log.warning("On-demand ingest rejected — %s is not a plain path", track_id)
        return None

    # Containment check: resolve any symlinks, then ensure the resulting
    # path sits under one of the operator-configured scan roots.  ``::``
    # paths (zip-contained) are split on the outer archive first.  All
    # ``Path.resolve`` calls go through ``asyncio.to_thread`` — resolving
    # a path with a symlink chain on a slow share otherwise blocks the
    # event loop for 50-200 ms per call, and we make N+1 of them here.
    try:
        outer_path = file_path.split("::", 1)[0] if "::" in file_path else file_path
        resolved = await asyncio.to_thread(
            Path(outer_path).resolve, False,
        )
        roots = await list_scan_dirs()
        local_roots = [
            r for r in roots
            if not is_remote_path(str(r.get("path", "")))
        ]

        def _resolve_roots() -> list[Path]:
            return [Path(r["path"]).resolve(strict=False) for r in local_roots]

        allowed_roots = await asyncio.to_thread(_resolve_roots)
        contained = any(
            resolved == root or root in resolved.parents
            for root in allowed_roots
        )
        if not contained:
            log.warning(
                "On-demand ingest rejected — path %s is outside any scan dir",
                outer_path,
            )
            return None
    except (OSError, ValueError) as exc:
        log.warning("On-demand ingest containment probe failed for %s: %s",
                    file_path, exc)
        return None

    loop = asyncio.get_running_loop()

    def _do_extract():
        """Synchronous extraction — runs in thread pool."""
        p = Path(file_path)
        if '::' in file_path:
            from soniqboom.core.scanner import _extract_from_zip
            meta = _extract_from_zip(file_path, track_id)
            actual = Path(file_path.split('::')[0])
        else:
            meta = extract(p, track_id)
            actual = p
        try:
            meta.mtime = actual.stat().st_mtime
        except OSError:
            pass
        return meta

    try:
        meta = await loop.run_in_executor(None, _do_extract)
    except Exception as exc:
        log.error("On-demand ingest extraction failed for %s: %s", file_path, exc)
        return None

    # Compute dir hash from parent directory
    if '::' in file_path:
        parent = str(Path(file_path.split('::')[0]).parent)
    else:
        parent = str(Path(file_path).parent)
    dir_h = path_hash(parent)

    # The owning scan root: the innermost registered root holding the file
    # (an archive member: its archive), component-wise — the scanner's rule
    # (``scanner._innermost_root``; ``list_scan_dirs`` already leaves out the
    # roots being removed, which own nothing).  A bare prefix test gave
    # ``/Music2/x`` to ``/Music`` and a nested file to an outer root listed
    # first: that root's next scan then pruned the row as an orphan.
    root_h = ""
    try:
        from soniqboom.core.scanner import _innermost_root
        owner = _innermost_root(outer_path,
                                [str(r.get("path") or "") for r in local_roots
                                 if r.get("path")])
        if owner is not None:
            root_h = path_hash(owner)
    except Exception:
        pass

    meta_dict = meta.model_dump()
    meta_dict["dir_hash"] = dir_h
    meta_dict["scan_root_hash"] = root_h
    raw_art = meta_dict.pop("cover_art", None)
    meta_dict["cover_art"] = f"/api/art/{meta.id}" if raw_art else None

    try:
        track = Track(**meta_dict, embedding=[])
        await upsert_track(track)
        log.info("On-demand ingest: %s → %s", track.title or file_path, track_id[:12])
        from soniqboom.core import game_titles
        if '::' in file_path and game_titles.platforms_for(track.format)[0]:
            # A retro archive member: its game may come from the archive's name.
            game_titles.schedule()
        return track
    except Exception as exc:
        log.error("On-demand ingest upsert failed for %s: %s", file_path, exc)
        return None


async def _stream_scrypt_check(store, u: str, plain: str):
    """The scrypt fallback of a ``p=`` stream sign-in, off the event loop.

    Shares /rest's 2-slot gate (``subsonic._scrypt_semaphore``), so a burst of
    wrong passwords queues there instead of blocking the loop for ~60 ms each
    or starting many ~32 MB scrypt workers at once; and /rest's callable
    (``subsonic._p_authenticate``): misses count in the ``p`` lockout scope, so
    a device stuck on a stale password can't lock the web login."""
    from soniqboom.api import subsonic as _ss
    from soniqboom.core.users import _REQUEST_CLIENT
    client = _REQUEST_CLIENT.get()

    async def check():
        # (and its per-client cap: a flood from one address is refused at
        # once; the same password on parallel Range requests shares one check)
        async with _ss._scrypt_turn(client) as ok:
            if not ok:
                return None
            return await asyncio.to_thread(_ss._p_authenticate(store), u, plain)
    return await _ss._single_flight_scrypt(client, u, plain, check)


async def _require_stream_auth(
    request: Request,
    sb_session: str | None,
    u: str | None,
    p: str | None,
    s: str | None = None,
    t: str | None = None,
) -> None:
    """Stream endpoint must be auth-gated: a track URL is otherwise a
    capability that anyone on the same network can exploit.  We accept

      • SoniqBoom session cookie       (browser SPA)
      • Subsonic-style ``?u=&p=``       (plain or ``enc:hex``)
      • Subsonic-style ``?u=&s=&t=``    (md5 token mode — Amperfy,
                                         DSub, Symfonium, play:Sub …)

    The Subsonic redirect path (``/rest/stream.view`` → ``/api/stream/{id}``)
    only works if every Subsonic auth mode the spec allows survives the
    307.  Before token mode was wired up here, Amperfy logged in fine
    against ``/rest/ping.view`` (handled inside subsonic.py with token
    support), then got 401 the moment it tried to actually stream a
    track — silent breakage from the user's perspective.

    **Cookie short-circuits first** — checking the session is a constant-
    time dict lookup; a typical Subsonic stream produces 8+ Range requests
    so calling scrypt on every one of them (~80 ms each) would block the
    event loop for nearly a second per track switch.  Pen-test #1 P0-2.
    Every check is O(1) on the loop except a ``p=`` that misses both fast
    paths: that one scrypt runs in a worker thread (``_stream_scrypt_check``).
    ``p=`` follows /rest's lockout rules: refused while the main or the ``p``
    scope is locked, and its misses count in the ``p`` scope only."""
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        # (store not initialised: very early boot — nothing is open)
        raise HTTPException(503, "SoniqBoom is starting — try again in a moment.")
    if sb_session:
        user = store.lookup_session(sb_session)
        if user and user.enabled:
            _access.bind_user(user)     # (what the account sees — core/access.py)
            return
    _is_locked = getattr(store, "is_locked", None)
    if u:
        # (the lockout counts per client address — core/users.py)
        from soniqboom.api.subsonic import _bind_auth_client, _note_signed_in
        _bind_auth_client(request)
    if u and p:
        # Subsonic-style password.  ``enc:hex(plain)`` is the canonical
        # obfuscation; reject malformed hex with a clean 401 instead of
        # leaking a 500 + traceback (pen-test #2 P0-1).
        if p.startswith("enc:"):
            try:
                plain = bytes.fromhex(p[4:]).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                raise HTTPException(401, "Malformed enc: password.")
        else:
            plain = p
        # Fast paths first, both O(1), both refused for a locked-out account
        # (the same rules as /rest — subsonic._resolve_user):
        #   1. the Subsonic API password — a constant-time compare against the
        #      stored value, which is the app password set via PUT
        #      /api/me/subsonic-password, or the login password seeded ONCE on
        #      the first successful login while it was unset (never re-synced);
        #   2. a login password this process already verified with scrypt
        #      (``check_cached_password``) — one scrypt per process, then O(1).
        # Only a miss on both pays the scrypt check (~60 ms, and the
        # last-login bookkeeping) — off the loop, behind /rest's gate.
        import hmac as _hmac
        from soniqboom.core import sso as _sso
        cand = store.get_by_username(u) if hasattr(store, "get_by_username") else None
        if _sso.account_password_refused(cand):
            # "Password sign-in for administrators only" (as /rest): only a
            # generated app password; the account password is never checked,
            # and the refusal takes a wrong password's scrypt time.
            locked = bool(_is_locked and (_is_locked(u) or _is_locked(u, "p")))
            if (cand.enabled and not locked
                    and _sso.is_app_password(store, cand)
                    and _hmac.compare_digest(plain.encode("utf-8"),
                                             cand.subsonic_password.encode("utf-8"))):
                _note_signed_in(store, u)
                _access.bind_user(cand)
                return
            note = getattr(store, "note_failed_attempt", None)
            if note is not None and not locked:     # (no counting while locked)
                note(u, "p")
            from soniqboom.api.subsonic import _scrypt_burn
            from soniqboom.core.users import _REQUEST_CLIENT
            await _scrypt_burn(_REQUEST_CLIENT.get(), plain)
            raise HTTPException(401, "Sign in to stream tracks. " + _sso.STREAM_PASSWORD_HINT)
        if cand and cand.enabled and not (
                _is_locked and (_is_locked(u) or _is_locked(u, "p"))):
            if (cand.subsonic_password
                    and _hmac.compare_digest(plain.encode("utf-8"),
                                             cand.subsonic_password.encode("utf-8"))):
                _note_signed_in(store, u)
                _access.bind_user(cand)
                return
            cached = getattr(store, "check_cached_password", None)
            if cached is not None and cached(u, plain) is not None:
                _note_signed_in(store, u)
                _access.bind_user(cand)
                return
        signed = await _stream_scrypt_check(store, u, plain)
        if signed:
            # (the account the check signed in — fails closed to "nothing"
            # when it can't be told)
            who = signed if hasattr(signed, "role") else store.get_by_username(u)
            _access.bind(_access.for_user(who) if who is not None
                         else _access.LibraryAccess((), ()))
            return
    if u and s is not None and t is not None:
        # Subsonic token mode.  The token is md5(subsonic_password + salt);
        # we recompute and constant-time compare.  Same convention every
        # Subsonic-compatible server uses — see subsonic._resolve_user —
        # including its own lockout scope: wrong tokens (or an unknown user)
        # count as failed guesses, and a locked-out user is refused even with
        # a right one.  A right token for a disabled account is refused
        # without counting as a guess.
        from soniqboom.api.subsonic import _token_check_allowed
        if not _token_check_allowed(store, u):
            raise HTTPException(401, "Sign in to stream tracks.")
        import hashlib as _hashlib
        import hmac as _hmac
        from soniqboom.core import sso as _sso
        cand = store.get_by_username(u) if hasattr(store, "get_by_username") else None
        # (a secret that is the login password's copy is the account
        # password — refused under "Password sign-in for administrators only")
        if cand and cand.subsonic_password and not (
                _sso.account_password_refused(cand) and not _sso.is_app_password(store, cand)):
            expected = _hashlib.md5(
                (cand.subsonic_password + s).encode("utf-8")
            ).hexdigest()
            if _hmac.compare_digest(expected.lower(), t.lower()):
                if cand.enabled:
                    _note_signed_in(store, u)
                    _access.bind_user(cand)
                    return
                raise HTTPException(401, "Sign in to stream tracks.")
        note = getattr(store, "note_failed_attempt", None)
        if note is not None:
            note(u, "token")
    from soniqboom.core import sso as _sso
    if u and _sso.password_hidden():
        # (the same text for every account name: it tells nothing about one)
        raise HTTPException(401, "Sign in to stream tracks. " + _sso.STREAM_PASSWORD_HINT)
    raise HTTPException(401, "Sign in to stream tracks.")


def _remote_cached_copy(scan_root: str, remote_path: str, ident=None) -> "Path | None":
    """The remote cache's local copy of ``remote_path`` when it holds one of
    the version ``ident`` names (what ``RemoteCache.fetch`` returns first),
    else None — a copy of another version is dropped then.  Blocking: run on
    the playback pool, with the turn of the folder the copies are in (it
    never touches the share)."""
    try:
        from soniqboom.core.remote_cache import get_cache
        cache = get_cache()
        if not cache.peek_cached(scan_root, remote_path):
            return None
        return cache.get_cached(scan_root, remote_path, ident=ident)
    except Exception:                       # noqa: BLE001 — fetch decides then
        return None


async def _remote_play_ident(track, source, scan_root: str,
                             remote_path: str) -> "tuple[int, float] | None":
    """The remote file's ``(size, mtime)`` a cached copy must have been made
    from (``RemoteCache.get_cached``): the track record's, which every
    freshness poll keeps current — no request to the share.  A record that
    knows neither (an old ingest) is completed by one stat of the file (5 s
    at most), only when a copy is cached; None when that fails (the copy
    plays as it is)."""
    size = int(getattr(track, "file_size", 0) or 0)
    mtime = float(getattr(track, "mtime", 0) or 0)
    if size > 0 or mtime > 0:
        return size, mtime
    from soniqboom.core.remote_cache import get_cache
    if source is None or not get_cache().peek_cached(scan_root, remote_path):
        return None
    memo = _REMOTE_IDENT_MEMO.get((scan_root, remote_path))
    if memo is not None and time.monotonic() - memo[0] < _REMOTE_IDENT_MEMO_S:
        return memo[1]
    try:
        # (on the playback threads, with the share's turn: never behind the
        # scans' transfers on the default executor)
        st = await asyncio.wait_for(_playback_io.run(
            _playback_io.mount_key(scan_root),
            functools.partial(source.stat, remote_path, lane="stream")), timeout=5.0)
    except Exception:                       # noqa: BLE001 — share slow / file gone: fetch decides
        return None
    got = (int(getattr(st, "size", 0) or 0), float(getattr(st, "mtime", 0) or 0))
    _REMOTE_IDENT_MEMO[(scan_root, remote_path)] = (time.monotonic(), got)
    _REMOTE_IDENT_MEMO.move_to_end((scan_root, remote_path))
    while len(_REMOTE_IDENT_MEMO) > 2048:
        _REMOTE_IDENT_MEMO.popitem(last=False)
    return got


# ``_remote_play_ident``'s stats of files whose record knows no identity:
# (share, path) → (when, (size, mtime)) — one stat per file per few minutes,
# not per play.  Bounded.
_REMOTE_IDENT_MEMO: "OrderedDict[tuple[str, str], tuple[float, tuple[int, float]]]" = OrderedDict()
_REMOTE_IDENT_MEMO_S = 300.0


async def _resolve_play_source(track_id: str, track, *,
                               lane: str = "stream") -> tuple[Path, str, bool, str | None]:
    """Turn a track's stored path into a LOCAL file a renderer can open:
    remote shares are fetched to the remote cache, archive members extracted
    (with their Amiga name and companion halves restored), loose remote uade
    modules / AdLib tunes materialized beside their companions.

    Returns ``(path, ext, uade_named, pin_id)``.  ``pin_id`` is set when an
    extraction was pinned against eviction — the caller MUST ``_zip_unpin``
    it once done with ``path``.  Shared by playback and prewarm so a prewarm
    renders exactly what playback would (a render prepared differently from
    the one playback expects poisons the shared cache entry).

    ``lane`` is the remote-read priority lane every fetch uses: playback keeps
    ``"stream"``; a prewarm passes ``"scan"`` so speculative downloads never
    ride the lane a listener's play is waiting on.
    """
    path_str = track.path
    # ZIP-cache pin holder.  Initialise BEFORE the path-resolution branches
    # so the cleanup function (line ~2445) can reference it regardless of
    # which branch ran.  Without this default the remote (smb:// / ftp://)
    # branch never set the variable → UnboundLocalError → every remote
    # track 500'd on first byte (validation finding 2026-05-21).
    _zip_track_id_for_unpin: str | None = None

    # A catalogue tune (core/catalogue.py): a PLAY (the stream lane) opens the
    # fetch window for its file + companions; any other lane (prewarm — which
    # opens its own budgeted window —, /extended) reads only what is cached.
    from soniqboom.core import catalogue as _catalogue
    _is_catalogue = _catalogue.is_catalogue_path(path_str)
    if _is_catalogue:
        if not path_str.split("::", 1)[0].lower().endswith(".zip"):
            _refuse_cache_flood(path_str, track)  # (an LHA opens whole: before its permit)
        if lane == "stream":
            if not _catalogue.is_cached(path_str):
                # Unreachable archive: answer before the play spends a slot of
                # the download budget.
                from soniqboom.core.filesource import get_source as _get_source
                _croot = _catalogue.root_of(path_str)
                if _croot and _get_source(_croot) is None:
                    raise _offline_error(_croot)
            if not _catalogue.permit_play(path_str):
                raise HTTPException(
                    429, "Too many new downloads from the online collections in the "
                         "last minutes — try again shortly.")
        elif not _catalogue.fetch_ok(path_str, "scan") and not _catalogue.allowed(
                *(_catalogue_split(path_str))):
            raise HTTPException(409, "Not fetched from the catalogue yet")
        # A package of an online collection (an archive listed as one row):
        # opened now, on this play's grant — the member it became plays.
        _member_path = await _catalogue_expand(track_id, path_str, lane)
        if _member_path is not None and _member_path != path_str:
            path_str = _member_path
            track = await get_track(track_id) or track
        if (lane != "stream" and "::" in path_str and not _catalogue.is_cached(path_str)
                and _catalogue_size(track) > _CATALOGUE_WHOLE_MAX):
            # A big tune inside a ZIP (read by ranges, so never "too big" as
            # a package): fetched for its play only — not for a prewarm, a
            # Track Info read or a list read.
            raise HTTPException(413, "Too large to prepare ahead — it downloads when played")
        _refuse_cache_flood(path_str, track)

    from soniqboom.core.filesource import is_member_path, split_member
    if is_remote_path(path_str) and is_member_path(path_str):
        # Remote ZIP member — ``ftp://host/share:/path/x.zip::member``.  Fetch
        # the OUTER archive to the local remote-cache, then extract the member
        # with the same machinery a local zip uses.  Handled before the generic
        # remote branch so the ``::member`` suffix isn't fetched as a literal
        # file name.
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        if not remote_path or "::" not in remote_path:
            raise HTTPException(400, "Remote archive path is malformed")
        source = get_source(scan_root)
        zip_rel, _member = split_member(remote_path) or remote_path.split("::", 1)
        if source is None and not (
                get_cache().peek_cached(scan_root, zip_rel)
                or _remote_zip.cached_subset(scan_root, zip_rel, _member) is not None):
            raise _offline_error(scan_root)     # (cached bytes play while it's down)
        loop = asyncio.get_running_loop()
        try:
            # Only the member's bytes (and its companions) when the archive
            # isn't cached — not the whole archive (``core.remote_zip``).
            _local_zip = await loop.run_in_executor(
                None, functools.partial(
                    _remote_zip.archive_for_member, scan_root, zip_rel, _member,
                    source, lane=lane, companion=_archive_companion_filter(_member),
                    max_whole=_remote_cache_half() if _is_catalogue else None),
            )
        except _remote_zip.TooLargeToFetch as exc:
            raise HTTPException(413, f"Too large to download: {exc}.")
        except Exception as exc:
            if source is None:                  # its cached copy went meanwhile
                raise _offline_error(scan_root)
            if _is_file_not_found(exc):
                raise HTTPException(404, "Archive missing on source (rescan to refresh)")
            log.warning("Remote archive fetch failed for %s: %s", path_str, exc)
            raise HTTPException(502, "Could not fetch archive from network share")
        path = await _get_or_extract_zip_member(
            f"{_local_zip}::{_member}", track_id,
            bank_fallback=(_make_zip_bank_fallback(remote=(zip_rel, source), lane=lane)
                           if source is not None else None),
        )
        if path is None:
            raise HTTPException(404, "Track missing inside the archive")
        _zip_pin(track_id)
        _zip_track_id_for_unpin = track_id
    elif is_remote_path(path_str):
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        if not remote_path:
            raise HTTPException(400, "Remote path is malformed")
        source = get_source(scan_root)
        if source is None:
            # Not connected (down since startup): a copy in the remote cache
            # still plays.
            cached = get_cache().get_cached(scan_root, remote_path)
            if cached is None:
                raise _offline_error(scan_root)

        # Try once; on failure ask the source to rebuild its connection and
        # retry ONE more time.  The source's own _connect already does
        # short inline retries, so this is the second tier: a brand-new
        # TCP session in case the pooled connection has been torn down
        # by the peer (FTP idle timeout, SMB session expire, router NAT flush).
        if source is None:
            path = cached
        else:
            loop = asyncio.get_running_loop()
            # The version the copy must be of (a file replaced at its source
            # is fetched again once a poll has seen it).  An online
            # collection's files never change in place — not checked.
            ident = (None if _is_catalogue
                     else await _remote_play_ident(track, source, scan_root, remote_path))
            try:
                # A copy already in the remote cache is looked up on the
                # playback pool: a cached play never queues behind the scans'
                # transfers on the default executor (``fetch`` returns the
                # same copy, after the same lookup).
                path = await _pb_at(get_cache().root, _remote_cached_copy, scan_root,
                                    remote_path, ident)
                if path is None:
                    path = await loop.run_in_executor(
                        None, functools.partial(get_cache().fetch, scan_root, remote_path,
                                                source, lane=lane, ident=ident),
                    )
            except Exception as exc:
                # File-not-found is a different class than "upstream broken":
                # it means the share is reachable and authenticated but the
                # specific path no longer exists (file moved/renamed/deleted
                # since the last scan).  Mapping it to 404 lets the player's
                # error toast say "Track or file missing on disk (rescan to
                # refresh)" instead of the misleading generic 502.  Reconnect
                # would be pointless — the file still won't be there.
                if _is_file_not_found(exc):
                    log.info("Remote file missing for %s: %s", path_str, exc)
                    # The track exists in our index but is gone on the source —
                    # almost always means files were added/moved/deleted on
                    # the share since the last walk.  Fire a background
                    # freshness poll for this share NOW (the user is actively
                    # trying to listen, they'll appreciate the immediate
                    # refresh).  Fire-and-forget — the 404 response goes
                    # back to the client without waiting on the scan.
                    try:
                        from soniqboom.core import remote_freshness
                        asyncio.create_task(
                            remote_freshness.check_now(scan_root, reason="stream_404"),
                            name=f"freshness.stream_404[{scan_root}]",
                        )
                    except Exception:
                        log.debug("freshness.check_now scheduling failed", exc_info=True)
                    raise HTTPException(404, _missing_on_source(path_str))
                _offline = getattr(source, "is_offline", None)
                if _offline is not None and _offline():
                    # A source that holds itself offline after this failure (a
                    # catalogue's archive): no reconnect-and-retry against it.
                    log.info("Remote fetch failed for %s (%s: %s) — source offline",
                             path_str, type(exc).__name__, exc)
                    raise _offline_error(scan_root)
                log.info(
                    "Remote fetch failed for %s (%s: %s) — attempting reconnect",
                    path_str, type(exc).__name__, exc,
                )
                # Cap the reconnect at 10 s so a genuinely-dead host doesn't
                # hold the request open for the full 46 s worst-case (3 attempts
                # × 15 s connect timeout + backoff).
                try:
                    recovered = await asyncio.wait_for(
                        loop.run_in_executor(None, source.reconnect),
                        timeout=10.0,
                    )
                except Exception:
                    # TimeoutError (3.11+ aliased from asyncio.TimeoutError) plus
                    # anything source.reconnect itself might raise — either way
                    # the retry failed.
                    recovered = False
                if recovered:
                    try:
                        path = await loop.run_in_executor(
                            None, functools.partial(get_cache().fetch, scan_root,
                                                    remote_path, source, lane=lane,
                                                    ident=ident),
                        )
                        log.info("Remote fetch recovered after reconnect for %s", path_str)
                    except Exception as exc2:
                        log.warning(
                            "Remote fetch failed after reconnect for %s: %s",
                            path_str, exc2,
                        )
                        if _is_file_not_found(exc2):
                            # Same trigger as above — second confirmation that the
                            # file is genuinely gone on the source warrants a poll.
                            try:
                                from soniqboom.core import remote_freshness
                                asyncio.create_task(
                                    remote_freshness.check_now(scan_root, reason="stream_404"),
                                    name=f"freshness.stream_404[{scan_root}]",
                                )
                            except Exception:
                                log.debug("freshness.check_now scheduling failed", exc_info=True)
                            raise HTTPException(404, _missing_on_source(path_str))
                        raise HTTPException(502, f"Could not fetch remote file: {exc2}")
                else:
                    log.warning("Remote fetch failed for %s: %s", path_str, exc)
                    raise HTTPException(502, f"Could not fetch remote file: {exc}")
    elif '::' in path_str:
        # ZIP-contained file (supports nested zips via outer.zip::inner.zip::track.mod)
        #
        # Each HTTP Range request from a browser used to re-extract the
        # entire archive into a temp file and unlink it on response close.
        # On a 30 MB FLAC inside a ZIP that meant ~30 MB of disk I/O per
        # range — and Firefox / Chrome issue 5–20 range requests during
        # normal playback (preload, seek, mid-track buffer top-up).
        # Result: the player appeared to "buffer" constantly.
        #
        # Cache the extraction at a stable path keyed by track_id and
        # invalidate via the outer-zip mtime so a ZIP rebuild forces a
        # fresh extract.  Reused across every Range request for the
        # lifetime of the on-disk archive.
        # (An archive on a local drive known to be offline: answered at once,
        # never a stat on the event loop — see _known_offline_local_root.)
        root = await _known_offline_local_root(track)
        if root:
            raise _offline_error(root)
        path = await _get_or_extract_zip_member(
            path_str, track_id,
            bank_fallback=_make_zip_bank_fallback(local_zip=path_str.split("::")[0]),
        )
        if path is None:
            # An archive on a drive / mount that is offline is not "missing".
            root = await _offline_root_for(track)
            if root:
                raise _offline_error(root)
            raise HTTPException(410, "ZIP archive not found or unreadable")
        # Pin the extract for the duration of the response so eviction
        # can't unlink a file we're mid-stream.  Unpin runs in the
        # response's BackgroundTask below.
        _zip_pin(track_id)
        _zip_track_id_for_unpin = track_id
    else:
        path = Path(path_str)
        root = await _known_offline_local_root(track)
        if root:
            raise _offline_error(root)
        if not await _pb(path.exists):
            # An ejected drive / dropped mount is not a missing file: say the
            # source is offline (checked only on this failure path).
            root = await _offline_root_for(track)
            if root:
                raise _offline_error(root)
            raise HTTPException(410, f"File not found on disk: {track.path}")

    # Amiga prefix-form names (mdat.song) carry no token extension — detect by
    # name so they route to uade below.  ``_render_ident`` also keeps AdLib
    # (AMUSIC ``star.amd`` etc.) out of the uade path — see its docstring.
    ext, _uade_named = _render_ident(path_str, track)

    # Loose (non-zip) uade modules on a remote share: materialize module +
    # companion halves (TFMX smpl.X …) into one dir, mirroring AdLib below.
    from soniqboom.core.filesource import is_member_path as _is_member
    if (is_remote_path(path_str) and not _is_member(path_str)
            and (_uade_named or ext in _UADE_EXTS) and ext != ".ahx"):
        try:
            from soniqboom.core.filesource import get_source, parse_remote_path
            _sr, _rp = parse_remote_path(path_str)
            _src = get_source(_sr)
            if _src is not None:
                _mat = await _materialize_loose_remote_uade(track_id, _sr, _rp, _src,
                                                            lane=lane)
                if _mat is not None:
                    path = _mat
                    _zip_pin(track_id)
                    _zip_track_id_for_unpin = track_id
        except Exception as exc:
            log.info("Loose UADE companion materialize failed for %s: %s", path_str, exc)

    # Loose (non-zip) AdLib tunes on a remote share need their companion bank
    # materialized in the same dir; the per-file fetch above split them apart.
    # Re-point ``path`` to a dir holding tune + bank (no-op if no bank sibling).
    if (is_remote_path(path_str) and not _is_member(path_str)
            and ext in _ADLIB_COMPANION_GLOBS):
        try:
            from soniqboom.core.filesource import get_source, parse_remote_path
            _sr, _rp = parse_remote_path(path_str)
            _src = get_source(_sr)
            if _src is not None:
                _mat = await _materialize_loose_remote_adlib(
                    track_id, _sr, _rp, _src, _ADLIB_COMPANION_GLOBS[ext], lane=lane,
                )
                if _mat is not None:
                    path = _mat
                    # Pin so a concurrent clear/eviction can't rmtree the bank
                    # mid-render (mirrors the zip-member play paths).
                    _zip_pin(track_id)
                    _zip_track_id_for_unpin = track_id
        except Exception as exc:
            log.info("Loose AdLib companion materialize failed for %s: %s", path_str, exc)

    if _is_catalogue:
        # First play of a catalogue tune: read its own metadata (length,
        # checksum, tags) from the local copy into the library row — a 2SID /
        # 3SID tune's chip count at once, before its render is decided.
        try:
            from soniqboom.core import online_catalog
            try:
                await online_catalog.note_local_copy(track_id, path)   # (Modland's too)
            except asyncio.CancelledError:
                if _zip_track_id_for_unpin is not None:   # (its pin never reaches the caller)
                    with contextlib.suppress(Exception):
                        _zip_unpin(_zip_track_id_for_unpin)
                raise
        except Exception:                               # noqa: BLE001
            log.debug("catalogue merge scheduling failed", exc_info=True)
    return path, ext, _uade_named, _zip_track_id_for_unpin


_INFO_READS: set[str] = set()
_INFO_READ_TASKS: set = set()

# A catalogue file bigger than this is never downloaded WHOLE for Track Info
# or a next-track prewarm (a play still is — the listener's choice — and a
# natively playable one streams while it downloads): scene.org holds hundreds
# of 100+ MB mixes and a 3.9 GB WAV.  Track Info reads such a file's tags by
# ranges (its head and tail) instead.
_CATALOGUE_WHOLE_MAX = 48 * 1024 * 1024
_TAG_HEAD = 1024 * 1024
_TAG_TAIL = 2 * 1024 * 1024
_TAG_ID3_MAX = 16 * 1024 * 1024         # an ID3 tag up to this is read whole
_RANGED_TAG_EXTS = frozenset({".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".wav",
                              ".aif", ".aiff", ".wv", ".mpc", ".mpg"})
_RANGED_INFO_DONE: set[str] = set()
# A natively playable catalogue file at least this big streams while it
# downloads (``_maybe_remote_progressive``) instead of playing only once whole.
_CATALOGUE_PROGRESSIVE_MIN = 8 * 1024 * 1024


def _catalogue_size(track) -> int:
    try:
        return int(getattr(track, "file_size", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _catalogue_fetch_size(path_str: str, track) -> int:
    """The bytes fetching catalogue track ``path_str`` takes: the file, a
    ZIP member's own bytes, or the whole package of an LHA member (an LHA is
    read whole)."""
    size = _catalogue_size(track)
    outer = path_str.split("::", 1)[0]
    if "::" in path_str and not outer.lower().endswith(".zip"):
        try:
            from soniqboom.core import online_catalog
            cat = online_catalog.owner_of(path_str)
            e = cat.entry(cat.rel_of(outer)) if cat is not None else None
            if e is not None:
                size = int((e[1] or {}).get("approx") or e[0] or 0)
        except Exception:                               # noqa: BLE001
            pass
    return size


def _remote_cache_half() -> int:
    """Half the remote cache's size — a catalogue download bigger than that
    is refused: kept, it would push everything else out of the cache."""
    try:
        from soniqboom.core.remote_cache import get_cache
        return get_cache().whole_download_limit
    except Exception:                                   # noqa: BLE001
        return 1 << 30


def _refuse_cache_flood(path_str: str, track) -> None:
    """Raise 413 for a catalogue download bigger than half the remote cache
    (kept, it would push everything else out).  A big file the browser plays
    as it is streams from the archive instead (``_catalogue_passthrough``)."""
    from soniqboom.core import catalogue
    if catalogue.is_cached(path_str):
        return
    need = _catalogue_fetch_size(path_str, track)
    if need > _remote_cache_half():
        raise HTTPException(
            413, f"Too large to download ({need // (1024 * 1024)} MB): more than half of the "
                 "remote cache (Settings › Storage & backup › Remote cache). It plays only as it is, "
                 "straight from the archive.")


def _too_big_to_fetch_whole(path_str: str, track) -> bool:
    """Would Track Info / a prewarm download a big catalogue file WHOLE —
    a big loose file, or a big LHA package (one lists its tunes only whole;
    a big ZIP is read by ranges)?"""
    from soniqboom.core import catalogue
    if not catalogue.is_catalogue_path(path_str) or catalogue.is_cached(path_str):
        return False
    outer = path_str.split("::", 1)[0]
    if outer.lower().endswith(".zip"):
        return False                     # a ZIP: its directory / a member by ranges
    return _catalogue_fetch_size(path_str, track) > _CATALOGUE_WHOLE_MAX


def catalogue_read_for_info(track_id: str, track, owner: str) -> None:
    """Track Info opened on a catalogue tune not read yet: fetch that ONE
    file (like a next-track prewarm: its own budgeted window per listener,
    the download rate limit applies) and read it (``merge_after_play``) in
    the background — the open page then takes its tune list, length and
    tags (``track_updated``).

    Why only here, and never for a list on screen: an externally managed
    collection (the Modland catalogue, or any other ``core/catalogue`` root)
    is someone else's server.  Its files are fetched only on the listener's
    intent — a play, the next-track prewarm, opening a tune's Track Info —
    never to decorate a list being scrolled (that would be one request per
    row).  What its indexes already tell (``modland_catalog.
    refill_unplayed``) is used without any fetch.  No-op for any other
    path, a tune already read, a read running, an offline archive or a
    full download budget."""
    from soniqboom.core import catalogue
    path_str = str(getattr(track, "path", "") or "")
    if (track_id in _INFO_READS or not catalogue.is_catalogue_path(path_str)
            or not _catalogue_unmerged(track)):
        return
    if _too_big_to_fetch_whole(path_str, track):
        # Never downloaded whole for Track Info: its tags by ranges, when its
        # format keeps them at its head / tail; a big package opens on its play.
        if (Path(path_str).suffix.lower() in _RANGED_TAG_EXTS and "::" not in path_str
                and track_id not in _RANGED_INFO_DONE and not _read_by_ranges(track)):
            _ranged_tag_read_for_info(track_id, track, owner)
        return
    if not catalogue.is_cached(path_str):
        from soniqboom.core.filesource import get_source as _get_source
        root = catalogue.root_of(path_str)
        if root and _get_source(root) is None:
            return
        if not catalogue.permit_prewarm(path_str, f"info:{owner}"):
            return
    _INFO_READS.add(track_id)

    async def _read() -> None:
        pin = None
        try:
            _p, _e, _n, pin = await _resolve_play_source(track_id, track, lane="scan")
        except Exception as exc:                        # noqa: BLE001
            log.debug("catalogue read for Track Info of %s failed: %s", track_id, exc)
        finally:
            if pin:
                try:
                    _zip_unpin(pin)
                except Exception:                       # noqa: BLE001
                    pass
            _INFO_READS.discard(track_id)
    t_ = asyncio.get_running_loop().create_task(_read(), name=f"catalogue-info-read[{track_id}]")
    _INFO_READ_TASKS.add(t_)
    t_.add_done_callback(_INFO_READ_TASKS.discard)


def _read_by_ranges(track) -> bool:
    """Did a ranged read give this big catalogue file its length already (an
    earlier run's: no index gives one)?"""
    try:
        return float(getattr(track, "duration", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def _ranged_tag_read_for_info(track_id: str, track, owner: str, *, permit: bool = True) -> None:
    """Track Info on a big catalogue file not read yet (or its play, which
    streams it straight from the archive): its tags and length from its head
    and tail (``_ranged_tags``), written to its row WITHOUT marking it read.
    ``permit``: open a fetch window for it (a play has its own)."""
    from soniqboom.core import catalogue
    from soniqboom.core.filesource import get_source as _get_source
    path_str = str(track.path or "")
    root = catalogue.root_of(path_str)
    if not root or _get_source(root) is None:
        return
    if permit and not catalogue.permit_prewarm(path_str, f"info:{owner}"):
        return
    _INFO_READS.add(track_id)

    async def _read() -> None:
        try:
            fields = await asyncio.get_running_loop().run_in_executor(
                None, _ranged_tags, track_id, path_str)
            if fields:
                from soniqboom.core.store import get_store
                cur = get_store().get_track(track_id) or {}
                edited = set(cur.get("user_edited") or ())
                upd = {k: v for k, v in fields.items() if k not in edited}
                if upd and not (cur.get("mtime") or 0) > 0:
                    get_store().update_track_fields_batch([(track_id, upd)])
                    from soniqboom.api import library
                    await library.broadcast_track_updated(track_id)
            _RANGED_INFO_DONE.add(track_id)
        except Exception as exc:                        # noqa: BLE001
            _RANGED_INFO_DONE.add(track_id)             # (not again on every request)
            log.debug("ranged tag read for Track Info of %s failed: %s", track_id, exc)
        finally:
            _INFO_READS.discard(track_id)
    t_ = asyncio.get_running_loop().create_task(_read(), name=f"catalogue-tag-read[{track_id}]")
    _INFO_READ_TASKS.add(t_)
    t_.add_done_callback(_INFO_READ_TASKS.discard)


_SPARSE_OK: dict = {}


def _sparse_files_ok(directory: str) -> bool:
    """Does ``directory``'s file system keep a file sparse (``truncate`` to a
    large size allocates nothing)?  Probed once per directory with 64 MB."""
    ok = _SPARSE_OK.get(directory)
    if ok is not None:
        return ok
    import tempfile
    ok = False
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix="sq_sparse_") as fh:
            fh.truncate(64 * 1024 * 1024)
            ok = getattr(os.fstat(fh.fileno()), "st_blocks", 1 << 30) * 512 < 4 * 1024 * 1024
    except OSError:
        ok = False
    _SPARSE_OK[directory] = ok
    return ok


def _ranged_tags(track_id: str, path_str: str) -> dict | None:
    """Tags, length and stream facts of a big catalogue file from its first
    ``_TAG_HEAD`` and last ``_TAG_TAIL`` bytes: put at their places in a
    SPARSE file of the real size, so the regular extractor reads them as the
    file (an MP3's ID3 + Xing header, a FLAC's STREAMINFO, a WAV's header,
    an Ogg's last page, an MP4's moov at either end) — under the name and
    with the fields its first-play read would use (``merge_view``).  Only
    ranges the server answers as such are read; one that sends the whole
    file for the tail leaves the head alone.  None for a package member
    (its package opens on its play) or when the file system can't keep a
    sparse file.  Blocking."""
    import shutil
    import tempfile
    from soniqboom.core import catalogue, metadata, online_catalog
    from soniqboom.core.filesource import get_source
    from soniqboom.core.modland_catalog import _good_title
    sp = catalogue._split(path_str)
    if sp is None or "::" in path_str:
        return None
    src = get_source(sp[0])
    if src is None:
        return None
    remote = "/" + sp[1]
    st = src.stat(remote, lane="scan", strict=True)
    size = int(getattr(st, "size", 0) or 0)
    if size <= 0:
        return None
    orig_name = name = Path(sp[1]).name
    tdir = tempfile.mkdtemp(prefix="sq_tags_")
    try:
        if not _sparse_files_ok(os.path.dirname(tdir)):     # (probed once per temp dir)
            log.info("Ranged tag read skipped: %s can't hold sparse files",
                     os.path.dirname(tdir))
            return None
        local = Path(tdir) / orig_name
        read = getattr(src, "read_range", src.read_at)
        head = read(remote, 0, min(_TAG_HEAD, size), lane="scan")
        if head[:3] == b"ID3" and len(head) >= 10:
            # An ID3 tag bigger than the head (a large cover): the whole tag.
            tag = 10 + ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14
                        | (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            if len(head) < tag + 4096 <= min(size, _TAG_ID3_MAX):
                head = read(remote, 0, tag + 4096, lane="scan")
        tail = b""
        if size > len(head):
            off = max(len(head), size - _TAG_TAIL)
            try:
                tail = read(remote, off, size - off, lane="scan")
            except online_catalog.RangeNotHonoured as exc:
                log.info("Ranged tag read of %s from its head only: %s", sp[1], exc)
        with open(local, "wb") as fh:
            fh.truncate(size)
            fh.write(head)
            if tail:
                fh.seek(size - len(tail))
                fh.write(tail)
        cat = online_catalog.owner_of(path_str)
        fix: dict = {}
        if cat is not None:
            name, fix = cat.merge_view(sp[1], orig_name, local)
            if name != orig_name:
                local = local.rename(local.with_name(name))
        meta = metadata.extract(local, track_id).model_dump()
        meta.update(fix or {})
    finally:
        shutil.rmtree(tdir, ignore_errors=True)
    out = {}
    for f in ("artist", "album_artist", "album", "year", "genre", "track_number",
              "total_tracks", "disc_number", "total_discs", "composer", "duration",
              "bitrate", "channels", "sample_rate", "bit_depth", "format", "is_lossless"):
        v = meta.get(f)
        if v not in (None, "", [], {}, 0, 0.0):
            out[f] = v
    title = meta.get("title")
    names = {n.casefold() for n in (name, Path(name).stem, orig_name, Path(orig_name).stem)}
    if (_good_title(title, Path(name).stem)
            and str(title or "").strip().casefold() not in names):   # (not just the file name)
        out["title"] = title
    return out


# Formats whose tunes no index counts (the song database covers Amiga modules,
# HVSC Songlengths the SIDs): the opt-in list reads fetch these.  Their files
# are small (5–63 KB); SC68 and packed SNDH need the whole file anyway.
_LIST_READ_EXTS = frozenset({".sc68", ".sndh", ".nsf", ".nsfe", ".gbs", ".hes",
                             ".kss", ".ay", ".sap"})
_LIST_READ_MAX = 40                     # queued per request (rows on screen)
_list_read_queue: "dict[str, str]" = {}   # track id → owner, newest request wins
_list_read_task: "asyncio.Task | None" = None


def catalogue_read_for_list(ids, owner: str) -> int:
    """The opt-in "For tunes shown in lists" tune details: queue the
    catalogue tunes of ``ids`` (rows on a listener's screen) that are not
    read yet and whose tune count no index has, to be fetched and read one
    at a time (``catalogue.permit_list`` — its own budget, never the room
    left for plays).  The newest request replaces what is still queued (the
    list scrolled on).  Returns how many were queued; 0 while the setting is
    "When I open Track Info"."""
    global _list_read_task
    from soniqboom.core import catalogue, modland_catalog
    from soniqboom.core.store import get_store
    if modland_catalog.tune_details() != "lists":
        return 0
    store = get_store()
    picked: dict = {}
    for tid in list(ids or ())[:_LIST_READ_MAX]:
        t = store.get_track(str(tid))
        if not t or (t.get("subsongs") or 0) > 1 or (t.get("mtime") or 0) > 0:
            continue
        p = str(t.get("path") or "")
        if not catalogue.is_catalogue_path(p) or Path(p).suffix.lower() not in _LIST_READ_EXTS:
            continue
        if catalogue.root_of(p) != catalogue._norm_root(modland_catalog.ROOT):
            continue                    # (the setting is the Modland catalogue's own)
        picked[str(tid)] = owner
    _list_read_queue.clear()
    _list_read_queue.update(picked)
    if picked and (_list_read_task is None or _list_read_task.done()):
        _list_read_task = asyncio.get_running_loop().create_task(
            _list_read_worker(), name="catalogue-list-reads")
    return len(picked)


@_access.library_wide
async def _list_read_worker() -> None:
    # One worker for every listener's queue (the newest request's ids win),
    # each id filtered by its requester's access before it was queued: it
    # runs unrestricted (core/access.py) — a worker a restricted account's
    # request started would otherwise skip the ids other listeners queue.
    from soniqboom.core import catalogue, modland_catalog
    from soniqboom.core.filesource import get_source as _get_source
    while _list_read_queue:
        tid = next(iter(_list_read_queue))
        _list_read_queue.pop(tid, None)
        track = await get_track(tid)
        if not track or not _catalogue_unmerged(track) or tid in _INFO_READS:
            continue
        path_str = str(track.path or "")
        root = catalogue.root_of(path_str)
        if root and _get_source(root) is None:
            _list_read_queue.clear()                    # the archive is offline
            return
        if not catalogue.permit_list(path_str):
            _list_read_queue.clear()                    # budget spent: stop for now
            return
        _INFO_READS.add(tid)
        pin = None
        try:
            _p, _e, _n, pin = await _resolve_play_source(tid, track, lane="scan")
            await modland_catalog.await_merge(tid, 10.0)
        except Exception as exc:                        # noqa: BLE001
            log.debug("catalogue list read of %s failed: %s", tid, exc)
        finally:
            if pin:
                try:
                    _zip_unpin(pin)
                except Exception:                       # noqa: BLE001
                    pass
            _INFO_READS.discard(tid)
        await asyncio.sleep(0.2)                        # one at a time, gently


async def _catalogue_sid_read(track_id: str, track, ext: str):
    """``track`` as stored once a catalogue SID's first-play read finished
    (waited for, up to 4 s): its length (HVSC) comes from that read of the
    file just fetched — as a local file's is known before it plays — not
    the default.  Its chip count is the one ``_resolve_play_source`` just
    stored from the file's header (``online_catalog.store_sid_chips``),
    whether or not the merge lands in time; a row read meanwhile (a merge
    another path started — a prewarm, Track Info) is taken as stored.
    ``track`` itself for anything else."""
    if ext not in _SID_EXTS or not _catalogue_unmerged(track):
        return track
    stored = await get_track(track_id)
    if stored is not None and (sid_chips(stored) != sid_chips(track)
                               or not _catalogue_unmerged(stored)):
        track = stored          # (a 2SID / 3SID tune: stereo; read already — its length)
    try:
        from soniqboom.core.hvsc import get_hvsc
        if not get_hvsc().is_configured():
            return track                        # no HVSC lengths to wait for
    except Exception:                                   # noqa: BLE001
        return track
    if "Chiptune" not in (getattr(track, "genre", None) or ()):
        return track                            # an Amiga SidMon ``.sid``
    from soniqboom.core import online_catalog
    if await online_catalog.await_merge(track_id, 4.0):      # (Modland's too)
        return await get_track(track_id) or track
    return track


def _catalogue_unmerged(track) -> bool:
    """A catalogue tune not yet read on a play (``modland_catalog.is_merged``)."""
    from soniqboom.core import catalogue as _catalogue
    path_str = str(getattr(track, "path", "") or "")
    if not _catalogue.is_catalogue_path(path_str):
        return False
    return not (getattr(track, "mtime", 0) or 0) > 0


def _missing_on_source(path_str: str) -> str:
    """The 404 text of a remote file that is gone from its share."""
    from soniqboom.core import catalogue as _catalogue
    root = _catalogue.root_of(path_str)
    if root:
        name = _catalogue.label_of(root) or "the archive"
        return (f"This tune is no longer on {name} — the next refresh of the "
                f"catalogue's index removes it.")
    return "File no longer at this path on the source. Rescan the library to refresh."


def _track_missing(track_id: str) -> HTTPException:
    """The answer for a track id the library doesn't hold: 410 with the
    reason when it was a package of an online collection that held nothing
    playable (it left the library), else 404."""
    try:
        from soniqboom.core import online_catalog
        why = online_catalog.gone_reason(track_id, _access.current())
    except Exception:                                   # noqa: BLE001
        why = None
    if why:
        return HTTPException(410, why)
    return HTTPException(404, "Track not found")


def _hidden_from_account(track_id: str, file_path: "str | None" = None) -> bool:
    """The signed-in account doesn't see ``track_id`` (library access,
    core/access.py): its stream endpoints answer as for an id the library
    doesn't hold (``_track_missing``) — and so, for that account, do ids
    the library doesn't hold at all, so the two can't be told apart.  An id
    not in the library yet with a ``path`` the account sees (on-demand
    ingestion from the folder tree) is let through to ``_ingest_on_demand``."""
    acc = _access.current()
    if acc is None or acc.allows_id(track_id):
        return False
    if file_path:
        from soniqboom.core.store import get_store
        # (only a plain path: ``<granted root>/../<other root>/x`` names a
        # file the account doesn't see — core/access.is_plain)
        if (get_store()._tracks.get(track_id) is None and _access.is_plain(file_path)
                and acc.allows_path(file_path)):
            return False
    return True


async def _catalogue_expand(track_id: str, path_str: str, lane: str) -> str | None:
    """``online_catalog.expand`` with its failures as the play's HTTP answers:
    a package holding nothing playable 410 (it has left the library — the
    detail says what it holds), one that can't be opened 422."""
    from soniqboom.core import catalogue as _catalogue, online_catalog
    try:
        return await online_catalog.expand(track_id, path_str, lane=lane)
    except online_catalog.PackageEmpty as exc:
        raise HTTPException(410, exc.reason)
    except online_catalog.PackageDamaged:
        name = path_str.split("::", 1)[0].rsplit("/", 1)[-1]
        raise HTTPException(422, f"{name} can't be opened — the archive is damaged.")
    except _catalogue.CatalogueFetchRefused:
        raise HTTPException(409, "Not fetched from the catalogue yet")
    except FileNotFoundError:
        raise HTTPException(404, _missing_on_source(path_str))
    except ConnectionError:
        raise _offline_error(_catalogue.root_of(path_str) or "")
    except HTTPException:
        raise
    except Exception as exc:                            # noqa: BLE001
        if _is_file_not_found(exc):
            raise HTTPException(404, _missing_on_source(path_str))
        log.warning("Opening the package %s failed: %s", path_str, exc)
        raise HTTPException(502, "Could not open the package")


async def refreshed_after_expand(track_id: str, track):
    """``track`` as stored now when a play just opened it (its package row
    became a member); ``track`` itself otherwise."""
    if track is None or "::" in str(getattr(track, "path", "") or ""):
        return track
    from soniqboom.core import catalogue as _catalogue
    if not _catalogue.is_catalogue_path(track.path):
        return track
    cur = await get_track(track_id)
    return cur if cur is not None and cur.path != track.path else track


def _catalogue_split(path_str: str) -> tuple[str, str]:
    """``(root, rel)`` of a catalogue track path, for ``catalogue.allowed``."""
    from soniqboom.core import catalogue as _catalogue
    root = _catalogue.root_of(path_str) or ""
    return root, path_str[len(root) + 2:].split("::", 1)[0] if root else ""


# ── Client-requested delivery changes (format= / maxBitRate= / time offset) ──
# Subsonic clients may ask for another codec, a bitrate cap or a start offset
# (``timeOffset``).  Unconstrained requests — every web-UI play — never reach
# any of this: they keep the direct / Range / progressive paths unchanged.

# ── Overloaded tracker renders ───────────────────────────────────────────────
# libopenmpt mixes in 32-bit float, and a loud module's mix can peak above full
# scale; the render keeps those peaks (byte for byte openmpt123's output).
# Where the audio meets an integer stage — the browser's output, a transcode —
# such a render is turned down by exactly its overshoot (1 / peak): never a
# limiter, nothing at all for a render within full scale.  The peak is measured
# once per render (``_PEAK_SIDECAR`` beside the cached WAV) — 0.34 s for 3 min.
_PEAK_SIDECAR = ".peak"
_PEAKS: "OrderedDict[tuple, float]" = OrderedDict()
_PEAKS_MAX = 512
_PEAKS_LOCK = threading.Lock()          # (read from worker threads)


def _note_peak(memo_key: tuple, peak: float) -> None:
    with _PEAKS_LOCK:
        _PEAKS[memo_key] = peak
        while len(_PEAKS) > _PEAKS_MAX:
            _PEAKS.popitem(last=False)


def render_peak(path: "Path | str") -> "float | None":
    """The true sample peak (linear, 1.0 = full scale) of a 32-bit float WAV
    render — None for any other WAV, or one that can't be read.  Kept in
    ``<wav>.peak`` and in memory, both tied to the file's size and mtime.
    Blocking."""
    from soniqboom.core.silence import wav_layout
    p = Path(path)
    try:
        st = p.stat()
        size, mtime_ns = st.st_size, st.st_mtime_ns
    except OSError:
        # A packed render whose decoded WAV isn't on disk now: its sidecar
        # (measured before it was packed) against the WAV it decodes to.
        from soniqboom.core.conversion_cache import packed_wav_stat
        got = packed_wav_stat(p)
        if got is None:
            return None
        size, mtime_ns = got
        st = None
    memo_key = (str(p), size, mtime_ns)
    with _PEAKS_LOCK:
        got = _PEAKS.get(memo_key)
    if got is not None:
        return got
    side = p.with_suffix(_PEAK_SIDECAR)
    try:
        if side.stat().st_mtime_ns >= mtime_ns:
            peak = float(side.read_text().strip())
            _note_peak(memo_key, peak)
            return peak
    except (OSError, ValueError):
        pass
    if st is None:
        return None
    lay = wav_layout(p)
    if lay is None or lay[0] != 3 or lay[2] != 32:
        return None
    _tag, _ch, _bits, off, length = lay
    import array as _array
    peak = 0.0
    step = 1 << 22
    try:
        with open(p, "rb") as fh:
            fh.seek(off)
            left = length - length % 4
            while left > 0:
                buf = fh.read(min(step, left))
                if not buf:
                    break
                left -= len(buf)
                a = _array.array("f")
                a.frombytes(buf[: len(buf) - len(buf) % 4])
                if a:
                    peak = max(peak, max(a), -min(a))
    except OSError:
        return None
    if not math.isfinite(peak):
        return None
    try:
        side.write_text(f"{peak:.6f}\n")
    except OSError:
        pass
    _note_peak(memo_key, peak)
    return peak


def render_gain(path: "Path | str") -> float:
    """The gain that brings a render overloaded past full scale back to it
    (``1 / peak``), else 1.0.  Blocking."""
    peak = render_peak(path)
    return 1.0 / peak if peak and peak > 1.0 else 1.0


# A float render's peak sidecar is measured before it is packed: its decoded
# WAV may be gone when the peak is next asked for.
_conversion_cache_mod.pack_prepare_hook = render_peak


def _gain_args(args: "list[str]", gain: float) -> "list[str]":
    """ffmpeg output ``args`` with ``gain`` applied first in the filter
    chain (merged into an ``-af`` already there): a render's ``render_gain``
    (< 1), or a Logic export's ``export_daw.lift`` (a power of two > 1)."""
    if gain == 1.0:
        return args
    vol = f"volume={gain:.6f}"
    out = list(args)
    if "-af" in out:
        i = out.index("-af") + 1
        out[i] = f"{vol},{out[i]}"
        return out
    return ["-af", vol] + out


def _gain_variant(gain: float) -> str:
    """The transcode-key suffix of a render's ``render_gain`` (``""`` at 1.0),
    so a transcode made before the gain was applied is never reused."""
    return f"-g{gain:.5f}" if gain < 1.0 else ""


class _Xform:
    """What a client asked to change about a RENDERED track's audio: another
    codec (``format=``), a bitrate cap (kbps) and/or a start offset (s).
    Rendered formats always render to WAV first; this says what happens to
    that WAV before it is sent."""

    __slots__ = ("codec", "bitrate", "seek", "width")

    def __init__(self, codec: str | None = None, bitrate: int = 0,
                 seek: float = 0.0, width: int = 100) -> None:
        self.codec = codec
        self.bitrate = int(bitrate or 0)
        self.seek = float(seek or 0.0)
        # The stereo width a transcode for a non-web client is made at
        # (``render_options.stereo_width``; 100 = as rendered) — set by
        # ``stream_track`` for a stereo render it transcodes, else 100.
        self.width = int(width)

    @property
    def active(self) -> bool:
        return bool(self.codec) or self.seek > 0


_RENDERED_WAV_KBPS = 1411       # 44.1 kHz / 16-bit / stereo PCM


def _rendered_xform(target_format: str | None, max_bitrate_kbps: int,
                    seek: float) -> _Xform:
    """The delivery change a request asks of a rendered (WAV) track.

    ``format=`` mp3/ogg/flac is honoured (flac is lossless — no bitrate); a
    cap below the WAV's 1411 kbps needs a lossy codec, so it picks mp3 unless
    mp3/ogg was asked for.  ``format=raw`` means "no transcoding": plain WAV,
    no offset (the Subsonic time offset applies to transcoded streams)."""
    want = (target_format or "").strip().lower()
    if want == "raw":
        return _Xform()
    codec = want if want in TRANSCODE_MIME else None
    cap = max_bitrate_kbps if 0 < max_bitrate_kbps < _RENDERED_WAV_KBPS else 0
    if cap and codec in (None, "flac"):
        codec = "mp3"
    return _Xform(codec, cap if codec and codec != "flac" else 0, seek)


_FFMPEG_ENCODERS: "set[str] | None" = None


async def _ffmpeg_encoders() -> set[str]:
    """Encoder names this ffmpeg build offers (probed once, off the loop)."""
    global _FFMPEG_ENCODERS
    if _FFMPEG_ENCODERS is None:
        def _probe() -> set[str]:
            try:
                out = forksafe.run(              # a worker thread: never a fork
                    [settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-encoders"],
                    capture_output=True, timeout=15, text=True).stdout
            except Exception:
                return set()
            names = set()
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "AVS.":
                    names.add(parts[1])
            return names
        _FFMPEG_ENCODERS = await asyncio.to_thread(_probe)
    return _FFMPEG_ENCODERS


async def _ffmpeg_encode_args(fmt: str, *, bitrate_kbps: int | None = None,
                              target_rate: int | None = None,
                              src_is_dsd: bool = False,
                              label: str = "") -> list[str]:
    """ffmpeg output arguments for ``fmt`` (flac / mp3 / ogg), shared by the
    cached transcode and the live (time-offset) pipe so the two never drift.

    ``ogg`` means Vorbis where this ffmpeg has libvorbis, else Opus-in-Ogg at
    48 kHz (the only encoder builds without libvorbis have; ``-acodec ogg`` —
    what this used to pass — names no encoder at all)."""
    args: list[str] = []
    acodec = "flac" if fmt == "flac" else fmt
    eff_rate = target_rate
    if fmt == "ogg":
        encs = await _ffmpeg_encoders()
        if "libvorbis" in encs or not encs:
            acodec = "libvorbis"
        elif "libopus" in encs:
            acodec, eff_rate = "libopus", 48000
        else:
            acodec = "vorbis"
            args += ["-strict", "-2"]
    # ── Sample-rate clamp for lossy encoders ────────────────────────────
    # libmp3lame supports {8/11.025/12/16/22.05/24/32/44.1/48} kHz only —
    # asking for 88.2/96/192 kHz makes the encoder open-call fail before
    # writing any output ("Specified sample rate N is not supported by
    # the libmp3lame encoder").  The DSD path passes target_rate=96000
    # so DSF→FLAC stays hi-fi, but DSF→MP3 (Amperfy's default request)
    # exploded with that combo: 0 bytes written, the response framed a
    # "valid-looking WAV with no audio inside", the client streamed
    # silence and then immediately stopped on pause/resume.
    #
    # libvorbis tolerates arbitrary rates but most consumer DACs cap at
    # 48 kHz internally, so clamping there doesn't lose audible content.
    _LOSSY_MAX_RATE = {"mp3": 48000, "ogg": 48000, "opus": 48000, "aac": 48000}
    if eff_rate and fmt in _LOSSY_MAX_RATE and eff_rate > _LOSSY_MAX_RATE[fmt]:
        log.info("Transcode: clamping %s output rate %d → %d Hz (encoder limit; "
                 "source %s)", fmt, eff_rate, _LOSSY_MAX_RATE[fmt], label)
        eff_rate = _LOSSY_MAX_RATE[fmt]
    if eff_rate:
        args += ["-ar", str(eff_rate)]
    if bitrate_kbps and fmt != "flac":
        # FLAC is lossless — bitrate is determined by content, not a knob.
        args += ["-b:a", f"{bitrate_kbps}k"]
    if src_is_dsd:
        # Same chain as ``_pump_pcm_to_wav`` — see that function's comment
        # for the full rationale.  The ``highpass=f=20`` is the load-
        # bearing fix: DSD's bit pattern for certain near-silence
        # segments decodes to a -1.0 DC rail instead of zero, which the
        # browser silences as a DC-bias speaker-protection event.
        args += ["-af", "highpass=f=20,lowpass=f=40000,volume=-6dB"]
    if fmt == "flac":
        # Cached output worth taking the time to compress properly —
        # level 5 is the FLAC reference default and produces ~30 % smaller
        # files than level 0 for ~3-5 % more encode time at this scale.
        args += ["-compression_level", "5"]
    args += ["-acodec", acodec]
    return args


# Background fills of the transcode cache, by cache key — one per key, so the
# requests of one cold play never queue a second encode of the same thing.
_TRANSCODE_FILLS: dict[str, "asyncio.Task"] = {}


def _fill_transcode_in_background(key: str, make, *, zip_pin_id: str | None = None,
                                  source_key: str | None = None) -> None:
    """Fill the transcode cache entry ``key`` off-request, while the client is
    already being answered from a live ffmpeg pipe: ``make()`` returns the
    ``conversion_cache.get_or_render`` coroutine that encodes the file.  Runs
    at ``PRIO_NEXT`` under the background render gate (a play is under way,
    but the listener isn't waiting on this), once per key.  Holds the zip
    extract pin (``zip_pin_id``) and the rendered-WAV cache pin
    (``source_key``) until it ends, so neither source is evicted mid-encode.
    Later requests — seeks, replays — then get the cached file with Range."""
    old = _TRANSCODE_FILLS.get(key)
    if old is not None and not old.done():
        return
    from soniqboom.core.conversion_cache import pin, unpin
    if zip_pin_id:
        _zip_pin(zip_pin_id)
    if source_key:
        pin(source_key)

    async def _run():
        try:
            async with _bg_render_sem.slot(PRIO_NEXT):
                await make()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Background transcode fill failed for %s: %s", key, exc)
        finally:
            if source_key:
                unpin(source_key)
            if zip_pin_id:
                try:
                    _zip_unpin(zip_pin_id)
                except Exception:
                    pass
            if _TRANSCODE_FILLS.get(key) is task:
                _TRANSCODE_FILLS.pop(key, None)

    task = asyncio.ensure_future(_run())
    _TRANSCODE_FILLS[key] = task
    _bg_keep(task)


# Layer III bitrates (kbps) — MPEG-1 (output at 32-48 kHz) and MPEG-2/2.5
# (lower rates).  LAME encodes a CBR request at the nearest entry of its table,
# ties going down (measured at 44.1 kHz: 100→96, 104→96, 144→128, 150→160,
# 400→320, 8→32; at 22.05 kHz: 140→144, 320→160).
_MP3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_KBPS_LSF = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_MP3_DEFAULT_KBPS = 128          # ffmpeg's libmp3lame default (measured)


def _mp3_cbr_kbps(requested: int, out_rate: int | None = None) -> int:
    """The CBR bitrate LAME encodes for ``requested`` kbps at output sample
    rate ``out_rate``; with the rate unknown, the larger of the two tables'
    answers, so an estimate built on it never falls short."""
    want = requested or _MP3_DEFAULT_KBPS

    def nearest(table):
        return min(table, key=lambda v: (abs(v - want), v))
    if out_rate:
        return nearest(_MP3_KBPS if out_rate >= 32000 else _MP3_KBPS_LSF)
    return max(nearest(_MP3_KBPS), nearest(_MP3_KBPS_LSF))


def _estimated_transcode_length(src: Path, xf: _Xform, copy: bool,
                                target_rate: int | None = None,
                                src_seconds: float | None = None) -> int | None:
    """Content-Length to announce for a live transcode when the client asked
    for an estimate (``_estimate_len_ctx``), else None.  Only for MP3: LAME's
    CBR output is (duration × bitrate) to within ~0.05 % (measured 1.0003-
    1.0005 incl. its tag and delay frames) — Opus/Vorbis VBR ran 13-28 % over
    its target and FLAC is content-dependent, so those stay chunked.  A
    rendered WAV's own header gives the exact length and sample rate.
    Pitched slightly high (+0.5 % and 16 KB): the body is then zero-padded
    to it, where truncation would cut the end of the track.  ``src_seconds``:
    the exact length of a rendered (44.1 kHz) WAV that is still rendering —
    its file can't say yet."""
    hint = _estimate_len_ctx.get()
    if hint is None or copy or (xf.codec or "") != "mp3":
        return None
    dur, rate = hint, None
    layout = (_wav_layout(src) if src.suffix.lower() == ".wav" and src_seconds is None
              else None)
    if src_seconds is not None:
        dur, rate = float(src_seconds), _SID_WAV_RATE
    elif layout is not None and layout["rate"] > 0 and layout["block_align"] > 0:
        dur = layout["data_size"] / layout["block_align"] / layout["rate"]
        rate = layout["rate"]
    if target_rate:
        rate = min(int(target_rate), 48000)          # _ffmpeg_encode_args' clamp
    remaining = dur - xf.seek
    if not remaining > 0:
        return None
    return int(remaining * _mp3_cbr_kbps(xf.bitrate, rate) * 125 * 1.005) + 16384


async def _exactly(gen, total: int):
    """Yield exactly ``total`` bytes of the transcode ``gen``: cut at
    ``total`` (the encode is then stopped) or zero-padded when it ends short
    — the declared Content-Length must be met to the byte.  An encode that
    produced nothing is not padded: the short body fails the response."""
    sent = 0
    try:
        async for chunk in gen:
            if sent + len(chunk) >= total:
                yield chunk[:total - sent]
                sent = total
                break
            yield chunk
            sent += len(chunk)
    finally:
        await gen.aclose()
    if sent == 0:
        return
    while sent < total:
        n = min(65536, total - sent)
        yield bytes(n)
        sent += n


def _live_transcode_response(src: Path, xf: _Xform, headers: dict,
                             background, *, copy: bool = False,
                             target_rate: int | None = None, src_feed=None,
                             src_seconds: float | None = None,
                             gain: float = 1.0) -> Response:
    """Stream ``src`` from ``xf.seek`` seconds through a live ffmpeg pipe in
    ``xf.codec`` (``copy``: remux an already-transcoded file without
    re-encoding).  First bytes in well under a second, no Content-Length —
    neither a time-offset start nor a cold transcode waits for a whole
    encode — except for a client that asked for an estimated length
    (``estimated_content_length``): an MP3 then carries one, and exactly that
    many bytes.  ``src_feed`` / ``src_seconds``: the source is a render still
    rendering, read as it grows (``_transcode_stream``), and its exact
    length when known."""
    hdrs = _accel_off(dict(headers or {}))
    hdrs["Accept-Ranges"] = "none"
    if xf.seek > 0:
        hdrs["X-Time-Offset"] = f"{xf.seek:.3f}"
    body = _transcode_stream(src, xf.seek, target_rate, codec=xf.codec,
                             bitrate_kbps=xf.bitrate or None, copy=copy,
                             src_feed=src_feed, gain=gain,
                             width=100 if copy else xf.width)
    est = _estimated_transcode_length(src, xf, copy, target_rate, src_seconds)
    if est is not None:
        hdrs["Content-Length"] = str(est)
        hdrs["X-Content-Length-Estimated"] = "1"
        body = _exactly(body, est)
    return _CleanupStreamingResponse(
        body, media_type=TRANSCODE_MIME.get(xf.codec or "", "audio/flac"),
        headers=hdrs, background=background)


async def _rendered_transcode_variant(source_key: str, wav: "Path | str | None",
                                      width: int = 100) -> "tuple[str, float]":
    """``(variant, gain)`` of a transcode of the render of ``source_key`` (the
    finished WAV ``wav``; None: looked up): the render's variant, and the gain
    an overloaded tracker render is played at (``render_gain``) with its tag
    — as ``_serve_rendered`` keys and makes it — and the stereo ``width`` it
    is made at (``render_options.width_variant``).  No finished render: gain 1."""
    from soniqboom.core.conversion_cache import get_cached, rendered_transcode_variant
    if wav is None:
        wav = await get_cached(source_key)
    gain = await asyncio.to_thread(render_gain, wav) if wav is not None else 1.0
    return (rendered_transcode_variant(source_key) + _gain_variant(gain)
            + _render_options.width_variant(width)), gain


async def _cached_rendered_transcode(track_id: str, xf: _Xform, source_key: str) -> "Path | None":
    """The cached transcode ``_serve_rendered`` would serve for the render of
    ``source_key`` in ``xf``'s codec / bitrate, if there is one."""
    from soniqboom.core.conversion_cache import get_cached
    variant, _gain = await _rendered_transcode_variant(source_key, None, xf.width)
    return await get_cached(_ck(track_id, "transcoded", 0, codec=xf.codec,
                                bitrate=xf.bitrate or None, variant=variant))


async def _serve_rendered_transcode_hit(request: Request, path: Path, xf: _Xform,
                                        headers: dict, background) -> Response:
    """A cached transcode of a render, with Range — as ``_serve_rendered``
    answers one."""
    hdrs = dict(headers or {})
    hdrs.update({"X-Transcoded": "1", "X-Original-Codec": "wav",
                 "X-Target-Codec": xf.codec, "X-Transcode-Cache": "hit"})
    return await _range_file_response(request, path, TRANSCODE_MIME[xf.codec],
                                      headers=hdrs, background=background)


async def _transcode_growing_render(request: Request, *, track_id: str, feed, xf: _Xform,
                                    source_key: str, rendered, headers: dict,
                                    background, src_seconds: float | None) -> Response:
    """A client asked for another codec (``xf.codec``, no time offset) of a
    render that is still running: answer at once from a live encode of the
    growing WAV (``feed``, read from byte 0); once the render is cached
    (``rendered()`` — an awaitable of ``(path, hit)``), the transcode cache
    entry is filled from it in the background (``_fill_transcode_in_background``),
    so later requests — seeks, replays — get that file with Range.  (The live
    encode can't know an overloaded render's peak yet; the cached one is made
    at its gain, as ``_serve_rendered`` makes it.)"""
    from soniqboom.core.conversion_cache import get_or_render

    async def _fill_once_rendered():
        try:
            wav, _ = await rendered()
        except Exception:
            return          # the render failed: the stream has said so
        variant, gain = await _rendered_transcode_variant(source_key, wav, xf.width)
        tkey = _ck(track_id, "transcoded", 0, codec=xf.codec,
                   bitrate=xf.bitrate or None, variant=variant)
        _fill_transcode_in_background(
            tkey, lambda: get_or_render(
                track_id=track_id, format_type="transcoded", subsong=0,
                codec=xf.codec, bitrate=xf.bitrate or None, variant=variant,
                render_fn=lambda: _render_to_transcoded_flac(
                    wav, codec=xf.codec, bitrate_kbps=xf.bitrate or None, gain=gain,
                    width=xf.width)),
            source_key=source_key)
    _bg_keep(asyncio.ensure_future(_fill_once_rendered()))
    hdrs = dict(headers or {})
    hdrs.update({"X-Transcoded": "1", "X-Original-Codec": "wav",
                 "X-Target-Codec": xf.codec, "X-Transcode-Cache": "miss"})
    return _live_transcode_response(Path(f"{track_id}.wav"), xf, hdrs, background,
                                    src_feed=feed, src_seconds=src_seconds)


async def _wav_offset_response(request: Request, wav_path: Path, seek: float,
                               headers: dict | None, background) -> Response:
    """A finished WAV served from ``seek`` seconds on: a fresh header sized to
    the remaining audio, then the file from the matching frame — O(1), no
    decoding.  Range requests are answered against that shorter resource."""
    layout = await _pb(_wav_layout, wav_path)
    if layout is None:
        return await _range_file_response(request, wav_path, "audio/wav",
                                          headers=headers, background=background)
    ba = max(1, layout["block_align"])
    frames = layout["data_size"] // ba
    skip = min(frames, max(0, int(round(seek * layout["rate"]))))
    off = layout["data_offset"] + skip * ba
    data_len = (frames - skip) * ba
    head = _wav_header_for(layout, data_len)
    total = len(head) + data_len
    hdrs = dict(headers or {})
    hdrs["Accept-Ranges"] = "bytes"
    hdrs["X-Time-Offset"] = f"{skip / max(1, layout['rate']):.3f}"
    rng = _request_audio_range(request, total)
    if rng is None:
        hdrs["Content-Range"] = f"bytes */{total}"
        return Response(status_code=416, media_type="audio/wav", headers=hdrs,
                        background=background)
    start, end_excl, is_range = rng
    hdrs["Content-Length"] = str(end_excl - start)
    if is_range:
        hdrs["Content-Range"] = f"bytes {start}-{end_excl - 1}/{total}"
    hl = len(head)

    async def _gen():
        if start < hl:
            yield head[start:min(end_excl, hl)]
        fpos = off + max(start, hl) - hl
        fend = off + end_excl - hl
        if fpos >= fend:
            return
        handle = await _open_fd_handle(wav_path)
        try:
            while fpos < fend:
                chunk = await handle.pread(min(_RANGE_STREAMING_CHUNK, fend - fpos), fpos)
                if not chunk:
                    break
                yield chunk
                fpos += len(chunk)
        finally:
            handle.close()

    return _CleanupStreamingResponse(_gen(), status_code=206 if is_range else 200,
                             media_type="audio/wav", headers=hdrs,
                             background=background)


async def _serve_packed_hit(request: Request, key: str, *, headers: dict, background,
                            xf: "_Xform | None" = None, after=None) -> "Response | None":
    """A plain GET of the render ``key`` when the cache holds it packed
    (WavPack) without its decoded WAV: the decode answered while it is
    written (``conversion_cache.unpacking`` — the first bytes in tens of ms
    instead of after the whole decode), against the WAV's exact final size,
    with Range, to any client — the same bytes a decoded copy serves.

    None when ``key`` isn't such an entry, the request isn't a GET, or it
    needs the whole file first (another codec, a time offset): the caller
    goes on as before (``get_cached`` decodes the pack whole).  ``after``
    (a coroutine function taking the WAV path: a duration backfill) runs
    once the decoded WAV is in place."""
    if (request is None or getattr(request, "method", "GET") != "GET"
            or (xf is not None and xf.active)):
        return None
    if not _conversion_cache_mod.is_packed(key):
        return None
    u = await _conversion_cache_mod.unpacking(key)
    if u is None:
        return None
    try:
        handle = await _open_fd_handle(u.tmp)
    except OSError:
        return None                 # (moved into place meanwhile: served as a file)
    if after is not None:
        async def _after_decode() -> None:
            await u.done.wait()
            if u.ok:
                with contextlib.suppress(Exception):
                    await after(Path(u.entry["path"]))
        _bg_keep(asyncio.ensure_future(_after_decode()))
    hdrs = dict(headers or {})
    hdrs.setdefault("X-Cache", "hit")
    hdrs["X-Cache-Store"] = "packed"
    mtime_ns = u.entry.get("wav_mtime_ns")
    if mtime_ns is not None:
        # The validators the decoded copy will have (its size, the original's
        # mtime — what ``_range_file_response`` sends for it), so a client's
        # later ``If-Range`` against that file matches.
        from types import SimpleNamespace
        sec, ns = divmod(int(mtime_ns), 1_000_000_000)
        hdrs["ETag"], hdrs["Last-Modified"] = _file_validators(
            SimpleNamespace(st_mtime=sec + ns * 1e-9, st_size=u.size))
    with _conversion_cache_mod.PinHold(key) as hold:
        try:
            return await _growing_file_range_response(
                request, u.tmp, u.size, u.done, media_type="audio/wav", headers=hdrs,
                data_event=u.data, inflight=u.live, unpin_key=hold,
                background_task=background, fd=handle)
        except BaseException:
            handle.close()
            raise


async def _serve_rendered(request: Request, wav_path: Path, *, headers: dict,
                          background, xf: "_Xform | None", track_id: str,
                          source_key: str) -> Response:
    """Final step of every rendered-format branch: the cached WAV as is (the
    Range fast path), or — only when a client asked — transcoded to its codec
    / bitrate (cached per render + codec + bitrate) and/or from a time offset.

    ``source_key`` is the rendered WAV's cache key: pinned while ffmpeg reads
    it, and part of the transcode's key so subsongs / SID lengths never
    share a transcode."""
    if xf is None or not xf.active:
        return await _range_file_response(request, wav_path, "audio/wav",
                                          headers=headers, background=background)
    if not xf.codec:
        return await _wav_offset_response(request, wav_path, xf.seek, headers, background)
    from soniqboom.core.conversion_cache import get_or_render, get_cached, pin, unpin
    hdrs = dict(headers or {})
    hdrs.update({"X-Transcoded": "1", "X-Original-Codec": "wav",
                 "X-Target-Codec": xf.codec})
    # An overloaded tracker render goes out at exactly full scale.
    variant, gain = await _rendered_transcode_variant(source_key, wav_path, xf.width)
    if xf.seek > 0:
        pin(source_key)
        return _live_transcode_response(
            wav_path, xf, hdrs,
            _compose_backgrounds(BackgroundTask(unpin, source_key), background), gain=gain)
    tkey = _ck(track_id, "transcoded", 0, codec=xf.codec,
               bitrate=xf.bitrate or None, variant=variant)
    out = await get_cached(tkey)
    if out is not None:
        hdrs["X-Transcode-Cache"] = "hit"
        return await _range_file_response(request, out, TRANSCODE_MIME[xf.codec],
                                          headers=hdrs, background=background)
    # Not cached yet: answer NOW from a live encode of the WAV, and fill the
    # cache from a second encode in the background (a whole encode used to
    # sit in front of the first byte — seconds, more on a small NAS).
    wav = Path(wav_path)
    _fill_transcode_in_background(
        tkey, lambda: get_or_render(
            track_id=track_id, format_type="transcoded", subsong=0,
            codec=xf.codec, bitrate=xf.bitrate or None, variant=variant,
            render_fn=lambda: _render_to_transcoded_flac(
                wav, codec=xf.codec, bitrate_kbps=xf.bitrate or None, gain=gain,
                width=xf.width)),
        source_key=source_key)
    hdrs["X-Transcode-Cache"] = "miss"
    pin(source_key)
    return _live_transcode_response(
        wav, xf, hdrs,
        _compose_backgrounds(BackgroundTask(unpin, source_key), background), gain=gain)


async def _source_kbps(track, path: Path, ext: str) -> int:
    """A direct-served file's bitrate in kbps: the scanned value, else size /
    duration; 0 when unknown."""
    try:
        br = int(getattr(track, "bitrate", 0) or 0)
    except (TypeError, ValueError):
        br = 0
    if br > 0:
        return br // 1000 if br > 10_000 else br
    try:
        dur = float(getattr(track, "duration", 0) or 0)
        if dur > 0:
            size, _ = await _cached_stat(path)
            return int(size * 8 / dur / 1000)
    except (OSError, TypeError, ValueError):
        pass
    return 0


# Lossy direct-served sources keep their own codec when a bitrate cap forces
# a transcode — what getTranscodeDecision promised the client.
_LOSSY_SRC_CODEC = {".mp3": "mp3", ".ogg": "ogg", ".opus": "ogg"}
_MP4_EXTS = (".m4a", ".aac", ".mp4", ".m4b", ".m4r", ".3gp")


def delivered_format(path_str: str, fmt_label: str = "",
                     requested: str | None = None) -> "tuple[str, str] | None":
    """``(suffix, mime)`` of what ``stream_track`` sends for a track and an
    optional requested codec (``format=``), or None when the file itself is
    served (direct play).  Name-only — no file IO — so it is cheap enough for
    every song in a Subsonic listing; memoised per extension / label family /
    request.  Mirrors ``stream_track``'s routing (bitrate caps aside):

      * rendered formats (SID, Amiga, trackers, chip formats, MIDI …) → WAV,
        or the requested mp3 / ogg / flac;
      * NATIVE files → as is, unless another supported codec was requested;
      * AAC in an MP4 container → as is (unless a codec was requested); ALAC
        (per the stored format label) → like the next case;
      * everything else (DSD, AIFF, ALAC, APE, WavPack, …) → WAV, or the
        requested codec (an unsupported request → the server default).
    """
    ext, uade_named = _render_ident(path_str or "")
    if ext in _MPEG_AUDIO_EXTS and (fmt_label or "").strip() == "MP3":
        ext = ".mp3"                     # (as ``_render_ident`` routes it with the track)
    fam = ((fmt_label or "").split("/", 1)[0].strip().upper()
           if ext in _MP4_EXTS else "")
    req = (requested or "").strip().lower() or None
    return _delivered_format_cached(
        ext, bool(uade_named), fam, req,
        (settings.transcode_format or "flac").lower())


@functools.lru_cache(maxsize=2048)
def _delivered_format_cached(ext: str, uade_named: bool, fam: str,
                             req: "str | None", default_codec: str):
    if _is_rendered_ext(ext, uade_named):
        if req in TRANSCODE_MIME:
            return (req, TRANSCODE_MIME[req])
        return ("wav", "audio/wav")
    if ext in NATIVE:
        if req in TRANSCODE_MIME and req != ext.lstrip("."):
            return (req, TRANSCODE_MIME[req])
        return None
    if ext in _MP4_EXTS and fam not in ("ALAC", "AC-3", "E-AC-3"):
        if req in TRANSCODE_MIME:            # (AAC: served as it is)
            return (req, TRANSCODE_MIME[req])
        return None
    if req is None or req == "wav":
        return ("wav", "audio/wav")
    codec = req if req in TRANSCODE_MIME else default_codec
    return (codec, TRANSCODE_MIME.get(codec, "audio/flac"))


def _sid_target_seconds(track, subsong: int, start: "int | None" = None) -> int:
    """Per-tune SID render length (the HVSC length of the tune wire
    ``subsong`` plays — ``hvsc_lengths`` is in tune order, see
    ``sid_wire_tune`` — else the stored duration, else the default), clamped
    5..3600 — the value every SID path keys its cache on.  The start song is
    ``start`` when given, else ``sid_start_song_known`` (an async caller
    holding the file reads it first with ``sid_start_song``)."""
    target_dur = settings.sid_default_duration
    meta = (track if isinstance(track, dict)
            else track.__dict__ if hasattr(track, "__dict__") else {})
    hvsc_lengths = meta.get("hvsc_lengths") or []
    tid = meta.get("id") or getattr(track, "id", "") or ""
    idx = sid_wire_tune(subsong, start if start is not None else sid_start_song_known(tid, track),
                        meta.get("subsongs") or len(hvsc_lengths)) - 1
    if hvsc_lengths and 0 <= idx < len(hvsc_lengths):
        target_dur = int(round(float(hvsc_lengths[idx])))
    elif meta.get("duration") and float(meta["duration"]) > 0:
        target_dur = int(round(float(meta["duration"])))
    return max(5, min(int(target_dur), 3600))


def _scan_dir_of(track) -> dict | None:
    """The scan dir ``track`` lives under, or None."""
    try:
        from soniqboom.core.store import get_store
        dirs = get_store().list_scan_dirs()
    except Exception:
        return None
    outer = (getattr(track, "path", "") or "").split("::", 1)[0]
    rh = getattr(track, "scan_root_hash", "") or ""
    sd = None
    if rh:
        sd = next((d for d in dirs if d.get("path_hash") == rh), None)
    if sd is None:
        cands = [d for d in dirs if d.get("path")
                 and (outer == d["path"] or outer.startswith(d["path"].rstrip("/") + "/"))]
        sd = max(cands, key=lambda d: len(d["path"]), default=None)
    return sd


async def _known_offline_local_root(track) -> str | None:
    """A LOCAL root already marked unavailable that still doesn't answer (a
    bounded probe on its own thread): the play is answered "offline" at once
    instead of touching the file on the event loop — a hung mount would stall
    the whole server there.  A root that answers again is marked available
    and None is returned (the play goes on)."""
    sd = _scan_dir_of(track)
    if sd is None or sd.get("status") != "unavailable":
        return None
    try:
        from soniqboom.core import data as _data
        if _data._is_remote_root(sd["path"]):
            return None
        ok = await _data._probe_local_root(sd["path"])
    except Exception:
        return None
    if ok:
        try:
            from soniqboom.core.store import get_store
            get_store().set_scan_dir_status(sd["path"], "ok")
        except Exception:
            pass
        return None
    return sd["path"]


async def _offline_root_for(track) -> str | None:
    """The scan root ``track`` lives under when that root is OFFLINE — its
    cached status says so, or a bounded reachability probe (≤ 4 s, on its own
    thread) fails; else None.  Only called once a file turned out missing, so a
    successful play never pays for it."""
    try:
        from soniqboom.core import data as _data
        from soniqboom.core.store import get_store
        dirs = get_store().list_scan_dirs()
    except Exception:
        return None
    outer = (getattr(track, "path", "") or "").split("::", 1)[0]
    rh = getattr(track, "scan_root_hash", "") or ""
    sd = None
    if rh:
        sd = next((d for d in dirs if d.get("path_hash") == rh), None)
    if sd is None:
        cands = [d for d in dirs if d.get("path")
                 and (outer == d["path"] or outer.startswith(d["path"].rstrip("/") + "/"))]
        sd = max(cands, key=lambda d: len(d["path"]), default=None)
    if sd is None:
        return None
    if sd.get("status") == "unavailable":
        return sd["path"]
    try:
        _p, ok = await _data._probe_scan_dir(sd)
    except Exception:
        return None
    if ok is None:
        return None                 # (a slow probe: can't tell yet)
    if not ok and not _data._is_remote_root(sd["path"]):
        # A local drive that went away since the last probe: mark it now, so
        # the lists mark (or hide) its tracks and auto-play skips them.
        try:
            get_store().set_scan_dir_status(sd["path"], "unavailable")
        except Exception:
            pass
    return None if ok else sd["path"]


def _ogg_needs_transcode(ext: str, request: Request) -> bool:
    """Ogg/Opus: some clients (Safari < 18.4) can't decode it — route those to
    the transcoder (→ WAV, which every browser plays) instead of a native
    .ogg/.opus that fails silently.  Prefer the client's DECLARED capability
    (sb_caps), keyed by extension — ``.opus`` is Opus; ``.ogg`` is usually
    Vorbis but may be Opus, so accept EITHER (uses the vorbis cap too).
    Fall back to the Safari-version UA heuristic when nothing was declared."""
    if ext == ".opus":
        _ogg_sup = _client_supports("opus", request)
    elif ext == ".ogg":
        _o = _client_supports("opus", request)
        _v = _client_supports("vorbis", request)
        _ogg_sup = None if (_o is None and _v is None) else (bool(_o) or bool(_v))
    else:
        return False
    return (_ogg_sup is False) if _ogg_sup is not None else _safari_lacks_ogg(request)


# ── Remote files: play while they download ─────────────────────────────────
# A remote track served as-is (mp3 / flac / wav / ogg / opus) used to wait
# for the whole file to land in the remote cache before its first byte.  Now
# the download streams into the cache and the response reads the growing
# file (``RemoteCache.open_progressive``): exact Content-Length, 206 answers
# against the final size, and a seek that lands well past what has arrived is
# answered straight from the share until the download catches up.
_FAR_SEEK_MIN_BYTES = 2 * 1024 * 1024   # never go direct for a smaller gap…
_FAR_SEEK_WAIT_S = 1.0                  # …or one the download closes this fast
_FAR_SEEK_OPEN_S = 3.0                  # a share that can't open a read this fast: wait
# Direct share reads run on their own threads: an open stuck waiting for a
# pooled FTP connection must not tie up the default executor.
_DIRECT_READ_POOL: "concurrent.futures.ThreadPoolExecutor | None" = None


def _direct_read_pool():
    global _DIRECT_READ_POOL
    if _DIRECT_READ_POOL is None:
        import concurrent.futures
        _DIRECT_READ_POOL = concurrent.futures.ThreadPoolExecutor(
            max_workers=16, thread_name_prefix="remote-direct")
    return _DIRECT_READ_POOL


def _share_marked_down(scan_root: str) -> bool:
    """The health monitor has flagged this share unavailable (it keeps the
    source registered while it retries)."""
    try:
        from soniqboom.core.store import get_store
        return any(sd.get("path") == scan_root and sd.get("status") == "unavailable"
                   for sd in get_store().list_scan_dirs())
    except Exception:
        return False


def _range_bounds(request: Request, size: int) -> tuple[int, int, bool]:
    """``(start, end, ranged)`` of a single-range request against ``size``
    bytes — the parse ``_growing_file_range_response`` applies
    (``_parse_audio_range``); an unsatisfiable range reads as the whole file
    here (that response answers it with a 416)."""
    rng = _request_audio_range(request, size)
    if rng is None:
        return 0, size - 1, False
    return rng[0], rng[1] - 1, rng[2]


async def _maybe_remote_progressive(request: Request, track, *, target_format: str | None,
                                    max_bitrate_kbps: int,
                                    force_transcode: bool) -> Response | None:
    """Serve a remote track that plays as-is while its download runs — or
    None for everything else (cached, archive members, rendered / transcoded
    formats, an unconnected share, a failed start), which the regular
    ``_resolve_play_source`` path then handles exactly as before."""
    path_str = track.path or ""
    if (request.method != "GET" or force_transcode or "::" in path_str
            or not is_remote_path(path_str)):
        return None
    from soniqboom.core import catalogue
    is_cat = catalogue.is_catalogue_path(path_str)
    if is_cat and _catalogue_size(track) < _CATALOGUE_PROGRESSIVE_MIN:
        return None                     # a small catalogue tune: fetched whole (permit + merge)
    ext, uade_named = _render_ident(path_str, track)
    if ext not in NATIVE or uade_named:
        return None
    want = (target_format or "").strip().lower()
    if want and want != "raw" and want in TRANSCODE_MIME and want != ext.lstrip("."):
        return None                     # another codec asked for → transcode
    if max_bitrate_kbps > 0 and want != "raw":
        return None                     # a bitrate cap may need a transcode
    if _ogg_needs_transcode(ext, request):
        return None
    from soniqboom.core.filesource import get_source, parse_remote_path
    from soniqboom.core.remote_cache import ProgressiveRead, get_cache
    try:
        scan_root, remote_path = parse_remote_path(path_str)
    except ValueError:
        return None
    source = get_source(scan_root) if remote_path else None
    if source is None:
        return None
    cache = get_cache()
    if cache.peek_cached(scan_root, remote_path) or _share_marked_down(scan_root):
        return None                     # cached / known down: the regular path
    if is_cat and not catalogue.permit_play(path_str):
        return None                     # (the regular path answers the rate limit)
    if is_cat and _catalogue_size(track) > _CATALOGUE_WHOLE_MAX:
        # Too big to download whole: straight from the archive, never cached.
        return await _catalogue_passthrough(request, track, source, remote_path, NATIVE[ext])
    try:
        got = await asyncio.get_running_loop().run_in_executor(
            None, functools.partial(
                cache.open_progressive, scan_root, remote_path, source, lane="stream",
                ident=None if is_cat else (getattr(track, "file_size", 0),
                                           getattr(track, "mtime", 0))))
    except Exception as exc:
        # The regular path retries and maps it (404 / reconnect / 502).
        log.info("Progressive start for %s failed (%s: %s)", path_str,
                 type(exc).__name__, exc)
        return None
    if not isinstance(got, ProgressiveRead):
        if is_cat:
            from soniqboom.core import online_catalog
            online_catalog.merge_after_play(track.id, got)
        return await _range_file_response(request, got, media_type=NATIVE[ext])
    if got.size <= 0 or (got.done and not got.ok):
        os.close(got.fd)                # empty, or failed just now → regular path
        return None
    if is_cat:
        _merge_when_downloaded(track.id, scan_root, remote_path)
    return await _remote_progressive_response(
        request, got, NATIVE[ext], source, remote_path)


def _upstream_validators(stream) -> "tuple[str | None, str | None]":
    """``(ETag, Last-Modified)`` an HTTP source answered a read with (a
    WebDAV / HTTP catalogue stream keeps its response), else ``(None,
    None)`` — an FTP archive has none."""
    resp = getattr(stream, "_resp", None)
    hdrs = getattr(resp, "headers", None)
    if hdrs is None:
        return None, None
    try:
        return hdrs.get("etag") or None, hdrs.get("last-modified") or None
    except Exception:                                   # noqa: BLE001
        return None, None


async def _catalogue_passthrough(request: Request, track, source, remote_path: str,
                                 media_type: str) -> Response:
    """A catalogue file too big to download whole (``_CATALOGUE_WHOLE_MAX``)
    played straight from its archive, one request's range at a time — never
    put in the remote cache (one multi-GB mix would empty it), and a play
    skipped or stopped stops its download with its request.  The file's size
    comes from the archive's answer to that range (no size of an earlier
    version, no HEAD).  Its tags and length come from its head and tail,
    once (``_ranged_tag_read_for_info``)."""
    from soniqboom.core import catalogue as _catalogue
    loop = asyncio.get_running_loop()
    # The archive's reads run on the share-read threads, like a far seek's
    # (``_remote_direct_range``): never queued behind a scan on the default
    # executor while a listener waits.
    pool = _direct_read_pool()
    path_str = str(track.path or "")
    croot = _catalogue.root_of(path_str) or ""
    start, stop, ranged = 0, None, False         # (stop: the last byte, None = to the end)
    spec = (request.headers.get("range") or "").strip().lower()
    # One range is passed on; several are ignored (the whole file, RFC 9110
    # §14.2 — the archive is read one stream at a time).
    m = (re.match(r"^bytes=\s*(\d*)\s*-\s*(\d*)$", spec)
         if spec and "," not in spec else None)
    if m and m.group(1):
        start, ranged = int(m.group(1)), True
        stop = int(m.group(2)) if m.group(2) else None
        if stop is not None and stop < start:
            start, stop, ranged = 0, None, False     # (malformed: the whole file)
    elif m and m.group(2):                       # the last N bytes: the size first
        try:
            st = await loop.run_in_executor(
                pool, functools.partial(source.stat, remote_path, lane="stream", strict=True))
        except Exception:                               # noqa: BLE001
            st = None
        total0 = int(getattr(st, "size", 0) or 0)
        if total0 > 0:
            start, ranged = max(0, total0 - int(m.group(2))), True

    def _open():
        return source.open_stream(remote_path, offset=start, lane="stream",
                                  length=None if stop is None else stop - start + 1)

    def _close_late(f) -> None:
        """Close the stream an open whose request went away still produced."""
        if f.cancelled() or f.exception() is not None:
            return
        try:
            pool.submit(f.result().close)
        except RuntimeError:                            # pool shut down
            f.result().close()

    async def _open_mapped():
        fut = loop.run_in_executor(pool, _open)
        try:
            # (Shielded: a request cancelled while the open runs leaves it
            # running; the stream it produces is closed, never dropped open.)
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            fut.add_done_callback(_close_late)
            raise
        except FileNotFoundError:
            raise HTTPException(404, _missing_on_source(path_str))
        except _catalogue.CatalogueFetchRefused:
            raise HTTPException(409, "Not fetched from the catalogue yet")
        except ConnectionError:
            raise _offline_error(croot)
        except Exception as exc:                        # noqa: BLE001
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 404:
                raise HTTPException(404, _missing_on_source(path_str))
            log.info("Streaming %s from its archive failed: %s", remote_path, exc)
            raise HTTPException(502, f"The archive could not send the file ({type(exc).__name__})")
    async def _close_up(u) -> None:
        # (Shielded: a request cancelled meanwhile still closes the
        # archive's stream — an open connection, an FTP slot.)
        await asyncio.shield(loop.run_in_executor(pool, u.close))
    up = await _open_mapped()
    inner = getattr(up, "_inner", up)
    # The archive's own validators (an HTTP archive's ETag / Last-Modified),
    # passed on; a Range under an If-Range they no longer match is answered
    # with the whole file (RFC 9110 §13.1.5), from its start.
    etag, last_modified = _upstream_validators(inner)
    if ranged and not _if_range_holds(request, etag, last_modified):
        await _close_up(up)
        start, stop, ranged = 0, None, False
        up = await _open_mapped()
        inner = getattr(up, "_inner", up)
        etag, last_modified = _upstream_validators(inner)
    total = getattr(up, "size", None)
    if total is None and ranged:
        # (No total in the answer — "bytes N-M/*": the size asked once.)
        try:
            st = await loop.run_in_executor(
                pool, functools.partial(source.stat, remote_path, lane="stream", strict=True))
            total = int(getattr(st, "size", 0) or 0) or None
        except Exception:                               # noqa: BLE001
            total = None
        if total is None:
            await _close_up(up)
            raise HTTPException(502, "The archive didn't tell the file's size")
    if start and getattr(inner, "_skip", 0):
        await _close_up(up)
        raise HTTPException(502, "The archive doesn't answer ranged reads")
    if total is not None and start >= total > 0:
        await _close_up(up)
        h416 = {"Content-Range": f"bytes */{total}", "Accept-Ranges": "bytes"}
        if etag:
            h416["ETag"] = etag
        if last_modified:
            h416["Last-Modified"] = last_modified
        return Response(status_code=416, headers=h416)
    if (track.id not in _RANGED_INFO_DONE and track.id not in _INFO_READS
            and _catalogue_unmerged(track) and not _read_by_ranges(track)
            and Path(path_str).suffix.lower() in _RANGED_TAG_EXTS):
        _ranged_tag_read_for_info(track.id, track, "play", permit=False)
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if etag:
        headers["ETag"] = etag
    if last_modified:
        headers["Last-Modified"] = last_modified
    left = None
    if total:
        end = total - 1 if stop is None else min(stop, total - 1)
        left = end - start + 1
        headers["Content-Length"] = str(left)
        if ranged:
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"

    async def _body():
        remaining = left
        pending = None                       # the read a worker thread is doing
        try:
            while remaining is None or remaining > 0:
                n = 256 * 1024 if remaining is None else min(256 * 1024, remaining)
                pending = loop.run_in_executor(pool, up.read, n)
                # (shielded: a listener going away must not mark the read done
                # while its thread still reads — the close waits for it)
                chunk = await asyncio.shield(pending)
                pending = None
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
        except Exception as exc:                        # noqa: BLE001
            log.info("Streaming %s from its archive stopped: %s", remote_path, exc)
        finally:
            def _close(_f=None) -> None:
                try:
                    up.close()
                except Exception:                       # noqa: BLE001
                    pass
            if pending is not None and not pending.done():
                # (A listener gone mid-read: closed once that read returns.)
                pending.add_done_callback(lambda f: loop.run_in_executor(pool, _close))
            else:
                # (Shielded: a body cancelled again while it ends — the
                # listener gone — still closes the archive's stream.)
                await asyncio.shield(loop.run_in_executor(pool, _close))
    return _CleanupStreamingResponse(_body(), status_code=206 if ranged and total else 200,
                             media_type=media_type, headers=headers)


_MERGE_WATCHERS: dict = {}               # track id → its watcher (one per track)


def _merge_when_downloaded(track_id: str, scan_root: str, remote_path: str) -> None:
    """A catalogue file streamed while it downloads: its first-play read
    (``merge_after_play``) once the whole file is in the cache — one watcher
    per track, however many range requests the player sends."""
    from soniqboom.core.remote_cache import get_cache
    running = _MERGE_WATCHERS.get(track_id)
    if running is not None and not running.done():
        return

    async def _watch() -> None:
        cache = get_cache()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 6 * 3600
        while loop.time() < deadline:
            await asyncio.sleep(2.0)
            local = cache.get_cached(scan_root, remote_path)
            if local is None and not cache.downloading(scan_root, remote_path):
                # Ended — maybe just now, between the two looks: once more.
                local = cache.get_cached(scan_root, remote_path)
                if local is None:
                    return               # the download failed: nothing to read
            if local is not None:
                from soniqboom.core import online_catalog
                online_catalog.merge_after_play(track_id, local)
                return
    t_ = asyncio.get_running_loop().create_task(_watch(), name=f"catalogue-merge-wait[{track_id}]")
    _MERGE_WATCHERS[track_id] = t_
    _INFO_READ_TASKS.add(t_)
    t_.add_done_callback(_INFO_READ_TASKS.discard)
    t_.add_done_callback(lambda _t, k=track_id: _MERGE_WATCHERS.pop(k, None)
                         if _MERGE_WATCHERS.get(k) is _t else None)


async def _remote_progressive_response(request: Request, handle, media_type: str,
                                       source, remote_path: str) -> Response:
    loop = asyncio.get_running_loop()
    size = handle.size
    fd = _FdHandle(handle.fd)
    complete = asyncio.Event()
    data_ev = asyncio.Event()
    flags = {"no_pad_on_failure": True, "never_pad": True, "clean_exit": None,
             "subscribers": 1}

    def _wake() -> None:
        if handle.done:
            flags["clean_exit"] = handle.ok
            complete.set()
        data_ev.set()
        data_ev.clear()

    def _on_progress() -> None:                 # runs on the download thread
        try:
            loop.call_soon_threadsafe(_wake)
        except RuntimeError:                    # loop closed during shutdown
            pass

    handle.add_listener(_on_progress)
    release = BackgroundTask(handle.remove_listener, _on_progress)
    headers = {"X-Remote-Stream": "progressive"}
    start, end, ranged = _range_bounds(request, size)
    if ranged and start > 0 and not handle.done:
        gap = start - handle.written
        if gap > max(_FAR_SEEK_MIN_BYTES, handle.rate * _FAR_SEEK_WAIT_S):
            resp = await _remote_direct_range(
                handle, size, start, end, media_type, source, remote_path, fd, release)
            if resp is not None:
                return resp
    return await _growing_file_range_response(
        request, handle.path, size, complete, media_type, headers=headers,
        data_event=data_ev, inflight=flags, background_task=release, fd=fd,
    )


async def _remote_direct_range(handle, size: int, start: int, end: int, media_type: str,
                               source, remote_path: str, fd: "_FdHandle",
                               release) -> Response | None:
    """Answer a seek far past the downloaded prefix straight from the share,
    switching to the local copy — for good — once the download has caught
    up (when the reader then outruns the download it waits for it, it never
    re-opens the share; only a download that FAILED or stopped moving for
    ``_GROWING_READ_TIMEOUT`` sends it back to the share, to the end).
    None when the share can't open a read promptly (e.g. an FTP pool with no
    free stream connection) — the caller then waits on the download instead.

    Every share stream this opens is closed exactly once, also when the
    request is cancelled while an open is still running in its thread."""
    from soniqboom.core.filesource import borrow_wait

    loop = asyncio.get_running_loop()
    pool = _direct_read_pool()

    def _open(off: int, cap: "float | None"):
        if cap is None:
            return source.open_stream(remote_path, offset=off, lane="stream",
                                      length=end + 1 - off)
        # A pooled-FTP open gives up with the caller instead of staying
        # queued as a priority stream-lane waiter (holding back the server's
        # scan / browse borrows) for the pool's full 60 s.
        with borrow_wait(cap):
            return source.open_stream(remote_path, offset=off, lane="stream",
                                      length=end + 1 - off)

    def _close_late(f) -> None:
        """Close the stream an abandoned open still produced."""
        try:
            if f.cancelled() or f.exception() is not None:
                return
            st_late = f.result()
        except BaseException:
            return
        try:
            pool.submit(st_late.close)
        except RuntimeError:                    # pool shut down
            st_late.close()

    fut = loop.run_in_executor(pool, _open, start, _FAR_SEEK_OPEN_S)
    try:
        st = await asyncio.wait_for(asyncio.shield(fut), timeout=_FAR_SEEK_OPEN_S)
    except asyncio.CancelledError:
        fut.add_done_callback(_close_late)
        raise
    except Exception as exc:
        log.info("Direct read of %s at %d unavailable (%s) — waiting on the download",
                 remote_path, start, type(exc).__name__)
        fut.add_done_callback(_close_late)
        return None
    if st.size is not None and int(st.size) != size:
        try:
            pool.submit(st.close)
        except RuntimeError:                    # pool shut down
            st.close()
        return None
    # The open share stream, closed by the body — or by the response's
    # cleanup when the body never runs (client gone before it started).  A
    # close waits for a read still running in a worker thread (cancelled
    # request): closing a stream mid-read races the read on its socket.
    held: dict = {"st": st, "rd": None}
    held_lock = threading.Lock()      # the body (loop) and the cleanup (a thread)

    def _close_held() -> None:
        with held_lock:
            s_, held["st"] = held["st"], None
            rd = held["rd"]
        if s_ is None:
            return

        def _go(_f=None) -> None:
            try:
                pool.submit(s_.close)
            except RuntimeError:
                s_.close()
        if rd is not None and not rd.done():
            rd.add_done_callback(_go)
        else:
            _go()

    progressed = asyncio.Event()

    def _on_download() -> None:                 # runs on the download thread
        try:
            loop.call_soon_threadsafe(progressed.set)
        except RuntimeError:                    # loop closed during shutdown
            pass

    add_listener = getattr(handle, "add_listener", None)
    if add_listener is not None:
        add_listener(_on_download)

    async def _share_read(pos: int, n: int) -> bytes:
        if held["st"] is None:
            f = loop.run_in_executor(pool, _open, pos, None)
            try:
                held["st"] = await asyncio.shield(f)
            except asyncio.CancelledError:
                f.add_done_callback(_close_late)
                raise
        # A concurrent future, not ``run_in_executor``'s wrapper: a cancelled
        # request cancels the wrapper at once, while the read keeps running.
        rd = pool.submit(held["st"].read, n)
        held["rd"] = rd
        return await asyncio.wrap_future(rd)

    async def _body():
        pos = start
        local = False            # reading the downloaded copy (and staying there)
        back_to_share = False    # the download failed / stalled: share reads to the end
        seen, seen_at = -1, time.monotonic()
        try:
            while pos <= end:
                if not local and not back_to_share and pos < handle.written:
                    local = True
                    _close_held()
                if local:
                    written = handle.written
                    if pos >= written:
                        if written != seen:
                            seen, seen_at = written, time.monotonic()
                        if ((handle.done and not handle.ok)
                                or time.monotonic() - seen_at > _GROWING_READ_TIMEOUT):
                            # The download failed or stopped moving: finish
                            # from the share (once — no way back).
                            local, back_to_share = False, True
                            continue
                        progressed.clear()
                        if pos >= handle.written and not handle.done:
                            try:
                                await asyncio.wait_for(
                                    progressed.wait(),
                                    timeout=1.0 if add_listener is not None else 0.05)
                            except asyncio.TimeoutError:
                                pass
                        continue
                    n = min(_RANGE_STREAMING_CHUNK, handle.written - pos, end + 1 - pos)
                    chunk = await fd.pread(n, pos)
                else:
                    chunk = await _share_read(pos, min(_RANGE_STREAMING_CHUNK, end + 1 - pos))
                if not chunk:
                    log.warning("Direct read of %s ended at %d of %d", remote_path,
                                pos, end + 1)
                    return                      # short body → the client retries
                yield chunk
                pos += len(chunk)
        finally:
            remove = getattr(handle, "remove_listener", None)
            if remove is not None:
                remove(_on_download)
            _close_held()
            fd.close()

    def _cleanup() -> None:
        remove = getattr(handle, "remove_listener", None)
        if remove is not None:
            remove(_on_download)
        _close_held()

    headers = _accel_off({
        "Accept-Ranges": "bytes",
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Content-Length": str(end - start + 1),
        "X-Remote-Stream": "direct",
    })
    return _CleanupStreamingResponse(
        _body(), status_code=206, media_type=media_type, headers=headers,
        background=_compose_backgrounds(release, BackgroundTask(fd.close),
                                        BackgroundTask(_cleanup)),
    )


def _offline_error(root: str) -> HTTPException:
    from soniqboom.core.filesource import credentials_refused
    from soniqboom.core import catalogue as _catalogue
    if _catalogue.is_catalogue_root(root):
        name = _catalogue.label_of(root) or root
        return HTTPException(
            503, f"{name} can't be reached right now — tunes played before still play; "
                 "try this one again later")
    if credentials_refused(root):
        # ``get_source`` hides a share whose sign-in is backing off: no play
        # logs in with credentials the server refused (lockout risk).
        return HTTPException(
            503, f"Sign-in refused: the server of {root} refused its credentials — "
                 "update them or press Reconnect to play this track")
    return HTTPException(
        503, f"Source offline: {root} isn't connected — reconnect it to play this track")


class _ServePlan:
    """How ``stream_track`` serves a file that isn't rendered (``_serve_plan``):
    ``kind`` ``"direct"`` (the file as is, ``media_type``), ``"inflight"``
    (the in-flight WAV: ``_serve_inflight_wav`` at ``eff_rate`` /
    ``channels_hint``) or ``"transcode"`` (``eff_codec`` at ``eff_br`` kbps
    and ``eff_rate``)."""

    __slots__ = ("kind", "media_type", "detected_codec", "eff_codec", "eff_mime",
                 "eff_br", "eff_rate", "channels_hint", "original_codec", "cap")

    def __init__(self, kind: str, *, media_type: "str | None" = None,
                 detected_codec: "str | None" = None, eff_codec: str = "",
                 eff_mime: str = "", eff_br: int = 0, eff_rate: "int | None" = None,
                 channels_hint: "int | None" = None, original_codec: str = "",
                 cap: int = 0) -> None:
        self.kind, self.media_type, self.detected_codec = kind, media_type, detected_codec
        self.eff_codec, self.eff_mime, self.eff_br = eff_codec, eff_mime, eff_br
        self.eff_rate, self.channels_hint = eff_rate, channels_hint
        self.original_codec, self.cap = original_codec, cap

    def __repr__(self) -> str:
        return "_ServePlan(" + ", ".join(f"{k}={getattr(self, k)!r}" for k in self.__slots__) + ")"


class _ClientView:
    """What the codec routing reads of a request (its headers and cookies:
    ``_is_safari``, ``_client_supports``, ``_ogg_needs_transcode``), kept
    for work that runs after the request — a prewarm deciding what the same
    client's next play will be served."""

    __slots__ = ("headers", "cookies")

    def __init__(self, request) -> None:
        hdrs = getattr(request, "headers", None)
        self.headers = {str(k).lower(): v for k, v in hdrs.items()} if hdrs else {}
        self.cookies = dict(getattr(request, "cookies", None) or {})


# A label an older scan gave a file of these codecs: Dolby Digital (Plus) in
# an MP4 file was labelled "AAC", an Opus stream in an ``.ogg`` "Ogg Vorbis".
_DOLBY_LABEL = {"ac3": "AC-3", "eac3": "E-AC-3"}
# The fields an older scan left empty on an Opus ``.ogg`` it couldn't read.
_OPUS_REFILL = ("duration", "channels", "sample_rate", "bitrate", "artist", "album",
                "album_artist", "genre", "year", "track_number", "total_tracks",
                "disc_number", "composer", "comment", "replaygain_track_gain",
                "replaygain_album_gain")
_LABEL_CHECKED: set = set()


async def _correct_format_label(track_id: str, track, path: Path, ext: str,
                                detected_codec: "str | None") -> None:
    """Give a track what the current scan reads of its file when an older
    scan's label is wrong (``_DOLBY_LABEL``) — found by this play's codec
    probe, or, for an ``.ogg``, by the head of the file it plays.  An Opus
    ``.ogg`` an older scan couldn't read (a stub: no length, channels or
    tags) is read again, and its empty fields filled.  A rescan reads only
    changed files, so this is how such a track gets them.  Each track is
    checked once per run.  Never raises."""
    try:
        have = getattr(track, "format", None) or ""
        if have not in ("AAC", "Ogg Vorbis") or track_id in _LABEL_CHECKED:
            return
        if len(_LABEL_CHECKED) >= 100_000:
            _LABEL_CHECKED.clear()
        _LABEL_CHECKED.add(track_id)
        fields: dict = {}
        if have == "AAC" and detected_codec in _DOLBY_LABEL:
            fields = {"format": _DOLBY_LABEL[detected_codec], "is_lossless": False}
        elif have == "Ogg Vorbis" and ext == ".ogg":
            from soniqboom.core import metadata as _md
            if await _pb(_md._ogg_is_opus, path):
                fields = {"format": "Opus", "is_lossless": False}
                fresh = (await _pb(_md.extract, path, track_id)).model_dump()
                for k in _OPUS_REFILL:
                    v = fresh.get(k)
                    if v not in (None, "", [], 0, 0.0) and not getattr(track, k, None):
                        fields[k] = v
        if not fields:
            return
        from soniqboom.core.store import get_store
        if get_store().update_track_fields(track_id, fields):
            log.info("Format of %s corrected: %s -> %s (%s)", track_id, have,
                     fields["format"], ", ".join(sorted(fields)))
    except Exception:
        log.debug("Format label check of %s failed", track_id, exc_info=True)


# The most PCM a WAV header can describe: a longer in-flight WAV would end
# there (``_build_wav_header`` caps its size fields).
_WAV_DATA_MAX = 0xFFFFFFFF - 36


def _inflight_wav_fits(track, rate: "int | None" = None,
                       channels: "int | None" = None) -> bool:
    """Does the in-flight WAV of ``track`` (24-bit; ``channels`` / ``rate``,
    else the track's own) fit in a WAV header?  A long multichannel
    file (a 5.1 concert at 48 kHz from about 80 minutes) doesn't: it is
    transcoded instead (``_serve_plan``), which keeps its channels in FLAC.
    True when its length, rate or channels aren't known."""
    try:
        dur = float(getattr(track, "duration", 0) or 0)
        ch = int(channels or getattr(track, "channels", 0) or 0)
        rate = int(rate or getattr(track, "sample_rate", 0) or 0)
    except (TypeError, ValueError):
        return True
    if dur <= 0 or ch <= 0 or rate <= 0:
        return True
    return dur * rate * ch * 3 * 1.01 < _WAV_DATA_MAX


async def _serve_plan(request, track, path: Path, ext: str, *,
                      target_format: "str | None", max_bitrate_kbps: int,
                      target_sample_rate: int, force_transcode: bool) -> _ServePlan:
    """The decision ``stream_track`` makes for a file it doesn't render: serve
    it as is, as the in-flight WAV, or transcoded — for this client
    (``request``: the request, or a ``_ClientView`` of one) and these
    transcode hints.  The next-track prewarm asks the same question, so it
    prepares exactly what the play will read (``_prewarm_conversion``)."""
    # ── Native: serve directly with Range support ─────────────────────────────
    # Skipped when:
    #   • ``force_transcode=1`` is on the URL — the client's ``audio.error``
    #     retry uses that to route the next attempt through ffmpeg, which
    #     tolerates corrupt-frame LOST_SYNC and produces a cleanly-demuxable
    #     WAV.  Healthy files still hit the fast path on the first attempt;
    #     only failing playbacks pay the transcode cost.
    #   • The client asked for a different codec via Subsonic's ``?format=``
    #     param (Amperfy/iOS always asks for ``format=mp3``, because iOS
    #     can decode MP3 from any AVPlayer URL; FLAC requires the file to
    #     either be served via the proper extension or routed through a
    #     framework component that's not always available on background
    #     threads).  Before this fan-out we'd hand Amperfy raw FLAC bytes
    #     labelled ``audio/flac`` regardless of its ``format=mp3`` request
    #     — Amperfy treated the resulting unintelligible stream as a
    #     zero-duration track and auto-advanced through the entire queue.
    #     Honour the explicit format hint and re-route through the
    #     transcoder for files whose source extension doesn't match.
    _src_codec = ext.lstrip(".")  # 'flac' / 'mp3' / 'wav' / 'ogg' / 'opus'
    _format_mismatch = bool(
        target_format
        and target_format.lower() in TRANSCODE_MIME
        and target_format.lower() != _src_codec
    )
    _old_safari_ogg = _ogg_needs_transcode(ext, request)
    # A client bitrate cap (Subsonic ``maxBitRate``) below the source's
    # bitrate also forces a transcode — only Subsonic requests carry one,
    # so a web play never pays for the bitrate lookup.
    _cap = 0
    if (max_bitrate_kbps > 0
            and (target_format or "").strip().lower() != "raw"):
        _src_kbps = await _source_kbps(track, path, ext)
        if _src_kbps > max_bitrate_kbps or (
                _src_kbps == 0 and ext not in _LOSSY_SRC_CODEC):
            _cap = max_bitrate_kbps
    # A FLAC found damaged (core/flac_damage.py) plays from its transcode:
    # the file itself has holes a browser stalls in (a seek into it never
    # resumes; a damaged copy gets no seek table either), the transcode keeps
    # every sound in place with silence in the gaps.
    _damaged = ext == ".flac" and getattr(track, "defect", None) == "damaged"
    if (ext in NATIVE and not force_transcode and not _format_mismatch
            and not _old_safari_ogg and not _cap and not _damaged):
        return _ServePlan("direct", media_type=NATIVE[ext])

    # ── .m4a / .aac / .mp4 / .m4b / .m4r / .3gp: probe codec first ───────────
    # AAC in any MP4-family container → browsers can play it natively (serve
    # directly).  ALAC in .m4a/.mp4 → must transcode (Chrome/Firefox cannot
    # decode ALAC).  Probe result is reused in the transcode header to avoid
    # a second call.
    #
    # The container list was historically just (.m4a, .aac).  Real-world
    # libraries include .mp4 (Apple Books / podcasts), .m4b (audiobooks
    # specifically), .m4r (ringtones — surprisingly common in scraped
    # archives) and .3gp (mobile-origin recordings).  Treating these the
    # same as .m4a means an AAC-encoded audiobook plays without the
    # cold-start transcode penalty.
    detected_codec: str | None = None
    if ext in (".m4a", ".aac", ".mp4", ".m4b", ".m4r", ".3gp"):
        detected_codec = await _probe_codec(path)
        # Same format-mismatch guard as the NATIVE branch above — when a
        # Subsonic client (Amperfy, DSub, Symfonium) asks for ``format=mp3``
        # we must transcode, not serve raw AAC labelled as audio/mp4.
        _aac_mismatch = bool(
            target_format
            and target_format.lower() in TRANSCODE_MIME
            and target_format.lower() not in ("aac", "m4a")
        )
        # AAC plays natively almost everywhere → direct-serve, UNLESS the
        # client explicitly declared it can't (a rare codec-stripped
        # Chromium / Linux-Firefox-without-an-OS-AAC-decoder) via sb_caps.
        if (detected_codec == "aac" and not _aac_mismatch and not _cap
                and _client_supports("aac", request) is not False):
            return _ServePlan("direct", media_type="audio/mp4",
                              detected_codec=detected_codec)
        # ALAC (Apple Lossless): direct-serve to any client that can decode
        # it — the client's DECLARED capability (sb_caps) when present, else
        # the Safari UA heuristic.  Chrome/Firefox fail silently on ALAC, so
        # they fall through to the FLAC/WAV transcode.  (Transcoding to raw
        # audio/flac would itself break Safari, which is why ALAC-to-Safari
        # must stay direct.)
        _alac_sup = _client_supports("alac", request)
        _alac_ok = _alac_sup if _alac_sup is not None else _is_safari(request)
        if detected_codec == "alac" and _alac_ok and not _aac_mismatch and not _cap:
            return _ServePlan("direct", media_type="audio/mp4",
                              detected_codec=detected_codec)
        # ALAC on a client that can't decode it, or unknown → transcode

    # Honour per-request transcode overrides from the OpenSubsonic transcoding
    # extension (or any caller appending ?format=&maxBitRate=&sampleRate=).
    # Empty / 0 falls back to the server-configured defaults, preserving
    # backward compatibility with old clients that never sent these.
    eff_codec = (target_format or settings.transcode_format).lower()
    if eff_codec not in TRANSCODE_MIME:
        eff_codec = settings.transcode_format
    if _cap:
        # Under a bitrate cap: a lossy source keeps its codec (what
        # getTranscodeDecision promised), anything else goes to the
        # requested lossy codec or mp3 — FLAC has no bitrate knob.
        _want = (target_format or "").strip().lower()
        eff_codec = (_want if _want in ("mp3", "ogg")
                     else _LOSSY_SRC_CODEC.get(ext, "mp3"))
        if eff_codec == "ogg" and not _want and _old_safari_ogg:
            eff_codec = "mp3"           # (a Safari that can't play Ogg)
    eff_mime = TRANSCODE_MIME.get(eff_codec, "audio/flac")
    # The bitrate the encoder gets — and the cache key carries, so an
    # mp3@128 and an mp3@320 of the same track never share an entry.
    eff_br = (max_bitrate_kbps if (max_bitrate_kbps and eff_codec != "flac")
              else 0)

    # ── Adaptive cold start (PERC-8) ─────────────────────────────────────────
    # Three states, in priority order:
    #
    #   1. Final cache hit  → serve the WAV from disk with Range.  ZERO
    #                          penalty, sub-50 ms first byte.
    #   2. In-flight render → attach to the growing WAV file already being
    #                          written by an earlier subscriber.  Headers
    #                          carry the FINAL Content-Length so the audio
    #                          element computes the correct duration and
    #                          seeks against any byte ≤ rendered-position.
    #                          Seeks beyond block briefly until ffmpeg
    #                          catches up — typical wait is < 1 s because
    #                          the render runs ~5–10× realtime.
    #   3. Cold start       → pre-write a 44-byte WAV header to the cache
    #                          file, spawn ffmpeg writing raw PCM, then
    #                          serve as state 2.  Audio starts as soon as
    #                          the first ~64 KB of PCM is on disk
    #                          (typically < 300 ms).
    #
    # Net effect: from the user's perspective the track plays "instantly"
    # whether it's cached or not.  The ~30 s wait that used to gate
    # cold DSD plays is gone.

    # Subsonic-style transcode hints can ask for a non-WAV codec.  When
    # they do, fall back to the legacy block-then-serve path because the
    # in-flight protocol only knows how to serve WAV (the only format
    # whose total byte count is computable up front without encoding).
    # In practice this branch fires only for Subsonic clients with the
    # transcodeOffload extension, ~5 % of plays.
    use_inflight = ((target_format is None or target_format.lower() == "wav")
                    and not _cap)

    if ext in _DSD_EXTS:
        # Client may downshift the DSD output rate (e.g. mobile asking
        # for 48 kHz).  Clamp to the DSD ceiling so we never *upsample*
        # past the native 96 kHz default.
        eff_rate = min(target_sample_rate or _DSD_OUTPUT_RATE, _DSD_OUTPUT_RATE)
        target_channels_hint = 2
        original_codec = "dsd"
    else:
        eff_rate = target_sample_rate or None
        target_channels_hint = None
        original_codec = detected_codec or ext.lstrip(".") or "unknown"
    if use_inflight and not _inflight_wav_fits(track, eff_rate, target_channels_hint):
        # Too long for a WAV: transcoded, its channels kept — but Safari can't
        # play a FLAC stream that is still being encoded, so it gets the WAV in
        # stereo when that fits.
        if _is_safari(request) and _inflight_wav_fits(track, eff_rate, 2):
            target_channels_hint = 2
        else:
            use_inflight = False

    return _ServePlan("inflight" if use_inflight else "transcode",
                      detected_codec=detected_codec, eff_codec=eff_codec,
                      eff_mime=eff_mime, eff_br=eff_br, eff_rate=eff_rate,
                      channels_hint=target_channels_hint,
                      original_codec=original_codec, cap=_cap)


async def _endless_family(ext: str, uade_named: bool, path: Path) -> "str | None":
    """The engine that can play this tune endlessly (``core/endless``):
    "tracker" (openmpt123 — not an old MED / early DSIK module, which other
    engines play), "gme" (libgme — not a KSS kssrender plays, a GYM, or a VGM
    for chips libgme lacks), "uade" (not a SoundMon 1.0 module: uade refuses
    one, soundmonrender renders it to its end); None for every other tune
    (SID included — see ``core/endless``)."""
    from soniqboom.core import gme_render
    if uade_named and await _pb_at(path, _soundmon1_route, Path(path)):
        return None
    if uade_named or (ext in _UADE_EXTS and ext != ".hvl"):
        return "uade" if _find_renderer(settings.uade123_path, "uade123") else None
    if ext in _TRACKER_EXTS:
        def _head() -> bytes:
            try:
                with open(path, "rb") as fh:
                    return fh.read(4)
            except OSError:
                return b""
        head = await _pb_at(path, _head)
        if head == _DSM_EARLY_MAGIC or _old_med(head):
            return None
        return "tracker" if _find_renderer(settings.openmpt123_path, "openmpt123") else None
    if ext in _GME_EXTS_STREAM and ext not in (".gym",) and gme_render.is_available():
        if ext == ".kss" and _find_renderer(settings.kssrender_path, "kssrender"):
            return None
        if ext in (".vgm", ".vgz") and await _pb(gme_render.vgm_needs_other_engine, path):
            return None
        return "gme"
    return None


@router.get("/{track_id}/endless")
async def stream_endless(
    track_id: str,
    request: Request,
    subsong: int | None = Query(default=None, ge=0),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
):
    """A looping retro tune played endlessly (``core/endless``): a WAV of
    ``render_options.ENDLESS_SECONDS`` the engine produces as it is read,
    through the tune's own loop — the web player's seamless Repeat-One and
    "Play looping tunes endlessly".  A Range request starts the engine at
    that offset; never cached.  422 for a tune no engine plays endlessly
    (``_endless_family``) — the player then plays it as usual."""
    from soniqboom.core import endless as _endless
    await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id):           # (library access)
        raise _track_missing(track_id)
    track_id = _library_twin(track_id) or track_id
    track = await get_track(track_id)
    if not track:
        raise _track_missing(track_id)
    path, ext, uade_named, zip_pin = await _resolve_play_source(track_id, track)

    def _unpin() -> None:
        if zip_pin is not None:
            with contextlib.suppress(Exception):
                _zip_unpin(zip_pin)
    try:
        # (a cut Oktalyzer module: libopenmpt's, as in stream_track)
        _cut = await _pb(okt_cut_route, ext, uade_named, path)
        if _cut is not None:
            await okt_cut_answer(track_id, _cut, path)      # (415 with nothing to play)
            ext, uade_named = ".okt", False
        family = await _endless_family(ext, uade_named, path)
        if family is None:
            raise HTTPException(422, "This tune doesn't play endlessly.")
        wire = explicit_wire(subsong, request)
        if wire is None:
            track = await _bare_play_track(
                track_id, track, path, _probe_family(ext, uade_named, path))
        index = tune_index(track_id, track, wire)
        rate, channels, bits, float_ = _endless.FORMATS[family]
        fb = channels * bits // 8
        frames = int(_render_options.ENDLESS_SECONDS * rate)
        header = _build_wav_header(rate, channels, frames, bits_per_sample=bits, float_=float_)
        total = len(header) + frames * fb
        rng = _request_audio_range(request, total)
        hdrs = {"Accept-Ranges": "bytes", "X-Stream-Mode": "endless",
                "X-Endless-Engine": family, "Cache-Control": "no-store"}
        if rng is None:
            _unpin()
            return Response(status_code=416, media_type="audio/wav",
                            headers={**hdrs, "Content-Range": f"bytes */{total}"})
        start, end_excl, is_range = rng
        hl = len(header)
        pos = max(start, hl) - hl                  # PCM byte offset asked for
        first_frame = pos // fb
        skip = pos - first_frame * fb              # (a range inside a frame)
        start_s = first_frame / rate
        if end_excl > hl:
            if family == "tracker":
                binary = _find_renderer(settings.openmpt123_path, "openmpt123")
                # (libopenmpt seeks within one pass: a time past the song's
                # end is that far into its loop — ``core/endless.tracker_seek``)
                eng_s = start_s
                if start_s > 0:
                    from soniqboom.core import openmpt_vu
                    data = await _pb_at(path, path.read_bytes)
                    plan = await asyncio.to_thread(openmpt_vu.loop_plan, data, index)
                    eng_s = _endless.tracker_seek(start_s, plan)
                pcm = _endless.pipe_pcm(
                    _endless.tracker_cmd(binary, path, index, eng_s,
                                         _render_options.openmpt_ctl_args()),
                    skip_wav_header=False)
            elif family == "gme":
                data = await _pb_at(path, path.read_bytes)
                # (the song slot a cached play renders — a HES / KSS tune's
                # ``tune_slots`` entry: the tune index stays the wire's)
                pcm = _endless.gme_pcm(data, gme_slot(track, index), start_s)
            else:
                binary = _find_renderer(settings.uade123_path, "uade123")
                base = await _uade_resolve_base(track_id, track, path, index)
                pcm = _endless.pipe_pcm(
                    _endless.uade_cmd(binary, path, _uade_formats.player_args(path, binary),
                                      _uade_subsong_arg(index, base), start_s,
                                      _render_options.UADE_STEREO_ARGS),
                    cwd=_uade_cwd(path), skip_wav_header=True)
        else:
            pcm = None

        async def _body():
            sent = start
            if start < hl:
                piece = header[start:min(end_excl, hl)]
                sent += len(piece)
                yield piece
            if pcm is None:
                return
            drop = skip
            try:
                async for chunk in pcm:
                    if drop:
                        cut, drop = min(drop, len(chunk)), drop - min(drop, len(chunk))
                        chunk = chunk[cut:]
                    if not chunk:
                        continue
                    left = end_excl - sent
                    if len(chunk) >= left:
                        yield chunk[:left]
                        return
                    sent += len(chunk)
                    yield chunk
                # The engine stopped early (it failed): silence to the
                # promised length would pass it off as the tune — end here.
                raise _RenderAborted("the endless render ended early")
            finally:
                with contextlib.suppress(Exception):
                    await pcm.aclose()

        hdrs["Content-Length"] = str(end_excl - start)
        if is_range:
            hdrs["Content-Range"] = f"bytes {start}-{end_excl - 1}/{total}"
        return _CleanupStreamingResponse(
            _body(), status_code=206 if is_range else 200, media_type="audio/wav",
            headers=hdrs, background=BackgroundTask(_unpin))
    except BaseException:
        _unpin()
        raise


@router.get("/{track_id}")
@_webkit_aligned
async def stream_track(
    track_id: str,
    request: Request,
    seek: float = Query(default=0.0, ge=0.0, description="Start position in seconds"),
    subsong: int | None = Query(default=None, ge=0,
                                description="Tune (wire index) of a multi-tune file; "
                                            "absent = the file's default tune"),
    file_path: str | None = Query(default=None, alias="path",
                                  description="File path for on-demand ingestion"),
    # Per-request transcode hints from the OpenSubsonic transcoding extension
    # (or any client appending these to getStream).  Empty / 0 means "use the
    # server default" — preserves backward compatibility with old clients.
    target_format: str | None = Query(default=None, alias="format",
                                      max_length=16),
    max_bitrate_kbps: int = Query(default=0, alias="maxBitRate", ge=0, le=2_500_000),
    target_sample_rate: int = Query(default=0, alias="sampleRate", ge=0, le=384_000),
    # Force the on-demand transcode path even for ``NATIVE`` extensions
    # (.flac / .mp3 / .wav / .ogg / .opus).  Used by the client's
    # ``audio.error`` retry handler: when the browser bails with
    # ``MEDIA_ERR_SRC_NOT_SUPPORTED`` mid-stream on a FLAC with
    # corrupt-frame LOST_SYNC errors (or an MP3 with a bad MPEG header
    # somewhere in the middle), ffmpeg's libavcodec tolerates the bad
    # frames by resynchronising, so the transcoded WAV plays cleanly.
    # The query param is opt-in so healthy files keep the direct-byte-
    # range fast-path with zero overhead.
    force_transcode: bool = Query(default=False),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None, description="Subsonic auth username"),
    p: str | None = Query(default=None, description="Subsonic auth password"),
    s: str | None = Query(default=None, description="Subsonic token-mode salt"),
    t: str | None = Query(default=None, description="Subsonic token-mode hash"),
):
    # The cast byte-server (cast_stream.cast_stream) sets a ContextVar
    # AFTER it has validated the signed token in the URL path.  Reading
    # that ContextVar here lets us skip _require_stream_auth for the
    # anonymous cast path WITHOUT exposing a query-string toggle that
    # a malicious LAN client could append (the earlier "_internal_…"
    # kwarg approach was FastAPI-bindable as ?_internal_…=1, which
    # would have been an anonymous-stream bypass).  The Subsonic byte routes
    # set the same flag after authenticating the caller themselves.
    if not _cast_internal_bypass_ctx.get():
        await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id, file_path):  # (library access)
        raise _track_missing(track_id)
    # An online collection's tune that is a library file plays that file — and
    # is that file for the bookkeeping below (its renders are the file's).
    track_id = _library_twin(track_id) or track_id
    # Who listens (renders this request reads record it), and — for a play
    # start (``_is_play_start``) — that this listener now plays this track:
    # renders it left become stoppable at once (``_abandon_state``), and a
    # web player page that moved to another track retires its prewarms for
    # the tracks it passed over (``_retire_page_prewarms``).
    _tag = _CLIENT_TAG.get() or _client_tag(request, sb_session, u)
    _CLIENT_TAG.set(_tag)
    if _is_play_start(request):
        if _note_client_play(_tag, track_id):
            _retire_page_prewarms(request, sb_session, u, track_id)
    track = await get_track(track_id)
    if not track:
        # On-demand ingestion: if a file path was provided, extract metadata
        # and upsert to store so playback can proceed immediately.
        if file_path:
            track = await _ingest_on_demand(track_id, file_path)
        if not track:
            raise _track_missing(track_id)

    # A remote track that plays as-is starts while its download runs.
    _prog = await _maybe_remote_progressive(
        request, track, target_format=target_format,
        max_bitrate_kbps=max_bitrate_kbps, force_transcode=force_transcode)
    if _prog is not None:
        return _prog

    _zip_tmp: Path | None = None  # temp file to clean up after streaming
    path, ext, _uade_named, _zip_track_id_for_unpin = await _resolve_play_source(track_id, track)
    track = await refreshed_after_expand(track_id, track)
    track = await _catalogue_sid_read(track_id, track, ext)

    def _cleanup_tmp():
        if _zip_tmp is not None:
            _zip_tmp.unlink(missing_ok=True)
        if _zip_track_id_for_unpin is not None:
            try: _zip_unpin(_zip_track_id_for_unpin)
            except Exception: pass

    # Single cleanup task for EVERY return branch below.  It unlinks any temp
    # AND — crucially — runs _zip_unpin so a zip-member extraction's pin is
    # released once the response finishes.  All branches (native AND the
    # rendered SID/MIDI/tracker/GME/HVL/UADE paths) pass background=_bg.  The
    # rendered paths previously used a _zip_bg that was always None, so every
    # play of a zip-contained rendered tune leaked its pin and the extraction
    # could never evict.
    _bg = BackgroundTask(_cleanup_tmp) if (_zip_tmp or _zip_track_id_for_unpin) else None

    # Release the pin/temp on ANY failure path: if a renderer raises
    # (422 missing-bank, 501/502/504, or asyncio.CancelledError) before a
    # response carrying background=_bg is built, _bg never runs — so without
    # this the zip-member / .adlib extract pin would leak permanently and the
    # extract could never evict or be cleared.  The success path is untouched:
    # each branch returns a response with background=_bg, so the pin is held
    # for the whole stream and unpinned by _bg AFTER it finishes (never early).
    try:

        # ── Rendered formats: SID / MIDI / Tracker ───────────────────────────────
        # These are cached as WAV files so repeat playback is instant.
        # On cache miss, the renderer runs and the result is stored for next time.
        #
        # Which renders play while they run (progressive SID; ``_serve_live``
        # for the rest) and which are awaited whole was decided by measured
        # render speed (one 2026-10 Apple-silicon host, a ~3-minute tune each,
        # whole render): SID 9.7 s, libgme Mega Drive VGM 9.5 s, Dreamcast PSF
        # 9.1 s, GBA PSF 1.9 s, AdLib (Nuked OPL3) 1.5-2.0 s, MIDI 1.3-1.6 s,
        # SNDH 1.0-1.3 s, SPC 0.6 s — live.  Awaited, their whole render being
        # about as quick as a live start: openmpt trackers 0.14 s, HVL 0.31 s,
        # sc68 0.39 s (6.5 minutes of disk), YM 0.5 s (6.5 minutes).
        from soniqboom.core.conversion_cache import get_or_render

        # What a (Subsonic) client asked to change about a rendered track's
        # WAV — another codec, a bitrate cap, a time offset.  Inactive for
        # every web-UI play; see ``_serve_rendered``.
        xf = _rendered_xform(target_format, max_bitrate_kbps, seek)
        # Our own web UI (session cookie, no Subsonic auth in play, not the
        # cast byte server / an in-process Subsonic call) may be served
        # growing, still-rendering files.
        _web_session = (request.method == "GET"
                        and bool(sb_session)
                        and not (u or s or t)
                        and not _cast_internal_bypass_ctx.get())
        # A retro tune's stereo width (``render_options.stereo_width``) for
        # every client but the web player (which applies it in its own audio
        # chain): on a transcode of the render — ``format=`` / a bitrate cap
        # (Subsonic), DLNA's FLAC / MP3 links.  ``format=raw`` is the render
        # as it is.  (A mono SID render has no width: reset below.)
        if not _web_session and xf.codec:
            xf.width = _render_options.stereo_width()

        _c64 = ext in _SID_EXTS and await _pb(_is_c64_sid, path)
        # ``.psf`` is also Amiga SoundFactory's suffix: without the PSF magic
        # the file is a module, and uade plays it (like a magic-less .sid).
        if (ext == ".psf" and not _uade_named
                and not await _pb(_psf_has_magic, path)):
            _uade_named = True
        # An Oktalyzer module cut short: libopenmpt plays it (core/oktalyzer.py).
        _okt_cut = await _pb(okt_cut_route, ext, _uade_named, path)
        if _okt_cut is not None:
            await okt_cut_answer(track_id, _okt_cut, path)  # (415 with nothing to play)
            ext, _uade_named = ".okt", False
        elif (ext == ".okt" and _oktalyzer.named(path.name)
              and await okt_cut_clear(track_id, path)):
            # (badged cut, but the file reads whole now: uade's again)
            ext, _uade_named = Path(path.name).suffix.lower(), True
            track = await get_track(track_id) or track
        # The tune: the one the request names (SID / SNDH map that wire with
        # the file's start song themselves; every other renderer below takes
        # it as the tune index), or for a bare play the file's default tune —
        # for a multi-tune Amiga / libgme / sc68 file its first tune that
        # isn't empty, probed once.
        _wire = explicit_wire(subsong, request)
        if _wire is None:
            track = await _bare_play_track(
                track_id, track, path, _probe_family(ext, _uade_named, path, c64=_c64))
        subsong = tune_index(track_id, track, _wire)
        # A record scanned before its tunes were counted learns them from the
        # file at hand, in the background (``tune_list_backfill``).
        _start_tune_list_backfill(track_id, track, path, ext)
        # What the renders below are for: a renderer that refuses the file's
        # own default tune twice marks the track (core/unplayable.py).
        _unplayable.set_play(
            track_id, path, bare=_wire is None or subsong == tune_index(track_id, track, None),
            remote=is_remote_path(str(track.path or "")))

        if _c64:
            from soniqboom.core.conversion_cache import (
                _cache_key, find_shorter_sid_entry,
                start_background_render, get_cached, known_silent,
            )
            # Prefer per-track HVSC duration over the global default.  The
            # track record may carry ``hvsc_lengths`` (a list of per-subsong
            # durations) and/or a ``duration`` value already patched by the
            # HVSC rescan endpoint.  Fall back to the safety-cap default.
            # Clamped 5..3600 so we never feed sidplayfp -t0 (HVSC/meta
            # values are semi-trusted — QA residual #1).  The file is local
            # here: its header says which tune each wire plays (once per
            # track, remembered for the O(1) paths).
            await sid_start_song(track_id, track, path)
            target_dur = _sid_target_seconds(track, subsong)

            # A tune for two or three SID chips renders in stereo (its own
            # key variant — ``sid_stereo``); every other tune as before.
            _st, _sv = sid_stereo(track), _sid_key_variant(track)
            _chips = sid_chips(track)
            if not _st:
                xf.width = 100                    # (mono: nothing to widen)
            full_key = _cache_key(track_id, "sid", subsong, duration=target_dur, variant=_sv)
            from soniqboom.api import voices as _voices      # (the voice mixer's source)
            if not _SHARE_PLAYER.get():     # (a share visitor's play is no mixer source)
                _voices.note_voice_source("sid", track_id, subsong, full_key, path,
                                          _zip_track_id_for_unpin, duration=target_dur)

            # 1) Exact cache hit (correct duration) — cached packed: answered
            # from its decode while it is written.
            _packed = await _serve_packed_hit(
                request, full_key, background=_bg, xf=xf,
                headers={"X-Rendered": "sidplayfp", "X-Cache": "hit",
                         "X-SID-Target-Seconds": str(target_dur)})
            if _packed is not None:
                _spawn_sid_vu(full_key, _conversion_cache_mod._cache_path(full_key, "sid"),
                              path, subsong, target_dur, chips=_chips)
                return _packed
            exact = await get_cached(full_key)
            if exact:
                # Ensure the retro per-voice VU meter exists (background, dedup'd)
                # — covers SIDs cached before this feature and cache-hit replays,
                # which never reach the render-path triggers below.
                _spawn_sid_vu(full_key, exact, path, subsong, target_dur, chips=_chips)
                return await _serve_rendered(
                    request, exact,
                    headers={"X-Rendered": "sidplayfp", "X-Cache": "hit",
                             "X-SID-Target-Seconds": str(target_dur)},
                    background=_bg, xf=xf, track_id=track_id, source_key=full_key,
                )

            # 2) Shorter version available — serve it now, render full in background
            # (not when the client asked for another codec / offset: that
            # needs the full render).  Our web UI only: the player moves onto
            # the full render once it is ready, where another client would
            # play the shorter tune as the whole one — it gets the full-length
            # progressive render below instead.
            shorter = (None if xf.active or not _web_session else
                       await find_shorter_sid_entry(
                           track_id, subsong, target_dur,
                           full_key.split(f"__dur{target_dur}", 1)[1]))
            if shorter:
                short_path, short_dur = shorter
                await start_background_render(
                    full_key, "sid",
                    lambda: _render_sid(path, subsong=subsong, duration=target_dur, stereo=_st),
                )
                return await _range_file_response(
                    request, short_path, media_type="audio/wav",
                    headers={"X-Rendered": "sidplayfp", "X-Cache": "partial",
                             "X-SID-Cached-Seconds": str(short_dur),
                             "X-SID-Target-Seconds": str(target_dur)},
                    background=_bg,
                )

            # 3) No cache at all.  Stream sidplayfp's still-rendering WAV so
            # playback starts in ~0.2 s instead of blocking on the full render
            # (~tune_len/15).  ``_serve_sid_progressive`` answers with the
            # exact final length (a Content-Length, and a proper 206 against it
            # for Range/seek requests), so ANY GET client can take it — the web
            # UI, Subsonic, DLNA and the cast byte-server.  The gate:
            #   • GET only — a HEAD has its own route; never spawns a render.
            #   • no audio change asked (``xf``: another codec, a bitrate cap,
            #     a time offset — those need the finished WAV).
            #   • not a tune that just rendered silent (its 422 comes at once).
            # ``_serve_sid_progressive`` returns None (→ fall through to blocking)
            # when over the concurrency cap or on an immediate render failure (so
            # the error surfaces as a real 5xx, not silent silence), and raises
            # the cache's 422 for a tune that plays only silence.
            # Retro per-voice VU meter — spawned HERE, before the progressive
            # branch below can return.  Two reasons this must not sit further
            # down (where it used to, after ``get_or_render``):
            #   • the progressive path returns early, so a normal WEB play never
            #     reached it at all — the meter was generated only for the
            #     blocking (Subsonic/DLNA/cast) callers;
            #   • the VU pass renders from the SOURCE .sid and writes to the
            #     cache key's deterministic ``.vu`` path, so it does NOT depend
            #     on the audio ever being cached.  That matters because a
            #     listener who skips away mid-tune leaves NOTHING cached (the
            #     progressive finaliser discards the temp unless the client
            #     consumed every byte) — under the old placement the sidecar
            #     could then never be generated, on this play or any later one.
            # Idempotent + dedup'd on the cache key, so calling it on every play
            # (warm or cold) is free once the sidecar exists.
            ensure_sid_vu_sidecar(track_id, path, subsong, target_dur, chips=_chips)

            if request.method == "GET" and not xf.active and not known_silent(full_key):
                _resp = await _serve_sid_progressive(
                    request, path, subsong, target_dur, full_key,
                    base_headers={"X-Rendered": "sidplayfp", "X-Cache": "miss-progressive",
                                  "X-SID-Target-Seconds": str(target_dur)},
                    background=_bg, web=_web_session, stereo=_st, chips=_chips,
                )
                if _resp is not None:
                    return _resp
                # else: over cap or immediate render failure — fall through to
                # the blocking path.
            elif (request.method == "GET" and xf.codec and not xf.seek
                    and not known_silent(full_key)):
                # Another codec (Subsonic ``format=`` / a bitrate cap, no time
                # offset): a live encode of the progressive render as it grows
                # — its length is exact, so an estimated Content-Length works
                # too.  Over the pool cap / an immediate failure: blocking.
                _done = await _cached_rendered_transcode(track_id, xf, full_key)
                _feed = (None if _done is not None else
                         await sid_wav_feed(path, subsong, target_dur, full_key, stereo=_st))
                if _done is not None:
                    return await _serve_rendered_transcode_hit(
                        request, _done, xf, {"X-Rendered": "sidplayfp",
                                             "X-SID-Target-Seconds": str(target_dur)}, _bg)
                if _feed is not None:
                    _settled = _SID_PROG_DONE.get(full_key)

                    async def _sid_rendered():
                        if _settled is not None:
                            await _settled.wait()
                        _p = await get_cached(full_key)
                        if _p is None:
                            raise RuntimeError("the progressive render was not cached")
                        return _p, False
                    return await _transcode_growing_render(
                        request, track_id=track_id, feed=_feed, xf=xf, source_key=full_key,
                        rendered=_sid_rendered,
                        headers={"X-Rendered": "sidplayfp", "X-Cache": "miss-progressive",
                                 "X-SID-Target-Seconds": str(target_dur)},
                        background=_bg, src_seconds=float(target_dur))

            cached_path, hit = await get_or_render(
                track_id=track_id, format_type="sid", subsong=subsong,
                duration=target_dur, variant=_sv,
                render_fn=lambda: _render_sid(path, subsong=subsong, duration=target_dur, stereo=_st),
            )
            return await _serve_rendered(
                request, cached_path,
                headers={"X-Rendered": "sidplayfp", "X-Cache": "hit" if hit else "miss",
                         "X-SID-Target-Seconds": str(target_dur)},
                background=_bg, xf=xf, track_id=track_id, source_key=full_key,
            )
        if ext in _MIDI_EXTS:
            # (the synth it plays on now — the SoundFont, OPL3, OPN2 or MT-32 —
            # is the key's variant: ``midi_variant``)
            _sfp = await midi_variant_async(path)
            # (an XMIDI file holding several songs: tune ``subsong`` — its songs
            # read first for a record scanned before they were listed)
            track, _mt, _tuned, _song = await midi_tune_plan(track_id, track, path, ext, subsong)
            _key = midi_cache_key(track_id, track, _mt, _sfp)
            # Played while fluidsynth / midirender renders it (length unknown
            # until the end).  A song scanned with no length (a game MIDI file
            # before midirender was installed) stores its render's.

            async def _midi_after(cached_path):
                await _backfill_rendered_duration(track_id, track, cached_path, 0.0, subsong=_mt)
            return await _serve_live(
                request, track_id=track_id, format_type="midi", subsong=_mt, key=_key,
                render_fn=lambda: _render_midi(path, live_key=_key, song_args=_song),
                cache_kw={"soundfont_path": _sfp, "tuned": _tuned},
                web_session=_web_session,
                background=_bg, xf=xf, rendered=midi_renderer_name(path),
                after_render=_midi_after)
        # UADE / HVL go BEFORE the tracker branch — .ahx and .hvl appear in
        # the *scanner's* tracker set (metadata.py) for library detection, but
        # openmpt123 silently doesn't decode them.  (This file's own
        # _TRACKER_EXTS deliberately excludes both.)  Without this priority a
        # .ahx/.hvl play would 501 from inside _render_tracker.
        if ext in _HVL_EXTS:
            _packed = await _serve_packed_hit(
                request, _ck(track_id, "hvl", subsong=subsong), background=_bg, xf=xf,
                headers={"X-Rendered": "hvl2wav"},
                after=lambda p: _backfill_rendered_duration(track_id, track, p, 0.0,
                                                            subsong=subsong))
            if _packed is not None:
                return _packed
            cached_path, hit = await get_or_render(
                track_id=track_id, format_type="hvl", subsong=subsong,
                render_fn=lambda: _render_hvl(path, subsong=subsong),
            )
            # .hvl is in the scanner's tracker set for detection, but openmpt123
            # can't decode it, so the scan stored duration 0 — hvl2wav renders to the
            # tune's natural end, so persist the WAV's real length (placeholder=0
            # no-ops if a real duration was somehow already stored).
            await _backfill_rendered_duration(track_id, track, cached_path, 0.0,
                                              subsong=subsong)
            return await _serve_rendered(
                request, cached_path,
                headers={"X-Rendered": "hvl2wav", "X-Cache": "hit" if hit else "miss"},
                background=_bg, xf=xf, track_id=track_id,
                source_key=_ck(track_id, "hvl", subsong=subsong),
            )
        if ((ext in _PSF_STREAM_EXTS and not _uade_named)
                or (ext == ".dsf" and await _pb(_dsf_is_dreamcast, path))):
            return await _serve_psf(request, track_id, track, path, subsong,
                                    web_session=_web_session, background=_bg, xf=xf)
        if ext in _SNDH_EXTS:
            _key = _ck(track_id, "sndh", subsong=subsong)

            async def _after(cached_path):
                # A tune stating no length was stored at the Atari default and
                # renders exactly that; one stored before its FRMS / TIME
                # length was read (GitHub #38) gets the rendered length.
                await _backfill_rendered_duration(track_id, track, cached_path,
                                                  float(_ATARI_DEFAULT_S),
                                                  subsong=subsong)
            # psgplay renders exactly the length it is given: an exact live
            # render every client may stream.
            return await _serve_live(
                request, track_id=track_id, format_type="sndh", subsong=subsong,
                key=_key,
                render_fn=lambda: _render_sndh(path, subsong=subsong, track_id=track_id,
                                               live_key=_key),
                web_session=_web_session, background=_bg, xf=xf, rendered="psgplay",
                after_render=_after)
        if ext in _YM_EXTS:
            _packed = await _serve_packed_hit(
                request, _ck(track_id, "ym", subsong=0), background=_bg, xf=xf,
                headers={"X-Rendered": "stsound"})
            if _packed is not None:
                return _packed
            cached_path, hit = await get_or_render(
                track_id=track_id, format_type="ym", subsong=0,
                render_fn=lambda: _render_ym(path, track_id=track_id),
            )
            return await _serve_rendered(
                request, cached_path,
                headers={"X-Rendered": "stsound", "X-Cache": "hit" if hit else "miss"},
                background=_bg, xf=xf, track_id=track_id,
                source_key=_ck(track_id, "ym", subsong=0),
            )
        if ext in _SC68_EXTS:
            _packed = await _serve_packed_hit(
                request, _ck(track_id, "sc68", subsong=subsong), background=_bg, xf=xf,
                headers={"X-Rendered": "sc68"},
                after=lambda p: _backfill_rendered_duration(track_id, track, p, 0.0,
                                                            subsong=subsong))
            if _packed is not None:
                return _packed
            cached_path, hit = await get_or_render(
                track_id=track_id, format_type="sc68", subsong=subsong,
                render_fn=lambda: _render_sc68(path, subsong=subsong),
            )
            # sc68 durations are embedded and honoured by the renderer; the
            # scan stored 0 — persist the WAV's real length.
            await _backfill_rendered_duration(track_id, track, cached_path, 0.0,
                                              subsong=subsong)
            return await _serve_rendered(
                request, cached_path,
                headers={"X-Rendered": "sc68", "X-Cache": "hit" if hit else "miss"},
                background=_bg, xf=xf, track_id=track_id,
                source_key=_ck(track_id, "sc68", subsong=subsong),
            )
        if ext in _UADE_EXTS or _uade_named or ext in _SID_EXTS:
            # Everything uade renders: .ahx, ~350 suffix tokens (song.fc13),
            # Amiga prefix-form names (mdat.song), and magic-less .sid files
            # (Amiga SidMon — real C64 PSID/RSID returned above already).
            return await _serve_uade(
                request, track_id, track, path, subsong,
                web_session=_web_session, background=_bg,
                zip_pin_id=_zip_track_id_for_unpin, xf=xf,
            )
        # .imf is overloaded (Imago Orpheus tracker vs id/Apogee AdLib IMF) —
        # _render_imf disambiguates by content.  MUST come before _TRACKER_EXTS,
        # which still lists .imf for scanner-side detection.
        if ext == ".imf" or ext in _ADLIB_EXTS:
            # id/Apogee AdLib IMF stores the same 180s placeholder as the rest
            # of AdLib and renders to natural end via _render_adlib, so its
            # real length is backfilled too.  The placeholder gate no-ops for
            # IM10 (Imago Orpheus) .imf, which already carries a real tracker
            # duration (and renders through openmpt123 — never live).
            _fmt = "imf" if ext == ".imf" else "adlib"
            _key = _ck(track_id, _fmt, subsong=subsong)
            from soniqboom.api import voices as _voices      # (per-voice meters, on ask)
            if not _SHARE_PLAYER.get():
                _voices.note_chip_vu_wanted(_fmt, track_id, subsong, _key, path,
                                            _zip_track_id_for_unpin)
            _exp = _stored_render_seconds(track, subsong, track_id,
                                          placeholder=_ADLIB_PLACEHOLDER_S)
            _rfn = _render_imf if ext == ".imf" else _render_adlib

            async def _after(cached_path):
                # The scanner stored a 180s placeholder; the WAV carries the
                # real length — persist it so the list stops showing "3:00".
                # The render is the authority: a stored length it disagrees
                # with (which a live start promised) is corrected too.
                await _backfill_rendered_duration(track_id, track, cached_path,
                                                  subsong=subsong, authoritative=True)
            # Played while adplay renders it, once it proves audible — an
            # empty first subsong falls back to the probe of the next ones.
            return await _serve_live(
                request, track_id=track_id, format_type=_fmt, subsong=subsong, key=_key,
                render_fn=lambda: _rfn(path, subsong=subsong, live_key=_key,
                                       expected_seconds=_exp),
                web_session=_web_session, background=_bg, xf=xf,
                rendered="adplug/openmpt123" if ext == ".imf" else "adplug",
                after_render=_after)
        if ext in _TRACKER_EXTS:
            _key = _ck(track_id, "tracker", subsong=subsong)
            from soniqboom.api import voices as _voices      # (the voice mixer's source)
            _voices.note_voice_source("tracker", track_id, subsong, _key, path,
                                      _zip_track_id_for_unpin)

            async def _after(cached_path):
                # The render is the authority on the length: the scan's
                # openmpt123 probe stores 0 when the binary is unavailable,
                # and a module ending in a song-end loop is rendered only to
                # where it first repeats (``openmpt_vu.song_end_loop``) — a
                # length read before that rule (65:56 for a 5:02 tune) is
                # corrected too.
                await _backfill_rendered_duration(track_id, track, cached_path, 0.0,
                                                  subsong=subsong, authoritative=True)
            # Played while openmpt123 renders it, once it proves audible — a
            # long module never waits for (or depends on caching) its whole
            # render.  (An early DSIK module is milkyrender's: ``_render_tracker``.)
            _rendered = "openmpt123"
            if ext == ".dsm":
                if await _pb_at(path, _dsik_v1_milky, path):
                    _rendered = "milkyrender"
                _note_rendered_by(track_id, _rendered)
            return await _serve_live(
                request, track_id=track_id, format_type="tracker", subsong=subsong,
                key=_key,
                render_fn=lambda: _render_tracker(path, subsong=subsong, live_key=_key),
                web_session=_web_session, background=_bg, xf=xf, rendered=_rendered,
                after_render=_after)
        if ext in _GME_EXTS_STREAM:
            _var = _gme_variant(ext)
            _key = _ck(track_id, "gme", subsong=subsong, variant=_var)
            _gme_who = await _gme_rendered_by(track_id, path, ext)
            from soniqboom.api import voices as _voices      # (per-voice meters, on ask)
            if not _SHARE_PLAYER.get():
                _voices.note_chip_vu_wanted("gme", track_id, subsong, _key, path,
                                            _zip_track_id_for_unpin)
            # A GYM's stored length is its frame count, not the render's.
            _exp = (0.0 if ext == ".gym" else _stored_render_seconds(
                track, subsong, track_id, placeholder=float(settings.sid_default_duration)))

            async def _after(cached_path):
                # GME chiptunes (NSF/SPC/GBS/…) store the sid_default_duration
                # placeholder; libgme renders to the track's natural end so the
                # WAV carries the real length — persist it so the list/modal
                # stop showing the default (e.g. "5:00").  The render is the
                # authority: a GYM's scan length is its frame count (libgme
                # trims trailing silence), and a stored length from before a
                # change of the chiptune default length — which a live start
                # promised — is corrected too.
                await _backfill_rendered_duration(
                    track_id, track, cached_path, float(settings.sid_default_duration),
                    subsong=subsong, authoritative=True)
            return await _serve_live(
                request, track_id=track_id, format_type="gme", subsong=subsong, key=_key,
                render_fn=lambda: _render_gme(path, subsong=gme_slot(track, subsong),
                                              live_key=_key, expected_seconds=_exp),
                cache_kw={"variant": _var} if _var else None,
                web_session=_web_session, background=_bg, xf=xf,
                rendered=_gme_who, after_render=_after)

        # What to serve: the file as is, the in-flight WAV or a transcode
        # (``_serve_plan`` — the next-track prewarm asks the same question).
        plan = await _serve_plan(request, track, path, ext, target_format=target_format,
                                 max_bitrate_kbps=max_bitrate_kbps,
                                 target_sample_rate=target_sample_rate,
                                 force_transcode=force_transcode)
        await _correct_format_label(track_id, track, path, ext, plan.detected_codec)
        if plan.kind == "direct":
            return await _range_file_response(
                request, path, media_type=plan.media_type,
                background=_bg,
            )
        eff_codec, eff_mime, eff_br = plan.eff_codec, plan.eff_mime, plan.eff_br
        eff_rate, target_channels_hint = plan.eff_rate, plan.channels_hint
        original_codec = plan.original_codec
        use_inflight = plan.kind == "inflight"

        if use_inflight:
            return await _serve_inflight_wav(
                request, track, path, track_id, eff_rate,
                target_channels_hint, original_codec, _bg, seek=seek,
            )

        _tx_headers = {"X-Transcoded": "1", "X-Original-Codec": original_codec,
                       "X-Target-Codec": eff_codec}
        if seek > 0:
            # A time-offset start (Subsonic ``timeOffset``) never waits for a
            # whole transcode: pipe ffmpeg from the offset — remuxing the
            # cached transcode when there is one, else encoding the source.
            from soniqboom.core.conversion_cache import get_cached as _gc
            _done = await _gc(_ck(track_id, "transcoded", 0, codec=eff_codec,
                                  target_rate=eff_rate, bitrate=eff_br or None))
            return _live_transcode_response(
                _done or path, _Xform(eff_codec, eff_br, seek), _tx_headers, _bg,
                copy=_done is not None, target_rate=None if _done else eff_rate)

        # Another codec / a bitrate cap (Subsonic ``format=`` / ``maxBitRate``):
        # the cached transcode with Range when there is one; otherwise answer
        # at once from a live encode and fill the cache in the background, so
        # a cold play never waits for the whole encode before its first byte.
        from soniqboom.core.conversion_cache import get_cached as _gc
        _tkey = _ck(track_id, "transcoded", 0, codec=eff_codec,
                    target_rate=eff_rate, bitrate=eff_br or None)
        _done = await _gc(_tkey)
        if _done is not None:
            return await _range_file_response(
                request, _done, media_type=eff_mime,
                headers={**_tx_headers, "X-Cache": "hit"},
                background=_bg,
            )
        _src_dur = float(getattr(track, "duration", 0) or 0) or None
        _fill_transcode_in_background(
            _tkey, lambda: get_or_render(
                track_id=track_id, format_type="transcoded", subsong=0,
                codec=eff_codec, target_rate=eff_rate, bitrate=eff_br or None,
                render_fn=lambda: _render_to_transcoded_flac(
                    path, target_rate=eff_rate, codec=eff_codec,
                    bitrate_kbps=eff_br or None,
                    progress_key=track_id,
                    source_duration=_src_dur,
                ),
            ),
            zip_pin_id=_zip_track_id_for_unpin)
        return _live_transcode_response(
            path, _Xform(eff_codec, eff_br, 0.0), {**_tx_headers, "X-Cache": "miss"},
            _bg, target_rate=eff_rate)
    except BaseException:
        _cleanup_tmp()
        raise


def _head_c64_start_song(track_id: str, track, path_str: str) -> "int | None":
    """For HEAD: the start song of the plain local C64 SID ``path_str`` as GET
    will use it (recorded, remembered, else read from its header — not
    remembered here), or None when it isn't a readable C64 tune.  Blocking."""
    try:
        if not os.path.isfile(path_str):
            return None
        with open(path_str, "rb") as fh:
            if fh.read(4) not in (b"PSID", b"RSID"):
                return None
    except OSError:
        return None
    rec = _recorded_start_song(track) if track is not None else None
    if rec is not None:
        return rec
    got = _SID_START_SONG.get(track_id)
    if got is not None:
        return got
    try:
        count, start = _psid_count_start(Path(path_str))
    except Exception:
        return 1
    return start if count > 0 else 1


def _peek_cached_size(cache_key: str) -> int | None:
    """Size of the WAV a finished conversion-cache entry serves (a packed
    one's decoded size, not its bytes on disk), without touching its LRU
    position or the disk; None when not cached."""
    from soniqboom.core import conversion_cache as _cc
    try:
        return _cc.cached_wav_size(cache_key)
    except (TypeError, ValueError):
        return None


def growing_render(keys) -> "dict | None":
    """A render of one of ``keys`` (conversion-cache keys) still being written
    whose final length is known — a progressive SID stream
    (``_SID_PROG_RENDERS``) or a live render of known length
    (``_UADE_LIVE``): ``{"key", "path", "total_frames", "channels", "bits",
    "float"}``, for the waveform drawn while it renders
    (``tracks._partial_peaks``).  None otherwise.  Dict lookups only."""
    for k in keys:
        rd = _SID_PROG_RENDERS.get(k)
        if rd is not None and rd.get("tmp") is not None and not rd["done_ev"].is_set():
            return {"key": k, "path": str(rd["tmp"]),
                    "total_frames": rd["data_bytes"] // (rd.get("channels", _SID_WAV_CHANNELS)
                                                         * _SID_WAV_BITS // 8),
                    "channels": rd.get("channels", _SID_WAV_CHANNELS),
                    "bits": _SID_WAV_BITS, "float": False}
        live = _UADE_LIVE.get(k)
        if (live is not None and not live["complete"].is_set()
                and live.get("expected_size", 0) > _WAV_HEADER_LEN):
            fb = int(live["channels"]) * int(live["bits"]) // 8
            if fb > 0:
                return {"key": k, "path": str(live["path"]),
                        "total_frames": (live["expected_size"] - _WAV_HEADER_LEN) // fb,
                        "channels": live["channels"], "bits": live["bits"],
                        "float": bool(live.get("float"))}
    return None


def _library_twin(track_id: str) -> "str | None":
    """The library track that plays in place of online-collection tune
    ``track_id``: its twin (``core/source_twins.py`` — the same file in a
    library folder or share) when that file can play now, else None.  Its
    renders, caches and status are the library track's; nothing is fetched
    from the collection."""
    from soniqboom.core import availability, source_twins
    own = source_twins.own_of(track_id)
    if not own:
        return None
    from soniqboom.core.store import get_store
    if get_store()._tracks.get(own) is None or availability.offline_kinds([own]):
        return None
    if not _access.allows_id(own):
        return None                     # (a twin the account doesn't see: the tune itself)
    return own


def _peek_cached_path(cache_key: str) -> "Path | None":
    """Path of a finished conversion-cache entry, without touching its LRU
    position or the disk; None when not cached."""
    from soniqboom.core import conversion_cache as _cc
    with _cc._state_lock:
        ent = _cc._meta.get(cache_key)
    return Path(ent["path"]) if ent and ent.get("path") else None


@router.head("/{track_id}")
async def stream_track_head(
    track_id: str,
    request: Request,
    subsong: int | None = Query(default=None, ge=0),
    target_format: str | None = Query(default=None, alias="format", max_length=16),
    max_bitrate_kbps: int = Query(default=0, alias="maxBitRate", ge=0, le=2_500_000),
    target_sample_rate: int = Query(default=0, alias="sampleRate", ge=0, le=384_000),
    force_transcode: bool = Query(default=False),
    sb_session: str | None = Cookie(default=None),
    u: str | None = Query(default=None),
    p: str | None = Query(default=None),
    s: str | None = Query(default=None),
    t: str | None = Query(default=None),
):
    """Headers of what GET would send, with no body and no work: some players
    and cast renderers probe a stream URL with HEAD before playing it.

    Same auth as GET.  Never renders, transcodes, extracts an archive member
    or fetches a remote file: Content-Type is predicted from the file name
    (``delivered_format``), and Content-Length is sent only when it is known
    for free — a local file served as is, a finished render / transcode
    already in the conversion cache, or a local C64 SID's render (GET
    streams it with its exact length: the tune's target seconds)."""
    if not _cast_internal_bypass_ctx.get():
        await _require_stream_auth(request, sb_session, u, p, s, t)
    if _hidden_from_account(track_id):           # (library access)
        raise _track_missing(track_id)
    track_id = _library_twin(track_id) or track_id     # a collection tune that is a library file
    track = await get_track(track_id)
    if not track:
        raise _track_missing(track_id)
    path_str = track.path or ""
    ext, uade_named = _render_ident(path_str, track)
    wire = explicit_wire(subsong, request)
    # A bare play of a multi-tune file whose default tune isn't probed yet:
    # GET will probe first and may render another tune than tune 1 — so no
    # cached size is promised for it here.
    undecided = (wire is None and _tune_count(track) > 1 and not _header_tuned(track)
                 and default_tune_known(track_id, track) is None
                 and _probe_family(ext, uade_named) is not None)
    subsong = tune_index(track_id, track, wire)        # the key's tune
    want = (target_format or "").strip().lower() or None
    headers = {"Accept-Ranges": "bytes"}
    plain_local = not (is_remote_path(path_str) or "::" in path_str)
    size: int | None = None
    delivered = delivered_format(path_str, getattr(track, "format", "") or "", want)
    if (delivered == ("wav", "audio/wav") and want is None and not _is_rendered_ext(ext, uade_named)
            and not (_inflight_wav_fits(track, _DSD_OUTPUT_RATE, 2) if ext in _DSD_EXTS
                     else _inflight_wav_fits(track))):
        # Too long for a WAV: GET transcodes it (``_serve_plan``).
        delivered = (settings.transcode_format, TRANSCODE_MIME.get(settings.transcode_format, "audio/flac"))
    constrained = bool(max_bitrate_kbps) or bool(target_sample_rate)
    if delivered is None and not force_transcode and not constrained:
        mime = NATIVE.get(ext) or "audio/mp4"
        # An MP4-family file is served as is only once its codec is probed
        # (AAC; ALAC may be transcoded) — promise a length only for a
        # scanned AAC label.
        _fam = (getattr(track, "format", "") or "").split("/", 1)[0].strip().upper()
        if plain_local and (ext not in _MP4_EXTS or _fam == "AAC"):
            try:
                st = await _pb(os.stat, path_str)
                import stat as _stat
                if _stat.S_ISREG(st.st_mode):
                    size = st.st_size
            except OSError:
                raise HTTPException(410, f"File not found on disk: {track.path}")
    else:
        if delivered is None:
            delivered = ("wav", "audio/wav") if force_transcode else (
                (want if want in TRANSCODE_MIME else "mp3"),
                TRANSCODE_MIME.get(want or "", "audio/mpeg"))
        mime = delivered[1]
        c64_dur = 0
        if not constrained and delivered[0] == "wav":
            if ext in _SID_EXTS:
                # A plain local C64 tune: GET streams its render with the
                # exact length — the tune's target seconds — so that length is
                # known for free.  Its start song (which tune a bare play
                # renders, hence which length) is read as GET reads it — but
                # not remembered: a HEAD changes nothing.
                start_song = None
                if plain_local:
                    start_song = await asyncio.to_thread(_head_c64_start_song,
                                                         track_id, track, path_str)
                    if start_song is not None:
                        c64_dur = _sid_target_seconds(track, subsong, start_song)
                keys = [_ck(track_id, "sid", subsong=subsong,
                            duration=_sid_target_seconds(track, subsong, start_song),
                            variant=_sid_key_variant(track)),
                        uade_cache_key_known(track_id, subsong, track)]
            elif ext in _MIDI_EXTS:
                keys = [midi_cache_key(track_id, track, subsong,
                                       await midi_variant_async(path_str))]
            elif ext in _PSF_STREAM_EXTS and not uade_named:
                _tuned = _psf_tuned(ext, track)
                keys = [_ck(track_id, "psf", subsong if _tuned else 0, variant=v, tuned=_tuned)
                        for v in await _psf_variants_known(ext, path_str, plain_local)]
            elif ext in _YM_EXTS:
                keys = [_ck(track_id, "ym", 0)]
            elif ext in _DSD_EXTS:
                keys = [_inflight_cache_key(track_id, _DSD_OUTPUT_RATE),
                        *(_ck(track_id, "psf", 0, variant=v)
                          for v in await _psf_variants_known(ext, path_str, plain_local))]
            else:
                keys = [uade_cache_key_known(track_id, subsong, track)]
                keys += [_ck(track_id, fmt, subsong=subsong,
                             variant=_gme_variant(ext) if fmt == "gme" else None)
                         for fmt in ("tracker", "hvl", "sndh", "sc68", "gme", "adlib", "imf")]
                keys.append(_inflight_cache_key(track_id, None))
            for k in ([] if undecided else keys):
                size = _peek_cached_size(k)
                if size:
                    break
            if not size and c64_dur and not undecided:
                # What GET would answer instead of the stream: the same errors.
                from soniqboom.core.conversion_cache import known_silent, SILENT_RENDER_DETAIL
                if not _find_renderer(settings.sidplayfp_path, "sidplayfp"):
                    raise HTTPException(501, "sidplayfp not installed")
                if known_silent(keys[0]):
                    raise HTTPException(422, SILENT_RENDER_DETAIL)
                size = _WAV_HEADER_LEN + c64_dur * _SID_WAV_RATE * _sid_channels(
                    sid_stereo(track)) * (_SID_WAV_BITS // 8)
    headers["Content-Type"] = mime
    if size:
        headers["Content-Length"] = str(size)
    resp = Response(status_code=200, headers=headers)
    if not size and "content-length" in resp.headers:
        # An unknown length is ABSENT, never "0" (that reads as an empty file).
        del resp.headers["content-length"]
    return resp
