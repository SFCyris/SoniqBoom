# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Atari ST (or Amiga) ``.sc68`` tune's voices and notes for a Logic Pro
project: an ``export_deep`` family.

The play is the sc68 2.2.1 player (``stream._render_sc68``: ``sc68 FILE
--track=N``, raw PCM wrapped in a WAV).  ``sc68render`` (the project's own
tool, ``soniqboom/native/sc68render``) is the same player built on the same
sc68 2.2.1 libraries, with a voice mask and a log of the YM-2149's register
writes:

* its play with no option is the sc68 player's to the byte — checked here on
  every export against the render that plays: a tool that differs (another
  sc68, another data folder) leaves the project of the full mix;
* ``--stems`` gives the voices, in one run: an ST tune's YM-2149 voices A, B
  and C — each its share of the play (the chip mixes its voices
  non-linearly: a voice alone is louder than it is in the mix), the three
  adding up to the play — and an STE tune's DMA sound as a fourth track; an
  Amiga tune's four Paula voices, each played alone (Paula mixes them
  linearly);
* ``--log`` gives the YM registers the tune's player writes, at the samples
  they are heard from: the notes (``core/daw/sc68log`` → ``aynotes``).  An
  Amiga tune's notes are read from its voices' sound.

Every track of a disk (``exp.idx``) is played as the play plays it.  No
sc68render, or one older than ``MIN_VERSION``: None (the mix alone).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from fractions import Fraction
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import aynotes, sc68log, sidnotes, timeline

log = logging.getLogger(__name__)

KEY = "sc68"
MIN_VERSION = (1, 0)            # sc68render's --stems and --log
YM_NAMES = ["Voice A", "Voice B", "Voice C"]
DMA_NAME = "STE DMA sound"
PAULA_NAMES = ["Voice 1", "Voice 2", "Voice 3", "Voice 4"]
_TIMEOUT = 600


def claims(track, ext: str) -> bool:
    return ext == ".sc68"


def _tool() -> "str | None":
    """sc68render: the ``sc68render_path`` setting where there is one, else
    on PATH."""
    from soniqboom.api import stream as _s
    return _s._find_renderer(getattr(_s.settings, "sc68render_path", "") or "", "sc68render")


def _version(text: str) -> "tuple[int, int]":
    m = re.search(r"sc68render (\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _data_dir(player: str) -> "str | None":
    """The sc68 player's shared folder (its ``Replay/`` drivers): ``SC68_DATA``
    where it is set, else ``share/sc68`` beside the player's ``bin/`` (the
    player's own built-in path, as Homebrew, install.sh and the Docker image
    install it).  Blocking."""
    env = os.environ.get("SC68_DATA")
    if env:
        return env
    d = Path(os.path.realpath(player)).parent.parent / "share" / "sc68"
    return str(d) if (d / "Replay").is_dir() else None


def _info(text: str, track: int) -> "dict | None":
    """``--info``'s line of ``track``: {"ym": 1, "ste": 0, "amiga": 0, "rate": 50, …}."""
    for line in text.splitlines():
        f = dict(kv.split("=", 1) for kv in line.split() if "=" in kv)
        if f.get("track") == str(track):
            try:
                return {k: int(f[k]) for k in ("ym", "ste", "amiga", "rate")}
            except (KeyError, ValueError):
                return None
    return None


def _same_pcm(a: Path, ref) -> bool:
    """Is WAV ``a``'s audio the reference render's, byte for byte?  Blocking."""
    info = ex._wav_info(a)
    if info is None:
        return False
    tag, ch, rate, bits, off, frames = info
    if (tag, ch, rate, bits, frames) != (ref.tag, ref.channels, ref.rate, ref.bits, ref.frames):
        return False
    step = 1 << 22
    with open(a, "rb") as fa, open(ref.wav, "rb") as fb:
        fa.seek(off)
        fb.seek(ref.offset)
        left = frames * ch * bits // 8
        while left > 0:
            n = min(step, left)
            if fa.read(n) != fb.read(n):
                return False
            left -= n
    return True


async def _run(cmd: "list[str]", out: Path, kind: str) -> None:
    from soniqboom.api import stream as _s
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=_TIMEOUT, kind=kind, require_audio=False)


