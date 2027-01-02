# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Render-then-transcode bridge for the cast pipeline.

The cast pipeline (cast_pipe.render_stream) feeds ffmpeg with the
source file directly.  That works for every codec ffmpeg can demux —
MP3 / FLAC / WAV / OGG / OPUS / AAC / ALAC / AIFF / WavPack / Musepack
/ DSD — but NOT for the rendered formats SoniqBoom supports:

  • SID (.sid, .psid, .rsid) — requires sidplayfp
  • MIDI (.mid, .midi) — requires FluidSynth + a SoundFont
  • Tracker (.mod, .s3m, .xm, .it, …) — requires openmpt123
  • GME (.nsf, .spc, .gbs, .vgm, …) — requires libgme

For these, ffmpeg sees a binary blob it can't parse and produces zero
bytes; the renderer hits "stream ended early" with no useful error.

This module bridges by:

  1. Detecting the source's extension.
  2. If it's a rendered format, kicking off the right
     ``_render_<sid|midi|tracker|gme>`` helper from stream.py (which
     already handles cache hits, partial-renders, HVSC duration
     lookup, SoundFont selection, subsong propagation).
  3. Returning the **WAV path** that the renderer produced, plus an
     effective source-codec of ``"wav"`` so the downstream cast_pipe
     transcode picks ffmpeg's pcm_s16le decoder.

