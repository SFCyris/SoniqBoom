# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VGM / VGZ register log (Mega Drive, Master System, BBC Micro, arcade …)
for a Logic Pro project: its chips, its writes, the notes they play.

A VGM file is a header — version, the chips it uses (a clock per chip
type: bit 30 for a second chip of the type), the data's start, a loop
point — and a stream of commands: a chip's register write (``50 dd``
SN76489, ``52 aa dd`` / ``53 aa dd`` YM2612 ports 0 / 1, ``54`` YM2151 …,
``A0 aa dd`` AY-3-8910, ``B3`` Game Boy, ``B4`` NES …), waits in samples of
44.1 kHz (``61 nn nn``, ``62``, ``63``, ``7n``), PCM data blocks (``67``),
the YM2612's DAC fed from them (``8n``: a byte, then n samples' wait;
``E0``: where in the data the next one is read) or by a DAC stream
(``90``–``95``), and the end (``66``).  A VGZ is the same, gzipped.

**Notes** (``notes``) are read by the S98 readers (``core/daw/s98``): the
chips both formats have — SN76489, YM2413, YM2612, YM2151, YM2203, YM2608,
YM3526 / YM3812 / Y8950 (the FM part), YMF262, AY-3-8910 — are the same
chips written the same way, so each chip of the file drives an ``s98._Chip``
of its kind, its writes in order, a "sync" ending wherever the time moves
on.  What VGM has beyond S98: the YM2612's DAC — a note where the stream of
PCM bytes is moved to a sample (``E0``) or a DAC stream starts (``93`` /
``95``), the sample its instrument ("PCM sample 01" by where it starts in
the data); FM channel 6 plays no note while the DAC has it (register 2B).
Every other chip (``CHIPS`` without an S98 kind) is named but not read.

**libgme's voices.**  libgme plays the VGMs whose chips are the SN76489 and
the YM2612 (``gme_render.vgm_needs_other_engine``), with the voices "FM 1"
… "FM 6", "PCM", "PSG" (all four SN76489 channels in one voice) — or, with
no YM2612, "Square 1" … "Square 3", "Noise".  ``gme_channels`` maps each
voice to the chip channels it holds; ``notes`` reads every channel alone
and merges the channels of a voice (a note-off where none of them sounds).

