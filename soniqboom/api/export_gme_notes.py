# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A libgme tune's notes for its Logic Pro project (``export_daw._make_logic``,
``fam == "gme"``): read from each voice's own render (``core/daw/audionotes``),
as libgme has no way to hand out what a tune's player writes to the chips.

The voices' stems are the project's PCM files at that point (``files``,
``index``: voice → file); each is brought down to ``audionotes.RATE`` by
ffmpeg, one voice at a time (16-bit stereo: 16 MB of scratch for 3 minutes,
gone after), and read in a worker thread.  A voice that can't be read has
no notes; the others keep theirs.  The result is what
``export_daw._sid_timeline`` gives for a SID — the free grid of
``sidnotes.grid``, a ``timeline.Notes`` with a channel per voice,
``audionotes.LABELS`` as the "instruments" — or None where no voice has a
note: the project of the voices alone is still made.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from fractions import Fraction
from pathlib import Path

from soniqboom.core.daw import audionotes, sidnotes, timeline

log = logging.getLogger(__name__)


def _read(raw, stop: list, scale: Fraction, frames: int):
    r = audionotes.Reader(audionotes.RATE)
    for chunk in audionotes.mono(raw):
        if stop:
            raise asyncio.CancelledError
        r.feed(chunk)
    return r.notes(scale=scale, frames=frames)


async def gme_timeline(exp, ref, rate: int, files: "list", index: "dict[int, int]") -> "dict | None":
    """The notes of the voices in ``index`` (voice → its file in ``files``:
    ``logic.AudioFile``s of PCM at ``rate``, the render's length) and the
    grid they are cut on — None where none is read."""
    if not files or not index:
        return None
    per = await _heard(exp, rate, files, index)
    if per is None:
        return None
    notes = audionotes.voices_notes(per)
    if not any(notes.ons):
        return None
    return {"grid": sidnotes.grid(rate, files[0].frames), "notes": notes, "markers": [], "free": True,
            "channel_names": [], "inst_labels": list(audionotes.LABELS)}


async def _heard(exp, rate: int, files: "list", index: "dict[int, int]",
                 only: "set[int] | None" = None) -> "list[tuple[list[timeline.Note], list[int]]] | None":
    """Per voice of ``exp.names``: its notes and note-offs read from its
    sound (``only``: of those voices alone) — None where none can be read."""
    from soniqboom.api import export_daw
    from soniqboom.api import stream as _s
    voices = len(exp.names)
    frames = files[0].frames
    work = exp.work / "gme-notes"
    per: "list[tuple[list[timeline.Note], list[int]]]" = [([], []) for _ in range(voices)]
    scale = Fraction(int(rate), audionotes.RATE)
    try:
        await asyncio.to_thread(work.mkdir, exist_ok=True)
        for v, i in sorted(index.items()):
            if not 0 <= v < voices or (only is not None and v not in only):
                continue
            raw = work / f"v{v}.raw"
            cmd = [_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-nostdin", "-y", "-i", str(files[i].path), "-vn", "-ac", "2",
                   "-ar", str(audionotes.RATE), "-c:a", "pcm_s16le", "-f", "s16le", str(raw)]
            try:
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    await _s._await_renderer(cmd, raw, timeout=max(120.0, frames / 44100.0),
                                             kind="Notes", require_audio=False)
                stop: list = []
                per[v] = await export_daw._threaded(lambda raw=raw, stop=stop: _read(
                    raw, stop, scale, frames), stop)
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001 — the other voices go on
                log.info("export %s: no notes for voice %s (%s: %s)", exp.id, v,
                         type(e).__name__, e)
            finally:
                await asyncio.to_thread(lambda raw=raw: raw.unlink(missing_ok=True))
    except asyncio.CancelledError:
        raise
    except Exception as e:                              # noqa: BLE001 — the voices are still made
        log.info("export %s: no libgme notes (%s: %s)", exp.id, type(e).__name__, e)
        return None
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)
    return per


# ── a VGM: the notes its chips are written ───────────────────────────────────

