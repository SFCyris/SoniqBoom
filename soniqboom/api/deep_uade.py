# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Amiga tune uade123 plays (TFMX, Future Composer, MED, AHX, Sonic
Arranger, Oktalyzer, SoundMon … — every uade format) for a Logic Pro
project: an ``export_deep`` family.

uade123 has no channel mutes, but its ``--write-audio`` dump holds what
Paula played on each of its four channels, the registers the player wrote
and uade's own output samples (``core/daw/paula.py``).  One more uade run of
the tune — as the play runs it: the same staging, player, subsong and
options — writes the dump into a FIFO; ``paula.split`` rebuilds each channel
from it as uade's resampler does, lines it up with the render that plays
(by uade's output samples in the dump, which are that render's) and writes
the four channels, placed as Paula places them (1 and 4 left, 2 and 3
right).  They add up to the render exactly — with the LED filter on, to its
rounding.  Where they don't line up with the render that plays (another
engine played it, another uade build made it), there are no channels: the
project of the full mix.

The notes are the channels' DMA starts — and, for synth players that keep
DMA running, volume rises and period jumps — at the period's key on the
ProTracker grid, the sample address being the instrument
(``paula.notes``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import shutil
from fractions import Fraction
from pathlib import Path, PurePosixPath

from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import paula

log = logging.getLogger(__name__)

KEY = "uade"
_SAME_MIN = 0.999               # the render's frames the channels must add up to exactly
_NO_DUMP: "dict[tuple, bool]" = {}   # (binary, mtime) → this uade build can't --write-audio


def claims(track, ext: str) -> bool:
    """A tune uade123 plays: a uade-named one (``export_deep.family_of``
    asks those with ``export_deep.UADE_NAMED``) or one of uade's own suffixes but
    HivelyTracker's (hvl2wav plays those) — as ``stream._endless_family``
    tells them."""
    from soniqboom.api import stream as _s
    return ext == export_deep.UADE_NAMED or (ext in _s._UADE_EXTS and ext != ".hvl")


def _okt_split(path: Path) -> "list[int]":
    """The Paula channels an Oktalyzer module plays two of its voices on
    (its ``CMOD`` chunk) — mixed by its player: they can't be split
    further.  [] for anything else.  Blocking."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(24)
    except OSError:
        return []
    if head[:8] != b"OKTASONG" or head[8:12] != b"CMOD":
        return []
    return [c for c in range(4) if int.from_bytes(head[16 + 2 * c:18 + 2 * c], "big") & 1]


def _stage(exp, work: Path, src: Path) -> "Path | None":
    """The export's copy of the tune's files (``exp.sources``: ``Source/…``
    names, as the play's folder holds them) as a folder uade can play from —
    the copy of ``src`` under its own name, its companions beside it.
    Blocking."""
    root = work / "src"
    main = None
    for member, f in exp.sources:
        parts = PurePosixPath(str(member)).parts
        if parts[:1] == ("Source",):
            parts = parts[1:]
        if not parts or any(p in ("", ".", "..") or "/" in p or "\\" in p for p in parts):
            continue
        dst = root.joinpath(*parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(f, dst)
        except OSError:
            shutil.copyfile(f, dst)
        if Path(f) == Path(src) and main is None:
            main = dst
    return main


async def _dump(binary: str, path: Path, idx: int, base: int, ref, outs: "list[Path]",
                work: Path) -> "paula.Split | None | bool":
    """uade123's run of the tune with ``--write-audio`` into a FIFO, read by
    ``paula.split`` as it is written (where there is no FIFO: into a file
    under ``work``, read after).  False: this uade build can't dump."""
    from soniqboom.api import stream as _s
    from soniqboom.core import forksafe
    secs = ref.frames / ref.rate
    fifo = hasattr(os, "mkfifo")
    dump = work / "paula.dump"
    rfd = wfd = -1
    reader = None
    proc = None
    stop: list = []
    err = b""
    layout = (ref.offset, ref.frames)

    def read_fd(fd: int) -> paula.Split:
        with os.fdopen(fd, "rb", buffering=0) as fh:
            try:
                return paula.split(fh, ref.wav, layout, outs, stop=lambda: bool(stop))
            except BaseException:
                while fh.read(1 << 16):                  # (never leave uade blocked)
                    pass
                raise

    cmd = [binary, "-1", "--filter=A1200", *_s._render_options.UADE_STEREO_ARGS,
           "-e", "wav", "-f", os.devnull, f"--write-audio={dump}",
           *_s._uade_formats.player_args(path, binary), *_s._uade_subsong_arg(idx, base),
           "-t", str(int(math.ceil(secs)) + 2), "--", path.name]
    if not fifo and shutil.disk_usage(work).free < (1 << 30) + int(secs * 3 * 1024 * 1024):
        return None                                      # (no room for the dump: ~2.4 MB a second)
    try:
        if fifo:
            os.mkfifo(dump, 0o600)
            rfd = os.open(dump, os.O_RDONLY | os.O_NONBLOCK)
            wfd = os.open(dump, os.O_WRONLY | os.O_NONBLOCK)
            os.set_blocking(rfd, True)
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            async with _s._render_sem:
                if fifo:
                    reader = asyncio.ensure_future(asyncio.to_thread(read_fd, rfd))
                    rfd = -1                             # (the reader owns it)
                proc = await forksafe.spawn(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                            stderr=asyncio.subprocess.PIPE,
                                            cwd=_s._uade_cwd(path))
                try:
                    _o, err = await asyncio.wait_for(proc.communicate(), 120 + 2 * secs)
                except asyncio.TimeoutError:
                    log.info("uade channels: %s timed out", path.name)
                    return None
        if fifo:
            os.close(wfd)
            wfd = -1
            res = await reader
            reader = None
        else:
            def read_file() -> paula.Split:
                with open(dump, "rb") as fh:
                    return paula.split(fh, ref.wav, layout, outs)
            res = await asyncio.to_thread(read_file)
        if res.dump_bytes <= len(paula.MAGIC):
            return False if _s._uade_vu_cannot_dump(err) else None
        return res
    finally:
        stop.append(True)
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        if wfd >= 0:
            os.close(wfd)                                # (→ the reader's end)
        if rfd >= 0:
            os.close(rfd)
        if reader is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(reader), timeout=30.0)
        with contextlib.suppress(OSError):
            dump.unlink()


class _Uade(export_deep.Deep):
    sound_notes = True          # (should its own notes fail: read from the voices' sound)
    key = KEY
    unit = "channel"
    what = "sample"

    def __init__(self, exp, ref, res: paula.Split, outs: "list[Path]",
                 mixed: "list[int]" = ()) -> None:
        self.exp, self.ref, self.res, self.outs = exp, ref, res, outs
        self.mixed = list(mixed)            # (channels a player mixes voices into: no notes)
        self.names = [f"Channel {c + 1} ({paula.SIDE[c]})" for c in range(4)]
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        if not self.res.heard[v]:
            return False
        await asyncio.to_thread(os.replace, self.outs[v], out)
        report(1.0)
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        res, ref = self.res, self.ref
        if res.events_dropped:
            return None

        def read():
            return paula.notes(res.events(), rate=ref.rate, frames=min(res.frames, ref.frames),
                               scale=Fraction(rate, ref.rate))
        notes, labels = await asyncio.to_thread(read)
        for c in range(4):
            if not res.heard[c] or c in self.mixed:
                notes.ons[c], notes.offs[c] = [], []     # (no track, or its notes can't be told apart)
        if not any(notes.ons):
            return None
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [],
                "free": True, "channel_names": [], "inst_labels": labels}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.exp.work / KEY, True)


