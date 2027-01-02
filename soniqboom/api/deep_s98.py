# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An S98 register log (PC-98, X68000, MSX … FM and PSG music) for a Logic
Pro project: an ``export_deep`` family.

zxtune123 plays an S98 file as the register writes it holds (libvgm's chip
emulators), once through.  It has no voice mutes, so a voice is the log
rewritten with every other voice's key-ons cleared (``core/daw/s98.mute``)
and played by the same zxtune123, with the same command as the play
(``stream._render_psf``): the waits are untouched, so every voice starts
where the mix does and lasts as long, and the voices add up to the mix.  The
notes are read from the same writes (``s98.notes``).

The instruments (``instruments``): each one the notes use, played alone by
the same zxtune123 from a log of its own (``s98.sampling``) on a chip of the
tune's type and clock — key by key, at the velocities the tune plays them,
with the registers a note of the tune at that key and velocity had and the
writes the tune's driver made while it sounded.  Only when every instrument
has such a recipe is the Instruments project the tune's own instruments
(``tl["fm"]``); else the recordings of each voice, as for a SID tune.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import s98

log = logging.getLogger(__name__)

KEY = "s98"
_TIMEOUT_S = 600            # (the play's: ``stream._render_psf``)


def claims(track, ext: str) -> bool:
    return ext == ".s98"


