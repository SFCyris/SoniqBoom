# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""PlayStation rips (PSF, PSF2) as the sequences their sound driver plays.

Many PSF rips are a game's own sound driver playing Sony's sequence formats:

* **PSF** (PlayStation): the rip is a PS-X EXE (zlib) — loaded on top of its
  ``_lib`` and under its ``_lib2``… (``load_order``).  The music is a
  **SEQ** (``pQES``, version 1: one sequence; SEP, version 0: several) and
  a **VAB** (``pBAV``: programs → tones → SPU-ADPCM samples) somewhere in
  the RAM the files fill (``open_rip``, ``rip_bank``).
* **PSF2** (PlayStation 2): the rip is a file system (``psf2.ini`` and IOP
  modules); with Sony's ``sq.irx`` it plays an **SQ** sequence (``-s=``)
  with an **HD** header and **BD** samples (``-h=``, ``-b=``).  A file of
  the rip overrides a library's of the same name.

Both sequence formats are MIDI streams: a SEQ is a Standard MIDI track
(running status, a note-on of velocity 0 ends a note, ``FF 51 tt tt tt``
tempo with no length byte, ``FF 2F`` its end); an SQ's ``Midi`` chunk is one
too, packed: a data byte with bit 7 set ends its event AND means the next
event has no delta time, and a note-off has its key alone.

``seq_at`` / ``sq_read`` read a sequence; ``flatten`` plays it as the
driver does (its tempo, its loops: NRPN 20/30 in a SEQ, 0/1 in an SQ — a
loop start with its count in data entry, a loop end — and the whole
sequence again from its start once it ends) to a length; ``muted_part``
gives the rip with only some channels sounding (the others' samples
silenced, or the others at volume 0 in the sequence, each byte where it
was); ``vab`` / ``hd`` read a bank, ``adpcm`` decodes its samples and
``instrument`` makes a Sampler instrument of a program.

Stdlib only; pure (bytes in, bytes out).
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

PSF1, PSF2 = 0x01, 0x02
_PROGRAM_MAX = 0x200000 + 0x800        # (a PS-X EXE: 2 MB of RAM and its header)
_VFS_MAX = 64 << 20                    # (a PSF2's files, all told)
_TAG_MAX = 50_000
RAM_MASK = 0x1FFFFF


class Bad(ValueError):
    """Not what it should be."""


# ── the PSF container ────────────────────────────────────────────────────────

@dataclass
class Psf:
    version: int
    reserved: bytes
    program: bytes              # the EXE, inflated (PSF2: none)
    tag: bytes                  # the tag block as it is ("[TAG]…"), or b""
    raw_exe: bytes = b""        # the EXE as stored (zlib)

    def tags(self) -> "dict[str, str]":
        return tags(self.tag)


def read_psf(data: bytes, inflate: bool = True) -> Psf:
    if len(data) < 16 or data[:3] != b"PSF":
        raise Bad("not a PSF file")
    rl, el, crc = struct.unpack_from("<III", data, 4)
    if 16 + rl + el > len(data):
        raise Bad("a PSF file cut short")
    res = bytes(data[16:16 + rl])
    exe = bytes(data[16 + rl:16 + rl + el])
    prog = b""
    if el and inflate:
        if zlib.crc32(exe) & 0xFFFFFFFF != crc:
            raise Bad("a PSF file whose program fails its CRC")
        d = zlib.decompressobj()
        prog = d.decompress(exe, _PROGRAM_MAX + 1)
        if len(prog) > _PROGRAM_MAX:
            raise Bad("a PSF program past 2 MB")
    tag = bytes(data[16 + rl + el:16 + rl + el + 5 + _TAG_MAX])
    if tag[:5] != b"[TAG]":
        tag = b""
    return Psf(data[3], res, prog, tag, exe)


def write_psf(p: Psf, program: "bytes | None" = None) -> bytes:
    """The file of ``p`` — its program replaced by ``program`` where given
    (deflated anew), else as it was stored."""
    exe = zlib.compress(program, 9) if program is not None else p.raw_exe
    return (b"PSF" + bytes([p.version])
            + struct.pack("<III", len(p.reserved), len(exe), zlib.crc32(exe) & 0xFFFFFFFF)
            + p.reserved + exe + p.tag)


