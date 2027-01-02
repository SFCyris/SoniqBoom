# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A module libxmp plays (xmprender: Archimedes Tracker, Coconizer, FlexTrax,
Funktracker, Liquid Tracker, Megatracker, libxmp's ProWizard formats and the
packed modules ``core/prowizard.py`` converts) for a Logic Pro project: an
``export_deep`` family.

The render that plays is ``xmprender -l 1 -m 1800 -f 8000 -r 44100 FILE
OUT.wav`` (``stream._render_xmp``; a packed module converted to a ProTracker
module first).  A channel's track is the same command with ``-k CHANNEL``
(xmprender 1.1): the module played with every other channel muted
(libxmp's ``xmp_channel_mute``) — the same engine, options, length and fade.
libxmp's mixer adds the channels up linearly, so they add up to the render
but for a few of the 16-bit steps of rounding, except where the render
clips: it is written without a limiter, and a loud module's mix is cut off
at full scale where its channels are not.

The notes are the module's own rows as libxmp plays them (``xmprender -g``,
``core/daw/xmprows.py``): the output frame each row starts at — its order
jumps, loops, speed and tempo changes as the player made them — and its
pattern row's events, laid on a tempo grid made of the rows' own lengths
(``timeline.make_grid``), as a tracker module's from libopenmpt.  Only the
first sequence plays (as the render does): a subsong past it is the mix
project.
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
from soniqboom.core.daw import timeline, xmprows

log = logging.getLogger(__name__)

KEY = "xmp"
MIN_VERSION = (1, 1)            # (xmprender's -k and -g)
_CHUNK = 1 << 22

_NOTE = ("Each channel is libxmp's own render of the module with the other channels muted; "
         "added together they are the full mix but for a few of the 16-bit steps of rounding, "
         "except where the full mix clips: libxmp plays without a limiter, so a loud module's "
         "mix is cut off at full scale where its channels are not.")


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    return ext in _s._XMP_STREAM_EXTS


def _binary() -> "str | None":
    from soniqboom.api import stream as _s
    return _s._find_renderer(_s.settings.xmprender_path, "xmprender")


_NEW_ENOUGH: "dict[tuple, bool]" = {}


def new_enough(binary: str) -> bool:
    """Does this xmprender play a channel alone and log its rows (``-k`` /
    ``-g``: 1.1 and later)?  Blocking (its ``--version``), asked once per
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
            m = re.match(r"xmprender (\d+)\.(\d+)", out)
            got = bool(m) and (int(m.group(1)), int(m.group(2))) >= MIN_VERSION
        except (OSError, subprocess.SubprocessError):
            got = False
        _NEW_ENOUGH.clear()
        _NEW_ENOUGH[key] = got
    return got


def _silent(wav: Path) -> bool:
    """Is the WAV's audio all zero (a channel that plays nothing)?"""
    info = ex._wav_info(wav)
    if info is None:
        raise RuntimeError(f"xmprender's {wav.name} can't be read")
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


async def _run(cmd: "list[str]", out: Path, timeout: float) -> None:
    from soniqboom.api import stream as _s
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=timeout, kind="Export", require_audio=False)


class _Xmp(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"
    note = _NOTE

    def __init__(self, exp, binary: str, module: Path, work: Path, rows: xmprows.Log) -> None:
        self.exp, self.binary, self.module, self.work, self.rows = exp, binary, module, work, rows
        self.names: "list[str]" = [f"Channel {c + 1}" for c in range(rows.channels)]
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.core import metadata as _md
        cmd = [self.binary, "-k", str(v + 1), *_md.xmp_render_args(), str(self.module), str(out)]
        await _run(cmd, out, _md.XMP_MAX_S + 120)
        report(1.0)
        if await asyncio.to_thread(_silent, out):
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        def work() -> dict:
            rows, notes = xmprows.scaled(self.rows, rate)
            grid = timeline.make_grid(rows, frames, rate)
            labels, _named, w = ex.instrument_labels("instrument", self.rows.instruments)
            return {"rows": rows, "grid": grid, "notes": notes, "channel_names": [],
                    "inst_labels": [f"{i + 1:0{w}d} {ex._plain(n)}" for i, n in enumerate(labels)],
                    "markers": timeline.order_markers(rows, grid), "free": False}
        if not self.rows.rows:
            return None
        return await asyncio.to_thread(work)

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.core import metadata as _md
    binary = _binary()
    if not binary or not await asyncio.to_thread(new_enough, binary):
        return None
    if exp.idx:
        return None                     # (the render plays the first sequence alone)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    try:
        from soniqboom.api import stream as _s
        module = src
        # (the copy the export holds has a name of its own: the track's says the kind)
        ext = _s._render_ident(getattr(track, "path", "") or "", track)[0]
        if ext in _md.PW_EXTS:
            # (a packed module plays as the ProTracker module it converts to)
            pw = await asyncio.to_thread(_md.prowizard_module, src)
            if pw is None:
                raise RuntimeError("the packed module can't be converted")
            module = work / "module.mod"
            await asyncio.to_thread(module.write_bytes, pw[1])
        rows_txt = work / "rows.txt"
        await _run([binary, "-g", str(rows_txt), *_md.xmp_render_args(), str(module)],
                   rows_txt, _md.XMP_MAX_S + 120)
        log_ = xmprows.read(await asyncio.to_thread(rows_txt.read_text, "latin-1"))
        if log_.frames < 0 or log_.channels < 1:
            raise RuntimeError("xmprender's row log is cut short")
        # (the render that plays is as long as ``xmprender -i`` measures it, to the
        # millisecond: a few frames off its own)
        if log_.rate != ref.rate or abs(log_.frames - ref.frames) > ref.rate // 1000 + 1:
            # (another render than the one that plays: its channels wouldn't line up)
            log.info("export %s: xmprender plays %d frames at %d Hz, the render %d at %d — "
                     "the full mix", exp.id, log_.frames, log_.rate, ref.frames, ref.rate)
            await asyncio.to_thread(shutil.rmtree, work, True)
            return None
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, work, True)
        raise
    d = _Xmp(exp, binary, module, work, log_)
    xv, xl = await ex._tool_version("xmprender", binary)
    d.engine = [("Tracks engine", ex._named("xmprender", xv, xl)
                 + " — the module played once per channel, the other channels muted"),
                ("Notes", "the module's rows as libxmp plays them, at the frames they start at")]
    return d