Stdlib only; pure.
"""
from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass, field

from soniqboom.core.daw import s98, timeline

RATE = 44100                    # a VGM's samples a second
_MAX_INFLATED = 64 << 20        # (a VGZ inflated past this isn't read)

# header offset → (chip, S98 device kind or None: named, not read)
CHIPS: "dict[int, tuple[str, int | None]]" = {
    0x0C: ("SN76489", s98.DCSG), 0x10: ("YM2413", s98.OPLL), 0x2C: ("YM2612", s98.OPN2),
    0x30: ("YM2151", s98.OPM), 0x38: ("SegaPCM", None), 0x40: ("RF5C68", None),
    0x44: ("YM2203", s98.OPN), 0x48: ("YM2608", s98.OPNA), 0x4C: ("YM2610", None),
    0x50: ("YM3812", s98.OPL2), 0x54: ("YM3526", s98.OPL), 0x58: ("Y8950", s98.OPL),
    0x5C: ("YMF262", s98.OPL3), 0x60: ("YMF278B", None), 0x64: ("YMF271", None),
    0x68: ("YMZ280B", None), 0x6C: ("RF5C164", None), 0x70: ("PWM", None),
    0x74: ("AY-3-8910", s98.PSG_AY), 0x80: ("Game Boy DMG", None), 0x84: ("NES APU", None),
    0x88: ("MultiPCM", None), 0x8C: ("uPD7759", None), 0x90: ("OKIM6258", None),
    0x98: ("OKIM6295", None), 0x9C: ("K051649", None), 0xA0: ("K054539", None),
    0xA4: ("HuC6280", None), 0xA8: ("C140", None), 0xAC: ("K053260", None),
    0xB0: ("Pokey", None), 0xB4: ("QSound", None), 0xB8: ("SCSP", None),
    0xC0: ("WonderSwan", None), 0xC4: ("VSU", None), 0xC8: ("SAA1099", None),
    0xCC: ("ES5503", None), 0xD0: ("ES5506", None), 0xD8: ("X1-010", None),
    0xDC: ("C352", None), 0xE0: ("GA20", None)}
_BY_NAME = {name: off for off, (name, _k) in CHIPS.items()}

# a ``Bx aa dd`` / ``Cx`` / ``Dx`` command's chip (the write's ``aa`` bit 7: the second one)
_B_CHIPS = {0xB0: "RF5C68", 0xB1: "RF5C164", 0xB2: "PWM", 0xB3: "Game Boy DMG", 0xB4: "NES APU",
            0xB5: "MultiPCM", 0xB6: "uPD7759", 0xB7: "OKIM6258", 0xB8: "OKIM6295",
            0xB9: "HuC6280", 0xBA: "K053260", 0xBB: "Pokey", 0xBC: "WonderSwan",
            0xBD: "SAA1099", 0xBE: "ES5506", 0xBF: "GA20"}
# ``5n aa dd`` (``An``: the second chip) — (chip, port)
_FM_CMDS = {0x51: ("YM2413", 0), 0x52: ("YM2612", 0), 0x53: ("YM2612", 1), 0x54: ("YM2151", 0),
            0x55: ("YM2203", 0), 0x56: ("YM2608", 0), 0x57: ("YM2608", 1), 0x58: ("YM2610", 0),
            0x59: ("YM2610", 1), 0x5A: ("YM3812", 0), 0x5B: ("YM3526", 0), 0x5C: ("Y8950", 0),
            0x5D: ("YMZ280B", 0), 0x5E: ("YMF262", 0), 0x5F: ("YMF262", 1)}
# operand bytes after the command byte (``_size``)
_STREAM = {0x90: 4, 0x91: 4, 0x92: 5, 0x93: 10, 0x94: 1, 0x95: 4}

DAC = "dac"                     # (a ``Write``'s chip for a DAC sample's start / stop)


@dataclass(frozen=True)
class Chip:
    name: str                   # "YM2612"
    clock: int
    second: bool = False        # (the file's second chip of the type)
    kind: "int | None" = None   # its S98 device kind: None — not read here

    @property
    def label(self) -> str:
        return self.name + (" #2" if self.second else "")


@dataclass
class Vgm:
    raw: bytes                  # the file, inflated
    version: int
    total: int                  # samples, one pass
    data: int                   # offset of the first command
    loop: int                   # offset the data loops to (0: none)
    loop_samples: int
    chips: "list[Chip]"
    pcm: bytes = b""            # the YM2612's PCM data (data blocks of type 0, in order)
    blocks: "list[int]" = field(default_factory=list)   # (each such block's start in ``pcm``)
    #: the SN76489's noise: (feedback pattern, shift register width) — the
    #: header's (1.10+), else the Sega PSG's, as libgme takes them
    noise: "tuple[int, int]" = (0x0009, 16)

    def chip(self, name: str, second: bool = False) -> "Chip | None":
        return next((c for c in self.chips if c.name == name and c.second == second), None)


def inflate(blob: bytes) -> bytes:
    """A VGZ's VGM (a VGM as it is).  ValueError for a damaged one."""
    if blob[:2] != b"\x1f\x8b":
        return blob
    try:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = d.decompress(blob, _MAX_INFLATED)
    except zlib.error as e:
        raise ValueError(f"a damaged VGZ ({e})") from None
    if d.unconsumed_tail:
        raise ValueError("a VGZ too large to read")
    return out


def read(blob: bytes) -> Vgm:
    """The file's header, chips and PCM data.  ValueError for a file that
    isn't a VGM."""
    raw = inflate(blob)
    if len(raw) < 0x40 or raw[:4] != b"Vgm ":
        raise ValueError("not a VGM file")
    u32 = lambda o: struct.unpack_from("<I", raw, o)[0] if o + 4 <= len(raw) else 0   # noqa: E731
    version = u32(0x08)
    data = 0x40
    if version >= 0x150 and u32(0x34):
        data = 0x34 + u32(0x34)
    if not 0x40 <= data <= len(raw):
        raise ValueError("a VGM whose data starts outside it")
    chips: "list[Chip]" = []
    for off, (name, kind) in CHIPS.items():
        if off + 4 > data:
            continue
        clock = u32(off)
        if off in (0x2C, 0x30) and version < 0x110:
            clock = u32(0x10)               # (1.01 and before: the YM2413's field for all three FM chips)
        if not clock & 0x3FFFFFFF:
            continue
        chips.append(Chip(name, clock & 0x3FFFFFFF, False, kind))
        if clock & 0x40000000:
            chips.append(Chip(name, clock & 0x3FFFFFFF, True, kind))
    loop = 0x1C + u32(0x1C) if u32(0x1C) else 0
    v = Vgm(raw, version, u32(0x18), data, loop if data <= loop < len(raw) else 0, u32(0x20), chips)
    if version >= 0x110 and 0x2B < data:
        fb, width = struct.unpack_from("<HB", raw, 0x28)
        v.noise = (fb or 0x0009, width or 16)
    _blocks(v)
    return v


