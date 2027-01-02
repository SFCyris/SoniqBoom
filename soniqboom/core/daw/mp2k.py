# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Game Boy Advance GSF rips whose game plays its music with Nintendo's
MusicPlayer2000 engine ("Sappy", the m4a library most GBA games link): the
rip read as the ROM image it loads, the song it plays found in it, and that
song's tracks, notes and instruments.

**The rip.**  A GSF is a PSF (version 0x22) whose program is ``entry, load
address, size`` (three u32) and the bytes loaded there; a ``.minigsf``
names a ``.gsflib`` (``_lib=``) loaded first and writes a few bytes over it
(the song to play).  ``load`` follows the chain as the players do — ``_lib``
first, then the file's own program, then ``_lib2``, ``_lib3`` … — into one
image; ``standalone`` writes an image back as one GSF with the top file's
tags (its ``_lib`` lines left out), so a changed copy plays as the rip does.

**The engine.**  ``find_table`` looks for the code of ``m4aSongNumStart``
(``SELECT_SONG``: its literal pool holds the song table); each song table
entry is ``(header pointer, music player, player)``.  A song header is
``tracks, blocks, priority, reverb, voicegroup pointer, track pointers``.
Which song the rip plays (``pick``): the value the minigsf writes when it
is a song header's address or an index into the song table; for a rip
without a library (one program), the image's only song header.

**The tracks** (``play``) are MIDI-like command streams, run here as the
engine runs them: once per video frame (``VBLANK_HZ``) its tempo counter
grows by the tempo (``TEMPO`` × 2, in BPM) and every 150 is a tick — 24 a
quarter note — in which each track's notes' gate times count down, then
its commands run until a wait: notes ``N01…N96`` (and ``TIE`` … ``EOT``)
with key, velocity and a gate extension, waits ``W00…W96``, ``VOICE``,
``VOL``, ``PAN``, ``BEND``, ``BENDR``, ``MOD``, ``KEYSH``, ``TEMPO``,
``PRIO``, the loops ``GOTO`` / ``REPT`` and patterns ``PATT`` / ``PEND``,
running status for every command from ``VOICE`` on and for notes.

**A voice alone** (``mute``): a voice is a track, or the tracks that share
a PSG channel (``voices``: the channel plays one note at a time, so what
each sounds like depends on the others).  In a copy of the image every
other track that plays samples has its ``VOL`` arguments 0 — it still takes
the channels it took (the engine hands a channel out by priority, not by
volume) and the software mixer adds each channel's sample × volume, so it
adds nothing — and every PSG channel the voice doesn't play is switched
off the outputs where the engine sets the channels up (``pan_masks``).
The voices played alone add up to the song but for the PSG's timing (a PSG
note's waveform starts where the engine's code is in the frame when it
writes the chip, and that moves with the work the mixer does) — measured,
``deep_gsf``.

**The instruments** (``instrument``): a voicegroup entry is 12 bytes — type,
key, length, pan/sweep, a pointer (a DirectSound sample; a square wave's
duty; a wave table; a noise period; a keysplit's or drum kit's own
voicegroup), attack, decay, sustain, release.  A DirectSound sample is
``u16 type, u16 status (0x4000: loops), freq (its rate × 1024 at key 60),
loop start, size`` and signed 8-bit PCM; a keysplit has a table of 128
bytes (key → entry of its voicegroup); a drum kit an entry per key, each
played at its own key.  The PSG voices (square, wave, noise) have no
sample: ``psg_wave`` makes one cycle of a square or wave voice and a stretch
of noise.

