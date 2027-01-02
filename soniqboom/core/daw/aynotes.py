# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An AY-3-8910 / YM2149 tune's notes, from the registers its player writes
once a frame, and the YM file of one voice alone.

A tune of the chip — a ZX Spectrum tracker module, an Atari ST ``.ym`` — is
a frame of the chip's 14 registers per player interrupt (50 a second, most
of them): three tone periods (R0–R5), the noise period (R6, shared), the
mixer (R7: each voice's tone and noise on or off), three volumes (R8–R10:
4 bits, or bit 4 for the envelope) and the envelope's period and shape
(R11–R13, shared; a write of R13 restarts it).  ``read_aydump`` reads
zxtune123's ``--convert mode=aydump`` (14 bytes a frame, R13 0xFF where it
isn't written), ``ym_frames`` a ``.ym``'s own.

``notes`` reads them the way ``sidnotes`` reads a SID's — a voice a channel:

* a voice sounds where its volume isn't 0 (or it follows the envelope) and
  its tone, its noise or the envelope is on;
* a note starts where a voice starts to sound, where the envelope it follows
  is restarted, where its volume leaps up (``ATTACK``: a new note on the
  same key — a tracker's sample starts over), where noise comes in, and
  where its pitch jumps to another semitone and stays (``HOLD_S``: an
  ornament's arpeggio steps are not notes, nor what a vibrato or a slide
  passes in small steps);
* its pitch is the tone period's at the chip's clock — of the envelope's
  period for a voice that sounds the envelope alone (the "buzzer" bass), of
  the noise period for noise alone (a key per period: higher is brighter);
  its velocity the volume (the envelope's: the loudest);
* its "instrument" what sounds (``KINDS``): tone, noise, envelope and their
  combinations — or a ``.ym``'s effect: a digidrum (a sample the voice plays
  instead, a note on a key of its own for as long as it plays) or a SID voice
  (its volume switched at a timer's pitch);
* it ends where the voice stops sounding.

``ym_mask`` writes a ``.ym`` (unpacked) with every voice but one silent —
its volume 0, its tone and noise off, the digidrums and SID voices that play
on it left out — for StSound to render that voice alone.

``ts_split`` and ``pt3_ts_split`` give a TurboSound module's (two chips')
two modules, one a chip, for zxtune123 to play each alone.

Stdlib only.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from fractions import Fraction

from soniqboom.core.daw import timeline

REGS = 14
CLOCK_ZX = 1750000              # zxtune123's AY clock (zxtune.core.aym.clockrate)
CLOCK_ATARI = 2000000           # the Atari ST's YM2149
CLOCK_CPC = 1000000             # the Amstrad CPC's AY
FPS = 50
HOLD_S = 0.045                  # a pitch a voice moves to is a note once it has stayed this long
STEP = 0.75                     # semitones from the note's pitch that are another pitch
ATTACK = 4                      # a volume this much louder than the frame before starts a note
MIN_PERIOD = 8                  # a tone period below this is above hearing: no tone
NOISE_KEY = 36                  # a noise-only note's key: this + (31 - noise period)
#: what a voice's note is: tone (bit 0), noise (bit 1), envelope (bit 2) —
#: or one of a ``.ym``'s special effects (``DRUM``, ``SIDV``)
KINDS = ("None", "Tone", "Noise", "Tone+Noise", "Envelope", "Tone+Envelope",
         "Noise+Envelope", "Tone+Noise+Envelope", "Digidrum", "SID voice")
DRUM, SIDV = 8, 9
DRUM_KEY = 36                   # a digidrum's key: this + its number
MFP_CLOCK = 2457600             # the Atari ST's MFP timers (a .ym's effects)
_MFP_PREDIV = (0, 4, 10, 16, 50, 64, 100, 200)
YM2WAV_BUFFER = 1024            # samples ym2wav renders at a time (``ym2wav_start``)
# the lengths of the 40 digidrums StSound holds for a YM2 (Mad Max) file
# (``sampleLen``, StSoundLibrary/digidrum.cpp)
_MADMAX_DRUMS = (631, 631, 490, 490, 699, 505, 727, 480, 2108, 4231, 378, 1527, 258, 258, 451,
                 1795, 271, 633, 1379, 147, 139, 85, 150, 507, 230, 120, 271, 293, 391, 391, 391,
                 407, 407, 407, 317, 407, 311, 459, 329, 656)


def read_aydump(data: bytes) -> "list[bytes]":
    """The frames of zxtune123's ``aydump`` conversion: 14 registers each,
    R13 0xFF where it isn't written.  ValueError when it isn't one."""
    if not data or len(data) % REGS:
        raise ValueError("not an AY register dump")
    return [bytes(data[i:i + REGS]) for i in range(0, len(data), REGS)]


def pitch(hz: float) -> "float | None":
    """A frequency as a MIDI note number (69.0: A4), with its fraction."""
    if hz <= 0:
        return None
    return 69.0 + 12.0 * math.log2(hz / 440.0)


@dataclass(frozen=True)
class _At:
    kind: int                   # bits of KINDS; 0: silent
    pitch: "float | None"
    level: int                  # 0..15 (the envelope: 15)
    trig: bool                  # the envelope it follows restarted


def _voices(frames: "list[bytes]", clock: int, fx=None) -> "list[list[_At]]":
    """What each voice does frame by frame (``fx``: a ``.ym``'s effects —
    ``ym_frames``)."""
    out: "list[list[_At]]" = [[], [], []]
    shape = 0
    was = [False] * 3           # (the envelope it follows restarted the frame before)
    for i, f in enumerate(frames):
        eff = fx[i] if fx is not None and i < len(fx) else None
        r13 = f[13]
        trig = r13 != 0xFF
        if trig:
            shape = r13 & 15
        mixer = f[7]
        env_period = f[11] | f[12] << 8
        noise = f[6] & 31
        for v in range(3):
            if eff and v in eff:
                was[v] = False
                kind, p, first = eff[v]
                level = 15 if kind == DRUM else f[8 + v] & 15
                out[v].append(_At(kind if level else 0, p, level, first))
                continue
            vol = f[8 + v]
            env = bool(vol & 0x10)
            level = 15 if env else vol & 15
            period = f[2 * v] | (f[2 * v + 1] & 15) << 8
            tone = not (mixer >> v) & 1 and period >= MIN_PERIOD
            nz = not (mixer >> (v + 3)) & 1
            kind = (1 if tone else 0) | (2 if nz else 0) | (4 if env else 0)
            if not level or not kind:
                out[v].append(_At(0, None, 0, False))
                was[v] = False
                continue
            if tone:
                p = pitch(clock / (16.0 * period))
            elif env and not nz:
                # the envelope sounded alone: a repeating saw (8, 12) or
                # triangle (10, 14) is a tone of its period
                div = {8: 256, 12: 256, 10: 512, 14: 512}.get(shape)
                p = pitch(clock / (div * env_period)) if div and env_period else None
            else:
                p = float(NOISE_KEY + 31 - max(1, noise))
            # (an envelope restarted every frame is a buzz, not notes)
            out[v].append(_At(kind, p, level, env and trig and not was[v]))
            was[v] = env and trig
    return out


def ym2wav_start(i: int, rate: int, fps: int) -> int:
    """The sample at which StSound's ym2wav (``Ym2Wav.cpp``: 1024 samples a
    buffer) starts to play frame ``i``.  ``CYmMusic::update`` runs a frame's
    player at the start of the stretch of samples that ends it, a stretch
    cut where a buffer ends: frame ``i`` starts where the frame's own
    ``rate // fps`` samples start, or at the buffer's end that falls in them."""
    spf = rate // fps
    a = i * spf
    c = -(-a // YM2WAV_BUFFER) * YM2WAV_BUFFER
    return c if c < a + spf else a


def notes(frames: "list[bytes]", *, clock: int, fps: float, rate: int,
          frames_total: int, scale: Fraction = Fraction(1), fx=None,
          starts=None) -> timeline.Notes:
    """The three voices' notes.  ``rate``: the render's sample rate, a chip
    frame ``rate / fps`` of its samples (``starts(i)``: the sample frame
    ``i`` starts at instead — ``ym2wav_start``); ``frames_total``: the
    render's length (a note past it is left out); ``scale``: the project's
    frames per frame of the render; ``fx``: a ``.ym``'s effects
    (``ym_frames``).  A note's ``note`` is libopenmpt's (MIDI + 1), its
    ``inst`` an index into ``KINDS``, its ``vol`` 0..64."""
    out = timeline.Notes(3, [[], [], []], [[], [], []])
    spf = Fraction(rate) / Fraction(fps).limit_denominator(1000)
    hold = max(1, math.ceil(HOLD_S * fps) - 1)        # frames after it a new pitch must stay

    def first(i: int) -> int:                           # (the render's sample)
        return starts(i) if starts is not None else int(i * spf)

    def at(i: int) -> int:
        return int(first(i) * scale)

    for v, seq in enumerate(_voices(frames, clock, fx)):
        n = len(seq)
        cur = None              # the note's pitch
        for i, a in enumerate(seq):
            if first(i) >= frames_total:
                break
            prev = seq[i - 1] if i else _At(0, None, 0, False)
            if not a.kind:
                if prev.kind:
                    out.offs[v].append(at(i))
                continue
            start = (not prev.kind or a.trig
                     or a.level >= prev.level + ATTACK
                     or (a.kind < DRUM and a.kind & 2 and not prev.kind & 2)
                     or (a.kind < DRUM and a.kind & 1 and not prev.kind & 1)
                     or (a.kind != prev.kind and max(a.kind, prev.kind) >= DRUM))
            p = a.pitch
            if not start and p is not None and cur is not None and abs(p - cur) >= STEP and (
                    prev.pitch is None or abs(p - prev.pitch) >= STEP):
                # a pitch the voice JUMPS to (a vibrato and a slide get there
                # in small steps) and stays at
                start = True
                for j in range(i + 1, min(n, i + hold + 1)):
                    q = seq[j]
                    if not q.kind or q.pitch is None or abs(q.pitch - p) >= STEP:
                        start = False
                        break
            if p is not None:
                cur = p if start or cur is None else cur
            if not start:
                continue
            if p is None:
                p = cur if cur is not None else 60.0
            cur = p
            key = max(0, min(127, round(p)))
            out.ons[v].append(timeline.Note(at(i), key + 1, a.kind, round(a.level * 64 / 15)))
    return out


# ── .ym files (StSound's: soniqboom/native/stsound/StSoundLibrary/Ymload.cpp) ──

@dataclass(frozen=True)
class Ym:
    kind: str                   # "YM2!" … "YM6!"
    frames: int
    inc: int                    # registers a frame: 14 or 16
    data: int                   # where the frames start
    interleaved: bool
    clock: int
    rate: int                   # frames a second
    drums: "tuple[int, ...]" = ()   # the digidrums' sizes (YM5 / YM6: samples)


def ym_parse(raw: bytes) -> Ym:
    """The frames' layout of an unpacked ``.ym`` StSound plays as a register
    dump (YM2!, YM3!, YM3b, YM5!, YM6!).  ValueError for any other — a
    YM-Tracker or digi-mix file (YMT1/YMT2/MIX1) has no frames to read."""
    magic = raw[:4]
    if magic in (b"YM2!", b"YM3!", b"YM3b"):
        frames = (len(raw) - 4) // 14
        if frames <= 0:
            raise ValueError("a YM file without frames")
        return Ym(magic.decode(), frames, 14, 4, True, CLOCK_ATARI, 50)
    if magic in (b"YM5!", b"YM6!"):
        if raw[4:12] != b"LeOnArD!" or len(raw) < 34:
            raise ValueError("not a valid YM file")
        frames, attrib, drums, clock, rate, _loop, skip = struct.unpack(">IIHIHIH", raw[12:34])
        p = 34 + skip
        sizes = []
        for _ in range(drums):
            if p + 4 > len(raw):
                raise ValueError("a YM file cut off")
            (size,) = struct.unpack(">I", raw[p:p + 4])
            sizes.append(size)
            p += 4 + size
        for _ in range(3):                              # (name, author, comment)
            end = raw.find(b"\0", p)
            if end < 0:
                raise ValueError("a YM file cut off")
            p = end + 1
        if frames <= 0 or p + frames * 16 > len(raw) or not rate:
            raise ValueError("a YM file cut off")
        return Ym(magic.decode(), frames, 16, p, bool(attrib & 1), clock or CLOCK_ATARI, rate,
                  tuple(sizes))
    raise ValueError(f"not a YM register dump ({magic!r})")


def _ym_at(ym: Ym, f: int, r: int) -> int:
    """Byte offset of frame ``f``'s register ``r``."""
    return ym.data + (r * ym.frames + f if ym.interleaved else f * ym.inc + r)


def _ym_fx(ym: Ym, reg) -> "dict[int, tuple[int, float | None, float]]":
    """The effects a YM5 / YM6 frame starts (``reg(r)``: its register ``r``
    as written): voice → (``DRUM`` | ``SIDV``, pitch, the drum's length in
    frames) — as StSound starts them (``CYmMusic::player``,
    ``readYm6Effect``)."""
    out: "dict[int, tuple[int, float | None, float]]" = {}
    slots = ((1, 6, 14), (3, 8, 15))
    for n, (rc, rp, rn) in enumerate(slots):
        code = reg(rc) & 0xF0
        if not code & 0x30:
            continue
        v = ((code & 0x30) >> 4) - 1
        if ym.kind == "YM5!":
            what = 0x00 if n == 0 else 0x40             # (YM5: SID voice, then digidrum)
        else:
            what = code & 0xC0                          # (0x80, a sinus SID: StSound plays none)
        div = _MFP_PREDIV[(reg(rp) >> 5) & 7] * reg(rn)
        if what == 0x00:                                # (SID voice: a square at half the timer's)
            if div:
                out[v] = (SIDV, pitch(MFP_CLOCK / div / 2), 0.0)
        elif what == 0x40:
            drum = reg(8 + v) & 31
            if drum < len(ym.drums) and div:
                out[v] = (DRUM, float(DRUM_KEY + drum), ym.drums[drum] * div / MFP_CLOCK * ym.rate)
    return out


def ym_frames(raw: bytes, ym: Ym) -> "tuple[list[bytes], list[dict]]":
    """The 14 registers of every frame as the chip gets them (R13 0xFF where
    it isn't written), and each frame's effects (voice → (kind, pitch, the
    frame starts it): ``notes``' ``fx``).  A digidrum is the voice's sound
    for as long as its sample plays, whatever its registers say."""
    frames, fx = [], []
    env = (0, 0)                                        # (a YM2's envelope period: kept)
    drum: "dict[int, tuple[float, float]]" = {}         # voice → (its key, the frame it ends)
    for f in range(ym.frames):
        regs = bytearray(raw[_ym_at(ym, f, r)] for r in range(REGS))
        eff: dict = {}
        started: dict = {}
        if ym.kind in ("YM5!", "YM6!"):
            started = _ym_fx(ym, lambda r: raw[_ym_at(ym, f, r)])
        elif ym.kind == "YM2!" and regs[10] & 0x80:   # (a MADMAX digidrum on voice C)
            regs[7] |= 0x24
            num = regs[10] & 0x7F
            if regs[12] and num < len(_MADMAX_DRUMS):
                hz = MFP_CLOCK / 4 / regs[12]
                started = {2: (DRUM, float(DRUM_KEY + num), _MADMAX_DRUMS[num] / hz * ym.rate)}
        for v, (kind, p, frames_long) in started.items():
            eff[v] = (kind, p, kind == DRUM)
            if kind == DRUM:
                drum[v] = (p, f + frames_long)
            else:
                drum.pop(v, None)                       # (a SID voice over it)
        for v, (p, end) in list(drum.items()):
            if v not in eff:
                if f < end:
                    eff[v] = (DRUM, p, False)
                else:
                    del drum[v]
        if ym.kind in ("YM5!", "YM6!"):
            for r in (1, 3, 5):
                regs[r] &= 15                           # (the effects' bits)
            regs[6] &= 31
            regs[7] &= 63
            for r in (8, 9, 10):
                regs[r] &= 31
        elif ym.kind == "YM2!":
            if regs[13] != 0xFF:                        # (MADMAX: R11, R12 = 0, shape 10)
                env, regs[13] = (regs[11], 0), 10
            regs[11], regs[12] = env
        frames.append(bytes(regs))
        fx.append(eff)
    return frames, fx


def ym_buzzer(raw: bytes, ym: Ym) -> bool:
    """Does a YM6 file use its sync buzzer (an effect of the envelope the
    three voices share)?"""
    if ym.kind != "YM6!":
        return False
    for f in range(ym.frames):
        for r in (1, 3):
            code = raw[_ym_at(ym, f, r)] & 0xF0
            if code & 0x30 and code & 0xC0 == 0xC0:
                return True
    return False


def ym_mask(raw: bytes, ym: Ym, keep: int) -> bytes:
    """The unpacked ``.ym`` with every voice but ``keep`` (0..2) silent:
    their volume 0, their tone and noise off, and the digidrums and SID
    voices that play on them left out.  The rest of the file as it was:
    StSound plays it frame for frame as the original.  A YM6 sync buzzer
    written on a silenced voice is kept — it drives the envelope all three
    share — but takes its shape from that voice's volume, now 0: a voice kept
    that follows the envelope in such a frame hears another shape
    (``ym_buzzer`` tells whether a file has one)."""
    out = bytearray(raw)
    for f in range(ym.frames):
        for v in range(3):
            if v == keep:
                continue
            vr = _ym_at(ym, f, 8 + v)
            # (a YM5/6 volume register's top bits are an effect's timer, kept;
            # a YM2's R10 bit 7 is a MADMAX drum on C, off with it)
            out[vr] &= 0xE0 if ym.kind in ("YM5!", "YM6!") else 0
            # (and its tone and noise off: the YM2149's level 0 isn't silence —
            # StSound's is 20 of 32767 — but held still it is no sound)
            out[_ym_at(ym, f, 7)] |= (1 << v) | (8 << v)
            if ym.kind not in ("YM5!", "YM6!"):
                continue
            for r in (1, 3):
                ri = _ym_at(ym, f, r)
                code = out[ri] & 0xF0
                if (code & 0x30) >> 4 != v + 1:
                    continue
                if ym.kind == "YM6!" and code & 0xC0 == 0xC0:
                    continue                            # (the sync buzzer: the envelope's)
                out[ri] &= 0x0F
    return bytes(out)


# ── TurboSound: two AY chips (zxtune123's ``TS`` and a Pro Tracker 3 module's) ──

def ts_split(raw: bytes) -> "tuple[bytes, bytes] | None":
    """The two modules of a TurboSound file — the first chip's and the
    second's — as zxtune r5112 finds them (``Formats::Chiptune::TurboSound``):
    a 16-byte footer ``ID1! size1 ID2! size2 "02TS"`` (IDs of three 7-bit
    characters and a "!", sizes little-endian words) right after the two
    modules, ``size1 + size2`` bytes into the file (256 to 65535).  None
    where there is none."""
    at = raw.find(b"02TS", 12)
    while at >= 0:
        f = at - 12
        id1, s1, id2, s2 = raw[f:f + 4], raw[f + 4:f + 6], raw[f + 6:f + 10], raw[f + 10:f + 12]
        n1, n2 = int.from_bytes(s1, "little"), int.from_bytes(s2, "little")
        if (id1[3:] == b"!" and id2[3:] == b"!" and all(b < 0x80 for b in id1[:3] + id2[:3])
                and n1 and n2 and n1 + n2 == f and 0x100 <= f < 0x10000):
            return raw[:n1], raw[n1:f]
        at = raw.find(b"02TS", at + 1)
    return None


_PT3_MODE, _PT3_SINGLE, _PT3_POSITIONS = 0x62, 0x20, 0xC9


def _pt3_positions(raw: bytes) -> "list[int]":
    """A Pro Tracker 3 module's positions (offsets of the bytes, each a
    pattern × 3, ``FF`` the end).  ValueError where there are none."""
    if len(raw) <= _PT3_POSITIONS or raw[_PT3_POSITIONS] == 0xFF:
        raise ValueError("a Pro Tracker 3 module without positions")
    end = raw.find(b"\xff", _PT3_POSITIONS)
    if end < 0:
        raise ValueError("Pro Tracker 3 positions without an end")
    at = list(range(_PT3_POSITIONS, end))
    if any(raw[i] % 3 for i in at):
        raise ValueError("a Pro Tracker 3 position that isn't a pattern")
    return at


def pt3_ts_split(raw: bytes) -> "tuple[bytes, bytes]":
    """A Pro Tracker 3 module that plays on two chips (Vortex Tracker's
    TurboSound in one module: header byte 0x62 is not a space, the second
    chip playing pattern ``byte - 1 - p`` where the first plays ``p``) as
    two modules of one chip each: the first chip's (byte 62 a space) and
    the second's (its positions those patterns).  ValueError where it isn't
    one."""
    mode = raw[_PT3_MODE] if len(raw) > _PT3_MODE else _PT3_SINGLE
    if mode == _PT3_SINGLE:
        raise ValueError("a Pro Tracker 3 module of one chip")
    at = _pt3_positions(raw)
    one = bytearray(raw)
    one[_PT3_MODE] = _PT3_SINGLE
    two = bytearray(one)
    for i in at:
        p = mode - 1 - raw[i] // 3
        if not 0 <= p < 85:
            raise ValueError("a TurboSound pattern out of range")
        two[i] = p * 3
    return bytes(one), bytes(two)
