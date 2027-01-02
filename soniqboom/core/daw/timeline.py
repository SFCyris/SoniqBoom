# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tracker module's timeline, as libopenmpt plays it.

``probe_rows`` plays the module (the reference render's plan) and notes the
frame every row starts at — to the sample: one render runs ahead in chunks, a
second one behind it steps a frame at a time through the chunk in which the
row changed.  ``read_notes`` reads the pattern data of those rows: per
channel its note-ons (note, instrument, volume) and note-offs.

``Grid`` turns frames into MIDI ticks (960 per quarter note): per stretch of
rows of one length (and rows-per-beat) a row is a fixed number of ticks (a
sixteenth note where the module says nothing else) at the tempo at which
that many ticks last the rows' own length — the tempo as a DAW project keeps
it, to four decimals of a BPM.  A row that lasts several rows' time (a
pattern delay) stays in its stretch; one of any other length — the row a
tempo command sits in — is a stretch of its own, so the rows after it are on
the grid again.

A DAW puts a region or a note at the sample its tick is at by ITS tempo, so a
cut is made there, not at the row itself: ``tick_at`` gives a row's tick and
that tick's sample.  Where a tick falls between two samples a program may
round its place either way, so a cut is only made where the place leaves no
doubt (``Grid._sure``: the same sample rounded down and to the nearest).
``make_grid`` walks the rows and picks, row by row, the tempo that puts the
NEXT row's tick there:

* rows of one whole length keep their tempo while each row's tick stays a
  fraction of a sample (``BAND``) past the row's first sample.  A tempo that
  can't be kept exactly (speed 7 at tempo 125: 107.142857… BPM) is the two
  kept tempos around it in turn, a ten-thousandth of a BPM apart; where
  neither does (the tune's first row, the row after another kind of
  stretch, a delayed row) one row gets the kept tempo that does — up to a
  tenth of a BPM off in an ordinary tune, for that row (more where a row is
  a few milliseconds long);
* rows whose lengths differ by a sample or more (OpenMPT's own tempo modes,
  a tune given one tempo) keep their one tempo, and a row is cut on its own
  tick where that is a sure place in the row's first sample, else on the
  nearest tick before it that is sure — at most 20 ms before the row, and
  after the row before.  Where there is none (samples a tick close to a
  whole number: ticks before the row all fall on the same part of a
  sample), the row before gets a tempo of its own — at most ``MAX_STEER``
  times a tune, or ``STEER_PER_MIN`` a minute of it; past that the row has
  no cut: its notes stay in the region before them.

A cut is never after its row's first sample.

For most modules every row is cut at its own first sample, on its own tick
(``Grid.exact``).

