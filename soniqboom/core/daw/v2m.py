# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Farbrausch V2 songs (``.v2m``) as their events: read, filtered, written.

A V2M file is the MIDI stream the V2 synthesizer plays, packed:

* a header: ticks a beat (``timediv``), the song's last tick (``maxtime``)
  and ``gdnum`` tempo events — their tick deltas as three byte columns
  (low, middle, high), then each event's µs a beat (32 bits), then its
  time signature's numerator and denominator and a byte the player keeps
  as ``tpq``;
* 16 channels, each its note count and — when that isn't 0 — its notes
  (5 byte columns: three of tick deltas, note and velocity, each a delta of
  the one before, modulo 256), program changes (3 + 1 columns), pitch bends
  (3 + 2) and seven controller streams (3 + 1: controllers 1 … 7);
* the synth's global settings, its patch map (the song's instruments) and,
  in later versions, the speech synth's texts — each with its size first.

A note-on of velocity 0 ends the key's note.  A program change or a
controller on a note's tick is in effect for the note (measured: zxtune123
plays the note with the new program, at the new volume).  An event's sample
is the player's (``frames``: from event to event, rounded down each time).

``write(song, keep=…)`` is the file with only the channels ``keep`` names
sounding (the others' velocities 0) and everything else byte for byte —
the song of one channel, for the synth to play it alone.
``sampling_file`` writes a V2M that plays one channel's program key by key
(``core/daw/patches``' plan), with the song's globals and patches.

Stdlib only; pure.
"""
from __future__ import annotations

import struct
from collections import Counter
from dataclasses import dataclass, field

CHANNELS = 16
CONTROLLERS = 7                  # (controllers 1 … 7)
_TICK_MAX = (1 << 24) - 1        # (a delta in three byte columns)


@dataclass
class Channel:
    """One channel's events, decoded: ``notes`` ``(tick, key, velocity)`` (a
    velocity of 0 ends the key), ``programs`` ``(tick, program)``, ``bends``
    ``(tick, lsb, msb)``, ``controls`` ``(tick, controller 1…7, value)`` —
    each list in the file's order (ticks rising)."""
    notes: "list[tuple[int, int, int]]" = field(default_factory=list)
    programs: "list[tuple[int, int]]" = field(default_factory=list)
    bends: "list[tuple[int, int, int]]" = field(default_factory=list)
    controls: "list[tuple[int, int, int]]" = field(default_factory=list)

    def plays(self) -> bool:
        return any(v for _t, _k, v in self.notes)


@dataclass
class Song:
    timediv: int
    maxtime: int
    #: ``(tick, µs a beat, numerator, denominator, ticks a quarter)``
    tempos: "list[tuple[int, int, int, int, int]]"
    head: bytes                  # (the header and the tempo events, as in the file)
    blocks: "list[bytes]"        # (each channel's bytes, as in the file)
    tail: bytes                  # (globals, patch map, speech — as in the file)
    channels: "list[Channel]"
    speech: bool                 # (the file has speech texts)


def _u32(d: bytes, i: int) -> int:
    if i + 4 > len(d):
        raise ValueError("a V2M file cut short")
    return struct.unpack_from("<I", d, i)[0]


def _stream(d: bytes, at: int, n: int, width: int) -> "list[tuple[int, ...]]":
    """``n`` events of ``width`` byte columns from ``at``: ``(tick, values…)``,
    the ticks summed, each value a running sum modulo 256."""
    if at + width * n > len(d):
        raise ValueError("a V2M file cut short")
    cols = [d[at + c * n:at + (c + 1) * n] for c in range(width)]
    out, tick, last = [], 0, [0] * (width - 3)
    for i in range(n):
        tick += cols[0][i] | cols[1][i] << 8 | cols[2][i] << 16
        for c in range(3, width):
            last[c - 3] = (last[c - 3] + cols[c][i]) & 0xFF
        out.append((tick, *last))
    return out


def parse(raw: bytes) -> Song:
    """The song in ``raw``.  ValueError for what isn't a V2M file one can read."""
    raw = bytes(raw)
    if len(raw) < 12:
        raise ValueError("not a V2M file")
    timediv, maxtime, gdnum = struct.unpack_from("<3I", raw, 0)
    if not 0 < timediv <= 0x7FFF or not maxtime or not 0 < gdnum <= 65536 or len(raw) < 12 + 10 * gdnum:
        raise ValueError("not a V2M file")
    g = raw[12:12 + 10 * gdnum]
    tempos, tick = [], 0
    for k in range(gdnum):
        tick += g[k] | g[gdnum + k] << 8 | g[2 * gdnum + k] << 16
        tempos.append((tick, struct.unpack_from("<I", g, 3 * gdnum + 4 * k)[0],
                       g[7 * gdnum + k], g[8 * gdnum + k], g[9 * gdnum + k]))
    if not all(t[1] for t in tempos):
        raise ValueError("a V2M file with a tempo of 0")
    at = 12 + 10 * gdnum
    head = raw[:at]
    blocks, channels = [], []
    for _ch in range(CHANNELS):
        start = at
        n = _u32(raw, at)
        at += 4
        c = Channel()
        if n:
            c.notes = _stream(raw, at, n, 5)
            at += 5 * n
            m = _u32(raw, at)
            c.programs = _stream(raw, at + 4, m, 4)
            at += 4 + 4 * m
            m = _u32(raw, at)
            c.bends = _stream(raw, at + 4, m, 5)
            at += 4 + 5 * m
            for cn in range(CONTROLLERS):
                m = _u32(raw, at)
                c.controls += [(t, cn + 1, v) for t, v in _stream(raw, at + 4, m, 4)]
                at += 4 + 4 * m
            c.controls.sort(key=lambda e: e[0])          # (stable: a controller's own order kept)
        blocks.append(raw[start:at])
        channels.append(c)
    tail_at = at
    size = _u32(raw, at)                                 # (the globals)
    if size > 16384:
        raise ValueError("a V2M file with globals too large")
    at += 4 + size
    size = _u32(raw, at)                                 # (the patch map)
    if size > 1 << 20 or at + 4 + size > len(raw):
        raise ValueError("a V2M file cut short")
    at += 4 + size
    speech = False
    if at + 4 <= len(raw):
        size = _u32(raw, at)
        speech = 0 < size < 8192
    return Song(timediv, maxtime, tempos, head, blocks, raw[tail_at:], channels, speech)


def _silenced(block: bytes) -> bytes:
    """A channel's bytes with every note's velocity 0: each note-on an end."""
    n = struct.unpack_from("<I", block, 0)[0]
    return block[:4 + 4 * n] + bytes(n) + block[4 + 5 * n:] if n else block


def write(song: Song, keep=None) -> bytes:
    """The song as a file with only the channels in ``keep`` sounding (all
    for None): every other channel's velocity column is 0 — its notes are
    note-offs of keys nothing plays — and every other byte is as it was.
    Channels are not taken out: the player's times depend on every
    channel's events (``frames``: a note of "agony remix" plays 52 ms later
    with the other channels gone), and zxtune123 refuses some files with
    channels gone ("female" with only its channel 2 or 3: measured).
    ``write(parse(raw)) == raw``."""
    return song.head + b"".join(
        b if keep is None or ch in keep else _silenced(b)
        for ch, b in enumerate(song.blocks)) + song.tail


# ── time ─────────────────────────────────────────────────────────────────────

RATE = 44100                     # (the rate zxtune123 renders a V2M song at)


def _clock(song: Song, rate: int) -> "tuple[list[int], list[int], list[int]]":
    """``(steps, frames, µs a beat)``: the ticks the player stops at — every
    tick an event of any channel or the tempo map is on — the sample of each
    and the tempo after it."""
    steps = {0, *(t[0] for t in song.tempos)}
    for c in song.channels:
        steps.update(e[0] for e in c.notes)
        steps.update(e[0] for e in c.programs)
        steps.update(e[0] for e in c.bends)
        steps.update(e[0] for e in c.controls)
    order = sorted(steps)
    td2, per = 10000 * song.timediv, rate // 100
    at, tempo, k, acc, pos = [], [], 0, 0, 0
    usecs = 500000                                       # (the player's before a tempo event)
    for t in order:
        acc += (t - pos) * usecs * per // td2
        pos = t
        while k < len(song.tempos) and song.tempos[k][0] <= t:
            usecs = song.tempos[k][1]
            k += 1
        at.append(acc)
        tempo.append(usecs)
    return order, at, tempo


def frames(song: Song, ticks: "list[int]", rate: int = RATE) -> "list[int]":
    """The sample each of ``ticks`` is played at, at ``rate``, as zxtune123's
    V2 player plays it: from each tick an event is on to the next it works out
    the samples — ticks × µs a beat × (rate / 100) / (10000 × timediv) —
    ROUNDED DOWN, the remainder dropped (measured: on "agony remix" the
    notes come 54 ms before the tempo map's times by 25.6 s, all of it that
    lost remainder).  So a channel's times depend on every other channel's
    events: ``write`` keeps them all."""
    import bisect
    order, at, tempo = _clock(song, rate)
    td2, per = 10000 * song.timediv, rate // 100
    out = []
    for t in ticks:
        i = bisect.bisect_right(order, t) - 1
        out.append(at[i] + (t - order[i]) * tempo[i] * per // td2)
    return out


# ── as MIDI ──────────────────────────────────────────────────────────────────

def _channel_events(ch: int, c: Channel) -> "list[tuple]":
    """The channel's events as MIDI messages, in the order they take effect:
    at a tick, program changes, pitch bends and controllers before the
    notes."""
    evs = ([(t, 0, i, 0xC0 | ch, bytes([p & 0x7F])) for i, (t, p) in enumerate(c.programs)]
           + [(t, 1, i, 0xE0 | ch, bytes([lo & 0x7F, hi & 0x7F])) for i, (t, lo, hi) in enumerate(c.bends)]
           + [(t, 2, i, 0xB0 | ch, bytes([cn, v & 0x7F])) for i, (t, cn, v) in enumerate(c.controls)]
           + [(t, 3, i, 0x90 | ch, bytes([k & 0x7F, v & 0x7F])) for i, (t, k, v) in enumerate(c.notes)])
    evs.sort(key=lambda e: e[:3])
    return [(t, st, data) for t, _o, _i, st, data in evs]


def midi_tracks(song: Song, scale=None) -> "list[list[tuple]]":
    """A track per channel that plays (16 at most) of ``smf`` events — ticks
    the song's own, or ``scale(tick list) → tick list`` of them."""
    out = []
    for ch, c in enumerate(song.channels):
        if not c.plays():
            continue
        evs = _channel_events(ch, c)
        if scale is not None:
            ts = scale([e[0] for e in evs])
            evs = [(t, *e[1:]) for t, e in zip(ts, evs)]
        out.append(evs)
    return out


def ticks_1920(song: Song):
    """``scale`` for ``midi_tracks``: the song's ticks as ticks of 1/1920 s
    (960 a quarter at 120 BPM: the project's grid) at the samples the render
    plays them at (``frames``)."""
    def scale(ticks):
        return [round(f * 1920 / RATE) for f in frames(song, ticks, RATE)]
    return scale


def midi_file(song: Song) -> bytes:
    """The song as a Standard MIDI File on its own grid: its ticks a beat and
    time signatures, a track per channel that plays (named "Channel NN"),
    every note, program change, pitch bend and controller at its own tick —
    and a tempo for every beat that puts the beat where the render plays it
    (``frames``: the player runs ahead of the song's tempo map, by up to
    1.3 s at the end of "the scene is dead"), so the file lines up with the
    audio to a few ms and its bars are the song's."""
    from soniqboom.core.daw import smf
    td = song.timediv
    last = max([song.maxtime] + [e[0] for c in song.channels
                                 for e in (*c.notes, *c.programs, *c.bends, *c.controls)])
    beats = list(range(0, last + 2 * td, td))
    us = [round(f * 1e6 / RATE) for f in frames(song, beats, RATE)]
    meta: "list[tuple]" = [(0, 0xFF, 0x03, b"V2M song")]
    prev = None
    for i in range(len(beats) - 1):
        q = max(1, min(0xFFFFFF, us[i + 1] - us[i]))
        if q != prev:
            meta.append((beats[i], 0xFF, 0x51, q.to_bytes(3, "big")))
            prev = q
    last_sig = None
    for t, _usecs, num, den, _tpq in song.tempos:
        if num and den and den & (den - 1) == 0 and (num, den) != last_sig:
            meta.append((t, 0xFF, 0x58, bytes([num, den.bit_length() - 1, 24, 8])))
            last_sig = (num, den)
    meta.sort(key=lambda e: e[0])                        # (stable)
    tracks = [meta]
    for ch, c in enumerate(song.channels):
        if not c.plays():
            continue
        tracks.append([(0, 0xFF, 0x03, f"Channel {ch + 1:02d}".encode())]
                      + [(t, 0x80 | (st & 0x0F), bytes([d[0], 0])) if st >> 4 == 9 and not d[1]
                         else (t, st, d) for t, st, d in _channel_events(ch, c)])
    return smf.write(td, tracks)


# ── the sampling file ────────────────────────────────────────────────────────

def usual_state(song: Song, ch: int) -> "dict[int, tuple]":
    """For each program channel ``ch`` plays notes with: the controllers
    (1…7, None where never set) and pitch bend (None where never set) most
    of its notes start under — what its recordings are made with."""
    c = song.channels[ch]
    program, cc, bend = 0, [None] * CONTROLLERS, None
    seen: "dict[int, Counter]" = {}
    for _t, st, d in _channel_events(ch, c):
        kind = st >> 4
        if kind == 0x9 and d[1]:
            seen.setdefault(program, Counter())[(tuple(cc), bend)] += 1
        elif kind == 0xC:
            program = d[0]
        elif kind == 0xE:
            bend = (d[0], d[1])
        elif kind == 0xB:
            cc[d[0] - 1] = d[1]
    return {p: n.most_common(1)[0][0] for p, n in seen.items()}


def _columns(events: "list[tuple]", width: int) -> bytes:
    n = len(events)
    cols = [bytearray(n) for _ in range(width)]
    last_t, last = 0, [0] * (width - 3)
    for i, (t, *vals) in enumerate(events):
        d = t - last_t
        if not 0 <= d <= _TICK_MAX:
            raise ValueError("events out of order or too far apart")
        cols[0][i], cols[1][i], cols[2][i] = d & 0xFF, d >> 8 & 0xFF, d >> 16
        for c, v in enumerate(vals):
            cols[3 + c][i] = (v - last[c]) & 0xFF
            last[c] = v
        last_t = t
    return struct.pack("<I", n) + b"".join(bytes(c) for c in cols)


def _block(notes, programs, bends, controls) -> bytes:
    """A channel's bytes (``controls``: ``(tick, controller 1…7, value)``)."""
    if not notes:
        return b"\0\0\0\0"
    out = _columns(notes, 5)
    out += _columns(programs, 4) + _columns(bends, 5)
    for cn in range(1, CONTROLLERS + 1):
        out += _columns([(t, v) for t, n, v in controls if n == cn], 4)
    return out


# A sampling file's time: 448 ticks a beat at 640000 µs a beat — 700 ticks a
# second, 63 samples a tick at 44.1 kHz, so no step of the player loses a
# remainder and a take ``align``ed to the ticks starts at ``start × 44100``
# exactly.  (zxtune123 takes a V2M only with ticks a beat a multiple of 32
# under 512 — measured: 448, 480, 128 play; 441, 500, 960 don't.)
SAMPLING_DIV = 448
SAMPLING_USECS = 640000
SAMPLING_TPS = 700


GAP = 1.0                        # seconds of rest between takes past their ring-out


def align(takes: "list[tuple[int, int, float, float]]", tail: float,
          gap: float = GAP) -> "list[tuple[int, int, float, float]]":
    """``patches.Part.takes`` on a sampling file's ticks, ``gap`` seconds more
    apart than ``tail`` keeps them: the V2's reverb and delay ring on past a
    take's ``tail`` and would sound at the start of the next (measured on
    "agony remix": 85 of 149 takes start over -40 dB of the one before with no
    gap, none with 1 s)."""
    out, at = [], None
    for k, v, start, hold in takes:
        at = start if at is None else at
        s0 = round(at * SAMPLING_TPS) / SAMPLING_TPS
        h = max(1, round(hold * SAMPLING_TPS)) / SAMPLING_TPS
        out.append((k, v, s0, h))
        at = s0 + h + tail + gap
    return out


def sampling_file(song: Song, ch: int, program: int, state: tuple,
                  takes: "list[tuple[int, int, float, float]]", tail: float) -> bytes:
    """A V2M that plays ``takes`` — ``(key, velocity, start s, held s)``, in
    time order (``patches.Part.takes``, ``align``ed) — on channel ``ch`` with
    ``program``, under ``state`` (``usual_state``'s: controllers and pitch
    bend, set 0.1 s in, the channel's other programs just before), and
    lasts ``tail`` seconds past the last; the song's other channels silenced
    (``write``), its globals, patches and speech as they are.  The render's sample of a take
    is ``start × 44100``."""
    tps = SAMPLING_TPS
    setup = int(0.1 * tps)
    notes: "list[tuple[int, int, int]]" = []
    for key, vel, start, hold in takes:
        notes.append((round(start * tps), key, vel))
        notes.append((round((start + hold) * tps), key, 0))
    notes.sort(key=lambda e: e[0])                       # (stable: an end before the next start)
    ccs, bend = state
    controls = [(setup, i + 1, v) for i, v in enumerate(ccs) if v is not None]
    bends = [(setup, *bend)] if bend is not None else []
    end = (round((takes[-1][2] + takes[-1][3] + tail) * tps) if takes else setup + tps)
    head = struct.pack("<3I", SAMPLING_DIV, max(end, setup + 1), 1) + bytes(3) + struct.pack(
        "<I", SAMPLING_USECS) + bytes(song.tempos[0][2:5])
    # (the other channels as in the song, silenced, and the channel's own
    # programs set before its own: zxtune123 converts an older V2M's patches
    # by the programs its file uses — a file of one program 0 alone gets them
    # wrong and plays nothing)
    blocks = [_silenced(b) for b in song.blocks]
    own = sorted({p for _t, p in song.channels[ch].programs} - {program})
    blocks[ch] = _block(notes, [(1, p) for p in own] + [(setup, program)], bends, controls)
    return head + b"".join(blocks) + song.tail
