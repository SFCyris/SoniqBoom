# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An S98 register log (PC-98, X68000, MSX … FM and PSG music) for a Logic
Pro project (``api/deep_s98.py``): its voices, each alone, and their notes.

An S98 file is a header — version, the timer (seconds a *sync* lasts),
version 3's device list (chip type, clock, pan) — and a dump of register
writes: a byte ``device × 2 + port``, the register, the value; ``FF`` one
sync, ``FE`` + a 7-bit little-endian count n for n + 2 syncs, ``FD`` the
end (``metadata.s98_seconds`` reads the same).  A file of version 0 to 2
without a device list is one YM2608 at 7.9872 MHz.

**Voices.**  ``mute`` rewrites the log so that one voice alone sounds: the
other voices' key-ons are cleared (the SSG's and the PSG's volumes set to 0,
the rhythm's and the ADPCM's starts cleared …) and nothing else changes — the
waits, the patches, the timers and the ADPCM memory writes stay — so every
copy plays exactly as long as the file, and the voices played one by one add
up to the file played whole (per chip type: ``CHIPS``).  An OPL's and an
OPLL's five rhythm-mode drums are one voice ("Rhythm"): they share operators
(and their phases) with each other and with channels 7-9, so drums alone
don't add up to the mix.  What isn't told apart: an OPM's CSM key-ons (all
eight channels at once: in every voice of the chip), an OPL3's
four-operator voice (its first channel's), a channel 7-9 note keyed with its
drum's bit in rhythm mode (the channel's).

