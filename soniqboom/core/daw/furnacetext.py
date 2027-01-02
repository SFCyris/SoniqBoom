# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A FamiTracker / DefleMask module's channels and notes, as Furnace's
headless player plays it (``api/deep_furnace.py``).

Two of Furnace's own outputs are read:

* its text export (``furnace -txtout FILE``): the sound chips, the
  instruments' names, and per subsong the tick rate, the channel count (the
  order list's columns) and every effect its patterns use;
* the commands its playback sends the chips (``furnace -view commands``,
  on standard output while it renders): ``<tick> | <channel>: NAME(a, b)``
  — ``NOTE_ON(note, volume)``, ``NOTE_OFF``, ``INSTRUMENT(ins, …)`` … at
  the engine tick they were sent in.  The ticks are what the player made
  of the speeds, grooves, jumps, loops and note delays: a note's time is its
  tick at the subsong's tick rate (``notes``).  An effect that changes the
  tick rate itself while the song plays (``Cxxx``, ``F0xx``) would move
  every later tick: such a subsong has no note times here (``timed``).

A note is a ``NOTE_ON`` — an attack; a portamento's or a legato's glide to
another pitch stays in the note it started from.  Its pitch is Furnace's
note number (0: C-0) as a MIDI key 12 higher (A-4 = 69) — moved by the
octaves the channel's instrument is heard away from it, read from the
channel's render (``octave_shifts``: a FamiTracker module's NES pulse sounds
an octave above its note's name) — its instrument the channel's last
``INSTRUMENT``, its volume the one the command carries, as 0..64 of the
loudest the channel plays (each chip counts its own way).  A note less than
a tick before the render's end is none: the song's loop starting again.

Channel names are the systems' own (``channel_names``).  Stdlib only.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from soniqboom.core.daw import timeline

# Furnace's chips (as its text export names them) → their channels' names,
# in Furnace's channel order.  A chip not here: "<chip> 1…n".
CHIPS: "dict[str, tuple[str, list[str]]]" = {
    "NES (Ricoh 2A03)": ("NES", ["Pulse 1", "Pulse 2", "Triangle", "Noise", "DPCM"]),
    "MMC5": ("MMC5", ["Pulse 1", "Pulse 2", "PCM"]),
    "Konami VRC6": ("VRC6", ["VRC6 1", "VRC6 2", "VRC6 Saw"]),
    "Konami VRC7": ("VRC7", [f"FM {i}" for i in range(1, 7)]),
    "Famicom Disk System (chip)": ("FDS", ["FDS"]),
    "Namco 163": ("N163", [f"Channel {i}" for i in range(1, 9)]),
    "Game Boy": ("GB", ["Pulse 1", "Pulse 2", "Wavetable", "Noise"]),
    "Yamaha YM2612 (OPN2)": ("OPN2", [f"FM {i}" for i in range(1, 7)]),
    "Yamaha YM2612 (OPN2) Extended Channel 3": (
        "OPN2", ["FM 1", "FM 2", "FM 3 OP1", "FM 3 OP2", "FM 3 OP3", "FM 3 OP4", "FM 4", "FM 5",
                 "FM 6"]),
    "TI SN76489": ("PSG", ["Square 1", "Square 2", "Square 3", "Noise"]),
    "PC Engine/TurboGrafx-16": ("PCE", [f"Channel {i}" for i in range(1, 7)]),
    "Commodore 64 (SID 6581)": ("SID", [f"Channel {i}" for i in range(1, 4)]),
    "Commodore 64 (SID 8580)": ("SID", [f"Channel {i}" for i in range(1, 4)]),
    "Yamaha YM2151 (OPM)": ("OPM", [f"FM {i}" for i in range(1, 9)]),
    "Yamaha YM2413 (OPLL)": ("OPLL", [f"FM {i}" for i in range(1, 10)]),
    "Neo Geo CD": ("OPNB", ["FM 1", "FM 2", "FM 3", "FM 4", "PSG 1", "PSG 2", "PSG 3",
                            *(f"ADPCM-A {i}" for i in range(1, 7))]),
}
#: effects that change the tick rate while a song plays (Furnace's ``Cxxx``
#: set-Hz — 1 to 1023 Hz: C0xx…C3xx — and ``F0xx`` set-BPM): the commands'
#: ticks are then no clock
RATE_EFFECTS = re.compile(r"C[0-3]|F0")
#: chips whose channels play a wavetable an instrument fills: how many
#: cycles its table holds decides the octave heard (``octave_shifts``)
WAVE_CHIPS = frozenset({"Namco 163", "Famicom Disk System (chip)", "PC Engine/TurboGrafx-16"})
OFF_CMDS = frozenset({"NOTE_OFF", "NOTE_OFF_ENV", "ENV_RELEASE"})
NOTE_LO, NOTE_HI = -12, 115     # Furnace notes that are MIDI keys 0..127
_LOG = re.compile(rb"^\s*(\d+) \| (\d+): ([A-Z0-9_]+)\((-?\d+), (-?\d+)\)\s*$", re.M)


