# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A KLM song (Wacky Wheels' AdLib music) for a Logic Pro project: an
``export_deep`` family.

midirender plays a KLM song as the OPL register writes libADLMIDI's reader
makes of it.  ``core/daw/klm.py`` makes the same writes; written as a
register file (a DOSBox OPL capture) they are a tune oplvoices plays — and
from there the song is an AdLib tune like any other: a track per OPL
channel, its notes and instruments read from the registers
(``export_daw._opl_timeline`` / ``_opl_instruments``).

The channels are oplvoices' renders of the register file, brought to the
level the song has in the render that plays (midirender's output is a
fixed step lower: measured on the whole song, once).
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import klm

log = logging.getLogger(__name__)

KEY = "klm"
_DRUMS = {6: "BD", 7: "SD/HH", 8: "TOM/CY"}       # (oplvoices' names of the rhythm channels)


def claims(track, ext: str) -> bool:
    return ext == ".klm"


async def _rms_db(path: Path, seconds: float) -> "float | None":
    """The RMS level of the first ``seconds`` of a WAV, in dB (ffmpeg's
    ``astats``); None where it can't be read or is silent."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    cmd = [_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-nostdin", "-t", f"{seconds:.3f}",
           "-i", str(path), "-af", "astats=measure_perchannel=none:measure_overall=RMS_level",
           "-f", "null", "-"]
    import asyncio.subprocess as asp
    proc = await _s._spawn_render(cmd, stdout=asp.DEVNULL, stderr=asp.PIPE)
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), _v._OPL_TIMEOUT_S)
    except BaseException:
        _s._kill_render_proc(proc)
        raise
    m = re.search(r"RMS level dB:\s*(-?\d+(?:\.\d+)?)", (err or b"").decode("utf-8", "replace"))
    return float(m.group(1)) if m else None


class _Klm(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"
    note = ("The channels are the song's own register writes played by oplvoices; the full mix is "
            "midirender's. They agree to within a few milliseconds.")

    def __init__(self, exp, ref, gain: float) -> None:
        self.exp, self.ref, self.gain = exp, ref, gain
        self.names: "list[str]" = []
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.api import stream as _s
        exp = self.exp
        raw = out.with_name(out.stem + ".opl.wav")
        try:
            await ex._adlib_render(exp, self.ref, 1 << exp.adlib["chans"][v], raw, report)
            cmd = [_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
                   "-nostdin", "-y", "-i", str(raw), "-af", f"volume={self.gain:.6f}",
                   "-c:a", "pcm_s16le", "-fflags", "+bitexact", "-flags:a", "+bitexact",
                   "-f", "wav", str(out)]
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                await _s._await_renderer(cmd, out, timeout=300, kind="Export",
                                         require_audio=False)
        finally:
            await asyncio.to_thread(lambda: raw.unlink(missing_ok=True))
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.api import export_daw
        return await export_daw._opl_timeline(self.exp, self.ref, rate, frames)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import export_daw
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    binary = _v._oplvoices_binary()
    if not binary or not await asyncio.to_thread(export_daw._oplvoices_notes, binary):
        return None
    if exp.idx:
        return None
    song = klm.read(await asyncio.to_thread(src.read_bytes))
    if not song.channels:
        return None
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    # (the register file plays as long as the render does: a note that rings
    # past the song's last command is in the channel's track too)
    tail = max(0, int(ref.frames * 1000 / ref.rate - song.seconds * 1000)) + 500
    dro = work / "song.dro"
    await asyncio.to_thread(dro.write_bytes, klm.capture(song, tail))
    opl_rate = _v._adlib_rate()
    if _s._SOXR_OK is None:
        await asyncio.to_thread(_s._ffmpeg_has_soxr)
    exp.adlib = {"base": [binary, "-r", str(opl_rate), "-t", str(int(_v._MAX_TUNE_S) + 10)],
                 "path": dro, "chans": list(song.channels), "rate": opl_rate}
    # the song's level in the render that plays, against oplvoices' of it
    whole = work / "all.wav"
    gain = 10 ** (-3.0103 / 20)
    try:
        await ex._adlib_render(exp, ref, sum(1 << c for c in song.channels), whole, lambda f: None)
        secs = max(1.0, min(song.seconds, ref.frames / ref.rate))
        a, b = await _rms_db(ref.wav, secs), await _rms_db(whole, secs)
        if a is not None and b is not None and -12.0 <= a - b <= 12.0:
            gain = 10 ** ((a - b) / 20)
    finally:
        await asyncio.to_thread(lambda: whole.unlink(missing_ok=True))
    d = _Klm(exp, ref, gain)
    d.names = [f"OPL {c + 1}" + (f" {_DRUMS[c]}" if c in _DRUMS else "") for c in song.channels]
    ov, ol = await ex._tool_version("oplvoices", binary)
    d.engine = [("Tracks engine", (ex._named("oplvoices", ov, ol) if ol
                                   else ex._named("oplvoices", ov))
                 + " — the song's OPL register writes, one channel heard at a time"),
                ("OPL emulation", "Nuked OPL3")]
    return d
