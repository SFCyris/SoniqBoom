# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A FamiTracker or DefleMask module (played by Furnace's headless player)
for a Logic Pro project: an ``export_deep`` family.

The render that plays is ``furnace -output OUT.wav -loops 1 [-subsong N]``
(``stream._render_famitracker``).  The channels are the same command with
``-outmode perchan``: Furnace plays the song once per channel with the
other channels muted, each file as long as the mix — one run for every
channel, made in ``prepare`` (a run that fails there leaves the project of
the mix).  The same run writes, with ``-view commands``, every command its
playback sends the chips at the tick it sends it
(``core/daw/furnacetext.py``); the first pass's NOTE_ONs are the channels'
notes, at their ticks — the module's own speeds, grooves, jumps, loops and
note delays as the player made them — each at the octave the channel's
file plays it in.  The module's text export (``-txtout``) names the chips
(and so the channels), the instruments and each subsong's tick rate.

A channel's file is at its level in the mix.  On the NES, where one channel
plays alone it is the mix to the sample; where several play, the 2A03's
non-linear mixer makes their sum louder than the mix, and a DPCM level set
by an effect lowers the triangle and noise in the mix but not in their
files.  On the other chips measured (Game Boy, Genesis) the channels add up
to the mix's level, their waveforms' phase a little apart from it.  ``note``
says which, and by how much.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import furnacetext

log = logging.getLogger(__name__)

KEY = "furnace"
_ROUTES = (".famitracker", ".deflemask")        # (``stream._FAMI_ROUTE`` / ``_DEFLE_ROUTE``)
_TEXT_TIMEOUT_S = 120

_NOTE_NES = (
    "Each channel is Furnace's own render of the tune with the other channels muted, at its "
    "level in the mix. The NES sound chip mixes its channels non-linearly, so where several "
    "play at once the channels added together are louder than the full mix (0.2 to 3.4 dB "
    "over a whole tune on the tunes measured).")
_NOTE_DMC = (
    " This tune sets the DPCM channel's level (up to {level} of 127), which on the NES makes "
    "the triangle and noise quieter: their tracks, made with the DPCM channel muted, are "
    "louder than in the mix, by up to about {db:.0f} dB.")
_NOTE_OTHER = (
    "Each channel is Furnace's own render of the tune with the other channels muted, with its "
    "notes where they are in the full mix; added together they are as loud as the mix, but a "
    "channel's waveform can sit a little apart from its part of the mix, so they don't cancel "
    "against it sample for sample (the difference was 6 to 19 dB below the mix on the tunes "
    "measured).")
_NOTE_UNTIMED = (" This subsong changes its tick rate as it plays: its channels are whole "
                 "tracks, without notes.")
DMC_NOTE_LEVEL = 16             # (a DPCM level from which the note says so: about 1 dB)


def claims(track, ext: str) -> bool:
    return ext in _ROUTES


def _binary() -> "str | None":
    from soniqboom.api import stream as _s
    return (_s._find_renderer(_s.settings.furnace_path, "furnace-headless")
            or shutil.which("furnace"))


async def _run(cmd: "list[str]", work: Path, stdout: Path, timeout: float) -> None:
    """Furnace's ``cmd`` with a config home of its own (``stream``'s
    environment), its standard output into ``stdout``.  RuntimeError on a
    failure (its last words in the message)."""
    from soniqboom.api import stream as _s
    home = Path(await asyncio.to_thread(tempfile.mkdtemp, "", "home", str(work)))
    errf = work / "furnace.err"
    env = {**{k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"},
           "HOME": str(home), "CFFIXED_USER_HOME": str(home)}
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            async with _s._render_sem:
                with open(stdout, "wb") as out, open(errf, "wb") as err:
                    proc = await _s._spawn_render(cmd, stdout=out, stderr=err, env=env)
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"furnace timed out after {int(timeout)} s") from None
                finally:
                    if proc.returncode is None:
                        _s._kill_render_proc(proc)
                        try:
                            await asyncio.wait_for(proc.wait(), 2.0)
                        except Exception:                   # noqa: BLE001
                            pass
        if rc != 0:
            tail = await asyncio.to_thread(lambda: errf.read_bytes()[-400:])
            raise RuntimeError(f"furnace exited {rc}: "
                               + tail.decode("utf-8", "replace").replace("\r", "\n").strip()[-200:])
    finally:
        await asyncio.to_thread(shutil.rmtree, home, True)
        await asyncio.to_thread(lambda: errf.unlink(missing_ok=True))


