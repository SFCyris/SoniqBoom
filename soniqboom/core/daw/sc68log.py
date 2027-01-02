# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Atari ST ``.sc68`` tune's YM-2149 register writes, as ``sc68render
--log`` writes them, read into the chip's frames for ``aynotes.notes``.

The log (``soniqboom/native/sc68render``) is a line per emulation pass —
``P <pass> <sample>``: the output sample the pass starts at, a pass being one
call of the tune's player (50 a second, or the rate the file states) — and a
line per register write, ``W <sample> <register> <value>``, at the output
sample the write is heard from — and ``L <pass>``: the track's last pass (the
passes after it start the disk's next track, past the end of the play).

``frames`` gives a frame per pass: the 14 registers as the pass leaves them
(R13 0xFF where the pass doesn't write it — a write restarts the envelope),
the sample each frame starts at (its first write), and its effects: a voice
whose volume register is written many times in one pass is played by a timer
interrupt beside the player — a "SID voice" where the writes switch between
two levels (a square at the timer's pitch: half the rate of the writes), a
digidrum where they are a sample's many levels (``aynotes.DRUM``, ``SIDV``).

Stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass

from soniqboom.core.daw import aynotes

#: volume writes of one voice in one pass past which a timer plays the voice
EFFECT_WRITES = 4


@dataclass
class Log:
    passes: "list[int]"                          # each pass's first output sample
    writes: "list[list[tuple[int, int, int]]]"   # per pass: (sample, register, value)


def parse(text: str) -> Log:
    """The log's passes and writes.  ValueError for anything else."""
    passes: "list[int]" = []
    writes: "list[list[tuple[int, int, int]]]" = []
    last = None
    for n, line in enumerate(text.splitlines(), 1):
        f = line.split()
        if not f:
            continue
        try:
            if f[0] == "P" and len(f) == 3:
                if int(f[1]) != len(passes):
                    raise ValueError
                passes.append(int(f[2]))
                writes.append([])
                continue
            if f[0] == "L" and len(f) == 2 and last is None:
                last = int(f[1])
                continue
            if f[0] == "W" and len(f) == 4 and passes:
                at, reg, val = int(f[1]), int(f[2]), int(f[3])
                if not (0 <= reg < aynotes.REGS and 0 <= val < 256 and at >= 0):
                    raise ValueError
                writes[-1].append((at, reg, val))
                continue
        except ValueError:
            pass
        raise ValueError(f"not an sc68render log (line {n}: {line[:40]!r})")
    if not passes:
        raise ValueError("not an sc68render log (no pass)")
    if last is not None:
        del passes[last + 1:], writes[last + 1:]
    return Log(passes, writes)


def frames(lg: Log, rate: int) -> "tuple[list[bytes], list[dict], list[int]]":
    """``(frames, fx, starts)``: per pass the 14 registers (``aynotes``' frame),
    its effects (voice → (kind, pitch, starts a note)) and the output sample
    the frame starts at.  ``rate``: the output's sample rate."""
    regs = bytearray(aynotes.REGS)
    regs[7] = 0o77                                       # (the chip's reset: nothing heard)
    out: "list[bytes]" = []
    fx: "list[dict]" = []
    starts: "list[int]" = []
    drum_before: "set[int]" = set()
    for i, ws in enumerate(lg.writes):
        env_written = False
        vols: "dict[int, list[tuple[int, int]]]" = {0: [], 1: [], 2: []}
        for at, reg, val in ws:
            regs[reg] = val
            if reg == 13:
                env_written = True
            elif 8 <= reg <= 10:
                vols[reg - 8].append((at, val & 0x1F))
        f = bytearray(regs)
        f[13] = regs[13] & 15 if env_written else 0xFF
        eff: dict = {}
        for v, vw in vols.items():
            if len(vw) <= EFFECT_WRITES:
                continue
            levels = {x for _a, x in vw}
            if len(levels) < 2:
                continue                                 # (one level rewritten: no effect)
            top = max(levels)
            f[8 + v] = top                               # (its level: the loudest written)
            if len(levels) == 2:
                span = (vw[-1][0] - vw[0][0]) / rate
                hz = (len(vw) - 1) / 2 / span if span > 0 else 0.0
                eff[v] = (aynotes.SIDV, aynotes.pitch(hz), False)
            else:
                eff[v] = (aynotes.DRUM, float(aynotes.DRUM_KEY), v not in drum_before)
        drum_before = {v for v, e in eff.items() if e[0] == aynotes.DRUM}
        out.append(bytes(f))
        fx.append(eff)
        starts.append(ws[0][0] if ws else lg.passes[i])
    return out, fx, starts


def fps(lg: Log, rate: int) -> float:
    """The passes a second (the player's rate), from the passes' starts."""
    p = lg.passes
    if len(p) < 2 or p[-1] <= p[0]:
        return float(aynotes.FPS)
    return (len(p) - 1) * rate / (p[-1] - p[0])