def _note(res: paula.Split, ref, okt: "list[int]", mixed: "list[int]") -> str:
    """About these files' sentence on how the channels add up to the mix —
    what this export measured."""
    out = ("Each channel is what uade's Paula played on it, rebuilt from a second uade123 run "
           "(its --write-audio dump) as uade's own resampler makes its output")
    led = res.led / max(1, res.compared)
    bad = res.compared - res.same
    if bad <= 0:
        out += ": the four channels add up to the full mix exactly, sample for sample."
    else:
        db = res.residual_db()
        out += (f": the four channels add up to the full mix but for {bad:,} of its "
                f"{res.compared:,} samples" + (f" ({db:.0f} dB below it)." if db is not None else "."))
    if res.led:
        part = f"{led:.0%}" if led >= 0.005 else "a moment"
        out += (f" The Amiga's LED filter was on for {part} of the tune: there each channel "
                "went through uade's model of it, rounded so that they still add up.")
    if okt:
        chans = " and ".join(str(c + 1) for c in okt)
        out += (f" Channel{'s' if len(okt) > 1 else ''} {chans} each carry two of the "
                "module's eight voices, mixed by its player: they can't be split further,"
                " and have no notes.")
    rest = [c for c in mixed if c not in okt]
    if rest:
        chans = " and ".join(str(c + 1) for c in rest)
        out += (f" Channel{'s' if len(rest) > 1 else ''} {chans} carr{'y' if len(rest) > 1 else 'ies'}"
                " several voices the player mixes itself: they can't be split further, and"
                " have no notes.")
    return out


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.api import stream as _s
    binary = _s._find_renderer(_s.settings.uade123_path, "uade123")
    if not binary:
        return None
    try:
        st = await asyncio.to_thread(os.stat, binary)
        build = (binary, st.st_mtime_ns)
    except OSError:
        return None
    if _NO_DUMP.get(build) or _s.uade_vu_unavailable_reason() == "unsupported":
        return None
    # (uade's render: 16-bit stereo at its own rate — what the dump's output samples are)
    if (ref.rate, ref.bits, ref.channels, ref.tag) != (paula.RATE, 16, 2, 1):
        return None
    played = _s._RENDERED_BY.get(str(exp.track_id))
    if played and played != "uade123":
        return None                                      # (milkyrender, mlrender … played it)
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    d = None
    try:
        d = await _prepare(exp, track, ref, src, binary, build, work)
        return d
    finally:
        if d is None:
            await asyncio.to_thread(shutil.rmtree, work, True)     # (its channels' files)