async def vgm_timeline(exp, ref, rate: int, files: "list", index: "dict[int, int]") -> "dict | None":
    """A VGM / VGZ libgme plays: its notes read from the register writes the
    file holds (``core/daw/vgm``), on libgme's voices — FM 1-6 a YM2612
    channel each, PCM its DAC (a note where a sample starts), PSG the four
    SN76489 channels — the MIDI tracks of its real notes and its instruments
    recorded alone by libgme (``vgm_instruments``, the timeline's
    ``record``).  A voice heard whose writes give no note (a DAC fed byte by
    byte with no sample start marked) has its notes read from its sound, as
    ``gme_timeline``'s.  None for any other libgme tune, or where the file's
    voices aren't libgme's VGM voices: the caller reads every voice from
    its sound."""
    import functools
    from soniqboom.api import export_audio as ex
    from soniqboom.api import voices as _v
    from soniqboom.core import gme_voices
    from soniqboom.core.daw import s98, vgm
    if not files or not index or exp.idx:
        return None
    slot = ex._gme_slot(exp)
    inputs = await _v._gme_inputs_async(exp.src["src"], slot)
    if inputs is None:
        return None
    data = inputs[0]
    frames = files[0].frames

    def read():
        try:
            v = vgm.read(data)
        except ValueError:
            return None
        vc = vgm.gme_channels(v, list(exp.names))
        if vc is None:
            return None
        pats: "dict[int, s98.FmPatch]" = {}
        return v, vc, pats
    got = await asyncio.to_thread(read)
    if got is None:
        return None
    v, vc, pats = got
    lead = await _v._owned(gme_voices.lead_in_frames, data, slot)
    if lead is None:
        return None
    speed = vgm.gme_speed(v)
    notes, labels, samples = await asyncio.to_thread(lambda: vgm.notes(
        v, vc, rate=rate, frames=frames, lead=lead, speed=speed, streams=False, patches=pats))
    # (a voice heard with no note read of its writes: its notes from its sound)
    deaf = {x for x in index if not notes.ons[x] and vc[x]}
    heard: "list[str]" = []
    if deaf:
        per = await _heard(exp, rate, files, index, deaf)
        for x in sorted(deaf):
            ons, offs = per[x] if per is not None else ([], [])
            if not ons:
                continue
            name = exp.names[x]
            ids = {}
            for lab_i, lab in enumerate(audionotes.LABELS):
                ids[lab_i] = len(labels)
                labels.append(f"{name} {lab.lower()}")
            notes.ons[x] = [timeline.Note(n.frame, n.note, ids[n.inst], max(1, min(127, n.vol * 2)))
                            for n in ons]
            notes.offs[x] = list(offs)
            heard.append(name)
    if not any(notes.ons):
        return None
    chips = [c.name for c in v.chips if c.kind is not None]
    tl = {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
          "channel_names": [], "inst_labels": labels, "vol_max": 127}
    # (its own instruments recorded only where every one the notes use can
    # be, within the export's recording time: else the voices' notes are
    # cut from their stems, as any libgme tune's)
    plans = await asyncio.to_thread(_plan_all, v, pats, notes, labels, rate, frames)
    from soniqboom.api import export_daw
    total = sum(length for _p, length in plans.values())
    if any(not p.takes for p, _l in plans.values()) or total > export_daw._GM_SAMPLING_S:
        log.info("export %s: VGM instruments need %.0f s of recording (%d can't be) — cut from "
                 "the voices instead", exp.id, total, sum(not p.takes for p, _l in plans.values()))
        return tl
    tl["fm"] = "libgme's " + " and ".join(chips)
    tl["vgm"] = {"data": data, "vgm": v, "patches": pats, "samples": samples, "speed": speed,
                 "rate": rate, "frames": frames, "files": files, "index": index,
                 "heard": heard, "plans": plans}
    if heard:
        tl["sound_voices"] = heard
    tl["record"] = functools.partial(vgm_instruments, exp)
    return tl


def _plan_all(v, pats: dict, notes, labels: "list[str]", rate: int,
              frames: int) -> "dict[int, tuple]":
    """The recording plan of every FM patch and PSG sound the notes use —
    instrument → ``(patches.Part, seconds)`` (a part without takes: one that
    can't be recorded within ``patches.PART_MAX_S``).  Blocking."""
    from soniqboom.api import export_daw
    from soniqboom.core.daw import patches, s98
    sn = v.chip("SN76489")
    out: "dict[int, tuple]" = {}
    for i in sorted({n.inst for ons in notes.ons for n in ons}):
        if i not in pats and (sn is None or _psg(labels[i]) is None):
            continue
        part = patches.Part(export_daw._ascii_name(labels[i], 60), 0, i, False)
        hd = s98.held(notes, rate, i, frames)
        for layers, hold in ((patches.MAX_LAYERS, patches.HOLD_MAX), (1, patches.HOLD_MAX),
                             (1, 2.0), (1, 1.0), (1, 0.5)):
            patches._plan(part, hd, layers, hold)
            if not part.takes or part.takes[-1][2] + part.takes[-1][3] + patches.TAIL <= patches.PART_MAX_S:
                break
        length = part.takes[-1][2] + part.takes[-1][3] + patches.TAIL if part.takes else 0.0
        if length > patches.PART_MAX_S:
            part.takes = []
        out[i] = (part, length)
    return out


