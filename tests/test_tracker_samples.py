# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A tracker module's own samples (core/tracker_samples.py) — the stems
ZIPs' ``Samples/``.

Each storage form on a module built here from a known signal (the decoded
data must be that signal): MOD (finetune rate, loops in words, a loop start
in bytes, His Master's Noise, Startrekker FLT8 and Digital Tracker layouts,
a cut-off file), S3M (signed / unsigned, 16-bit, stereo, packed), XM (delta
8 / 16-bit, stereo, ModPlug ADPCM, relative note and finetune), IT / MPTM
(IT 2.14 / 2.15 compression 8 / 16-bit with every width change, ADPCM,
delta, unsigned, big-endian, stereo, OPL); the WAV read back by ``wave``
with its ``smpl`` chunk; malformed modules (truncated, huge claims, a
compressed stream that names more than it holds).  And every tracker module
in ``internal/testdata`` / ``format-samples`` against libxmp — an
independent loader — where it is installed (``SB_LIBXMP`` or Homebrew's).
"""
from __future__ import annotations

import ctypes as C
import io
import math
import os
import re
import struct
import wave
from pathlib import Path

import pytest

from soniqboom.core import openmpt_vu
from soniqboom.core import tracker_samples as ts

ROOT = Path(__file__).resolve().parent.parent
INTERNAL = ROOT / "internal"


def _wave(n: int, period: int = 37, amp: int = 100, phase: int = 0) -> "list[int]":
    return [int(amp * math.sin(2 * math.pi * (i + phase) / period)) for i in range(n)]


def _u8(vals) -> bytes:
    """Signed values → the WAV's unsigned 8-bit bytes."""
    return bytes((v + 128) & 0xFF for v in vals)


def _s16le(vals) -> bytes:
    return struct.pack(f"<{len(vals)}h", *vals)


def _inter(a, b):
    out = []
    for p, q in zip(a, b):
        out += [p, q]
    return out


def _delta(vals, mask):
    out, prev = [], 0
    for v in vals:
        out.append((v - prev) & mask)
        prev = v
    return out


# ── MOD ─────────────────────────────────────────────────────────────────────

def _mod(samples, tag=b"M.K.", orders=(0,), pad=0, stk=False, extra=b""):
    """``samples``: (signed bytes, finetune nibble, loop start, loop length
    — both in words)."""
    nsmp = 15 if stk else 31
    head = bytearray(20 + 30 * nsmp + 2 + 128 + (0 if stk else 4))
    head[0:4] = b"test"
    for i, (data, fine, ls, ll) in enumerate(samples):
        h = 20 + 30 * i
        head[h:h + 6] = f"s{i + 1}".encode().ljust(6, b"\0")
        struct.pack_into(">H", head, h + 22, len(data) // 2)
        head[h + 24], head[h + 25] = fine, 64
        struct.pack_into(">HH", head, h + 26, ls, ll)
    o = 20 + 30 * nsmp
    head[o] = len(orders)
    head[o + 1] = 127
    head[o + 2:o + 2 + len(orders)] = bytes(orders)
    chans = 4
    if not stk:
        head[1080:1084] = tag
        chans = ts._mod_channels(tag)
        if tag == b"FLT8":
            chans = 4
    npat = (max(orders) + 1) if tag != b"FLT8" else ((max(orders) + 2) & ~1)
    body = bytes(head) + extra + bytes(64 * 4 * chans * npat)
    for data, *_r in samples:
        body += bytes(v & 0xFF for v in data)
    return body[:len(body) - pad] if pad else body


def test_mod_data_loops_and_finetune_rates():
    a, b = _wave(400), _wave(1000, 19)
    data = _mod([(a, 0, 50, 100), (b, 1, 0, 1), ([], 0, 0, 1), (b, 8, 10, 1)])
    s = ts.read_samples(data, "mod")
    assert len(s) == 31 and [x.frames for x in s[:5]] == [400, 1000, 0, 1000, 0]
    assert s[0].decode() == _u8(a) and s[1].decode() == _u8(b)
    assert s[0].loop == (100, 300, False) and s[1].loop is None         # (words → bytes; 1: none)
    # (finetune: 1/8 semitone a step; 8 is -8: a semitone down)
    assert (s[0].rate, s[1].rate, s[3].rate) == (8363, round(8363 * 2 ** (1 / 96)),
                                                 round(8363 * 2 ** (-8 / 96)))
    assert ts.describe(s[0]) == "8-bit mono, 8363 Hz, 400 samples, loop 100–300"


def test_mod_loop_start_in_bytes_is_read_as_libopenmpt_plays_it():
    # (start 150 words + 120 bytes is past the 400-byte sample, 150 bytes +
    # 120 isn't: an old tracker's start in bytes; 170 words + 300 bytes is
    # past it either way: the loop is clamped to the sample)
    a = _wave(400)
    s = ts.read_samples(_mod([(a, 0, 150, 60), (a, 0, 170, 150)]), "mod")
    assert s[0].loop == (150, 270, False)
    assert s[1].loop == (340, 400, False)


def test_his_masters_noise_finetune_and_the_flt8_and_digital_tracker_layouts():
    a = _wave(256)
    s = ts.read_samples(_mod([(a, 15, 0, 1)], tag=b"M&K!"), "mod")
    assert s[0].rate == round(8363 * 2 ** (-120 / 1536))             # (libopenmpt: unsigned, ×-8)
    s = ts.read_samples(_mod([(a, 15, 0, 1)], tag=b"M.K."), "mod")
    assert s[0].rate == round(8363 * 2 ** (-16 / 1536))
    # FLT8: the orders count 4-channel halves
    data = _mod([(a, 0, 0, 1)], tag=b"FLT8", orders=(0, 2, 4))
    assert ts.read_samples(data, "mod")[0].decode() == _u8(a)
    # Digital Tracker: 4 bytes after the tag (its files often 4 bytes short
    # at the end: the data still starts after them)
    data = _mod([(a, 0, 0, 1)], tag=b"FA04", extra=b"\0\x40\0\0")
    assert ts.read_samples(data, "mod")[0].decode() == _u8(a)
    data = _mod([(a, 0, 0, 1)], tag=b"FA04", extra=b"\0\x40\0\0", pad=4)
    assert ts.read_samples(data, "mod")[0].decode() == _u8(a[:-4])


def test_a_cut_off_mod_keeps_what_is_there_and_a_packed_one_is_refused():
    a, b = _wave(400), _wave(600, 23)
    s = ts.read_samples(_mod([(a, 0, 0, 1), (b, 0, 100, 200)], pad=40), "mod")
    assert s[1].frames == 560 and s[1].decode() == _u8(b[:560])
    assert s[1].loop == (200, 560, False)
    with pytest.raises(ts.Unsupported, match="isn't where"):
        ts.read_samples(_mod([(a, 0, 0, 1), (b, 0, 0, 1)], pad=500), "mod")
    with pytest.raises(ts.Unsupported, match="layout"):
        ts.read_samples(_mod([(a, 0, 0, 1)], tag=b"XYZW"), "mod")


def test_soundtracker_15_samples_loop_start_in_bytes():
    a = _wave(500)
    s = ts.read_samples(_mod([(a, 0, 100, 150)], stk=True), "stk")
    assert len(s) == 15 and s[0].decode() == _u8(a) and s[0].loop == (100, 400, False)


# ── S3M ─────────────────────────────────────────────────────────────────────

def _s3m(samples, ffi=2):
    """``samples``: dicts — pcm (stored bytes), length, flags, c2spd,
    loop (start, end), pack, type."""
    n = len(samples)
    hdr = bytearray(0x60)
    hdr[0:4] = b"test"
    hdr[0x1C], hdr[0x1D] = 0x1A, 16
    struct.pack_into("<HHHHHH", hdr, 0x20, 2, n, 0, 0, 0x1320, ffi)
    hdr[0x2C:0x30] = b"SCRM"
    body = bytearray(hdr) + bytes([255, 255])
    para = len(body)
    body += bytes(2 * n)
    while len(body) % 16:
        body += b"\0"
    heads = []
    for _ in samples:
        heads.append(len(body))
        body += bytes(0x50)
    for i, sm in enumerate(samples):
        while len(body) % 16:
            body += b"\0"
        seg = len(body) // 16
        body += sm.get("pcm", b"")
        h = bytearray(0x50)
        h[0] = sm.get("type", 1)
        h[13] = seg >> 16
        struct.pack_into("<H", h, 14, seg & 0xFFFF)
        lb, le = sm.get("loop", (0, 0))
        struct.pack_into("<III", h, 16, sm["length"], lb, le)
        h[28], h[30], h[31] = 64, sm.get("pack", 0), sm.get("flags", 0)
        struct.pack_into("<I", h, 32, sm.get("c2spd", 8363))
        h[0x4C:0x50] = b"SCRS"
        body[heads[i]:heads[i] + 0x50] = h
        struct.pack_into("<H", body, para + 2 * i, heads[i] // 16)
    return bytes(body)


def test_s3m_unsigned_signed_16bit_stereo_and_packed():
    a, b = _wave(300), _wave(300, 11, 60)
    w16 = [v * 300 for v in _wave(200, 29)]
    data = _s3m([
        {"pcm": bytes((v + 128) & 0xFF for v in a), "length": 300, "flags": 1,
         "loop": (10, 250), "c2spd": 22050},
        {"pcm": bytes(((v + 32768) & 0xFFFF) for v in []) + struct.pack(
            "<200H", *[(v + 32768) & 0xFFFF for v in w16]), "length": 200, "flags": 4},
        {"pcm": bytes((v + 128) & 0xFF for v in a + b), "length": 300, "flags": 2},
        {"pcm": bytes((v + 128) & 0xFF for v in a), "length": 300, "pack": 1},
        {"type": 2, "length": 0},
        {"length": 0},
        {"pcm": _adpcm_pack(_adpcm_signal(301)), "length": 301, "pack": 4},
    ])
    s = ts.read_samples(data, "s3m")
    assert len(s) == 7
    assert s[0].decode() == _u8(a) and s[0].rate == 22050 and s[0].loop == (10, 250, False)
    assert (s[1].bits, s[1].decode()) == (16, _s16le(w16))
    assert (s[2].channels, s[2].decode()) == (2, _u8(_inter(a, b)))
    # (pack 4: ModPlug's ADPCM; another pack byte plays as plain PCM in
    # libopenmpt — rendered, the handover notes)
    assert s[3].decode() == _u8(a) and not s[3].problem
    assert s[6].decode() == _u8(_adpcm_signal(301))
    assert s[4].synth and not s[4].frames and not s[5].frames and not s[5].synth
    # signed (ffi 1)
    data = _s3m([{"pcm": bytes(v & 0xFF for v in a), "length": 300}], ffi=1)
    assert ts.read_samples(data, "s3m")[0].decode() == _u8(a)


# ── XM ──────────────────────────────────────────────────────────────────────

def _xm(instruments):
    """``instruments``: lists of samples — dicts: stored (bytes), length
    (bytes), loop (start, len) in bytes, type, fine, rel, reserved."""
    hdr = bytearray(80)
    hdr[0:17] = b"Extended Module: "
    hdr[17:37] = b"test".ljust(20, b"\0")
    hdr[37] = 0x1A
    hdr[38:58] = b"FastTracker v2.00   "
    struct.pack_into("<HI", hdr, 58, 0x0104, 276)
    struct.pack_into("<HHHHHHHH", hdr, 64, 1, 0, 2, 1, len(instruments), 1, 6, 125)
    body = bytearray(hdr) + bytes(256)                     # (orders)
    body += struct.pack("<IBHH", 9, 0, 1, 2) + b"\x80\x80"   # (a pattern: one empty row)
    for smps in instruments:
        ih = bytearray(263 if smps else 29)
        struct.pack_into("<I", ih, 0, len(ih))
        struct.pack_into("<H", ih, 27, len(smps))
        if smps:
            struct.pack_into("<I", ih, 29, 40)
        body += ih
        for sm in smps:
            ls, ll = sm.get("loop", (0, 0))
            sh = bytearray(40)
            struct.pack_into("<IIIB", sh, 0, sm["length"], ls, ll, 64)
            struct.pack_into("<bBBbB", sh, 13, sm.get("fine", 0), sm.get("type", 0), 128,
                             sm.get("rel", 0), sm.get("reserved", 0))
            body += sh
        for sm in smps:
            body += sm["stored"]
    return bytes(body)


def _adpcm_pack(vals):
    """ModPlug ADPCM of signed 8-bit ``vals`` whose steps are in the table."""
    table = [0, 1, 2, 4, 8, 16, 32, 64, -1, -2, -4, -8, -16, -32, -64, -128]
    out, prev = bytearray(struct.pack("<16b", *table)), 0
    nib = []
    for v in vals:
        d = (v - prev + 128) % 256 - 128
        nib.append(table.index(d))
        prev = v
    if len(nib) % 2:
        nib.append(0)
    out += bytes(nib[i] | (nib[i + 1] << 4) for i in range(0, len(nib), 2))
    return bytes(out)


def _adpcm_signal(n):
    steps = [1, 2, 4, -1, -2, 8, -8, 16, -16, 0]
    v, out = 0, []
    for i in range(n):
        v = (v + steps[i % len(steps)] + 128) % 256 - 128
        out.append(v)
    return out


def test_xm_delta_8_and_16bit_stereo_adpcm_and_its_rate():
    a, b = _wave(300), _wave(300, 13, 50)
    w16 = [v * 250 for v in _wave(256, 41)]
    w16b = [v * 120 for v in _wave(256, 7)]
    ad = _adpcm_signal(301)
    data = _xm([
        [{"stored": bytes(_delta(a, 0xFF)), "length": 300, "loop": (20, 100), "type": 1,
          "fine": 16, "rel": -12},
         {"stored": struct.pack("<256H", *_delta(w16, 0xFFFF)), "length": 512, "type": 0x10 | 2,
          "loop": (100, 200)}],
        [],
        [{"stored": bytes(_delta(a, 0xFF)) + bytes(_delta(b, 0xFF)), "length": 600,
          "type": 0x20},
         {"stored": struct.pack("<256H", *_delta(w16, 0xFFFF))
          + struct.pack("<256H", *_delta(w16b, 0xFFFF)), "length": 1024, "type": 0x30},
         {"stored": _adpcm_pack(ad), "length": 301, "reserved": 0xAD}],
    ])
    s = ts.read_samples(data, "xm")
    assert len(s) == 5
    assert s[0].decode() == _u8(a) and s[0].loop == (20, 120, False)
    assert s[0].rate == round(8363 * 2 ** ((-12 * 128 + 16) / 1536))
    assert (s[1].bits, s[1].frames, s[1].decode()) == (16, 256, _s16le(w16))
    assert s[1].loop == (50, 150, True)                   # (bytes → frames; type 2: ping-pong)
    assert (s[2].channels, s[2].frames, s[2].decode()) == (2, 300, _u8(_inter(a, b)))
    assert (s[3].channels, s[3].bits, s[3].decode()) == (2, 16, _s16le(_inter(w16, w16b)))
    assert s[4].decode() == _u8(ad)
    with pytest.raises(ts.Unsupported, match="early XM"):
        ts.read_samples(data[:58] + b"\x02\x01" + data[60:], "xm")
    # (a sample header is 40 bytes whatever its size field says; an
    # instrument header size of 0 is the full one — as libopenmpt reads them)
    odd = bytearray(data)
    first = odd.find(struct.pack("<I", 263))
    struct.pack_into("<I", odd, first + 29, 48)
    struct.pack_into("<I", odd, first, 0)
    assert [x.decode() for x in ts.read_samples(bytes(odd), "xm")] == [x.decode() for x in s]


# ── IT ──────────────────────────────────────────────────────────────────────

class _Bits:
    def __init__(self):
        self.out, self.acc, self.n = bytearray(), 0, 0

    def put(self, v, w):
        self.acc |= (v & ((1 << w) - 1)) << self.n
        self.n += w
        while self.n >= 8:
            self.out.append(self.acc & 0xFF)
            self.acc >>= 8
            self.n -= 8

    def done(self):
        if self.n:
            self.out.append(self.acc & 0xFF)
        return bytes(self.out)


def it_compress(vals, is16, it215, small_widths=True):
    """Impulse Tracker 2.14 / 2.15 compression of signed ``vals``, every
    width mode used (A: 3 / 4 bits, B: 7 / 10, C: 9 / 17) and changed
    between as the format defines — an encoder independent of the reader."""
    top, fa, lo, hi, block = (17, 4, -8, 7, 0x4000) if is16 else (9, 3, -4, 3, 0x8000)
    bits = 16 if is16 else 8
    a_w, b_w = (4, 10) if is16 else (3, 7)
    out = bytearray()
    for start in range(0, len(vals), block):
        chunk = vals[start:start + block]
        if it215:
            d1 = _delta(chunk, (1 << bits) - 1)
            d1 = [(x + (1 << (bits - 1))) % (1 << bits) - (1 << (bits - 1)) for x in d1]
            chunk = d1
        deltas = [(x + (1 << (bits - 1))) % (1 << bits) - (1 << (bits - 1))
                  for x in _delta(chunk, (1 << bits) - 1)]
        bw = _Bits()
        w = top
        for d in deltas:
            tb_a, tb_b = 1 << (a_w - 1), 1 << (b_w - 1)
            if small_widths and -(tb_a - 1) <= d <= tb_a - 1:
                want = a_w
            elif small_widths and -tb_b + hi + 1 <= d <= tb_b + lo - 1:
                want = b_w
            else:
                want = top
            it_compress.widths.add(want)
            if want != w:
                tb = 1 << (w - 1)
                if w <= 6:
                    bw.put(tb, w)
                    bw.put((want - 1 if want < w else want - 2), fa)
                elif w < top:
                    nw = want if want < w else want - 1
                    bw.put(tb + lo + nw - 1, w)
                else:
                    bw.put(tb | (want - 1), w)
                w = want
            if w == top:
                bw.put(d & ((1 << (top - 1)) - 1), w)      # (the top bit clear)
            else:
                bw.put(d & ((1 << w) - 1), w)
        blob = bw.done()
        out += struct.pack("<H", len(blob)) + blob
    return bytes(out)


it_compress.widths = set()


def _it(samples, cwtv=0x0214):
    """``samples``: dicts — data (stored), length (frames), flags, cvt,
    c5, loop, sustain (start, end), name."""
    n = len(samples)
    hdr = bytearray(0xC0)
    hdr[0:4] = b"IMPM"
    struct.pack_into("<HHHHHH", hdr, 0x20, 1, 0, n, 0, cwtv, 0x0214)
    hdr[0x30:0x34] = bytes([128, 48, 6, 125])
    body = bytearray(hdr) + b"\xff"
    at = len(body)
    body += bytes(4 * n)
    for i, sm in enumerate(samples):
        h = bytearray(0x50)
        h[0:4] = b"IMPS"
        h[0x11], h[0x12], h[0x13], h[0x2E] = 64, sm.get("flags", 0x01), 64, sm.get("cvt", 1)
        h[0x14:0x14 + 26] = sm.get("name", f"s{i + 1}").encode().ljust(26, b"\0")
        lb, le = sm.get("loop", (0, 0))
        sb, se = sm.get("sustain", (0, 0))
        ptr = len(body) + 0x50
        struct.pack_into("<7I", h, 0x30, sm["length"], lb, le, sm.get("c5", 8363), sb, se, ptr)
        struct.pack_into("<I", body, at + 4 * i, len(body))
        body += h + sm.get("data", b"")
    return bytes(body)


@pytest.mark.parametrize("is16", [False, True])
@pytest.mark.parametrize("it215", [False, True])
def test_it_compressed_samples_decode_to_the_signal(is16, it215):
    n = (0x4000 if is16 else 0x8000) + 777                    # (two blocks)
    amp = 9000 if is16 else 90
    slow, fast = (2000, 40) if is16 else (40, 4)

    def sig(i, k):
        # (a slow stretch: the narrowest width; a fast one: the middle; a
        # jump now and then: the full width)
        r = (i + k) % 3000
        return int(amp * math.sin(i / (slow if r < 1500 else fast))) + (
            amp // 2 if r == 2500 else 0)
    left = [sig(i, 0) for i in range(n)]
    right = [sig(i, 700) // 2 for i in range(n)]
    it_compress.widths = set()
    flags = 0x01 | 0x08 | (0x02 if is16 else 0)
    smp = [{"data": it_compress(left, is16, it215), "length": n, "flags": flags | 0x30,
            "cvt": 1 | (4 if it215 else 0), "loop": (100, 900), "sustain": (5, 50)},
           {"data": it_compress(left, is16, it215) + it_compress(right, is16, it215),
            "length": n, "flags": flags | 0x04, "cvt": 1 | (4 if it215 else 0), "c5": 44100}]
    data = _it(smp)
    s = ts.read_samples(data, "it")
    want = _s16le if is16 else _u8
    assert s[0].decode() == want(left)
    assert s[0].loop == (100, 900, False) and s[0].sustain == (5, 50, False)
    assert (s[1].channels, s[1].rate, s[1].decode()) == (2, 44100, want(_inter(left, right)))
    # (the encoder used every width mode, or the test proves less)
    assert it_compress.widths == ({4, 10, 17} if is16 else {3, 7, 9})


def test_it_uncompressed_forms_adpcm_stereo_and_opl():
    a, b = _wave(500), _wave(500, 17, 40)
    w16 = [v * 200 for v in _wave(300, 31)]
    ad = _adpcm_signal(255)
    data = _it([
        {"data": bytes(v & 0xFF for v in a), "length": 500, "loop": (0, 500), "flags": 0x11 | 0x40},
        {"data": bytes((v + 128) & 0xFF for v in a), "length": 500, "cvt": 0},     # (unsigned)
        {"data": bytes(_delta(a, 0xFF)), "length": 500, "cvt": 5},                 # (delta)
        {"data": struct.pack(">300h", *w16), "length": 300, "flags": 0x03, "cvt": 3},  # (BE)
        {"data": bytes(v & 0xFF for v in a + b), "length": 500, "flags": 0x05},     # (stereo)
        {"data": _adpcm_pack(ad), "length": 255, "cvt": 0xFF},
        {"data": bytes(12), "length": 12, "cvt": 0x40},                             # (OPL)
        {"length": 0, "flags": 0},
        {"data": bytes(600), "length": 300, "flags": 0x03, "cvt": 0x11},           # (PTM deltas)
    ])
    s = ts.read_samples(data, "it")
    assert s[0].decode() == _u8(a) and s[0].loop == (0, 500, True)
    assert s[1].decode() == _u8(a) and s[2].decode() == _u8(a)
    assert (s[3].bits, s[3].decode()) == (16, _s16le(w16))
    assert (s[4].channels, s[4].decode()) == (2, _u8(_inter(a, b)))
    assert s[5].decode() == _u8(ad)
    assert s[6].synth and not s[6].frames and not s[7].frames
    assert s[8].problem
    # (an IT before 2.14 left the stereo flag in old files: mono)
    s = ts.read_samples(_it([{"data": bytes(v & 0xFF for v in a), "length": 500,
                              "flags": 0x05}], cwtv=0x0200), "it")
    assert s[0].channels == 1 and s[0].decode() == _u8(a)


# ── the WAV ─────────────────────────────────────────────────────────────────

def _smpl(blob: bytes) -> "list[tuple]":
    i = blob.find(b"smpl")
    assert i > 0
    size = struct.unpack_from("<I", blob, i + 4)[0]
    head = struct.unpack_from("<9I", blob, i + 8)
    loops = [struct.unpack_from("<6I", blob, i + 8 + 36 + 24 * k) for k in range(head[7])]
    assert size == 36 + 24 * head[7]
    return [head] + loops


@pytest.mark.parametrize("which", [0, 1, 2])
def test_the_wav_reads_back_with_its_loops(which):
    a = _wave(501)
    w16 = [v * 200 for v in _wave(300, 31)]
    data = _it([
        {"data": bytes(v & 0xFF for v in a), "length": 501, "loop": (10, 400),
         "sustain": (20, 30), "flags": 0x31 | 0x80, "c5": 16000},
        {"data": struct.pack("<300h", *w16), "length": 300, "flags": 0x03},
        {"data": bytes(v & 0xFF for v in a + a), "length": 501, "flags": 0x05 | 0x10,
         "loop": (0, 501)},
    ])
    s = ts.read_samples(data, "it")[which]
    pcm = s.decode()
    blob = ts.wav_header(s) + pcm + ts.wav_trailer(s)
    assert struct.unpack_from("<I", blob, 4)[0] == len(blob) - 8
    with wave.open(io.BytesIO(blob)) as w:
        assert (w.getnchannels(), w.getsampwidth() * 8, w.getframerate(), w.getnframes()) == (
            s.channels, s.bits, s.rate, s.frames)
        assert w.readframes(s.frames) == pcm
    if which == 0:
        head, lp, sus = _smpl(blob)
        assert head[3] == 60 and head[2] == round(1e9 / 16000)   # (unity note, period)
        assert lp[1:4] == (0, 10, 399) and sus[1:4] == (1, 20, 29)   # (end inclusive; ping-pong)
        assert len(pcm) % 2 == 1 and blob[44 + len(pcm)] == 0     # (pad byte)
    elif which == 1:
        assert b"smpl" not in blob                                 # (no loop: no chunk)
    else:
        assert _smpl(blob)[1][1:4] == (0, 0, 500)


# ── malformed modules ───────────────────────────────────────────────────────

def test_truncated_and_lying_modules_never_raise_more_than_unsupported():
    good = [
        ("mod", _mod([(_wave(400), 0, 0, 1)])),
        ("s3m", _s3m([{"pcm": bytes(300), "length": 300}])),
        ("xm", _xm([[{"stored": bytes(300), "length": 300}]])),
        ("it", _it([{"data": it_compress(_wave(3000), False, False), "length": 3000,
                     "flags": 0x09}])),
    ]
    for kind, data in good:
        for cut in range(0, len(data), max(1, len(data) // 97)):
            try:
                slots = ts.read_samples(data[:cut], kind)
            except ts.Unsupported:
                continue
            for s in slots:
                try:
                    pcm = s.decode()
                except ValueError:
                    continue
                assert len(pcm) == s.nbytes <= ts.MAX_SAMPLE_BYTES
    with pytest.raises(ts.Unsupported, match="takes MOD"):
        ts.read_samples(b"x" * 2000, "okt")


def test_a_huge_claim_is_refused_before_anything_is_made():
    # (a header's length never makes more frames than the bytes stored:
    # plain, stereo, ADPCM, compressed — at least a bit a sample; a rate too
    # high for a WAV is held to what it can say)
    plain, stereo, adpcm, comp = (ts.read_samples(_it([smp]), "it")[0] for smp in (
        {"data": bytes(100), "length": 0xFFFFFFF0, "flags": 0x01, "c5": 0xFFFFFFFF},
        {"data": bytes(100), "length": 40 << 20, "flags": 0x05},
        {"data": bytes(116), "length": 1 << 30, "cvt": 0xFF},
        {"data": b"\0\0" * 4, "length": 0x7FFFFFFF, "flags": 0x09}))
    assert (plain.frames, stereo.frames, adpcm.frames, comp.frames) == (100, 100, 200, 64)
    assert plain.rate == ts._MAX_RATE and len(ts.wav_header(plain)) == 44
    assert comp.decode() == bytes([128]) * 64                # (blocks of no bytes: passed over)
    big = ts.Slot(1)
    big.frames, big.bits, big._decode = ts.MAX_SAMPLE_BYTES // 2 + 1, 16, lambda: 1 / 0
    with pytest.raises(ValueError, match="64 MiB"):
        big.decode()                                         # (before a byte is made)
    # (a width the format doesn't have ends the block; the next block goes
    # on from the sample it reached; a block of no bytes is passed over)
    bw = _Bits()
    bw.put(0x100 | 12, 9)                                    # (mode C: width 13 > 9)
    bw.put(0x7F, 13)
    blob = bw.done()
    sig = [int(80 * math.sin(i / 3.0)) for i in range(0x8000 + 300)]
    two = it_compress(sig, False, False, small_widths=False)
    first, second = two[:2 + struct.unpack_from("<H", two)[0]], two[2 + struct.unpack_from("<H", two)[0]:]
    cut = 900                                                # (bytes of the first block kept)
    short = struct.pack("<H", cut) + first[2:2 + cut]
    stream = struct.pack("<H", len(blob)) + blob + b"\0\0" + short + second
    data = _it([{"data": stream, "length": len(sig), "flags": 0x09}])
    s = ts.read_samples(data, "it")[0]
    k = cut * 8 // 9
    want = sig[:k] + sig[0x8000:]
    assert s.decode() == _u8(want + [0] * (s.frames - len(want)))


def test_xm_counts_bounded_by_the_file():
    data = bytearray(_xm([[{"stored": bytes(10), "length": 10}]]))
    struct.pack_into("<HH", data, 70, 1, 0xFFFF)          # (65535 instruments claimed)
    with pytest.raises(ts.Unsupported, match="ends inside"):
        ts.read_samples(bytes(data), "xm")


# ── libxmp, an independent loader, on every tracker module here ─────────────

_LIBXMP = os.environ.get("SB_LIBXMP") or next(
    (p for p in ("/opt/homebrew/lib/libxmp.dylib", "/usr/local/lib/libxmp.dylib",
                 "/usr/lib/x86_64-linux-gnu/libxmp.so.4", "/usr/lib/aarch64-linux-gnu/libxmp.so.4")
     if os.path.exists(p)), "")


class _XEnv(C.Structure):
    _fields_ = [(n, C.c_int) for n in ("flg", "npt", "scl", "sus", "sue", "lps", "lpe")] + [
        ("data", C.c_short * 64)]


class _XSub(C.Structure):
    _fields_ = [(n, C.c_int) for n in ("vol", "gvl", "pan", "xpo", "fin", "vwf", "vde", "vra",
                                       "vsw", "rvv", "sid", "nna", "dct", "dca", "ifc", "ifr")]


class _XKey(C.Structure):
    _fields_ = [("ins", C.c_ubyte), ("xpo", C.c_byte)]


class _XIns(C.Structure):
    _fields_ = [("name", C.c_char * 32), ("vol", C.c_int), ("nsm", C.c_int), ("rls", C.c_int),
                ("aei", _XEnv), ("pei", _XEnv), ("fei", _XEnv), ("map", _XKey * 121),
                ("sub", C.POINTER(_XSub)), ("extra", C.c_void_p)]


class _XSmp(C.Structure):
    _fields_ = [("name", C.c_char * 32), ("len", C.c_int), ("lps", C.c_int), ("lpe", C.c_int),
                ("flg", C.c_int), ("data", C.POINTER(C.c_ubyte))]


class _XChn(C.Structure):
    _fields_ = [("pan", C.c_int), ("vol", C.c_int), ("flg", C.c_int)]


class _XMod(C.Structure):
    _fields_ = [("name", C.c_char * 64), ("type", C.c_char * 64)] + [
        (n, C.c_int) for n in ("pat", "trk", "chn", "ins", "smp", "spd", "bpm", "len", "rst",
                               "gvl")] + [
        ("xxp", C.c_void_p), ("xxt", C.c_void_p), ("xxi", C.POINTER(_XIns)),
        ("xxs", C.POINTER(_XSmp)), ("xxc", _XChn * 64), ("xxo", C.c_ubyte * 256)]


class _XInfo(C.Structure):
    _fields_ = [("md5", C.c_ubyte * 16), ("vol_base", C.c_int), ("mod", C.POINTER(_XMod)),
                ("comment", C.c_char_p), ("num_sequences", C.c_int), ("seq_data", C.c_void_p)]


def _xmp_samples(lib, data: bytes):
    """libxmp's samples of ``data``: (len, loop or None, ping-pong, bits,
    channels, WAV-order PCM, rate or None) each; None if it can't load it."""
    ctx = lib.xmp_create_context()
    try:
        if lib.xmp_load_module_from_memory(ctx, data, len(data)) != 0:
            return None
        try:
            info = _XInfo()
            lib.xmp_get_module_info(ctx, C.byref(info))
            m = info.mod.contents
            rate = {}
            for i in range(m.ins):
                ins = m.xxi[i]
                for k in range(ins.nsm):
                    sub = ins.sub[k]
                    if 0 <= sub.sid < m.smp and sub.sid not in rate:
                        rate[sub.sid] = 8363 * 2 ** ((sub.xpo * 128 + sub.fin) / 1536)
            out = []
            for i in range(m.smp):
                s = m.xxs[i]
                b16, st = bool(s.flg & 1), bool(s.flg & 128)
                size = s.len * (2 if b16 else 1) * (2 if st else 1)
                raw = C.string_at(s.data, size) if s.data and size > 0 else b""
                if b16 and not _LITTLE:
                    raw = b"".join(raw[k + 1:k + 2] + raw[k:k + 1] for k in range(0, len(raw), 2))
                pcm = raw if b16 else raw.translate(ts._SIGN8)
                loop = (s.lps, s.lpe) if s.flg & 2 else None
                out.append((s.len, loop, bool(s.flg & 4), 16 if b16 else 8, 2 if st else 1, pcm,
                            rate.get(i), bool(s.flg & 0x8000)))
            return out
        finally:
            lib.xmp_release_module(ctx)
    finally:
        lib.xmp_free_context(ctx)


_LITTLE = struct.pack("=H", 1) == b"\1\0"


def _libxmp():
    if not _LIBXMP:
        pytest.skip("libxmp is not installed here (SB_LIBXMP names it)")
    lib = C.CDLL(_LIBXMP)
    lib.xmp_create_context.restype = C.c_void_p
    lib.xmp_free_context.argtypes = [C.c_void_p]
    lib.xmp_load_module_from_memory.argtypes = [C.c_void_p, C.c_char_p, C.c_long]
    lib.xmp_get_module_info.argtypes = [C.c_void_p, C.POINTER(_XInfo)]
    lib.xmp_release_module.argtypes = [C.c_void_p]
    return lib


# Where libxmp and libopenmpt read a module differently, the reader follows
# libopenmpt (the engine that plays it here) — each checked by rendering a
# test module with libopenmpt (the handover notes, Follow-up 4):
# His Master's Noise's finetune (libopenmpt: the nibble unsigned, x -8 in
# 1/128 semitones; libxmp: signed, x -8), and a ProTracker loop whose start
# only fits read as bytes (libopenmpt plays that loop; libxmp drops it).
_KNOWN = {("His Master's Noise", "rate"), ("Blue Vibrations", "loop")}


def _compare(slots, xs):
    """Per slot: "match", "empty", "synth", or the first difference."""
    out = []
    for s in slots:
        q = xs[s.number - 1] if s.number - 1 < len(xs) else None
        if q is None:
            out.append("no libxmp slot")
            continue
        n, loop, pp, bits, chans, pcm, rate, synth = q
        if not s.frames and (synth or s.synth):
            out.append("synth")
            continue
        mine = s.decode() if s.frames else b""
        if not s.frames and n <= 2:
            out.append("empty")
            continue
        if (s.bits, s.channels, s.frames) != (bits, chans, n):
            out.append("format")
        elif mine != pcm:
            out.append("data")
        elif (s.loop[:2] if s.loop else None) != loop or (s.loop and s.loop[2] != pp):
            out.append("loop")
        elif rate is not None and abs(s.rate / rate - 1) > 0.003:
            out.append("rate")
        else:
            out.append("match")
    return out


def _modules():
    for base in ("testdata", "format-samples"):
        top = INTERNAL / base
        if not top.is_dir():
            continue
        for dp, _dn, fn in os.walk(top, followlinks=True):
            for f in sorted(fn):
                yield Path(dp) / f


def test_every_tracker_module_here_matches_libxmp(capsys):
    lib = _libxmp()
    if not openmpt_vu._bind():
        pytest.skip("libopenmpt is not available")
    table, totals, odd = [], {}, []
    for p in _modules():
        data = p.read_bytes()
        meta = openmpt_vu.sample_slots(data)
        if meta is None or meta["type"] not in ts.READERS:
            continue
        try:
            slots = ts.read_samples(data, meta["type"])
        except ts.Unsupported as e:
            table.append((p.name, meta["type"], f"not read: {e}"))
            totals["modules not read"] = totals.get("modules not read", 0) + 1
            continue
        assert len(slots) == len(meta["names"]), p          # (the slots libopenmpt has)
        xs = _xmp_samples(lib, data)
        if xs is None:
            table.append((p.name, meta["type"], "libxmp can't load it"))
            continue
        got = _compare(slots, xs)
        counts = {k: got.count(k) for k in sorted(set(got))}
        table.append((p.name, meta["type"], counts))
        totals["modules compared"] = totals.get("modules compared", 0) + 1
        for k, v in counts.items():
            totals[k] = totals.get(k, 0) + v
        for s, g in zip(slots, got):
            if g not in ("match", "empty", "synth"):
                if not any(word in str(p) and g == why for word, why in _KNOWN):
                    odd.append((str(p.relative_to(INTERNAL)), s.number, g))
    with capsys.disabled():
        print("\nlibxmp cross-check:")
        for row in table:
            print("   ", *row)
        print("    totals:", totals)
    if not totals.get("modules compared"):
        pytest.skip("no tracker module here to compare")
    assert not odd, odd
    assert totals.get("match", 0) >= 1


def test_the_synthetic_forms_match_libxmp_too():
    """The encoder above and the reader could share one mistake; libxmp
    reads the same bytes on its own."""
    lib = _libxmp()
    n = 0x8000 + 999
    sig = [int(90 * math.sin(i / 5.0)) for i in range(n)]
    sig16 = [int(9000 * math.sin(i / 9.0)) for i in range(0x4000 + 99)]
    data = _it([{"data": it_compress(sig, False, False), "length": n, "flags": 0x09},
                {"data": it_compress(sig, False, True), "length": n, "flags": 0x09, "cvt": 5},
                {"data": it_compress(sig16, True, False), "length": len(sig16), "flags": 0x0B},
                {"data": it_compress(sig16, True, True), "length": len(sig16), "flags": 0x0B,
                 "cvt": 5}])
    slots = ts.read_samples(data, "it")
    xs = _xmp_samples(lib, data)
    assert xs is not None
    assert _compare(slots, xs) == ["match"] * 4
    a = _wave(300)
    xm = _xm([[{"stored": bytes(_delta(a, 0xFF)), "length": 300, "loop": (20, 100),
                "type": 1, "fine": -20, "rel": 7}]])
    assert _compare(ts.read_samples(xm, "xm"), _xmp_samples(lib, xm)) == ["match"]


def test_the_sample_names_are_libopenmpts():
    if not openmpt_vu._bind():
        pytest.skip("libopenmpt is not available")
    data = _it([{"data": bytes(100), "length": 100, "name": "Bass\x07 drum"},
                {"data": bytes(100), "length": 100, "name": ""}])
    meta = openmpt_vu.sample_slots(data)
    assert meta["type"] == "it" and len(meta["names"]) == 2
    assert re.sub(r"[\x00-\x1f]", "", meta["names"][0]) == "Bass drum"
    assert openmpt_vu.sample_slots(b"not a module") is None