Stdlib only; pure.
"""
from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass, field

VBLANK_HZ = 16777216 / 280896          # the GBA's frame rate (59.7275 Hz)
TICK_DIV = 150                         # tempo counter per tick
PPQ = 24                               # ticks a quarter note
ROM, EWRAM = 0x08000000, 0x02000000
ROM_MAX = 0x02000000                   # 32 MiB
EWRAM_MAX = 0x40000
LIB_DEPTH = 10

# the wait / note lengths of W00…W96 and N01…N96 (by command − 0x80 / 0xCF)
CLOCKS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23,
          24, 28, 30, 32, 36, 40, 42, 44, 48, 52, 54, 56, 60, 64, 66, 68, 72, 76, 78, 80, 84, 88,
          90, 92, 96)

FINE, GOTO, PATT, PEND, REPT, MEMACC, PRIO, TEMPO, KEYSH = (
    0xB1, 0xB2, 0xB3, 0xB4, 0xB5, 0xB9, 0xBA, 0xBB, 0xBC)
VOICE, VOL, PAN, BEND, BENDR, LFOS, LFODL, MOD, MODT = (
    0xBD, 0xBE, 0xBF, 0xC0, 0xC1, 0xC2, 0xC3, 0xC4, 0xC5)
TUNE, PORT, XCMD, EOT, TIE = 0xC8, 0xCC, 0xCD, 0xCE, 0xCF
_ENDS = {FINE, 0xB6, 0xB7, 0xB8, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB}      # (the engine's ply_fine)
_ONE_ARG = {PRIO, TEMPO, KEYSH, VOICE, VOL, PAN, BEND, BENDR, LFOS, LFODL, MOD, MODT, TUNE}

# m4aSongNumStart: push {lr}; lsl r0,#16; ldr r2,=players; ldr r1,=songTable; lsr r0,#13 …
SELECT_SONG = bytes.fromhex("00B50004074A0849400B40188388590"
                            "0C9188900891 80A68016810 1C00F0".replace(" ", ""))

# voice types (the low bits of the entry's first byte)
DS, SQ1, SQ2, WAVE, NOISE = 0, 1, 2, 3, 4
FIXED = 0x08                            # a DirectSound sample played at the mixer's own rate
KEYSPLIT, DRUMS = 0x40, 0x80
PSG_NAMES = {SQ1: "Square 1", SQ2: "Square 2", WAVE: "Wave", NOISE: "Noise"}


# ── the rip ────────────────────────────────────────────────────────────────────

def psf_parts(raw: bytes) -> "tuple[bytes, str]":
    """``(program, tag text)`` of a GSF file's bytes.  ValueError for what is
    not one."""
    if len(raw) < 16 or raw[:3] != b"PSF" or raw[3] != 0x22:
        raise ValueError("not a GSF file")
    rsv, size = struct.unpack_from("<II", raw, 4)
    at = 16 + rsv
    if at + size > len(raw):
        raise ValueError("a cut-off GSF file")
    try:
        z = zlib.decompressobj()
        prog = z.decompress(raw[at:at + size], ROM_MAX + 12) if size else b""
    except zlib.error as e:
        raise ValueError(f"a GSF program that doesn't unpack ({e})") from None
    if size and z.unconsumed_tail:
        raise ValueError("a GSF program bigger than a ROM")
    if size and not z.eof:
        raise ValueError("a cut-off GSF program")
    tail = raw[at + size:]
    text = tail[5:].decode("utf-8", "replace") if tail[:5] == b"[TAG]" else ""
    return prog, text


def tag_lines(text: str) -> "list[tuple[str, str]]":
    out = []
    for line in text.replace("\r", "").split("\n"):
        k, sep, v = line.partition("=")
        if sep and k.strip():
            out.append((k.strip(), v.strip()))
    return out


@dataclass
class Image:
    data: bytearray
    entry: int
    tags: "list[tuple[str, str]]"              # the top file's (its ``_lib`` lines too)
    own: "list[tuple[int, bytes]]"             # (address, bytes) the top file's program writes
    libs: int = 0                              # libraries loaded

    @property
    def base(self) -> int:
        return EWRAM if self.entry >> 24 == 0x02 else ROM

    def off(self, ptr: int, n: int = 1) -> "int | None":
        """The image offset of the address ``ptr`` (``n`` bytes there), or None."""
        if self.base == EWRAM:
            o = ptr - EWRAM
        elif 0x08000000 <= ptr < 0x0E000000:
            o = ptr & (ROM_MAX - 1)
        else:
            return None
        return o if 0 <= o and o + n <= len(self.data) else None

    def u32(self, o: int) -> int:
        return struct.unpack_from("<I", self.data, o)[0]


def _put(data: bytearray, prog: bytes) -> "tuple[int, int, bytes]":
    if len(prog) < 12:
        raise ValueError("a GSF program without its header")
    entry, addr, size = struct.unpack_from("<III", prog, 0)
    body = prog[12:12 + min(size, len(prog) - 12)]
    o = addr & (ROM_MAX - 1)
    if o + len(body) > ROM_MAX:
        raise ValueError("a GSF program past the ROM's end")
    if len(data) < o + len(body):
        data.extend(bytes(o + len(body) - len(data)))
    data[o:o + len(body)] = body
    return entry, addr, body


def load(raw: bytes, lib) -> Image:
    """The image a GSF file (``raw``) loads: ``lib(name)`` gives a library's
    bytes (OSError / ValueError when it can't)."""
    data = bytearray()
    state = {"entry": None, "libs": 0}

    def one(blob: bytes, depth: int, top: bool):
        if depth > LIB_DEPTH:
            raise ValueError("GSF libraries nested too deep")
        prog, text = psf_parts(blob)
        tags = tag_lines(text)
        named = {k.lower(): v for k, v in tags}
        if named.get("_lib"):
            state["libs"] += 1
            one(lib(named["_lib"]), depth + 1, False)
        own = None
        if prog:
            entry, addr, body = _put(data, prog)
            if state["entry"] is None:
                state["entry"] = entry
            own = (addr, bytes(body))
        n = 2
        while named.get(f"_lib{n}"):
            state["libs"] += 1
            one(lib(named[f"_lib{n}"]), depth + 1, False)
            n += 1
        return tags, own
    tags, own = one(raw, 0, True)
    if state["entry"] is None:
        raise ValueError("a GSF rip with no program")
    return Image(data, state["entry"], tags, [own] if own else [], state["libs"])


def standalone(img: Image, data: "bytes | bytearray | None" = None, *,
               tags: "list[tuple[str, str]] | None" = None) -> bytes:
    """``img`` (or ``data``, a changed copy of its bytes) as one GSF with the
    top file's tags but its libraries (``tags``: these instead)."""
    body = bytes(img.data if data is None else data)
    prog = struct.pack("<III", img.entry, img.base, len(body)) + body
    comp = zlib.compress(prog, 1)
    use = [(k, v) for k, v in (img.tags if tags is None else tags)
           if not k.lower().startswith("_lib")]
    text = "".join(f"{k}={v}\n" for k, v in use)
    return (b"PSF\x22" + struct.pack("<III", 0, len(comp), zlib.crc32(comp) & 0xFFFFFFFF)
            + comp + (b"[TAG]" + text.encode("utf-8") if text else b""))


# ── the engine and the song ────────────────────────────────────────────────────

@dataclass
class Song:
    addr: int                                  # the header's address
    tracks: "list[int]"                        # track addresses
    voicegroup: int
    priority: int
    reverb: int
    how: str = ""                              # how it was found


def header(img: Image, ptr: int) -> "Song | None":
    """The song header at ``ptr``, or None where none is (0 tracks, a pointer
    out of the image, a track that doesn't start with a command)."""
    o = img.off(ptr, 8)
    if o is None or ptr & 3:
        return None
    n, _blocks, prio, rev = img.data[o:o + 4]
    if not 1 <= n <= 16 or img.off(ptr, 8 + 4 * n) is None:
        return None
    vg = img.u32(o + 4)
    if vg & 3 or img.off(vg, 12) is None:
        return None
    tracks = [img.u32(o + 8 + 4 * i) for i in range(n)]
    for t in tracks:
        to = img.off(t)
        if to is None or img.data[to] < 0x80:
            return None
    if not any(voice(img, vg, i) is not None for i in range(128)):
        return None
    return Song(ptr, tracks, vg, prio, rev)


def find_table(img: Image) -> "int | None":
    """The image offset of the song table ``m4aSongNumStart`` reads, or None."""
    at = img.data.find(SELECT_SONG)
    while at >= 0:
        # (its ``ldr r1, [pc, #imm]`` — the code's 4th halfword — names the literal:
        # 40 bytes on from a 4-aligned start, 42 from one that isn't)
        ins = int.from_bytes(img.data[at + 6:at + 8], "little")
        lit = ((at + 6 + 4) & ~3) + 4 * (ins & 0xFF)
        if at % 2 == 0 and lit + 4 <= len(img.data):
            t = img.off(img.u32(lit), 8)
            if t is not None:
                return t
        at = img.data.find(SELECT_SONG, at + 1)
    return None


def songs(img: Image, table: int) -> "list[int]":
    """The song table's header addresses, in song number order (up to the
    first entry that isn't one: a header pointer out of the image)."""
    out = []
    o = table
    while o + 8 <= len(img.data) and len(out) < 4096:
        p = img.u32(o)
        if img.off(p, 4) is None:
            break
        out.append(p)
        o += 8
    return out


def all_headers(img: Image) -> "list[int]":
    """Every song header in the image (a scan; slow on a big ROM)."""
    out = []
    d = img.data
    for o in range(0, len(d) - 12, 4):
        if 1 <= d[o] <= 16 and d[o + 1] < 0x80:
            ptr = img.base + o
            if header(img, ptr) is not None:
                out.append(ptr)
    return out


def pick(img: Image) -> "Song | None":
    """The song the rip plays (``Song.how`` says how it was found), or None."""
    table = find_table(img)
    heads = songs(img, table) if table is not None else []
    if img.libs:
        for addr, body in img.own:
            if not 1 <= len(body) <= 4:
                continue
            v = int.from_bytes(body, "little")
            s = header(img, v) if len(body) == 4 else None
            if s is not None:
                s.how = "the header the rip names"
                return s
            if v < len(heads):
                s = header(img, heads[v])
                if s is not None:
                    s.how = f"song {v} of the song table"
                    return s
        return None
    found = all_headers(img)
    if len(found) == 1:
        s = header(img, found[0])
        s.how = "the image's one song"
        return s
    return None


# ── the tracks, played ─────────────────────────────────────────────────────────

@dataclass
class Note:
    track: int
    tick: int
    frame: int                                 # the video frame of its tick (0: the song's first)
    key: int                                   # the key it was written with
    shift: int                                 # KEYSH then
    velocity: int
    program: int
    length: "int | None" = None                # ticks it is held (its gate, or to its EOT)
    tie: bool = False
    entry: "int | None" = None                 # the image offset of the voice entry it plays
    etype: int = -1                            # … and that entry's type (-1: none: no sound)

    @property
    def midi(self) -> int:
        return max(0, min(127, self.key + self.shift))


@dataclass
class Event:
    track: int
    tick: int
    kind: int                                  # VOICE, VOL, PAN, BEND, BENDR, MOD, TEMPO, TUNE
    value: int


@dataclass
class Play:
    notes: "list[Note]" = field(default_factory=list)
    events: "list[Event]" = field(default_factory=list)
    tick_frames: "list[int]" = field(default_factory=list)      # tick → its frame
    vols: "dict[int, set[int]]" = field(default_factory=dict)  # track → its VOL arguments' offsets
    spans: "dict[int, set[int]]" = field(default_factory=dict)  # track → offsets of the bytes run
    group: int = 0                             # the song's voicegroup
    ended: bool = False                        # every track reached its end
    unsupported: str = ""                      # a command this reading can't follow


class _Track:
    __slots__ = ("i", "pc", "wait", "running", "stack", "rep", "key", "vel", "shift",
                 "program", "alive", "ties")

    def __init__(self, i: int, pc: int):
        self.i, self.pc, self.wait, self.running = i, pc, 0, 0
        self.stack: "list[int]" = []
        self.rep = 0
        self.key, self.vel, self.shift, self.program = 0, 0, 0, 0     # (the engine clears them)
        self.alive = True
        self.ties: "list[Note]" = []


def played(img: Image, group: int, program: int, key: int) -> "tuple[int | None, int]":
    """``(image offset, type)`` of the voice entry a note of ``key`` plays
    with ``program`` — a drum kit's or keysplit's own entry for the key — or
    ``(None, -1)`` where the engine plays nothing (no voice there, a kit in a
    kit)."""
    v = voice(img, group, program)
    if v is None:
        return None, -1
    at = img.off(group + 12 * program)
    if v.kind in (KEYSPLIT, DRUMS):
        idx = key if v.kind == DRUMS else img.data[img.off(v.keysplit) + key]
        sub = voice(img, v.ptr, idx)
        if sub is None or sub.type & (KEYSPLIT | DRUMS):
            return None, -1
        return img.off(v.ptr + 12 * idx), sub.type
    return at, v.type


def play(img: Image, song: Song, frames: int, *, max_ticks: int = 2_000_000) -> Play:
    """The song's tracks run for ``frames`` video frames (its first tick in
    frame 0)."""
    d = img.data
    out = Play(group=song.voicegroup)
    tracks = []
    for i, t in enumerate(song.tracks):
        o = img.off(t)
        tracks.append(_Track(i, o))
        out.vols[i], out.spans[i] = set(), set()
    tempo_i, tempo_c = TICK_DIV, 0
    tick = 0
    entries: "dict[tuple[int, int], tuple[int | None, int]]" = {}

    def byte(tr: _Track) -> int:
        if tr.pc is None or tr.pc >= len(d):
            raise IndexError
        v = d[tr.pc]
        out.spans[tr.i].add(tr.pc)
        tr.pc += 1
        return v

    def peek(tr: _Track) -> int:
        return d[tr.pc] if tr.pc is not None and tr.pc < len(d) else 0xFF

    def ptr(tr: _Track) -> "int | None":
        b = bytes(byte(tr) for _ in range(4))
        return img.off(int.from_bytes(b, "little"))

    def step(tr: _Track, f: int) -> None:
        nonlocal tempo_i
        guard = 0
        while tr.alive and tr.wait == 0:
            guard += 1
            if guard > 100_000:                     # (a loop of no waits: the engine would hang too)
                tr.alive = False
                out.unsupported = out.unsupported or "a loop without waits"
                return
            c = peek(tr)
            if c < 0x80:
                c = tr.running
                if c < 0xBD:                        # (no running status yet)
                    tr.alive = False
                    return
            else:
                byte(tr)
                if c >= 0xBD:
                    tr.running = c
            if c >= TIE:
                gate = CLOCKS[c - TIE]
                if peek(tr) < 0x80:
                    tr.key = byte(tr)
                    if peek(tr) < 0x80:
                        tr.vel = byte(tr)
                        if peek(tr) < 0x80:
                            gate += byte(tr)
                n = Note(tr.i, tick, f, tr.key, tr.shift, tr.vel, tr.program)
                got = entries.get((tr.program, tr.key))
                if got is None:
                    got = entries[(tr.program, tr.key)] = played(img, song.voicegroup, tr.program,
                                                                 tr.key)
                n.entry, n.etype = got
                if c == TIE:
                    n.tie = True
                    tr.ties.append(n)
                else:
                    n.length = gate
                out.notes.append(n)
            elif c <= 0xB0:
                tr.wait = CLOCKS[c - 0x80]
            elif c in _ENDS:
                tr.alive = False
            elif c == GOTO:
                tr.pc = ptr(tr)
            elif c == PATT:
                to = ptr(tr)
                if len(tr.stack) < 3:
                    tr.stack.append(tr.pc)
                    tr.pc = to
                else:                               # (a fourth level: the engine ends the track)
                    tr.alive = False
            elif c == PEND:
                if tr.stack:
                    tr.pc = tr.stack.pop()
            elif c == REPT:
                count = byte(tr)
                to = ptr(tr)
                if count == 0:
                    tr.pc = to
                else:
                    tr.rep += 1
                    if tr.rep < count:
                        tr.pc = to
                    else:
                        tr.rep = 0
            elif c == MEMACC:
                out.unsupported = "MEMACC"          # (it may branch on memory the game writes)
                tr.alive = False
            elif c == EOT:
                key = tr.key
                if peek(tr) < 0x80:
                    key = tr.key = byte(tr)
                for n in reversed(tr.ties):         # (the newest note held at the key: the
                    if n.key == key:                #  engine's channel list, newest first)
                        n.length = tick - n.tick
                        tr.ties.remove(n)
                        break
            elif c == XCMD:
                sub = byte(tr)
                if sub in (0x00, 0x03):             # (the engine's table: these end the track)
                    tr.alive = False
                elif sub == 0x0C:                   # (a wait of its u16 ticks, the engine
                    n = byte(tr) | byte(tr) << 8    #  running it again a tick at a time)
                    tr.wait = n
                elif sub > 0x0D:
                    out.unsupported = f"XCMD {sub:#04x}"
                    tr.alive = False
                else:
                    for _ in range({0x01: 4, 0x0D: 4}.get(sub, 1)):
                        byte(tr)
            elif c == PORT:
                byte(tr)
                byte(tr)
            elif c in _ONE_ARG:
                at = tr.pc
                v = byte(tr)
                if c == VOL:
                    out.vols[tr.i].add(at)
                elif c == VOICE:
                    tr.program = v
                elif c == KEYSH:
                    tr.shift = v - 256 if v >= 128 else v
                elif c == TEMPO:
                    tempo_i = 2 * v
                if c in (VOICE, VOL, PAN, BEND, BENDR, MOD, TEMPO, TUNE):
                    out.events.append(Event(tr.i, tick, c, v))
            else:                                   # (0xB6… are FINE; nothing else is left)
                tr.alive = False
        if tr.alive:
            tr.wait -= 1

    try:
        for f in range(frames):
            tempo_c += tempo_i
            while tempo_c >= TICK_DIV:
                for tr in tracks:
                    if tr.alive:
                        step(tr, f)
                out.tick_frames.append(f)
                tick += 1
                tempo_c -= TICK_DIV
                if not any(tr.alive for tr in tracks):
                    out.ended = True
                    break
                if tick >= max_ticks:
                    break
            if out.ended or tick >= max_ticks:
                break
    except IndexError:
        out.unsupported = out.unsupported or "a track runs off the image"
    for tr in tracks:
        for n in tr.ties:                           # (held to the end)
            n.length = tick - n.tick
    return out


def frame_of_tick(p: Play, tick: int) -> float:
    """The video frame of ``tick`` (past the last one played: at the last
    tempo's pace)."""
    tf = p.tick_frames
    if not tf:
        return 0.0
    if tick < len(tf):
        return float(tf[tick])
    if len(tf) > 1:
        rate = (tf[-1] - tf[0]) / max(1, len(tf) - 1)
        return tf[-1] + (tick - len(tf) + 1) * rate
    return float(tf[-1])


def is_psg(etype: int) -> bool:
    return etype >= 0 and not etype & (KEYSPLIT | DRUMS) and 1 <= etype & 0x07 <= 4


def voices(play_: Play) -> "list[list[int]]":
    """The song's voices: its tracks, each alone — but tracks that play the
    same PSG channel (square 1, square 2, wave or noise) are one voice: the
    channel plays one note at a time, the later note cutting the earlier
    one by priority, so what each sounds like there depends on the others.
    Tracks that play no note are left out.  In track order."""
    parent: "dict[int, int]" = {}

    def find(t: int) -> int:
        while parent.setdefault(t, t) != t:
            t = parent[t]
        return t
    by_chan: "dict[int, int]" = {}
    for n in play_.notes:
        find(n.track)
        if is_psg(n.etype):
            ch = n.etype & 0x07
            if ch in by_chan:
                parent[find(n.track)] = find(by_chan[ch])
            else:
                by_chan[ch] = n.track
    groups: "dict[int, list[int]]" = {}
    for t in sorted(parent):
        groups.setdefault(find(t), []).append(t)
    return sorted(groups.values())


def psg_channels(play_: Play, tracks: "list[int]") -> "list[int]":
    """The PSG channels (1 … 4) the tracks play."""
    return sorted({n.etype & 0x07 for n in play_.notes if n.track in tracks and is_psg(n.etype)})


def ds_tracks(play_: Play) -> "set[int]":
    """The tracks that play a DirectSound note (a sample)."""
    return {n.track for n in play_.notes if n.etype >= 0 and not is_psg(n.etype)}


def mute(img: Image, play_: Play, keep: "set[int]", masks: "list[int] | None") -> "bytearray | None":
    """A copy of the image's bytes in which only the tracks ``keep`` (one of
    ``voices``, or none) sound.

    Every other track that plays a DirectSound note has its ``VOL``
    arguments 0: its notes take the channels they took and add nothing (the
    mixer adds each channel's sample × its volume).  A PSG channel (square,
    wave, noise) the kept tracks don't play is switched off the outputs
    instead (its ``panMask`` 0, ``masks``: ``pan_masks``) — a PSG note at
    volume 0 is not silent (the engine turns the channel on and off: the
    output steps; measured, thumps 91 % under 100 Hz) — and its tracks keep
    their volume, so the engine runs them as in the song.  None where a
    ``VOL`` the kept tracks run is one a muted track runs too (a pattern
    they share), or a PSG channel is to be switched off and ``masks`` is
    None."""
    keep = set(keep)
    mine = set().union(*(play_.vols.get(t, set()) for t in keep)) if keep else set()
    data = bytearray(img.data)
    for t in ds_tracks(play_) - keep:
        offs = play_.vols.get(t, set())
        if offs & mine:
            return None
        for o in offs:
            data[o] = 0
    off = [ch for ch in range(1, 5) if ch not in psg_channels(play_, sorted(keep))]
    if any(is_psg(n.etype) for n in play_.notes) and off:
        if masks is None:
            return None
        for ch in off:
            data[masks[ch - 1]] = 0
    return data


# The engine's set-up of its four PSG channels (``MPlayExtender``): each
# ``movs rN, #mask; strb rN, [..]`` — the channel's ``panMask``, the bits of
# the GBA's PSG output switch (SOUNDCNT_L 8-15) it may set: 0x11 square 1,
# 0x22 square 2, 0x44 wave, 0x88 noise.  A mask of 0 keeps the channel off
# both outputs while the engine plays it as before.
_PAN_MASKS = re.compile(rb"\x11([\x20-\x27]).{0,40}?\x22([\x20-\x27]).{0,40}?"
                        rb"\x44([\x20-\x27]).{0,40}?\x88([\x20-\x27])", re.S)


def pan_masks(img: Image) -> "list[int] | None":
    """The image offsets of the four PSG channels' pan masks (square 1,
    square 2, wave, noise) in the engine's set-up code, or None where it
    isn't found exactly once (each a ``movs`` its ``strb`` follows)."""
    found = []
    d = img.data
    starts = [m.start() for m in re.finditer(rb"(?=\x11[\x20-\x27])", d)]
    for at0 in starts:
        if at0 % 2:
            continue                                    # (an instruction is 2-aligned)
        m = _PAN_MASKS.match(d, at0)
        if m is None:
            continue
        offs = []
        for g, mask in zip(range(1, 5), (0x11, 0x22, 0x44, 0x88)):
            at = m.start(g) - 1                         # (the immediate)
            if at % 2:
                break                                   # (an instruction is 2-aligned)
            rd = img.data[at + 1] & 7
            nxt = img.data[at + 2:at + 4]
            if len(nxt) < 2 or not 0x70 <= nxt[1] <= 0x77 or nxt[0] & 7 != rd:
                break
            offs.append(at)
        if len(offs) == 4:
            found.append(offs)
    return found[0] if len(found) == 1 else None


# ── the instruments ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Voice:
    type: int
    key: int
    length: int
    pan_sweep: int
    ptr: int
    attack: int
    decay: int
    sustain: int
    release: int
    keysplit: int = 0                          # (a keysplit's table)

    @property
    def kind(self) -> int:
        return self.type & 0x07 if not self.type & (KEYSPLIT | DRUMS) else self.type & (KEYSPLIT | DRUMS)

    @property
    def psg(self) -> bool:
        return not self.type & (KEYSPLIT | DRUMS) and 1 <= self.type & 0x07 <= 4


def voice(img: Image, group: int, i: int) -> "Voice | None":
    o = img.off(group + 12 * i, 12)
    if o is None:
        return None
    b = img.data[o:o + 12]
    v = Voice(b[0], b[1], b[2], b[3], struct.unpack_from("<I", b, 4)[0],
              b[8], b[9], b[10], b[11], struct.unpack_from("<I", b, 8)[0])
    t = v.type
    if t & (KEYSPLIT | DRUMS):
        if t not in (KEYSPLIT, DRUMS) or img.off(v.ptr, 12) is None:
            return None
        if t == KEYSPLIT and img.off(v.keysplit, 128) is None:
            return None
        return v
    if t & ~0x0F or t & 0x07 > 4:
        return None                             # (0x10: a sample played backwards — not read here)
    if t & 0x07 == DS and img.off(v.ptr, 16) is None:
        return None
    if t & 0x07 == WAVE and img.off(v.ptr, 16) is None:
        return None
    return v


@dataclass(frozen=True)
class Sample:
    addr: int
    freq: int                                  # rate × 1024 at key 60
    loop: "int | None"                         # loop start (frames), None: no loop
    pcm: bytes                                 # signed 8-bit

    @property
    def rate(self) -> float:
        return self.freq / 1024.0


def sample(img: Image, ptr: int) -> "Sample | None":
    """The DirectSound sample at ``ptr``: plain signed 8-bit PCM only (a
    compressed one is None)."""
    o = img.off(ptr, 16)
    if o is None:
        return None
    typ, status = struct.unpack_from("<HH", img.data, o)
    freq, loop, size = struct.unpack_from("<III", img.data, o + 4)
    if typ != 0 or not 0 < size <= 0x400000 or not 1024 <= freq <= 1024 * 96000:
        return None
    if img.off(ptr + 16, size) is None:
        return None
    looped = bool(status & 0xC000) and loop < size
    return Sample(ptr, freq, loop if looped else None, bytes(img.data[o + 16:o + 16 + size]))


@dataclass
class Zone:
    """A key range of an instrument: a DirectSound sample played over
    ``lo…hi`` with ``root`` its natural pitch (``sample``), or a PSG voice
    (``psg``: recorded)."""
    lo: int
    hi: int
    root: int
    sample: "Sample | None" = None
    psg: "Voice | None" = None
    fixed: bool = False                        # (a sample the mixer plays at its own rate)


def instrument(img: Image, group: int, program: int) -> "list[Zone] | None":
    """Program ``program`` of the voicegroup ``group`` as zones over the
    keys: a DirectSound voice one zone (root 60: its rate is key 60's), a
    keysplit a zone per range of keys, a drum kit a zone per key (played at
    the pitch of its own entry's key), a PSG voice one zone to record.  None
    where the entry is no voice; a part that can't be read (a compressed
    sample, a nested kit) is left out."""
    v = voice(img, group, program)
    if v is None:
        return None
    if v.kind == KEYSPLIT:
        table = img.off(v.keysplit, 128)
        out, start, prev = [], 0, None
        for k in range(129):
            idx = img.data[table + k] if k < 128 else None
            if idx != prev:
                if prev is not None:
                    sub = voice(img, v.ptr, prev)
                    out += _zones_of(img, sub, start, k - 1, None)
                start, prev = k, idx
        return out
    if v.kind == DRUMS:
        out = []
        for k in range(128):
            sub = voice(img, v.ptr, k)
            if sub is not None:
                out += _zones_of(img, sub, k, k, sub.key)
        return out
    return _zones_of(img, v, 0, 127, None)


def _zones_of(img: Image, v: "Voice | None", lo: int, hi: int, at_key: "int | None") -> "list[Zone]":
    if v is None or v.type & (KEYSPLIT | DRUMS):
        return []
    if v.psg:                                  # (a drum sounds its entry's key)
        root = 60 if at_key is None else lo - (at_key - 60)
        return [Zone(lo, hi, root, psg=v)] if 0 <= root <= 127 else []
    s = sample(img, v.ptr)
    if s is None:
        return []
    fixed = bool(v.type & FIXED)
    if at_key is None:
        root = 60
    elif fixed:
        root = lo                              # (played at its own rate whatever the key)
    else:
        root = lo - (at_key - 60)              # (the key sounds as its entry's key)
    if not 0 <= root <= 127:
        return []
    return [Zone(lo, hi, root, sample=s, fixed=fixed)]


def pcm16(s: Sample) -> bytes:
    """The sample as 16-bit little-endian PCM."""
    return b"".join(struct.pack("<h", (b - 256 if b >= 128 else b) * 256) for b in s.pcm)


# ── the PSG voices, made ───────────────────────────────────────────────────────

PSG_RATE = 28160                       # 64 samples a cycle of 440 Hz
_PSG_LEVEL = 12000
_DUTY = (0.125, 0.25, 0.5, 0.75)


@dataclass(frozen=True)
class Made:
    """A PSG voice as a sample: 16-bit PCM at ``rate`` that sounds key
    ``root``, looped from ``loop`` to its end."""
    pcm: bytes
    rate: int
    root: int
    loop: int = 0


def psg_wave(img: Image, v: Voice) -> "Made | None":
    """The PSG voice ``v`` as a looped sample: a square wave of its duty
    (12.5 / 25 / 50 / 75 %), the wave voice's 32 four-bit steps (it sounds
    an octave under its key: measured, Nights 110.0 Hz for A3 — a square
    sounds its key, 220.0 Hz for A3), a second of the noise voice's shift
    register (15 or 7 bits) — its pitch against the key is not the chip's.
    None for a wave voice whose table isn't in the image."""
    k = v.type & 0x07
    out = []
    if k in (SQ1, SQ2):
        high = round(64 * _DUTY[v.ptr & 3])
        cyc = [_PSG_LEVEL if i < high else -_PSG_LEVEL for i in range(64)]
        out = cyc * 16
        root = 69
    elif k == WAVE:
        o = img.off(v.ptr, 16)
        if o is None:
            return None
        steps = []
        for b in img.data[o:o + 16]:
            steps += [b >> 4, b & 15]
        cyc = [round((s - 7.5) * 2 * _PSG_LEVEL / 15) for s in steps for _ in (0, 1)]
        out = cyc * 16
        root = 81
    elif k == NOISE:
        width = 7 if v.ptr & 1 else 15
        reg, bits = (1 << width) - 1, []
        for _ in range(PSG_RATE):
            bit = (reg ^ (reg >> 1)) & 1
            reg = (reg >> 1) | (bit << (width - 1))
            bits.append(_PSG_LEVEL if reg & 1 else -_PSG_LEVEL)
        out = bits
        root = 60
    else:
        return None
    return Made(struct.pack(f"<{len(out)}h", *out), PSG_RATE, root, 0)
