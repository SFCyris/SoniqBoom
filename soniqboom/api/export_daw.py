# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A rendered tune as a DAW session: ``kind=logic`` and ``kind=midi`` of the
export job (``api/export_audio.py`` — its limits, progress, stems cache and
download; this module makes the files).

``kind=logic`` — "<Artist - Title> - LogicPro.zip":

* ``<Artist - Title>.logicx`` — a Logic Pro project (``core/daw/logic.py``):
  - a tracker module libopenmpt plays: an audio track per channel (or per
    channel and instrument: ``tracks=instrument``) whose regions are the
    channel's stem cut at its notes (``core/daw/kit.py``), and a MIDI track
    per channel and instrument with the same notes;
  - a SID / libgme / AdLib tune: an audio track per voice, its whole stem;
  - any other rendered tune: one audio track, the full mix.
  The audio is the render as it is (PCM at the render's depth, its gain
  applied, at its own stereo width — the listener's width setting is a
  playback matter); a mono render is written as two equal channels.
* ``Sampler Instruments/`` (tracker) — one Logic Sampler instrument
  (``core/daw/exs.py``) per MIDI track, playing the project's own audio
  files (``Samples/`` holds them again for the instruments).
* ``<Artist - Title>.mid`` (tracker), ``00 Full mix.flac`` (a tune with
  voices), ``README.txt``, ``About these files.txt``, ``Source/``.

``kind=midi`` — the ``.mid`` alone: no stem is rendered.

The stems are the stems kinds' own (``export_audio._STEMS``, their cache
entries, their silence rules): a voice that adds nothing is left out.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import math
import os
import re
import shutil
import sys
import textwrap
import time
from fractions import Fraction
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.core.daw import exs, kit as kitmod, logic, midi, timeline

log = logging.getLogger(__name__)

README_NAME = "README.txt"
MIX_NAME = "00 Full mix.flac"
SAMPLER_NOTES = "Notes for the instruments.mid"
_COLS = 76


# ── audio: a render as the PCM a project holds ──────────────────────────────

def project_rate(ref) -> int:
    """The project's sample rate: the render's where Logic's writer knows
    it, else 48 kHz (the files are resampled)."""
    return ref.rate if ref.rate in logic.RATES else 48000


# A quiet render — a chip playing a few voices of its many, as libkss's or
# zxtune's mixers leave it — would be barely heard in Logic: every audio file
# of the project (the full mix, the voices, their regions, the instruments
# recorded at the tune's levels) is raised by one gain so the full mix peaks
# between ``_LIFT_TO`` and 6 dB below it.  The gain is a power of two: a
# sample times it is exact, so tracks that add up to the full mix sample for
# sample still do.
_LIFT_TO = 10 ** (-1 / 20)            # −1 dBFS
_LIFT_MAX = 64                        # (at most ×64: +36 dB)


def _render_peak(ref) -> "float | None":
    """The render's peak, linear (1.0 = full scale): a float render's
    (``stream.render_peak``), a 16-bit one's read here.  None for another.
    Blocking."""
    from soniqboom.api import stream as _s
    if ref.float_src:
        return _s.render_peak(ref.wav)
    if ref.bits != 16:
        return None
    import array
    top = 0
    with open(ref.wav, "rb") as fh:
        fh.seek(ref.offset)
        left = ref.frames * ref.channels * 2
        while left > 0:
            raw = fh.read(min(left, 1 << 20) & ~1)
            if not raw:
                break
            left -= len(raw)
            a = array.array("h")
            a.frombytes(raw)
            if sys.byteorder == "big":
                a.byteswap()
            top = max(top, max(a), -min(a))
    return top / 32768


def lift(ref) -> float:
    """The gain — a power of two — that raises a quiet render's full mix
    to within 6 dB under ``_LIFT_TO`` (1.0: one that is loud enough, or
    overloaded — ``render_gain`` lowers that).  Blocking."""
    if ref.gain < 1.0:
        return 1.0
    peak = _render_peak(ref)
    if not peak or peak <= 0:
        return 1.0
    g = 1
    while g < _LIFT_MAX and peak * g * 2 <= _LIFT_TO:
        g *= 2
    return float(g)


def _lift_wav(path: Path, gain: float) -> None:
    """A recorded instrument's WAV raised by ``gain`` in place — its header
    and size kept (a Sampler instrument points into it); never past full
    scale (the gain then less for this one).  A WAV ``logic._wav_layout``
    doesn't read as 16-bit PCM is left as it is (the recorders write
    16-bit).  Blocking."""
    import array
    off, dlen, _r, bits, _ch, _e = logic._wav_layout(path)
    with open(path, "rb") as fh:
        data = fh.read()
    body = data[off:off + dlen]
    if bits == 16:
        a = array.array("h")
        a.frombytes(body[:len(body) & ~1])
        top = max(max(a), -min(a)) if a else 0
    elif bits == 32:
        a = array.array("f")
        a.frombytes(body[:len(body) & ~3])
        top = max(max(a), -min(a)) * 32768 if a else 0
    else:
        return
    if sys.byteorder == "big":
        a.byteswap()
    if not top:
        return
    g = min(gain, 32767 * 0.98 / top)
    if g <= 1.0:
        return
    if bits == 16:
        a = array.array("h", (max(-32768, min(32767, round(x * g))) for x in a))
    else:
        a = array.array("f", (x * g for x in a))
    if sys.byteorder == "big":
        a.byteswap()
    with open(path, "r+b") as fh:
        fh.seek(off)
        fh.write(a.tobytes())


async def _lift_instruments(made: "list[tuple[str, Path]]", gain: float, skip=()) -> None:
    """The recorded instruments' audio (``Sampler Instruments/…wav``) raised
    by the project's gain (``lift``) — but for ``skip``: ones cut from the
    project's own (raised) tracks."""
    if gain <= 1.0:
        return
    skip = {Path(p) for p in skip}
    for member, path in made:
        if member.startswith("Sampler Instruments/") and member.endswith(".wav") \
                and Path(path) not in skip:
            try:
                await asyncio.to_thread(_lift_wav, Path(path), gain)
            except (OSError, ValueError):               # (one left at its level)
                log.info("instrument audio %s not raised", Path(path).name, exc_info=True)


