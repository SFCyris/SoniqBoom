# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Dreamcast / Naomi DSF tune's notes, from the key log ``dsfrender -n``
writes (1.2 and later; with ``-D``, 1.3, an ``effects`` line too;
soniqboom/native/dsfrender) — for a Logic Pro project (``api/deep_dsf.py``).

The AICA sound chip has 64 slots that the game's own sound driver hands out
as it goes: a slot is no voice.  What a slot plays is — a sample in sound
RAM, by its address and format: an "instrument" here, numbered in the order
the tune first plays it (dsfrender's numbering, its ``-s`` files').

* A note starts at a key-on that starts a slot.  Its key is its pitch
  against the sample's own rate: the chip plays a sample at
  2^OCT x (1 + FNS/1024) times 44,100 samples a second (``ratio``: as
  Highly Theoretical plays it), and a sample's root key is not stored
  anywhere, so a sample played at 44.1 kHz is middle C (MIDI key 60) and
  every octave up or down 12 keys from it.
* Its velocity is its level: the slot's attenuation (TL, 0.375 dB a step)
  and its send (the direct send, else the effect send: 3 dB a step under
  full), at 127 x 10^(-dB/40).  A key-on with neither send is not heard: no
  note.
* It ends where its slot is keyed off, or keyed on for another instrument —
  where that slot is the instrument's latest heard; an instrument whose
  slots overlap (a chord, a ringing tail) has the ends of its latest only.
  Notes of one instrument at the same frame (a chord on several slots) are
  one channel's: a project keeps one of them (``chords`` counts the rest).

Stdlib only.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fractions import Fraction

from soniqboom.core.daw import timeline

RATE = 44100                    # the AICA's output rate: the key log's frames
MIDDLE_C = 60                   # the key of a sample played at its own rate
TL_DB = 0.375                   # dB a step of a slot's total level
SEND_DB = 3.0                   # dB a step of a send level under 15
FORMATS = {0: "16-bit", 1: "8-bit", 2: "ADPCM"}

_HEAD = re.compile(r"# dsfrender (\d+)\.(\d+) key log")


@dataclass(frozen=True)
class KeyOn:
    frame: int
    slot: int
    sa: int                     # the sample's address in sound RAM
    pcms: int                   # its format: 0 16-bit, 1 8-bit, 2 ADPCM
    loop: int
    oct: int                    # 0..15 as the register holds it (8..15: below 0)
    fns: int
    tl: int
    disdl: int
    dipan: int
    dsplevel: int
    dspchan: int
    inst: int


@dataclass
class Log:
    ons: "list[KeyOn]" = field(default_factory=list)
    offs: "list[tuple[int, int]]" = field(default_factory=list)     # (frame, slot)
    events: "list[tuple[int, int, object]]" = field(default_factory=list)  # in log order
    insts: "list[tuple[int, int, int]]" = field(default_factory=list)      # (sa, pcms, peak)
    frames: int = 0
    residual_db: "float | None" = None      # the instruments' files added up against the mix
    worst_db: "float | None" = None         # the same, its worst second
    #: -D (1.3): (samples of the Effects file past 16 bits, its peak); the
    #: measures above are then the dry instruments against the mix's direct output
    effects: "tuple[int, int] | None" = None
    version: "tuple[int, int]" = (0, 0)


def parse(text: str) -> Log:
    """The key log ``dsfrender -n`` wrote.  ValueError when it is not one, or
    it was cut off (no ``end`` line)."""
    lines = text.splitlines()
    m = _HEAD.match(lines[0]) if lines else None
    if not m:
        raise ValueError("not a dsfrender key log")
    log = Log(version=(int(m.group(1)), int(m.group(2))))
    ended = False
    for line in lines[1:]:
        f = line.split()
        if not f:
            continue
        try:
            if len(f) == 16 and f[1] == "on":
                k = KeyOn(int(f[0]), int(f[2]), int(f[3], 16), *(int(x) for x in f[4:6]),
                          *(int(x) for x in f[8:16]))
                log.ons.append(k)
                log.events.append((k.frame, len(log.events), k))
            elif len(f) == 3 and f[1] == "off":
                off = (int(f[0]), int(f[2]))
                log.offs.append(off)
                log.events.append((off[0], len(log.events), off))
            elif len(f) == 5 and f[0] == "inst":
                if int(f[1]) != len(log.insts):
                    raise ValueError("instruments out of order")
                log.insts.append((int(f[2], 16), int(f[3]), int(f[4])))
            elif len(f) == 3 and f[0] == "effects":
                log.effects = (int(f[1]), int(f[2]))
            elif len(f) == 5 and f[0] == "end":
                log.frames = int(f[1])
                if int(f[2]) != len(log.insts):
                    raise ValueError("instrument count")
                log.residual_db = None if f[3] == "-" else float(f[3])
                log.worst_db = None if f[4] == "-" else float(f[4])
                ended = True
                break
            else:
                raise ValueError("unknown line")
        except ValueError as e:
            raise ValueError(f"bad line in a dsfrender key log ({e}): {line[:60]!r}") from None
    if not ended:
        raise ValueError("the dsfrender key log was cut off")
    if any(not 0 <= k.inst < len(log.insts) for k in log.ons):
        raise ValueError("a key-on names an instrument the log doesn't")
    return log


