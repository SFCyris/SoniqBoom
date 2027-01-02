# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sega Saturn SSF rip for a Logic Pro project: an ``export_deep`` family.

An SSF plays through zxtune123 (``stream._render_psf``), whose Saturn
emulation is Highly Theoretical: its SCSP sound chip and the 68000 beside it
(C68K).  dsfrender 1.4 (soniqboom/native/dsfrender) builds the same code and
plays a Saturn rip too — the same render, sample for sample (measured on
every test rip, fade included) — and its key log and per-instrument files
(``-n`` / ``-s`` / ``-D``) are the Dreamcast family's (``deep_dsf``): the
SCSP's 32 slots are handed out by the game's sound driver as it plays, so a
track is an instrument — a sample in sound RAM, whichever slots play it —
and the notes are the key-ons (``core/daw/dsfkeys.py``).

dsfrender's run is checked against the render the export holds (zxtune123's)
byte for byte: the tracks line up with it to the sample, or there are none
(the project of the full mix).  The steps are ``deep_dsf``'s: each
instrument with its own share of the chip's effects (DSP) where they add up
to the mix within its limits; else the instruments dry plus one track
"Effects (reverb / DSP)" — the mix minus them, so the tracks add up to it
exactly; else the mix alone.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from soniqboom.api import deep_dsf
from soniqboom.api import export_audio as ex
from soniqboom.api import export_deep
from soniqboom.core.daw import dsfkeys

log = logging.getLogger(__name__)

KEY = "ssf"
NEED = (1, 4)                   # dsfrender's version that plays a Saturn rip
SSF_EXTS = frozenset({".ssf", ".minissf"})
PLAYED_BY = "zxtune123"         # (the play's renderer: ``stream._RENDERED_BY``)

_NOTE = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
         "Saturn sound chip's 32 slots it picks: the track has every slot that plays it, with "
         "its own share of the chip's effects (reverb, echo) — the effects run apart for each "
         "instrument.")
_NOTE_DRY = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
             "Saturn sound chip's 32 slots it picks: the track has every slot that plays it, "
             "dry — without the chip's effects. “" + deep_dsf.EFFECTS + "” is the rest: the full "
             "mix minus every instrument, sample for sample — the chip's effects (reverb, echo) of "
             "all of them together, which on this tune can't be told apart per instrument (run "
             "apart they came to {db:+.0f} dB against the mix). Added together the tracks are the "
             "full mix exactly; the instruments without the effects match the chip's own dry "
             "sound to {dry:.0f} dB.")
_NOTE_PLAIN = ("Each instrument is a sample the game's sound driver plays, on whichever of the "
               "Saturn sound chip's 32 slots it picks: the track has every slot that plays it. "
               "This tune uses none of the chip's effects.")
_ENGINE = (" (Highly Theoretical: the Saturn's sound chip and 68000, the emulation zxtune123 "
           "plays it with — its render is the play's, sample for sample) — the rip played once "
           "more, each instrument's slots written apart")


def claims(track, ext: str) -> bool:
    return ext in SSF_EXTS


