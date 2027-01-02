# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The rows and steps a HivelyTracker tune plays, as ``hvl2wav -n`` logs them
(the vendored replay, ``soniqboom/native/hvl``: ``hvl_StepLog``):

    hvl2wav-steps 1
    rate 44100 / channels 6 / speed 1   (the replay's calls a 50 Hz frame)
    ins I WAVELENGTH NAME               (every instrument, I from 1)
    row FRAME POSITION ROW TEMPO        (a row starts: the output frame)
    step FRAME VOICE NOTE INSTRUMENT TRANSPOSE FX PARAM FXB PARAMB
                                        (a voice's step with a note or an
                                         instrument, when it is played — a
                                         delayed note when its delay is up)
    end FRAMES

A step's note (1…60; C-1 is 1) starts a note — not with tone portamento
(effect 3 or 5), which slides the note sounding to it — on the instrument
it names, else the voice's last one.  Its pitch: the replay plays note N of
a track transposed by T at period ``period_tab[N + T]`` (C-1 is 3424, four
times ProTracker's C-1) through a waveform of ``4 << WAVELENGTH`` samples a
cycle — C-1 sounds C4 (MIDI 60) at wave length 0, an octave lower for each
step of it.  ``Note.note`` is that MIDI key + 1 (``kit.midi_key``'s
numbering); an instrument's performance list may move it further (fixed
notes, its own transposition): not read here.  A volume (effect C, 00–40)
is the note's volume.  Pure; no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from soniqboom.core.daw import timeline

MAGIC = "hvl2wav-steps 1"
TICK_TEMPO = 125.0              # (a row's tick is a 50 Hz frame: a tracker's tempo 125)


@dataclass
class Log:
    rate: int = 44100
    channels: int = 0
    speed: int = 1
    instruments: "list[tuple[int, str]]" = field(default_factory=list)   # (wave length, name)
    rows: "list[timeline.Row]" = field(default_factory=list)
    notes: "timeline.Notes" = field(default_factory=lambda: timeline.Notes(0))
    frames: int = -1


def read(text: str) -> Log:
    """The log ``text``.  ValueError where it isn't one."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != MAGIC:
        raise ValueError("not an hvl2wav step log")
    log = Log()
    named: "dict[int, tuple[int, str]]" = {}
    steps: "list[list[int]]" = []
    for ln in lines[1:]:
        key, _, rest = ln.partition(" ")
        if key == "step":
            steps.append([int(x) for x in rest.split()])
        elif key == "row":
            f, pos, row, tempo = (int(x) for x in rest.split())
            log.rows.append(timeline.Row(f, pos, row, pos, max(1, tempo),
                                         TICK_TEMPO * max(1, log.speed), 4))
        elif key == "ins":
            parts = rest.split(" ", 2)
            named[int(parts[0])] = (int(parts[1]), (parts[2] if len(parts) > 2 else "").strip())
        elif key == "rate":
            log.rate = int(rest)
        elif key == "channels":
            log.channels = int(rest)
        elif key == "speed":
            log.speed = int(rest)
        elif key == "end":
            log.frames = int(rest)
    log.instruments = [named.get(i, (0, "")) for i in range(1, max(named, default=0) + 1)]
    n = log.channels
    log.notes = timeline.Notes(n, [[] for _ in range(n)], [[] for _ in range(n)])
    last = [0] * n
    for frame, voice, note, ins, transpose, fx, fxp, fxb, fxbp in steps:
        if not 0 <= voice < n:
            continue
        if ins:
            last[voice] = ins
        if not note or fx in (3, 5) or fxb in (3, 5) or not last[voice]:
            continue
        wl = log.instruments[last[voice] - 1][0] if last[voice] <= len(log.instruments) else 0
        key = note + transpose - 1 + 60 - 12 * wl
        vol = -1
        for e, p in ((fx, fxp), (fxb, fxbp)):
            if e == 0xC and p <= 0x40:
                vol = p
        log.notes.ons[voice].append(timeline.Note(frame, max(1, min(128, key + 1)),
                                                  last[voice] - 1, vol))
    for ons in log.notes.ons:
        ons.sort(key=lambda x: x.frame)
    return log


def scaled(log: Log, rate: int) -> "tuple[list[timeline.Row], timeline.Notes]":
    """The rows and notes at ``rate``."""
    if rate == log.rate:
        return log.rows, log.notes

    def at(f: int) -> int:
        return round(f * rate / log.rate)
    rows = [timeline.Row(at(r.frame), r.order, r.row, r.pattern, r.speed, r.tempo, r.rpb)
            for r in log.rows]
    n = log.notes
    return rows, timeline.Notes(n.channels,
                                [[timeline.Note(at(x.frame), x.note, x.inst, x.vol) for x in ons]
                                 for ons in n.ons],
                                [[at(f) for f in offs] for offs in n.offs])


def markers(rows: "list[timeline.Row]", grid: timeline.Grid,
            limit: int = 250) -> "list[tuple[int, str]]":
    """``(tick, "Position 003")`` where the play enters a position."""
    out, prev = [], None
    for r in rows:
        if r.order != prev:
            prev = r.order
            out.append((grid.nominal_tick(r.frame), f"Position {r.order:03d}"))
            if len(out) >= limit:
                break
    return out
