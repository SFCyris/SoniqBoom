# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Nintendo DS rip — 2SF (the game's own code, run by vio2sf) or NCSF (the
sound library alone, played by an SSEQ player) — for a Logic Pro project: an
``export_deep`` family.

zxtune123 plays both (``stream._render_psf``).  The rip holds the DS's sound
library (SDAT: ``core/daw/sdat.py``): the sequence that plays is found —
an NCSF names it, a mini2SF usually sets it as a value of its own; either is
checked by a render of the rip with every note of that sequence silenced,
which must be silent (else the sequences are tried in halves) — and its
tracks are the voices.  A voice is the rip rewritten so that the others are
silent, played by the same zxtune123 with the play's command (its length,
its loop and fade), so the voices start where the mix does and add up to it:

* NCSF: the other tracks' notes get velocity 0 — a track a voice (tracks
  that share notes: one).
* 2SF: the DS's processors are emulated, and a note silenced that way moves
  the notes played after it by a scanline (2-3 samples), so the voices
  wouldn't add up; the other voices' SAMPLES are silenced instead (their
  PCM zeroed, the headers kept), which the game's sound driver never sees.
  Tracks that play the same sample are one voice; a tune that plays a PSG
  wave or noise (no sample to silence) has the mix alone.  A render with
  every voice's samples silenced must be silent.

