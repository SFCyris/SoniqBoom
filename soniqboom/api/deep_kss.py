# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An MSX MGSDRV song (``.mgs``) for a Logic Pro project: an
``export_deep`` family.

The render that plays is kssrender's — libkss with the MGSDRV driver built
in unmodified — with ``metadata.mgs_render_args`` (``stream._render_mgs``).
A voice is the same command with libkss's channel masks set so that only it
is heard (kssrender 1.3's ``-M``, ``core/daw/kss.mask_args``): the driver
plays the song as before, so every voice starts where the mix does and is at
its level in it, and the voices add up to the mix but for 16-bit rounding
(and, where the mix is louder than 80 % of full scale, libkss's softening of
its peaks: ``note`` says so).
Its length is the mix's (``-L``: a voice alone has no 3-second silence
stop).  The notes are read from the chips' register writes, logged by one
more run of the same command (``-n``, ``core/daw/kss.py``).

kssrender older than 1.3 has neither: the project of the full mix.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core import forksafe
from soniqboom.core.daw import kss

log = logging.getLogger(__name__)

KEY = "kss"
NEEDS = (1, 3)                  # kssrender's version with -M, -L and -n
_LEN_SLACK_S = 0.05             # the register log's play and the render that plays: as long
_SOFT = 26214                   # (libkss softens a mix's peaks over 80 % of full scale)
_NOTE_SOFT = ("Where the full mix is loudest (over 80 % of full scale) libkss softens its peaks; "
              "each voice is rendered alone and isn't softened the same way, so there the voices "
              "add up to a little more than the mix.")
_OK: "dict[tuple, bool]" = {}


def claims(track, ext: str) -> bool:
    # (an MGSDRV song: ``stream._MGS_STREAM_EXTS``; a KSS file is libgme's voice family's)
    return ext == ".mgs"


def tool_ok(binary: str) -> bool:
    """Is ``binary`` a kssrender with voice masks and a register log (1.3 or
    newer)?  Its ``--version``, asked once per binary file.  Blocking."""
    try:
        st = os.stat(binary)
    except OSError:
        return False
    key = (binary, st.st_size, st.st_mtime_ns)
    hit = _OK.get(key)
    if hit is None:
        try:
            r = forksafe.run([binary, "--version"], capture_output=True, timeout=10)
            m = re.search(rb"kssrender\s+(\d+)\.(\d+)", r.stdout or b"")
            hit = bool(m) and (int(m.group(1)), int(m.group(2))) >= NEEDS
        except (OSError, subprocess.SubprocessError):
            hit = False
        _OK[key] = hit
    return hit


def _peak(ref) -> int:
    """The render's highest sample (a 16-bit render's; 0 for another)."""
    import array
    if ref.bits != 16 or ref.float_src:
        return 0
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
            top = max(top, max(a), -min(a))
    return top


class _Kss(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "voice"
    what = "instrument"
    note = ""

    def __init__(self, exp, ref, binary: str, src: Path, work: Path, args: "list[str]",
                 lg: kss.Log, voices: "list[kss.Voice]") -> None:
        self.exp, self.ref, self.binary, self.src, self.work = exp, ref, binary, src, work
        self.args, self.log, self.voices = args, lg, voices
        self.names = [v.name for v in voices]
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.api import stream as _s
        from soniqboom.core import metadata as _md
        from soniqboom.core.silence import wav_audible
        secs = self.ref.frames / self.ref.rate if self.ref.rate else 0.0
        cmd = [self.binary, *self.args, *kss.mask_args(self.voices[v]),
               "-L", str(self.log.end), str(self.src), str(out)]
        report(0.1)
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=_md._song_cap(secs) + 60, kind="MGSDRV",
                                     require_audio=False)
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        notes, labels = await asyncio.to_thread(
            lambda: kss.notes(self.log, self.voices, rate=rate, frames=frames))
        if not any(notes.ons):
            return None
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
                "channel_names": [], "inst_labels": labels, "vol_max": 127}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    binary = _s._find_renderer(_s.settings.kssrender_path, "kssrender")
    if not binary or exp.idx or not await asyncio.to_thread(tool_ok, binary):
        return None                                     # (an MGSDRV song is one tune)
    secs = ref.frames / ref.rate if ref.rate else 0.0   # (the play's render: its length)
    args = _md.mgs_render_args(secs)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    logf = work / "registers.txt"
    try:
        # the play's command once more, its register writes logged (-i: no audio)
        cmd = [binary, "-i", *args, "-n", str(logf), str(src)]
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, logf, timeout=_md._song_cap(secs) + 60, kind="MGSDRV",
                                     require_audio=False)
        lg = kss.read_log(await asyncio.to_thread(logf.read_bytes))
        await asyncio.to_thread(lambda: logf.unlink(missing_ok=True))
        ref_frames = round(ref.frames * lg.rate / ref.rate) if ref.rate else 0
        if (not lg.mgs or lg.other or not lg.end
                or abs(lg.end - ref_frames) > _LEN_SLACK_S * lg.rate):
            # (sound this reading has no voice for; or the render that plays
            # was made with other options — another length)
            log.info("export %s: MGSDRV voices not made (other writes %d, log %d frames, "
                     "render %d)", exp.id, lg.other, lg.end, ref_frames)
            await asyncio.to_thread(shutil.rmtree, work, True)
            return None
        voices = await asyncio.to_thread(kss.heard, lg)
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, work, True)
        raise
    if not voices:
        await asyncio.to_thread(shutil.rmtree, work, True)
        return None
    d = _Kss(exp, ref, binary, src, work, args, lg, voices)
    if await asyncio.to_thread(_peak, ref) > _SOFT:
        d.note = _NOTE_SOFT
    kv, _lib = await ex._tool_version("kssrender", binary)
    chips = [name for chip, name in ((kss.PSG, "PSG (AY-3-8910)"), (kss.SCC, "SCC (Konami)"),
                                     (kss.OPLL, "MSX-MUSIC (YM2413)"))
             if any(v.chip == chip for v in voices)]
    d.engine = [("Tracks engine", ex._named("kssrender", kv)
                 + " — the song played once per voice, the other voices muted (libkss's "
                   "channel masks)"),
                ("Chips", ", ".join(chips))]
    return d
