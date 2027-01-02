# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The rows a module libxmp plays passes, as ``xmprender -g`` logs them
(soniqboom/native/xmprender, 1.1): the output frame each row starts at and
the events of its pattern row — what ``core/daw/timeline.py`` reads from
libopenmpt for a tracker module, here from libxmp's own play:

    xmprender-rows 1
    rate 44100
    channels 4
    vol_base 64
    ins 1 Bass                        (every instrument, numbered from 1)
    row FRAME ORDER PATTERN ROW SPEED BPM
    ev CHANNEL NOTE INS VOL FXT FXP F2T F2P
    …
    end FRAMES

An event's NOTE is libxmp's key (0 none, 1… — 49 is ProTracker's C-1, as
libopenmpt numbers it too), 0x81 / 0x82 / 0x83 a key off, cut or fade; INS
from 1 (0: none); VOL the volume column + 1 (0: none), on a scale of
``vol_base``.  ``read`` gives ``timeline.Row``s (libxmp has no rows per
beat: a row is a sixteenth note) and the notes as ``timeline.Notes``, as
``timeline.read_notes`` gives a tracker module's: a note with no instrument
number plays the channel's last one, one before any is named is no
note-on.  Pure; no I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from soniqboom.core.daw import timeline

MAGIC = "xmprender-rows 1"
KEY_OFF, KEY_CUT, KEY_FADE = 0x81, 0x82, 0x83
NOTE_MAX = 121                  # (XMP_MAX_KEYS)


@dataclass
class Log:
    rate: int = 44100
    channels: int = 0
    vol_base: int = 64
    instruments: "list[str]" = field(default_factory=list)     # (index 0: instrument 1)
    rows: "list[timeline.Row]" = field(default_factory=list)
    notes: "timeline.Notes" = field(default_factory=lambda: timeline.Notes(0))
    frames: int = -1            # the frames the play lasted ("end"); -1: the log is cut short


def read(text: str) -> Log:
    """The log ``text``.  ValueError where it isn't one."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != MAGIC:
        raise ValueError("not an xmprender row log")
    log = Log()
    named: "dict[int, str]" = {}
    last: "list[int]" = []
    frame = 0
    for ln in lines[1:]:
        key, _, rest = ln.partition(" ")
        if key == "ev":
            f = rest.split()
            c, note, ins, vol = int(f[0]), int(f[1]), int(f[2]), int(f[3])
            if not 0 <= c < log.channels:
                continue
            if ins:
                last[c] = ins
            if 1 <= note <= NOTE_MAX:
                if not last[c]:
                    continue
                v = -1
                if vol:
                    v = min(64, round((vol - 1) * 64 / max(1, log.vol_base)))
                log.notes.ons[c].append(timeline.Note(frame, note, last[c] - 1, v))
            elif note in (KEY_OFF, KEY_CUT, KEY_FADE):
                log.notes.offs[c].append(frame)
        elif key == "row":
            f = [int(x) for x in rest.split()]
            frame = f[0]
            log.rows.append(timeline.Row(frame, f[1], f[3], f[2], f[4], float(f[5]), 4))
        elif key == "ins":
            num, _, name = rest.partition(" ")
            named[int(num)] = "" if name.strip() == "-" else name.strip()
        elif key == "rate":
            log.rate = int(rest)
        elif key == "channels":
            log.channels = int(rest)
            log.notes = timeline.Notes(log.channels, [[] for _ in range(log.channels)],
                                       [[] for _ in range(log.channels)])
            last = [0] * log.channels
        elif key == "vol_base":
            log.vol_base = int(rest)
        elif key == "end":
            log.frames = int(rest)
    log.instruments = [named.get(i, "") for i in range(1, max(named, default=0) + 1)]
    return log


def scaled(log: Log, rate: int) -> "tuple[list[timeline.Row], timeline.Notes]":
    """The rows and notes at ``rate`` (frames moved from the log's rate)."""
    if rate == log.rate:
        return log.rows, log.notes

    def at(f: int) -> int:
        return round(f * rate / log.rate)
    rows = [timeline.Row(at(r.frame), r.order, r.row, r.pattern, r.speed, r.tempo, r.rpb)
            for r in log.rows]
    n = log.notes
    notes = timeline.Notes(n.channels,
                           [[timeline.Note(at(x.frame), x.note, x.inst, x.vol) for x in ons]
                            for ons in n.ons],
                           [[at(f) for f in offs] for offs in n.offs])
    return rows, notes
