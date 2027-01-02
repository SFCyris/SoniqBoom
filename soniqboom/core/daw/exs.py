# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Logic Sampler (EXS24) instrument writer: one group; each zone plays a
stretch of an audio file (first frame, frame count), no loop, for one range
of velocities — so several recordings can share a key, picked by the note's
velocity — and for one key (its root key) or, with ``lo`` / ``hi``, a range
of keys the Sampler tunes it over.  A one-shot zone plays to its end (a
module's or a chip voice's note recordings); the other kind while its key is
held (a sampled patch: ``core/daw/patches.py``).

The layout follows Logic's own factory instruments (little-endian blocks,
"JBOS" magic) and the field map the ConvertWithMoss project documents in
its EXS24 reader / writer (LGPL-3.0; read for interoperability, no code
taken).  Every block is an 84-byte header and its content:

    header: u8 1 (little-endian) · u8 1 · u8 0 · u8 type · u32 size ·
            u32 index · u32 flags · "JBOS" · 64-byte name
    types : 0 instrument · 1 zone · 2 group · 3 sample · 4 parameters

Stdlib only."""
from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class Sample:
    name: str                   # the file's name
    folder: str                 # the folder Logic looks in first ("" — beside the instrument)
    data_start: int             # byte offset of the audio in the file
    frames: int
    rate: int
    bits: int
    channels: int
    size: int                   # the file's size in bytes
    kind: bytes = b"WAVE"       # the container's four letters ("WAVE", "AIFF", "caff")


@dataclass(frozen=True)
class Zone:
    name: str
    key: int                    # the one key it answers (its root key)
    vel_lo: int
    vel_hi: int
    sample: int                 # index into the samples
    start: int                  # first frame
    frames: int                 # frames played
    lo: "int | None" = None     # the keys it answers, where they are more than its own
    hi: "int | None" = None     # (the Sampler tunes it by the key's distance from ``key``)
    one_shot: bool = True       # plays to its end; False: while the key is held, then released


def _block(typ: int, index: int, name: str, content: bytes) -> bytes:
    nm = name.encode("ascii", "replace")[:63]
    return (bytes([1, 1, 0, typ]) + struct.pack("<III", len(content), index, 0)
            + b"JBOS" + nm + b"\0" * (64 - len(nm)) + content)


def _zone(z: Zone, index: int) -> bytes:
    c = bytearray(96)
    c[0] = (0x01 if z.one_shot else 0) | 0x08       # one-shot; pitch follows the key; velocity range on
    c[1] = max(0, min(127, z.key))                  # root key
    c[6] = max(0, min(127, z.key if z.lo is None else z.lo))    # lowest key
    c[7] = max(0, min(127, z.key if z.hi is None else z.hi))    # highest key
    c[9], c[10] = max(0, min(127, z.vel_lo)), max(0, min(127, z.vel_hi))
    end = z.start + z.frames
    struct.pack_into("<IIIII", c, 12, z.start, end, z.start, end, 0)   # start, end, loop, crossfade
    struct.pack_into("<II", c, 88, 0, z.sample)                        # group, sample
    return _block(1, index, z.name, bytes(c))


def _group() -> bytes:
    c = bytearray(92)
    c[6] = 127                    # highest velocity
    c[32] = c[35] = 128           # velocity / key crossfades (stored + 128): none
    c[38], c[39] = 80, 140        # (the factory files' tempo range of a group never switched by tempo)
    struct.pack_into("<I", c, 80, 0xFFFFFFFF)            # not a round-robin group
    c[87] = c[89] = 127
    return _block(2, 0, "Group", bytes(c))


def _sample(s: Sample, index: int) -> bytes:
    c = bytearray(592)
    struct.pack_into("<6I", c, 0, s.data_start, s.frames, s.rate, s.bits, s.channels, s.channels)
    c[28:32] = s.kind[::-1]       # (a little-endian file spells it backwards: "EVAW")
    struct.pack_into("<II", c, 32, s.size, 0)
    folder = s.folder.encode("utf-8")[:255]
    fname = s.name.encode("utf-8")[:255]
    c[80:80 + len(folder)] = folder
    c[336:336 + len(fname)] = fname
    return _block(3, index, s.name, bytes(c))


def _params() -> bytes:
    ids = bytearray(100)
    vals = [0] * 100
    # 0x5a: the amp envelope's velocity sensitivity — none; 0x2c: the filter — off
    for i, (pid, v) in enumerate(((0x5A, 0), (0x2C, 0))):
        ids[i], vals[i] = pid, v
    c = (struct.pack("<I", 100) + bytes(ids) + struct.pack("<100h", *vals)
         + struct.pack("<I", 200) + b"\0" * 800)
    return _block(4, 0, "Parameters", c)


def build(name: str, samples: "list[Sample]", zones: "list[Zone]") -> bytes:
    """The instrument file's bytes."""
    head = struct.pack("<10I", 0, len(zones), 1, len(samples), 1, 0, 0, 0, 0, 0)
    return (_block(0, 0, name, head)
            + b"".join(_zone(z, i) for i, z in enumerate(zones))
            + _group()
            + b"".join(_sample(s, i) for i, s in enumerate(samples))
            + _params())


def read(data: bytes) -> dict:
    """An instrument ``build`` wrote, read back (tests): ``{"name", "zones":
    [Zone], "samples": [Sample]}``."""
    out = {"name": "", "zones": [], "samples": []}
    i = 0
    while i + 84 <= len(data):
        typ = data[i + 3] & 0x7F
        size = struct.unpack_from("<I", data, i + 4)[0]
        name = data[i + 20:i + 84].split(b"\0")[0].decode("ascii", "replace")
        c = data[i + 84:i + 84 + size]
        if typ == 0:
            out["name"] = name
        elif typ == 1:
            start, end = struct.unpack_from("<II", c, 12)
            out["zones"].append(Zone(name, c[1], c[9], c[10], struct.unpack_from("<I", c, 92)[0],
                                     start, end - start,
                                    None if c[6] == c[1] else c[6],
                                    None if c[7] == c[1] else c[7], bool(c[0] & 1)))
        elif typ == 3:
            st, fr, rate, bits, ch, _ch2 = struct.unpack_from("<6I", c, 0)
            out["samples"].append(Sample(
                c[336:592].split(b"\0")[0].decode("utf-8", "replace"),
                c[80:336].split(b"\0")[0].decode("utf-8", "replace"),
                st, fr, rate, bits, ch, struct.unpack_from("<I", c, 32)[0], c[28:32][::-1]))
        i += 84 + size
    return out