Blocking; call from a worker thread.
"""
from __future__ import annotations

import bisect
import ctypes
import statistics
from fractions import Fraction
from dataclasses import dataclass, field

from soniqboom.core import tracker_voices

PPQ = 960
ROW_TICKS = PPQ // 4            # a row is a sixteenth note where the module says nothing else
CHUNK = 64                      # frames the leading render reads at once
MAX_TEMPOS = 64                 # more tempo changes than this: one tempo for the whole tune
BPM_MIN, BPM_MAX = 50.0, 200.0  # a row's note value is halved / doubled to stay in here
NOTE_MIN, NOTE_MAX = 1, 120     # libopenmpt's notes (1 = C-0; 61 = middle C)
NOTE_FADE, NOTE_CUT, NOTE_OFF = 253, 254, 255
CMD_NOTE, CMD_INSTRUMENT, CMD_VOLEFFECT, CMD_EFFECT, CMD_VOLUME, CMD_PARAM = range(6)
_VOLCMD_VOLUME = 1              # (libopenmpt's VOLCMD_VOLUME: the column holds 0..64)


@dataclass(frozen=True)
class Row:
    frame: int                  # the frame the row starts at
    order: int
    row: int
    pattern: int
    speed: int                  # ticks per row
    tempo: float                # the module's tempo
    rpb: int                    # rows per beat (the module's, else 4)


@dataclass(frozen=True)
class Note:
    frame: int                  # its row's first frame
    note: int                   # libopenmpt's note (1..120)
    inst: int                   # instrument / sample, 0-based (the channel's last one named)
    vol: int                    # the volume column's 0..64, or -1


@dataclass
class Notes:
    channels: int
    ons: "list[list[Note]]" = field(default_factory=list)     # per channel, in play order
    offs: "list[list[int]]" = field(default_factory=list)     # per channel: frames of note-off / cut rows


def _bind(lib) -> None:
    if getattr(lib, "_sb_daw_bound", False):
        return
    V, i32 = ctypes.c_void_p, ctypes.c_int32
    tracker_voices._bind_instruments(lib)
    for fn in ("openmpt_module_get_current_order", "openmpt_module_get_current_row",
               "openmpt_module_get_current_pattern", "openmpt_module_get_current_speed"):
        getattr(lib, fn).argtypes = [V]
        getattr(lib, fn).restype = i32
    try:
        lib.openmpt_module_get_current_tempo2.argtypes = [V]
        lib.openmpt_module_get_current_tempo2.restype = ctypes.c_double
        lib._sb_daw_tempo2 = True
    except AttributeError:
        lib.openmpt_module_get_current_tempo.argtypes = [V]
        lib.openmpt_module_get_current_tempo.restype = i32
        lib._sb_daw_tempo2 = False
    try:
        lib.openmpt_module_get_pattern_rows_per_beat.argtypes = [V, i32]
        lib.openmpt_module_get_pattern_rows_per_beat.restype = i32
        lib._sb_daw_rpb = True
    except AttributeError:
        lib._sb_daw_rpb = False
    lib._sb_daw_bound = True


def probe_rows(mk, frames: int, should_stop=None) -> "list[Row]":
    """Every row the render plays in its first ``frames`` frames, in play
    order, with the frame it starts at.  ``mk()`` makes a ``TrackerRender``
    of the plan (two are used, both closed here).  (Its time is the two
    renders': a third render to narrow the chunk down first was slower.)"""
    lead, shadow = mk(), None
    try:
        shadow = mk()
        lib = lead._lib
        _bind(lib)
        read = lib.openmpt_module_read_interleaved_float_stereo
        rate = tracker_voices.RATE
        buf = (ctypes.c_float * (2 * CHUNK))()
        one = (ctypes.c_float * 2)()
        lm, sm = lead._mod, shadow._mod

        def pos(m) -> "tuple[int, int]":
            return (lib.openmpt_module_get_current_order(m), lib.openmpt_module_get_current_row(m))

        def row_at(m, frame: int) -> Row:
            o, r = pos(m)
            pat = int(lib.openmpt_module_get_current_pattern(m))
            tempo = (float(lib.openmpt_module_get_current_tempo2(m)) if lib._sb_daw_tempo2
                     else float(lib.openmpt_module_get_current_tempo(m)))
            rpb = int(lib.openmpt_module_get_pattern_rows_per_beat(m, pat)) if lib._sb_daw_rpb else 0
            return Row(frame, int(o), int(r), pat, int(lib.openmpt_module_get_current_speed(m)),
                       tempo, rpb if 1 <= rpb <= 64 else 4)

        rows: "list[Row]" = []
        at, prev = 0, None
        while at < frames:
            if should_stop is not None and should_stop():
                break
            n = int(read(lm, rate, min(CHUNK, frames - at), buf))
            if n <= 0:
                break
            if pos(lm) == prev:
                if int(read(sm, rate, n, buf)) != n:      # (keeps step with the lead)
                    break
                at += n
                continue
            # The row changed somewhere in these n frames: the shadow walks
            # them a frame at a time (a row may be shorter than the chunk).
            for k in range(n):
                if int(read(sm, rate, 1, one)) != 1:
                    break
                cur = pos(sm)
                if cur != prev:
                    # (libopenmpt moves to a row when it renders its first
                    # frame: the frame just read)
                    rows.append(row_at(sm, at + k))
                    prev = cur
            at += n
        return rows
    finally:
        lead.close()
        if shadow is not None:
            shadow.close()


def read_notes(mk, rows: "list[Row]") -> Notes:
    """The note-ons and note-offs of ``rows``, per channel.  A note with no
    instrument number plays the channel's last one; one before any
    instrument was named is no note-on."""
    r = mk()
    try:
        lib, mod = r._lib, r._mod
        _bind(lib)
        cmd = lib.openmpt_module_get_pattern_row_channel_command
        n = r.voices
        out = Notes(n, [[] for _ in range(n)], [[] for _ in range(n)])
        last = [0] * n
        for row in rows:
            for c in range(n):
                note = int(cmd(mod, row.pattern, row.row, c, CMD_NOTE))
                inst = int(cmd(mod, row.pattern, row.row, c, CMD_INSTRUMENT))
                if inst:
                    last[c] = inst
                if NOTE_MIN <= note <= NOTE_MAX:
                    if not last[c]:
                        continue
                    vol = -1
                    if int(cmd(mod, row.pattern, row.row, c, CMD_VOLEFFECT)) == _VOLCMD_VOLUME:
                        vol = min(64, int(cmd(mod, row.pattern, row.row, c, CMD_VOLUME)))
                    out.ons[c].append(Note(row.frame, note, last[c] - 1, vol))
                elif note in (NOTE_FADE, NOTE_CUT, NOTE_OFF):
                    out.offs[c].append(row.frame)
        return out
    finally:
        r.close()


# ── the tempo grid ──────────────────────────────────────────────────────────

BPM_STEP = 10000                # a project keeps a tempo to 1 / this of a BPM
# The part of a sample a tick's place may have for its sample to be sure: under
# a half, and clear of both edges by far more than double arithmetic loses.
SURE = (Fraction(1, 10 ** 6), Fraction(1, 2) - Fraction(1, 10 ** 6))
BACK_PER_S = 50                 # a cut is at most 1 / this of a second before its row
MAX_STEER = 2000                # rows of uneven lengths given a tempo of their own, a tune …
STEER_PER_MIN = 240             # … or this many a minute of it, where that is more
BAND = (Fraction(1, 20), Fraction(9, 20))    # where a row's tick is kept past the row's sample


@dataclass(frozen=True)
class Segment:
    tick: int                   # its first tick
    start: Fraction             # … and where that tick is, in samples (as a DAW works it out)
    spt: Fraction               # samples per tick, of the tempo as a project keeps it
    row_ticks: int              # ticks a row lasts
    pure: bool = True           # every segment before it is of binary fractions of a sample a tick

    @property
    def sample(self) -> int:
        return self.start.numerator // self.start.denominator


def _dyadic(x: Fraction) -> bool:
    d = x.denominator
    return d & (d - 1) == 0


def _sure(spt: Fraction, pure: bool, place: Fraction) -> bool:
    """Is the sample of a tick at ``place`` — in a segment of ``spt`` samples
    a tick — the same rounded down and to the nearest, and far enough from
    both edges that the arithmetic of the program placing it can't tip it?
    A whole sample is only where binary fractions alone lead to it
    (``pure``: in every segment before, too): that is exact in any
    arithmetic; thirds of a sample that add up to a whole one are not."""
    part = place - (place.numerator // place.denominator)
    if part == 0:
        return place == 0 or (pure and _dyadic(spt))     # (the tune's first tick is its first sample)
    return SURE[0] <= part <= SURE[1]


class Grid:
    """Frames ⇄ ticks.  ``row_ticks``: the tick of every row, by its first
    frame; ``stretches``: ``(tick, exact samples per tick)`` of each stretch
    of rows — the tune's own tempos, without what ``make_grid`` adds to keep
    the rows on their samples."""

    def __init__(self, rate: int, segments: "list[Segment]", frames: int,
                 row_ticks: "dict[int, int] | None" = None,
                 stretches: "list[tuple[int, Fraction]] | None" = None):
        self.rate, self.segments, self.frames = int(rate), segments, int(frames)
        self.exact = False      # every row of the tune is cut exactly at its start, on its own tick
        self.uncut = 0          # rows with no place to cut at that is sure
        self._ticks = [s.tick for s in segments]
        self._starts = [s.start for s in segments]
        self._row_tick = dict(row_ticks or {})
        self._cuts: "dict[int, tuple[int, int] | None]" = {}
        self._row_at = sorted(set(self._row_tick.values()))
        self.stretches = list(stretches) if stretches else [(s.tick, s.spt) for s in segments]

    def _seg_at(self, sample: int) -> Segment:
        return self.segments[max(0, bisect.bisect_right(self._starts, sample) - 1)]

    def _seg_of(self, tick: int) -> Segment:
        return self.segments[max(0, bisect.bisect_right(self._ticks, tick) - 1)]

    @staticmethod
    def _place(s: Segment, tick: int) -> Fraction:
        return s.start + (int(tick) - s.tick) * s.spt

    @staticmethod
    def _sure(s: Segment, place: Fraction) -> bool:
        if place == s.start and place.denominator == 1:
            return s.pure or place == 0          # (its first tick is where the segments before it end)
        return _sure(s.spt, s.pure, place)

    def nominal_tick(self, sample: int) -> int:
        """A row's own tick (``sample``: its first frame); for any other
        sample the tick nearest it."""
        sample = max(0, int(sample))
        t = self._row_tick.get(sample)
        if t is not None:
            return t
        s = self._seg_at(sample)
        return s.tick + max(0, round((sample - s.start) / s.spt))

    def tick_at(self, sample: int) -> "tuple[int, int] | None":
        """``(tick, sample of that tick)`` to cut at for a row starting at
        ``sample``: its own tick where that tick's place is sure and in the
        row's first sample, else the nearest one before it that is sure —
        after the row before, and at most 1 / ``BACK_PER_S`` of a second
        before the row.  None where there is none: no cut."""
        sample = int(sample)
        if sample in self._cuts:
            return self._cuts[sample]
        t = self.nominal_tick(sample)
        i = bisect.bisect_left(self._row_at, t)
        first = self._row_at[i - 1] + 1 if i else 0        # (the tick after the row before's own)
        floor = sample - self.rate // BACK_PER_S
        cut = None
        for c in range(t, first - 1, -1):
            s = self._seg_of(c)                           # (it may lie in the segment before)
            place = self._place(s, c)
            if place < floor:
                break
            if place < sample + 1 and self._sure(s, place):
                cut = c, place.numerator // place.denominator
                break
        self._cuts[sample] = cut
        return cut

    def sample_of(self, tick: int) -> int:
        place = self._place(self._seg_of(tick), tick)
        return place.numerator // place.denominator

    def bpm(self, s: Segment) -> float:
        """The segment's tempo — a whole number of 1 / ``BPM_STEP`` BPM."""
        return float(Fraction(60 * self.rate, PPQ) / s.spt)

    def usec_per_quarter(self, s: Segment) -> int:
        return max(1, round(PPQ * s.spt * 1_000_000 / self.rate))

    def tempo_points(self) -> "list[tuple[int, float]]":
        """The project's tempo map: every segment."""
        return [(s.tick, self.bpm(s)) for s in self.segments]

    def midi_tempos(self) -> "list[tuple[int, int]]":
        """``(tick, microseconds a quarter note)`` for a MIDI file: the
        stretches' own tempos (from the rows' lengths), not the tempos a
        project gets to keep its rows on their samples."""
        out: "list[tuple[int, int]]" = []
        for tick, spt in self.stretches:
            usec = max(1, round(PPQ * spt * 1_000_000 / self.rate))
            if not out:
                out.append((0, usec))
            elif usec != out[-1][1]:
                out.append((tick, usec))
        return out

    def stretch_bpms(self) -> "list[float]":
        """The tune's tempos one hears: a stretch's own, where it is a
        hundredth of a BPM or more from the one before."""
        out: "list[float]" = []
        for _tick, spt in self.stretches:
            b = float(Fraction(60 * self.rate, PPQ) / spt)
            if not out or abs(b - out[-1]) >= 0.01:
                out.append(b)
        return out

    def tempo_changes(self) -> int:
        """Tempo changes one hears."""
        return max(0, len(self.stretch_bpms()) - 1)

    @property
    def end_tick(self) -> int:
        s = self.segments[-1]
        left = Fraction(self.frames) - s.start
        return s.tick + max(0, -((-left) // s.spt))        # (rounded up: the tick at or past the end)


def _row_ticks(row_len: Fraction, rpb: int, rate: int) -> int:
    """Ticks a row lasts: the module's rows per beat (4: a sixteenth note),
    halved or doubled while the tempo that makes would be out of a usual
    range (speed 3 at tempo 135: 8 rows a beat at 135 BPM, not 4 at 270)."""
    ticks = max(15, PPQ // max(1, rpb))

    def bpm(t: int) -> float:
        return 60.0 * rate * t / (PPQ * float(row_len))
    while bpm(ticks) > BPM_MAX and ticks % 2 == 0 and ticks > 30:
        ticks //= 2
    while bpm(ticks) < BPM_MIN and ticks < 4 * PPQ:
        ticks *= 2
    return ticks


def _kept_spts(row_len: Fraction, row_ticks: int, rate: int) -> "tuple[Fraction, Fraction, Fraction]":
    """Samples per tick at the tempos a project can keep for rows of
    ``row_len`` samples and ``row_ticks`` ticks: ``(nearest, the one a
    little longer, the one a little shorter)`` — all three the same where
    the rows' own tempo is a whole number of 1 / ``BPM_STEP`` BPM."""
    bpm = Fraction(60 * rate * row_ticks, PPQ) / row_len * BPM_STEP

    def spt(kept: int) -> Fraction:
        return Fraction(60 * rate * BPM_STEP, PPQ * max(1, kept))
    lo = bpm.numerator // bpm.denominator
    hi = lo if bpm.denominator == 1 else lo + 1
    return spt(round(bpm)), spt(lo), spt(hi)


def _kept(spt: Fraction, rate: int) -> Fraction:
    """Samples per tick at the kept tempo nearest the tempo of ``spt``."""
    bpm = Fraction(60 * rate * BPM_STEP, PPQ) / spt
    return Fraction(60 * rate * BPM_STEP, PPQ * max(1, round(bpm)))


def make_grid(rows: "list[Row]", frames: int, rate: int) -> Grid:
    """The tune's grid: a stretch per run of rows of one length (and
    rows-per-beat) — with more than ``MAX_TEMPOS`` of them (a tune that
    swings by changing speed every row) one stretch for the tune — and in
    it the segments that keep its rows' ticks on their samples (the module
    docstring)."""
    if not rows:
        return Grid(rate, [Segment(0, Fraction(0), Fraction(rate, 2 * PPQ), ROW_TICKS)], frames)
    lens = [rows[i + 1].frame - rows[i].frame for i in range(len(rows) - 1)]
    lens.append(lens[-1] if lens else max(1, frames - rows[-1].frame))

    def fits(length: int, base: int) -> bool:
        """Is a row of ``length`` one of the stretch whose rows are ``base``
        long: that long (a sample or two beside it), or a whole number of
        times that (a pattern delay)?"""
        m = max(1, round(length / base))
        return m <= 64 and abs(length - m * base) <= 2

    # (first row, last row, row length, row ticks, every row that long or a whole times it)
    runs: "list[tuple[int, int, Fraction, int, bool]]" = []
    i = 0
    while i < len(rows):
        j, base = i, lens[i]
        # (a stretch that opens with a delayed row: its rows are the next row's length)
        if (i + 1 < len(rows) and rows[i + 1].rpb == rows[i].rpb
                and rows[i + 1].speed == rows[i].speed and lens[i + 1] < base
                and fits(base, lens[i + 1])):
            base = lens[i + 1]
        # (the same speed: a row twice as long at twice the speed is a slower
        # tempo, not a delayed row)
        while (j + 1 < len(rows) and rows[j + 1].rpb == rows[i].rpb
               and rows[j + 1].speed == rows[i].speed and fits(lens[j + 1], base)):
            j += 1
        part = lens[i:j + 1]
        plain = [x for x in part if abs(x - base) <= 2]
        whole = all(x % base == 0 for x in part)
        ln = Fraction(base) if len(set(plain)) == 1 else Fraction(sum(plain), len(plain))
        rt = _row_ticks(ln, rows[i].rpb, rate)
        if runs and runs[-1][2:] == (ln, rt, whole):
            runs[-1] = (runs[-1][0], j, ln, rt, whole)
        else:
            runs.append((i, j, ln, rt, whole))
        i = j + 1
    if len(runs) > MAX_TEMPOS:
        ln = Fraction(statistics.median_low(lens))
        rt = _row_ticks(ln, statistics.mode(r.rpb for r in rows), rate)
        runs = [(0, len(rows) - 1, ln, rt, all(x % ln == 0 for x in lens))]

    segs: "list[Segment]" = []

    def pure_of(spt: Fraction, rt: int) -> bool:
        """Of the segment a row at ``spt`` is in: the one at hand, or a new one."""
        if not segs:
            return True
        if (segs[-1].spt, segs[-1].row_ticks) == (spt, rt):
            return segs[-1].pure
        return segs[-1].pure and _dyadic(segs[-1].spt)

    def segment(tick: int, place: Fraction, spt: Fraction, rt: int) -> None:
        if not (segs and (segs[-1].spt, segs[-1].row_ticks) == (spt, rt)):
            segs.append(Segment(tick, place, spt, rt, pure_of(spt, rt)))

    row_tick: "dict[int, int]" = {}
    stretches: "list[tuple[int, Fraction]]" = []
    back = rate // BACK_PER_S
    steers = max(MAX_STEER, STEER_PER_MIN * frames // (60 * rate))     # (left)
    tick, place = 0, Fraction(0)                        # of the row at hand
    for ri, (first, last, ln, rt, whole) in enumerate(runs):
        near, longer, shorter = _kept_spts(ln, rt, rate)
        cands = (near,) if longer == shorter else (longer, shorter)
        stretches.append((tick, ln / rt))
        spt = None                                      # (the stretch's tempo at hand)
        for r in range(first, last + 1):
            row_tick[rows[r].frame] = tick
            if r + 1 == len(rows):                      # (the last row: nothing after it to place)
                segment(tick, place, spt or near, rt)
                break
            nxt = rows[r + 1].frame
            gap = nxt - place                           # (to the next row, from this row's tick)
            ticks = max(1, round(gap / near))

            def fix() -> Fraction:
                """The kept tempo that puts the next row's tick a quarter
                of a sample past the row."""
                return _kept((gap + Fraction(1, 4)) / ticks, rate)

            if whole if r < last else runs[ri + 1][4]:
                # The next row is one of whole-length rows: its own tick is
                # to be sure — a fraction of a sample (BAND) past the row, or
                # on it where the arithmetic is exact.
                def ok(c: Fraction) -> bool:
                    ahead = ticks * c - gap
                    if BAND[0] <= ahead <= BAND[1]:
                        return True
                    return ahead == 0 and _dyadic(c) and pure_of(c, rt)
                if spt is not None and ok(spt):
                    use = spt
                else:
                    good = [c for c in cands if ok(c)]
                    if good:
                        use = spt = min(good, key=lambda c: abs(ticks * c - gap - Fraction(1, 4)))
                    else:
                        use = fix()                     # (this row alone)
            else:
                # Rows of uneven lengths: their one tempo, where the next row
                # then has a sure tick to be cut at within reach.
                use = spt = near

                def reach(c: Fraction) -> bool:
                    at, pure = place + ticks * c, pure_of(c, rt)
                    for k in range(ticks):
                        p = at - k * c
                        if p < nxt - back:
                            return False
                        if p < nxt + 1 and _sure(c, pure, p):
                            return True
                    return False
                if not reach(use) and steers > 0:
                    c = fix()
                    if reach(c):
                        use, steers = c, steers - 1
            segment(tick, place, use, rt)
            tick, place = tick + ticks, place + ticks * use
    grid = Grid(rate, segs, frames, row_tick, stretches)
    exact = True
    for r in rows:
        cut = grid.tick_at(r.frame)
        if cut is None:
            grid.uncut += 1
        exact = exact and cut == (row_tick[r.frame], r.frame)
    grid.exact = exact
    return grid


def order_markers(rows: "list[Row]", grid: Grid, limit: int = 250) -> "list[tuple[int, str]]":
    """``(tick, "Order 03 - Pattern 07")`` where the play enters an order."""
    out, prev = [], None
    for r in rows:
        if r.order != prev:
            prev = r.order
            out.append((grid.nominal_tick(r.frame), f"Order {r.order:02d} - Pattern {r.pattern:02d}"))
            if len(out) >= limit:
                break
    return out
