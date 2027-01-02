# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Nintendo DS rip (2SF, NCSF) for a Logic Pro project (``api/deep_nds.py``):
the DS sound library inside it, its sequence's tracks one by one, their
notes and the bank's instruments.

**The rip.**  A 2SF / NCSF file is a PSF container (``read_psf``): ``PSF``,
the version byte (0x24 2SF, 0x25 NCSF), the reserved area's and the
zlib-compressed program's sizes, the program's CRC-32, the reserved area,
the program and a ``[TAG]`` block.  A rip names libraries (``_lib``,
``_lib2`` …) that are loaded first (``_lib``) and after it (``_lib2`` …: after
the file's own program), as psflib loads them.  A 2SF program is a piece of
the DS's ROM image: u32 offset, u32 size, the bytes; an NCSF program is an
SDAT itself, laid over offset 0.  ``load`` puts the pieces together into one
image and keeps where each byte came from, so a byte of the image can be
changed in the file that put it there (``patch_files``) and every other byte
of every file stays as it was.

**The sound library** (``Sdat``): ``SDAT``, its blocks ``SYMB`` (names),
``INFO`` (sequences: their file and bank; banks: their file and four wave
archives; wave archives: their file) and ``FAT`` (the files' places).  A
sequence (``SSEQ``) is bytes of commands for up to 16 tracks: track 0 starts
at the data's first byte and opens the others (``0x93``: track, offset).  A
note is ``key velocity length``.

**Voices.**  ``track_notes`` walks each track from where it starts through
every jump, call and branch it can take and gives the places of the velocity
bytes of its notes; tracks that share notes (a subroutine both call) are one
voice (``voices``).  ``mute`` sets every other voice's velocities to 0: the
sequence plays as before — the same notes take the same channels at the same
times — and the voice alone is heard.

**Notes** (``play``): the sequence played as the DS's sound driver plays it —
192 frames a second (64 × 2728 cycles of the ARM7's 33.513982 MHz), the
tempo added to a counter each frame and a tick of every track per 240 —
with its tempo changes, calls, loops, variables and conditions.  A random
value (``0xA0``, variable op ``0xB6``) can't be known here: ``Play.random``
counts the commands that drew one where it moves a note or changes its key or
instrument (a note, rest, program, transpose, note-wait, loop count, tempo;
any ``0xB6``).

**Instruments** (``Bank``, ``instrument``): an SBNK program is a sample
(``SWAV`` from one of the bank's wave archives: 8- or 16-bit PCM or IMA-ADPCM,
its loop and its rate), a PSG square wave or noise — each with the key at
which it sounds at its own rate (the root key) and an ADSR — or a drum set /
key split of such (a key range each).

Stdlib only; pure.
"""
from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass, field

V2SF, VNCSF = 0x24, 0x25
ARM7_HZ = 33513982
FRAME_S = 64 * 2728 / ARM7_HZ           # the sound driver's frame (≈ 5.2094 ms)
TIMER_HZ = ARM7_HZ // 2                 # a channel's timer clock (16,756,991 Hz)
TICKS_PER_QUARTER = 48
MAX_LIBS = 9
MAX_IMAGE = 64 << 20                    # a 2SF image is the DS's ROM: at most this here
MAX_TRACKS = 16

# ── the PSF container ──────────────────────────────────────────────────────


@dataclass
class Psf:
    version: int
    reserved: bytes
    program: bytes                      # decompressed
    tags: "dict[str, str]"              # (the ``[TAG]`` block, lower-case keys, first wins)
    raw: bytes                          # the whole file


def read_psf(raw: bytes) -> Psf:
    """ValueError when ``raw`` is not a PSF file or its program is damaged."""
    if len(raw) < 16 or raw[:3] != b"PSF":
        raise ValueError("not a PSF file")
    rs, ps, crc = struct.unpack_from("<3I", raw, 4)
    if 16 + rs + ps > len(raw):
        raise ValueError("PSF file cut off")
    comp = raw[16 + rs:16 + rs + ps]
    if ps and zlib.crc32(comp) & 0xFFFFFFFF != crc:
        raise ValueError("PSF program CRC mismatch")
    d = zlib.decompressobj()
    prog = d.decompress(comp, MAX_IMAGE + 16) if ps else b""
    if ps and (d.unconsumed_tail or not d.eof):
        raise ValueError("PSF program too large or damaged")
    tags: "dict[str, str]" = {}
    tail = raw[16 + rs + ps:]
    if tail[:5] == b"[TAG]":
        for line in tail[5:].decode("utf-8", "replace").splitlines():
            k, sep, v = line.partition("=")
            if sep:
                tags.setdefault(k.strip().lower(), v.strip())
    return Psf(raw[3], raw[16:16 + rs], prog, tags, raw)


def write_psf(p: Psf, program: bytes, level: int = 6) -> bytes:
    """``p``'s file with ``program`` in place of its own: the header, the
    reserved area and the tag block as they were."""
    rs, ps, _crc = struct.unpack_from("<3I", p.raw, 4)
    comp = zlib.compress(program, level)
    head = bytearray(p.raw[:16])
    struct.pack_into("<II", head, 8, len(comp), zlib.crc32(comp) & 0xFFFFFFFF)
    return bytes(head) + p.raw[16:16 + rs] + comp + p.raw[16 + rs + ps:]


@dataclass
class Piece:
    file: str                           # the file's name (as ``load`` was given it)
    at: int                             # image offset
    size: int
    prog_off: int                       # the piece's first byte in the file's program


@dataclass
class Image:
    version: int
    data: bytearray
    pieces: "list[Piece]"               # in load order
    files: "dict[str, Psf]"
    main: str
    hint: "int | None"                  # the sequence the rip names (NCSF reserved; a mini2SF's own value)
    tags: "dict[str, str]"              # the main file's


def _lib_names(tags: "dict[str, str]") -> "tuple[str | None, list[str]]":
    first = tags.get("_lib") or None
    more = []
    for n in range(2, MAX_LIBS + 2):
        v = tags.get(f"_lib{n}")
        if not v:
            break
        more.append(v)
    return first, more


def load(main: str, read) -> Image:
    """The image of the rip ``main``: ``read(name)`` gives a file's bytes (a
    library by the name its tag gives, relative to the rip's folder) or None.
    ValueError where a file is missing or isn't of the rip's kind."""
    files: "dict[str, Psf]" = {}
    order: "list[str]" = []
    version = None

    def visit(name: str, depth: int) -> None:
        nonlocal version
        if depth > MAX_LIBS:
            raise ValueError("PSF libraries nested too deep")
        raw = read(name)
        if raw is None:
            raise ValueError(f"missing {name}")
        p = read_psf(raw)
        if version is None:
            version = p.version
        if p.version != version or p.version not in (V2SF, VNCSF):
            raise ValueError("not a 2SF / NCSF rip")
        files.setdefault(name, p)
        first, more = _lib_names(p.tags)
        if first:
            visit(first, depth + 1)
        order.append(name)
        for m in more:
            visit(m, depth + 1)
    visit(main, 0)
    data = bytearray()
    pieces: "list[Piece]" = []
    for name in order:
        prog = files[name].program
        if version == V2SF:
            if len(prog) < 8:
                continue
            at, size = struct.unpack_from("<II", prog, 0)
            size = min(size, len(prog) - 8)
            off = 8
        else:
            at, size, off = 0, len(prog), 0
        if not size:
            continue
        if at + size > MAX_IMAGE:
            raise ValueError("image too large")
        if len(data) < at + size:
            data.extend(bytes(at + size - len(data)))
        data[at:at + size] = prog[off:off + size]
        pieces.append(Piece(name, at, size, off))
    hint = None
    m = files[main]
    if version == VNCSF:
        res = m.reserved if len(m.reserved) >= 4 else next(
            (files[n].reserved for n in reversed(order) if len(files[n].reserved) >= 4), b"")
        if len(res) >= 4:
            hint = struct.unpack_from("<I", res, 0)[0]
    else:
        own = [p for p in pieces if p.file == main]
        if len(own) == 1 and own[0].size in (1, 2, 4) and len(order) > 1:
            hint = int.from_bytes(m.program[8:8 + own[0].size], "little")
    return Image(version, data, pieces, files, main, hint, dict(m.tags))


def patch_files(img: Image, changes: "dict[int, int]") -> "dict[str, bytes]":
    """``changes`` (image offset → byte) made in the files that put those
    bytes in the image (the last piece over each): ``{file name: its new
    bytes}`` for the files that changed."""
    progs: "dict[str, bytearray]" = {}
    for off, val in changes.items():
        piece = None
        for p in reversed(img.pieces):
            if p.at <= off < p.at + p.size:
                piece = p
                break
        if piece is None:
            raise ValueError(f"image offset {off:#x} is in no file")
        prog = progs.get(piece.file)
        if prog is None:
            prog = progs[piece.file] = bytearray(img.files[piece.file].program)
        prog[piece.prog_off + off - piece.at] = val
    return {n: write_psf(img.files[n], bytes(p)) for n, p in progs.items()}


# ── the sound library ──────────────────────────────────────────────────────


@dataclass
class SeqInfo:
    id: int
    off: int                            # the SSEQ file's offset in the image
    size: int
    bank: int
    volume: int
    name: str


@dataclass
class BankInfo:
    id: int
    off: int
    size: int
    wars: "tuple[int, ...]"             # wave archive ids (4; 0xFFFF: none)


@dataclass
class Sdat:
    base: int
    seqs: "dict[int, SeqInfo]"
    banks: "dict[int, BankInfo]"
    wars: "dict[int, tuple[int, int]]"  # id → (offset, size)


def _u32(b, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _u16(b, o: int) -> int:
    return struct.unpack_from("<H", b, o)[0]


def _symbols(d, base: int, symb: int, size: int, rec: int) -> "dict[int, str]":
    """The names of record ``rec`` (0 sequences) of the SYMB block."""
    out: "dict[int, str]" = {}
    if not symb or size < 0x40 or d[base + symb:base + symb + 4] != b"SYMB":
        return out
    s = base + symb
    try:
        r = _u32(d, s + 8 + 4 * rec)
        if not r or r >= size:
            return out
        n = _u32(d, s + r)
        for i in range(min(n, 4096)):
            o = _u32(d, s + r + 4 + 4 * i)
            if o and o < size:
                end = d.find(b"\0", s + o, s + size)
                if end > s + o:
                    out[i] = d[s + o:end].decode("ascii", "replace")
    except struct.error:
        pass
    return out


def read_sdat(d, base: int) -> Sdat:
    """The SDAT at ``base`` of ``d``; ValueError where it isn't one."""
    if d[base:base + 4] != b"SDAT" or len(d) < base + 0x40:
        raise ValueError("no SDAT")
    total = _u32(d, base + 8)
    if _u16(d, base + 4) != 0xFEFF or base + total > len(d) or total < 0x40:
        raise ValueError("bad SDAT header")
    symb, symb_n = _u32(d, base + 0x10), _u32(d, base + 0x14)
    info, fat = _u32(d, base + 0x18), _u32(d, base + 0x20)
    if (d[base + info:base + info + 4] != b"INFO" or d[base + fat:base + fat + 4] != b"FAT "
            or info >= total or fat >= total):
        raise ValueError("bad SDAT blocks")
    nfat = _u32(d, base + fat + 8)
    files = []
    for i in range(min(nfat, 65536)):
        o, s = struct.unpack_from("<II", d, base + fat + 12 + 16 * i)
        files.append((base + o, s) if o + s <= total else None)
    ib = base + info

    def records(rec: int):
        r = _u32(d, ib + 8 + 4 * rec)
        if not r:
            return
        n = _u32(d, ib + r)
        for i in range(min(n, 65536)):
            o = _u32(d, ib + r + 4 + 4 * i)
            if o:
                yield i, ib + o
    names = _symbols(d, base, symb, symb_n, 0)
    seqs, banks, wars = {}, {}, {}
    for i, o in records(0):
        fid = _u16(d, o)
        if fid < len(files) and files[fid] and d[files[fid][0]:files[fid][0] + 4] == b"SSEQ":
            seqs[i] = SeqInfo(i, files[fid][0], files[fid][1], _u16(d, o + 4), d[o + 6],
                              names.get(i, ""))
    for i, o in records(2):
        fid = _u16(d, o)
        if fid < len(files) and files[fid] and d[files[fid][0]:files[fid][0] + 4] == b"SBNK":
            banks[i] = BankInfo(i, files[fid][0], files[fid][1],
                                struct.unpack_from("<4H", d, o + 4))
    for i, o in records(3):
        fid = _u16(d, o)
        if fid < len(files) and files[fid] and d[files[fid][0]:files[fid][0] + 4] == b"SWAR":
            wars[i] = files[fid]
    return Sdat(base, seqs, banks, wars)


def find_sdats(d) -> "list[Sdat]":
    """Every SDAT in the image ``d`` that reads."""
    out, at = [], 0
    while True:
        at = d.find(b"SDAT", at)
        if at < 0:
            return out
        try:
            out.append(read_sdat(d, at))
        except (ValueError, struct.error, IndexError):
            pass
        at += 4


# ── a sequence's commands ──────────────────────────────────────────────────

class BadSeq(ValueError):
    """A command this reader doesn't know: the sequence isn't read."""


@dataclass
class Cmd:
    op: int                             # the command (a note: its key, 0..127)
    at: int                             # its first byte (the prefix's, where it has one)
    end: int                            # the next command's
    args: "tuple[int, ...]" = ()
    prefix: int = 0                     # 0xA0 random, 0xA1 variable
    cond: bool = False                  # 0xA2: done only where the track's last comparison held
    extra: "tuple[int, ...]" = ()       # the prefix's: (min, max) / (variable,)
    vel_at: int = -1                    # a note's velocity byte


def _varlen(d, p: int, end: int) -> "tuple[int, int]":
    v = 0
    for _ in range(4):
        if p >= end:
            raise BadSeq("sequence cut off")
        b = d[p]
        p += 1
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            return v, p
    raise BadSeq("bad variable-length number")


def _s(v: int, bits: int) -> int:
    return v - (1 << bits) if v & (1 << (bits - 1)) else v


_ONE = set(range(0xC0, 0xD8))           # pan … mute: one byte
_TWO = {0xE0: True, 0xE1: False, 0xE3: True}     # (signed?)
_VAR = set(range(0xB0, 0xBE))           # variable ops: variable, s16


def decode(d, p: int, end: int) -> Cmd:
    """The command at ``p`` (a sequence's bytes end at ``end``)."""
    if p >= end:
        raise BadSeq("sequence cut off")
    at, prefix, extra = p, 0, ()
    op = d[p]
    p += 1
    if op == 0xA2:                      # (if: the command that follows, as it is)
        c = decode(d, p, end)
        if c.cond:
            raise BadSeq("nested if")
        c.at, c.cond = at, True
        return c
    if op in (0xA0, 0xA1):
        prefix = op
        if p >= end:
            raise BadSeq("sequence cut off")
        op = d[p]
        p += 1
        if op in (0x93, 0x94, 0x95, 0xA0, 0xA1, 0xA2, 0xFC, 0xFD, 0xFE, 0xFF):
            raise BadSeq(f"prefix {prefix:#x} on {op:#x}")
    if op < 0x80:                       # a note: velocity, length
        vel_at = p
        if p >= end:
            raise BadSeq("sequence cut off")
        vel = d[p]
        p += 1
        if prefix == 0xA0:
            extra = (_s(_u16(d, p), 16), _s(_u16(d, p + 2), 16))
            return Cmd(op, at, p + 4, (vel,), prefix, extra=extra, vel_at=vel_at)
        if prefix == 0xA1:
            return Cmd(op, at, p + 1, (vel,), prefix, extra=(d[p],), vel_at=vel_at)
        ln, p = _varlen(d, p, end)
        return Cmd(op, at, p, (vel, ln), vel_at=vel_at)
    if op in _VAR:
        var = d[p]
        p += 1
        if prefix == 0xA0:
            return Cmd(op, at, p + 4, (var,), prefix,
                       extra=(_s(_u16(d, p), 16), _s(_u16(d, p + 2), 16)))
        if prefix == 0xA1:
            return Cmd(op, at, p + 1, (var,), prefix, extra=(d[p],))
        return Cmd(op, at, p + 2, (var, _s(_u16(d, p), 16)))
    if prefix == 0xA0:
        if op not in (0x80, 0x81) and op not in _ONE and op not in _TWO:
            raise BadSeq(f"random {op:#x}")
        return Cmd(op, at, p + 4, (), prefix, extra=(_s(_u16(d, p), 16), _s(_u16(d, p + 2), 16)))
    if prefix == 0xA1:
        if op not in (0x80, 0x81) and op not in _ONE and op not in _TWO:
            raise BadSeq(f"variable {op:#x}")
        return Cmd(op, at, p + 1, (), prefix, extra=(d[p],))
    if op in (0x80, 0x81):
        v, p = _varlen(d, p, end)
        return Cmd(op, at, p, (v,))
    if op == 0x93:
        return Cmd(op, at, p + 4, (d[p], d[p + 1] | d[p + 2] << 8 | d[p + 3] << 16))
    if op in (0x94, 0x95):
        return Cmd(op, at, p + 3, (d[p] | d[p + 1] << 8 | d[p + 2] << 16,))
    if op in _ONE:
        return Cmd(op, at, p + 1, (_s(d[p], 8) if op in (0xC3, 0xC4) else d[p],))
    if op in _TWO:
        v = _u16(d, p)
        return Cmd(op, at, p + 2, (_s(v, 16) if _TWO[op] else v,))
    if op == 0xFE:
        return Cmd(op, at, p + 2, (_u16(d, p),))
    if op in (0xFC, 0xFD, 0xFF):
        return Cmd(op, at, p)
    raise BadSeq(f"unknown command {op:#x}")


@dataclass
class Seq:
    info: SeqInfo
    data: int                           # the commands' first byte in the image
    end: int
    tracks: "dict[int, int]"            # track → its first command (image offset)


def read_seq(d, info: SeqInfo) -> Seq:
    o = info.off
    if d[o:o + 4] != b"SSEQ" or d[o + 0x10:o + 0x14] != b"DATA":
        raise BadSeq("not an SSEQ")
    start = o + _u32(d, o + 0x18)
    end = o + min(info.size, _u32(d, o + 8) or info.size)
    if not o < start < end <= len(d):
        raise BadSeq("bad SSEQ")
    tracks = {0: start}
    # (track 0 opens the others: every 0x93 its flow reaches)
    for c in _walk(d, start, start, end):
        if c.op == 0x93:
            t, rel = c.args
            if 0 < t < MAX_TRACKS and start + rel < end:
                tracks.setdefault(t, start + rel)
    return Seq(info, start, end, tracks)


def _walk(d, entry: int, data: int, end: int):
    """Every command a track that starts at ``entry`` can reach (each once)."""
    seen: "set[int]" = set()
    todo = [entry]
    while todo:
        p = todo.pop()
        while data <= p < end and p not in seen:
            seen.add(p)
            c = decode(d, p, end)
            yield c
            if c.op in (0xFF, 0xFD) and not c.cond:
                break                   # (a return: the caller's next command is walked from the call)
            if c.op in (0x94, 0x95):
                todo.append(data + c.args[0])
                if c.op == 0x94 and not c.cond:
                    break
            p = c.end


def track_notes(d, seq: Seq) -> "dict[int, set[int]]":
    """Per track: the image offsets of the velocity bytes of every note it can
    play."""
    return {t: {c.vel_at for c in _walk(d, e, seq.data, seq.end) if c.vel_at >= 0}
            for t, e in seq.tracks.items()}


def voices(d, seq: Seq) -> "list[tuple[tuple[int, ...], set[int]]]":
    """The sequence's voices: ``(tracks, velocity offsets)`` — the tracks that
    play notes, those sharing any note together — in track order."""
    groups: "list[tuple[set[int], set[int]]]" = []
    for t, vs in sorted(track_notes(d, seq).items()):
        if not vs:
            continue
        hit = [g for g in groups if g[1] & vs]
        ts, us = {t}, set(vs)
        for g in hit:
            ts |= g[0]
            us |= g[1]
            groups.remove(g)
        groups.append((ts, us))
    return sorted(((tuple(sorted(ts)), us) for ts, us in groups), key=lambda g: g[0])


def mute(vel_offsets) -> "dict[int, int]":
    """The image changes that silence those notes (velocity 0)."""
    return {o: 0 for o in vel_offsets}


def voice_name(tracks: "tuple[int, ...]") -> str:
    return "Track " + "+".join(f"{t + 1:02d}" for t in tracks)


# ── the sequence played ────────────────────────────────────────────────────

@dataclass
class Ev:
    frame: int                          # the driver's frame the note starts in
    track: int
    key: int                            # with the track's transpose
    vel: int
    end: int                            # the frame its length runs out in (-1: held to the track's next)
    program: int


@dataclass
class Play:
    notes: "list[Ev]" = field(default_factory=list)
    tempos: "list[tuple[int, int]]" = field(default_factory=list)      # (frame, BPM)
    programs: "set[int]" = field(default_factory=set)
    frames: int = 0                     # frames played (to the end, or to the limit)
    ended: bool = False                 # every track reached its end
    random: int = 0                     # random draws that moved a note or changed its key / program
    bends: int = 0                      # pitch bends / sweeps / portamentos used


class _Track:
    def __init__(self, n: int, pc: int) -> None:
        self.n, self.pc = n, pc
        self.wait = 0
        self.stack: "list[list[int]]" = []      # [return / loop start, loop count, kind]
        self.transpose = 0
        self.program = 0
        self.notewait = True
        self.cmp = True
        self.ended = False
        self.last: "Ev | None" = None


_MOVES = (0xC3, 0xC7, 0xD4, 0xE1)        # transpose, note-wait, loop start, tempo


def play(d, seq: Seq, *, max_frames: int, start_tempo: int = 120, seed: int = 0) -> Play:
    """``seq`` played from its start for at most ``max_frames`` driver frames
    (``FRAME_S`` each)."""
    out = Play()
    tracks: "dict[int, _Track]" = {0: _Track(0, seq.data)}
    var = [-1] * 32
    tempo = start_tempo
    count = 0
    tick_frame = 0
    pending: "list[tuple[Ev, int]]" = []        # (note, its last tick)
    tick = 0
    rng = seed or 0x12345678

    def rand(lo: int, hi: int) -> int:
        nonlocal rng
        rng = (rng * 1664525 + 1013904223) & 0xFFFFFFFF
        return lo + (rng >> 16) % (hi - lo + 1) if hi >= lo else lo

    def value(c: Cmd, i: int) -> int:
        # (argument ``i`` — or, with a prefix, the random value / variable in its place)
        if c.prefix == 0xA0:
            return rand(*c.extra)
        if c.prefix == 0xA1:
            return var[c.extra[0]] if c.extra[0] < 32 else 0
        return c.args[i] if i < len(c.args) else 0

    def run(t: _Track) -> None:
        nonlocal tempo
        steps = 0
        while not t.ended and t.wait == 0:
            steps += 1
            if steps > 100000:
                raise BadSeq("a track that never waits")
            c = decode(d, t.pc, seq.end)
            t.pc = c.end
            if c.cond and not t.cmp:
                continue
            op = c.op
            if c.prefix == 0xA0 and (op <= 0x81 or op in _MOVES):
                out.random += 1
            if op < 0x80:
                ln = value(c, 1)
                key = max(0, min(127, op + t.transpose))
                ev = Ev(tick_frame, t.n, key, c.args[0], -1, t.program)
                out.notes.append(ev)
                out.programs.add(t.program)
                if ln > 0:
                    pending.append((ev, tick + ln))
                if t.last is not None and t.last.end < 0 and t.last is not ev:
                    t.last.end = tick_frame
                t.last = ev if ln <= 0 else None
                if t.notewait:
                    t.wait = max(0, ln)
            elif op == 0x80:
                t.wait = max(0, value(c, 0))
            elif op == 0x81:
                t.program = value(c, 0) & 0xFFFF
            elif op == 0x93:
                n, rel = c.args
                if t.n == 0 and 0 < n < MAX_TRACKS and n not in tracks:
                    tracks[n] = _Track(n, seq.data + rel)
            elif op == 0x94:
                t.pc = seq.data + c.args[0]
            elif op == 0x95:
                if len(t.stack) < 3:                   # (a full stack: the call is skipped)
                    t.stack.append([c.end, 0, 0])
                    t.pc = seq.data + c.args[0]
            elif op == 0xFD:
                while t.stack and t.stack[-1][2] != 0:
                    t.stack.pop()
                if t.stack:
                    t.pc = t.stack.pop()[0]
            elif op == 0xD4:
                if len(t.stack) < 3:
                    t.stack.append([c.end, value(c, 0), 1])
            elif op == 0xFC:
                if t.stack and t.stack[-1][2] == 1:
                    top = t.stack[-1]
                    if top[1] == 1:
                        t.stack.pop()
                    else:
                        if top[1]:
                            top[1] -= 1
                        t.pc = top[0]
            elif op == 0xFF:
                t.ended = True
            elif op == 0xC3:
                t.transpose = value(c, 0)
            elif op == 0xC7:
                t.notewait = bool(value(c, 0))
            elif op in (0xC4, 0xC9, 0xCE, 0xE3):
                if value(c, 0):
                    out.bends += 1
            elif op == 0xE1:
                tempo = max(1, value(c, 0))
                out.tempos.append((tick_frame, tempo))
            elif op in _VAR:
                v = c.args[0]
                arg = value(c, 1)
                if v >= 32:
                    continue
                if op == 0xB0:
                    var[v] = arg
                elif op == 0xB1:
                    var[v] += arg
                elif op == 0xB2:
                    var[v] -= arg
                elif op == 0xB3:
                    var[v] *= arg
                elif op == 0xB4:
                    var[v] = int(var[v] / arg) if arg else var[v]
                elif op == 0xB5:
                    var[v] = var[v] << arg if arg >= 0 else var[v] >> -arg
                elif op == 0xB6:
                    out.random += 1
                    var[v] = rand(0, arg) if arg >= 0 else rand(arg, 0)
                elif op >= 0xB8:
                    t.cmp = {0xB8: var[v] == arg, 0xB9: var[v] >= arg, 0xBA: var[v] > arg,
                             0xBB: var[v] <= arg, 0xBC: var[v] < arg, 0xBD: var[v] != arg}.get(op, t.cmp)
                var[v] = _s(var[v] & 0xFFFF, 16)
            # (the others — volume, pan, envelope, modulation … — change no note's place)

    out.tempos.append((0, tempo))
    frame = 0
    while frame < max_frames:
        count += tempo
        while count >= 240:
            count -= 240
            tick_frame = frame
            if pending:
                # (a note's length runs out at the tick its last one ends)
                keep = []
                for ev, last in pending:
                    if last <= tick:
                        ev.end = frame
                    else:
                        keep.append((ev, last))
                pending = keep
            for n in range(MAX_TRACKS):
                # (a track opened in this tick by an earlier one runs in it too)
                t = tracks.get(n)
                if t is None or t.ended:
                    continue
                if t.wait:
                    t.wait -= 1
                if not t.wait:
                    run(t)
            tick += 1
        frame += 1
        if all(t.ended for t in tracks.values()):
            out.ended = True
            break
    for ev, _last in pending:
        ev.end = frame
    out.frames = frame
    return out


# ── the bank and its samples ───────────────────────────────────────────────

PCM, PSG, NOISE, DRUMS, SPLIT = 1, 2, 3, 16, 17


@dataclass(frozen=True)
class Note:
    """An SBNK note definition: what a key range plays."""
    kind: int                           # PCM / PSG / NOISE (and 4, 5 direct PCM)
    wave: int                           # the SWAV's number in its archive (PSG: the duty)
    war: int                            # which of the bank's four wave archives
    root: int                           # the key at which it sounds at its own rate
    attack: int
    decay: int
    sustain: int
    release: int
    pan: int


@dataclass(frozen=True)
class Program:
    kind: int
    zones: "tuple[tuple[int, int, Note], ...]"     # (lowest key, highest key, note)


def _note_def(d, o: int, kind: int) -> Note:
    w, war, root, a, dc, s, r, pan = struct.unpack_from("<HHBBBBBB", d, o)
    return Note(kind, w, war, root, a, dc, s, r, pan)


def read_bank(d, info: BankInfo) -> "dict[int, Program]":
    """The bank's programs (a program the reader doesn't know is left out)."""
    o = info.off
    if d[o:o + 4] != b"SBNK" or d[o + 0x10:o + 0x14] != b"DATA":
        raise ValueError("not an SBNK")
    end = o + info.size
    n = _u32(d, o + 0x38)
    out: "dict[int, Program]" = {}
    for i in range(min(n, 65536)):
        r = o + 0x3C + 4 * i
        if r + 4 > end:
            break
        kind, rel = d[r], _u16(d, r + 1)
        p = o + rel
        if not kind or p + 10 > end:
            continue
        try:
            if kind in (PCM, PSG, NOISE, 4, 5):
                out[i] = Program(kind, ((0, 127, _note_def(d, p, kind)),))
            elif kind == DRUMS:
                lo, hi = d[p], d[p + 1]
                zs = []
                for k in range(lo, hi + 1):
                    q = p + 2 + 12 * (k - lo)
                    if q + 12 > end:
                        break
                    zs.append((k, k, _note_def(d, q + 2, _u16(d, q))))
                out[i] = Program(kind, tuple(zs))
            elif kind == SPLIT:
                tops = [k for k in d[p:p + 8]]
                zs, lo, q = [], 0, p + 8
                for top in tops:
                    if not top or q + 12 > end:
                        break
                    zs.append((lo, top, _note_def(d, q + 2, _u16(d, q))))
                    lo, q = top + 1, q + 12
                out[i] = Program(kind, tuple(zs))
        except struct.error:
            continue
    return out


@dataclass
class Wave:
    pcm: "list[int]"                    # signed 16-bit mono
    rate: float                         # its own rate (the DS's timer: 16,756,991 / timer)
    loop: "int | None"                  # first sample of the loop (it runs to the end), or None


_ADPCM_STEP = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66,
    73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408,
    449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
    9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767)
_ADPCM_INDEX = (-1, -1, -1, -1, 2, 4, 6, 8)


def adpcm(data: bytes, pred: int, index: int) -> "list[int]":
    """The DS's IMA-ADPCM (GBATEK's rules: low nibble first, clamped to
    ±0x7FFF)."""
    out = []
    index = max(0, min(88, index))
    for b in data:
        for nib in (b & 15, b >> 4):
            step = _ADPCM_STEP[index]
            diff = step >> 3
            if nib & 1:
                diff += step >> 2
            if nib & 2:
                diff += step >> 1
            if nib & 4:
                diff += step
            pred = max(pred - diff, -0x7FFF) if nib & 8 else min(pred + diff, 0x7FFF)
            index = max(0, min(88, index + _ADPCM_INDEX[nib & 7]))
            out.append(pred)
    return out


def read_wave(d, war: "tuple[int, int]", n: int) -> Wave:
    """Sample ``n`` of the wave archive at ``war`` (offset, size)."""
    o, size = war
    if d[o:o + 4] != b"SWAR":
        raise ValueError("not a SWAR")
    count = _u32(d, o + 0x38)
    if n >= count:
        raise ValueError("no such sample")
    w = o + _u32(d, o + 0x3C + 4 * n)
    kind, looped, _rate, timer, loop_off, rest = struct.unpack_from("<BBHHHI", d, w)
    if not timer:
        raise ValueError("sample without a rate")
    nbytes = (loop_off + rest) * 4
    data = bytes(d[w + 12:w + 12 + nbytes])
    if len(data) < nbytes or w + 12 + nbytes > o + size:
        raise ValueError("sample cut off")
    rate = TIMER_HZ / timer
    if kind == 0:
        pcm = [_s(b, 8) << 8 for b in data]
        loop = loop_off * 4
    elif kind == 1:
        pcm = list(struct.unpack(f"<{nbytes // 2}h", data))
        loop = loop_off * 2
    elif kind == 2:
        if nbytes < 4:
            raise ValueError("ADPCM sample cut off")
        pred, idx = struct.unpack_from("<hH", data, 0)
        pcm = adpcm(data[4:], pred, idx & 0x7F)
        loop = max(0, loop_off * 4 - 4) * 2
    else:
        raise ValueError(f"sample kind {kind}")
    return Wave(pcm, rate, loop if looped and loop < len(pcm) else None)


PSG_HZ = 440 * 8                        # a PSG wave's steps a second at its root key (440 Hz)
_PSG_RATE = PSG_HZ * 10                 # (the file's rate for one: a step is 10 samples)


def psg_wave(kind: int, duty: int) -> Wave:
    """A PSG program's sound: the square wave of ``duty`` (0..6: 1/8 … 7/8
    high) or the noise (the DS's 15-bit LFSR), 440 Hz at the root key."""
    if kind == PSG:
        high = (duty & 7) + 1 if duty & 7 != 7 else 0
        cycle = []
        for step in range(8):
            cycle += [0x7FFF if step >= 8 - high else -0x7FFF] * 10
        return Wave(cycle * 64, float(_PSG_RATE), 0)
    lfsr, pcm = 0x7FFF, []
    for _ in range(PSG_HZ):
        bit = lfsr & 1
        lfsr >>= 1
        if bit:
            lfsr ^= 0x6000
        pcm += [-0x7FFF if bit else 0x7FFF] * 10
    return Wave(pcm, float(_PSG_RATE), 0)


def program_label(n: int, p: Program) -> str:
    kind = {PCM: "Sample", 4: "Sample", 5: "Sample", PSG: "Square", NOISE: "Noise",
            DRUMS: "Drum kit", SPLIT: "Key split"}.get(p.kind, "Program")
    return f"{n:03d} {kind}"


def zone_of(p: Program, key: int) -> "Note | None":
    for lo, hi, nd in p.zones:
        if lo <= key <= hi:
            return nd
    return None


def sample_key(bank: BankInfo, nd: Note) -> "tuple[int, int] | None":
    """The sample a note definition plays: (wave archive id, its number); None
    for a PSG wave or noise, or a wave archive the bank doesn't name."""
    if nd.kind != PCM or nd.war > 3 or bank.wars[nd.war] == 0xFFFF:
        return None
    return bank.wars[nd.war], nd.wave


def sample_voices(d, seq: Seq, pl: Play, bank: BankInfo, progs: "dict[int, Program]"
                  ) -> "tuple[list[tuple[tuple[int, ...], set]], list[int]]":
    """The voices of a tune whose tracks are told apart by their samples (a
    2SF's: ``zero``): ``([(tracks, samples)], programs that can't be)`` — the
    tracks that play notes, those that share a sample (or a note) together.
    A program that isn't in the bank, a PSG wave or noise, or a sample the
    bank doesn't name, can't be silenced by its samples: named in the second
    list."""
    use: "dict[int, set]" = {}
    bad: "set[int]" = set()
    for e in pl.notes:
        p = progs.get(e.program)
        nd = zone_of(p, e.key) if p is not None else None
        sk = sample_key(bank, nd) if nd is not None else None
        if sk is None:
            if p is None or (nd is not None and nd.kind != PCM):
                bad.add(e.program)
            continue                    # (a key outside every zone: the DS plays nothing)
        use.setdefault(e.track, set()).add(sk)
    shared = track_notes(d, seq)
    groups: "list[tuple[set[int], set, set[int]]]" = []
    for t in sorted(use):
        vs, ss = shared.get(t, set()), use[t]
        hit = [g for g in groups if g[1] & ss or g[2] & vs]
        ts, us, ns = {t}, set(ss), set(vs)
        for g in hit:
            ts |= g[0]
            us |= g[1]
            ns |= g[2]
            groups.remove(g)
        groups.append((ts, us, ns))
    out = sorted(((tuple(sorted(ts)), us) for ts, us, _ns in groups), key=lambda g: g[0])
    return out, sorted(bad)


def zero(d, sd: Sdat, samples) -> "dict[int, int]":
    """The image changes that silence ``samples`` ((wave archive id, number)
    …): their PCM zeroed, an ADPCM sample's starting state too — every
    header (format, loop, rate, length) left as it is, so the sound driver
    does exactly what it did.  ValueError for a sample that isn't in its
    wave archive."""
    ch: "dict[int, int]" = {}
    for war, n in samples:
        if war not in sd.wars:
            raise ValueError("no such wave archive")
        o, size = sd.wars[war]
        if n >= _u32(d, o + 0x38):
            raise ValueError("no such sample")
        w = o + _u32(d, o + 0x3C + 4 * n)
        _k, _l, _r, _t, loop_off, rest = struct.unpack_from("<BBHHHI", d, w)
        if w + 12 + (loop_off + rest) * 4 > min(len(d), o + size):
            raise ValueError("sample cut off")
        for k in range(w + 12, w + 12 + (loop_off + rest) * 4):
            if d[k]:
                ch[k] = 0
    return ch


def onset_offset(env: "list[float]", times: "list[float]", lo: float, hi: float,
                 step: float = 0.001) -> "tuple[float, float]":
    """``(offset, score)``: the time (s) between the sequence's start and its
    render's that puts the notes (``times``, s from the sequence's start) where
    the sound rises — ``env`` the render's level per ``step`` seconds — searched
    from ``lo`` to ``hi``.  The score: the rises at the notes over the level
    there (0 … 1)."""
    best = (lo, 0.0, -1.0)
    n = len(env)
    k = round(lo / step)
    while k * step <= hi + 1e-9:
        rise = level = 0.0
        for t in times:
            i = round(t / step) + k
            if 2 <= i < n - 2:
                a = env[i - 2] + env[i - 1]
                b = env[i] + env[i + 1]
                rise += max(0.0, b - a)
                level += b + a
        if rise > best[2]:
            best = (k * step, rise / level if level else 0.0, rise)
        k += 1
    return best[0], best[1]


# ── instruments ────────────────────────────────────────────────────────────

@dataclass
class Zone:
    lo: int
    hi: int
    root: float                         # the key that plays the file's audio unchanged (fractional)
    start: int                          # first frame in the instrument's file
    frames: int
    loop: "int | None"                  # the loop's first frame in the file (to the zone's end)


def wave_for(d, sd: Sdat, bank: BankInfo, nd: Note) -> Wave:
    if nd.kind in (PSG, NOISE):
        return psg_wave(nd.kind, nd.wave)
    sk = sample_key(bank, nd)
    if sk is None or sk[0] not in sd.wars:
        raise ValueError("no sample")
    return read_wave(d, sd.wars[sk[0]], sk[1])


def instrument(d, sd: Sdat, bank: BankInfo, p: Program) -> "tuple[int, list[int], list[Zone]]":
    """A program as one sampler instrument: ``(rate, pcm, zones)`` — every
    sample it plays once, one after another (a few silent frames between),
    in a file at the rate most of them have; a zone's root key moved by the
    pitch a sample of another rate takes at that one.  ValueError where a
    sample can't be read."""
    waves: "dict[tuple, Wave]" = {}
    for _lo, _hi, nd in p.zones:
        k = (nd.kind, sample_key(bank, nd) if nd.kind == PCM else nd.wave)
        if k not in waves:
            waves[k] = wave_for(d, sd, bank, nd)
    if not waves:
        raise ValueError("an empty program")
    rates: "dict[int, int]" = {}
    for w in waves.values():
        rates[round(w.rate)] = rates.get(round(w.rate), 0) + 1
    rate = max(rates, key=lambda r: (rates[r], r))
    pcm: "list[int]" = []
    place: "dict[tuple, tuple[int, int, int | None, float]]" = {}
    for k, w in waves.items():
        start = len(pcm)
        pcm += w.pcm
        pcm += [0] * 16
        place[k] = (start, len(w.pcm), None if w.loop is None else start + w.loop, w.rate)
    zones = []
    for lo, hi, nd in p.zones:
        start, frames, loop, r = place[(nd.kind, sample_key(bank, nd) if nd.kind == PCM else nd.wave)]
        root = nd.root + 12 * math.log2(rate / r)
        zones.append(Zone(lo, hi, root, start, frames, loop))
    return rate, pcm, zones


def wav_bytes(rate: int, pcm: "list[int]") -> bytes:
    """A 16-bit mono WAV (a 44-byte header)."""
    data = struct.pack(f"<{len(pcm)}h", *(max(-32768, min(32767, int(s))) for s in pcm))
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


_EXS_HEAD = 84                          # (exs.py: a block's header)
_EXS_INST = 40                          # (… the instrument block's content)
_EXS_ZONE = 96                          # (… a zone's)


def exs_bytes(name: str, wav_name: str, rate: int, frames: int, size: int,
              zones: "list[Zone]") -> bytes:
    """The Sampler instrument (``core/daw/exs.py``) of ``instrument``'s zones,
    with what that writer leaves out set in each zone: the fine tune (cents,
    the zone's byte 2) that puts its root between two keys, and its loop
    (bytes 20-27 the loop's first and end frames, byte 33 bit 0 on).  A
    looped zone sounds while its key is held, one without plays to its end."""
    from soniqboom.core.daw import exs
    smp = exs.Sample(wav_name, "", 44, frames, rate, 16, 1, size)
    ez = []
    for i, z in enumerate(zones):
        key = max(0, min(127, round(z.root)))
        ez.append(exs.Zone(f"{i + 1:03d} {z.lo}-{z.hi}", key, 0, 127, 0, z.start, z.frames,
                           z.lo, z.hi, z.loop is None))
    blob = bytearray(exs.build(name, [smp], ez))
    for i, z in enumerate(zones):
        c = _EXS_HEAD + _EXS_INST + i * (_EXS_HEAD + _EXS_ZONE) + _EXS_HEAD
        fine = round((max(0, min(127, round(z.root))) - z.root) * 100)
        blob[c + 2] = max(-50, min(50, fine)) & 0xFF
        if z.loop is not None:
            struct.pack_into("<II", blob, c + 20, z.loop, z.start + z.frames)
            blob[c + 33] |= 1
    return bytes(blob)
