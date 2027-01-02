# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A voice's notes read from its own sound — for a tune whose voices render
alone (a chip voice: a pulse, a triangle, a wavetable, a PSG square, noise,
a sample channel) but whose player's registers can't be read.

These are notes MEASURED from the render, not the tune's own data:

* the voice's **level** is half the swing of its waveform in blocks of
  ``HOP_S``, held over ``HOLD_LEVEL_S`` — a level that doesn't dip between
  the peaks of a bass note's waves;
* a **note starts** where the voice comes in from silence (``ON_DB`` under
  the voice's loudest, for more than a block); where its level jumps up by
  ``ATTACK`` or more over the level just before and stays up a moment
  (``KEEP``; on the note's own pitch it must hold better: ``SAME_KEEP``) —
  a retriggered envelope; where it comes back after a dip near silence (a
  frame's gap: ``DIP``); and, as ``sidnotes`` does with a SID's registers,
  where its pitch jumps to another semitone (``STEP``) and stays there
  (``HOLD_S``, the voice sounding all through): an arpeggio's steps at the
  player's frame rate, a vibrato and a slide are not notes, an octave read
  off a wave with several crossings a period is not either.  A pitch
  change is read a few of the new periods late: its note is put that much
  earlier (``LEAD_PERIODS``) — a region must hold its note's attack;
* its **pitch** is read from the period of the waveform: the times it
  goes up through its running mean (with hysteresis), and the fewest of
  those after which the waveform repeats (a wave with several a period: a
  sample, an FM voice) — first from the few nearest the moment (an
  arpeggio's step), else from more (a low note).  The note's pitch is the
  first one read that stays 20 ms, else the first read (an arpeggio's first
  step).  A note with no period that repeats is **noise**: it gets the key
  of its crossing rate (a duller noise lower; the brightest all alike),
  labelled "Noise";
* its **velocity** (``vol``, 0 … 64 as a module's volume column) is its
  peak level against the voice's loudest;
* it **ends** where the level falls back into silence (``OFF_DB``).

``Reader`` takes the voice's mono PCM in chunks of any length (a ten-minute
tune need not be in memory as audio); ``notes`` gives ``timeline.Note``s —
``note`` libopenmpt's (MIDI + 1), ``inst`` an index into ``LABELS`` — and
the note-off frames, at ``scale`` frames of the project per frame read.

Stdlib only; blocking (a worker thread).  Pure Python: about 1 s for 3
minutes of one voice at the 22.05 kHz ``RATE`` it is meant to be fed.
"""
from __future__ import annotations

import array
import bisect
import math
from fractions import Fraction

from soniqboom.core.daw import sidnotes, timeline

RATE = 22050                    # what a caller decimates a voice to: pitch within a few cents
LABELS = ("Tone", "Noise")
HOP_S = 0.005                   # level blocks
HOLD_LEVEL_S = 0.020            # a block's level: the peak over this much up to it
PITCH_HOP_S = 0.010             # pitch blocks
PITCH_WIN_S = 0.040             # crossings looked at around a pitch block (at most)
CROSSINGS = 12                  # … and at most this many on either side of it
SHORT = 3                       # … but first this many (an arpeggio's step)
TOL = 0.03                      # periods within this of their median are the same period
HOLD_S = sidnotes.HOLD_S        # a pitch a voice moves to is a note once it stays this long
STEP = sidnotes.STEP            # semitones from the note's pitch that are another pitch
ON_DB = -40.0                   # louder than this under the voice's loudest: sounding
OFF_DB = -46.0                  # … and quieter than this: silent again
ATTACK = 1.6                    # a block's peak this many times the level before it: a new note
ATTACK_DB = -30.0               # … where it is at least this loud
GAP_S = 0.040                   # no new note this soon after the last
LOOK_S = 0.100                  # a note's pitch: the first stable one in this much of its start
LEVEL_S = 0.040                 # a note's level: its peak in this much of its start
HYST = 0.25                     # crossing hysteresis: this much of the wave's swing about its mean
MEAN_BLOCKS = 8                 # the running mean: over this many level blocks
MAX_K = 4                       # crossings a period, at most
KEEP = 0.7                      # an attack's next blocks reach this much of its peak …
KEEP_BLOCKS = 2                 # … this many of them
RISE = 1.5                      # … whose start is the first block this much over the level before
ATTACK_SAME = 1.6               # … where the pitch after it is the note's: this many …
DIP = 10.0                      # … or this many times the quietest moment just before it …
DIP_BLOCKS = 4                  # … (over this many blocks, each held over two)
DIP_KEY = 43                    # … below a note at least this high (a lower square's flat half is no dip)
SAME_KEEP = 0.8                 # a retrigger on the note's own pitch stays at this much of its peak …
SAME_BLOCKS = 3                 # … over this many blocks
LEAD_PERIODS = 2.5              # a pitch change is read this many new periods after it began


def _midi(hz: float) -> float:
    return 69.0 + 12.0 * math.log2(hz / 440.0)


class Reader:
    """Feed a voice's mono samples (ints or floats, any scale) with ``feed``,
    then ask ``notes``."""

    def __init__(self, rate: int = RATE):
        self.rate = int(rate)
        self.hop = max(1, round(self.rate * HOP_S))
        self._carry: list = []
        self._sums: "list[float]" = []          # (the last MEAN_BLOCKS blocks' sums)
        self._ups: "list[float]" = []           # (the last blocks' swings above / below the mean)
        self._downs: "list[float]" = []
        self._held = max(1, round(HOLD_LEVEL_S / HOP_S))
        self.peaks: "list[float]" = []          # per level block: its level
        self.swings: "list[float]" = []         # … and half its swing
        self.cross = array.array("d")          # up-crossings, in samples (fractional), ascending
        self._armed = False
        self._prev = 0.0
        self.n = 0                              # samples fed
        self.k = 1                              # (crossings a period of the last pitch read)

    # ── streaming: level blocks and crossings ─────────────────────────────
    def feed(self, samples) -> None:
        buf = self._carry + list(samples) if self._carry else list(samples)
        hop = self.hop
        whole = len(buf) - len(buf) % hop
        for at in range(0, whole, hop):
            self._block(buf[at:at + hop])
        self._carry = buf[whole:]

    def _block(self, blk: list) -> None:
        sums = self._sums
        sums.append(sum(blk))
        if len(sums) > MEAN_BLOCKS:
            del sums[0]
        c = sum(sums) / (len(sums) * self.hop)
        hi_v, lo_v = max(blk), min(blk)
        # (the level: half the block's swing, or how far the block sits off
        # the running mean — a low square's flat half is still its sound)
        self.swings.append((hi_v - lo_v) / 2)
        self.peaks.append(max(self.swings[-1], abs(sums[-1] / len(blk) - c)))
        # (the hysteresis: a share of the wave's swing above and below its
        # mean over the last few blocks — a narrow pulse swings far one way)
        ups, downs = self._ups, self._downs
        ups.append(hi_v - c)
        downs.append(c - lo_v)
        if len(ups) > self._held:
            del ups[0], downs[0]
        base = self.n
        self.n += len(blk)
        up, down = max(ups), max(downs)
        if up <= 0 or down <= 0:
            self._prev = blk[-1]
            return
        hi, lo = c + HYST * up, c - HYST * down
        armed, prev = self._armed, self._prev
        out = self.cross
        if not armed and lo_v >= lo:
            self._prev = blk[-1]                # (nothing to arm on: the block stays above)
            return
        i = base
        for x in blk:
            if armed:
                if x > hi:
                    # (where the wave passed the upper level, between two samples)
                    # (``prev`` may be over a level the block before set lower:
                    # the crossing stays between its two samples)
                    out.append(i - 1 + min(1.0, max(0.0, (hi - prev) / (x - prev)))
                               if x != prev else float(i))
                    armed = False
            elif x < lo:
                armed = True
            prev = x
            i += 1
        self._armed, self._prev = armed, prev

    # ── the pitch around a moment ─────────────────────────────────────────
    def _pitch_at(self, t: float) -> "tuple[float | None, float]":
        """``(MIDI pitch or None, crossings a second)`` around sample ``t``:
        from the few crossings nearest it first (an arpeggio's step at a
        player's frame rate), else from more (a low note, a rich wave)."""
        cr = self.cross
        win = PITCH_WIN_S * self.rate
        a = bisect.bisect_left(cr, t - win)
        b = bisect.bisect_right(cr, t + win)
        j = bisect.bisect_left(cr, t, a, b)
        rate_x = 0.0
        for half in ((SHORT, CROSSINGS) if SHORT else (CROSSINGS,)):
            seg = cr[max(a, j - half):min(b, j + half)]
            n = len(seg)
            if n < 2 or seg[-1] <= seg[0]:
                return None, 0.0
            mean = (seg[-1] - seg[0]) / (n - 1)
            rate_x = self.rate / mean
            if t - seg[-1] > 2 * mean or seg[0] - t > 2 * mean:
                return None, rate_x                     # (crossings from before or after: none here)
            got = self._period(seg)
            if got is not None:
                self.k = got[1]
                return got[0], rate_x
        return None, rate_x

    def _period(self, seg) -> "tuple[float, int] | None":
        """The pitch of crossings ``seg``: the fewest crossings after which
        the wave repeats (most periods within ``TOL`` of their median)."""
        n = len(seg)
        for k in range(1, MAX_K + 1):
            if n - k < 2 + (k > 1):
                break
            per = sorted(seg[i + k] - seg[i] for i in range(n - k))
            m = per[len(per) // 2]
            if m <= 0:
                continue
            good = [p for p in per if abs(p - m) <= TOL * m]
            if len(good) * 4 >= len(per) * 3:
                hz = self.rate * len(good) / sum(good)
                return (_midi(hz), k) if 16.0 <= hz <= 12000.0 else None
        return None

    @staticmethod
    def _same(q: "float | None", cur: "float | None") -> bool:
        return q is not None and cur is not None and abs(q - cur) < STEP

    # ── the notes ─────────────────────────────────────────────────────────
    def notes(self, *, scale: Fraction = Fraction(1), frames: "int | None" = None
              ) -> "tuple[list[timeline.Note], list[int]]":
        """``(note-ons, note-off frames)`` of the voice, in time order, at
        ``scale`` frames per sample fed; none at or after ``frames``."""
        if self._carry:
            self._block(self._carry)
            self._carry = []
        peaks, swings = self.peaks, self.swings
        nb = len(peaks)
        if not nb:
            return [], []
        hop = self.hop
        # (the voice's loudest: a block's peak that a block beside it backs up
        # half way — not a lone click)
        top = max(min(peaks[b], 2 * max(peaks[max(0, b - 1):b] + peaks[b + 1:b + 2] or [0]))
                  for b in range(nb))
        if top <= 0:
            return [], []
        hold = max(1, round(HOLD_LEVEL_S / HOP_S))
        level = [max(peaks[max(0, b - hold + 1):b + 1]) for b in range(nb)]
        on_l, off_l = top * 10 ** (ON_DB / 20), top * 10 ** (OFF_DB / 20)
        att_l = top * 10 ** (ATTACK_DB / 20)
        gap = max(1, round(GAP_S / HOP_S))

        # pitch blocks: every PITCH_HOP_S, while the voice sounds
        ph = max(1, round(PITCH_HOP_S / HOP_S))           # (level blocks a pitch block)
        pitch: "dict[int, tuple[float | None, float]]" = {}
        rich: "set[int]" = set()                          # (pitch blocks read off several crossings a period)

        def pitch_of(b: int) -> "tuple[float | None, float]":
            pb = b - b % ph
            got = pitch.get(pb)
            if got is None:
                self.k = 1
                got = pitch[pb] = self._pitch_at((pb + 0.5 * ph) * hop)
                if got[0] is not None and self.k > 1:
                    rich.add(pb)
            return got

        ons: "list[tuple[int, float | None]]" = []        # (level block, pitch where it is a pitch change)
        offs: "list[int]" = []
        sounding = False
        last_on = -gap
        quiet = 0
        cur = prev = None                                  # (the note's pitch, the last pitch read)
        cur_rich = False
        hold_pb = max(1, round(HOLD_S / PITCH_HOP_S))
        for b in range(nb):
            p = peaks[b]
            if not sounding:
                # (and sounds again within the level's hold: a lone block — a DC
                # step — is no note, a low square's next edge is)
                if p >= on_l and max(peaks[b + 1:b + 1 + hold] or [0]) >= on_l:
                    sounding, quiet = True, 0
                    ons.append((b, None))
                    last_on, cur, prev = b, None, None
                continue
            if level[b] < off_l:
                quiet += 1
                if quiet * HOP_S >= HOLD_LEVEL_S:
                    sounding = False
                    # (where its wave stopped swinging: the level holds its peaks
                    # a while, and a mean left behind lingers in them)
                    e = b - quiet + 2 - hold
                    while e - 1 > last_on and swings[e - 1] < off_l:
                        e -= 1
                    offs.append(max(last_on + 1, e))
                continue
            quiet = 0
            if b - last_on < gap:
                continue
            # a retriggered envelope: the block's peak well over the level just
            # before it — by ATTACK_SAME where the pitch after it is the note's
            # — or over a dip near silence just before it (a frame's gap); and
            # that stays up a moment (a sample's own flutter falls straight back)
            # (a dip: two blocks running with next to no swing — not a flat
            # half of a square under ~100 Hz, so only below a note that high)
            dip = (min(max(swings[i - 1:i + 1]) for i in range(max(1, b - DIP_BLOCKS), b))
                   if b >= 2 and cur is not None and cur >= DIP_KEY else p)
            same = p < ATTACK * level[b - 1] or self._same(pitch_of(b + 2 * ph)[0], cur)
            if (p >= att_l and max(peaks[b + 1:b + 1 + KEEP_BLOCKS] or [p]) >= KEEP * p
                    and (not same or (swings[b] >= att_l and dip * DIP < swings[b])
                         or (p >= ATTACK_SAME * level[b - 1]
                             and min(peaks[b + 1:b + 1 + SAME_BLOCKS] or [0]) >= SAME_KEEP * p))):
                # (its start: back through the blocks already above the level
                # the rise set out from — a slow attack's first steps)
                base = min(peaks[max(last_on + 1, b - hold):b] or [p])
                s = b
                while s - 1 > last_on and peaks[s - 1] > RISE * base and s > b - hold:
                    s -= 1
                ons.append((s, None))
                last_on, cur, prev = s, None, None
                continue
            if b % ph:
                continue
            q, _x = pitch_of(b)
            if q is None:
                continue
            if cur is None:
                # (the note's pitch: the first read the next one keeps — not
                # what its first moment reads)
                if prev is not None and abs(q - prev) < STEP:
                    cur, cur_rich = q, b in rich
                prev = q
                continue
            if (abs(q - cur) >= STEP and abs(q - prev) >= STEP
                    and not (abs(abs(q - cur) - 12) < STEP and (b in rich or cur_rich))):
                # (it stays: every pitch read for HOLD_S is near it, and most
                # reads have one — a stretch of no pitch is no new note)
                ok, seen, reads = True, 0, 0
                for k in range(1, hold_pb + 1):
                    bb = b + k * ph
                    if bb >= nb or level[bb] < off_l:
                        ok = False                  # (the voice stops first: as a gate closing)
                        break
                    r, _x = pitch_of(bb)
                    reads += 1
                    if r is None:
                        continue
                    if abs(r - q) >= STEP:
                        ok = False
                        break
                    seen += 1
                if ok and seen >= 2 and seen * 2 >= reads:
                    # (the read is centred in its block and needs a few of the
                    # new periods: the note starts that much earlier — early
                    # rather than late, as a region must hold its attack)
                    back = (0.5 * ph * hop + LEAD_PERIODS * self.rate / (440.0 * 2 ** ((q - 69) / 12)))
                    s = b - math.ceil(back / hop)
                    if s - ons[-1][0] < gap:
                        # (so close to the note before that this is its pitch:
                        # what that note's start read was its attack)
                        ons[-1] = (ons[-1][0], q)
                    else:
                        ons.append((s, q))              # (its pitch: the one that stayed)
                    last_on, cur, cur_rich = b, q, b in rich
            prev = q

        # each note's pitch, kind and level
        out_on: "list[timeline.Note]" = []
        bounds = [b for b, _w in ons[1:]] + [nb]
        look = max(1, round(LOOK_S / HOP_S))
        lvl = max(1, round(LEVEL_S / HOP_S))

        def at(b: int) -> int:
            return int(b * hop * scale)

        for i, (b, moved) in enumerate(ons):
            end = min(bounds[i], b + look + 1)            # (the reads of its start)
            oi = bisect.bisect_left(offs, b)
            if oi < len(offs):
                end = min(end, max(b + 1, offs[oi]))
            reads = []
            for pb in range(b - b % ph + (ph if b % ph else 0), max(end, b + ph), ph):
                if pb >= nb:
                    break
                reads.append(pitch_of(pb))
            tones = [q for q, _x in reads if q is not None]
            if moved is not None:
                tones, reads = [moved], [(moved, 0.0)]
            noise = len(tones) * 3 < len(reads) if reads else True
            if not noise:
                # the first pitch the next two reads keep (20 ms: longer than an
                # arpeggio's step at a player's 50 / 60 Hz); where none is kept,
                # the first read (an arpeggio's first step, as sidnotes takes the
                # pitch written with the gate)
                q = tones[0]
                for u, w, x in zip(tones, tones[1:], tones[2:]):
                    if abs(u - w) < STEP and abs(u - x) < STEP:
                        q = u
                        break
                inst = 0
            else:
                xs = sorted(x for _q, x in reads if x > 0)
                rx = xs[len(xs) // 2] if xs else 0.0
                # (no period that repeats: noise, keyed by its crossings — a
                # hi-hat higher than a snare)
                q = _midi(max(20.0, rx / 2)) if rx else 60.0
                inst = 1
            pk = max(peaks[b:max(b + 1, min(bounds[i], b + lvl + 1))])
            vol = max(1, min(64, round(64 * pk / top)))
            key = max(0, min(127, round(q)))
            f = at(b)
            if frames is not None and f >= frames:
                break
            out_on.append(timeline.Note(f, key + 1, inst, vol))
        out_off = [at(b) for b in offs if frames is None or at(b) < frames]
        return out_on, out_off


def read(chunks, *, rate: int = RATE, scale: Fraction = Fraction(1),
         frames: "int | None" = None) -> "tuple[list[timeline.Note], list[int]]":
    """``Reader`` over ``chunks`` (iterables of mono samples)."""
    r = Reader(rate)
    for c in chunks:
        r.feed(c)
    return r.notes(scale=scale, frames=frames)


def voices_notes(per_voice: "list[tuple[list[timeline.Note], list[int]]]") -> timeline.Notes:
    """The voices' ``read`` results as one ``timeline.Notes`` (voice v: channel v)."""
    return timeline.Notes(len(per_voice), [list(o) for o, _f in per_voice],
                          [list(f) for _o, f in per_voice])


# ── a stereo render as the mono a Reader takes ──────────────────────────────

_CHUNK = 1 << 16                # frames read at once
_POLARITY = 4096                # frames whose sides' phase is judged together (~0.19 s)


def _stereo(path, chunk: int = _CHUNK):
    """``(left, right)`` arrays of a raw 16-bit little-endian stereo file, a
    chunk at a time."""
    import array
    import sys
    with open(path, "rb") as fh:
        while True:
            raw = fh.read(chunk * 4)
            if len(raw) < 4:
                return
            a = array.array("h")
            a.frombytes(raw[:len(raw) - len(raw) % 4])
            if sys.byteorder == "big":
                a.byteswap()
            yield a[0::2], a[1::2]


def mono(path, chunk: int = _POLARITY):
    """A raw 16-bit stereo file (the voice's render, decimated) as mono
    chunks of ``chunk`` frames: left plus right — or, in a chunk whose sides
    are of opposite phase (a SNES "surround" voice), left minus right, which
    would otherwise cancel."""
    from operator import add, mul, sub
    for left, right in _stereo(path, chunk):
        lr = sum(map(mul, left, right))
        op = add
        if lr < 0 and lr * lr > 0.25 * sum(map(mul, left, left)) * sum(map(mul, right, right)):
            op = sub
        yield list(map(op, left, right))
