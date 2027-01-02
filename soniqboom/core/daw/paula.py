# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An Amiga tune's four Paula channels and their notes, from uade123's
``--write-audio`` dump.

uade123 3.05 writes, with ``--write-audio <file>``, a 16-byte magic and then
12-byte big-endian frames: ``tdelta`` (int32; its top bit marks an *event*
frame, the rest is the time since the frame before, in Paula clock cycles —
3,546,895 a second on a PAL Amiga), then either the four channels' outputs
(int16 each: the sample times the volume, what the chip plays) or an event:
channel (byte), type (byte), value (uint16).  What the types are, measured
on the dumps of 17 formats (and a ProTracker module whose notes libopenmpt
reads: the keys of its DMA starts are libopenmpt's, note for note):

* 1 volume (0–64), 2 period, 4 length, 5 / 6 the sample address's high /
  low word — the registers a player writes;
* 7 the channel's DMA started: the sample at the address plays from its
  start — a note (on the module its order, keys and instruments are the
  ones libopenmpt reads);
* 8 an output sample: channel 0 the left value, channel 1 the right — the
  very samples of uade's output (its WAV), one pair each 1/44,100 s;
* 9 the channel's sample ended and starts over (its loop): frequent, unused.

An audio frame's outputs are what the channels played *since the audio
frame before it*.  uade's default resampler is a box filter: an output
sample is each channel's output averaged over the cycles since the sample
before (truncated to an integer), L = 2 × (ch 0 + ch 3), R = 2 × (ch 1 +
ch 2) at ``--panning=0`` — rebuilt that way from the dump (``split``), the
channels add up to uade's output exactly (every sample of 19 tunes of 17
formats, against the render that plays; the dump's very first sample
began before it, and is shared out as the output has it).  With
the LED filter on (the tune switches it; ``--filter=A1200``) uade filters
that sum: three one-pole low-passes at 7 kHz (``LED_HZ``); ``split`` filters
each channel the same way where the output says the filter was on.