def ratio(oct_: int, fns: int, pcms: int = 0) -> float:
    """How fast the chip plays a sample against its own rate (44.1 kHz), as
    Highly Theoretical's ``generate_samples`` steps it: (FNS ^ 0x400) << (OCT
    ^ 8) over 2^18 — FNS as the register holds its 11 bits (under 0x400:
    1 + FNS/1024) — and an ADPCM sample twice that at OCT 2..7."""
    o = (oct_ & 0xF) ^ 8
    r = ((fns & 0x7FF) ^ 0x400) * 2.0 ** (o - 18)
    if pcms == 2 and o >= 0xA:
        r *= 2
    return r


def key(k: KeyOn) -> int:
    """The MIDI key of a key-on: middle C for the sample's own rate."""
    r = ratio(k.oct, k.fns, k.pcms)
    return 0 if r <= 0 else max(0, min(127, MIDDLE_C + round(12 * math.log2(r))))


def level_db(k: KeyOn) -> "float | None":
    """How far under full level a key-on sounds (dB); None: not heard."""
    send = k.disdl or k.dsplevel
    if not send:
        return None
    return k.tl * TL_DB + (15 - send) * SEND_DB


def velocity(k: KeyOn) -> int:
    db = level_db(k)
    return 0 if db is None else max(1, min(127, round(127 * 10 ** (-db / 40))))


def label(sa: int, pcms: int) -> str:
    """An instrument's sample, as a MIDI part's name ends: "Sample 0C56FC 16-bit"."""
    return f"Sample {sa:06X} {FORMATS.get(pcms, '?')}"


def chords(log: Log) -> int:
    """Heard key-ons of an instrument at a frame another of its heard key-ons
    is at: the notes a project's channel of it doesn't keep."""
    seen: "dict[tuple[int, int], int]" = {}
    for k in log.ons:
        if velocity(k):
            seen[(k.frame, k.inst)] = seen.get((k.frame, k.inst), 0) + 1
    return sum(n - 1 for n in seen.values())


def notes(log: Log, *, voices: "list[int]", rate: int, frames: int) -> timeline.Notes:
    """The notes of the instruments ``voices`` (dsfrender's numbers), a
    channel each in that order, at ``rate`` (frames under ``frames``): a
    note's ``inst`` is its channel, its ``vol`` its velocity (0..127).  Notes
    of one instrument that start at the same frame are in key order (the
    last, the highest, is the one a region is cut for)."""
    index = {v: c for c, v in enumerate(voices)}
    out = timeline.Notes(len(voices), [[] for _ in voices], [[] for _ in voices])
    scale = Fraction(rate, RATE)
    holder: "dict[int, int]" = {}       # slot → the instrument its latest key-on is
    latest: "dict[int, int]" = {}       # instrument → the slot of its latest key-on
    ons: "list[list[tuple[int, int, int]]]" = [[] for _ in voices]
    for frame, _n, ev in sorted(log.events, key=lambda e: (e[0], e[1])):
        at = int(frame * scale)
        if isinstance(ev, KeyOn):
            prev = holder.get(ev.slot)
            if prev is not None and prev != ev.inst and latest.get(prev) == ev.slot:
                if prev in index and at < frames:
                    out.offs[index[prev]].append(at)
                del latest[prev]
            holder[ev.slot] = ev.inst
            vel = velocity(ev)
            if not vel:
                continue                # (not heard: no note, and no note's end)
            latest[ev.inst] = ev.slot
            c = index.get(ev.inst)
            if c is not None and at < frames:
                ons[c].append((at, key(ev), vel))
        else:
            slot = ev[1]
            inst = holder.get(slot)
            if inst is not None and latest.get(inst) == slot:
                if inst in index and at < frames:
                    out.offs[index[inst]].append(at)
                del latest[inst]
    for c, lst in enumerate(ons):
        lst.sort()
        # (libopenmpt's note numbers: 61 is middle C — ``kit.midi_key``)
        out.ons[c] = [timeline.Note(at, k + 1, c, vel) for at, k, vel in lst]
        out.offs[c].sort()
    return out
