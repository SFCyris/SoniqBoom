# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The voices of a chip tune: per-voice VU meters for libgme chiptunes and
AdLib / OPL tunes, and the voice mixer's renders (mute / solo, per-voice
scopes) for those and C64 SID.

Per-voice VU (``request_chip_vu``)
----------------------------------
A libgme or AdLib play registers its render here (``note_chip_vu_wanted``,
from ``stream.stream_track``).  The pass that builds the sidecar starts only
when ``GET /api/tracks/{id}/vu`` asks for it — the web now-playing meter, for
the track that is playing, with the meter on — once the track was first
served ``_MIN_PLAYED_S`` ago and its render is cached; then it waits
``_START_DELAY_S`` (the next-track prewarm goes first) and runs in the
background priority gate at ``PRIO_VU``, the lowest: never a playback slot.

* libgme (``core.gme_voices``): one render per voice with only that voice
  heard, on the cached render's timeline, in slices of ``_GME_SLICE_S`` of
  audio per slot hold, so a queued prewarm waits at most one slice.
* AdLib / OPL (``native/oplvoices``): one pass of AdPlug's player through
  the same Nuked OPL3 core adplay renders with, reading each channel's share
  of the mix after every sample.

The sidecar goes beside the cached WAV (``<key>.vu``), with the voice names
(``docs/vu-cache-format.md``).  A pass is dropped when the meter stopped
asking for ``_POLL_FRESH_S`` (the listener moved on); one that ran without a
result is remembered (``skipped``) for ``_SKIP_TTL_S``.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger(__name__)

_MIN_PLAYED_S = 3.0
_START_DELAY_S = 4.0
# The web player's re-ask ladder for these meters is the Amiga one
# (frontend/js/vu/vumr.js AMIGA_VU_RETRY_MS: every rung ≤ 15 s), so a pass
# counts as wanted while the meter asked within this window.
_POLL_FRESH_S = 20.0
_SKIP_TTL_S = 3600.0
_WANTED_MAX = 64
# Longest tune given meters: a Mega Drive VGM renders at ~17x real time per
# voice, eight voices — a 15-minute tune costs ~7 minutes of one core.
_MAX_TUNE_S = 900.0
_GME_SLICE_S = 20.0
# A pass under way stops only when the meter has not asked for this long (the
# player's ladder ends ~164 s after its first ask; a long Mega Drive VGM needs
# minutes): the sidecar is then there for the next play.
_RUNNING_FRESH_S = 600.0
_OPL_TIMEOUT_S = 300.0

# poll key ("<family>:<id>:<subsong>") → entry dict
_WANTED: "OrderedDict[str, dict]" = OrderedDict()
_LAST_POLL: "OrderedDict[str, float]" = OrderedDict()
_SKIPPED: "OrderedDict[str, float]" = OrderedDict()
_INFLIGHT: set = set()


async def _owned(fn, *args):
    """``fn(*args)`` in a worker thread, for work on a libgme emulator (or a
    file) the caller frees afterwards: a cancel waits for the thread to
    return before it propagates — an emulator is never deleted under a
    running ``gme_play`` (a crash: "pure virtual function called")."""
    fut = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError as cancel:
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                continue
            except BaseException:                       # noqa: BLE001
                break
        raise cancel


def _poll_key(family: str, track_id: str, subsong: int) -> str:
    return f"{family}:{track_id}:{int(subsong)}"


def _chip_key(track_id: str, subsong: int) -> "str | None":
    """The poll key of a registered chip render of this tune (gme / adlib /
    imf), or None."""
    for fam in ("gme", "adlib", "imf"):
        k = _poll_key(fam, track_id, subsong)
        if k in _WANTED or k in _SKIPPED:
            return k
    return None


def note_chip_vu_wanted(family: str, track_id: str, subsong: int, cache_key: str,
                        src_path, zip_pin_id: "str | None" = None) -> None:
    """Register a libgme (``family`` "gme") or AdLib ("adlib" / "imf")
    render served for ``track_id`` tune ``subsong`` under ``cache_key`` —
    the per-voice pass may be asked for later.  A dict write."""
    note_voice_source(family, track_id, subsong, cache_key, src_path, zip_pin_id)
    key = _poll_key(family, track_id, subsong)
    prev = _WANTED.get(key)
    _WANTED[key] = {
        "family": family, "track_id": track_id, "subsong": int(subsong),
        "cache_key": cache_key, "src": Path(src_path), "pin": zip_pin_id,
        "served_at": prev["served_at"] if prev else time.monotonic(),
    }
    _WANTED.move_to_end(key)
    while len(_WANTED) > _WANTED_MAX:
        _WANTED.popitem(last=False)


def _still_wanted(key: str, window: float = _POLL_FRESH_S) -> bool:
    t = _LAST_POLL.get(key)
    return t is not None and time.monotonic() - t <= window


def _note_skipped(key: str) -> None:
    _SKIPPED[key] = time.monotonic()
    _SKIPPED.move_to_end(key)
    while len(_SKIPPED) > 256:
        _SKIPPED.popitem(last=False)


def chip_vu_skipped_reason(track_id: str, subsong: int) -> "str | None":
    """``"skipped"`` when this tune's per-voice pass ran without a sidecar
    within ``_SKIP_TTL_S``; ``"unsupported"`` when this server can't make
    one for a registered render (libgme without the voice API, no
    oplvoices, a render libgme didn't make); else None."""
    for fam in ("gme", "adlib", "imf"):
        key = _poll_key(fam, track_id, subsong)
        t = _SKIPPED.get(key)
        if t is not None:
            if time.monotonic() - t < _SKIP_TTL_S:
                return "skipped"
            _SKIPPED.pop(key, None)
        ent = _WANTED.get(key)
        if ent is not None and not _family_supported(ent):
            return "unsupported"
    return None


def _adlib_len_arg() -> str:
    """oplvoices' ``-t``: the longest an AdLib render plays
    (``stream._ADLIB_MAX_S``), so a tune the render stopped at that cap
    measures the same length here — the subsong match — and its voices end
    where its mix does."""
    from soniqboom.api import stream as _s
    return str(int(_s._ADLIB_MAX_S))


def _oplvoices_binary() -> "str | None":
    from soniqboom.api import stream as _s
    return _s._find_renderer(getattr(_s.settings, "oplvoices_path", "") or "", "oplvoices")


def _family_supported(ent: dict) -> bool:
    if ent["family"] == "gme":
        from soniqboom.core import gme_voices
        from soniqboom.core.conversion_cache import libgme_render_keys
        # (libgme's render: also a VGM / VGZ / NSFe's own key — a KSS that
        # kssrender plays has its own variant key, not libgme's render)
        return (gme_voices.is_available()
                and ent["cache_key"] in libgme_render_keys(ent["track_id"], ent["subsong"]))
    return _oplvoices_binary() is not None


def request_chip_vu(track_id: str, subsong: int) -> bool:
    """Start the per-voice pass of a libgme / AdLib render this server served
    (GET /vu calls it on a sidecar miss).  False when none was served for
    the tune.  Every call marks the tune as still wanted."""
    key = None
    for fam in ("gme", "adlib", "imf"):
        k = _poll_key(fam, track_id, subsong)
        if k in _WANTED:
            key = k
            break
    if (key is None or chip_vu_skipped_reason(track_id, subsong) is not None
            or not _family_supported(_WANTED[key])):
        return False
    now = time.monotonic()
    _LAST_POLL[key] = now
    _LAST_POLL.move_to_end(key)
    while len(_LAST_POLL) > _WANTED_MAX:
        _LAST_POLL.popitem(last=False)
    ent = _WANTED[key]
    if now - ent["served_at"] < _MIN_PLAYED_S or key in _INFLIGHT:
        return True
    _INFLIGHT.add(key)
    from soniqboom.api import stream as _s
    _s._bg_keep(asyncio.ensure_future(_run_chip_vu(key, dict(ent))))
    return True


# ── libgme ─────────────────────────────────────────────────────────────────

