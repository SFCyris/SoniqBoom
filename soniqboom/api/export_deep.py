# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Voices, notes and instruments for a Logic Pro project of a tune the
server has no voice mixer for (``api/export_daw.py``, ``kind=logic``).

A tracker module, a SID, a libgme or an AdLib tune gets its tracks from the
voice mixer that plays its Voices tab (``export_audio._STEMS``).  The
families here have none: each reads the tune's own file — its events, the
registers its player writes — and renders the voices itself, for the
export alone.  A family is a module with

    claims(track, ext) -> bool
        Is this tune one of the family's?  By its format name and the
        suffix its render is routed by (``stream._render_ident``;
        ``UADE_NAMED`` for a tune uade plays by its name); reads no file.

    async prepare(exp, track, ref, src, rate) -> Deep | None
        The tune made ready: ``src`` is the copy of its own file the export
        holds (``exp.sources``), ``ref`` the render that plays
        (``export_audio._Ref``), ``rate`` the project's sample rate.  None —
        or any exception but a cancel — where it can't be done here (a tool
        that isn't installed, a file it can't read): the project of the
        full mix is made, as before.

and is listed in ``_FAMILIES``.  What ``prepare`` gives is a ``Deep``:
which of its three parts a family fills is its own matter (``stem`` alone:
a track per voice; with ``timeline``: every note a region and a MIDI note
too; with ``midi_kit``: MIDI tracks of the tune's real notes and
instruments one can play).
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# (module names under soniqboom.api — imported when first asked)
_FAMILIES: "tuple[str, ...]" = ("deep_klm", "deep_goat", "deep_ay", "deep_v2m", "deep_s98",
                                  "deep_furnace", "deep_mdx", "deep_kss", "deep_dsf",
                                  "deep_xmp", "deep_sunvox", "deep_hvl", "deep_zx", "deep_ssf", "deep_nds", "deep_gsf", "deep_psx",
                                  "deep_sc68", "deep_vgm", "deep_uade")


# What ``claims`` is asked with for a tune uade plays by its NAME (an Amiga
# prefix name, a suffix the scan found to be uade's): no suffix of its own.
UADE_NAMED = "uade:"


