# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sega Dreamcast / Naomi DSF rip (played by dsfrender: Highly
Theoretical's AICA and ARM7) for a Logic Pro project: an ``export_deep``
family.

The AICA's 64 slots are handed out by the game's own sound driver as it
plays, so a slot is no voice; the sample a slot plays is.  A track here is
an instrument — a sample in sound RAM (its address and format), numbered in
the order the tune first plays it: every slot that plays it, with its own
share of the chip's DSP effects (the same program, run apart for it).

The render that plays is ``dsfrender -m SECONDS -f FADE_MS FILE OUT``
(``core/dsf_render.command``).  The tracks come from ONE more run of it
with ``-n`` (the key log: ``core/daw/dsfkeys.py``) and ``-s`` (a file per
instrument) — dsfrender 1.2 and later; its OUT is the play's render again,
byte for byte, which is checked against the render the export holds (the
tracks line up with it to the sample, or there are none: the project of
the full mix).  The run also measures how far the instruments added up
are from the mix, over the tune and in its worst second: the DSP's float
rounding differs when it runs apart, and each file is rounded and clipped
on its own, so they are a little off it (41 to 55 dB under it on the rips
measured); more than ``_RESIDUAL_MAX_DB`` (or ``_WORST_MAX_DB`` in a
second — an instrument's effects starting from a delay memory the mix had
already played out would show there) and there are no tracks.

Where they don't (dsfrender 1.3 and later), a second run with ``-D`` gives
the instruments DRY — their slots' direct output alone — and one more track,
"Effects (reverb / DSP)": the render that plays minus the dry instruments,
sample by sample (dsfrender makes it), so the tracks add up to the mix
exactly.  That is taken only where the dry instruments add up to the mix's
own direct output (made in the same run) within ``_DRY_MAX_DB`` (and
``_DRY_WORST_MAX_DB`` in every second) — the Effects track then holds the
chip's effects and nothing else — and no sample of it is past 16 bits.
Else: the project of the full mix.  The notes are the same either way (the
key-ons don't depend on the DSP).

A tune of more instruments than a project holds (``logic.MAX_TRACKS``), or
than the disk holds files of (each is as long as the mix, 16-bit stereo,
with a gigabyte left free), has no tracks either: instruments are never
merged.

The notes are the key-ons, their key the pitch against the sample's own
rate (no sample states its root key: its own rate is middle C).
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
from soniqboom.core.daw import dsfkeys

log = logging.getLogger(__name__)

KEY = "dsf"
NEED = (1, 2)                   # dsfrender's version with -n and -s
NEED_DRY = (1, 3)               # … and with -D (dry instruments + Effects)
_RESIDUAL_MAX_DB = -30.0        # the instruments added up must be this close to the mix,
_WORST_MAX_DB = -20.0           # and in every second of it (dsfrender's measures)
_EXACT_DB = -90.0               # (closer than this: they are the mix)
_DRY_MAX_DB = -50.0             # -D: the dry instruments against the mix's direct output,
_DRY_WORST_MAX_DB = -40.0       # and in every second of it
EFFECTS = "Effects (reverb / DSP)"
_KEEP_FREE = 1 << 30            # disk left free under the instruments' files
_CHECKED: "dict[tuple, tuple]" = {}  # (binary, mtime, size) → its version

_NOTE = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
         "chip's 64 slots it picks: the track has every slot that plays it, with its own share "
         "of the chip's effects (reverb, echo) — the DSP run apart for each instrument.")
_NOTE_SUM = (" Added together the tracks are the full mix but for a difference {db:.0f} dB below "
             "it (in its worst second {worst:.0f} dB): the effects, run apart, round a little "
             "differently, and each track is rounded and limited on its own.")
_NOTE_EXACT = " Added together the tracks are the full mix."
_NOTE_DRY = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
             "chip's 64 slots it picks: the track has every slot that plays it, dry — without "
             "the chip's effects. “" + EFFECTS + "” is the rest: the full mix minus every "
             "instrument, sample for sample — the chip's effects (reverb, echo) of all of them "
             "together, which on this tune can't be told apart per instrument (run apart they "
             "came to {db:+.0f} dB against the mix). Added together the tracks are the full "
             "mix exactly; the instruments without the effects match the chip's own dry sound "
             "to {dry:.0f} dB.")