``split`` reads the dump as uade writes it (a FIFO: it is ~2.4 MB a second
of tune and is never stored), lines it up with the render that plays (the
dump starts a few thousand samples after uade's WAV does) and writes each
channel as a stereo WAV, placed as Paula places it; ``notes`` reads the
register events: a note where a channel's DMA starts, and — for the synth
players that keep DMA running (Future Composer, AHX, SoundMon …) — where the
volume rises from 0, or the period jumps to another semitone and stays
(``HOLD_S``: an arpeggio's steps and a vibrato are no notes) — unless the
channel's DMA starts within a tick of it (``MERGE_S``: the player set the
note's registers first).  A note's key
is its period on the ProTracker grid (period 428: middle C), its velocity
the volume register, its instrument the sample address it plays from.

Stdlib only; blocking.
"""
from __future__ import annotations

import bisect
import math
import struct
import sys
from array import array
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import accumulate, chain, compress, islice, repeat
from operator import add, mul, sub, truediv
from pathlib import Path

from soniqboom.core.daw import timeline

MAGIC = b"uade_osc_0\x00\xec\x17\x31\x03\x09"
FRAME = 12
CLOCK = 3546895                 # Paula's clock on a PAL Amiga, Hz
RATE = 44100                    # uade123's output rate (its default ``--frequency``)
CHUNK_FRAMES = 1 << 16          # dump frames read at once (768 KB)
LED_HZ = 7000                   # uade's A1200 LED filter: three one-pole low-passes there
PAN = (0, 1, 1, 0)              # Paula's channels: 0 and 3 left, 1 and 2 right
SIDE = ("left", "right", "right", "left")
PERIOD_C = 428                  # ProTracker's C-2 (libopenmpt's C-5, note 61): middle C
HOLD_S = 0.045                  # a period a running channel jumps to is a note once it stayed this long
STEP = 0.75                     # semitones from the note's pitch that are another pitch
LOOK_S = 0.006                  # a note's period and volume: those written within this of its start
MERGE_S = 0.03                  # a DMA start this soon after a period / volume note is that note
MAX_EVENTS = 4_000_000          # register events kept for the notes (more: no notes)
_ALIGN_CHECK = 2048             # samples compared to line the dump up with the render
_ALIGN_SEARCH_S = 90            # how far into the render a dump's start is looked for
_WARM = 64                      # samples the LED filter runs before a stretch it is needed for

_LITTLE = sys.byteorder == "little"
_AUD = bytes(0 if b >= 0x80 else 1 for b in range(256))
_SHORT = bytes(1 if b in (0, 0x80) else 0 for b in range(256))
_EVT = bytes(1 if b >= 0x80 else 0 for b in range(256))
_IS = [bytes(1 if b == v else 0 for b in range(256)) for v in (0, 1, 8)]
_REG = bytes(1 if b in (1, 2, 4, 5, 6, 7) else 0 for b in range(256))
_CH4 = bytes(1 if b < 4 else 0 for b in range(256))
EV_VOL, EV_PER, EV_LEN, EV_LCH, EV_LCL, EV_DMA = 1, 2, 4, 5, 6, 7


def _and(*masks: bytes) -> bytes:
    """Byte-wise AND of 0/1 masks of one length."""
    n = len(masks[0])
    x = int.from_bytes(masks[0], "big")
    for m in masks[1:]:
        x &= int.from_bytes(m, "big")
    return x.to_bytes(n, "big")


def _a0(rate: int, hz: int) -> float:
    """uade's one-pole coefficient (``rc_calculate_a0``: the cutoff corrected
    for the bilinear transform)."""
    if hz >= rate / 2:
        return 1.0
    om = math.tan(math.pi * hz / rate) * 2
    return 1 / (1 + 1 / om)


@dataclass
class Split:
    """What ``split`` made."""
    offset: int = 0             # render frame of the dump's first output sample
    aligned: bool = False
    frames: int = 0             # frames written to each channel's file (from the render's start)
    compared: int = 0           # render frames compared with the dump's output
    same: int = 0               # … that are the same in every bit
    channels_sum_err: int = 0   # frames where the channels don't add up to the render
    err_energy: float = 0.0     # Σ (render − channels' sum)², over the render's frames
    ref_energy: float = 0.0     # Σ render²
    led: int = 0                # frames made with the LED filter on
    heard: "list[bool]" = field(default_factory=lambda: [False] * 4)
    dump_bytes: int = 0
    # the register events, at render frames (``events()``)
    ev_f: "array" = field(default_factory=lambda: array("q"))
    ev_ct: bytearray = field(default_factory=bytearray)
    ev_v: "array" = field(default_factory=lambda: array("H"))
    events_dropped: bool = False

    def events(self):
        """``(render frame, channel, type, value)`` of every register event."""
        ct = self.ev_ct
        for i, (f, v) in enumerate(zip(self.ev_f, self.ev_v)):
            yield f, ct[2 * i], ct[2 * i + 1], v

    def residual_db(self) -> "float | None":
        """The channels' sum against the render, in dB (None: they are equal)."""
        if self.err_energy <= 0 or self.ref_energy <= 0:
            return None
        return 10 * math.log10(self.err_energy / self.ref_energy)


class _Wav:
    """A 16-bit stereo WAV written as it goes; its sizes set at ``close``."""

    def __init__(self, path: Path, rate: int):
        self.fh = open(path, "wb")
        self.rate, self.frames = rate, 0
        self.fh.write(self._header(0))

    def _header(self, frames: int) -> bytes:
        n = frames * 4
        return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
                + struct.pack("<IHHIIHH", 16, 1, 2, self.rate, self.rate * 4, 4, 16)
                + b"data" + struct.pack("<I", n))

    def zeros(self, n: int) -> None:
        while n > 0:
            k = min(n, 1 << 16)
            self.fh.write(bytes(4 * k))
            self.frames += k
            n -= k

    def write(self, side: int, vals) -> None:
        out = array("h", bytes(4 * len(vals)))
        out[side::2] = vals if isinstance(vals, array) else array("h", vals)
        if not _LITTLE:
            out.byteswap()
        self.fh.write(out.tobytes())
        self.frames += len(vals)

    def close(self) -> None:
        try:
            self.fh.seek(0)
            self.fh.write(self._header(self.frames))
        finally:
            self.fh.close()