def _size(raw: bytes, i: int) -> int:
    """Bytes of the command at ``i`` (0: an unknown one — the data's end)."""
    c = raw[i]
    if c == 0x67:
        if i + 7 > len(raw):
            return 0
        return 7 + (struct.unpack_from("<I", raw, i + 3)[0] & 0x7FFFFFFF)
    if 0x70 <= c <= 0x8F or c in (0x62, 0x63, 0x66):
        return 1
    if c == 0x61:
        return 3
    if c == 0x68:
        return 12
    if c in _STREAM:
        return 1 + _STREAM[c]
    if 0x30 <= c <= 0x3F or c == 0x4F or c == 0x50:
        return 2
    if 0x40 <= c <= 0x5F or 0xA0 <= c <= 0xBF:
        return 3
    if 0xC0 <= c <= 0xDF:
        return 4
    if 0xE0 <= c <= 0xFF:
        return 5
    return 0


def _blocks(v: Vgm) -> None:
    raw, i, out = v.raw, v.data, bytearray()
    while i < len(raw):
        c = raw[i]
        n = _size(raw, i)
        if not n or c == 0x66:
            break
        if c == 0x67 and raw[i + 2] == 0x00:
            v.blocks.append(len(out))
            out += raw[i + 7:i + n]
        i += n
    v.pcm = bytes(out)


@dataclass(frozen=True)
class Write:
    sample: int                 # when (44.1 kHz samples from the start; loops add on)
    chip: str                   # ``Chip.name`` — or ``DAC``
    second: bool
    port: int
    reg: int
    val: int
    at: int = -1                # offset of the value byte in ``Vgm.raw`` (-1: none to rewrite)


def writes(v: Vgm, *, until: "int | None" = None, dac_bytes: bool = False,
           streams: bool = True):
    """Every register write in play order, as ``Write``s — through the loop
    again and again until ``until`` samples (None: one pass).  A DAC
    sample's start is ``Write(chip=DAC, reg=1, val=its instrument id)``, a
    stream's stop ``reg=0`` (``streams``: also a DAC stream's — libgme
    0.6.5 and 0.6.6 play none, measured); the DAC's bytes themselves (``8n``) only
    with ``dac_bytes``."""
    raw = v.raw
    end = len(raw)
    i, t = v.data, 0
    fed: "dict[int, bool]" = {}                          # stream → it feeds the YM2612's DAC
    looped = -1                                          # (the time the last pass began at)
    while True:
        if i >= end:
            break
        c = raw[i]
        n = _size(raw, i)
        if not n or i + n > end:
            break
        if c == 0x66:
            if until is None or not v.loop or v.loop >= i or t >= until or t == looped:
                break                                    # (a loop that adds no time: once)
            looped = t
            i = v.loop
            continue
        if until is not None and t >= until:
            break
        if c == 0x61:
            t += raw[i + 1] | raw[i + 2] << 8
        elif c == 0x62:
            t += 735
        elif c == 0x63:
            t += 882
        elif 0x70 <= c <= 0x7F:
            t += (c & 15) + 1
        elif 0x80 <= c <= 0x8F:
            if dac_bytes:
                yield Write(t, "YM2612", False, 0, 0x2A, 0)
            t += c & 15
        elif c == 0x50 or c == 0x30:
            yield Write(t, "SN76489", c == 0x30, 0, 0, raw[i + 1], i + 1)
        elif c == 0x4F or c == 0x3F:
            yield Write(t, "SN76489", c == 0x3F, 0, 1, raw[i + 1], i + 1)
        elif c in _FM_CMDS or (c - 0x50) in _FM_CMDS and 0xA1 <= c <= 0xAF:
            chip, port = _FM_CMDS[c if c < 0xA0 else c - 0x50]
            yield Write(t, chip, c >= 0xA0, port, raw[i + 1], raw[i + 2], i + 2)
        elif c == 0xA0:
            yield Write(t, "AY-3-8910", bool(raw[i + 1] & 0x80), 0, raw[i + 1] & 0x7F, raw[i + 2], i + 2)
        elif c in _B_CHIPS:
            yield Write(t, _B_CHIPS[c], bool(raw[i + 1] & 0x80), 0, raw[i + 1] & 0x7F, raw[i + 2], i + 2)
        elif c == 0xD2:
            yield Write(t, "K051649", bool(raw[i + 1] & 0x80), raw[i + 1] & 0x7F, raw[i + 2],
                        raw[i + 3], i + 3)
        elif c == 0xE0:
            at = struct.unpack_from("<I", raw, i + 1)[0]
            yield Write(t, DAC, False, 0, 1, _pcm_id(v, at))
        elif c == 0x90:
            # (stream ss → chip type tt, port pp, register cc: a YM2612's 2A is its DAC)
            fed[raw[i + 1]] = streams and (raw[i + 2] & 0x7F) == 0x02 and raw[i + 4] == 0x2A
        elif c == 0x93 and fed.get(raw[i + 1]):
            at = struct.unpack_from("<I", raw, i + 2)[0]
            if at != 0xFFFFFFFF:
                yield Write(t, DAC, False, 0, 1, _pcm_id(v, at))
        elif c == 0x95 and fed.get(raw[i + 1]):
            b = raw[i + 2] | raw[i + 3] << 8
            yield Write(t, DAC, False, 0, 1, (1 << 31) | b)
        elif c == 0x94 and fed.get(raw[i + 1], streams and raw[i + 1] == 0xFF):
            yield Write(t, DAC, False, 0, 0, 0)
        i += n