_PSG_SOUNDS = ("Tone", "Noise", "Periodic noise")


async def vgm_instruments(exp, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
    """A VGM's instruments as Sampler instruments one can play
    (``export_daw._opl_instruments``' shape; one that can't be made is named
    in ``tl["opl_missing"]``): an FM patch and a PSG sound recorded alone by
    libgme — a VGM of its own on the tune's chips, its keys at the levels
    the tune plays them — and a PCM sample (or a voice's notes read from its
    sound) cut from the voice's own render, a note of each key."""
    from soniqboom.api import export_daw
    from soniqboom.api import stream as _s
    from soniqboom.core.daw import exs, logic, patches, vgm
    got = tl["vgm"]
    v, pats, rate, frames = got["vgm"], got["patches"], got["rate"], got["frames"]
    names, notes = tl["inst_labels"], tl["notes"]
    work = exp.work / "vgm-inst"
    await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
    chips = [(off, c.clock) for c in v.chips for off, (n, _k) in vgm.CHIPS.items()
             if n == c.name and not c.second]
    sn = v.chip("SN76489")
    used = sorted({n.inst for ons in notes.ons for n in ons})
    out: "list[tuple[str, Path]]" = []
    missing: "list[str]" = tl.setdefault("opl_missing", [])
    budget = export_daw._GM_SAMPLING_S
    for i in used:
        if stopped():
            break
        name = export_daw._ascii_name(names[i], 60)
        psg = _psg(names[i]) if sn is not None else None
        blob = wav = None
        try:
            if i in got["plans"]:
                part, length = got["plans"][i]           # (``_plan_all``'s, in the timeline)
                if not part.takes or length > budget:
                    missing.append(name)
                    continue
                budget -= length
                if i in pats:
                    song = vgm.fm_sampling(pats[i], part.takes, patches.TAIL, chips=chips,
                                           speed=got["speed"], noise=v.noise)
                else:
                    song = vgm.psg_sampling(sn.clock, psg[0], psg[1], part.takes, patches.TAIL,
                                            chips=chips, speed=got["speed"], noise=v.noise)
                wav = work / f"{i:03d}.wav"
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    await _record(song, length, wav)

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
                                 z.frames, z.lo, z.hi, False) for z in zs])
                blob = await asyncio.to_thread(cut)
            else:
                # (a PCM sample, a voice's notes read from its sound: a note of
                # each key, cut from the voice's own render)
                wav = work / f"{i:03d}.wav"
                blob = await asyncio.to_thread(_cut_notes, tl, i, name, wav)
                tl.setdefault("at_level", []).append(wav)      # (cut from the raised tracks)
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # noqa: BLE001 — the others go on
            log.info("export %s: no instrument for %s (%s)", exp.id, name, e)
            blob = None
        if blob is None:
            if wav is not None:
                await asyncio.to_thread(lambda f=wav: f.unlink(missing_ok=True))
            missing.append(name)
            continue
        inst = work / f"{i:03d}.exs"
        await asyncio.to_thread(inst.write_bytes, blob)
        out += [(f"Sampler Instruments/{name}.exs", inst),
                (f"Sampler Instruments/Samples/{name}.wav", wav)]
    return out


def _psg(label: str) -> "tuple[str, int] | None":
    """An SN76489 sound's label ("Tone", "Tone 2", "Noise", "Periodic
    noise") as ``(sound, tone channel)`` — None for any other."""
    if label in _PSG_SOUNDS:
        return label, 0
    head, _sp, num = label.rpartition(" ")
    if head == "Tone" and num in ("1", "2", "3"):
        return "Tone", int(num) - 1
    return None