@dataclass
class Subsong:
    name: str
    tick_rate: float
    channels: int                                    # (the order list's columns)
    effects: "set[str]" = field(default_factory=set)  # every effect's first two digits

    @property
    def timed(self) -> bool:
        """Does a tick last the same time all through (no effect changes
        the tick rate)?"""
        return self.tick_rate > 0 and not any(RATE_EFFECTS.fullmatch(e) for e in self.effects)


@dataclass
class Module:
    system: str
    chips: "list[str]"
    instruments: "dict[int, str]"
    subsongs: "list[Subsong]"


def _section(lines: "list[str]", i: int) -> int:
    """The index of the next top-level ``# `` heading after ``i``."""
    j = i + 1
    while j < len(lines) and not lines[j].startswith("# "):
        j += 1
    return j


def read_text(text: str) -> Module:
    """A Furnace text export.  ValueError when it is not one."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "# Furnace Text Export":
        raise ValueError("not a Furnace text export")
    system, chips, instruments, subsongs = "", [], {}, []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line == "# Song Information":
            end = _section(lines, i)
            for s in lines[i + 1:end]:
                if s.startswith("- system:"):
                    system = s.split(":", 1)[1].strip()
            i = end
        elif line == "# Sound Chips":
            end = _section(lines, i)
            chips = [s[2:].strip() for s in lines[i + 1:end] if s.startswith("- ")]
            i = end
        elif line == "# Instruments":
            end = _section(lines, i)
            for s in lines[i + 1:end]:
                m = re.match(r"## ([0-9A-Fa-f]+): ?(.*)$", s)
                if m:
                    instruments[int(m.group(1), 16)] = m.group(2).strip()
            i = end
        elif line == "# Subsongs":
            subsongs = _subsongs(lines[i + 1:])
            break
        else:
            i += 1
    if not chips or not subsongs:
        raise ValueError("the text export names no chips or no subsongs")
    return Module(system, chips, instruments, subsongs)


def _subsongs(lines: "list[str]") -> "list[Subsong]":
    out: "list[Subsong]" = []
    cur: "Subsong | None" = None
    in_orders = False
    for s in lines:
        m = re.match(r"## (\d+): ?(.*)$", s)
        if m:
            cur = Subsong(m.group(2).strip(), 0.0, 0)
            out.append(cur)
            in_orders = False
            continue
        if cur is None:
            continue
        if s.startswith("- tick rate:"):
            try:
                cur.tick_rate = float(s.split(":", 1)[1])
            except ValueError:
                cur.tick_rate = 0.0
        elif s.startswith("orders:"):
            in_orders = True
        elif in_orders and s.startswith("```") and cur.channels:
            in_orders = False
        elif in_orders and "|" in s:
            cur.channels = max(cur.channels, len(s.split("|", 1)[1].split()))
        elif "|" in s and re.match(r"[0-9A-F]{2,} \|", s):
            # a pattern row: "RR |C-4 00 7F 0F06 ....|... .. .. ....|…"
            for cell in s.split("|")[1:]:
                for fx in cell.split()[3:]:
                    if len(fx) == 4 and fx[:2] != "..":
                        cur.effects.add(fx[:2].upper())
    for sub in out:
        if sub.channels <= 0:
            raise ValueError("a subsong of the text export has no order list")
    return out


def _layout(chips: "list[str]", count: int) -> "list[tuple[str, str]] | None":
    """``(chip, channel name)`` per channel, in Furnace's order (``channel_names``);
    None where the chips' channels don't add up to ``count``."""
    known = [CHIPS.get(c) for c in chips]
    unknown = [i for i, k in enumerate(known) if k is None]
    sizes = [len(k[1]) if k else 0 for k in known]
    rest = count - sum(sizes)
    if len(unknown) == 1 and rest > 0:
        name = re.sub(r"\s*\(.*?\)\s*", " ", chips[unknown[0]]).strip() or "Chip"
        known[unknown[0]] = (name, [f"Channel {i}" for i in range(1, rest + 1)])
    elif unknown or rest != 0:
        return None
    out: "list[tuple[str, str]]" = []
    seen: "set[str]" = set()
    for n, (short, names) in enumerate(known):
        for name in names:
            if n and (name in seen or re.fullmatch(r"Channel \d+", name)):
                name = (f"{short} {name.split()[-1]}" if name.startswith("Channel ")
                        else f"{short} {name}")
            seen.add(name)
            out.append((chips[n], name))
    return out


def channel_names(chips: "list[str]", count: int) -> "list[str]":
    """The channels' names: each chip's own, in Furnace's order.  A name an
    earlier channel has, or a bare "Channel n" of any chip but the first,
    gets the chip's short name ("MMC5 Pulse 1", "N163 3").  Where the chips'
    channels don't add up to ``count`` (a chip not in ``CHIPS``, a variant
    with other channels) the unknown chip — when it is the only one — gets
    what is left ("<chip> 1…"), else every channel is "Channel n"."""
    lay = _layout(chips, count)
    return [n for _c, n in lay] if lay else [f"Channel {i}" for i in range(1, count + 1)]


def wave_channels(chips: "list[str]", count: int) -> "set[int]":
    """The channels that play a wavetable an instrument fills (``WAVE_CHIPS``,
    a Game Boy's wave channel) — every channel where the chips' channels
    can't be told apart."""
    lay = _layout(chips, count)
    if lay is None:
        return set(range(count))
    return {i for i, (chip, name) in enumerate(lay)
            if chip in WAVE_CHIPS or (chip == "Game Boy" and name == "Wavetable")}


@dataclass(frozen=True)
class Command:
    tick: int
    channel: int
    name: str
    a: int
    b: int


def read_commands(data: bytes) -> "list[Command]":
    """The commands of ``furnace -view commands`` output (other lines — its
    log — are passed over).  Only the first playback's: a run that renders
    the song again starts at tick 0 again, which ends the list."""
    out: "list[Command]" = []
    last = 0
    for m in _LOG.finditer(data):
        tick = int(m.group(1))
        if tick < last:
            break
        last = tick
        out.append(Command(tick, int(m.group(2)), m.group(3).decode("ascii"),
                           int(m.group(4)), int(m.group(5))))
    return out


def notes(commands: "list[Command]", *, channels: int, tick_rate: float, rate: int,
          frames: int, shifts: "list[dict[int, int]] | None" = None) -> timeline.Notes:
    """Every channel's notes and note-offs (frames at ``rate``; a note less
    than a tick before ``frames`` is left out — the render ends there: at a
    song's end the player starts its loop again, then stops).  A note's ``note`` is libopenmpt's
    (MIDI key + 1), ``inst`` the channel's last instrument (0 before any),
    ``vol`` its volume as 0..64 of the loudest the channel's notes have.
    ``shifts``: per channel, ``{instrument: semitones}`` its notes sound
    away from their names (``octave_shifts``): the MIDI key is the pitch
    heard."""
    out = timeline.Notes(channels, [[] for _ in range(channels)], [[] for _ in range(channels)])
    if tick_rate <= 0:
        raise ValueError("no tick rate")
    inst = [0] * channels
    loud = [0] * channels
    raw: "list[list[tuple[int, int, int, int]]]" = [[] for _ in range(channels)]
    for c in commands:
        if not 0 <= c.channel < channels:
            continue
        frame = round(c.tick * rate / tick_rate)
        if c.name == "INSTRUMENT":
            inst[c.channel] = max(0, c.a)
        elif c.name == "NOTE_ON":
            if not NOTE_LO <= c.a <= NOTE_HI:
                continue                                  # (no pitch: a null note)
            if (frames - frame) * tick_rate < rate:
                continue                                  # (under a tick before the end: never heard)
            loud[c.channel] = max(loud[c.channel], c.b)
            key = c.a + 12 + (shifts[c.channel].get(inst[c.channel], 0)
                              if shifts and c.channel < len(shifts) else 0)
            raw[c.channel].append((frame, max(0, min(127, key)), inst[c.channel], c.b))
        elif c.name in OFF_CMDS and frame < frames:
            out.offs[c.channel].append(frame)
    for ch in range(channels):
        top = loud[ch]
        for frame, key, ins, vol in raw[ch]:
            v = -1 if top <= 0 else max(0, min(64, round(vol * 64 / top)))
            out.ons[ch].append(timeline.Note(frame, key + 1, ins, v))
    return out


def _samples(pcm: bytes):
    """16-bit little-endian PCM as a sequence of ints — without a copy where
    the machine is little-endian."""
    import sys
    if sys.byteorder == "little":
        return memoryview(pcm)[:len(pcm) // 2 * 2].cast("h")
    import array
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    a.byteswap()
    return a


def dmc_level(commands: "list[Command]") -> int:
    """The highest output level (0..127) the song sets the NES's DPCM channel
    to (``NES_DMC``: FamiTracker's Zxx, Furnace's 11xx)."""
    return max([max(0, min(127, c.a)) for c in commands if c.name == "NES_DMC"] + [0])


def dmc_quieting_db(level: int) -> float:
    """How much quieter (dB) a full-volume triangle is in the NES's mix with
    the DPCM channel held at ``level`` than with it at 0 — the 2A03's
    triangle/noise/DPCM mixer (nesdev: tnd = 159.79 / (1 / (t/8227 + n/12241
    + d/22638) + 100))."""
    def tnd(t: float, d: float) -> float:
        s = t / 8227 + d / 22638
        return 0.0 if s <= 0 else 159.79 / (1 / s + 100)
    alone = tnd(15, 0)
    under = tnd(15, level) - tnd(0, level)
    return 20 * math.log10(alone / under) if under > 0 else 0.0


def silent(pcm: bytes, frame_bytes: int, heard: bool) -> bool:
    """Is a channel's render (PCM ``pcm``, 16-bit) nothing to keep: one value
    all through, or — a channel no note plays (``heard`` False) — never
    louder than ``QUIET`` (the click a chip's output makes when it starts, a
    DPCM channel's level set by an effect)."""
    n = len(pcm) // frame_bytes if frame_bytes else 0
    # (n copies of the first frame, not overlapping, can only be all of it)
    if n == 0 or (len(pcm) == n * frame_bytes and pcm.count(pcm[:frame_bytes]) == n):
        return True
    if heard:
        return False
    a = _samples(pcm)
    return max(a) <= QUIET and -min(a) <= QUIET


QUIET = 2048                    # (−24 dBFS: 16-bit)
PITCH_FROM_S, PITCH_TO_S = 0.02, 0.1      # (where after a note its pitch is read)
PITCH_NOTES = 64                # notes a channel's octave is read from, at most
PITCH_MIN, PITCH_AGREE = 8, 0.75


def _period(x, start: int, end: int) -> "float | None":
    """The period (samples) of a simple wave — a pulse, a triangle, a saw:
    one rise a cycle — in ``x[start:end]``, from its rises through the
    middle of its range; None where it isn't one (noise, an arpeggio, a
    wave that rises twice a cycle: rises not evenly spaced)."""
    seg = x[start:end]
    if len(seg) < 64:
        return None
    lo, hi = min(seg), max(seg)
    if hi - lo < 400:
        return None
    a, b = lo + 0.3 * (hi - lo), lo + 0.7 * (hi - lo)
    ups, low = [], False
    for i, v in enumerate(seg):
        if v < a:
            low = True
        elif v > b and low:
            ups.append(i)
            low = False
    if len(ups) < 5:
        return None
    gaps = [q - p for p, q in zip(ups, ups[1:])]
    mean = (ups[-1] - ups[0]) / len(gaps)
    if max(abs(g - mean) for g in gaps) > 0.06 * mean + 1.5:
        return None
    return mean


def _decide(votes: "dict[int | None, int]") -> "int | None":
    read = sum(votes.values())
    if read < PITCH_MIN:
        return None
    best = max((k for k in votes if k is not None), key=lambda k: votes[k], default=None)
    return best if best is not None and votes[best] >= PITCH_AGREE * read else 0


def octave_shifts(x, rate: int, ons: "list[timeline.Note]", *,
                  fallback: bool = True) -> "dict[int, int]":
    """How many semitones — whole octaves — a channel's notes sound away from
    their names, per instrument (``{inst: semitones}``, the ones that sound
    where their names say left out).  Furnace plays some chips' notes an
    octave from their names — their trackers' own way (measured: a NES,
    MMC5 or VRC6 pulse of a FamiTracker module an octave up, a DefleMask
    Game Boy wave channel one down) — and a wavetable instrument sounds
    where its table's length and cycles put it (``wave_channels``).  Read
    from the channel's render ``x`` (one side, 16-bit samples at ``rate``):
    the period of each note's wave where it is a simple one, against the
    note's.  An instrument with at least ``PITCH_MIN`` notes read goes by its
    own (``PITCH_AGREE`` of them saying the same, else 0); one with fewer by
    the channel's — with ``fallback`` (a chip whose waves are its own), else
    its names stand."""
    if not ons:
        return {}
    per: "dict[int, dict[int | None, int]]" = {}
    tried: "dict[int, int]" = {}
    for i, n in enumerate(ons):
        if tried.get(n.inst, 0) >= PITCH_NOTES:
            continue
        tried[n.inst] = tried.get(n.inst, 0) + 1
        end = n.frame + int(PITCH_TO_S * rate)
        if i + 1 < len(ons):
            end = min(end, ons[i + 1].frame)
        p = _period(x, n.frame + int(PITCH_FROM_S * rate), end)
        if p is None:
            continue
        want = rate / (440.0 * 2 ** ((n.note - 1 - 69) / 12))
        d = 12 * math.log2(want / p)                  # (semitones the sound is above the name)
        k = 12 * round(d / 12)
        key = k if abs(d - k) < 0.5 and abs(k) <= 24 else None
        v = per.setdefault(n.inst, {})
        v[key] = v.get(key, 0) + 1
    total: "dict[int | None, int]" = {}
    for v in per.values():
        for k, c in v.items():
            total[k] = total.get(k, 0) + c
    chan = (_decide(total) or 0) if fallback else 0
    out: "dict[int, int]" = {}
    for inst in {n.inst for n in ons}:
        k = _decide(per.get(inst, {}))
        k = chan if k is None else k
        if k:
            out[inst] = k
    return out
