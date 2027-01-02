# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A KLM song (Wacky Wheels' AdLib music) as the OPL register writes its
player makes — for a Logic Pro project (``api/deep_klm.py``).

The file: a 16-bit rate (the player's interrupts a second: its delays count
them), a byte, the 16-bit offset of the song, 11-byte instruments up to
that offset, then commands — the high nibble what, the low nibble the
channel (0-5 melodic, 6-10 the rhythm mode's bass drum, snare drum, tom,
cymbal and hi-hat):

    0x  note off                    3x nn  instrument nn
    1x lo hi  frequency, note on    4x     note on, the frequency as it is
    2x vv  volume (0-127)           FD dd / FE lo hi  wait   FF  the end

The writes are the ones libADLMIDI's reader makes of them (the engine that
plays the song here: ``read_klm_impl.hpp``, 1.6.2.1), in its order.
"""
from __future__ import annotations

_OP = (0x00, 0x03, 0x01, 0x04, 0x02, 0x05, 0x08, 0x0B, 0x09, 0x0C, 0x0A, 0x0D)
# rhythm channels 6-10: (modulator, carrier) operator offsets — 0xFF: none
_RHYTHM = (0x10, 0x13, 0xFF, 0x14, 0x12, 0xFF, 0xFF, 0x15, 0x11, 0xFF)
_RHYTHM_VOL = (0x13, 0x14, 0x12, 0x15, 0x11)
_BD_BIT = {6: 0x10, 7: 0x08, 8: 0x04, 9: 0x02, 10: 0x01}
# the OPL channel a KLM channel sounds on: the snare drum and the hi-hat
# share channel 8's operators (index 7), the tom and the cymbal channel 9's
OPL_CHANNEL = (0, 1, 2, 3, 4, 5, 6, 7, 8, 8, 7)


class Song:
    def __init__(self, rate: int, writes: "list[tuple[int, int, int]]", ticks: int,
                 channels: "list[int]") -> None:
        self.rate = rate            # the player's interrupts a second
        self.writes = writes        # (tick, register, value), in the player's order
        self.ticks = ticks          # the song's length
        self.channels = channels    # the OPL channels (0-8) that play a note, in order

    @property
    def seconds(self) -> float:
        return self.ticks / self.rate


def read(data: bytes) -> Song:
    """The song's register writes.  ValueError for a file that isn't one."""
    if len(data) < 6:
        raise ValueError("too short for a KLM song")
    rate = int.from_bytes(data[0:2], "little")
    start = int.from_bytes(data[3:5], "little")
    if not rate or start >= len(data) or start < 5 or (start - 5) % 11:
        raise ValueError("not a KLM song")
    ins = [data[i:i + 11] for i in range(5, start, 11)]
    writes: "list[tuple[int, int, int]]" = []
    tick = 0
    bd = 0x20                                           # (rhythm mode on)
    b0 = [0] * 11
    r43 = [0] * 11
    played: "set[int]" = set()

    def w(reg: int, val: int) -> None:
        writes.append((tick, reg, val & 0xFF))
    w(0xBD, bd)
    for c, (a, b) in zip((6, 7, 8), ((0x57, 0x0A), (0x03, 0x0A), (0x57, 0x09))):
        w(0xA0 + c, a)
        b0[c] = b & 0xDF
        w(0xB0 + c, b0[c])
    at, n = start, len(data)

    def take(k: int) -> bytes:
        nonlocal at
        if at + k > n:
            raise ValueError("the song ends inside a command")
        at += k
        return data[at - k:at]
    while at < n:
        cmd = data[at]
        at += 1
        ch, what = cmd & 0x0F, cmd & 0xF0
        if what != 0xF0 and ch >= 11:
            raise ValueError("a channel out of range")
        if what == 0x00:                                # note off
            if ch < 6:
                b0[ch] &= 0xDF
                w(0xB0 + ch, b0[ch])
            else:
                bd &= ~_BD_BIT[ch]
                w(0xBD, bd)
        elif what == 0x10:                              # frequency, note on
            if ch > 6:
                bd |= _BD_BIT[ch]
                w(0xBD, bd)
                played.add(OPL_CHANNEL[ch])
                continue
            lo, hi = take(2)
            w(0xA0 + ch, lo)
            b0[ch] = (hi & 0xDF) | (0x20 if ch < 6 else 0)
            w(0xB0 + ch, b0[ch])
            if ch < 6:
                played.add(ch)
        elif what == 0x20:                              # volume
            (v,) = take(1)
            r43[ch] = (r43[ch] & 0xC0) | (0x3F & ((127 - v) // 2))
            w(0x40 + (_OP[ch * 2 + 1] if ch < 6 else _RHYTHM_VOL[ch - 6]), r43[ch])
        elif what == 0x30:                              # instrument
            (i,) = take(1)
            if i >= len(ins):
                raise ValueError("an instrument out of range")
            p = ins[i]
            mod, car = ((_OP[ch * 2], _OP[ch * 2 + 1]) if ch < 6
                        else (_RHYTHM[(ch - 6) * 2], _RHYTHM[(ch - 6) * 2 + 1]))
            if mod != 0xFF:
                for reg, k in ((0x40, 0), (0x60, 2), (0x80, 4), (0x20, 6), (0xE0, 8)):
                    w(reg + mod, p[k])
            if car != 0xFF:
                r43[ch] = p[1]
                for reg, k in ((0x40, 1), (0x60, 3), (0x80, 5), (0x20, 7), (0xE0, 9)):
                    w(reg + car, p[k])
            if ch <= 6:
                w(0xC0 + ch, p[10] | 0x30)
        elif what == 0x40:                              # note on
            if ch < 6:
                b0[ch] |= 0x20
                w(0xB0 + ch, b0[ch])
            else:
                bd |= _BD_BIT[ch]
                w(0xBD, bd)
            played.add(OPL_CHANNEL[ch])
        elif cmd == 0xFD:
            tick += take(1)[0]
        elif cmd == 0xFE:
            tick += int.from_bytes(take(2), "little")
        elif cmd == 0xFF:
            break
        else:
            raise ValueError("an unknown command")
    return Song(rate, writes, tick, sorted(played))


def capture(song: Song, tail_ms: int = 0) -> bytes:
    """The song as a register file oplvoices plays (DOSBox OPL capture,
    version 2, for an OPL3: the chip libADLMIDI plays it on), ``tail_ms``
    longer than the song.  A write's time is its tick's, to the nearest
    millisecond."""
    from soniqboom.core.daw import oplnotes
    events: "list[tuple[int, list[tuple[int, int]]]]" = [(0, [(0x105, 0x01)])]
    for tick, reg, val in song.writes:
        ms = (tick * 2000 + song.rate) // (2 * song.rate)
        if events[-1][0] == ms:
            events[-1][1].append((reg, val))
        else:
            events.append((ms, [(reg, val)]))
    end = (song.ticks * 2000 + song.rate) // (2 * song.rate) + max(0, int(tail_ms))
    return oplnotes.capture(events, max(end, 1), True)
