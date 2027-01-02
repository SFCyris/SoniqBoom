# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Standard MIDI File (format 1) writer: a conductor track (tempo map, 4/4,
markers) and one track of notes per part.  Stdlib only.

Notes are ``(tick, key, velocity, length)`` at ``ppq`` ticks a quarter note;
a note-off is written before a note-on at the same tick, so a part whose
notes follow each other without a gap never has two sounding at once."""
from __future__ import annotations

import struct

PPQ = 960


def _vlq(n: int) -> bytes:
    n = max(0, int(n))
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    return bytes(reversed(out))


def _meta(kind: int, data: bytes) -> bytes:
    return bytes([0xFF, kind]) + _vlq(len(data)) + data


def _text(s: str, limit: int = 120) -> bytes:
    return "".join(c for c in str(s or "") if c >= " " and c != "\x7f")[:limit].encode("utf-8")


def _track(events: "list[tuple[int, int, bytes]]", end_tick: int = 0) -> bytes:
    """``events``: ``(tick, order, bytes)`` — sorted here by tick, then order;
    the track ends at ``end_tick`` (or with its last event)."""
    body, at = bytearray(), 0
    for tick, _o, ev in sorted(events, key=lambda e: (e[0], e[1])):
        tick = max(at, int(tick))
        body += _vlq(tick - at) + ev
        at = tick
    body += _vlq(max(0, int(end_tick) - at)) + _meta(0x2F, b"")
    return b"MTrk" + struct.pack(">I", len(body)) + bytes(body)


def channel_of(index: int) -> int:
    """A MIDI channel (0-based) for part ``index``: the 15 that aren't the
    General MIDI drum channel, in turn."""
    return (0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15)[index % 15]


def build(*, title: str, tempos: "list[tuple[int, int]]", markers: "list[tuple[int, str]]",
          parts: "list[tuple[str, list[tuple[int, int, int, int]]]]", end_tick: int = 0,
          ppq: int = PPQ) -> bytes:
    """The file's bytes.  ``tempos``: ``(tick, microseconds per quarter
    note)``, the first at tick 0; ``markers``: ``(tick, text)``; ``parts``:
    ``(name, notes)``."""
    cond: "list[tuple[int, int, bytes]]" = [(0, 0, _meta(0x03, _text(title))),
                                           (0, 1, _meta(0x58, bytes([4, 2, 24, 8])))]
    for tick, usec in tempos or [(0, 500000)]:
        cond.append((tick, 2, _meta(0x51, max(1, min(0xFFFFFF, int(usec))).to_bytes(3, "big"))))
    for tick, text in markers:
        cond.append((tick, 3, _meta(0x06, _text(text))))
    tracks = [_track(cond, end_tick)]                   # (the conductor track lasts the tune)
    for i, (name, notes) in enumerate(parts):
        ch = channel_of(i)
        evs: "list[tuple[int, int, bytes]]" = [(0, 0, _meta(0x03, _text(name)))]
        for tick, key, vel, length in notes:
            key = max(0, min(127, int(key)))
            evs.append((tick, 2, bytes([0x90 | ch, key, max(1, min(127, int(vel)))])))
            evs.append((tick + max(1, int(length)), 1, bytes([0x80 | ch, key, 0])))
        tracks.append(_track(evs))
    head = b"MThd" + struct.pack(">IHHH", 6, 1, len(tracks), ppq)
    return head + b"".join(tracks)


def read(data: bytes) -> dict:
    """A file ``build`` wrote, read back (tests, and the checks of a kit):
    ``{"ppq", "tempos": [(tick, usec)], "markers": [(tick, text)], "parts":
    [(name, [(tick, key, velocity, length)])]}``."""
    if data[:4] != b"MThd":
        raise ValueError("not a MIDI file")
    _fmt, ntrk, ppq = struct.unpack_from(">HHH", data, 8)
    out = {"ppq": ppq, "tempos": [], "markers": [], "parts": []}
    i = 14
    for n in range(ntrk):
        if data[i:i + 4] != b"MTrk":
            raise ValueError("bad track")
        size = struct.unpack_from(">I", data, i + 4)[0]
        j, end, tick, run = i + 8, i + 8 + size, 0, 0
        name, on, notes = "", {}, []
        while j < end:
            d = 0
            while True:
                b = data[j]
                j += 1
                d = (d << 7) | (b & 0x7F)
                if not b & 0x80:
                    break
            tick += d
            st = data[j]
            if st == 0xFF:
                kind = data[j + 1]
                ln, k = 0, j + 2
                while True:
                    b = data[k]
                    k += 1
                    ln = (ln << 7) | (b & 0x7F)
                    if not b & 0x80:
                        break
                body = data[k:k + ln]
                j = k + ln
                if kind == 0x03:
                    name = body.decode("utf-8", "replace")
                elif kind == 0x51:
                    out["tempos"].append((tick, int.from_bytes(body, "big")))
                elif kind == 0x06:
                    out["markers"].append((tick, body.decode("utf-8", "replace")))
                continue
            if st & 0x80:
                run, j = st, j + 1
            hi = run & 0xF0
            a = data[j]
            b2 = data[j + 1] if hi not in (0xC0, 0xD0) else 0
            j += 1 if hi in (0xC0, 0xD0) else 2
            if hi == 0x90 and b2:
                on[a] = (tick, b2)
            elif hi == 0x80 or (hi == 0x90 and not b2):
                if a in on:
                    t0, vel = on.pop(a)
                    notes.append((t0, a, vel, tick - t0))
        if n:
            out["parts"].append((name, sorted(notes)))
        i = end
    return out
