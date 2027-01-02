# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A PlayStation rip whose sound driver plays one of Sony's sequences — a
PSF with a SEQ and a VAB, a PSF2 with ``sq.irx`` playing an SQ with its HD
and BD — for a Logic Pro project: an ``export_deep`` family.

zxtune123 plays the rip (``stream._render_psf``: the console emulated, the
game's own driver running).  It has no voice mutes, so a channel is the rip
again with every other channel silent, played by the same zxtune123 with
the play's command, its length and fade.  Silent by its samples where it
can (``psx.by_samples``: the bank's samples it plays at level 0, the
sequence as it is — the driver does what it does in the mix, its voices
taken and freed alike), else by the sequence (``psx.mute``: its volume 0,
its notes still keyed on — a key-off would change the driver's work in a
tick, and with it where the kept notes start).  A rip whose every channel
muted isn't silent has no tracks.

The notes are the sequence's own (``psx.flatten``: its tempo and loops),
put where the driver plays them: its clock may run a little off the tempo
the sequence names (on two of the four rips measured, up to 0.2 %), and it
starts some 50 ms into the render, so both are measured from the channels'
own sound (``psx.fit_clock``); where they can't be, there are no notes (the
channels whole).  The MIDI tracks are per channel and program, and the instruments
are the rip's own — the VAB's tones, the HD's splits and samples — as
Sampler instruments (``psx.instrument``), one per MIDI track whose program
the bank has.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import zlib
from array import array
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import psx

log = logging.getLogger(__name__)

KEY = "psx"
_EXTS = frozenset({".psf", ".minipsf", ".psf2", ".minipsf2"})
_TIMEOUT_S = 600            # (the play's: ``stream._render_psf``)
_SILENT_PEAK = 2            # every channel muted: no sample past this
_CONFIDENT = 1.5            # ``psx.fit_clock``'s confidence the notes need
_FILE_MAX = 64 << 20

_NOTE_CLOCK = (" The notes are where the driver plays them: its clock, measured from the "
               "channels' sound, {runs}, and it starts {ms:.0f} ms into the render.")
_NOTE_FEW = (" The notes are at the sequence's tempo (too few of them to measure the driver's "
             "clock by: on the rips measured it keeps the tempo or runs up to 0.2 % off it), "
             "starting {ms:.0f} ms into the render, where the channels' sound puts them.")
_SAME_TEMPO = 0.0005
_STEP = 7                   # (``render_all``: every 7th sample of the stems' sum against the mix)
_SUM_MAX_DB = -30.0         # the channels' sum against the mix: no worse than this …
_WORST_MAX_DB = -15.0       # … nor this in its worst second (measured: -48 … -67 dB overall)
_NOTE_SUM = ("The channels, each the rip played with the others silent, add up to the full mix: "
             "what differs is {db:.0f} dB below it (in its worst second {worst:.0f} dB below).")
_NOTE_SAME = ("The channels, each the rip played with the others silent, add up to the full mix "
              "sample for sample.")        # (a clock this close to the tempo: the tempo's)