For non-rendered formats this is a no-op (returns the original path
unchanged) — the function is safe to call on every cast request.
"""
from __future__ import annotations

import asyncio
import functools
import logging
from pathlib import Path

from soniqboom.core.conversion_cache import get_or_render
from soniqboom.core.filesource import is_remote_path

log = logging.getLogger(__name__)


# ── Extension sets ─────────────────────────────────────────────────────────
# Mirror the constants in stream.py — keeping a copy here lets us avoid
# importing stream.py at module-load time (circular-import risk through
# the FastAPI router registration in main.py).

from soniqboom.core.metadata import SID_EXTS as _SID_EXTS   # .sid / .psid / .rsid
from soniqboom.core import metadata as _md                   # noqa: E402
# (Standard MIDI files and the game MIDI formats; a DMX MUS by its routing
# name, ``stream._DMXMUS_ROUTE`` — ``_is_dmx_mus``)
_MIDI_EXTS = {*_md._MIDI_EXTS, *_md.GAME_MIDI_EXTS, ".dmxmus"}
# AHX needs uade123, NOT openmpt123.  HVL (HivelyTracker) needs the bundled
# hvl2wav (neither uade nor openmpt decodes it).  Both kept separate from the
# openmpt-handled tracker set so the cast dispatcher picks the right renderer.
_UADE_EXTS = {".ahx"}
_HVL_EXTS = {".hvl"}
_TRACKER_EXTS = {
    ".mod", ".s3m", ".xm", ".it", ".mtm", ".med", ".oct",
    ".669", ".dbm", ".ult", ".stm", ".far",
    ".amf", ".gdm", ".imf", ".okt", ".sfx", ".wow", ".dsm",
}
from soniqboom.core.metadata import OPENMPT_EXTRA_EXTS as _OPENMPT_EXTRA_EXTS  # noqa: E402
_TRACKER_EXTS |= _OPENMPT_EXTRA_EXTS          # (.ftm where libopenmpt reads it)
from soniqboom.core.metadata import _TRACKER_ALT_EXTS  # noqa: E402
_TRACKER_EXTS |= set(_TRACKER_ALT_EXTS)       # (.ptm, OctaMED's / ChipTracker's other names)
# One-tune files their own renderer plays (stream's PSF route — MDX, SunVox,
# MGSDRV, GoatTracker, FamiTracker, DefleMask, C64 Sidplayer, Sawteeth, the modules xmprender
# plays): rendered through ``stream._render_psf`` under the key a web play
# uses.  A GoatTracker ``.sng`` / FamiTracker ``.ftm`` / Sidplayer ``.mus``
# is named by its record's format (``stream._render_ident``: ".goattracker"
# / ".famitracker" / ".deflemask" / ".sidplayer" / ".sawteeth"); the suffixes alone are listed so a
# remote one is fetched before it is told apart.
from soniqboom.core.metadata import XMP_EXT_NAMES as _XMP_NAMES, PW_EXT_NAMES as _PW_NAMES  # noqa: E402
_ONE_TUNE_ROUTE_EXTS = {".mdx", ".sunvox", ".mgs", ".goattracker", ".famitracker", ".deflemask",
                        ".sidplayer", ".sawteeth", ".fur",
                        *_XMP_NAMES, *_PW_NAMES}
_ONE_TUNE_SUFFIXES = {".mdx", ".sunvox", ".mgs", ".sng", ".ftm", ".dmf", ".mus", ".st", ".fur",
                      *_XMP_NAMES, *_PW_NAMES}


def _is_dmx_mus(track_id: str, track_path: str, ext: str) -> bool:
    """Is this ``.mus`` a song of the MIDI route — a DMX MUS song, or a GMF
    song under its game's own name (its record's format:
    ``stream._render_ident``)?"""
    if ext != ".mus":
        return False
    from soniqboom.api.stream import _DMXMUS_ROUTE, _render_ident
    from soniqboom.core.store import get_store
    return _render_ident(track_path or "", get_store().get_track(track_id))[0] == _DMXMUS_ROUTE
# Stream-supported libgme containers (matches _GME_EXTS_STREAM in stream.py).
_GME_EXTS = {
    ".nsf", ".nsfe", ".spc", ".gbs", ".vgm", ".vgz",
    ".ay", ".kss", ".sap", ".gym", ".hes",
}


def is_rendered_format(source_ext: str) -> bool:
    """True if ``source_ext`` needs an external renderer before
    ffmpeg can ingest it — every suffix the web player renders
    (``stream._is_rendered_ext``: also the PSF family, SNDH, YM, SC68, AdLib
    and the uade suffix formats, which until 2.3.0 reached ffmpeg raw and
    cast 0 bytes).  An Amiga prefix-form name (``mdat.song``) or a Dreamcast
    ``.dsf`` rip is told by ``is_rendered_source``."""
    e = (source_ext or "").lower()
    if not e.startswith("."):
        e = "." + e
    if (e in _SID_EXTS
            or e in _MIDI_EXTS
            or e in _UADE_EXTS
            or e in _HVL_EXTS
            or e in _TRACKER_EXTS
            or e in _GME_EXTS
            or e in _ONE_TUNE_ROUTE_EXTS
            or e in _ONE_TUNE_SUFFIXES):
        return True
    from soniqboom.api.stream import _is_rendered_ext
    return _is_rendered_ext(e)


async def is_rendered_source(track_path: str, track=None,
                             local_path: "Path | None" = None) -> bool:
    """Does this track need a renderer before ffmpeg can ingest it?  By its
    suffix (``is_rendered_format``), its name (``stream._render_ident``: an
    Amiga prefix-form module, a SoundFactory ``.psf``), or — for ``.dsf`` —
    the local file's magic (a Dreamcast rip, not DSD audio)."""
    from soniqboom.api.stream import _dsf_is_dreamcast, _is_rendered_ext, _render_ident
    ext, uade_named = _render_ident(track_path or "", track)
    if uade_named or is_rendered_format(ext) or _is_rendered_ext(ext, uade_named):
        return True
    if ext == ".dsf" and local_path is not None:
        return await asyncio.to_thread(_dsf_is_dreamcast, Path(local_path))
    return False


# (track id, subsong as asked) → the cache key the last chip-family render
# of it was made under (``prepare_source_for_stream``) — a PSF-route render's
# variant depends on the file (``stream._route_variant``), so
# ``rendered_cache_key`` reads it back here.  Bounded.
_CHIP_KEYS: "dict[tuple[str, int], str]" = {}
_CHIP_KEYS_MAX = 2048


def one_tune_route(track_id: str, track_path: str, track=None) -> "str | None":
    """The routing name (``stream._render_ident``) of a track one of the
    one-tune renderers plays — ".mdx", ".sunvox", ".mgs", ".goattracker",
    ".famitracker", ".deflemask", ".sidplayer", ".sawteeth", an xmprender module's suffix — else None.  ``track``: its record (read from the store
    when not given)."""
    from soniqboom.api.stream import _render_ident
    if track is None:
        from soniqboom.core.store import get_store
        track = get_store().get_track(track_id)
    ext, uade_named = _render_ident(track_path or "", track)
    return ext if not uade_named and ext in _ONE_TUNE_ROUTE_EXTS else None