async def _pcm(exp, src: Path, out: Path, ref, *, rate: int) -> None:
    """``src`` (a WAV of the render's kind) as ``out``: stereo PCM — 24-bit
    for a float render, else 16 — with the render's gain, exactly the
    reference's length."""
    from soniqboom.api import stream as _s
    info = await asyncio.to_thread(ex._wav_info, src)
    if info is None:
        raise ex._Fail("A render could not be read.")
    tag, channels = info[0], info[1]
    af = []
    if info[2] != ref.rate:
        # (a family's own stem at another rate — ``export_deep``: brought to
        # the render's first, where the length is counted)
        af.append(f"aresample={int(ref.rate)}:resampler=soxr" if _s._SOXR_OK
                  else f"aresample={int(ref.rate)}")
    if channels == 1:
        af.append("pan=stereo|c0=c0|c1=c0")
    af.append(f"apad=whole_len={int(ref.frames)},atrim=end_sample={int(ref.frames)}")
    args = _s._gain_args(["-af", ",".join(af)], ref.gain)
    if rate != ref.rate:
        args += ["-ar", str(rate)]
    args += ["-c:a", "pcm_s24le" if (tag == 3 or ref.float_src) else "pcm_s16le"]
    cmd = ([_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-nostdin", "-y", "-i", str(src), "-vn", "-map_metadata", "-1"] + args
           + ["-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "wav", str(out)])
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=max(120.0, ref.frames / 44100.0),
                                 kind="Export", require_audio=False)


async def _stem_pcm(exp, track, ref, v: int, make, report, out: Path, rate: int) -> bool:
    """Voice ``v``'s stem as PCM in ``out``: its render found in the stems
    cache or made now (and kept), as ``export_audio._stem_flac`` does.  False
    when it adds nothing: no file."""
    from soniqboom.core import conversion_cache as cc
    skey = await ex._stem_key(exp, track, ref, v)
    if skey is not None and skey in ex._SILENT_STEMS:
        ex._SILENT_STEMS.move_to_end(skey)
        return False
    raw = exp.work / f"v{v}.wav"
    try:
        async with (cc.open_cached_audio(skey, touch=False) if skey else ex._no_cache()) as found:
            if found is not None:
                report(0.9)
                await _pcm(exp, Path(found), out, ref, rate=rate)
                return True
            ex._start_muted(exp, track, ref)
            inp = await make(exp, track, ref, v, raw, report)
            if inp is None:
                if skey is not None:
                    ex._SILENT_STEMS[skey] = None
                    while len(ex._SILENT_STEMS) > ex._SILENT_STEMS_MAX:
                        ex._SILENT_STEMS.popitem(last=False)
                return False
            await _pcm(exp, raw, out, ref, rate=rate)
            if skey is not None and v not in exp.unsure \
                    and (await asyncio.to_thread(ex._wav_info, raw)) is not None:
                try:
                    await cc.store_cached(skey, "stem", raw, cold=True)
                except Exception:                       # noqa: BLE001 — the file is made
                    log.info("export %s: stem %s not cached", exp.id, v, exc_info=True)
            return True
    finally:
        await asyncio.to_thread(lambda: raw.unlink(missing_ok=True))


async def _deep_pcm(exp, ref, v: int, report, out: Path, rate: int) -> bool:
    """Voice ``v`` of a family without a voice mixer (``export_deep``) as PCM
    in ``out`` — False when it is silent all through: no file."""
    raw = exp.work / f"v{v}.wav"
    try:
        if not await exp.deep.stem(v, raw, report):
            return False
        if await asyncio.to_thread(ex._wav_info, raw) is None:
            raise ex._Fail("A voice's render could not be read.")
        await _pcm(exp, raw, out, ref, rate=rate)
        return True
    finally:
        await asyncio.to_thread(lambda: raw.unlink(missing_ok=True))


def _ascii_name(s: str, limit: int = 40) -> str:
    return logic._ascii(ex._clean(s, limit), limit)


async def _voice_files(exp, track, ref, rate: int) -> "dict[int, Path]":
    """Every voice's stem as PCM (``exp.work/pcm/…``), the silent ones left
    out (``exp.silent``): the stems kinds' renders, side by side."""
    fam = exp.family
    deep = exp.deep
    if deep is not None:
        pass
    elif fam == "adlib":
        exp.adlib = await ex._adlib_prepare(exp)
    elif fam == "gme":
        await ex._gme_fade(exp)
    make = ex._STEMS[fam] if deep is None else None
    folder = exp.work / "pcm"
    await asyncio.to_thread(folder.mkdir, exist_ok=True)
    sem = ex._export_sem()
    done: "dict[int, Path]" = {}
    w = max(2, len(str(len(exp.names))))

    async def one(v: int) -> None:
        part = 1 + v

        def report(f: float) -> None:
            exp.parts[part] = 0.9 * f
        async with sem:
            name = (f"Ch{v + 1:0{w}d}.wav" if fam == "tracker"
                    else f"{v + 1:0{w}d} {_ascii_name(exp.names[v])}.wav")
            out = folder / name
            heard = (await _stem_pcm(exp, track, ref, v, make, report, out, rate)
                     if deep is None else await _deep_pcm(exp, ref, v, report, out, rate))
            exp.parts[part] = 1.0
            if heard:
                done[v] = out
            else:
                exp.silent.append(v)
    tasks = [asyncio.ensure_future(one(v)) for v in range(len(exp.names))]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        if exp.muted is not None:
            exp.muted.cancel()
            await asyncio.gather(exp.muted, return_exceptions=True)
            muted = exp.muted_path
            exp.muted = exp.muted_path = None
            await asyncio.to_thread(lambda: muted.unlink(missing_ok=True))
    exp.silent.sort()
    return done


def _audio_file(path: Path) -> logic.AudioFile:
    off, dlen, rate, bits, channels, _end = logic._wav_layout(path)
    return logic.AudioFile(path.name, path, dlen // (channels * bits // 8), rate, bits, channels)


# ── a tracker module's timeline ─────────────────────────────────────────────

async def _threaded(fn, stop: list):
    """``fn()`` in a worker thread; a cancel sets ``stop`` (the work looks at
    it) and waits for the thread before it goes on."""
    fut = asyncio.get_running_loop().run_in_executor(None, fn)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        stop.append(True)
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                continue
            except BaseException:                       # noqa: BLE001
                break
        raise


_SIDMIX_NOTES: "dict[tuple, bool]" = {}


def _sidmix_notes(binary: str) -> bool:
    """Does this sidmix write a tune's notes (``--notes``: 1.5 and later)?
    Blocking (its ``--version``), asked once per binary."""
    import subprocess
    from soniqboom.core import forksafe
    try:
        st = os.stat(binary)
        key = (binary, st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    got = _SIDMIX_NOTES.get(key)
    if got is None:
        got = False
        try:
            out = forksafe.run([binary, "--version"], capture_output=True, timeout=10).stdout
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            m = re.match(r"sidmix (\d+)\.(\d+)", out)
            got = bool(m) and (int(m.group(1)), int(m.group(2))) >= (1, 5)
        except (OSError, subprocess.SubprocessError):
            got = False
        _SIDMIX_NOTES.clear()
        _SIDMIX_NOTES[key] = got
    return got


async def _sid_timeline(exp, track, ref, rate: int, frames: int) -> "dict | None":
    """A SID tune's notes and the grid they are cut on (``core/daw/sidnotes``)
    — None where they can't be had (no sidmix that writes them, a tune it
    doesn't play): the project of the voices alone is still made."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    from soniqboom.core.daw import sidnotes
    binary = _v._sidmix_binary()
    if not binary or not await asyncio.to_thread(_sidmix_notes, binary):
        return None
    # (the stems are sidplayfp's with ``--delay=0`` only where it takes that:
    # with another C64 power-on delay their notes are not where the trace's are)
    player = _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp")
    if not player or not await asyncio.to_thread(_s.sid_delay_ok, player):
        return None
    out = exp.work / "sid-notes.txt"
    try:
        src = exp.src
        dur = int(src.get("duration") or _s._sid_target_seconds(track, exp.idx))
        start = await _s._psid_start_song(src["src"]) if exp.idx > 0 else 1
        # (the voices' render command — the stems', ``voices._sid_voice_cmds``)
        cmd = _s._sid_render_cmd(binary, src["src"], exp.idx, dur, "", start=start,
                                 stereo=_s.sid_stereo(track), isolate=False)
        cmd = [cmd[0], "--delay=0", f"--notes={out}", *cmd[1:]]
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=dur + 120, kind="SID notes",
                                     require_audio=False)
        def read() -> timeline.Notes:
            t_rate, _chips, clock, events, t_frames = sidnotes.parse(
                out.read_text("ascii", "replace"))
            if t_rate != ref.rate:
                raise ValueError(f"the notes are at {t_rate} Hz, the render at {ref.rate}")
            return sidnotes.notes(events, rate=t_rate, clock=clock, voices=len(exp.names),
                                  frames=min(t_frames, ref.frames),
                                  scale=Fraction(rate, ref.rate))
        notes = await asyncio.to_thread(read)
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the stems are still made
        log.info("export %s: no SID notes (%s)", exp.id, e)
        return None
    finally:
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
    if not any(notes.ons):
        return None
    return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
            "channel_names": [], "inst_labels": list(sidnotes.WAVES)}


_OPLVOICES_NOTES: "dict[tuple, bool]" = {}


def _oplvoices_notes(binary: str) -> bool:
    """Does this oplvoices write a tune's register writes (``-n``: 1.2 and
    later)?  Blocking (its ``--version``), asked once per binary."""
    import subprocess
    from soniqboom.core import forksafe
    try:
        st = os.stat(binary)
        key = (binary, st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    got = _OPLVOICES_NOTES.get(key)
    if got is None:
        got = False
        try:
            out = forksafe.run([binary, "--version"], capture_output=True, timeout=10).stdout
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            m = re.match(r"oplvoices (\d+)\.(\d+)", out)
            got = bool(m) and (int(m.group(1)), int(m.group(2))) >= (1, 2)
        except (OSError, subprocess.SubprocessError):
            got = False
        _OPLVOICES_NOTES.clear()
        _OPLVOICES_NOTES[key] = got
    return got


async def _opl_timeline(exp, ref, rate: int, frames: int) -> "dict | None":
    """An AdLib tune's notes and instruments (``core/daw/oplnotes``), read
    from the registers its player writes, and the grid the notes are cut on
    — None where they can't be had (an oplvoices that doesn't write them, a
    tune without a note): the project of the channels alone is still made."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    from soniqboom.core.daw import oplnotes, sidnotes
    a = exp.adlib
    binary = a["base"][0] if a else None
    if not binary or not await asyncio.to_thread(_oplvoices_notes, binary):
        return None
    out = exp.work / "opl-notes.txt"
    try:
        cmd = a["base"] + ["-n", str(out), str(a["path"])]
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=_v._OPL_TIMEOUT_S, kind="AdLib notes",
                                     require_audio=False)

        def read():
            t_rate, writes, t_frames = oplnotes.parse(out.read_text("ascii", "replace"))
            # (a render resampled from the chip's rate starts a note a little
            # before the chip does: the cut is put ahead of it)
            return oplnotes.read(writes, rate=t_rate, frames=t_frames,
                                 scale=Fraction(rate, t_rate), early=0 if t_rate == rate else 48)
        song = await asyncio.to_thread(read)
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the stems are still made
        log.info("export %s: no AdLib notes (%s)", exp.id, e)
        return None
    finally:
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
    # the voices' notes: voice v is OPL channel chans[v]
    chans = list(a["chans"])
    notes = timeline.Notes(len(chans), [song.notes.ons[c] if 0 <= c < 18 else [] for c in chans],
                           [song.notes.offs[c] if 0 <= c < 18 else [] for c in chans])
    if not any(notes.ons):
        return None
    return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
            "channel_names": [], "inst_labels": oplnotes.labels(song), "opl": song}


async def _opl_instruments(exp, tl: dict, k, stopped,
                           report=lambda f: None) -> "list[tuple[str, Path]]":
    """The tune's instruments as Sampler instruments one can play: each
    recorded on its own — its keys at the levels the tune plays them — by
    the player and emulator that render the tune (``oplnotes.sampling``, a
    register file oplvoices plays at the chip's own rate)."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    from soniqboom.core.daw import oplnotes, patches
    song, names = tl["opl"], tl["inst_labels"]
    binary = exp.adlib["base"][0]
    work = exp.work / "opl"
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    used = sorted({n.inst for ons in tl["notes"].ons for n in ons})
    out: "list[tuple[str, Path]]" = []
    missing: "list[str]" = tl.setdefault("opl_missing", [])
    budget = _GM_SAMPLING_S
    for n_done, i in enumerate(used):
        if stopped():
            break
        report(n_done / len(used))
        name = _ascii_name(names[i], _INST_NAME)
        part = oplnotes.part(song, i, name)
        length = part.takes[-1][2] + part.takes[-1][3] + patches.TAIL if part.takes else 0.0
        if not part.takes or length > budget:
            missing.append(name)
            continue
        budget -= length
        dro, wav = work / f"{i:03d}.dro", work / f"{i:03d}.wav"
        try:
            await asyncio.to_thread(dro.write_bytes, oplnotes.sampling(song, i, part))
            cmd = [binary, "-r", str(oplnotes.CHIP_RATE), "-t", str(int(length) + 5),
                   "-w", str(wav), str(dro)]
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                await _s._await_renderer(cmd, wav, timeout=_v._OPL_TIMEOUT_S, kind="Instrument",
                                         require_audio=False)

            def cut(part=part, wav=wav, name=name):
                off, dlen, r, bits, ch, _e = logic._wav_layout(wav)
                fb = ch * bits // 8
                with open(wav, "rb") as fh:
                    zs = patches.zones(part, fh, off, fb, dlen // fb, r)
                if not zs:
                    return None
                smp = exs.Sample(f"{name}.wav", "", off, dlen // fb, r, bits, ch, wav.stat().st_size)
                return exs.build(name, [smp], [
                    exs.Zone(f"{z.key:03d}-{z.vel_hi:03d}", z.key, z.vel_lo, z.vel_hi, 0, z.start,
                             z.frames, z.lo, z.hi, part.drums) for z in zs])
            blob = await asyncio.to_thread(cut)
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # noqa: BLE001 — the others go on
            log.info("export %s: no instrument for %s (%s)", exp.id, name, e)
            blob = None
        finally:
            await asyncio.to_thread(lambda f=dro: f.unlink(missing_ok=True))
        if blob is None:
            await asyncio.to_thread(lambda f=wav: f.unlink(missing_ok=True))
            missing.append(name)
            continue
        inst = work / f"{i:03d}.exs"
        await asyncio.to_thread(inst.write_bytes, blob)
        out += [(f"Sampler Instruments/{name}.exs", inst),
                (f"Sampler Instruments/Samples/{name}.wav", wav)]
    return out


async def _timeline(exp, ref) -> dict:
    """The module's rows, grid, notes and names — from its checked render
    plan (``export_audio._tracker_prepare``)."""
    from soniqboom.api import stream as _s
    exp.tracker = await ex._tracker_prepare(exp, ref)
    mk = exp.tracker["mk"]
    stop: list = []

    def work() -> dict:
        rows = timeline.probe_rows(mk, ref.frames, lambda: bool(stop))
        if stop:
            return {}
        grid = timeline.make_grid(rows, ref.frames, ref.rate)
        notes = timeline.read_notes(mk, rows)
        r = mk()
        try:
            own = r.names()
            try:
                kind, inames = r.instrument_names()
            except ValueError:
                kind, inames = "sample", []
        finally:
            r.close()
        labels, _named, w = ex.instrument_labels(kind, inames)
        return {"rows": rows, "grid": grid, "notes": notes, "channel_names": own,
                "inst_labels": [f"{i + 1:0{w}d} {ex._plain(n)}" for i, n in enumerate(labels)],
                "markers": timeline.order_markers(rows, grid)}
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        tl = await _threaded(work, stop)
    if not tl or not tl["rows"]:
        raise ex._Fail("This module's rows could not be read.")
    return tl


def _midi_bytes(exp, tl: dict, parts) -> bytes:
    grid = tl["grid"]
    return midi.build(title=exp.base, tempos=grid.midi_tempos(),
                      markers=tl["markers"], parts=parts, end_tick=grid.end_tick)


# ── the job ─────────────────────────────────────────────────────────────────

async def run(exp, track, ref, sources) -> None:
    if exp.kind == "midi" and exp.gm:
        await _run_gm(exp)
    elif exp.kind == "midi":
        await _run_midi(exp, track, ref)
    else:
        await _run_logic(exp, track, ref, sources)


async def _run_midi(exp, track, ref) -> None:
    tl = await _timeline(exp, ref)
    stop: list = []
    k = await _threaded(functools.partial(
        kitmod.build, grid=tl["grid"], notes=tl["notes"], stems={},
        channel_names=tl["channel_names"], inst_labels=tl["inst_labels"], frames=ref.frames,
        should_stop=lambda: bool(stop)), stop)
    if not k.midi_parts:
        raise ex._Fail("This module plays no notes.")
    out = exp.work / "tune.mid"
    await asyncio.to_thread(out.write_bytes, _midi_bytes(exp, tl, k.midi_parts))
    await ex._wrote(exp, out)
    exp.parts[1] = 1.0
    exp.daw = {"midi_tracks": len(k.midi_parts), "notes": k.notes}
    await ex._finish_file(exp, exp.filename, out)


async def _run_gm(exp) -> None:
    """A game MIDI song (XMIDI, HMI / HMP, GMF, DMX MUS) as a Standard MIDI
    File: ``midirender -s midi`` writes the MIDI events its sequencer plays,
    at the times it plays them — the song the server plays, in a file any
    MIDI program reads (a track a MIDI channel; General MIDI where the
    song's programs are)."""
    from soniqboom.api import stream as _s
    binary = _s._find_renderer(_s.settings.midirender_path, "midirender")
    if not binary or exp.gm_src is None:
        raise ex._Fail("This song's file could not be read.")
    out = exp.work / "tune.mid"
    # (the tune's song of an XMIDI file holding several — its record as the
    # reference render left it)
    cmd = [binary, "-s", "midi", *_s.midi_song_args(exp.track_id, exp.idx), str(exp.gm_src),
           str(out)]
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=120, kind="MIDI file",
                                     require_audio=False)
        head = await asyncio.to_thread(lambda: out.read_bytes()[:14])
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — said plainly below
        log.info("export %s: no MIDI file (%s)", exp.id, e)
        raise ex._Fail("This song could not be written as a MIDI file.") from None
    finally:
        await asyncio.to_thread(lambda: exp.gm_src.unlink(missing_ok=True))
    if len(head) < 14 or head[:4] != b"MThd":
        raise ex._Fail("This song could not be written as a MIDI file.")
    await ex._wrote(exp, out)
    exp.parts[1] = 1.0
    exp.daw = {"midi_tracks": max(0, int.from_bytes(head[10:12], "big") - 1)}
    await ex._finish_file(exp, exp.filename, out)