def _pcm_id(v: Vgm, at: int) -> int:
    """A DAC sample's instrument id: where it starts in the PCM data."""
    return at & 0x7FFFFFFF


def length(v: Vgm) -> int:
    """Samples of one pass (the header's, else the waits up to the end)."""
    if v.total:
        return v.total
    last = 0
    for w in writes(v):
        last = w.sample
    return last


# ── voices ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Channel:
    chip: int                   # index into ``Vgm.chips``
    kind: str                   # s98's: "fm", "ssg", "tone", "noise", "dac", "rhythm", "adpcm"
    index: int
    name: str                   # "YM2612 FM 1", "SN76489 Tone 2"


def channels(v: Vgm) -> "list[Channel]":
    """Every channel of every chip the notes are read of (an S98 kind)."""
    out: "list[Channel]" = []
    for i, c in enumerate(v.chips):
        if c.kind is None:
            continue
        for k, x, n in s98._chip_voices(c.kind):
            out.append(Channel(i, k, x, f"{c.label} {n}"))
    return out


def gme_channels(v: Vgm, names: "list[str]") -> "list[list[Channel]] | None":
    """libgme's voices (``names``, as ``gme_voices.voice_names`` gives them)
    as the chip channels each holds — None where they aren't the voices
    libgme gives a VGM of the SN76489 and YM2612."""
    ch = channels(v)

    def find(chip: str, kind: str, index: int) -> "list[Channel]":
        c = v.chip(chip)
        if c is None:
            return []
        i = v.chips.index(c)
        return [x for x in ch if x.chip == i and x.kind == kind and x.index == index]
    if names == ["FM 1", "FM 2", "FM 3", "FM 4", "FM 5", "FM 6", "PCM", "PSG"]:
        return ([find("YM2612", "fm", c) for c in range(6)] + [find("YM2612", "dac", 0)]
                + [find("SN76489", "tone", 0) + find("SN76489", "tone", 1)
                   + find("SN76489", "tone", 2) + find("SN76489", "noise", 3)])
    if names == ["Square 1", "Square 2", "Square 3", "Noise"]:
        return [find("SN76489", "tone", c) for c in range(3)] + [find("SN76489", "noise", 3)]
    return None


def gme_speed(v: Vgm) -> float:
    """libgme's 44.1 kHz frames per VGM sample (``notes``' ``speed``): it
    doesn't play a VGM at exactly its own rate.  With a YM2612 its time base
    is the FM resampler's, 4098 / 4096 (``fm_time_factor = 2 + 4096``); a
    PSG-only file's is the PSG clock's rounded twice (``blip_time_factor``,
    12 bits, and ``Blip_Buffer``'s clock factor, 16 bits).  Measured on
    libgme 0.6.5 and 0.6.6: a note 30 s in lands +651 samples late (FM, any clock),
    −655 (PSG 3.58 MHz), +851 (4 MHz) — what this gives to ±0.3 ms
    (``tests/test_vgm_notes.py``)."""
    if v.chip("YM2612") is not None:
        return 4098 / 4096
    sn = v.chip("SN76489")
    if sn is None or sn.clock <= 0:
        return 1.0
    btf = math.floor((1 << 12) / RATE * sn.clock + 0.5)
    fac = math.floor(RATE / sn.clock * 65536 + 0.5)
    return btf / 4096 * fac / 65536


# ── notes ───────────────────────────────────────────────────────────────────

def _device(v: Vgm, c: Chip) -> s98.Device:
    clock = c.clock
    if c.kind == s98.PSG_AY:
        # (s98's PSG reader halves the clock — libvgm plays an S98 PSG so —
        # a VGM's sounds at the clock stated, or half with the YM2149's divider)
        clock *= 2
        if len(v.raw) > 0x79 and v.data > 0x79 and v.raw[0x79] & 0x10:
            clock //= 2
    return s98.Device(c.kind, clock)


_SOUNDS = {"tone": "Tone", "noise": "Noise", "periodic noise": "Periodic noise",
           "tone+noise": "Tone and noise", "envelope": "Envelope"}