def rendered_cache_key(track_id: str, source_ext: str, subsong: int = 0) -> str | None:
    """The conversion-cache key ``prepare_source_for_stream`` will populate for
    this source, or ``None`` for ffmpeg-native sources.

    SINGLE SOURCE OF TRUTH for "what key does cast_render produce" — cast_stream
    calls this to PIN the rendered WAV so the N+1 prewarm's evictor can't unlink
    it mid-stream.  The format_type + key-relevant params below MUST stay in
    lockstep with the ``get_or_render(...)`` calls in ``prepare_source_for_stream``
    (same ext sets, same SID duration, same MIDI soundfont, same subsong).
    """
    e = (source_ext or "").lower()
    if not e.startswith("."):
        e = "." + e
    from soniqboom.core.conversion_cache import _cache_key
    hit = _CHIP_KEYS.get((track_id, int(subsong or 0)))
    if hit is not None:
        return hit            # (a chip-family render made here: its very key)
    if e in _ONE_TUNE_ROUTE_EXTS:
        from soniqboom.api.stream import _own_engine, _own_variant, _psf_tuned, tune_index
        from soniqboom.core.store import get_store
        rec = get_store().get_track(track_id)
        tuned = _psf_tuned(e, rec)          # (a GoatTracker / FamiTracker tune of several)
        return _cache_key(track_id, "psf",
                          subsong=tune_index(track_id, rec, subsong or None) if tuned else 0,
                          variant=_own_variant(_own_engine(e)[0]), tuned=tuned)
    # ``subsong`` 0 is the bare play: the file's default tune, which for a
    # multi-tune Amiga / libgme file may not be its first (``stream.tune_index``).
    # SID maps the wire itself.
    if e not in _SID_EXTS:
        from soniqboom.api.stream import tune_index
        from soniqboom.core.store import get_store
        subsong = tune_index(track_id, get_store().get_track(track_id), subsong or None)
    if e in _SID_EXTS:
        from soniqboom.config import settings
        from soniqboom.api.stream import sid_stereo_by_id
        dur = int(getattr(settings, "sid_default_duration", 180))
        return _cache_key(track_id, "sid", subsong=subsong, duration=dur,
                          variant="st" if sid_stereo_by_id(track_id) else None)
    if e in _MIDI_EXTS:
        # (the synth it plays on now: ``stream.midi_variant``; the tune of an
        # XMIDI file holding several)
        from soniqboom.api.stream import midi_cache_key, midi_variant
        from soniqboom.core.store import get_store
        return midi_cache_key(track_id, get_store().get_track(track_id), subsong,
                              midi_variant(e))
    if e in _HVL_EXTS:
        return _cache_key(track_id, "hvl", subsong=subsong)
    if e in _UADE_EXTS:
        # The subsong base ``prepare_source_for_stream`` resolved (and
        # remembered) for this track — part of the key for tune N > 0 of a
        # module numbered from 1.
        from soniqboom.api.stream import uade_cache_key_known
        return uade_cache_key_known(track_id, subsong)
    if e in _TRACKER_EXTS and e != ".imf":           # (.imf: AdLib or tracker, below)
        return _cache_key(track_id, "tracker", subsong=subsong)
    if e in _GME_EXTS:
        from soniqboom.api.stream import _gme_variant
        return _cache_key(track_id, "gme", subsong=subsong, variant=_gme_variant(e))
    # The families cast renders through the web player's dispatch
    # (``stream.render_chip_family``), by name: SNDH, YM, SC68, AdLib / IMF,
    # the uade family (by its known subsong base).  A PSF-route render's key
    # needs its file (``_CHIP_KEYS`` above has it once rendered here).
    from soniqboom.api.stream import (
        _ADLIB_EXTS, _SC68_EXTS, _SNDH_EXTS, _YM_EXTS, _render_ident, chip_family_key)
    from soniqboom.core.store import get_store
    track = get_store().get_track(track_id)
    ident, uade_named = _render_ident((track or {}).get("path") or e, track)
    if ident in _MIDI_EXTS:
        from soniqboom.api.stream import midi_cache_key, midi_variant
        return midi_cache_key(track_id, track, subsong, midi_variant(ident))
    if ident == ".okt" and not uade_named:
        # (an Oktalyzer module cut short under its uade name: libopenmpt's —
        # ``prepare_source_for_stream``)
        return _cache_key(track_id, "tracker", subsong=subsong)
    fam = ("sndh" if ident in _SNDH_EXTS else "ym" if ident in _YM_EXTS
           else "sc68" if ident in _SC68_EXTS
           else "adlib" if (ident == ".imf" or ident in _ADLIB_EXTS)
           else "uade" if uade_named or is_rendered_format(ident) and _is_uade_suffix(ident)
           else None)
    if fam is None:
        return None
    return chip_family_key(fam, track_id, ident, subsong, track=track)


