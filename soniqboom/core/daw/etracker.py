# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An E-Tracker module (SAM Coupé, its SAA1099's six voices — ``.cop``) for
a Logic Pro project (``api/deep_zx.py``): each voice alone, and its notes.

zxtune123 plays the module; its mixer has no hold on the SAA's voices
(``zxtune.sound.mixer.6.*``: the same bytes with every level 0 — measured),
so a voice alone is the module rewritten so that the five others are never
heard: their pattern data is played as it is — every note, every frequency
the chip is given, the noise and the envelopes the voices share — at the
volume's full attenuation (``mute``).  The voices played one by one add up to
the module played whole, sample for sample (measured on three real files).

The layout, as zxtune r5112 reads it (``Formats::Chiptune::ETracker``):

* a header of five little-endian words — the positions' offset, the
  pattern table's, the samples', the ornaments' … — then
  "ETracker (C) BY ESI."; a compiled module (a player in front of it) is
  found by that text;
* the positions: ``FF`` ends them, ``FE`` marks the loop, a byte ``60``
  and up sets the transposition (byte − 60) of the positions after it, any
  other is a pattern (byte ÷ 3);
* a pattern: six words, each voice's data — commands until a byte ``D2``
  and up (the rows the voice then rests: byte − D2); a pattern ends at the
  first row at which a voice whose turn it is reads ``51`` (64 rows at
  most).  An end mark after a command in a row isn't read here (how zxtune
  goes on from it isn't known: none of the modules at hand has one) — such
  a module is refused (ValueError) and left to its full mix.  Commands: ``72``-``D1`` a note (byte − 72; the key is note +
  transposition + 23 — measured: note 39 sounds 293.4 Hz), ``52``-``71`` a
  sample (the instrument), ``50`` a rest (the voice goes quiet — measured),
  ``30``-``4F`` an ornament, ``2E``/``2F`` the sample's channels swapped,
  ``21``-``2D`` an envelope, ``11``-``20`` the attenuation (0 … 15),
  ``0F``/``10`` the noise, ``00``-``0E`` the speed (byte + 1 frames a row;
  6 to begin with).  50 frames a second.

Stdlib only; pure.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

from soniqboom.core.daw import timeline

MAGIC = b"ETracker (C) BY ESI."
VOICES = 6
FPS = 50
NAMES = [f"Voice {i + 1}" for i in range(VOICES)]
KEY_BASE = 23                       # note 0 (+ transposition) is MIDI 23 (B0)
_END, _ROWS_MAX = 0x51, 64
_QUIET = 0x20                       # attenuation 15: the voice not heard
_SAMPLES = 32


@dataclass
class Module:
    raw: bytes                      # the whole file
    at: int                         # where the module starts in it
    positions: "list[tuple[int, int]]"      # (pattern, transposition)
    table: int                      # the pattern table's offset (module's)
    patterns: "dict[int, tuple[int, ...]]"  # pattern → its six voices' offsets


def find(raw: bytes) -> "int | None":
    """Where the module starts in ``raw`` (after a player, in a compiled
    one), None where there is none."""
    i = raw.find(MAGIC)
    return i - 10 if i >= 10 else None