async def _prepare(exp, track, ref, src: Path, binary: str, build: tuple,
                   work: Path) -> "_Uade | None":
    from soniqboom.api import stream as _s
    main = await asyncio.to_thread(_stage, exp, work, src)
    if main is None:
        return None
    outs = [work / f"ch{c + 1}.wav" for c in range(4)]
    async with _s._xpk_unpacked(main) as play:
        if await _s._pb(_s._soundmon1_route, play):
            return None                                  # (soundmonrender plays it)
        base = await _s._uade_resolve_base(exp.track_id, track, play, exp.idx)
        ml, _plays = await _s._musicline_route(play, exp.idx, base)
        if ml:
            return None                                  # (mlrender plays it)
        okt = await asyncio.to_thread(_okt_split, play)
        res = await _dump(binary, play, exp.idx, base, ref, outs, work)
    if res is False:
        _NO_DUMP[build] = True
        log.info("export %s: this uade123 can't --write-audio — no channels", exp.id)
        return None
    if res is None or not res.aligned or not res.compared:
        log.info("export %s: uade's dump isn't the render that plays — no channels", exp.id)
        return None
    if res.same < _SAME_MIN * res.compared:
        log.info("export %s: uade's channels match the render in %d of %d samples — no channels",
                 exp.id, res.same, res.compared)
        return None
    if not any(res.heard):
        return None
    mixed = sorted(set(okt) | set(await asyncio.to_thread(
        lambda: paula.streamed(res.events(), rate=ref.rate, frames=res.frames))))
    d = _Uade(exp, ref, res, outs, mixed)
    d.note = _note(res, ref, okt, mixed)
    uv, ul = await ex._tool_version("uade123", binary)
    d.engine = [("Tracks engine", ex._named("uade123", uv, ul)
                 + " — Paula's four channels from its --write-audio dump, one per track")]
    log.info("export %s: uade channels lined up at %+d, %d/%d samples exact, LED %d, "
             "dump %.0f MB", exp.id, res.offset, res.same, res.compared, res.led,
             res.dump_bytes / 1e6)
    return d
