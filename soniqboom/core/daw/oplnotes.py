# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An AdLib / OPL tune's notes and instruments, from what its player writes
to the chip.

Whatever the file format (CMF, ROL, AdLib MIDI, a tracker's own …), an AdLib
tune is register writes to an OPL chip: an instrument is the operator
registers of a channel, a note the channel's key-on bit with a frequency.
``oplvoices -n`` (1.2 and later; soniqboom/native/oplvoices) writes them
down with the frame each is made at; ``read`` follows them:

* a **note** starts where a channel's key-on bit is set (the percussion of
  rhythm mode: where its bit in register BD is), with the pitch of the
  channel's frequency registers, and ends where the bit is cleared;
* a held note whose frequency moves to another key and stays (``HOLD_S``)
  is a new note too: a melody played without lifting the key;
* its **instrument** (``Patch``) is what the channel's two operators hold
  then, with the chip's tremolo and vibrato depth — all of it but the level
  of what is heard (the carrier's; both operators' where they are added),
  which is the note's loudness (velocity).  The same registers on another
  channel are the same instrument.  A rhythm-mode drum is an instrument by
  its kind and its operator, whatever the rhythm channels are tuned to.

``sampling`` writes an instrument's notes as a register file of its own (a
DOSBox OPL capture, which the same player and emulator render): each key at
the levels the tune plays it, one after the other — for a Sampler instrument
one can play (``core/daw/patches.zones`` cuts it).

Two-operator voices only: a four-operator OPL3 voice is read as its two
halves.

Stdlib only.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from fractions import Fraction

from soniqboom.core.daw import patches, timeline

CHIP_RATE = 49716               # the OPL's own sample rate: its frequency numbers are of it
_OPS = (0x00, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x10, 0x11, 0x12)     # a channel's first operator
# rhythm mode: (bit of BD, name, channel, operators, General MIDI drum key)
_DRUMS = ((0x10, "Bass drum", 6, (0x10, 0x13), 36), (0x08, "Snare drum", 7, (0x14,), 38),
          (0x04, "Tom-tom", 8, (0x12,), 45), (0x02, "Cymbal", 8, (0x15,), 49),
          (0x01, "Hi-hat", 7, (0x11,), 42))
_OP_REGS = (0x20, 0x40, 0x60, 0x80, 0xE0)


@dataclass(frozen=True)
class Patch:
    kind: str                   # "" (a two-operator voice) or a rhythm-mode drum's name
    regs: "tuple[tuple[int, int], ...]"   # (register, value) on channel 1 — a drum's: its own


@dataclass
class Song:
    notes: timeline.Notes       # ``inst``: index into ``patches``; ``vol``: the velocity, 1 … 127
    patches: "list[Patch]" = field(default_factory=list)
    # (patch, key) → the frequency registers (A0, B0 without key-on) it is played with
    pitch: "dict[tuple[int, int], tuple[int, int]]" = field(default_factory=dict)
    # (patch, key, velocity) → its levels (the carrier's TL, 0 loudest … 63 — and the
    # modulator's where both operators are heard) and the seconds it is held
    level: "dict[tuple[int, int, int], tuple[int, int | None]]" = field(default_factory=dict)
    held: "dict[tuple[int, int, int], float]" = field(default_factory=dict)
    # a drum → the rhythm channels' frequency registers it is first struck with
    drum_freq: "dict[int, tuple[tuple[int, int], ...]]" = field(default_factory=dict)
    opl3: bool = False          # the tune switches the chip's OPL3 mode on (waveforms 4 … 7)


def parse(text: str) -> "tuple[int, list[tuple[int, int, int]], int]":
    """``(rate, [(frame, register, value)], frames)`` of an ``oplvoices -n``
    file.  ValueError when it is not one, or cut off."""
    lines = text.splitlines()
    head = lines[0].split() if lines else []
    if len(head) != 2 or head[0] != "opl":
        raise ValueError("not an oplvoices register file")
    writes, frames = [], None
    for line in lines[1:]:
        f = line.split()
        if len(f) == 2 and f[0] == "end":
            frames = int(f[1])
            break
        if len(f) != 3:
            raise ValueError(f"bad line in an oplvoices register file: {line[:40]!r}")
        writes.append((int(f[0]), int(f[1], 16) & 0x1FF, int(f[2], 16) & 0xFF))
    if frames is None:
        raise ValueError("the oplvoices register file has no end")
    return int(head[1]), writes, frames


