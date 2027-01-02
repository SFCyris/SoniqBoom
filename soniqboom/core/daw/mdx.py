# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sharp X68000 MDX song's channels and notes for a Logic Pro project
(``api/deep_mdx.py``), read from what mdxrender logs as it plays the song
(``mdxrender -n``, 1.2 — soniqboom/native/mdxrender/README.md).

**The log.**  A first line ``mdx RATE``; ``FRAME REG VAL`` (hex) for every
register write MXDRV makes to the YM2151 (OPM), at the output frame it is
made in; ``FRAME voice CH N`` before a key-on of FM channel CH whose MXDRV
voice is ``@N``; ``FRAME pcm CH SAMPLE VOL`` where PCM channel CH starts
sample SAMPLE of the PDX file at MXDRV's volume VOL (hex: 0-15, or 0x80 +
an attenuation); a last ``end FRAMES``.

**Channels** (``CHANNELS``; mdxrender's ``-M`` bit of each): FM 1-8, then
the PCM channels — "ADPCM" for a song of nine tracks; "PCM 1" … "PCM 8"
where the song plays PCM8's eight (a PCM key-on on a channel past the first).

**Notes.**  The FM writes are an OPM register log at 4 MHz — the X68000's
clock, which X68Sound emulates — read by ``s98.notes`` as an S98 file's: a
key-on (register 08) with the channel's KC / KF at the end of its frame,
its velocity the carriers' level, its instrument the channel's operator
registers (a held note whose pitch moves to another key and stays is a new
note).  An FM instrument is named by the MXDRV voice its notes are keyed
with ("Voice 12" — the MML's ``@12``).  A PCM note is a sample's start: its
key is the note the MML plays it with (the sample's number within its bank
of 96), its instrument the sample ("Sample 12": its number in the PDX), its
velocity the channel's volume (MXDRV's fade-out, which lowers every PCM
channel, isn't in it) — a sample has no pitch of its own.

**Instruments** (``fm_song``, ``pcm_song``): an MDX song of one track that
plays an instrument alone, key by key — an FM patch's registers as y
commands, a PDX sample's notes at the song's rate (``pcm_rates``: read from
its PCM tracks) — for the same mdxrender to play; its log has the frames
the takes are keyed in (``key_ons``, ``pcm_starts``).

Stdlib only; pure.
"""
from __future__ import annotations

import struct
from collections import Counter
from dataclasses import dataclass, field
from fractions import Fraction

from soniqboom.core.daw import s98, timeline

FM_CLOCK = 4000000              # the X68000's YM2151 (X68Sound's default)
FM = 8
CHANNELS = 16                   # FM 1-8, PCM 1-8 (mdxrender -M bits 0-15)
# MXDRV's PCM volume: @v 0-15 → an attenuation step (its L000e7e tables) …
_PCM_STEP = (0x2A, 0x28, 0x25, 0x22, 0x20, 0x1D, 0x1A, 0x18,
             0x15, 0x12, 0x10, 0x0D, 0x0A, 0x08, 0x05, 0x02)
# … and an attenuation step 0-0x2A → PCM8's volume 0-15
_PCM8_VOL = (15, 15, 15, 14, 14, 14, 13, 13, 13, 12, 12, 11, 11, 11, 10, 10,
             10, 9, 9, 8, 8, 8, 7, 7, 7, 6, 6, 5, 5, 5, 4, 4,
             4, 3, 3, 2, 2, 2, 1, 1, 1, 0, 0)


@dataclass
class Log:
    rate: int
    writes: "list[tuple[int, int, int]]" = field(default_factory=list)       # (frame, reg, val)
    voices: "list[tuple[int, int, int]]" = field(default_factory=list)       # (frame, ch, @n)
    pcm: "list[tuple[int, int, int, int]]" = field(default_factory=list)     # (frame, ch, sample, vol)
    frames: int = 0


def parse(text: str) -> Log:
    """An ``mdxrender -n`` log.  ValueError when it is not one, or cut off."""
    lines = text.splitlines()
    head = lines[0].split() if lines else []
    if len(head) != 2 or head[0] != "mdx" or not head[1].isdigit() or int(head[1]) <= 0:
        raise ValueError("not an mdxrender note log")
    out = Log(int(head[1]))
    end = None
    for line in lines[1:]:
        f = line.split()
        try:
            if len(f) == 2 and f[0] == "end":
                end = int(f[1])
                break
            if len(f) == 3:
                out.writes.append((int(f[0]), int(f[1], 16) & 0xFF, int(f[2], 16) & 0xFF))
            elif len(f) == 4 and f[1] == "voice":
                out.voices.append((int(f[0]), int(f[2]) & 7, int(f[3])))
            elif len(f) == 5 and f[1] == "pcm":
                out.pcm.append((int(f[0]), int(f[2]) & 7, int(f[3]), int(f[4], 16) & 0xFF))
            else:
                raise ValueError
        except ValueError:
            raise ValueError(f"bad line in an mdxrender note log: {line[:40]!r}") from None
    if end is None:
        raise ValueError("the mdxrender note log has no end")
    out.frames = end
    return out


def pcm8(log: Log) -> bool:
    """Does the song play PCM8's eight channels (a key-on past the first)?"""
    return any(ch > 0 for _f, ch, _s, _v in log.pcm)


def names(log: Log) -> "list[str]":
    """The channels' track names, in ``-M`` bit order."""
    fm = [f"FM {c + 1}" for c in range(FM)]
    return fm + ([f"PCM {c + 1}" for c in range(8)] if pcm8(log) else ["ADPCM"])


def keyed(log: Log) -> "set[int]":
    """The channels (``names``' indexes) with a note: an FM key-on, a PCM
    sample start.  The others are silent all through."""
    out = {val & 7 for _f, reg, val in log.writes if reg == 0x08 and val & 0x78}
    out |= {FM + ch for _f, ch, _s, _v in log.pcm}
    return out


def pcm_velocity(vol: int) -> int:
    """MXDRV's PCM volume (0-15, or 0x80 + an attenuation step) as a
    velocity 1 … 127 (PCM8's volume 0-15 it plays at)."""
    step = (vol & 0x7F) if vol & 0x80 else _PCM_STEP[vol & 15]
    v = _PCM8_VOL[step] if 0 <= step < len(_PCM8_VOL) else 0
    return max(1, round(127 * v / 15))


def fm_log(log: Log) -> "s98.Log":
    """The FM writes as an S98 log of one YM2151 at ``FM_CLOCK``, a sync a
    frame (for ``s98.notes``)."""
    raw = s98.build([s98.Device(s98.OPM, FM_CLOCK)],
                    [(f, 0, 0, reg, val) for f, reg, val in log.writes],
                    sync=(1, log.rate), end=max(log.frames, 1))
    return s98.read(raw)


def notes(log: Log, *, rate: int, frames: int, patches: "dict | None" = None,
          samples: "dict | None" = None) -> "tuple[timeline.Notes, list[str]]":
    """The notes of the channels ``names`` gives (frames at ``rate``; ``frames``
    long), and the instruments' names (a note's ``inst`` indexes them; its
    ``vol`` is the velocity, 1 … 127).  ``patches``: filled with the FM
    instruments (``s98.notes``); ``samples``: with the PCM ones — instrument
    → (its PDX sample, {velocity: the MXDRV volume it is played at})."""
    count = len(names(log))
    lg = fm_log(log)
    fm_notes, labels = s98.notes(lg, s98.voices(lg), rate=rate, frames=frames, patches=patches)
    scale = Fraction(rate, log.rate)

    def at(f: int) -> int:
        return int(f * scale)                           # (as ``s98.notes`` places a sync)

    # the FM instruments by the MXDRV voice their notes are keyed with
    last: "dict[int, list[tuple[int, int]]]" = {c: [] for c in range(FM)}
    for f, ch, n in log.voices:
        last[ch].append((at(f), n))
    used: "dict[int, Counter]" = {}
    for ch in range(FM):
        marks, j, cur = last[ch], 0, None
        for nt in fm_notes.ons[ch]:
            while j < len(marks) and marks[j][0] <= nt.frame:
                cur = marks[j][1]
                j += 1
            if cur is not None:
                used.setdefault(nt.inst, Counter())[cur] += 1
    seen: Counter = Counter()
    for i in range(len(labels)):
        if i in used:
            n = used[i].most_common(1)[0][0]
            seen[n] += 1
            labels[i] = f"Voice {n}" + (f" ({seen[n]})" if seen[n] > 1 else "")
    # the PCM channels' sample starts
    ons: "list[list[timeline.Note]]" = [list(fm_notes.ons[c]) for c in range(FM)]
    offs: "list[list[int]]" = [list(fm_notes.offs[c]) for c in range(FM)]
    ons += [[] for _ in range(count - FM)]
    offs += [[] for _ in range(count - FM)]
    sample_inst: "dict[int, int]" = {}
    for f, ch, sample, vol in log.pcm:
        fr = at(f)
        if ch >= count - FM or fr >= frames:
            continue
        inst = sample_inst.get(sample)
        if inst is None:
            inst = sample_inst[sample] = len(labels)
            labels.append(f"Sample {sample}")
        row = ons[FM + ch]
        if row and row[-1].frame == fr:
            row.pop()                                   # (two starts in one frame: the later)
        row.append(timeline.Note(fr, sample % 96 + 1, inst, pcm_velocity(vol)))
        if samples is not None:
            samples.setdefault(inst, (sample, {}))[1].setdefault(pcm_velocity(vol), vol)
    return timeline.Notes(count, ons, offs), labels


# ── an instrument recorded alone, key by key: a song of its own ─────────────
#
# MXDRV plays a song of one track for an instrument: an FM patch's writes as
# the MML's y commands (``s98.take_events``: the tune's registers for each
# key and velocity, the driver's moves while its note sounded), a PDX sample
# as the ADPCM track's notes at the tune's rate and volume.  mdxrender plays
# it with the play's options; its log (``-n``) has the frame each take is
# keyed in.

TB_FM = 0xFC                    # timer B of an FM instrument's song: a clock is 1.024 ms
TB_PCM = 195                    # … of a sample's: 15.6 ms, 256 of them (a note's longest) 4 s
PCM_RATES = (3906.25, 5208.33, 7812.5, 10416.67, 15625.0)      # ADPCM "F0" … "F4" (MML ED)


def clock_s(tb: int) -> float:
    """Seconds an MML clock lasts at timer B ``tb`` (the YM2151's at 4 MHz)."""
    return 1024 * (256 - tb) / FM_CLOCK


def _rest(n: int) -> bytes:
    out = bytearray()
    while n > 0:
        m = min(n, 128)
        out.append(m - 1)
        n -= m
    return bytes(out)


def song(tracks: "list[bytes]", count: int = 9, pdx: str = "") -> bytes:
    """An MDX file of ``tracks`` (MML: FM 1 … 8, then the ADPCM's — PCM8's
    eight in a song of 16), the others empty; its samples from ``pdx``."""
    head = b"instrument\r\n\x1a" + pdx.encode("ascii", "replace") + b"\0"
    table = 2 + 2 * count
    offs, data = [], bytearray()
    for t in list(tracks) + [b"\xf1\x00"] * (count - len(tracks)):
        offs.append(table + len(data))
        data += t
    voices = table + len(data)
    return (head + struct.pack(">H", voices) + b"".join(struct.pack(">H", o) for o in offs)
            + bytes(data) + bytes([0, 0x07, 0x0F] + [0] * 24))


def fm_song(events: "list[tuple[int, int, int, int]]", end_ms: int, count: int = 9) -> bytes:
    """An FM instrument's song: ``events`` — ``(millisecond, port, register,
    value)``, ``s98.take_events``' — as y commands on FM 1's track, each at
    the clock nearest its time, the song ``end_ms`` long."""
    step = clock_s(TB_FM) * 1000
    t = bytearray([0xFF, TB_FM])
    now = 0
    for ms, _port, reg, val in sorted(events, key=lambda e: e[0]):
        c = round(ms / step)
        if c > now:
            t += _rest(c - now)
            now = c
        t += bytes([0xFE, reg & 0xFF, val & 0xFF])
    t += _rest(max(1, round(end_ms / step) - now)) + b"\xf1\x00"
    return song([bytes(t)], count)


def pcm_song(sample: int, rate: int, takes: "list[tuple[int, int, float, float]]",
             vols: "dict[int, int]", tail: float, count: int = 9, pcm8: bool = False) -> bytes:
    """A PDX sample's song: ``takes`` — ``(key, velocity, start s, held s)`` —
    as notes of the sample on the ADPCM track at rate ``rate`` (ED: 0-4),
    each at the MXDRV volume of its velocity (``vols``: velocity → volume,
    the tune's; one it doesn't play: the nearest), centred.  ``pcm8``: in
    PCM8's mode (E8), as the song is — MXDRV's own ADPCM path has neither
    volumes nor banks."""
    step = clock_s(TB_PCM)
    t = bytearray([0xFF, TB_PCM] + ([0xE8] if pcm8 else []) + [0xED, rate & 0xFF, 0xFC, 3])
    if sample // 96:
        t += bytes([0xFD, sample // 96])               # (its bank of 96)
    now = 0
    for _key, vel, start, hold in takes:
        c = max(now, round(start / step))
        t += _rest(c - now)
        near = min(vols, key=lambda v: (abs(v - vel), v)) if vols else None
        dur = max(1, min(256, round(hold / step)))
        t += bytes([0xFB, vols[near] if near is not None else 15, 0x80 + sample % 96, dur - 1])
        now = c + dur
    t += _rest(max(1, round(tail / step))) + b"\xf1\x00"
    # (a song without a PDX file's name plays no sample: mdxrender's -p gives the file)
    return song([b"\xf1\x00"] * FM + [bytes(t)], count, pdx="instrument.pdx")


# the MML commands' operand bytes (an MDX track walked through: ``walk``) — E7 (MXDRV's
# L001694) by its sub-command, EC / EB / EA one or five by their first
_ARGS = {0xFF: 1, 0xFE: 2, 0xFD: 1, 0xFC: 1, 0xFB: 1, 0xFA: 0, 0xF9: 0, 0xF8: 1, 0xF7: 0,
         0xF6: 2, 0xF5: 2, 0xF4: 2, 0xF3: 2, 0xF2: 2, 0xF0: 1, 0xEF: 1, 0xEE: 0, 0xED: 1,
         0xE9: 1, 0xE8: 0}
_E7_ARGS = {1: 1, 2: 6, 3: 1, 5: 1, 6: 1}    # (0, 7-: the track's end; 4: a command of another's)


def tracks(raw: bytes) -> "tuple[int, list[int]] | None":
    """An MDX file's track count and each track's offset in it (None: not one)."""
    try:
        i = raw.index(b"\x1a") + 1
        body = raw.index(b"\0", i) + 1
        offs = []
        first = len(raw)
        k = 0
        while body + 4 + 2 * k <= len(raw) and 2 + 2 * k < first:
            o = struct.unpack_from(">H", raw, body + 2 + 2 * k)[0]
            offs.append(body + o)
            first = min(first, o)
            k += 1
    except ValueError:
        return None
    if len(offs) not in (9, 16) or any(o >= len(raw) for o in offs):
        return None
    return len(offs), offs


def walk(raw: bytes, at: int):
    """A track's commands from offset ``at``, in order, read through once —
    ``(command, its operands)``, a note ``(0x80-0xDF, (duration,))``; a
    command not known here: ``(None, ())``, the last."""
    i = at
    while i < len(raw):
        c = raw[i]
        if c < 0x80:
            yield c, ()
            i += 1
            continue
        if c < 0xE0:
            n = 1
        elif c == 0xF1:
            n = 1 if i + 1 < len(raw) and raw[i + 1] == 0 else 2
        elif c in (0xEC, 0xEB, 0xEA):
            n = 1 if i + 1 < len(raw) and raw[i + 1] & 0x80 else 5
        elif c == 0xE7:
            sub = raw[i + 1] if i + 1 < len(raw) else 0
            if sub not in _E7_ARGS:
                yield c, (sub,)
                return                                  # (the track's end — or not followed here)
            n = 1 + _E7_ARGS[sub]
        elif c in _ARGS:
            n = _ARGS[c]
        else:
            yield None, ()
            return
        yield c, tuple(raw[i + 1:i + 1 + n])
        if c == 0xF1:
            return                                      # (its end, or its loop: once through)
        i += 1 + n


def pcm8_mode(raw: bytes) -> bool:
    """Does an MDX file switch MXDRV to PCM8 (the E8 command)?"""
    got = tracks(raw)
    return bool(got) and any(c == 0xE8 for at in got[1] for c, _a in walk(raw, at))


def pcm_rates(raw: bytes) -> "dict[int, set[int]]":
    """The rates (ED: 0-4) each PDX sample may be played at by an MDX
    file's PCM tracks (a sample number: bank · 96 + note).  A track is read
    through once; one that sets more than one rate and repeats or loops
    gives each of its samples every rate it sets (a pass may start at
    another), one that a command not known here cuts short its samples to
    that point.  Empty for a file that isn't one."""
    got = tracks(raw)
    if got is None:
        return {}
    out: "dict[int, set[int]]" = {}
    for at in got[1][FM:]:
        rate, bank = 4, 0                               # (MXDRV's first: 15.6 kHz, bank 0)
        mine: "dict[int, set[int]]" = {}
        rates, again = set(), False
        for c, a in walk(raw, at):
            if 0x80 <= (c or 0) < 0xE0:
                mine.setdefault(bank * 96 + c - 0x80, set()).add(rate)
                rates.add(rate)
            elif c == 0xED and a:
                rate = a[0]
                rates.add(rate)
            elif c == 0xFD and a:
                bank = a[0]
            elif c == 0xF6 or (c == 0xF1 and a and a[0]):
                again = True
        for smp, r in mine.items():
            out.setdefault(smp, set()).update(rates if again and len(rates) > 1 else r)
    return out


def key_ons(log: Log, ch: int) -> "list[int]":
    """The frames FM channel ``ch`` is keyed on at in an mdxrender log."""
    return [f for f, reg, val in log.writes if reg == 0x08 and val & 0x78 and val & 7 == ch]


def pcm_starts(log: Log, ch: int = 0) -> "list[int]":
    """The frames PCM channel ``ch`` starts a sample at in an mdxrender log."""
    return [f for f, c, _s, _v in log.pcm if c == ch]