The notes are the sequence played here as the DS's driver plays it
(``sdat.play``), placed on the render by where its sound rises
(``sdat.onset_offset``); the instruments are the bank's own (SBNK + SWAR):
every sample of a program at its root key with its loop.
"""
from __future__ import annotations

import array
import asyncio
import logging
import os
import shutil
import struct
import sys
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import sdat

log = logging.getLogger(__name__)

KEY = "nds"
_EXTS = {".2sf", ".mini2sf", ".ncsf", ".minincsf"}
_TIMEOUT_S = 600                # (the play's: ``stream._render_psf``)
_FILE_MAX = 64 << 20            # a rip or library past this isn't read
_SILENT_PEAK = 2                # a render no sample of which is past this is silent
_CHECKS = 12                    # renders that may look for the sequence that plays
_ENV_S = 60.0                   # seconds of the mix the notes are placed by
_PLACE_NOTES = 400
_PLAYED_BY = "the game's own sound bank (its samples, root keys and loops)"


def claims(track, ext: str) -> bool:
    return ext in _EXTS


def _reader(folder: Path):
    """``read(name)`` for ``sdat.load``: a file of ``folder`` by its name (or
    a path below it), its case ignored."""
    root = folder.resolve()
    names: "dict[str, Path]" = {}

    def read(name: str) -> "bytes | None":
        rel = Path(name.replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            return None
        cand = folder / rel
        if not cand.is_file():
            low = rel.name.lower()
            cand = next((q for q in cand.parent.iterdir() if q.name.lower() == low), None) \
                if cand.parent.is_dir() else None
        if cand is None or root not in cand.resolve().parents or cand.stat().st_size > _FILE_MAX:
            return None
        names[name] = cand
        return cand.read_bytes()
    read.names = names
    return read


def _peak(path: Path) -> "tuple[int, int]":
    """``(the largest sample, frames)`` of a 16-bit WAV (-1, 0: not one).
    Blocking."""
    info = ex._wav_info(path)
    if info is None or info[0] != 1 or info[3] != 16:
        return -1, 0
    peak = 0
    with open(path, "rb") as fh:
        fh.seek(info[4])
        left = info[5] * info[1] * 2
        while left > 0:
            raw = fh.read(min(left, 1 << 20))
            if not raw:
                break
            left -= len(raw)
            a = array.array("h", raw[:len(raw) // 2 * 2])
            if sys.byteorder == "big":
                a.byteswap()
            if a:
                peak = max(peak, max(a), -min(a))
    return peak, info[5]


def _envelope(ref, seconds: float) -> "list[float]":
    """The mix's level per millisecond (mean |sample| of both sides) for its
    first ``seconds``.  Blocking."""
    frames = min(ref.frames, int(seconds * ref.rate))
    with open(ref.wav, "rb") as fh:
        fh.seek(ref.offset)
        raw = fh.read(frames * ref.channels * 2)
    a = array.array("h", raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    out: "list[float]" = []
    ch = ref.channels
    for k in range(frames * 1000 // ref.rate):
        i, j = k * ref.rate // 1000 * ch, (k + 1) * ref.rate // 1000 * ch
        out.append(sum(map(abs, a[i:j])) / max(1, j - i))
    return out


class _Nds(export_deep.Deep):
    key = KEY
    unit = "voice"
    what = "instrument"

    def __init__(self, exp, ref, work: Path, img: "sdat.Image", sd: "sdat.Sdat", seq: "sdat.Seq",
                 pl: "sdat.Play", voices: "list[tuple[int, ...]]", changes: "list[dict[int, int]]",
                 binary: str, main_rel: Path, names: "dict[str, Path]", plan) -> None:
        self.exp, self.ref, self.work, self.img, self.sd, self.seq = exp, ref, work, img, sd, seq
        self.pl, self.voices, self.changes, self.binary = pl, voices, changes, binary
        self.main_rel, self.files, self.plan = main_rel, names, plan
        self.names = [sdat.voice_name(t) for t in voices]
        self.engine: "list[tuple[str, str]]" = []
        self.bank = sd.banks.get(seq.info.bank)
        self.progs: "dict[int, sdat.Program]" = {}
        self.made: "dict[int, tuple]" = {}            # program → sdat.instrument()

    async def _render(self, main: Path, out: Path) -> None:
        await _render(self.binary, main, out, self.plan)

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.core.silence import wav_audible
        vdir = self.work / f"v{v:02d}"
        report(0.05)
        await asyncio.to_thread(_tree, self, vdir, self.changes[v])
        try:
            await self._render(vdir / self.main_rel, out)
        finally:
            await asyncio.to_thread(shutil.rmtree, vdir, True)
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes, timeline
        if self.pl.random:
            return None                       # (notes whose times a random value moved)
        env = await asyncio.to_thread(_envelope, self.ref, _ENV_S)
        evs = sorted(self.pl.notes, key=lambda e: e.frame)
        times = [e.frame * sdat.FRAME_S for e in evs[:_PLACE_NOTES]]
        loud = next((i for i, x in enumerate(env) if x > 4), None)
        if loud is None or not times:
            return None
        coarse = loud * 0.001 - times[0]
        t0, score = await asyncio.to_thread(sdat.onset_offset, env, times,
                                            max(0.0, coarse - 0.08), coarse + 0.01)
        log.info("export %s: DS notes placed %.3f s into the render (rise score %.2f)",
                 self.exp.id, t0, score)
        by_track = {t: i for i, ts in enumerate(self.voices) for t in ts}
        progs = sorted(self.pl.programs)
        idx = {p: i for i, p in enumerate(progs)}
        ons: "list[list]" = [[] for _ in self.voices]
        offs: "list[list[int]]" = [[] for _ in self.voices]
        for e in evs:
            v = by_track.get(e.track)
            if v is None:
                continue
            f = round((e.frame * sdat.FRAME_S + t0) * rate)
            if f >= frames:
                continue
            ons[v].append(timeline.Note(f, e.key + 1, idx[e.program], e.vel))
            if e.end >= 0:
                offs[v].append(min(frames, round((e.end * sdat.FRAME_S + t0) * rate)))
        notes = timeline.Notes(len(self.voices), ons, [sorted(o) for o in offs])
        if not any(ons):
            return None
        labels = [sdat.program_label(p, self.progs[p]) if p in self.progs else f"{p:03d} Program"
                  for p in progs]
        tl = {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
              "channel_names": [], "inst_labels": labels, "vol_max": 127,
              "nds": {"programs": progs}}
        missing = await asyncio.to_thread(self._instruments_ready, progs)
        if not missing:
            # (every instrument the notes use is the bank's own, read whole)
            tones = any(nd.kind != sdat.PCM for p in progs for _lo, _hi, nd in self.progs[p].zones)
            tl["fm"] = _PLAYED_BY + ("; its PSG tones' and noise's made from their settings "
                                     "(a square of the note's duty, a noise), without the "
                                     "bank's envelope" if tones else "")
            tl["own_samples"] = True
            if tones:
                tl["made"] = "its PSG tones' and noise's"
        else:
            log.info("export %s: DS programs without an instrument: %s", self.exp.id, missing)
        return tl

    def _instruments_ready(self, progs: "list[int]") -> "list[int]":
        """Read every program's samples (kept for ``instruments``); the
        programs that can't be.  Blocking."""
        bad = []
        for p in progs:
            prog = self.progs.get(p)
            if prog is None or self.bank is None:
                bad.append(p)
                continue
            try:
                self.made[p] = sdat.instrument(self.img.data, self.sd, self.bank, prog)
            except (ValueError, KeyError, IndexError, struct.error):
                bad.append(p)
        return bad

    async def instruments(self, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
        """The bank's own programs as Sampler instruments: every sample a
        program plays, at its root key, over its keys, with its loop."""
        from soniqboom.api import export_daw
        progs = (tl.get("nds") or {}).get("programs") or []
        labels = tl["inst_labels"]
        used = sorted({n.inst for ons in tl["notes"].ons for n in ons})
        work = self.work / "inst"
        await asyncio.to_thread(work.mkdir, exist_ok=True)
        out: "list[tuple[str, Path]]" = []
        missing: "list[str]" = tl.setdefault("opl_missing", [])
        for i in used:
            if stopped():
                break
            name = export_daw._ascii_name(labels[i], 60)
            got = self.made.get(progs[i]) if i < len(progs) else None
            if got is None:
                missing.append(name)
                continue
            rate, pcm, zones = got
            wav, inst = work / f"{i:03d}.wav", work / f"{i:03d}.exs"

            def write(rate=rate, pcm=pcm, zones=zones, wav=wav, inst=inst, name=name) -> None:
                blob = sdat.wav_bytes(rate, pcm)
                wav.write_bytes(blob)
                inst.write_bytes(sdat.exs_bytes(name, f"{name}.wav", rate, len(pcm), len(blob), zones))
            await asyncio.to_thread(write)
            out += [(f"Sampler Instruments/{name}.exs", inst),
                    (f"Sampler Instruments/Samples/{name}.wav", wav)]
        return out

    async def close(self) -> None:
        # (the staged rip goes; the instruments under ``work/inst`` are the
        # ZIP's, and go with the export)
        await asyncio.to_thread(shutil.rmtree, self.work / "src", True)


def _tree(d: _Nds, vdir: Path, changes: "dict[int, int]") -> None:
    """The rip's folder for one voice: the staged files linked, those the
    change rewrites written anew.  Blocking."""
    src = d.work / "src"
    shutil.rmtree(vdir, ignore_errors=True)

    def link(a, b):
        try:
            os.link(a, b)
        except OSError:
            shutil.copyfile(a, b)
    shutil.copytree(src, vdir, copy_function=link)
    for name, blob in sdat.patch_files(d.img, changes).items():
        dst = vdir / d.files[name].relative_to(src)
        dst.unlink()                                   # (a link: never written through)
        dst.write_bytes(blob)


async def _render(binary: str, main: Path, out: Path, plan) -> None:
    """``main`` rendered by zxtune123 into ``out`` as the play renders it
    (``stream._render_psf``: a rip with a fade loops, is cut at length +
    fade and faded out here)."""
    from soniqboom.api import stream as _s
    total, fade = plan
    await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
    cmd = [binary, "--silent", *(["--loop"] if fade > 0 else []), "--wav", f"filename={out}",
           str(main)]
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        if fade > 0:
            cap = int(round(total * 44100)) * 4
            if await _s._run_zxtune_to_cap(cmd, out, cap, kind="DS", wall_s=_TIMEOUT_S, slot=False):
                await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, fade)
        else:
            await _s._await_renderer(cmd, out, timeout=_TIMEOUT_S, kind="DS", require_audio=False)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary or int(exp.idx or 0) != 0:
        return None                                    # (a rip is one tune)
    if (ref.tag, ref.channels, ref.rate, ref.bits) != (1, 2, 44100, 16):
        return None
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    d = None
    try:
        d = await _prepare(exp, ref, src, binary, work)
        return d
    finally:
        if d is None:
            await asyncio.to_thread(shutil.rmtree, work, True)