_GM_SAMPLING_S = 1800.0             # seconds of instrument recordings one export makes at most
# The formats whose program numbers are General MIDI's (their parts are named
# after its instruments).  An XMIDI or GMF song's are often its game's own —
# Ultima Underworld's, Simon the Sorcerer's MT-32 ones: "Program 037".
_GM_PROGRAMS = frozenset({"DMX MUS", "HMI MIDI", "HMP MIDI", *ex.SMF_FORMATS})
# The suffix a game MIDI format's songs are routed by (``stream._midirender_args``:
# the FM bank of the game's sound driver).
_GM_EXT = {"XMIDI": ".xmi", "HMI MIDI": ".hmi", "HMP MIDI": ".hmp", "GMF MIDI": ".gmf",
           "DMX MUS": ".dmxmus", "MIDI": ".mid", "RIFF MIDI": ".rmi"}


_GM_STEMS_NOTE = ("Each part's track is that part played alone by the same synth. Together they "
                  "are close to the full mix, not identical: the synth shares its voices among "
                  "the parts.")


def _wav_heard(path: Path) -> bool:
    """Is any sample of the PCM WAV at ``path`` not zero?  Blocking."""
    off, dlen, _r, _bits, _ch, _e = logic._wav_layout(path)
    with open(path, "rb") as fh:
        fh.seek(off)
        left = dlen
        while left > 0:
            chunk = fh.read(min(left, 1 << 20))
            if not chunk:
                break
            if chunk.strip(b"\0"):
                return True
            left -= len(chunk)
    return False