class _Sc68(export_deep.Deep):
    key = KEY
    unit = "voice"
    what = "sound"
    sound_notes = True              # (an Amiga tune's voices, and an ST's without a log)

    def __init__(self, exp, ref, work: Path, files: "list[Path]", names: "list[str]",
                 lg: "sc68log.Log | None") -> None:
        self.exp, self.ref, self.work = exp, ref, work
        self.files, self.names, self.log = files, names, lg
        self.extra = DMA_NAME if DMA_NAME in names else ""
        if self.extra:
            # (the DMA sound plays chords: no notes read from the sound)
            self.sound_notes = False
        self.engine: "list[tuple[str, str]]" = []
        self.note = ""

    async def stem(self, v: int, out: Path, report) -> bool:
        from soniqboom.core.silence import wav_audible
        await asyncio.to_thread(os.replace, self.files[v], out)
        report(1.0)
        if await asyncio.to_thread(wav_audible, out) is False:
            await asyncio.to_thread(lambda: out.unlink(missing_ok=True))
            return False
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        if self.log is None:
            return None
        ref, lg = self.ref, self.log

        def read() -> timeline.Notes:
            fr, fx, starts = sc68log.frames(lg, ref.rate)
            return aynotes.notes(fr, clock=aynotes.CLOCK_ATARI, fps=sc68log.fps(lg, ref.rate),
                                 rate=ref.rate, frames_total=ref.frames,
                                 scale=Fraction(rate, ref.rate), fx=fx,
                                 starts=lambda i: starts[i])
        notes = await asyncio.to_thread(read)
        if not any(notes.ons):
            return None
        if self.extra:
            # (the STE's DMA sound: no notes — its whole track one region)
            notes.channels += 1
            notes.ons.append([])
            notes.offs.append([])
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [], "free": True,
                "channel_names": [], "inst_labels": list(aynotes.KINDS)}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import forksafe
    player = _s._find_renderer(_s.settings.sc68_path, "sc68")
    tool = _tool()
    if not player or not tool:
        return None
    ver = await asyncio.to_thread(
        lambda: forksafe.run([tool, "--version"], capture_output=True, text=True,
                             timeout=10).stdout)
    if _version(ver) < MIN_VERSION:
        log.info("export %s: sc68render %r has no --stems / --log (%d.%d needed)", exp.id,
                 (ver or "").strip()[:40], *MIN_VERSION)
        return None
    num = _s.sid_wire_tune(exp.idx, 1)              # (the play's track: ``_render_sc68``)
    home = await asyncio.to_thread(_s._sc68_home)
    data = await asyncio.to_thread(_data_dir, player)
    work = exp.work / KEY
    await asyncio.to_thread(lambda: work.mkdir(exist_ok=True))
    tune = work / "tune.sc68"
    await asyncio.to_thread(shutil.copyfile, src, tune)
    base = [tool, str(tune), f"--track={num}", f"--home={home}"] + (
        [f"--data={data}"] if data else [])
    ok = False
    try:
        info = await asyncio.to_thread(
            lambda: forksafe.run(base + ["--info"], capture_output=True, text=True,
                                 timeout=30).stdout)
        hw = _info(info, num)
        if hw is None or (hw["amiga"] and (hw["ym"] or hw["ste"])):
            log.info("export %s: sc68 track %d: no hardware read (%r)", exp.id, num, info[:80])
            return None
        # the play as sc68render plays it is the render that plays, to the byte
        play = work / "play.wav"
        await _run(base + [f"--wav={play}"], play, "SC68")
        same = await asyncio.to_thread(_same_pcm, play, ref)
        await asyncio.to_thread(lambda: play.unlink(missing_ok=True))
        if not same:
            log.info("export %s: sc68render's play isn't the render that plays — the full mix",
                     exp.id)
            return None
        prefix = work / "v"
        stem_any = work / "v.1.wav" if hw["amiga"] else work / "v.A.wav"
        await _run(base + [f"--stems={prefix}"], stem_any, "SC68")
        if hw["amiga"]:
            names, keys = list(PAULA_NAMES), ["1", "2", "3", "4"]
        else:
            names, keys = list(YM_NAMES), ["A", "B", "C"]
            if hw["ste"]:
                names.append(DMA_NAME)
                keys.append("DMA")
        files = [work / f"v.{k}.wav" for k in keys]
        if not all(await asyncio.to_thread(lambda: [f.is_file() for f in files])):
            raise OSError("sc68render --stems left a voice out")
        if hw["ste"]:
            from soniqboom.core.silence import wav_audible
            if await asyncio.to_thread(wav_audible, files[-1]) is False:
                # (an STE disk's track that plays no DMA sound: the YM's voices alone)
                names.pop()
                files.pop()
        lg = None
        if hw["ym"]:
            logf = work / "regs.log"
            try:
                await _run(base + [f"--log={logf}"], logf, "SC68 notes")
                lg = await asyncio.to_thread(
                    lambda: sc68log.parse(logf.read_text("ascii", "replace")))
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001 — the voices alone
                log.info("export %s: no sc68 notes (%s: %s)", exp.id, type(e).__name__, e)
                lg = None
            finally:
                await asyncio.to_thread(lambda: logf.unlink(missing_ok=True))
        d = _Sc68(exp, ref, work, files, names, lg)
        what = ("the Amiga's four Paula voices, each played alone" if hw["amiga"] else
                "the YM-2149's three voices, each its share of the full mix (the chip mixes "
                "them non-linearly: the three add up to it)"
                + (", and the STE's DMA sound" if DMA_NAME in names else ""))
        d.engine = [("Tracks engine", f"{ver.strip()} — the play's sc68 player with a voice "
                                      f"mask: {what}")]
        if lg is not None:
            d.engine.append(("Notes", "the YM-2149 registers the tune's player writes"))
        ok = True
        return d
    finally:
        if not ok:
            await asyncio.to_thread(shutil.rmtree, work, True)