def _is_uade_suffix(ext: str) -> bool:
    from soniqboom.api.stream import _UADE_EXTS as _STREAM_UADE_EXTS
    return ext in _STREAM_UADE_EXTS


async def materialize_source(
    track_path: str, track_id: str, *, lane: str = "stream",
) -> Path | None:
    """Resolve any track-path shape to a LOCAL filesystem ``Path`` the renderers
    (and ffmpeg) can read, or ``None`` on a miss.

    Handles all four shapes::

        /local/file.mod                          → returned as-is
        /local/archive.zip::inner.mod            → stable extracted member
        ftp://host/share:/dir/file.mod           → fetched into the remote-cache
        ftp://host/share:/dir/archive.zip::x.mod → OUTER fetched, member extracted

    The ``::`` archive tail is partitioned **first**, so a composite
    remote-archive path fetches only the OUTER container (a cache hit reuses the
    copy playback already downloaded — no re-fetch) and THEN extracts the
    member.  This is the fix for the "remote scheme checked before the archive
    member" bug in the cast render paths: a resolver that tested the remote
    scheme first would hand the whole ``…archive.zip::member`` string to the
    remote fetch (no such remote file exists) or read the raw container without
    extracting the member.  It mirrors ``core.source_bytes.read_source_bytes``
    but returns a PATH — renderers need a filesystem path, not bytes.

    Local archive members go through ``_get_or_extract_zip_member`` — the same
    stable, mtime-gated, ``_zip_pin``-able extraction cache the foreground
    stream uses — so there's no temp-file churn or double extraction, and a
    caller may pin the returned member by ``track_id``.

    ``lane`` selects the remote-cache I/O pool for the OUTER fetch: foreground
    callers use the default ``"stream"`` (playback-priority); background prewarm
    passes ``lane="scan"`` so bulk pulls don't starve playback.  Blocking
    network / disk I/O runs in an executor.  Never raises — returns ``None`` on
    any miss so callers degrade gracefully.
    """
    try:
        from soniqboom.core.filesource import split_member
        _sp = split_member(track_path)
        outer, sep, member = (_sp[0], "::", _sp[1]) if _sp else (track_path, "", "")
        if is_remote_path(outer):
            # Mirror ONLY the OUTER remote file (the module itself, or the
            # archive that contains it) into the local remote-cache first.
            from soniqboom.core.filesource import get_source, parse_remote_path
            from soniqboom.core.remote_cache import get_cache
            scan_root, remote_path = parse_remote_path(outer)
            if not remote_path:
                return None
            # A catalogue tune (core/catalogue.py): background callers (the
            # cast lookahead, ``lane="scan"``) read only what is cached; the
            # cast play itself opened its fetch window (cast_stream).
            from soniqboom.core import catalogue
            if lane != "stream" and not catalogue.fetch_ok(track_path, "scan"):
                return None
            # No source (not connected, or its sign-in refused): what the
            # remote cache holds still plays.
            source = get_source(scan_root)
            loop = asyncio.get_running_loop()
            if sep:
                # Only the member (+ companions) when the archive isn't cached.
                from soniqboom.api.stream import _archive_companion_filter
                from soniqboom.core.remote_zip import archive_for_member
                fetch = functools.partial(
                    archive_for_member, scan_root, remote_path, member, source,
                    lane=lane, companion=_archive_companion_filter(member))
            elif source is not None:
                fetch = functools.partial(
                    get_cache().fetch, scan_root, remote_path, source, lane=lane)
            else:
                fetch = functools.partial(get_cache().get_cached, scan_root, remote_path)
            local_outer = await loop.run_in_executor(None, fetch)
            if not local_outer:
                return None
            outer = str(local_outer)
        if sep:
            # Archive member (local outer, or the remote outer just fetched) —
            # extract via the shared, pinnable on-disk cache.
            from soniqboom.api.stream import _get_or_extract_zip_member
            return await _get_or_extract_zip_member(f"{outer}::{member}", track_id)
        p = Path(outer)
        return p if await asyncio.to_thread(p.exists) else None   # (a stat: off the loop)
    except Exception:
        # Non-fatal: the caller degrades (renderer FileNotFoundError → 410,
        # prewarm → skip).  Keep the traceback at warning so a genuine
        # remote/archive fetch failure stays diagnosable.
        log.warning("cast: materialize_source failed for %s", track_path, exc_info=True)
        return None


