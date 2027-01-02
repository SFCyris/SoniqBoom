# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A GoatTracker 2 song for a Logic Pro project: an ``export_deep`` family.

A GoatTracker song plays as a C64 SID tune: ``gt2reloc`` (GoatTracker's own
packer) converts it to a PSID and sidplayfp plays that
(``stream._render_goattracker``) — and the conversion is removed after the
render.  Here the same conversion is made again, for the export alone, and
from there the song is a SID tune like any other: a track per SID voice
(the play's own sidplayfp command with the other voices muted — its stereo,
its length cap and its 8 s fade), every note a region and a MIDI note (the
voices' notes read from the chip's registers by sidmix ``--notes``, as
``export_daw._sid_timeline`` reads a SID's).
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep

log = logging.getLogger(__name__)

KEY = "goat"
_PSID_MODELS = {1: "6581", 2: "8580", 3: "6581/8580"}     # (a PSID v2 header's flag bits 4–5)


def claims(track, ext: str) -> bool:
    from soniqboom.api import stream as _s
    return ext == _s._GOAT_ROUTE


def _stereo(cmd: "list[str]") -> "list[str]":
    """A GoatTracker render is stereo (``_render_goattracker``: ``-m`` → ``-s``)."""
    return [("-s" if a == "-m" else a) for a in cmd]


class _Goat(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "voice"
    what = "waveform"
    note = ("The tracks are close to the full mix but don't add up to it exactly: the sound "
            "chip's filter and output stage don't simply add its voices.")

    def __init__(self, exp, ref, psid: Path, tune: int, cap: int, player: str, delay: bool):
        self.exp, self.ref, self.psid, self.tune = exp, ref, psid, tune
        self.cap, self.player, self.delay = cap, player, delay
        self.names = [f"Voice {v + 1}" for v in range(3)]
        self.engine: "list[tuple[str, str]]" = []

    def _cmd(self, binary: str, mask: int, out: str) -> "list[str]":
        """The play's sidplayfp command (``_render_goattracker``) with the
        voices not in ``mask`` muted — every voice on: the play's own."""
        from soniqboom.api import stream as _s
        mute = tuple(v + 1 for v in range(3) if not mask & (1 << v))
        return _stereo(_s._sid_render_cmd(binary, self.psid, self.tune, self.cap + 1, out,
                                          mute=mute, start=1, isolate=False))

    async def render(self, mask: int, out: Path, report) -> None:
        """The voices in ``mask`` (the others muted) into ``out``: the play's
        render — its length cap and fade (``_tail_render``) — with mutes."""
        from soniqboom.api import stream as _s
        from soniqboom.core import metadata as _md
        tmp = out.with_name(out.stem + ".sid.wav")
        cmd = self._cmd(self.player, mask, str(tmp))
        total = 44 + (self.cap + 1) * _s._SID_WAV_RATE * 4
        watch = asyncio.ensure_future(ex._grow_watch(tmp, total, report))
        got = None
        try:
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                got = await _s._tail_render(cmd, tmp, None, kind="GoatTracker voice",
                                            timeout=self.cap + 90,
                                            expected_seconds=float(self.cap), exact=True,
                                            require_audio=False, stop_after_s=float(self.cap),
                                            fade_s=_md.GOAT_FADE_S)
            await asyncio.to_thread(shutil.move, str(got), str(out))
            got = None
        finally:
            watch.cancel()
            # (the render's file, where it wasn't moved: a failure or a cancel)
            left = [q for q in (tmp, got) if q is not None]
            await asyncio.to_thread(lambda: [q.unlink(missing_ok=True) for q in left])

    async def stem(self, v: int, out: Path, report) -> bool:
        exp = self.exp
        if exp.muted is None:
            # (the all-muted render a silent voice is told by — ``export_audio
            # ._adds_nothing``; ``_voice_files`` cancels and removes it)
            exp.muted_path = exp.work / KEY / "muted.wav"
            exp.muted = asyncio.ensure_future(self.render(0, exp.muted_path, lambda _f: None))
            exp.muted.add_done_callback(lambda f: f.cancelled() or f.exception())
        await self.render(1 << v, out, report)
        return not await ex._adds_nothing(exp, v, out)

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        """``export_daw._sid_timeline`` on the converted PSID."""
        from soniqboom.api import export_daw
        from soniqboom.api import stream as _s
        from soniqboom.api import voices as _v
        from soniqboom.core.daw import sidnotes, timeline
        binary = _v._sidmix_binary()
        if not self.delay or not binary or not await asyncio.to_thread(
                export_daw._sidmix_notes, binary):
            return None
        exp, ref = self.exp, self.ref
        out = exp.work / KEY / "notes.txt"
        try:
            cmd = _stereo(_s._sid_render_cmd(binary, self.psid, self.tune, self.cap + 1, "",
                                             start=1, isolate=False))
            cmd = [cmd[0], "--delay=0", f"--notes={out}", *cmd[1:]]
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                await _s._await_renderer(cmd, out, timeout=self.cap + 120, kind="SID notes",
                                         require_audio=False)

            def read() -> timeline.Notes:
                t_rate, _chips, clock, events, t_frames = sidnotes.parse(
                    out.read_text("ascii", "replace"))
                if t_rate != ref.rate:
                    raise ValueError(f"the notes are at {t_rate} Hz, the render at {ref.rate}")
                return sidnotes.notes(events, rate=t_rate, clock=clock, voices=len(self.names),
                                      frames=min(t_frames, ref.frames),
                                      scale=Fraction(rate, ref.rate))
            notes = await asyncio.to_thread(read)
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # noqa: BLE001 — the voices are still made
            log.info("export %s: no GoatTracker notes (%s)", exp.id, e)
            return None
        finally:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
        if not any(notes.ons):
            return None
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [],
                "free": True, "channel_names": [], "inst_labels": list(sidnotes.WAVES)}


def _convert(src: Path, dest: Path, gt: str) -> bool:
    """``src`` converted by gt2reloc to the PSID ``dest`` (in a folder whose
    path fits gt2reloc's buffer — ``stream._goat_workdir``).  Blocking."""
    from soniqboom.api import stream as _s
    from soniqboom.core import forksafe
    work = _s._goat_workdir()
    try:
        song, sid = work / "s.sng", work / "s.sid"
        shutil.copyfile(src, song)
        r = forksafe.run([gt, str(song), str(sid)], capture_output=True, timeout=60)
        if r.returncode != 0 or not sid.is_file() or sid.read_bytes()[:4] != b"PSID":
            return False
        shutil.move(str(sid), str(dest))
        return True
    finally:
        shutil.rmtree(work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import metadata as _md
    gt = _s._find_renderer(getattr(_s.settings, "gt2reloc_path", ""), "gt2reloc")
    player = _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp")
    if not gt or not player:
        return None
    raw = await asyncio.to_thread(src.read_bytes)
    if not _md.goattracker_has_notes(raw):
        return None
    # (the tune the play rendered: ``_serve_psf`` — per tune where the song has several)
    tune = max(0, int(exp.idx or 0)) if _s._psf_tuned(_s._GOAT_ROUTE, track) else 0
    cap = await asyncio.to_thread(_md.goattracker_play_s, raw, tune)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    psid = work / "song.sid"
    if not await asyncio.to_thread(_convert, src, psid, gt):
        return None
    # (``--delay=0`` in every command once the probe has said yes: the voices
    # start where the play's render — made with it — starts, and the notes too)
    delay = await asyncio.to_thread(_s.sid_delay_ok, player)
    d = _Goat(exp, ref, psid, tune, cap, player, delay)
    snap = ex._sid_settings()
    v, lib = await ex._tool_version("sidplayfp", player)
    d.engine = [("Tracks engine", ex._named("sidplayfp", v, lib) + ", reSIDfp emulation — the "
                 "song converted to a SID tune by gt2reloc, one voice heard at a time")]
    # (the chip the PSID gt2reloc wrote names — one SID: GoatTracker 2 writes for one)
    head = await asyncio.to_thread(lambda: psid.read_bytes()[:0x78])
    chip = _PSID_MODELS.get((head[0x77] >> 4) & 3) if len(head) >= 0x78 and head[5] >= 2 else None
    d.engine += [r for r in ex._sid_rows(SimpleNamespace(sid_model=chip, channels=1), snap)
                 if r[0] != "Ending"]
    fade = snap["fade"]
    ends = (f"stops at the server's SID length ({d.cap} s)" if d.cap <= _md._one_tune_cap()
            else f"the whole song once ({d.cap} s)")
    d.engine.append(("Ending", f"{ends}, fading out over its last {_md.GOAT_FADE_S:g} s"
                     + (f" (sidplayfp's own {fade:g} s fade within it)" if fade > 0 else "")))
    return d
