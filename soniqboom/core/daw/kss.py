# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An MSX MGSDRV song for a Logic Pro project (``api/deep_kss.py``): its
voices and their notes, from the register log kssrender writes as it plays
(``kssrender -n``, 1.3 and newer: soniqboom/native/kssrender).

The MSX's sound chips an MGSDRV song plays: the PSG (AY-3-8910: three
voices, "PSG A" to "PSG C"), the SCC (Konami's wavetable chip: five voices,
"SCC 1" to "SCC 5") and the MSX-MUSIC / FM-PAC OPLL (YM2413: nine FM
voices, "OPLL 1" to "OPLL 9" — or six and its five rhythm drums, one voice
"OPLL Rhythm": they share operators, and their phases, with each other).
A voice alone is the same kssrender play with the other voices muted
(``mask_args``: libkss's channel masks).

**The log.**  ``# kssrender-log 1 rate=… cpu=… fmpac=…`` and then a line a
write: ``FRAME io PORT VALUE`` (the driver's write to a sound port) or
``FRAME scc REG VALUE`` (a change of the SCC's registers, emu2212's map), at
the output frame it is heard from; last ``# end FRAMES``.  The driver
writes every 1/60 s, a burst of writes over a few milliseconds (writes less
than ``BURST_S`` apart, within one tick); the writes to one chip in one burst are read as
made at once, at the first of them (``bursts``) — so a note is never placed
after its sound starts, and at most that burst's length (under 10 ms on the
songs measured) before.

**Notes.**  The PSG's and the OPLL's writes become an S98 log
(``s98_log``) that ``core/daw/s98.py`` reads as it reads any S98 file's: an
SSG voice's notes where it becomes audible, its level jumps up, its
envelope restarts or its pitch jumps and stays, told apart by what it
sounds (``tone`` / ``noise`` / ``envelope`` …); an OPLL note at each key-on,
its instrument the OPLL's built-in tone by name (or ``Patch 01`` … for the
song's own), its drums General MIDI keys.  The SCC's (``_Scc``, the same
rules as the SSG's): a note where a voice becomes audible (enabled, a
volume, a period over 8), its volume rises by ``s98.RISE`` steps or more,
or its waveform changes; a pitch move that stays is a new note
(``s98._Out``).  Its key is the period's (3.579545 MHz / (32 · (P + 1))),
its velocity the volume's (linear, 15 is 127), its instrument the waveform
(``SCC wave 01`` …, numbered as they first sound).

Stdlib only; pure.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from soniqboom.core.daw import s98, timeline

LOG_HEAD = b"# kssrender-log 1"
MSX_CLOCK = 3579545             # the PSG's (÷ 2 inside), the SCC's and the OPLL's
BURST_S = 0.003                 # writes closer than this are one burst of the driver's …
TICK_S = 1 / 60                 # … which is never longer than its tick
PSG, SCC, OPLL = "psg", "scc", "opll"
RHYTHM = 9                      # (the OPLL's drums: one voice)
_PSG_PORTS = (0xA0, 0xA1)
_OPLL_PORTS = (0x7C, 0x7D, 0xF0, 0xF1)
_OPL_PORTS = (0xC0, 0xC1)               # MSX-AUDIO
_SNG_PORTS = (0x7E, 0x7F, 0x06)         # an SN76489 (a Sega KSS's)
_DAC_PORTS = (0xAA, 0xAB)               # the PPI's key click: libkss's 1-bit DAC


@dataclass
class Log:
    rate: int
    fmpac: bool
    mgs: bool
    io: "list[tuple[int, int, int]]" = field(default_factory=list)    # (frame, port, value)
    scc: "list[tuple[int, int, int]]" = field(default_factory=list)   # (frame, register, value)
    # writes that sound on a chip this reading has no voice for: MSX-AUDIO's
    # and an SN76489's where libkss sounds them (the header says), a key
    # click on the 1-bit DAC (none of them an MGSDRV song's)
    other: int = 0
    end: int = 0                                                      # frames played ("# end")


@dataclass(frozen=True)
class Voice:
    chip: str                   # PSG / SCC / OPLL
    index: int                  # channel (0-based); RHYTHM for the OPLL's drums
    name: str


def read_log(raw: bytes) -> Log:
    """kssrender's register log.  ValueError for anything else."""
    head, _, body = raw.partition(b"\n")
    if not head.startswith(LOG_HEAD):
        raise ValueError("not a kssrender register log")
    kv = dict(w.split(b"=", 1) for w in head.split() if b"=" in w)
    try:
        rate = int(kv.get(b"rate", b"0"))
    except ValueError:
        rate = 0
    if not 8000 <= rate <= 192000:
        raise ValueError("a register log without its rate")
    out = Log(rate, kv.get(b"fmpac") == b"1", kv.get(b"type") == b"mgs")
    opl, sng = kv.get(b"msx_audio") == b"1", kv.get(b"sn76489") == b"1"
    for ln in body.splitlines():
        w = ln.split()
        if len(w) == 3 and w[0] == b"#" and w[1] == b"end" and w[2].isdigit():
            out.end = int(w[2])
        if len(w) != 4:
            continue
        try:
            frame, a, v = int(w[0]), int(w[2], 16), int(w[3], 16)
        except ValueError:
            continue
        if w[1] == b"io":
            if a in _DAC_PORTS:
                # (libkss: the DAC moves on bit 7 of AA, bit 0 of AB)
                out.other += bool(v & (0x80 if a == 0xAA else 0x01))
            elif a in _OPL_PORTS:
                out.other += opl
            elif a in _SNG_PORTS:
                out.other += sng
            else:
                out.io.append((frame, a, v))
        elif w[1] == b"scc":
            out.scc.append((frame, a, v))
    return out


# ── voices ──────────────────────────────────────────────────────────────────

def all_voices(log: Log) -> "list[Voice]":
    """The voices an MGSDRV song can play, in track order (the OPLL's only
    where the song has an FM-PAC: libkss sounds it then alone)."""
    vs = [Voice(PSG, c, f"PSG {'ABC'[c]}") for c in range(3)]
    vs += [Voice(SCC, c, f"SCC {c + 1}") for c in range(5)]
    if log.fmpac:
        vs += [Voice(OPLL, c, f"OPLL {c + 1}") for c in range(9)]
        vs.append(Voice(OPLL, RHYTHM, "OPLL Rhythm"))
    return vs


def mask_args(v: Voice) -> "list[str]":
    """kssrender's options for voice ``v`` alone: its chip's other channels
    masked (libkss's channel mask: a set bit mutes that channel), the other
    chips muted."""
    if v.chip == PSG:
        return ["-M", f"psg:{0x7 & ~(1 << v.index):#x}", "-M", "scc:off", "-M", "opll:off"]
    if v.chip == SCC:
        return ["-M", f"scc:{0x1F & ~(1 << v.index):#x}", "-M", "psg:off", "-M", "opll:off"]
    # (OPLL mask bits 0-8 the FM channels, 9-13 the drums)
    keep = 0x3E00 if v.index == RHYTHM else 1 << v.index
    return ["-M", f"opll:{0x3FFF & ~keep:#x}", "-M", "psg:off", "-M", "scc:off"]


def _bursts(frames: "list[int]", gap: int, most: int) -> "list[int]":
    """Each frame's burst's first frame (``frames`` in order): a burst ends
    at a gap over ``gap`` frames, or ``most`` frames after it began."""
    out: "list[int]" = []
    start = last = None
    for f in frames:
        if last is None or f - last > gap or f - start >= most:
            start = f
        last = f
        out.append(start)
    return out


_Writes = "list[tuple[int, int, int]]"


def bursts(log: Log) -> "tuple[_Writes, _Writes, _Writes]":
    """The PSG's register writes, the OPLL's — ``(frame, register, value)``,
    decoded from the ports — and the SCC's changes, each at the first frame
    of its chip's writes in its burst."""
    gap = max(1, int(BURST_S * log.rate))
    most = max(gap + 1, int(TICK_S * log.rate))
    psg: "list[tuple[int, int, int]]" = []
    opll: "list[tuple[int, int, int]]" = []
    pa = oa = 0
    for f, a, v in log.io:
        if a in _PSG_PORTS:
            if a & 1:
                psg.append((f, pa, v))
            else:
                pa = v & 0x1F
        elif a in _OPLL_PORTS:
            if a & 1:
                opll.append((f, oa, v))
            else:
                oa = v
    out = []
    for ws in (psg, opll, log.scc):
        at = _bursts([w[0] for w in ws], gap, most)
        out.append([(t, r, v) for t, (_f, r, v) in zip(at, ws)])
    return out[0], out[1], out[2]


def s98_log(log: Log, psg: list, opll: list) -> bytes:
    """The PSG's and the OPLL's writes as an S98 log (a sync an output
    frame): device 0 the PSG, device 1 the OPLL."""
    devs = [s98.Device(s98.PSG_AY, MSX_CLOCK), s98.Device(s98.OPLL, MSX_CLOCK)]
    ev = [(f, 0, 0, r, v) for f, r, v in psg] + [(f, 1, 0, r, v) for f, r, v in opll]
    end = max([e[0] for e in ev] + [0]) + 1
    return s98.build(devs, ev, sync=(1, log.rate), end=end)


def _s98_voice(v: Voice) -> "s98.Voice":
    if v.chip == PSG:
        return s98.Voice(0, "ssg", v.index, v.name)
    if v.index == RHYTHM:
        return s98.Voice(1, "rhythm", 0x1F, v.name)
    return s98.Voice(1, "fm", v.index, v.name)


# ── the SCC ─────────────────────────────────────────────────────────────────

class _Scc:
    """The SCC's registers (emu2212's map: 00-9F the five waveforms, C0-C9
    the periods, D0-D4 the volumes, E1 the enable bits) and its voices'
    notes."""

    def __init__(self, out: "s98._Out | None") -> None:
        self.out = out
        self.regs = [0] * 256
        self.was: "list[tuple | None]" = [None] * 5     # (wave, level, key) of an audible voice
        self.heard: "set[int]" = set()
        self.waves: "dict[tuple, int]" = {}

    def write(self, reg: int, val: int) -> None:
        if 0 <= reg < 256:
            self.regs[reg] = val & 0xFF

    def _now(self, c: int) -> "tuple[tuple, int, float] | None":
        r = self.regs
        level = r[0xD0 + c] & 0x0F
        period = r[0xC0 + 2 * c] | (r[0xC1 + 2 * c] & 0x0F) << 8
        wave = tuple(b - 256 if b > 127 else b for b in r[32 * c:32 * c + 32])
        # (emu2212: a period of 8 or less doesn't move the waveform)
        if not r[0xE1] & (1 << c) or not level or period <= 8 or not any(wave):
            return None
        return wave, level, 69.0 + 12.0 * math.log2(MSX_CLOCK / (32.0 * (period + 1)) / 440.0)

    def flush(self, frame: int, vix: "list[int | None]") -> None:
        for c in range(5):
            now, was = self._now(c), self.was[c]
            self.was[c] = now
            if now is not None:
                self.heard.add(c)
            v = vix[c]
            if v is None or self.out is None:
                continue
            if now is None:
                if was is not None:
                    self.out.off(v, frame)
                continue
            wave, level, key = now
            if was is None or wave != was[0] or level - was[1] >= s98.RISE:
                n = self.waves.setdefault(wave, len(self.waves) + 1)
                inst = self.out.inst(("scc", wave), f"SCC wave {n:02d}")
                self.out.on(v, frame, key, inst, s98._vel_db(20 * math.log10(15 / level)))
            elif abs(key - was[2]) > 1e-6:
                self.out.pitch(v, frame, key)


def _scc_run(changes: list, scc: _Scc, vix: "list[int | None]", frame_of) -> None:
    """``changes`` (in order) into ``scc``, flushed at the end of each burst
    (``frame_of``: a log frame → the frame a note is placed at)."""
    i, n = 0, len(changes)
    while i < n:
        t = changes[i][0]
        while i < n and changes[i][0] == t:
            scc.write(changes[i][1], changes[i][2])
            i += 1
        scc.flush(frame_of(t), vix)


# ── what a song plays ───────────────────────────────────────────────────────

def _keys_drums(opll: list) -> bool:
    """Does a key-on bit of channel 7, 8 or 9 ever go on in rhythm mode?
    (emu2413 then keys those channels' drums — which the S98 reader takes
    for FM notes: the rhythm's stem tells whether they sound.)"""
    regs = [0] * 64
    for _f, r, v in opll:
        if 0 <= r < 64:
            if regs[0x0E] & 0x20 and 0x26 <= r <= 0x28 and v & 0x10 and not regs[r] & 0x10:
                return True
            regs[r] = v
            if r == 0x0E and v & 0x20:
                if any(regs[c] & 0x10 for c in (0x26, 0x27, 0x28)):
                    return True
    return False


def heard(log: Log) -> "list[Voice]":
    """The voices the song makes audible at some point (the others are
    silent all through)."""
    psg, opll, scc = bursts(log)
    found: "set[Voice]" = set()
    vs = all_voices(log)
    if psg or opll:
        sl = s98.read(s98_log(log, psg, opll))
        hs = {(x.dev, x.kind, x.index) for x in s98.heard(sl)}
        if _keys_drums(opll):
            hs.add((1, "rhythm", 0x1F))
        for v in vs:
            if v.chip != SCC:
                x = _s98_voice(v)
                if (x.dev, x.kind, x.index) in hs:
                    found.add(v)
    if scc:
        s = _Scc(None)
        _scc_run(scc, s, [None] * 5, lambda f: f)
        found |= {v for v in vs if v.chip == SCC and v.index in s.heard}
    return [v for v in vs if v in found]


def notes(log: Log, vs: "list[Voice]", *, rate: int, frames: int
          ) -> "tuple[timeline.Notes, list[str]]":
    """The notes of the voices ``vs`` (frames at ``rate``) and the
    instruments' names (a note's ``inst`` indexes them; its ``vol`` the
    velocity, 1 … 127)."""
    psg, opll, scc = bursts(log)
    out = timeline.Notes(len(vs), [[] for _ in vs], [[] for _ in vs])
    labels: "list[str]" = []
    chip_vs = [(i, v) for i, v in enumerate(vs) if v.chip != SCC]
    if chip_vs and (psg or opll):
        sl = s98.read(s98_log(log, psg, opll))
        got, labels = s98.notes(sl, [_s98_voice(v) for _i, v in chip_vs], rate=rate, frames=frames)
        for k, (i, _v) in enumerate(chip_vs):
            out.ons[i], out.offs[i] = got.ons[k], got.offs[k]
    scc_vs = [(i, v) for i, v in enumerate(vs) if v.chip == SCC]
    if scc_vs and scc:
        o = s98._Out(len(scc_vs))
        vix: "list[int | None]" = [None] * 5
        for k, (_i, v) in enumerate(scc_vs):
            vix[v.index] = k
        _scc_run(scc, _Scc(o), vix, lambda f: int(f * rate / log.rate))
        got = o.finish(frames, rate)
        base = len(labels)
        labels = labels + o.labels
        for k, (i, _v) in enumerate(scc_vs):
            out.ons[i] = [timeline.Note(n.frame, n.note, n.inst + base, n.vol) for n in got.ons[k]]
            out.offs[i] = got.offs[k]
    return out, labels