class _Furnace(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"

    def __init__(self, exp, ref, binary: str, src: Path, work: Path,
                 module: furnacetext.Module, sub: furnacetext.Subsong) -> None:
        self.exp, self.ref, self.binary, self.src, self.work = exp, ref, binary, src, work
        self.module, self.sub = module, sub
        self.names: "list[str]" = furnacetext.channel_names(module.chips, sub.channels)
        self.engine: "list[tuple[str, str]]" = []
        self.nes = "NES (Ricoh 2A03)" in module.chips
        self.note = (_NOTE_NES if self.nes else _NOTE_OTHER) + ("" if sub.timed else _NOTE_UNTIMED)
        self._files: "list[Path]" = []
        self._commands: "list[furnacetext.Command]" = []
        self._heard: "set[int]" = set()
        self._waves = furnacetext.wave_channels(module.chips, sub.channels)
        self._shifts: "dict[int, dict[int, int]]" = {}     # (channel → {instrument: semitones})

    def _cmd(self, *extra: str) -> "list[str]":
        """The play's command (``stream._render_famitracker``) with ``extra``
        before the module."""
        from soniqboom.api import stream as _s
        idx = int(self.exp.idx or 0)
        return [self.binary, "-output", str(self.work / "ch.wav"), "-loops", str(_s._FURNACE_LOOPS),
                *(["-subsong", str(idx)] if idx > 0 else []), *extra, str(self.src)]

    async def run(self) -> None:
        """The one Furnace run: every channel's file and the commands."""
        from soniqboom.api import stream as _s
        n = len(self.names)
        logf = self.work / "commands.txt"
        await _run(self._cmd("-outmode", "perchan", "-view", "commands"), self.work, logf,
                   timeout=_s._FURNACE_TIMEOUT_S * max(1, n))

        def collect() -> "tuple[list[Path], list[furnacetext.Command]]":
            files = sorted(self.work.glob("ch_c*.wav"),
                           key=lambda p: int(p.stem.rsplit("_c", 1)[1]))
            cmds = furnacetext.read_commands(logf.read_bytes())
            logf.unlink(missing_ok=True)
            return files, cmds
        self._files, self._commands = await asyncio.to_thread(collect)
        if len(self._files) != n:
            raise RuntimeError(f"furnace wrote {len(self._files)} channels, the module has {n}")
        self._heard = {c.channel for c in self._commands if c.name == "NOTE_ON"
                       and furnacetext.NOTE_LO <= c.a <= furnacetext.NOTE_HI}
        level = furnacetext.dmc_level(self._commands) if self.nes else 0
        if level >= DMC_NOTE_LEVEL:
            self.note += _NOTE_DMC.format(level=level, db=furnacetext.dmc_quieting_db(level))

    async def stem(self, v: int, out: Path, report) -> bool:
        src = self._files[v]

        def take() -> bool:
            info = ex._wav_info(src)
            if info is None:
                raise RuntimeError(f"furnace's channel {v + 1} can't be read")
            _tag, ch, frate, bits, off, frames = info
            if bits == 16:
                with open(src, "rb") as fh:
                    fh.seek(off)
                    pcm = fh.read(frames * ch * 2)
                if furnacetext.silent(pcm, ch * 2, v in self._heard):
                    src.unlink(missing_ok=True)
                    return False
                if v in self._heard and self.sub.timed:
                    self._shifts[v] = self._octaves(v, pcm, ch, frate, frames)
            # (another sample format — Furnace's own is 16-bit: kept as it is, unread)
            os.replace(src, out)
            return True
        got = await asyncio.to_thread(take)
        report(1.0)
        return got

    def _octaves(self, v: int, pcm: bytes, ch: int, frate: int, frames: int) -> "dict[int, int]":
        """The octave each instrument of channel ``v`` sounds in, read from
        its louder side (a chip may pan a channel)."""
        a = furnacetext._samples(pcm)
        sides = [a[i::ch] for i in range(ch)]
        x = max(sides, key=lambda s: (max(s) - min(s)) if len(s) else 0)
        ons = furnacetext.notes(self._commands, channels=len(self.names),
                                tick_rate=self.sub.tick_rate, rate=frate, frames=frames).ons[v]
        return furnacetext.octave_shifts(x, frate, ons, fallback=v not in self._waves)

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        if not self.sub.timed:
            log.info("export %s: furnace subsong changes its tick rate — no notes", self.exp.id)
            return None
        notes = await asyncio.to_thread(
            furnacetext.notes, self._commands, channels=len(self.names),
            tick_rate=self.sub.tick_rate, rate=rate, frames=frames,
            shifts=[self._shifts.get(v, {}) for v in range(len(self.names))])
        top = max([n.inst for ons in notes.ons for n in ons] + list(self.module.instruments) + [0])
        labels = [f"{i:02X} {ex._plain(self.module.instruments.get(i, ''))}".strip()
                  for i in range(top + 1)]
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [],
                "free": True, "channel_names": [], "inst_labels": labels}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    binary = _binary()
    if not binary:
        return None
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    txt = work / "song.txt"
    await _run([binary, "-txtout", str(txt), str(src)], work, work / "txtout.log",
               timeout=_TEXT_TIMEOUT_S)
    await asyncio.to_thread(lambda: (work / "txtout.log").unlink(missing_ok=True))
    module = furnacetext.read_text(await asyncio.to_thread(txt.read_text, "utf-8", "replace"))
    idx = int(exp.idx or 0)
    if not 0 <= idx < len(module.subsongs):
        return None
    d = _Furnace(exp, ref, binary, src, work, module, module.subsongs[idx])
    try:
        # (every channel now, in one run: before the export's stem slots are
        # taken, and a run that fails leaves the project of the mix)
        await d.run()
    except BaseException:
        await d.close()
        raise
    fv, _fl = await ex._tool_version("furnace", binary)
    d.engine = [("Tracks engine", ex._named("Furnace", fv)
                 + " — the module played once per channel, the other channels muted"),
                ("Notes", "the commands Furnace's player sends the chips, at their ticks")]
    return d