class Deep:
    """One tune, prepared.  A family subclasses it."""

    key = ""                  # the family in a word: "ay", "v2m" …
    unit = "voice"            # what a track is: "voice" or "channel"
    what = "instrument"       # what a voice's notes are told apart by ("instrument", "waveform" …)
    #: the voices, in track order (``stem``'s ``v`` is an index into it)
    names: "list[str]" = []
    #: About these files' rows of the engine that made the tracks —
    #: ``[("Tracks engine", "zxtune123 r5100 …")]``
    engine: "list[tuple[str, str]]" = []
    #: a sentence for About these files where the tracks don't add up to the
    #: full mix exactly ("" where they do)
    note = ""
    #: where ``timeline`` gives None, may the voices' notes be read from their
    #: own sound (``core/daw/audionotes``)?  Only for voices that play one
    #: note at a time (a chip's): never for a channel that plays chords
    sound_notes = False
    #: a track beside the unit's that has no notes — its name (Dreamcast's
    #: "Effects (reverb / DSP)"): About names it
    extra = ""
    #: set by the export before ``midi_kit``: ``progress(0…1)`` moves its bar
    #: (a family that records instruments calls it as they are made)
    progress = None

    async def stem(self, v: int, out: Path, report) -> bool:
        """Voice ``v`` alone into ``out``: a WAV ffmpeg reads (any rate, 16-bit
        or float, mono or stereo) that starts where the reference render
        starts and is as loud as the voice is in it — the export applies the
        render's gain, resamples and cuts or pads it to the render's length.
        ``report(0…1)`` as it goes.  False where the voice is silent all
        through (no file is kept)."""
        raise NotImplementedError

    async def timeline(self, rate: int, frames: int) -> "dict | None":
        """The voices' notes, for regions cut from the stems at them and MIDI
        notes whose velocity picks a recording — as ``export_daw._sid_timeline``
        gives a SID's:

            {"grid": sidnotes.grid(rate, frames), "notes": timeline.Notes(…),
             "markers": [], "free": True, "channel_names": [],
             "inst_labels": [...]}          # (a note's ``inst`` indexes it)

        ``notes`` has one list per voice of ``names`` (frames at ``rate``).
        None: the tracks are the voices' whole stems.

        With ``"fm": "<who plays them>"`` (e.g. "the YM2608") in the dict the
        MIDI tracks hold the tune's real notes, a track per voice × instrument
        (velocity = the note's level), and their instruments are the family's
        own, recorded alone by ``instruments`` — set it only where
        ``instruments`` can record every instrument the notes use."""
        return None

    async def instruments(self, tl: dict, k, stopped) -> "list[tuple[str, Path]]":
        """The tune's own instruments, playable (for a ``timeline`` with
        ``fm``) — ``export_daw._opl_instruments``' shape: ``[(ZIP member,
        Path)]``, a ``Sampler Instruments/<instrument label>.exs`` and its
        ``Sampler Instruments/Samples/<label>.wav`` per instrument recorded;
        one that can't be recorded is named in ``tl["opl_missing"]``.
        ``k``: the cut kit (``kit.Kit``); ``stopped()``: the export was
        stopped."""
        return []

    async def midi_kit(self, rate: int) -> "dict | None":
        """The tune's real notes as MIDI tracks, with instruments one can
        play and the MIDI file — as ``export_daw._gm_kit`` gives a game MIDI
        song's:

            {"tracks": [(name, [logic MIDI notes])], "extra": [(ZIP member, Path)],
             "instruments": n, "notes": n, "dropped": 0, "synth": "…",
             "general": False, "own": False,
             "cuts": {voice: [note starts, 1/1920 s]}}      # (optional)

        With ``cuts`` a voice's track is cut at its notes (a region from each
        note's start to the next) and the project is the Notes project; the
        MIDI tracks' notes are ``(tick, key, velocity, length)`` at 1920 ticks
        a second.
        ``extra`` holds ``Sampler Instruments/<name>.exs``, their
        ``Sampler Instruments/Samples/<name>.wav`` and ``<exp.base>.mid``;
        ``synth`` names what plays the instruments ("the V2 synthesizer").
        None: no MIDI tracks."""
        return None

    async def close(self) -> None:
        """Whatever ``prepare`` left behind is removed (files under
        ``exp.work`` go with the export)."""


def _modules() -> list:
    return [importlib.import_module(f"soniqboom.api.{name}") for name in _FAMILIES]


def family_of(track) -> "str | None":
    """The family (its module's ``KEY``) that reads ``track``, or None.  Reads
    no file."""
    from soniqboom.api import stream as _s
    try:
        ext, uade_named = _s._render_ident(getattr(track, "path", "") or "", track)
    except Exception:                                   # noqa: BLE001
        return None
    if uade_named:
        ext = UADE_NAMED
    for mod in _modules():
        try:
            if mod.claims(track, ext):
                return mod.KEY
        except Exception:                               # noqa: BLE001
            log.info("export family %s: claims failed", mod.__name__, exc_info=True)
    return None


async def prepare(exp, track, ref, rate: int) -> "Deep | None":
    """The tune prepared by the family that reads it — None where no family
    does, or where it can't be done here (the project of the full mix)."""
    key = family_of(track)
    if key is None or not exp.sources:
        return None
    src = exp.sources[0][1]
    for mod in _modules():
        if mod.KEY != key:
            continue
        try:
            d = await mod.prepare(exp, track, ref, src, rate)
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # noqa: BLE001 — the mix alone
            log.info("export %s: no %s tracks (%s: %s)", exp.id, key, type(e).__name__, e)
            return None
        if d is not None and not d.names:
            await d.close()
            return None
        return d
    return None