def notes(v: Vgm, voices: "list[list[Channel]]", *, rate: int, frames: int, lead: int = 0,
          speed: float = 1.0, streams: bool = True,
          patches: "dict[int, s98.FmPatch] | None" = None, merge: int = 0,
          ) -> "tuple[timeline.Notes, list[str], dict[int, int]]":
    """The notes of ``voices`` (each a list of chip channels heard as one —
    a voice's own notes; frames at ``rate`` of a render that plays the
    file's sample s at its 44.1 kHz frame ``s · speed − lead``:
    ``gme_speed``), the instruments' names (a note's ``inst``
    indexes them; its ``vol`` is the velocity, 1 … 127), and the DAC
    samples' instruments (``inst`` → its id, ``writes``' ``val``).
    ``streams``: a DAC stream's starts are notes (``writes``).
    ``patches``: filled with the FM instruments (``inst`` → ``s98.FmPatch``)
    for ``fm_sampling``.  ``merge``: the writes up to this many samples
    after the first of a moment are of that moment (an S98 log's "sync") —
    a driver that sets a note's levels a few samples after its key-on (an
    X68000's: 0-9 samples, measured) has them read with it; the notes are
    at the moment's first write."""
    flat = [c for vc in voices for c in vc]
    out = s98._Out(len(flat), patches)
    chips: "dict[int, s98._Chip]" = {}
    for ci, c in enumerate(v.chips):
        if c.kind is None:
            continue
        idx = {(x.kind, x.index): i for i, x in enumerate(flat) if x.chip == ci and x.kind != "dac"}
        chips[ci] = s98._Chip(_device(v, c), out, idx, rate)
    key = {(c.name, c.second): i for i, c in enumerate(v.chips)}
    opn2 = key.get(("YM2612", False))
    dac_v = next((i for i, x in enumerate(flat) if x.kind == "dac" and x.chip == opn2), None)
    fm6_v = next((i for i, x in enumerate(flat) if x.kind == "fm" and x.index == 5 and x.chip == opn2), None)
    dac_on = False
    dac_spans: "list[list[int]]" = []                   # (frames the DAC has FM channel 6)
    samples: "dict[int, int]" = {}                      # DAC sample id → inst
    scale = rate / RATE
    until = int((lead + frames / scale) / speed) + 1
    dirty: "set[int]" = set()
    now, frame = -1, 0
    for w in writes(v, until=until, streams=streams):
        if now < 0 or w.sample > now + merge:
            for ci in dirty:
                chips[ci].flush(frame)
            dirty.clear()
            now = w.sample
            frame = max(0, round((w.sample * speed - lead) * scale))
            if frame >= frames:
                break
        if w.chip == DAC:
            if dac_v is None:
                continue
            if w.reg == 1 and dac_on:
                inst = samples.get(w.val)
                if inst is None:
                    inst = samples[w.val] = out.inst(("dac", w.val), f"PCM sample {len(samples) + 1:02d}")
                out.on(dac_v, frame, 60.0, inst, 127)
            elif w.reg == 0:
                out.off(dac_v, frame)
            continue
        ci = key.get((w.chip, w.second))
        if ci is None or ci not in chips:
            continue
        if ci == opn2 and w.port == 0 and w.reg == 0x2B:
            on = bool(w.val & 0x80)
            if on and not dac_on:
                dac_spans.append([frame, frames])
            elif dac_on and not on:
                dac_spans[-1][1] = frame
                if dac_v is not None:
                    out.off(dac_v, frame)
            dac_on = on
        chips[ci].write(w.port, w.reg, w.val, frame)
        dirty.add(ci)
    else:
        for ci in dirty:
            chips[ci].flush(frame)
    for c in chips.values():
        if c.kind in (s98.OPL, s98.OPL2, s98.OPL3):
            c.opl_notes(frames)
    flat_notes = out.finish(frames, rate)
    if fm6_v is not None and dac_spans:
        # (FM channel 6 sounds no note while the DAC has it)
        def heard(f: int) -> bool:
            return not any(a <= f < b for a, b in dac_spans)
        flat_notes.ons[fm6_v] = [n for n in flat_notes.ons[fm6_v] if heard(n.frame)]
    labels = [_SOUNDS.get(x, x) for x in out.labels]
    return _merge(flat, voices, flat_notes, labels) + ({i: s for s, i in samples.items()},)


def _merge(flat: "list[Channel]", voices: "list[list[Channel]]", got: timeline.Notes,
           labels: "list[str]") -> "tuple[timeline.Notes, list[str]]":
    """The channels' notes as the voices' — a voice of several channels has
    each channel's tone instruments by channel ("Tone 2"), and a note-off
    where none of its channels sounds."""
    names = list(labels)
    extra: "dict[tuple[int, int], int]" = {}
    ons: "list[list[timeline.Note]]" = []
    offs: "list[list[int]]" = []
    at = 0
    for vc in voices:
        idx = list(range(at, at + len(vc)))
        at += len(vc)
        if len(idx) == 1:
            ons.append(list(got.ons[idx[0]]))
            offs.append(list(got.offs[idx[0]]))
            continue
        evs: "list[tuple[int, int, int, timeline.Note | None]]" = []
        for j, fi in enumerate(idx):
            ch = flat[fi]
            for n in got.ons[fi]:
                inst = n.inst
                if ch.kind in ("tone", "ssg") and labels[inst] in ("Tone", "Tone and noise", "Envelope"):
                    k = (inst, ch.index)
                    if k not in extra:
                        extra[k] = len(names)
                        names.append(f"{labels[inst]} {ch.index + 1}")
                    inst = extra[k]
                evs.append((n.frame, 1, j, timeline.Note(n.frame, n.note, inst, n.vol)))
            evs += [(f, 0, j, None) for f in got.offs[fi]]
        evs.sort(key=lambda e: (e[0], e[1]))
        sounding: "set[int]" = set()
        mine: "list[timeline.Note]" = []
        moff: "list[int]" = []
        for f, what, j, n in evs:
            if what:
                sounding.add(j)
                mine.append(n)
            elif j in sounding:
                sounding.discard(j)
                if not sounding:
                    moff.append(f)
        ons.append(mine)
        offs.append(moff)
    return timeline.Notes(len(voices), ons, offs), names