def _is_saturn(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"PSF\x11"
    except OSError:
        return False


class _Ssf(deep_dsf._Dsf):
    key = KEY


async def prepare(exp, track, ref, src: Path, rate: int) -> "export_deep.Deep | None":
    from soniqboom.core import dsf_render
    binary = dsf_render.binary()
    if not binary or await asyncio.to_thread(deep_dsf._version, binary) < NEED:
        return None                                      # (a dsfrender without the Saturn)
    if int(exp.idx or 0) != 0:
        return None                                      # (a rip is one tune)
    from soniqboom.api import stream as _s
    played = _s._RENDERED_BY.get(str(exp.track_id))
    if played and played != PLAYED_BY:
        return None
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


async def _prepare(exp, ref, src: Path, binary: str, work: Path) -> "_Ssf | None":
    from soniqboom.core import dsf_render
    from soniqboom.core.daw import logic
    main = await asyncio.to_thread(deep_dsf._stage, exp, work, src)
    if main is None or not await asyncio.to_thread(_is_saturn, main):
        return None
    # (the play's length and fade, as ``_render_psf`` cuts and fades it: its
    # plan is dsf_render's.  Should the export's render be of another length
    # — say zxtune123's own, for a rip without a length tag — dsfrender's run
    # isn't byte for byte the play's, and ``deep_dsf._run`` refuses it: the
    # project of the mix)
    seconds, fade = await asyncio.to_thread(dsf_render.file_plan, main)
    free = (await asyncio.to_thread(shutil.disk_usage, work)).free
    cap = min(logic.MAX_TRACKS,
              int((free - deep_dsf._KEEP_FREE) // ((seconds + 1) * dsfkeys.RATE * 4)) - 2)
    if cap < 1:
        log.info("export %s: no room for the SSF instruments' files", exp.id)
        return None
    # step 1: each instrument with its own share of the effects
    out = work / "inst"
    keys = await deep_dsf._run(exp, ref, binary, main, seconds, fade, cap, out, dry=False)
    if keys is None:
        return None
    wet = keys
    effects = not deep_dsf._with_effects(keys)
    if effects:
        log.info("export %s: the SSF instruments with their own effects add up to the mix at "
                 "%s dB (worst second %s dB)", exp.id, keys.residual_db, keys.worst_db)
        # step 2: dry instruments + the Effects track
        await asyncio.to_thread(shutil.rmtree, out, True)
        out = work / "dry"
        keys = await deep_dsf._run(exp, ref, binary, main, seconds, fade,
                                   min(cap, logic.MAX_TRACKS - 1), out, dry=True)
        if keys is None:
            return None
        if not deep_dsf._dry_ok(keys):
            log.info("export %s: the dry SSF instruments add up to the dry mix at %s dB (worst "
                     "second %s dB, Effects past 16 bits %s) — no instruments", exp.id,
                     keys.residual_db, keys.worst_db, keys.effects and keys.effects[0])
            return None
    voices = [n for n, (_sa, _f, peak) in enumerate(keys.insts) if peak > 0]
    if not voices:
        return None
    dry = wet is not keys
    effects = effects and keys.effects[1] > 0             # (no effects at all: no such track)
    d = _Ssf(exp, ref, work, keys, voices, out, effects=effects)
    if effects:
        d.note = _NOTE_DRY.format(db=wet.residual_db, dry=-keys.residual_db)
        only = ([n for n, (_sa, _f, peak) in enumerate(wet.insts)
                 if peak > 0 and keys.insts[n][2] == 0]
                if len(wet.insts) == len(keys.insts) else [])
        if only:
            one = len(only) == 1
            d.note += deep_dsf._NOTE_FX_ONLY.format(
                names=("Instrument " if one else "Instruments ")
                + ", ".join(f"{n + 1:02d}" for n in only),
                verb="is" if one else "are", their="its" if one else "their")
    elif dry:
        d.note = _NOTE_PLAIN + deep_dsf._NOTE_EXACT
    else:
        d.note = _NOTE + (deep_dsf._NOTE_EXACT if keys.worst_db < deep_dsf._EXACT_DB
                          else deep_dsf._NOTE_SUM.format(db=-keys.residual_db,
                                                         worst=-keys.worst_db))
    chords = dsfkeys.chords(keys)
    if chords:
        d.note += deep_dsf._NOTE_CHORDS.format(n=chords)
    d.note += deep_dsf._NOTE_KEYS
    dv, _dl = await ex._tool_version("dsfrender", binary)
    d.engine = [("Tracks engine", ex._named("dsfrender", dv) + _ENGINE
                 + (" dry, the chip's effects as one track: the mix minus them" if effects
                    else "" if dry else ", the chip's effects run apart for each")),
                ("Notes", "the key-ons the game's sound driver gives the sound chip")]
    log.info("export %s: SSF %d instruments (%d silent)%s, sum vs %s %.1f dB (worst second "
             "%.1f dB), %d key-ons, %d in chords", exp.id, len(voices),
             len(keys.insts) - len(voices), " dry + Effects" if effects else "",
             "dry mix" if dry else "mix", keys.residual_db, keys.worst_db,
             len(keys.ons), chords)
    return d