def _measure(mix: "array", diff: "array", second: int) -> "tuple[float, float]":
    """``(dB, worst second's dB)``: ``diff`` (the channels' sum minus the
    mix) against ``mix``, its mean taken out; the seconds (``second``
    samples) where the mix is under 1 % of its mean energy not judged.
    Blocking."""
    import math
    n = min(len(mix), len(diff))
    dc = sum(diff[:n]) / n if n else 0.0
    e_mix = sum(x * x for x in mix[:n])
    e_diff = sum((d - dc) ** 2 for d in diff[:n])
    if not e_mix:
        return (0.0, 0.0) if e_diff else (-120.0, -120.0)
    worst = -120.0
    floor = e_mix / max(1, n // second) * 0.01
    for i in range(0, n - second + 1, second):
        em = sum(x * x for x in mix[i:i + second])
        if em <= floor:
            continue
        ed = sum((d - dc) ** 2 for d in diff[i:i + second])
        worst = max(worst, 10 * math.log10(ed / em) if ed else -120.0)
    return (10 * math.log10(e_diff / e_mix) if e_diff else -120.0), worst


def claims(track, ext: str) -> bool:
    return ext in _EXTS


def _read_wav(path: Path) -> "tuple[array, int, int] | None":
    """A 16-bit PCM WAV's samples, channels and rate.  Blocking."""
    from soniqboom.core.silence import wav_layout
    info = ex._wav_info(path)
    lay = wav_layout(path)
    if info is None or lay is None:
        return None
    tag, ch, rate, bits, off, frames = info
    if tag != 1 or bits != 16:
        return None
    a = array("h")
    with open(path, "rb") as fh:
        fh.seek(off)
        a.frombytes(fh.read(frames * ch * 2))
    if a.itemsize == 2 and sys.byteorder == "big":
        a.byteswap()
    return a, ch, rate


class _Psx(export_deep.Deep):
    key = KEY
    unit = "channel"
    what = "program"

    def __init__(self, exp, ref, rip: "psx.Rip", chans: "list[int]", binary: str, stage: Path,
                 main: Path, plan: "tuple[float, float]", bank: "psx.Bank | None",
                 files: "dict[str, Path]") -> None:
        self.exp, self.ref, self.rip, self.chans, self.binary = exp, ref, rip, chans, binary
        self.stage, self.main, self.plan, self.bank = stage, main, plan, bank
        self.files = files            # (a part's name → the staged file it was read from)
        self.work = exp.work / KEY
        self.names = [f"Ch{c + 1:02d}" for c in chans]
        self.engine: "list[tuple[str, str]]" = []
        self.onsets: "dict[int, list[float]]" = {}
        self.stems: "dict[int, Path]" = {}   # (``render_all``'s, until ``stem`` takes them)
        self.note = ""
        self.by_samples = bank is not None    # (``psx.by_samples``: off where it doesn't silence)

    def _folder(self, name: str, swaps: "list[tuple[int, bytes]]") -> Path:
        """A folder to play from: the staged rip and its libraries, each
        part ``i`` of ``swaps`` ``[(i, bytes)]`` its file replaced.  Blocking."""
        d = self.work / name
        shutil.rmtree(d, True)
        new: "dict[Path, bytes]" = {}
        for part, data in swaps:
            pname = self.rip.parts[part].name
            new[self.main if pname == "" else self.files[pname]] = data
        for f in self.stage.rglob("*"):
            if not f.is_file():
                continue
            dst = d / f.relative_to(self.stage)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if f in new:
                dst.write_bytes(new[f])
                continue
            try:
                os.link(f, dst)
            except OSError:
                shutil.copyfile(f, dst)
        return d

    async def _render(self, folder: Path, out: Path) -> None:
        """The rip in ``folder`` played as the play plays it (``stream._render_psf``:
        a rip with a fade looped, cut at length + fade and faded) into ``out``."""
        from soniqboom.api import stream as _s
        total, fade = self.plan
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
        loop = ["--loop"] if fade > 0 else []
        cmd = [self.binary, "--silent", *loop, "--wav", f"filename={out}",
               str(folder / self.main.relative_to(self.stage))]
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            if not fade:
                await _s._await_renderer(cmd, out, timeout=_TIMEOUT_S, kind="PSF",
                                         require_audio=False)
                return
            cap = int(round(total * 44100)) * 4
            if await _s._run_zxtune_to_cap(cmd, out, cap, kind="PSF", wall_s=_TIMEOUT_S):
                await asyncio.to_thread(_s._cap_and_fade_wav, out, cap, fade)

    async def _muted(self, keep: "set[int]", name: str, out: Path) -> None:
        swaps = await asyncio.to_thread(psx.muted_part, self.rip, keep, 1,
                                        self.bank if self.by_samples else None)
        folder = await asyncio.to_thread(self._folder, name, swaps)
        try:
            await self._render(folder, out)
        finally:
            await asyncio.to_thread(shutil.rmtree, folder, True)

    async def silent_when_muted(self) -> bool:
        """Is the rip silent with every channel muted (the samples silenced,
        or ``psx.mute``, reach the driver)?"""
        out = self.work / "none.wav"
        try:
            await self._muted(set(), "none", out)
            got = await asyncio.to_thread(_read_wav, out)
        except psx.Bad:                                   # (a channel that can't be muted)
            return False
        finally:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
        if got is None or not got[0]:
            return False
        a = got[0]
        return max(max(a), -min(a)) <= _SILENT_PEAK

    async def render_all(self) -> "tuple[float, float] | None":
        """Every channel alone, rendered (kept for ``stem``) and measured: its
        onsets, and all of them added up against the play's render —
        ``(dB, worst second's dB)`` of the difference (its constant part,
        the emulator's rounding, left out) to the mix, on every ``_STEP``-th
        sample.  None: the render or the mix unreadable."""
        mix = await asyncio.to_thread(_read_wav, self.ref.wav)
        if mix is None:
            return None
        diff = array("d", (-x for x in mix[0][::_STEP]))
        for v, c in enumerate(self.chans):
            out = self.work / f"stem{v:02d}.wav"
            await self._muted({c}, f"v{v:02d}", out)

            def take() -> bool:
                got = _read_wav(out)
                if got is None:
                    return False
                a, ch, rate = got
                lv = psx.levels(a, ch, rate)
                if not lv or max(lv) < 1.0:               # (20·log10(peak + 1): a peak of 0)
                    out.unlink(missing_ok=True)
                    return True
                self.onsets[v] = psx.onsets(lv)
                self.stems[v] = out
                for i, x in enumerate(a[::_STEP][:len(diff)]):
                    diff[i] += x
                return True
            if not await asyncio.to_thread(take):
                return None
        return await asyncio.to_thread(_measure, mix[0][::_STEP], diff, 2 * 44100 // _STEP)

    async def stem(self, v: int, out: Path, report) -> bool:
        f = self.stems.pop(v, None)
        report(1.0)
        if f is None:                                     # (a channel the render doesn't sound)
            return False
        await asyncio.to_thread(shutil.move, str(f), str(out))
        return True

    async def midi_kit(self, rate: int) -> "dict | None":
        """The sequence's notes as MIDI tracks — one per channel and program —
        at the driver's measured clock, a Sampler instrument each from the
        rip's own bank, and the MIDI file."""
        from soniqboom.api import export_daw as daw
        from soniqboom.core.daw import logic, patches
        secs = self.ref.frames / self.ref.rate
        seq = self.rip.seq

        def read():
            flat = psx.flatten(seq, secs * 1.05 + 1)
            voices = []
            for v, c in enumerate(self.chans):
                if v in self.onsets:
                    voices.append((self.onsets[v], [t for t, st, d, _u in flat
                                                    if st >> 4 == 0x9 and st & 0x0F == c and d[1] > 0]))
            scale, lead, conf = psx.fit_clock(voices)
            flat = [e for e in flat if e[0] * scale + lead < secs]
            return flat, scale, lead, conf, psx.too_few(voices)
        flat, scale, lead, conf, few = await asyncio.to_thread(read)
        if conf < _CONFIDENT:
            log.info("export %s: PSX notes not placed (clock fit %.2f): the channels whole",
                     self.exp.id, conf)
            return None
        runs = ("keeps the sequence's tempo" if abs(scale - 1) < _SAME_TEMPO else
                f"runs {abs(scale - 1) * 100:.2f} % {'slower' if scale > 1 else 'faster'} than the "
                "sequence's tempo says")
        self.note = (self.note + (_NOTE_FEW if few else _NOTE_CLOCK).format(runs=runs, ms=lead * 1000)
                     ).strip()
        tracks = psx.midi_tracks(flat, scale, lead)
        found = await asyncio.to_thread(patches.parts, 960, tracks, seconds_per_tick=1.0 / 1920,
                                        general=False)
        for p in found:
            if p.drums:                                   # (a sequence's channel 10 is no drum channel)
                p.drums = False
                p.name = patches._name(p.channel, p.program, False, False)
        if not found:
            return None
        found.sort(key=lambda p: -len(p.notes))
        dropped = max(0, len(found) - logic.MAX_MIDI_TRACKS)
        found = sorted(found[:logic.MAX_MIDI_TRACKS], key=lambda p: (p.channel, p.program))
        out: dict = {"tracks": [], "extra": [], "instruments": 0, "synth": self._synth(),
                     "general": False, "own": True, "tempo": True, "real": True,
                     "from": ("the rip's own sound bank — its " + ("VAB" if self.rip.version == psx.PSF1 else "HD / BD")
                              + " samples, root keys, fine tunes and loops"),
                     "notes": sum(len(p.notes) for p in found), "dropped": dropped}
        out["cuts"] = {v: sorted({n[0] for p in found if p.channel == c for n in p.notes})
                       for v, c in enumerate(self.chans)}
        seen: "set[str]" = set()
        missing: "list[str]" = []
        made = []
        for i, p in enumerate(found):
            name = daw._ascii_name(p.name, daw._INST_NAME)
            n, base = 2, name
            while name.lower() in seen:
                name, n = f"{base[:daw._INST_NAME - len(str(n)) - 1].rstrip()} {n}", n + 1
            seen.add(name.lower())
            out["tracks"].append((name, p.notes))
            made.append((i, p, name))
        inst_dir = self.work / "inst"
        await asyncio.to_thread(inst_dir.mkdir, parents=True, exist_ok=True)

        def build():
            got, none = [], set()
            for i, p, name in made:
                made_p = None
                if self.bank is not None and p.program not in none:
                    try:
                        made_p = psx.instrument(self.bank, p.program, name)
                    except (psx.Bad, ValueError, IndexError) as e:
                        log.info("export %s: no instrument for program %d (%s)", self.exp.id,
                                 p.program, e)
                if made_p is None:
                    none.add(p.program)
                    missing.append(name)
                    continue
                exs_f, wav_f = inst_dir / f"{i:03d}.exs", inst_dir / f"{i:03d}.wav"
                exs_f.write_bytes(made_p[0])
                wav_f.write_bytes(made_p[1])
                got.append((name, exs_f, wav_f))
            return got
        for name, exs_f, wav_f in await asyncio.to_thread(build):
            out["extra"] += [(f"Sampler Instruments/{name}.exs", exs_f),
                             (f"Sampler Instruments/Samples/{name}.wav", wav_f)]
            out["instruments"] += 1
        out["missing"] = missing
        mid = self.work / "song.mid"
        try:
            await asyncio.to_thread(lambda: mid.write_bytes(psx.midi_file(seq, flat, scale, lead)))
        except (OSError, ValueError) as e:                # (the tracks and instruments stay)
            log.info("export %s: no MIDI file (%s)", self.exp.id, e)
        else:
            out["extra"].append((f"{self.exp.base}.mid", mid))
        log.info("export %s: PSX %d MIDI tracks, %d instruments (%d without), clock %.5f + %.1f ms "
                 "(fit %.1f)", self.exp.id, len(found), out["instruments"], len(missing), scale,
                 lead * 1000, conf)
        return out

    def _synth(self) -> str:
        return ("PlayStation's sound chip" if self.rip.version == psx.PSF1
                else "PlayStation 2's sound chip")

    async def close(self) -> None:
        """The staged rip goes; the instruments and the MIDI file under
        ``exp.work`` stay the ZIP's until the export goes."""
        await asyncio.to_thread(shutil.rmtree, self.stage, True)


def _stage(exp, work: Path, src: Path) -> "Path | None":
    from soniqboom.api import deep_uade
    return deep_uade._stage(exp, work, src)


def _reader(folder: Path, files: "dict[str, Path]"):
    """``read(name)`` of a library beside the rip: its path as the tag gives
    it, its name in any case (``stream._psf_lib_present``); each found is
    noted in ``files``."""
    def read(name: str) -> "bytes | None":
        rel = name.replace("\\", "/").strip("/")
        if any(p in ("", ".", "..") for p in rel.split("/")) or ":" in rel:
            return None                                  # (a library outside the rip's folder)
        sub, _, base = rel.rpartition("/")
        for where in ((folder / sub) if sub else folder, folder):
            try:
                for n in os.listdir(where):
                    if n.lower() == base.lower():
                        f = where / n
                        if f.stat().st_size > _FILE_MAX:
                            return None
                        files[name] = f
                        return f.read_bytes()
            except OSError:
                pass
        return None
    return read


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary or int(getattr(exp, "idx", 0) or 0):
        return None                                      # (a rip is one tune)
    if (ref.tag, ref.channels, ref.rate, ref.bits) != (1, 2, 44100, 16):
        return None                                      # (not zxtune123's render)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, parents=True, exist_ok=True)
    d = None
    try:
        d = await _prepare(exp, ref, src, binary, work)
        return d
    finally:
        if d is None:
            await asyncio.to_thread(shutil.rmtree, work, True)


async def _prepare(exp, ref, src: Path, binary: str, work: Path) -> "_Psx | None":
    from soniqboom.api import stream as _s
    main = await asyncio.to_thread(_stage, exp, work, src)
    if main is None:
        return None
    main, stage = Path(main), work / "src"            # (deep_uade's staging folder)
    files: "dict[str, Path]" = {}

    def read():
        if main.stat().st_size > _FILE_MAX:
            return None
        rip = psx.open_rip(main.read_bytes(), _reader(main.parent, files))
        return rip, psx.rip_bank(rip), _s._psf_render_plan(main)
    try:
        got = await asyncio.to_thread(read)
    except (psx.Bad, ValueError, IndexError, KeyError, OSError, zlib.error) as e:
        log.info("export %s: no PSX channels (%s)", exp.id, e)
        return None
    if got is None:
        return None
    rip, bank, plan = got
    chans = rip.seq.channels()
    if not chans:
        return None
    d = _Psx(exp, ref, rip, chans, binary, stage, main, plan, bank, files)

    def leaky() -> bool:
        got = [c for c in chans if psx.leaks(rip, {c}, d.bank if d.by_samples else None)]
        if got:
            log.info("export %s: PSX channels %s can't be heard alone (one that can't be muted)",
                     exp.id, got)
        return bool(got)
    if leaky():
        return None
    silent = await d.silent_when_muted()
    if not silent and d.by_samples:
        # (a sample the bank read isn't what sounds: no instruments from it either)
        d.by_samples, d.bank = False, None
        log.info("export %s: PSX channels by their samples aren't silent — by the sequence", exp.id)
        if leaky():
            return None
        silent = await d.silent_when_muted()
    if not silent:
        log.info("export %s: the rip isn't silent with its channels muted — no channels", exp.id)
        return None
    got = await d.render_all()
    if got is None or got[0] > _SUM_MAX_DB or got[1] > _WORST_MAX_DB:
        log.info("export %s: the PSX channels don't add up to the mix (%s) — no channels", exp.id, got)
        await d.close()
        return None
    d.note = _NOTE_SAME if got[0] <= -120 else _NOTE_SUM.format(db=-got[0], worst=-got[1])
    v, _lib = await ex._tool_version("zxtune123", binary)
    fmt = ("SEQ sequence + VAB bank" if rip.version == psx.PSF1 else "SQ sequence + HD / BD bank")
    mixed = d.by_samples and any(set(chans) - {c} - psx.by_samples(rip, bank, {c})[0] for c in chans)
    how = ("the other channels' samples silenced" if d.by_samples and not mixed else
           "the other channels' samples silenced (a channel sounding a sample of the one kept: "
           "its volume 0)" if d.by_samples else "the other channels' volume 0")
    d.engine = [("Tracks engine", ex._named("zxtune123", v)
                 + f" — the rip played once per channel, {how}"),
                ("Sequence", f"{fmt} (Sony's sound library), "
                 f"{len(chans)} channel{'s' if len(chans) != 1 else ''}")]
    return d