_NOTE_PLAIN = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
               "chip's 64 slots it picks: the track has every slot that plays it. This tune "
               "uses none of the chip's effects.")
_NOTE_FX_ONLY = (" {names} {verb} heard through the effects alone: no track and no notes of "
                 "{their} own here — the sound is in “" + EFFECTS + "”.")
_NOTE_CHORDS = (" Where an instrument starts several notes at once ({n:,} notes in this tune), its "
                "track keeps the highest as a note of its own; the others sound in its region.")
_NOTE_KEYS = (" A note's key is its pitch against the sample's own rate, which is middle C: a "
              "sample's real root note isn't stored in the rip.")


def claims(track, ext: str) -> bool:
    from soniqboom.core import dsf_render
    if ext not in dsf_render.DSF_EXTS:
        return False
    fmt = track.get("format") if isinstance(track, dict) else getattr(track, "format", None)
    return ext == ".minidsf" or fmt == "DSF (Dreamcast)"


def _version(binary: str) -> "tuple[int, int]":
    """This dsfrender's version ((0, 0): unknown).  Blocking (its
    ``--version``), asked once per binary."""
    from soniqboom.core import forksafe
    try:
        st = os.stat(binary)
        k = (binary, st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)
    got = _CHECKED.get(k)
    if got is None:
        got = (0, 0)
        try:
            out = forksafe.run([binary, "--version"], capture_output=True, timeout=10).stdout
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            m = re.match(r"dsfrender (\d+)\.(\d+)", out)
            if m:
                got = (int(m.group(1)), int(m.group(2)))
        except (OSError, subprocess.SubprocessError):
            pass
        _CHECKED.clear()
        _CHECKED[k] = got
    return got


def _new_enough(binary: str) -> bool:
    """Does this dsfrender write a key log and the instruments' files (-n,
    -s: 1.2 and later)?  Blocking."""
    return _version(binary) >= NEED


def _stage(exp, work: Path, src: Path) -> "Path | None":
    """The export's copy of the rip and its libraries (``exp.sources``) as a
    folder dsfrender plays from: ``src`` under its own name, the libraries
    beside it as the play's folder holds them.  Blocking."""
    from soniqboom.api import deep_uade
    return deep_uade._stage(exp, work, src)


def _same_render(a: Path, b: Path, ref) -> bool:
    """Is the WAV ``a`` (dsfrender's) the render ``ref`` (at ``b``), sample
    for sample?  Blocking."""
    info = ex._wav_info(a)
    if info is None:
        return False
    tag, ch, rate, bits, off, frames = info
    if (tag, ch, rate, bits, frames) != (ref.tag, ref.channels, ref.rate, ref.bits, ref.frames):
        return False
    step = 1 << 22
    with open(a, "rb") as fa, open(b, "rb") as fb:
        fa.seek(off)
        fb.seek(ref.offset)
        left = frames * ch * bits // 8
        while left > 0:
            n = min(step, left)
            if fa.read(n) != fb.read(n):
                return False
            left -= n
    return True