def parse(raw: bytes) -> Module:
    """The module's positions and patterns.  ValueError for a file that
    isn't one zxtune reads."""
    at = find(raw)
    if at is None:
        raise ValueError("not an E-Tracker module")
    m = raw[at:]
    pos, table = struct.unpack_from("<HH", m, 0)
    positions: "list[tuple[int, int]]" = []
    i, tr = pos, 0
    while True:
        if i >= len(m):
            raise ValueError("E-Tracker positions without an end")
        b = m[i]
        i += 1
        if b == 0xFF:
            break
        if b == 0xFE:
            continue
        if b >= 0x60:
            tr = b - 0x60
        elif b % 3:
            raise ValueError("an E-Tracker position that isn't a pattern")
        else:
            positions.append((b // 3, tr))
    if not positions:
        raise ValueError("an E-Tracker module without positions")
    patterns: "dict[int, tuple[int, ...]]" = {}
    for p, _t in positions:
        if p not in patterns:
            if table + 12 * p + 12 > len(m):
                raise ValueError("an E-Tracker pattern past the module")
            offs = struct.unpack_from("<6H", m, table + 12 * p)
            if any(not 0x1E <= o < len(m) for o in offs):
                raise ValueError("an E-Tracker pattern's data past the module")
            patterns[p] = offs
    return Module(raw, at, positions, table, patterns)


def _rows(m: bytes, offs: "tuple[int, ...]", end: "list[int] | None" = None):
    """A pattern's rows: per row, per voice the commands read (``(offset,
    byte)``).  ``end``: filled with each voice's offset past what the
    pattern reads of it — the end mark a voice whose turn it is reads at the
    last row's end included.  ValueError for an end mark after a command in
    a row."""
    ptr, wait = list(offs), [0] * VOICES
    for _row in range(_ROWS_MAX):
        stop = [wait[v] == 0 and (ptr[v] >= len(m) or m[ptr[v]] == _END) for v in range(VOICES)]
        if any(stop):
            if end is not None:
                end[:] = [ptr[v] + (1 if stop[v] and ptr[v] < len(m) else 0)
                          for v in range(VOICES)]
            return
        row: "list[list[tuple[int, int]]]" = [[] for _ in range(VOICES)]
        for v in range(VOICES):
            if wait[v]:
                wait[v] -= 1
                continue
            while ptr[v] < len(m):
                b = m[ptr[v]]
                row[v].append((ptr[v], b))
                ptr[v] += 1
                if b >= 0xD2:
                    wait[v] = b - 0xD2
                    break
                if b == _END:
                    raise ValueError("an E-Tracker end mark inside a row")
        yield row
    if end is not None:
        end[:] = ptr


def _spans(mod: Module) -> "dict[tuple[int, int], int]":
    """``(pattern, voice) → bytes`` the voice's data of the pattern is read
    over (from its offset)."""
    m = mod.raw[mod.at:]
    out: "dict[tuple[int, int], int]" = {}
    for p, offs in mod.patterns.items():
        end = list(offs)
        for _row in _rows(m, offs, end):
            pass
        for v in range(VOICES):
            out[(p, v)] = end[v] - offs[v]
    return out


def mute(mod: Module, keep: "int | None") -> bytes:
    """The file with only voice ``keep`` heard (None: none; ValueError for a
    module that can't be rewritten so).  Each other
    voice's data of each pattern is copied to the module's end, an
    attenuation of 15 in front of it and every attenuation in it made 15,
    and the pattern pointed at the copy (a voice's data may be another
    voice's too: the original is left as it is)."""
    m = bytearray(mod.raw[mod.at:])
    spans = _spans(mod)
    tail = bytearray()
    made: "dict[tuple[int, int], int]" = {}
    for p, offs in mod.patterns.items():
        for v in range(VOICES):
            if v == keep:
                continue
            key = (offs[v], spans[(p, v)])
            if key not in made:
                data = bytearray(m[offs[v]:offs[v] + spans[(p, v)]])
                for k, b in enumerate(data):
                    if 0x11 <= b <= 0x20:
                        data[k] = _QUIET
                made[key] = len(m) + len(tail)
                # (a pattern that ends at once — its end mark first — stays so)
                tail += (b"" if data[:1] == bytes([_END]) else bytes([_QUIET])) + data
            if made[key] > 0xFFFF:
                raise ValueError("an E-Tracker module too large to rewrite")
            struct.pack_into("<H", m, mod.table + 12 * p + 2 * v, made[key])
    return mod.raw[:mod.at] + bytes(m) + bytes(tail)


def frames(mod: Module) -> int:
    """The module's length in frames, once through (zxtune's)."""
    return _walk(mod, None)


def _walk(mod: Module, out: "list[list[tuple[int, str, int]]] | None") -> int:
    m = mod.raw[mod.at:]
    speed, frame = 6, 0
    for p, tr in mod.positions:
        for row in _rows(m, mod.patterns[p]):
            for v in range(VOICES):
                for _o, b in row[v]:
                    if b >= 0xD2 or b == _END:
                        continue
                    if b < 0x0F:
                        speed = b + 1
                    elif out is None:
                        continue
                    elif b >= 0x72:
                        out[v].append((frame, "note", b - 0x72 + tr))
                    elif b >= 0x52:
                        out[v].append((frame, "sample", b - 0x52))
                    elif b == 0x50:
                        out[v].append((frame, "rest", 0))
                    elif 0x11 <= b <= 0x20:
                        out[v].append((frame, "att", b - 0x11))
            frame += speed
    return frame


def labels() -> "list[str]":
    return [f"Sample {i + 1:02d}" for i in range(_SAMPLES)]


def notes(mod: Module, *, rate: int, frames_total: int, scale=1) -> timeline.Notes:
    """The six voices' notes: a note command's key (MIDI + 1, libopenmpt's)
    at its row's first frame (``rate / FPS`` samples a frame of the render,
    ``frames_total`` its length; ``scale``: the project's frames per frame
    of the render), its sample the instrument (``labels``), its volume the
    attenuation's (15 − it) × 64 ÷ 15; a rest ends the note."""
    ev: "list[list[tuple[int, str, int]]]" = [[] for _ in range(VOICES)]
    _walk(mod, ev)
    out = timeline.Notes(VOICES, [[] for _ in range(VOICES)], [[] for _ in range(VOICES)])
    per = rate / FPS
    for v in range(VOICES):
        att, smp, on = 0, 0, False
        for frame, kind, val in ev[v]:
            at = int(frame * per)
            if at >= frames_total:
                break
            if kind == "att":
                att = val
            elif kind == "sample":
                smp = val
            elif kind == "rest":
                if on:
                    out.offs[v].append(int(at * scale))
                on = False
            else:
                key = max(0, min(127, val + KEY_BASE))
                out.ons[v].append(timeline.Note(int(at * scale), key + 1, smp,
                                                round((15 - att) * 64 / 15)))
                on = True
    return out
