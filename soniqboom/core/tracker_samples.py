# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tracker module's own sample data, read from the module's bytes.

The tracker stems ZIPs carry a ``Samples/`` folder: each sample of the
module as stored in it, decoded from its storage form but never rendered.
libopenmpt (the engine that plays modules here) has no call that hands out
sample data, and the other module libraries aren't in the Docker image, so
this is a reader of its own, in the standard library: MOD (ProTracker's
layout, 15- and 31-sample, 4 to 99 channels), S3M, XM (FastTracker 2
v1.04, with ModPlug's ADPCM and OpenMPT's stereo samples) and IT / MPTM
(Impulse Tracker 2.14 / 2.15 compressed samples, ModPlug's ADPCM, delta,
signed / unsigned, big-endian, stereo).  Which reader runs is decided by
libopenmpt's own name for the module's format (``read_samples``' ``kind``).

``read_samples`` reads the headers only (cheap); each ``Slot.decode()``
decodes one sample — a caller runs them one by one off the event loop and
can stop between them.  Every length is checked against the bytes there
are and ``MAX_SAMPLE_BYTES`` before anything is allocated: a crafted module
can claim a huge sample, but it is refused before a byte of it is made.

The PCM handed out is a WAV's: 8-bit unsigned, 16-bit signed little-endian,
channels interleaved (``wav_bytes`` adds the header and the ``smpl`` chunk
with the loops).  A sample's rate is its middle-C (C-5) rate as its format
defines it: MOD 8363 Hz moved by the finetune (1/8 semitone a step), XM
8363 Hz moved by the relative note and finetune, S3M / IT the rate stored.
"""
from __future__ import annotations

import struct
import sys
from array import array
from itertools import accumulate

MAX_SAMPLE_BYTES = 64 << 20          # one sample's decoded PCM
C5 = 8363                            # the reference middle-C rate (Amiga PAL C-3 / MPT C-5)
_MAX_RATE = 0x3FFFFFFF               # (× 4 bytes a frame: the WAV's 32-bit byte rate)
_LE = sys.byteorder == "little"
_SIGN8 = bytes((i ^ 0x80) for i in range(256))     # signed ↔ unsigned 8-bit


class Unsupported(ValueError):
    """The module can't be read for its samples here (one line: why)."""


class Slot:
    """One sample slot of the module (``number``: its own, from 1).
    ``frames`` 0: no sample data (``synth``: what the slot is instead, e.g.
    an AdLib instrument).  ``problem``: why its data can't be decoded here
    ("" when it can).  ``loop`` / ``sustain``: ``(start, end,
    pingpong)`` in frames, the end exclusive (as trackers show it), or None."""

    __slots__ = ("number", "bits", "channels", "rate", "frames", "loop", "sustain",
                 "problem", "synth", "_decode")

    def __init__(self, number: int) -> None:
        self.number = number
        self.bits, self.channels, self.rate, self.frames = 8, 1, C5, 0
        self.loop: "tuple[int, int, bool] | None" = None
        self.sustain: "tuple[int, int, bool] | None" = None
        self.problem = ""
        self.synth = ""
        self._decode = None

    @property
    def nbytes(self) -> int:
        """Its decoded PCM's size."""
        return self.frames * self.channels * (self.bits // 8)

    def decode(self) -> bytes:
        """The sample's PCM, WAV order (see the module's doc).  Raises
        ``ValueError`` when it can't be made (``problem``, or over
        ``MAX_SAMPLE_BYTES``)."""
        if self.problem:
            raise ValueError(self.problem)
        if not self.frames or self._decode is None:
            return b""
        if self.nbytes > MAX_SAMPLE_BYTES:
            raise ValueError("larger than 64 MiB")
        pcm = self._decode()
        if len(pcm) != self.nbytes:                      # (never short: padded with silence)
            raise ValueError("decoded to the wrong size")
        return pcm


# ── the decoders ─────────────────────────────────────────────────────────────
# 8-bit data travels as bytes (the WAV's unsigned form at the end), 16-bit as
# array('H') of the signed values' bit patterns; ``n`` is a count of samples
# of one channel; data past the end of the module reads as silence.

def _take(data: bytes, pos: int, n: int) -> bytes:
    """``n`` bytes at ``pos``, zero-padded where the module ends."""
    if pos < 0:
        return bytes(n)
    got = data[pos:pos + n]
    return got + bytes(n - len(got)) if len(got) < n else got


def _s8(raw: bytes, signed: bool, delta: bool) -> bytes:
    """8-bit samples as signed bytes (their bit patterns)."""
    if delta:
        raw = bytes(v & 0xFF for v in accumulate(raw))
    return raw if signed else raw.translate(_SIGN8)


def _s16(raw: bytes, signed: bool, delta: bool, big: bool = False) -> "array":
    """16-bit samples as array('H') of signed bit patterns."""
    a = array("H")
    a.frombytes(raw[: len(raw) // 2 * 2])
    if big == _LE:
        a.byteswap()
    if delta:
        a = array("H", (v & 0xFFFF for v in accumulate(a)))
    if not signed:
        a = array("H", (v ^ 0x8000 for v in a))
    return a


def _adpcm(data: bytes, pos: int, n: int) -> bytes:
    """ModPlug's 4-bit ADPCM: a table of 16 deltas, then two samples a byte
    (low nibble first) — signed 8-bit."""
    table = _take(data, pos, 16)
    packed = _take(data, pos + 16, (n + 1) // 2)
    deltas = [(t - 256 if t > 127 else t) for t in table]
    out = bytearray(n)
    v = 0
    for i in range(n):
        b = packed[i >> 1]
        v = (v + deltas[(b >> 4) if i & 1 else (b & 0x0F)]) & 0xFF
        out[i] = v
    return bytes(out)


def _it_unpack(data: bytes, pos: int, n: int, is16: bool, it215: bool) -> "tuple[object, int]":
    """Impulse Tracker 2.14 (``it215``: 2.15, double delta) compressed
    samples, one channel of ``n``: blocks of 0x8000 (8-bit) / 0x4000
    (16-bit) samples, each a 16-bit byte count and an LSB-first bit stream
    of variable-width deltas (OpenMPT's ITDecompression, the reference).
    As there: a block of no bytes is passed over; one that ends early, or
    names a width the format doesn't have, ends there — the next block goes
    on from the sample it reached; what no block makes stays silent.
    Answers (signed bytes / array('H'), the position after the channel's
    blocks)."""
    if is16:
        top, fetch_a, lower_b, upper_b, mask, block = 17, 4, -8, 7, 0xFFFF, 0x4000
        out = array("H", bytes(2 * n))
    else:
        top, fetch_a, lower_b, upper_b, mask, block = 9, 3, -4, 3, 0xFF, 0x8000
        out = bytearray(n)
    end = len(data)
    w = 0
    while w < n:
        if pos + 2 > end:
            break                                        # (the module ends: silence)
        clen = data[pos] | (data[pos + 1] << 8)
        blk = data[pos + 2:pos + 2 + clen]
        pos += 2 + clen
        nb = len(blk)
        if not nb:
            continue
        stop = min(w + block, n)
        width, m1, m2 = top, 0, 0
        buf = nbits = bi = 0
        try:
            while w < stop:
                if width > top:
                    break                                # (no such width: the block is bad)
                while nbits < width:
                    if bi >= nb:
                        raise EOFError
                    buf |= blk[bi] << nbits
                    bi += 1
                    nbits += 8
                v = buf & ((1 << width) - 1)
                buf >>= width
                nbits -= width
                tb = 1 << (width - 1)
                if width <= 6:
                    if v == tb:
                        while nbits < fetch_a:
                            if bi >= nb:
                                raise EOFError
                            buf |= blk[bi] << nbits
                            bi += 1
                            nbits += 8
                        nw = (buf & ((1 << fetch_a) - 1)) + 1
                        buf >>= fetch_a
                        nbits -= fetch_a
                        width = nw + 1 if nw >= width else nw
                        continue
                    if v & tb:
                        v -= tb << 1
                elif width < top:
                    if tb + lower_b <= v <= tb + upper_b:
                        nw = v - (tb + lower_b) + 1
                        width = nw + 1 if nw >= width else nw
                        continue
                    if v & tb:
                        v -= tb << 1
                else:
                    if v & tb:
                        width = (v & ~tb) + 1
                        continue
                m1 = (m1 + v) & mask
                m2 = (m2 + m1) & mask
                out[w] = m2 if it215 else m1
                w += 1
        except EOFError:
            pass
    return (bytes(out) if not is16 else out), pos


def _interleave8(chans: "list[bytes]") -> bytes:
    if len(chans) == 1:
        return chans[0]
    out = bytearray(len(chans[0]) * 2)
    out[0::2], out[1::2] = chans[0], chans[1]
    return bytes(out)


def _interleave16(chans: "list[array]") -> "array":
    if len(chans) == 1:
        return chans[0]
    out = array("H", bytes(4 * len(chans[0])))
    out[0::2], out[1::2] = chans[0], chans[1]
    return out


def _pcm8(chans: "list[bytes]") -> bytes:
    """Signed 8-bit channels → the WAV's unsigned interleaved bytes."""
    return _interleave8(chans).translate(_SIGN8)


def _pcm16(chans: "list[array]") -> bytes:
    a = _interleave16(chans)
    if not _LE:
        a = array("H", a)
        a.byteswap()
    return a.tobytes()


def _split_plain(data: bytes, pos: int, n: int, chans: int, is16: bool, *, signed: bool,
                 delta: bool = False, big: bool = False, stride: int = 0) -> bytes:
    """Uncompressed PCM, the channels one after the other (as every format
    here stores stereo), ``n`` samples of each, a channel every ``stride``
    bytes (default: right after the one before)."""
    size = n * (2 if is16 else 1)
    parts = [_take(data, pos + c * (stride or size), size) for c in range(chans)]
    if is16:
        return _pcm16([_s16(p, signed, delta, big) for p in parts])
    return _pcm8([_s8(p, signed, delta) for p in parts])


def _loop(start: int, end: int, frames: int, pingpong: bool = False):
    """A loop clamped to the sample; None when nothing of it is left."""
    end = min(end, frames)
    if start < 0 or end - start < 1:
        return None
    return (start, end, pingpong)


def _fit(data: bytes, pos: int, n: int, width: int) -> int:
    """How many of ``n`` samples ``width`` bytes wide the module holds at
    ``pos``: a module cut off inside its last sample keeps what's there (of
    a stereo sample, what its first channel has), and a header's claim
    never makes more frames than the bytes stored."""
    return max(0, min(n, (len(data) - pos) // width))


def _fit_adpcm(data: bytes, pos: int, n: int) -> int:
    """How many of ``n`` ADPCM samples the module holds at ``pos``."""
    return max(0, min(n, (len(data) - pos - 16) * 2))


def _rate(v: int) -> int:
    """A stored rate as the WAV can hold it (its byte rate is 32 bits)."""
    return max(1, min(int(v), _MAX_RATE))


def _u16be(d: bytes, p: int) -> int:
    return (d[p] << 8) | d[p + 1]


def _need(data: bytes, end: int, what: str) -> None:
    if end > len(data):
        raise Unsupported(f"the module ends inside its {what}")


# ── MOD (ProTracker's layout) ───────────────────────────────────────────────

_MOD4 = {b"M.K.", b"M!K!", b"M&K!", b"N.T.", b"FLT4", b"EXO4", b"FEST", b"LARD", b"NSMS"}
_MOD8 = {b"FLT8", b"CD81", b"OKTA", b"OCTA", b"EXO8"}


def _mod_channels(tag: bytes) -> int:
    """The channels a 31-sample module's tag at 1080 states; 0: not a tag."""
    if tag in _MOD4:
        return 4
    if tag in _MOD8:
        return 8
    if tag == b"CD61":
        return 6
    s = tag.decode("latin-1")
    if s[1:] == "CHN" and s[0].isdigit():
        return int(s[0])
    if s[2:] in ("CH", "CN") and s[:2].isdigit():
        return int(s[:2])
    if s[:3] in ("TDZ", "FA0") and s[3].isdigit():
        return int(s[3])
    return 0


def _read_mod(data: bytes, kind: str) -> "list[Slot]":
    tag = b""
    if kind == "stk":
        nsmp, chans, base, ordat = 15, 4, 600, 472
    else:
        _need(data, 1084, "header")
        tag = data[1080:1084]
        chans = _mod_channels(tag)
        if not chans:
            raise Unsupported("its layout isn't ProTracker's (no sample table this reader knows)")
        nsmp, base, ordat = 31, 1084, 952
    hmn = tag in (b"M&K!", b"FEST")                      # (His Master's Noise)
    _need(data, base, "header")
    songlen = data[ordat - 2]
    orders = data[ordat:ordat + 128]
    heads = []
    for i in range(nsmp):
        h = 20 + 30 * i
        heads.append((_u16be(data, h + 22) * 2, data[h + 24] & 0x0F,
                      _u16be(data, h + 26), _u16be(data, h + 28) * 2))
    total = sum(h[0] for h in heads)
    # (the sample data follows the patterns; how many there are, trackers
    # counted in different ways — the count that puts the data at the end
    # of the file, else the highest pattern any order names)
    psize = 64 * 4 * chans
    p_all = max(orders) + 1
    p_len = (max(orders[:songlen]) + 1) if 0 < songlen <= 128 else p_all
    if tag == b"FLT8":
        # (Startrekker: an 8-channel pattern is two 4-channel ones, the
        # orders count the 4-channel halves)
        psize = 64 * 4 * 4
        p_all, p_len = ((p_all + 1) & ~1), ((p_len + 1) & ~1)
    # (Digital Tracker: 4 bytes more after the tag)
    extras = (4,) if tag[:3] == b"FA0" else (0, 4)
    cands = []
    for p in (p_all, p_len):
        for extra in extras:
            off = base + extra + p * psize
            if off not in cands:
                cands.append(off)
    start = next((o for o in cands if o + total == len(data)), cands[0])
    if start + total - len(data) > max(64, total // 8):
        # (a module whose samples aren't where ProTracker keeps them — a
        # packed variant, or one cut off: no guessing at the data)
        raise Unsupported("its sample data isn't where the ProTracker layout puts it "
                          "(a packed variant, or a cut-off file)")
    slots, pos = [], start
    for i, (length, fine, ls, ll) in enumerate(heads):
        s = Slot(i + 1)
        # (a finetune step: 1/8 semitone, in 1/128 semitones 16; His
        # Master's Noise reads the nibble unsigned, half steps downwards,
        # as libopenmpt plays it)
        fine128 = -8 * fine if hmn else 16 * (fine - 16 if fine > 7 else fine)
        s.rate = round(C5 * 2 ** (fine128 / 1536))
        have = _fit(data, pos, length, 1)                # (a cut-off module: what's there)
        if have and (length > 2 or kind == "stk"):
            s.frames = have
            p = pos
            s._decode = (lambda p=p, n=have: _pcm8([_take(data, p, n)]))
            if kind == "stk":
                # (Soundtracker: the loop start in bytes)
                if ll > 2:
                    s.loop = _loop(ls, ls + ll, have)
            else:
                ls *= 2
                if ll > 2:
                    if ls + ll > length and ls // 2 + ll <= length:
                        ls //= 2                         # (an old tracker's start in bytes,
                        #                                   as libopenmpt plays it)
                    s.loop = _loop(ls, ls + ll, have)
        pos += length
        slots.append(s)
    return slots


# ── S3M ─────────────────────────────────────────────────────────────────────

def _read_s3m(data: bytes) -> "list[Slot]":
    _need(data, 0x60, "header")
    if data[0x2C:0x30] != b"SCRM":
        raise Unsupported("its S3M header is missing")
    ordnum, insnum = struct.unpack_from("<HH", data, 0x20)
    ffi = struct.unpack_from("<H", data, 0x2A)[0]
    signed = ffi == 1
    at = 0x60 + ordnum
    _need(data, at + 2 * insnum, "instrument list")
    slots = []
    for i in range(insnum):
        s = Slot(i + 1)
        slots.append(s)
        off = struct.unpack_from("<H", data, at + 2 * i)[0] * 16
        if off == 0 or off + 0x50 > len(data):
            continue
        h = data[off:off + 0x50]
        if h[0] != 1:
            if h[0] >= 2:
                s.synth = "an AdLib (OPL) instrument"
            continue                                     # (an AdLib instrument or empty: no PCM)
        seg = (h[13] << 16) | struct.unpack_from("<H", h, 14)[0]
        length, lb, le = struct.unpack_from("<III", h, 16)
        pack, flags = h[30], h[31]
        c2spd = struct.unpack_from("<I", h, 32)[0]
        s.rate = _rate(c2spd or C5)
        if length == 0:
            continue
        s.bits = 16 if flags & 4 else 8
        s.channels = 2 if flags & 2 else 1
        p = seg * 16
        # (pack 4: ModPlug's ADPCM, 8-bit mono; any other pack byte plays as
        # plain PCM in libopenmpt — measured, rendered)
        adpcm = pack == 4 and s.bits == 8 and s.channels == 1
        s.frames = _fit_adpcm(data, p, length) if adpcm else _fit(data, p, length, s.bits // 8)
        if not s.frames:
            continue
        if flags & 1:
            s.loop = _loop(lb, le, s.frames)
        if adpcm:
            s._decode = lambda p=p, n=s.frames: _pcm8([_adpcm(data, p, n)])
            continue
        s._decode = (lambda p=p, n=s.frames, c=s.channels, b16=s.bits == 16,
                     st=length * (s.bits // 8):
                     _split_plain(data, p, n, c, b16, signed=signed, stride=st))
    return slots


# ── XM ──────────────────────────────────────────────────────────────────────

def _read_xm(data: bytes) -> "list[Slot]":
    _need(data, 80, "header")
    if data[:17] != b"Extended Module: ":
        raise Unsupported("its XM header is missing")
    version = struct.unpack_from("<H", data, 58)[0]
    if version < 0x0104:
        raise Unsupported(f"it is an early XM (version {version >> 8}.{version & 0xFF:02d})")
    hsize = struct.unpack_from("<I", data, 60)[0]
    npat, nins = struct.unpack_from("<HH", data, 70)
    pos = 60 + hsize
    for _ in range(npat):
        _need(data, pos + 9, "patterns")
        plen = struct.unpack_from("<I", data, pos)[0]
        packed = struct.unpack_from("<H", data, pos + 7)[0]
        pos += plen + packed
    slots: "list[Slot]" = []
    for _ in range(nins):
        _need(data, pos + 29, "instruments")
        # (a header size of 0: the full header, as libopenmpt reads it)
        ihsize = struct.unpack_from("<I", data, pos)[0] or 263
        nsmp = struct.unpack_from("<H", data, pos + 27)[0]
        pos += max(ihsize, 29)
        heads = []
        for _s in range(nsmp):
            _need(data, pos + 40, "sample headers")
            length, ls, ll = struct.unpack_from("<III", data, pos)
            fine = struct.unpack_from("<b", data, pos + 13)[0]
            typ = data[pos + 14]
            rel = struct.unpack_from("<b", data, pos + 16)[0]
            heads.append((length, ls, ll, fine, typ, rel, data[pos + 17]))
            pos += 40                                    # (the size field: FT2 / libopenmpt ignore it)
        for length, ls, ll, fine, typ, rel, res in heads:
            s = Slot(len(slots) + 1)
            slots.append(s)
            s.rate = round(C5 * 2 ** ((rel * 128 + fine) / 1536))
            is16, stereo = bool(typ & 0x10), bool(typ & 0x20)
            adpcm = res == 0xAD and not (is16 or stereo)
            stored = 16 + (length + 1) // 2 if adpcm else length
            if length:
                s.bits = 16 if is16 else 8
                s.channels = 2 if stereo else 1
                unit = (2 if is16 else 1) * (2 if stereo else 1)
                whole = length // unit
                bps = 2 if is16 else 1
                s.frames = (_fit_adpcm(data, pos, whole) if adpcm
                            else _fit(data, pos, whole, bps))
                if typ & 3 and ll:
                    s.loop = _loop(ls // unit, (ls + ll) // unit, s.frames, (typ & 3) >= 2)
                p, n = pos, s.frames
                if adpcm:
                    s._decode = lambda p=p, n=n: _pcm8([_adpcm(data, p, n)])
                else:
                    s._decode = (lambda p=p, n=n, c=s.channels, b16=is16, st=whole * bps:
                                 _split_plain(data, p, n, c, b16, signed=True, delta=True,
                                              stride=st))
            pos += stored
    return slots


# ── IT / MPTM ───────────────────────────────────────────────────────────────

def _read_it(data: bytes) -> "list[Slot]":
    _need(data, 0xC0, "header")
    if data[:4] != b"IMPM":
        raise Unsupported("its IT header is missing")
    ordnum, insnum, smpnum = struct.unpack_from("<HHH", data, 0x20)
    cwtv = struct.unpack_from("<H", data, 0x28)[0]
    at = 0xC0 + ordnum + 4 * insnum
    _need(data, at + 4 * smpnum, "sample list")
    slots = []
    for i in range(smpnum):
        s = Slot(i + 1)
        slots.append(s)
        off = struct.unpack_from("<I", data, at + 4 * i)[0]
        if off == 0 or off + 0x50 > len(data) or data[off:off + 4] != b"IMPS":
            continue
        h = data[off:off + 0x50]
        flags, cvt = h[18], h[46]
        length, lb, le, c5, sb, se, ptr = struct.unpack_from("<7I", h, 48)
        s.rate = _rate(c5 or C5)
        if cvt & 0x40 and cvt != 0xFF:                   # (0xFF: ModPlug's ADPCM)
            s.synth = "an AdLib (OPL) instrument"
            continue
        if not flags & 1 or not length:
            continue                                     # (no data)
        is16 = bool(flags & 2)
        stereo = bool(flags & 4) and cwtv >= 0x214       # (old IT left the flag set)
        s.bits, s.channels = (16 if is16 else 8), (2 if stereo else 1)
        chans, bps = s.channels, s.bits // 8
        adpcm = cvt == 0xFF and not is16
        # (never more frames than the bytes stored can make: a compressed
        # sample takes a bit a sample at the least)
        if flags & 8:
            s.frames = min(length, 8 * max(0, len(data) - ptr) // chans)
        elif adpcm:
            s.frames = _fit_adpcm(data, ptr, length)
        else:
            s.frames = _fit(data, ptr, length, bps)
        if not s.frames:
            continue
        if flags & 0x10:
            s.loop = _loop(lb, le, s.frames, bool(flags & 0x40))
        if flags & 0x20:
            s.sustain = _loop(sb, se, s.frames, bool(flags & 0x80))
        n_out = s.frames
        if flags & 8:
            def dec(p=ptr, n=n_out, c=chans, b16=is16, d=bool(cvt & 4)):
                parts = []
                q = p
                for _c in range(c):
                    got, q = _it_unpack(data, q, n, b16, d)
                    parts.append(got)
                return _pcm16(parts) if b16 else _pcm8(parts)
            s._decode = dec
        elif adpcm:
            s._decode = lambda p=ptr, n=n_out, whole=length, c=chans: _pcm8(
                [_adpcm(data, p, n)]
                + ([_adpcm(data, p + 16 + (whole + 1) // 2, n)] if c == 2 else []))
        elif cvt & 0x10 and is16:
            s.problem = "stored as PolyTracker 8-bit deltas, which this reader doesn't decode"
        else:
            s._decode = (lambda p=ptr, n=n_out, c=chans, b16=is16, sg=bool(cvt & 1),
                         dl=bool(cvt & 4), bg=bool(cvt & 2), st=length * bps:
                         _split_plain(data, p, n, c, b16, signed=sg, delta=dl, big=bg, stride=st))
    return slots


# ── the entry points ────────────────────────────────────────────────────────

READERS = {"mod": "MOD", "stk": "MOD", "s3m": "S3M", "xm": "XM", "it": "IT", "mptm": "MPTM"}


def read_samples(data: bytes, kind: str) -> "list[Slot]":
    """The sample slots of the module in ``data``, whose format libopenmpt
    names ``kind`` (its ``type``: "mod", "stk", "s3m", "xm", "it", "mptm").
    Raises ``Unsupported`` (one line: why) for another format or a module
    whose layout isn't the one this reader knows."""
    kind = (kind or "").lower()
    try:
        if kind in ("mod", "stk"):
            return _read_mod(data, kind)
        if kind == "s3m":
            return _read_s3m(data)
        if kind == "xm":
            return _read_xm(data)
        if kind in ("it", "mptm"):
            return _read_it(data)
    except struct.error:
        raise Unsupported("the module ends inside its headers") from None
    raise Unsupported("the sample reader takes MOD, S3M, XM, IT and MPTM modules")


def wav_header(s: Slot) -> bytes:
    """The WAV's bytes before its PCM (RIFF, ``fmt``, the ``data`` chunk's
    header); ``wav_trailer`` follows the PCM."""
    block = s.channels * s.bits // 8
    n = s.nbytes
    trailer = len(wav_trailer(s))
    fmt = struct.pack("<HHIIHH", 1, s.channels, s.rate, s.rate * block, block, s.bits)
    return (b"RIFF" + struct.pack("<I", 4 + 8 + len(fmt) + 8 + n + trailer) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", n))


def wav_trailer(s: Slot) -> bytes:
    """A pad byte for odd-sized PCM, then the ``smpl`` chunk when the
    sample loops: its loop (type 0 forward / 1 ping-pong), then its sustain
    loop, ends inclusive as the chunk counts them; MIDI unity note 60
    (the rate is the middle-C rate)."""
    out = b"\0" if s.nbytes % 2 else b""
    loops = [lp for lp in (s.loop, s.sustain) if lp]
    if loops:
        body = struct.pack("<9I", 0, 0, max(1, round(1e9 / max(1, s.rate))), 60, 0, 0, 0,
                           len(loops), 0)
        for i, (a, b, pp) in enumerate(loops):
            body += struct.pack("<6I", i, 1 if pp else 0, a, b - 1, 0, 0)
        out += b"smpl" + struct.pack("<I", len(body)) + body
    return out


def describe(s: Slot) -> str:
    """"8-bit mono, 8363 Hz, loop 1234–5678 (ping-pong), sustain loop …"."""
    out = (f"{s.bits}-bit {'stereo' if s.channels == 2 else 'mono'}, {s.rate} Hz, "
           f"{s.frames} samples")
    for word, lp in (("loop", s.loop), ("sustain loop", s.sustain)):
        if lp:
            out += f", {word} {lp[0]}–{lp[1]}" + (" (ping-pong)" if lp[2] else "")
    return out