async def _render_input(track_id: str, track_path: str,
                        subsong: int) -> "tuple[Path, str, int]":
    """``(path, ext, subsong)`` a render of this source takes: the LOCAL file
    (an archive member or a remote source materialized), its extension, and
    the tune — the index every renderer but SID takes (a bare play's being
    the file's default tune), the wire for SID."""
    # Strip ``outer.zip::inner.mod`` to the inner filename for the
    # extension test, but feed the renderer the FULL path — the
    # rendering helpers know how to extract from ZIP themselves.
    visible_path = track_path.split("::")[-1] if "::" in track_path else track_path
    src_ext = Path(visible_path).suffix.lower()
    path_obj = Path(track_path)

    # Archive- or remote-contained rendered sources: resolve to the real LOCAL
    # file the renderers (sidplayfp / fluidsynth / openmpt123 / uade123 /
    # hvl2wav) can read — they take a filesystem path and can't read a
    # ``zip::member`` virtual path OR a ``ftp://…`` remote URL.  ``materialize_
    # source`` partitions the ``::`` archive tail FIRST, so a COMPOSITE
    # remote-archive path (``ftp://…album.zip::inner.mod``) fetches only the
    # OUTER container then extracts the member — the "remote scheme checked
    # before the archive member" bug this call closes.  Without it, a COLD cast
    # render of any remote / remote-zip / zip-contained tracker/SID/HVL fails
    # (both the audio render AND the render-time VU sidecar).  Local archive
    # members reuse the same stable extraction cache the foreground stream uses
    # ⇒ no temp churn and no double-extraction.  cast_stream normally
    # pre-resolves to a local path, so for that caller this is a no-op; it keeps
    # the function correct in isolation for any other caller.
    if is_rendered_format(src_ext) and (
            "::" in track_path or is_remote_path(track_path)):
        resolved = await materialize_source(track_path, track_id)
        if resolved is not None:
            path_obj = resolved

    # ``subsong`` 0 is the bare play: the file's default tune — for a
    # multi-tune Amiga / libgme file its first tune that isn't empty, probed
    # once (``stream.ensure_default_tune``, the probe a web play runs).  The
    # renderers below except SID take the tune index.  (A file a one-tune
    # renderer plays — by its record, ``one_tune_route`` — plays as one track:
    # no tune to probe; a uade ``.sng`` / ``.mus`` / prefix-named ``.st`` is
    # probed like any Amiga module.)
    if src_ext in _SID_EXTS:
        return path_obj, src_ext, subsong
    from soniqboom.core.data import get_track
    _track = await get_track(track_id) if not is_rendered_format(src_ext) else None
    # (an Amiga prefix-form name — ``mdat.song`` — is told by the record, as
    # ``stream_track`` tells it: its default tune is probed the same way)
    named = bool(_track is not None and _uade_named(_track))
    if is_rendered_format(src_ext) or named:
        from soniqboom.api.stream import (
            _bare_play_track, _probe_family, okt_cut_route, tune_index)
        if _track is None:
            _track = await get_track(track_id)
        if one_tune_route(track_id, track_path, _track if _track is not None else {}):
            return path_obj, src_ext, subsong
        if (await asyncio.to_thread(path_obj.exists)
                and await asyncio.to_thread(okt_cut_route, src_ext, True, path_obj)):
            return path_obj, src_ext, subsong   # (a cut Oktalyzer module: libopenmpt's, no uade probe)
        if not subsong and await asyncio.to_thread(path_obj.exists):
            _track = await _bare_play_track(track_id, _track, path_obj,
                                            _probe_family(src_ext, named, path_obj))
        subsong = tune_index(track_id, _track, subsong or None)
    return path_obj, src_ext, subsong


def _uade_named(track) -> bool:
    """Does ``stream._render_ident`` route this record to uade by its NAME
    (an Amiga prefix-form module, a SoundFactory ``.psf``)?"""
    from soniqboom.api.stream import _render_ident
    return _render_ident(getattr(track, "path", "") or "", track)[1]