**Notes** (``notes``): a key-on (OPN / OPNA / OPN2 register 28, OPM 08, OPLL
20-28, OPL B0-B8) with the channel's frequency at the end of that sync, its
velocity the level of the operators that are heard (the algorithm says
which), its instrument the channel's operator registers then (``Patch 01``
…; an OPLL's built-in instruments by name); a held note whose frequency moves
to another key and stays (``HOLD_S``) is a new note.  (An OPN's channel 3
in its special mode, each operator at a frequency of its own: one voice,
its notes at the fourth operator's frequency.)  An FM note's key is the
channel's frequency: a patch whose carriers multiply it (MUL 2, 4 …) sounds
that much higher — its recordings, made at the note's key, sound as it does.  An SSG / PSG / DCSG
voice has no key: a note is where it becomes audible, where its level jumps
up, where its envelope restarts, or where its pitch jumps and stays — told
apart by what it sounds (``tone`` / ``noise`` / ``tone+noise`` /
``envelope``).  A rhythm drum is a General MIDI drum key; an ADPCM sample a
key from its playback rate (16 kHz is C4), its start address the
instrument.

**Instruments** (``notes``' ``patches``, ``sampling``): each instrument
the notes use, alone, as a log of its own for the same engine — an FM
patch's operator registers with the carriers' level of each velocity
(``FmPatch``), any other sound with the registers a note of the tune at
that key and velocity was played with (``Sound``: an SSG / PSG / DCSG
voice's, a rhythm drum, an ADPCM-B sample after the tune's own memory
writes, an OPLL instrument), an OPL's as the AdLib path records it
(``OplPatch``).  A take of a key and velocity the tune plays has the
registers of the tune's longest note of it and replays the writes the
tune's driver made to its voice while it sounded (its level, pitch and
sound moves); an FM take's operators are released at their fastest just
before it, an SSG / DCSG take's periods written a while before it — each
take starts as the tune's note did (``take_events``).  An instrument a
recording alone wouldn't be — an OPN's channel 3 in its special mode, an
OPL3's two-operator patch where four-operator voices are on — has none.

Stdlib only; pure.
"""
from __future__ import annotations

import bisect
import math
import struct
from dataclasses import dataclass, field
from fractions import Fraction

from soniqboom.core.daw import oplnotes, timeline

# S98 device types → chip
PSG_YM, OPN, OPN2, OPNA, OPM, OPLL, OPL, OPL2, OPL3, PSG_AY, DCSG = 1, 2, 3, 4, 5, 6, 7, 8, 9, 15, 16
CHIPS = {PSG_YM: "YM2149", OPN: "YM2203", OPN2: "YM2612", OPNA: "YM2608", OPM: "YM2151",
         OPLL: "YM2413", OPL: "YM3526", OPL2: "YM3812", OPL3: "YMF262", PSG_AY: "AY-3-8910",
         DCSG: "SN76489"}
# the chip types whose voices ``mute`` tells apart, as proven by zxtune123's
# renders (tests/test_deep_s98.py: real files of YM2608 and YM2149, logs
# written for the others)
MASKED = frozenset(CHIPS)
DEFAULT_CLOCK = 7987200         # (a file without a device list: one YM2608)
HOLD_S = 0.045                  # a held note's pitch that moves and stays this long is a new note
STEP = 0.75                     # semitones from a note's pitch that are another pitch
RISE = 3                        # SSG / DCSG level steps up in one sync that start a new note

# rhythm: OPNA register 10 bits 0-5; OPL / OPLL BD bits 4-0 — (name, General MIDI key)
_OPNA_DRUMS = (("Bass drum", 36), ("Snare drum", 38), ("Top cymbal", 49), ("Hi-hat", 42),
               ("Tom", 45), ("Rim shot", 37))
_OPL_DRUMS = {0x10: ("Bass drum", 36), 0x08: ("Snare drum", 38), 0x04: ("Tom", 45),
              0x02: ("Top cymbal", 49), 0x01: ("Hi-hat", 42)}
_ALL_DRUMS = 0x1F
_OPLL_TONES = ("Violin", "Guitar", "Piano", "Flute", "Clarinet", "Oboe", "Trumpet", "Organ", "Horn",
               "Synthesizer", "Harpsichord", "Vibraphone", "Synth bass", "Acoustic bass",
               "Electric guitar")


@dataclass(frozen=True)
class Device:
    kind: int                   # S98 device type (``CHIPS``)
    clock: int
    pan: int = 0

    @property
    def chip(self) -> str:
        return CHIPS.get(self.kind, f"device type {self.kind}")


@dataclass
class Log:
    raw: bytes
    version: int
    sync: Fraction              # seconds a sync lasts
    devices: "list[Device]"
    dump: int                   # offset of the first command
    loop: int                   # offset the dump loops to (0: none)

    @property
    def supported(self) -> bool:
        return bool(self.devices) and all(d.kind in CHIPS for d in self.devices)


@dataclass(frozen=True)
class Voice:
    dev: int                    # index into ``Log.devices``
    kind: str                   # "fm", "ssg", "rhythm", "adpcm", "dac", "tone", "noise"
    index: int                  # channel / SSG voice / drum bit
    name: str


def read(raw: bytes) -> Log:
    """The log's header.  ValueError for a file that isn't an S98 log."""
    if len(raw) < 0x20 or raw[:3] != b"S98" or raw[3:4] not in (b"0", b"1", b"2", b"3"):
        raise ValueError("not an S98 file")
    version = raw[3] - 0x30
    num, den, _comp, _tag, dump, loop = struct.unpack_from("<6I", raw, 4)
    if not 0x20 <= dump <= len(raw):
        raise ValueError("an S98 dump that starts inside its header")
    if version < 2 or den == 0:
        den = 1000
    devices: "list[Device]" = []
    if version == 3:
        count = struct.unpack_from("<I", raw, 0x1C)[0]
        if 0x20 + 16 * count > dump:
            raise ValueError("an S98 device list past the dump")
        for i in range(count):
            kind, clock, pan = struct.unpack_from("<3I", raw, 0x20 + 16 * i)
            devices.append(Device(kind, clock, pan))
    elif version == 2:
        # (version 2: entries until one of type 0)
        at = 0x20
        while at + 16 <= dump:
            kind, clock, pan = struct.unpack_from("<3I", raw, at)
            if not kind:
                break
            devices.append(Device(kind, clock, pan))
            at += 16
    if not devices:
        devices = [Device(OPNA, DEFAULT_CLOCK)]
    return Log(raw, version, Fraction(num or 10, den), devices, dump,
               loop if dump <= loop < len(raw) else 0)


def writes(log: Log):
    """``(offset of the value byte, sync, device, port, register, value)`` of
    every write, in order, up to the end mark (or the end of the file)."""
    raw, i, end, sync = log.raw, log.dump, len(log.raw), 0
    while i < end:
        c = raw[i]
        if c == 0xFF:
            sync += 1
            i += 1
        elif c == 0xFE:
            i += 1
            n = shift = 0
            while i < end:
                b = raw[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80 or shift > 35:
                    break
            sync += n + 2
        elif c == 0xFD:
            return
        else:
            if i + 2 >= end:
                return
            yield i + 2, sync, c >> 1, c & 1, raw[i + 1], raw[i + 2]
            i += 3


def length(log: Log) -> int:
    """The log's length in syncs (its waits up to the end mark)."""
    raw, i, end, sync = log.raw, log.dump, len(log.raw), 0
    while i < end:
        c = raw[i]
        if c == 0xFF:
            sync += 1
            i += 1
        elif c == 0xFE:
            i += 1
            n = shift = 0
            while i < end:
                b = raw[i]
                i += 1
                n |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80 or shift > 35:
                    break
            sync += n + 2
        elif c == 0xFD:
            break
        else:
            i += 3
    return sync


# ── voices ───────────────────────────────────────────────────────────────────

def _chip_voices(kind: int) -> "list[tuple[str, int, str]]":
    """``(kind, index, name)`` of a chip's voices."""
    fm = lambda n: [("fm", c, f"FM {c + 1}") for c in range(n)]          # noqa: E731
    ssg = lambda pre: [("ssg", c, f"{pre}{'ABC'[c]}") for c in range(3)]  # noqa: E731
    # (an OPL's / OPLL's drums share operators — and their phases — with each
    # other: one voice of all five adds up to the mix, five don't)
    opl_drums = [("rhythm", _ALL_DRUMS, "Rhythm")]
    if kind in (PSG_YM, PSG_AY):
        return ssg("")
    if kind == OPN:
        return fm(3) + ssg("SSG ")
    if kind == OPN2:
        return fm(6) + [("dac", 0, "DAC")]
    if kind == OPNA:
        return (fm(6) + ssg("SSG ") + [("rhythm", b, n) for b, (n, _k) in enumerate(_OPNA_DRUMS)]
                + [("adpcm", 0, "ADPCM")])
    if kind == OPM:
        return fm(8)
    if kind == OPLL:
        return fm(9) + opl_drums
    if kind in (OPL, OPL2):
        return fm(9) + opl_drums
    if kind == OPL3:
        return fm(18) + opl_drums
    if kind == DCSG:
        return [("tone", c, f"Tone {c + 1}") for c in range(3)] + [("noise", 3, "Noise")]
    return []


def voices(log: Log) -> "list[Voice]":
    """Every voice of every device, named by its chip — "YM2608 FM 1"; with
    several chips of a type, "YM2149 #2 A"."""
    out: "list[Voice]" = []
    count: "dict[int, int]" = {}
    for d in log.devices:
        count[d.kind] = count.get(d.kind, 0) + 1
    seen: "dict[int, int]" = {}
    for i, d in enumerate(log.devices):
        seen[d.kind] = seen.get(d.kind, 0) + 1
        chip = d.chip + (f" #{seen[d.kind]}" if count[d.kind] > 1 else "")
        out += [Voice(i, k, x, f"{chip} {n}") for k, x, n in _chip_voices(d.kind)]
    return out


# ── one voice alone ─────────────────────────────────────────────────────────

def _opn_ch(kind: int, code: int) -> "int | None":
    """The FM channel (0-based) of register 28's channel code."""
    if kind == OPN:
        return code & 3 if code & 3 < 3 else None     # (a YM2203 ignores bit 2)
    return {0: 0, 1: 1, 2: 2, 4: 3, 5: 4, 6: 5}.get(code)


def _edit(kind: int, st: dict, port: int, reg: int, val: int,
          keep: "tuple[str, int] | None") -> int:
    """``val`` as the copy that sounds ``keep`` alone of this device writes
    it (None: none of its voices).  ``st``: the device's state (a DCSG's
    latched register), kept by ``_track``."""
    if kind in (PSG_YM, PSG_AY):
        if 8 <= reg <= 10 and keep != ("ssg", reg - 8):
            return 0
        return val
    if kind in (OPN, OPN2, OPNA):
        if port == 0:
            if reg == 0x28:
                ch = _opn_ch(kind, val & 7)
                if ch is not None and keep != ("fm", ch):
                    return val & 0x0F
            elif reg == 0x27 and (val & 0xC0) == 0x80 and keep != ("fm", 2):
                return (val & 0x3F) | 0x40          # (CSM off: channel 3's own frequencies kept)
            elif kind != OPN2 and 8 <= reg <= 10 and keep != ("ssg", reg - 8):
                return 0
            elif kind == OPNA and reg == 0x10 and not val & 0x80:
                return val & ((1 << keep[1]) if keep and keep[0] == "rhythm" else 0)
            elif kind == OPN2 and reg == 0x2A and keep != ("dac", 0):
                return 0x80                         # (the DAC's centre: silence)
        elif kind == OPNA and reg == 0x00 and val & 0x80 and keep != ("adpcm", 0):
            return val & 0x7F
        return val
    if kind == OPM:
        if reg == 0x08 and keep != ("fm", val & 7):
            return val & 0x07
        return val
    if kind == OPLL:
        if 0x20 <= reg <= 0x28 and keep != ("fm", reg - 0x20):
            return val & ~0x10 & 0xFF
        if reg == 0x0E:
            bit = keep[1] if keep and keep[0] == "rhythm" else 0
            return (val & 0xE0) | (val & bit & 0x1F)
        return val
    if kind in (OPL, OPL2, OPL3):
        if 0xB0 <= reg <= 0xB8 and keep != ("fm", port * 9 + reg - 0xB0):
            return val & ~0x20 & 0xFF
        if reg == 0xBD and port == 0:
            bit = keep[1] if keep and keep[0] == "rhythm" else 0
            return (val & 0xE0) | (val & bit & 0x1F)
        return val
    if kind == DCSG:
        if reg != 0:
            return val                              # (a Game Gear's stereo register)
        ch, typ = (val >> 5 & 3, val >> 4 & 1) if val & 0x80 else st.get("latch", (0, 0))
        if typ and keep != (("noise", 3) if ch == 3 else ("tone", ch)):
            return val | 0x0F                       # (the voice's attenuation: off)
        return val
    return val


def _track(kind: int, st: dict, port: int, reg: int, val: int) -> None:
    if kind == DCSG and reg == 0 and val & 0x80:
        st["latch"] = (val >> 5 & 3, val >> 4 & 1)


def mute(log: Log, keep: "Voice | None") -> bytes:
    """The log rewritten so that ``keep`` alone sounds (None: no voice) —
    the same length, the same waits; only values change: key-ons, SSG / PSG
    volumes and DCSG attenuations, rhythm and ADPCM starts, an OPN's CSM
    mode (to channel 3's special mode) and an OPN2's DAC data (to silence)."""
    out = bytearray(log.raw)
    states = [{} for _ in log.devices]
    kinds = [d.kind for d in log.devices]
    for at, _s, dev, port, reg, val in writes(log):
        if dev >= len(kinds):
            continue
        k = (keep.kind, keep.index) if keep is not None and keep.dev == dev else None
        new = _edit(kinds[dev], states[dev], port, reg, val, k)
        _track(kinds[dev], states[dev], port, reg, val)
        if new != val:
            out[at] = new
    return bytes(out)


def opm_csm(log: Log) -> bool:
    """Does the log switch a YM2151's CSM mode on (register 14 bit 7)?  Its
    key-ons, all eight channels' at once, are then in every voice of it."""
    opm = {i for i, d in enumerate(log.devices) if d.kind == OPM}
    return bool(opm) and any(dev in opm and reg == 0x14 and val & 0x80
                             for _a, _s, dev, _p, reg, val in writes(log))


def heard(log: Log) -> "list[Voice]":
    """The voices that the log ever keys on (or makes audible) — the others
    are silent all through."""
    vs = voices(log)
    by_dev: "dict[int, list[Voice]]" = {}
    for v in vs:
        by_dev.setdefault(v.dev, []).append(v)
    found: "set[Voice]" = set()
    states = [{} for _ in log.devices]
    kinds = [d.kind for d in log.devices]
    for _at, _s, dev, port, reg, val in writes(log):
        if dev >= len(kinds):
            continue
        none = _edit(kinds[dev], states[dev], port, reg, val, None)
        if none != val:
            for v in by_dev.get(dev, ()):
                if v not in found and _edit(kinds[dev], states[dev], port, reg, val,
                                            (v.kind, v.index)) != none:
                    found.add(v)
        _track(kinds[dev], states[dev], port, reg, val)
    return [v for v in vs if v in found]


# ── notes ───────────────────────────────────────────────────────────────────

def _vel_db(att: float) -> int:
    """A velocity (1 … 127) of an attenuation in dB: 0 dB is 127, 48 dB 1."""
    return max(1, min(127, round(127 - max(0.0, att) * 126 / 48)))


def _key(hz: float) -> "float | None":
    if not hz or hz <= 0 or not math.isfinite(hz):
        return None
    return 69.0 + 12.0 * math.log2(hz / 440.0)


class _Out:
    """Per voice: ``(frame, what, key, inst, vel)`` — what "on" / "off" /
    "pitch" — made into notes by ``finish``."""

    def __init__(self, n: int, patches: "dict | None" = None) -> None:
        self.patches = patches
        self.ev: "list[list[tuple]]" = [[] for _ in range(n)]
        self.done: "list[list[timeline.Note]]" = [[] for _ in range(n)]
        self.offs: "list[list[int]]" = [[] for _ in range(n)]
        self.insts: "dict[tuple, int]" = {}
        self.labels: "list[str]" = []
        self._fm = 0
        self._count: "dict[str, int]" = {}
        # (for ``patches``: inst → (key, velocity) → the registers the longest note of it
        # was played with, and the writes to its voice while it sounded — (seconds after its
        # start, port, register, value))
        self.snaps: "dict[int, dict[tuple[int, int], tuple]]" = {}
        self.moves: "dict[int, dict[tuple[int, int], list]]" = {}
        self._best: "dict[tuple[int, int, int], int]" = {}     # (inst, key, velocity) → its frames
        self.bad: "set[int]" = set()            # (instruments a recording alone wouldn't be)

    def inst(self, fp: tuple, label: "str | None" = None, *, count: str = "",
             suffix: str = "") -> int:
        """The instrument of fingerprint ``fp``: named ``label``, else "Patch
        NN" (``count``: "<count> NN", numbered apart) — ``suffix`` after it."""
        i = self.insts.get(fp)
        if i is None:
            i = self.insts[fp] = len(self.labels)
            if label is None and count:
                self._count[count] = self._count.get(count, 0) + 1
                label = f"{count} {self._count[count]:02d}"
            elif label is None:
                self._fm += 1
                label = f"Patch {self._fm:02d}"
            self.labels.append(label + suffix)
        return i

    def on(self, v: int, frame: int, key: "float | None", inst: int, vel: int,
           snap: "tuple | None" = None, moves: "list | None" = None) -> None:
        self.ev[v].append((frame, "on", key, inst, vel, snap, moves))

    def off(self, v: int, frame: int) -> None:
        self.ev[v].append((frame, "off", None, 0, 0, None, None))

    def pitch(self, v: int, frame: int, key: "float | None", snap: "tuple | None" = None,
              moves: "list | None" = None) -> None:
        if key is not None:
            self.ev[v].append((frame, "pitch", key, 0, 0, snap, moves))

    def _keep(self, made: list, ons: list, offs: list, frames: int, rate: int) -> None:
        """Of each instrument's notes of a key and velocity (``made``: (note,
        its registers, its voice's writes) of one voice), the longest's."""
        if self.patches is None:
            return
        offs = sorted(offs)
        starts = [n.frame for n in ons]
        best = self._best
        for note, snap, moves in made:
            j = bisect.bisect_right(starts, note.frame)
            end = starts[j] if j < len(starts) else frames
            o = bisect.bisect_right(offs, note.frame)
            if o < len(offs):
                end = min(end, offs[o])
            k = (note.inst, note.note - 1, note.vol)
            if snap is None or end - note.frame <= best.get(k, -1):
                continue                                # (its registers and its moves: one note's)
            best[k] = end - note.frame
            self.snaps.setdefault(note.inst, {})[k[1:]] = snap
            self.moves.setdefault(note.inst, {})[k[1:]] = [
                ((f - note.frame) / rate, port, reg, val) for f, port, reg, val in (moves or ())
                if note.frame < f < end]

    def finish(self, frames: int, rate: int) -> timeline.Notes:
        n = len(self.ev)
        out = timeline.Notes(n, [[] for _ in range(n)], [[] for _ in range(n)])
        hold = max(1, int(HOLD_S * rate))
        for v, evs in enumerate(self.ev):
            evs = [e for e in evs if e[0] < frames]
            count = len(evs)
            ons: "list[timeline.Note]" = []
            made: "list[tuple]" = []     # (note, its registers, its voice's writes)
            cur = prev = None            # (the note's pitch; the pitch written last)
            inst = vel = 0
            open_ = False
            for i, (frame, what, key, ins, vl, snap, moves) in enumerate(evs):
                if what == "on":
                    if key is None:
                        # (no frequency yet: the first one written soon after, else C4)
                        nxt = evs[i + 1] if i + 1 < count else None
                        if nxt is not None and nxt[1] == "pitch" and nxt[0] - frame < hold:
                            key, snap = nxt[2], nxt[5] if nxt[5] is not None else snap
                        else:
                            key = 60.0
                    if ons and ons[-1].frame == frame and ons[-1].inst == ins:
                        ons.pop()                       # (two key-ons at one place: the later)
                        made.pop()
                    ons.append(timeline.Note(frame, _midi(key) + 1, ins, vl))
                    made.append((ons[-1], snap, moves))
                    cur = prev = key
                    inst, vel, open_ = ins, vl, True
                elif what == "off":
                    if open_:
                        out.offs[v].append(frame)
                    open_ = False
                elif open_ and cur is not None:
                    if abs(key - cur) >= STEP and (prev is None or abs(key - prev) >= STEP):
                        stays, j = True, i + 1
                        while j < count and evs[j][0] - frame < hold:
                            if evs[j][1] != "pitch" or abs(evs[j][2] - key) >= STEP:
                                stays = False
                                break
                            j += 1
                        if stays and frames - frame >= hold:
                            ons.append(timeline.Note(frame, _midi(key) + 1, inst, vel))
                            made.append((ons[-1], snap, moves))
                            cur = key
                    prev = key
            ons += self.done[v]
            ons.sort(key=lambda x: x.frame)
            out.ons[v] = ons
            out.offs[v] = sorted(out.offs[v] + [f for f in self.offs[v] if f < frames])
            self._keep(made, ons, out.offs[v], frames, rate)
        return out


def _midi(key: float) -> int:
    return max(0, min(127, round(key)))


class _SSG:
    """An SSG / PSG (AY-3-8910, YM2149, the OPN's and OPNA's): three voices,
    registers 0-13.  ``div``: the chip clock over the tone generator's
    (a tone of period P sounds at clock / (div · P))."""

    def __init__(self, out: _Out, clock: float, div: float, owner: "_Chip") -> None:
        self.out, self.clock, self.div, self.owner = out, clock, div, owner
        self.regs = [0] * 16
        self.dirty = False
        self.restart = False
        self.was = [None, None, None]           # (sound, level, key) of an audible voice

    def _snap(self, c: int) -> tuple:
        """Voice ``c``'s registers now, for ``Sound`` ("ssg"): tone period,
        noise period, mixer (its bits of the voice, as voice A's), level,
        envelope period and shape."""
        r = self.regs
        mix = (r[7] >> c & 1) | (r[7] >> c & 8) | (r[7] & 0xC0) | 0x36
        return (r[2 * c] | (r[2 * c + 1] & 0x0F) << 8, r[6] & 0x1F, mix, r[8 + c] & 0x1F,
                r[11] | r[12] << 8, r[13] & 0x0F)

    def write(self, reg: int, val: int) -> None:
        if reg < 16:
            self.regs[reg] = val
            self.dirty = True
            if reg == 13:
                self.restart = True

    def _now(self, c: int) -> "tuple[str, int, float | None] | None":
        r = self.regs
        vol = r[8 + c]
        env, level = bool(vol & 0x10), vol & 0x0F
        tone, noise = not r[7] & (1 << c), not r[7] & (8 << c)
        if env:
            sound = "envelope"
        elif not level or not (tone or noise):
            return None
        else:
            sound = "tone+noise" if tone and noise else "tone" if tone else "noise"
        period = r[2 * c] | (r[2 * c + 1] & 0x0F) << 8
        key = None
        if tone and period:
            key = _key(self.clock / (self.div * period))
        elif env and not tone and not noise:
            ep, shape = r[11] | r[12] << 8, r[13] & 0x0F
            if ep and shape in (8, 10, 12, 14):
                key = _key(self.clock / (self.div * 16 * ep * (2 if shape in (10, 14) else 1)))
        elif noise and r[6] & 0x1F:
            key = _key(self.clock / (self.div * (r[6] & 0x1F)))
        return sound, 16 if env else level, key

    def flush(self, frame: int, vix: "list[int | None]") -> None:
        """``vix``: the three voices' indices among those read (None: not read)."""
        if not self.dirty:
            return
        for c in range(3):
            v = vix[c]
            now, was = self._now(c), self.was[c]
            self.was[c] = now
            if v is None:
                continue
            if now is None:
                if was is not None:
                    self.out.off(v, frame)
            else:
                sound, level, key = now
                start = (was is None or sound != was[0]
                         or (sound == "envelope" and self.restart)
                         or (sound != "envelope" and level - was[1] >= RISE))
                if start:
                    inst = self.owner._inst(("ssg", sound), sound)
                    self.owner._recipe(inst, "ssg")
                    vel = 127 if level > 15 else _vel_db((15 - level) * 3.0)
                    self.owner._on(v, frame, key, inst, vel, self._snap(c))
                elif key is not None and (was[2] is None or abs(key - was[2]) > 1e-6):
                    self.owner._pitch(v, frame, key, self._snap(c))
        self.dirty = self.restart = False


# OPN operator register offsets S1, S3, S2, S4 (+0, +4, +8, +C) — the carriers by algorithm
_OPN_SLOTS = (0x0, 0x4, 0x8, 0xC)
_OPN_CARRIERS = {0: (0xC,), 1: (0xC,), 2: (0xC,), 3: (0xC,), 4: (0x8, 0xC),
                 5: (0x4, 0x8, 0xC), 6: (0x4, 0x8, 0xC), 7: (0x0, 0x4, 0x8, 0xC)}
# OPM operator register offsets M1, M2, C1, C2 (+0, +8, +16, +24) — the carriers by algorithm
_OPM_CARRIERS = {0: (24,), 1: (24,), 2: (24,), 3: (24,), 4: (16, 24),
                 5: (8, 16, 24), 6: (8, 16, 24), 7: (0, 8, 16, 24)}


class _Chip:
    """One device's registers and notes.  ``first``: its first voice's index
    among all; ``idx``: (kind, index) → voice index."""

    def __init__(self, dev: Device, out: _Out, idx: "dict[tuple[str, int], int]",
                 rate: int, tag: str = "") -> None:
        self.dev, self.out, self.idx = dev, out, idx
        # (a log of chips of several types or clocks: their instruments told apart by chip)
        self.tag = tag
        self.regs = [[0] * 256, [0] * 256]
        self.pending: "list[tuple]" = []
        self.dirty: "set[int]" = set()
        self.keys: "dict[int, float | None]" = {}       # channel sounding → its pitch
        self.slots: "dict[int, int]" = {}
        self.kind = dev.kind
        self.rate = rate
        clock = float(dev.clock or DEFAULT_CLOCK)
        self.clock = clock
        self.sel = 2                                    # (OPN prescaler: ÷6 after reset)
        self.ssg = None
        if dev.kind in (PSG_YM, PSG_AY):
            # (libvgm plays an S98 PSG at half the clock the file states: a
            # YM2149 of 3.9936 MHz with its clock divider on)
            self.ssg = _SSG(out, clock, 32.0, self)
        elif dev.kind in (OPN, OPNA):
            self.ssg = _SSG(out, clock, self._ssg_div(), self)
        self.adpcm_on = False
        # (an OPNA's ADPCM-B memory writes so far — for ``Sound`` "adpcm", which plays them first)
        self.adpcm_mem: "list[tuple[int, int, int]]" = []
        self.opl3_4op = False
        self.recs: "dict[int, list]" = {}             # (voice → its note's writes: ``_move``)
        self.lfo = [0, 0x80]                            # (an OPM's AMD and PMD: both register 19)
        self.writes: "list[tuple[int, int, int]]" = []  # (an OPL's: for ``oplnotes``)
        self.latch = (0, 0)
        self.dcsg = [0x3FF if c < 3 else 0 for c in range(4)] + [15] * 4   # periods / noise, att
        self.dcsg_dirty = False
        self.dcsg_was: "list[tuple | None]" = [None] * 4

    # ── OPN family ──
    def _pre(self) -> int:
        return 2 if self.kind in (OPNA, OPN2) else 1

    def _fs(self) -> float:
        if self.kind == OPM:
            return self.clock / 64.0
        return self.clock / ({0: 24, 1: 24, 2: 72, 3: 36}[self.sel] * self._pre())

    def _ssg_div(self) -> float:
        # (measured against zxtune123's renders of a YM2203 after 2D, 2E, 2F, 2F + 2E)
        return {0: 1, 1: 1, 2: 4, 3: 2}[self.sel] * self._pre() * 8.0

    def _v(self, kind: str, i: int) -> "int | None":
        return self.idx.get((kind, i))

    def _inst(self, fp: tuple, label: "str | None" = None, count: str = "") -> int:
        return self.out.inst((self.tag,) + fp if self.tag else fp, label, count=count,
                             suffix=f" ({self.tag})" if self.tag else "")

    def _on(self, v: int, frame: int, key: "float | None", inst: int, vel: int,
            snap: "tuple | None" = None) -> None:
        moves = None
        if self.out.patches is not None:
            moves = self.recs[v] = []           # (its voice's writes from here: ``_move``)
        self.out.on(v, frame, key, inst, vel, snap, moves)

    def _pitch(self, v: int, frame: int, key: "float | None", snap: "tuple | None" = None) -> None:
        self.out.pitch(v, frame, key, snap, self.recs.get(v))

    def _move(self, port: int, reg: int, val: int, frame: int) -> None:
        """A write, into the moves of the note each voice it changes plays —
        as that voice's instrument is recorded: on an FM chip's first
        channel (an OPM's: as on channel 1), an SSG's voice A, a DCSG's
        tone 1 (its noise as it is), the registers its voices share as they
        are."""
        k, recs = self.kind, self.recs
        out: "list[tuple[int, tuple[int, int, int]]]" = []      # (voice, the write)
        if k in (PSG_YM, PSG_AY) or (k in (OPN, OPNA) and port == 0 and reg < 0x10):
            for c in range(3):
                v = self._v("ssg", c)
                if v is None or v not in recs:
                    continue
                if reg in (6, 11, 12, 13):
                    out.append((v, (0, reg, val)))
                elif reg == 7:
                    out.append((v, (0, 7, (val >> c & 1) | (val >> c & 8) | (val & 0xC0) | 0x36)))
                elif reg < 6 and reg >> 1 == c:
                    out.append((v, (0, reg & 1, val)))
                elif reg == 8 + c:
                    out.append((v, (0, 8, val)))
        elif k in (OPN, OPN2, OPNA):
            if (0x30 <= reg <= 0x9F or 0xA0 <= reg <= 0xA2 or 0xA4 <= reg <= 0xA6
                    or 0xB0 <= reg <= 0xB2 or 0xB4 <= reg <= 0xB6) and reg & 3 != 3:
                out.append((self._v("fm", (port & 1) * 3 + (reg & 3)), (0, reg & ~3, val)))
            elif port == 0 and reg == 0x22:
                out += [(v, (0, reg, val)) for v in recs]
        elif k == OPM:
            if reg >= 0x20:
                out.append((self._v("fm", reg & 7), (0, reg & ~7, val)))
            elif reg in (0x0F, 0x18, 0x19, 0x1B):
                out += [(v, (0, reg, val & 3 if reg == 0x1B else val)) for v in recs]
        elif k == OPLL:
            if 0x10 <= reg <= 0x38 and reg & 0x0F <= 8:
                out.append((self._v("fm", reg & 0x0F), (0, reg & 0xF0, val)))
            elif reg < 8:
                out += [(v, (0, reg, val)) for v in recs]
        elif k == DCSG and reg == 0:
            ch, typ = (val >> 5 & 3, val >> 4 & 1) if val & 0x80 else self.latch
            # (the register it sets, written whole — a latch, and a data byte for a tone's
            # high bits —: a take's own writes latch others between the tune's latch and data)
            if typ or ch == 3:
                now = val & (15 if typ or val & 0x80 else 7)
                ws = [0x80 | typ << 4 | now]
            else:
                per = self.dcsg[ch]
                per = (per & 0x3F0) | (val & 15) if val & 0x80 else (per & 15) | (val & 0x3F) << 4
                ws = [0x80 | (per & 15), per >> 4 & 0x3F]
            if ch < 3:
                out += [(self._v("tone", ch), (0, 0, w)) for w in ws]
            if ch == 3 or (ch == 2 and not typ):
                out += [(self._v("noise", 3), (0, 0, w | (ch << 5 if i == 0 else 0)))
                        for i, w in enumerate(ws)]
        for v, w in out:
            moves = recs.get(v)
            if moves is not None:
                moves.append((frame,) + w)

    def _recipe(self, inst: int, what: str, drums: bool = False) -> None:
        """Instrument ``inst`` — a sound of this chip's other than an FM
        patch — to be recorded alone (``Sound``): first heard here."""
        pats = self.out.patches
        if pats is None or inst in pats:
            return
        mem = (self.adpcm_mem, len(self.adpcm_mem)) if what == "adpcm" else None
        pats[inst] = Sound(what, self.kind, int(self.clock), sel=self.sel, drums=drums, mem=mem)

    def _opn_key(self, ch: int) -> "float | None":
        port, c = divmod(ch, 3)
        r = self.regs[port]
        fnum = r[0xA0 + c] | (r[0xA4 + c] & 7) << 8
        block = r[0xA4 + c] >> 3 & 7
        return _key(fnum * (1 << block) * self._fs() / 2 ** 21) if fnum else None

    def _opn_patch(self, ch: int) -> "tuple[tuple, int]":
        port, c = divmod(ch, 3)
        r = self.regs[port]
        alg = r[0xB0 + c] & 7
        car = _OPN_CARRIERS[alg]
        fp = ["opn", r[0xB0 + c] & 0x3F, r[0xB4 + c] & 0x37]
        for o in _OPN_SLOTS:
            fp += [r[0x30 + o + c] & 0x7F, -1 if o in car else r[0x40 + o + c] & 0x7F,
                   r[0x50 + o + c], r[0x60 + o + c], r[0x70 + o + c] & 0x1F, r[0x80 + o + c],
                   r[0x90 + o + c] & 0x0F]
        tl = min(r[0x40 + o + c] & 0x7F for o in car)
        return tuple(fp), _vel_db(tl * 0.75)

    def _opm_key(self, ch: int) -> "float | None":
        r = self.regs[0]
        kc, kf = r[0x28 + ch], r[0x30 + ch] >> 2
        note = {0: 0, 1: 1, 2: 2, 4: 3, 5: 4, 6: 5, 8: 6, 9: 7, 10: 8, 12: 9, 13: 10, 14: 11}.get(kc & 15)
        if note is None:
            note = (kc & 15) * 3 // 4
        # (KC octave 4, note A — code 10 — is 440 Hz at 3.579545 MHz)
        return 13 + 12 * (kc >> 4 & 7) + note + kf / 64 + 12 * math.log2(self.clock / 3579545.0)

    def _opm_patch(self, ch: int) -> "tuple[tuple, int]":
        r = self.regs[0]
        alg = r[0x20 + ch] & 7
        car = _OPM_CARRIERS[alg]
        fp = ["opm", r[0x20 + ch] & 0x3F, r[0x38 + ch] & 0x73]
        for o in (0, 8, 16, 24):
            s = o + ch
            fp += [r[0x40 + s] & 0x7F, -1 if o in car else r[0x60 + s] & 0x7F, r[0x80 + s],
                   r[0xA0 + s], r[0xC0 + s], r[0xE0 + s]]
        if ch == 7 and r[0x0F] & 0x80:
            fp += [r[0x0F]]                             # (noise: channel 8's last operator)
        tl = min(r[0x60 + o + ch] & 0x7F for o in car)
        return tuple(fp), _vel_db(tl * 0.75)

    def _opll_key(self, ch: int) -> "float | None":
        r = self.regs[0]
        fnum = r[0x10 + ch] | (r[0x20 + ch] & 1) << 8
        block = r[0x20 + ch] >> 1 & 7
        return _key(fnum * (self.clock / 72) / 2 ** (19 - block)) if fnum else None

    def write(self, port: int, reg: int, val: int, frame: int) -> None:
        if self.recs:
            self._move(port, reg, val, frame)
        k = self.kind
        r = self.regs[port & 1]
        old = r[reg]
        if k in (PSG_YM, PSG_AY):
            self.ssg.write(reg, val)
        elif k in (OPN, OPN2, OPNA):
            if port == 0 and reg < 0x10 and k != OPN2:
                self.ssg.write(reg, val)
            elif port == 0 and reg in (0x2D, 0x2E, 0x2F) and k != OPN2:   # (a YM2612 has none)
                self.sel = (self.sel | 2) if reg == 0x2D else (self.sel | 1) if reg == 0x2E else 0
                if self.ssg is not None:
                    self.ssg.div = self._ssg_div()
            elif port == 0 and reg == 0x28:
                ch = _opn_ch(k, val & 7)
                if ch is not None:
                    new, was = val >> 4, self.slots.get(ch, 0)
                    if was and not new:
                        self._off(("fm", ch), ch, frame)
                    elif new & ~was:
                        self.pending.append(("fm", ch))
                    self.slots[ch] = new
            elif k == OPNA and port == 0 and reg == 0x10:
                if val & 0x80:
                    for b in range(6):
                        if val & (1 << b):
                            v = self._v("rhythm", b)
                            if v is not None:
                                self.out.off(v, frame)
                else:
                    self.pending += [("rhythm", b) for b in range(6) if val & (1 << b)]
            elif k == OPNA and port == 1 and reg == 0x00:
                if val & 0x80:
                    self.pending.append(("adpcm", 0))
                    self.adpcm_on = True
                elif self.adpcm_on:
                    v = self._v("adpcm", 0)
                    if v is not None:
                        self.out.off(v, frame)
                    self.adpcm_on = False
                if self.out.patches is not None:
                    self.adpcm_mem.append((1, 0, val & 0x7F))
            elif k == OPNA and port == 1 and reg <= 0x0D:
                if self.out.patches is not None:
                    self.adpcm_mem.append((1, reg, val))
            elif 0xA0 <= reg <= 0xA6 and (reg & 3) != 3:
                self.dirty.add((port & 1) * 3 + (reg & 3))
        elif k == OPM:
            if reg == 0x08:
                ch, new = val & 7, val >> 3 & 15
                was = self.slots.get(ch, 0)
                if was and not new:
                    self._off(("fm", ch), ch, frame)
                elif new & ~was:
                    self.pending.append(("fm", ch))
                self.slots[ch] = new
            elif 0x28 <= reg <= 0x37:
                self.dirty.add(reg & 7)
            elif reg == 0x19:
                self.lfo[val >> 7] = val
        elif k == OPLL:
            if 0x20 <= reg <= 0x28:
                ch = reg - 0x20
                if val & 0x10 and not old & 0x10:
                    self.pending.append(("fm", ch))
                elif old & 0x10 and not val & 0x10:
                    self._off(("fm", ch), ch, frame)
                elif (val ^ old) & 0x0F:
                    self.dirty.add(ch)
            elif 0x10 <= reg <= 0x18:
                self.dirty.add(reg - 0x10)
            elif reg == 0x0E and val & 0x20:
                for b in (0x10, 0x08, 0x04, 0x02, 0x01):
                    if val & b and not (old & 0x20 and old & b):
                        self.pending.append(("rhythm", b))
        elif k in (OPL, OPL2, OPL3):
            self.writes.append((frame, (port & 1) << 8 | reg, val))
            if k == OPL3 and port & 1 and reg == 0x04 and val & 0x3F:
                self.opl3_4op = True                    # (four-operator voices: not recorded alone)
        elif k == DCSG and reg == 0:
            if val & 0x80:
                self.latch = (val >> 5 & 3, val >> 4 & 1)
                ch, typ = self.latch
                if typ:
                    self.dcsg[4 + ch] = val & 15
                elif ch == 3:
                    self.dcsg[3] = val & 7
                else:
                    self.dcsg[ch] = (self.dcsg[ch] & 0x3F0) | (val & 15)
            else:
                ch, typ = self.latch
                if typ:
                    self.dcsg[4 + ch] = val & 15
                elif ch == 3:
                    self.dcsg[3] = val & 7
                else:
                    self.dcsg[ch] = (self.dcsg[ch] & 15) | (val & 0x3F) << 4
            self.dcsg_dirty = True
        r[reg] = val

    def _keep(self, inst: int, ch: int, vel: int) -> "tuple | None":
        """An FM patch's registers (channel ``ch``'s now, as on channel 1 —
        an OPM's noise channel: 8) and the carriers' levels of ``vel``; the
        carriers' levels now (the note's own: a snapshot)."""
        pats = self.out.patches
        if pats is None:
            return None
        k = self.kind
        if k == OPM:
            r, at = self.regs[0], (7 if ch == 7 and self.regs[0][0x0F] & 0x80 else 0)
            car = _OPM_CARRIERS[r[0x20 + ch] & 7]
            p = pats.get(inst)
            if p is None:
                regs = [(0, 0x18, r[0x18]), (0, 0x19, self.lfo[0]), (0, 0x19, self.lfo[1]),
                        (0, 0x1B, r[0x1B] & 3), (0, 0x0F, r[0x0F]),
                        (0, 0x20 + at, r[0x20 + ch] | 0xC0), (0, 0x38 + at, r[0x38 + ch])]
                regs += [(0, b + o + at, r[b + o + ch]) for o in (0, 8, 16, 24)
                         for b in (0x40, 0x60, 0x80, 0xA0, 0xC0, 0xE0) if not (b == 0x60 and o in car)]
                p = pats[inst] = FmPatch(k, int(self.clock), at, regs,
                                         slots=self.slots.get(ch, 15) or 15)
            p.levels.setdefault(vel, [(0, 0x60 + o + at, r[0x60 + o + ch] & 0x7F) for o in car])
            return (tuple((0, 0x60 + o, r[0x60 + o + ch] & 0x7F) for o in car)
                    + ((0, 0x28, r[0x28 + ch]), (0, 0x30, r[0x30 + ch])))
        port, c = divmod(ch, 3)
        r = self.regs[port]
        car = _OPN_CARRIERS[r[0xB0 + c] & 7]
        p = pats.get(inst)
        if p is None:
            regs = [(0, 0x22, self.regs[0][0x22])] if k != OPN else []
            regs += [(0, 0xB0, r[0xB0 + c]), (0, 0xB4, (r[0xB4 + c] & 0x37) | 0xC0)]
            regs += [(0, b + o, r[b + o + c]) for o in _OPN_SLOTS
                     for b in (0x30, 0x40, 0x50, 0x60, 0x70, 0x80, 0x90) if not (b == 0x40 and o in car)]
            p = pats[inst] = FmPatch(k, int(self.clock), 0, regs, sel=self.sel,
                                     slots=self.slots.get(ch, 15) or 15)
        p.levels.setdefault(vel, [(0, 0x40 + o, r[0x40 + o + c] & 0x7F) for o in car])
        # (its frequency as the tune writes it: the block sets the key scaling's rates)
        return (tuple((0, 0x40 + o, r[0x40 + o + c] & 0x7F) for o in car)
                + ((0, 0xA4, r[0xA4 + c]), (0, 0xA0, r[0xA0 + c])))

    def _off(self, key: "tuple[str, int]", ch: int, frame: int) -> None:
        self.pending = [p for p in self.pending if p != key]
        self.keys.pop(ch, None)
        v = self._v(*key)
        if v is not None:
            self.out.off(v, frame)

    def flush(self, frame: int) -> None:
        """The end of a sync: the notes keyed in it, at its registers."""
        k = self.kind
        if self.ssg is not None:
            self.ssg.flush(frame, [self._v("ssg", c) for c in range(3)])
        if k == DCSG:
            self._dcsg_flush(frame)
        for kind, i in self.pending:
            v = self._v(kind, _ALL_DRUMS if kind == "rhythm" and k != OPNA else i)
            if v is None:
                continue
            if kind == "fm":
                if k in (OPN, OPN2, OPNA):
                    fp, vel = self._opn_patch(i)
                    key = self._opn_key(i)
                    inst = self._inst(fp)
                    snap = self._keep(inst, i, vel)
                    if i == 2 and self.regs[0][0x27] & 0xC0:
                        self.out.bad.add(inst)          # (channel 3's special mode, CSM)
                elif k == OPM:
                    fp, vel = self._opm_patch(i)
                    key = self._opm_key(i)
                    inst = self._inst(fp)
                    snap = self._keep(inst, i, vel)
                else:                                   # (OPLL)
                    r = self.regs[0]
                    tone = r[0x30 + i] >> 4
                    rhythm = r[0x0E] & 0x20 and i >= 6
                    if rhythm:
                        continue                        # (rhythm mode: channels 7-9 are the drums)
                    inst = (self._inst(("opll", tone), _OPLL_TONES[tone - 1]) if tone
                            else self._inst(("opll", 0) + tuple(r[0:8])))
                    self._recipe(inst, "opll")
                    vel = _vel_db((r[0x30 + i] & 15) * 3.0)
                    key = self._opll_key(i)
                    snap = self._opll_snap(i)
                self.keys[i] = key
                self._on(v, frame, key, inst, vel, snap)
            elif kind == "rhythm":
                if k == OPNA:
                    name, gm = _OPNA_DRUMS[i]
                    r = self.regs[0]
                    att = (31 - (r[0x18 + i] & 0x1F)) * 0.75 + (63 - (r[0x11] & 0x3F)) * 0.75
                else:                                   # (OPLL)
                    name, gm = _OPL_DRUMS[i]
                    r = self.regs[0]
                    lv = {0x10: r[0x36] & 15, 0x08: r[0x37] & 15, 0x01: r[0x37] >> 4,
                          0x04: r[0x38] >> 4, 0x02: r[0x38] & 15}[i]
                    att = lv * 3.0
                inst = self._inst(("drum", name), name)
                self._recipe(inst, "rhythm" if k == OPNA else "opll-drum", drums=True)
                snap = ((i, r[0x11], r[0x18 + i]) if k == OPNA
                        else (i, r[0x36], r[0x37], r[0x38], r[0x16], r[0x17], r[0x18])
                        + tuple(r[x] & 0x2F for x in (0x26, 0x27, 0x28)))     # (key bits off)
                self._on(v, frame, float(gm), inst, _vel_db(att), snap)
            elif kind == "adpcm":
                r = self.regs[1]
                dn = r[0x09] | r[0x0A] << 8
                hz = dn * (self.clock / 144) / 65536
                key = 60 + 12 * math.log2(hz / 16000) if hz > 0 else 60.0
                start = r[0x02] | r[0x03] << 8
                inst = self._inst(("adpcm", start), count="ADPCM sample")
                self._recipe(inst, "adpcm")
                lvl = r[0x0B]
                att = -20 * math.log10(lvl / 255) if lvl else 48.0
                self._on(v, frame, key, inst, _vel_db(att),
                            (r[0x00] | 0x80,) + tuple(r[0x01:0x0E]))
        self.pending.clear()
        # (a held note whose frequency was written: its pitch now)
        for ch in self.dirty:
            if ch not in self.keys:
                continue
            key = (self._opn_key(ch) if k in (OPN, OPN2, OPNA) else self._opm_key(ch) if k == OPM
                   else self._opll_key(ch) if k == OPLL else None)
            v = self._v("fm", ch)
            if v is not None and key is not None:
                self._pitch(v, frame, key, self._opll_snap(ch) if k == OPLL else None)
        self.dirty.clear()

    def _opll_snap(self, ch: int) -> tuple:
        """An OPLL channel's registers now, for ``Sound`` ("opll"): its own
        instrument's (None: a built-in one), instrument, volume, F-number,
        block, sustain."""
        r = self.regs[0]
        tone = r[0x30 + ch] >> 4
        return (None if tone else tuple(r[0:8]), tone, r[0x30 + ch] & 15,
                r[0x10 + ch] | (r[0x20 + ch] & 1) << 8, r[0x20 + ch] >> 1 & 7, r[0x20 + ch] & 0x20)

    def _dcsg_flush(self, frame: int) -> None:
        if not self.dcsg_dirty:
            return
        self.dcsg_dirty = False
        for c in range(4):
            v = self._v("noise" if c == 3 else "tone", c)
            att = self.dcsg[4 + c]
            was = self.dcsg_was[c]
            if att >= 15:
                if was is not None and v is not None:
                    self.out.off(v, frame)
                self.dcsg_was[c] = None
                continue
            if c < 3:
                p = self.dcsg[c] or 0x400
                key = _key(self.clock / (32 * p))
                sound = "tone"
            else:
                nc = self.dcsg[3]
                rate = nc & 3
                p = (self.dcsg[2] or 0x400) if rate == 3 else (0x10 << rate)
                # (periodic noise: one cycle every 16 shifts of its register — measured)
                key = _key(self.clock / (32 * p * (1 if nc & 4 else 16)))
                sound = "noise" if nc & 4 else "periodic noise"
            level = 15 - att
            # (for ``Sound`` "dcsg": the voice, its period or noise control, voice 3's period, attenuation)
            snap = (c, self.dcsg[c], self.dcsg[2], att)
            if v is None:
                pass
            elif was is None or sound != was[0] or level - was[1] >= RISE:
                inst = self._inst(("ssg", sound), sound)
                self._recipe(inst, "dcsg")
                self._on(v, frame, key, inst, _vel_db(att * 2.0), snap)
            elif key is not None and (was[2] is None or abs(key - was[2]) > 1e-6):
                self._pitch(v, frame, key, snap)
            self.dcsg_was[c] = (sound, level, key)

    def opl_notes(self, frames: int) -> None:
        """An OPL's notes (``oplnotes.read`` of its writes), into the voices."""
        if not self.writes:
            return
        song = oplnotes.read(self.writes, rate=self.rate, frames=frames)
        # (its frequencies are of an OPL at 49716 Hz: a chip clocked otherwise is shifted)
        fs = self.clock / (288 if self.kind == OPL3 else 72)
        shift = 12 * math.log2(fs / oplnotes.CHIP_RATE) if fs > 0 else 0.0
        names = oplnotes.labels(song)
        index = {}
        pats = self.out.patches
        for i, p in enumerate(song.patches):
            if p.kind:
                index[i] = self._inst(("drum", p.kind) + p.regs, names[i])   # ("Bass drum 2": another)
            else:
                index[i] = self._inst(("opl",) + p.regs)
            if pats is not None and not p.kind and self.opl3_4op:
                self.out.bad.add(index[i])              # (perhaps half of a four-operator voice)
            elif pats is not None and index[i] not in pats:
                pats[index[i]] = OplPatch(self.kind, int(self.clock), song, i, round(shift),
                                          bool(p.kind))
        for ch in range(18):
            for n in song.notes.ons[ch]:
                p = song.patches[n.inst]
                if p.kind:
                    v = self._v("rhythm", _ALL_DRUMS)
                    key = n.note
                else:
                    v = self._v("fm", ch)
                    key = max(1, min(128, n.note + round(shift)))
                if v is not None:
                    self.out.done[v].append(timeline.Note(n.frame, key, index[n.inst], n.vol))
            v = self._v("fm", ch)
            if v is not None:
                self.out.offs[v] += song.notes.offs[ch]


def notes(log: Log, vs: "list[Voice]", *, rate: int, frames: int,
          patches: "dict[int, FmPatch] | None" = None) -> "tuple[timeline.Notes, list[str]]":
    """The notes of the voices ``vs`` (frames at ``rate``: a sync's writes
    at the frame it starts), and the instruments' names (a note's ``inst``
    indexes them; its ``vol`` is the velocity, 1 … 127).  ``patches``: a
    dict filled with every instrument that can be recorded alone (``inst``
    → ``FmPatch`` / ``Sound`` / ``OplPatch``), for ``sampling``: all the
    notes use but an OPN's channel 3 in its special or CSM mode (each
    operator at a frequency of its own) and an OPL3's two-operator patches
    in a tune that switches four-operator voices on.  In a log of chips of
    several types or clocks an instrument is one chip's, its name followed
    by the chip's ("tone (YM2149)")."""
    out = _Out(len(vs), patches)
    per = log.sync * rate                               # (frames a sync)
    chips = []
    tags = [""] * len(log.devices)
    # (OPL chips alike: an instrument is one chip's — its recording is that chip's song)
    opl = [d for d, dev in enumerate(log.devices) if dev.kind in (OPL, OPL2, OPL3)]
    for d in opl:
        same = [e for e in opl if (log.devices[e].kind, log.devices[e].clock)
                == (log.devices[d].kind, log.devices[d].clock)]
        if len(same) > 1:
            tags[d] = f"{log.devices[d].chip} #{same.index(d) + 1}"
    if len({(d.kind, d.clock) for d in log.devices}) > 1:
        # (chips of several types or clocks: an instrument is one chip's — "tone (YM2149)")
        for d, dev in enumerate(log.devices):
            clocks = {x.clock for x in log.devices if x.kind == dev.kind}
            tags[d] = tags[d] or dev.chip + (f" {dev.clock / 1e6:.4g} MHz" if len(clocks) > 1 else "")
    for d, dev in enumerate(log.devices):
        idx = {(v.kind, v.index): i for i, v in enumerate(vs) if v.dev == d}
        chips.append(_Chip(dev, out, idx, rate, tags[d]))
    now = 0
    frame = 0
    for _at, s, dev, port, reg, val in writes(log):
        if s != now:
            for c in chips:
                c.flush(frame)
            now = s
            frame = int(s * per)
            if frame >= frames:
                break
        if dev < len(chips):
            chips[dev].write(port, reg, val, frame)
    else:
        for c in chips:
            c.flush(frame)
    for c in chips:
        if c.kind in (OPL, OPL2, OPL3):
            c.opl_notes(frames)
    got = out.finish(frames, rate)
    if patches is not None:
        for i in out.bad:
            patches.pop(i, None)
        for i, p in patches.items():
            if isinstance(p, (Sound, FmPatch)):
                p.snaps = out.snaps.get(i, {})
                p.moves = out.moves.get(i, {})
    return got, out.labels


# ── an instrument recorded alone, key by key ────────────────────────────────

@dataclass
class FmPatch:
    """An FM instrument as the tune plays it: its registers on one channel
    of a chip of its own and the carriers' levels of each velocity."""
    kind: int
    clock: int
    channel: int                # (an OPM's: 7 where it plays the noise)
    regs: "list[tuple[int, int, int]]"                 # (port, register, value), the carriers' level aside
    levels: "dict[int, list[tuple[int, int, int]]]" = field(default_factory=dict)
    sel: int = 2                # (an OPN's prescaler)
    slots: int = 15             # (the operators its key-on keys)
    # (key, velocity) → its voice's writes while the tune's longest note of it sounded:
    # (seconds after the key-on, port, register — as on channel 1 —, value)
    moves: "dict[tuple[int, int], list]" = field(default_factory=dict)
    # (key, velocity) → the carriers' levels and the frequency registers of the tune's
    # longest note of it (as on channel 1)
    snaps: "dict[tuple[int, int], tuple]" = field(default_factory=dict)
    drums = False

    def pitch(self, key: int) -> "list[tuple[int, int, int]]":
        """The writes that tune the channel to MIDI ``key``."""
        hz = 440.0 * 2 ** ((key - 69) / 12)
        if self.kind == OPM:
            k = key - 13 - 12 * math.log2(self.clock / 3579545.0)
            k = max(0.0, min(12 * 8 - 1 / 64, k))
            octave, rest = divmod(k, 12)
            note = int(rest)
            kf = min(63, round((rest - note) * 64))
            code = (0, 1, 2, 4, 5, 6, 8, 9, 10, 12, 13, 14)[note]
            c = self.channel
            return [(0, 0x28 + c, int(octave) << 4 | code), (0, 0x30 + c, kf << 2)]
        fs = self.clock / ({0: 24, 1: 24, 2: 72, 3: 36}[self.sel] * (1 if self.kind == OPN else 2))
        for block in range(8):
            fnum = round(hz * 2 ** 21 / ((1 << block) * fs))
            if fnum < 0x800:
                break
        fnum = max(1, min(0x7FF, fnum))
        return [(0, 0xA4, block << 3 | fnum >> 8), (0, 0xA0, fnum & 0xFF)]

    def level(self, vel: int) -> "list[tuple[int, int, int]]":
        if vel in self.levels:
            return self.levels[vel]
        near = min(self.levels, key=lambda v: (abs(v - vel), v)) if self.levels else None
        return self.levels.get(near, [])

    def key(self, on: bool) -> "tuple[int, int, int]":
        if self.kind == OPM:
            return (0, 0x08, (self.slots << 3 if on else 0) | self.channel)
        return (0, 0x28, self.slots << 4 if on else 0x00)

    def init(self) -> "list[tuple[int, int, int]]":
        out = [(0, 0x29, 0x80)] if self.kind in (OPNA, OPN2) else []
        if self.kind != OPM and self.sel != 2:          # (the prescaler: ÷6 after reset)
            out += _PRESCALER[self.sel]
        return out + self.regs

    def on(self, key: int, vel: int) -> "list[tuple[int, int, int]]":
        """The patch's registers (again: a take's moves may have changed
        them), the note's levels and pitch, the key-on."""
        own = self.snaps.get((key, vel))
        if own is None:
            return self.regs + self.level(vel) + self.pitch(key) + [self.key(True)]
        c = self.channel if self.kind == OPM else 0
        return self.regs + [(port, reg + c, val) for port, reg, val in own] + [self.key(True)]

    def quiet(self) -> "list[tuple[int, int, int]]":
        """The key off, every operator's release at its fastest: a take
        after it starts from silence, as the tune's notes do (a slow
        release would still sound when the next take is keyed)."""
        rr, n = (0xE0, 0x20) if self.kind == OPM else (0x80, 0x10)       # (an OPN's 0x90-: SSG-EG)
        return [self.key(False)] + [(port, reg, val | 0x0F) for port, reg, val in self.regs
                                    if rr <= reg < rr + n]

    def off(self, key: int, vel: int) -> "list[tuple[int, int, int]]":
        return [self.key(False)]

    def moved(self, key: int, vel: int) -> "list[tuple[float, int, int, int]]":
        c = self.channel
        pan = 0x20 if self.kind == OPM else 0xB4       # (an instrument is centred: its pan moves too)
        return [(t, port, reg + c if self.kind == OPM and reg >= 0x20 else reg,
                 val | 0xC0 if reg == pan else val)
                for t, port, reg, val in self.moves.get((key, vel), ())]


# (writes that set an OPN's prescaler — ``_Chip.sel`` — from its ÷6 after reset)
_PRESCALER = {0: [(0, 0x2F, 0)], 1: [(0, 0x2F, 0), (0, 0x2E, 0)], 2: [],
              3: [(0, 0x2D, 0), (0, 0x2E, 0)]}


@dataclass
class Sound:
    """A chip's sound other than an FM patch, as the tune plays it, for a
    recording alone on a chip of the tune's type and clock — ``what``:

    * "ssg": an SSG's / PSG's voice (tone, noise, tone+noise, envelope) — on voice A;
    * "dcsg": an SN76489's tone (on voice 1) or noise;
    * "rhythm": a YM2608 rhythm drum; "opll-drum": a YM2413 rhythm-mode drum;
    * "adpcm": a YM2608 ADPCM-B sample — its memory written first, as the tune writes it;
    * "opll": a YM2413 instrument (built in, or its own) — on channel 1.

    ``snaps``: (MIDI key, velocity) → the registers a note of the tune at
    that key and velocity was played with (``_Chip``); a take plays them —
    one at a key or velocity the tune doesn't play, the nearest, tuned to
    its key where the sound has a pitch."""
    what: str
    kind: int
    clock: int
    sel: int = 2                # (an OPN's prescaler, for its SSG)
    drums: bool = False
    mem: "tuple[list, int] | None" = None   # (an ADPCM-B sample's: the memory writes, how many)
    snaps: "dict[tuple[int, int], tuple]" = field(default_factory=dict)
    moves: "dict[tuple[int, int], list]" = field(default_factory=dict)     # (as ``FmPatch``'s)

    def moved(self, key: int, vel: int) -> "list[tuple[float, int, int, int]]":
        return list(self.moves.get((key, vel), ())) if (key, vel) in self.snaps else []

    def _div(self) -> float:
        if self.kind in (PSG_YM, PSG_AY):
            return 32.0
        return {0: 1, 1: 1, 2: 4, 3: 2}[self.sel] * (2 if self.kind == OPNA else 1) * 8.0

    def snap(self, key: int, vel: int) -> "tuple | None":
        s = self.snaps.get((key, vel))
        if s is not None or not self.snaps:
            return s
        k, v = min(self.snaps, key=lambda kv: (abs(kv[0] - key), abs(kv[1] - vel), kv))
        return self._tune(self.snaps[(k, v)], key) if k != key else self.snaps[(k, v)]

    def _tune(self, s: tuple, key: int) -> tuple:
        """Snapshot ``s`` at MIDI ``key`` (a sound without a pitch to set: as it is)."""
        hz = 440.0 * 2 ** ((key - 69) / 12)
        if self.what == "ssg":
            p, n, mix, vol, ep, shape = s
            if not mix & 1:
                return (max(1, min(0xFFF, round(self.clock / (self._div() * hz)))),) + s[1:]
            if vol & 0x10 and shape in (8, 10, 12, 14):
                f = 16 * (2 if shape in (10, 14) else 1)
                return (p, n, mix, vol, max(1, min(0xFFFF, round(self.clock / (self._div() * f * hz)))),
                        shape)
            if not mix & 8:
                return (p, max(1, min(31, round(self.clock / (self._div() * hz)))),) + s[2:]
        elif self.what == "dcsg" and s[0] < 3:
            return (s[0], max(1, min(0x3FF, round(self.clock / (32 * hz)))),) + s[2:]
        elif self.what == "opll":
            block, fnum = _fnum(hz, self.clock / 72, 19, 0x1FF)
            return s[:3] + (fnum, block) + s[5:]
        elif self.what == "adpcm":
            dn = max(0, min(0xFFFF, round(16000 * 2 ** ((key - 60) / 12) * 65536 / (self.clock / 144))))
            return s[:9] + (dn & 0xFF, dn >> 8) + s[11:]
        return s

    def init(self) -> "list[tuple[int, int, int]]":
        w = self.what
        if w == "ssg":
            return (_PRESCALER[self.sel] if self.kind in (OPN, OPNA) else []) + [(0, 7, 0x3F)]
        if w == "dcsg":
            return [(0, 0, 0x9F), (0, 0, 0xBF), (0, 0, 0xDF), (0, 0, 0xFF)]
        if w == "adpcm":
            mem, n = self.mem or ([], 0)
            return mem[:n] + [(1, 0x00, 0x01)]
        if w == "opll":
            return [(0, 0x0E, 0x00)]
        if w == "opll-drum":
            return [(0, 0x0E, 0x20)]
        return []

    def on(self, key: int, vel: int) -> "list[tuple[int, int, int]]":
        s = self.snap(key, vel)
        if s is None:
            return []
        w = self.what
        if w == "ssg":
            p, n, mix, vol, ep, shape = s
            out = [(0, 0, p & 0xFF), (0, 1, p >> 8), (0, 6, n), (0, 7, mix),
                   (0, 11, ep & 0xFF), (0, 12, ep >> 8)]
            return out + ([(0, 13, shape)] if vol & 0x10 else []) + [(0, 8, vol)]
        if w == "dcsg":
            c, val, p3, att = s
            if c < 3:
                return [(0, 0, 0x80 | (val & 15)), (0, 0, (val >> 4) & 0x3F), (0, 0, 0x90 | att)]
            out = [(0, 0, 0xC0 | (p3 & 15)), (0, 0, (p3 >> 4) & 0x3F)] if val & 3 == 3 else []
            return out + [(0, 0, 0xE0 | (val & 7)), (0, 0, 0xF0 | att)]
        if w == "rhythm":
            b, total, lv = s
            return [(0, 0x11, total), (0, 0x18 + b, lv), (0, 0x10, 1 << b)]
        if w == "opll-drum":
            bit, l6, l7, l8 = s[:4]
            freq = [(0, r, v) for r, v in zip((0x16, 0x17, 0x18, 0x26, 0x27, 0x28), s[4:])]
            return freq + [(0, 0x36, l6), (0, 0x37, l7), (0, 0x38, l8), (0, 0x0E, 0x20 | bit)]
        if w == "adpcm":
            return [(1, r, s[r]) for r in range(1, 14) if r != 0x08] + [(1, 0x00, s[0])]   # (08: memory data)
        if w == "opll":
            own, tone, vol, fnum, block, sus = s
            out = [(0, r, v) for r, v in enumerate(own)] if own is not None else []
            return out + [(0, 0x30, tone << 4 | vol), (0, 0x10, fnum & 0xFF),
                          (0, 0x20, sus | 0x10 | block << 1 | fnum >> 8)]
        return []

    def ready(self, key: int, vel: int) -> "list[tuple[int, int, int]]":
        """The take's silent registers, written a while before its key-on:
        a tone / noise / envelope generator then runs at the note's period
        when the note starts, as the tune's had (a generator whose period
        is written at the key-on first counts out its old one)."""
        s = self.snap(key, vel)
        if s is None:
            return []
        if self.what == "ssg":
            p, n, mix, _vol, ep, _shape = s
            return [(0, 0, p & 0xFF), (0, 1, p >> 8), (0, 6, n), (0, 7, mix), (0, 11, ep & 0xFF),
                    (0, 12, ep >> 8)]
        if self.what == "dcsg" and s[0] < 3:
            return [(0, 0, 0x80 | (s[1] & 15)), (0, 0, (s[1] >> 4) & 0x3F)]
        return []

    def off(self, key: int, vel: int) -> "list[tuple[int, int, int]]":
        s = self.snap(key, vel)
        if s is None:
            return []
        w = self.what
        if w == "ssg":
            return [(0, 8, 0)]
        if w == "dcsg":
            return [(0, 0, 0x9F if s[0] < 3 else 0xFF)]
        if w == "rhythm":
            return [(0, 0x10, 0x80 | 1 << s[0])]
        if w == "opll-drum":
            return [(0, 0x0E, 0x20)]
        if w == "adpcm":
            return [(1, 0x00, 0x01)]
        if w == "opll":
            _own, _tone, _vol, fnum, block, sus = s
            return [(0, 0x20, sus | block << 1 | fnum >> 8)]
        return []


def _fnum(hz: float, fs: float, bits: int, top: int) -> "tuple[int, int]":
    """(block, F-number) of ``hz`` on a chip whose note is fnum · 2^block · fs / 2^bits."""
    for block in range(8):
        fnum = round(hz * 2 ** bits / ((1 << block) * fs))
        if fnum <= top:
            break
    return block, max(1, min(top, fnum))


@dataclass
class OplPatch:
    """An OPL's / OPL2's / OPL3's instrument (``oplnotes``' patch ``index``
    of ``song``, read from the tune's writes) recorded alone as the AdLib
    path records one (``oplnotes.sampling``: the tune's own frequency and
    level registers of each key and velocity), on an S98 chip of the tune's
    type and clock.  ``shift``: the S98 notes' keys over ``song``'s (a chip
    clocked other than an OPL's 14.318 MHz / 288)."""
    kind: int
    clock: int
    song: "oplnotes.Song"
    index: int
    shift: int
    drums: bool

    def events(self, takes: "list[tuple[int, int, float, float]]",
               tail: float) -> "tuple[list[tuple[int, int, int, int]], int]":
        """``([(millisecond, port, register, value)], length in ms)``."""
        from soniqboom.core.daw import patches as _p
        part = _p.Part("", 0, self.index, self.drums)
        part.takes = [(k if self.drums else k - self.shift, v, t, h) for k, v, t, h in takes]
        return _dro(oplnotes.sampling(self.song, self.index, part))


def _dro(blob: bytes) -> "tuple[list[tuple[int, int, int, int]], int]":
    """A DOSBox OPL capture (version 2, as ``oplnotes.capture`` writes one)
    read back: ``([(millisecond, port, register, value)], length in ms)``."""
    if blob[:8] != b"DBRAWOPL" or struct.unpack_from("<HH", blob, 8) != (2, 0):
        raise ValueError("not a version-2 OPL capture")
    pairs, ms = struct.unpack_from("<II", blob, 12)
    short, long_, n = blob[23], blob[24], blob[25]
    table = blob[26:26 + n]
    at, now, out = 26 + n, 0, []
    for _ in range(pairs):
        code, val = blob[at], blob[at + 1]
        at += 2
        if code == short:
            now += val + 1
        elif code == long_:
            now += (val + 1) << 8
        else:
            out.append((now, code >> 7, table[code & 0x7F], val))
    return out, ms


def held(notes: timeline.Notes, rate: int, inst: int, frames: int) -> "dict[tuple[int, int], float]":
    """``(key, velocity) → seconds`` instrument ``inst``'s notes are held
    (to the voice's next note or note-off), the longest."""
    out: "dict[tuple[int, int], float]" = {}
    for ons, offs in zip(notes.ons, notes.offs):
        offs = sorted(offs)
        for j, n in enumerate(ons):
            if n.inst != inst:
                continue
            end = ons[j + 1].frame if j + 1 < len(ons) else frames
            o = bisect.bisect_right(offs, n.frame)
            if o < len(offs):
                end = min(end, offs[o])
            k = (max(0, min(127, n.note - 1)), n.vol)
            out[k] = max(out.get(k, 0.0), (end - n.frame) / rate)
    return out


def plan(notes: timeline.Notes, rate: int, inst: int, frames: int, name: str,
         drums: bool = False, per_s: int = 1000) -> "patches.Part":
    """Instrument ``inst``'s recording: its keys at up to ``MAX_LAYERS``
    of the velocities the tune plays them, as long as it holds them
    (``patches._plan``; fewer and shorter where that would be longer than
    ``PART_MAX_S``), the times in whole 1/``per_s`` seconds (a log's syncs)."""
    from soniqboom.core.daw import patches as _p
    part = _p.Part(name, 0, inst, drums)
    hd = held(notes, rate, inst, frames)
    for layers, hold in ((_p.MAX_LAYERS, _p.HOLD_MAX), (1, _p.HOLD_MAX), (1, 2.0), (1, 1.0), (1, 0.5)):
        _p._plan(part, hd, layers, hold)
        if not part.takes or part.takes[-1][2] + part.takes[-1][3] + _p.TAIL <= _p.PART_MAX_S:
            break
    part.takes = [(key, v, round(t * per_s) / per_s, round(h * per_s) / per_s)
                  for key, v, t, h in part.takes]
    return part


QUIET_MS = 20                   # (an FM take's operators released at their fastest this long before it:
                                # 5 ms leaves a slow patch's release 2 dB in the next take — measured)
READY_MS = 40                   # (a take's tone / noise / envelope periods written this long before it)


def take_events(p: "FmPatch | Sound | OplPatch", takes: "list[tuple[int, int, float, float]]",
                tail: float) -> "tuple[list[tuple[int, int, int, int]], int]":
    """The writes that play ``takes`` — ``(key, velocity, start s, held s)``
    — on the instrument alone, each with the tune's registers for its key
    and velocity: ``([(millisecond, port, register, value)], length in
    ms)``, in order."""
    if isinstance(p, OplPatch):
        return p.events(takes, tail)
    ev: "list[tuple[int, int, int, int]]" = [(1, port, reg, val) for port, reg, val in p.init()]
    end = 2
    b = 0
    for key, vel, start, hold in takes:
        a = max(2, round(start * 1000))
        if b and isinstance(p, FmPatch):
            ev += [(max(b + 1, a - QUIET_MS), port, reg, val) for port, reg, val in p.quiet()]
        if isinstance(p, Sound):
            ev += [(max(b + 1, 2, a - READY_MS), port, reg, val) for port, reg, val in p.ready(key, vel)]
        b = max(3, round((start + hold) * 1000))
        ev += [(a, port, reg, val) for port, reg, val in p.on(key, vel)]
        # (what the tune's driver writes to the voice while its note sounds: its level,
        # pitch and sound moves)
        ev += [(t, port, reg, val) for dt, port, reg, val in p.moved(key, vel)
               if (t := a + max(1, round(dt * 1000))) < b]
        ev += [(b, port, reg, val) for port, reg, val in p.off(key, vel)]
        end = max(end, b)
    return ev, end + round(tail * 1000)


def sampling(p: "FmPatch | Sound | OplPatch", takes: "list[tuple[int, int, float, float]]",
             tail: float) -> bytes:
    """The log that plays ``takes`` (``take_events``) on a chip of the
    instrument's own type and clock, 1 ms a sync."""
    ev, end = take_events(p, takes, tail)
    return build([Device(p.kind, p.clock)], [(t, 0, port, reg, val) for t, port, reg, val in ev], end=end)


# ── a log of one's own (tests, instruments) ──────────────────────────────────

def build(devices: "list[Device]", events: "list[tuple[int, int, int, int, int]]", *,
          sync: "tuple[int, int]" = (1, 1000), end: int = 0) -> bytes:
    """A version-3 log of ``events`` — ``(sync, device, port, register,
    value)`` — lasting ``end`` syncs (at least to the last event), at
    least 512 bytes long."""
    head = bytearray(b"S983" + struct.pack("<6I", sync[0], sync[1], 0, 0, 0, 0))
    head += struct.pack("<I", len(devices))
    for d in devices:
        head += struct.pack("<4I", d.kind, d.clock, d.pan, 0)
    dump = len(head)
    struct.pack_into("<I", head, 0x14, dump)
    data = bytearray()
    now = 0

    def wait(n: int) -> None:
        while n > 0:
            if n == 1:
                data.append(0xFF)
                return
            m = min(n - 2, (1 << 28) - 1)
            n -= m + 2
            data.append(0xFE)
            while True:
                b = m & 0x7F
                m >>= 7
                data.append(b | (0x80 if m else 0))
                if not m:
                    break
    for s, dev, port, reg, val in sorted(events, key=lambda e: e[0]):
        wait(s - now)
        now = max(now, s)
        data += bytes((dev * 2 + port, reg & 0xFF, val & 0xFF))
    wait(max(end, now + 1) - now)
    data.append(0xFD)
    # (zxtune123 takes no file under 256 bytes for one: what follows the end mark isn't played)
    return bytes(head + data).ljust(512, b"\0")