class _Dsf(export_deep.Deep):
    key = KEY
    unit = "instrument"
    what = "sample"

    def __init__(self, exp, ref, work: Path, keys: dsfkeys.Log, voices: "list[int]",
                 files: Path, effects: bool = False) -> None:
        self.exp, self.ref, self.work, self.keys = exp, ref, work, keys
        self.voices = voices                          # (dsfrender's instrument numbers, heard)
        self.files = files                            # (dsfrender's -s folder)
        self.effects = effects                        # (step 2: dry + the Effects track, last)
        self.extra = EFFECTS if effects else ""
        self.names = [f"Instrument {n + 1:02d}" for n in voices] + ([EFFECTS] if effects else [])
        self.engine: "list[tuple[str, str]]" = []

    async def stem(self, v: int, out: Path, report) -> bool:
        name = "effects.wav" if v == len(self.voices) else f"{self.voices[v]:03d}.wav"
        await asyncio.to_thread(os.replace, self.files / name, out)
        report(1.0)
        return True

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        from soniqboom.core.daw import sidnotes
        notes = await asyncio.to_thread(dsfkeys.notes, self.keys, voices=self.voices,
                                        rate=rate, frames=frames)
        labels = [dsfkeys.label(*self.keys.insts[n][:2]) for n in self.voices]
        if self.effects:
            # (the Effects track: no notes — its whole render one region)
            notes.channels += 1
            notes.ons.append([])
            notes.offs.append([])
            labels.append("Effects")
        return {"grid": sidnotes.grid(rate, frames), "notes": notes, "markers": [],
                "free": True, "channel_names": [], "inst_labels": labels, "vol_max": 127}

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.work, True)


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.core import dsf_render
    binary = dsf_render.binary()
    if not binary or not await asyncio.to_thread(_new_enough, binary):
        return None
    if int(exp.idx or 0) != 0:
        return None                                      # (a rip is one tune)
    from soniqboom.api import stream as _s
    played = _s._RENDERED_BY.get(str(exp.track_id))
    if played and played != dsf_render.RENDERER:
        return None                                      # (zxtune123 played it)
    if (ref.tag, ref.channels, ref.rate, ref.bits) != (1, 2, dsfkeys.RATE, 16):
        return None
    work = exp.work / KEY
    await asyncio.to_thread(work.mkdir, exist_ok=True)
    d = None
    try:
        d = await _prepare(exp, ref, src, binary, work)
        return d
    finally:
        if d is None:
            await asyncio.to_thread(shutil.rmtree, work, True)


async def _run(exp, ref, binary: str, main: Path, seconds: float, fade: float, cap: int,
               out: Path, dry: bool) -> "dsfkeys.Log | None":
    """One dsfrender run of the rip as the play renders it, with the key log
    and the instruments' files (``dry``: -D) into ``out``; its key log, or
    None where it failed or isn't the render that plays."""
    from soniqboom.api import stream as _s
    from soniqboom.core import dsf_render
    keylog, mix = out / "keys.txt", out / "mix.wav"
    await asyncio.to_thread(out.mkdir, exist_ok=True)
    cmd = dsf_render.command(binary, main, mix, seconds, fade)
    cmd[1:1] = ["-n", str(keylog), "-s", str(out), "-k", str(cap), *(["-D"] if dry else [])]
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, mix, timeout=300 + seconds * 6, kind="Export",
                                     require_audio=False)
    except Exception as e:                               # noqa: BLE001 — the mix alone
        log.info("export %s: no DSF instruments (%s)", exp.id, e)
        return None
    if not await asyncio.to_thread(_same_render, mix, ref.wav, ref):
        log.info("export %s: dsfrender's run isn't the render that plays — no instruments", exp.id)
        return None
    await asyncio.to_thread(lambda: mix.unlink(missing_ok=True))
    return dsfkeys.parse(await asyncio.to_thread(keylog.read_text, "utf-8", "replace"))


def _with_effects(keys: dsfkeys.Log) -> bool:
    """Step 1's measure (the instruments with their own effects) within the
    limits?"""
    return (keys.residual_db is not None and keys.worst_db is not None
            and keys.residual_db <= _RESIDUAL_MAX_DB and keys.worst_db <= _WORST_MAX_DB)


def _dry_ok(keys: dsfkeys.Log) -> bool:
    """Step 2's: the dry instruments against the mix's own direct output, and
    an Effects track that fits 16 bits."""
    return (keys.residual_db is not None and keys.worst_db is not None
            and keys.effects is not None and keys.effects[0] == 0
            and keys.residual_db <= _DRY_MAX_DB and keys.worst_db <= _DRY_WORST_MAX_DB)


