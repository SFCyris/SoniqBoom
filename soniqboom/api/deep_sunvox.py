# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A SunVox project (played by sunvoxrender, the SunVox Library) for a Logic
Pro project: an ``export_deep`` family.

The render that plays is ``sunvoxrender -r 44100 -m 1800 -f 8000 FILE
OUT.wav`` (``stream._render_sunvox``).  A SunVox project plays notes on
generator modules whose sound runs through effect modules to the Output; a
track here is a voice — a module that makes sound of its own from notes
(``core/daw/svnotes.py``: ``voices``) — and its file the same command with
``-M`` (sunvoxrender 1.3) muting every other voice with SunVox's own Mute:
each voice is heard through the effects it is heard through in the full
mix, every module still playing as there.

The notes are the patterns' events at the lines they are on, timed by the
library's own time map (``sunvoxrender -g``): each voice's notes, the
project's tempo grid, its patterns as markers.  A SunVox project is one
tune: no subsongs.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import svnotes, timeline

log = logging.getLogger(__name__)

KEY = "sunvox"
MIN_VERSION = (1, 3)            # (sunvoxrender's -M and -g)
_CHUNK = 1 << 22

_NOTE = ("Each track is SunVox's own render of the project with the other voices muted "
         "(SunVox's Mute), through the same effects. Where the effects after the voices are "
         "linear (echo, reverb, filters) the tracks add up to the full mix; an effect that "
         "changes with the level — a compressor, a distortion, a clipper the voices share — "
         "hears each voice alone, and SunVox seeds its random generator from the clock, so a "
         "project with random notes or noise sounds a little different in every render, the "
         "full mix too.")


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    return ext in _s._SUNVOX_STREAM_EXTS


def _binary() -> "str | None":
    from soniqboom.api import stream as _s
    return _s._find_renderer(_s.settings.sunvoxrender_path, "sunvoxrender")


_NEW_ENOUGH: "dict[tuple, bool]" = {}


def new_enough(binary: str) -> bool:
    """Does this sunvoxrender mute modules and write the notes (``-M`` /
    ``-g``: 1.3 and later)?  Blocking (its ``--version``), asked once per
    binary."""
    import subprocess
    from soniqboom.core import forksafe
    try:
        st = os.stat(binary)
        key = (binary, st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    got = _NEW_ENOUGH.get(key)
    if got is None:
        got = False
        try:
            out = forksafe.run([binary, "--version"], capture_output=True, timeout=10).stdout
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            m = re.match(r"sunvoxrender (\d+)\.(\d+)", out)
            got = bool(m) and (int(m.group(1)), int(m.group(2))) >= MIN_VERSION
        except (OSError, subprocess.SubprocessError):
            got = False
        _NEW_ENOUGH.clear()
        _NEW_ENOUGH[key] = got
    return got


def _args() -> "list[str]":
    """The play's options (``stream._render_sunvox``)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    return ["-r", "44100", "-m", str(_md._SUNVOX_MAX_S), "-f", str(_s._MDX_FADE_MS)]


async def _run(cmd: "list[str]", work: Path, out: Path) -> None:
    """sunvoxrender's ``cmd`` in its own environment (``metadata.sunvox_env``),
    as the play runs it.  RuntimeError on a failure (its last words in the
    message); ``out`` removed then."""
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    errf = work / f"{out.name}.err"
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            async with _s._render_sem:
                with open(errf, "wb") as err:
                    proc = await _s._spawn_render(cmd, stdout=asyncio.subprocess.DEVNULL,
                                                  stderr=err, env=_md.sunvox_env())
                try:
                    rc = await asyncio.wait_for(proc.wait(), _md._SUNVOX_MAX_S + 120)
                except asyncio.TimeoutError:
                    raise RuntimeError("sunvoxrender timed out") from None
                finally:
                    if proc.returncode is None:
                        _s._kill_render_proc(proc)
                        try:
                            await asyncio.wait_for(proc.wait(), 2.0)
                        except Exception:                   # noqa: BLE001
                            pass
        if rc != 0:
            tail = await asyncio.to_thread(lambda: errf.read_bytes()[-300:])
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            raise RuntimeError(f"sunvoxrender exited {rc}: "
                               + tail.decode("utf-8", "replace").strip()[-200:])
    except BaseException:
        await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
        raise
    finally:
        await asyncio.to_thread(lambda: errf.unlink(missing_ok=True))


def _silent(wav: Path) -> bool:
    """Is the WAV's audio all zero (a voice that plays nothing)?"""
    info = ex._wav_info(wav)
    if info is None:
        raise RuntimeError(f"sunvoxrender's {wav.name} can't be read")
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


class _SunVox(export_deep.Deep):
    key = KEY
    unit = "voice"
    note = _NOTE

    def __init__(self, exp, binary: str, src: Path, work: Path, project: svnotes.Project,
                 voices: "list[int]") -> None:
        self.exp, self.binary, self.src, self.work = exp, binary, src, work
        self.project, self.voices = project, voices
        self.names: "list[str]" = svnotes.names(project, voices)
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        others = [str(m) for m in self.voices if m != self.voices[v]]
        cmd = [self.binary, *(["-M", ",".join(others)] if others else []), *_args(),
               str(self.src), str(out)]
        await _run(cmd, self.work, out)
        report(1.0)
        if await asyncio.to_thread(_silent, out):
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        p = self.project

        def work() -> "dict | None":
            rows = svnotes.rows(p, rate)
            if not rows:
                return None
            grid = timeline.make_grid(rows, frames, rate)
            return {"rows": rows, "grid": grid, "notes": svnotes.notes(p, self.voices, rate),
                    "channel_names": [], "markers": svnotes.markers(p, grid, rate),
                    "inst_labels": [f"{i + 1:02d} {ex._plain(n)}" for i, n in enumerate(self.names)],
                    "free": False}
        return await asyncio.to_thread(work)

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    binary = _binary()
    if not binary or not await asyncio.to_thread(new_enough, binary):
        return None
    if exp.idx:
        return None                     # (a project is one tune)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    try:
        notes = work / "notes.txt"
        await _run([binary, "-g", str(notes), *_args(), str(src)], work, notes)
        p = svnotes.read(await asyncio.to_thread(notes.read_text, "utf-8", "replace"))
        if not p.complete or not p.lines:
            raise RuntimeError("sunvoxrender's notes are cut short")
        # (the render that plays is as long as ``sunvoxrender -i`` measures it, to the ms)
        if p.rate != ref.rate or abs(p.frames - ref.frames) > ref.rate // 1000 + 1:
            log.info("export %s: sunvoxrender plays %d frames at %d Hz, the render %d at %d — "
                     "the full mix", exp.id, p.frames, p.rate, ref.frames, ref.rate)
            await asyncio.to_thread(shutil.rmtree, work, True)
            return None
        vs = svnotes.voices(p)
        if not vs:
            await asyncio.to_thread(shutil.rmtree, work, True)
            return None
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, work, True)
        raise
    d = _SunVox(exp, binary, src, work, p, vs)
    sv, sl = await ex._tool_version("sunvoxrender", binary)
    d.engine = [("Tracks engine", ex._named("sunvoxrender", sv, sl)
                 + " — the project played once per voice, the other voices muted"),
                ("Notes", "the patterns' notes at the lines they are on, timed by the "
                          "SunVox Library's time map")]
    return d