# ── a log of one's own: instruments recorded alone ──────────────────────────

def build(chips: "list[tuple[int, int]]", events: "list[tuple[int, bytes]]", *, end: int,
          pcm: bytes = b"", noise: "tuple[int, int]" = (0x0009, 16)) -> bytes:
    """A VGM 1.60 of ``events`` — ``(sample, command bytes)``, in any order
    (stable by sample) — lasting ``end`` samples; ``chips``: ``(header
    offset, clock)``; ``pcm``: a data block of the YM2612's PCM, first;
    ``noise``: the SN76489's (``Vgm.noise``: the tune's)."""
    head = bytearray(0x100)
    head[0:4] = b"Vgm "
    struct.pack_into("<I", head, 0x08, 0x160)
    struct.pack_into("<I", head, 0x34, 0x100 - 0x34)
    for off, clock in chips:
        struct.pack_into("<I", head, off, clock)
        if off == 0x0C:
            struct.pack_into("<HB", head, 0x28, noise[0], noise[1])
    body = bytearray()
    if pcm:
        body += b"\x67\x66\x00" + struct.pack("<I", len(pcm)) + pcm
    now = 0
    for t, cmd in sorted(events, key=lambda e: e[0]):
        body += _wait(t - now)
        now = max(now, t)
        body += cmd
    body += _wait(max(end, now) - now) + b"\x66"
    struct.pack_into("<I", head, 0x18, max(end, now))
    struct.pack_into("<I", head, 0x04, len(head) + len(body) - 4)
    return bytes(head + body)


def _wait(n: int) -> bytes:
    out = bytearray()
    while n > 0:
        k = min(n, 0xFFFF)
        out += b"\x61" + struct.pack("<H", k)
        n -= k
    return bytes(out)


def _at(t: float, speed: float) -> int:
    return round(t * RATE / speed)


def fm_sampling(p: s98.FmPatch, takes: "list[tuple[int, int, float, float]]", tail: float, *,
                chips: "list[tuple[int, int]] | None" = None, speed: float = 1.0,
                noise: "tuple[int, int]" = (0x0009, 16)) -> bytes:
    """A VGM that plays ``takes`` — ``(key, velocity, start s, held s)`` —
    on the YM2612 patch ``p`` alone (channel 1), each at the tune's level
    for its velocity.  ``chips``: the header's ``(offset, clock)`` (the
    tune's: libgme then mixes as it does the tune's; default the YM2612
    alone); ``speed``: the player's frames per sample (``gme_speed``) — a
    take starts at its second of the render; ``noise``: the tune's SN76489
    noise (``Vgm.noise``), for a header like the tune's."""
    ev: "list[tuple[int, bytes]]" = [(0, b"\x52\x2B\x00")]          # (the DAC off: channel 6 is FM)
    for port, reg, val in p.regs:
        ev.append((1, bytes((0x52 + port, reg, val))))
    end = 2
    for key, vel, start, hold in takes:
        a, b = max(2, _at(start, speed)), max(3, _at(start + hold, speed))
        for port, reg, val in p.level(vel) + p.pitch(key) + [p.key(True)]:
            ev.append((a, bytes((0x52 + port, reg, val))))
        port, reg, val = p.key(False)
        ev.append((b, bytes((0x52 + port, reg, val))))
        end = max(end, b)
    return build(chips or [(0x2C, p.clock)], ev, end=end + _at(tail, speed), noise=noise)