async def _prepare(exp, ref, src: Path, binary: str, work: Path) -> "_Dsf | None":
    from soniqboom.api import stream as _s
    from soniqboom.core import dsf_render
    from soniqboom.core.daw import logic
    main = await asyncio.to_thread(_stage, exp, work, src)
    if main is None or not await asyncio.to_thread(_s._dsf_is_dreamcast, main):
        return None
    seconds, fade = await asyncio.to_thread(dsf_render.file_plan, main)
    # (as many instruments as a project holds, and as the disk holds files
    # of — a tune of more has none: never a full disk)
    free = (await asyncio.to_thread(shutil.disk_usage, work)).free
    cap = min(logic.MAX_TRACKS, int((free - _KEEP_FREE) // ((seconds + 1) * dsfkeys.RATE * 4)) - 2)
    if cap < 1:
        log.info("export %s: no room for the DSF instruments' files", exp.id)
        return None
    # step 1: each instrument with its own share of the effects
    out = work / "inst"
    keys = await _run(exp, ref, binary, main, seconds, fade, cap, out, dry=False)
    if keys is None:
        return None
    wet = keys
    effects = not _with_effects(keys)
    if effects:
        log.info("export %s: the DSF instruments with their own effects add up to the mix at "
                 "%s dB (worst second %s dB)", exp.id, keys.residual_db, keys.worst_db)
        # step 2: dry instruments + the Effects track (dsfrender 1.3)
        await asyncio.to_thread(shutil.rmtree, out, True)
        if await asyncio.to_thread(_version, binary) < NEED_DRY:
            return None
        out = work / "dry"
        # (one track is the Effects': a tune of as many instruments as a
        # project holds tracks has the mix)
        keys = await _run(exp, ref, binary, main, seconds, fade,
                          min(cap, logic.MAX_TRACKS - 1), out, dry=True)
        if keys is None:
            return None
        if not _dry_ok(keys):
            log.info("export %s: the dry DSF instruments add up to the dry mix at %s dB (worst "
                     "second %s dB, Effects past 16 bits %s) — no instruments", exp.id,
                     keys.residual_db, keys.worst_db, keys.effects and keys.effects[0])
            return None
    voices = [n for n, (_sa, _f, peak) in enumerate(keys.insts) if peak > 0]
    if not voices:
        return None
    dry = wet is not keys
    effects = effects and keys.effects[1] > 0             # (no effects at all: no such track)
    d = _Dsf(exp, ref, work, keys, voices, out, effects=effects)
    if effects:
        d.note = _NOTE_DRY.format(db=wet.residual_db, dry=-keys.residual_db)
        # (an instrument all of whose notes go to the DSP alone has no dry
        # sound: no track — said, not passed over)
        only = ([n for n, (_sa, _f, peak) in enumerate(wet.insts)
                 if peak > 0 and keys.insts[n][2] == 0]
                if len(wet.insts) == len(keys.insts) else [])
        if only:
            one = len(only) == 1
            d.note += _NOTE_FX_ONLY.format(
                names=("Instrument " if one else "Instruments ")
                + ", ".join(f"{n + 1:02d}" for n in only),
                verb="is" if one else "are", their="its" if one else "their")
    elif dry:
        d.note = _NOTE_PLAIN + _NOTE_EXACT              # (dry, and the mix has no effects)
    else:
        d.note = _NOTE + (_NOTE_EXACT if keys.worst_db < _EXACT_DB
                          else _NOTE_SUM.format(db=-keys.residual_db, worst=-keys.worst_db))
    chords = dsfkeys.chords(keys)
    if chords:
        d.note += _NOTE_CHORDS.format(n=chords)
    d.note += _NOTE_KEYS
    dv, _dl = await ex._tool_version("dsfrender", binary)
    d.engine = [("Tracks engine", ex._named("dsfrender", dv)
                 + (" (Highly Theoretical) — the rip played once more, each instrument's slots "
                    "written apart dry, the chip's effects as one track: the mix minus them"
                    if effects else
                    " (Highly Theoretical) — the rip played once more, each instrument's slots "
                    "written apart"
                    if dry else
                    " (Highly Theoretical) — the rip played once more, each instrument's slots "
                    "written apart, the chip's effects run apart for each")),
                ("Notes", "the key-ons the game's sound driver gives the sound chip")]
    log.info("export %s: DSF %d instruments (%d silent)%s, sum vs %s %.1f dB (worst second "
             "%.1f dB), %d key-ons, %d in chords", exp.id, len(voices),
             len(keys.insts) - len(voices), " dry + Effects" if effects else "",
             "dry mix" if dry else "mix", keys.residual_db, keys.worst_db,
             len(keys.ons), chords)
    return d
