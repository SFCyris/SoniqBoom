# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A HivelyTracker tune (``.hvl``, played by hvl2wav — the vendored
HivelyTracker replay the server builds itself) for a Logic Pro project: an
``export_deep`` family.  (AHX plays through uade: not this family's.)

The render that plays is ``hvl2wav -f44100 -oOUT.wav [-sN] FILE``
(``stream._render_hvl``).  A channel's track is the same command with
``-m`` leaving every other voice out of the mix — the replay plays them all
on, silent (``hvl_MuteMask``) — so the channels add up to the render but for
the rounding of the tune's mix gain (a few of the 16-bit steps; none at the
usual gain) and where the render clips.  The notes are the steps the replay plays, at
the output frame it plays each (``hvl2wav -n``, ``core/daw/hvlsteps.py``):
the tune's own rows, speeds, position jumps and note delays, with the
instrument of each note; the rows make the tempo grid.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import hvlsteps, timeline

log = logging.getLogger(__name__)

KEY = "hvl"
_CHUNK = 1 << 22

_NOTE = ("Each channel is the HivelyTracker replay's own render of the tune with the other "
         "channels left out of the mix; added together they are the full mix, but for a few "
         "of the 16-bit steps of rounding and where the full mix clips.")


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    return ext in _s._HVL_EXTS


_STEPS_OK: "dict[tuple, bool]" = {}


def has_steps(binary: str) -> bool:
    """Does this ``hvl2wav`` mute voices and log its steps (its usage lists
    ``-m`` and ``-n``)?  Blocking; asked once per build of it (the server
    rebuilds the data dir's one in place when the source is newer)."""
    import os
    try:
        st = os.stat(binary)
    except OSError:
        return False
    key = (binary, st.st_mtime_ns, st.st_size)
    if key not in _STEPS_OK:
        from soniqboom.core import forksafe
        try:
            r = forksafe.run([binary], capture_output=True, timeout=10)
            out = r.stdout or b""
            got = b"-nfile " in out and b"-mn " in out
        except Exception:                               # noqa: BLE001
            got = False
        _STEPS_OK.clear()
        _STEPS_OK[key] = got
    return _STEPS_OK[key]


async def _binary() -> "str | None":
    """An ``hvl2wav`` with ``-m`` / ``-n``: the one the play uses, else the
    vendored source built into the data dir (as ``stream`` does for ``-l``)."""
    from soniqboom.api import stream as _s
    b = await _s._ensure_hvl2wav()
    if b and await asyncio.to_thread(has_steps, str(b)):
        return str(b)
    async with _s._native_build_lock("hvl2wav"):
        built = await _s._build_hvl2wav()
    if built and await asyncio.to_thread(has_steps, str(built)):
        return str(built)
    return None


def _silent(wav: Path) -> bool:
    info = ex._wav_info(wav)
    if info is None:
        raise RuntimeError(f"hvl2wav's {wav.name} can't be read")
    _tag, ch, _rate, bits, off, frames = info
    left = frames * ch * bits // 8
    with open(wav, "rb") as fh:
        fh.seek(off)
        while left > 0:
            b = fh.read(min(_CHUNK, left))
            if not b:
                break
            if b.strip(b"\0"):
                return False
            left -= len(b)
    return True


async def _run(cmd: "list[str]", out: Path) -> None:
    from soniqboom.api import stream as _s
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=300, kind="HVL", require_audio=False)


class _Hvl(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"
    note = _NOTE

    def __init__(self, exp, binary: str, src: Path, work: Path, steps: hvlsteps.Log) -> None:
        self.exp, self.binary, self.src, self.work, self.steps = exp, binary, src, work, steps
        self.names: "list[str]" = [f"Channel {c + 1}" for c in range(steps.channels)]
        self.engine: "list[tuple[str, str]]" = []

    def _cmd(self, *extra: str) -> "list[str]":
        """The play's command (``stream._render_hvl``) with ``extra``."""
        idx = int(self.exp.idx or 0)
        return [self.binary, "-f44100", *extra, *([f"-s{idx}"] if idx > 0 else []), str(self.src)]

    async def stem(self, v: int, out: Path, report) -> bool:
        mask = ((1 << self.steps.channels) - 1) ^ (1 << v)
        await _run(self._cmd(f"-m{mask}", f"-o{out}"), out)
        report(1.0)
        if await asyncio.to_thread(_silent, out):
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        if not self.steps.rows:
            return None

        def work() -> dict:
            rows, notes = hvlsteps.scaled(self.steps, rate)
            grid = timeline.make_grid(rows, frames, rate)
            labels, _named, w = ex.instrument_labels(
                "instrument", [n for _wl, n in self.steps.instruments])
            return {"rows": rows, "grid": grid, "notes": notes, "channel_names": [],
                    "inst_labels": [f"{i + 1:0{w}d} {ex._plain(n)}" for i, n in enumerate(labels)],
                    "markers": hvlsteps.markers(rows, grid), "free": False}
        return await asyncio.to_thread(work)

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    binary = await _binary()
    if not binary:
        return None
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    try:
        d = _Hvl(exp, binary, src, work, hvlsteps.Log())
        steps = work / "steps.txt"
        await _run(d._cmd("-l", f"-n{steps}"), steps)
        if not await asyncio.to_thread(steps.exists):
            raise RuntimeError("hvl2wav can't play this tune or subsong")
        d.steps = hvlsteps.read(await asyncio.to_thread(steps.read_text, "latin-1"))
        if d.steps.frames < 0 or d.steps.channels < 1:
            raise RuntimeError("hvl2wav's step log is cut short")
        if d.steps.rate != ref.rate or abs(d.steps.frames - ref.frames) > ref.rate // 1000 + 1:
            log.info("export %s: hvl2wav plays %d frames at %d Hz, the render %d at %d — "
                     "the full mix", exp.id, d.steps.frames, d.steps.rate, ref.frames, ref.rate)
            await asyncio.to_thread(shutil.rmtree, work, True)
            return None
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, work, True)
        raise
    d.names = [f"Channel {c + 1}" for c in range(d.steps.channels)]
    d.engine = [("Tracks engine", "hvl2wav (HivelyTracker replay 1.9, built here)"
                 " — the tune played once per channel, the other channels left out of the mix"),
                ("Notes", "the steps the replay plays, at the frames it plays them")]
    return d