def psg_sampling(clock: int, sound: str, channel: int,
                 takes: "list[tuple[int, int, float, float]]", tail: float, *,
                 chips: "list[tuple[int, int]] | None" = None, speed: float = 1.0,
                 noise: "tuple[int, int]" = (0x0009, 16)) -> bytes:
    """A VGM that plays ``takes`` on an SN76489 alone — ``sound`` "Tone"
    (on ``channel``), "Noise" or "Periodic noise" (its rate from tone
    channel 3, which stays silent) — each key at the attenuation the tune's
    velocity stands for (``s98``: 2 dB a step).  ``chips``, ``speed``,
    ``noise``: as ``fm_sampling``'s — periodic noise repeats every
    ``noise[1]`` tone periods (the tune's shift register: 16 on Sega's PSG,
    15 on the TI chip)."""
    ev: "list[tuple[int, bytes]]" = [(0, bytes((0x50, 0x9F | c << 5))) for c in range(4)]
    end = 1
    tone = sound not in ("Noise", "Periodic noise")
    ch = max(0, min(2, channel)) if tone else 2
    for key, vel, start, hold in takes:
        a, b = max(1, _at(start, speed)), max(2, _at(start + hold, speed))
        hz = 440.0 * 2 ** ((key - 69) / 12)
        per = clock / (32 * hz * (noise[1] if sound == "Periodic noise" else 1))
        per = max(1, min(0x3FF, round(per)))
        att = max(0, min(15, round((127 - vel) * 48 / 126 / 2.0)))
        cmds = [bytes((0x50, 0x80 | ch << 5 | (per & 15))), bytes((0x50, per >> 4 & 0x3F))]
        if tone:
            cmds.append(bytes((0x50, 0x90 | ch << 5 | att)))
        else:
            cmds += [bytes((0x50, 0xE0 | (0x07 if sound == "Noise" else 0x03))),
                     bytes((0x50, 0xF0 | att))]
        ev += [(a, x) for x in cmds]
        ev.append((b, bytes((0x50, 0x9F | (ch if tone else 3) << 5))))
        end = max(end, b)
    return build(chips or [(0x0C, clock)], ev, end=end + _at(tail, speed), noise=noise)


# ── one voice alone (the files another engine than libgme plays) ────────────

# a DAC stream's chip type (``90 ss tt``) → the chip's name (``CHIPS``)
_STREAM_CHIPS = {0x00: "SN76489", 0x01: "YM2413", 0x02: "YM2612", 0x03: "YM2151", 0x04: "SegaPCM",
                 0x05: "RF5C68", 0x06: "YM2203", 0x07: "YM2608", 0x08: "YM2610", 0x09: "YM3812",
                 0x0A: "YM3526", 0x0B: "Y8950", 0x0C: "YMF262", 0x0D: "YMF278B", 0x0E: "YMF271",
                 0x0F: "YMZ280B", 0x10: "RF5C164", 0x11: "PWM", 0x12: "AY-3-8910",
                 0x13: "Game Boy DMG", 0x14: "NES APU", 0x15: "MultiPCM", 0x16: "uPD7759",
                 0x17: "OKIM6258", 0x18: "OKIM6295", 0x19: "K051649", 0x1A: "K054539",
                 0x1B: "HuC6280", 0x1C: "C140", 0x1D: "K053260", 0x1E: "Pokey", 0x1F: "QSound"}


def others(v: Vgm) -> "list[Chip]":
    """The file's chips whose voices aren't told apart here (no S98 kind)."""
    return [c for c in v.chips if c.kind is None]


# a chip without an S98 kind, silenced where it is (its writes changed:
# taking it out of the header would change how zxtune123 mixes the others —
# measured, an X68000's YM2151 louder without its OKIM6258) — its
# register write → the value that keeps it quiet
_SILENCE = {
    "OKIM6258": lambda reg, val: 0x01 if reg == 0 else val,     # (command: stop, never play)
}


def s98_sampling(v: Vgm, p: "s98.FmPatch | s98.Sound | s98.OplPatch",
                 takes: "list[tuple[int, int, float, float]]", tail: float) -> bytes:
    """``s98.sampling`` as a VGM with the tune's own header — its chips,
    clocks and volume settings: zxtune123 mixes a chip of a VGM by the chips
    beside it (a YM2151 with an OKIM6258 sounds at half the level of one
    alone in an S98 log), so an instrument recorded so sounds as loud as
    the tune's tracks.  The takes play on the first chip of the
    instrument's kind; the others get no writes (an OKIM6258 is silent till
    started).  ValueError when the tune has no such chip, or one this can't
    write to."""
    chip = next((c for c in v.chips if c.kind == p.kind and not c.second), None)
    if chip is None:
        raise ValueError("the tune has no chip of the instrument's kind")
    cmd = {name: c for c, (name, port) in _FM_CMDS.items() if port == 0}.get(chip.name)
    ev, end = s98.take_events(p, takes, tail)
    body = bytearray()
    now = 0
    for ms, port, reg, val in ev:
        t = round(ms * RATE / 1000)
        body += _wait(t - now)
        now = max(now, t)
        if chip.name == "SN76489":
            body += bytes((0x50 if reg == 0 else 0x4F, val))
        elif chip.name == "AY-3-8910":
            body += bytes((0xA0, reg & 0x7F, val))
        elif cmd is not None:
            body += bytes((cmd + port, reg, val))
        else:
            raise ValueError(f"can't write to the {chip.name}")
    total = max(now, round(end * RATE / 1000))
    body += _wait(total - now) + b"\x66"
    head = bytearray(v.raw[:v.data])
    for off in (0x14, 0x1C, 0x20):                  # (no GD3, no loop)
        if off + 4 <= len(head):
            struct.pack_into("<I", head, off, 0)
    struct.pack_into("<I", head, 0x18, total)
    struct.pack_into("<I", head, 0x04, len(head) + len(body) - 4)
    return bytes(head + body)