async def prepare_live_source(
    *,
    track_id: str,
    track_path: str,
    subsong: int = 0,
):
    """A WAV byte stream of a rendered source's render AS IT RENDERS, for the
    cast / DLNA / AirPlay transcode pipeline (``cast_pipe.render_stream``'s
    ``src_feed``): ffmpeg then starts on the render's first audio instead of
    its end.  For the formats whose render is slow enough to wait on and can
    be read while it grows — SID (sidplayfp), MIDI (fluidsynth), AHX
    (uade123), the libgme chiptunes and the trackers (openmpt123) — under the
    same cache keys
    ``prepare_source_for_stream`` renders them to (the render is cached as
    usual).  None when there is nothing live to offer: another format, the
    render is already cached, or it ended before it was audible (failed,
    silent, or simply short) — the caller then uses
    ``prepare_source_for_stream``, which serves the cached file or attaches
    to the render and raises its error.  A SID that plays only silence
    raises the cache's 422."""
    visible_path = track_path.split("::")[-1] if "::" in track_path else track_path
    ext = Path(visible_path).suffix.lower()
    dmx = ext == ".mus" and await asyncio.to_thread(_is_dmx_mus, track_id, track_path, ext)
    if not (ext in _SID_EXTS or ext in _MIDI_EXTS or ext in _UADE_EXTS
            or ext in _GME_EXTS or (ext in _TRACKER_EXTS and ext != ".imf") or dmx):
        return None
    path_obj, src_ext, subsong = await _render_input(track_id, track_path, subsong)
    if not await asyncio.to_thread(path_obj.exists):       # (a stat: off the loop)
        return None
    from soniqboom.api import stream as _st
    from soniqboom.core.conversion_cache import _cache_key, get_cached
    if src_ext in _SID_EXTS:
        if not await asyncio.to_thread(_st._is_c64_sid, path_obj):
            return None
        from soniqboom.config import settings
        target_dur = int(getattr(settings, "sid_default_duration", 180))
        stereo = _st.sid_stereo_by_id(track_id)     # (a 2SID / 3SID tune: stereo)
        key = _cache_key(track_id, "sid", subsong=subsong, duration=target_dur,
                         variant="st" if stereo else None)
        if await get_cached(key) is not None:
            return None
        return await _st.sid_wav_feed(path_obj, subsong, target_dur, key, stereo=stereo)
    if src_ext in _MIDI_EXTS or dmx:
        sfp = await _st.midi_variant_async(path_obj)
        # (tune ``subsong`` of an XMIDI file holding several songs)
        from soniqboom.core.store import get_store
        rec, tune, tuned, song = await _st.midi_tune_plan(
            track_id, get_store().get_track(track_id), path_obj, src_ext, subsong)
        key = _st.midi_cache_key(track_id, rec, tune, sfp)
        return await _st.live_wav_feed(
            track_id, format_type="midi", subsong=tune, key=key,
            render_fn=lambda: _st._render_midi(path_obj, live_key=key, song_args=song),
            cache_kw={"soundfont_path": sfp, "tuned": tuned})
    if src_ext in _TRACKER_EXTS and src_ext != ".imf":
        # A module libopenmpt plays (not one a uade name routes to uade): its
        # render as it grows — the Amiga resampler (2.3.0) made a whole
        # render about 12× slower to wait on.
        if _st._render_ident(track_path)[1]:
            return None
        key = _cache_key(track_id, "tracker", subsong=subsong)
        return await _st.live_wav_feed(
            track_id, format_type="tracker", subsong=subsong, key=key,
            render_fn=lambda: _st._render_tracker(path_obj, subsong=subsong, live_key=key))
    if src_ext in _UADE_EXTS:
        base = await _st._uade_resolve_base(track_id, None, path_obj, subsong)
        key = _st.uade_cache_key(track_id, subsong, base)
        return await _st.live_wav_feed(
            track_id, format_type="uade", subsong=subsong, key=key,
            render_fn=lambda: _st._render_uade(path_obj, subsong=subsong, live_key=key,
                                               subsong_base=base),
            cache_kw={"variant": _st.uade_cache_variant(subsong, base)})
    var = _st._gme_variant(src_ext)
    key = _cache_key(track_id, "gme", subsong=subsong, variant=var)
    return await _st.live_wav_feed(
        track_id, format_type="gme", subsong=subsong, key=key,
        render_fn=lambda: _st._render_gme(path_obj, subsong=_st.gme_slot(track_id, subsong),
                                          live_key=key),
        cache_kw={"variant": var} if var else None)