class _Reader:
    """The dump's frames, a chunk at a time, as output samples: per channel
    its rebuilt value, and the output's left and right."""

    def __init__(self):
        self.t = 0                          # Paula cycles at the last frame read
        self.ta: "int | None" = None         # … at the last audio frame (None: none yet)
        self.p = [0, 0, 0, 0]               # each channel's area through the last audio frame
        self.pb = [0, 0, 0, 0]              # … through the last output sample
        self.tb = 0                         # time of the last output sample
        self.k = 0                          # output samples so far
        self.lq: "list[int]" = []           # left outputs not yet paired with a right one
        self.rq: "list[int]" = []
        self.cq: "list[list[int]]" = [[], [], [], []]
        # (the register events: dump sample, channel and type, value)
        self.ev_f = array("q")
        self.ev_ct = bytearray()
        self.ev_v = array("H")
        self.dropped = False
        self.sampled = False                # (an output sample of the channels made)
        self._first: "int | None" = None    # (the dump's first one, in ``cq``: until it is set right)

    def feed(self, data: bytes) -> None:
        n = len(data) // FRAME
        u = array("H", data)
        s = array("h", data)
        if _LITTLE:
            u.byteswap()
            s.byteswap()
        flag = data[0::FRAME]
        tl = u[1::6]
        if data[1::FRAME].count(0) == n and flag.translate(_SHORT).count(1) == n:
            dt = tl                                     # (every delta under 65,536 cycles)
        else:
            dt = [((h & 0x7FFF) << 16) | lo for h, lo in zip(u[0::6], tl)]
        aud = flag.translate(_AUD)
        evt = flag.translate(_EVT)
        chb, tyb = data[4::FRAME], data[5::FRAME]
        is8 = tyb.translate(_IS[2])
        e8l = _and(evt, chb.translate(_IS[0]), is8)
        e8r = _and(evt, chb.translate(_IS[1]), is8)
        times = list(accumulate(dt, initial=self.t))
        self.t = times[-1]
        fresh = self.ta is None
        if fresh:
            # (the dump's first audio frame: the channels played since the
            # frame before it — their DMA start — a sample's cycles at most)
            i0 = aud.find(1)
            if i0 >= 0:
                self.ta = max(times[i0], times[i0 + 1] - CLOCK // RATE)
                self.tb = times[i0 + 1] - CLOCK // RATE
        ta = list(compress(islice(times, 1, None), aud))
        if ta:
            da = list(map(sub, ta, chain((self.ta,), ta)))
            tax = [self.ta] + ta
            self.ta = ta[-1]
        else:
            da, tax = [], [self.ta]
        pa = []
        for c in range(4):
            col = compress(s[2 + c::6], aud)
            pc = list(accumulate(map(mul, col, da), initial=self.p[c]))
            self.p[c] = pc[-1]
            pa.append(pc)
        # (an output sample's channel values: the area since the one before
        # over its cycles — the last audio frame before it is its end)
        cnt = list(accumulate(aud, initial=0))
        b = list(compress(cnt, e8l))
        nb = len(b)
        if b and fresh:
            # (output samples before the dump's first audio frame: silent)
            pre = b.count(0)
            for q in self.cq:
                q += repeat(0, pre)
            b = b[pre:]
        lnew = list(compress(s[3::6], e8l))
        if b:
            tk = list(map(tax.__getitem__, b))
            dur = list(map(sub, tk, chain((self.tb,), tk)))
            first = not self.sampled
            if first:
                # (the dump's first sample: a whole sample's cycles — 80 or 81,
                # as uade's 80.43 fall — silent before the dump)
                dur[0] = CLOCK // RATE
                self.sampled = True
            if 0 in dur:
                dur = [d or 1 for d in dur]
            at = len(self.cq[0])
            for c in range(4):
                pk = list(map(pa[c].__getitem__, b))
                # (C's integer division: toward zero, as ``int`` of the quotient)
                avg = list(map(int, map(truediv, map(sub, pk, chain((self.pb[c],), pk)), dur)))
                self.cq[c] += map(add, avg, avg)
                self.pb[c] = pk[-1]
            self.tb = tk[-1]
            if first:
                self._first = at
        self.lq += lnew
        self.rq += compress(s[3::6], e8r)
        # the registers a player writes, at the output sample they come in
        reg = _and(evt, tyb.translate(_REG), chb.translate(_CH4))
        if reg.count(1):
            if len(self.ev_v) > MAX_EVENTS:
                self.dropped = True
            else:
                pos8 = list(compress(range(n), e8l))
                base = self.k
                for i in compress(range(n), reg):
                    self.ev_f.append(base + bisect.bisect_left(pos8, i))
                    self.ev_ct += data[4 + i * FRAME:6 + i * FRAME]
                    self.ev_v.append(u[6 * i + 3])
        self.k += nb

    def _fix_first(self) -> None:
        """The dump's first sample of the channels: what they played before
        its first audio frame isn't in the dump — the output is: each side
        shared between its two channels as the dump has them."""
        i = self._first
        for (x, y, q) in ((0, 3, self.lq), (1, 2, self.rq)):
            want, a, b = q[i], self.cq[x][i], self.cq[y][i]
            if a + b == want:
                continue
            if not b or not a or (a > 0) != (b > 0):
                a, b = (want, 0) if abs(a) >= abs(b) else (0, want)
            else:
                a = int(want * a / (a + b))
                b = want - a
            self.cq[x][i], self.cq[y][i] = _clamp(a), _clamp(b)
        self._first = None

    def take(self) -> "tuple[list[list[int]], list[int], list[int]]":
        """The output samples complete so far (their left and right both read)."""
        if self._first is not None and len(self.lq) > self._first and len(self.rq) > self._first:
            self._fix_first()
        m = min(len(self.lq), len(self.rq), len(self.cq[0]))
        if self._first is not None:
            self._first -= m                # (still waiting for its right side: where it moves to)
        cs = [q[:m] for q in self.cq]
        lo, ro = self.lq[:m], self.rq[:m]
        for q in self.cq:
            del q[:m]
        del self.lq[:m]
        del self.rq[:m]
        return cs, lo, ro


def _clamp(v: float) -> int:
    v = int(v)
    return -32768 if v < -32768 else 32767 if v > 32767 else v


class _Led:
    """Each channel through uade's A1200 LED filter, where the output says
    it was on: a sample whose channels add up to the output as they are
    keeps them; another gets them filtered (the filter's state always runs:
    ``_WARM`` samples before a stretch that needs it settle it)."""

    def __init__(self, rate: int):
        self.a = _a0(rate, LED_HZ)
        self.hist: "list[list[int]]" = [[], [], [], []]

    def apply(self, cs: "list[list[int]]", lo: "list[int]", ro: "list[int]",
              st: Split) -> "list[list[int]]":
        m = len(lo)
        if not m:
            return cs
        same = (list(map(add, cs[0], cs[3])) == lo and list(map(add, cs[1], cs[2])) == ro)
        if not same:
            cs = self._filtered(cs, lo, ro, st)
        else:
            for c in range(4):
                self.hist[c] = (self.hist[c] + cs[c])[-_WARM:]
        return cs

    def _filtered(self, cs, lo, ro, st: Split):
        a, b = self.a, 1.0 - self.a
        out = []
        for c in range(4):
            r2 = r3 = r4 = 0.0
            for x in self.hist[c]:
                r2 = a * x + b * r2
                r3 = a * r2 + b * r3
                r4 = a * r3 + b * r4
            col = cs[c]
            f = [0] * len(col)
            for i, x in enumerate(col):
                r2 = a * x + b * r2
                r3 = a * r2 + b * r3
                r4 = a * r3 + b * r4
                f[i] = _clamp(r4)
            self.hist[c] = (self.hist[c] + col)[-_WARM:]
            out.append(f)
        u0, u1, u2, u3 = cs
        f0, f1, f2, f3 = out
        res = [list(u0), list(u1), list(u2), list(u3)]
        for i in range(len(lo)):
            eu = abs(lo[i] - u0[i] - u3[i]) + abs(ro[i] - u1[i] - u2[i])
            rl, rr = lo[i] - f0[i] - f3[i], ro[i] - f1[i] - f2[i]
            if not eu or (not (-2 <= rl <= 2 and -2 <= rr <= 2) and eu <= abs(rl) + abs(rr)):
                continue                    # (no filter: the channels as they are add up, or are nearer)
            st.led += 1
            # (a filtered sample: its pair's rounding put on the louder channel)
            for (x, y, want) in ((0, 3, lo[i]), (1, 2, ro[i])):
                fx, fy = out[x][i], out[y][i]
                rem = want - fx - fy
                if -2 <= rem <= 2:
                    if abs(fx) >= abs(fy):
                        fx += rem
                    else:
                        fy += rem
                res[x][i], res[y][i] = _clamp(fx), _clamp(fy)
        return res


def _first_nonzero_frame(fh, off: int, frames: int) -> "int | None":
    """The first frame of a 16-bit stereo WAV's data (at ``off``) that isn't
    digital silence, among its first ``frames``."""
    fh.seek(off)
    at = 0
    while at < frames:
        blk = fh.read(min(frames - at, 1 << 16) * 4)
        if not blk:
            return None
        z = len(blk) - len(blk.lstrip(b"\x00"))
        if z < len(blk):
            return at + z // 4
        at += len(blk) // 4
    return None


def _interleave(lo: "list[int]", ro: "list[int]") -> bytes:
    out = array("h", bytes(4 * len(lo)))
    out[0::2] = array("h", lo)
    out[1::2] = array("h", ro)
    if not _LITTLE:
        out.byteswap()
    return out.tobytes()


def _ref_read(fh, data_off: int, frame: int, n: int) -> bytes:
    fh.seek(data_off + 4 * frame)
    return fh.read(4 * n)


def _align(fh, data_off: int, ref_frames: int, lo: "list[int]", ro: "list[int]") -> "int | None":
    """The render frame of ``lo`` / ``ro``'s first sample (one that isn't
    silent): the render's first sample that isn't silent where the next
    ``_ALIGN_CHECK`` samples are the same, else where the dump's first ones
    are found in the render's first ``_ALIGN_SEARCH_S`` seconds.  None where
    they aren't in it."""
    n = min(_ALIGN_CHECK, len(lo))
    want = _interleave(lo[:n], ro[:n])
    span = min(ref_frames, RATE * _ALIGN_SEARCH_S)
    w0 = _first_nonzero_frame(fh, data_off, span)
    if w0 is None:
        return None
    if _ref_read(fh, data_off, w0, n) == want:
        return w0
    pat = want[:4 * min(n, 256)]
    fh.seek(data_off)
    hay = fh.read(4 * span)
    i = hay.find(pat)
    while i >= 0:
        if i % 4 == 0 and hay[i:i + len(want)] == want:
            return i // 4
        i = hay.find(pat, i + 1)
    # (a dump that starts before the render: the render's first sound in it)
    m = min(_ALIGN_CHECK, span - w0)
    have = _interleave(lo, ro)
    head = _ref_read(fh, data_off, w0, m)
    i = have.find(head[:4 * min(m, 256)])
    while i >= 0:
        if i % 4 == 0 and have[i:i + len(head)] == head:
            return w0 - i // 4
        i = have.find(head[:4 * min(m, 256)], i + 1)
    return None


def split(fh, ref: Path, ref_layout: "tuple[int, int]", outs: "list[Path]", *,
          stop=None) -> Split:
    """Read a ``--write-audio`` dump from ``fh`` (to its end, whatever
    happens: uade must never block on a full FIFO) and write the four
    channels to ``outs`` — 16-bit stereo WAVs at uade's rate, each channel on
    its side, from the render's first frame up to its last (``ref``: uade's
    16-bit stereo render of the tune that plays; ``ref_layout``: its data
    offset and frames).  ``Split.aligned`` False: the dump isn't that
    render's (the files are of no use).  ``stop()`` True: read on without
    looking (the files end there)."""
    st = Split()
    data_off, ref_frames = ref_layout
    head = _read_full(fh, len(MAGIC))
    st.dump_bytes += len(head)
    rd = _Reader()
    led = _Led(RATE)
    wavs: "list[_Wav]" = []
    pend: "list[tuple]" = []            # (output samples from the first audible one, until lined up)
    skipped = 0                         # dump samples before the first audible one
    written = 0                         # dump samples handled (written, or before the render)
    tail = b""
    ok = head == MAGIC
    try:
        rf = open(ref, "rb")
    except OSError:
        ok, rf = False, None

    def line_up(final: bool) -> bool:
        nonlocal pend, written, ok
        lo = [x for p in pend for x in p[1]]
        ro = [x for p in pend for x in p[2]]
        if not final and len(lo) < _ALIGN_CHECK:
            return False
        at = _align(rf, data_off, ref_frames, lo, ro)
        if at is None:
            ok = False
            return False
        st.offset, st.aligned = at - skipped, True
        wavs.extend(_Wav(p, RATE) for p in outs)
        lead = max(0, min(at, ref_frames))
        for w in wavs:
            w.zeros(lead)
        _lead_compare(rf, data_off, lead, st)
        written = skipped
        queued, pend = pend, []
        for g in queued:
            written = _emit(g, written, st, led, wavs, rf, data_off, ref_frames)
        return True

    try:
        while True:
            chunk = _read_full(fh, CHUNK_FRAMES * FRAME)
            if not chunk:
                break
            st.dump_bytes += len(chunk)
            if not ok or (stop is not None and stop()):
                continue                                    # (drained)
            data = tail + chunk if tail else chunk
            whole = len(data) - len(data) % FRAME
            tail = data[whole:]
            if not whole:
                continue
            rd.feed(data[:whole] if tail else data)
            got = rd.take()
            if not got[1]:
                continue
            if st.aligned:
                written = _emit(got, written, st, led, wavs, rf, data_off, ref_frames)
                continue
            if not pend:
                cs, lo, ro = got
                k0 = next((i for i, (x, y) in enumerate(zip(lo, ro)) if x or y), None)
                if k0 is None:
                    skipped += len(lo)
                    if skipped > RATE * _ALIGN_SEARCH_S:
                        ok = False                          # (silent so long: not this render)
                    continue
                skipped += k0
                got = ([c[k0:] for c in cs], lo[k0:], ro[k0:])
            pend.append(got)
            line_up(False)
        if stop is not None and stop():
            return st                                       # (cancelled: no more work)
        if ok and not st.aligned and pend:
            line_up(True)                                   # (a dump shorter than the check)
        if st.aligned:
            end = st.offset + written
            if end < ref_frames:
                # (the render plays on past the dump: what it holds there is no channel's)
                _tail_compare(rf, data_off, max(0, end), ref_frames, st)
                for w in wavs:
                    w.zeros(ref_frames - w.frames)
            st.frames = wavs[0].frames
            for f, v, i in zip(rd.ev_f, rd.ev_v, range(len(rd.ev_v))):
                f += st.offset
                if 0 <= f < ref_frames:
                    st.ev_f.append(f)
                    st.ev_v.append(v)
                    st.ev_ct += rd.ev_ct[2 * i:2 * i + 2]
            st.events_dropped = rd.dropped
    finally:
        for w in wavs:
            w.close()
        if rf is not None:
            rf.close()
    return st


def _sq(b: bytes) -> float:
    a = array("h", b)
    if not _LITTLE:
        a.byteswap()
    return float(sum(map(mul, a, a)))


def _lead_compare(rf, data_off: int, lead: int, st: Split) -> None:
    """The render's frames before the dump starts: the channels are silent there."""
    at = 0
    while at < lead:
        n = min(lead - at, 1 << 16)
        b = _ref_read(rf, data_off, at, n)
        e = _sq(b)
        st.ref_energy += e
        st.err_energy += e
        st.compared += n
        if e:
            z = array("h", b)
            st.channels_sum_err += sum(1 for i in range(0, len(z), 2) if z[i] or z[i + 1])
            st.same += n - sum(1 for i in range(0, len(z), 2) if z[i] or z[i + 1])
        else:
            st.same += n
        at += n


def _tail_compare(rf, data_off: int, start: int, end: int, st: Split) -> None:
    at = start
    while at < end:
        n = min(end - at, 1 << 16)
        b = _ref_read(rf, data_off, at, n)
        e = _sq(b)
        st.ref_energy += e
        st.err_energy += e
        st.compared += n
        if e:
            st.channels_sum_err += n
        else:
            st.same += n
        at += n


def _emit(got, written: int, st: Split, led: _Led, wavs, rf, data_off: int,
          ref_frames: int) -> int:
    """Write a stretch of output samples (dump samples ``written`` …) to the
    channels' files, within the render's frames, and compare it with the
    render."""
    cs, lo, ro = got
    m = len(lo)
    f0 = st.offset + written
    # (the render's frames this stretch covers: before its start, none; past its end, none)
    a = max(0, -f0)
    z = max(0, min(m, ref_frames - f0))
    if z > a:
        if a or z < m:
            cs = [c[a:z] for c in cs]
            lo, ro = lo[a:z], ro[a:z]
        cs = led.apply(cs, lo, ro, st)
        for c in range(4):
            col = cs[c]
            if not st.heard[c] and (col.count(0) != len(col)):
                st.heard[c] = True
            wavs[c].write(PAN[c], col)
        n = z - a
        b = _ref_read(rf, data_off, f0 + a, n)
        mine = _interleave(lo, ro)
        st.compared += n
        st.ref_energy += _sq(b)
        sums = _interleave(list(map(add, cs[0], cs[3])), list(map(add, cs[1], cs[2])))
        if b == mine and sums == mine:
            st.same += n
        else:
            r = array("h", b)
            q = array("h", sums)
            if not _LITTLE:
                r.byteswap()
                q.byteswap()
            if len(r) < len(q):
                r.extend(repeat(0, len(q) - len(r)))
            bad = 0
            for i in range(0, len(q), 2):
                dl, dr = r[i] - q[i], r[i + 1] - q[i + 1]
                if dl or dr:
                    bad += 1
                    st.err_energy += dl * dl + dr * dr
            st.channels_sum_err += bad
            st.same += n - bad
    return written + m


def _read_full(fh, n: int) -> bytes:
    """Up to ``n`` bytes — fewer only at the end (a FIFO hands out short reads)."""
    parts = []
    while n > 0:
        b = fh.read(n)
        if not b:
            break
        parts.append(b)
        n -= len(b)
    return b"".join(parts)


# ── notes ───────────────────────────────────────────────────────────────────

STREAM_PER_S = 25               # sample addresses a second a channel a player mixes into is given


def streamed(events, *, rate: int, frames: int) -> "list[int]":
    """The channels a player mixes several voices into in software (Hippel
    7V, Digital Mugician's 7-voice mode …): it hands Paula a new buffer
    every frame (``STREAM_PER_S`` sample addresses a second and more) at
    one rate (no period written after the channel started).  Their notes
    can't be told apart.  (Oktalyzer's mixed channels change their period:
    its module says which they are.)"""
    secs = max(1e-9, frames / rate)
    lcl, per, started = [0] * 4, [0] * 4, [False] * 4
    hi, addr = [0] * 4, [-1] * 4
    for _f, c, t, v in events:
        if not 0 <= c < 4:
            continue
        if t == EV_DMA:
            started[c] = True
        elif t == EV_LCH:
            hi[c] = v
        elif t == EV_LCL:
            a = (hi[c] << 16) | v
            lcl[c] += a != addr[c]          # (a new address: the same one rewritten is no buffer)
            addr[c] = a
        elif t == EV_PER and started[c]:
            per[c] += 1
    return [c for c in range(4) if lcl[c] >= STREAM_PER_S * secs and per[c] < secs]


def pitch(period: int) -> "float | None":
    """A period's pitch as libopenmpt's note number (61: middle C — period
    428, ProTracker's C-2), with its fraction; None for 0."""
    if period <= 0:
        return None
    return 61.0 + 12.0 * math.log2(PERIOD_C / period)


def notes(events, *, rate: int, frames: int,
          scale: Fraction = Fraction(1)) -> "tuple[timeline.Notes, list[str]]":
    """The four channels' notes from ``split``'s register events (frames of
    the render, at ``rate``), and the instruments' labels a note's ``inst``
    indexes ("Sample 01" — sample addresses, numbered as the tune first
    plays them).  ``scale``: the project's frames per render frame.  A note's
    ``note`` is libopenmpt's (61: middle C), its ``vol`` the volume register
    (0–64)."""
    out = timeline.Notes(4, [[] for _ in range(4)], [[] for _ in range(4)])
    hold, look, merge = int(HOLD_S * rate), int(LOOK_S * rate), int(MERGE_S * rate)
    per: "list[list[tuple[int, int, int]]]" = [[] for _ in range(4)]
    for f, c, t, v in events:
        if 0 <= c < 4 and 0 <= f < frames:
            per[c].append((f, t, v))
    insts: "dict[int, int]" = {}

    def at(f: int) -> int:
        return int(f * scale)

    for c, evs in enumerate(per):
        n = len(evs)
        vol = per_ = lch = addr = 0
        sounding = started = False          # (a note sounds; the channel's DMA started once)
        cur = prev = None               # (the note's pitch; the period's pitch written last)
        last: "tuple[int, str] | None" = None       # (frame, kind) of the channel's last note
        for i, (f, t, v) in enumerate(evs):
            kind = None
            if t == EV_VOL:
                if v == 0:
                    if sounding:
                        out.offs[c].append(at(f))
                    sounding = False
                elif vol == 0 and not sounding and started:
                    kind = "vol"                    # (a volume rising from silence)
                vol = v
            elif t == EV_PER:
                p = pitch(v)
                if (sounding and p is not None and cur is not None and prev is not None
                        and abs(p - cur) >= STEP and abs(p - prev) >= STEP):
                    kind, j = "per", i + 1
                    while j < n and evs[j][0] - f < hold:
                        jt, jv = evs[j][1], evs[j][2]
                        if jt == EV_PER:
                            q = pitch(jv)
                            if q is None or abs(q - p) >= STEP:
                                kind = None
                                break
                        elif jt == EV_VOL and jv == 0:
                            kind = None
                            break
                        j += 1
                per_ = v
                if p is not None:
                    prev = p
            elif t == EV_LCH:
                lch = v
            elif t == EV_LCL:
                addr = (lch << 16) | v
            elif t == EV_DMA:
                kind, started = "dma", True
            if kind is None:
                continue
            # the note's period and volume: the last written within a moment of its start
            p_, v_, j = per_, vol, i + 1
            while j < n and evs[j][0] - f <= look:
                if evs[j][1] == EV_PER and evs[j][2] > 0:
                    p_ = evs[j][2]
                elif evs[j][1] == EV_VOL:
                    v_ = evs[j][2]
                j += 1
            pp = pitch(p_)
            if pp is None or v_ == 0:
                if kind == "dma":
                    sounding = False                # (a sample started silent: no note yet)
                continue
            if last is not None:
                if last[1] == "dma" and f - last[0] <= look:
                    continue                        # (the registers set just after a DMA start)
                if kind == "dma" and last[1] != "dma" and f - last[0] <= merge:
                    out.ons[c].pop()                # (the registers set before it: a tick before, at most)
            sounding, cur = True, pp
            note = max(timeline.NOTE_MIN, min(timeline.NOTE_MAX, round(pp)))
            out.ons[c].append(timeline.Note(at(f), note, addr, min(64, v_)))   # (inst: for now)
            last = (f, kind)
    # the samples numbered as the tune first plays them
    for x in sorted((x.frame, c, x.inst) for c in range(4) for x in out.ons[c]):
        insts.setdefault(x[2], len(insts))
    for c in range(4):
        out.ons[c] = [timeline.Note(x.frame, x.note, insts[x.inst], x.vol) for x in out.ons[c]]
    labels = [f"Sample {i + 1:02d}" for i in range(len(insts))]
    return out, labels