def gme_inputs(path: Path, subsong: int,
               raw: "bytes | None" = None) -> "tuple[bytes, float, float | None] | None":
    """``(data, duration, fade_at)`` exactly as ``stream._render_gme`` hands
    them to libgme for this tune, or None when libgme doesn't make its
    render (a KSS kssrender plays, a VGM for chips libgme lacks, no libgme).
    Keep in step with ``_render_gme``.  Blocking (reads the file)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import gme_render
    ext = path.suffix.lower()
    if not gme_render.is_available():
        return None
    if ext == ".kss" and _s._gme_variant(ext):
        return None
    data = path.read_bytes() if raw is None else raw
    if ext in (".vgm", ".vgz") and gme_render.vgm_bytes_need_other_engine(data):
        return None
    duration = float(_s.settings.sid_default_duration)
    if ext == ".gym":
        data = gme_render.unpack_gym(data)
        secs = gme_render.gym_seconds(data)
        if secs:
            duration = float(min(3600, int(secs) + 1 + 8))
        return data, duration, None
    duration, fade_at = gme_render.render_plan(data, subsong, duration)
    return data, duration, fade_at


def _gme_slot(track_id, subsong: int) -> int:
    """The libgme song slot tune ``subsong`` of ``track_id`` plays, as
    playback hands it to libgme (``stream.gme_slot``: a HES / KSS file's
    ``tune_slots`` entry, else the index) — every libgme render here (the
    meter's pass, the mixer's renders, gmemix) is of that slot.  The tune
    index stays the key (the wire, the cache keys); only libgme gets the
    slot."""
    from soniqboom.api import stream as _s
    return _s.gme_slot(track_id, int(subsong))


async def _gme_inputs_async(path: Path, subsong: int):
    """``gme_inputs`` with only the file read on the playback I/O pool (its
    mount turn); the plan (GYM inflation, libgme's lengths) in a worker."""
    from soniqboom.api import stream as _s
    raw = await _s._pb_at(path, path.read_bytes)
    return await asyncio.to_thread(gme_inputs, path, subsong, raw)


def _wav_frames(wav: Path) -> int:
    """Frames of the 44.1 kHz 16-bit stereo cached render ``wav``."""
    from soniqboom.api import stream as _s
    return int(round(_s._wav_audio_seconds(wav) * 44100))


async def _gme_vu(ent: dict, wav: Path, key: str) -> "object | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        return None
    slot = _gme_slot(ent.get("track_id"), ent["subsong"])
    try:
        inputs = await _gme_inputs_async(ent["src"], slot)
    except (OSError, ValueError):
        return None
    if inputs is None:
        return None
    data, duration, fade_at = inputs
    ref_frames = await asyncio.to_thread(_wav_frames, wav)
    if ref_frames <= 0 or ref_frames > _MAX_TUNE_S * 44100:
        return None
    async with _s._bg_render_sem.slot(_s.PRIO_VU):
        lead = await _owned(gme_voices.lead_in_frames, data, slot)
    if lead is None:
        return None
    builder = await _owned(functools.partial(
        gme_voices.VuBuilder, data, slot, ref_frames=ref_frames,
        fade_at_ms=gme_voices.fade_ms(duration, fade_at), lead_in=lead))
    try:
        while not builder.done:
            async with _s._bg_render_sem.slot(_s.PRIO_VU):
                if not _still_wanted(key, _RUNNING_FRESH_S):
                    return None
                await _owned(builder.step, _GME_SLICE_S)
        return builder.result()
    finally:
        builder.close()


# ── AdLib / OPL ───────────────────────────────────────────────────────────

def _adlib_rate() -> int:
    """The rate adplay renders at for the reference (``stream._adlib_cmd``):
    the OPL chip's own, resampled by ffmpeg — or 44.1 kHz straight when there
    is no ffmpeg / interpreter for the pipeline."""
    from soniqboom.api import stream as _s
    from soniqboom.core.merger import _is_bundled
    if not shutil.which(_s.settings.ffmpeg_path or "ffmpeg") or _is_bundled():
        return 44100
    return _s._OPL_NATIVE_RATE


def _adlib_source(path: Path) -> "tuple[Path, Path | None] | None":
    """What adplay renders for ``path`` (``_render_adlib``'s DRO v1 → v2
    rewrite) and the temp file to remove; None for an Imago Orpheus
    ``.imf`` (a tracker module).  Blocking."""
    from soniqboom.api import stream as _s
    with open(path, "rb") as fh:
        head = fh.read(64)
    if path.suffix.lower() == ".imf" and len(head) >= 64 and head[60:64] == b"IM10":
        return None
    if head[:8] != b"DBRAWOPL" or _s._dro_is_v2(head):
        return path, None
    v2 = _s._dro_v1_to_v2(path.read_bytes())
    fd, name = tempfile.mkstemp(dir=str(_s._rtmp()), suffix=".dro")
    with os.fdopen(fd, "wb") as fh:
        fh.write(v2)
    return Path(name), Path(name)


async def _run_tool(cmd: "list[str]", timeout: float) -> "tuple[int, str]":
    from soniqboom.api import stream as _s
    import asyncio.subprocess as asp
    proc = await _s._spawn_render(cmd, stdout=asp.PIPE, stderr=asp.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        _s._kill_render_proc(proc)
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except BaseException:                           # noqa: BLE001
            pass
        raise
    return proc.returncode, (out or b"").decode("utf-8", "replace")


def _tool_seconds(text: str) -> float:
    m = re.search(r"^seconds=([0-9.]+)", text, re.M)
    return float(m.group(1)) if m else 0.0


async def _opl_vu(ent: dict, wav: Path, key: str) -> "bytes | None":
    """The VUMR the oplvoices pass writes for this tune (the subsong whose
    length matches the cached render: ``_render_adlib`` plays the first
    audible one of a file whose first is empty)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import openmpt_vu
    binary = _oplvoices_binary()
    if not binary:
        return None
    try:
        src = await _s._pb_at(ent["src"], _adlib_source, ent["src"])
    except (OSError, ValueError):
        return None
    if src is None:
        return None
    render_path, tmp_src = src
    work = Path(tempfile.mkdtemp(prefix="sboplvu", dir=str(_s._rtmp())))
    try:
        want_s = await asyncio.to_thread(_s._wav_audio_seconds, wav)
        if not (0 < want_s <= _MAX_TUNE_S):
            return None
        rate = _adlib_rate()
        subsong = ent["subsong"]
        tries = [subsong] + (list(range(1, _s._ADLIB_MAX_SUBSONG_PROBE + 1)) if subsong == 0 else [])
        for ss in tries:
            out = work / f"s{ss}.vu"
            cmd = [binary, "-r", str(rate), "-t", _adlib_len_arg(), "-v", str(out)]
            if ss > 0:
                cmd += ["-s", str(ss)]
            cmd.append(str(render_path))
            async with _s._bg_render_sem.slot(_s.PRIO_VU):
                if not _still_wanted(key):
                    return None
                code, text = await _run_tool(cmd, _OPL_TIMEOUT_S)
            if -code in _s._CRASH_SIGNUMS:
                log.info("oplvoices crashed (signal %d) on %s: no per-channel levels", -code, key)
                return None                 # (it would on every subsong tried)
            got = _tool_seconds(text)
            # (the resampled reference is within a frame of the native length)
            if abs(got - want_s) > 0.05:
                continue
            if code != 0 or not out.is_file():
                return None
            raw = out.read_bytes()
            openmpt_vu.parse_and_validate_vumr(raw, allow_names=True, max_frames=240 * 3600)
            _note_adlib_subsong(ent["cache_key"], subsong, ss)
            return raw
        return None
    except (OSError, ValueError, asyncio.TimeoutError):
        log.debug("oplvoices VU pass failed for %s", key, exc_info=True)
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if tmp_src is not None:
            tmp_src.unlink(missing_ok=True)


# ── the pass ────────────────────────────────────────────────────────────────

async def _run_chip_vu(key: str, ent: dict) -> None:
    from soniqboom.api import stream as _s
    from soniqboom.core import openmpt_vu
    from soniqboom.core.conversion_cache import (
        get_cached, inflight_event, pin as _pin, unpin as _unpin,
    )
    cache_key = ent["cache_key"]
    pinned = attempted = wrote = False
    if ent.get("pin"):
        _s._zip_pin(ent["pin"])
    try:
        ev = inflight_event(cache_key)
        if ev is not None:
            await ev.wait()
        wav = await get_cached(cache_key)
        if wav is None:
            return                          # not cached (yet): a later ask tries again
        vu_path = wav.with_suffix(".vu")

        def _state() -> str:
            if vu_path.exists():
                return "done"
            return "go" if Path(ent["src"]).exists() else "gone"
        st = await _s._pb_at(ent["src"], _state)
        if st != "go":
            attempted = st == "gone"        # (a source gone: say "skipped", not "loading")
            return
        _pin(cache_key)
        pinned = True
        if _START_DELAY_S > 0:
            await asyncio.sleep(_START_DELAY_S)
        if not _still_wanted(key):
            return
        attempted = True
        t0 = time.monotonic()
        if ent["family"] == "gme":
            result = await _gme_vu(ent, wav, key)
            if result is not None:
                await asyncio.to_thread(openmpt_vu.write_sidecar, vu_path, result)
                wrote = True
        else:
            raw = await _opl_vu(ent, wav, key)
            if raw is not None:
                await asyncio.to_thread(openmpt_vu.write_sidecar_bytes, vu_path, raw)
                wrote = True
        if wrote:
            log.info("chip VU: wrote the per-voice sidecar of %s (%.1f s)",
                     cache_key, time.monotonic() - t0)
        elif not _still_wanted(key):
            attempted = False               # dropped (the listener left): not a verdict
    except Exception:                                   # noqa: BLE001
        log.debug("chip VU pass failed for %s", key, exc_info=True)
    finally:
        if pinned:
            _unpin(cache_key)
        if ent.get("pin"):
            try:
                _s._zip_unpin(ent["pin"])
            except Exception:                           # noqa: BLE001
                pass
        if attempted:
            _WANTED.pop(key, None)
            if not wrote:
                _note_skipped(key)
        _INFLIGHT.discard(key)


# ── The voice mixer ─────────────────────────────────────────────────────────
#
# Mute / solo and per-voice scopes in the player (frontend/js/voices/).  The
# cached render stays the reference: muting plays ANOTHER render of the tune —
# the same engine with the muted voices switched off inside the emulation —
# which the browser plays in place of the reference from the same position
# while a voice is muted.  Scopes are renders of each voice on its own.  Both
# are made on ask, for the tune being played (``note_voice_source``), as
# temp files of this server's render folder, kept while the browser reads
# them (``_JOB_IDLE_S``), never cached:
#
#   family  mix (mute / solo)                       scope (each voice alone)
#   gme     core/gmemix (below): libgme's render     libgme, one render per voice
#           (gme_mute_voices, on the reference
#           timeline: core/gme_voices) from the
#           checkpoint before the playhead; without
#           it (the macOS app), from the start
#   adlib   oplvoices --serve (below): -m's render   oplvoices -c (each channel's
#           (the reference mix without the muted     share of the mix)
#           channels' terms) from the checkpoint
#           before the playhead, resampled as the
#           reference is; without (oplvoices < 1.1)
#           oplvoices -m from the start
#   sid     sidmix (below): the tune from the       sidplayfp, two voices muted
#           checkpoint before the playhead with     (the per-voice meter's renders)
#           those voices muted (its filter and
#           mixer act on the voices still heard);
#           without sidmix, sidplayfp -u<n> from
#           the start
#   tracker core/trackmix (below): libopenmpt as     libopenmpt, one render per
#           openmpt123 renders the reference, the   channel with the others
#           channels left out muted, from the       muted, at the scope rate
#           checkpoint before the playhead; without
#           it (the macOS app), from the start
#
# They run in the background gate: a mix at PRIO_NEXT (it is being listened
# to), scopes at PRIO_VU (cosmetic) — never a playback slot.  A mix from a
# checkpoint run does not: the run and its branches are one process group at
# a lower CPU priority (``--nice``), so a Mute never waits for a slot (below).
# A branch that fails, before or after it started, gives way to the render
# from the start (never an error the mixer shows).

MIX_RATE = 44100
_JOB_IDLE_S = 45.0
_JOBS_MAX = 8
_SLICE_S = 10.0
_WAIT_S = 8.0

# (track_id, subsong) → {"family", "cache_key", "src", "pin", "duration"}
_SOURCES: "OrderedDict[tuple, dict]" = OrderedDict()
_SOURCES_MAX = 64
_JOBS: "OrderedDict[tuple, _Job]" = OrderedDict()


def note_voice_source(family: str, track_id: str, subsong: int, cache_key: str,
                      src_path, zip_pin_id: "str | None" = None, *,
                      duration: "float | None" = None) -> None:
    """Remember what a play of ``track_id`` tune ``subsong`` rendered (the
    voice mixer renders from the same source).  A dict write."""
    k = (track_id, int(subsong))
    prev = _SOURCES.get(k)
    _SOURCES[k] = {"family": "adlib" if family == "imf" else family,
                   "cache_key": cache_key, "src": Path(src_path), "pin": zip_pin_id,
                   "duration": duration, "track_id": track_id,
                   # (when this render of the tune was first asked for: how long it has played)
                   "noted_at": (prev["noted_at"] if prev and prev.get("cache_key") == cache_key
                                and prev.get("noted_at") else time.monotonic())}
    _SOURCES.move_to_end(k)
    while len(_SOURCES) > _SOURCES_MAX:
        _SOURCES.popitem(last=False)


class _Job:
    """One render of the voice mixer, written to temp files as it renders.
    ``files``: (path, data offset, bytes per file frame, file frames per
    job frame); ``mix``: one file of interleaved PCM at ``rate``; ``scope``:
    one file per voice, read as mono (a file's first channel) at ``rate``."""

    def __init__(self, key: tuple, kind: str, rate: int, channels: int):
        self.key, self.kind, self.rate, self.channels = key, kind, rate, channels
        self.work = Path(tempfile.mkdtemp(prefix="sbvoices", dir=_render_dir()))
        self.files: "list[tuple[Path, int, int, int]]" = []
        self.ready = 0                # frames rendered (in-process writers)
        self.measure = False          # ready from the file sizes (subprocess writers)
        self.total: "int | None" = None
        self.done = False
        self.error: "str | None" = None
        self.last = time.monotonic()
        self.task: "asyncio.Future | None" = None
        self.pins = 0                 # users reading its files (never swept meanwhile)
        self.dur: "int | None" = None  # a SID job: the length it renders (s)
        self.chips: "int | None" = None  # a SID job: the SID chips it renders for
        # A sidmix mix: its file starts at this frame of the tune (the
        # checkpoint it was branched from); None until the branch has started.
        self.base: "int | None" = 0
        self.sidmix = False
        self.sidmix_at: "int | None" = None  # the frame its branch is asked for (pre-roll in)
        self.fmt = "s16"              # a mix's samples: "s16", or "f32" (a tracker's: its reference's)
        self.cache_key: "str | None" = None   # the render it was made for (``_start_job``)
        self.slot: "int | None" = None        # … a libgme one: the song slot (``_gme_slot``)
        self.pace_to = 1 << 62        # a tracker mix: renders no further than this frame
        # A tracker scope job: per channel, window index → int16 mono
        # (``_tracker_scope_job``); ``wf`` frames a window, ``focus`` (playhead
        # frame, first and last channel shown), ``wake`` (a new focus).
        self.wins: "list[dict] | None" = None
        self.wf = 1
        self.focus: "tuple | None" = None
        self.wake = asyncio.Event()

    def frames_ready(self) -> int:
        """Frames every voice can be read to.  A mix: its render's.  A scope
        made by renders of their own (a SID's, one per voice): the furthest
        any has got — a voice whose render hasn't reached a frame, or hasn't
        started (they wait for background render slots one after another: 9
        of them for a 3SID tune), reads silent there (``read``), so the voices
        already rendering show without waiting for the last one to start."""
        if self.wins is not None:
            return self.total or 0
        if not self.measure:
            return self.ready
        started = [f for f in self.files if f is not None]
        if not started or (self.kind != "scope" and len(started) < len(self.files)):
            return 0                    # (a render not started yet)
        n = None
        for path, off, fb, dec in started:
            try:
                k = max(0, (path.stat().st_size - off) // fb) // dec
            except OSError:
                k = 0
            n = k if n is None else (max(n, k) if self.kind == "scope" else min(n, k))
        n = (n or 0) + (self.base or 0)
        return n if self.total is None else min(n, self.total)

    def win_has(self, v: int, start: int, end: int) -> bool:
        """A tracker scope job: has voice ``v`` every window over frames
        [start, end)?"""
        if self.wins is None or end <= start:
            return False
        w = self.wins[v]
        return all(k in w for k in range(max(0, start) // self.wf, (end - 1) // self.wf + 1))

    def covered(self, end: int, start: "int | None" = None) -> bool:
        """Has every voice been rendered up to frame ``end`` (a scope made by
        renders of their own — ``frames_ready`` goes by the furthest one;
        a tracker scope job: over [``start``, ``end``))?"""
        if self.wins is not None:
            return all(self.win_has(v, start or 0, end) for v in range(len(self.wins)))
        if not self.measure or self.kind != "scope":
            return True
        if not self.files or any(f is None for f in self.files):
            return False
        for path, off, fb, dec in self.files:
            try:
                if max(0, (path.stat().st_size - off) // fb) // dec < end:
                    return False
            except OSError:
                return False
        return True

    def read(self, start: int, count: int) -> bytes:
        """Frames [start, start + count): a mix interleaved, a scope one
        voice after another (planar).  Blocking."""
        import array
        if self.wins is not None:
            parts = []
            for w in self.wins:
                buf = bytearray(2 * count)
                f = start
                while f < start + count:
                    k, off = divmod(f, self.wf)
                    take = min(self.wf - off, start + count - f)
                    seg = w.get(k)
                    if seg is not None:
                        chunk = seg[2 * off:2 * (off + take)]
                        buf[2 * (f - start):2 * (f - start) + len(chunk)] = chunk
                    f += take
                parts.append(bytes(buf))
            return b"".join(parts)
        out = []
        rel = start - (self.base or 0)
        pad = min(count, max(0, -rel))         # (frames before the file's first: silence)
        rel = max(0, rel)
        for ent in self.files:
            if ent is None:
                out.append(bytes(count * 2 * (self.channels if self.kind == "mix" else 1)))
                continue
            path, off, fb, dec = ent
            span = (count - pad) * fb * dec
            try:
                with open(path, "rb") as fh:
                    fh.seek(off + rel * fb * dec)
                    raw = fh.read(span).ljust(span, b"\0")
            except OSError:
                raw = bytes(span)
            if pad:
                raw = bytes(pad * fb * dec) + raw
            if self.kind == "scope" and (dec > 1 or fb > 2):
                a = array.array("h")
                a.frombytes(raw)        # (little-endian PCM in and out: a slice keeps the bytes)
                raw = a[0::dec * (fb // 2)].tobytes()
            out.append(raw)
        return b"".join(out)

    def close(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        shutil.rmtree(self.work, ignore_errors=True)


def _render_dir() -> str:
    from soniqboom.core import render_tmp
    return str(render_tmp.tmp_dir())


def _sweep_jobs() -> None:
    now = time.monotonic()
    for k, job in list(_JOBS.items()):
        if now - job.last > _JOB_IDLE_S and not job.pins:
            _JOBS.pop(k, None)
            job.close()
    for k in [k for k, j in _JOBS.items() if not j.pins][:max(0, len(_JOBS) - _JOBS_MAX)]:
        _JOBS.pop(k).close()
    for k, run in list(_SIDMIX_RUNS.items()):
        # (idle: no ask for _SIDMIX_IDLE_S — or, a tune longer than that, for
        # its length and a minute: a run started ahead as it began to play is
        # still there for a first Mute late in it)
        idle = max(_SIDMIX_IDLE_S, (run.total or 0) / (
            _TRACKER_RATE if run.name == "trackmix" else MIX_RATE) + 60.0)
        if run.gone() or now - run.last > idle:
            _SIDMIX_RUNS.pop(k, None)
            # (a run whose own process died: a branch still rendering a mix
            # being heard renders on — only an idle run's group is killed)
            run.close(kill=not run.gone())


_SWEEPER: "asyncio.Future | None" = None


def _ensure_sweeper() -> None:
    """Remove idle renders (and their temp files) while any exist: the
    browser stops asking when the listener moves on, and nothing else would
    come by to sweep."""
    global _SWEEPER
    if _SWEEPER is not None and not _SWEEPER.done():
        return

    async def run():
        while _JOBS or _SIDMIX_RUNS:
            await asyncio.sleep(_JOB_IDLE_S / 3)
            _sweep_jobs()
    from soniqboom.api import stream as _s
    _SWEEPER = asyncio.ensure_future(run())
    _s._bg_keep(_SWEEPER)


def _voice_family(track) -> "str | None":
    """Which voice mixer plays this track: "gme", "adlib", "sid", "tracker"
    or None — as playback routes it (``stream._render_ident``; a module uade
    plays — an Amiga prefix name, a ``.mod`` the scan found to be uade's — is
    None: uade has no channel mutes)."""
    from soniqboom.api import stream as _s
    fmt = str(getattr(track, "format", "") or "")
    if fmt.split("/")[0].strip() == "SID":
        return "sid"
    if fmt == "Imago Orpheus":
        return None              # (a tracker ``.imf``: no AdLib tune, and not libopenmpt's route)
    try:
        ext, uade_named = _s._render_ident(getattr(track, "path", "") or "", track)
    except Exception:                                   # noqa: BLE001
        return None
    if uade_named:
        return None
    if ext in _s._GME_EXTS_STREAM:
        return "gme"
    if ext in _s._ADLIB_EXTS or ext == ".imf":
        return "adlib"
    if ext in _s._TRACKER_EXTS:
        return "tracker"
    return None


def _sidecar(track_id: str, subsong: int) -> "Path | None":
    from soniqboom.core.conversion_cache import get_vu_sidecar_path
    return get_vu_sidecar_path(track_id, subsong)


def _sidecar_names(track_id: str, subsong: int) -> "list[str] | None":
    from soniqboom.core import openmpt_vu
    p = _sidecar(track_id, subsong)
    if p is None:
        return None
    try:
        return openmpt_vu.vumr_names(p.read_bytes()) or None
    except OSError:
        return None


_SID_VOICES = ["Voice 1", "Voice 2", "Voice 3"]


def _sid_voice_names(track) -> "list[str]":
    """The voices the mixer offers for a SID tune: 3 per SID chip
    (``stream.sid_chips``) — sidplayfp's ``-u1``..``-u9``."""
    from soniqboom.api import stream as _s
    chips = _s.sid_chips(track)
    if chips == 1:
        return list(_SID_VOICES)
    return [f"SID {c + 1} Voice {v + 1}" for c in range(chips) for v in range(3)]


def _sid_voice_cmds(binary: str, sid_path, track, subsong: int, dur: int, start: int,
                    kind: str, mask: int, outs: "list[str]",
                    light: bool = False) -> "list[list[str]]":
    """The sidplayfp commands of a SID voice job (``outs``: one WAV each).

    A mix (``kind == "mix"``) is ONE render with the voices not in ``mask``
    (bit v = voice v + 1) muted, otherwise the reference render's command
    (``stream._sid_render_cmd``): a 2SID / 3SID tune in stereo
    (``sid_stereo``) and the SID fade (``-fob``), so with every voice on it
    equals it.  A scope is one mono pass per voice, the others muted
    (``sid_vu.voice_mutes``) — with ``light``, on sidplayfp's sidlite
    engine (``stream.sidlite_ok``): a scope (and the per-voice meter built
    from the same passes) is only seen; the mix is heard and stays on reSIDfp."""
    from soniqboom.api import stream as _s
    from soniqboom.core import sid_vu
    chips = _s.sid_chips(track)
    if kind == "mix":
        n = 3 * chips
        mute = tuple(v + 1 for v in range(n) if not mask & (1 << v))
        return [_s._sid_render_cmd(binary, sid_path, subsong, dur, outs[0], mute=mute,
                                   start=start, stereo=_s.sid_stereo(track), isolate=False)]
    return [_s._sid_render_cmd(binary, sid_path, subsong, dur, o, mute=m, start=start,
                               light=light)
            for o, m in zip(outs, sid_vu.voice_mutes(chips))]


def _opl_channels(names: "list[str]") -> "list[int]":
    """The OPL channel (0-17) of each voice of an AdLib sidecar ("OPL <n> …")."""
    out = []
    for nm in names:
        m = re.match(r"OPL\s*(\d+)", nm or "")
        out.append(int(m.group(1)) - 1 if m else -1)
    return out


async def voices_info(track, track_id: str, subsong: int, warm: bool = False,
                      runs: bool = True) -> dict:
    """What the voice mixer offers for this tune (``GET …/voices``).  ``warm``:
    a read-ahead (``frontend/js/voices/warm.js``) — the tune's mix run is
    started, and nothing else: no per-voice meter pass is asked for (the
    meter asks for it when it shows), no reference length rendered.  ``runs`` False: the voices are
    read — a console chiptune's and an AdLib tune's per-voice pass asked for —
    and no mix run is started (an export of a tune nobody plays:
    ``export_audio._primed``)."""
    fam = _voice_family(track)
    info = {"family": fam, "voices": [], "mute": False, "scope": False,
            "rate": MIX_RATE, "scope_rate": MIX_RATE // 2, "pending": False,
            "playing": (track_id, int(subsong)) in _SOURCES, "reason": ""}
    if fam is None:
        info["reason"] = "unsupported"
        return info
    src = _SOURCES.get((track_id, int(subsong)))
    if src is None:
        info["reason"] = "not-playing"       # (the mixer renders from the play's source)
        return info
    if fam == "sid":
        from soniqboom.api import stream as _s
        if not _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp"):
            info["reason"] = "unsupported"
            return info
        info.update(voices=_sid_voice_names(track), mute=True, scope=True, source=True)
        # (the Voices tab is open on the tune that plays: sidmix's run starts
        # now, so its checkpoints are past the playhead when a voice is muted)
        if runs:
            sidmix_warm(track, track_id, int(subsong), src)
        return info
    if fam == "tracker":
        too_long = float(getattr(track, "duration", 0) or 0) > _TRACKER_MAX_S
        try:
            names = (await _tracker_voices(src)
                     if src["family"] == "tracker" and not too_long else None)
        except _NotReadable:
            info["pending"] = True          # (read again shortly: the client polls)
            return info
        if not names:
            info["reason"] = "unsupported"
            return info
        inst = await _tracker_instrument_list(src)
        info.update(voices=names, mute=True, scope=True, rate=_TRACKER_RATE,
                    scope_rate=_tracker_scope_rate(len(names)), source=True,
                    instruments=len(inst), instrument_list=inst)
        # (the playing tune's voices were read: its trackmix run starts once
        # its reference render is cached, so a Mute picks up where it plays)
        if runs:
            trackmix_warm(track_id, int(subsong), src, at_once=not warm)
        return info
    if src["family"] == "gme":
        if not _family_supported(
                {"family": "gme", "cache_key": src["cache_key"], "track_id": track_id,
                 "subsong": int(subsong)}):
            info["reason"] = "unsupported"
            return info
        # (the panel shows the playing tune, or the page reads ahead: gmemix's
        # run starts now — also before the meter's pass has named the voices —
        # so its checkpoints are past the playhead when a voice is muted)
        if runs:
            gmemix_warm(track_id, int(subsong), src)
        if warm:
            return info
    if fam == "adlib":
        if _oplvoices_binary() is None:
            info["reason"] = "unsupported"
            return info
        if runs:
            oplmix_warm(track_id, int(subsong), src)
        if warm:
            return info
    names = await asyncio.to_thread(_sidecar_names, track_id, int(subsong))
    if not names:
        # The voices are the per-voice meter's: ask for its pass (it runs
        # only while asked, like the meter's own asks).
        reason = chip_vu_skipped_reason(track_id, int(subsong))
        if reason:
            info["reason"] = reason
        else:
            info["pending"] = request_chip_vu(track_id, int(subsong))
            if not info["pending"]:
                info["reason"] = chip_vu_skipped_reason(track_id, int(subsong)) or "unsupported"
        return info
    if fam == "adlib":
        info["scope_rate"] = _adlib_rate() // 2
    info.update(voices=names, mute=True, scope=True, source=True)
    return info


def _wav_layout(path: Path) -> "tuple[int, int, int] | None":
    """(data offset, channels, rate) of a WAV being written, once its header
    is there.  Blocking."""
    import struct
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return None
    if len(head) < 44 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, ch, rate = 12, 0, 0
    while pos + 8 <= len(head):
        cid, size = head[pos:pos + 4], struct.unpack_from("<I", head, pos + 4)[0]
        if cid == b"fmt " and pos + 24 <= len(head):
            ch, rate = struct.unpack_from("<HI", head, pos + 10)
        if cid == b"data":
            return (pos + 8, ch, rate) if ch else None
        pos += 8 + size + (size & 1)
    return None


def _job_key(track_id: str, subsong: int, kind: str, mask: int) -> tuple:
    return (track_id, int(subsong), kind, int(mask) if kind == "mix" else 0)


def _drop_stale_sid_job(track, track_id: str, subsong: int, kind: str, mask: int) -> None:
    """A SID job made for another chip count than the tune has now — its
    stored ``channels`` came later (a catalogue SID's first-play read landing
    after the first ask) — dropped, so this ask renders for every voice (3
    per chip).  Not while the per-voice meter reads its files (pinned): it
    goes on a later ask, once the meter has let go."""
    key = _job_key(track_id, subsong, kind, mask)
    job = _JOBS.get(key)
    if job is None or job.pins or job.chips is None:
        return
    from soniqboom.api import stream as _s
    if job.chips != _s.sid_chips(track):
        _JOBS.pop(key, None)
        job.close()


async def _start_job(track, track_id: str, subsong: int, kind: str, mask: int,
                     src: dict, start: int = 0) -> _Job:
    """The job of these renders, started when there is none.  ``start``: the
    frame a mix is first asked from (a SID / libgme / AdLib mix branches at
    the checkpoint before it)."""
    key = _job_key(track_id, subsong, kind, mask)
    job = _JOBS.get(key)
    # (libgme: the song slot it renders — a HES / KSS tune remapped since is another render)
    slot = _gme_slot(track_id, subsong) if src.get("family") == "gme" else None
    if job is not None and (job.cache_key not in (None, src.get("cache_key"))
                            or job.slot != slot) and not job.pins:
        _JOBS.pop(key, None)                     # (another render of the tune: new settings)
        job.close()
        job = None
    if job is not None:
        _JOBS.move_to_end(key)
        job.last = time.monotonic()
        return job
    _sweep_jobs()
    if kind == "mix":
        # A listener toggling voices: keep the last other mix of this tune
        # (toggling back is instant), stop the older ones.
        mine = [k for k in _JOBS if k[:3] == key[:3]]
        for k in mine[:-1]:
            _JOBS.pop(k).close()
    fam = src["family"]
    if fam == "tracker":
        n = len(_TRACKER_NAMES_BY_KEY.get(src["cache_key"]) or ())
        job = _Job(key, kind, _TRACKER_RATE if kind == "mix" else _tracker_scope_rate(n),
                   2 if kind == "mix" else 0)
        if kind == "mix":
            job.fmt, job.base = "f32", None
            job.task = asyncio.ensure_future(
                _tracker_mix_job(job, src, int(subsong), int(mask), track_id, int(start)))
        else:
            job.task = asyncio.ensure_future(_tracker_scope_job(job, src, int(subsong)))
    elif fam == "gme":
        job = _Job(key, kind, MIX_RATE if kind == "mix" else MIX_RATE // 2,
                   2 if kind == "mix" else 0)
        if kind == "mix" and _gmemix_ok():
            job.base = None
            job.task = asyncio.ensure_future(
                _gme_mix_job(job, src, int(subsong), int(mask), track_id, int(start)))
        else:
            job.task = asyncio.ensure_future(_gme_job(job, src, int(subsong), int(mask), track_id))
    elif fam == "adlib":
        rate = _adlib_rate()
        job = _Job(key, kind, MIX_RATE if kind == "mix" else rate // 2,
                   2 if kind == "mix" else 0)
        if kind == "mix":
            job.base = None
            job.task = asyncio.ensure_future(
                _adlib_mix_job(job, src, int(subsong), int(mask), track_id, int(start)))
        else:
            job.task = asyncio.ensure_future(_adlib_job(job, src, int(subsong), int(mask), track_id))
    else:
        # (a scope: one voice per isolation render — 3 per SID chip)
        from soniqboom.api import stream as _s
        job = _Job(key, kind, MIX_RATE if kind == "mix" else MIX_RATE // 2,
                   0 if kind == "mix" else 3 * _s.sid_chips(track))
        job.chips = _s.sid_chips(track)
        if kind == "mix" and _sidmix_binary():
            job.base = None
            job.task = asyncio.ensure_future(
                _sidmix_job(job, src, track, track_id, int(subsong), int(mask), int(start)))
        else:
            job.task = asyncio.ensure_future(_sid_job(job, src, track, int(subsong), int(mask)))
    job.cache_key = src.get("cache_key")
    job.slot = slot
    _JOBS[key] = job
    _ensure_sweeper()
    return job


def _job_failed(job: _Job, exc: "BaseException | None", what: str) -> None:
    if isinstance(exc, asyncio.CancelledError):
        return
    job.error = what
    log.info("voice mixer: %s (%s)", what, job.key, exc_info=exc is not None)


async def _gme_job(job: _Job, src: dict, subsong: int, mask: int, track_id: str) -> None:
    from soniqboom.api import stream as _s
    from soniqboom.core import gme_voices
    from soniqboom.core.conversion_cache import get_cached
    renders: list = []
    fhs: list = []
    slot = _gme_slot(track_id, subsong)                 # (the song slot the play rendered)
    try:
        inputs = await _gme_inputs_async(src["src"], slot)
        if inputs is None or not gme_voices.is_available():
            raise ValueError("libgme does not make this render")
        data, duration, fade_at = inputs
        wav = await get_cached(src["cache_key"])
        async with _s._bg_render_sem.slot(_s.PRIO_NEXT if job.kind == "mix" else _s.PRIO_VU):
            total = (await asyncio.to_thread(_wav_frames, wav) if wav is not None
                     else await _owned(gme_voices.reference_frames, data,
                                       slot, duration, fade_at))
            lead = await _owned(gme_voices.lead_in_frames, data, slot)
        if lead is None or total <= 0:
            raise ValueError("no timeline")
        fade = gme_voices.fade_ms(duration, fade_at)
        names = await asyncio.to_thread(_sidecar_names, track_id, subsong) or \
            await asyncio.to_thread(gme_voices.voice_names, data) or []
        n = len(names)
        if job.kind == "mix":
            masks = [mask]
            job.total = total
        else:
            masks = [1 << v for v in range(n)]
            job.channels = n
            job.total = total // 2
        for i, m in enumerate(masks):
            renders.append(await _owned(functools.partial(
                gme_voices.VoiceRender, data, slot, m, fade_at_ms=fade, lead_in=lead)))
            p = job.work / f"v{i}.pcm"
            fhs.append(open(p, "wb"))
            job.files.append((p, 0, 4 if job.kind == "mix" else 2, 1))
        done = 0
        prio = _s.PRIO_NEXT if job.kind == "mix" else _s.PRIO_VU
        slice_s = _SLICE_S if job.kind == "mix" else 2.0
        while done < total:
            k = min(int(slice_s * MIX_RATE), total - done)
            k -= k % 2
            k = k or (total - done)
            async with _s._bg_render_sem.slot(prio):
                await _owned(_gme_slice, job.kind, renders, fhs, k)
            done += k
            job.ready = done if job.kind == "mix" else done // 2
        job.done = True
    except BaseException as exc:                        # noqa: BLE001
        _job_failed(job, exc, "the libgme render failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        for fh in fhs:
            fh.close()
        for r in renders:
            r.close()


def _gme_slice(kind: str, renders: list, fhs: list, frames: int) -> None:
    import array
    import sys
    for r, fh in zip(renders, fhs):
        chunk = r.read(frames)
        if kind == "mix":
            fh.write(chunk)
        else:
            a = array.array("h")
            a.frombytes(chunk)
            if sys.byteorder == "big":
                a.byteswap()
            # Every second frame of the louder side (a voice panned hard to
            # one side is silent on the other).
            left, right = a[0::4], a[1::4]
            pk = lambda x: max(max(x), -min(x)) if x else 0      # noqa: E731
            side = right if pk(right) > pk(left) else left
            if sys.byteorder == "big":
                side.byteswap()
            fh.write(side.tobytes())
        fh.flush()


async def _adlib_job(job: _Job, src: dict, subsong: int, mask: int, track_id: str) -> None:
    from soniqboom.api import stream as _s
    import asyncio.subprocess as asp
    binary = _oplvoices_binary()
    tmp_src = None
    proc = None
    try:
        if not binary:
            raise ValueError("no oplvoices")
        got = await _s._pb_at(src["src"], _adlib_source, src["src"])
        if got is None:
            raise ValueError("not an AdLib tune")
        render_path, tmp_src = got
        names = await asyncio.to_thread(_sidecar_names, track_id, subsong) or []
        chans = _opl_channels(names)
        if not chans or min(chans) < 0:
            raise ValueError("no voices")
        rate = _adlib_rate()
        if _s._SOXR_OK is None:
            await asyncio.to_thread(_s._ffmpeg_has_soxr)
        # The subsong the reference rendered (its probe): the meter pass found it.
        ss = await _adlib_subsong(src, subsong)
        base = [binary, "-r", str(rate), "-t", _adlib_len_arg()]
        if ss > 0:
            base += ["-s", str(ss)]
        prio = _s.PRIO_NEXT if job.kind == "mix" else _s.PRIO_VU
        if job.kind == "mix":
            chmask = 0
            for v, c in enumerate(chans):
                if mask & (1 << v):
                    chmask |= 1 << c
            out = job.work / "mix.pcm"
            if rate == MIX_RATE:
                cmd = base + ["-m", str(chmask), "-w", str(out), str(render_path)]
                off = 44
                new_session = False
            else:
                import shlex
                ff = shutil.which(_s.settings.ffmpeg_path or "ffmpeg")
                tool = " ".join(shlex.quote(a) for a in base + ["-m", str(chmask), "-w", "-",
                                                                 str(render_path)])
                resample = " ".join(shlex.quote(a) for a in [
                    ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-f", "wav", "-ignore_length", "1", "-i", "pipe:0",
                    "-af", _s._opl_resample_filter(), "-c:a", "pcm_s16le",
                    "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "s16le", str(out)])
                cmd = ["/bin/sh", "-c", f"{tool} 2>/dev/null | exec {resample}"]
                off = 0
                new_session = True
            job.files.append((out, off, 4, 1))
            job.measure = True
            async with _s._bg_render_sem.slot(prio):
                proc = await _s._spawn_render(cmd, new_session=new_session,
                                              stdout=asp.DEVNULL, stderr=asp.DEVNULL)
                await asyncio.wait_for(proc.wait(), _OPL_TIMEOUT_S)
            if proc.returncode != 0:
                raise ValueError(f"oplvoices exited {proc.returncode}")
            job.total = job.frames_ready()
            job.done = True
            return
        # scope: every channel's share, every second sample, the voices' channels
        job.channels = len(chans)
        fhs = []
        for v in range(len(chans)):
            p = job.work / f"v{v}.pcm"
            fhs.append(open(p, "wb"))
            job.files.append((p, 0, 2, 1))
        frame = 18 * 2
        try:
            async with _s._bg_render_sem.slot(prio):
                proc = await _s._spawn_render(base + ["-c", "-", str(render_path)],
                                              stdout=asp.PIPE, stderr=asp.DEVNULL)
                pend = b""
                frames = 0
                while True:
                    blob = await proc.stdout.read(frame * 2 * 4096)
                    if not blob:
                        break
                    pend += blob
                    use = len(pend) - len(pend) % (frame * 2)
                    if use:
                        frames += await _owned(_opl_scope_slice, pend[:use], chans, fhs)
                        pend = pend[use:]
                        job.ready = frames
                await asyncio.wait_for(proc.wait(), 30)
        finally:
            for fh in fhs:
                fh.close()
        job.total = job.ready
        job.done = True
    except BaseException as exc:                        # noqa: BLE001
        if proc is not None and proc.returncode is None:
            _s._kill_render_proc(proc)
        _job_failed(job, exc, "the AdLib voice render failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        if tmp_src is not None:
            tmp_src.unlink(missing_ok=True)


def _opl_scope_slice(blob: bytes, chans: "list[int]", fhs: list) -> int:
    import array
    import sys
    a = array.array("h")
    a.frombytes(blob)
    if sys.byteorder == "big":
        a.byteswap()
    n = 0
    for c, fh in zip(chans, fhs):
        col = a[c::36]                  # channel c of every second frame
        if sys.byteorder == "big":
            col.byteswap()
        fh.write(col.tobytes())
        fh.flush()
        n = len(col)
    return n


_ADLIB_SUBSONG: "OrderedDict[tuple, int]" = OrderedDict()


def _note_adlib_subsong(cache_key: str, subsong: int, played: int) -> None:
    _ADLIB_SUBSONG[(cache_key, subsong)] = played
    _ADLIB_SUBSONG.move_to_end((cache_key, subsong))
    while len(_ADLIB_SUBSONG) > 64:
        _ADLIB_SUBSONG.popitem(last=False)


async def _adlib_subsong(src: dict, subsong: int) -> int:
    """The subsong the reference render of this tune played: ``subsong``, or
    for an unpinned play of a file whose first subsong is empty the one
    ``_render_adlib``'s probe chose — the one whose length is the cached
    render's (found by the meter pass, else here)."""
    from soniqboom.api import stream as _s
    from soniqboom.core.conversion_cache import get_cached
    if subsong != 0:
        return subsong
    k = (src["cache_key"], subsong)
    if k in _ADLIB_SUBSONG:
        return _ADLIB_SUBSONG[k]
    wav = await get_cached(src["cache_key"])
    binary = _oplvoices_binary()
    if wav is None or not binary:
        return 0
    want = await asyncio.to_thread(_s._wav_audio_seconds, wav)
    got = await _s._pb_at(src["src"], _adlib_source, src["src"])
    if got is None:
        return 0
    render_path, tmp = got
    try:
        for ss in range(0, _s._ADLIB_MAX_SUBSONG_PROBE + 1):
            cmd = [binary, "-r", str(_adlib_rate()), "-t", _adlib_len_arg(),
                   "-w", os.devnull]
            if ss:
                cmd += ["-s", str(ss)]
            async with _s._bg_render_sem.slot(_s.PRIO_NEXT):
                code, text = await _run_tool(cmd + [str(render_path)], _OPL_TIMEOUT_S)
            if -code in _s._CRASH_SIGNUMS:
                return 0
            if abs(_tool_seconds(text) - want) <= 0.05:
                _note_adlib_subsong(src["cache_key"], subsong, ss)
                return ss
        return 0
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def _sid_job(job: _Job, src: dict, track, subsong: int, mask: int) -> None:
    from soniqboom.api import stream as _s
    from soniqboom.core import sid_vu
    binary = _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp")
    tasks: list = []
    try:
        if not binary:
            raise ValueError("no sidplayfp")
        dur = int(src.get("duration") or _s._sid_target_seconds(track, subsong))
        job.dur = dur
        start = await _s._psid_start_song(src["src"]) if subsong > 0 else 1
        n = 1 if job.kind == "mix" else len(sid_vu.voice_mutes(_s.sid_chips(track)))
        prio = _s.PRIO_NEXT if job.kind == "mix" else _s.PRIO_VU
        outs = [job.work / f"v{i}.wav" for i in range(n)]
        light = job.kind == "scope" and await asyncio.to_thread(_s.sidlite_ok, binary)
        cmds = _sid_voice_cmds(binary, src["src"], track, subsong, dur, start, job.kind,
                               mask, [str(o) for o in outs], light=light)

        async def one(cmd, out):
            async with _s._bg_render_sem.slot(prio):
                await _s._await_renderer(cmd, out, timeout=dur + 60, kind="SID-voices",
                                         require_audio=False)
        tasks = [asyncio.ensure_future(one(c, o)) for c, o in zip(cmds, outs)]
        # Each WAV joins once sidplayfp has written its header — the renders
        # may wait for background slots one after another; a scope shows each
        # voice once its render has started (``frames_ready``).
        job.files = [None] * len(outs)
        job.measure = True
        job.total = dur * MIX_RATE if job.kind == "mix" else dur * MIX_RATE // 2
        while None in job.files:
            for i, o in enumerate(outs):
                if job.files[i] is None:
                    lay = await asyncio.to_thread(_wav_layout, o)
                    if lay:
                        if job.kind == "mix":
                            job.channels = lay[1]
                            job.files[i] = (o, lay[0], 2 * lay[1], 1)
                        else:
                            # (a scope: the first channel of every second frame)
                            job.files[i] = (o, lay[0], 2 * lay[1], 2)
                    elif tasks[i].done():
                        raise ValueError("sidplayfp wrote no audio")
            if None in job.files:
                await asyncio.sleep(0.1)
        await asyncio.gather(*tasks)
        job.done = True
    except BaseException as exc:                        # noqa: BLE001
        _job_failed(job, exc, "the SID voice render failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        # (a stopped job: its sidplayfp runs end with it — _await_renderer kills them)
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def sid_voice_renders(track, track_id: str, subsong: int, sid_path, dur: int
                            ) -> "_Job | None":
    """The voice-isolation renders of a SID tune — one mono WAV per voice, 3
    per SID chip — finished, for its per-voice meter (``stream._sid_vu_worker``).

    They are the Voices tab's scope renders (the same sidplayfp commands,
    ``_sid_voice_cmds``), so the tune's scope job is joined when the tab
    started it, or started here for the tab to find: the meter and the scopes
    share one set of renders instead of each running all of them.  Returns
    the job PINNED (``job.pins``: the sweeper leaves its files alone) — the
    caller reads ``job.files`` and must unpin it; None when the renders failed,
    the job went away, or a running one renders another length, or another
    chip count while it is read or ``track``'s count isn't the stored one."""
    from soniqboom.api import stream as _s
    key = _job_key(track_id, subsong, "scope", 0)
    job = _JOBS.get(key)
    if job is not None and job.dur is not None and job.dur != int(dur):
        return None                     # (another length's renders: not this meter's)
    if job is not None and job.chips is not None and job.chips != _s.sid_chips(track):
        # Another chip count's renders.  The meter's count is the tune's
        # stored one (the tab's job began before a catalogue SID's first-play
        # read stored it): that job goes — one set of renders, for every
        # voice, shared again.  The meter's count stale: renders of its own.
        from soniqboom.core.data import get_track
        try:
            stored = await get_track(track_id)
        except Exception:                               # noqa: BLE001
            stored = None
        job = _JOBS.get(key)
        if job is not None and job.chips is not None and job.chips != _s.sid_chips(track):
            if job.pins or stored is None or _s.sid_chips(stored) != _s.sid_chips(track):
                return None
            _JOBS.pop(key, None)
            job.close()
    src = {"family": "sid", "cache_key": "", "src": Path(sid_path), "pin": None,
           "duration": int(dur)}
    job = await _start_job(track, track_id, int(subsong), "scope", 0, src)
    if job.dur is not None and job.dur != int(dur):
        return None
    job.pins += 1
    try:
        while True:
            job.last = time.monotonic()
            # (its length is known once its task has begun: one the tab
            # started a moment ago may render another — never this meter's)
            if (job.error or _JOBS.get(key) is not job
                    or (job.dur is not None and job.dur != int(dur))):
                job.pins -= 1
                return None
            if job.done:
                return job
            await asyncio.sleep(0.5)
    except BaseException:
        job.pins -= 1
        raise


# ── SID mixes through sidmix (soniqboom/native/sidmix) ──────────────────────
#
# sidplayfp can't start a tune part-way: a Mute / Solo mix made with it
# renders from the start (``_sid_job``), so muting a voice two minutes into
# a tune waited for two minutes of emulation (~5 s for one SID chip, ~14 s
# for three).  sidmix plays the tune once with every voice heard — as
# sidplayfp renders it: the same library, settings, mixer and fade —
# writing nothing, and keeps a checkpoint every ``--every`` seconds (a
# forked copy of itself, waiting).  A mix forks the checkpoint at or before
# the frame it is asked from, mutes the voices there at once and renders on
# to the end: its file starts at that checkpoint (``_Job.base``) — 1 s past
# the asked frame is written ~0.1 s (one chip) to ~0.25 s (three) after
# the ask.
#
# The run starts when the Voices tab reads a playing SID tune's voices
# (``voices_info`` → ``sidmix_warm``) and goes through the tune at ~22x real
# time (one chip; ~9x for three) at a lower CPU priority (``--nice``), so
# its checkpoints are past the playhead by the time a voice is muted; a mix
# asked before that branches from the run's last checkpoint.  The run stays
# (its checkpoints wait, using no CPU) while the tune's voices are asked for,
# until ``_SIDMIX_IDLE_S`` after the last ask, for ``_SIDMIX_RUNS_MAX`` tunes
# at most.  Without sidmix, or when its run fails, a mix is sidplayfp's from
# the start.

_SIDMIX_RUNS: "OrderedDict[tuple, _SidMixRun]" = OrderedDict()
_SIDMIX_RUNS_MAX = 3                 # (the tune playing and the one before, for a listener or three)
# Runs no mix has branched from yet (started ahead, as a tune starts playing
# on a page): only the newest is kept — each holds its checkpoints' memory
# (measured, 16 KB pages: ~1.1 MB a sidmix checkpoint, ~4.2 MB a gmemix one).
_SIDMIX_UNUSED_MAX = 1
_SIDMIX_IDLE_S = 600.0
_SIDMIX_CHECKPOINTS = 240        # at most, per run: a long tune's are further apart
_SIDMIX_REBRANCH_S = 3.0         # a mix asked further past its render: a new branch
# A branch starts this far before the frame asked for: the click of the cut
# and the muted voice's last few ms (0–5 ms: RMS 650–3000) are rendered
# before what is heard, and most of the SID's output settling (a slow,
# low-frequency offset: at 0.5–0.8 s ~100–200 RMS, about −45 dBFS, gone by
# ~3 s; above 60 Hz ≤ ~10).
_SIDMIX_PREROLL_S = 0.5
_SIDMIX_NICE = 10
_SIDMIX_STALL_S = 20.0           # a branch whose file stopped growing this long: failed
_SIDMIX_WAIT_S = 15.0


def _sidmix_binary() -> "str | None":
    from soniqboom.api import stream as _s
    return _s._find_renderer(getattr(_s.settings, "sidmix_path", "") or "", "sidmix")


def _quiet(fut: "asyncio.Future") -> "asyncio.Future":
    """``fut``, its exception (if it gets one nobody awaits) retrieved."""
    fut.add_done_callback(lambda f: f.cancelled() or f.exception())
    return fut


class _SidMixRun:
    """One checkpoint run of a tune — sidmix for a SID tune, ``core/gmemix``
    for a libgme one (``name``; the same protocol): the run, its
    checkpoints, its branches (one process group — ``close`` ends them all).
    ``sig``: what the run renders (a run with another — new settings — gives
    way); ``total``: the frames its branches end at (None: as they say)."""

    def __init__(self, key: tuple, cmd: "list[str]", *, sig=None, name: str = "sidmix",
                 total: "int | None" = None):
        self.key, self.cmd = key, cmd
        self.sig = tuple(cmd) if sig is None else sig
        self.name, self.total = name, total
        self.proc = None
        self.snaps: "list[int]" = []
        self.ended = False
        self.dead = False
        self.rate, self.channels, self.chips = MIX_RATE, 1, 1
        self.every = 1                                   # its checkpoints' interval (s)
        self.sample_bytes = 2                            # (its branches' samples: s16, or f32)
        self.failed: "str | None" = None                 # (what it said when it failed)
        self.ready = asyncio.Event()
        self.started: "dict[str, asyncio.Future]" = {}    # branch → its file's first frame
        self.finished: "dict[str, asyncio.Future]" = {}   # branch → the frame it ended at
        self.last = time.monotonic()
        self._n = 0
        self.used = False                                # (a mix has branched from it)
        self.cleanup: "list[Path]" = []                  # (removed once it has read its tune)
        self.abandoned: "dict[str, str]" = {}             # branches given up on → their files
        self.task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        from soniqboom.api import stream as _s
        from soniqboom.core import forksafe
        try:
            self.proc = await forksafe.spawn_pipe_stdout(
                *self.cmd, stdin=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
            self.proc._sb_group = True
            if self.dead:                               # (closed while it started)
                _s._kill_render_proc(self.proc)
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break                               # (all its processes have ended)
                self._event(line.decode("utf-8", "replace").split())
            await self.proc.wait()
        except asyncio.CancelledError:
            if self.proc is not None:
                with contextlib.suppress(Exception):
                    _s._kill_render_proc(self.proc)
            raise
        except Exception:                               # noqa: BLE001
            log.info("voice mixer: %s failed (%s)", self.name, self.key, exc_info=True)
        finally:
            self.dead = True
            self._clean()
            self.ready.set()
            for f in (*self.started.values(), *self.finished.values()):
                if not f.done():
                    f.set_exception(ValueError(f"{self.name} ended"))
            if self.proc is not None:
                forksafe.close_stdout(self.proc)
                with contextlib.suppress(Exception):
                    if self.proc.stdin is not None:
                        self.proc.stdin.close()

    def gone(self) -> bool:
        """Ended — or its own process has exited (a run only ends at the end of
        its input: an exit is a failure; its branches may still hold its
        output open, so the reader's end of input can come much later)."""
        return self.dead or (self.proc is not None and self.proc.returncode is not None)

    def _clean(self) -> None:
        for p in self.cleanup:
            with contextlib.suppress(OSError):
                p.unlink()
        self.cleanup = []

    def _event(self, ev: "list[str]") -> None:
        if not ev:
            return
        try:
            kind = ev[0]
            if kind == "ready" and len(ev) >= 4:
                self.rate, self.channels, self.chips = int(ev[1]), int(ev[2]), int(ev[3])
                if len(ev) >= 5:
                    self.every = int(ev[4])
                if len(ev) >= 6 and ev[5] == "f32":
                    self.sample_bytes = 4
                self._clean()
                self.ready.set()
            elif kind == "snap" and len(ev) >= 2:
                self.snaps.append(int(ev[1]))
            elif kind == "end":
                self.ended = True
            elif kind == "branch" and len(ev) >= 3 and ev[1] in self.abandoned:
                # (its file removed: the branch ends at its next second of
                # tune — never a kill by pid, which may be another's by now)
                with contextlib.suppress(OSError):
                    os.unlink(self.abandoned.pop(ev[1]))
            elif kind in ("branch", "done") and len(ev) >= 3:
                f = (self.started if kind == "branch" else self.finished).get(ev[1])
                if f is not None and not f.done():
                    f.set_result(int(ev[2]))
            elif kind == "error":
                bid = ev[1] if len(ev) > 1 else "-"
                msg = " ".join(ev[2:]) or "error"
                for d in (self.started, self.finished):
                    f = d.get(bid)
                    if f is not None and not f.done():
                        f.set_exception(ValueError(msg))
                if bid == "-":
                    self.failed = msg
                    log.info("voice mixer: %s: %s (%s)", self.name, msg, self.key)
                    if self.name == "trackmix" and msg.startswith("differs"):
                        _trackmix_differs(self.sig, msg)
        except (ValueError, IndexError):
            pass

    async def branch(self, mask: int, frame: int, path: Path) -> "tuple[str, int]":
        """Start a mix of the voices in ``mask`` from the checkpoint at or
        before ``frame``, written to ``path``: (its id, the frame its file
        starts at).  Raises ValueError when sidmix can't."""
        self.last = time.monotonic()
        await asyncio.wait_for(self.ready.wait(), _SIDMIX_WAIT_S)
        deadline = time.monotonic() + _SIDMIX_WAIT_S
        while not self.snaps and not self.dead:         # (its first comes right after "ready")
            if time.monotonic() > deadline:
                raise ValueError(f"{self.name} made no checkpoint")
            await asyncio.sleep(0.01)
        if self.gone() or self.proc is None or self.proc.stdin is None:
            raise ValueError(f"{self.name} is not running")
        self._n += 1
        self.used = True
        bid = f"b{self._n}"
        loop = asyncio.get_running_loop()
        started = self.started[bid] = _quiet(loop.create_future())
        self.finished[bid] = _quiet(loop.create_future())
        try:
            self.proc.stdin.write(f"branch {bid} {int(mask)} {int(frame)} {path}\n".encode())
            await self.proc.stdin.drain()
            base = await asyncio.wait_for(asyncio.shield(started), _SIDMIX_WAIT_S)
        except BaseException as exc:
            # (given up — timed out, cancelled, sidmix gone: a branch that
            # starts after all is ended as it starts, ``_event``)
            self.abandoned[bid] = str(path)
            self.started.pop(bid, None)
            self.finished.pop(bid, None)
            if isinstance(exc, (OSError, RuntimeError)):
                raise ValueError(f"{self.name}: {exc}") from exc
            raise
        self.started.pop(bid, None)
        return bid, base

    def close(self, kill: bool = True) -> None:
        """End the run and its checkpoints — and its branches with ``kill``;
        without, a branch still rendering for a mix being heard goes on to
        its end (the run gave way to another tune's, or to new settings)."""
        from soniqboom.api import stream as _s
        self.dead = True
        if self.proc is not None:
            with contextlib.suppress(Exception):
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            # (once its reader has seen every process of the group end, its
            # ids may be anyone's: nothing to kill)
            if kill and not self.task.done():
                with contextlib.suppress(Exception):
                    _s._kill_render_proc(self.proc)


async def _sidmix_run(track, track_id: str, subsong: int, src: dict) -> "_SidMixRun | None":
    """The tune's sidmix run, started when there is none (or it renders with
    other settings now); None without sidmix."""
    from soniqboom.api import stream as _s
    binary = _sidmix_binary()
    if not binary:
        return None
    dur = int(src.get("duration") or _s._sid_target_seconds(track, subsong))
    start = await _s._psid_start_song(src["src"]) if subsong > 0 else 1
    every = max(1, -(-dur // _SIDMIX_CHECKPOINTS))
    # (the mix's command — the reference render's, ``_sid_voice_cmds``;
    # sidmix ignores its ``-w``)
    cmd = _s._sid_render_cmd(binary, src["src"], subsong, dur, "", start=start,
                             stereo=_s.sid_stereo(track), isolate=False)
    cmd = [cmd[0], "--delay=0", f"--every={every}", f"--nice={_SIDMIX_NICE}", *cmd[1:]]
    key = (track_id, int(subsong))
    run = _live_run(key, tuple(cmd))
    if run is None:
        run = _install_run(_SidMixRun(key, cmd, total=dur * MIX_RATE))
    _SIDMIX_RUNS.move_to_end(key)
    run.last = time.monotonic()
    return run


def _live_run(key: tuple, sig) -> "_SidMixRun | None":
    """The tune's checkpoint run when it runs and renders ``sig``; one that
    has ended, or renders with other settings, gives way (its branches
    being heard go on)."""
    run = _SIDMIX_RUNS.get(key)
    if run is not None and (run.gone() or run.sig != sig):
        _SIDMIX_RUNS.pop(key, None)
        run.close(kill=False)
        run = None
    return run


def _install_run(run: "_SidMixRun") -> "_SidMixRun":
    """``run`` becomes its tune's; of the others, the runs no mix has used
    beyond ``_SIDMIX_UNUSED_MAX`` with it, and the oldest beyond
    ``_SIDMIX_RUNS_MAX``, give way — never the run of the tune whose voices
    were read last (``_LAST_WARM``): a read-ahead that started late, for a
    tune played before, must not close the playing tune's run (its first
    Mute would wait for a new one)."""
    _SIDMIX_RUNS[run.key] = run
    _SIDMIX_RUNS.move_to_end(run.key)          # (the newest: the last to give way)
    keep = _LAST_WARM[0]
    unused = [k for k, r in _SIDMIX_RUNS.items() if not r.used and k != run.key and k != keep]
    for k in unused[:max(0, len(unused) + 1 - _SIDMIX_UNUSED_MAX)]:
        _SIDMIX_RUNS.pop(k).close(kill=False)
    while len(_SIDMIX_RUNS) > _SIDMIX_RUNS_MAX:
        old_key = next((k for k in _SIDMIX_RUNS if k not in (keep, run.key)), None)
        if old_key is None:
            break
        _SIDMIX_RUNS.pop(old_key).close(kill=False)
    _ensure_sweeper()
    return run


_LAST_WARM: list = [None]       # (track_id, subsong) of the newest voices read (any family)


def _warm_done(f: "asyncio.Future") -> None:
    if not f.cancelled() and f.exception() is not None:
        log.debug("voice mixer read-ahead failed", exc_info=f.exception())


def sidmix_warm(track, track_id: str, subsong: int, src: dict) -> None:
    """Start the tune's sidmix run in the background (the Voices tab shows
    it): a dict lookup when it runs already."""
    _LAST_WARM[0] = (track_id, int(subsong))
    run = _SIDMIX_RUNS.get((track_id, int(subsong)))
    if run is not None and not run.gone():
        _sidmix_touch(track_id, subsong)
        return
    if not _sidmix_binary():
        return
    from soniqboom.api import stream as _s
    t = asyncio.ensure_future(_sidmix_run(track, track_id, int(subsong), src))
    t.add_done_callback(_warm_done)
    _s._bg_keep(t)


def _sidmix_touch(track_id: str, subsong: int) -> None:
    """The tune's run is in use: the last one a new tune's run evicts."""
    key = (track_id, int(subsong))
    run = _SIDMIX_RUNS.get(key)
    if run is not None:
        run.last = time.monotonic()
        _SIDMIX_RUNS.move_to_end(key)


def _drop_far_sidmix_job(track_id: str, subsong: int, mask: int, start: int) -> None:
    """A sidmix mix asked from before its file's first frame (a seek back)
    or further past what it has rendered than a new branch takes to get
    there: dropped, so this ask branches from the checkpoint before
    ``start``."""
    key = _job_key(track_id, subsong, "mix", mask)
    job = _JOBS.get(key)
    if job is None or job.pins or job.error or not job.sidmix:
        return
    pre = int(_SIDMIX_PREROLL_S * job.rate)
    if job.base is None:
        # Still waiting for the run (or its branch starting): asked from
        # before the frame it waits for — a seek back — or far past it.
        at = job.sidmix_at
        if at is not None and (start - pre < at or start - pre > at + _SIDMIX_REBRANCH_S * job.rate):
            _JOBS.pop(key, None)
            job.close()
        return
    # (a start inside a branch's own pre-roll would play the cut: before it,
    # too — except from the tune's first frame, muted before anything sounds)
    first = job.base + (pre if job.base > 0 else 0)
    if start < first or (not job.done
                         and start > job.frames_ready() + _SIDMIX_REBRANCH_S * job.rate):
        _JOBS.pop(key, None)
        job.close()


def _sidmix_mask(track, mask: int) -> int:
    """The voices a sidmix branch hears: ``mask`` for the tune's voices (3
    per stored SID chip — ``stream.sid_chips``), every voice of a chip past
    those.  sidmix mutes the voices of every chip the file has; a stored
    count short of the file's (a catalogue tune read late) must not silence
    the chips the mixer doesn't show — sidplayfp's mix (``_sid_voice_cmds``)
    muted only the voices it named."""
    from soniqboom.api import stream as _s
    n = 3 * _s.sid_chips(track)
    return (int(mask) & ((1 << n) - 1)) | (0x1FF & ~((1 << n) - 1))


async def _sidmix_until(run: "_SidMixRun", frame: int) -> None:
    """Wait for the run's checkpoints to reach ``frame`` (within one interval
    of it) — or for its end.  A branch made earlier would emulate the same
    stretch as the run, side by side, no sooner: twice the CPU.  Gives up
    (the branch then starts from the last checkpoint) when the run makes no
    checkpoint for ``_SIDMIX_STALL_S``."""
    await asyncio.wait_for(run.ready.wait(), _SIDMIX_WAIT_S)
    every = max(1, int(run.every or 1)) * run.rate
    seen, since = -1, time.monotonic()
    while not (run.gone() or run.ended):
        last = run.snaps[-1] if run.snaps else -1
        if last + every > frame:
            return
        if last != seen:
            seen, since = last, time.monotonic()
        elif time.monotonic() - since > _SIDMIX_STALL_S:
            return
        await asyncio.sleep(0.02)


async def _sidmix_job(job: _Job, src: dict, track, track_id: str, subsong: int, mask: int,
                      start: int) -> None:
    """A SID mix: a sidmix branch from the checkpoint at or before frame
    ``start`` less ``_SIDMIX_PREROLL_S`` (the cut is rendered before what is
    heard); sidplayfp's from the start when sidmix can't make it."""
    async def run():
        return await _sidmix_run(track, track_id, subsong, src)

    async def fallback():
        await _sid_job(job, src, track, subsong, mask)
    await _branch_job(job, start, run, _sidmix_mask(track, mask), fallback,
                      "the SID voice render failed")


async def _branch_job(job: _Job, start: int, get_run, mask: int, fallback, what: str) -> None:
    """A mix as a branch of the tune's checkpoint run (``get_run``: the run,
    started when there is none, or None) from the checkpoint at or before
    frame ``start`` less ``_SIDMIX_PREROLL_S``; ``fallback`` — the render from
    the start — when the run can't make it.  The run's output is the job's
    (the job's rate, the run's channels and samples); the file starts at the checkpoint
    (``job.base``).  A branch that fails after it started (stopped, killed, a
    write error) gives way to ``fallback`` too, never an error the mixer
    shows."""
    out = job.work / "branch.pcm"       # (never the fallback's own file names)
    at = max(0, int(start) - int(_SIDMIX_PREROLL_S * job.rate))
    job.sidmix, job.sidmix_at = True, at
    try:
        for attempt in (1, 2):
            run = await get_run()
            if run is None:
                raise ValueError("no checkpoint run")
            await _sidmix_until(run, at)
            if run.gone() and attempt == 1:
                continue            # (it gave way — new settings, another tune's run: the tune's run now)
            bid, base = await run.branch(mask, at, out)
            break
    except asyncio.CancelledError:
        raise
    except Exception as exc:                            # noqa: BLE001
        log.info("voice mixer: no checkpoint branch (%s): a render from the start", exc)
        job.base, job.sidmix, job.sidmix_at = 0, False, None
        await fallback()
        return
    job.channels = run.channels
    job.files = [(out, 0, run.sample_bytes * run.channels, 1)]
    job.measure = True
    job.total = run.total
    job.base = base
    fin = run.finished[bid]
    try:
        size, still = -1, time.monotonic()
        while not fin.done():
            await asyncio.wait({fin}, timeout=1.0)
            try:
                n = (await asyncio.to_thread(out.stat)).st_size
            except OSError:
                n = 0
            # (a tracker branch at the frame it may render to waits on purpose)
            if n != size or job.base + n // job.files[0][2] + run.rate >= job.pace_to:
                size, still = n, time.monotonic()
            elif not fin.done() and time.monotonic() - still > _SIDMIX_STALL_S:
                raise ValueError(f"the {run.name} branch stopped")
        end = max(job.base, fin.result())
        job.total = end if job.total is None else min(job.total, end)
        job.done = True
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:                            # noqa: BLE001
        log.info("voice mixer: the %s branch failed (%s): a render from the start",
                 run.name, exc)
    finally:
        run.finished.pop(bid, None)
    _restart_from_zero(job, out)
    await fallback()


def _restart_from_zero(job: _Job, *files: Path) -> None:
    """A job whose checkpoint branch failed, made ready for its render from the
    start: the branch's files removed (a branch still rendering stops), its
    frames forgotten."""
    for f in files:
        with contextlib.suppress(OSError):
            f.unlink()
    job.files, job.measure, job.total, job.ready = [], False, None, 0
    job.base, job.sidmix, job.sidmix_at = 0, False, None

# ── libgme mixes through core/gmemix ───────────────────────────────────────
#
# As a SID tune's through sidmix: one run of the tune with every voice heard
# (``core/gmemix``, a process of its own running the code the mixer's renders
# run — ``gme_voices.VoiceRender``), a checkpoint every second, a mix a fork
# of the checkpoint before where it is asked from.  libgme mutes at the output
# stage, so a branch is the render muted from the start once the block in
# hand is out (measured: an all-voices branch is the reference sample for
# sample; a muted one equals the render muted from the start 30 ms (VGM) /
# 78 ms (NSF) after its checkpoint — an SPC's echo carries the muted voice on
# for a moment: −76 / −48 dBFS 0.2 s and −93 / −68 dBFS 0.4 s later on two
# measurements of mmgg-02.spc, ~−78 dBFS at the 0.5 s pre-roll in the worse;
# other SPCs and a GBS settle within 0.1–0.3 s).  Not in the
# macOS app bundle (no interpreter to start it with): there a mix renders
# from the start.

_GMEMIX_STARTING: "dict[tuple, asyncio.Future]" = {}
_GMEMIX_WARM_START: "set[tuple]" = set()       # … of those, the read-ahead's (``warm``)
# At most this many checkpoints a run (a forked Python process each, ~4.2 MB
# of its own): a long tune's are further apart — a branch then emulates up to
# a few seconds more (a VGM ~20x real time: ~0.15 s; NSF / SPC far less).
_GMEMIX_CHECKPOINTS = 60


def _gmemix_ok() -> bool:
    from soniqboom.core import gme_voices
    from soniqboom.core.merger import _is_bundled
    import sys
    return gme_voices.is_available() and bool(sys.executable) and not _is_bundled()


async def _gmemix_cmd(src: dict, subsong: int,
                      warm: bool = False) -> "tuple[list[str], int, list[Path]] | None":
    """The command of a tune's gmemix run, its length (frames) and the temp
    file of the tune's bytes (the run removes it once read; the server when
    the run ends before): the inputs the mixer's renders take (``_gme_job``).
    ``warm`` (a read-ahead): None while the reference render isn't cached —
    its length then takes a render of the tune of its own."""
    from soniqboom.api import stream as _s
    from soniqboom.core import gme_voices
    from soniqboom.core.conversion_cache import get_cached
    import sys
    slot = _gme_slot(src.get("track_id"), subsong)      # (the song slot the play rendered)
    inputs = await _gme_inputs_async(src["src"], slot)
    if inputs is None:
        return None
    data, duration, fade_at = inputs
    wav = await get_cached(src["cache_key"])
    if wav is None and warm:
        return None
    async with _s._bg_render_sem.slot(_s.PRIO_NEXT):
        total = (await asyncio.to_thread(_wav_frames, wav) if wav is not None
                 else await _owned(gme_voices.reference_frames, data, slot, duration, fade_at))
        lead = await _owned(gme_voices.lead_in_frames, data, slot)
    if lead is None or not (0 < total <= _MAX_TUNE_S * MIX_RATE):
        return None
    fade = gme_voices.fade_ms(duration, fade_at)
    every = max(1, -(-(total // MIX_RATE) // _GMEMIX_CHECKPOINTS))

    def _spill() -> str:
        fd, name = tempfile.mkstemp(prefix="sbgmemix", suffix=".bin", dir=_render_dir())
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return name
    name = await asyncio.to_thread(_spill)
    return ([sys.executable, "-I", "-m", "soniqboom.core.gmemix", "--data", name, "--rm-data",
             "--subsong", str(int(slot)), "--frames", str(total), "--lead", str(int(lead)),
             "--fade", f"{int(fade[0])},{int(fade[1])}", "--every", str(every),
             "--nice", str(_SIDMIX_NICE)], total, [Path(name)])


def _gmemix_sig(track_id: str, subsong: int, src: dict) -> tuple:
    """What a tune's gmemix run renders: its reference render and the song
    slot libgme plays (a run of the slot before a remap gives way)."""
    return ("gmemix", src["cache_key"], _gme_slot(track_id, subsong))


async def _gmemix_run(track_id: str, subsong: int, src: dict,
                      warm: bool = False) -> "_SidMixRun | None":
    """The libgme tune's gmemix run, started when there is none (or it
    renders another render of the tune now); None when gmemix can't run
    (``warm``: also while the reference render isn't cached yet)."""
    if not _gmemix_ok():
        return None
    key = (track_id, int(subsong))
    sig = _gmemix_sig(track_id, subsong, src)
    run = _live_run(key, sig)
    if run is None:
        starting = _GMEMIX_STARTING.get(key)
        if starting is not None:
            by_warm = key in _GMEMIX_WARM_START
            run = await asyncio.shield(starting)
            if run is None and not warm and by_warm:
                # (a read-ahead's start, which made none: the reference wasn't
                # cached — a Mute makes one regardless)
                return await _gmemix_run(track_id, subsong, src)
        else:
            fut = _GMEMIX_STARTING[key] = _quiet(asyncio.get_running_loop().create_future())
            if warm:
                _GMEMIX_WARM_START.add(key)
            try:
                got = await _gmemix_cmd(src, int(subsong), warm)
                run = None
                if got is not None:
                    run = _SidMixRun(key, got[0], sig=sig, name="gmemix", total=got[1])
                    run.cleanup = got[2]
                    _install_run(run)
            except BaseException:
                fut.set_result(None)
                raise
            finally:
                _GMEMIX_STARTING.pop(key, None)
                _GMEMIX_WARM_START.discard(key)
            if not fut.done():
                fut.set_result(run)
    if run is None:
        return None
    _SIDMIX_RUNS.move_to_end(key)
    run.last = time.monotonic()
    return run


_WARMING: "set[tuple]" = set()      # tunes whose read-ahead waits for their reference render


async def _after_reference(src: dict, start, wanted=lambda: True) -> None:
    """``start()`` once the tune's reference render is cached: at once when it
    is; when the render in progress ends (a tune played while it renders —
    the read-ahead 1.5 s in finds it still rendering: a VGM of 2.5 min takes
    ~7 s), following a render that gave way to another of the same key; not
    at all when no render of it is cached or in progress, or when
    ``wanted()`` says no by then (another tune's voices were read since: its
    run is the one to keep — ``_install_run`` closes the unused ones)."""
    from soniqboom.core.conversion_cache import get_cached, inflight_event
    for attempt in range(4):
        if await get_cached(src["cache_key"]) is not None:
            break
        ev = inflight_event(src["cache_key"])
        if ev is None or attempt == 3:
            return
        try:
            await asyncio.wait_for(ev.wait(), _MAX_TUNE_S)
        except asyncio.TimeoutError:
            return
    if wanted():
        await start()


def _warm_after_reference(family: str, track_id: str, subsong: int, src: dict, start) -> None:
    key = (family, track_id, int(subsong))
    if key in _WARMING:
        return
    _WARMING.add(key)
    from soniqboom.api import stream as _s
    me = (track_id, int(subsong))

    async def go():
        try:
            await _after_reference(src, start, lambda: _LAST_WARM[0] == me)
        finally:
            _WARMING.discard(key)
    t = asyncio.ensure_future(go())
    t.add_done_callback(_warm_done)
    _s._bg_keep(t)


def gmemix_warm(track_id: str, subsong: int, src: dict) -> None:
    """Start the libgme tune's gmemix run in the background (its voices were
    read) — once its reference render is cached: a dict lookup when it runs
    already."""
    _LAST_WARM[0] = (track_id, int(subsong))
    run = _SIDMIX_RUNS.get((track_id, int(subsong)))
    if run is not None and not run.gone() and run.sig == _gmemix_sig(track_id, subsong, src):
        _sidmix_touch(track_id, subsong)
        return
    if not _gmemix_ok() or (track_id, int(subsong)) in _GMEMIX_STARTING:
        return
    _warm_after_reference("gme", track_id, subsong, src,
                          lambda: _gmemix_run(track_id, int(subsong), src, warm=True))


async def _gme_mix_job(job: _Job, src: dict, subsong: int, mask: int, track_id: str,
                       start: int) -> None:
    """A libgme mix: a gmemix branch (``_branch_job``); libgme's render from
    the start (``_gme_job``) when gmemix can't make it."""
    async def run():
        return await _gmemix_run(track_id, subsong, src)

    async def fallback():
        await _gme_job(job, src, subsong, mask, track_id)
    await _branch_job(job, start, run, int(mask), fallback, "the libgme render failed")


# ── AdLib mixes through oplvoices --serve ──────────────────────────────────
#
# As a SID tune's through sidmix: ``oplvoices --serve`` plays the tune once
# with every OPL channel heard (AdPlug, Nuked OPL3: the -m render's code), a
# checkpoint at the first 512-sample block of every second, a mix a fork of
# the checkpoint before where it is asked from — the channels' output enables
# cleared before every sample, as ``-m`` clears them, so from the checkpoint
# on the branch is the ``-m`` render from the start (measured: every channel
# heard, sample for sample; channels left out, all but the first 3 samples).
# The reference renders at the chip's 49,716 Hz and ffmpeg resamples it
# (``_adlib_rate``): a branch's samples go through a FIFO into the same
# filter, its file starting on the grid where 49,716 Hz and 44.1 kHz frames
# meet (``--align``: every 1,381 input frames = 1,225 output frames — it
# starts with up to 1,380 of the run's own samples before the checkpoint), so
# its output lands on the reference's frames (measured: RMS 0.7 against the
# resampled ``-m`` render from 10 ms after its start — the dither — and the
# same last frame).  An oplvoices older than 1.1 (no ``--serve``): a mix
# renders from the start (``_adlib_job``).

_OPLMIX_STARTING: "dict[tuple, asyncio.Future]" = {}
_OPL_VERSIONS: "dict[tuple, tuple[int, int]]" = {}
_OPL_FAILED: "dict[tuple, float]" = {}   # program → when its ``--version`` last didn't answer
_OPL_RETRY_S = 60.0


def _oplvoices_version(binary: str) -> "tuple[int, int]":
    """``(major, minor)`` this oplvoices states — (0, 0): none, or it doesn't
    start.  Blocking (its ``--version``), asked once per program file — one
    that didn't answer (a slow first start), again after ``_OPL_RETRY_S``."""
    try:
        key = (binary, os.stat(binary).st_mtime_ns)
    except OSError:
        return (0, 0)
    got = _OPL_VERSIONS.get(key)
    if got is None:
        import subprocess
        from soniqboom.core import forksafe
        got = (0, 0)
        failed = _OPL_FAILED.get(key)
        if failed is not None and time.monotonic() - failed < _OPL_RETRY_S:
            return got
        try:
            out = forksafe.run([binary, "--version"], capture_output=True, timeout=10).stdout
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            m = re.match(r"oplvoices (\d+)\.(\d+)", out)
            if m:
                got = (int(m.group(1)), int(m.group(2)))
        except (OSError, subprocess.SubprocessError):
            _OPL_FAILED[key] = time.monotonic()
            return got
        _OPL_VERSIONS[key] = got
    return got


def _oplvoices_serves(binary: str) -> bool:
    """Does this oplvoices have ``--serve`` (1.1 and later)?  Blocking."""
    return _oplvoices_version(binary) >= (1, 1)


async def _oplmix_cmd(src: dict, subsong: int) -> "tuple[list[str], int, list[Path]] | None":
    """The command of an AdLib tune's oplvoices run, the reference render's
    length (44.1 kHz frames) and the files to remove once the run has read
    the tune; None when there is no run to make."""
    from math import gcd
    from soniqboom.api import stream as _s
    from soniqboom.core.conversion_cache import get_cached
    binary = _oplvoices_binary()
    if not binary or not await asyncio.to_thread(_oplvoices_serves, binary):
        return None
    wav = await get_cached(src["cache_key"])
    if wav is None:
        return None
    total = await asyncio.to_thread(_wav_frames, wav)
    if not (0 < total <= _MAX_TUNE_S * MIX_RATE):
        return None
    got = await _s._pb_at(src["src"], _adlib_source, src["src"])
    if got is None:
        return None
    render_path, tmp_src = got
    try:
        ss = await _adlib_subsong(src, subsong)
    except BaseException:
        if tmp_src is not None:
            tmp_src.unlink(missing_ok=True)
        raise
    rate = _adlib_rate()
    secs = total / MIX_RATE + 1.0
    every = max(1, -(-int(secs) // _SIDMIX_CHECKPOINTS))
    cmd = [binary, "--serve", "-r", str(rate), "-t", f"{secs:.3f}", f"--every={every}",
           f"--align={rate // gcd(rate, MIX_RATE)}", f"--nice={_SIDMIX_NICE}"]
    if ss > 0:
        cmd += ["-s", str(ss)]
    cmd.append(str(render_path))
    return cmd, total, ([tmp_src] if tmp_src is not None else [])


async def _oplmix_run(track_id: str, subsong: int, src: dict) -> "_SidMixRun | None":
    """The AdLib tune's oplvoices run, started when there is none (or it
    renders another render of the tune now); None when it can't run."""
    key = (track_id, int(subsong))
    sig = ("oplvoices", src["cache_key"])
    run = _live_run(key, sig)
    if run is None:
        starting = _OPLMIX_STARTING.get(key)
        if starting is not None:
            run = await asyncio.shield(starting)
        else:
            fut = _OPLMIX_STARTING[key] = _quiet(asyncio.get_running_loop().create_future())
            try:
                got = await _oplmix_cmd(src, int(subsong))
                if got is not None:
                    run = _SidMixRun(key, got[0], sig=sig, name="oplvoices", total=got[1])
                    run.cleanup = got[2]
                    _install_run(run)
            except BaseException:
                fut.set_result(None)
                raise
            finally:
                _OPLMIX_STARTING.pop(key, None)
            if not fut.done():
                fut.set_result(run)
    if run is None:
        return None
    _SIDMIX_RUNS.move_to_end(key)
    run.last = time.monotonic()
    return run


def oplmix_warm(track_id: str, subsong: int, src: dict) -> None:
    """Start the AdLib tune's oplvoices run in the background (its voices
    were read) — once its reference render is cached: a dict lookup when it
    runs already."""
    _LAST_WARM[0] = (track_id, int(subsong))
    run = _SIDMIX_RUNS.get((track_id, int(subsong)))
    if run is not None and not run.gone():
        _sidmix_touch(track_id, subsong)
        return
    if (track_id, int(subsong)) in _OPLMIX_STARTING:
        return
    _warm_after_reference("adlib", track_id, subsong, src,
                          lambda: _oplmix_run(track_id, int(subsong), src))


async def _adlib_mix_job(job: _Job, src: dict, subsong: int, mask: int, track_id: str,
                         start: int) -> None:
    """An AdLib mix: a branch of the tune's oplvoices run from the checkpoint
    before ``start`` less ``_SIDMIX_PREROLL_S``, resampled as the reference
    is; the render from the start (``_adlib_job``) when there is no run."""
    from soniqboom.api import stream as _s
    import asyncio.subprocess as asp
    out = job.work / "branch.pcm"       # (never ``_adlib_job``'s mix.pcm)
    fifo = job.work / "branch.fifo"
    at = max(0, int(start) - int(_SIDMIX_PREROLL_S * MIX_RATE))
    job.sidmix, job.sidmix_at = True, at
    ff = None
    bid = None
    try:
        names = await asyncio.to_thread(_sidecar_names, track_id, subsong) or []
        chans = _opl_channels(names)
        if not chans or min(chans) < 0:
            raise ValueError("no voices")
        chmask = 0
        for v, c in enumerate(chans):
            if mask & (1 << v):
                chmask |= 1 << c
        for attempt in (1, 2):
            run = await _oplmix_run(track_id, subsong, src)
            if run is None:
                raise ValueError("no oplvoices run (oplvoices 1.1 or later, a cached reference)")
            await asyncio.wait_for(run.ready.wait(), _SIDMIX_WAIT_S)
            at_in = at * run.rate // MIX_RATE
            await _sidmix_until(run, at_in)
            if run.gone() and attempt == 1:
                continue
            path = out
            if run.rate != MIX_RATE:
                if _s._SOXR_OK is None:
                    await asyncio.to_thread(_s._ffmpeg_has_soxr)
                path = fifo
                await asyncio.to_thread(os.mkfifo, path, 0o600)
                ffmpeg = shutil.which(_s.settings.ffmpeg_path or "ffmpeg")
                if not ffmpeg:
                    raise ValueError("no ffmpeg")
                ff = await _s._spawn_render(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                     "-f", "s16le", "-ar", str(run.rate), "-ac", "2", "-i", str(path),
                     "-af", _s._opl_resample_filter(), "-c:a", "pcm_s16le",
                     "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "s16le", str(out)],
                    stdout=asp.DEVNULL, stderr=asp.DEVNULL)
            bid, first = await run.branch(chmask, at_in, path)
            break
    except asyncio.CancelledError:
        if ff is not None and ff.returncode is None:
            _s._kill_render_proc(ff)
        raise
    except Exception as exc:                            # noqa: BLE001
        if ff is not None and ff.returncode is None:
            _s._kill_render_proc(ff)
        log.info("voice mixer: no oplvoices branch (%s): the AdLib mix from the start", exc)
        job.base, job.sidmix, job.sidmix_at = 0, False, None
        await _adlib_job(job, src, subsong, mask, track_id)
        return
    job.channels = 2
    job.files = [(out, 0, 4, 1)]
    job.measure = True
    job.total = run.total
    job.base = first * MIX_RATE // run.rate            # (on the --align grid: exact)
    fin = run.finished[bid]
    try:
        size, still = -1, time.monotonic()
        while not fin.done() or (ff is not None and ff.returncode is None):
            waits = {fin} if not fin.done() else set()
            if ff is not None and ff.returncode is None:
                waits.add(asyncio.ensure_future(ff.wait()))
            await asyncio.wait(waits, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            for w in waits:
                if w is not fin and not w.done():
                    w.cancel()
            try:
                n = (await asyncio.to_thread(out.stat)).st_size
            except OSError:
                n = 0
            if n != size:
                size, still = n, time.monotonic()
            elif time.monotonic() - still > _SIDMIX_STALL_S:
                raise ValueError("the oplvoices branch stopped")
            if ff is not None and ff.returncode is not None and not fin.done():
                # (the branch's "done" may come after the resampler, at the
                # end of its file, has exited — a low-priority branch on a
                # busy or one-CPU host: given a moment)
                if ff.returncode != 0:
                    raise ValueError(f"the resampler exited {ff.returncode}")
                try:
                    await asyncio.wait_for(asyncio.shield(fin), 5.0)
                except asyncio.TimeoutError:
                    raise ValueError("the oplvoices branch did not end") from None
        fin.result()                                    # (an error the branch reported: raised)
        if ff is not None and ff.returncode != 0:
            raise ValueError(f"the resampler exited {ff.returncode}")
        job.total = min(job.total, job.frames_ready()) if job.total else job.frames_ready()
        job.done = True
        return
    except asyncio.CancelledError:
        if ff is not None and ff.returncode is None:
            _s._kill_render_proc(ff)
        raise
    except Exception as exc:                            # noqa: BLE001
        if ff is not None and ff.returncode is None:
            _s._kill_render_proc(ff)
        log.info("voice mixer: the oplvoices branch failed (%s): the AdLib mix from the start", exc)
    finally:
        run.finished.pop(bid, None)
    _restart_from_zero(job, out, fifo)
    await _adlib_job(job, src, subsong, mask, track_id)


# ── Tracker modules through core/trackmix ──────────────────────────────────
#
# A tracker module's reference render is openmpt123's (``stream.
# _render_tracker``): libopenmpt, 48 kHz float.  Its mixes come from the same
# library with the same plan (``stream.tracker_render_plan``: the Amiga
# resampler ctls, the subsong, a loop count, the capture's cut and fade) read
# in the same 50 ms blocks (``core/tracker_voices``) — every channel heard,
# that is the reference bit for bit here, and the run checks it as it goes
# (``core/trackmix``: compared with the cached WAV each second, up to
# ``trackmix.TOLERANCE``; a run that differs ends, and no mix of that render
# of that file is offered — ``_TRACKMIX_DIFFERS``, keyed by the file's size
# and time too, so an edited module is looked at again).  Channels are muted
# with libopenmpt's own channel mute: from the checkpoint on a branch is the
# render with them muted from the start (measured: RMS 0).  The mix is 32-bit
# float like the reference (``X-Voices-Format: f32``).  A branch renders at
# most ``_TRACKMIX_AHEAD_S`` past what was last read (``<file>.want``,
# ``trackmix.pace``): a mix kept but not heard stops growing.  Without the
# helper (the macOS app bundle) a mix is the same render from the start,
# in-process and paced alike (``_tracker_mix_render``), beside an every-
# channel copy compared with the reference.
#
# The run is the read-ahead's (warm.js) only once the tune has played
# ``_TRACKMIX_WARM_AFTER_S`` (a tune skipped sooner costs nothing), at nice
# 19; opening the Voices tab or a Mute starts it at once.
#
# Scopes (only seen: libopenmpt's own interpolation, not the Amiga
# resampler; one libopenmpt instance): ``_SCOPE_WIN_S`` windows, the one at
# the playhead first for every channel — those shown in the tab first (the
# client's ``vis``) — then outward, ahead first, round-robin across the
# channels, within ``_SCOPE_BEHIND_WINS`` / ``_SCOPE_AHEAD_WINS`` windows of
# the playhead (kept in memory; windows further away are dropped), at
# ``PRIO_VU``.  A seek or a scroll re-orders what comes next.
#
# Modules openmpt123 doesn't play (an old MED module — zxtune; an early DSIK
# one — milkyrender; anything uade plays) and modules longer than
# ``_TRACKER_MAX_S`` have no mixer.

_TRACKER_RATE = 48000                    # (= stream._TRACKER_RATE)
_TRACKER_MAX_S = 1800.0                  # longest module with a mixer (libgme / AdLib: _MAX_TUNE_S)
_MASK_BITS = 256                         # (more channels than libopenmpt's modules have)
_TRACKMIX_CHECKPOINTS = 120              # (a forked Python process each, ~4.4 MB: a 30-min module's 15 s apart)
_TRACKMIX_NICE = 19
_TRACKMIX_AHEAD_S = 60.0                 # a branch renders this far past the last read, no further
_TRACKMIX_WARM_AFTER_S = 20.0            # the read-ahead starts a run once the tune has played this long
_READ_SAMPLES_MAX = 2 * _TRACKER_RATE * 20   # one answer of …/voices/pcm: samples, every voice together
_SCOPE_WIN_S = 20.0
_SCOPE_AHEAD_WINS = 6
_SCOPE_BEHIND_WINS = 2
_SCOPE_ORDER = (0, 1, -1, 2, 3, -2, 4, 5, 6)   # windows from the playhead's, ahead first
_TRACKMIX_STARTING: "dict[tuple, asyncio.Future]" = {}
_TRACKMIX_DELAYED: "set[tuple]" = set()          # read-aheads waiting for the tune to have played a while
_TRACKMIX_DIFFERS: "OrderedDict[tuple, str]" = OrderedDict()  # file ident → what the run said
_TRACKER_PLANS: "OrderedDict[tuple, dict]" = OrderedDict()    # file ident → ``_tracker_plan``
_TRACKER_NAMES: "OrderedDict[tuple, list]" = OrderedDict()    # file ident → channel names
_TRACKER_NAMES_BY_KEY: "OrderedDict[str, list]" = OrderedDict()   # cache key → the last names read


def _tracker_scope_rate(voices: int) -> int:
    """The scope rate of a module with ``voices`` channels: lower for many
    (64 channels' scopes are 64 streams)."""
    return 12000 if voices <= 32 else 8000            # (libopenmpt: 8 kHz at least)


def _lru_put(d: "OrderedDict", k, v, cap: int = 16) -> None:
    d[k] = v
    d.move_to_end(k)
    while len(d) > cap:
        d.popitem(last=False)


async def _src_ident(src: dict) -> tuple:
    """(cache key, size, mtime) of the play's source: what a verdict on a
    render (``_TRACKMIX_DIFFERS``) or a read of the module holds for — an
    edited module (same id, same key) is another."""
    try:
        st = await asyncio.to_thread(os.stat, src["src"])
        return (src["cache_key"], st.st_size, st.st_mtime_ns)
    except OSError:
        return (src["cache_key"], None, None)


async def _differs(src: dict) -> bool:
    return (await _src_ident(src)) in _TRACKMIX_DIFFERS


def _trackmix_differs(sig, msg: str) -> None:
    """A run found its render differs from the reference: no mixes of it."""
    ident = sig[1] if isinstance(sig, tuple) and len(sig) > 1 else None
    if ident:
        _lru_put(_TRACKMIX_DIFFERS, ident, msg, 256)
        log.warning("voice mixer: the tracker mix of %s %s — not offered", ident, msg)


def _trackmix_ok() -> bool:
    from soniqboom.core import tracker_voices
    from soniqboom.core.merger import _is_bundled
    import sys
    return tracker_voices.is_available() and bool(sys.executable) and not _is_bundled()


def _openmpt_plays(head: bytes) -> bool:
    """Does ``_render_tracker`` hand a module starting with ``head`` to
    openmpt123 (not an early DSIK — milkyrender — or old MED — zxtune)?"""
    from soniqboom.api import stream as _s
    return head[:4] != _s._DSM_EARLY_MAGIC and not _s._old_med(head[:4])


async def _src_bytes(src: dict) -> "bytes | None":
    """The module's bytes (a ZIP member pinned while it is read)."""
    from soniqboom.api import stream as _s
    if src.get("pin"):
        _s._zip_pin(src["pin"])
    try:
        return await _s._pb_at(src["src"], src["src"].read_bytes)
    except OSError:
        return None
    finally:
        if src.get("pin"):
            with contextlib.suppress(Exception):
                _s._zip_unpin(src["pin"])


def _key_now(src: dict, subsong: int) -> bool:
    """Is the play's render key still the key of the settings in force?"""
    from soniqboom.api import stream as _s
    return not src.get("track_id") or \
        _s._ck(src["track_id"], "tracker", subsong=int(subsong)) == src["cache_key"]


async def _tracker_plan(src: dict, subsong: int, wait: bool = True,
                        ref: bool = True) -> "dict | None":
    """What the reference render of this tune was made with, and the render
    itself: ``data`` (the module), ``subsong`` (the subsong libopenmpt
    selects, None for its default play), ``repeat``, ``ctls``, ``fade``
    (frames), ``frames`` / ``ref`` (the cached WAV), ``ident``.  None when
    openmpt123 doesn't play it, the reference isn't a 48 kHz float render
    or is longer than ``_TRACKER_MAX_S``, the tracker settings changed since
    it was played (its render's key is another's now: the next play's —
    checked again once the plan, made from the settings in force, is in), or
    (``wait`` False) it isn't cached yet — ``wait``: for a render in
    progress.  ``ref`` False (scopes): the reference isn't looked at
    (``frames`` is the planned length; no decode of a packed render)."""
    from soniqboom.core import trackmix
    from soniqboom.core.conversion_cache import get_cached, inflight_event
    key = src["cache_key"]
    if not _key_now(src, subsong):
        return None
    if not ref:
        return await _tracker_plan_of(src, subsong, None, None)
    wav = await get_cached(key)
    if wav is None and wait:
        ev = inflight_event(key)
        if ev is not None:
            try:
                await asyncio.wait_for(ev.wait(), _TRACKER_MAX_S)
            except asyncio.TimeoutError:
                return None
            wav = await get_cached(key)
    if wav is None:
        return None
    lay = await asyncio.to_thread(trackmix.ref_layout, str(wav))
    if (lay is None or lay[2] != _TRACKER_RATE or lay[3] != 2
            or not 0 < lay[1] <= _TRACKER_MAX_S * _TRACKER_RATE):
        return None
    return await _tracker_plan_of(src, subsong, wav, lay[1])


async def _tracker_plan_of(src: dict, subsong: int, wav, frames: "int | None") -> "dict | None":
    """``_tracker_plan`` from the module on (``wav`` / ``frames``: the
    reference's; None: the planned length)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import tracker_voices
    data = await _src_bytes(src)
    if not data or not _openmpt_plays(data[:4]):
        return None
    ident = await _src_ident(src)
    cached = _TRACKER_PLANS.get(ident)
    if cached is None or cached["subsong_index"] != int(subsong):
        plan = await _s.tracker_render_plan(src["src"], int(subsong), data=data)
        if not _key_now(src, subsong):
            return None                     # (the settings changed while it was made)
        args = plan["args"]
        sel = int(args[args.index("--subsong") + 1]) if "--subsong" in args else None
        rep = int(args[args.index("--repeat") + 1]) if "--repeat" in args else 0
        cut = plan["cut_kw"]
        fade = (0, 0)
        if cut and cut.get("fade_s", 0) > 0:
            end = int(round(cut["stop_after_s"] * _TRACKER_RATE))
            n = int(round(max(0.0, cut["fade_s"]) * _TRACKER_RATE))
            fade = (end - n, n)
        cached = {"subsong_index": int(subsong), "subsong": sel, "repeat": rep,
                  "ctls": tracker_voices.ctls_from_args(args), "fade": fade,
                  "planned": int(round(plan["expected_s"] * _TRACKER_RATE))}
        _lru_put(_TRACKER_PLANS, ident, cached, 64)
    elif not _key_now(src, subsong):
        return None
    if frames is None:
        frames = cached["planned"]
        if not 0 < frames <= _TRACKER_MAX_S * _TRACKER_RATE:
            return None
    return {**cached, "data": data, "frames": frames, "ref": wav, "ident": ident}


class _NotReadable(Exception):
    """The module's bytes can't be read right now (a share, a ZIP member, an
    online file still arriving): ask again — not an "unsupported" verdict."""


async def _tracker_voices(src: dict) -> "list[str] | None":
    """The tune's channels as the mixer names them (``tracker_voices.
    channel_names``); None when it has no tracker mixer here;
    ``_NotReadable`` when its bytes can't be read now."""
    from soniqboom.core import tracker_voices
    if not tracker_voices.is_available():
        return None
    ident = await _src_ident(src)
    if ident in _TRACKMIX_DIFFERS:
        return None
    names = _TRACKER_NAMES.get(ident)
    if names is None:
        data = await _src_bytes(src)
        if data is None:
            raise _NotReadable()
        if not data or not _openmpt_plays(data[:4]):
            return None

        def _read() -> "list[str]":
            r = tracker_voices.TrackerRender(data)
            try:
                return tracker_voices.channel_names(r.voices, r.names())
            finally:
                r.close()
        try:
            names = await _owned(_read)
        except ValueError:
            return None
        _lru_put(_TRACKER_NAMES, ident, names, 64)
    _lru_put(_TRACKER_NAMES_BY_KEY, src["cache_key"], names, 64)
    return list(names) or None


_TRACKER_INSTR: "OrderedDict[tuple, list]" = OrderedDict()


async def _tracker_instrument_list(src: dict) -> "list[dict]":
    """The instruments (samples, in a module without instruments) the
    module's patterns play, in module order — what its instrument stems
    would hold at most (the Voices tab offers them for two or more):
    ``{"n": its number (from 1), "nn": that number as its file names it
    ("03": padded to the module's highest), "name": as its file is named}`` —
    ``export_audio.instrument_labels`` (the Voices tab's "Download single
    instruments" list).  Empty where libopenmpt here can't mute instruments
    or the file can't be read."""
    from soniqboom.api.export_audio import _plain, instrument_labels
    from soniqboom.core import tracker_voices
    try:
        ident = await _src_ident(src)
    except Exception:                                   # noqa: BLE001
        return []
    got = _TRACKER_INSTR.get(ident)
    if got is not None:
        return [dict(x) for x in got]
    data = await _src_bytes(src)
    if not data:
        return []

    def _read() -> "list[dict]":
        r = tracker_voices.TrackerRender(data)
        try:
            if r._set_inst_mute is None:
                return []
            kind, names = r.instrument_names()
            labels, _named, w = instrument_labels(kind, names)
            return [{"n": i + 1, "nn": f"{i + 1:0{w}d}", "name": _plain(labels[i])}
                    for i in sorted(r.used_instruments()) if 0 <= i < len(names)]
        finally:
            r.close()
    try:
        got = await _owned(_read)
    except ValueError:
        got = []
    _lru_put(_TRACKER_INSTR, ident, got, 64)
    return [dict(x) for x in got]


async def _trackmix_cmd(src: dict, subsong: int,
                        wait: bool = True) -> "tuple[list[str], int, list[Path], tuple] | None":
    """The command of a tracker tune's trackmix run, its length (frames),
    the temp file of the module (the run removes it once read) and the
    file's ident.  A cancel while the module is written leaves no file."""
    import sys
    plan = await _tracker_plan(src, subsong, wait)
    if plan is None:
        return None
    total = plan["frames"]
    every = max(1, -(-(total // _TRACKER_RATE) // _TRACKMIX_CHECKPOINTS))
    data = plan["data"]
    fd, name = tempfile.mkstemp(prefix="sbtrackmix", suffix=".bin", dir=_render_dir())

    def _write() -> None:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    try:
        await _owned(_write)                 # (a cancel waits for the write, then the file goes)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    # (the server's own package, wherever the interpreter's site-packages
    # point: a run of another copy's code would not be the server's render)
    root = str(Path(__file__).resolve().parent.parent.parent)
    boot = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from soniqboom.core.trackmix import main; sys.exit(main())")
    cmd = [sys.executable, "-I", "-c", boot, root, "--data", name, "--rm-data",
           "--frames", str(total), "--ref", str(plan["ref"]), "--rate", str(_TRACKER_RATE),
           "--fade", f"{plan['fade'][0]},{plan['fade'][1]}", "--every", str(every),
           "--nice", str(_TRACKMIX_NICE)]
    if plan["subsong"] is not None:
        cmd += ["--subsong", str(plan["subsong"])]
    if plan["repeat"]:
        cmd += ["--repeat", str(plan["repeat"])]
    for k, v in plan["ctls"]:
        cmd += ["--ctl", f"{k}={v}"]
    return cmd, total, [Path(name)], plan["ident"]


async def _trackmix_run(track_id: str, subsong: int, src: dict,
                        wait: bool = True) -> "_SidMixRun | None":
    """The tracker tune's trackmix run, started when there is none (or it
    renders another render of the tune now); None when it can't run."""
    if not _trackmix_ok() or await _differs(src):
        return None
    key = (track_id, int(subsong))
    run = _live_run(key, ("trackmix", await _src_ident(src)))
    if run is None:
        starting = _TRACKMIX_STARTING.get(key)
        if starting is not None:
            run = await asyncio.shield(starting)
        else:
            fut = _TRACKMIX_STARTING[key] = _quiet(asyncio.get_running_loop().create_future())
            try:
                got = await _trackmix_cmd(src, int(subsong), wait)
                if got is not None:
                    run = _SidMixRun(key, got[0], sig=("trackmix", got[3]), name="trackmix",
                                     total=got[1])
                    run.cleanup = got[2]
                    _install_run(run)
            except BaseException:
                fut.set_result(None)
                raise
            finally:
                _TRACKMIX_STARTING.pop(key, None)
            if not fut.done():
                fut.set_result(run)
    if run is None:
        return None
    _SIDMIX_RUNS.move_to_end(key)
    run.last = time.monotonic()
    return run


def trackmix_warm(track_id: str, subsong: int, src: dict, at_once: bool = True) -> None:
    """Start the tracker tune's trackmix run in the background (its voices
    were read) once its reference render is cached — for a read-ahead
    (``at_once`` False) only once the tune has played
    ``_TRACKMIX_WARM_AFTER_S`` and is still the newest read: a dict lookup
    when it runs already."""
    me = (track_id, int(subsong))
    _LAST_WARM[0] = me
    run = _SIDMIX_RUNS.get(me)
    if run is not None and not run.gone():
        _sidmix_touch(track_id, subsong)
        return
    if not _trackmix_ok() or me in _TRACKMIX_STARTING:
        return

    def go() -> None:
        _warm_after_reference("tracker", track_id, subsong, src,
                              lambda: _trackmix_run(track_id, int(subsong), src, wait=False))
    wait = (src.get("noted_at") or 0.0) + _TRACKMIX_WARM_AFTER_S - time.monotonic()
    if at_once or wait <= 0:
        go()
        return
    if me in _TRACKMIX_DELAYED:
        return
    _TRACKMIX_DELAYED.add(me)

    async def later():
        try:
            await asyncio.sleep(wait)
        finally:
            _TRACKMIX_DELAYED.discard(me)
        now = _SOURCES.get(me)
        if _LAST_WARM[0] == me and now is not None and now.get("cache_key") == src["cache_key"]:
            go()                                # (still the tune played, the same render)
    from soniqboom.api import stream as _s
    t = asyncio.ensure_future(later())
    t.add_done_callback(_warm_done)
    _s._bg_keep(t)


_WANT_LOCK = threading.Lock()


def _write_want(job: _Job, frame: int) -> None:
    """How far a tracker mix may render: ``frame`` (a branch's ``.want``
    file, the in-process render's ``job.pace_to``) — only ever further.
    Blocking."""
    with _WANT_LOCK:
        if frame <= job.pace_to:
            return
        job.pace_to = frame
        if job.sidmix:
            p = job.work / "branch.pcm.want"
            tmp = job.work / "branch.pcm.want.tmp"
            with contextlib.suppress(OSError):
                tmp.write_text(str(int(frame)))
                os.replace(tmp, p)


async def _tracker_mix_job(job: _Job, src: dict, subsong: int, mask: int, track_id: str,
                           start: int) -> None:
    """A tracker mix: a trackmix branch (``_branch_job``); the same render
    from the start in-process (``_tracker_mix_render``) when trackmix can't
    make it — never when a run found the render differs from the reference."""
    job.pace_to = 0
    job.sidmix = True
    await asyncio.to_thread(_write_want, job, int(start) + int(_TRACKMIX_AHEAD_S * _TRACKER_RATE))

    async def run():
        return await _trackmix_run(track_id, subsong, src)

    async def fallback():
        await _tracker_mix_render(job, src, subsong, mask)
    await _branch_job(job, start, run, int(mask), fallback, "the tracker render failed")


async def _tracker_mix_render(job: _Job, src: dict, subsong: int, mask: int) -> None:
    """The mix from the start, in-process: ``TrackerRender`` with the
    channels left out muted, in slices at ``PRIO_NEXT``, no further than
    ``job.pace_to`` — beside the same render with every channel heard,
    compared with the reference slice by slice as trackmix's run is (a
    difference: no mix of this render)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import tracker_voices, trackmix
    renders: list = []
    fh = ref = None
    try:
        plan = await _tracker_plan(src, subsong)
        if plan is None or plan["ident"] in _TRACKMIX_DIFFERS:
            raise ValueError("no tracker mix of this render")
        mk = functools.partial(tracker_voices.TrackerRender, plan["data"], subsong=plan["subsong"],
                               repeat=plan["repeat"], ctls=plan["ctls"], frames=plan["frames"],
                               fade=plan["fade"])
        async with _s._bg_render_sem.slot(_s.PRIO_NEXT):
            renders.append(await _owned(mk))
            renders.append(await _owned(mk))
        mix, check = renders
        mix.set_audible(mask)
        lay = await asyncio.to_thread(trackmix.ref_layout, str(plan["ref"]))
        p = job.work / "mix.pcm"
        fh = open(p, "wb")
        job.channels, job.total, job.base = 2, plan["frames"], 0
        job.files = [(p, 0, 8, 1)]
        done = 0

        def _slice(k: int, at: int) -> "float | None":
            fh.write(mix.read(k))
            fh.flush()
            got = check.read(k)
            fd = os.open(plan["ref"], os.O_RDONLY)          # (not held: an evicted reference goes)
            try:
                want = os.pread(fd, len(got), lay[0] + at * 8).ljust(len(got), b"\0")
            finally:
                os.close(fd)
            if got == want:
                return None
            d = trackmix.max_diff(got, want)
            return d if d > trackmix.TOLERANCE else None
        while done < job.total:
            while done >= job.pace_to:
                await asyncio.sleep(0.1)        # (nobody read near here yet: no further)
            k = min(int(_SLICE_S * job.rate), job.total - done)
            async with _s._bg_render_sem.slot(_s.PRIO_NEXT):
                d = await _owned(_slice, k, done)
            if d is not None:
                _trackmix_differs(("trackmix", plan["ident"]),
                                  f"differs from the reference at {done / job.rate:.0f} s (by {d:.3g})")
                raise ValueError("the tracker render differs from the reference")
            done += k
            job.ready = done
        job.done = True
    except BaseException as exc:                        # noqa: BLE001
        _job_failed(job, exc, "the tracker render failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        for f in (fh, ref):
            if f is not None:
                f.close()
        for r in renders:
            r.close()


def _scope_next(job: _Job, nwin: int) -> "tuple[int, int] | None":
    """The next (channel, window) of a tracker scope job: the playhead's
    window first, then ``_SCOPE_ORDER``; the channels shown (``job.focus``)
    first in each.  Drops the windows that fell out of range."""
    head, lo, hi = job.focus
    n = len(job.wins)
    k0 = min(max(0, nwin - 1), max(0, head // job.wf))
    keep = range(k0 - _SCOPE_BEHIND_WINS, k0 + _SCOPE_AHEAD_WINS + 1)
    for w in job.wins:
        for k in [k for k in w if k not in keep]:
            del w[k]
    lo, hi = max(0, min(lo, n - 1)), max(0, min(hi, n - 1))
    order = list(range(lo, hi + 1)) + [v for v in range(n) if not lo <= v <= hi]
    for d in _SCOPE_ORDER:
        k = k0 + d
        if 0 <= k < nwin:
            for v in order:
                if k not in job.wins[v]:
                    return v, k
    return None


async def _tracker_scope_job(job: _Job, src: dict, subsong: int) -> None:
    """Each channel alone, mono 16-bit at the scope rate, in windows around
    the playhead (``_scope_next``; ``job.focus`` = (playhead frame, first and
    last channel shown), set by each ask), one libopenmpt instance seeking
    to each window, at ``PRIO_VU``; runs until the job is closed (nobody
    asked for ``_JOB_IDLE_S``)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import tracker_voices
    r = None
    try:
        plan = (await _tracker_plan(src, subsong, ref=False)
                or await _tracker_plan(src, subsong))       # (no planned length: the render's)
        try:
            names = await _tracker_voices(src)
        except _NotReadable:
            names = None
        if plan is None or not names:
            raise ValueError("no tracker scopes of this render")
        n = len(names)
        rate = _tracker_scope_rate(n)
        job.rate, job.channels = rate, n
        job.total = -(-plan["frames"] * rate // _TRACKER_RATE)
        job.wf = int(_SCOPE_WIN_S * rate)
        nwin = -(-job.total // job.wf)
        if job.focus is None:
            job.focus = (0, 0, n - 1)
        job.wins = [{} for _ in range(n)]
        # (only seen: libopenmpt's own interpolation, not the Amiga resampler)
        ctls = [(k, v) for k, v in plan["ctls"] if not k.startswith("render.resampler.emulate_amiga")]
        mk = functools.partial(tracker_voices.TrackerRender, plan["data"], subsong=plan["subsong"],
                               repeat=plan["repeat"], ctls=ctls, rate=rate, mono=True)
        async with _s._bg_render_sem.slot(_s.PRIO_VU):
            r = await _owned(mk)

        def _window(v: int, k: int) -> bytes:
            r.solo(v)
            r.seek_frame(k * job.wf)
            return r.read(min(job.wf, job.total - k * job.wf))
        while True:
            nxt = _scope_next(job, nwin)
            if nxt is None:
                job.wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(job.wake.wait(), 5.0)
                continue
            v, k = nxt
            async with _s._bg_render_sem.slot(_s.PRIO_VU):
                data = await _owned(_window, v, k)
            job.wins[v][k] = data
    except BaseException as exc:                        # noqa: BLE001
        _job_failed(job, exc, "the tracker scopes failed")
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        if r is not None:
            r.close()


async def _tracker_scope_answer(job: _Job, start: int, count: int, vis: "str | None") -> Response:
    """``…/voices/pcm?kind=scope`` of a tracker module: the windows asked
    for become the job's focus; the answer waits up to ``_SCOPE_WAIT_S`` for
    every channel's data there, then sends what is in (``X-Voices-Partial``
    when some channel's isn't); 202 while no channel has any."""
    n = job.channels or len(_TRACKER_NAMES_BY_KEY.get(job.cache_key or "", ()) or ())
    lo, hi = 0, max(0, n - 1)
    if vis:
        a, _, b = vis.partition("-")
        lo, hi = sorted((int(a), int(b)))
    job.focus = (int(start), lo, hi)
    job.wake.set()
    deadline = time.monotonic() + _SCOPE_WAIT_S
    while not job.error:
        job.last = time.monotonic()
        if job.wins is not None:
            count = max(1, min(count, (job.total or 0) - start,
                               _READ_SAMPLES_MAX // max(1, job.channels)))
        if job.wins is not None and all(job.win_has(v, start, start + count)
                                        for v in range(min(lo, job.channels - 1), min(hi, job.channels - 1) + 1)):
            break                               # (the channels shown are in: the rest follow)
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.03)
    if job.error:
        if _JOBS.get(job.key) is job:
            _JOBS.pop(job.key, None)
            job.close()
        raise HTTPException(422, job.error)
    hdr = {"Cache-Control": "no-store", "X-Voices-Rate": str(job.rate),
           "X-Voices-Channels": str(job.channels)}
    if job.wins is None or start >= (job.total or 0):
        hdr["X-Voices-Done"] = "1" if job.wins is not None else "0"
        return Response(status_code=204 if job.wins is not None else 202, headers=hdr)
    m = min(count, job.total - start, max(1, _READ_SAMPLES_MAX // max(1, job.channels)))
    if not any(job.win_has(v, start, start + 1) for v in range(job.channels)):
        return Response(status_code=202, headers=hdr)
    data = job.read(start, m)
    hdr.update({"X-Voices-Start": str(start), "X-Voices-Frames": str(m),
                "X-Voices-Total": str(job.total),
                "X-Voices-Done": "1" if start + m >= job.total else "0"})
    if not job.covered(start + m, start):
        hdr["X-Voices-Partial"] = "1"
    return Response(content=data, media_type="application/octet-stream", headers=hdr)


_SCOPE_WAIT_S = 1.0


# ── HTTP ────────────────────────────────────────────────────────────────────

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response  # noqa: E402

from soniqboom.api.users import require_user as _require_user  # noqa: E402

from soniqboom.api.access_gate import visible_track as _visible_track  # noqa: E402

# (library access: a track id the account can't see is a 404 — api/access_gate.py)
router = APIRouter(prefix="/tracks", tags=["voices"], dependencies=[Depends(_visible_track)])


async def _resolve(track_id: str, subsong: "int | None", request: "Request | None"):
    from soniqboom.api import stream as _s
    from soniqboom.api.tracks import _as_played
    from soniqboom.core.data import get_track
    track_id = _as_played(track_id)
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    sub = _s.tune_index(track_id, track,
                        _s.explicit_wire(subsong if isinstance(subsong, int) else None, request))
    return track_id, track, sub


@router.get("/{track_id}/voices")
async def get_voices(track_id: str, subsong: "int | None" = Query(None, ge=0, le=1024),
                     warm: int = Query(0, ge=0, le=1),
                     request: Request = None, _user=Depends(_require_user)):
    """What the voice mixer offers for a tune: ``family`` ("gme", "adlib",
    "sid", "tracker" or null), its ``voices`` (names, in the per-voice meter's order),
    whether ``mute`` / ``scope`` work, the PCM ``rate`` and ``scope_rate``,
    ``pending`` (the voices are being read — ask again) and ``reason`` when
    nothing is offered ("unsupported", "skipped", "not-playing": play the
    tune first).  With voices: ``source`` (the stems ZIPs carry the tune's
    file — ``api/export_audio.py``) and, for a tracker module,
    ``instruments`` (how many its patterns play: its instrument stems).
    ``warm=1``: a read-ahead (``voices_info``)."""
    track_id, track, sub = await _resolve(track_id, subsong, request)
    out = await voices_info(track, track_id, sub, warm=bool(warm))
    return Response(content=json.dumps(out), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@router.get("/{track_id}/voices/pcm")
async def get_voice_pcm(track_id: str,
                        kind: str = Query("mix", pattern="^(mix|scope)$"),
                        mask: int = Query(0, ge=0, le=(1 << _MASK_BITS) - 1),
                        start: int = Query(0, ge=0, le=_TRACKER_RATE * 3 * 3600),
                        count: int = Query(MIX_RATE, ge=1, le=MIX_RATE * 20),
                        subsong: "int | None" = Query(None, ge=0, le=1024),
                        vis: "str | None" = Query(None, pattern=r"^\d{1,3}-\d{1,3}$"),
                        request: Request = None, _user=Depends(_require_user)):
    """PCM of the voice mixer's renders of a tune being played: ``kind=mix``
    — the tune with only the voices in ``mask`` (bit v = voice v; a tracker
    module has up to 127 channels) heard, little-endian, interleaved, at
    ``X-Voices-Rate`` with ``X-Voices-Channels`` — 16-bit, or 32-bit float
    with ``X-Voices-Format: f32`` (a tracker's, as its reference); ``kind=scope`` — each voice alone, mono 16-bit at
    the scope rate, one voice after another.  Frames ``start`` …
    ``start + count`` of the render (fewer at its end, or what is rendered
    so far after a wait).  202 while the render hasn't reached ``start``
    (``X-Voices-Ready``: frames rendered), 204 past its end, 409 for a tune
    this server isn't playing, 422 when the render failed."""
    track_id, track, sub = await _resolve(track_id, subsong, request)
    src = _SOURCES.get((track_id, sub))
    if src is None or _voice_family(track) is None:
        raise HTTPException(409, "Play this tune first")
    if src.get("family") == "sid":
        _drop_stale_sid_job(track, track_id, sub, kind, mask)
    _sidmix_touch(track_id, sub)
    if kind == "mix":
        _drop_far_sidmix_job(track_id, sub, mask, start)
    job = await _start_job(track, track_id, sub, kind, mask, src, start)
    if src.get("family") == "tracker":
        if kind == "scope":
            # (windows around the playhead, the channels shown first: ``vis``)
            return await _tracker_scope_answer(job, start, count, vis)
        if await _differs(src) and not job.error:
            job.error = "the tracker mix differs from the reference render"
        # (asked from here: rendered to a little past it — also after a seek
        # forward, before any frame there exists)
        await asyncio.to_thread(_write_want, job, start + count + int(_TRACKMIX_AHEAD_S * job.rate))
    deadline = time.monotonic() + _WAIT_S
    while True:
        job.last = time.monotonic()
        if job.error:
            if _JOBS.get(job.key) is job:
                _JOBS.pop(job.key, None)
                job.close()
            raise HTTPException(422, job.error)
        ready = job.frames_ready()
        if ready >= start + count or job.done:
            break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
    ready = job.frames_ready()
    hdr = {"Cache-Control": "no-store", "X-Voices-Rate": str(job.rate),
           "X-Voices-Channels": str(job.channels), "X-Voices-Ready": str(ready),
           "X-Voices-Done": "1" if job.done else "0"}
    if kind == "mix":
        hdr["X-Voices-Format"] = job.fmt
    if job.total is not None:
        hdr["X-Voices-Total"] = str(job.total)
    if ready <= start:
        return Response(status_code=204 if job.done else 202, headers=hdr)
    # (bounded per answer: a 64-channel scope's frames are 64 voices' — and
    # a tracker mix renders no further than a little past what is read)
    n = min(count, ready - start, max(1, _READ_SAMPLES_MAX // max(1, job.channels)))
    data = await asyncio.to_thread(job.read, start, n)
    hdr.update({"X-Voices-Start": str(start), "X-Voices-Frames": str(n)})
    if not job.done and not await asyncio.to_thread(job.covered, start + n):
        # (some voice reads silent here — its render hasn't reached it: ask again)
        hdr["X-Voices-Partial"] = "1"
    return Response(content=data, media_type="application/octet-stream", headers=hdr)