async def _gm_kit(exp, track, rate: int, ref=None, report=lambda f: None) -> "dict | None":
    """A game MIDI song (or a Standard MIDI file) for a project: its notes as
    MIDI tracks — one per MIDI channel and program — a Sampler instrument for
    each, recorded key by key from the synth the server plays the song on
    (``core/daw/patches``), the song as a MIDI file and — with ``ref``, the
    render that plays — every part alone as an audio track (``stems``: the
    song with one part's notes, played by the same synth).  None where it
    can't be made (an older midirender, a song without notes, a synth that
    doesn't render here): the project of the mix alone.  ``report(0…1)`` as
    it goes."""
    from soniqboom.api import stream as _s
    from soniqboom.core.daw import patches, smf
    binary = _s._find_renderer(_s.settings.midirender_path, "midirender")
    src = exp.sources[0][1] if exp.sources else None
    ext = _GM_EXT.get(str(getattr(track, "format", "") or ""))
    if (not binary or src is None or ext is None
            or not await asyncio.to_thread(_s.midirender_smf_ok)):
        return None
    synth = _s.midi_synth_for(ext)
    soundfont = fluid = None
    if synth == "soundfont":
        # A Standard MIDI file on the server's SoundFont: FluidSynth records
        # the instruments, as it plays the song.
        from soniqboom.config import get_active_soundfont
        fluid = _s._find_renderer(_s.settings.fluidsynth_path, "fluidsynth")
        soundfont = await _s._pb(get_active_soundfont)
        if not fluid or not soundfont:
            return None
    own = str(getattr(track, "format", "") or "") not in _GM_PROGRAMS   # (its game's own numbers)
    general = synth != "mt32" and not own
    work = exp.work / "gm"
    try:
        await asyncio.to_thread(work.mkdir, exist_ok=True)
        mid = work / "song.mid"
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            # (the tune's song of an XMIDI file holding several)
            song = _s.midi_song_args(exp.track_id, exp.idx)
            await _s._await_renderer([binary, "-s", "midi", *song, str(src), str(mid)], mid,
                                     timeout=120, kind="MIDI file", require_audio=False)

        def read():
            division, tracks = smf.read(mid.read_bytes())
            found = patches.parts(division, tracks, seconds_per_tick=1.0 / (2 * division),
                                  general=general)
            sysex = [ev[2] for t in tracks for ev in t if ev[1] == 0xF0]
            return division, found, sysex, tracks
        division, found, sysex, song = await asyncio.to_thread(read)
        if division != 960 or not found:
            return None
        found.sort(key=lambda p: -len(p.notes))
        dropped = max(0, len(found) - logic.MAX_MIDI_TRACKS)   # (more parts than a project's MIDI tracks)
        found = sorted(found[:logic.MAX_MIDI_TRACKS], key=lambda p: (p.channel, p.program))
        out: dict = {"tracks": [], "extra": [], "instruments": 0, "general": general, "own": own,
                     "synth": f"SoundFont “{Path(soundfont).name}”" if soundfont else synth,
                     "notes": sum(len(p.notes) for p in found), "dropped": dropped}
        seen: "set[str]" = set()
        budget = _GM_SAMPLING_S                          # (seconds of recordings still to make)
        names: "list[str]" = []
        for p in found:
            name = _ascii_name(p.name, _INST_NAME)
            n, stem = 2, name
            while name.lower() in seen:
                name, n = f"{stem[:_INST_NAME - len(str(n)) - 1].rstrip()} {n}", n + 1
            seen.add(name.lower())
            names.append(name)

        def synth_cmd(song_file: Path, wav: Path) -> "list[str]":
            return ([fluid, "-ni", "-a", "file", "-T", "wav", "-F", str(wav), str(soundfont),
                     str(song_file)] if soundfont
                    else [binary, *_s._midirender_args(ext, synth), str(song_file), str(wav)])
        # Every part alone, over the whole song — where the project has the
        # tracks for them all (none left to the MIDI file only).
        stems: "list[tuple[str, Path]]" = []
        part_cuts: "dict[int, list[int]]" = {}           # stem → its notes' starts (1/1920 s)
        if (ref is not None and not dropped and 2 * len(found) <= logic.MAX_TRACKS
                and not _too_large(ref, len(found), 2) and await _room(exp, ref, len(found))):
            secs = ref.frames / ref.rate
            for i, p in enumerate(found):
                one, raw = work / f"s{i:03d}.mid", work / f"s{i:03d}.raw.wav"
                pcm = work / f"{names[i]}.wav"
                try:
                    await asyncio.to_thread(lambda p=p, one=one: one.write_bytes(
                        smf.write(division, patches.solo(song, p.channel, p.program))))
                    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                        await _s._await_renderer(synth_cmd(one, raw), raw, timeout=max(600.0, 4 * secs),
                                                 kind="Part", require_audio=False)
                    if await asyncio.to_thread(_wav_heard, raw):
                        await _pcm(exp, raw, pcm, ref, rate=rate)
                        part_cuts[len(stems)] = sorted({n[0] for n in p.notes})
                        stems.append((names[i], pcm))
                except asyncio.CancelledError:
                    raise
                except Exception as e:                  # noqa: BLE001
                    # (a part the synth plays nothing of: no track — its notes stay)
                    log.info("export %s: no track for %s (%s)", exp.id, names[i], e)
                finally:
                    await asyncio.to_thread(lambda a=one, b=raw: (a.unlink(missing_ok=True),
                                                                  b.unlink(missing_ok=True)))
                report(0.5 * (i + 1) / len(found))
        if stems:
            out["stems"], out["cuts"] = stems, part_cuts
        for i, p in enumerate(found):
            name = names[i]
            report((0.5 if stems else 0.0) + (0.5 if stems else 1.0) * i / len(found))
            out["tracks"].append((name, p.notes))
            length = p.takes[-1][2] + p.takes[-1][3] + patches.TAIL if p.takes else 0.0
            if not p.takes or length > budget:
                continue                                 # (its notes alone)
            budget -= length
            smp_mid, wav = work / f"{i:03d}.mid", work / f"{i:03d}.wav"
            # A part whose instrument can't be recorded — it renders silent,
            # the synth takes too long — keeps its notes; the others go on.
            try:
                await asyncio.to_thread(smp_mid.write_bytes, patches.sampling_file(p, sysex))
                cmd = synth_cmd(smp_mid, wav)
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    await _s._await_renderer(cmd, wav, timeout=600, kind="Instrument",
                                             require_audio=False)

                def cut(p=p, wav=wav, name=name):
                    off, dlen, r, bits, ch, _e = logic._wav_layout(wav)
                    fb = ch * bits // 8
                    with open(wav, "rb") as fh:
                        zs = patches.zones(p, fh, off, fb, dlen // fb, r)
                    if not zs:
                        return None
                    smp = exs.Sample(f"{name}.wav", "", off, dlen // fb, r, bits, ch,
                                     wav.stat().st_size)
                    # (a drum plays to its end; any other sounds while its key is held)
                    return exs.build(name, [smp], [
                        exs.Zone(f"{z.key:03d}-{z.vel_hi:03d}", z.key, z.vel_lo, z.vel_hi, 0,
                                 z.start, z.frames, z.lo, z.hi, p.drums) for z in zs])
                blob = await asyncio.to_thread(cut)
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001
                log.info("export %s: no instrument for %s (%s)", exp.id, name, e)
                blob = None
            finally:
                await asyncio.to_thread(lambda f=smp_mid: f.unlink(missing_ok=True))
            if blob is None:
                await asyncio.to_thread(lambda f=wav: f.unlink(missing_ok=True))
                continue
            inst = work / f"{i:03d}.exs"
            await asyncio.to_thread(inst.write_bytes, blob)
            out["extra"] += [(f"Sampler Instruments/{name}.exs", inst),
                             (f"Sampler Instruments/Samples/{name}.wav", wav)]
            out["instruments"] += 1
        if ex.smf_format(track):
            # (a Standard MIDI file is its own MIDI file: tempo, bars and names as they are)
            own_mid = work / "own.mid"

            def unwrap() -> bool:
                raw = Path(src).read_bytes()
                if raw[:4] == b"RIFF":
                    from soniqboom.core import metadata as _md
                    raw = _md.riff_midi_data(raw) or b""
                if raw[:4] != b"MThd":
                    return False
                own_mid.write_bytes(raw)
                return True
            if await asyncio.to_thread(unwrap):
                mid, out["tempo"] = own_mid, True
        out["extra"].append((f"{exp.base}.mid", mid))
        return out
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the project of the mix is still made
        log.info("export %s: no MIDI tracks for the song (%s)", exp.id, e)
        await asyncio.to_thread(shutil.rmtree, work, True)
        return None


_TOO_BIG = "This tune has too many notes or tracks for a Logic Pro project."
# An instrument's name, as long as a Sampler's field for its file holds it
# (``logic.SAMPLER_NAME_MAX`` with ".exs"): a longer one could not be loaded.
_INST_NAME = logic.SAMPLER_NAME_MAX - 4


DEEP_WIRED = True                   # (``export_deep``'s families reach the project)


def _too_large(ref, tracks: int, copies: int) -> bool:
    """Would ``tracks`` full-length tracks, held ``copies`` times, pass the
    largest download (PCM packs to a quarter of itself at the very best, and
    half the tracks may be silent)?"""
    depth = 3 if ref.float_src else 2
    return copies * tracks * ref.frames * 2 * depth // 16 > ex._MAX_BYTES


async def _room(exp, ref, tracks: int) -> bool:
    """Is there disk for ``tracks`` voices / parts of a tune whose number
    wasn't known when the export began (``export_audio._run``'s check was for
    its full mix alone)?  Reserved where there is."""
    need = ex._estimate(exp, ref, tracks + 1)
    free = await asyncio.to_thread(lambda: shutil.disk_usage(exp.work).free)
    others = sum(e.reserve for e in ex._EXPORTS.values() if e is not exp and e.running)
    if need + others + ex._FREE_MARGIN > free:
        return False
    exp.estimate = max(exp.estimate, need)
    exp.reserve = max(exp.reserve, need)
    return True


async def _run_logic(exp, track, ref, sources) -> None:
    try:
        await _make_logic(exp, track, ref, sources)
    finally:
        deep, exp.deep = exp.deep, None
        if deep is not None:
            try:
                await deep.close()
            except Exception:                           # noqa: BLE001 — the export is made
                log.info("export %s: %s not closed", exp.id, deep.key, exc_info=True)


async def _deep_part(exp, what: str, make):
    """A family's notes or MIDI kit (``export_deep.Deep``) — None where it
    fails: the tracks it has are still made."""
    try:
        return await make
    except asyncio.CancelledError:
        raise
    except ex._Fail:
        raise
    except Exception as e:                              # noqa: BLE001
        log.info("export %s: no %s (%s: %s)", exp.id, what, type(e).__name__, e)
        return None


def _thin(audio: "list[logic.AudioTrack]", limit: int) -> "list[logic.AudioTrack]":
    """The tracks with fewer, longer regions — every two neighbours of a
    track joined into one (it then runs over several notes), again and again
    until the project has no more than ``limit``: each region is an audio
    file of its own, and a project is given only so many.  For tracks whose
    regions are cut from one file, in order (a channel's own)."""
    tracks = [list(t.regions) for t in audio]
    while sum(len(r) for r in tracks) > limit:
        before = sum(len(r) for r in tracks)
        for i, regs in enumerate(tracks):
            out: "list[logic.Region]" = []
            j = 0
            while j < len(regs):
                a = regs[j]
                b = regs[j + 1] if j + 1 < len(regs) else None
                if b is not None and b.file == a.file and b.start > a.start:
                    out.append(logic.Region(a.file, a.tick, a.start,
                                            b.start + b.frames - a.start, a.name))
                    j += 2
                else:
                    out.append(a)
                    j += 1
            tracks[i] = out
        if sum(len(r) for r in tracks) >= before:
            break                                       # (nothing left to join)
    return [logic.AudioTrack(t.name, r) for t, r in zip(audio, tracks)]


def _cut_at(grid, file: int, frames: int, starts: "list[int]", rate: int) -> "list[logic.Region]":
    """A whole track as regions that begin at its notes: ``starts`` in 1/1920
    of a second, each brought down to the grid's tick before it (less than a
    tick: half a millisecond).  [] where the grid's ticks are no whole
    samples (then the track stays whole)."""
    spt = grid.segments[0].spt
    if spt.denominator != 1 or spt < 1:
        return []
    n = int(spt)
    ticks = sorted({(t * rate // 1920) // n for t in starts})
    at = [0] + [t * n for t in ticks if 0 < t * n < frames]
    return [logic.Region(file, a // n, a, (at[i + 1] if i + 1 < len(at) else frames) - a, "")
            for i, a in enumerate(at)]


async def _no_deep(exp, why: str) -> None:
    """The family's tracks are given up (``why``): the export goes on as the
    project of the full mix."""
    deep, exp.deep = exp.deep, None
    log.info("export %s: no %s tracks (%s) — the full mix", exp.id, deep.key if deep else "family", why)
    if deep is not None:
        try:
            await deep.close()
        except Exception:                               # noqa: BLE001
            log.info("export %s: %s not closed", exp.id, deep.key, exc_info=True)
    exp.family, exp.names, exp.silent, exp.adlib = None, [], [], None
    exp.parts = [1.0, 0.0]
    await asyncio.to_thread(shutil.rmtree, exp.work / "pcm", True)


async def _make_logic(exp, track, ref, sources) -> None:
    from soniqboom.api import export_deep
    from soniqboom.api import voices as _v
    fam = exp.family
    rate = project_rate(ref)
    deep = None
    midi_song = ex.gm_format(track) or ex.smf_format(track)
    if not fam and not midi_song:
        # A tune without a voice mixer whose own file a family reads
        # (``export_deep``): its voices, notes and instruments from that.
        deep = exp.deep = await export_deep.prepare(exp, track, ref, rate)
        if deep is not None and not await _room(exp, ref, len(deep.names)):
            await _no_deep(exp, "not enough free space for its tracks")
            deep = None
        if deep is not None:
            fam = exp.family = deep.key
            exp.names = [str(n) for n in deep.names]
            exp.parts = [1.0] + [0.0] * (len(exp.names) + 1)
    last = len(exp.parts) - 1                     # (the project's own part)
    # (a quiet render: every file raised by one gain — ``lift`` — before any is written)
    try:
        up = await asyncio.to_thread(lift, ref)
    except Exception:                                   # noqa: BLE001 — then as it is
        log.info("export %s: render level not read", exp.id, exc_info=True)
        up = 1.0
    if up > 1.0:
        ref.gain = up
    proj_name = f"{exp.base}.logicx"
    proj = exp.work / "project.logicx"
    tl, k = None, None
    files: "list[logic.AudioFile]" = []
    audio: "list[logic.AudioTrack]" = []
    midi_tracks: "list[logic.MidiTrack]" = []
    # (``voiced``: the tune has voices — also when they can't be told apart here)
    info: dict = {"rate": rate, "left_midi": False, "layout": "mix",
                  "voiced": _v._voice_family(track) is not None}
    stop: list = []

    def stopped() -> bool:
        return bool(stop)

    # (a bound of the download before any stem is made: PCM packs to a
    # quarter of itself at the very best, and half the voices may be silent;
    # a tune with notes holds its voices three times — the two projects and
    # the Sampler instruments — any other twice)
    depth = 3 if ref.float_src else 2
    copies = 3 if fam in ("tracker", "sid", "gme", "adlib") or deep is not None else 2
    if fam and _too_large(ref, len(exp.names), copies):
        raise ex._Fail(f"Too large to save (over {ex._MAX_BYTES / 2**30:.0f} GB).")

    if fam == "tracker":
        try:
            tl = await _timeline(exp, ref)
        except ex._Fail as e:
            # The module's own render can't be had here (it differs from the
            # one that plays, its rows can't be read): the project of its mix.
            log.info("export %s: no channels (%s) — the full mix", exp.id, e)
            fam = exp.family = None
            for i in range(1, last):
                exp.parts[i] = 1.0
    if deep is not None:
        # A family's voices that can't be made — a render that fails, every
        # one silent: the project of the full mix, as before there were any.
        try:
            voices = await _voice_files(exp, track, ref, rate)
            why = "" if voices else "every voice is silent"
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # noqa: BLE001
            voices, why = {}, f"{type(e).__name__}: {e}"
        if not voices:
            await _no_deep(exp, why)
            deep, fam = None, None
            last = len(exp.parts) - 1
    else:
        voices = await _voice_files(exp, track, ref, rate) if fam else {}
        if fam and not voices:
            raise ex._Fail("Every voice of this tune is silent.")
    exp.parts[last] = 0.1

    index: "dict[int, int]" = {}
    if fam:
        files = [await asyncio.to_thread(_audio_file, voices[v]) for v in sorted(voices)]
        index = {v: i for i, v in enumerate(sorted(voices))}
        if fam == "tracker":
            cw = max(2, len(str(tl["notes"].channels)))

            def label(v: int) -> str:
                n = tl["channel_names"][v] if v < len(tl["channel_names"]) else ""
                return kitmod.channel_label(v, "" if re.fullmatch(r"Channel \d+", n or "") else n, cw)
        else:
            def label(v: int) -> str:
                return ex._plain(exp.names[v])
        # (every voice as one region, the whole of its render)
        stems_audio = [logic.AudioTrack(label(v), [logic.Region(index[v], 0, 0,
                                                                files[index[v]].frames, "")])
                       for v in sorted(index)]
        if fam == "sid":
            tl = await _sid_timeline(exp, track, ref, rate, files[0].frames)
        elif fam == "adlib":
            tl = await _opl_timeline(exp, ref, rate, files[0].frames)
        elif fam == "gme":
            # (a VGM's notes read from its register writes: ``export_gme_notes``)
            from soniqboom.api import export_gme_notes
            tl = await _deep_part(exp, "VGM notes", export_gme_notes.vgm_timeline(
                exp, ref, rate, files, index))
        elif deep is not None:
            tl = await _deep_part(exp, f"{deep.key} notes", deep.timeline(rate, files[0].frames))
            if tl and not any(tl["notes"].ons):
                tl = None
        if tl is None and (fam in ("gme", "sid", "adlib")
                           or (deep is not None and deep.sound_notes)):
            # Notes read from the voices' own sound (``core/daw/audionotes``):
            # a console chiptune's — libgme hands out no note data — and a
            # SID's, an AdLib tune's or a family's where the registers can't
            # be had (an older sidmix / oplvoices, a tool that writes none).
            from soniqboom.api import export_gme_notes
            tl = await _deep_part(exp, "notes read from the voices",
                                  export_gme_notes.gme_timeline(exp, ref, rate, files, index))
            if tl:
                tl["sound"] = True
                exp.what_word = "sound"
    if fam and tl:
        def cut(per_instrument: bool) -> kitmod.Kit:
            handles = []
            try:
                stems = {}
                for v, i in index.items():
                    off, _dl, _r, bits, ch, _e = logic._wav_layout(files[i].path)
                    fh = open(files[i].path, "rb")
                    handles.append(fh)
                    stems[v] = (i, fh, off, ch * bits // 8)
                return kitmod.build(grid=tl["grid"], notes=tl["notes"], stems=stems,
                                    channel_names=[], inst_labels=tl["inst_labels"],
                                    frames=files[0].frames, per_instrument=per_instrument,
                                    should_stop=stopped,
                                    labels=[label(v) for v in range(tl["notes"].channels)],
                                    vol_max=tl.get("vol_max", 127 if tl.get("opl") else 64))
            finally:
                for fh in handles:
                    fh.close()
        per_inst = exp.tracks_mode == "instrument"
        k = await _threaded(functools.partial(cut, per_inst), stop)
        if per_inst and len(k.audio) > logic.MAX_TRACKS:
            per_inst = False                         # (too many tracks: per channel)
            k = await _threaded(functools.partial(cut, False), stop)
        info["per_instrument"] = per_inst
        if not k.audio and fam == "tracker":
            raise ex._Fail("This module plays no notes.")
        if not k.audio:
            tl, k = None, None                       # (a SID with no note read: its voices alone)
    # every MIDI track the tune has — also those a project has no room for
    all_midi: "list[tuple[str, list]]" = []
    if fam and tl:
        # The project of the notes: every note a region of its own, with the
        # notes as MIDI tracks.  A tune with more notes than a project is given
        # regions — each is a file of its own — has its voices whole instead.
        audio = k.audio
        if k.regions > logic.MAX_REGIONS:
            # (regions a track is cut into are neighbours only when the track
            # is the channel's own: per channel then)
            if info.get("per_instrument"):
                k = await _threaded(functools.partial(cut, False), stop)
                info["per_instrument"] = False
            audio = _thin(k.audio, logic.MAX_REGIONS)
            info["thinned"] = k.regions
        # (a part's name is its instrument file's: what a file name can hold, told apart)
        seen: "set[str]" = set()
        for p in k.parts:
            name = _ascii_name(p.name, _INST_NAME)
            n, stem = 2, name
            while name.lower() in seen:
                name, n = f"{stem[:_INST_NAME - len(str(n)) - 1].rstrip()} {n}", n + 1
            seen.add(name.lower())
            p.name = name
        # (an AdLib tune's MIDI tracks hold its real notes — velocity is the
        # note's level — for instruments one can play; a module's and a SID's
        # the notes whose velocity picks a recording)
        all_midi = ([(_ascii_name(n, 60), notes) for n, notes in k.midi_parts] if _playable(tl)
                    else [(p.name, p.notes) for p in k.parts])
        if (len(all_midi) <= logic.MAX_MIDI_TRACKS
                and len(audio) + len(all_midi) <= logic.MAX_TRACKS):
            midi_tracks = [logic.MidiTrack(n, notes) for n, notes in all_midi]
        else:
            # (more MIDI tracks than this project holds: they are in the
            # Instruments projects — and the MIDI file)
            info["left_midi"] = True
        info["layout"] = "notes"
    elif fam:
        audio = stems_audio
        info["layout"] = "stems"
    exp.parts[last] = 0.2

    def kit_report(f: float) -> None:
        exp.parts[last] = 0.2 + 0.2 * max(0.0, min(1.0, f))
    # a game MIDI song, a Standard MIDI file: its notes as MIDI tracks, its
    # instruments as Sampler instruments, its parts as audio tracks
    gm = await _gm_kit(exp, track, rate, ref, kit_report) if not fam and midi_song else None
    parted = bool(gm and gm.get("stems"))
    # the full mix: beside the project for a tune with voices or parts, the project's one track without
    if fam or parted:
        # (the tune as heard, as Save audio gives it: a FLAC of the render —
        # its own rate, its gain applied (``lift``'s too) — with the tune's tags)
        mix = exp.work / "mix.flac"
        async with ex._export_sem():
            await ex._encode(exp, ["-i", str(ref.wav)], mix, float_src=ref.float_src,
                             channels=ref.channels, frames=ref.frames, gain=ref.gain,
                             tags=ex._tags(track))
    else:
        mix = exp.work / "Full mix.wav"
        async with ex._export_sem():
            await _pcm(exp, ref.wav, mix, ref, rate=rate)
    cuts: "dict[int, list[int]]" = {}             # audio track → its notes' starts (1/1920 s)
    if parted:
        for j, (name, path) in enumerate(gm["stems"]):
            f = await asyncio.to_thread(_audio_file, path)
            files.append(f)
            audio.append(logic.AudioTrack(name, [logic.Region(len(files) - 1, 0, 0, f.frames, "")]))
            cuts[j] = list((gm.get("cuts") or {}).get(j, ()))
        info["layout"], info["note"] = "stems", _GM_STEMS_NOTE
        exp.unit_word = "part"
    elif not fam:
        f = await asyncio.to_thread(_audio_file, mix)
        files.append(f)
        audio.append(logic.AudioTrack("Full mix", [logic.Region(0, 0, 0, f.frames, "Full mix")]))
    if deep is not None and info["layout"] == "stems":
        # (a family's real notes and instruments, beside its voices' tracks)
        deep.progress = kit_report
        gm = await _deep_part(exp, f"{deep.key} MIDI tracks", deep.midi_kit(rate))
        if gm and not gm.get("tracks"):
            gm = None
        if gm:
            # (voice → its notes' starts; the audio tracks are the voices heard, in order)
            cuts = {j: list((gm.get("cuts") or {}).get(v, ()))
                    for j, v in enumerate(sorted(index))}
    cut_grid = None
    if gm and audio and any(cuts.values()) and info["layout"] == "stems":
        # The tracks cut at their notes — a region from each note's start to
        # the next (the notes of a channel or part may sound together: a
        # region is then what plays from one start to the next) — on the grid
        # a project keeps to the sample (``sidnotes.grid``).
        from soniqboom.core.daw import sidnotes
        g = sidnotes.grid(rate, files[0].frames)
        made = [_cut_at(g, t.regions[0].file, t.regions[0].frames, cuts.get(j, ()), rate)
                for j, t in enumerate(audio)]
        if all(made):
            total = sum(len(m) for m in made)
            audio = [logic.AudioTrack(t.name, m) for t, m in zip(audio, made)]
            if total > logic.MAX_REGIONS:
                audio, info["thinned"] = _thin(audio, logic.MAX_REGIONS), total
            cut_grid = g
            info["layout"], info["cut"] = "notes", True
            info["cut_bpm"] = g.stretch_bpms()[0]
    if gm and not gm.get("from"):
        # (instruments recorded at the song's levels: raised as its tracks are)
        await _lift_instruments(gm["extra"], ref.gain, gm.get("at_level") or ())
    if gm:
        tracks_gm = list(gm["tracks"])
        if cut_grid is not None:
            # (the notes on the project's grid: they are at 1920 ticks a second)
            spt = int(cut_grid.segments[0].spt)
            tracks_gm = [(n, [(max(0, round(t * rate / (1920 * spt))), key, vel,
                               max(1, round(ln * rate / (1920 * spt)))) for t, key, vel, ln in notes])
                         for n, notes in tracks_gm]
        all_midi = tracks_gm
        room = max(0, min(logic.MAX_MIDI_TRACKS, logic.MAX_TRACKS - len(audio)))
        more = max(0, len(all_midi) - room)        # (more parts than the project's tracks)
        midi_tracks = [logic.MidiTrack(n, notes) for n, notes in all_midi[:room]]
        info["gm"] = {"tracks": len(midi_tracks), "instruments": gm["instruments"],
                      "general": gm.get("general", False), "own": gm.get("own", False),
                      "synth": gm.get("synth", ""), "notes": gm["notes"],
                      "dropped": gm.get("dropped", 0) + more, "tempo": bool(gm.get("tempo")),
                      "from": gm.get("from", ""), "missing": list(gm.get("missing") or []),
                      "made": gm.get("made", "")}
    exp.parts[last] = 0.4

    tempos = (tl["grid"].tempo_points() if tl else cut_grid.tempo_points() if cut_grid is not None
              else [(0, 120.0)])
    # (name in the ZIP, folder, audio tracks, MIDI tracks, the instruments loaded)
    noted = info["layout"] == "notes"
    if noted:
        proj_name, proj = f"{exp.base} - Notes.logicx", exp.work / "notes.logicx"
    projects = [(proj_name, proj, audio, midi_tracks, None)]
    # The MIDI tracks' own instruments, loaded: a project more — the MIDI
    # tracks alone, a Sampler with its instrument on each (the first project's
    # MIDI tracks stay silent beside its audio: both would sound at once).  A
    # tune of more MIDI tracks than a project holds has several of them.
    opl_made: "list[tuple[str, Path]] | None" = None
    if k is not None and tl and tl.get("opl"):
        opl_made = await _opl_instruments(
            exp, tl, k, stopped, lambda f: exp.parts.__setitem__(last, 0.4 + 0.1 * max(0.0, min(1.0, f))))
    elif k is not None and tl and tl.get("fm") and (deep is not None or tl.get("record")):
        # (a family that records its tune's own instruments, as the AdLib
        # path does: ``Deep.instruments`` — or the timeline's own ``record``: a VGM's)
        rec = tl["record"] if tl.get("record") else deep.instruments
        if deep is not None:
            deep.progress = lambda f: exp.parts.__setitem__(last, 0.4 + 0.1 * max(0.0, min(1.0, f)))
        opl_made = await _deep_part(exp, f"{fam} instruments", rec(tl, k, stopped))
        if opl_made is None:                    # (the recorder failed: About says none was made)
            opl_made = []
            tl.setdefault("opl_missing", [])
            tl["opl_failed"] = True
    if opl_made and not tl.get("own_samples"):
        # (recorded at the tune's levels: raised as its tracks are)
        await _lift_instruments(opl_made, ref.gain, tl.get("at_level") or ())
    loaded: "dict[int, str]" = {}                 # MIDI track (of ``all_midi``, from 1) → its instrument's file

    def fits(name: str) -> bool:
        return len(f"{name}.exs".encode("utf-8")) <= logic.SAMPLER_NAME_MAX
    if all_midi and gm:
        have = {n for n, _p in gm["extra"]}
        loaded = {i + 1: f"{n}.exs" for i, (n, _notes) in enumerate(all_midi)
                  if f"Sampler Instruments/{n}.exs" in have and fits(n)}
    elif all_midi and opl_made is not None:
        # (an AdLib tune's MIDI track is named "<channel> - <instrument>")
        insts = sorted({Path(n).stem for n, _p in opl_made if n.endswith(".exs")}, key=len,
                       reverse=True)
        for i, (n, _notes) in enumerate(all_midi):
            hit = next((x for x in insts if n == x or n.endswith(" - " + x)), None)
            if hit and fits(hit):
                loaded[i + 1] = f"{hit}.exs"
    elif all_midi and k is not None and k.parts:
        loaded = {i + 1: f"{n}.exs" for i, (n, _notes) in enumerate(all_midi) if fits(n)}
    inst_projs: "list[tuple[str, dict[int, str]]]" = []      # (project, its tracks' instruments)
    if loaded:
        # (a project's MIDI tracks, and its tracks in all — the base's own audio track is one)
        step = max(1, min(logic.MAX_MIDI_TRACKS, logic.MAX_TRACKS - 1))
        for c, at in enumerate(range(0, len(all_midi), step)):
            pname = f"{exp.base} - Instruments{'' if c == 0 else f' {c + 1}'}.logicx"
            mine = {i - at: f for i, f in loaded.items() if at < i <= at + step}
            projects.append((pname, exp.work / f"instruments{c}.logicx", [],
                             [logic.MidiTrack(n, notes) for n, notes in all_midi[at:at + step]],
                             mine))
            inst_projs.append((pname, mine))
        info["loaded"] = len(loaded)
        info["inst_projects"] = [n for n, _m in inst_projs]
        info["inst_step"] = step
        info["inst_dir"] = f"{inst_projs[0][0]}/Media/Sampler Instruments/"
        info["left_midi"] = False                  # (the Instruments projects have every MIDI track)
    info["midi_all"], info["midi_here"] = len(all_midi), len(midi_tracks)
    info["projects"] = [n for n, *_r in projects]
    entries: "list[tuple[str, Path]]" = []        # (ZIP member, file)
    for i, (pname, folder, p_audio, p_midi, p_inst) in enumerate(projects):
        try:
            members = await _threaded(functools.partial(
                logic.build, folder, rate=rate, files=files if p_audio else [], audio=p_audio,
                midi=p_midi, tempos=tempos, markers=tl["markers"] if tl else [],
                should_stop=stopped, instruments=p_inst or None), stop)
        except logic.TooManyTracks:
            raise ex._Fail(_TOO_BIG) from None
        entries += [(f"{pname}/{n}", p) for n, p in members]
        exp.parts[last] = 0.5 + 0.1 * (i + 1) / len(projects)

    if gm and gm.get("stems"):
        gone = [q for _n, q in gm["stems"]]
        await asyncio.to_thread(lambda: [q.unlink(missing_ok=True) for q in gone])
    exp.daw = {"layout": info["layout"], "audio_tracks": len(audio),
               "midi_tracks": len(all_midi) if loaded else len(midi_tracks),
               "projects": len(projects)}
    if fam or parted:
        exp.daw["unit"] = _unit(exp)               # (what a track is: "channel", "voice", "part")
    if noted:
        exp.daw["notes_project"] = True            # (the first project is "… - Notes.logicx")
    exp.daw["project_midi_tracks"] = len(midi_tracks)   # (the first project's own)
    extra: "list[tuple[str, Path]]" = []          # (ZIP member, file) after the projects
    sample_of: "dict[str, str]" = {}              # an instrument's file → the voice's render it plays
    if opl_made is not None:
        info["opl_instruments"] = len(opl_made) // 2
        if tl.get("own_samples"):
            info["own_samples"] = True             # (the file's own sample bank, not recordings)
            if tl.get("made"):
                info["own_made"] = tl["made"]      # (… but for these, made from their settings)
        extra += opl_made
        mid = exp.work / "tune.mid"
        await asyncio.to_thread(mid.write_bytes, _midi_bytes(exp, tl, k.midi_parts))
        extra.append((f"{exp.base}.mid", mid))
        exp.daw["notes"] = k.notes
    elif k is not None and k.parts:
        inst_dir = exp.work / "exs"
        await asyncio.to_thread(inst_dir.mkdir, exist_ok=True)

        def instruments() -> "list[tuple[str, Path]]":
            out, used = [], {}
            for p in k.parts:
                f = files[index[p.channel]]
                sample_of[f"{p.name}.exs"] = f.name
                # (the Sampler's file is the channel's whole render: its PCM
                # as the export made it — a plain header, then the audio)
                used[f.name] = f.path
                off, _dl, _r, _b, _c, _e = logic._wav_layout(f.path)
                smp = exs.Sample(f.name, "", off, f.frames, f.rate, f.bits, f.channels,
                                 f.path.stat().st_size)
                zones = [exs.Zone(f"{z.key:03d}-{z.velocity:03d}", z.key, z.velocity, z.velocity,
                                  0, z.start, z.frames) for z in p.zones]
                dst = inst_dir / f"{len(out):03d}.exs"
                dst.write_bytes(exs.build(p.name, [smp], zones))
                out.append((f"Sampler Instruments/{p.name}.exs", dst))
            if info["left_midi"]:
                # (the notes the instruments answer — a note's velocity picks
                # its recording — for the tracks the project couldn't hold)
                dst = inst_dir / "notes.mid"
                dst.write_bytes(_midi_bytes(exp, tl, [(p.name, p.notes) for p in k.parts]))
                out.append((f"Sampler Instruments/{SAMPLER_NOTES}", dst))
            return out + [(f"Sampler Instruments/Samples/{n}", p) for n, p in sorted(used.items())]
        extra += await asyncio.to_thread(instruments)
        mid = exp.work / "tune.mid"
        await asyncio.to_thread(mid.write_bytes, _midi_bytes(exp, tl, k.midi_parts))
        extra.append((f"{exp.base}.mid", mid))
        exp.daw["notes"] = k.notes
    if gm:
        extra += gm["extra"]
        exp.daw["notes"] = gm["notes"]
    if loaded:
        # The instruments and their audio inside the project that plays them
        # (Logic looks for a project's instruments there, beside one
        # another): each Instruments project has those its tracks load — an
        # instrument is "<name>.exs" with its audio "<name>.wav", or (a
        # recording per note) a voice's whole render several share — and the
        # first also any no track loads.
        inst = [(n, q) for n, q in extra if n.startswith("Sampler Instruments/")]
        rest = [(n, q) for n, q in extra if not n.startswith("Sampler Instruments/")]
        by_name = {n.rsplit("/", 1)[1]: q for n, q in inst}
        placed: "list[tuple[str, Path]]" = []
        for c, (pname, mine) in enumerate(inst_projs):
            want = set(mine.values())
            if c == 0:
                want |= {n for n in by_name if n.endswith(".exs")} - {
                    f for _pn, m in inst_projs for f in m.values()}
            here: "dict[str, Path]" = {}
            for f in sorted(want):
                here[f] = by_name[f]
                wav = sample_of.get(f, f[:-4] + ".wav")
                if wav in by_name:
                    here[wav] = by_name[wav]
            placed += [(f"{pname}/Media/Sampler Instruments/{n}", q) for n, q in sorted(here.items())]
        extra = placed + rest
        exp.daw["instruments_loaded"] = len(loaded)
    exp.parts[last] = 0.6
    # (the projects hold their own copies of the audio: the PCM they were cut
    # from goes — but for a voice's whole render that is an instrument's audio)
    kept_pcm = {q for _n, q in extra}

    def drop_pcm() -> None:
        folder = exp.work / "pcm"
        if folder.is_dir():
            for q in folder.iterdir():
                if q not in kept_pcm:
                    q.unlink(missing_ok=True)
    await asyncio.to_thread(drop_pcm)
    if fam or parted:
        extra.append((MIX_NAME, mix))
        info["mix_beside"] = True

    own_sources = sources or list(exp.sources)
    prov = await _provenance(track, exp.track_id)
    if deep is not None:
        render = await ex._engine_rows(exp, exp.track_id, track) + list(deep.engine)
    else:
        render = (await ex._about_render(exp, track, ref) if fam
                  else await ex._engine_rows(exp, exp.track_id, track))
    about = exp.work / "about.txt"
    text = about_text(exp, track, ref, info, tl, k, render, own_sources, prov, proj_name,
                      time.time())
    await asyncio.to_thread(about.write_bytes, b"\xef\xbb\xbf" + text.encode("utf-8"))
    readme = exp.work / "readme.txt"
    await asyncio.to_thread(readme.write_bytes, b"\xef\xbb\xbf" + readme_text(
        exp, info, k, proj_name).encode("utf-8"))

    # The ZIP: what the files are, the project, the instruments, the MIDI
    # file, the mix — and Source/ (a tune with voices: the job adds it).
    for name, path in [(ex.ABOUT_NAME, about), (README_NAME, readme)]:
        await ex._wrote(exp, path)
        await ex._finish_file(exp, name, path)
    # (audio is deflated — a chip's or a channel's PCM packs to a third … two
    # thirds; a file the ZIP holds twice — the first project's, and the Sampler
    # instruments' — is packed once)
    entries = entries + extra
    wavs = {p for _n, p in entries if p.suffix.lower() == ".wav"}
    todo = await asyncio.to_thread(lambda: sum(p.stat().st_size for p in wavs)) or 1
    packed_in = 0
    # (a project of notes has thousands of small audio files: their deflate
    # streams go into ONE file, so a download reads one open file, not each)
    pack, pack_at = exp.work / "audio.pack", 0
    done: "dict[Path, tuple[Path, int, int, int | None, int | None]]" = {}
    for name, path in entries:
        if path not in done:
            if path in wavs:
                small = (await asyncio.to_thread(path.stat)).st_size <= ex._PACK_MAX
                packed = pack if small else path.with_name(path.name + ".z")
                size, crc, usize = await _threaded(functools.partial(
                    ex._deflated, path, packed, stopped, small), stop)
                await asyncio.to_thread(path.unlink)
                done[path] = (packed, size, crc, usize, pack_at if small else None)
                if small:
                    pack_at += size
                packed_in += usize
                exp.parts[last] = 0.6 + 0.4 * min(0.99, packed_in / todo)
            else:
                await ex._finish_file(exp, name, path)
                _n, _p, size, crc = exp.files.pop()
                done[path] = (path, size, crc, None, None)
        held, size, crc, usize, at = done[path]
        exp.written += size
        if exp.written > ex._MAX_BYTES:
            raise ex._Fail(f"Too large to save (over {ex._MAX_BYTES / 2**30:.0f} GB).")
        exp.files.append((name, held, size, crc))
        if usize is not None:
            exp.packed[name] = usize
        if at is not None:
            exp.spans[name] = at
    if not sources:
        for name, dst in exp.sources:
            await ex._finish_file(exp, name, dst)
    exp.parts[last] = 1.0


# ── the texts ───────────────────────────────────────────────────────────────

async def _provenance(track, track_id: str) -> dict:
    """Where the tune comes from and its scene background
    (``core/tune_provenance.py``: local data only) — {} when there is none."""
    try:
        from soniqboom.core.tune_provenance import tune_provenance
    except ImportError:
        return {}
    try:
        return await asyncio.wait_for(tune_provenance(track, track_id), 5.0) or {}
    except Exception:                                   # noqa: BLE001 — a nicety
        log.info("export: no provenance for %s", track_id, exc_info=True)
        return {}


def _wrap(text: str, indent: int = 4) -> "list[str]":
    pad = " " * indent
    return textwrap.wrap(ex._plain(text), _COLS, initial_indent=pad, subsequent_indent=pad,
                         break_on_hyphens=False, break_long_words=False)


def _count(n: int, one: str, many: "str | None" = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


_GM_SYNTHS = {"opl3": "OPL3 FM chip", "opn2": "OPN2 FM chip", "mt32": "MT-32"}


_SOUND_NOTES = ("The notes are read from the sound: each voice's starts, pitches and levels are "
                "measured from its own render, so a note repeated on the same pitch can be missed "
                "and a drum played inside a note can be a note of its own. Noise voices have "
                "starts only.")


def _unit(exp) -> str:
    deep = getattr(exp, "deep", None)
    if deep is not None:
        return deep.unit
    if getattr(exp, "unit_word", None):
        return exp.unit_word                        # (a MIDI song's parts)
    return "channel" if exp.family in ("tracker", "adlib") else "voice"


def _what(exp) -> str:
    """What a voice's notes are told apart by: a SID's waveform, a module's
    instrument, a family's own word (``export_deep.Deep.what``)."""
    if getattr(exp, "what_word", None):
        return exp.what_word                        # (notes read from the sound: tone / noise)
    deep = getattr(exp, "deep", None)
    if deep is not None:
        return deep.what
    return "waveform" if exp.family == "sid" else "instrument"


def _playable(tl: "dict | None") -> bool:
    """A tune whose MIDI tracks hold its real notes (velocity = level) for
    instruments recorded alone: an AdLib tune's (``_opl_instruments``), or a
    family's that records its own (a timeline's ``fm``: who plays them —
    ``Deep.instruments``)."""
    return bool(tl and (tl.get("opl") or tl.get("fm")))


def _playable_by(tl: dict) -> str:
    """Who plays a playable tune's instruments, for About these files."""
    return "the OPL chip" if tl.get("opl") else str(tl.get("fm") or "the chip")


def _inst_head(info: dict) -> str:
    """Where the ZIP has the Sampler instruments: inside the project that has
    them loaded (each of them, where there are several), else its own folder."""
    if not info.get("loaded"):
        return "Sampler Instruments/"
    return (ex._plain(info["inst_dir"]) if len(info["inst_projects"]) == 1
            else "Media/Sampler Instruments/ in each Instruments project")


def _inst_audio(info: dict) -> str:
    return "their audio is beside them" if info.get("loaded") else "Samples/ holds the audio"


def _midi_silent(info: dict) -> str:
    """What the About file says of MIDI tracks that have no instrument loaded."""
    if info.get("loaded"):
        ip = info["inst_projects"]
        return (" They are silent here: "
                + (f"“{ex._plain(ip[0])}” has" if len(ip) == 1 else "the Instruments projects have")
                + " them with their instruments loaded.")
    g = info.get("gm")
    if (g is not None and not g["instruments"]) or info.get("opl_instruments") == 0:
        return " They are silent: no instrument could be recorded for this tune."
    return f" They are silent until an instrument is loaded: see {README_NAME}."


# README: a Sampler instrument of a file's own samples has the velocity
# sensitivity of every instrument here (none: ``exs._params``)
_ONE_LEVEL = ("Each plays its sample at one level whatever the velocity: a note's velocity is "
              "its level in the song.")


def _made(who: "str | None") -> str:
    """README: the instruments that aren't the file's own samples ("its PSG
    voices'") — made from their settings."""
    return f" ({who} are made from their settings)" if who else ""


def _gm_lines(exp, g: dict, info: dict) -> "list[str]":
    """About these files: a tune's playable instruments and its MIDI file."""
    lines: "list[str]" = []
    if g["instruments"]:
        lines += [_inst_head(info)]
        each = ("one per MIDI track" if g["instruments"] == g["tracks"]
                else "named after their MIDI tracks")
        synth = _GM_SYNTHS.get(g["synth"], g["synth"] or "synth")
        lines += _wrap(f"{_count(g['instruments'], 'Logic Sampler instrument')}, {each}: the "
                       + (f"song's own instruments as the {synth} plays them: {g['from']} ({_inst_audio(info)})."
                          + (" None could be made for: " + ", ".join(g["missing"][:12])
                             + ("…" if len(g["missing"]) > 12 else "") + "." if g.get("missing") else "")
                          if g.get("from")
                          else f"song's own instruments as the {synth} plays them, recorded key by "
                          f"key, up to 4 seconds a key ({_inst_audio(info)})."))
    lines += [ex._plain(f"{exp.base}.mid")]
    lines += _wrap(f"The song as a MIDI file: a track per MIDI channel, {_count(g['notes'], 'note')}, "
                   "with its programs, controllers and pitch bends, "
                   + ("with the song's tempo." if g.get("tempo") else
                      "at the song's own times (120 BPM: the bars are not the song's).")
                   + (" Its program numbers are the song's own: they need not be General "
                      "MIDI's instruments." if g.get("own") else ""))
    return lines


def _tempo_line(tl: dict, k=None) -> str:
    grid = tl["grid"]
    first = grid.segments[0]
    line = f"{grid.stretch_bpms()[0]:.2f}".rstrip("0").rstrip(".") + " BPM"
    if tl.get("free"):
        # (a SID: the notes are where its player opens a voice's gate or moves its pitch)
        return line + (" — the projects' own grid, not the tune's tempo (none is read from "
                       "the tune); a note's region starts up to 3 ms before the note")
    n = grid.tempo_changes()
    if n:
        line += f" at the start, {_count(n, 'tempo change')}"
    line += f"; a row is {_note_value(first.row_ticks)}"
    if not grid.exact:
        line += "; some regions start up to 20 ms before their note"
    uncut = getattr(k, "uncut", 0)
    if uncut:
        line += f"; {_count(uncut, 'note')} without a region of their own (they play in the region before)"
    return line


def _left_out(exp) -> str:
    """The silent voices, briefly: "channels 15–28", or their names where
    the tune names them."""
    unit = _unit(exp)
    names = [ex._plain(exp.names[v]) for v in exp.silent]
    if all(re.fullmatch(r"(Channel|Voice|OPL) ?\d+.*", n) for n in names) or len(names) > 6:
        runs, nums = [], sorted(v + 1 for v in exp.silent)
        for n in nums:
            if runs and runs[-1][1] == n - 1:
                runs[-1][1] = n
            else:
                runs.append([n, n])
        said = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in runs)
        return f"{unit}{'s' if len(nums) > 1 else ''} {said}"
    return ", ".join(names)


def _note_value(ticks: int) -> str:
    names = {960: "a quarter note", 480: "an eighth note", 240: "a sixteenth note",
             120: "a 32nd note", 60: "a 64th note", 320: "an eighth-note triplet",
             160: "a sixteenth-note triplet"}
    return names.get(ticks, f"{ticks} ticks (960 a quarter note)")


def about_text(exp, track, ref, info: dict, tl, k, render, sources, prov: dict,
               proj_name: str, made: float) -> str:
    """``About these files.txt`` of a Logic Pro ZIP: short — the tune, where
    it comes from, what each file is, how it was rendered, the scene notes."""
    from soniqboom import __version__
    fam, unit = exp.family, _unit(exp)
    rows = ex._tune_rows(track, exp.wire)
    src = (prov or {}).get("source") or None
    if src and src.get("collection"):
        rows.append(("Source", ", ".join(x for x in (src.get("collection"), src.get("path")) if x)))
        if src.get("url") and re.match(r"https?://", str(src["url"])):
            rows.append(("", str(src["url"])))
    rows.append(("Made", f"{ex._when(made)} by SoniqBoom {__version__}"))
    depth = "24-bit" if ref.float_src else "16-bit"
    audio = f"{info['rate']:,} Hz, {depth}, stereo, {ex._length(ref.frames, ref.rate).split(' ')[0]}"
    if info["rate"] != ref.rate:
        audio += f" (resampled from {ref.rate:,} Hz)"
    if ref.channels == 1:
        audio += "; a mono render, written as two equal channels"
    if ref.gain < 1.0:
        audio += f"; lowered by {ex._db(ref.gain).lstrip('-')} (the render peaks above full scale)"
    elif ref.gain > 1.0:
        audio += (f"; raised by {20 * math.log10(ref.gain):.1f} dB, every file alike (a quiet "
                  "render: raised to near full scale)")
    # (the stems kinds' engine lines, said shorter: the engine of the full
    # mix, and the one that made the tracks where it is another)
    how = [("Tracks engine" if key == "Stems engine" else key,
            re.sub(r"\s+—\s+(the full mix|the same).*$", "", v)) for key, v in render]
    if tl:
        how.append(("Tempo", _tempo_line(tl, k)))
    elif info.get("cut_bpm"):
        how.append(("Tempo", f"{info['cut_bpm']:.2f}".rstrip("0").rstrip(".") + " BPM — the projects' "
                    "own grid, not the song's tempo; the MIDI file has the song's own timing"))
    how.append(("Audio", audio + ("" if ref.channels == 1 else "; the render's own stereo width")))
    w = max(len(key) for key, _v in rows + how) + 2

    def block(rs) -> "list[str]":
        out = []
        for key, v in rs:
            head = f"{key + ':':<{w}}" if key else " " * w
            out += textwrap.wrap(ex._plain(v), _COLS, initial_indent=head,
                                 subsequent_indent=" " * w, break_on_hyphens=False,
                                 break_long_words=False) or [head.rstrip()]
        return out
    lines = ["About these files", "=================", ""] + block(rows)
    lines += ["", "The files", "---------", ex._plain(proj_name)]
    na, nm = exp.daw.get("audio_tracks", 0), exp.daw.get("midi_tracks", 0)
    if info["layout"] == "notes":
        what = _what(exp)
        g = info.get("gm")
        per = (f"one per {unit} and {what}" if info.get("per_instrument") else f"one per {unit}")
        extra = getattr(getattr(exp, "deep", None), "extra", "")
        if extra:
            per += f", and “{ex._plain(extra)}” (whole: it has no notes)"
        nm = info.get("midi_here", nm)
        midi = ""
        if nm and g:
            midi = (f" {_count(nm, 'MIDI track')}, one per MIDI channel and instrument, with the "
                    "song's notes"
                    + (f" ({_count(g['dropped'], 'more')} in the MIDI file only)"
                       if g.get("dropped") else "") + "." + _midi_silent(info))
        elif nm:
            midi = (f" {_count(nm, 'MIDI track')}, one per {unit} and {what}, with the notes."
                    + _midi_silent(info))
        elif info.get("loaded"):
            midi = (" No MIDI tracks here — with them it would have more tracks than a project "
                    "holds: they are in "
                    + ("the Instruments projects." if len(info["inst_projects"]) > 1
                       else f"“{ex._plain(info['inst_projects'][0])}”."))
        elif info.get("left_midi"):
            midi = (" No MIDI tracks: with them the project would have more tracks than it can "
                    f"hold. {README_NAME} says how to add them.")
        thin = (f" (Cut at every note the tune would be {info['thinned']:,} regions, more than a "
                "project is given: a region here runs over several notes.)"
                if info.get("thinned") else "")
        if info.get("cut"):
            lines += _wrap(f"A Logic Pro project (Logic Pro 12 or later). {_count(na, 'audio track')}, "
                           f"one per {unit}: that {unit} alone, cut at its notes — a region runs "
                           "from one note's start to the next." + thin + midi)
        else:
            lines += _wrap(f"A Logic Pro project (Logic Pro 12 or later). {_count(na, 'audio track')}, "
                           f"{per}: "
                           + ("the audio cut at the notes, each region an audio file of its own, "
                              if info.get("thinned") else
                              "every note is a region with an audio file of its own, ")
                           + f"cut from the {unit}'s own render." + thin + midi)
    elif info["layout"] == "stems":
        g = info.get("gm")
        lines += _wrap(f"A Logic Pro project (Logic Pro 12 or later). {_count(na, 'audio track')}, "
                       f"one per {unit}: that {unit} alone, over the whole tune."
                       + ((f" {_count(g['tracks'], 'MIDI track')}, one per MIDI channel and "
                           "instrument, with the song's notes"
                           + (f" ({_count(g['dropped'], 'more')} in the MIDI file only)"
                              if g.get("dropped") else "")
                           + "." + _midi_silent(info))
                          if g else ""))
    elif info.get("gm"):
        g = info["gm"]
        lines += _wrap("A Logic Pro project (Logic Pro 12 or later) with one audio track — the "
                       f"tune as SoniqBoom plays it — and {_count(g['tracks'], 'MIDI track')}, one "
                       "per MIDI channel and instrument, with the song's notes"
                       + (f" (its {g['tracks']} busiest parts: {_count(g['dropped'], 'more')} "
                          "are in the MIDI file only)" if g.get("dropped") else "")
                       + "." + _midi_silent(info))
    else:
        lines += _wrap("A Logic Pro project (Logic Pro 12 or later) with one audio track: the "
                       "tune as SoniqBoom plays it. "
                       + ("Its voices can't be told apart on this server." if info.get("voiced")
                          else "This tune's player has no separate voices."))
    if info.get("loaded"):
        nm_all = info.get("midi_all", 0)
        ip = info["inst_projects"]
        lines += [ex._plain(ip[0])] if len(ip) == 1 else [ex._plain(ip[0]) + " …", ex._plain(ip[-1])]
        lines += _wrap(("The MIDI tracks alone, " if len(ip) == 1 else
                        f"The MIDI tracks alone, {info.get('inst_step', logic.MAX_MIDI_TRACKS)} to a "
                        "project, ")
                       + ("each" if info["loaded"] >= nm_all else f"{info['loaded']} of {nm_all}")
                       + " with a Sampler and its own instrument loaded: "
                       + ("it plays" if len(ip) == 1 else "they play") + " the tune from its notes.")
    if info.get("gm"):
        lines += _gm_lines(exp, info["gm"], info)
    if k is not None and tl and _playable(tl):
        if not info.get("opl_instruments") and (tl.get("opl_missing") or tl.get("opl_failed")):
            lines += _wrap("No Sampler instrument could be recorded for this tune.", 0)
        if info.get("opl_instruments"):
            lines += [_inst_head(info)]
            lines += _wrap(f"{_count(info['opl_instruments'], 'Logic Sampler instrument')}: the "
                           "tune's own instruments (a MIDI track's name ends with its "
                           + (f"instrument's), from {_playable_by(tl)} ({_inst_audio(info)})."
                              if tl.get("own_samples") else
                              f"instrument's), each alone as {_playable_by(tl)} plays it, recorded "
                              f"key by key, up to 4 seconds a key ({_inst_audio(info)}).")
                           + (" " + tl["cut_note"] if tl.get("cut_note") else "")
                           + (" None could be recorded for: " + ", ".join(tl["opl_missing"][:12])
                              + ("…" if len(tl["opl_missing"]) > 12 else "") + "."
                              if tl.get("opl_missing") else "")
                           + (" " + ", ".join(tl["sound_voices"]) + ": "
                              + ("its notes are" if len(tl["sound_voices"]) == 1 else "their notes are")
                              + " read from the sound, and the instruments are cut from the "
                              "voice's own render."
                              if tl.get("sound_voices") else ""))
        lines += [ex._plain(f"{exp.base}.mid")]
        lines += _wrap(f"The notes as a MIDI file: {_count(len(k.midi_parts), 'track')}, "
                       f"{_count(k.notes, 'note')}; a note's velocity is its level.")
    elif k is not None and k.parts:
        lines += [_inst_head(info)]
        lines += _wrap(f"{_count(len(k.parts), 'Logic Sampler instrument')}, one per "
                       + (f"{unit} and {_what(exp)}"
                          if info.get("left_midi") else "MIDI track")
                       + f": each note plays its own recording from the {unit}'s render "
                       f"({_inst_audio(info)})."
                       + (f" “{SAMPLER_NOTES}” has their notes." if info.get("left_midi") else ""))
        lines += [ex._plain(f"{exp.base}.mid")]
        lines += _wrap(f"The notes as a MIDI file: {_count(len(k.midi_parts), 'track')}, "
                       f"{_count(k.notes, 'note')}"
                       + ("." if tl and tl.get("free")
                          else ", with the tempo and the order list as markers."))
    if info.get("mix_beside"):
        lines += [MIX_NAME] + _wrap("The whole tune as SoniqBoom plays it"
                                    + (", raised as the tracks are" if ref.gain > 1.0 else "")
                                    + " (FLAC), to compare with.")
    if sources:
        lines += ["Source/"] + _wrap("The tune's own file" + ("s" if len(sources) > 1 else "")
                                     + ", as the library stores "
                                     + ("them." if len(sources) > 1 else "it."))
    elif exp.source_missing or exp.source_lost:
        lines += ["Source/"] + _wrap("Not included: the tune's own file couldn't be read.")
    if exp.silent:
        lines += [""] + _wrap(f"Left out — silent all through this tune: {_left_out(exp)}.", 0)
    lines += ["", "How it was rendered", "-------------------"] + block(how)
    if fam in ("sid", "gme"):
        lines += [""] + _wrap("The tracks are close to the full mix but don't add up to it exactly: the "
                       "sound chip's filter and output stage don't simply add its voices.", 0)
    elif getattr(exp, "deep", None) is not None and exp.deep.note:
        lines += [""] + _wrap(ex._plain(exp.deep.note), 0)
    elif info.get("note"):
        lines += [""] + _wrap(info["note"], 0)
    if tl and tl.get("sound"):
        lines += [""] + _wrap(_SOUND_NOTES, 0)
    scene = [(a, b) for a, b in ((prov or {}).get("rows") or []) if a and b]
    if scene:
        ws = max(len(a) for a, _b in scene) + 2
        lines += ["", "Scene", "-----"]
        for a, b in scene:
            lines += textwrap.wrap(ex._plain(b), _COLS, initial_indent=f"{a + ':':<{ws}}",
                                   subsequent_indent=" " * ws, break_on_hyphens=False,
                                   break_long_words=False)
    links = [(a, b) for a, b in ((prov or {}).get("links") or [])
             if b and re.match(r"https?://", str(b))]
    if links:
        lines += ["", "Links", "-----"]
        wl = max(len(a) for a, _b in links) + 2
        for a, b in links:
            one = f"{a + ':':<{wl}}{ex._plain(b)}"
            # (an address is never broken: on its own line where the two don't fit)
            lines += [one] if len(one) <= _COLS else [f"{a}:", f"    {ex._plain(b)}"]
    return "\r\n".join(lines + ["", ex.GENERATED]) + "\r\n"


def readme_text(exp, info: dict, k, proj_name: str) -> str:
    """``README.txt``: how to use the ZIP, in a few lines."""
    name = ex._plain(proj_name)
    # (the projects of the MIDI tracks with their instruments loaded, where there are any)
    insts = [ex._plain(n) for n in info.get("inst_projects") or []]
    inst = insts[0] if insts else None
    noted = info["layout"] == "notes"
    where = "“Sampler Instruments”"
    # (with the instruments loaded, loading one by hand is the exception: a line)
    by_hand = ("To load one on another project's MIDI track: Sampler › gear menu › “Import Mapping "
               "without Synth Parameters…”; the files are in that project (right-click it, Show "
               "Package Contents, Media › Sampler Instruments).")
    if noted:
        lines = _wrap(f"Open “{name}” in Logic Pro (12 or later): "
                      + ("the audio is cut at the notes" if info.get("thinned")
                         else "a region begins at each note" if info.get("cut")
                         else "every note is a region of its own")
                      + " — move, copy, cut or mute them as you like"
                      + (" — and the notes are there as MIDI tracks."
                         if info.get("midi_here") else "."), 0)
    else:
        lines = _wrap(f"Open “{name}” in Logic Pro (12 or later).", 0)
    if inst:
        nm_all = info.get("midi_all", 0)
        which = (f"“{inst}” has" if len(insts) == 1 else
                 f"“{inst}” to “{insts[-1]}” have")
        lines += [""] + _wrap(f"{which} the MIDI tracks alone, "
                              + ("each with its own instrument" if info["loaded"] >= nm_all
                                 else f"{info['loaded']} of {nm_all} with their own instrument")
                              + " loaded in a Sampler: open "
                              + ("it" if len(insts) == 1 else "them")
                              + " to play and change the notes.", 0)
    if exp.family in ex._STEMS and getattr(exp, "deep", None) is None:
        # (a tune with a voice mixer: its voices whole are the Voices tab's download)
        zip_name = "Channel stems (ZIP)" if exp.family == "tracker" else "Download all stems (ZIP)"
        lines += [""] + _wrap(f"For every {_unit(exp)} as one whole file, use “{zip_name}” on the "
                              "tune's Voices tab.", 0)
    lines += [""]

    def steps(items) -> "list[str]":
        out = []
        for i, step in enumerate(items, start=1):
            out += textwrap.wrap(step, _COLS, initial_indent=f"  {i}. ", subsequent_indent="     ",
                                 break_on_hyphens=False, break_long_words=False)
        return out
    if info["layout"] == "notes" and not info.get("cut"):
        if not noted:
            lines += _wrap("The audio tracks play the tune.", 0)
        if k is not None and k.parts and info.get("opl_instruments") != 0:
            load = ("Click the track's Instrument slot and choose Sampler › Sampler "
                    "(Multi-Sample).",
                    "In Sampler, open the gear menu and choose “Import Mapping without Synth "
                    "Parameters…”.",
                    f"Pick the file named after the track in {where}.",
                    f"Mute the audio track of the same {_unit(exp)}.")
            opl = "opl_instruments" in info
            if opl:
                # (an AdLib tune: an instrument per instrument of the tune, played by real notes)
                load = load[:2] + ("Pick the file named after the track's instrument — the end of "
                                   f"the track's name — in {where}.",) + load[3:]
            if info.get("left_midi"):
                lines += [""] + _wrap("There are no MIDI tracks: a project can't hold that many "
                                      "tracks. To play the notes with the tune's own sounds:", 0)
                notes_file = (f"“{ex._plain(exp.base)}.mid”" if opl
                              else f"“{SAMPLER_NOTES}” in “Sampler Instruments”")
                lines += steps((f"Choose File › Import › MIDI File… and pick {notes_file}: a "
                                f"track per {_unit(exp)} and "
                                f"{_what(exp)}.",)
                               + tuple("On each of them: " + x[0].lower() + x[1:] if i == 0 else x
                                       for i, x in enumerate(load)))
            elif inst:
                lines += [""] + _wrap(by_hand, 0)
            else:
                lines += ["", "To hear a MIDI track with the tune's own sounds:"] + steps(load)
            if opl and info.get("own_samples"):
                lines += [""] + _wrap("The instruments are the tune's own samples"
                                      + _made(info.get("own_made")) + ": change notes as with "
                                      "any instrument. " + _ONE_LEVEL +
                                      f" “{ex._plain(exp.base)}.mid” has the same notes, for any "
                                      "other program.", 0)
            elif opl:
                lines += [""] + _wrap("The instruments are recordings of the tune's own, key by key: "
                                      "change notes and velocities as with any instrument. "
                                      f"“{ex._plain(exp.base)}.mid” has the same notes, for any "
                                      "other program.", 0)
            else:
                lines += [""] + _wrap("A note's velocity picks its recording: leave the velocities "
                                      "as they are while the Sampler instrument plays. "
                                      f"“{ex._plain(exp.base)}.mid” has the same notes with their "
                                      "real volumes and lengths, for any other program.", 0)
    else:
        stems = info["layout"] in ("stems", "notes")
        if not info.get("cut"):
            lines += _wrap(f"Each audio track is one {_unit(exp)} of the tune, from start to end."
                           if stems else "The audio track is the whole tune.", 0)
        if info.get("gm") and info["gm"]["instruments"] and inst:
            own = ("The instruments are the song's own samples" + _made(info["gm"].get("made"))
                   if info["gm"].get("from") else "The instruments are recordings of the song's own, "
                   "key by key")
            lines += [""] + _wrap(by_hand + (f" {own}. {_ONE_LEVEL} The song's volume moves and pitch "
                                             "bends are in " if info["gm"].get("from") else
                                             f" {own}; the song's volume moves and pitch bends are in ")
                                  + f"“{ex._plain(exp.base)}.mid” only.", 0)
        elif info.get("gm") and info["gm"]["instruments"]:
            lines += ["", "To hear a MIDI track with the song's own instrument:"] + steps((
                "Click the track's Instrument slot and choose Sampler › Sampler (Multi-Sample).",
                "In Sampler, open the gear menu and choose “Import Mapping without Synth "
                "Parameters…”.",
                f"Pick the file named after the track in {where}.",
                (f"Mute the audio tracks once the instruments play." if stems
                 else "Mute the Full mix track once the instruments play.")))
            own = ("The instruments are the song's own samples" + _made(info["gm"].get("made"))
                   if info["gm"].get("from")
                   else "The instruments are recordings of the song's own, key by key")
            lines += [""] + _wrap(f"{own}: change notes "
                                  + ("as with any instrument. " + _ONE_LEVEL
                                     if info["gm"].get("from") else
                                     "and velocities as with any instrument.")
                                  + " The song's volume moves and pitch bends are in "
                                  f"“{ex._plain(exp.base)}.mid” only.", 0)
    lines += [""] + _wrap("GarageBand can't open a Logic Pro project. Its audio files are in the "
                          + "project: right-click it, choose Show Package Contents and open Media › "
                          "Audio Files; drag them to the start of new tracks."
                          + (" Open the MIDI file for the notes and the tempo."
                             if k is not None and k.parts else ""), 0)
    lines += ["", f"{ex.ABOUT_NAME} says what each file is."]
    # (one empty line between paragraphs, whichever of them the tune has)
    lines = [ln for i, ln in enumerate(lines) if ln or (i and lines[i - 1])]
    return "\r\n".join(lines + ["", ex.GENERATED]) + "\r\n"