def silenceable(v: Vgm) -> bool:
    """Can every chip of ``others`` be silenced (``mute``'s ``others_on``)?"""
    return all(c.name in _SILENCE for c in others(v))


def mute(v: Vgm, keep: "Channel | None", *, others_on: bool) -> bytes:
    """The file (inflated) rewritten so that of the chips with an S98 kind
    only ``keep`` sounds (None: none of them) — their key-ons, volumes and
    starts cleared as ``s98.mute`` clears an S98 log's, the same length, the
    same waits; ``others_on``: the chips without one (``others``) play as
    in the file, else they are kept quiet by their own writes (``_SILENCE``:
    ``silenceable``)."""
    out = bytearray(v.raw)
    idx = {(c.name, c.second): i for i, c in enumerate(v.chips)}
    states: "dict[int, dict]" = {}
    for w in writes(v):
        ci = idx.get((w.chip, w.second))
        if ci is None or w.at < 0:
            continue
        kind = v.chips[ci].kind
        if kind is None:
            quiet = _SILENCE.get(w.chip)
            if not others_on and quiet is not None and quiet(w.reg, w.val) != w.val:
                out[w.at] = quiet(w.reg, w.val)
            continue
        k = (keep.kind, keep.index) if keep is not None and keep.chip == ci else None
        st = states.setdefault(ci, {})
        new = s98._edit(kind, st, w.port, w.reg, w.val, k)
        s98._track(kind, st, w.port, w.reg, w.val)
        if new != w.val:
            out[w.at] = new
    return bytes(out)


def opm_csm(v: Vgm) -> bool:
    """Does the file switch a YM2151's CSM mode on (register 14 bit 7)?
    Its key-ons, all eight channels' at once, are then in every voice."""
    return any(w.chip == "YM2151" and w.reg == 0x14 and w.val & 0x80 for w in writes(v))


def stream_notes(v: Vgm, *, rate: int, frames: int) -> "tuple[list[tuple[int, int, int]], list[str]]":
    """The samples the DAC streams of the chips without an S98 kind
    (``others``) start — an X68000's OKIM6258 fed sample by sample —
    as notes: ``(frame, its end frame, instrument)`` at ``rate``, one
    pass, an instrument per sample (``95``: its data block, ``93``: its
    start in the data), named "<chip> sample 01" … in the order first
    played.  A note ends where its stream stops (``94``) or starts again."""
    gone = {c.name for c in others(v)}
    raw = v.raw
    end_at = len(raw)
    scale = rate / RATE
    chip_of: "dict[int, str]" = {}                       # stream → its chip
    playing: "dict[int, int]" = {}                       # stream → index into ``out``
    out: "list[list[int]]" = []
    ids: "dict[tuple[str, int, int], int]" = {}
    labels: "list[str]" = []
    i, t = v.data, 0
    while i < end_at:
        c = raw[i]
        n = _size(raw, i)
        if not n or i + n > end_at or c == 0x66:
            break
        f = round(t * scale)
        if f >= frames:
            break
        if c == 0x61:
            t += raw[i + 1] | raw[i + 2] << 8
        elif c == 0x62:
            t += 735
        elif c == 0x63:
            t += 882
        elif 0x70 <= c <= 0x7F:
            t += (c & 15) + 1
        elif 0x80 <= c <= 0x8F:
            t += c & 15
        elif c == 0x90:
            name = _STREAM_CHIPS.get(raw[i + 2] & 0x7F)
            if name in gone:
                chip_of[raw[i + 1]] = name
        elif c in (0x93, 0x95) and raw[i + 1] in chip_of:
            s = raw[i + 1]
            if c == 0x93:
                at = struct.unpack_from("<I", raw, i + 2)[0]
                if at == 0xFFFFFFFF:
                    i += n
                    continue
                key = (chip_of[s], 0, at)
            else:
                key = (chip_of[s], 1, raw[i + 2] | raw[i + 3] << 8)
            if s in playing:
                out[playing[s]][1] = f
            if key not in ids:
                ids[key] = len(labels)
                labels.append(f"{key[0]} sample {len(labels) + 1:02d}")
            playing[s] = len(out)
            out.append([f, frames, ids[key]])
        elif c == 0x94:
            for s in ([x for x in playing] if raw[i + 1] == 0xFF else [raw[i + 1]]):
                if s in playing:
                    out[playing.pop(s)][1] = f
        i += n
    return [(a, max(a + 1, b), k) for a, b, k in out], labels
