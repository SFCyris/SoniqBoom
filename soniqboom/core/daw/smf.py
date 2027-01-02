# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Standard MIDI Files as their events: ``read`` and ``write``.

A track is a list of events in time order, each a tuple that starts with
its tick:

* ``(tick, status, data)``      a channel message — ``status`` 0x80 … 0xEF,
                                ``data`` its one or two bytes;
* ``(tick, 0xF0, data)``        a System Exclusive message, without its 0xF0;
* ``(tick, 0xFF, type, data)``  a meta event.

``read`` takes any Standard MIDI File (running status, both SysEx forms);
``write`` makes a type-1 file (type 0 for one track) and closes every track
with its End of Track.

Stdlib only.
"""
from __future__ import annotations

import struct


def _var(d: bytes, i: int) -> "tuple[int, int]":
    v = 0
    for _ in range(5):
        b = d[i]
        i += 1
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            return v, i
    raise ValueError("a bad length in a MIDI file")


def read(blob: bytes) -> "tuple[int, list[list[tuple]]]":
    """``(ticks a quarter note, tracks)``.  ValueError for what is no
    Standard MIDI File (or one in SMPTE time)."""
    if blob[:4] != b"MThd" or len(blob) < 14 or struct.unpack(">I", blob[4:8])[0] < 6:
        raise ValueError("not a Standard MIDI File")
    _fmt, ntrk, div = struct.unpack(">HHH", blob[8:14])
    if div & 0x8000 or div == 0:
        raise ValueError("a MIDI file in SMPTE time")
    at = 8 + struct.unpack(">I", blob[4:8])[0]
    tracks: "list[list[tuple]]" = []
    while at + 8 <= len(blob) and len(tracks) < ntrk:
        cid, n = blob[at:at + 4], struct.unpack(">I", blob[at + 4:at + 8])[0]
        d = blob[at + 8:at + 8 + n]
        at += 8 + n
        if cid != b"MTrk":
            continue
        evs, i, tick, status = [], 0, 0, 0
        try:
            while i < len(d):
                dt, i = _var(d, i)
                tick += dt
                b = d[i]
                if b == 0xFF:
                    kind = d[i + 1]
                    ln, i = _var(d, i + 2)
                    if kind == 0x2F:
                        break
                    evs.append((tick, 0xFF, kind, bytes(d[i:i + ln])))
                    i += ln
                elif b in (0xF0, 0xF7):
                    ln, i = _var(d, i + 1)
                    evs.append((tick, 0xF0, bytes(d[i:i + ln])))
                    i += ln
                else:
                    if b & 0x80:
                        status = b
                        i += 1
                    if status < 0x80:
                        raise ValueError("a MIDI event without a status")
                    k = 1 if status >> 4 in (0xC, 0xD) else 2
                    evs.append((tick, status, bytes(d[i:i + k])))
                    i += k
        except IndexError:
            pass                                         # (a track cut off: what was read)
        tracks.append(evs)
    return div, tracks


def _put_var(out: bytearray, v: int) -> None:
    b = [v & 0x7F]
    v >>= 7
    while v:
        b.insert(0, 0x80 | (v & 0x7F))
        v >>= 7
    out.extend(b)


def write(division: int, tracks: "list[list[tuple]]") -> bytes:
    out = bytearray(b"MThd" + struct.pack(">IHHH", 6, 1 if len(tracks) != 1 else 0,
                                          len(tracks), division))
    for evs in tracks:
        t, last = bytearray(), 0
        for ev in sorted(evs, key=lambda e: e[0]):       # (stable: equal ticks keep their order)
            tick = max(last, int(ev[0]))
            _put_var(t, tick - last)
            last = tick
            if ev[1] == 0xFF:
                t += bytes([0xFF, ev[2]])
                _put_var(t, len(ev[3]))
                t += ev[3]
            elif ev[1] == 0xF0:
                t.append(0xF0)
                _put_var(t, len(ev[2]))
                t += ev[2]
            else:
                t.append(ev[1])
                t += ev[2]
        t += b"\x00\xff\x2f\x00"
        out += b"MTrk" + struct.pack(">I", len(t)) + t
    return bytes(out)