async def _record(song: bytes, seconds: float, wav: Path) -> None:
    """``song`` (a VGM) played by libgme, ``seconds`` long, into ``wav``
    (44.1 kHz 16-bit stereo) — from its very first sample: no silence
    skipped, no fade (``gme_voices.VoiceRender``)."""
    from soniqboom.api import voices as _v
    from soniqboom.core import gme_voices

    def run() -> None:
        n = int(seconds * gme_voices.SR) + 1
        r = gme_voices.VoiceRender(song, 0, (1 << 16) - 1, fade_at_ms=(0, 0), lead_in=0)
        try:
            with open(wav, "wb") as fh:
                fh.write(_wav_head(n, gme_voices.SR, 2))
                left = n
                while left > 0:
                    step = min(left, 1 << 16)
                    fh.write(r.read(step))
                    left -= step
        finally:
            r.close()
    await _v._owned(run)


def _wav_head(frames: int, rate: int, channels: int) -> bytes:
    import struct
    n = frames * channels * 2
    return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVE" + b"fmt "
            + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
            + b"data" + struct.pack("<I", n))


_CUT_MAX_S = 4.0                # a note's recording cut from a voice's render: at most this long


def _cut_notes(tl: dict, inst: int, name: str, wav: Path) -> "bytes | None":
    """Instrument ``inst``'s notes as a Sampler instrument: of each key, its
    longest note (to the voice's next note or note-off, at most
    ``_CUT_MAX_S``) cut from the voice's render into ``wav``, a zone each.
    None where every one is silent.  Blocking."""
    import bisect
    from soniqboom.core.daw import exs, logic, patches
    got = tl["vgm"]
    files, index, frames = got["files"], got["index"], got["frames"]
    notes = tl["notes"]
    best: "dict[int, tuple[int, int, int]]" = {}            # key → (frames, start, voice)
    for x, ons in enumerate(notes.ons):
        if x not in index:
            continue
        offs = sorted(notes.offs[x])
        for j, n in enumerate(ons):
            if n.inst != inst:
                continue
            end = ons[j + 1].frame if j + 1 < len(ons) else frames
            o = bisect.bisect_right(offs, n.frame)
            if o < len(offs):
                end = min(end, offs[o])
            span = min(end - n.frame, int(_CUT_MAX_S * files[index[x]].rate))
            key = max(0, min(127, n.note - 1))
            if span > 0 and span > best.get(key, (0, 0, 0))[0]:
                best[key] = (span, n.frame, x)
    if not best:
        return None
    pieces: "list[tuple[int, bytes]]" = []
    fmt = None
    for key in sorted(best):
        span, start, x = best[key]
        f = files[index[x]]
        off, _dl, r, bits, ch, _e = logic._wav_layout(f.path)
        if fmt is None:
            fmt = (r, bits, ch)
        elif fmt != (r, bits, ch):
            continue
        fb = ch * bits // 8
        with open(f.path, "rb") as fh:
            fh.seek(off + start * fb)
            pcm = fh.read(span * fb).rstrip(b"\0")
        pcm = pcm[:len(pcm) - len(pcm) % fb]
        if pcm:
            pieces.append((key, pcm))
    if not pieces or fmt is None:
        return None
    r, bits, ch = fmt
    fb = ch * bits // 8
    import struct
    n = sum(len(p) for _k, p in pieces) // fb
    head = (b"RIFF" + struct.pack("<I", 36 + n * fb) + b"WAVE" + b"fmt "
            + struct.pack("<IHHIIHH", 16, 1, ch, r, r * fb, fb, bits) + b"data" + struct.pack("<I", n * fb))
    zones, at = [], 0
    keys = [kk for kk, _p in pieces]
    with open(wav, "wb") as fh:
        fh.write(head)
        for j, (key, pcm) in enumerate(pieces):
            fh.write(pcm)
            lo = max(0, key - patches.STRETCH) if j == 0 else (keys[j - 1] + key) // 2 + 1
            hi = min(127, key + patches.STRETCH) if j == len(keys) - 1 else (key + keys[j + 1]) // 2
            zones.append(exs.Zone(f"{key:03d}", key, 1, 127, 0, at, len(pcm) // fb, lo, hi, True))
            at += len(pcm) // fb
    smp = exs.Sample(f"{name}.wav", "", len(head), n, r, bits, ch, wav.stat().st_size)
    return exs.build(name, [smp], zones)
