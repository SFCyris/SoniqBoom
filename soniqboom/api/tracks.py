# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Track CRUD endpoints."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import APIRouter, Cookie, HTTPException, Query, Request, Response

from soniqboom.core import forksafe, procinfo
from soniqboom.core.filesource import is_remote_path

# Dedicated thread-pool for ``_compute_waveform`` — that helper spawns a
# 60s-timeout ffmpeg subprocess per call and ties up its worker the whole
# time.  Letting it share the default executor with AOF flush + art reads
# led to flush starvation under 5 concurrent users (Perf #1).  Sized
# small so a flood of waveform requests can't drown the rest of the app.
def _waveform_workers() -> int:
    return max(2, min(4, procinfo.usable_cpus() // 2))


_WAVEFORM_POOL = ThreadPoolExecutor(
    max_workers=_waveform_workers(),
    thread_name_prefix="sb-waveform",
)


# Waveform decodes are full-file ffmpeg runs: cap how many run at once so a
# burst (track skipping, several listeners) can't crowd out the renders and
# streams that playback is waiting on.
_WAVEFORM_DECODE_SEM = asyncio.Semaphore(2)


async def _compute_waveform_safe(path: str, points: int = 200, *, flac=None):
    """Compute a track's waveform WITHOUT forking ffmpeg from a worker thread.

    ``scanner._compute_waveform`` decodes via a blocking ``subprocess.run``;
    offloaded to ``_WAVEFORM_POOL`` that fork runs on a non-main thread, which
    SEGFAULTS on macOS once the process has initialised Core Foundation (e.g.
    after the stations relay's outbound networking) — the worker dies and every
    waveform comes back all-zero (blank).  Decode ffmpeg on the EVENT LOOP via
    ``forksafe.spawn`` instead (posix_spawn, no fork) — the pattern the whole
    streaming path uses — then crunch the PCM in the pool (numpy doesn't fork).
    """
    async with _WAVEFORM_DECODE_SEM:
        return await _compute_waveform_unbounded(path, points, flac=flac)


# Decodes up to this many bytes of PCM (~47 s at 22.05 kHz mono f32le) are
# reduced from the whole buffer, exactly as before; a longer decode switches
# to per-block statistics as it streams in, so a long track never holds its
# whole decode in memory (a 30-minute file was +353 MB of peak RSS).
_WAVEFORM_EXACT_BYTES = 4 * 1024 * 1024
# Samples per block statistic in streaming mode.  A streamed decode has over
# 5,000 samples per waveform point, so a block boundary moves at most ~10 %
# of a point's samples into its neighbour — invisible at 200 points.
_WAVEFORM_BLOCK = 512
# Decoded bytes handed to the reducer per worker-thread hop.
_WAVEFORM_FEED_BYTES = 256 * 1024
# A decode still running after this long is killed (blank waveform).
_WAVEFORM_DECODE_TIMEOUT_S = 60.0


class _WaveformAccumulator:
    """Reduce mono f32le PCM to a ``{"peaks", "rms"}`` waveform as it arrives.

    Up to ``_WAVEFORM_EXACT_BYTES`` the bytes are kept and ``result`` is
    ``scanner._pcm_to_waveform`` of the whole buffer (identical output to the
    buffered decode).  Past that, every ``_WAVEFORM_BLOCK`` samples collapse
    to (max |x|, sum x²) and ``result`` bins the blocks by their start sample
    with the same bin width and tail truncation as ``_pcm_to_waveform``,
    then normalises the same way.  Memory: the exact-mode buffer, then ~16
    bytes per block (~1.2 MB for 60 minutes).  numpy when available, else a
    pure-Python path with the same output.  Not thread-safe: feed it from one
    caller at a time (CPU work — run ``feed`` / ``result`` off the loop)."""

    def __init__(self, points: int = 200):
        self.points = points
        self._buf = bytearray()
        self._streaming = False
        self._carry = b""
        # Per-block max |x| and sum of squares: numpy arrays (one per feed),
        # or flat ``array('d')`` on the pure-Python path (8 bytes a value).
        self._pk: list = []
        self._ss: list = []
        self._pk_d = None
        self._ss_d = None
        self._n = 0                  # samples reduced into full blocks

    def feed(self, data: bytes) -> None:
        if not self._streaming:
            self._buf += data
            if len(self._buf) < _WAVEFORM_EXACT_BYTES:
                return
            self._streaming = True
            data, self._buf = self._buf, bytearray()      # no copy of the buffer
        if self._carry:
            data = self._carry + data
        whole = len(data) // (_WAVEFORM_BLOCK * 4) * (_WAVEFORM_BLOCK * 4)
        if whole:
            self._reduce(memoryview(data)[:whole])
        self._carry = bytes(data[whole:])

    @staticmethod
    def _samples(mv):
        import sys
        if sys.byteorder == "little":
            return mv.cast("f")
        import array
        a = array.array("f")
        a.frombytes(mv)
        a.byteswap()                                  # f32le on the wire
        return a

    def _reduce(self, mv) -> None:
        try:
            import numpy as _np
        except ImportError:
            _np = None
        if _np is not None:
            a = _np.frombuffer(mv, dtype="<f4").reshape(-1, _WAVEFORM_BLOCK)
            self._pk.append(_np.abs(a).max(axis=1).astype(_np.float64))
            self._ss.append(_np.einsum("ij,ij->i", a, a, dtype=_np.float64))
            self._n += a.size
            return
        import array
        import operator
        s = self._samples(mv)
        if self._pk_d is None:
            self._pk_d, self._ss_d = array.array("d"), array.array("d")
        pk, ss, B = self._pk_d, self._ss_d, _WAVEFORM_BLOCK
        for j in range(0, len(s), B):
            blk = s[j:j + B]
            pk.append(max(max(blk), -min(blk)))
            ss.append(sum(map(operator.mul, blk, blk)))
        self._n += len(s)

    def result(self):
        points = self.points
        if not self._streaming:
            from soniqboom.core.scanner import _pcm_to_waveform
            try:
                return _pcm_to_waveform(bytes(self._buf), points)
            except Exception:                         # noqa: BLE001 — a few samples only
                return [0.0] * points
        tail = self._carry[: len(self._carry) // 4 * 4]
        tail_n = len(tail) // 4
        tail_pk = tail_ss = 0.0
        if tail_n:
            import operator
            t = self._samples(memoryview(tail))
            tail_pk = float(max(max(t), -min(t)))
            tail_ss = float(sum(map(operator.mul, t, t)))
        n = self._n + tail_n
        cs = max(1, n // points)
        usable = cs * points
        B = _WAVEFORM_BLOCK
        try:
            import numpy as _np
        except ImportError:
            _np = None
        if _np is not None:
            pk = _np.concatenate(self._pk + [_np.array([tail_pk])]) if tail_n else \
                _np.concatenate(self._pk)
            ss = _np.concatenate(self._ss + [_np.array([tail_ss])]) if tail_n else \
                _np.concatenate(self._ss)
            cnt = _np.full(len(pk), B, dtype=_np.float64)
            if tail_n:
                cnt[-1] = tail_n
            starts = _np.arange(len(pk), dtype=_np.int64) * B
            keep = starts < usable
            bins = _np.minimum(starts[keep] // cs, points - 1)
            peaks = _np.zeros(points)
            _np.maximum.at(peaks, bins, pk[keep])
            sums = _np.bincount(bins, weights=ss[keep], minlength=points)
            cnts = _np.bincount(bins, weights=cnt[keep], minlength=points)
            rms = _np.sqrt(_np.divide(sums, cnts, out=_np.zeros(points), where=cnts > 0))
            rms_peak, peak_peak = float(rms.max()), float(peaks.max())
            if rms_peak > 0:
                rms = rms / rms_peak
            if peak_peak > 0:
                peaks = peaks / peak_peak
            return {"peaks": peaks.tolist(), "rms": rms.tolist()}
        import math
        peaks = [0.0] * points
        sums = [0.0] * points
        cnts = [0] * points

        def _add(j: int, p: float, q: float, c: int) -> None:
            start = j * B
            if start >= usable:
                return
            b = min(start // cs, points - 1)
            if p > peaks[b]:
                peaks[b] = p
            sums[b] += q
            cnts[b] += c

        full = len(self._pk_d) if self._pk_d is not None else 0
        for j in range(min(full, -(-usable // B))):
            _add(j, self._pk_d[j], self._ss_d[j], B)
        if tail_n:
            _add(full, tail_pk, tail_ss, tail_n)
        rms = [math.sqrt(sums[i] / cnts[i]) if cnts[i] else 0.0 for i in range(points)]
        rms_peak, peak_peak = max(rms), max(peaks)
        if rms_peak > 0:
            rms = [v / rms_peak for v in rms]
        if peak_peak > 0:
            peaks = [v / peak_peak for v in peaks]
        return {"peaks": [float(v) for v in peaks], "rms": rms}


async def _compute_waveform_unbounded(path: str, points: int = 200, *, flac=None):
    """ffmpeg-decode ``path`` to mono 22.05 kHz f32le and reduce it to a
    waveform as it streams (``_WaveformAccumulator``), the reduction off the
    loop in ``_WAVEFORM_POOL``.  A spawn failure, a decode running longer
    than ``_WAVEFORM_DECODE_TIMEOUT_S`` (ffmpeg is killed) or any other error
    gives the blank ``[0.0] * points`` (never stored).

    ``flac``: a FLAC file — a list the decode's damage finding is appended to
    (``flac_damage.Damage``, or None for a clean decode; nothing when the
    decode failed), with the file's length as ``flac[0]`` on the way in.  The
    decode then keeps a missing stretch as silence where it is in the file
    (``flac_damage.filters``) instead of dropping it, so the waveform shows
    the gaps and keeps the file's length."""
    from soniqboom.config import settings
    from soniqboom.core import flac_damage
    probe = None
    if flac is not None:
        dur = flac.pop() if flac else None
        probe = flac_damage.Probe()
        args = ["-hide_banner", "-nostats", "-loglevel", "info", "-i", path, "-vn",
                "-af", "ashowinfo," + flac_damage.filters(dur)]
    else:
        args = ["-i", path]
    try:
        proc = await forksafe.spawn(
            settings.ffmpeg_path, *args,
            "-ac", "1", "-ar", "22050", "-f", "f32le", "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if probe is not None else asyncio.subprocess.DEVNULL,
        )
    except Exception:               # noqa: BLE001 — ffmpeg missing / spawn failure
        return [0.0] * points
    loop = asyncio.get_running_loop()
    acc = _WaveformAccumulator(points)

    async def _drain_err() -> None:
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                return
            probe.feed(chunk)

    async def _drain() -> None:
        pending = bytearray()
        while True:
            chunk = await proc.stdout.read(262144)
            if chunk:
                pending += chunk
            if len(pending) >= _WAVEFORM_FEED_BYTES or (not chunk and pending):
                data, pending = bytes(pending), bytearray()
                await loop.run_in_executor(_WAVEFORM_POOL, acc.feed, data)
            if not chunk:
                break
        await proc.wait()

    try:
        jobs = (_drain(),) if probe is None else (_drain(), _drain_err())
        await asyncio.wait_for(asyncio.gather(*jobs), timeout=_WAVEFORM_DECODE_TIMEOUT_S)
    except (Exception, asyncio.CancelledError) as exc:   # noqa: BLE001 — timeout / error / cancel
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        return [0.0] * points
    if probe is not None and proc.returncode == 0:
        flac.append(probe.result(dur))
    return await loop.run_in_executor(_WAVEFORM_POOL, acc.result)


async def _resolve_zip_member_to_local(path_str: str):
    """Extract a ZIP member to a local temp file ffmpeg can read.

    Handles both a local archive (``/path/a.zip::member``) and a remote one
    (``ftp://host/scanroot:/a.zip::member`` — fetch the archive to the cache
    first, then read the member).  Returns a ``Path`` the CALLER must unlink,
    or ``None`` if it can't be resolved (the caller then degrades to 404).
    Mirrors the extraction already used for converted formats in
    ``_waveform_from_conversion_cache``.
    """
    from pathlib import Path as _Path
    import tempfile
    loop = asyncio.get_event_loop()
    try:
        if is_remote_path(path_str):
            from soniqboom.core import archive as _archive
            from soniqboom.core.filesource import get_source, parse_remote_path
            from soniqboom.core.remote_cache import get_cache
            scan_root, remote_path = parse_remote_path(path_str)
            # (no source: the cached subset / archive still answers)
            source = get_source(scan_root)
            from soniqboom.core.filesource import split_member
            _sp = split_member(remote_path)
            if _sp is None:
                return None
            arc_rel, member_name = _sp
            from soniqboom.core.remote_zip import archive_for_member
            local_archive = await loop.run_in_executor(
                None, archive_for_member, scan_root, arc_rel, member_name, source)
            data = await loop.run_in_executor(
                None, _archive.read_member, local_archive, member_name)
        else:
            from soniqboom.core.scanner import _read_from_zip_path
            data, member_name = await loop.run_in_executor(
                None, _read_from_zip_path, path_str)
        tmp = tempfile.NamedTemporaryFile(suffix=_Path(member_name).suffix, delete=False)
        try:
            tmp.write(data)
            tmp.close()
        except Exception:
            # Don't orphan the just-created (delete=False) temp if the write
            # fails mid-stream (e.g. ENOSPC) — unlink before degrading.
            tmp.close()
            _Path(tmp.name).unlink(missing_ok=True)
            raise
        return _Path(tmp.name)
    except Exception:                       # noqa: BLE001 — degrade, never 500
        return None

import orjson

from soniqboom.core.data import (
    delete_track, get_track, track_count,
    set_rating, get_rating, get_ratings_batch, get_all_ratings,
    record_play, get_play_stats, get_play_stats_batch, get_all_play_stats,
    ft_search, ft_search_dicts, and_predicates,
)
from soniqboom.core import access as _access
from soniqboom.core import search_values
from soniqboom.core.metadata import extract_lyrics
from soniqboom.models.track import TrackMeta
from soniqboom.api.users import listener_uid as _listener_uid
from soniqboom.api.users import optional_listener_uid as _optional_listener_uid

from fastapi import Depends as _GateDepends  # noqa: E402
from soniqboom.api.access_gate import visible_track as _visible_track  # noqa: E402

# (library access: a track id the account can't see is a 404 — api/access_gate.py)
router = APIRouter(prefix="/tracks", tags=["tracks"], dependencies=[_GateDepends(_visible_track)])


# ── JSON list encoding (shared by every track-list endpoint) ─────────────────
#
# A route that returns plain Python data goes through FastAPI's
# ``jsonable_encoder`` (a recursive Python walk over every value) and then
# stdlib ``json.dumps`` — on the event loop: ~140 ms for a 2000-row folder page,
# ~430 ms for a 5000-id ``/meta/batch``.  Rows that a ``response_model`` (or a
# ``Track(**d)`` per row) shaped first paid a Pydantic model construction per
# row on top.  These helpers serialize the rows with orjson instead (a few ms)
# and keep the TrackMeta contract the models gave: every field present (a field
# missing from an older stored row → its model default), only TrackMeta fields
# (``embedding`` and any stray key never leak), values of the declared types.
# The OpenAPI schemas of those routes are the price.

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _json_safe(obj):
    """``obj`` with every lone surrogate replaced by U+FFFD and every
    non-finite float by None (what orjson writes for one).

    A filename that is not valid UTF-8 decodes (``os.fsdecode``) with its bad
    bytes as lone surrogates, and undecodable tag bytes can end up the same
    way.  No UTF-8 encoder accepts those: orjson refuses the whole payload, and
    the old ``JSONResponse`` path raised on ``.encode("utf-8")`` — one such
    file 500'd its entire folder listing.  Degrade the characters instead (the
    Subsonic XML encoder does the same)."""
    if isinstance(obj, str):
        if obj.isascii() or not _LONE_SURROGATE.search(obj):
            return obj
        return _LONE_SURROGATE.sub("\ufffd", obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {_json_safe(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


def json_bytes(obj) -> bytes:
    """``obj`` as JSON bytes — orjson, with a fallback for what it refuses.

    For the JSON-native data these routes return, the same JSON values as the
    ``JSONResponse`` path, except that a non-finite float (mutagen reports
    ``nan`` for a truncated stream's length) is ``null`` — exactly what the
    ``response_model`` routes already emitted — instead of a 500 for the whole
    response.  orjson refuses lone surrogates (see ``_json_safe``), types it
    doesn't know (a ``set``, a ``Path``…), non-str keys and ints beyond 64
    bits: see ``_json_bytes_slow``.  Anything still unencodable raises, as it
    did before."""
    try:
        return orjson.dumps(obj)
    except orjson.JSONEncodeError:
        return _json_bytes_slow(obj)


def _json_bytes_slow(obj) -> bytes:
    """What :func:`json_bytes` makes of a payload orjson refused — localised.

    A list (or a dict with str keys) is encoded part by part, each part by
    orjson first, so only the parts it refuses — typically the one row with an
    undecodable filename in a 2000-row page — take the slow path; the rest stay
    orjson-fast (one bad row: ~4 ms, not the ~190 ms of re-encoding the whole
    page through ``jsonable_encoder``; every row bad: ~55 ms).  orjson's compact
    output composes, so the bytes are the same as encoding the scrubbed payload
    in one go.  A part that is not a container goes through ``jsonable_encoder``
    (the conversions FastAPI applied before) + ``_json_safe``, then orjson
    (stdlib ``json`` for an int beyond 64 bits)."""
    if isinstance(obj, (list, tuple)):
        return b"[" + b",".join(map(_json_bytes_part, obj)) + b"]"
    if isinstance(obj, dict) and all(type(k) is str for k in obj):
        return b"{" + b",".join(orjson.dumps(_json_safe(k)) + b":" + _json_bytes_part(v)
                                for k, v in obj.items()) + b"}"
    from fastapi.encoders import jsonable_encoder
    safe = _json_safe(jsonable_encoder(obj))
    try:
        return orjson.dumps(safe, option=orjson.OPT_NON_STR_KEYS)
    except orjson.JSONEncodeError:              # an int beyond 64 bits
        import json
        return json.dumps(safe, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")


def _json_bytes_part(obj) -> bytes:
    try:
        return orjson.dumps(obj)
    except orjson.JSONEncodeError:
        return _json_bytes_slow(obj)


def json_response(obj, status_code: int = 200, headers: dict | None = None) -> Response:
    """``obj`` as an ``application/json`` response encoded by :func:`json_bytes`."""
    return Response(content=json_bytes(obj), status_code=status_code,
                    headers=headers, media_type="application/json")


def json_route(router_: APIRouter, path: str, *, methods: tuple[str, ...] = ("GET",),
               **route_kw):
    """``@router.get(path)``, but the handler's result is encoded by
    :func:`json_bytes` instead of ``jsonable_encoder`` + ``json.dumps``.

    The decorated function itself is returned UNCHANGED — still a coroutine
    returning plain Python data — so code and tests that call it directly keep
    getting the dicts / lists; only the registered endpoint (a wrapper with the
    same signature, which FastAPI reads through ``__wrapped__``) encodes.  A
    ``Response`` the handler returns passes through as is; ``HTTPException``
    propagates as usual.  ``response_model=None``: nothing is re-validated, so
    the handler must already return the shape it promises.  Async handlers
    only, and headers set on an injected ``response: Response`` parameter are
    NOT applied (FastAPI merges those only into a response it builds) — return
    a ``Response`` for that."""
    import functools
    import inspect
    status_code = route_kw.get("status_code") or 200

    def decorate(fn):
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"json_route needs an async handler, not {fn.__qualname__}")

        @functools.wraps(fn)
        async def endpoint(*args, **kwargs):
            out = await fn(*args, **kwargs)
            return out if isinstance(out, Response) else json_response(out, status_code)
        router_.add_api_route(path, endpoint, methods=list(methods),
                              response_model=None, **route_kw)
        return fn
    return decorate


# TrackMeta-shaped rows without building a TrackMeta per row.  Stored rows are
# ``Track.model_dump()`` output plus diffed field writes, so nearly every row
# already holds exactly the values the model would give back: those are served
# as they are (the store's own dict when it has precisely the TrackMeta keys —
# callers must copy before adding keys).  A row whose values the model would
# CHANGE or REJECT (a "1999" year, a float in an int field, a None title…) is
# shaped by the model itself, so it comes out exactly as the old per-row
# ``TrackMeta(**d)`` made it — coerced, or rejected → ``None``.
_META_NAMES: tuple[str, ...] = tuple(TrackMeta.model_fields)
_META_KEYS = frozenset(_META_NAMES)
_META_REQUIRED = frozenset(n for n, f in TrackMeta.model_fields.items() if f.is_required())
_NONE_T = type(None)


def _meta_types(annotation) -> "tuple[frozenset, frozenset, frozenset | None]":
    """``(kept, to_float, elements)`` for a TrackMeta field annotation: the
    Python types the model passes through unchanged, the types it turns into a
    float (an int in a float field — same JSON number, re-typed to match), and
    for a list field the element types it keeps.  An annotation not handled
    here gets empty sets: any value present takes the model path (correct, just
    slower — a test pins that no current field does)."""
    import types
    import typing
    args = (typing.get_args(annotation)
            if typing.get_origin(annotation) in (typing.Union, types.UnionType)
            else (annotation,))
    kept: set = set()
    to_float: set = set()
    elements = None
    for a in args:
        if a is _NONE_T:
            kept.add(_NONE_T)
        elif a in (str, int, bool):
            kept.add(a)
        elif a is float:
            kept.add(float)
            to_float.add(int)
        elif typing.get_origin(a) is list and typing.get_args(a) in ((str,), (float,), (int,)):
            kept.add(list)
            elements = frozenset(typing.get_args(a))
        elif typing.get_origin(a) is dict and typing.get_args(a) == (str, list[float]):
            # (``loudness``: tune key → [LUFS, peaks] — ``_FLOAT_LIST_MAPS``)
            kept.add(dict)
            elements = frozenset({dict})
        else:
            return frozenset(), frozenset(), None
    return frozenset(kept), frozenset(to_float), elements


_META_SPEC = {n: _meta_types(f.annotation) for n, f in TrackMeta.model_fields.items()}
_FLOAT_ONLY = frozenset({float})
_STR_LISTS = tuple(n for n, (_k, _f, el) in _META_SPEC.items() if el == {str})
_FLOAT_LISTS = tuple(n for n, (_k, _f, el) in _META_SPEC.items() if el == _FLOAT_ONLY)
_INT_ONLY = frozenset({int})
_INT_LISTS = tuple(n for n, (_k, _f, el) in _META_SPEC.items() if el == _INT_ONLY)
_FLOAT_LIST_MAPS = tuple(n for n, (_k, _f, el) in _META_SPEC.items() if el == {dict})
# every optional field's default, in field order (``public_track`` merges a
# stored row missing some over it); the fields whose default is a factory
# (a list) get a fresh one per row
_META_DEFAULTS = {n: f.get_default(call_default_factory=True)
                  for n, f in TrackMeta.model_fields.items() if not f.is_required()}
_META_FACTORIES = frozenset(n for n, f in TrackMeta.model_fields.items()
                            if f.default_factory is not None)


class _Absent:
    """Type of the marker a field missing from a stored row reads back as."""


_ABSENT = (_Absent(),) * len(_META_NAMES)     # per-field ``dict.get`` default
# value-type signature (one type per field, in _META_NAMES order; ``_Absent`` for
# a missing one) → ``(fields to re-type as float, fields missing)``, or None when
# the model must shape the row.  A library has a handful of distinct signatures;
# the bound only guards against pathological churn.
_SIG_PLANS: dict[tuple, "tuple[tuple[str, ...], tuple[str, ...]] | None"] = {}
_SIG_PLANS_MAX = 4096
_NO_PLAN = object()


def _sig_plan(sig: tuple):
    to_fix: list[str] = []
    missing: list[str] = []
    plan = None
    for name, t in zip(_META_NAMES, sig):
        kept, to_float, _el = _META_SPEC[name]
        if t is _Absent:
            if name in _META_REQUIRED:
                break                       # no id / path: the model rejects the row
            missing.append(name)
        elif t in to_float:
            to_fix.append(name)
        elif t not in kept:
            break
    else:
        plan = (tuple(to_fix), tuple(missing))
    if len(_SIG_PLANS) >= _SIG_PLANS_MAX:
        _SIG_PLANS.clear()
    _SIG_PLANS[sig] = plan
    return plan


def _model_shaped(d: dict) -> dict | None:
    try:
        return TrackMeta(**{k: v for k, v in d.items() if k in _META_KEYS}).model_dump()
    except Exception:                       # ValidationError: the row was always rejected
        return None


def public_track(d: dict | None) -> dict | None:
    """Stored track dict → what ``TrackMeta(**d).model_dump()`` returns, or
    ``None`` where that raised (or ``d`` is empty / None).

    Equal values, without the per-row model construction for the rows that
    need none (~3 µs a row instead of ~15 µs + the encoder walk).
    ``embedding`` and non-TrackMeta keys are dropped; missing fields take their
    model defaults (a row persisted before a newer field existed).  May return
    ``d`` itself — treat the result as read-only."""
    if not d:
        return None
    sig = tuple(map(type, map(d.get, _META_NAMES, _ABSENT)))
    plan = _SIG_PLANS.get(sig, _NO_PLAN)
    if plan is _NO_PLAN:
        plan = _sig_plan(sig)
    if plan is None:
        return _model_shaped(d)
    try:
        for name in _STR_LISTS:
            if v := d.get(name):
                "".join(v)                  # TypeError on a non-str element
    except TypeError:
        return _model_shaped(d)
    for name in _FLOAT_LISTS:
        if (v := d.get(name)) and not set(map(type, v)) <= _FLOAT_ONLY:
            return _model_shaped(d)
    for name in _INT_LISTS:
        if (v := d.get(name)) and not set(map(type, v)) <= _INT_ONLY:
            return _model_shaped(d)
    for name in _FLOAT_LIST_MAPS:
        if v := d.get(name):
            for k, e in v.items():
                if type(k) is not str or type(e) is not list or not set(map(type, e)) <= _FLOAT_ONLY:
                    return _model_shaped(d)
    to_fix, missing = plan
    if missing and len(d) == len(_META_NAMES) - len(missing):
        # (fields to fill, no stray key: the stored values over the defaults —
        # a fresh object for each mutable default)
        out = dict(_META_DEFAULTS)
        out.update(d)
        for name in _META_FACTORIES.intersection(missing):
            out[name] = TrackMeta.model_fields[name].get_default(call_default_factory=True)
    elif missing or len(d) != len(_META_NAMES):    # → a field to fill, or a stray key
        fields = TrackMeta.model_fields
        out = {name: d[name] if name in d
               else fields[name].get_default(call_default_factory=True)
               for name in _META_NAMES}
    elif to_fix:
        out = dict(d)
    else:
        return d
    try:
        for name in to_fix:
            out[name] = float(out[name])
    except OverflowError:                   # an int too big for a float: model rejects it
        return _model_shaped(d)
    return out


def public_tracks(rows) -> list[dict]:
    """:func:`public_track` over ``rows``, skipping the ones it rejects."""
    return [t for t in map(public_track, rows) if t is not None]


# ── Tag editing ───────────────────────────────────────────────────────────────

from fastapi import Depends as _Depends
from pydantic import BaseModel as _BaseModel


class _TagUpdate(_BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    genre: str | None = None
    year: int | None = None
    track_number: int | None = None
    game: str | None = None             # the file's GAME tag (TXXX:GAME / GAME / ----:GAME)


from soniqboom.api.users import (
    require_user as _require_user, require_edit as _require_edit,
    require_admin as _require_admin, current_user as _current_user,
    has_edit_role as _has_edit_role,
)


def _no_content(headers: dict | None = None) -> Response:
    """``204 No Content`` — what a per-track resource that doesn't exist for
    this track (no VU meters, no waveform) answers, with the reason in a
    header.  Not a 404: the track exists, and reverse-proxy security tools
    (CrowdSec ``http-probing``, fail2ban) ban a client after a burst of 404s
    (GitHub #40).  Not cached — a later render may produce it."""
    return Response(status_code=204, headers={"Cache-Control": "no-store", **(headers or {})})


@router.put("/{track_id}/tags")
async def update_tags(track_id: str, body: _TagUpdate, user=_Depends(_require_edit)):
    """Write tags into the local audio file AND mirror them into the library.

    Local files only — remote-share tracks (smb/ftp/webdav) and zip members
    are refused.  Requires a signed-in non-read-only account.
    """
    if user.role == "readonly":
        raise HTTPException(403, "Your account is read-only — tag editing needs an 'edit' or admin account.")

    from soniqboom.core.store import get_store
    t = get_store().get_track(track_id)
    if not t:
        raise HTTPException(404, "Track not found")
    path = t.get("path") or ""
    if is_remote_path(path):
        raise HTTPException(422, "Tags can only be edited on local files (this track lives on a network share).")
    if "::" in path:
        raise HTTPException(422, "Tags can't be edited on files inside archives.")

    from soniqboom.core.tagwriter import write_tags
    try:
        applied = await asyncio.to_thread(write_tags, path, body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except Exception:
        raise HTTPException(500, "Could not write tags to the file.")

    store_updates: dict = dict(applied)
    if "genre" in store_updates:
        store_updates["genre"] = [store_updates["genre"]]
    if "year" in store_updates:
        # A hand-edited year is authoritative: mark its provenance so the
        # Demozoo year backfill (demozoo.collect_updates) never overwrites a
        # deliberate user correction on a later apply.
        store_updates["year_source"] = "user"
    if "game" in store_updates:
        store_updates["game_source"] = None     # the file's own GAME tag now
    get_store().update_track_fields(track_id, store_updates)
    await _refresh_rows(track_id)
    # The edited artist/title/album change what LRCLib would return, so drop any
    # cached lyrics for this track — the next LYRICS open re-resolves with the
    # corrected tags instead of serving a stale (possibly mismatched) result.
    _forget_lyrics(track_id)
    _forget_tags(track_id)
    return {"id": track_id, "applied": applied}


async def _refresh_rows(track_id: str) -> None:
    """An edited track's cached folder-browse row (and the album aggregation
    cache) is refreshed like an enrichment pass's — else the Folders view
    shows the old values until its music folder changes."""
    try:
        # The derived genres follow the edit at once (a typed genre withdraws
        # them, a typed game names it) — not a pass later.
        from soniqboom.core import genre_derive
        genre_derive.rederive_now([track_id])
    except Exception:                                   # noqa: BLE001
        logging.getLogger(__name__).debug("derived-genre refresh after an edit failed",
                                          exc_info=True)
    try:
        from soniqboom.core.folder_album import refresh_album_caches
        await refresh_album_caches([track_id])
    except Exception:                                   # noqa: BLE001
        logging.getLogger(__name__).debug("browse-row refresh after an edit failed",
                                          exc_info=True)


class _YearUpdate(_BaseModel):
    year: int | None = None      # the corrected year (None = "no year")
    revert: bool = False         # restore the file/rip year, dropping the stamp


@router.put("/{track_id}/year")
async def update_year(track_id: str, body: _YearUpdate, user=_Depends(_require_edit)):
    """Store-only year correction — the ONLY year-edit path for retro formats.

    Modules / SID / chip formats can't be tag-written (mutagen doesn't support
    the containers), so the file-writing tag editor refuses them.  That left a
    wrong Demozoo release-year backfill uncorrectable.  This edits the LIBRARY
    record only (no file write), so it works for any format, remote share, or
    archive member:

      * ``revert: true`` restores the preserved original (``year_file``) and
        clears the provenance — the manual counterpart to the backfill's own
        stale-stamp revert;
      * otherwise ``year`` is stamped with ``year_source="user"``, which the
        Demozoo backfill treats as authoritative and never overwrites (and
        which now survives a rescan, see store.upsert_tracks_batch).

    The original file/rip year is preserved once in ``year_file`` so a user
    stamp is itself revertible.
    """
    from soniqboom.core.store import get_store
    store = get_store()
    t = store.get_track(track_id)          # the raw store dict (has .get)
    if not t:
        raise HTTPException(404, "Track not found")
    if body.revert:
        # Only a stamped year can be reverted — refuse on an unstamped track so
        # a stray revert (a direct API / mobile-shell caller) can't blank a
        # real file year that was never overridden.
        if t.get("year_source") not in ("demozoo", "user"):
            raise HTTPException(409, "Nothing to revert — this year isn't a "
                                     "Demozoo or manual override.")
        # "The file/rip year is right, not Demozoo's" — a deliberate user
        # choice, so it's stamped ``user`` (sticky): the backfill and the
        # display-time scene overwrite both leave a user year alone, so this
        # survives the next apply.  ``year_file`` is KEPT as the anchor so a
        # later edit/revert can still recover the true original.
        updates: dict = {"year": t.get("year_file"), "year_source": "user"}
    else:
        y = body.year
        if y is not None and not (1000 <= int(y) <= 2100):
            raise HTTPException(422, "Year must be between 1000 and 2100.")
        updates = {"year": (int(y) if y is not None else None),
                   "year_source": "user"}
        # Preserve whatever the file/rip carried, ONCE — a second user edit (or
        # editing over a demozoo stamp) must keep the true original, not stamp
        # our own prior value as the "file" year.
        # (a song-database year only filled a missing one — not the file's)
        if (t.get("year_source") not in ("user", "demozoo", "songdb")
                and t.get("year") is not None):
            updates["year_file"] = t.get("year")
    get_store().update_track_fields(track_id, updates)
    await _refresh_rows(track_id)
    return {"id": track_id, "applied": updates}


class _MetaUpdate(_BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    genre: str | None = None          # comma-separated; stored as a list
    composer: str | None = None
    comment: str | None = None
    label: str | None = None
    game: str | None = None
    year: int | None = None


_META_TEXT_FIELDS = ("title", "artist", "album", "album_artist", "composer", "comment",
                     "label", "game")


@router.put("/{track_id}/meta")
async def update_meta(track_id: str, body: _MetaUpdate, user=_Depends(_require_edit)):
    """Store-only metadata edit — the metadata editor for formats that can't be
    tag-written (modules, SID, chip, archive members, remote shares).

    Only the fields the client actually sends are touched (partial update).
    Each hand-set field is recorded in ``user_edited`` so a rescan's fresh file
    extract doesn't revert it (see store._carry_enrichment); ``year`` rides its
    own provenance (year_source=user + year_file preserved once), exactly like
    PUT /{id}/year, so the two stay consistent.  No file is written, so this
    works for any format/source.
    """
    from soniqboom.core.store import get_store
    store = get_store()
    t = store.get_track(track_id)
    if not t:
        raise HTTPException(404, "Track not found")
    fields = body.model_dump(exclude_unset=True)     # only what the client sent
    updates: dict = {}
    edited = set(x for x in (t.get("user_edited") or []) if isinstance(x, str))
    for k, v in fields.items():
        if k == "year":
            if v is not None and not (1000 <= int(v) <= 2100):
                raise HTTPException(422, "Year must be between 1000 and 2100.")
            updates["year"] = int(v) if v is not None else None
            updates["year_source"] = "user"
            if (t.get("year_source") not in ("user", "demozoo", "songdb")
                    and t.get("year") is not None):
                updates["year_file"] = t.get("year")
            # year is tracked by year_source, not user_edited
        elif k == "genre":
            updates["genre"] = [g.strip() for g in (v or "").split(",") if g.strip()]
            edited.add("genre")
        elif k in _META_TEXT_FIELDS:
            updates[k] = "" if v is None else str(v)
            edited.add(k)
            if k == "album":
                updates["album_source"] = None   # the listener's own album, not a derived one
            elif k == "game":
                updates["game_source"] = None    # the listener's own game
    if not updates:
        return {"id": track_id, "applied": {}}
    if any(k != "year" for k in updates if k not in ("year_source", "year_file")):
        updates["user_edited"] = sorted(edited)
    # A field the user set is no longer the song database's fill.
    sf = t.get("songdb_fields") or []
    if any(f in edited for f in sf):
        updates["songdb_fields"] = [f for f in sf if f not in edited] or None
    before = {k: t.get(k) for k in ("game", "game_source", "game_aliases", "genre_derived")}
    store.update_track_fields(track_id, updates)
    await _refresh_rows(track_id)
    # The game (and its other names) a retro album implies
    # (``store.game_follow``) came with it.
    cur = store.get_track(track_id) or {}
    applied = dict(updates)
    for k, v in before.items():
        if k not in applied and cur.get(k) != v:
            applied[k] = cur.get(k)
    # Edited artist/title/album change the LRCLib match — drop cached lyrics.
    _forget_lyrics(track_id)
    _forget_tags(track_id)
    return {"id": track_id, "applied": applied}

# ── Shared httpx client for LRCLib requests ──────────────────────────────────

_lrclib_client: httpx.AsyncClient | None = None
_lrclib_loop = None          # the event loop ``_lrclib_client`` belongs to


def _get_lrclib_client() -> httpx.AsyncClient:
    """The shared LRCLib client of the running event loop: the bundled app
    runs each server run on a new loop in the same process, and a client
    made on a closed loop fails ("Event loop is closed")."""
    global _lrclib_client, _lrclib_loop
    loop = asyncio.get_running_loop()
    if _lrclib_client is None or _lrclib_loop is not loop or _lrclib_client.is_closed:
        # Cap connection use so a track-change storm (5 users + 3 rooms
        # all switching together) doesn't open 100 concurrent connections
        # to LRClib — Perf #1 flagged the missing limits.
        _lrclib_client = httpx.AsyncClient(
            timeout=8.0,
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=5,
            ),
        )
        _lrclib_loop = loop
    return _lrclib_client


async def shutdown_lyrics_client() -> None:
    """Close the shared LRCLib client (the server's stop)."""
    global _lrclib_client, _lrclib_loop
    client, _lrclib_client, _lrclib_loop = _lrclib_client, None, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:                                   # noqa: BLE001
            pass


# ── LRCLib fuzzy-fallback helpers ─────────────────────────────────────────────
# LRCLib's exact ``/api/get`` 404s when a store/label appends release noise to
# the title or album — "(No Narration)", "(24-bit HD audio)", "(Deluxe
# Edition)", "(Remastered 2021)", "[Bonus Track]" — or when the tagged duration
# differs from LRCLib's by more than its tolerance.  When that happens we clean
# the title and fall back to the fuzzy ``/api/search``, then pick the candidate
# closest in duration so a noisy tag still resolves WITHOUT attaching a
# different recording's words (confidence-gated: refuse over guess).
import re as _re

# A TRAILING parenthetical / bracket group + its inner text (group 1).
_TRAILING_GROUP_RE = _re.compile(r"\s*[\(\[]([^\(\)\[\]]*)[\)\]]\s*$")
# Inner text that marks the group as release NOISE (safe to strip) rather than a
# meaningful subtitle.  Only noise groups are peeled — so "(24-bit HD audio)",
# "(No Narration)", "(Deluxe Edition)", "(Remastered 2021)", "(Live)" go, but
# "(How Does It Feel)" or "(Pt. 2)" stay (stripping them would let a fuzzy match
# collide with a *different* same-artist song — dangerous once write-back is on).
_QUALIFIER_NOISE_RE = _re.compile(
    r"(?i)(remaster|deluxe|expanded|\bedition\b|bonus|reissue|anniversary|"
    r"\bmono\b|\bstereo\b|\bversion\b|\bmix\b|remix|\bedit\b|\blive\b|acoustic|"
    r"instrumental|\bdemo\b|\d+\s*-?\s*bit|\d+\s*k?hz|hd\s*audio|hi-?res|"
    r"narration|explicit|\bclean\b|\bradio\b|\bsingle\b|original|feat\.?|"
    r"featuring|ft\.?|no\s*vocals?)"
)

# Duration windows (seconds) for accepting a fuzzy /api/search candidate.
_LRCLIB_DUR_MAX_S = 30.0   # nothing within this of the track → refuse the match

# Per-request timeouts (seconds).  The exact /api/get is quick; the full-text
# /api/search is heavier and slower (5–9 s under load), so it gets a longer
# budget.  Both degrade cleanly to "no lyrics" on timeout.
_LRCLIB_GET_TIMEOUT_S = 6.0
_LRCLIB_SEARCH_TIMEOUT_S = 12.0

# Resolved-lyrics cache (in-memory).  LRCLib is slow and flaky, so once a
# track's lyrics resolve we keep them for the process lifetime: the LYRICS tab
# re-opens instantly and — crucially — the lyrics survive LRCLib later going
# down (the "used to have lyrics, now nothing" report).  Bounded to cap memory.
_lyrics_cache: dict[str, dict] = {}
_LYRICS_CACHE_MAX = 4000

# Negative cache: track_id → monotonic expiry.  A CLEAN miss (every provider
# answered and none had the song) is remembered for a day, so re-opening the
# tab — or a Subsonic client asking on every track change — doesn't re-query
# both providers (~1 s) each time.  A provider ERROR (timeout, 5xx, 429) is
# never remembered, so a transient outage still self-heals on the next open.
_lyrics_miss: dict[str, float] = {}
_LYRICS_MISS_TTL_S = float(os.environ.get("SONIQBOOM_LYRICS_MISS_TTL_S", "86400"))
_LYRICS_MISS_MAX = 20000
_MISS = object()        # provider answer: "no lyrics for this song" (not an error)


def _remember_lyrics_miss(track_id: str) -> None:
    if len(_lyrics_miss) >= _LYRICS_MISS_MAX:
        now = time.monotonic()
        for k in [k for k, exp in _lyrics_miss.items() if exp <= now]:
            _lyrics_miss.pop(k, None)
        if len(_lyrics_miss) >= _LYRICS_MISS_MAX:
            _lyrics_miss.clear()           # simple bound — cheap, rare
    _lyrics_miss[track_id] = time.monotonic() + _LYRICS_MISS_TTL_S


# Tracks whose cached lyrics were fetched online by a lookup that must not
# write tags (a Subsonic client — ``resolve_lyrics(writeback=False)``): the
# next web lookup that is served from the cache still offers them to the
# ``lyrics_writeback`` step, as a fresh online fetch would have.  A subset of
# ``_lyrics_cache``'s keys, cleared with it.
_lyrics_wb_pending: set[str] = set()


def _forget_lyrics(track_id: str) -> None:
    """Drop cached lyrics — found or not — for a track whose tags changed."""
    _lyrics_cache.pop(track_id, None)
    _lyrics_miss.pop(track_id, None)
    _lyrics_wb_pending.discard(track_id)


def _remember_lyrics(track_id: str, result: dict) -> dict:
    """Cache a resolved lyrics payload if it actually has lyrics; return it."""
    if result.get("lyrics"):
        if len(_lyrics_cache) >= _LYRICS_CACHE_MAX:
            _lyrics_cache.clear()          # simple bound — cheap, rare
            _lyrics_wb_pending.clear()
        _lyrics_cache[track_id] = result
    return result


def lyrics_cache_size() -> int:
    """Number of tracks with cached resolved lyrics (for the admin panel;
    remembered misses are not counted)."""
    return len(_lyrics_cache)


def clear_lyrics_cache() -> int:
    """Empty the resolved-lyrics cache (and the remembered misses); return how
    many resolved entries were dropped.  The next LYRICS open re-resolves
    online (used by Settings › Storage & backup › Other caches)."""
    n = len(_lyrics_cache)
    _lyrics_cache.clear()
    _lyrics_miss.clear()
    _lyrics_wb_pending.clear()
    return n


async def _writeback_on() -> bool:
    """Is the ``lyrics_writeback`` setting on?"""
    try:
        from soniqboom.core.data import get_config
        return bool(await get_config("lyrics_writeback", False))
    except Exception:                                   # noqa: BLE001
        return False


async def _maybe_writeback_lyrics(track, lyrics_text: str) -> None:
    """If the ``lyrics_writeback`` setting is on and this is a LOCAL file with no
    embedded lyrics, embed the freshly-fetched lyrics into it — in the
    background, off the response path so the LYRICS tab never waits on a tag
    write.  A no-op when the toggle is off, for remote/zip paths, or when the
    file already has lyrics (``write_lyrics`` re-checks and never overwrites)."""
    try:
        from soniqboom.core.data import get_config
        if not await get_config("lyrics_writeback", False):
            return
        path_str = getattr(track, "path", "") or ""
        if not path_str or is_remote_path(path_str):
            return                              # only real local files
        if "!" in path_str or "::" in path_str:
            return                              # zip-virtual member — not a writable file
        p = Path(path_str)

        async def _bg() -> None:
            log = logging.getLogger(__name__)
            try:
                from soniqboom.core.metadata import write_lyrics
                wrote = await asyncio.to_thread(write_lyrics, p, lyrics_text)
                if wrote:
                    log.info("Lyrics writeback: embedded fetched lyrics into %s", p.name)
                    _forget_tags(track.id)
            except Exception:
                log.debug("Lyrics writeback failed for %s", p, exc_info=True)

        asyncio.create_task(_bg())
    except Exception:
        pass


def _strip_release_qualifiers(name: str) -> str:
    """Strip trailing release-NOISE qualifiers from a title/album so a fuzzy
    lyrics lookup matches the canonical release — but only groups that look like
    noise (see ``_QUALIFIER_NOISE_RE``); a meaningful subtitle is kept.  Never
    strips to empty."""
    s = (name or "").strip()
    while True:
        m = _TRAILING_GROUP_RE.search(s)
        if not m or not _QUALIFIER_NOISE_RE.search(m.group(1)):
            break                             # no trailing group, or it's a real subtitle
        stripped = s[:m.start()].strip()
        if not stripped:
            break                             # would empty the title — keep as-is
        s = stripped
    return s


def _norm_title(name: str) -> str:
    """Normalise a title for equality comparison: drop trailing qualifiers,
    lowercase, strip punctuation, collapse whitespace.  So "Shaggathon (Album
    Version)" == "Shaggathon", but "Angel" != "Angel of Death"."""
    s = _strip_release_qualifiers(name).lower()
    s = _re.sub(r"[^\w\s]", " ", s)
    return _re.sub(r"\s+", " ", s).strip()


# A trailing "feat./ft./featuring/with …" credit — stripped so a primary-artist
# comparison treats "Artist feat. X" == "Artist" WITHOUT the substring looseness
# that made "Sia" match "Basia".
_FEAT_RE = _re.compile(r"\s*[\(\[]?\s*\b(feat\.?|featuring|ft\.?|with)\b.*$", _re.IGNORECASE)


def _artist_core(name: str) -> str:
    """Primary artist, lowercased, trailing feat.-clause removed."""
    return _FEAT_RE.sub("", (name or "").strip().lower()).strip()


def _lrclib_lyrics_payload(rec: dict) -> dict | None:
    """Shape an LRCLib record into the endpoint's response, synced over plain.
    Returns None for an instrumental / lyric-less record."""
    if not isinstance(rec, dict):
        return None
    synced = (rec.get("syncedLyrics") or "").strip()
    if synced:
        return {"lyrics": synced, "synced": True, "source": "LRCLib.net"}
    plain = (rec.get("plainLyrics") or "").strip()
    if plain:
        return {"lyrics": plain, "synced": False, "source": "LRCLib.net"}
    return None


def _lrclib_best_match(results, artist: str, title: str, duration: float | None) -> dict | None:
    """Pick the /api/search candidate most likely to be THIS recording: same
    artist, same (cleaned) title, has lyrics, and — when we know the track
    duration — closest in length within a tolerance.  Refuse if everything is
    wildly off so we never show another song's lyrics (refuse over guess)."""
    if not isinstance(results, list):
        return None
    wa = _artist_core(artist)
    wt = _norm_title(title)
    wt_raw = _strip_release_qualifiers(title).strip().lower()

    def _artist_ok(r: dict) -> bool:
        ra = _artist_core(r.get("artistName") or "")
        if not wa or not ra:
            return True                       # can't compare → trust the search's artist filter
        return wa == ra                       # exact primary artist (feat.-clauses stripped)

    def _title_ok(r: dict) -> bool:
        rt = _norm_title(r.get("trackName") or "")
        if not wt:
            # A title that normalises to empty (punctuation-only names — "!!!",
            # "+/-") must NOT become a wildcard matching any same-artist song.
            # Fall back to a raw comparison so "!!!" only matches "!!!".
            rt_raw = _strip_release_qualifiers(r.get("trackName") or "").strip().lower()
            return bool(wt_raw) and wt_raw == rt_raw
        if not rt:
            return False                      # candidate has no comparable title → refuse
        return wt == rt                       # same core title (± qualifiers)

    cands = [
        r for r in results
        if isinstance(r, dict)
        and (r.get("syncedLyrics") or r.get("plainLyrics"))
        and _artist_ok(r)
        and _title_ok(r)
    ]
    if not cands:
        return None

    if duration and duration > 0:
        def _delta(r):
            try:
                return abs(float(r.get("duration") or 0) - float(duration))
            except (TypeError, ValueError):
                return float("inf")
        # Closest duration first; a synced result breaks a tie.
        cands.sort(key=lambda r: (_delta(r), 0 if (r.get("syncedLyrics") or "").strip() else 1))
        best = cands[0]
        if _delta(best) > _LRCLIB_DUR_MAX_S:
            return None                        # nothing close enough — refuse
        return best

    # No duration to disambiguate — prefer a synced candidate, else the first.
    cands.sort(key=lambda r: 0 if (r.get("syncedLyrics") or "").strip() else 1)
    return cands[0]


_ALLOWED_SORT_KEYS = {
    "added", "year", "duration", "bpm",
    "title", "artist", "album_artist", "album", "format",
}

# The columns a drill-down (``GET /api/tracks`` with exact predicates) also
# sorts by, though the store keeps no sorted index for them: Track (disc, then
# track number; no track number last) and Location (the path).  All Tracks and
# the search keep their indexed keys only (``_ALLOWED_SORT_KEYS``).
_DRILL_SORT_KEYS = frozenset({"track_number", "path"})


# [drill-sort:begin] — tests/test_list_sort_parity.py checks it against library.js [list-sort]
def _drill_lex(v) -> str:
    """Location's key: library.js ``_lexKey`` (store ``_lex_key``) — trimmed
    (Python's whitespace), lower-cased, a blank value after every other one;
    lone surrogates (a file name's undecodable bytes) read as U+FFFD, as the
    browser gets them (``_json_safe``)."""
    from soniqboom.core.store import _EMPTY_SORT_KEY
    if not v:
        return _EMPTY_SORT_KEY
    v = v if isinstance(v, str) else str(v)
    if not v.isascii():
        v = _LONE_SURROGATE.sub("�", v)
    return v.strip().lower() or _EMPTY_SORT_KEY


def _drill_track_key(tn, dn) -> tuple:
    """Track's key of a track numbered ``tn`` on disc ``dn``: library.js
    ``_trackNoKey`` — (disc, track number), a missing disc as 0, no track
    number after every number."""
    from soniqboom.core.store import _NO_VALUE_KEY, _num_key
    n = _num_key(tn)
    if n == _NO_VALUE_KEY:
        return (_NO_VALUE_KEY, _NO_VALUE_KEY)
    d = _num_key(dn)
    return (0 if d == _NO_VALUE_KEY else d, n)


# What a drill's sort reads of one track (``_drill_snapshot``): Location its
# path, Track (track number, disc number).  ``_GONE``: the store no longer
# held the id.
_GONE = object()
_MISSING = object()                 # (``_same_snapshot``: an id the kept snapshot lacks)


def _drill_field(t: dict, key: str):
    if key == "path":
        return t.get("path")
    return (t.get("track_number"), t.get("disc_number"))


# Sorting is done in runs of _SORT_RUN, merged block by block: no single C
# call (a list.sort holds the GIL to its end — str comparisons never return to
# the interpreter) runs over more than ~2 × _SORT_RUN items, so the event loop
# gets the GIL back every few ms while a worker thread sorts 500k paths.
_SORT_RUN = 8192


def _merge_runs(a: list, b: list, block: int) -> list:
    """Sorted, distinct ``a`` and ``b`` merged — ``block`` items of each at a time."""
    from bisect import bisect_right
    out: list = []
    i = j = 0
    na, nb = len(a), len(b)
    while i < na and j < nb:
        ae = min(i + block, na)
        be = min(j + block, nb)
        t = a[ae - 1] if a[ae - 1] < b[be - 1] else b[be - 1]
        ia = bisect_right(a, t, i, ae)
        jb = bisect_right(b, t, j, be)
        part = a[i:ia]
        part += b[j:jb]
        part.sort()                                     # (two runs: a merge)
        out += part
        i, j = ia, jb
    out += a[i:]
    out += b[j:]
    return out


def _sort_in_runs(xs: list, run: int | None = None) -> list:
    """``sorted(xs)`` for distinct items — in runs of ``run`` (``_SORT_RUN``),
    merged pairwise."""
    run = run or _SORT_RUN
    if len(xs) <= run:
        return sorted(xs)
    runs = []
    for i in range(0, len(xs), run):
        r = xs[i:i + run]
        r.sort()
        runs.append(r)
    while len(runs) > 1:
        runs = [_merge_runs(runs[k], runs[k + 1], run) if k + 1 < len(runs) else runs[k]
                for k in range(0, len(runs), 2)]
    return runs[0]


def _drill_order_of(ids: list, vals: list, key: str) -> list[str]:
    """``ids`` (values ``vals``, from ``_drill_field``; ``_GONE`` left out) in
    column ``key``'s ascending order, ties by id — descending is this list
    reversed, exactly as the browser sorts a list (library.js ``[list-sort]``
    ``_sortRows``).  Runs in a worker thread: reads nothing but its arguments.

    (Location sorts one string per track, ``key + NUL + id`` — a key or id
    holding a NUL sorts as pairs instead; Track groups the ids by their few
    distinct keys.)"""
    from soniqboom.core.store import _EMPTY_SORT_KEY as blank
    if key == "path":
        cat = []
        add = cat.append
        for tid, p in zip(ids, vals):
            if p is _GONE:
                continue
            if p:
                if p.__class__ is not str:
                    p = str(p)
                if not p.isascii():
                    p = _LONE_SURROGATE.sub("�", p)
                k = p.strip().lower() or blank
            else:
                k = blank
            if "\0" in k or "\0" in tid:
                pairs = [(_drill_lex(v), t) for t, v in zip(ids, vals) if v is not _GONE]
                return [t for _k, t in _sort_in_runs(pairs)]
            add(k + "\0" + tid)
        return [x.rpartition("\0")[2] for x in _sort_in_runs(cat)]
    groups: dict = {}
    memo: dict = {}
    for tid, raw in zip(ids, vals):
        if raw is _GONE:
            continue
        try:
            k = memo.get(raw)
        except TypeError:                               # (an unhashable raw value)
            k = _drill_track_key(*raw)
        else:
            if k is None:
                k = memo[raw] = _drill_track_key(*raw)
        g = groups.get(k)
        if g is None:
            groups[k] = [tid]
        else:
            g.append(tid)
    out: list[str] = []
    for k in sorted(groups):
        out += _sort_in_runs(groups[k])
    return out


def drill_sort_ids(tracks: dict, ids, key: str) -> list[str]:
    """``ids`` in column ``key``'s ascending order (``track_number`` /
    ``path``), read from ``tracks`` — ``_drill_order_of`` at once (the
    server's drills read their snapshot in slices: ``_drill_order``).  Ids
    ``tracks`` doesn't hold are left out."""
    ids = list(ids)
    get = tracks.get
    vals = [_drill_field(t, key) if (t := get(tid)) is not None else _GONE for tid in ids]
    return _drill_order_of(ids, vals, key)
# [drill-sort:end]


# A drill's sorted ids, kept for its next pages (each page would otherwise sort
# the whole set again): every match of its predicates, duplicates included.
# ``_drill_orders``: (predicates, key, store) → {"ver": the store's version the
# order was read at (None: a read a write landed during), "ids" / "vals": what
# the sort read, "order": ids, "shown": {hide_dups: (the left-out set,
# ``_browse_seq``, the ids the list shows)}}.  A write moves the version
# (``_drill_version``): the next page reads the snapshot again (in slices, on the loop) and
# sorts it in a worker thread — unless it equals the kept one (a write this
# drill's set and sort column don't see): then the order is kept.  The left-out
# ids (availability Hide, hidden duplicates, an account's access) move without
# a browse write, so they are applied per page — by identity against the kept
# set, else again.  ``_drill_pending``: the build under way for (drill,
# version) — requests for it wait for that one.
_DRILL_ORDER_MAX = 8
_DRILL_SLICE = 8192                 # (ids read / filtered per turn of the event loop)
_DRILL_TRIES = 2                    # (reads a write may interrupt, before one that serves)
_drill_orders: OrderedDict = OrderedDict()
_drill_pending: dict = {}


def clear_drill_orders() -> None:
    """Forget every kept drill order (tests: a new store can reuse an old
    one's ``id`` and sequence numbers)."""
    _drill_orders.clear()
    _drill_pending.clear()


def _drill_version(store, preds: dict) -> tuple:
    """What a drill's sorted order depends on: its set (the browse state and
    what else its predicates read — ``volatile_key``) and its tracks' paths /
    track and disc numbers (browse writes).  Hide, an account's access and the
    duplicates' primaries are applied per page (``_drill_shown``)."""
    return (store._browse_seq, store.volatile_key(preds))


async def _drill_snapshot(store, ids: list, key: str) -> list:
    """What the sort of ``ids`` reads (``_drill_field``), a slice of
    ``_DRILL_SLICE`` ids per turn of the event loop (no store dict is read
    off the loop, none for long on it)."""
    vals: list = []
    for i in range(0, len(ids), _DRILL_SLICE):
        if i:
            await asyncio.sleep(0)
        get = store._tracks.get
        part = ids[i:i + _DRILL_SLICE]
        if key == "path":                               # (_drill_field, written out: no call per id)
            vals += [t.get("path") if (t := get(tid)) is not None else _GONE for tid in part]
        else:
            vals += [(t.get("track_number"), t.get("disc_number"))
                     if (t := get(tid)) is not None else _GONE for tid in part]
    return vals


def _same_snapshot(ids: list, vals: list, kids: list, kvals: list) -> bool:
    """Whether ``ids`` / ``vals`` read what ``kids`` / ``kvals`` did — the same
    ids with the same values (compared a slice at a time; in another order
    through a map of the kept ones)."""
    n = len(ids)
    if n != len(kids):
        return False
    S = _SORT_RUN
    if all(ids[i:i + S] == kids[i:i + S] for i in range(0, n, S)):
        return all(vals[i:i + S] == kvals[i:i + S] for i in range(0, n, S))
    old: dict = {}
    for i in range(0, n, S):
        old.update(zip(kids[i:i + S], kvals[i:i + S]))
    get = old.get
    return len(old) == n and all((o := get(t, _MISSING)) is v or (o is not _MISSING and o == v)
                                 for t, v in zip(ids, vals))


def _drill_sort_snapshot(ids: list, vals: list, key: str, kept) -> list[str]:
    """The order of ``ids`` / ``vals`` — the ``kept`` entry's own when it read
    the same (worker thread: reads only its arguments)."""
    if kept is not None and _same_snapshot(ids, vals, kept["ids"], kept["vals"]):
        return kept["order"]
    return _drill_order_of(ids, vals, key)


async def _drill_build(store, preds: dict, key: str, mkey, ver, strict: bool):
    """Read and sort the drill (``_drill_orders`` entry), or None when a
    write landed while it was read (``strict``) — read again."""
    ids = store.filter_track_ids(**preds)
    vals = await _drill_snapshot(store, ids, key)
    if strict and _drill_version(store, preds) != ver:
        return None
    kept = _drill_orders.get(mkey)
    order = await asyncio.to_thread(_drill_sort_snapshot, ids, vals, key, kept)
    entry = {"ver": ver if strict else None, "ids": ids, "vals": vals, "order": order,
             "shown": {}}
    if kept is not None and order is kept["order"]:
        entry["shown"] = kept["shown"]                  # (same ids: same filtered lists)
    cur = _drill_orders.get(mkey)
    if (cur is not None and cur is not kept and cur["ver"] is not None
            and cur["ver"] == _drill_version(store, preds)):
        return entry                                    # (a newer build is kept: leave it)
    _drill_orders[mkey] = entry
    _drill_orders.move_to_end(mkey)
    while len(_drill_orders) > _DRILL_ORDER_MAX:
        _drill_orders.popitem(last=False)
    return entry


def _drill_done(pk, task) -> None:
    _drill_pending.pop(pk, None)
    if not task.cancelled():
        task.exception()                                # (retrieved: no "never retrieved" log)


async def _drill_order(store, preds: dict, key: str) -> dict:
    """The ``_drill_orders`` entry of the drill ``preds`` sorted by ``key``,
    read at the store's current version: kept, else built (shared by the
    requests that ask meanwhile).  A write landing while it is read or sorted:
    read again (``_DRILL_TRIES`` times); when writes keep landing, the newest
    order read whole between two writes is served — or, when a write landed
    during every read, the last read (some of its values from before the
    write that landed during it)."""
    try:
        pkey = repr(sorted(preds.items()))
    except TypeError:                                   # (unorderable names: never)
        pkey = repr(preds)
    mkey = (pkey, key, id(store))
    whole = None                                        # (newest read between two writes)
    for attempt in range(_DRILL_TRIES + 1):
        ver = _drill_version(store, preds)
        got = _drill_orders.get(mkey)
        if got is not None and got["ver"] == ver:
            _drill_orders.move_to_end(mkey)
            return got
        strict = attempt < _DRILL_TRIES
        if not strict and whole is not None:
            return whole
        pk = (mkey, ver, strict)
        task = _drill_pending.get(pk)
        if task is None:
            task = asyncio.ensure_future(_drill_build(store, preds, key, mkey, ver, strict))
            _drill_pending[pk] = task
            task.add_done_callback(lambda t, pk=pk: _drill_done(pk, t))
        entry = await asyncio.shield(task)
        if entry is None:
            continue                                    # (a write during the read)
        if not strict or entry["ver"] == _drill_version(store, preds):
            return entry
        whole = entry
    return whole


async def _drill_shown(store, entry: dict, hide_dups: bool, excl, swap) -> list:
    """The ids of ``entry``'s order the list shows: without what it leaves out
    now (``store._invisible``: Hide, hidden duplicates, an account's access) —
    filtered a slice per turn of the event loop, kept by the left-out set's
    identity and ``_browse_seq`` (Hide's and an account's sets are the
    request's, a new one whenever they change; the hidden duplicates' set
    changes in place, with a ``_browse_seq`` bump)."""
    order = entry["order"]
    shown = order
    for _ in range(_DRILL_TRIES + 1):
        inv = store._invisible(hide_dups, excl, swap if hide_dups else None)
        if not inv:
            return order
        seq = store._browse_seq
        got = entry["shown"].get(hide_dups)
        if got is not None and got[0] is inv and got[1] == seq:
            return got[2]
        shown = []
        for i in range(0, len(order), _DRILL_SLICE):
            if i:
                await asyncio.sleep(0)
            shown += [tid for tid in order[i:i + _DRILL_SLICE] if tid not in inv]
        if store._browse_seq == seq:                    # (``inv`` itself changes only with it)
            entry["shown"][hide_dups] = (inv, seq, shown)   # (holds ``inv``: identity stays valid)
            return shown
    return shown                                        # (writes kept landing: the last filter)


def _drill_page(store, shown: list, descending: bool, offset: int, limit: int) -> list[dict]:
    """Rows ``offset``… of the drill's shown ids — the same set as
    ``/api/tracks/count``'s ``visible``; descending is the exact reverse."""
    n = len(shown)
    off = max(0, int(offset))
    lim = max(0, int(limit))
    if descending:
        stop = n - off
        page = shown[max(0, stop - lim):stop][::-1] if stop > 0 else []
    else:
        page = shown[off:off + lim]
    tracks = store._tracks
    return [store._meta_dict(tid) for tid in page if tid in tracks]


def exact_predicates(*, artist=None, album_artist=None, album=None, genre=None,
                     scene_group=None, format=None, composer=None, game=None,
                     platform=None, party=None, compo=None,
                     year_min=None, year_max=None, track_min=None, track_max=None,
                     disc_min=None, disc_max=None, length_min=None, length_max=None,
                     rating_min=None, rating_max=None, plays_min=None, plays_max=None,
                     added=None, played=None, untagged=None) -> dict:
    """The structured filter fields of a drill-down as ``TrackStore.
    filter_tracks`` predicates — the one mapping ``GET /api/tracks``,
    ``/api/tracks/count``, ``/api/tracks/shuffled`` and the scene branch of
    ``/api/search/filter`` share, so a list, its total and its shuffle resolve
    the same set.

    Every name is matched EXACTLY as the browse list that counts it:
    ``artist`` / ``album_artist`` / ``album`` / ``genre`` / ``scene_group`` the
    case-insensitive tag value (``genre=Rock`` is not "Rock and Roll" — the
    search box's ``genre:`` is a word start, ``genre_match``); ``composer`` /
    ``game`` / ``platform`` / ``party`` one entry of a scene browse view
    (``store.FACETS``), ``compo`` (with ``party`` only) one competition of it.
    ``format`` is the one exception, as ``GET /api/tracks?format=`` always
    read it: a format name, else a file extension or a family (``mod``,
    ``tracker``, ``lossless`` — ``_format_ids``).  The ranges are inclusive;
    ``added`` / ``played`` are time specs (``core/search_values``).  None and
    ``""`` mean "not given"."""
    out: dict = {}
    for name, val in (("artist", artist), ("album_artist", album_artist),
                      ("album", album), ("genre", genre),
                      ("scene_group", scene_group), ("format_", format),
                      # (a scene browse view's entry — /library/composers …)
                      ("composer_is", composer), ("game_is", game),
                      ("platform", platform), ("party_is", party),
                      ("compo_is", compo if party else None),
                      ("year_min", year_min), ("year_max", year_max),
                      ("track_min", track_min), ("track_max", track_max),
                      ("disc_min", disc_min), ("disc_max", disc_max),
                      ("length_min", length_min), ("length_max", length_max),
                      ("rating_min", rating_min), ("rating_max", rating_max),
                      ("plays_min", plays_min), ("plays_max", plays_max),
                      ("added", added), ("played", played),
                      ("untagged", untagged)):
        if val is not None and val != "":
            out[name] = val
    return out


async def _drill_predicates(q, uid, **fields) -> dict | None:
    """``GET /api/tracks`` / ``/count``'s drill-down predicates: the exact
    ``fields`` (``exact_predicates``) and the search-box text ``q``
    (``search_predicates``; a track must match both — ``and_predicates``),
    with the listener's ``uid`` where they read plays, once the indexes they
    read are built.  None when none was given (the plain list)."""
    from soniqboom.core.data import search_indexes_for, with_uid
    preds = exact_predicates(**fields)
    q = q if isinstance(q, str) else None
    if not preds and not q:
        return None
    if q:
        from soniqboom.api.search import search_predicates
        preds = and_predicates(search_predicates(q), preds)
    preds = with_uid(preds, uid if isinstance(uid, str) else None)
    await search_indexes_for(preds)
    return preds


@router.get("")
async def list_tracks(
    limit: int = Query(50, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    format: str | None = Query(
        None,
        description=(
            "Optional format filter (e.g. 'MIDI', 'ProTracker').  Drives the "
            "library Galaxy view's windowed per-format browse.  Matched "
            "case-insensitively against the store's format index."
        ),
    ),
    sort: str | None = Query(
        None,
        description=(
            "Sort key: added (default, newest first), year, duration, bpm, "
            "title, artist, album_artist, album, format; a drill-down "
            "(exact predicates) also track_number and path."
        ),
    ),
    order: str | None = Query(
        None,
        description=(
            "Sort direction: asc or desc.  Defaults to desc for 'added' and "
            "asc for every other key."
        ),
    ),
    playable: bool = False,
    after: str | None = None,
    untagged: str | None = Query(
        None, pattern="^(artist|album_artist|album|genre)$",
        description=(
            "Only tracks whose tag of this name is blank — the drill-down of the "
            "library's \"[No Artist]\" / \"[No Album Artist]\" buckets, whose "
            "counts are the length of this list."
        ),
    ),
    fields: str | None = Query(
        None, description="'list': rows without the fields no list reads "
                          "(``search_sets.LIST_DROP``)."),
    # The drill-downs' exact predicates (``exact_predicates``; plain defaults:
    # a direct call that leaves them out gets None, not a Query marker).
    artist: str | None = None,
    album_artist: str | None = None,
    album: str | None = None,
    genre: str | None = None,
    scene_group: str | None = None,
    composer: str | None = None,
    game: str | None = None,
    platform: str | None = None,
    party: str | None = None,
    compo: str | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    track_min: int | None = None,
    track_max: int | None = None,
    disc_min: int | None = None,
    disc_max: int | None = None,
    length_min: int | None = None,
    length_max: int | None = None,
    rating_min: int | None = None,
    rating_max: int | None = None,
    plays_min: int | None = None,
    plays_max: int | None = None,
    added: str | None = None,
    played: str | None = None,
    q: Annotated[str | None, Query(max_length=search_values.QUERY_MAX_LEN)] = None,
    uid: str | None = _Depends(_optional_listener_uid),
):
    """Return all tracks (paginated), sorted by added_at desc by default.

    **Exact drill-downs** (``artist``, ``album_artist``, ``album``, ``genre``,
    ``scene_group``, ``composer``, ``game``, ``platform``, ``party`` +
    ``compo``, the inclusive ``year_*`` / ``track_*`` / ``disc_*`` /
    ``length_*`` / ``rating_*`` / ``plays_*`` ranges, ``added`` / ``played``
    time specs — ``exact_predicates``; ``q``: search-box text, its operators'
    own semantics, ``search_predicates``): the matching tracks, windowed by
    ``offset`` / ``limit`` and sorted by ``sort`` / ``order`` over the WHOLE
    set (the same sorted indexes as All Tracks; deeper pages resume a kept
    walk — ``store._FilterWalk``) — or by ``track_number`` / ``path``, which
    only a drill-down sorts by (``_drill_order`` / ``_drill_shown`` /
    ``_drill_page``: the browser's order for those columns, the sorted ids
    kept for the next pages).  ``GET /api/tracks/count`` with the same
    parameters answers the list's length (``visible``).  The same exclusions
    as the plain list apply: the account's library access, hidden
    duplicates, the tracks the availability settings hide (``hidden``) —
    and rows of tracks that can't play now carry ``offline`` (Mark).
    ``format`` and ``untagged`` combine with them.  Without any of them the
    reply is the plain list, unchanged.

    ``playable=1`` is for the play queue: it leaves out the tracks that can't
    play right now (Settings → Tracks on unavailable drives: Mark / Hide) and
    answers ``{tracks, next_offset, ended}``, each row carrying its list
    position as ``_pos``; ``after=<track id>`` starts right after that track
    (the queue re-anchors so once Hide mode's list changed length).
    Otherwise rows of such tracks carry ``offline`` (Mark) or are left out
    (Hide).

    The All Tracks windowed view passes ``sort=<col>&order=<asc|desc>`` to
    drive the per-column lexical / numeric sort indexes maintained by the
    in-memory store: pages are slices of those sorted indexes (O(limit)).
    With duplicates hidden, a page at offset >= 5,000 reads a primary-only
    order kept until the next browse write (``store._browse_seq``), walked only
    as deep as the deepest page so far (``store._FilterWalk``); shallower
    pages walk and filter.
    """
    # Defensive whitelist — silently ignore unknown sort keys so a stale
    # frontend can't 400 the page; we fall back to the default sort instead.
    sort_by = sort if sort in _ALLOWED_SORT_KEYS else None
    sort_order = order if order in ("asc", "desc") else None
    if format:
        # ft_search parses @format:{value} → store.filter_tracks(format_=value),
        # matched case-insensitively.  _esc_tag keeps odd format names (spaces,
        # slashes) from breaking the tag-query parse.
        from soniqboom.api.search import _esc_tag
        query = f"@format:{{{_esc_tag(format)}}}"
    else:
        query = "*"
    # Hot path: return the store's dicts serialized straight to JSON bytes with
    # orjson, skipping the per-row TrackMeta construction + Pydantic re-encode
    # (~12 ms/page on a 2000-track page).  The dicts are already the TrackMeta
    # field set (``_meta_dict`` strips ``embedding``), so the response bytes are
    # identical to the response_model path — we just trade this endpoint's
    # OpenAPI schema for the speed.  See data.ft_search_dicts.  (``json_bytes``:
    # a lone surrogate in one path no longer 500s the page.)
    from soniqboom.core import availability, search_sets
    from soniqboom.core.store import get_store
    store = get_store()
    # "Tracks on unavailable drives": Hide leaves them out of the list (the
    # count endpoint agrees), Mark flags them (``offline``), Show does neither;
    # "Tracks that can't be played: Hide" leaves those out too (``hidden``).
    # With duplicates hidden, a group whose primary can't play is listed by its
    # best playable member (``swap``).
    excl = availability.hidden(store)
    hide_dups = bool(store.get_config("filter_duplicates", False))
    swap = availability.primary_swap(store, dedup=hide_dups)
    preds = await _drill_predicates(
        q, uid, artist=artist, album_artist=album_artist, album=album, genre=genre,
        scene_group=scene_group, composer=composer, game=game, platform=platform,
        party=party, compo=compo, year_min=year_min, year_max=year_max,
        track_min=track_min, track_max=track_max, disc_min=disc_min, disc_max=disc_max,
        length_min=length_min, length_max=length_max, rating_min=rating_min,
        rating_max=rating_max, plays_min=plays_min, plays_max=plays_max,
        added=added, played=played)
    if preds is not None:
        # An exact drill-down: the store's predicate resolver, windowed and
        # sorted over the whole matching set (never the search-set store,
        # whose ``genre:`` / ``artist:`` … are word-start / corrected matches).
        preds = and_predicates(preds, exact_predicates(format=format, untagged=untagged))

        # (Track / Location: sorted here — ``_drill_order``, kept per drill,
        # sorted in a worker thread; what the list leaves out applied per page)
        drill_sort = sort if sort in _DRILL_SORT_KEYS else None
        if drill_sort:
            shown = await _drill_shown(store, await _drill_order(store, preds, drill_sort),
                                       hide_dups, excl, swap)

        def fetch(off, lim):
            if drill_sort:
                return _drill_page(store, shown, sort_order == "desc", off, lim)
            return store.filter_tracks(
                **preds, limit=lim, offset=off, filter_duplicates=hide_dups,
                sort_by=sort_by, sort_order=sort_order, exclude=excl, swap=swap)
        if playable:
            page = await availability.player_page_async(fetch, offset, limit, store,
                                                        after=after)
            return Response(content=json_bytes(search_sets.for_fields(page, fields)),
                            media_type="application/json")
        dicts = search_sets.for_fields(availability.mark_rows(fetch(offset, limit), store),
                                       fields)
        return Response(content=json_bytes(dicts), media_type="application/json")
    if playable:
        from soniqboom.core.data import _parse_tag_query, search_indexes_for
        parsed = _parse_tag_query(query)
        await search_indexes_for(parsed)
        page = await availability.player_page_async(
            lambda off, lim: store.filter_tracks(
                **parsed, limit=lim, offset=off, filter_duplicates=hide_dups,
                sort_by=sort_by, sort_order=sort_order, exclude=excl,
                untagged=untagged, swap=swap),
            offset, limit, store, after=after)
        return Response(content=json_bytes(search_sets.for_fields(page, fields)),
                        media_type="application/json")
    dicts = await ft_search_dicts(
        query, limit=limit, offset=offset,
        sort_by=sort_by, sort_order=sort_order, exclude=excl, untagged=untagged,
        swap=swap,
    )
    dicts = search_sets.for_fields(availability.mark_rows(dicts, store), fields)
    return Response(content=json_bytes(dicts), media_type="application/json")


@router.get("/count")
async def count_tracks(
    artist: str | None = None,
    album_artist: str | None = None,
    album: str | None = None,
    genre: str | None = None,
    scene_group: str | None = None,
    composer: str | None = None,
    game: str | None = None,
    platform: str | None = None,
    party: str | None = None,
    compo: str | None = None,
    format: str | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    track_min: int | None = None,
    track_max: int | None = None,
    disc_min: int | None = None,
    disc_max: int | None = None,
    length_min: int | None = None,
    length_max: int | None = None,
    rating_min: int | None = None,
    rating_max: int | None = None,
    plays_min: int | None = None,
    plays_max: int | None = None,
    added: str | None = None,
    played: str | None = None,
    untagged: Annotated[str | None,
                        Query(pattern="^(artist|album_artist|album|genre)$")] = None,
    q: Annotated[str | None, Query(max_length=search_values.QUERY_MAX_LEN)] = None,
    uid: str | None = _Depends(_optional_listener_uid),
):
    """Library size — or, with ``GET /api/tracks``' drill-down parameters
    (any of its predicates, ``format`` / ``untagged`` included), the size of
    that drill-down: ``visible`` is exactly how many rows ``GET /api/tracks``
    with the same parameters pages through (the same exclusions — library
    access, hidden duplicates, the availability settings' Hide), ``count``
    how many of the account's tracks match before hidden duplicates and Hide
    leave some out.

    Without parameters — the library size:

    ``count`` is the raw number of indexed tracks.  ``visible`` is how many rows
    the All-Tracks LIST actually serves: with the "hide duplicates" setting on,
    ``GET /api/tracks`` returns one track per duplicate group (its primary, or
    the member standing in for a primary that can't play), and with
    "Tracks on unavailable drives: Hide" it leaves out the tracks that can't
    play right now — with "Tracks that can't be played: Hide" the tracks
    reported broken, corrupt or refused by their player — so a list sized from
    ``count`` would end in rows that never load.  Size lists from ``visible``.
    """
    from soniqboom.core import availability
    from soniqboom.core.store import get_store
    store = get_store()
    preds = await _drill_predicates(
        q, uid, artist=artist, album_artist=album_artist, album=album, genre=genre,
        scene_group=scene_group, composer=composer, game=game, platform=platform,
        party=party, compo=compo, format=format, year_min=year_min, year_max=year_max,
        track_min=track_min, track_max=track_max, disc_min=disc_min, disc_max=disc_max,
        length_min=length_min, length_max=length_max, rating_min=rating_min,
        rating_max=rating_max, plays_min=plays_min, plays_max=plays_max,
        added=added, played=played,
        untagged=untagged if isinstance(untagged, str) else None)
    if preds is not None:
        # (the drill-down's size: the set ``filter_tracks`` pages — ``result_ids``)
        hide_dups = bool(store.get_config("filter_duplicates", False))
        excl = availability.hidden(store)
        swap = availability.primary_swap(store, dedup=hide_dups)
        visible = len(store.result_ids(filter_duplicates=hide_dups, exclude=excl,
                                       swap=swap, **preds))
        cands = store._candidate_ids(**preds)
        if cands is None:                               # (no predicate after all)
            cands = store._tracks.keys()
        acc = _access.current()
        if acc is not None:
            total = len(cands) - len(acc.hidden_ids(store).intersection(cands))
        else:
            total = len(cands)
        return {"count": total, "visible": visible}
    total = await track_count()
    acc = _access.current()
    if acc is not None:
        total = len(acc.visible_ids(store))     # (what the account sees — core/access.py)
    hide_dups = bool(store.get_config("filter_duplicates", False))
    visible = store.visible_track_count(primary_only=hide_dups,
                                        exclude=availability.hidden(store),
                                        swap=availability.primary_swap(store, dedup=hide_dups))
    return {"count": total, "visible": visible}


def _shown_slots(store, page_ids: list[str], swap, preds: dict) -> list[str]:
    """``page_ids`` — a slice of a shuffle order dealt with duplicates hidden —
    with each duplicate group's slot holding the member the deduped list
    shows now (``TrackStore.shown_member``): a primary that can't play hands
    its slot to its stand-in, and a stand-in whose primary plays again hands
    it back.  The order itself is never re-dealt.  A member outside the
    shuffle's filter (an MP3 standing in during a FLAC-only shuffle) takes no
    slot — the dealt track stays (and is skipped while it can't play)."""
    shown = {i: m for i, tid in enumerate(page_ids)
             if (m := store.shown_member(tid, swap)) != tid}
    if not shown:
        return page_ids
    if preds:
        # (Only for a page with a replacement: an index intersection, like a deal.)
        allowed = store._candidate_ids(**preds)
        if allowed is not None:
            shown = {i: m for i, m in shown.items() if m in allowed}
    out: list[str] = []
    seen: set[str] = set()
    for i, tid in enumerate(page_ids):
        tid = shown.get(i, tid)
        if tid not in seen:             # (a group dealt twice across a re-pick: once)
            seen.add(tid)
            out.append(tid)
    return out


@router.get("/shuffled")
async def shuffled_tracks(
    seed: int = Query(..., description="Shuffle seed — same seed ⇒ same order."),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    q: str | None = Query(None, max_length=search_values.QUERY_MAX_LEN,
                          description="Search-box query (same syntax as /api/search)."),
    artist: str | None = None,
    album_artist: str | None = None,
    album: str | None = None,
    genre: str | None = None,
    scene_group: str | None = None,
    composer: str | None = None,
    game: str | None = None,
    platform: str | None = None,
    party: str | None = None,
    compo: str | None = None,
    format: str | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    track_min: int | None = None,
    track_max: int | None = None,
    disc_min: int | None = None,
    disc_max: int | None = None,
    length_min: int | None = None,
    length_max: int | None = None,
    rating_min: int | None = None,
    rating_max: int | None = None,
    plays_min: int | None = None,
    plays_max: int | None = None,
    added: str | None = None,
    played: str | None = None,
    untagged: str | None = Query(None, pattern="^(artist|album_artist|album|genre)$"),
    uid: str | None = _Depends(_optional_listener_uid),
):
    """One page of a seeded SHUFFLE ORDER over every track matching the filter.

    The play-queue counterpart of ``GET /api/tracks`` / ``/api/search/filter``:
    same predicates (resolved by the store's single ``_candidate_ids`` resolver,
    honouring the "hide duplicates" setting exactly like those lists do), but
    ordered as a pseudo-random permutation of the WHOLE result set instead of a
    sorted page.  The client pages through it sequentially, so shuffle covers
    every matching track — not just the rows its list happens to have loaded —
    with no repeats until the set is exhausted.

    ``plays`` / ``played`` (in ``q`` or as parameters) read the signed-in
    user's plays; the user is then part of the order's key.

    Response: ``{"total", "seed", "offset", "tracks": [TrackMeta…]}``.
    """
    from soniqboom.core import shuffle_order
    from soniqboom.core.data import with_uid
    from soniqboom.core.store import get_store

    store = get_store()
    seed = shuffle_order.normalize_seed(seed)
    hide_dups = bool(store.get_config("filter_duplicates", False))

    preds: dict = {}
    if q:
        # Identical parse path to /api/search so "shuffle these results" means
        # exactly the tracks the search would list (uncapped).
        from soniqboom.api.search import search_predicates
        from soniqboom.core.data import search_indexes_for
        preds.update(search_predicates(q))
        await search_indexes_for(preds)
    preds.update(exact_predicates(
        artist=artist, album_artist=album_artist, album=album, genre=genre,
        scene_group=scene_group, format=format, composer=composer, game=game,
        platform=platform, party=party, compo=compo,
        year_min=year_min, year_max=year_max, track_min=track_min, track_max=track_max,
        disc_min=disc_min, disc_max=disc_max, length_min=length_min, length_max=length_max,
        rating_min=rating_min, rating_max=rating_max, plays_min=plays_min,
        plays_max=plays_max, added=added, played=played, untagged=untagged))
    with_uid(preds, uid if isinstance(uid, str) else None)
    from soniqboom.core.data import search_indexes_for
    await search_indexes_for(preds)             # (the composer / party sets too)

    # A shuffle deals only what can play right now ("Tracks on unavailable
    # drives": Mark / Hide): the order is dealt without those tracks.  Like a
    # track added meanwhile, a drive that comes back mid-session joins the next
    # shuffle; one that goes away has its tracks skipped page by page (below).
    # Nothing availability-related is in the key: a re-deal mid-session would
    # shift every later position (repeats, misses).  With duplicates hidden, a
    # group whose primary can't play is dealt by its best playable member
    # (``swap``), and on later pages each dealt group's slot holds the member
    # the deduped list shows NOW (``_shown_slots``).
    from soniqboom.core import availability
    skip = availability.unplayable(store)
    swap = availability.primary_swap(store, dedup=hide_dups)
    # No store version in the key — see ``shuffle_order``: a seed belongs to one
    # shuffle session, the order is mutation-stable, and ids deleted since are
    # skipped below.
    cache_key = ("tracks", hide_dups, seed,
                 tuple(sorted((k, str(v)) for k, v in preds.items())),
                 _access.token(store))      # (an account's library access: its own order)
    order = shuffle_order.peek(cache_key)
    if order is not None:
        total, page_ids = len(order), order[offset: offset + limit]
    else:
        # The store is not thread-safe, so the candidate ids are resolved here on
        # the loop (index intersections; ``untagged`` and the dedup filter are
        # O(N) passes — tens of ms on a 260 K library).  The hash+sort of that
        # SNAPSHOT (~150 ms, once per seed+filter) runs in a worker thread so the
        # loop keeps getting slices; later pages are O(limit).  A first page
        # comes back once the ids are hashed; the rest of the order is sorted
        # behind it (``shuffle_order.page``).
        ids_snapshot = store.filter_track_ids(filter_duplicates=hide_dups, swap=swap, **preds)
        if skip:
            ids_snapshot = [t for t in ids_snapshot if t not in skip]
        total, page_ids = await asyncio.to_thread(
            shuffle_order.page, cache_key, lambda: ids_snapshot, seed, offset, limit)

    if hide_dups:
        page_ids = _shown_slots(store, page_ids, swap, preds)
    tracks = [store._meta_dict(tid) for tid in page_ids
              if tid in store._tracks and not (skip and tid in skip)]
    return Response(
        content=json_bytes({"total": total, "seed": seed, "offset": offset,
                            "tracks": tracks}),
        media_type="application/json",
    )


# ── Ratings (batch endpoints — must be before /{track_id} to avoid capture) ──

@router.get("/meta/ratings")
async def all_ratings(uid: str | None = _Depends(_optional_listener_uid)):
    """The signed-in user's own ratings as {track_id: rating} (nobody signed
    in while accounts exist: none)."""
    return await get_all_ratings(uid=uid if isinstance(uid, str) else None)


@router.post("/meta/ratings/batch")
async def batch_ratings(body: dict, uid: str | None = _Depends(_optional_listener_uid)):
    """The signed-in user's own ratings of a list of track IDs."""
    ids = body.get("ids", [])
    if not isinstance(ids, list):
        raise HTTPException(400, "ids must be a list")
    return await get_ratings_batch([i for i in ids if isinstance(i, str)],
                                   uid=uid if isinstance(uid, str) else None)


@router.get("/meta/playstats")
async def all_play_stats_endpoint(uid: str = _Depends(_listener_uid)):
    """Return the signed-in user's play stats as {track_id: {count,
    last_played}}."""
    return await get_all_play_stats(uid=uid)


@router.post("/meta/playstats/batch")
async def batch_play_stats(body: dict, uid: str = _Depends(_listener_uid)):
    """Return the signed-in user's play stats for a list of track IDs."""
    ids = body.get("ids", [])
    return await get_play_stats_batch(ids, uid=uid)


@json_route(router, "/meta/batch", methods=("POST",))
async def batch_tracks(body: dict):
    """Return full track objects for a list of IDs in ONE request.

    Hydrates client-side id lists (e.g. the History Smart view's play-log
    entries) without an N+1 storm of ``GET /api/tracks/{id}`` round-trips —
    each id is an in-memory lookup, so N of them in a single request is
    cheap.  Unknown ids are skipped; order follows the request.  Capped to
    keep a pathological request bounded.  ``"fields": "list"`` in the body:
    rows without ``search_sets.LIST_DROP`` (what the list routes send).

    Rows are TrackMeta-shaped (``public_track``), encoded with orjson: 5000 ids
    took ~430 ms through ``Track(**d)`` + ``jsonable_encoder`` per row, now
    ~25 ms.  They used to carry the ``embedding`` vector (every client dropped
    it).  A row ``TrackMeta`` rejects is still skipped; one the old ``Track``
    rejected only for a malformed embedding is now served.
    """
    ids = body.get("ids", [])
    if not isinstance(ids, list):
        raise HTTPException(422, "ids must be a list")
    from soniqboom.core import availability, search_sets
    from soniqboom.core.store import get_store
    # A non-string id can't name a track — skipped like an unknown one (an
    # unhashable one used to 500 the whole batch).  Rows of tracks that can't
    # play right now carry ``offline`` (never left out: the caller asked for them).
    return search_sets.for_fields(availability.mark_rows(public_tracks(get_store().get_tracks_batch(
        _access.filter_ids([tid for tid in ids[:5000] if isinstance(tid, str)])))),
        body.get("fields"))


# The playlist view's mini waveforms: at most this many ids per request (the
# client asks for the rows on screen) and this many points per waveform.
_WAVE_BATCH_MAX_IDS = 200
_WAVE_BATCH_MAX_POINTS = 120


def _if_present(path: Path, read, absent=None) -> tuple:
    """In a worker thread: ``(True, read(path))`` when ``path`` exists, else
    ``(False, absent)`` — the existence check is a stat, on a network drive a
    round trip: never on the loop."""
    if not path.exists():
        return False, absent
    return True, read(path)


def _wave_thumb(stored, points: int) -> list[int] | None:
    """A stored waveform reduced to ``points`` peaks, scaled 0..255 against its
    own loudest point (a list thumb shows the shape, not the level); None for a
    blank / malformed one."""
    try:
        vals = [abs(float(v)) for v in stored]
    except (TypeError, ValueError):
        return None
    n = len(vals)
    if not n:
        return None
    top = max(vals)
    if not (top > 0) or math.isinf(top) or math.isnan(top):
        return None
    out = []
    for i in range(points):
        lo = (i * n) // points
        hi = max(lo + 1, ((i + 1) * n) // points)
        out.append(int(round(max(vals[lo:hi]) / top * 255)))
    return out


# The playlist rows' thumbnails (``batch_waveforms``): (track id, points) →
# (the stored waveform the thumb was made from, the thumb), most recently used
# last.  A new waveform is another object and a forgotten one is gone, so an
# entry holds only while ``store.get_waveform`` returns the very same object.
_THUMBS: "OrderedDict[tuple[str, int], tuple]" = OrderedDict()
_THUMBS_MAX = 20_000


def _thumb_of(tid: str, stored, points: int) -> list[int] | None:
    key = (tid, points)
    hit = _THUMBS.get(key)
    if hit is not None and hit[0] is stored:
        _THUMBS.move_to_end(key)
        return hit[1]
    thumb = _wave_thumb(stored, points)
    _THUMBS[key] = (stored, thumb)
    _THUMBS.move_to_end(key)
    while len(_THUMBS) > _THUMBS_MAX:
        _THUMBS.popitem(last=False)
    return thumb


@json_route(router, "/meta/waveforms", methods=("POST",))
async def batch_waveforms(body: dict):
    """The STORED waveforms of these tracks, thumb-sized, in one request — the
    playlist rows' mini waveforms.  Never computes one (that's
    ``GET /{id}/waveform``, which a play triggers): a track without a stored
    waveform is simply absent from the answer.

    Body ``{"ids": [...], "points": 48}`` (≤ 200 ids, 8..120 points).  Answer
    ``{"points": n, "waveforms": {id: [0..255 × n]}}``."""
    from soniqboom.core.store import get_store
    ids = body.get("ids", []) if isinstance(body, dict) else []
    if not isinstance(ids, list):
        raise HTTPException(422, "ids must be a list")
    try:
        points = int(body.get("points", 48))
    except (TypeError, ValueError, OverflowError):     # (Infinity / 1e400 too)
        points = 48
    points = max(8, min(_WAVE_BATCH_MAX_POINTS, points))
    store = get_store()
    out: dict[str, list[int]] = {}
    for tid in _access.filter_ids([i for i in ids[:_WAVE_BATCH_MAX_IDS] if isinstance(i, str)]):
        if not isinstance(tid, str) or tid in out:
            continue
        stored = store.get_waveform(tid)
        if not stored:
            continue
        thumb = _thumb_of(tid, stored, points)
        if thumb is not None and any(thumb):
            out[tid] = thumb
    return {"points": points, "waveforms": out}


@json_route(router, "/meta/availability", methods=("POST",))
async def tracks_availability(body: dict):
    """Which of these track ids can't play right now — for a client to
    re-check rows it holds (the play queue) after the availability changed.

    Body ``{"ids": [...]}`` (≤ 5000).  Answer ``{"mode", "token", "offline":
    {id: "drive" | "share" | "catalogue"}}`` — the ids that are offline, in any
    mode (``mode`` says what the UI does with them)."""
    from soniqboom.core import availability
    from soniqboom.core.store import get_store
    ids = body.get("ids", []) if isinstance(body, dict) else []
    if not isinstance(ids, list):
        raise HTTPException(422, "ids must be a list")
    store = get_store()
    m = availability.mode(store)
    ids = _access.filter_ids([i for i in ids[:5000] if isinstance(i, str)])
    # The playback problems of the same rows (reported marks, undecodable
    # files — core/skip_rules.py), so a queue held since before a mark follows it.
    health: dict[str, dict] = {}
    for tid in ids:
        t = store.get_track(tid) if isinstance(tid, str) else None
        if t and (t.get("health") or t.get("defect")):
            health[tid] = {f: t.get(f) for f in (*_HEALTH_ROW_FIELDS, "defect", "defect_detail",
                                                 "defect_renderer", "defect_at")}
    return {"mode": m, "token": availability.token(store),
            "offline": availability.offline_kinds(ids, store), "health": health}


_HEALTH_ROW_FIELDS = ("health", "health_note", "health_by", "health_at", "health_renderer")


class _HealthMark(_BaseModel):
    state: str | None = None            # "broken" | "glitched" | None (clear)
    note: str | None = None


@router.put("/{track_id}/health")
async def set_health(track_id: str, body: _HealthMark, user=_Depends(_require_edit)):
    """Report a playback problem with a track, or clear it (GitHub #36 —
    core/skip_rules.py): ``state`` "broken" (auto-play passes it by; a click
    still plays it), "glitched" (shown only) or null.  Recorded with who
    reported it, when, and the renderer + version that plays it now; set on
    the track's identical copies too — for a limited account only the ones
    it sees (``skip_rules.set_mark``).  Answer ``{"ids": [...], "fields":
    {...}}`` — the ids written and the fields they now carry."""
    from soniqboom.core import skip_rules
    from soniqboom.core.store import get_store
    from soniqboom.api import stream as _stream
    from soniqboom.api.admin import renderer_label
    store = get_store()
    t = store.get_track(track_id)
    if not t:
        raise HTTPException(404, "Track not found")
    state = body.state or None
    if state is not None and state not in skip_rules.STATES:
        raise HTTPException(422, "state must be broken, glitched or null")
    renderer = None
    if state:
        try:
            renderer = await renderer_label(await asyncio.to_thread(_stream.renderer_key_for, t))
        except Exception:                               # noqa: BLE001 — a label is a nicety
            renderer = None
    by = getattr(user, "display_name", None) or getattr(user, "username", None)
    # (a limited account's mark reaches only the copies it sees — set_mark
    # reads the request's binding; the filter below is a second guard)
    ids = skip_rules.set_mark(store, track_id, state, body.note, by, renderer)
    fresh = store.get_track(track_id) or {}
    return {"ids": _access.filter_ids(ids, store),
            "fields": {f: fresh.get(f) for f in _HEALTH_ROW_FIELDS}}


@json_route(router, "/{track_id}")
async def read_track(track_id: str):
    """One track, TrackMeta-shaped (the old ``response_model=TrackMeta``
    output); 404 when unknown or when ``TrackMeta`` rejects its stored row, as
    the old ``get_track`` → ``Track(**d)`` did (that one also 404'd a row whose
    only fault was a malformed embedding, which is now served)."""
    from soniqboom.core import availability
    from soniqboom.core.store import get_store
    track = public_track(get_store().get_track(track_id))
    if track is None:
        raise HTTPException(404, "Track not found")
    return availability.mark_rows([track])[0]


@router.delete("/{track_id}")
async def remove_track(track_id: str, _user=_Depends(_require_edit)):
    removed = await delete_track(track_id)
    if not removed:
        raise HTTPException(404, "Track not found")
    _forget_tags(track_id)
    _forget_lyrics(track_id)
    return {"deleted": track_id}


@router.post("/catalogue-reads")
async def catalogue_reads(body: dict, request: Request, _user=_Depends(_require_user)):
    """Rows on a listener's screen (``{"ids": [...]}``): while the Modland
    catalogue's tune details are read "For tunes shown in lists", its
    unplayed tunes there whose tune count no index has are fetched and read
    one at a time (``stream.catalogue_read_for_list``).  Returns how many were
    queued — 0 under the default "When I open Track Info"."""
    ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(ids, list):
        raise HTTPException(400, "ids: a list expected")
    from soniqboom.api import stream as _stream
    owner = (request.client.host if request.client else "") or "?"
    return {"queued": _stream.catalogue_read_for_list(
        _access.filter_ids([str(i) for i in ids]), owner)}


@router.get("/{track_id}/package-members")
async def get_package_members(track_id: str):
    """The other tunes of the package this tune of an online collection came
    from (Aminet, scene.org), in the archive's order — a queue that held the
    package takes them after it once it opened.  ``{"ids": []}`` for any
    other track."""
    from soniqboom.core import online_catalog
    ids = await asyncio.get_running_loop().run_in_executor(
        None, online_catalog.package_member_ids, track_id)
    return {"ids": ids}


@router.get("/{track_id}/extended")
async def get_track_extended(track_id: str, request: Request):
    """Return extended metadata for tracker/SID/MIDI files.  For a catalogue
    tune not read yet (Track Info opened on it) the one file is fetched and
    read in the background — ``stream.catalogue_read_for_info`` — and the
    page takes the result when it lands."""
    track = await get_track(track_id)
    if not track:
        # (410 with the reason for a package that left the library)
        from soniqboom.api import stream as _stream
        raise _stream._track_missing(track_id)
    from soniqboom.api import stream as _stream
    _stream.catalogue_read_for_info(
        track_id, track, (request.client.host if request.client else "") or "?")
    if not track.subsongs:
        # A record scanned before its tunes were counted (a libgme rip, a
        # tracker module's subsongs, a GoatTracker / FamiTracker song's
        # tunes; HES / KSS probed in the background) — a plain local file.
        p = str(track.path or "")
        from soniqboom.api import stream as _stream
        if p and "::" not in p and not is_remote_path(p):
            track = await _stream.tune_list_backfill(track_id, track, Path(p))
        elif p and "::" not in p:
            # An online collection's tune: only once its Track Info / play
            # fetched it (``catalogue_read_for_info``; the page asks again
            # when the read lands) — its local copy.
            local = await asyncio.to_thread(_catalogue_copy, p)
            if local is not None:
                track = await _stream.tune_list_backfill(track_id, track, local)
    default_track = await _default_track(track_id, track)
    default_tune, default_pending = await _default_tune(track_id, track, default_track)

    result = {
        "format": track.format,
        "instruments": track.instruments or [],
        "channels": track.channels,
        "patterns": track.patterns,
        "subsongs": track.subsongs,
        # The file's own start song (1-based: the PSID start song / SNDH
        # ``!#`` — what wire 0 plays), or ``None`` (tune 1).  It drives the
        # wire ↔ tune mapping: ``stream.sid_wire_tune`` (utils.js
        # ``subsongWireToTune``).
        "default_track": default_track,
        # The tune (1-based) a play of the bare id plays: the start song
        # above for SID / SNDH; for a multi-tune Amiga module, console rip
        # or SC68 disk the first tune that isn't empty (probed once — here
        # too, when the file is at hand); else tune 1.  ``None`` while it
        # isn't known yet (a play finds it out).  Never moves a wire.
        "default_tune": default_tune,
        # True while that tune is still being found out (a probe running past
        # the short wait below): ask again shortly for ``default_tune``.
        "default_tune_pending": default_pending,
        # Per-tune lengths (seconds, in tune order: index = tune - 1), when
        # an HVSC Songlengths DB is configured; else None — the picker then
        # shows tune numbers without times (graceful degrade).
        "hvsc_lengths": getattr(track, "hvsc_lengths", None),
        # …and the lengths a multi-tune SNDH / NSFe / AY states itself
        # (same shape; 0 = unknown), for the picker and "Skip short tunes".
        "tune_lengths": getattr(track, "tune_lengths", None),
        # HVSC STIL commentary blob (raw text) for SID files, when configured;
        # else None.  The client parses the ``(#N)`` subtune markers into
        # per-tune titles for the picker and shows the file-level comment as a
        # "STIL" panel.  We ship the raw text (not a parsed structure) so the
        # backend stays agnostic to STIL's freeform layout.
        "stil": getattr(track, "stil", None),
        # SID chip model ("6581" / "8580" / "6581/8580"), read from the PSID
        # header at scan time; None when the header didn't specify one.  Drives
        # a chip badge in the Track-Info header.
        "sid_model": getattr(track, "sid_model", None),
        # The renderer that plays the file (its Settings → Renderers key,
        # ``stream.renderer_key_for``: "sidplayfp", "uade123", …), or None —
        # Track Info's Retro VFD names it.
        "renderer": await asyncio.to_thread(_renderer_key, track_id, track),
        # Known playback defect ("partial" | "corrupt" at scan, "empty" when a
        # package opened, "unplayable" when its renderer refused it twice —
        # with that renderer and when) + human context — drives the health
        # badge in the info panel + listings.
        "defect": getattr(track, "defect", None),
        "defect_detail": getattr(track, "defect_detail", None),
        "defect_renderer": getattr(track, "defect_renderer", None),
        "defect_at": getattr(track, "defect_at", None),
    }
    return result


def _catalogue_copy(p: str) -> "Path | None":
    """The local copy of the online collection's file ``p`` already in the
    remote cache, or None (never fetched here).  Blocking (a stat)."""
    try:
        from soniqboom.core import catalogue
        from soniqboom.core.remote_cache import get_cache
        sp = catalogue._split(p) if catalogue.is_catalogue_path(p) else None
        return get_cache().get_cached(sp[0], "/" + sp[1]) if sp else None
    except Exception:                                   # noqa: BLE001
        return None


def _renderer_key(track_id: str, track) -> "str | None":
    """``stream.renderer_key_for`` on the stored row (as ``set_health`` names
    it), else on the model's fields; None when it can't tell."""
    try:
        from soniqboom.api import stream as _stream
        from soniqboom.core.store import get_store
        row = get_store().get_track(track_id) or track.model_dump()
        return _stream.renderer_key_for(row)
    except Exception:                                   # noqa: BLE001 — a label is a nicety
        return None


_DEFAULT_TUNE_WAIT_S = 5.0     # bound of each background step (extract, probe)
_DEFAULT_TUNE_REPLY_S = 1.5    # how long /extended waits before answering "pending"
_DEFAULT_TUNE_LOOKUPS: "dict[str, asyncio.Task]" = {}


async def _default_tune(track_id: str, track, default_track: "int | None") -> "tuple[int | None, bool]":
    """``(tune, pending)``: the 1-based tune a bare play of a multi-tune file
    plays (see /extended), and whether it is still being found out.  SID /
    SNDH: their start song.  uade / libgme / sc68: the first tune that isn't
    empty (``stream.ensure_default_tune``) — probed on the file itself when
    it is a plain local file, on its extracted / fetched copy when that is
    local already (an archive member, a cached remote file), else taken from
    a probe a play is running.  That lookup runs as one background task per
    track: the reply waits ``_DEFAULT_TUNE_REPLY_S`` for it, then answers
    ``(None, True)`` while it goes on (its result lands in the probe memo).
    Other multi-tune files: tune 1.  ``(None, False)`` for single-tune files
    and when nothing here can find it out."""
    if not (isinstance(track.subsongs, int) and track.subsongs > 1):
        return None, False
    from soniqboom.api import stream as _stream
    if _stream._header_tuned(track):
        return (default_track or 1), False
    decided = _stream._default_tune_decided(track_id, track)
    if decided is not None:
        return decided + 1, False
    # An undecided probe's pick is what a bare play plays now — still
    # provisional while a probe goes on (the reply says so: ask again).
    pick = _stream.default_tune_known(track_id, track)
    if pick is not None:
        return pick + 1, _stream.default_probe_running(track_id)
    task = _DEFAULT_TUNE_LOOKUPS.get(track_id)
    if task is None or task.done():
        task = asyncio.ensure_future(_find_default_tune(track_id, track))
        _DEFAULT_TUNE_LOOKUPS[track_id] = task

        def _forget(t, tid=track_id):
            if _DEFAULT_TUNE_LOOKUPS.get(tid) is t:
                _DEFAULT_TUNE_LOOKUPS.pop(tid, None)
        task.add_done_callback(_forget)
    try:
        got = await asyncio.wait_for(asyncio.shield(task), _DEFAULT_TUNE_REPLY_S)
    except asyncio.TimeoutError:
        got = None
    except Exception:
        return None, False
    # Not decided yet: report the pick so far (if any) and keep the client
    # asking while the lookup or a probe still runs.
    if _stream._default_tune_decided(track_id, track) is not None:
        return _stream._default_tune_decided(track_id, track) + 1, False
    running = (not task.done()) or _stream.default_probe_running(track_id)
    if got is None:
        pick = _stream.default_tune_known(track_id, track)
        got = pick + 1 if pick is not None else None
    return got, running


async def _find_default_tune(track_id: str, track) -> "int | None":
    """The background half of ``_default_tune`` (1-based, or None).  Never
    raises; each step is bounded by ``_DEFAULT_TUNE_WAIT_S``."""
    from soniqboom.api import stream as _stream
    p = str(track.path or "")
    pin = None
    try:
        ext, uade_named = _stream._render_ident(p, track)
        if _stream._probe_family(ext, uade_named) is None and ext not in _stream._SID_EXTS:
            return 1                              # tracker / HVL: tune 1 plays
        local = bool(p) and "::" not in p and not is_remote_path(p)
        if local:
            path = Path(p)
        elif _stream.default_probe_running(track_id):
            got = await _stream.await_default_probe(track_id, _DEFAULT_TUNE_WAIT_S)
            return got + 1 if got is not None else None
        elif (("::" in p and not is_remote_path(p))
              or (is_remote_path(p) and _stream._remote_bytes_local(p))):
            # An archive member (extracted like a play extracts it) or a
            # remote file already in the local cache.
            path, ext, uade_named, pin = await asyncio.wait_for(
                _stream._resolve_play_source(track_id, track, lane="scan"),
                timeout=_DEFAULT_TUNE_WAIT_S)
        else:
            return None                       # not fetched here just for this
        fam = _stream._probe_family(ext, uade_named, path)
        if fam is None:
            return 1
        got = await asyncio.wait_for(
            _stream.ensure_default_tune(track_id, track, path, fam, background=True),
            timeout=_DEFAULT_TUNE_WAIT_S)
        return got + 1 if got is not None else None
    except Exception:
        return None
    finally:
        if pin:
            try:
                _stream._zip_unpin(pin)
            except Exception:
                pass


async def _default_track(track_id: str, track) -> int | None:
    """The 1-based start song of a multi-tune SID / SNDH (see /extended):
    the one the scan recorded, else read from a plain local file's header
    (SID: 18 bytes; SNDH: ``psgplay -i``) — the renderers read the same.
    None for other formats (their wires are plain tune numbers), single-tune
    files and sources that aren't local (the picker then assumes tune 1)."""
    if not (isinstance(track.subsongs, int) and track.subsongs > 1):
        return None
    from soniqboom.api import stream as _stream
    if not _stream._header_tuned(track):
        return None
    p = str(track.path or "")
    local = bool(p) and "::" not in p and not is_remote_path(p)
    rec = _stream._recorded_start_song(track)
    if rec is not None:
        return rec
    fam = str(track.format or "").split("/")[0].strip().upper()
    if fam == "SID":
        got = _stream._SID_START_SONG.get(track_id)
        if got is None and local:
            got = await _stream.sid_start_song(track_id, track, Path(p))
        return got
    if fam == "SNDH" and local:
        try:
            start, _times, count = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, _stream._sndh_info, Path(p)),
                timeout=10.0)
        except Exception:
            return None
        start = _stream.sid_wire_tune(0, start, count)
        _stream._persist_start_song(track_id, start, count)
        return start
    return None


# Format names (metadata.FORMAT_NAMES values) whose files libopenmpt can
# parse into a pattern grid.  AHX/HivelyTracker are uade/hvl2wav territory
# and SID/MIDI have no pattern grid — deliberately absent.
_PATTERN_FORMAT_NAMES = frozenset({
    "ProTracker", "ScreamTracker 3", "ScreamTracker 2", "FastTracker 2",
    "Impulse Tracker", "MultiTracker", "OctaMED", "Composer 669",
    "DigiBooster Pro", "UltraTracker", "Farandole", "ASYLUM/DMP",
    "General DigiMusic", "Imago Orpheus", "Oktalyzer", "SoundFX",
    "Grave Composer", "DSIK", "Face The Music",
    # (libopenmpt, also under other names)
    "Astroidea XMF", "Digital Symphony", "Digital Tracker", "X-Tracker", "DSMI Compact", "Software Visions",
    "Digitrakker", "Unreal Music", "Epic MegaGames MASI", "Galaxy Music System", "MO3",
    "OggMod", "OpenMPT MPTM", "Real Tracker", "STMIK", "Poly Tracker", "ProTracker IFF",
    "ChipTracker",
})


def _read_module_bytes(path_str: str) -> bytes | None:
    """Raw module bytes for a local / archive-virtual / remote / composite
    remote-archive path.  Thin alias over the shared canonical resolver
    (``core.source_bytes.read_source_bytes``) so the SID-bytes endpoint, the
    VU backfill, and the core services (hvsc_apply / repair / art_backfill)
    all share ONE ``::``-before-remote implementation.  Blocking — run in an
    executor.  Never raises; returns None on any miss."""
    from soniqboom.core.source_bytes import read_source_bytes
    return read_source_bytes(path_str)


# Extracted pattern payloads, LRU keyed by (track_id, mtime).  The row→time
# map costs one libopenmpt seek per row, which grows with order count
# (~3.7 s for an 82-order S3M) — re-opening the same track's info modal
# shouldn't re-pay it.  The mtime is part of the key so an in-place edit +
# rescan (same path → same track_id, new mtime) invalidates the entry
# instead of serving a stale grid; nothing else clears this cache.  Tiny
# (≤16 payloads).
_PATTERNS_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_PATTERNS_CACHE_MAX = 16
# Coalesce concurrent cache-misses for the SAME (track_id, mtime): the
# extraction is a multi-second libopenmpt seek, so a second request that lands
# mid-flight awaits the first computation instead of re-paying it.
_PATTERNS_INFLIGHT: "dict[tuple, asyncio.Future]" = {}


async def _read_module_bytes_async(path_str: str) -> bytes | None:
    """:func:`_read_module_bytes` off the loop — for a catalogue tune once the
    play's download it would join has started (``catalogue.wait_fetchable``)."""
    from soniqboom.core import catalogue
    await catalogue.wait_fetchable(path_str)
    return await asyncio.get_event_loop().run_in_executor(None, _read_module_bytes, path_str)


def _as_played(track_id: str) -> str:
    """The track a play of ``track_id`` plays: the library file an online
    collection's tune is (``stream._library_twin``), else itself — so its
    meters, patterns, SID bytes and waveform are that file's (the tune's own
    were never downloaded)."""
    from soniqboom.api.stream import _library_twin
    return _library_twin(track_id) or track_id


@router.get("/{track_id}/patterns")
async def get_patterns(track_id: str):
    """Return the tracker pattern grid, order list, row→time map, song
    message and initial tempo for a module — extracted in-process via
    libopenmpt (see ``core/tracker_patterns.py`` for the payload
    contract).  Drives the Track-Info "Patterns" and "Song message"
    sections.  Returns ``{"available": False}`` for non-tracker files,
    unreachable sources, or hosts without libopenmpt."""
    track_id = _as_played(track_id)
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    if (track.format or "") not in _PATTERN_FORMAT_NAMES:
        return {"id": track_id, "available": False, "channels": 0,
                "order": [], "patterns": []}
    cache_key = (track_id, getattr(track, "mtime", None))
    cached = _PATTERNS_CACHE.get(cache_key)
    if cached is not None:
        _PATTERNS_CACHE.move_to_end(cache_key)
        return cached
    # No await between the cache-miss above and this in-flight check, so the two
    # lookups are atomic under asyncio: a concurrent request either sees the
    # cache populated (owner fully done) or joins this future (owner still in
    # the executor) — never recomputes redundantly.
    inflight = _PATTERNS_INFLIGHT.get(cache_key)
    if inflight is not None:
        return await inflight
    loop = asyncio.get_event_loop()
    fut = loop.create_future()
    _PATTERNS_INFLIGHT[cache_key] = fut
    try:
        data = await _read_module_bytes_async(track.path)
        if not data:
            payload = {"id": track_id, "available": False, "channels": 0,
                       "order": [], "patterns": []}
        else:
            from soniqboom.core.tracker_patterns import extract_patterns
            payload = await loop.run_in_executor(None, extract_patterns, data)
            payload["id"] = track_id
            if payload.get("available"):
                _PATTERNS_CACHE[cache_key] = payload
                while len(_PATTERNS_CACHE) > _PATTERNS_CACHE_MAX:
                    _PATTERNS_CACHE.popitem(last=False)
        fut.set_result(payload)
    except Exception as exc:  # propagate to the owner AND any joined waiters
        fut.set_exception(exc)
    finally:
        # Pop and set_result happen with no await between them, so no coroutine
        # can observe a populated cache with a stale in-flight entry.
        _PATTERNS_INFLIGHT.pop(cache_key, None)
    return await fut


@router.get("/{track_id}/vu")
async def get_vu_sidecar(track_id: str, subsong: int | None = Query(None, ge=0, le=1024),
                         start: bool = Query(True), request: Request = None):
    """Return the binary VUMR sidecar for a rendered tracker module.

    ``start=false``: a miss never starts the Amiga per-voice pass (the
    player asks that way when a track loads, and starts the pass once it
    has played a few seconds).

    ``subsong`` (0-based wire index) selects the tune: a multi-subsong
    UADE/tracker file renders a distinct sidecar per tune, so the meters
    match the tune actually playing.  The frontend passes the current
    subsong when the playing track carries one (mirroring the ``?subsong=``
    it threads onto the stream URL); plain playback omits it → the tune a
    bare play renders (``stream.tune_index``).

    Tracker / chip-format renders produce a per-channel VU sidecar
    alongside the audio cache (see ``docs/vu-cache-format.md``).  The
    frontend fetches this once on track-load and drives the per-channel
    VU bars from it — random-access by frame index against
    ``audio.currentTime``.

    Lazy backfill
    -------------
    When the sidecar doesn't exist yet but the track IS a tracker
    format AND the source file is reachable, we run an in-process VU
    extraction pass on the source file directly.  Result is cached
    alongside the existing audio WAV.  This covers the "v1.3.0 just
    shipped, my 60 K-file library has audio caches but no .vu yet"
    case without forcing the user to wait for natural cache eviction.

    First-call latency: typically < 0.5 s for a sub-5-minute module
    (libopenmpt advances the mixer state at ~1500× real-time per the
    bench in core/openmpt_vu.py).  Cached on disk forever after — a
    given track's sidecar is generated once per (track, subsong)
    pair.

    Returns:
      * 200 ``application/octet-stream`` with the VUMR binary +
        immutable cache headers, when a sidecar exists or was
        just generated.
      * 204 (no body) when there are no meters for this track: it isn't
        a tracker format, the source file can't be reached, or
        libopenmpt isn't available on this host.  The frontend falls back to its FFT-spectrum
        visualiser with the honest label.  For an Amiga track whose
        meters can't come at all it carries ``X-VU-Unavailable``
        (``off``: the setting is off; ``unsupported``: this uade build
        can't dump voices; ``skipped``: this tune's pass ran without a
        result — longer than the pass allows, or uade failed on it), so
        the player stops asking.
      * 404 for an unknown track.
    """
    from fastapi.responses import Response
    from soniqboom.core.conversion_cache import (
        get_vu_sidecar_path, _cache_path,
    )

    track_id = _as_played(track_id)
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")

    from soniqboom.api import stream as _stream
    # The tune index renders (and their sidecars) are keyed by: the tune
    # asked for, or the one a bare play renders.
    subsong = _stream.tune_index(
        track_id, track,
        _stream.explicit_wire(subsong if isinstance(subsong, int) else None, request))
    # A C64 SID: its meter has 3 voices per SID chip — a sidecar with another
    # count is another render's (the mono one a 2SID / 3SID tune had before
    # 2.3.0) or a one-chip pass, never this tune's meter.
    _sid_voices = 3 * _stream.sid_chips(track) if _is_sid_format(track) else 0
    sidecar = get_vu_sidecar_path(
        track_id, subsong,
        uade_variant=_stream.uade_cache_variant(
            subsong, _stream._uade_base_known(track_id, track) or 0),
        sid_voices=_sid_voices)
    if sidecar is None and _sid_voices:
        # A SID whose pass ran without a result (or too long a tune): none is
        # coming — say so, the player stops asking.
        _sid_reason = _stream.sid_vu_unavailable_reason(track_id, subsong)
        if _sid_reason is not None:
            return _no_content({"X-VU-Unavailable": _sid_reason})
        if start is not False:
            # (the play started the pass; this covers one a wrong sidecar
            # blocked until it was just put aside — dedup'd while one runs)
            _stream.request_sid_vu(track, track_id, subsong)
    if sidecar is None:
        # Amiga (uade) meters come from a second full uade pass, started
        # only here — i.e. only when the web now-playing meter asks for the
        # track that is actually playing.  It runs in the background; this
        # request 404s and the player's poll picks the sidecar up later.
        from soniqboom.api import voices as _voices
        if start is not False:
            _stream.request_uade_vu(track_id, subsong)
            # libgme / AdLib meters: a pass over the cached render, started
            # the same way (``api/voices.py``).
            _voices.request_chip_vu(track_id, subsong)
        # Lazy-backfill path.  Only attempt for known tracker formats
        # (we don't want to spin up libopenmpt against a 10 GB FLAC).
        sidecar = await _try_backfill_vu_sidecar(track, track_id, subsong)

    if sidecar is None:
        # An Amiga track whose meters can't come (the setting is off, this
        # uade build can't dump voices, or this tune's pass already ran
        # without a result): say so, so the player stops polling.  Every
        # other miss — a pass pending or running, other formats — is a plain
        # 204 and the player's retry ladder keeps asking.  (204, not 404:
        # "no meters" is a state of the track, and reverse-proxy security
        # tools ban a client after a burst of 404s — GitHub #40.)
        reason = _stream.uade_vu_unavailable_reason()
        if reason is not None and (
                _stream.is_uade_routed(getattr(track, "path", "") or "", track)
                or _stream._ck(track_id, "uade", subsong=subsong) in _stream._UADE_VU_WANTED):
            return _no_content({"X-VU-Unavailable": reason})
        skipped = _stream.uade_vu_skipped_reason(track_id, subsong)
        if skipped is None:
            from soniqboom.api import voices as _voices
            skipped = _voices.chip_vu_skipped_reason(track_id, subsong)
        if skipped is not None:
            return _no_content({"X-VU-Unavailable": skipped})
        return _no_content()
    try:
        data = sidecar.read_bytes()
    except OSError:
        return _no_content()
    import hashlib
    etag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag":          etag,
            "X-VU-Version":  "1",
        },
    )


def _is_sid_format(track) -> bool:
    """True if *track* is a C64 SID (format primary name ``SID``) — the gate
    for both the raw-bytes and VU-upload endpoints.  Amiga SidMon ``*.sid``
    carries a uade format name, not ``SID``."""
    return (str(track.format or "").split("/")[0].strip() == "SID")


@router.get("/{track_id}/sid")
async def get_sid_bytes(track_id: str, _user=_Depends(_require_user)):
    """Serve the raw C64 SID container bytes for the client-side WASM VU worker.

    The worker (``frontend/js/vu-sid-worker.js``) renders the tune in-browser to
    produce the per-voice VU sidecar, offloading the server's 3-pass sidplayfp
    render.  This is the ONLY route that returns SID source bytes (normal
    playback always transcodes to WAV), so it is tightly gated: any signed-in
    user (read), SID-format tracks only, and a PSID/RSID magic re-check on the
    resolved bytes (415 for an Amiga SidMon ``*.sid``).  Bytes are immutable and
    tiny (a few KB) → a plain immutable-cached Response, no range needed."""
    track_id = _as_played(track_id)
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    if not _is_sid_format(track):
        raise HTTPException(415, "Not a C64 SID track")
    # Bound a mislabelled/replaced file BEFORE reading it all into RAM.  For a
    # plain local path we can stat cheaply; remote/zip sources fall through to
    # the post-read length check (those members are tiny + fetched anyway).
    _pstr = str(track.path)
    if "::" not in _pstr and not is_remote_path(_pstr):
        def _too_big() -> bool:                    # (a stat: off the loop)
            try:
                return Path(_pstr).stat().st_size > 1024 * 1024   # SIDs are < 64 KB
            except OSError:
                return False
        if await asyncio.to_thread(_too_big):
            raise HTTPException(415, "File too large to be a SID")
    loop = asyncio.get_event_loop()
    data = await _read_module_bytes_async(track.path)
    if not data:
        raise HTTPException(404, "SID source unreachable")
    if len(data) > 1024 * 1024:                 # remote/zip belt-and-braces
        raise HTTPException(415, "File too large to be a SID")
    if data[:4] not in (b"PSID", b"RSID"):
        raise HTTPException(415, "Not a C64 SID (missing PSID/RSID magic)")
    if len(data) >= 0x12:
        # The worker renders the tune each wire selects from this header; the
        # server's O(1) paths (render length / key, the upload gates) need the
        # same start song.
        from soniqboom.api import stream as _stream
        _count = int.from_bytes(data[0x0E:0x10], "big")
        if _count > 0 and _stream._recorded_start_song(track) is None:
            _start = _stream.sid_wire_tune(0, int.from_bytes(data[0x10:0x12], "big"),
                                           _count)
            _stream._note_sid_start_song(track_id, _start)
            _stream._persist_start_song(track_id, _start, _count)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


def _client_tune_mismatch(track_id: str, subsong: int, tune: "int | None") -> bool:
    """A browser-rendered SID for wire ``subsong`` > 0 must say which 1-based
    tune it rendered, and it must be the tune the server renders for that
    wire (``stream.sid_wire_tune`` with the start song the server knows —
    tune ``subsong + 1`` unless the file's default isn't tune 1).  A page
    still running the older worker — which read the wire index as the tune
    number — renders another tune and must never store it in this slot."""
    if subsong <= 0:
        return False
    from soniqboom.api import stream as _stream
    return tune != _stream.sid_wire_tune(
        subsong, _stream.sid_start_song_known(track_id, None))


@router.post("/{track_id}/vu")
async def upload_vu_sidecar(
    track_id: str,
    request: Request,
    subsong: int = Query(0, ge=0, le=1024),
    content_hash: str = Query(..., min_length=64, max_length=64),
    tune: int | None = Query(None, ge=1, le=1025),
    user=_Depends(_require_edit),
):
    """Persist a client-rendered VUMR sidecar into the shared SID cache slot.

    The browser worker computes the per-voice VU (offloading the server's
    sidplayfp render) and uploads it here; we drop it beside the cached SID WAV
    so the existing ``GET /vu`` serves it to every later play, any client.

    Trust model: the VU sidecar drives only the cosmetic per-voice meter, and
    the uploader is a ``require_edit`` user, so this is low-stakes.  The real
    containment (all reject BEFORE any write) is: (1) a 256 KB hard ceiling
    stream-read — no global body limit exists and a chunked upload has no
    Content-Length; (2) strict VUMR structural validation incl. exact length;
    (3) SID must be 3-channel; (4) the write target is SERVER-derived from the
    ``sid``-format cache slot (never a client-supplied path), so an upload can
    only land beside a genuine C64-SID render — 425 when that slot isn't cached
    yet (client retries).  ``content_hash`` is a transit-integrity check only
    (the same client computes body+hash, so it is NOT an anti-forgery gate).
    Idempotent + server-prefers: skip if a ``.vu`` already exists.  For a
    subsong > 0, ``tune`` must name the 1-based tune the browser rendered,
    the one the server renders for that wire — 409 otherwise (see
    ``_client_tune_mismatch``)."""
    import hashlib
    from soniqboom.core.openmpt_vu import (
        parse_and_validate_vumr, write_sidecar_bytes,
    )
    from soniqboom.core.conversion_cache import get_sid_wav_path_for_upload

    track_id = _as_played(track_id)
    if _client_tune_mismatch(track_id, subsong, tune):
        raise HTTPException(409, "client SID renderer is out of date — reload the page")

    # (1) size cap — a chunked upload carries no Content-Length, so the header
    # check alone is bypassable; stream-read with a HARD ceiling and abort the
    # instant we cross it, before the whole body is ever in memory.
    _MAX = 256 * 1024
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > _MAX:
        raise HTTPException(413, "VU sidecar too large")
    _buf = bytearray()
    async for _chunk in request.stream():
        _buf += _chunk
        if len(_buf) > _MAX:
            raise HTTPException(413, "VU sidecar too large")
    raw = bytes(_buf)

    # (2)+(3) structural validation.
    try:
        channels, _rate, _frames = parse_and_validate_vumr(raw)
    except ValueError as exc:
        raise HTTPException(422, f"invalid VUMR: {exc}")
    if channels != 3:
        raise HTTPException(422, "SID VU sidecar must have 3 channels")

    # (4) content-hash integrity.
    if hashlib.sha256(raw).hexdigest() != content_hash.lower():
        raise HTTPException(422, "content_hash mismatch")

    # track existence + SID gate (belt-and-braces; the slot scan also gates).
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    if not _is_sid_format(track):
        raise HTTPException(415, "Not a C64 SID track")
    # A tune for two or three SID chips: the server's meter shows every chip's
    # voices (6 / 9, ``sid_vu.voice_mutes``); the WASM core meters one chip.
    from soniqboom.api import stream as _stream
    if _stream.sid_chips(track) >= 2:
        raise HTTPException(409, "a multi-SID tune's meter is made on the server")

    # (5) SERVER-derived destination slot.
    wav_path = get_sid_wav_path_for_upload(track_id, subsong)
    if wav_path is None:
        raise HTTPException(425, "SID WAV not cached yet — retry")
    vu_path = wav_path.with_suffix(".vu")

    # Idempotent, server-wins: never overwrite an existing sidecar.
    if vu_path.exists():
        return Response(status_code=204)

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, write_sidecar_bytes, vu_path, raw)
    return Response(status_code=204)


# Bound concurrent client SID-WAV uploads (A2): each body is spooled to disk, but
# the semaphore + the Content-Length gate stop N concurrent ~50 MB uploads from
# hammering a low-power box's RAM / disk / CPU all at once.
_SID_UPLOAD_SEM = asyncio.Semaphore(2)


def _validate_sid_wav(header: bytes, total_len: int, expect_data_bytes: int) -> str | None:
    """Validate a client-rendered SID WAV from its 44-byte canonical header + the
    total streamed byte count (the body is spooled to disk, never held in RAM).
    Canonical RIFF/WAVE, mono / 44100 / 16-bit PCM, and a data chunk within ~1 s
    of the expected length (rejects a truncated WAV under a full-length key).
    The WASM worker writes exactly this canonical layout (vu-sid-worker.js
    buildWav), so a non-canonical upload is refused."""
    import struct
    if len(header) < 44:
        return "shorter than a WAV header"
    if header[0:4] != b"RIFF" or header[8:12] != b"WAVE":
        return "not a RIFF/WAVE"
    if header[12:16] != b"fmt ":
        return "no fmt chunk at offset 12"
    audio_format, channels, rate = struct.unpack("<HHI", header[20:28])
    bits = struct.unpack("<H", header[34:36])[0]
    if audio_format != 1:
        return "not PCM"
    if channels != 1:
        return f"not mono ({channels} channels)"
    if rate != 44100:
        return f"sample rate {rate} != 44100"
    if bits != 16:
        return f"{bits}-bit != 16-bit"
    if header[36:40] != b"data":
        return "no data chunk at offset 36"
    data_bytes = struct.unpack("<I", header[40:44])[0]
    if abs(data_bytes - expect_data_bytes) > 88200 + 4096:
        return f"data length {data_bytes} not within 1 s of expected {expect_data_bytes}"
    if total_len < 44 + data_bytes - 4096:
        return "body truncated (fewer bytes than the declared data chunk)"
    return None


@router.post("/{track_id}/sid-audio")
async def upload_sid_audio(
    track_id: str,
    request: Request,
    subsong: int = Query(0, ge=0, le=1024),
    duration: int = Query(..., ge=1, le=3600),
    wav_sha256: str = Query(..., min_length=64, max_length=64),
    tune: int | None = Query(None, ge=1, le=1025),
    engine: str | None = Query(None, max_length=32),
    user=_Depends(_require_admin),
):
    """Cache-warm: persist a CLIENT-rendered SID WAV into the exact conversion-
    cache slot the SERVER render would occupy, so every later play (any client,
    cast, offline, Subsonic) streams it via the normal cached-file path with
    ZERO ``sidplayfp`` render.  This is what lets a low-power box never re-render
    a SID once a capable browser has played it once.

    Companion to ``POST /vu`` (the VU sidecar upload); same trust tier and the
    same "reject BEFORE any write" containment:
      (1) ``_require_admin`` — the stored WAV is served verbatim to EVERY later
          consumer (anonymous stream, cast, offline SW, Subsonic), and SID PCM is
          non-deterministic so no hash can prove a client sent the real render;
          admin-only bounds that audio-injection capability to the operator.
          (Non-admin plays still get a warm cache via the server's own render.)
      (2) ``_is_sid_format`` gate → 415 (Amiga SidMon ``*.sid`` renders under uade).
      (3) ``target_dur`` is RE-DERIVED server-side, IDENTICAL to ``render_status``
          / the SID stream branch; a client ``duration`` that disagrees → 409, so
          the warmed slot always matches the key ``/stream`` later requests (a
          mismatch would be invisible — the server would simply re-render).
      (4) ``sid_warm_eligible()``: only when ALL SID fidelity settings are default,
          so the key carries no fidelity suffix AND the WASM render (which has no
          chip-model/filter/curve/digiboost setter) actually matches the server
          → 409 otherwise.  Blocks cross-chip-model cache poisoning.
      (5) streamed body with a HARD ceiling derived from ``target_dur``; WAV
          structural validation (mono/44100/16-bit, data length within ~1 s).
      (6) ``wav_sha256`` = transit-integrity only (the same client computes
          body+hash; NOT anti-forgery — SID PCM is non-deterministic so no hash
          can prove fidelity; the authenticated ADMIN user IS the trust boundary).
      (7) per-key lock + ``get_cached`` re-check → idempotent, server-wins skip.
      (8) subsong > 0: ``tune`` must name the rendered 1-based tune, the one
          the server renders for that wire → 409 otherwise
          (``_client_tune_mismatch``).
      (9) ``engine`` must name the browser engine whose render the slot's key
          holds (``conversion_cache.SID_BROWSER_ENGINE``) → 409 otherwise: a
          page still running an older engine (random power-on delay) never
          warms a slot its Mute / Solo mixes must line up with.
    """
    from soniqboom.core.conversion_cache import (
        _cache_key, get_cached, store_cached, _lock_for,
        get_conversion_cache_dir, sid_warm_eligible,
    )

    track_id = _as_played(track_id)
    from soniqboom.core.conversion_cache import SID_BROWSER_ENGINE
    if _client_tune_mismatch(track_id, subsong, tune) or engine != SID_BROWSER_ENGINE:
        raise HTTPException(409, "client SID renderer is out of date — reload the page")

    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    if not _is_sid_format(track):
        raise HTTPException(415, "Not a C64 SID track")

    # (3) RE-derive target_dur exactly like render_status / the SID stream branch.
    from soniqboom.api import stream as _stream
    target_dur = _stream._sid_target_seconds(track, subsong)
    if int(duration) != target_dur:
        raise HTTPException(409, f"duration mismatch — server target is {target_dur}s")

    # (4) fidelity gate — refuse warming a slot the WASM can't reproduce.
    if not sid_warm_eligible():
        raise HTTPException(409, "server SID fidelity is non-default — cannot cache-warm")
    # … nor a tune for two or three SID chips: the server renders it in stereo
    # (``stream.sid_stereo``), the WASM core in mono.
    if _stream.sid_stereo(track):
        raise HTTPException(409, "a multi-SID tune renders in stereo on the server "
                                 "— cannot cache-warm")

    # (5) Bound RAM + concurrency (A2): require Content-Length (reject chunked so
    # we can't be forced to buffer an unbounded body), cap the size, gate
    # concurrent uploads, and SPOOL the streamed body straight to a temp file so
    # the ~50 MB WAV never sits in RAM.  mono/44100/16-bit = 88200 bytes/s.
    _EXPECT = target_dur * 88200
    _MAX = min(_EXPECT + 2 * 88200 + 4096, 64 * 1024 * 1024)
    clen = request.headers.get("content-length")
    if not (clen and clen.isdigit()):
        raise HTTPException(411, "Content-Length required")
    if int(clen) > _MAX:
        raise HTTPException(413, "SID WAV too large")

    full_key = _cache_key(track_id, "sid", subsong, duration=target_dur)
    async with _SID_UPLOAD_SEM:
        import hashlib
        import tempfile
        cdir = get_conversion_cache_dir() / "sid"
        cdir.mkdir(parents=True, exist_ok=True)
        # (never ``*.wav`` there: the start would adopt it as a cache entry;
        # a ``.wav.upload`` a stop cut off is removed by the start)
        fd, tmp = tempfile.mkstemp(suffix=".wav.upload", dir=str(cdir))
        digest = hashlib.sha256()
        header = bytearray()
        total = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                async for _chunk in request.stream():
                    total += len(_chunk)
                    if total > _MAX:
                        raise HTTPException(413, "SID WAV too large")
                    digest.update(_chunk)
                    if len(header) < 44:
                        header += _chunk[: 44 - len(header)]
                    fh.write(_chunk)
            if digest.hexdigest() != wav_sha256.lower():
                raise HTTPException(422, "wav_sha256 mismatch")
            err = _validate_sid_wav(bytes(header), total, _EXPECT)
            if err:
                raise HTTPException(422, f"invalid SID WAV: {err}")
            # (7) per-key lock: idempotent, server-wins — the spooled temp file is
            # moved into the keyed slot, or dropped if a render beat us to it.
            async with _lock_for(full_key):
                if await get_cached(full_key) is not None:
                    return Response(status_code=204)      # already warmed — first-wins
                # A silent render is never cached, whoever rendered it (422;
                # the file is dropped).
                from soniqboom.core.conversion_cache import refuse_silent
                await refuse_silent(full_key, "sid", Path(tmp))
                await store_cached(full_key, "sid", Path(tmp))
                tmp = None                                # moved into the cache
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return Response(status_code=204)


def _vu_backfill_route(track) -> bool:
    """Does ``track`` play through libopenmpt, or as a ProTracker module
    ``core.prowizard`` converts a packed module to — the formats the lazy VU
    backfill reads (never a FLAC)?  The stream's own routing decides
    (``stream._render_ident`` against its tracker set: every libopenmpt
    format this host reads, by the record — a DefleMask ``.dmf``, a
    FamiTracker ``.ftm`` or a uade prefix-named ``mod.x`` is not one)."""
    from soniqboom.api import stream as _stream
    from soniqboom.core.metadata import PW_EXTS
    try:
        ext, uade_named = _stream._render_ident(getattr(track, "path", "") or "", track)
    except Exception:                                   # noqa: BLE001
        return False
    return not uade_named and (ext in _stream._TRACKER_EXTS or ext in PW_EXTS
                               or ext == _stream._SAWTEETH_ROUTE)


def _is_sawteeth(track) -> bool:
    from soniqboom.api import stream as _stream
    try:
        return _stream._render_ident(getattr(track, "path", "") or "", track)[0] \
            == _stream._SAWTEETH_ROUTE
    except Exception:                                   # noqa: BLE001
        return False


_SAWTEETH_VU_TIMEOUT_S = 60


def _sawteeth_vumr(src_bytes: bytes) -> "bytes | None":
    """The per-channel levels of the Sawteeth song ``src_bytes`` as
    sawteethrender writes them (``-i -v``, with the options its render uses —
    the same song length, so the meter follows the render), validated; None
    without sawteethrender or when it fails.  Blocking (a short subprocess
    in a temp folder of the render temp dir)."""
    import shutil
    import tempfile
    from soniqboom.core import forksafe, metadata as md, openmpt_vu, render_tmp
    binary = md._find_atari_binary("sawteethrender_path", "sawteethrender")
    if not binary:
        return None
    work = tempfile.mkdtemp(prefix="sbswvu", dir=str(render_tmp.tmp_dir()))
    try:
        song, vu = Path(work) / "s.st", Path(work) / "s.vu"
        song.write_bytes(src_bytes)
        r = forksafe.run([binary, "-i", "-v", str(vu), *md.sawteeth_render_args(), str(song)],
                         capture_output=True, timeout=_SAWTEETH_VU_TIMEOUT_S)
        if r.returncode != 0 or not vu.is_file():
            return None
        raw = vu.read_bytes()
        openmpt_vu.parse_and_validate_vumr(raw)
        return raw
    except Exception:                                   # noqa: BLE001
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _vu_backfill_dest(track_id: str, subsong: int) -> Path:
    """Where a backfilled sidecar goes: next to this subsong's cached tracker
    WAV (so eviction is uniform), else a sidecar-only slot keyed per subsong
    (``__novubackfill`` keeps it from colliding with a real render slot) in
    the same cache dir."""
    from soniqboom.core.conversion_cache import _cache_key, _cache_path, _meta, _state_lock
    want = _cache_key(track_id, "tracker", subsong)
    with _state_lock:
        for cache_key, entry in _meta.items():
            # Exact match (not startswith) so subsong 3's backfill doesn't land
            # on subsong 0's WAV.
            if cache_key == want and entry.get("format_type") == "tracker":
                return Path(entry["path"]).with_suffix(".vu")
    return _cache_path(f"{track_id}__sub{subsong}__novubackfill", "tracker").with_suffix(".vu")


async def _try_backfill_vu_sidecar(track, track_id: str, subsong: int = 0):
    """One-shot VU extraction against a track's source file.

    ``subsong`` (0-based wire index) selects the tune to render so a
    multi-subsong module backfills the meters for the tune being played,
    not always tune 0.  Written to a per-subsong slot so tune 0's and
    tune 3's backfills never overwrite each other.

    Returns the path to the freshly-written sidecar, or None if any
    step fails.  Side effect: writes the sidecar next to the cached
    audio WAV when one exists, else next to the source file under a
    pre-determined conversion-cache path.
    """
    import os
    from pathlib import Path
    from soniqboom.core import openmpt_vu
    from soniqboom.core.conversion_cache import _cache_path

    log = logging.getLogger(__name__)
    sawteeth = _is_sawteeth(track)              # (sawteethrender writes its levels)
    if not sawteeth and not openmpt_vu.is_available():
        log.debug("VU backfill skipped — libopenmpt unavailable")
        return None
    # (``_render_ident`` reads an archive member's own name —
    # ``foo.zip::inner.xm`` — and the record's format.)
    if not _vu_backfill_route(track):
        log.debug("VU backfill skipped — %s doesn't play through libopenmpt", track.path)
        return None
    # Resolve raw module bytes via the shared resolver, the SAME helper the
    # SID-bytes endpoint uses.  It partitions the ``::`` archive tail FIRST,
    # so a composite remote-archive path (``ftp://…foo.zip::inner.mod``)
    # fetches the OUTER ``.zip`` into the local remote-cache — a cache HIT
    # returns the copy playback already downloaded, no re-fetch — and THEN
    # extracts the member before handing bytes to libopenmpt.
    #
    # The previous hand-rolled block here checked ``startswith("ftp://")``
    # BEFORE the ``"::" in path`` case, so a remote-zip module never reached
    # the archive extractor: it fed either a bogus ``…zip::member`` remote path
    # (fetch fails) or the raw ZIP container (unparseable) to libopenmpt →
    # None → 404 → FFT fallback.  ``subsong`` is intentionally NOT applied here;
    # the bytes are subsong-agnostic and the tune is selected downstream in
    # ``extract_vu``.
    path_str = track.path
    src_bytes = await _read_module_bytes_async(path_str)
    if not src_bytes:
        log.debug("VU backfill found no bytes for %s", path_str)
        return None
    if sawteeth:
        raw = await asyncio.to_thread(_sawteeth_vumr, src_bytes)
        if raw is None:
            log.debug("VU backfill: no Sawteeth levels for %s", path_str)
            return None
        candidate = _vu_backfill_dest(track_id, subsong)
        try:
            await asyncio.to_thread(openmpt_vu.write_sidecar_bytes, candidate, raw)
        except Exception:                                   # noqa: BLE001
            log.warning("VU backfill write failed for %s", track_id, exc_info=True)
            return None
        return candidate
    if src_bytes[:4] == b"DSM\x10":
        # An early DSIK module: milkyrender plays it, libopenmpt can't read it.
        log.debug("VU backfill skipped — early DSIK module %s", path_str)
        return None
    from soniqboom.core.metadata import PW_EXTS
    if Path(path_str.split("::")[-1]).suffix.lower() in PW_EXTS:
        # A packed module: the meters of the ProTracker module it is
        # converted to and played as (``stream._render_xmp``).
        from soniqboom.core import prowizard
        try:
            src_bytes = (prowizard.convert(src_bytes)
                         if prowizard.identify(src_bytes) else b"")
        except ValueError:
            src_bytes = b""
        if not src_bytes:
            log.debug("VU backfill: %s isn't a packed module this server converts", path_str)
            return None

    loop = asyncio.get_event_loop()
    # extract_vu takes -1 = "libopenmpt default subsong" (what _render_tracker
    # uses for subsong 0 — it only passes --subsong for N>0), and an explicit
    # index for N>0.  Mirror that so the backfilled sidecar matches the streamed
    # render's sidecar frame-for-frame.
    vu_subsong = subsong if subsong > 0 else -1
    result = await loop.run_in_executor(
        None, lambda: openmpt_vu.extract_vu(src_bytes, subsong=vu_subsong),
    )
    if result is None:
        log.warning("VU backfill: extract_vu returned None for %s", path_str)
        return None
    if result.frames == 0:
        log.warning("VU backfill: 0 frames for %s", path_str)
        return None

    try:
        candidate = _vu_backfill_dest(track_id, subsong)
        await loop.run_in_executor(
            None, openmpt_vu.write_sidecar, candidate, result,
        )
        log.info(
            "VU sidecar backfilled for %s: %d ch × %d frames @ %d Hz → %s",
            track_id, result.channels, result.frames, result.sample_rate, candidate,
        )
        return candidate
    except Exception:
        log.warning("VU backfill write failed for %s", track_id, exc_info=True)
        return None


@router.get("/{track_id}/chapters")
async def get_chapters(track_id: str):
    """Return chapter markers for podcasts / audiobooks / long tracks.

    Reads MP4 ``chpl`` atoms and ID3 ``CHAP`` frames from the file.
    Empty list if the file has no chapters."""
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    path_str = track.path
    if is_remote_path(path_str):
        # Remote / WebDAV path — only check the locally cached copy.
        from soniqboom.core.filesource import parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        path = get_cache().get_cached(scan_root, remote_path) if remote_path else None
    else:
        path = Path(path_str)
    if not path:
        return {"id": track_id, "chapters": []}
    from soniqboom.core.chapters import extract_chapters
    loop = asyncio.get_event_loop()
    _present, chapters = await loop.run_in_executor(None, _if_present, path, extract_chapters, [])
    return {"id": track_id, "chapters": chapters}


# ── Online lyrics providers (responsiveness-ordered fallback chain) ──────────
# LRCLib is the richer source (synced + fuzzy + duration-gated); lyrics.ovh is
# the fallback (plain-only, exact artist+title, no key).  Both are probed at
# startup — and lazily re-probed — and the FASTER one is tried FIRST, so when
# LRCLib is degraded (it 502'd during testing) the quicker source answers
# without the user waiting on the slow one.  Every result still passes the same
# confidence gate downstream, so the order changes only latency, never which
# lyrics get attached.
_LYRICS_OVH_TIMEOUT_S = 8.0
_PROBE_TIMEOUT_S = 5.0
_PROBE_INTERVAL_S = float(os.environ.get("SONIQBOOM_LYRICS_PROBE_INTERVAL_S", "1800"))  # 30 min


async def _provider_lrclib(client, artist, title, album, duration):
    """LRCLib: exact ``/api/get`` first, then the duration-gated fuzzy
    ``/api/search``.  Each call is guarded so a slow/failed exact still lets the
    fuzzy run.  Returns the lyrics payload; ``_MISS`` when both lookups
    answered cleanly (200 / 404) without a match; None when either failed
    (network error, timeout, 5xx, 429) → the resolver tries the next provider
    and the miss is not remembered."""
    log = logging.getLogger(__name__)
    clean = True
    try:
        params = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration:
            params["duration"] = str(int(duration))
        resp = await client.get("https://lrclib.net/api/get", params=params,
                                timeout=_LRCLIB_GET_TIMEOUT_S)
        if resp.status_code == 200:
            hit = _lrclib_lyrics_payload(resp.json())
            if hit:
                return hit
        elif resp.status_code != 404:
            clean = False
    except Exception:
        clean = False
        log.debug("LRCLib exact lookup failed", exc_info=True)
    try:
        resp = await client.get(
            "https://lrclib.net/api/search",
            params={"artist_name": artist, "track_name": _strip_release_qualifiers(title)},
            timeout=_LRCLIB_SEARCH_TIMEOUT_S,
        )
        if resp.status_code == 200:
            cand = _lrclib_best_match(resp.json(), artist, title, duration)
            if cand:
                hit = _lrclib_lyrics_payload(cand)
                if hit:
                    return hit
        elif resp.status_code != 404:
            clean = False
    except Exception:
        clean = False
        log.debug("LRCLib fuzzy lookup failed", exc_info=True)
    return _MISS if clean else None


async def _provider_lyrics_ovh(client, artist, title, album, duration):
    """lyrics.ovh: one exact ``/v1/{artist}/{title}`` lookup (plain only, no
    key).  Uses the primary artist (feat.-clause dropped) + de-noised title so a
    store-tagged "(Remastered)" / "feat. X" still matches its canonical entry."""
    a = _FEAT_RE.sub("", artist).strip()
    t = _strip_release_qualifiers(title)
    if not a or not t:
        return _MISS
    url = (
        "https://api.lyrics.ovh/v1/"
        f"{urllib.parse.quote(a, safe='')}/{urllib.parse.quote(t, safe='')}"
    )
    resp = await client.get(url, timeout=_LYRICS_OVH_TIMEOUT_S)
    if resp.status_code == 200:
        ly = ((resp.json() or {}).get("lyrics") or "").strip()
        if ly:
            return {"lyrics": ly, "synced": False, "source": "lyrics.ovh"}
        return _MISS
    return _MISS if resp.status_code == 404 else None


# name, provider fn, and a representative "is it up + how fast" probe URL.
_LYRICS_PROVIDERS = [
    {"name": "LRCLib", "fn": _provider_lrclib,
     "probe": "https://lrclib.net/api/get?artist_name=Coldplay&track_name=Yellow"},
    {"name": "lyrics.ovh", "fn": _provider_lyrics_ovh,
     "probe": "https://api.lyrics.ovh/v1/Coldplay/Yellow"},
]
_lyrics_order = list(range(len(_LYRICS_PROVIDERS)))   # provider indices, primary first
_last_probe_ts = 0.0
_probe_in_flight = False


async def probe_lyrics_providers() -> None:
    """Measure each provider's response latency and rank them fastest-first, so
    the faster source is tried first.  A provider that errors/times out sorts
    LAST (used only as a fallback).  Run on the first lookup and lazily re-run
    every ``_PROBE_INTERVAL_S`` — provider health drifts (LRCLib was fast, then
    5–13 s within a day).  Offline mode (``netpolicy``): nothing is probed."""
    global _lyrics_order, _last_probe_ts, _probe_in_flight
    from soniqboom.core import netpolicy
    if netpolicy.blocked():
        return
    _probe_in_flight = True
    _last_probe_ts = time.monotonic()
    client = _get_lrclib_client()
    log = logging.getLogger(__name__)

    async def _latency(url: str) -> float:
        t = time.monotonic()
        try:
            await client.get(url, timeout=_PROBE_TIMEOUT_S)
            return time.monotonic() - t          # any HTTP response = "up"
        except Exception:
            return float("inf")                  # down → sort last

    try:
        lats = await asyncio.gather(*(_latency(p["probe"]) for p in _LYRICS_PROVIDERS))
        _lyrics_order = sorted(range(len(_LYRICS_PROVIDERS)), key=lambda i: lats[i])
        log.info(
            "Lyrics providers ranked by responsiveness: %s",
            ", ".join(
                f"{_LYRICS_PROVIDERS[i]['name']}="
                + ("down" if lats[i] == float("inf") else f"{lats[i]:.2f}s")
                for i in _lyrics_order
            ),
        )
    except Exception:
        log.debug("lyrics provider probe failed", exc_info=True)
    finally:
        _probe_in_flight = False


async def _resolve_online_lyrics(artist, title, album, duration):
    """Try the online providers fastest-first; return ``(hit, clean)`` — the
    first confident hit (or None), and whether EVERY provider answered with a
    clean "not found" (only then is a miss worth remembering).
    Kicks a non-blocking background (re-)probe when there is no ranking yet
    or it is stale.  Offline mode (``netpolicy``): no provider is asked, and
    the miss is not clean (not remembered)."""
    from soniqboom.core import netpolicy
    if netpolicy.blocked():
        return None, False
    if not _probe_in_flight and (_last_probe_ts == 0.0
                                 or (time.monotonic() - _last_probe_ts) > _PROBE_INTERVAL_S):
        asyncio.create_task(probe_lyrics_providers())
    client = _get_lrclib_client()
    log = logging.getLogger(__name__)
    clean = True
    for i in list(_lyrics_order):
        prov = _LYRICS_PROVIDERS[i]
        try:
            hit = await prov["fn"](client, artist, title, album, duration)
            if hit is _MISS:
                continue
            if hit:
                return hit, False
            clean = False
        except Exception:
            clean = False
            log.debug("lyrics provider %s failed", prov["name"], exc_info=True)
    return None, clean


# ── Tags (the Track Info "Tags" tab) ──────────────────────────────────────────

# Read tags per (track, size, mtime) — a tag edit or a new file reads again.
_tags_cache: "dict[tuple, dict]" = {}
_TAGS_CACHE_MAX = 256


def _forget_tags(track_id: str) -> None:
    for k in [k for k in _tags_cache if k[0] == track_id]:
        _tags_cache.pop(k, None)


def _is_catalogue(p: str) -> bool:
    try:
        from soniqboom.core import catalogue
        return catalogue.is_catalogue_path(p)
    except Exception:                      # noqa: BLE001
        return False


_TAG_TAIL = 64 * 1024        # an MP3's end: APEv2 + ID3v1 (mp3gain, old taggers)


def _share_tag_window(source, rel: str, ext: str, size: int) -> "bytes | None":
    """The tag bytes of share file ``rel`` (``core/tag_window.tag_window``);
    for an MP3 also its last ``_TAG_TAIL`` bytes, appended, so an APEv2 /
    ID3v1 tag at the end is read too.  Blocking."""
    from soniqboom.core.tag_window import tag_window
    win = tag_window(source, rel, ext, size)
    if win and ext == ".mp3" and size > len(win):
        n = min(_TAG_TAIL, size - len(win))
        win += source.read_at(rel, size - n, n, lane="scan")
    return win


def _tags_of_window(data: bytes, ext: str) -> dict:
    """``tag_dump.read_tags`` of a tag window — a compact file of the same
    format, written to a temp file for mutagen (removed in every case)."""
    import tempfile
    from soniqboom.core.tag_dump import read_tags
    fd, name = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return read_tags(name)
    finally:
        Path(name).unlink(missing_ok=True)


@router.get("/{track_id}/tags")
async def get_track_tags(track_id: str, peek: bool = False):
    """Every tag of the track's file (``core/tag_dump.py``):
    ``{"formats": [...], "tags": [{"key", "name", "value"}], "from": ...}``.

    A local file is read where it is; a network-share file from its cached
    copy, else from just its tag bytes (MP3 / FLAC / MP4 on a share with range
    reads, ``core/tag_window.py``), else from the whole file, fetched into the
    share cache.  An archive member is extracted; an online collection's file
    is read only from a copy already fetched (else ``"not_fetched": true``).
    ``peek``: never fetch or extract a whole file — the reply is then
    ``{"tags": null, "needs_fetch": true}`` (the Tags tab stays and reads on
    open).  Replies with tags are kept per (track, size, mtime)."""
    from soniqboom.core.tag_dump import read_tags
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    key = (track_id, getattr(track, "file_size", None), getattr(track, "mtime", None))
    hit = _tags_cache.get(key)
    if hit is not None:
        return hit
    path_str = track.path or ""
    ext = Path(path_str.split("::")[-1]).suffix.lower()
    loop = asyncio.get_running_loop()
    result = None
    src = "file"
    # An online collection's file (also a member of one of its packages): only
    # a copy already fetched by a play / prewarm — never fetched for its tags.
    if _is_catalogue(path_str):
        cached = await loop.run_in_executor(None, _catalogue_copy, path_str)
        if cached is None:
            return {"formats": [], "tags": None, "not_fetched": True}
        result = await loop.run_in_executor(None, read_tags, cached)
        src = "cached copy"
    # An archive member before a share file: "ftp://…/a.zip::x.mp3" is a member.
    elif "::" in path_str:
        if peek:
            return {"formats": [], "tags": None, "needs_fetch": True}
        local = await _resolve_zip_member_to_local(path_str)
        if local is None:
            raise HTTPException(404, "The file can't be read")
        try:
            result = await loop.run_in_executor(None, read_tags, local)
        finally:
            local.unlink(missing_ok=True)
        src = "archive"
    elif is_remote_path(path_str):
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        from soniqboom.core.tag_window import supports_ranges
        scan_root, rel = parse_remote_path(path_str)
        if not rel:
            raise HTTPException(404, "The file can't be read")
        size = int(getattr(track, "file_size", 0) or 0)
        ident = (size, getattr(track, "mtime", None)) if size else None
        # (a copy of another version of the file is dropped, not read)
        cached = await loop.run_in_executor(
            None, lambda: get_cache().get_cached(scan_root, rel, ident=ident))
        if cached is not None:
            result = await loop.run_in_executor(None, read_tags, cached)
            src = "cached copy"
        else:
            source = get_source(scan_root)
            if source is None:
                raise HTTPException(503, "The share is not reachable")
            if supports_ranges(source):
                try:
                    win = await loop.run_in_executor(
                        None, lambda: _share_tag_window(source, rel, ext, size))
                except Exception:          # noqa: BLE001 — fall back to the whole file
                    win = None
                if win:
                    got = await loop.run_in_executor(None, _tags_of_window, win, ext)
                    # No tags in the tag bytes is not believed (a layout the
                    # window doesn't know): the whole file answers that.
                    if got["tags"]:
                        result = got
                        src = "tag header"
                        if ext == ".flac":
                            result = {**got, "note": "Pictures and a cue sheet are not "
                                                     "listed for a file read from its tag "
                                                     "header."}
            if result is None:
                if peek:
                    return {"formats": [], "tags": None, "needs_fetch": True}
                try:
                    local = await loop.run_in_executor(
                        None, lambda: get_cache().fetch(scan_root, rel, source, ident=ident))
                except Exception as exc:   # noqa: BLE001
                    logging.getLogger(__name__).warning(
                        "Tags of %s: reading it from the share failed (%s)", path_str, exc)
                    raise HTTPException(503, "The file could not be read from the share")
                result = await loop.run_in_executor(None, read_tags, local)
                src = "share"
    else:
        present, result = await loop.run_in_executor(None, _if_present, Path(path_str), read_tags)
        if not present:
            raise HTTPException(404, "The file is not there")
    result = {**result, "from": src}
    if len(_tags_cache) >= _TAGS_CACHE_MAX:
        _tags_cache.pop(next(iter(_tags_cache)))
    _tags_cache[key] = result
    return result


@router.get("/{track_id}/lyrics")
async def get_lyrics(track_id: str, user=_Depends(_current_user)):
    """Return lyrics: embedded tags first, then the online providers
    (LRCLib + lyrics.ovh) tried fastest-first (see ``probe_lyrics_providers``).
    The web player's lookup: lyrics found online may be written into the file
    (the ``lyrics_writeback`` setting, ``_maybe_writeback_lyrics``) — only for
    a user with tag-editing rights (``require_edit``'s roles); a read-only
    user gets the lyrics and no file is written."""
    return await resolve_lyrics(track_id, writeback=_has_edit_role(user))


async def resolve_lyrics(track_id: str, *, writeback: bool) -> dict:
    """The lyrics lookup behind ``get_lyrics``.  ``writeback`` False (the
    Subsonic endpoints) never writes a tag into a file, whatever the
    ``lyrics_writeback`` setting says — a client syncing a whole library
    would otherwise rewrite thousands of files; its online result is cached
    and offered to the write-back step by the next web lookup instead
    (``_lyrics_wb_pending``).  So is an online result fetched while the
    setting is off: switched on later, the next web lookup offers it."""
    # 0. Serve a previously-resolved result instantly (and independently of
    # LRCLib's current health) — see ``_lyrics_cache``.
    cached = _lyrics_cache.get(track_id)
    if cached is not None:
        if writeback and track_id in _lyrics_wb_pending and await _writeback_on():
            if track_id in _lyrics_wb_pending:       # (another lookup may have taken it)
                _lyrics_wb_pending.discard(track_id)
                track = await get_track(track_id)
                if track:
                    await _maybe_writeback_lyrics(track, cached["lyrics"])
        return cached
    if _lyrics_miss.get(track_id, 0.0) > time.monotonic():
        return {"lyrics": None, "synced": False, "source": None}

    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")

    # 1. Try embedded lyrics (sync-safe via executor)
    loop = asyncio.get_event_loop()
    path_str = track.path
    # For remote tracks, try the locally cached copy
    if is_remote_path(path_str):
        from soniqboom.core.filesource import parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        path = get_cache().get_cached(scan_root, remote_path) if remote_path else None
    else:
        path = Path(path_str)
    embedded = None
    if path:
        present, embedded = await loop.run_in_executor(None, _if_present, path, extract_lyrics)
        if not present:
            path = None
    if embedded:
        # Detect LRC synced format: lines starting with [mm:ss.xx]
        import re
        is_synced = bool(re.search(r'^\[\d{1,2}:\d{2}[.\:]\d{2,3}\]', embedded, re.MULTILINE))
        return _remember_lyrics(track_id, {"lyrics": embedded, "synced": is_synced, "source": "Embedded tags"})

    # Chip / tracker / Amiga formats: an online "artist + title" lookup for a
    # tune only ever misses (~1 s per call, spent sending tune titles to third
    # parties) — same rule as the Subsonic path.  Standard MIDI keeps the online
    # chain (karaoke files); game MIDI doesn't.  Every format keeps the
    # embedded-tag read above.
    from soniqboom.core.retro import lyrics_lookup_ok
    fmt = getattr(track, "format", None)
    if not lyrics_lookup_ok(fmt, getattr(track, "genre", None)):
        if path is not None:
            # The file's own tags were readable and hold none: remember the
            # miss (a remote file not in the local cache yet might still
            # carry tags, so that case is not remembered).
            _remember_lyrics_miss(track_id)
        return {"lyrics": None, "synced": False, "source": None}

    # 2. Online fallback chain — LRCLib + lyrics.ovh, tried fastest-first.  Each
    # provider applies the same confidence gate, so the ranking only affects
    # latency (and, when the faster source is lyrics.ovh, plain-vs-synced).
    artist = track.artist or track.album_artist or ""
    title  = track.title or ""
    album  = track.album or ""
    if not (artist and title):
        return {"lyrics": None, "source": None}

    online, clean = await _resolve_online_lyrics(artist, title, album, track.duration)
    if online:
        wrote = writeback and await _writeback_on()
        if wrote:
            await _maybe_writeback_lyrics(track, online["lyrics"])
        result = _remember_lyrics(track_id, online)
        if not wrote and _lyrics_cache.get(track_id) is result:
            _lyrics_wb_pending.add(track_id)
        return result
    if clean and path is not None:
        # Only a full answer is remembered: every provider said "not found"
        # AND the file's own tags were readable (a remote track whose file
        # isn't in the local cache yet may still carry embedded lyrics).
        _remember_lyrics_miss(track_id)

    return {"lyrics": None, "synced": False, "source": None}


def _sid_target_duration(track, subsong: int = 0) -> int:
    """Per-tune SID render length — the stream path's own
    (``stream._sid_target_seconds``): the HVSC length of the tune the wire
    plays, then the stored duration, then the global default; clamp 5..3600.

    The waveform MUST use this same value (and the same cache key) as the
    audio render — otherwise it renders the SID at ``sid_default_duration``
    (e.g. 300 s) while the tune is ~54 s, producing 54 s of audio + 246 s
    of trailing silence.  The 200 waveform bars then spread across 300 s,
    so the real signal lands in only the leftmost ~18 % of the seek bar.
    """
    from soniqboom.api import stream as _stream
    return _stream._sid_target_seconds(track, subsong)


_WAVEFORM_PENDING = object()      # "the audio isn't rendered yet — ask again"

# The waveform of a render still being written (``?partial=1``): as many
# points as a finished one, those not rendered yet None.  Per render, what was
# read so far is kept, so each ask reads only the bytes written since.
_PARTIAL_POINTS = 200
_PARTIAL_READ = 8 * 1024 * 1024
_PARTIAL_STATE: "OrderedDict[str, dict]" = OrderedDict()
_PARTIAL_STATE_MAX = 8
_PARTIAL_LOCK = threading.Lock()


def _wav_data_offset(head: bytes) -> "int | None":
    """Where a WAV's samples start (after its ``data`` chunk header) — a
    growing render's header may state any size, so the chunks are walked."""
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    i = 12
    while i + 8 <= len(head):
        cid, size = head[i:i + 4], int.from_bytes(head[i + 4:i + 8], "little")
        if cid == b"data":
            return i + 8
        if size >= len(head):
            return None
        i += 8 + size + (size & 1)
    return None


def _pcm_peak(buf, bits: int, float_: bool) -> float:
    """Largest |sample| of little-endian PCM ``buf`` (every channel), full
    scale 1.0 — C-level ``max``/``min`` over a view, never a Python loop per
    sample (numpy is not a dependency)."""
    import sys
    if bits == 24:                               # its top 16 bits are enough
        n = len(buf) // 3
        hi = bytearray(n * 2)
        hi[0::2] = buf[1:n * 3:3]
        hi[1::2] = buf[2:n * 3:3]
        buf, bits = hi, 16
    code, scale = (("f", 1.0) if float_ and bits == 32 else
                   ("h", 32768.0) if bits == 16 else
                   ("i", 2147483648.0) if bits == 32 else (None, 0))
    if code is None or not buf:
        return 0.0
    if sys.byteorder == "little":
        s = memoryview(buf).cast(code)
    else:
        import array
        s = array.array(code)
        s.frombytes(bytes(buf))
        s.byteswap()
    if not len(s):
        return 0.0
    return float(max(max(s), -min(s))) / scale


def _partial_peaks(g: dict) -> "tuple[list | None, float]":
    """``(points, progress)`` of growing render ``g`` (``stream.growing_render``):
    each point's largest sample over its stretch of the whole render, None
    where nothing is written yet, scaled to the loudest point so far;
    ``progress`` 0..1 — no point drawn while its header isn't written yet.
    ``(None, 0.0)`` when the file can't be read (it was just moved into the
    cache: the next ask finds it there).  Blocking (file reads): run it in a
    worker."""
    ch, bits, fl = int(g["channels"]), int(g["bits"]), bool(g["float"])
    fb = ch * bits // 8
    total = int(g["total_frames"])
    if fb <= 0 or total <= 0 or bits not in (16, 24, 32):
        return None, 0.0
    sk = f"{g['key']}|{g['path']}|{total}"
    with _PARTIAL_LOCK:
        st = _PARTIAL_STATE.get(sk)
        if st is None:
            st = {"off": None, "frames": 0, "peaks": [None] * _PARTIAL_POINTS,
                  "lock": threading.Lock()}
            _PARTIAL_STATE[sk] = st
            while len(_PARTIAL_STATE) > _PARTIAL_STATE_MAX:
                _PARTIAL_STATE.popitem(last=False)
        _PARTIAL_STATE.move_to_end(sk)
    P = _PARTIAL_POINTS
    with st["lock"]:
        try:
            with open(g["path"], "rb") as f:
                if st["off"] is None:
                    head = f.read(4096)
                    off = _wav_data_offset(head)
                    if off is None:
                        # (a render that has just begun: its header isn't
                        # written yet — nothing drawn, asked again)
                        return ([None] * P, 0.0) if len(head) < 4096 else (None, 0.0)
                    st["off"] = off
                size = os.fstat(f.fileno()).st_size
                avail = min(total, max(0, (size - st["off"]) // fb))
                while st["frames"] < avail:
                    a = st["frames"]
                    b = min(avail, a + max(1, _PARTIAL_READ // fb))
                    f.seek(st["off"] + a * fb)
                    data = f.read((b - a) * fb)
                    b = a + len(data) // fb
                    if b <= a:
                        break
                    peaks = st["peaks"]
                    for p in range(a * P // total, min(P - 1, (b - 1) * P // total) + 1):
                        lo = max(a, -(-p * total // P))
                        hi = min(b, -(-(p + 1) * total // P))
                        if hi <= lo:
                            continue
                        v = _pcm_peak(memoryview(data)[(lo - a) * fb:(hi - a) * fb], bits, fl)
                        if peaks[p] is None or v > peaks[p]:
                            peaks[p] = v
                    st["frames"] = b
        except OSError:
            return None, 0.0
        top = max((v for v in st["peaks"] if v is not None), default=0.0)
        pts = [None if v is None else (v / top if top > 0 else 0.0) for v in st["peaks"]]
        return pts, st["frames"] / total
def _source_unreachable(path_str: str) -> bool:
    """True when a track's source can't be reached right now: its network
    share isn't connected, or its local scan root is marked ``unavailable``
    (an ejected drive / dropped mount).  Registry and stored state only —
    never touches the filesystem, so a stalled mount can't block the loop."""
    try:
        outer = (path_str or "").split("::", 1)[0]
        if is_remote_path(outer):
            from soniqboom.core.filesource import get_source, parse_remote_path
            scan_root, _rp = parse_remote_path(path_str)
            return bool(scan_root) and get_source(scan_root) is None
        from soniqboom.core.store import get_store
        best = None
        for sd in get_store().list_scan_dirs():
            p = sd.get("path") or ""
            if p and (outer == p or outer.startswith(p.rstrip("/") + "/")):
                if best is None or len(p) > len(best.get("path") or ""):
                    best = sd
        return best is not None and best.get("status") == "unavailable"
    except Exception:
        return False


async def _waveform_from_conversion_cache(track_id: str, path_str: str, ext: str,
                                          *, sid_duration: int | None = None,
                                          sid_variant: str | None = None,
                                          dreamcast: bool = False,
                                          subsong: int = 0,
                                          uade_base: int = 0,
                                          uade_named: bool = False,
                                          appear_wait: float = 5.0,
                                          finish_wait: float = 120.0,
                                          partial_ok: bool = False):
    """WAV path of a rendered format's cached render, for the waveform.

    NEVER starts a render.  The waveform request is fired just before the
    audio request and is aborted on every track change; when it owned the
    shared render, an abort or a differently-prepared source (an archive
    member without its Amiga name / companion files) failed the render the
    audio request was waiting on — the "first play fails, retry works" bug.
    Now it only ATTACHES: cached → path; a render in flight → wait for it;
    nothing yet → wait ``appear_wait`` s for playback to start one, else
    return ``_WAVEFORM_PENDING`` (the client asks again later).  A track whose
    source is offline can't render at all, so that case returns None at once
    (no pending, no 5 s hold).  Progressive SID streams count as renders in
    flight: the waveform is ready the moment the finished render is cached.

    ``sid_duration`` (SID only) MUST match the stream path's per-tune length
    so the waveform reads the already-rendered stream WAV, and
    ``sid_variant`` its key variant ("st": a 2SID / 3SID tune's stereo
    render — ``stream._sid_key_variant``).  ``subsong`` picks
    that tune's render (the stream path keys every tune separately);
    ``uade_base`` is an Amiga module's subsong base, part of its key;
    ``uade_named`` is ``stream._render_ident``'s verdict (a verified Amiga
    module with a tracker extension renders through uade, not openmpt).

    ``partial_ok``: a render still being written whose length is known (a
    progressive SID stream, a live render — ``stream.growing_render``) is
    returned as that dict at once instead of waited for: the caller draws
    the part written so far (``_partial_peaks``).
    """
    from soniqboom.api.stream import (
        _SID_EXTS, _MIDI_EXTS, _TRACKER_EXTS, _UADE_EXTS, _HVL_EXTS,
        _ADLIB_EXTS, _GME_EXTS_STREAM,
        _SNDH_EXTS, _YM_EXTS, _SC68_EXTS, _PSF_STREAM_EXTS, _UADE_LIVE,
        _SID_PROG_DONE,
    )
    from soniqboom.core.conversion_cache import (
        _cache_key, get_cached, inflight_event,
    )

    if ext in _SID_EXTS:
        cands = [("sid", None, sid_duration), ("uade", None, None)]
    elif ext in _MIDI_EXTS:
        # (the synth it plays on now is the key's variant — ``midi_variant``)
        from soniqboom.api.stream import midi_variant_async
        cands = [("midi", await midi_variant_async(path_str), None)]
    elif ext in _HVL_EXTS:
        cands = [("hvl", None, None)]
    elif ext in _UADE_EXTS or uade_named:
        cands = [("uade", None, None)]
    elif ext == ".imf":
        cands = [("imf", None, None)]
    elif ext in _ADLIB_EXTS:
        cands = [("adlib", None, None)]
    elif ext in _GME_EXTS_STREAM:
        cands = [("gme", None, None)]
    elif ext in _PSF_STREAM_EXTS or dreamcast:
        cands = [("psf", None, None)]
    elif ext in _SNDH_EXTS:
        cands = [("sndh", None, None)]
    elif ext in _YM_EXTS:
        cands = [("ym", None, None)]
    elif ext in _SC68_EXTS:
        cands = [("sc68", None, None)]
    elif ext not in _TRACKER_EXTS:
        # Exotic-Amiga prefix/suffix names (mdat.song, song.fc13).
        cands = [("uade", None, None)]
    else:
        cands = [("tracker", None, None)]
    # MIDI / PSF / YM render one tune only — always keyed as subsong 0.
    from soniqboom.api.stream import _gme_variant, _psf_variants_known, uade_cache_key
    # (a Dreamcast rip: the render a play of it makes now — dsfrender's or
    # zxtune123's)
    psf_vars = (await _psf_variants_known(
        ext, path_str, not (is_remote_path(path_str) or "::" in path_str))
        if any(c[0] == "psf" for c in cands) else (None,))
    # (a GoatTracker song / FamiTracker module with several tunes: per tune)
    from soniqboom.api.stream import _psf_tuned
    from soniqboom.core.store import get_store as _gs
    tuned = any(c[0] == "psf" for c in cands) and _psf_tuned(ext, _gs().get_track(track_id))
    # (an XMIDI file holding several songs: per tune — ``stream.midi_cache_key``)
    from soniqboom.api.stream import _midi_tune, _midi_tuned
    _mrec = _gs().get_track(track_id) if any(c[0] == "midi" for c in cands) else None
    mtuned = _mrec is not None and _midi_tuned(_mrec)
    keys = [uade_cache_key(track_id, subsong, uade_base) if fmt == "uade" else
            _cache_key(track_id, fmt,
                       _midi_tune(_mrec, subsong) if fmt == "midi" and mtuned else
                       subsong if fmt not in ("midi", "psf", "ym") or (fmt == "psf" and tuned)
                       else 0,
                       sf, duration=dur,
                       variant=(_gme_variant(ext) if fmt == "gme"
                                else sid_variant if fmt == "sid" else var),
                       tuned=(fmt == "psf" and tuned) or (fmt == "midi" and mtuned))
            for fmt, sf, dur in cands
            for var in (psf_vars if fmt == "psf" else (None,))]

    async def _hit():
        for k in keys:
            p = await get_cached(k)
            if p is not None:
                return p
        return None

    def _running():
        for k in keys:
            ev = inflight_event(k)
            if ev is not None:
                return ev
            live = _UADE_LIVE.get(k)
            if live is not None and not live["complete"].is_set():
                return live["complete"]
            prog = _SID_PROG_DONE.get(k)
            if prog is not None and not prog.is_set():
                return prog
        return None

    loop = asyncio.get_event_loop()
    hit = await _hit()
    if hit is not None:
        return hit
    ev = _running()
    if ev is None and _source_unreachable(path_str):
        return None        # nothing can render it now: blank, not pending
    deadline = loop.time() + appear_wait
    while ev is None and loop.time() < deadline:
        await asyncio.sleep(0.1)
        hit = await _hit()
        if hit is not None:
            return hit
        ev = _running()
    if ev is None:
        return _WAVEFORM_PENDING
    from soniqboom.api.stream import growing_render
    # Follow the render to the cache — also across a hand-over: a SID
    # prewarm retired for a progressive play of the same tune ends its event
    # with nothing stored while the progressive render (a different event)
    # carries on.  Out of time with a render still running → pending (the
    # player asks again); nothing running and nothing cached → the render
    # failed: None (blank waveform).
    finish_by = loop.time() + finish_wait
    settle_by = None                 # a finished live uade render being stored
    while True:
        if partial_ok:
            # (a render's growing file is made once it has prepared its
            # source — a read from a share may take a while: looked for
            # while it lasts)
            g = growing_render(keys)
            if g is not None:
                return g
        remaining = finish_by - loop.time()
        if remaining <= 0:
            return _WAVEFORM_PENDING
        try:
            await asyncio.wait_for(ev.wait(),
                                   timeout=min(remaining, 0.25) if partial_ok else remaining)
        except asyncio.TimeoutError:
            if partial_ok and loop.time() < finish_by:
                continue
            return _WAVEFORM_PENDING
        hit = await _hit()
        if hit is not None:
            return hit
        ev2 = _running()
        if ev2 is None:
            return await _hit()      # None → the render failed: blank waveform
        if ev2 is not ev:
            ev, settle_by = ev2, None
            continue
        # The same (live uade) render finished a moment before the cache
        # took the file: give the store up to 5 s.
        if settle_by is None:
            settle_by = loop.time() + 5.0
        elif loop.time() >= settle_by:
            return _WAVEFORM_PENDING
        await asyncio.sleep(0.1)


def _normalise_waveform(result):
    """Normalise ``_compute_waveform_safe`` output to ``(stored, response)``.

    ``_compute_waveform_safe`` returns a ``{"peaks", "rms"}`` dict (numpy
    and pure-Python paths alike), or a flat ``[0.0] * points`` list for an
    empty decode or an ffmpeg spawn/timeout failure.  The store layer only
    accepts a flat list, so we keep one array for storage.

    User observation (2026-05-23) on a high-dynamic-range DSF: storing
    RMS produced a waveform display where the loud transients dominated
    visually and quieter passages rendered as 1-pixel bars indistinct
    from the seek-track background — read as "blocks with gaps".  PEAKS
    are visually more uniform (less compressed by averaging) and match
    user expectation of a waveform display.  Store peaks, falling back to
    the rms array; a bare list (the blank/failed case) passes through
    unchanged.  The API response carries the full dict when available.
    """
    if isinstance(result, dict):
        stored = result.get("peaks") or result.get("rms") or []
        return stored, result
    return result, result


def _waveform_is_blank(stored) -> bool:
    """Return True if ``stored`` is empty or all-zero.

    Used as the gate before persisting a freshly-computed waveform.
    ``_compute_waveform`` returns ``[0.0] * points`` when ffmpeg's decode
    produces no audio bytes — most commonly because the source path
    couldn't be opened (remote URL ffmpeg doesn't speak, in-flight
    ``.partial`` not yet promoted to the final cache name, malformed
    file).  Storing that blank result would lock the waveform endpoint
    into the cache fast-path forever and the user would never see the
    real waveform after the transcode finished.  Skipping the store on a
    blank result lets the next call (e.g. the one app.js fires when
    ``transcode-ready`` lands) recompute from the now-available cached
    WAV and store a real waveform.
    """
    if not stored:
        return True
    try:
        return all(float(v) == 0.0 for v in stored)
    except (TypeError, ValueError):
        return False


@router.get("/{track_id}/waveform")
async def get_track_waveform(track_id: str, response: Response,
                             subsong: int | None = Query(default=None, ge=0),
                             request: Request = None):
    """Return waveform amplitude data, computing on-demand if not cached.

    For converted formats (SID, MIDI, tracker modules) the waveform is
    computed from the conversion-cache WAV rather than the raw source file.
    ``subsong`` (rendered formats) reads that tune's render; without it, the
    render a bare play makes (a multi-tune file's default tune).  The stored
    per-track waveform belongs to that bare play, so another tune's is
    computed from its render and not stored.

    ``partial=1`` (the web players): a rendered format still rendering, with
    a known length, answers at once with the part rendered so far —
    ``{"waveform": {"peaks": [...]}, "partial": true, "progress": 0..1}``,
    points not rendered yet ``null`` — and the player asks again until an
    answer without ``partial``.  Without it, such a request waits for the
    render as before.
    """
    import asyncio
    from pathlib import Path as _Path
    from soniqboom.core.data import get_waveform, get_track, store_waveform
    track_id = _as_played(track_id)
    from soniqboom.api.stream import (
        _SID_EXTS, _MIDI_EXTS, _TRACKER_EXTS, _UADE_EXTS, _HVL_EXTS,
        _ADLIB_EXTS, _GME_EXTS_STREAM,
    )

    # ``no-store`` on every response so the browser never serves a stale
    # body when the frontend re-fetches after ``transcode-ready``.  The
    # initial fetch on a fresh DSF/SACD track returns the silent-padded
    # reading taken off the in-flight WAV; the transcode-ready refresh
    # is supposed to return the real one once the full conversion lands.
    # Without this header (or the frontend's matching ``cache: no-cache``
    # on its fetch) Chrome happily caches the first body under the URL
    # key and reuses it for the refresh — manifests as "the waveform
    # updates sometimes but not always", because Chrome's disk-cache
    # eviction is LRU+size-bound so what gets reused varies per session.
    response.headers["Cache-Control"] = "no-store"

    # Fast path: already cached — but treat a blank (all-zero / empty)
    # cached entry as a miss so we recompute against a now-available
    # source.  Tracks that were waveform-computed against an unreachable
    # source (remote URL ffmpeg couldn't open, in-flight WAV not yet
    # promoted) wrote zeros into the cache under the pre-fix code; this
    # makes the next call self-heal instead of forever-serving the
    # poisoned zeros, no manual ``/api/admin/cache/waveforms`` clear
    # required.
    from soniqboom.api.stream import explicit_wire, tune_index
    # (A direct call passes the Query default — a bare play.)
    wire = explicit_wire(subsong if isinstance(subsong, int) else None, request)
    waveform = await get_waveform(track_id) if wire is None else None
    if waveform is not None and not _waveform_is_blank(waveform):
        # A FLAC's stored waveform may predate the damage check: look once
        # this run, in the background (core/flac_damage.check_played).
        from soniqboom.core import flac_damage
        if track_id not in flac_damage._PLAY_CHECKED:
            _bg_damage_check(track_id)
        return {"waveform": waveform}

    track = await get_track(track_id)
    if track is None:
        raise HTTPException(404, "Track not found")
    # The stored waveform is the bare play's: it serves (and is written by)
    # a request for the same tune too.
    bare = wire is None or tune_index(track_id, track, None) == wire
    if wire is not None and bare:
        waveform = await get_waveform(track_id)
        if waveform is not None and not _waveform_is_blank(waveform):
            return {"waveform": waveform}
    subsong = wire or 0                   # SID: the wire (wire 0 = its default)

    path_str = track.path
    # Route the scrubber waveform render exactly like playback: an AdLib
    # extension wins over a uade name-token collision, and an archive routing
    # suffix (``STAR.AMD.star``) is stripped so AMUSIC ``.amd`` files get their
    # AdLib waveform instead of a failed uade render — including library rows
    # scanned before ``.amd`` was recognized (mirrors ``stream._render_ident``).
    from soniqboom.api.stream import _render_ident
    ext, _uade_named = _render_ident(path_str, track)

    loop = asyncio.get_event_loop()

    # ── Converted formats: compute waveform from conversion-cache WAV ────
    from soniqboom.api.stream import (
        _SNDH_EXTS, _YM_EXTS, _SC68_EXTS, _PSF_STREAM_EXTS,
    )
    # ``.dsf`` is ambiguous (Sony DSD vs Dreamcast rip) — the scanner already
    # content-sniffed it, so trust the STORE's format field here (no file
    # access needed; works for remote paths too).
    _dreamcast = ext == ".dsf" and (
        getattr(track, "format", "") or "").startswith("DSF")
    # ``_uade_named``: an Amiga name (mdat.song) — but never a uade name
    # token over an extension another engine owns (``P10.mp3`` is an MP3 and
    # takes the native path below), exactly as playback routes it.
    if (ext in _SID_EXTS or ext in _MIDI_EXTS or ext in _TRACKER_EXTS
            or ext in _UADE_EXTS or ext in _HVL_EXTS
            or ext in _ADLIB_EXTS or ext in _GME_EXTS_STREAM
            or ext in _SNDH_EXTS or ext in _YM_EXTS or ext in _SC68_EXTS
            or ext in _PSF_STREAM_EXTS or _dreamcast
            or _uade_named):
        # SID: pass the per-tune duration so the waveform reuses the stream's
        # render (see _sid_target_duration).  Other converted formats render
        # full-length by nature and need no duration hint.
        _sid_dur = _sid_target_duration(track, subsong) if ext in _SID_EXTS else None
        from soniqboom.api.stream import _sid_key_variant, _uade_base_known
        wav_path = await _waveform_from_conversion_cache(
            track_id, path_str, ext, sid_duration=_sid_dur, dreamcast=_dreamcast,
            sid_variant=_sid_key_variant(track) if ext in _SID_EXTS else None,
            subsong=tune_index(track_id, track, wire),
            uade_base=_uade_base_known(track_id, track) or 0,
            uade_named=_uade_named,
            partial_ok=bool(request is not None and isinstance(request, Request)
                            and request.query_params.get("partial") == "1"))
        if isinstance(wav_path, dict):
            # Still rendering: the part written so far (never stored).
            pts, progress = await asyncio.to_thread(_partial_peaks, wav_path)
            if pts is None:
                return {"waveform": None, "pending": True}
            return {"waveform": {"peaks": pts}, "partial": True,
                    "progress": round(progress, 4)}
        if wav_path is _WAVEFORM_PENDING:
            # The audio isn't rendered yet (and nothing is rendering it): say
            # so instead of rendering here — the player asks again once the
            # track is playing.
            return {"waveform": None, "pending": True}
        if wav_path is None:
            # The render failed (unrenderable file): a blank waveform, never
            # an error toast.
            return {"waveform": None}
        result = await _compute_waveform_safe(str(wav_path))
        stored, response = _normalise_waveform(result)
        if bare and not _waveform_is_blank(stored):
            await store_waveform(track_id, stored)
        return {"waveform": response}

    # ── Transcoded formats (DSD / ALAC / AIFF / WavPack / Musepack) ──────
    # These also have a cached FLAC the stream endpoint produces.  Using
    # that instead of the raw source means ffmpeg decodes a ~10 MB FLAC
    # instead of a ~60 MB DSD or ~50 MB ALAC, and it shares one render
    # with the stream path (thundering-herd guard prevents duplicate work).
    # Perception payoff: the waveform appears within ~1 s of the audio
    # starting, instead of ~5–10 s in the old code path.
    from soniqboom.api.stream import _DSD_EXTS, _inflight_cache_key
    _TRANSCODED_WAVEFORM_EXTS = _DSD_EXTS | {
        ".m4a", ".aac", ".aiff", ".aif", ".wv", ".mpc",
        ".ac3", ".eac3", ".ec3", ".dts", ".dtshd", ".thd", ".truehd", ".mlp",
    }
    if ext in _TRANSCODED_WAVEFORM_EXTS:
        # Prefer the final cached WAV when it exists — fastest path
        # (file already on disk, no ffmpeg invocation needed beyond the
        # 8 kHz mono downsample inside _compute_waveform).
        from soniqboom.core.conversion_cache import get_cached
        from soniqboom.api.stream import (
            _DSD_OUTPUT_RATE, _INFLIGHT_TRANSCODES,
        )
        import logging
        _log = logging.getLogger("soniqboom.waveform-dbg")
        target_rate = _DSD_OUTPUT_RATE if ext in _DSD_EXTS else None
        cache_key = _inflight_cache_key(track_id, target_rate)
        cached_path = await get_cached(cache_key)
        _log.debug("waveform %s ext=%s cache=%s",
                  track_id[:8], ext,
                  "HIT" if cached_path else "MISS")

        # Cache MISS recovery.  Two sub-cases:
        #
        # 1. An in-flight pump is ALREADY rendering this track — await it.
        # 2. No pump yet — wait briefly for one to appear, then await it.
        #
        # Sub-case 2 was the killer the diagnostic logs exposed: the
        # frontend's ``trackchange`` listener fires _fetchWaveform BEFORE
        # the audio element issues its first range GET, so /waveform
        # arrives at the backend a tiny moment ahead of /stream — and
        # /stream is what triggers ``_get_or_start_inflight_wav`` to
        # create the pump.  Without the appear-wait below, our
        # ``_INFLIGHT_TRANSCODES.get(track_id)`` reads ``None``, we skip
        # the await, fall through to ``_compute_waveform(ftp://...)``,
        # ffmpeg can't decode that pseudo-URL, returns zeros, user sees
        # blank.  Polling for the inflight to appear (cheap dict lookup
        # every 100 ms for up to 2 s) gives the streaming side a chance
        # to spawn the pump first; once it's there we join it.
        if cached_path is None:
            # Wait window for one of three exit conditions:
            #   (a) ``get_cached(cache_key)`` flips HIT — some other
            #       concurrent request finished the pump before we did.
            #   (b) ``_INFLIGHT_TRANSCODES[track_id]`` appears — the
            #       streaming-side audio request landed and spawned the
            #       pump; we'll join it.
            #   (c) Wait ceiling exceeded — fall through to blank.
            #
            # 8 s ceiling: prior 2 s missed the cases where the browser
            # delayed its first audio range GET (HTTP/2 prioritisation,
            # connection pool exhaustion under rapid track-skip, etc.).
            # The audio request usually arrives within 50-500 ms, but
            # observed worst case in the diagnostic was ~2.5 s — 8 s
            # gives a comfortable margin without hanging on the genuinely-
            # not-played case for too long.  Re-checks BOTH the cache
            # (covers a concurrent fetch that finished while we slept)
            # and the inflight registry every 100 ms so we exit as soon
            # as either condition is met.
            _log.debug("waveform %s waiting (cache+inflight)...",
                      track_id[:8])
            inflight = None
            loop = asyncio.get_event_loop()
            deadline = loop.time() + 8.0
            while loop.time() < deadline:
                cached_path = await get_cached(cache_key)
                if cached_path is not None:
                    _log.debug("waveform %s cache flipped to HIT during wait",
                              track_id[:8])
                    break
                inflight = _INFLIGHT_TRANSCODES.get(track_id)
                if inflight is not None:
                    break
                await asyncio.sleep(0.1)

            if cached_path is None:
                # The inflight dict is inserted into _INFLIGHT_TRANSCODES
                # BEFORE its ``pump_task`` key is populated — stream.py
                # holds _INFLIGHT_LOCK only long enough to claim the slot,
                # then drops it for the slow ffprobe + WAV header pre-write
                # (200-500 ms), THEN re-acquires the lock to add
                # ``pump_task`` + ``wav_path`` + the events.  If we look
                # up ``pump_task`` during that window we get ``None`` and
                # silently fall through to blank.  Wait for
                # ``setup_ready`` to fire (the same coordination event
                # other inflight subscribers use, ``stream.py:1245``) so
                # we read the dict only after it's fully populated.
                if inflight is not None:
                    setup_ready = inflight.get("setup_ready")
                    if setup_ready is not None and not setup_ready.is_set():
                        _log.debug("waveform %s awaiting inflight setup...",
                                  track_id[:8])
                        try:
                            await asyncio.wait_for(
                                setup_ready.wait(), timeout=10.0,
                            )
                        except asyncio.TimeoutError:
                            _log.debug(
                                "waveform %s setup_ready timed out",
                                track_id[:8],
                            )
                        # Re-read in case the inflight was replaced.
                        inflight = (
                            _INFLIGHT_TRANSCODES.get(track_id) or inflight
                        )

                pump_task = inflight.get("pump_task") if inflight else None
                if pump_task is not None and not pump_task.done():
                    try:
                        # 120 s ceiling — enough for any reasonable
                        # DSD/ALAC pass, short enough that a wedged pump
                        # fails the request rather than hanging the
                        # worker forever.
                        _log.debug("waveform %s awaiting inflight pump...",
                                  track_id[:8])
                        # Shielded: the pump is shared with the listener —
                        # this request going away (the player aborts it on
                        # every track change) or timing out must never
                        # cancel it.
                        await asyncio.wait_for(asyncio.shield(pump_task), timeout=120.0)
                        _log.debug("waveform %s pump finished", track_id[:8])
                    except asyncio.CancelledError:
                        me = asyncio.current_task()
                        if (pump_task.cancelled()
                                and not (me is not None and me.cancelling())):
                            # The pump was stopped (nobody listened to it):
                            # the waveform comes from the source below.
                            _log.debug("waveform %s pump was stopped", track_id[:8])
                        else:
                            raise
                    except asyncio.TimeoutError:
                        _log.debug("waveform %s pump timed out after 120s",
                                     track_id[:8])
                    except Exception as exc:
                        _log.debug("waveform %s pump errored: %s: %s",
                                  track_id[:8], type(exc).__name__, exc)
                elif inflight is None:
                    _log.debug("waveform %s no inflight after 8s wait",
                              track_id[:8])
                else:
                    # inflight exists but pump_task still missing or
                    # already done — log so we can spot it.
                    _log.debug(
                        "waveform %s inflight present but no live pump "
                        "(keys=%s, done=%s)",
                        track_id[:8],
                        sorted(inflight.keys()),
                        pump_task.done() if pump_task else "N/A",
                    )

                # Final cache re-check — covers both the post-pump path
                # and the race where the pump completed between our last
                # in-loop check and the pump_task await.
                cached_path = await get_cached(cache_key)
                _log.debug("waveform %s post-wait cache=%s",
                          track_id[:8],
                          "HIT" if cached_path else "STILL MISS")
        # ``_compute_waveform`` runs its own ``ffmpeg -ac 1 -ar 8000 -f f32le``
        # which handles every source format ffmpeg can demux — DSD via the
        # built-in dsf / iff (DFF) / wsd demuxers, ALAC inside .m4a, AIFF,
        # WavPack, Musepack.  Going straight to source means the waveform
        # appears in ~3 s on a typical 5-min DSD instead of waiting the full
        # transcode (~30–50 s) — the single biggest perception polish
        # remaining after the cold-start fix.
        if cached_path:
            src_for_waveform = str(cached_path)
        elif '::' in path_str:
            # Transcoded-format member inside a LOCAL or REMOTE archive with no
            # cached transcode yet.  ffmpeg can't read the ``archive.zip::member``
            # virtual path — nor our composite ``ftp://host/scan:/…zip::member``
            # form — directly, and the plain-remote branch below would hand the
            # whole composite string to get_cache().fetch (no such remote file →
            # HTTP 502).  Partition the ``::`` tail FIRST and extract the member
            # to a local temp, exactly like the plain-audio branch does further
            # down.
            local = await _resolve_zip_member_to_local(path_str)
            if local is None:
                return _no_content({"X-Waveform-Unavailable": "format"})
            try:
                result = await _compute_waveform_safe(str(local))
                stored, response = _normalise_waveform(result)
                if not _waveform_is_blank(stored):
                    await store_waveform(track_id, stored)
                return {"waveform": response}
            finally:
                try:
                    local.unlink()
                except Exception:
                    pass
        elif is_remote_path(path_str):
            # Remote transcoded source (e.g. a .m4a/.aac on an FTP/SMB share)
            # with no cached transcode yet: ffmpeg can't open our internal
            # ``ftp://host/scanroot:/rel`` pseudo-URL — it returns all-zeros and
            # the waveform shows blank.  Fetch a local copy first (same as the
            # remote branch below) instead of handing ffmpeg the pseudo-URL.
            from soniqboom.core.filesource import get_source, parse_remote_path
            from soniqboom.core.remote_cache import get_cache
            scan_root, remote_path = parse_remote_path(path_str)
            from soniqboom.core import catalogue
            if not catalogue.fetch_ok(path_str, "stream"):
                # A catalogue tune not fetched (by its play) yet: ask again.
                return {"waveform": None, "pending": True}
            source = get_source(scan_root) if remote_path else None
            _cat_copy = (get_cache().get_cached(scan_root, remote_path)
                         if source is None and catalogue.is_catalogue_path(path_str)
                         else None)
            if _cat_copy is not None:
                src_for_waveform = str(_cat_copy)     # (its archive is unreachable)
            elif source is None:
                raise HTTPException(503, "Network share unavailable")
            else:
                try:
                    # In a worker thread: a download on the event loop stalled
                    # every other request for its whole duration.
                    src_for_waveform = str(await asyncio.get_running_loop().run_in_executor(
                        None, get_cache().fetch, scan_root, remote_path, source))
                except Exception as exc:        # noqa: BLE001 — surface fetch failure
                    raise HTTPException(502, f"Could not fetch remote file: {exc}")
        else:
            src_for_waveform = path_str
        result = await _compute_waveform_safe(src_for_waveform)
        stored, response = _normalise_waveform(result)
        # Cache-poisoning guard: when ``cached_path`` is None (the
        # in-flight pump hasn't promoted .partial yet) and ``path_str``
        # is a remote URL ffmpeg can't read directly (e.g. our internal
        # ``ftp://host/scan:/relative`` form), ``_compute_waveform``
        # returns all-zeros — storing that locks the fast-path forever.
        # Pump-completion reordering (api/stream.py) now closes the race
        # on the happy path; this guard is the belt-and-braces fallback.
        blank = _waveform_is_blank(stored)
        if not blank:
            await store_waveform(track_id, stored)
        _log.debug(
            "waveform %s computed: len=%d shape=%s first5=%s blank=%s",
            track_id[:8], len(stored) if stored else 0,
            type(response).__name__,
            (stored[:5] if stored else []), blank,
        )
        return {"waveform": response}

    # ── Plain audio inside a ZIP: extract the member, then compute ───────
    # ffmpeg can't read the ``archive.zip::member`` virtual path directly, so
    # pull the member out to a local temp file first (works for local and
    # remote archives), exactly like the converted-format path already does.
    if '::' in path_str:
        local = await _resolve_zip_member_to_local(path_str)
        if local is None:
            return _no_content({"X-Waveform-Unavailable": "format"})
        try:
            result = await _compute_waveform_safe(str(local))
            stored, response = _normalise_waveform(result)
            if not _waveform_is_blank(stored):
                await store_waveform(track_id, stored)
            return {"waveform": response}
        finally:
            try:
                local.unlink()
            except Exception:
                pass

    # ── Remote files: compute from cached local copy ─────────────────────
    if is_remote_path(path_str):
        from soniqboom.core.filesource import get_source, parse_remote_path
        from soniqboom.core.remote_cache import get_cache
        scan_root, remote_path = parse_remote_path(path_str)
        if not remote_path:
            raise HTTPException(400, "Remote path is malformed")
        from soniqboom.core import catalogue
        if not catalogue.fetch_ok(path_str, "stream"):
            # A catalogue tune not fetched (by its play) yet: ask again.
            return {"waveform": None, "pending": True}
        source = get_source(scan_root)
        local_path = (get_cache().get_cached(scan_root, remote_path)
                      if source is None and catalogue.is_catalogue_path(path_str) else None)
        if local_path is None:
            if source is None:
                raise HTTPException(503, "Network share unavailable")
            try:
                local_path = await asyncio.get_running_loop().run_in_executor(
                    None, get_cache().fetch, scan_root, remote_path, source)
            except Exception as exc:
                raise HTTPException(502, f"Could not fetch remote file: {exc}")
        result, damaged = await _waveform_and_damage(track_id, track, str(local_path))
        stored, response = _normalise_waveform(result)
        if not _waveform_is_blank(stored):
            await store_waveform(track_id, stored)
        return {"waveform": response, **damaged}

    # ── Standard local files: compute directly from source ───────────────
    result, damaged = await _waveform_and_damage(track_id, track, track.path)
    stored, response = _normalise_waveform(result)
    if not _waveform_is_blank(stored):
        await store_waveform(track_id, stored)
    return {"waveform": response, **damaged}


_DAMAGE_TASKS: set = set()


def _bg_damage_check(track_id: str) -> None:
    from soniqboom.core import flac_damage
    task = asyncio.get_running_loop().create_task(flac_damage.check_played(track_id))
    _DAMAGE_TASKS.add(task)                     # (held until done: no early GC)
    task.add_done_callback(_DAMAGE_TASKS.discard)


async def _waveform_and_damage(track_id: str, track, path: str):
    """The waveform of the file at ``path`` and, for a FLAC, what its decode
    found: ``{"damaged": {...}}`` (``flac_damage.Damage.to_dict``) when audio
    is missing — the track is marked damaged — else ``{}`` (a clean decode
    takes an old damage mark off).  A copy that isn't the size the library
    knows is not judged (``flac_damage.record``)."""
    from soniqboom.core import flac_damage
    if not flac_damage.is_flac(path) or not flac_damage.is_flac(track.path):
        return await _compute_waveform_safe(path), {}
    box = [float(getattr(track, "duration", 0) or 0) or None]
    result = await _compute_waveform_safe(path, flac=box)
    if not box:
        return result, {}                       # the decode failed: no finding
    damage = box[0]
    try:
        size = await asyncio.to_thread(os.path.getsize, path)
    except OSError:
        return result, {}
    flac_damage.record(track_id, damage, flac_damage.FOUND_PLAYING, size=size)
    return result, ({"damaged": damage.to_dict()} if damage is not None else {})


# ── Ratings ──────────────────────────────────────────────────────────────────

def _rating_doc(track_id: str, rating: int) -> dict:
    """A rating reply: the caller's own ``rating`` and the ``average`` of every
    account's rating of the track (one decimal) with how many rated it
    (``ratings``) — None and 0 until ``user_data.AVERAGE_MIN_RATERS``
    accounts did (``store.average_rating``)."""
    from soniqboom.core.store import get_store
    avg = get_store().average_rating(track_id)
    return {"id": track_id, "rating": rating,
            "average": avg[0] if avg else None, "ratings": avg[1] if avg else 0}


@router.put("/{track_id}/rating")
async def update_rating(track_id: str, body: dict, uid: str = _Depends(_listener_uid)):
    """Set or remove the signed-in user's own rating of a track (0-5; any
    role, readonly too — a rating is the account's own).  Pass {"rating": 0}
    to remove."""
    rating = body.get("rating", 0)
    if not isinstance(rating, int) or isinstance(rating, bool) or rating < 0 or rating > 5:
        raise HTTPException(400, "Rating must be 0-5")
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    await set_rating(track_id, rating, uid=uid)
    return _rating_doc(track_id, rating)


@router.get("/{track_id}/rating")
async def read_rating(track_id: str, uid: str | None = _Depends(_optional_listener_uid)):
    """The signed-in user's own rating of a track and the average of
    everyone's (``_rating_doc``)."""
    from soniqboom.core import access
    if not access.allows_id(track_id):
        raise HTTPException(404, "Track not found")
    mine = await get_rating(track_id, uid=uid) if isinstance(uid, str) else 0
    return _rating_doc(track_id, mine)


# ── Play stats (per-track endpoints) ─────────────────────────────────────────

@router.post("/{track_id}/played")
async def mark_played(track_id: str, sb_session: str | None = Cookie(default=None)):
    """Record a play event for the track (increments count, sets last_played)
    under the signed-in user (the session cookie) — before any account
    exists under the no-user bucket ``""``; with accounts and no signed-in
    user, 401.

    Also pushes the event to that user's listening history (smart.py), shows the
    signed-in listener in Subsonic ``getNowPlaying`` (player "SoniqBoom
    Web"), and forwards the play to last.fm / ListenBrainz if that user has
    scrobble tokens configured.
    """
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")

    # The signed-in listener's play (readonly accounts too); before any
    # account exists, the no-user bucket.  With accounts but no session user
    # (signed out meanwhile, the account deleted): 401 — never filed under
    # nobody.  Looked up after the last await before the write, so a play of
    # an account deleted meanwhile is not recorded.
    user = None
    users = None
    try:
        from soniqboom.core.users import get_user_store
        users = get_user_store()
    except RuntimeError:
        pass                                    # (no user store yet: early boot)
    if sb_session and users is not None:
        user = users.lookup_session(sb_session)
    if user is None and users is not None and users.has_any():
        raise HTTPException(401, "Not signed in.")
    uid = user.id if user is not None else ""
    stats = await record_play(track_id, uid=uid)
    if user is not None:
        # The web / mobile player only reports a play once it crossed the
        # record threshold (never on a preload), so this is a real listen.
        try:
            from soniqboom.api.subsonic import _note_now_playing
            _note_now_playing(user, track_id, "SoniqBoom Web", from_scrobble=True)
        except Exception:
            pass

    # Push to listening history (non-blocking, fire-and-forget)
    try:
        from soniqboom.api.smart import push_history
        await push_history(track_id, title=track.title or "", artist=track.artist or "",
                           uid=uid)
    except Exception:
        pass  # history is best-effort, don't fail the play recording

    # External scrobble (last.fm / ListenBrainz) for the signed-in user —
    # queued + retried on network failure inside core.scrobble.
    try:
        from soniqboom.core.scrobble import submit_play
        from soniqboom.core.store import get_store
        if user is not None:
            full_track = get_store().get_track(track_id)
            if full_track:
                await submit_play(user, full_track)
    except Exception:
        pass

    return {"id": track_id, **stats}


@router.get("/{track_id}/stats")
async def read_play_stats(track_id: str, uid: str = _Depends(_listener_uid)):
    stats = await get_play_stats(track_id, uid=uid)
    return {"id": track_id, **stats}