def _key(fnum: int, block: int) -> int:
    if fnum <= 0:
        return 60
    hz = fnum * CHIP_RATE / (1 << (20 - block))
    return max(0, min(127, round(69 + 12 * math.log2(hz / 440.0))))


def _velocity(tl: int) -> int:
    return max(1, round(127 * (63 - (tl & 0x3F)) / 63))


HOLD_S = 0.045                  # a pitch a held note moves to is a note once it has stayed this long


def read(writes, *, rate: int, frames: int, scale: Fraction = Fraction(1), early: int = 0) -> Song:
    """The tune's notes (18 channels: an OPL3's, the first nine an OPL2's)
    and instruments.  ``scale``: the project's frames per frame of the
    trace; ``early``: frames a note is put before its place (a resampled
    render's notes start a little before the chip's)."""
    reg = [0] * 0x200
    song = Song(timeline.Notes(18, [[] for _ in range(18)], [[] for _ in range(18)]))
    index: "dict[Patch, int]" = {}
    open_: "dict[int, tuple[int, int, int, int]]" = {}   # channel → (frame, patch, key, velocity)
    drums_open: "dict[str, tuple[int, int, int, int]]" = {}
    pending: "list[tuple]" = []
    dirty: "set[int]" = set()                            # channels whose frequency was written
    cand: "dict[int, tuple[int, int]]" = {}              # channel → (frame, key) it moved to
    hold = int(HOLD_S * rate)
    now = 0

    def at(f: int) -> int:
        return max(0, int(f * scale) - early)

    def held(on, frame: int) -> None:
        k = (on[1], on[2], on[3])
        song.held[k] = max(song.held.get(k, 0.0), max(0, frame - on[0]) / rate)

    def close(ch: int, frame: int) -> None:
        on = open_.pop(ch, None)
        if on is not None:
            held(on, frame)
        cand.pop(ch, None)

    def patch_of(p: Patch) -> int:
        i = index.get(p)
        if i is None:
            i = index[p] = len(song.patches)
            song.patches.append(p)
        return i

    def freq(ch: int) -> "tuple[int, int, int]":
        base, ci = (ch // 9) << 8, ch % 9
        a0, b0 = reg[base | 0xA0 + ci], reg[base | 0xB0 + ci] & 0x1F
        return a0, b0, _key(a0 | (b0 & 3) << 8, b0 >> 2)

    def start(ch: int, frame: int, p: int, key: int, vel: int, levels, a0: int, b0: int) -> None:
        open_[ch] = (frame, p, key, vel)
        song.pitch.setdefault((p, key), (a0, b0))
        song.level.setdefault((p, key, vel), levels)
        song.held.setdefault((p, key, vel), 0.0)
        song.notes.ons[ch].append(timeline.Note(at(frame), key + 1, p, vel))

    def finish() -> None:
        depth = (0xBD, reg[0xBD] & 0xC0)                 # (tremolo and vibrato depth: the chip's)
        for kind, ch, frame, drum in pending:
            base, ci = (ch // 9) << 8, ch % 9
            if drum is None:
                if reg[0xBD] & 0x20 and base == 0 and ci >= 6:
                    continue                             # (rhythm mode: these channels are the drums)
                mod, car = _OPS[ci], _OPS[ci] + 3
                both = bool(reg[base | 0xC0 + ci] & 1)   # (additive: the modulator is heard too)
                tl = reg[base | 0x40 + car] & 0x3F
                tl_mod = reg[base | 0x40 + mod] & 0x3F if both else None

                def val(r: int, op: int) -> int:
                    level = r == 0x40 and (op == car or both)
                    return reg[base | r + op] & (0xC0 if level else 0xFF)
                regs = tuple((r + op - mod, val(r, op)) for op in (mod, car) for r in _OP_REGS)
                regs += ((0xC0, reg[base | 0xC0 + ci] & 0x0F), depth)
                a0, b0, key = freq(ch)
                p = patch_of(Patch("", regs))
                close(ch, frame)
                start(ch, frame, p, key, _velocity(tl), (tl, tl_mod), a0, b0)
            else:
                _bit, name, _c, ops, key = drum
                tl = reg[0x40 + ops[-1]] & 0x3F
                regs = tuple((r + op, reg[r + op] & (0xC0 if (r, op) == (0x40, ops[-1]) else 0xFF))
                             for op in ops for r in _OP_REGS)
                if len(ops) == 2:
                    regs += ((0xC6, reg[0xC6] & 0x0F),)
                p = patch_of(Patch(name, regs + (depth,)))
                # (a drum's sound is also the frequencies of the rhythm channels: its first)
                song.drum_freq.setdefault(p, tuple(
                    (r + c, reg[r + c] & (0x1F if r == 0xB0 else 0xFF))
                    for c in (6, 7, 8) for r in (0xA0, 0xB0)))
                vel = _velocity(tl)
                before = drums_open.pop(name, None)
                if before is not None:
                    held(before, frame)
                drums_open[name] = (frame, p, key, vel)
                song.level.setdefault((p, key, vel), (tl, None))
                song.held.setdefault((p, key, vel), 0.0)
                song.notes.ons[ch].append(timeline.Note(at(frame), key + 1, p, vel))
        pending.clear()

    def settle(upto: int) -> None:
        """A held note whose frequency moved to another key and stayed
        there is a new note (a melody played without lifting the key)."""
        for ch in dirty:
            on = open_.get(ch)
            if on is None:
                continue
            key = freq(ch)[2]
            if key == on[2]:
                cand.pop(ch, None)
            elif ch not in cand or cand[ch][1] != key:
                cand[ch] = (now, key)
        dirty.clear()
        for ch in [c for c, (f, _k) in cand.items() if upto - f >= hold]:
            f, key = cand.pop(ch)
            on = open_[ch]
            held(on, f)
            a0, b0, _k = freq(ch)
            start(ch, f, on[1], key, on[3], song.level.get((on[1], on[2], on[3]), (0, None)), a0, b0)

    for frame, r, val in writes:
        if frame >= frames:
            break
        if frame != now:
            finish()
            settle(frame)
            now = frame
        lo, old = r & 0xFF, reg[r]
        if 0xA0 <= lo <= 0xA8 and val != old:
            dirty.add((r >> 8) * 9 + lo - 0xA0)
        elif 0xB0 <= lo <= 0xB8:
            ch = (r >> 8) * 9 + lo - 0xB0
            if val & 0x20 and not old & 0x20:
                pending.append(("", ch, frame, None))
            elif old & 0x20 and not val & 0x20:
                reg[r] = val
                finish()
                settle(frame)
                close(ch, frame)
                song.notes.offs[ch].append(at(frame))
            elif (val ^ old) & 0x1F:
                dirty.add(ch)
        elif r == 0xBD:
            for drum in _DRUMS:
                if val & 0x20 and val & drum[0] and not (old & 0x20 and old & drum[0]):
                    pending.append((drum[1], drum[2], frame, drum))
        elif r == 0x105 and val & 1:
            song.opl3 = True
        reg[r] = val
    finish()
    settle(frames)
    for ch in list(open_):
        close(ch, frames)
    for on in drums_open.values():
        held(on, min(frames, on[0] + rate))              # (a drum never ended: a second)
    return song


def labels(song: Song) -> "list[str]":
    """The instruments' names: "Patch 03", a drum by its name."""
    w = max(2, len(str(len(song.patches))))
    out, seen = [], {}
    for i, p in enumerate(song.patches):
        if p.kind:
            seen[p.kind] = n = seen.get(p.kind, 0) + 1
            out.append(p.kind if n == 1 else f"{p.kind} {n}")
        else:
            out.append(f"Patch {i + 1:0{w}d}")
    return out


def part(song: Song, i: int, name: str) -> patches.Part:
    """Instrument ``i`` as a part to record: its keys and levels, as long as
    the tune holds them (``patches._plan``)."""
    p = patches.Part(name, 0, i, bool(song.patches[i].kind))
    held = {(key, vel): sec for (pi, key, vel), sec in song.held.items() if pi == i}
    for layers, hold in ((patches.MAX_LAYERS, patches.HOLD_MAX), (1, patches.HOLD_MAX), (1, 2.0),
                         (1, 1.0), (1, 0.5)):
        patches._plan(p, held, layers, hold)
        if not p.takes or p.takes[-1][2] + p.takes[-1][3] + patches.TAIL <= patches.PART_MAX_S:
            break
    # (the register file's times are whole milliseconds)
    p.takes = [(k, v, round(t * 1000) / 1000, round(h * 1000) / 1000) for k, v, t, h in p.takes]
    return p


def sampling(song: Song, i: int, p: patches.Part) -> bytes:
    """The register file (DOSBox OPL capture, version 2) that plays ``p``'s
    takes on instrument ``i``, each at the tune's own frequency and level
    for its key and velocity."""
    patch = song.patches[i]
    drum = next((d for d in _DRUMS if d[1] == patch.kind), None)
    depth = dict(patch.regs).get(0xBD, 0)
    rest = depth | (0x20 if drum else 0)                 # (register BD between the notes)
    init = [(0x01, 0x20), (0x08, 0x00), (0xBD, rest)]
    if song.opl3:
        init.insert(0, (0x105, 0x01))                    # (OPL3 mode: all eight waveforms)
    events: "list[tuple[int, list[tuple[int, int]]]]" = [(1, init)]
    for key, vel, start, hold in p.takes:
        lv = song.level.get((i, key, vel))
        if lv is None:                                   # (a level between those it plays)
            lv = min((t for (pi, k2, _v), t in song.level.items() if pi == i and k2 == key),
                     key=lambda t: abs(_velocity(t[0]) - vel), default=(0, None))
        tl, tl_mod = lv
        a, b = round(start * 1000), round((start + hold) * 1000)
        if drum is None:
            a0, b0 = song.pitch.get((i, key), (0, 0))
            on = []
            for r, v in patch.regs:
                if r == 0xBD:
                    continue
                if r == 0x43:
                    v |= tl
                elif r == 0x40 and tl_mod is not None:
                    v |= tl_mod
                elif r == 0xC0 and song.opl3:
                    v |= 0x30                            # (both outputs)
                on.append((r, v))
            on += [(0xA0, a0), (0xB0, b0 | 0x20)]
            off = [(0xB0, b0)]
        else:
            last = 0x40 + drum[3][-1]
            on = [(r, v | (tl if r == last else 0) | (0x30 if r == 0xC6 and song.opl3 else 0))
                  for r, v in patch.regs if r != 0xBD]
            on += list(song.drum_freq.get(i, ()))
            on += [(0xBD, rest | drum[0])]
            off = [(0xBD, rest)]
        events += [(a, on), (b, off)]
    end = round((p.takes[-1][2] + p.takes[-1][3] + patches.TAIL) * 1000) if p.takes else 1
    return capture(events, end, song.opl3)


def capture(events: "list[tuple[int, list[tuple[int, int]]]]", end: int, opl3: bool) -> bytes:
    """A register file (DOSBox OPL capture, version 2) of ``events`` —
    ``(millisecond, [(register, value)])``, a register of the second set
    with bit 8 — that lasts ``end`` milliseconds."""
    events = sorted(events, key=lambda e: e[0])
    regs = sorted({r & 0xFF for _t, ws in events for r, _v in ws})
    if len(regs) > 126:
        raise ValueError("too many registers for a capture's table")
    short, long_ = len(regs), len(regs) + 1
    data, now = bytearray(), 0

    def wait(ms: int) -> None:
        # One millisecond at a time: the player (adplay's loop, which oplvoices
        # follows) carries what it overshot of one delay into the next in
        # units of the delay's own rate, so a short delay before a long one
        # shifts everything after it — 2 samples too many of a 1 ms delay
        # start a 249 ms delay 10 ms early.  Delays of one length keep time.
        if ms > 0:
            data.extend(bytes((short, 0)) * ms)
    for t, ws in events:
        wait(t - now)
        now = max(now, t)
        for r, v in ws:
            # (a register of the second set: its code with the high bit)
            data.extend((regs.index(r & 0xFF) | (0x80 if r & 0x100 else 0), v & 0xFF))
    wait(end - now)
    head = b"DBRAWOPL" + struct.pack("<HHIIBBBBBB", 2, 0, len(data) // 2, end,
                                     2 if opl3 else 0, 0, 0, short, long_, len(regs))
    return head + bytes(regs) + bytes(data)