async def _silent(d: "_Probe", changes: "dict[int, int]", name: str) -> bool:
    """Is the rip with ``changes`` silent (and rendered: at least half the
    mix's length)?  One render."""
    vdir, out = d.work / name, d.work / f"{name}.wav"
    await asyncio.to_thread(_tree, d, vdir, changes)
    try:
        await _render(d.binary, vdir / d.main_rel, out, d.plan)
        peak, frames = await asyncio.to_thread(_peak, out)
        return 0 <= peak <= _SILENT_PEAK and frames * 2 >= d.frames
    finally:
        await asyncio.to_thread(shutil.rmtree, vdir, True)
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))


class _Probe:
    """What ``_tree`` and ``_silent`` need, before the voices are known."""

    def __init__(self, work, img, binary, main_rel, files, plan, frames: int) -> None:
        self.work, self.img, self.binary = work, img, binary
        self.main_rel, self.files, self.plan = main_rel, files, plan
        self.frames = frames                           # (the mix's)


async def _which(probe: _Probe, cands: "list[tuple[sdat.Sdat, sdat.Seq, set[int]]]", hint
                 ) -> "tuple[sdat.Sdat, sdat.Seq, set[int]] | None":
    """The sequence the rip plays: the one whose notes silenced make it
    silent — the one it names first, then by halves."""
    left = _CHECKS
    first = [c for c in cands if c[1].info.id == hint]
    for c in first[:2]:
        left -= 1
        if await _silent(probe, sdat.mute(c[2]), "probe"):
            return c
    rest = [c for c in cands if c not in first[:2]]
    if not rest:
        return None
    left -= 1
    if not await _silent(probe, sdat.mute(set().union(*[c[2] for c in rest])), "probe"):
        return None                                    # (its sound isn't these sequences' alone)
    while len(rest) > 1 and left > 0:
        half = rest[:len(rest) // 2]
        left -= 1
        rest = half if await _silent(probe, sdat.mute(set().union(*[c[2] for c in half])),
                                     "probe") else rest[len(rest) // 2:]
    if len(rest) == 1 and left > 0 and await _silent(probe, sdat.mute(rest[0][2]), "probe"):
        return rest[0]
    return None


async def _prepare(exp, ref, src: Path, binary: str, work: Path) -> "_Nds | None":
    from soniqboom.api import deep_uade
    from soniqboom.api import stream as _s
    main = await asyncio.to_thread(deep_uade._stage, exp, work, src)
    if main is None:
        return None
    root = work / "src"
    read = _reader(main.parent)

    def load():
        try:
            img = sdat.load(main.name, read)
        except ValueError as e:
            log.info("export %s: DS rip not read (%s)", exp.id, e)
            return None
        cands = []
        for sd in sdat.find_sdats(img.data):
            for info in sd.seqs.values():
                try:
                    seq = sdat.read_seq(img.data, info)
                    notes = set().union(*sdat.track_notes(img.data, seq).values())
                except (sdat.BadSeq, IndexError, struct.error):
                    continue
                if notes:
                    cands.append((sd, seq, notes))
        return img, cands
    got = await asyncio.to_thread(load)
    if got is None or not got[1]:
        return None
    img, cands = got
    plan = await asyncio.to_thread(_s._psf_render_plan, main)
    files = {n: p for n, p in read.names.items()}
    probe = _Probe(work, img, binary, main.relative_to(root), files, plan, ref.frames)
    found = await _which(probe, cands, img.hint)
    if found is None:
        log.info("export %s: no DS sequence found that the rip plays alone", exp.id)
        return None
    sd, seq, _notes = found
    max_frames = int((ref.frames / ref.rate + 1.0) / sdat.FRAME_S) + 1
    try:
        pl = await asyncio.to_thread(sdat.play, img.data, seq, max_frames=max_frames)
    except (sdat.BadSeq, IndexError, struct.error) as e:
        log.info("export %s: DS sequence not played here (%s)", exp.id, e)
        return None
    bank = sd.banks.get(seq.info.bank)
    progs: "dict[int, sdat.Program]" = {}
    if bank is not None:
        try:
            progs = await asyncio.to_thread(sdat.read_bank, img.data, bank)
        except (ValueError, IndexError, struct.error):
            progs = {}
    if img.version == sdat.VNCSF:
        groups = await asyncio.to_thread(sdat.voices, img.data, seq)
        allv = set().union(*[u for _t, u in groups]) if groups else set()
        voices = [t for t, _u in groups]
        changes = [sdat.mute(allv - u) for _t, u in groups]
        how = "the other tracks' notes silenced"
    else:
        if bank is None:
            return None
        groups, bad = await asyncio.to_thread(sdat.sample_voices, img.data, seq, pl, bank, progs)
        if bad or not groups:
            log.info("export %s: DS programs %s can't be silenced by their samples", exp.id, bad)
            return None
        alls = set().union(*[u for _t, u in groups])
        try:
            zero = await asyncio.to_thread(sdat.zero, img.data, sd, alls)
            changes = [await asyncio.to_thread(sdat.zero, img.data, sd, alls - u) for _t, u in groups]
        except (ValueError, IndexError, struct.error) as e:
            log.info("export %s: DS samples not silenced (%s)", exp.id, e)
            return None
        if not await _silent(probe, zero, "probe"):
            log.info("export %s: the 2SF isn't silent with every voice's samples silenced", exp.id)
            return None
        voices = [t for t, _u in groups]
        how = "the other voices' samples silenced"
    if not voices or len(voices) > sdat.MAX_TRACKS:
        return None
    d = _Nds(exp, ref, work, img, sd, seq, pl, voices, changes, binary, main.relative_to(root),
             files, plan)
    d.progs = progs
    zv, _zl = await ex._tool_version("zxtune123", binary)
    name = seq.info.name or f"sequence {seq.info.id}"
    d.engine = [("Tracks engine", ex._named("zxtune123", zv)
                 + f" — the rip played once per voice, {how}"),
                ("Notes", f"the sound library's sequence {name}, played as the DS's sound driver "
                          "plays it")]
    merged = [t for t in voices if len(t) > 1]
    if img.version == sdat.V2SF:
        d.note = ("On a 2SF the DS's processors are emulated: a voice is the rip played with "
                  "the other voices' samples silenced, so the tracks add up to the full mix "
                  "but where it, or a voice alone, is louder than 16 bits."
                  + (" Tracks of the sequence that play the same sample are one voice."
                     if merged else ""))
    else:
        d.note = ("The tracks add up to the full mix but where it is louder than 16 bits."
                  + (" Tracks of the sequence that share notes are one voice." if merged else ""))
    if pl.random:
        d.note += (" This sequence draws random values that move its notes or change them: "
                   "they aren't known here, so it has no notes (the tracks are whole).")
    log.info("export %s: DS %s, sequence %s (%s), %d voices (%s), %d notes, programs %s", exp.id,
             "2SF" if img.version == sdat.V2SF else "NCSF", seq.info.id, seq.info.name,
             len(voices), ", ".join(d.names), len(pl.notes), sorted(pl.programs))
    return d