class _S98(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "voice"
    what = "instrument"
    note = ""

    def __init__(self, exp, ref, s: "s98.Log", voices: "list[s98.Voice]", binary: str) -> None:
        self.exp, self.ref, self.log, self.voices, self.binary = exp, ref, s, voices, binary
        self.work = exp.work / KEY
        self.names = [v.name for v in voices]
        self.engine: "list[tuple[str, str]]" = []
        self.fm = "the chip"           # (who plays its instruments: "the YM2608")

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.api import stream as _s
        from soniqboom.core.silence import wav_audible
        src = self.work / f"v{v:02d}.s98"
        await asyncio.to_thread(lambda: src.write_bytes(s98.mute(self.log, self.voices[v])))
        try:
            # (zxtune123 won't write over a file: none is there)
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            cmd = [self.binary, "--silent", "--wav", f"filename={out}", str(src)]
            report(0.1)
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                await _s._await_renderer(cmd, out, timeout=_TIMEOUT_S, kind="S98",
                                         require_audio=False)
        finally:
            await asyncio.to_thread(lambda: src.unlink(missing_ok=True))
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            # (a voice keyed on that makes no sound: an OPL3 four-operator voice's second half)
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        pats: "dict[int, s98.FmPatch]" = {}
        notes, labels = await asyncio.to_thread(
            lambda: s98.notes(self.log, self.voices, rate=rate, frames=frames, patches=pats))
        if not any(notes.ons):
            return None
        tl = {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
              "channel_names": [], "inst_labels": labels, "vol_max": 127,
              # (for ``instruments``)
              "s98": {"patches": pats, "rate": rate, "frames": frames}}
        used = {n.inst for ons in notes.ons for n in ons}
        lost = sorted(labels[i] for i in used if i not in pats)
        if lost:
            # (the SID-style recordings, a note's velocity picking one)
            log.info("export %s: S98 instruments not recorded alone: %s", self.exp.id, ", ".join(lost))
        elif await asyncio.to_thread(lambda: fits([s98.plan(notes, rate, i, frames, labels[i], pats[i].drums)
                                                   for i in used])):
            tl["fm"] = self.fm             # (the tune's own instruments, played from its real notes)
        return tl

    SAMPLING_SUFFIX = ".s98"

    def sampling(self, p, takes, tail: float) -> bytes:
        """The file an instrument is recorded from (``s98.sampling``: a log
        of its own on a chip of the tune's type and clock)."""
        return s98.sampling(p, takes, tail)

    async def instruments(self, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
        """The tune's instruments as Sampler instruments one can play —
        ``export_daw._opl_instruments``' shape: each recorded alone, its keys
        at the velocities the tune plays them, by zxtune123 from a log of its
        own (``s98.sampling``: FM patches, SSG / PSG / DCSG sounds, rhythm
        drums, ADPCM-B samples, OPLL and OPL instruments) on a chip of the
        tune's type and clock.  ``tl``: what ``timeline`` gave."""
        from soniqboom.api import export_daw
        from soniqboom.api import stream as _s
        from soniqboom.core.daw import exs, logic, patches
        got = tl.get("s98") or {}
        pats, rate, frames = got.get("patches") or {}, got.get("rate"), got.get("frames")
        names, notes = tl["inst_labels"], tl["notes"]
        work = self.work / "inst"
        await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
        used = sorted({n.inst for ons in notes.ons for n in ons})
        out: "list[tuple[str, Path]]" = []
        missing: "list[str]" = tl.setdefault("opl_missing", [])
        budget = export_daw._GM_SAMPLING_S
        for n_done, i in enumerate(used):
            if stopped():
                break
            if callable(self.progress):
                self.progress(n_done / len(used))
            name = export_daw._ascii_name(names[i], 60)
            rec = pats.get(i)
            if rec is None:
                missing.append(name)
                continue
            part = s98.plan(notes, rate, i, frames, name, rec.drums)
            length = part.takes[-1][2] + part.takes[-1][3] + patches.TAIL if part.takes else 0.0
            if not part.takes or length > budget:
                missing.append(name)
                continue
            budget -= length
            src, wav = work / f"{i:03d}{self.SAMPLING_SUFFIX}", work / f"{i:03d}.wav"
            blob = None
            try:
                await asyncio.to_thread(
                    lambda p=rec, t=part.takes: src.write_bytes(self.sampling(p, t, patches.TAIL)))
                await asyncio.to_thread(lambda: wav.unlink(missing_ok=True))
                cmd = [self.binary, "--silent", "--wav", f"filename={wav}", str(src)]
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    await _s._await_renderer(cmd, wav, timeout=_TIMEOUT_S, kind="Instrument",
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
            except Exception as e:                      # noqa: BLE001 — the others go on
                log.info("export %s: no instrument for %s (%s)", self.exp.id, name, e)
            finally:
                await asyncio.to_thread(lambda f=src: f.unlink(missing_ok=True))
            if blob is None:
                await asyncio.to_thread(lambda f=wav: f.unlink(missing_ok=True))
                missing.append(name)
                continue
            inst = work / f"{i:03d}.exs"
            await asyncio.to_thread(inst.write_bytes, blob)
            out += [(f"Sampler Instruments/{name}.exs", inst),
                    (f"Sampler Instruments/Samples/{name}.wav", wav)]
        return out


def fits(parts: "list") -> bool:
    """Do the recordings of ``parts`` (``patches.Part``: their takes) fit in
    the export's time for them (``export_daw._GM_SAMPLING_S``)?  Else some
    MIDI track would be left without its instrument."""
    from soniqboom.api import export_daw
    from soniqboom.core.daw import patches
    total = sum(p.takes[-1][2] + p.takes[-1][3] + patches.TAIL for p in parts if p.takes)
    if total > export_daw._GM_SAMPLING_S:
        log.info("instruments of %.0f s: past the export's %d s for them", total,
                 export_daw._GM_SAMPLING_S)
        return False
    return True


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    binary = _s._find_renderer(_s.settings.zxtune123_path, "zxtune123")
    if not binary or exp.idx:
        return None                                     # (an S98 file is one tune)

    def read() -> "tuple[s98.Log, list[s98.Voice]] | None":
        if src.stat().st_size > _md._ZXTUNE_FILE_MAX:
            return None
        s = s98.read(src.read_bytes())
        if not s.supported or not all(d.kind in s98.MASKED for d in s.devices):
            return None                                 # (a chip whose voices aren't told apart here)
        return s, s98.heard(s)
    got = await asyncio.to_thread(read)
    if got is None or not got[1]:
        return None
    s, voices = got
    work = exp.work / KEY
    await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
    d = _S98(exp, ref, s, voices, binary)
    shared = {v.dev for v in voices if v.kind == "rhythm"
              and s.devices[v.dev].kind in (s98.OPLL, s98.OPL, s98.OPL2, s98.OPL3)}
    if any(v.dev in shared and v.kind == "fm" and 6 <= v.index <= 8 for v in voices):
        # (measured on logs written for it: the drums' noise and phases differ, the level not)
        d.note = ("The rhythm drums share the operators of FM channels 7-9, which this tune "
                  "also plays notes on: the Rhythm track and those channels' tracks don't add "
                  "up to the full mix sample for sample.")
    if await asyncio.to_thread(s98.opm_csm, s):
        d.note = ("This tune uses the YM2151's CSM mode, which sounds all eight FM channels at "
                  "once: that sound is in each of their tracks, so they don't add up to the "
                  "full mix.")
    v, _lib = await ex._tool_version("zxtune123", binary)
    count: "dict[str, int]" = {}
    for dev in s.devices:
        count[dev.chip] = count.get(dev.chip, 0) + 1
    chips = ", ".join(f"{n} × {c}" if n > 1 else c for c, n in count.items())
    d.engine = [("Tracks engine", ex._named("zxtune123", v)
                 + " — the S98 log played once per voice, the other voices' key-ons cleared"),
                ("Chips", chips)]
    # (About these files: "each alone as the YM2608 plays it" — "as its chip (YM2608 or YM2149)")
    d.fm = f"the {next(iter(count))}" if len(count) == 1 else f"its chip ({' or '.join(count)})"
    return d
