# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A C64 SID tune's notes, from what its player writes to the SID chip.

``sidmix --notes=<file>`` (1.5 and later; soniqboom/native/sidmix) plays the
tune once, as the render plays it, and writes every change of a voice's
control register (bit 0 the gate, bits 4–7 the waveform) or frequency with
the output frame of the ~2 ms emulation step it came in.  ``parse`` reads
that file; ``notes`` makes a ``timeline.Notes`` of it — a voice a channel:

* a note starts where a voice's gate opens, and — a SID tune often plays a
  melody without closing the gate — where its pitch jumps to another
  semitone and stays (``HOLD_S``: an arpeggio's steps are not notes, nor
  what a vibrato or a slide passes in small steps);
* its pitch is the frequency register's (the chip's clock decides: PAL or
  NTSC), its "instrument" the waveform it starts with (Pulse, Sawtooth,
  Triangle, Noise and their combinations);
* it ends where the gate closes.

A SID has no rows and no tempo to read: ``grid`` is one tempo near 120 BPM
whose ticks are whole samples, on which a note is cut at the tick at or
before it (``timeline.Grid.tick_at``) — a couple of milliseconds before the
note at most, the trace's own step included.

Stdlib only.
"""
from __future__ import annotations

import math
from fractions import Fraction

from soniqboom.core.daw import timeline

CLOCK = {"pal": 985248.611, "ntsc": 1022727.14}      # the SID's clock, Hz
HOLD_S = 0.045                  # a pitch a voice moves to is a note once it has stayed this long
STEP = 0.75                     # semitones from the note's pitch that are another pitch
LOOK_S = 0.006                  # a note's pitch and waveform: those written within this of its start
WAVES = ("None", "Triangle", "Sawtooth", "Tri+Saw", "Pulse", "Tri+Pulse", "Saw+Pulse",
         "Tri+Saw+Pulse", "Noise", "Noise+Tri", "Noise+Saw", "Noise+Tri+Saw", "Noise+Pulse",
         "Noise+Tri+Pulse", "Noise+Saw+Pulse", "Noise+All")


def parse(text: str) -> "tuple[int, int, str, list[tuple[int, int, int, int]], int]":
    """``(rate, chips, clock, [(frame, voice, control, frequency)], frames)``
    of a ``sidmix --notes`` file.  ValueError when it is not one, or cut off."""
    lines = text.splitlines()
    head = lines[0].split() if lines else []
    if len(head) != 4 or head[0] != "notes" or head[3] not in CLOCK:
        raise ValueError("not a sidmix notes file")
    rate, chips = int(head[1]), int(head[2])
    events, frames = [], None
    for line in lines[1:]:
        f = line.split()
        if len(f) == 2 and f[0] == "end":
            frames = int(f[1])
            break
        if len(f) != 4:
            raise ValueError(f"bad line in a sidmix notes file: {line[:40]!r}")
        events.append((int(f[0]), int(f[1]), int(f[2]), int(f[3])))
    if frames is None:
        raise ValueError("the sidmix notes file has no end")
    return rate, chips, head[3], events, frames


def pitch(freq: int, clock: str) -> "float | None":
    """A frequency register's pitch as a MIDI note number (69.0: A4), with
    its fraction; None for 0."""
    if freq <= 0:
        return None
    hz = freq * CLOCK[clock] / 16777216.0
    return 69.0 + 12.0 * math.log2(hz / 440.0)


def notes(events, *, rate: int, clock: str, voices: int, frames: int,
          scale: Fraction = Fraction(1)) -> timeline.Notes:
    """The voices' notes.  ``scale``: the project's frames per frame of the
    trace (a render resampled for the project).  A note's ``note`` is
    libopenmpt's (MIDI + 1), its ``inst`` an index into ``WAVES``.

    The gate counts as closed while the test bit (bit 3) holds the
    oscillator at zero: a player's "hard restart" opens the gate with the
    test bit ($09) and writes the note's waveform a frame (~20 ms) later —
    the note is heard from the waveform's write, not the gate's."""
    out = timeline.Notes(voices, [[] for _ in range(voices)], [[] for _ in range(voices)])
    hold, look = int(HOLD_S * rate), int(LOOK_S * rate)
    per: "list[list[tuple[int, int, int]]]" = [[] for _ in range(voices)]
    for frame, v, ctrl, freq in events:
        if 0 <= v < voices and 0 <= frame < frames:
            per[v].append((frame, ctrl, freq))

    def at(f: int) -> int:
        return int(f * scale)

    for v, evs in enumerate(per):
        n = len(evs)
        pit = [pitch(q, clock) for _f, _c, q in evs]
        gate, cur, prev = False, None, None  # (the gate; the note's pitch; the pitch written last)
        for i, (frame, ctrl, _freq) in enumerate(evs):
            on = ctrl & 9 == 1
            p = pit[i]
            start = False
            if on and not gate:
                start = True
            elif on and gate:
                # A pitch the voice JUMPS to (a vibrato and a slide get there in
                # small steps) and stays at: no other pitch for a while.
                if (p is not None and cur is not None and prev is not None
                        and abs(p - cur) >= STEP and abs(p - prev) >= STEP):
                    start, j = True, i + 1
                    while j < n and evs[j][0] - frame < hold:
                        if not evs[j][1] & 1 or (pit[j] is not None and abs(pit[j] - p) >= STEP):
                            start = False
                            break
                        j += 1
            elif gate and not on:
                out.offs[v].append(at(frame))
            gate = on
            if p is not None:
                prev = p
            if not start:
                continue
            # the note's pitch and waveform: the last written within a moment of its start
            wave, j = ctrl >> 4, i + 1
            while j < n and evs[j][0] - frame <= look and evs[j][1] & 1:
                if pit[j] is not None:
                    p = pit[j]
                if evs[j][1] >> 4:
                    wave = evs[j][1] >> 4
                j += 1
            if p is None:
                p = cur if cur is not None else 60.0
            cur = p
            midi = max(0, min(127, round(p)))
            out.ons[v].append(timeline.Note(at(frame), midi + 1, wave & 15, -1))
    return out


def grid(rate: int, frames: int) -> timeline.Grid:
    """One tempo over the whole tune — the one nearest 120 BPM at which a
    tick is a whole number of samples and which a project keeps exactly
    (110.25 BPM at 44.1 kHz, 120 at 48): every tick's place is then a whole
    sample, and a note is cut less than a tick before it."""
    best = None
    for n in range(12, 49):                             # (samples a tick)
        bpm = Fraction(60 * rate, timeline.PPQ * n)
        if (bpm * timeline.BPM_STEP).denominator == 1 and (
                best is None or abs(bpm - 120) < abs(best[0] - 120)):
            best = (bpm, n)
    spt = Fraction(best[1]) if best else Fraction(60 * rate, timeline.PPQ * 120)
    return timeline.Grid(rate, [timeline.Segment(0, Fraction(0), spt, timeline.ROW_TICKS)], frames)