def tags(tag: bytes) -> "dict[str, str]":
    """``key → value`` of a tag block (keys lower-case; a key given on several
    lines: its lines joined by "\\n")."""
    if tag[:5] != b"[TAG]":
        return {}
    raw = tag[5:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    out: "dict[str, str]" = {}
    for line in text.replace("\r", "\n").split("\n"):
        k, sep, v = line.partition("=")
        if not sep:
            continue
        k, v = k.strip().lower(), v.strip()
        if k:
            out[k] = f"{out[k]}\n{v}" if k in out else v
    return out


def libs(t: "dict[str, str]") -> "tuple[list[str], list[str]]":
    """The libraries a rip names: ``(before, after)`` — ``_lib`` is loaded
    before the rip's own data, ``_lib2``, ``_lib3``… after it, in order."""
    before = [t["_lib"]] if t.get("_lib") else []
    after = []
    n = 2
    while t.get(f"_lib{n}"):
        after.append(t[f"_lib{n}"])
        n += 1
    return before, after


def exe_text(program: bytes) -> "tuple[int, bytes]":
    """``(RAM address, bytes)`` a PS-X EXE loads (address masked to RAM): all
    of the file past its header — as the PSF players load it, whatever
    size the header names (rips name less, or more)."""
    if len(program) < 0x800 or program[:8] != b"PS-X EXE":
        raise Bad("not a PS-X EXE")
    addr = struct.unpack_from("<I", program, 0x18)[0]
    return addr & RAM_MASK, program[0x800:]


# ── the PSF2 file system ─────────────────────────────────────────────────────

def vfs_read(reserved: bytes) -> "dict[str, bytes]":
    """The files of a PSF2's reserved area: ``"DIR/NAME" → bytes``."""
    out: "dict[str, bytes]" = {}
    total = [0]

    def walk(off: int, prefix: str, depth: int) -> None:
        if depth > 8 or off + 4 > len(reserved):
            raise Bad("a PSF2 directory out of bounds")
        n = struct.unpack_from("<I", reserved, off)[0]
        if n > 4096 or off + 4 + 48 * n > len(reserved):
            raise Bad("a PSF2 directory out of bounds")
        for i in range(n):
            e = off + 4 + 48 * i
            name = reserved[e:e + 36].split(b"\0")[0].decode("latin-1")
            o, usz, bsz = struct.unpack_from("<III", reserved, e + 36)
            if usz == 0 and bsz == 0:
                if o:
                    walk(o, f"{prefix}{name}/", depth + 1)
                continue
            if bsz == 0:
                raise Bad("a PSF2 file of no block size")
            nb = (usz + bsz - 1) // bsz
            if o + 4 * nb > len(reserved):
                raise Bad("a PSF2 file out of bounds")
            sizes = struct.unpack_from(f"<{nb}I", reserved, o)
            p, parts = o + 4 * nb, []
            for s in sizes:
                d = zlib.decompressobj()
                parts.append(d.decompress(reserved[p:p + s], bsz))   # (a block: its size at most)
                p += s
            data = b"".join(parts)[:usz]
            total[0] += len(data)
            if total[0] > _VFS_MAX:
                raise Bad("a PSF2 file system past its cap")
            out[prefix + name] = data
    walk(0, "", 0)
    return out


def vfs_write(files: "dict[str, bytes]", block: int = 0x8000) -> bytes:
    """A PSF2 reserved area holding ``files`` (``"NAME"`` or ``"DIR/NAME"``)."""
    tree: dict = {}
    for name, data in files.items():
        node = tree
        parts = name.split("/")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = data
    out = bytearray()

    def put(node: dict) -> int:
        at = len(out)
        names = sorted(node, key=str.upper)
        out.extend(struct.pack("<I", len(names)) + b"\0" * (48 * len(names)))
        for i, name in enumerate(names):
            v = node[name]
            nm = name.encode("latin-1")[:36]
            e = at + 4 + 48 * i
            out[e:e + 36] = nm + b"\0" * (36 - len(nm))
            if isinstance(v, dict):
                struct.pack_into("<III", out, e + 36, put(v), 0, 0)
                continue
            blocks = [zlib.compress(v[j:j + block], 9) for j in range(0, len(v), block)] or []
            o = len(out)
            out.extend(struct.pack(f"<{len(blocks)}I", *(len(b) for b in blocks)))
            for b in blocks:
                out.extend(b)
            # (an empty file: a block size all the same — offset, sizes 0 is a directory of none)
            struct.pack_into("<III", out, e + 36, o, len(v), block)
        return at
    put(tree)
    return bytes(out)


def find_file(files: "dict[str, bytes]", name: str) -> "str | None":
    """The key of ``name`` in ``files`` (any case)."""
    low = name.replace("\\", "/").strip("/").lower()
    for k in files:
        if k.lower() == low:
            return k
    return None


def psf2_ini(files: "dict[str, bytes]") -> "list[tuple[str, dict[str, str]]]":
    """``psf2.ini``'s lines: ``(module, {option: value})``."""
    k = find_file(files, "psf2.ini")
    if k is None:
        return []
    out = []
    for line in files[k].decode("latin-1").replace("\r", "\n").split("\n"):
        w = line.split()
        if not w:
            continue
        opts = {}
        for a in w[1:]:
            if a.startswith("-") and "=" in a:
                key, _, val = a[1:].partition("=")
                opts[key.lower()] = val
        out.append((w[0], opts))
    return out


# ── sequences ────────────────────────────────────────────────────────────────

@dataclass
class Ev:
    at: int                     # offset of the event's first byte (after its delta) in the blob
    tick: int                   # the sequence's tick (deltas added up, as stored)
    status: int                 # 0x80…0xEF, or 0xFF (meta)
    data: bytes                 # its data bytes (bit 7 cleared); meta: (type, *payload)
    pos: int = -1               # offset of its first data byte in the blob (a channel event's)


@dataclass
class Seq:
    kind: str                   # "seq" (PlayStation) or "sq" (PlayStation 2)
    start: int                  # offset of its data in the blob
    end: int                    # offset past its last byte
    resolution: int             # ticks a quarter note
    tempo: int                  # µs a quarter note at its start
    events: "list[Ev]" = field(default_factory=list)
    ident: int = 0              # a SEP's sequence number; an SQ's Midi block number

    def channels(self) -> "list[int]":
        """The MIDI channels that play a note (velocity > 0), in order."""
        return sorted({e.status & 0x0F for e in self.events
                       if e.status >> 4 == 0x9 and len(e.data) > 1 and e.data[1] > 0})


_DATA_LEN = {0x8: 2, 0x9: 2, 0xA: 2, 0xB: 2, 0xC: 1, 0xD: 1, 0xE: 2}


def _var(b: bytes, i: int) -> "tuple[int, int]":
    v = 0
    for _ in range(4):
        if i >= len(b):
            raise Bad("a sequence cut short")
        c = b[i]
        i += 1
        v = (v << 7) | (c & 0x7F)
        if not c & 0x80:
            return v, i
    raise Bad("a bad delta time")


def _seq_events(b: bytes, i: int, end: int) -> "tuple[list[Ev], int]":
    """A SEQ's events from ``i`` to its ``FF 2F`` (or ``end``)."""
    evs: "list[Ev]" = []
    tick, run = 0, 0
    while i < end:
        dt, i = _var(b, i)
        tick += dt
        if i >= end:
            break
        at = i
        c = b[i]
        if c == 0xFF:
            if i + 1 >= end:
                raise Bad("a sequence cut short")
            mt = b[i + 1]
            if mt == 0x2F:
                evs.append(Ev(at, tick, 0xFF, bytes([0x2F])))
                return evs, i + 2
            if mt == 0x51:
                evs.append(Ev(at, tick, 0xFF, bytes(b[i + 1:i + 5])))
                i += 5
                continue
            raise Bad(f"an unknown SEQ meta event {mt:#x} at {at:#x}")
        if c & 0x80:
            if c >= 0xF0:
                raise Bad(f"a system event {c:#x} in a SEQ at {at:#x}")
            run = c
            i += 1
        elif not run:
            raise Bad("a SEQ event with no status")
        n = _DATA_LEN[run >> 4]
        if i + n > end:
            raise Bad("a sequence cut short")
        data = bytes(b[i:i + n])
        if any(x & 0x80 for x in data):
            raise Bad(f"a SEQ data byte past 127 at {i:#x}")
        evs.append(Ev(at, tick, run, data, i))
        i += n
    raise Bad("a SEQ with no end")


def seq_at(b: bytes, off: int, limit: int = 1 << 20) -> "list[Seq]":
    """The sequence(s) of the SEQ / SEP at ``off`` (its ``pQES``)."""
    if b[off:off + 4] != b"pQES" or off + 15 > len(b):
        raise Bad("no SEQ here")
    ver = struct.unpack_from(">I", b, off + 4)[0]
    end = min(len(b), off + limit)
    if ver != 1 and b[off + 4:off + 6] == b"\0\0":
        ver = 0                                           # (a SEP: a u16 version, then its sequences)
    if ver == 1:
        try:
            res = struct.unpack_from(">H", b, off + 8)[0]
            tempo = int.from_bytes(b[off + 10:off + 13], "big")
            evs, stop = _seq_events(b, off + 15, end)
            if not res or not tempo:
                raise Bad("a SEQ with no resolution or tempo")
            return [Seq("seq", off + 15, stop, res, tempo, evs)]
        except Bad:
            ver = 0                                       # (a SEP whose first sequence is number 1?)
    if ver == 0:                                          # SEP: sequences one after the other
        out, i = [], off + 6
        while i + 13 <= end and len(out) < 256:
            ident, res = struct.unpack_from(">HH", b, i)
            tempo = int.from_bytes(b[i + 4:i + 7], "big")
            size = struct.unpack_from(">I", b, i + 9)[0]
            if not res or not tempo or size == 0 or i + 13 + size > end:
                break
            evs, _stop = _seq_events(b, i + 13, i + 13 + size)
            out.append(Seq("seq", i + 13, i + 13 + size, res, tempo, evs, ident))
            i += 13 + size
            if b[i:i + 2] == b"\xff\xff":
                break
        if not out:
            raise Bad("a SEP with no sequence")
        return out
    raise Bad(f"a SEQ of version {ver}")


def _sq_events(b: bytes, i: int, end: int) -> "tuple[list[Ev], int]":
    """An SQ Midi block's events (the packed MIDI of Sony's PS2 sound
    library) from ``i`` to its ``FF 2F``."""
    evs: "list[Ev]" = []
    tick, run, skip = 0, 0, False
    while i < end:
        if not skip:
            dt, i = _var(b, i)
            tick += dt
        skip = False
        if i >= end:
            break
        at = i
        c = b[i]
        if c == 0xFF:
            if i + 2 >= end:
                raise Bad("a sequence cut short")
            mt, ln = b[i + 1], b[i + 2]
            if mt == 0x2F:
                evs.append(Ev(at, tick, 0xFF, bytes([0x2F])))
                return evs, i + 3
            evs.append(Ev(at, tick, 0xFF, bytes([mt]) + bytes(b[i + 3:i + 3 + ln])))
            i += 3 + ln
            continue
        if c & 0x80:
            if c >= 0xF0:
                raise Bad(f"a system event {c:#x} in an SQ at {at:#x}")
            run = c
            i += 1
        elif not run:
            raise Bad("an SQ event with no status")
        n = 1 if run >> 4 == 0x8 else _DATA_LEN[run >> 4]
        if i + n > end:
            raise Bad("a sequence cut short")
        raw = b[i:i + n]
        if any(x & 0x80 for x in raw[:-1]):
            raise Bad(f"an SQ data byte past 127 at {i:#x}")
        skip = bool(raw[-1] & 0x80)
        data = bytes(x & 0x7F for x in raw)
        if run >> 4 == 0x8:
            data += b"\0"                                  # (a note-off: its key alone)
        evs.append(Ev(at, tick, run, data, i))
        i += n
    raise Bad("an SQ with no end")


def sq_read(b: bytes) -> "list[Seq]":
    """The sequences (Midi blocks) of an SQ file."""
    if b[:8] != b"IECSsreV":
        raise Bad("not an SQ file")
    i = struct.unpack_from("<I", b, 8)[0]
    if b[i:i + 8] != b"IECSuqeS":
        raise Bad("an SQ with no Sequ chunk")
    midi = struct.unpack_from("<I", b, i + 0x14)[0]
    if midi == 0xFFFFFFFF or b[midi:midi + 8] != b"IECSidiM":
        raise Bad("an SQ with no Midi chunk")
    count = struct.unpack_from("<I", b, midi + 12)[0] + 1
    if count > 256:
        raise Bad("an SQ of too many blocks")
    out = []
    for n in range(count):
        rel = struct.unpack_from("<I", b, midi + 16 + 4 * n)[0]
        if rel == 0xFFFFFFFF:
            continue
        blk = midi + rel
        data = blk + struct.unpack_from("<I", b, blk)[0]
        res = struct.unpack_from("<H", b, blk + 4)[0]
        evs, stop = _sq_events(b, data, len(b))
        tempo = next((int.from_bytes(e.data[1:4], "big") for e in evs
                      if e.status == 0xFF and e.data[0] == 0x51 and e.tick == 0), 500000)
        if not res:
            raise Bad("an SQ block with no resolution")
        out.append(Seq("sq", data, stop, res, tempo, evs, n))
    return out


def find_seqs(blob: bytes) -> "list[int]":
    """Offsets of every ``pQES`` in ``blob`` that reads as a SEQ / SEP."""
    out, i = [], blob.find(b"pQES")
    while i >= 0:
        try:
            seq_at(blob, i)
            out.append(i)
        except (Bad, IndexError, KeyError, struct.error):
            pass
        i = blob.find(b"pQES", i + 4)
    return out


def _volume_at(blob: bytes, seq: Seq) -> "dict[int, int]":
    """Per channel, the note-on that becomes its volume 0 where it has no
    volume controller before its first note: ``channel → event index`` — an
    event with its own status byte (3 bytes, as a controller is) whose next
    channel event has its own too (no running status rests on it)."""
    first: "dict[int, int]" = {}
    vol: "set[int]" = set()
    for n, e in enumerate(seq.events):
        if e.pos < 0:
            continue
        c, hi = e.status & 0x0F, e.status >> 4
        if hi == 0xB and e.data[0] == 7 and c not in first:
            vol.add(c)
        if hi == 0x9 and e.data[1] > 0 and c not in first and c not in vol:
            first[c] = n
    out: "dict[int, int]" = {}
    for c, n in first.items():
        e = seq.events[n]
        if blob[e.at] & 0x80 == 0:
            continue
        nxt = next((x for x in seq.events[n + 1:] if x.pos >= 0), None)
        if nxt is not None and blob[nxt.at] & 0x80 == 0:
            continue
        out[c] = n
    return out


def mute(blob: bytes, seq: Seq, keep: "set[int]", vel: int = 1,
         by_bank: "set[int]" = frozenset()) -> bytes:
    """``blob`` with the channels of ``seq`` not in ``keep`` silenced, no byte
    moved: each note-on's velocity ``vel`` (1) and each channel volume
    (controller 7) 0 — an SQ's bit 7 kept; a channel with no volume
    controller before its first note has that note turned into one
    (``_volume_at``).  The driver still keys every other note on (velocity
    0 would be a key-off: less work in its tick, so the kept channels' notes
    would start a few samples off theirs in the mix), at a volume of 0.
    ``by_bank``: channels left as they are (their programs silenced in the
    bank instead: ``muted_part``)."""
    out = bytearray(blob)
    flag = 0x80 if seq.kind == "sq" else 0x00
    turn = _volume_at(blob, seq) if vel else {}
    for n, e in enumerate(seq.events):
        c = e.status & 0x0F
        if e.pos < 0 or c in keep or c in by_bank:
            continue
        hi = e.status >> 4
        if turn.get(c) == n:
            out[e.at] = 0xB0 | c
            out[e.pos] = 7
            out[e.pos + 1] &= flag
        elif hi == 0x9 and e.data[1] > 0:
            out[e.pos + 1] = (out[e.pos + 1] & flag) | vel
        elif hi == 0xB and e.data[0] == 7:
            out[e.pos + 1] = out[e.pos + 1] & flag
    return bytes(out)


# ── a rip and the sequence its driver plays ──────────────────────────────────

@dataclass
class Part:
    name: str                   # the file's name as the tags give it ("" for the rip itself)
    psf: Psf
    files: "dict[str, bytes]" = field(default_factory=dict)   # PSF2: its file system


@dataclass
class Rip:
    version: int
    parts: "list[Part]"         # in load order (each overrides the ones before it)
    main: int                   # the rip's own part
    seq: Seq                    # the sequence the driver plays
    holder: int                 # the part whose bytes hold it
    blob: bytes                 # what ``seq``'s offsets index: a PS-X EXE's text, an SQ file
    member: str = ""            # PSF2: the SQ's file name in its part
    bank: "tuple[int, str] | None" = None   # (part, member) of the PSF2's HD, …
    bd: "tuple[int, str] | None" = None     # … and BD
    others: int = 0             # sequences found besides the one played
    ram: bytes = b""            # PSF: the RAM the parts fill (2 MB)


def load_order(main: bytes, read, depth: int = 0) -> "list[tuple[str, Psf]]":
    """The rip and its libraries in load order: ``[(name, Psf)]`` — a
    library's own libraries around it the same way.  ``read(name)`` gives a
    library's bytes (None: missing — Bad)."""
    if depth > 8:
        raise Bad("libraries nested too deep")
    p = read_psf(main)
    before, after = libs(p.tags())
    out: "list[tuple[str, Psf]]" = []
    for name in before:
        raw = read(name)
        if raw is None:
            raise Bad(f"missing library {name}")
        out += [(name if n == "" else n, q) for n, q in load_order(raw, read, depth + 1)]
    out.append(("", p))
    for name in after:
        raw = read(name)
        if raw is None:
            raise Bad(f"missing library {name}")
        out += [(name if n == "" else n, q) for n, q in load_order(raw, read, depth + 1)]
    return out


def open_rip(main: bytes, read) -> Rip:
    """The rip ``main`` (its libraries by ``read``) and the sequence its
    driver plays — Bad where there is none this module reads, or several it
    can't tell apart."""
    order = load_order(main, read)
    me = next(i for i, (n, _p) in enumerate(order) if n == "")
    version = order[me][1].version
    if any(p.version != version for _n, p in order):
        raise Bad("libraries of another kind")
    parts = [Part(n, p) for n, p in order]
    if version == PSF1:
        spans = []
        for p in parts:
            addr, text = exe_text(p.psf.program)
            spans.append((addr, text))
        found = []
        for i, (addr, text) in enumerate(spans):
            for off in find_seqs(text):
                for s in seq_at(text, off):
                    lo, hi = addr + off, addr + s.end
                    # (bytes a part loaded later writes over are not what plays)
                    if any(a2 < hi and lo < a2 + len(t2) for a2, t2 in spans[i + 1:]):
                        continue
                    found.append((i, s, text))
        played = [f for f in found if f[1].channels()]
        if len(played) != 1:
            raise Bad(f"{len(played)} sequences that play notes (one is needed)")
        i, s, text = played[0]
        ram = bytearray(RAM_MASK + 1)
        for addr, text2 in spans:
            n = min(len(text2), len(ram) - addr)
            ram[addr:addr + n] = text2[:n]
        return Rip(version, parts, me, s, i, text, others=len(found) - 1, ram=bytes(ram))
    if version != PSF2:
        raise Bad("not a PlayStation rip")
    merged: "dict[str, tuple[int, str]]" = {}
    for i, p in enumerate(parts):
        p.files = vfs_read(p.psf.reserved)
        for k in p.files:
            merged[k.lower()] = (i, k)
    flat = {k: parts[i].files[m] for k, (i, m) in merged.items()}
    sq = next((o for mod, o in psf2_ini(flat) if mod.lower().split("/")[-1] == "sq.irx"), None)
    if sq is None or not sq.get("s"):
        raise Bad("no sq.irx sequence in psf2.ini")

    def where(name: str) -> "tuple[int, str] | None":
        return merged.get(name.replace("\\", "/").strip("/").lower())
    at = where(sq["s"])
    if at is None:
        raise Bad(f"no {sq['s']} in the rip")
    blob = parts[at[0]].files[at[1]]
    n = int(sq.get("n", "0") or 0)
    seqs = sq_read(blob)
    s = next((x for x in seqs if x.ident == n), None)
    if s is None or not s.channels():
        raise Bad("the SQ's sequence plays no note")
    return Rip(version, parts, me, s, at[0], blob, member=at[1],
               bank=where(sq.get("h", "")) if sq.get("h") else None,
               bd=where(sq.get("b", "")) if sq.get("b") else None, others=len(seqs) - 1)


def channel_programs(seq: Seq) -> "dict[int, set[int]]":
    """Per channel, the programs its notes play (0 until it is set)."""
    prog = [0] * 16
    out: "dict[int, set[int]]" = {c: set() for c in range(16)}
    for e in seq.events:
        hi, c = e.status >> 4, e.status & 0x0F
        if hi == 0xC:
            prog[c] = e.data[0]
        elif hi == 0x9 and e.data[1] > 0:
            out[c].add(prog[c])
    return out


def _hd_silenced(hd_bytes: bytes, programs: "set[int]") -> bytes:
    """The HD with each of ``programs`` at volume 0."""
    out = bytearray(hd_bytes)
    prog = _hd_table(hd_bytes, hd_offsets(hd_bytes)["Prog"], "Prog")
    for p in programs:
        if p < len(prog) and prog[p] >= 0:
            out[prog[p] + 6] = 0
    return bytes(out)


def channel_samples(seq: Seq, bank: Bank) -> "dict[int, set[int] | None]":
    """Per channel of ``seq``, the bank's samples its notes can sound (every
    tone of its programs); None: a program the bank hasn't (another bank's,
    or none) — what it sounds isn't known."""
    out: "dict[int, set[int] | None]" = {}
    for c, progs in channel_programs(seq).items():
        if not progs:
            continue
        got: "set[int] | None" = set()
        for p in progs:
            if p not in bank.programs:
                got = None
                break
            got |= {t.sample for t in bank.programs[p]}
        out[c] = got
    return out


def by_samples(rip: Rip, bank: "Bank | None", keep: "set[int]") -> "tuple[set[int], set[int]]":
    """``(channels, samples)``: the channels not in ``keep`` that go silent by
    their samples — the bank's ``samples`` silenced (``silenced``), the
    sequence left as it is, so the driver does in each tick what it does in
    the mix — where no channel kept sounds those samples.  None of them
    where a channel kept sounds samples not known (``channel_samples``)."""
    if bank is None or len(bank.starts) != len(bank.samples):
        return set(), set()
    per = channel_samples(rip.seq, bank)
    kept: "set[int]" = set()
    for c in keep:
        if c in per:
            if per[c] is None:
                return set(), set()
            kept |= per[c]
    spans = [(bank.starts[i], bank.starts[i] + len(bank.samples[i][0])) for i in kept]

    def shared(i: int) -> bool:                       # (bytes a kept sample plays too)
        a, b = bank.starts[i], bank.starts[i] + len(bank.samples[i][0])
        return any(a < y and x < b for x, y in spans)
    chans, samples = set(), set()
    for c, s in per.items():
        if c not in keep and s is not None and not s & kept and not any(shared(i) for i in s):
            chans.add(c)
            samples |= s
    return chans, samples


def leaks(rip: Rip, keep: "set[int]", bank: "Bank | None" = None) -> "set[int]":
    """The channels ``muted_part`` can't silence with ``keep`` kept: muted by
    the sequence (``by_samples`` doesn't take them), with no volume
    controller before their first note, and that note not one ``mute``
    can turn into one — their notes would sound, at velocity 1."""
    quiet, _gone = by_samples(rip, bank, keep)
    left = {c for c in rip.seq.channels() if c not in keep and c not in quiet}
    if not left:
        return set()
    conv = _volume_at(rip.blob, rip.seq)
    vol: "set[int]" = set()
    first: "set[int]" = set()
    for e in rip.seq.events:
        c, hi = e.status & 0x0F, e.status >> 4
        if hi == 0xB and e.data[0] == 7 and c not in first:
            vol.add(c)
        if hi == 0x9 and e.data[1] > 0:
            first.add(c)
    return {c for c in left if c not in vol and c not in conv}


def muted_part(rip: Rip, keep: "set[int]", vel: int = 1, bank: "Bank | None" = None
               ) -> "list[tuple[int, bytes]]":
    """``[(part, its file's new bytes)]``: the rip with only the channels
    ``keep`` sounding.

    A channel whose samples (``bank``'s) no kept channel sounds goes silent
    by them (``by_samples``): the SEQ / SQ as it is for it, every sample it
    plays at level 0 — in the RAM image a PSF's parts load (each part with
    those bytes), in a PSF2's BD.  Any other channel by the sequence
    (``mute``): PSF — the part holding the SEQ, its program changed; PSF2 —
    the SQ changed.  A PSF2's changed files go beside the rip's own files
    (the last part of the ones holding them: it overrides the rest).

    A PSF2 channel so muted with no volume controller before its first note
    is silenced in the HD instead (its programs at volume 0), where no
    channel kept plays those programs; else its first note becomes the
    controller (``mute``)."""
    quiet, gone = by_samples(rip, bank, keep) if vel else (set(), set())
    left = {c for c in rip.seq.channels() if c not in keep and c not in quiet}
    if vel and leaks(rip, keep, bank):
        raise Bad(f"channels {sorted(leaks(rip, keep, bank))} can't be muted")
    by_bank: "set[int]" = set()
    hd_new = None
    if rip.version == PSF2 and rip.bank is not None and vel and left:
        need = {c for c in _volume_at(rip.blob, rip.seq) if c in left}
        progs = channel_programs(rip.seq)
        kept = set().union(*(progs[c] for c in keep)) if keep else set()
        silence = set().union(*(progs[c] for c in need)) if need else set()
        if need and not silence & kept:
            try:
                hd_new = _hd_silenced(rip.parts[rip.bank[0]].files[rip.bank[1]], silence)
                by_bank = need
            except (Bad, struct.error, IndexError):
                hd_new = None
    blob = mute(rip.blob, rip.seq, keep | quiet, vel, by_bank) if left else rip.blob
    if rip.version == PSF1:
        out: "dict[int, bytearray]" = {}
        if blob != rip.blob:
            out[rip.holder] = bytearray(rip.parts[rip.holder].psf.program[:0x800] + blob)
        if gone:
            for i, part in enumerate(rip.parts):
                addr, text = exe_text(part.psf.program)
                lo = min(bank.starts[s] for s in gone)
                hi = max(bank.starts[s] + len(bank.samples[s][0]) for s in gone)
                if addr < hi and lo < addr + len(text):
                    prog = out.setdefault(i, bytearray(part.psf.program))
                    _silence(prog, bank, gone, addr - 0x800, 0x800)
        return [(i, write_psf(rip.parts[i].psf, bytes(prog))) for i, prog in sorted(out.items())]
    changed: "list[tuple[str, bytes]]" = []
    if blob != rip.blob:
        changed.append((rip.member, blob))
    if hd_new is not None:
        changed.append((rip.bank[1], hd_new))
    holders = [rip.main, rip.holder] + ([rip.bank[0]] if hd_new is not None else [])
    if gone and rip.bd is not None:
        bd = bytearray(rip.parts[rip.bd[0]].files[rip.bd[1]])
        _silence(bd, bank, gone, 0, 0)
        changed.append((rip.bd[1], bytes(bd)))
        holders.append(rip.bd[0])
    if not changed:
        return []
    at = max(holders)
    files = dict(rip.parts[at].files)
    for name, data in changed:
        files.pop(find_file(files, name) or "\0", None)
        files[name] = data
    p = rip.parts[at].psf
    return [(at, write_psf(Psf(p.version, vfs_write(files), b"", p.tag, p.raw_exe)))]


def _silence(data: bytearray, bank: Bank, samples: "set[int]", base: int, floor: int) -> None:
    """``samples`` of ``bank`` silenced (``silenced``) where ``data`` holds
    them: ``data[k]`` is the byte at offset ``base + k`` of where the bank's
    ``starts`` count (bytes before ``data[floor]`` or past its end left)."""
    for i in samples:
        a = bank.starts[i] - base
        n = len(bank.samples[i][0])
        for b in range(0, n - 15, 16):
            k = a + b
            if floor <= k and k + 16 <= len(data):
                data[k + 2:k + 16] = bytes(14)


# ── instruments: VAB (PlayStation), HD + BD (PlayStation 2) ──────────────────

@dataclass
class Tone:
    """One sample of a program, as the bank plays it."""
    lo: int                     # the keys it answers
    hi: int
    root: int                   # the key at which the sample plays at its own rate
    cents: float                # … tuned by this much
    sample: int                 # index into ``Bank.samples``
    volume: float               # 0..1: the tone's and its program's level
    pan: int                    # 0..127 (64: centre)
    vel_lo: int = 0
    vel_hi: int = 127


@dataclass
class Bank:
    programs: "dict[int, list[Tone]]"
    samples: "list[tuple[bytes, int]]"   # (SPU-ADPCM blocks, rate at the root key)
    starts: "list[int]" = field(default_factory=list)   # each sample's offset where it is
    #   (a PSF: its RAM address; a PSF2: its offset in the BD) — ``muted_part``


def silenced(blocks: bytes) -> bytes:
    """SPU-ADPCM ``blocks`` that play as long as they did, looping and ending
    where they did, at level 0: each block's header and flags kept, its
    nibbles 0 (each sample 0 + the filter of 0s before it)."""
    out = bytearray(blocks)
    for b in range(0, len(out) - 15, 16):
        out[b + 2:b + 16] = bytes(14)
    return bytes(out)


_FILTERS = ((0, 0), (60, 0), (115, -52), (98, -55), (122, -60))


def adpcm(blocks: bytes) -> "tuple[list[int], int, int]":
    """SPU-ADPCM blocks decoded: ``(samples, loop start, loop end)`` — the loop
    in samples (end exclusive), ``-1, -1`` where it doesn't loop.  Stops at
    the block whose flags end the sample."""
    out: "list[int]" = []
    s1 = s2 = 0
    loop_start, loop_end = -1, -1
    for b in range(0, len(blocks) - 15, 16):
        head, flags = blocks[b], blocks[b + 1]
        shift, filt = head & 0x0F, min(head >> 4, 4)
        if shift > 12:
            shift = 9
        f0, f1 = _FILTERS[filt]
        if flags & 4:
            loop_start = len(out)                         # (the SPU's: the last one before the end)
        for i in range(28):
            byte = blocks[b + 2 + i // 2]
            n = (byte >> 4) if i & 1 else (byte & 0x0F)
            if n >= 8:
                n -= 16
            v = ((n << 12) >> shift) + ((s1 * f0 + s2 * f1 + 32) >> 6)
            v = -32768 if v < -32768 else 32767 if v > 32767 else v
            out.append(v)
            s2, s1 = s1, v
        if flags & 1:
            if flags & 2:
                loop_end = len(out)
                if loop_start < 0:
                    loop_start = 0
            else:
                loop_start = -1
            break
    if loop_end < 0:
        loop_start = -1
    return out, loop_start, loop_end


def _vab_sizes(blob: bytes, off: int) -> "tuple[int, int, list[int], int]":
    """``(programs, samples, sample sizes in bytes, offset of the samples
    after the header)`` of the VAB header at ``off``."""
    if blob[off:off + 4] != b"pBAV":
        raise Bad("no VAB here")
    ps, _ts, vs = struct.unpack_from("<HHH", blob, off + 0x12)
    if not 0 < ps <= 128 or not 0 < vs < 255:
        raise Bad("a VAB of no programs")
    sizes_at = off + 0x820 + ps * 0x200
    sizes = [n << 3 for n in struct.unpack_from("<256H", blob, sizes_at)[:vs + 1]]
    return ps, vs, sizes, sizes_at + 0x200


def _ends(blob: bytes, at: int, sizes: "list[int]", need: "set[int] | None") -> bool:
    """Do the samples ``sizes`` laid out from ``at`` end on an SPU-ADPCM block
    flagged as an end?  ``need``: the samples that must (the ones the tune
    plays — a rip may keep those alone, the rest zeroed); None: four in
    five of all."""
    starts = []
    for size in sizes:
        starts.append(at)
        at += size
    if at > len(blob):
        return False
    idx = sorted(need) if need is not None else [i for i, n in enumerate(sizes) if n]
    ok = 0
    for i in idx:
        if i >= len(sizes) or not sizes[i]:
            if need is not None:
                return False
            continue
        last = starts[i] + sizes[i] - 16
        good = blob[last + 1] & 1 and blob[last] & 0x0F <= 12 and blob[starts[i] + 16:last + 16].strip(b"\0")
        if good:
            ok += 1
        elif need is not None:
            return False
    return bool(idx) and ok * 5 >= len(idx) * 4


def vab_body(blob: bytes, off: int, need: "set[int] | None" = None) -> int:
    """Where the samples of the VAB at ``off`` are: right after its header
    (a whole VAB), else — a rip that keeps the header (VH) and the samples
    (VB) apart — the one place in ``blob`` they fit (-1: none, or several).
    ``need``: the samples that must be there (``_ends``)."""
    _ps, _vs, sizes, at = _vab_sizes(blob, off)
    if _ends(blob, at, sizes, need):
        return at
    total = sum(sizes)
    found = []
    first = min(need) if need else next((i for i, n in enumerate(sizes) if n), 0)
    for start in range(0, len(blob) - total + 1, 16):
        if _ends(blob, start, sizes[:first + 1], {first} if need else None) and _ends(blob, start, sizes, need):
            found.append(start)
            if len(found) > 8:
                return -1
    if len(found) > 1:
        # (a sample that ends on a block more — a silent loop — fits 16
        # bytes early too: a sample starts on a block of zeros)
        idx = sorted(need) if need else [i for i, n in enumerate(sizes) if n]

        def zeros(start: int) -> int:
            return sum(1 for i in idx
                       if not blob[start + sum(sizes[:i]):start + sum(sizes[:i]) + 16].strip(b"\0"))
        score = sorted(((zeros(f), f) for f in found), reverse=True)
        found = [score[0][1]] if score[0][0] > score[1][0] else []
    return found[0] if len(found) == 1 else -1


def tone_samples(blob: bytes, off: int, programs: "set[int]") -> "set[int]":
    """The samples the VAB at ``off`` gives the ``programs``' tones."""
    ps, vs, _sizes, _at = _vab_sizes(blob, off)
    out: "set[int]" = set()
    k = 0
    for p in range(128):
        tones = blob[off + 0x20 + 16 * p]
        if not tones:
            continue
        if k >= ps:
            break
        if p in programs:
            for j in range(min(tones, 16)):
                vag = struct.unpack_from("<h", blob, off + 0x820 + k * 0x200 + j * 32 + 22)[0]
                if 0 < vag <= vs:
                    out.add(vag)
        k += 1
    return out


def vab(blob: bytes, off: int = 0, body: "int | None" = None,
        need: "set[int] | None" = None) -> Bank:
    """The VAB at ``off`` (``pBAV``: its header, programs, tones and sample
    sizes) with its samples at ``body`` (default: ``vab_body`` — ``need``
    the samples that must be there)."""
    ps, vs, sizes, _at = _vab_sizes(blob, off)
    mvol = blob[off + 0x18]
    if body is None:
        body = vab_body(blob, off, need)
    if body < 0:
        raise Bad("a VAB whose samples aren't there")
    samples, starts, at = [], [], body
    for n in sizes:
        samples.append((bytes(blob[at:at + n]), 44100))
        starts.append(at)
        at += n
    tones_at = off + 0x820
    programs: "dict[int, list[Tone]]" = {}
    k = 0
    for p in range(128):
        tones, pvol = struct.unpack_from("<BB", blob, off + 0x20 + 16 * p)
        if not tones:
            continue
        if k >= ps:
            break
        out = []
        for j in range(min(tones, 16)):
            q = tones_at + k * 0x200 + j * 32
            (_prior, _mode, vol, pan, center, shift, lo, hi) = struct.unpack_from("<8B", blob, q)
            vag = struct.unpack_from("<h", blob, q + 22)[0]
            if 0 < vag <= vs and lo <= hi and samples[vag][0].strip(b"\0"):
                out.append(Tone(lo, hi, center, shift * 100 / 128, vag,
                                vol / 127 * pvol / 127 * mvol / 127, pan))
        k += 1
        if out:
            programs[p] = out
    return Bank(programs, samples, starts)


def find_vabs(blob: bytes) -> "list[int]":
    """Offsets of every ``pBAV`` in ``blob`` that reads as a VAB header."""
    out, i = [], blob.find(b"pBAV")
    while i >= 0:
        try:
            _vab_sizes(blob, i)
            out.append(i)
        except (Bad, struct.error, IndexError):
            pass
        i = blob.find(b"pBAV", i + 4)
    return out


def _hd_table(hd: bytes, at: int, typ: str) -> "list[int]":
    """An HD chunk's entries: their offsets (-1: none)."""
    if hd[at:at + 8] != b"IECS" + typ[::-1].encode():
        raise Bad(f"no {typ} chunk")
    n = struct.unpack_from("<I", hd, at + 12)[0] + 1
    if n > 4096:
        raise Bad(f"a {typ} chunk of too many entries")
    return [-1 if o == 0xFFFFFFFF else at + o for o in struct.unpack_from(f"<{n}I", hd, at + 16)]


def hd_offsets(hd: bytes) -> "dict[str, int]":
    """The HD's chunks (``Prog``, ``Sset``, ``Smpl``, ``Vagi``) by its Head."""
    if hd[:8] != b"IECSsreV":
        raise Bad("not an HD file")
    h = struct.unpack_from("<I", hd, 8)[0]
    if hd[h:h + 8] != b"IECSdaeH":
        raise Bad("an HD with no Head")
    prog, sset, smpl, vagi = struct.unpack_from("<4I", hd, h + 0x14)
    return {"Prog": prog, "Sset": sset, "Smpl": smpl, "Vagi": vagi}


def hd(hd_bytes: bytes, bd: bytes) -> Bank:
    """An HD (programs → splits → sample sets → samples → VAG infos) with
    its BD (the samples' SPU-ADPCM)."""
    c = hd_offsets(hd_bytes)
    vagi = _hd_table(hd_bytes, c["Vagi"], "Vagi")
    smpl = _hd_table(hd_bytes, c["Smpl"], "Smpl")
    sset = _hd_table(hd_bytes, c["Sset"], "Sset")
    prog = _hd_table(hd_bytes, c["Prog"], "Prog")
    starts = sorted({struct.unpack_from("<I", hd_bytes, o)[0] for o in vagi if o >= 0} | {len(bd)})
    samples: "list[tuple[bytes, int]]" = []
    at: "list[int]" = []
    for o in vagi:
        if o < 0:
            samples.append((b"", 44100))
            at.append(0)
            continue
        start, rate = struct.unpack_from("<IH", hd_bytes, o)
        nxt = next((s for s in starts if s > start), len(bd))
        samples.append((bytes(bd[start:nxt]), rate or 44100))
        at.append(start)
    programs: "dict[int, list[Tone]]" = {}
    for p, o in enumerate(prog):
        if o < 0:
            continue
        split_at, nsplit, size, pvol, _ppan, ptrans, pdet = struct.unpack_from("<IBBBBbb", hd_bytes, o)
        tones = []
        for s in range(nsplit):
            q = o + split_at + s * size
            ss, lo, _xf, hi = struct.unpack_from("<HBBB", hd_bytes, q)
            svol, span, strans, sdet = struct.unpack_from("<Bbbb", hd_bytes, q + 16)
            if ss >= len(sset) or sset[ss] < 0:
                continue
            _curve, vlo, vhi, n = struct.unpack_from("<BBBB", hd_bytes, sset[ss])
            for k in range(n):
                si = struct.unpack_from("<H", hd_bytes, sset[ss] + 4 + 2 * k)[0]
                if si >= len(smpl) or smpl[si] < 0:
                    continue
                m = smpl[si]
                vag, svlo, _sxf, svhi = struct.unpack_from("<HBBB", hd_bytes, m)
                base, det, span2, _grp, _pri, vol = struct.unpack_from("<BbbBBB", hd_bytes, m + 11)
                if vag >= len(samples) or not samples[vag][0]:
                    continue
                root = base - ptrans - strans
                tones.append(Tone(lo, hi, root, det + pdet + sdet, vag,
                                  pvol / 127 * svol / 127 * vol / 127, span2 & 0x7F,
                                  max(vlo, svlo), min(vhi, svhi)))
        if tones:
            programs[p] = tones
    return Bank(programs, samples, at)


# ── the sequence as it plays ─────────────────────────────────────────────────

_LOOP_SEQ = (20, 30)            # SEQ: NRPN MSB values of a loop's start and end
_LOOP_SQ = (0, 1)               # SQ: the same
_INFINITE = 127                 # a loop count of 127 (or 0): for ever


def flatten(seq: Seq, seconds: float, *, max_events: int = 2_000_000
            ) -> "list[tuple[float, int, bytes, int]]":
    """The sequence as the driver plays it, to ``seconds`` of its own time:
    ``[(time s, status, data, tick)]`` — channel events and tempo changes
    (``0xFF``, ``b"\\x51" + µs``); ``tick`` counts on through loops.  Its
    tempo changes applied, its loops taken (a loop start — with its count in
    the data entry after it — and a loop end; an SQ's loops are for ever),
    and the whole sequence again from its start where it ends before then
    (as the rips measured play on).  The driver's own clock is a little off
    the tempo (``fit_clock``)."""
    start, end = _LOOP_SQ if seq.kind == "sq" else _LOOP_SEQ
    evs = seq.events
    out: "list[tuple[float, int, bytes, int]]" = []
    tempo = seq.tempo
    t = 0.0
    tick = utick = 0
    i = 0
    loop_at, loop_left = -1, 0
    want_count = False
    wraps = 0
    while len(out) < max_events:
        if i >= len(evs):
            if not out or evs[-1].tick == 0:
                break
            i, tick = 0, 0                               # (the sequence again)
            wraps += 1
            if wraps > 10000:
                break
            continue
        e = evs[i]
        t += (e.tick - tick) * tempo / (seq.resolution * 1e6)
        utick += e.tick - tick
        tick = e.tick
        if t > seconds:
            break
        i += 1
        if e.status == 0xFF:
            if e.data[0] == 0x51 and len(e.data) >= 4:
                tempo = int.from_bytes(e.data[1:4], "big") or tempo
                out.append((t, 0xFF, bytes(e.data[:4]), utick))
            elif e.data[0] == 0x2F:
                i = len(evs)
            continue
        if e.status >> 4 == 0xB:
            cc, v = e.data[0], e.data[1]
            if cc == 99 and v == start:
                loop_at, loop_left, want_count = i, _INFINITE, seq.kind == "seq"
            elif cc == 6 and want_count:
                loop_left, want_count = (v or _INFINITE), False
            elif cc == 99 and v == end and loop_at >= 0:
                want_count = False
                if loop_left == _INFINITE or loop_left > 1:
                    if loop_left != _INFINITE:
                        loop_left -= 1
                    out.append((t, e.status, e.data, utick))
                    # (on from the loop's start: the next delta is the one after it)
                    i = loop_at
                    tick = evs[loop_at - 1].tick
                    continue
                loop_at = -1
        out.append((t, e.status, e.data, utick))
    return out


def midi_tracks(flat, scale: float, lead: float, ticks_per_s: int = 1920) -> "list[list[tuple]]":
    """``flatten``'s channel events at their place in the render
    (``time * scale + lead``) as one MIDI track per channel (``smf.read``'s
    shape: ``(tick, status, data)``) on a clock of ``ticks_per_s``; a
    note-on of velocity 0 as a note-off."""
    tracks: "dict[int, list]" = {}
    for t, st, data, _u in flat:
        if st >= 0xF0:
            continue
        if st >> 4 == 0x9 and data[1] == 0:
            st = 0x80 | (st & 0x0F)
        tracks.setdefault(st & 0x0F, []).append((round((t * scale + lead) * ticks_per_s), st, bytes(data)))
    return [tracks[c] for c in sorted(tracks)]


def midi_file(seq: Seq, flat, scale: float, lead: float) -> bytes:
    """The sequence as a Standard MIDI file, as it plays in the render: its
    own ticks a quarter note and its tempo (made ``scale`` slower: the
    driver's clock), its loops played out, ``lead`` of rest before it; a
    track of tempo and one per channel."""
    from soniqboom.core.daw import smf
    res = seq.resolution
    lead_ticks = round(lead * 1e6 * res / (seq.tempo * scale))

    def us(v: int) -> bytes:
        return max(1, min(0xFFFFFF, round(v * scale))).to_bytes(3, "big")
    conductor = [(0, 0xFF, 0x51, us(seq.tempo))]
    tracks: "dict[int, list]" = {}
    for _t, st, data, utick in flat:
        at = utick + lead_ticks
        if st == 0xFF:
            conductor.append((at, 0xFF, 0x51, us(int.from_bytes(data[1:4], "big"))))
            continue
        if st >> 4 == 0x9 and data[1] == 0:
            st = 0x80 | (st & 0x0F)
        tracks.setdefault(st & 0x0F, []).append((at, st, bytes(data)))
    return smf.write(res, [conductor] + [tracks[c] for c in sorted(tracks)])


def programs_used(seq: Seq) -> "set[int]":
    """The programs the sequence's notes play (a channel's is 0 until it
    changes)."""
    return set().union(*channel_programs(seq).values())


def rip_bank(rip: Rip) -> "Bank | None":
    """The rip's instruments: PSF — the VAB in its RAM whose programs the
    sequence plays (of several: the one that has them all, the first such);
    PSF2 — the HD and BD ``sq.irx`` is given.  None where there's none."""
    want = programs_used(rip.seq)
    if rip.version == PSF1:
        best = None
        for off in find_vabs(rip.ram):
            try:
                b = vab(rip.ram, off, need=tone_samples(rip.ram, off, want) or None)
            except (Bad, struct.error, IndexError):
                continue
            have = len(want & set(b.programs))
            if best is None or have > best[0]:
                best = (have, b)
        return best[1] if best and best[0] else None
    if rip.bank is None or rip.bd is None:
        return None
    try:
        return hd(rip.parts[rip.bank[0]].files[rip.bank[1]], rip.parts[rip.bd[0]].files[rip.bd[1]])
    except (Bad, struct.error, IndexError):
        return None


# ── where the notes are in the render ────────────────────────────────────────

HOP = 0.001                     # seconds a level block lasts (``levels``)


def levels(pcm: "array", channels: int, rate: int) -> "list[float]":
    """A voice's level in dB per ``HOP`` block of its 16-bit PCM (its peak):
    block ``k`` the frames from ``k · HOP`` s on, so that a block's number
    is its time (a block of a whole number of frames — 44 at 44.1 kHz —
    would run 0.23 % slow against it)."""
    import math
    per = rate * HOP
    n = int(len(pcm) // channels / per)
    out = []
    for k in range(n):
        blk = pcm[round(k * per) * channels:round((k + 1) * per) * channels]
        out.append(20 * math.log10(max(max(blk), -min(blk)) + 1) if blk else 0.0)
    return out


def onsets(lv: "list[float]") -> "list[float]":
    """How much a voice's level rises into each block (dB over two blocks)."""
    return [0.0, 0.0] + [max(0.0, lv[i] - lv[i - 2]) for i in range(2, len(lv))]


SCALES = (0.995, 1.010)         # the driver's clock against the sequence's own: the range looked in
LEADS = (0.0, 0.25)             # … and its start in the render (seconds)
SCALE_USUAL = 1.0               # (too few notes to tell: the sequence's own tempo — two of the four rips measured)


def too_few(voices: "list[tuple[list[float], list[float]]]") -> bool:
    """Too few notes (or too short a span of them) to measure the driver's
    clock by (``fit_clock``: the sequence's tempo, ``SCALE_USUAL``, for it)."""
    ts = sorted(t for _on, x in voices for t in x)
    return len(ts) < 8 or ts[-1] - ts[0] < 10.0


def fit_clock(voices: "list[tuple[list[float], list[float]]]",
              max_notes: int = 600) -> "tuple[float, float, float]":
    """``(scale, lead, confidence)``: where the notes ``flatten`` gives are in
    the render — at ``time * scale + lead`` — found from the voices' own
    sound: ``voices`` is ``[(onsets, note times)]`` per voice.  The drivers
    measured run their sequence at its tempo or up to 0.2 % off it and
    start it about 50 ms in; ``confidence``: how far the best fit stands
    above the fits around it (the onsets at the notes against the median of
    the grid; 1: none at all)."""
    pts = [(t, v) for v, (_on, ts) in enumerate(voices) for t in ts]
    if not pts:
        return 1.0, 0.0, 1.0
    pts.sort()
    step = max(1, len(pts) // max_notes)
    sample = pts[::step]
    coarse = pts[::max(1, len(pts) // 150)]
    pooled = []
    for on, _ts in voices:
        n = len(on)
        pooled.append([max(on[max(0, i - 2):i + 3]) for i in range(n)])

    def score(sc: float, ld: float, notes, ons) -> float:
        s = 0.0
        for t, v in notes:
            k = int(round((t * sc + ld) / HOP))
            o = ons[v]
            if 0 <= k < len(o):
                s += o[k]
        return s / len(notes)
    few = too_few(voices)
    grid = []
    sc = SCALE_USUAL if few else SCALES[0]
    while sc <= (SCALE_USUAL if few else SCALES[1]) + 1e-9:
        ld = LEADS[0]
        while ld <= LEADS[1] + 1e-9:
            grid.append((score(sc, ld, coarse, pooled), sc, ld))
            ld += 0.004
        sc += 0.0002
    grid.sort()
    med = grid[len(grid) // 2][0] or 1e-9
    _s0, bs, bl = grid[-1]
    ons = [on for on, _ts in voices]
    best = (score(bs, bl, sample, ons), bs, bl)
    for i in ((0,) if few else range(-15, 16)):
        for j in range(-8, 9):
            sc, ld = bs + i * 0.00002, bl + j * 0.0005
            v = score(sc, ld, sample, ons)
            if v > best[0]:
                best = (v, sc, ld)
    # (the confidence on the same pooled onsets the grid's median is of)
    return best[1], best[2], score(best[1], best[2], coarse, pooled) / med


# ── a program of the bank as a Sampler instrument ───────────────────────────

ZONE_AT = 84 + 40               # (exs.build: the instrument block, then the zones)
ZONE_LEN = 84 + 96


def _wav(pcm: "array", rate: int) -> bytes:
    data = pcm.tobytes() if hasattr(pcm, "tobytes") else bytes(pcm)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


def instrument(bank: Bank, program: int, name: str) -> "tuple[bytes, bytes, dict] | None":
    """Program ``program`` of ``bank`` as a Logic Sampler instrument:
    ``(the .exs, its .wav, facts)`` — the program's samples one after the
    other in one mono WAV (at the highest rate among them), a zone per tone:
    its keys and velocities, its root key and tuning (a sample of a lower
    rate tuned up by the difference), its level and pan, its loop.  None
    where the program has no tone with a sample."""
    import math
    from array import array
    from soniqboom.core.daw import exs
    tones = bank.programs.get(program) or []
    used = sorted({t.sample for t in tones})
    if not used:
        return None
    rate = max(bank.samples[i][1] for i in used)
    pcm = array("h")
    where: "dict[int, tuple[int, int, int, int]]" = {}
    for i in used:
        s, ls, le = adpcm(bank.samples[i][0])
        if not s:
            continue
        start = len(pcm)
        pcm.extend(s)
        where[i] = (start, len(s), start + ls if ls >= 0 else -1, start + le if le >= 0 else -1)
    if not where:
        return None
    zones, extra = [], []
    for t in tones:
        if t.sample not in where:
            continue
        start, frames, ls, le = where[t.sample]
        x = t.root + 12 * math.log2(rate / bank.samples[t.sample][1]) - t.cents / 100
        root = max(0, min(127, round(x)))
        fine = max(-50, min(50, round((root - x) * 100)))
        zones.append(exs.Zone(f"{t.lo:03d}-{t.hi:03d}", root, max(1, t.vel_lo), max(1, t.vel_hi),
                              0, start, frames, t.lo, t.hi, False))
        db = 20 * math.log10(t.volume) if t.volume > 0 else -96.0
        extra.append((fine, max(-64, min(63, t.pan - 64)), max(-96, min(0, round(db))), ls, le))
    if not zones:
        return None
    wav = _wav(pcm, rate)
    smp = exs.Sample(f"{name}.wav", "", 44, len(pcm), rate, 16, 1, len(wav))
    blob = bytearray(exs.build(name, [smp], zones))
    for n, (fine, pan, db, ls, le) in enumerate(extra):
        c = ZONE_AT + n * ZONE_LEN + 84
        blob[c + 2] = fine & 0xFF               # fine tuning (cents)
        blob[c + 3] = pan & 0xFF                # pan
        blob[c + 4] = db & 0xFF                 # volume (dB)
        if ls >= 0 and le > ls:
            struct.pack_into("<II", blob, c + 20, ls, le)
            blob[c + 33] |= 1                   # loop on
    facts = {"zones": len(zones), "loops": sum(1 for e in extra if e[3] >= 0 and e[4] > e[3]),
             "rate": rate, "frames": len(pcm)}
    return bytes(blob), wav, facts