async def prepare_source_for_stream(
    *,
    track_id: str,
    track_path: str,
    subsong: int = 0,
) -> tuple[Path, str]:
    """Return ``(path, effective_codec)`` for the cast / DLNA / AirPlay
    transcode pipeline.

    For ffmpeg-native sources (MP3, FLAC, DSD, ALAC, …) this returns
    ``(Path(track_path), <ext>)`` unchanged.

    For rendered formats (SID, MIDI, tracker, GME), this runs the right
    renderer (cached via ``conversion_cache.get_or_render`` so a second
    play hits the on-disk cache) and returns the resulting WAV path
    with ``effective_codec = "wav"``.  The PSF family (a Dreamcast ``.dsf``
    rip included), SNDH, YM, SC68, AdLib / IMF and the uade family (suffix
    and prefix-form names, a SidMon ``.sid``) render through the web
    player's own dispatch (``stream.chip_family`` / ``render_chip_family``),
    under the keys a web play renders them to.

    ``subsong`` is honoured for SID / tracker / GME; ignored for MIDI
    and other single-track formats.

    Raises ``FileNotFoundError`` if the source doesn't exist on disk (the
    caller maps it to 410); the underlying ``_render_*`` helpers raise
    ``HTTPException(501, "<binary> not installed")`` when the required renderer
    binary is missing, which cast_stream re-raises unchanged.
    """
    wire = int(subsong or 0)
    path_obj, src_ext, subsong = await _render_input(track_id, track_path, subsong)

    one = one_tune_route(track_id, track_path)
    if one is not None:
        # MDX, SunVox, MGSDRV, GoatTracker, FamiTracker, DefleMask, C64 Sidplayer, Sawteeth,
        # xmprender's modules: their own renderer
        # (stream's PSF route), under the cache key a web play renders to —
        # per tune for a GoatTracker song / FamiTracker module with several.
        from soniqboom.api.stream import _psf_tuned, _render_psf, _route_variant
        from soniqboom.core.store import get_store
        tuned = _psf_tuned(one, get_store().get_track(track_id))
        tune = int(subsong or 0) if tuned else 0
        variant = await asyncio.to_thread(_route_variant, path_obj)
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="psf", subsong=tune, variant=variant, tuned=tuned,
            render_fn=lambda: _render_psf(path_obj, tune),
        )
        return cached_path, "wav"

    from soniqboom.api import stream as _st
    c64 = (src_ext in _SID_EXTS
           and await asyncio.to_thread(_st._is_c64_sid, path_obj))   # (SidMon: uade)
    if c64:
        # Late import — keeps the cast modules independently loadable
        # even if the SID renderer fails to import for any reason
        # (sidplayfp not installed, HVSC unconfigured, etc.).
        from soniqboom.api.stream import _render_sid
        from soniqboom.config import settings
        # We don't have a per-tune target_dur here without an HVSC
        # lookup; let _render_sid honour its own settings default.
        target_dur = int(getattr(settings, "sid_default_duration", 180))
        stereo = _st.sid_stereo_by_id(track_id)     # (a 2SID / 3SID tune: stereo)
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="sid", subsong=subsong,
            duration=target_dur, variant="st" if stereo else None,
            render_fn=lambda: _render_sid(path_obj, subsong=subsong, duration=target_dur,
                                          stereo=stereo),
        )
        return cached_path, "wav"

    if src_ext in _MIDI_EXTS or (src_ext == ".mus" and await asyncio.to_thread(
            _is_dmx_mus, track_id, track_path, src_ext)):
        from soniqboom.api.stream import _render_midi, midi_tune_plan, midi_variant_async
        from soniqboom.core.store import get_store
        sfp = await midi_variant_async(path_obj)
        # (tune ``subsong`` of an XMIDI file holding several songs)
        _rec, tune, tuned, song = await midi_tune_plan(
            track_id, get_store().get_track(track_id), path_obj, src_ext, subsong)
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="midi", subsong=tune,
            render_fn=lambda: _render_midi(path_obj, song_args=song),
            soundfont_path=sfp, tuned=tuned,
        )
        return cached_path, "wav"

    if src_ext in _HVL_EXTS:
        # HivelyTracker → bundled hvl2wav (neither uade123 nor openmpt123
        # decodes HVL).  Checked BEFORE uade + tracker (the ext also appears
        # in the broader scanner tracker set).
        from soniqboom.api.stream import _render_hvl
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="hvl", subsong=subsong,
            render_fn=lambda: _render_hvl(path_obj, subsong=subsong),
        )
        return cached_path, "wav"

    if src_ext in _UADE_EXTS:
        # AHX → uade123.  Must be checked BEFORE the tracker branch — the
        # extension also appears in the broader tracker set used by the
        # library scanner, but openmpt123 can't decode it.
        from soniqboom.api.stream import (
            _render_uade, _uade_resolve_base, uade_cache_variant,
        )
        base = await _uade_resolve_base(track_id, None, path_obj, subsong)
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="uade", subsong=subsong,
            render_fn=lambda: _render_uade(path_obj, subsong=subsong, subsong_base=base),
            variant=uade_cache_variant(subsong, base),
        )
        return cached_path, "wav"

    # The families only the web player's dispatch knew until 2.3.0 — PSF,
    # SNDH, YM, SC68, AdLib / IMF (an id / Apogee ``.imf`` is AdLib, told
    # by content), the uade family: in ``stream_track``'s order, before the
    # trackers (a uade prefix-form name never takes a tracker suffix).
    from soniqboom.core.data import get_track
    track = await get_track(track_id)
    ident, uade_named = _st._render_ident(
        (getattr(track, "path", None) or track_path), track)
    # An Oktalyzer module cut short (core/oktalyzer.py): uade never starts
    # playing one — libopenmpt renders it, as the web player's play does
    # (``stream.okt_cut_route``: this copy read, a share's file too); one
    # with no sample data answers 415.
    okt = await asyncio.to_thread(_st.okt_cut_route, ident, uade_named, path_obj)
    if okt is not None:
        await _st.okt_cut_answer(track_id, okt, path_obj)
    if okt is not None or (ident == ".okt" and src_ext != ".okt"):
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="tracker", subsong=subsong,
            render_fn=lambda: _st._render_tracker(path_obj, subsong=subsong),
        )
        from soniqboom.core.conversion_cache import _cache_key
        if len(_CHIP_KEYS) >= _CHIP_KEYS_MAX:
            _CHIP_KEYS.clear()
        # (its very key, for ``rendered_cache_key`` — the record may not say)
        _CHIP_KEYS[(track_id, wire)] = _cache_key(track_id, "tracker", subsong=subsong)
        return cached_path, "wav"
    fam = await _st.chip_family(ident, path_obj, uade_named, track, c64=c64)
    if fam is not None:
        idx = (_st.tune_index(track_id, track, wire or None)
               if src_ext in _SID_EXTS else subsong)       # (a SidMon .sid: by its tune)
        # (what the render finds out about the file — a player that crashes in
        # it — is the track's, as after a play in the browser)
        from soniqboom.core import unplayable
        with unplayable.playing(
                track_id, path_obj, bare=idx == _st.tune_index(track_id, track, None),
                remote=is_remote_path(str(getattr(track, "path", None) or track_path))):
            cached_path, key = await _st.render_chip_family(
                fam, track_id, path_obj, ident, idx, track=track)
        if len(_CHIP_KEYS) >= _CHIP_KEYS_MAX:
            _CHIP_KEYS.clear()
        _CHIP_KEYS[(track_id, wire)] = key
        return cached_path, "wav"

    if src_ext in _TRACKER_EXTS:
        from soniqboom.api.stream import _render_tracker
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="tracker", subsong=subsong,
            render_fn=lambda: _render_tracker(path_obj, subsong=subsong),
        )
        return cached_path, "wav"

    if src_ext in _GME_EXTS:
        from soniqboom.api.stream import _gme_variant, _render_gme, gme_slot
        cached_path, _hit = await get_or_render(
            track_id=track_id, format_type="gme", subsong=subsong,
            variant=_gme_variant(src_ext),
            render_fn=lambda: _render_gme(path_obj, subsong=gme_slot(track_id, subsong)),
        )
        return cached_path, "wav"

    # Non-rendered source — ffmpeg can handle it directly.
    return path_obj, src_ext.lstrip(".") or "?"
