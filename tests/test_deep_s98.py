# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An S98 register log in a Logic Pro project: a track per chip voice — the
log rewritten so one voice alone sounds, played by zxtune123 as the play is —
and the voices' notes read from the registers (``core/daw/s98.py``,
``api/deep_s98.py`` — an ``export_deep`` family)."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import time
import wave
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_s98, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.core import metadata
from soniqboom.core.daw import midi, s98

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import (_each_project_has_its_instruments, _kept_renders, _logic_zip, _mix_wav, _project,
                               _rebuilds, _text, _wav_audio)

S98_DIR = ROOT / "internal" / "testdata" / "zxtune" / "s98"
ZX = shutil.which("zxtune123")
needs_zx = pytest.mark.skipif(not ZX or not shutil.which("ffmpeg"), reason="no zxtune123 / ffmpeg")
R = 44100
GAP, HOLD, LEAD = 250, 150, 50          # (a synthetic log's syncs: 1 ms each)


# ── synthetic logs: each voice of a chip plays one note of its own ──────────

def _synth(kind: int, rhythm: bool = True):
    """``(log bytes, [(voice name without the chip, its note's sync, MIDI key or None)])``."""
    ev, plays = [], []
    at = [LEAD]

    def w(s, port, reg, val):
        ev.append((s, 0, port, reg, val))

    def nxt():
        s = at[0]
        at[0] += GAP
        return s
    clock = {s98.OPN: 3993600, s98.OPN2: 7670454, s98.OPNA: 7987200, s98.OPM: 3579545,
             s98.OPLL: 3579545, s98.OPL: 3579545, s98.OPL2: 3579545, s98.OPL3: 14318180,
             s98.PSG_YM: 1996800, s98.PSG_AY: 1996800, s98.DCSG: 3579545}[kind]
    hz = lambda key: 440 * 2 ** ((key - 69) / 12)          # noqa: E731
    if kind in (s98.OPN, s98.OPN2, s98.OPNA):
        nch = 3 if kind == s98.OPN else 6
        fs = clock / (72 if kind == s98.OPN else 144)
        w(0, 0, 0x29, 0x80)
        for c in range(nch):
            port, cc = divmod(c, 3)
            key = 57 + 2 * c
            w(1, port, 0xB0 + cc, 0x07)
            w(1, port, 0xB4 + cc, 0xC0)
            for o in (0x0, 0x4, 0x8, 0xC):
                for r, v in ((0x30, 1), (0x40, 0 if o == 0xC else 0x7F), (0x50, 0x1F), (0x60, 0),
                             (0x70, 0), (0x80, 0x0F)):
                    w(1, port, r + o + cc, v)
            f = round(hz(key) * 2 ** 21 / (16 * fs))
            w(2, port, 0xA4 + cc, 4 << 3 | f >> 8)
            w(2, port, 0xA0 + cc, f & 0xFF)
            code = c if c < 3 else c + 1
            s = nxt()
            w(s, 0, 0x28, 0xF0 | code)
            w(s + HOLD, 0, 0x28, code)
            plays.append((f"FM {c + 1}", s, key))
        if kind == s98.OPN2:
            s = nxt()
            w(s, 0, 0x2B, 0x80)
            for i in range(HOLD):
                w(s + i, 0, 0x2A, 0xC0 if i % 2 else 0x40)
            w(s + HOLD, 0, 0x2A, 0x80)
            w(s + HOLD + 1, 0, 0x2B, 0x00)
            plays.append(("DAC", s, None))
        else:
            div = 64 if kind == s98.OPNA else 32
            w(3, 0, 7, 0x38)
            for c in range(3):
                key = 60 + 3 * c
                p = round(clock / (div * hz(key)))
                w(3, 0, 2 * c, p & 0xFF)
                w(3, 0, 2 * c + 1, p >> 8)
                s = nxt()
                w(s, 0, 8 + c, 15)
                w(s + HOLD, 0, 8 + c, 0)
                plays.append((f"SSG {'ABC'[c]}", s, key))
        if kind == s98.OPNA:
            w(4, 0, 0x11, 0x3F)
            for b in range(6):
                w(4, 0, 0x18 + b, 0xDF)
            for b, (name, gm) in enumerate((("Bass drum", 36), ("Snare drum", 38), ("Top cymbal", 49),
                                            ("Hi-hat", 42), ("Tom", 45), ("Rim shot", 37))):
                s = nxt()
                w(s, 0, 0x10, 1 << b)
                plays.append((name, s, gm))
            # ADPCM-B: a square-ish wave into its RAM, then played at 16 kHz
            for r, v in ((0x00, 0x01), (0x00, 0x00), (0x01, 0x02), (0x02, 0), (0x03, 0), (0x04, 0x3F),
                         (0x05, 0), (0x0C, 0xFF), (0x0D, 0xFF), (0x00, 0x60)):
                w(5, 1, r, v)
            for i in range(2048):
                w(5, 1, 0x08, 0x77 if (i // 16) % 2 == 0 else 0xFF)
            for r, v in ((0x00, 0x00), (0x01, 0xC2), (0x09, 0xBA), (0x0A, 0x49), (0x0B, 0xFF)):
                w(6, 1, r, v)
            s = nxt()
            w(s, 1, 0x00, 0xA0)
            w(s + HOLD, 1, 0x00, 0x01)
            plays.append(("ADPCM", s, 60))
    elif kind == s98.OPM:
        for c in range(8):
            w(1, 0, 0x20 + c, 0xC7)
            for o in (0, 8, 16, 24):
                for r, v in ((0x40, 1), (0x60, 0 if o == 24 else 0x7F), (0x80, 0x1F), (0xA0, 0),
                             (0xC0, 0), (0xE0, 0x0F)):
                    w(1, 0, r + o + c, v)
            w(1, 0, 0x28 + c, 0x40 | (0, 1, 2, 4, 5, 6, 8, 9)[c])      # (C#4 … G#4)
            s = nxt()
            w(s, 0, 0x08, 0x78 | c)
            w(s + HOLD, 0, 0x08, c)
            plays.append((f"FM {c + 1}", s, 61 + c))
    elif kind == s98.OPLL:
        for c in range(6 if rhythm else 9):
            key = 57 + c
            f = round(hz(key) * 2 ** 15 / (clock / 72))
            w(1, 0, 0x30 + c, 0x30)                          # (the piano, loudest)
            w(1, 0, 0x10 + c, f & 0xFF)
            s = nxt()
            w(s, 0, 0x20 + c, 0x10 | 4 << 1 | f >> 8)
            w(s + HOLD, 0, 0x20 + c, 4 << 1 | f >> 8)
            plays.append((f"FM {c + 1}", s, key))
        if rhythm:
            for r, v in ((0x16, 0x20), (0x26, 0x05), (0x17, 0x50), (0x27, 0x05), (0x18, 0xC0),
                         (0x28, 0x01), (0x36, 0), (0x37, 0), (0x38, 0)):
                w(at[0] - 5, 0, r, v)
            for b, gm in ((0x10, 36), (0x08, 38), (0x04, 45), (0x02, 49), (0x01, 42)):
                s = nxt()
                w(s, 0, 0x0E, 0x20 | b)
                w(s + HOLD, 0, 0x0E, 0x20)
                plays.append(("Rhythm", s, gm))
    elif kind in (s98.OPL, s98.OPL2, s98.OPL3):
        fs = clock / (288 if kind == s98.OPL3 else 72)
        if kind == s98.OPL3:
            w(1, 1, 0x05, 0x01)
        if kind != s98.OPL:
            w(1, 0, 0x01, 0x20)
        ops = (0x00, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x10, 0x11, 0x12)
        for c in range(18 if kind == s98.OPL3 else 9):
            port, cc = divmod(c, 9)
            if rhythm and port == 0 and cc >= 6:
                continue                                    # (the drums' channels)
            key = 48 + c
            f = round(hz(key) * 2 ** 16 / fs)
            for op, tl in ((ops[cc], 0x3F), (ops[cc] + 3, 0x00)):
                for r, v in ((0x20, 0x21), (0x40, tl), (0x60, 0xF0), (0x80, 0x0F)):
                    w(1, port, r + op, v)
            w(1, port, 0xC0 + cc, 0x30)
            w(1, port, 0xA0 + cc, f & 0xFF)
            s = nxt()
            w(s, port, 0xB0 + cc, 0x20 | 4 << 2 | f >> 8)
            w(s + HOLD, port, 0xB0 + cc, 4 << 2 | f >> 8)
            plays.append((f"FM {c + 1}", s, key))
        if rhythm:
            r0 = at[0] - 5
            for op in (0x10, 0x13, 0x14, 0x12, 0x15, 0x11):
                for r, v in ((0x20, 0x01), (0x40, 0), (0x60, 0xF4), (0x80, 0x48)):
                    w(r0, 0, r + op, v)
            for cc, f, b in ((6, 0x200, 2), (7, 0x150, 2), (8, 0x1C0, 2)):
                w(r0, 0, 0xA0 + cc, f & 0xFF)
                w(r0, 0, 0xB0 + cc, b << 2 | f >> 8)
                w(r0, 0, 0xC0 + cc, 0x30)
            for b, gm in ((0x10, 36), (0x08, 38), (0x04, 45), (0x02, 49), (0x01, 42)):
                s = nxt()
                w(s, 0, 0xBD, 0x20 | b)
                w(s + HOLD, 0, 0xBD, 0x20)
                plays.append(("Rhythm", s, gm))
    elif kind in (s98.PSG_YM, s98.PSG_AY):
        w(1, 0, 7, 0x38)
        for c in range(3):
            key = 60 + 4 * c
            p = round(clock / (32 * hz(key)))                # (libvgm: half the stated clock)
            w(1, 0, 2 * c, p & 0xFF)
            w(1, 0, 2 * c + 1, p >> 8)
            s = nxt()
            w(s, 0, 8 + c, 15)
            w(s + HOLD, 0, 8 + c, 0)
            plays.append(("ABC"[c], s, key))
    elif kind == s98.DCSG:
        for c in range(4):
            w(1, 0, 0, 0x90 | c << 5 | 0x0F)
        for c in range(3):
            key = 60 + 4 * c
            p = round(clock / (32 * hz(key)))
            w(1, 0, 0, 0x80 | c << 5 | (p & 15))
            w(1, 0, 0, (p >> 4) & 0x3F)
            s = nxt()
            if c == 2:                                      # (its level as a data byte after the latch)
                w(s, 0, 0, 0x90 | c << 5 | 0x0F)
                w(s, 0, 0, 0x00)
            else:
                w(s, 0, 0, 0x90 | c << 5)
            w(s + HOLD, 0, 0, 0x90 | c << 5 | 0x0F)
            plays.append((f"Tone {c + 1}", s, key))
        w(1, 0, 0, 0xE4)
        s = nxt()
        w(s, 0, 0, 0xF0)
        w(s + HOLD, 0, 0, 0xFF)
        plays.append(("Noise", s, None))
    return s98.build([s98.Device(kind, clock)], ev, end=at[0] + GAP), plays


def _voice(log, name: str) -> s98.Voice:
    return next(v for v in s98.voices(log) if v.name.split(" ", 1)[1] == name)


def _render(src: Path, out: Path) -> "array.array":
    """zxtune123's render of ``src`` — the play's command (``stream._render_psf``)."""
    import subprocess
    out.unlink(missing_ok=True)
    subprocess.run([ZX, "--silent", "--wav", f"filename={out}", str(src)], check=True,
                   capture_output=True, timeout=600)
    with wave.open(str(out)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (R, 2, 2)
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return a


def _sounded_key(a: "array.array", sync: int) -> "float | None":
    """The pitch (a MIDI key, with its fraction) a sine or square wave in the
    stereo render ``a`` sounds at 20 … 140 ms after ``sync``: from its rising
    zero crossings, interpolated."""
    at = 2 * ((sync + 20) * R // 1000)
    x = [(a[i] + a[i + 1]) / 2 for i in range(at, at + 2 * (R * 12 // 100), 2)]
    if len(x) < 100:
        return None
    m = sum(x) / len(x)
    x = [v - m for v in x]
    ups = [i + x[i] / (x[i] - x[i + 1]) for i in range(len(x) - 1) if x[i] < 0 <= x[i + 1]]
    if len(ups) < 3:
        return None
    hz = (len(ups) - 1) * R / (ups[-1] - ups[0])
    return 69 + 12 * math.log2(hz / 440)


def _residual_db(parts, full) -> float:
    """The sum of ``parts`` against ``full``: residual power in dB (-inf: exact)."""
    tot = list(map(sum, zip(*parts)))
    num = sum(map(lambda a, b: (a - b) * (a - b), tot, full))
    den = sum(map(lambda y: y * y, full))
    return 10 * math.log10(num / den) if num else -math.inf


# ── pure: the file, the rewrite, the notes ──────────────────────────────────

def test_an_s98_logs_header_and_dump_are_read():
    raw = s98.build([s98.Device(s98.OPNA, 7987200), s98.Device(s98.PSG_YM, 3993600, 0x21)],
                    [(0, 0, 0, 0x28, 0xF0), (3, 1, 0, 8, 15), (300, 0, 1, 0x00, 0x80)],
                    sync=(1, 1000), end=1000)
    log = s98.read(raw)
    assert (log.version, log.sync, log.loop) == (3, Fraction(1, 1000), 0)
    assert [d.chip for d in log.devices] == ["YM2608", "YM2149"] and log.devices[1].pan == 0x21
    assert [w[1:] for w in s98.writes(log)] == [(0, 0, 0, 0x28, 0xF0), (3, 1, 0, 8, 15),
                                                 (300, 0, 1, 0x00, 0x80)]
    # (a value byte's offset: where ``mute`` writes)
    assert all(raw[at] == val for at, *_x, val in s98.writes(log))
    # its length is the scan's (``metadata.s98_seconds``): waits FF / FE n up to FD
    assert s98.length(log) == 1000 and metadata.s98_seconds(raw) == 1.0 and len(raw) >= 512
    assert [s98.length(s98.read(s98.build([s98.Device(s98.OPNA, 1)], [], end=n)))
            for n in (1, 2, 3, 129, 130, 20000)] == [1, 2, 3, 129, 130, 20000]
    # version 1: no device list — one YM2608 at 7.9872 MHz; a sync 10 ms unless stated
    v1 = bytearray(raw)
    v1[3:4] = b"1"
    log1 = s98.read(bytes(v1))
    assert log1.devices == [s98.Device(s98.OPNA, 7987200)] and log1.sync == Fraction(1, 1000)
    v1[4:8] = bytes(4)
    assert s98.read(bytes(v1)).sync == pytest.approx(0.01)
    for bad in (b"S98", b"S984" + bytes(40), b"XYZ3" + bytes(40), raw[:0x14] + bytes(4) + raw[0x18:]):
        with pytest.raises(ValueError):
            s98.read(bad)


def test_one_voice_alone_changes_only_key_on_values_and_keeps_every_wait():
    raw, plays = _synth(s98.OPNA)
    log = s98.read(raw)
    vs = s98.voices(log)
    assert len(vs) == 16 and vs[0].name == "YM2608 FM 1" and vs[-1].name == "YM2608 ADPCM"
    assert [v.name for v in s98.heard(log)] == [v.name for v in vs]       # (each voice plays a note)
    values = {at for at, *_x in s98.writes(log)}
    for v in vs:
        one = s98.mute(log, v)
        assert len(one) == len(raw)
        changed = {i for i in range(len(raw)) if one[i] != raw[i]}
        assert changed and changed <= values                # (values only: no wait, no register)
        lone = s98.read(one)
        assert s98.length(lone) == s98.length(log)
        assert s98.heard(lone) == [v]                       # (no other voice is keyed on)
    assert s98.heard(s98.read(s98.mute(log, None))) == []
    # the ADPCM memory writes and the patches stay: only key-on / volume / start values change
    one = s98.read(s98.mute(log, _voice(log, "FM 3")))
    kept = [w[2:] for w in s98.writes(one) if w[2:5] != (0, 0, 0x28)
            and not (w[2:4] == (0, 0) and w[4] in (8, 9, 10, 0x10)) and w[2:5] != (0, 1, 0)]
    assert kept == [w[2:] for w in s98.writes(log) if w[2:5] != (0, 0, 0x28)
                    and not (w[2:4] == (0, 0) and w[4] in (8, 9, 10, 0x10)) and w[2:5] != (0, 1, 0)]


@pytest.mark.parametrize("kind,count,names", [
    (s98.PSG_YM, 3, ["A", "B", "C"]), (s98.OPN, 6, None), (s98.OPN2, 7, None),
    (s98.OPM, 8, None), (s98.OPLL, 10, None), (s98.OPL2, 10, None), (s98.OPL3, 19, None),
    (s98.DCSG, 4, ["Tone 1", "Tone 2", "Tone 3", "Noise"])])
def test_every_chip_types_voices_are_named_and_told_apart(kind, count, names):
    raw, plays = _synth(kind)
    log = s98.read(raw)
    vs = s98.voices(log)
    assert len(vs) == count and kind in s98.MASKED
    if names:
        assert [v.name.split(" ", 1)[1] for v in vs] == names
    heard = s98.heard(log)
    assert {v.name.split(" ", 1)[1] for v in heard} == {n for n, _s, _k in plays}
    for v in heard:
        assert s98.heard(s98.read(s98.mute(log, v))) == [v]


def test_several_chips_of_a_type_are_numbered():
    raw = s98.build([s98.Device(s98.PSG_YM, 3993552)] * 3 + [s98.Device(s98.OPNA, 7987200)],
                    [(0, 1, 0, 9, 15)], end=10)
    vs = s98.voices(s98.read(raw))
    assert [v.name for v in vs[:4]] == ["YM2149 #1 A", "YM2149 #1 B", "YM2149 #1 C", "YM2149 #2 A"]
    assert vs[9].name == "YM2608 FM 1"
    assert [v.name for v in s98.heard(s98.read(raw))] == ["YM2149 #2 B"]


@pytest.mark.parametrize("kind", sorted(s98.MASKED))
def test_each_voices_note_is_read_at_its_sync_with_its_key(kind):
    raw, plays = _synth(kind)
    log = s98.read(raw)
    vs = s98.voices(log)
    frames = int(s98.length(log) * log.sync * R)
    notes, labels = s98.notes(log, vs, rate=R, frames=frames)
    names = [v.name.split(" ", 1)[1] for v in vs]
    for name, s, key in plays:
        v = names.index(name)
        got = [n for n in notes.ons[v] if abs(n.frame - s * R // 1000) <= 1]
        if name == "DAC":
            assert not notes.ons[v]                         # (a DAC plays samples, not notes)
            continue
        assert len(got) == 1, (name, notes.ons[v])
        assert got[0].frame == s * R // 1000 and got[0].vol == 127
        if key is not None:
            assert got[0].note - 1 == key, name
    # the instruments: a chip's FM patch, a sound of an SSG, a drum by its name
    if kind == s98.OPNA:
        assert labels == ["Patch 01", "tone", "Bass drum", "Snare drum", "Top cymbal", "Hi-hat",
                          "Tom", "Rim shot", "ADPCM sample 01"]
    if kind == s98.OPLL:
        assert labels[0] == "Piano" and "Hi-hat" in labels


def _opna(*events, end=3000):
    """A YM2608 log of ``(sync, port, reg, val)`` and its voices' notes."""
    raw = s98.build([s98.Device(s98.OPNA, 7987200)], [(s, 0, p, r, v) for s, p, r, v in events],
                    end=end)
    log = s98.read(raw)
    vs = s98.voices(log)
    notes, labels = s98.notes(log, vs, rate=R, frames=int(end / 1000 * R))
    return {v.name.split(" ", 1)[1]: notes.ons[i] for i, v in enumerate(vs)}, labels, notes


def _fm(ch, alg, tls, sync=0):
    return [(sync, 0, 0xB0 + ch, alg)] + [(sync, 0, 0x40 + o + ch, t) for o, t in zip((0, 4, 8, 12), tls)]


def test_an_fm_note_has_the_sync_end_pitch_the_carriers_level_and_a_patch():
    # key-on written before the frequency in the same sync: the pitch is the sync's end's
    ons, labels, _n = _opna(*_fm(0, 4, (10, 20, 30, 40)),
                            (100, 0, 0x28, 0xF0), (100, 0, 0xA4, 4 << 3 | 0x02), (100, 0, 0xA0, 0x6A),
                            (300, 0, 0x28, 0x00),
                            # the carriers' level changed only: the same patch, a quieter note
                            (400, 0, 0x4C, 72), (400, 0, 0x48, 70), (401, 0, 0x28, 0xF0),
                            (500, 0, 0x28, 0x00),
                            # a modulator's level changed: another patch
                            (600, 0, 0x40, 11), (601, 0, 0x28, 0xF0))
    a, b, c = ons["FM 1"]
    assert (a.frame, a.note - 1, b.frame, c.frame) == (4410, 60, 17684, 26504)   # (C4: 618 at block 4)
    # algorithm 4: S2 and S4 are heard (TL 30, 40 → 30 the loudest: 22.5 dB)
    assert a.vol == round(127 - 30 * 0.75 * 126 / 48) and b.vol == 1      # (52.5 dB: the floor)
    assert (a.inst, b.inst) == (0, 0) and c.inst == 1 and labels == ["Patch 01", "Patch 02"]


def test_a_held_note_that_jumps_and_stays_is_a_new_note_and_a_vibrato_is_not():
    f = lambda s, fnum: [(s, 0, 0xA4, 4 << 3 | fnum >> 8), (s, 0, 0xA0, fnum & 0xFF)]   # noqa: E731
    ons, _l, notes = _opna(*_fm(0, 7, (0, 0, 0, 0)), *f(0, 618), (100, 0, 0x28, 0xF0),
                           *f(150, 620), *f(160, 618), *f(170, 620),      # (a vibrato)
                           *f(300, 694),                                    # (D4, held)
                           *f(600, 735), *f(610, 694),                      # (a step back at once)
                           (900, 0, 0x28, 0x00))
    assert [(round(n.frame / R * 1000), n.note - 1) for n in ons["FM 1"]] == [(100, 60), (300, 62)]
    assert notes.offs[0] == [900 * R // 1000]


def test_an_ssg_voice_starts_a_note_where_it_sounds_jumps_up_or_its_envelope_restarts():
    p = lambda s, per: [(s, 0, 0, per & 0xFF), (s, 0, 1, per >> 8)]       # noqa: E731
    ons, labels, notes = _opna(
        (0, 0, 7, 0x38), *p(0, 477),                       # (A: tone only, C4 at 7.9872 MHz)
        (100, 0, 8, 12), (110, 0, 8, 11), (120, 0, 8, 10),  # (a software decay: one note)
        (200, 0, 8, 14),                                    # (up three or more: a new note)
        (300, 0, 8, 0),                                     # (silent: the note ends)
        (400, 0, 7, 0x31), (400, 0, 6, 10), (400, 0, 8, 15),  # (noise alone)
        (500, 0, 7, 0x38), (500, 0, 8, 0x10), (500, 0, 13, 0),  # (the envelope)
        (600, 0, 13, 0), (700, 0, 8, 0))
    got = [(round(n.frame / R * 1000), n.note - 1, labels[n.inst]) for n in ons["SSG A"]]
    assert got[:2] == [(100, 60, "tone"), (200, 60, "tone")]
    assert [(t, s) for t, _k, s in got[2:]] == [(400, "noise"), (500, "envelope"), (600, "envelope")]
    assert notes.offs[6] == [300 * R // 1000, 700 * R // 1000]
    assert ons["SSG A"][0].vol < ons["SSG A"][1].vol < 127 == ons["SSG A"][3].vol


def test_an_opm_note_is_its_key_code_at_the_chips_clock():
    def one(clock):
        ev = [(0, 0, 0, 0x20, 0xC7), (0, 0, 0, 0x28, 0x4A), (0, 0, 0, 0x30, 0x80), (10, 0, 0, 0x08, 0x78)]
        log = s98.read(s98.build([s98.Device(s98.OPM, clock)], ev, end=100))
        n = s98.notes(log, s98.voices(log), rate=R, frames=R)[0].ons[0][0]
        return n.note - 1
    assert one(3579545) == 70           # (KC 4/A with KF half a semitone: A4 + ½ → 70 rounds up)
    assert one(4000000) == 71           # (an X68000's 4 MHz: 1.9 semitones up)


@pytest.mark.parametrize("kind,only", [(s98.OPNA, "SSG C"), (s98.OPN, "SSG B"), (s98.PSG_YM, "C"),
                                       (s98.DCSG, "Tone 3"), (s98.OPNA, "Hi-hat"), (s98.OPL2, "FM 4")])
def test_the_notes_of_some_voices_only_are_each_their_own(kind, only):
    # (a project reads the notes of the voices it has — those heard — only)
    raw, plays = _synth(kind)
    log = s98.read(raw)
    v = _voice(log, only)
    s, key = next((s, k) for n, s, k in plays if n == only)
    notes, labels = s98.notes(log, [v], rate=R, frames=R * 10)
    assert notes.channels == 1 and [(n.frame, n.note - 1) for n in notes.ons[0]] == [(s * R // 1000, key)]


def _one(dev, ev, end=1000):
    log = s98.read(s98.build([dev], ev, end=end))
    vs = s98.voices(log)
    notes, _l = s98.notes(log, vs, rate=R, frames=R * end // 1000)
    return log, {v.name.split(" ", 1)[1]: [n.note - 1 for n in notes.ons[i]] for i, v in enumerate(vs)}


@pytest.mark.parametrize("prescaler,key", [((), 73), ((0x2D,), 73), ((0x2E,), 85), ((0x2F,), 97),
                                           ((0x2F, 0x2E), 97)])
def test_a_ym2203s_ssg_pitch_follows_its_prescaler(prescaler, key):
    # (the keys zxtune123 renders — measured: 73.18, 73.33, 85.25, 97.21, 97.25)
    ev = [(1, 0, 0, r, 0) for r in prescaler] + [(2, 0, 0, 7, 0x3E), (2, 0, 0, 0, 0xDE),
                                                  (100, 0, 0, 8, 15), (400, 0, 0, 8, 0)]
    _log, keys = _one(s98.Device(s98.OPN, 3993600), ev)
    assert keys["SSG A"] == [key]


def _fm_note(code: int, extra=()):
    ev = list(extra) + [(1, 0, 0, 0xB0, 7), (1, 0, 0, 0xB4, 0xC0)]
    for o in (0, 4, 8, 12):
        ev += [(1, 0, 0, r + o, v) for r, v in ((0x30, 1), (0x40, 0 if o == 12 else 0x7F),
                                                 (0x50, 0x1F), (0x80, 0x0F))]
    return ev + [(2, 0, 0, 0xA4, 4 << 3 | 2), (2, 0, 0, 0xA0, 0x6A), (100, 0, 0, 0x28, 0xF0 | code),
                 (400, 0, 0, 0x28, code)]


def test_a_ym2612_has_no_prescaler_and_a_ym2203_no_channel_code_bit_2():
    # (zxtune123's renders: a stray 2F leaves the YM2612's note at 59.35; a YM2203
    # keyed with code 4 sounds channel 1 — at 59.96)
    _log, keys = _one(s98.Device(s98.OPN2, 7670454), _fm_note(0, [(1, 0, 0, 0x2F, 0)]))
    assert keys["FM 1"] == [59]
    log, keys = _one(s98.Device(s98.OPN, 3993600), _fm_note(4))
    assert keys["FM 1"] == [60] and [v.name for v in s98.heard(log)] == ["YM2203 FM 1"]
    assert s98.heard(s98.read(s98.mute(log, None))) == []


def test_a_dcsgs_periodic_noise_sounds_four_octaves_under_its_shift_rate():
    # (tone 3 at period 0x80 drives it: zxtune123 renders it at 109.2 Hz — key 32.9)
    ev = [(1, 0, 0, 0, 0xC0), (1, 0, 0, 0, 0x08), (2, 0, 0, 0, 0xE3), (100, 0, 0, 0, 0xF0),
          (400, 0, 0, 0, 0xFF)]
    _log, keys = _one(s98.Device(s98.DCSG, 3579545), ev)
    assert keys["Noise"] == [33]


def test_a_key_on_before_its_frequency_takes_the_frequency_written_next():
    ev = [e for e in _fm_note(0) if e[3] not in (0xA4, 0xA0)] + [(101, 0, 0, 0xA4, 4 << 3 | 2),
                                                                (101, 0, 0, 0xA0, 0x6A)]
    _log, keys = _one(s98.Device(s98.OPNA, 7987200), ev)
    assert keys["FM 1"] == [60]                             # (one note: C4, no stray note)


def test_a_ym2151s_csm_mode_is_told():
    ev = [(0, 0, 0, 0x10, 0x80), (0, 0, 0, 0x14, 0x15), (10, 0, 0, 0x08, 0x78)]
    log = s98.read(s98.build([s98.Device(s98.OPM, 4000000)], ev, end=100))
    assert not s98.opm_csm(log)
    ev.append((20, 0, 0, 0x14, 0x95))
    assert s98.opm_csm(s98.read(s98.build([s98.Device(s98.OPM, 4000000)], ev, end=100)))
    assert not s98.opm_csm(s98.read(s98.build([s98.Device(s98.OPN, 4000000)], ev, end=100)))


def test_the_time_of_a_sync_is_the_headers_timer():
    # version 1 at 10 ms a sync: a write after 37 syncs is 0.37 s in
    raw = bytearray(s98.build([], [(37, 0, 0, 0x28, 0xF0)], end=100))
    raw[3:4], raw[4:8], raw[8:12] = b"1", bytes(4), bytes(4)
    raw = bytes(raw[:0x1C]) + bytes(4) + bytes(raw[0x20:])
    log = s98.read(raw)
    assert log.devices[0].chip == "YM2608" and log.sync == pytest.approx(0.01)
    ons = s98.notes(log, s98.voices(log), rate=48000, frames=48000)[0].ons[0]
    assert [n.frame for n in ons] == [17760]


@pytest.mark.parametrize("kind,clock", [(s98.OPNA, 7987200), (s98.OPN, 3993600), (s98.OPN2, 7670454),
                                        (s98.OPM, 3579545), (s98.OPM, 4000000)])
def test_an_fm_instruments_sampling_log_plays_its_takes_at_the_tunes_levels(kind, clock):
    raw, plays = _synth(kind)
    if kind == s98.OPM:
        raw = raw[:0x24] + clock.to_bytes(4, "little") + raw[0x28:]
    log = s98.read(raw)
    pats: dict = {}
    notes, labels = s98.notes(log, s98.voices(log), rate=R, frames=R * 5, patches=pats)
    fm = [i for i, p in pats.items() if isinstance(p, s98.FmPatch)]
    assert fm == [0] and labels[0] == "Patch 01"                # (every FM voice: one patch)
    p = pats[0]
    assert (p.kind, p.clock) == (kind, clock) and list(p.levels) == [127]
    held = s98.held(notes, R, 0, R * 5)
    first = notes.ons[0][0]
    assert held[(first.note - 1, 127)] == pytest.approx(HOLD / 1000, abs=0.001) and len(held) == len(
        [n for v in notes.ons for n in v if n.inst == 0])
    # the takes, played on the patch alone and read back: the same keys, velocities and times
    p.levels[64] = [(port, reg, 63) for port, reg, _v in p.levels[127]]     # (a quieter level)
    takes = [(36, 127, 0.25, 0.5), (60, 64, 1.0, 0.25), (61, 127, 1.5, 0.3), (95, 127, 2.0, 0.2)]
    back = s98.read(s98.sampling(p, takes, 0.8))
    assert back.devices == [s98.Device(kind, clock)] and s98.length(back) == 3000
    got, _l = s98.notes(back, s98.voices(back), rate=R, frames=R * 3)
    ons = [n for v in got.ons for n in v]
    assert [(round(n.frame / R, 3), n.note - 1, n.vol) for n in ons] == [
        (0.25, 36, 127), (1.0, 60, s98._vel_db(63 * 0.75)), (1.5, 61, 127), (2.0, 95, 127)]
    assert sorted(f for v in got.offs for f in v) == [round(t * R + h * R) for _k, _v, t, h in takes]


def _extras(kind: int) -> bytes:
    """A log of the sounds ``_synth`` has none of: an SSG's / PSG's noise,
    envelope and tone with noise, or a DCSG's periodic noise."""
    ev = []
    if kind == s98.DCSG:
        data = [(1, 0x90 | c << 5 | 0x0F) for c in range(4)]
        data += [(1, 0xC0 | 5), (1, 0x08)]                         # (voice 3's period: the noise's rate)
        data += [(2, 0xE3), (50, 0xF0), (250, 0xFF)]                # (periodic noise at voice 3's rate)
        data += [(300, 0xE5), (300, 0xF2), (500, 0xFF)]             # (white noise)
        return s98.build([s98.Device(kind, 3579545)], [(t, 0, 0, 0, v) for t, v in data], end=600)
    clock = 7987200 if kind == s98.OPNA else 1996800
    w = lambda t, r, v: ev.append((t, 0, 0, r, v))              # noqa: E731
    w(1, 0, 0x40), w(1, 1, 0x01), w(1, 2, 0x80), w(1, 3, 0x00), w(1, 4, 0x20), w(1, 5, 0x01)
    w(1, 6, 0x0C)
    w(1, 7, 0x3F)
    w(50, 7, 0x37), w(50, 8, 12), w(250, 8, 0)                  # (A: noise alone)
    w(300, 7, 0x3D), w(300, 11, 0x40), w(300, 12, 0), w(300, 13, 0x0E), w(300, 9, 0x10)  # (B: envelope)
    w(550, 9, 0)
    w(600, 7, 0x1B), w(600, 10, 13), w(800, 10, 0)              # (C: tone and noise)
    return s98.build([s98.Device(kind, clock)], ev, end=900)


def _mono(a: "array.array", at: int, n: int) -> "list[float]":
    return [(a[2 * i] + a[2 * i + 1]) / 2 for i in range(at, min(at + n, len(a) // 2))]


def _take_vs_note(full: "array.array", rec: "array.array", frame: int, start: int, ms: int = 60):
    """The first ``ms`` of a note in the tune's render (from ``frame``) and of
    its take in the instrument's recording (from ``start``): the take's level
    against the note's (dB) and their waveforms' correlation, at the best lag
    within ±1 ms (±10 ms where that is under 0.9)."""
    n = R * ms // 1000
    a, b = _mono(full, frame, n), _mono(rec, start, n)
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    ea, eb = sum(x * x for x in a), sum(x * x for x in b)
    if not ea or not eb:
        return None, None
    def best(lag: int) -> float:
        return max(sum(x * y for x, y in zip(a[max(0, d):], b[max(0, -d):]))
                   for d in range(-lag, lag + 1)) / math.sqrt(ea * eb)
    # (a tone generator runs on between notes: the phase a note starts at is the tune's —
    # within a period of a low tone, 10 ms)
    c = best(R // 1000)
    return 10 * math.log10(eb / ea), c if c > 0.9 else best(R // 100)


def test_every_instrument_a_chips_notes_use_has_a_recording_recipe_but_two_kinds():
    for kind, rhythm in [(k, True) for k in sorted(s98.MASKED)] + [(s98.OPLL, False), (s98.OPL3, False)]:
        raw, _plays = _synth(kind, rhythm)
        log = s98.read(raw)
        pats: dict = {}
        notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R * 10, patches=pats)
        used = {n.inst for x in notes.ons for n in x}
        assert used and used <= set(pats), (kind, [labels[i] for i in used - set(pats)])
    for kind in (s98.PSG_YM, s98.OPNA, s98.DCSG):
        log = s98.read(_extras(kind))
        pats = {}
        notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R * 2, patches=pats)
        used = {labels[n.inst] for x in notes.ons for n in x}
        want = {"periodic noise", "noise"} if kind == s98.DCSG else {"noise", "envelope", "tone+noise"}
        assert used == want and {labels[i] for i in pats} >= want, (kind, used)
    # channel 3's special mode (a key-on with its operators at four pitches): no recording
    raw, _plays = _synth(s98.OPNA)
    ev = [(s, 0, port, reg, val) for s, port, reg, val in (
        (0, 0, 0x29, 0x80), (1, 0, 0x27, 0x40), (1, 0, 0xB2, 0x07), (1, 0, 0xB6, 0xC0),
        (2, 0, 0xA6, 0x22), (2, 0, 0xA2, 0x69), (10, 0, 0x28, 0xF2), (200, 0, 0x28, 0x02))]
    ev += [(1, 0, 0, r + o + 2, v) for o in (0, 4, 8, 12)
           for r, v in ((0x30, 1), (0x40, 0 if o == 12 else 0x7F), (0x50, 0x1F), (0x80, 0x0F))]
    log = s98.read(s98.build([s98.Device(s98.OPNA, 7987200)], sorted(ev), end=400))
    pats = {}
    notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R, patches=pats)
    assert [n.inst for x in notes.ons for n in x] == [0] and 0 not in pats
    # an OPL3 in four-operator mode: its two-operator patches aren't a voice alone
    raw, _plays = _synth(s98.OPL3, False)
    log = s98.read(raw)
    ev = [(1, 0, 1, 0x04, 0x01)] + [(t, d, port, reg, val) for _o, t, d, port, reg, val in s98.writes(log)]
    log = s98.read(s98.build([s98.Device(s98.OPL3, 14318180)], sorted(ev), end=s98.length(log)))
    pats = {}
    notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R * 10, patches=pats)
    assert {n.inst for x in notes.ons for n in x} and not pats


# ── zxtune123: the voices against the mix ───────────────────────────────────

@needs_zx
@pytest.mark.parametrize("kind,rhythm", [(k, True) for k in sorted(s98.MASKED)]
                         + [(s98.OPLL, False), (s98.OPL2, False), (s98.OPL3, False)])
def test_each_voice_alone_sounds_only_its_note_and_the_voices_add_up_to_the_mix(tmp_path, kind, rhythm):
    raw, plays = _synth(kind, rhythm)
    log = s98.read(raw)
    src = tmp_path / "full.s98"
    src.write_bytes(raw)
    full = _render(src, tmp_path / "full.wav")
    heard = s98.heard(log)
    parts = []
    checked = 0
    for v in heard:
        one = tmp_path / "one.s98"
        one.write_bytes(s98.mute(log, v))
        a = _render(one, tmp_path / "one.wav")
        assert len(a) == len(full)
        name = v.name.split(" ", 1)[1]
        first = min(s for n, s, _k in plays if n == name)
        lead = 2 * (first * R // 1000)
        # nothing of another voice before its own first note; its note is heard
        assert not any(a[:lead]), name
        own = a[lead:lead + 2 * GAP * R // 1000]
        assert math.sqrt(sum(x * x for x in own[::5]) / len(own[::5])) > 300, name
        # the pitch it sounds is the note's read (a sine / square: FM, SSG, PSG, DCSG tones)
        key = next(k for n, _s, k in plays if n == name)
        if key is not None and name != "Rhythm" and kind != s98.OPLL and v.kind in ("fm", "ssg", "tone"):
            assert _sounded_key(a, first) == pytest.approx(key, abs=0.15), name
            checked += 1
        parts.append(a)
    assert checked or kind == s98.OPLL
    db = _residual_db(parts, full)
    # (an OPLL's output: the voices round apart by a step of its DAC)
    assert db < (-60 if kind == s98.OPLL else -90), db


def test_a_takes_log_quiets_the_last_take_readies_its_periods_and_replays_its_notes_moves():
    from soniqboom.core.daw import oplnotes
    # an FM patch: the takes' own snapshot and moves; the operators' release at its fastest before each
    p = s98.FmPatch(s98.OPNA, 7987200, 0, [(0, 0x80, 0x12), (0, 0x90, 0)], {127: [(0, 0x4C, 0)]},
                    snaps={(60, 127): ((0, 0x4C, 5), (0, 0xA4, 0x22), (0, 0xA0, 0x69))},
                    moves={(60, 127): [(0.02, 0, 0x4C, 9), (0.5, 0, 0x4C, 12)]})
    log = s98.read(s98.sampling(p, [(60, 127, 0.25, 0.1), (61, 127, 1.0, 0.1)], 0.8))
    w = [(t, port, reg, val) for _o, t, _d, port, reg, val in s98.writes(log)]
    assert [x for x in w if x[0] == 250] == [(250, 0, 0x80, 0x12), (250, 0, 0x90, 0), (250, 0, 0x4C, 5),
                                             (250, 0, 0xA4, 0x22), (250, 0, 0xA0, 0x69), (250, 0, 0x28, 0xF0)]
    assert (270, 0, 0x4C, 9) in w and not [x for x in w if x[3] == 12]     # (a move past the take's end: not)
    # (the release at its fastest — not the SSG-EG at 0x90-)
    assert [x for x in w if x[0] == 980] == [(980, 0, 0x28, 0), (980, 0, 0x80, 0x1F)]
    assert (1000, 0, 0x4C, 0) in w and (1000, 0, 0x80, 0x12) in w           # (a key without a snapshot)
    # an SSG voice: its periods and mixer written 40 ms before its level
    q = s98.Sound("ssg", s98.PSG_YM, 1996800, snaps={(60, 15): (239, 0, 0x3E, 15, 0, 0)})
    w = [(t, reg, val) for _o, t, _d, _port, reg, val in s98.writes(s98.read(
        s98.sampling(q, [(60, 15, 0.25, 0.1)], 0.8)))]
    assert [x for x in w if x[0] == 210] == [(210, 0, 239), (210, 1, 0), (210, 6, 0), (210, 7, 0x3E),
                                             (210, 11, 0), (210, 12, 0)]
    assert (250, 8, 15) in w and (350, 8, 0) in w
    # an OPL's: the AdLib path's capture, read back
    blob = oplnotes.capture([(5, [(0xB0, 0x31)]), (300, [(0x1B0, 0x11), (0xBD, 0x20)])], 1000, True)
    assert s98._dro(blob) == ([(5, 0, 0xB0, 0x31), (300, 1, 0xB0, 0x11), (300, 0, 0xBD, 0x20)], 1000)


def test_a_dcsg_notes_moves_are_whole_writes_of_the_voice_it_is_recorded_on():
    # tone 3 (period 0x1FE) keyed at 10; at 50 its period's low bits (a latch: 0x1FC), at 51
    # its high bits (a data byte alone); at 80 its level (a latch of the level)
    data = [(1, 0x9F), (1, 0xBF), (1, 0xDF), (1, 0xFF), (1, 0xCE), (1, 0x1F), (10, 0xD0),
            (50, 0xCC), (51, 0x1F), (80, 0xD3), (150, 0xDF)]
    log = s98.read(s98.build([s98.Device(s98.DCSG, 3579545)], [(t, 0, 0, 0, v) for t, v in data], end=300))
    pats: dict = {}
    notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R, patches=pats)
    (n,) = [n for x in notes.ons for n in x]
    p = pats[n.inst]
    assert p.what == "dcsg" and p.snaps[(n.note - 1, n.vol)][:2] == (2, 0x1FE)
    # (as on tone 1, each a whole write: a take's own latch can't take the tune's data byte)
    assert [(round(t * 1000), v) for t, _port, _reg, v in p.moved(n.note - 1, n.vol)] == [
        (40, 0x8C), (40, 0x1F), (41, 0x8C), (41, 0x1F), (70, 0x93)]


def test_the_instruments_of_two_opl_chips_alike_are_each_chips_own():
    raw, _plays = _synth(s98.OPL2, False)
    log = s98.read(raw)
    ev = [(t, d, port, reg, val) for _o, t, _d, port, reg, val in s98.writes(log) for d in (0, 1)]
    log = s98.read(s98.build([s98.Device(s98.OPL2, 3579545)] * 2, sorted(ev), end=s98.length(log)))
    pats: dict = {}
    notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R * 10, patches=pats)
    assert labels == ["Patch 01 (YM3812 #1)", "Patch 02 (YM3812 #2)"]
    assert pats[0].song is not pats[1].song


def test_the_instruments_of_chips_of_two_types_or_clocks_are_each_ones_own():
    ev = [(1, d, 0, 7, 0x3E) for d in (0, 1)] + [(1, d, 0, 0, 239) for d in (0, 1)]
    ev += [(10, 0, 0, 8, 15), (100, 0, 0, 8, 0), (200, 1, 0, 8, 15), (300, 1, 0, 8, 0)]
    for devs, tags in (([s98.Device(s98.PSG_YM, 1996800), s98.Device(s98.PSG_AY, 1996800)],
                        ["tone (YM2149)", "tone (AY-3-8910)"]),
                       ([s98.Device(s98.PSG_YM, 1996800), s98.Device(s98.PSG_YM, 1789772)],
                        ["tone (YM2149 1.997 MHz)", "tone (YM2149 1.79 MHz)"]),
                       ([s98.Device(s98.PSG_YM, 1996800)] * 2, ["tone"])):
        log = s98.read(s98.build(devs, sorted(ev), end=400))
        pats: dict = {}
        notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=R, patches=pats)
        assert labels == tags and set(pats) == set(range(len(tags)))
        assert {(p.kind, p.clock) for p in pats.values()} == {(d.kind, d.clock) for d in devs}


_NOISY = {"noise", "tone+noise", "periodic noise", "Snare drum", "Hi-hat", "Cymbal", "Top cymbal"}


@needs_zx
@pytest.mark.parametrize("kind,rhythm", [(k, True) for k in sorted(s98.MASKED)]
                         + [(s98.OPLL, False), (s98.OPL3, False), ("extras", s98.PSG_YM),
                            ("extras", s98.OPNA), ("extras", s98.DCSG)])
def test_each_instrument_recorded_alone_sounds_as_its_notes_in_the_tune(tmp_path, kind, rhythm):
    from soniqboom.core.daw import patches
    raw = _extras(rhythm) if kind == "extras" else _synth(kind, rhythm)[0]
    log = s98.read(raw)
    (tmp_path / "full.s98").write_bytes(raw)
    full = _render(tmp_path / "full.s98", tmp_path / "full.wav")
    frames = len(full) // 2
    pats: dict = {}
    notes, labels = s98.notes(log, s98.heard(log), rate=R, frames=frames, patches=pats)
    used = sorted({n.inst for x in notes.ons for n in x})
    assert used and set(used) <= set(pats)
    rows = []
    for i in used:
        part = s98.plan(notes, R, i, frames, labels[i], pats[i].drums)
        (tmp_path / "one.s98").write_bytes(s98.sampling(pats[i], part.takes, patches.TAIL))
        rec = _render(tmp_path / "one.s98", tmp_path / "one.wav")
        for x in notes.ons:
            for n in x:
                if n.inst != i:
                    continue
                take = next(t for t in part.takes if (t[0], t[1]) == (n.note - 1, n.vol))
                start = round(take[2] * R)
                db, corr = _take_vs_note(full, rec, n.frame, start)
                assert db is not None, labels[i]
                key = None
                if labels[i] not in _NOISY and n.note - 1 >= 40 and not pats[i].drums:
                    key = (_sounded_key(full, round(n.frame * 1000 / R)),
                           _sounded_key(rec, round(start * 1000 / R)))
                rows.append((labels[i], n.note - 1, db, corr, key, pats[i].drums))
    for name, k, db, corr, key, drum in rows:
        # the take's level is the note's, its pitch the note's, its waveform the note's — bar
        # the noise generators' phase (a noise's level only) and an OPL drum's decay, which
        # steps with the chip's free-running envelope clock (measured: the YM3526's bass drum
        # 0.86 … 0.97 with its take 0 … 5 ms later, 1.000 at the tune's own time)
        assert abs(db) < (1.5 if name in _NOISY else 1.0), (name, k, db)
        if name not in _NOISY:
            assert corr > (0.85 if drum else 0.9), (name, k, corr)
        if key and None not in key:
            assert key[1] == pytest.approx(key[0], abs=0.05), (name, k, key)
    print(f"S98 {kind}/{rhythm}: " + "; ".join(
        f"{n} {k}: {db:+.2f} dB, corr {c:.3f}" + (f", key {y[0]:.2f}/{y[1]:.2f}" if y and None not in y else "")
        for n, k, db, c, y, _d in rows))


@needs_zx
def test_channel_3s_csm_key_ons_are_channel_3s_alone(tmp_path):
    # no key-on: timer A keys channel 3 on (CSM, register 27) from sync 100 to 600
    ev = [(0, 0, 0, 0x29, 0x80), (1, 0, 0, 0xB2, 0x07), (1, 0, 0, 0xB6, 0xC0)]
    for o in (0, 4, 8, 12):
        ev += [(1, 0, 0, r + o + 2, v) for r, v in ((0x30, 1), (0x40, 0 if o == 0xC else 0x7F),
                                                     (0x50, 0x1F), (0x80, 0x0F))]
    ev += [(2, 0, 0, r, 4 << 3 | 4) for r in (0xA6, 0xAC, 0xAD, 0xAE)]
    ev += [(2, 0, 0, r, 0x10) for r in (0xA2, 0xA8, 0xA9, 0xAA)]
    ev += [(3, 0, 0, 0x24, 0xF0), (3, 0, 0, 0x25, 0), (100, 0, 0, 0x27, 0x85), (600, 0, 0, 0x27, 0x30)]
    log = s98.read(s98.build([s98.Device(s98.OPNA, 7987200)], ev, end=1000))
    assert [v.name for v in s98.heard(log)] == ["YM2608 FM 3"]
    (tmp_path / "a.s98").write_bytes(log.raw)
    full = _render(tmp_path / "a.s98", tmp_path / "a.wav")
    for name, heard in (("FM 1", False), ("FM 3", True)):
        (tmp_path / "b.s98").write_bytes(s98.mute(log, _voice(log, name)))
        a = _render(tmp_path / "b.s98", tmp_path / "b.wav")
        assert (a == full and any(a)) if heard else not any(a), name


@needs_zx
@pytest.mark.parametrize("name,chips,voices,notes,db", [
    ("th5-00", ["YM2608"], 6, 150, -60), ("silpheed-01", ["YM2608"], 6, 1700, -55),
    ("relics98amd981", ["YM2149", "YM2149", "YM2149"], 6, 1900, -90)])
def test_a_real_s98_files_voices_add_up_to_the_render_that_plays(tmp_path, name, chips, voices, notes, db):
    path = S98_DIR / f"{name}.s98"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/zxtune/s98")
    full = _render(path, tmp_path / "ref.wav")
    info = ex._wav_info(tmp_path / "ref.wav")
    ref = ex._Ref(tmp_path / "ref.wav", info, 1.0)
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[("x", path)], base="Test")

    async def go():
        t0 = time.monotonic()
        d = await deep_s98.prepare(exp, NS(path=str(path), format="S98"), ref, path, R)
        assert d is not None and [c.chip for c in d.log.devices] == chips
        assert len(d.names) == voices and d.unit == "voice" and d.key == "s98"
        assert d.engine[0][0] == "Tracks engine" and "zxtune123" in d.engine[0][1]
        parts = []
        for v in range(len(d.names)):
            out = tmp_path / f"v{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            with wave.open(str(out)) as w:
                a = array.array("h")
                a.frombytes(w.readframes(w.getnframes()))
            parts.append(a)
        stems_s = time.monotonic() - t0
        tl = await d.timeline(R, info[5])
        await d.close()
        return d, parts, tl, stems_s
    d, parts, tl, stems_s = asyncio.run(go())
    assert all(len(a) == len(full) for a in parts)
    got = _residual_db(parts, full)
    assert got < db, got
    n = [len(x) for x in tl["notes"].ons]
    assert sum(n) >= notes and all(n) and tl["vol_max"] == 127 and tl["free"]
    assert all(all(a.frame <= b.frame for a, b in zip(x, x[1:])) for x in tl["notes"].ons)
    print(f"S98 {name}: {len(d.names)} voices ({', '.join(d.names)}); sum vs render {got:.1f} dB; "
          f"notes {dict(zip(d.names, n))}; instruments {len(tl['inst_labels'])}; stems {stems_s:.1f} s")


@needs_zx
def test_a_real_s98_files_instruments_are_each_recorded_alone_key_by_key(tmp_path):
    path = S98_DIR / "silpheed-01.s98"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/zxtune/s98")
    from soniqboom.core.daw import exs
    full = _render(path, tmp_path / "ref.wav")
    info = ex._wav_info(tmp_path / "ref.wav")
    ref = ex._Ref(tmp_path / "ref.wav", info, 1.0)
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[("x", path)], base="Test")

    async def go():
        d = await deep_s98.prepare(exp, NS(path=str(path), format="S98"), ref, path, R)
        tl = await d.timeline(R, info[5])
        made = await d.instruments(tl, None, lambda: False)
        return tl, made
    tl, made = asyncio.run(go())
    assert len(full) == 2 * info[5]
    # every instrument its notes use — the FM patches, the SSG's tone, noise and envelope —
    # has a recipe: the YM2608 plays them all
    labels = tl["inst_labels"]
    assert tl["fm"] == "the YM2608" and not tl.get("opl_missing")
    assert sorted(labels) == sorted(["tone", "noise", "envelope"] + [f"Patch {i:02d}" for i in range(1, 8)])
    assert len(made) == 2 * len(labels)
    files = dict(made)
    for name in labels:
        ins = exs.read(files[f"Sampler Instruments/{name}.exs"].read_bytes())
        (smp,) = ins["samples"]
        wav = files[f"Sampler Instruments/Samples/{name}.wav"]
        assert smp.name == f"{name}.wav" and wav.stat().st_size == smp.size
        assert ins["zones"] and all(not z.one_shot and (z.lo or z.key) <= z.key <= (z.hi or z.key)
                                    for z in ins["zones"])
        # every zone is a recording: it sounds
        with wave.open(str(wav)) as w:
            a = array.array("h")
            a.frombytes(w.readframes(w.getnframes()))
        for z in ins["zones"]:
            assert any(a[2 * z.start:2 * (z.start + min(z.frames, 4410))]), (name, z)


@needs_zx
def test_a_real_s98_files_instruments_sound_as_its_notes_in_its_voices(tmp_path):
    path = S98_DIR / "th5-00.s98"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/zxtune/s98")
    _render(path, tmp_path / "ref.wav")
    info = ex._wav_info(tmp_path / "ref.wav")
    ref = ex._Ref(tmp_path / "ref.wav", info, 1.0)
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[("x", path)], base="Test")

    async def go():
        d = await deep_s98.prepare(exp, NS(path=str(path), format="S98"), ref, path, R)
        stems = []
        for v in range(len(d.names)):
            out = tmp_path / f"v{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            with wave.open(str(out)) as w:
                a = array.array("h")
                a.frombytes(w.readframes(w.getnframes()))
            stems.append(a)
        tl = await d.timeline(R, info[5])
        made = await d.instruments(tl, None, lambda: False)
        return tl, stems, dict(made)
    tl, stems, files = asyncio.run(go())
    labels, notes, pats = tl["inst_labels"], tl["notes"], tl["s98"]["patches"]
    rows = []
    for i in sorted({n.inst for x in notes.ons for n in x}):
        takes = s98.plan(notes, R, i, info[5], labels[i], pats[i].drums).takes
        with wave.open(str(files[f"Sampler Instruments/Samples/{labels[i]}.wav"])) as w:
            rec = array.array("h")
            rec.frombytes(w.readframes(w.getnframes()))
        # the notes the takes were recorded from — the longest of a key and velocity — that
        # start from silence: the take against the note in its voice's track
        best: dict = {}
        for v, ons in enumerate(notes.ons):
            offs = sorted(notes.offs[v])
            for j, n in enumerate(ons):
                end = ons[j + 1].frame if j + 1 < len(ons) else info[5]
                end = min([end] + [o for o in offs if o > n.frame])
                k = (n.note - 1, n.vol)
                if n.inst == i and end - n.frame > best.get(k, (0,))[0]:
                    best[k] = (end - n.frame, v, n.frame)
        for (key, vel), (length, v, frame) in best.items():
            take = next((t for t in takes if (t[0], t[1]) == (key, vel)), None)
            if take is None:
                continue                                # (a velocity between the layers recorded)
            pre = _mono(stems[v], max(0, frame - 882), 882)
            note = _mono(stems[v], frame, 2646)
            if length < 2646 or sum(x * x for x in pre) / 882 > 0.0009 * sum(x * x for x in note) / 2646:
                continue
            db, corr = _take_vs_note(stems[v], rec, frame, round(take[2] * R))
            rows.append((labels[i], key, db, corr))
    print("th5-00: " + "; ".join(f"{lb} {k}: {db:+.2f} dB, corr {c:.3f}" for lb, k, db, c in rows))
    assert {r[0] for r in rows} == set(labels) and len(rows) >= 5
    for lb, k, db, c in rows:
        assert abs(db) < 1.0 and c > 0.95, (lb, k, db, c)


def test_the_family_claims_s98_files_only(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_s98",))
    assert export_deep.family_of(NS(path="/m/x/th5-00.s98", format="S98")) == "s98"
    assert export_deep.family_of(NS(path="/m/x/a.v2m", format="V2M")) is None
    assert export_deep.family_of(NS(path="/m/x/a.psf", format="PSF")) is None


@needs_zx
@pytest.mark.parametrize("name,notes,chips", [("th5-00", 202, "YM2608"), ("relics98amd981", 1947, "3 × YM2149")])
def test_a_real_s98_files_logic_zip_has_its_voices_notes_and_instruments(app, monkeypatch, tmp_path, name, notes,
                                                                         chips):
    path = S98_DIR / f"{name}.s98"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/zxtune/s98")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_s98",))
    # (a track id of its own: the conversion cache's index is the process's)
    tid = app.add(id=f"trkS98{name[:5]}", path=str(path), format="S98", title="Opening", artist="Test")
    app.as_("ro1")
    # (the instruments are the chip's recordings key by key: the voices whole are not in the
    # ZIP — the renders the export made, kept here)
    kept = _kept_renders(monkeypatch, tmp_path)
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = "Test - Opening"
    assert (st["family"], st["layout"], st["projects"]) == ("s98", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 6 and st["skipped"] == 0 and st.get("unit") == "voice"
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n]
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=R, whole=kept)   # (each voice: rebuilt by its regions)
    assert len(regions) == 6 and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    # (the MIDI file has every note; a track's notes play recordings — a note
    # whose stretch of its voice is digital silence has none)
    assert st["notes"] * 0.98 <= sum(len(r["notes"]) for r in regs) <= st["notes"]
    assert st["notes"] == notes and st["midi_tracks"] == len(regs)
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    # every MIDI track plays the tune's own instrument: a Sampler loaded on each
    per = _each_project_has_its_instruments(zf, folder, base)
    loaded = sum(len(n) for _p, n in per)
    assert loaded == st["instruments_loaded"] == st["midi_tracks"] > 0
    insts = [n for n in names if n.endswith(".exs")]
    assert insts
    # the voices together are the mix that plays
    mix_pcm = _wav_audio(_mix_wav(zf, folder))[0]
    mix = array.array("h")
    mix.frombytes(mix_pcm)
    parts = []
    for n in sorted(regions):
        a = array.array("h")
        a.frombytes(_wav_audio(kept[n].read_bytes())[0])
        parts.append(a)
    assert len(parts) == 6 and all(len(a) == len(mix) for a in parts)
    db = _residual_db(parts, mix)
    assert db < -50, db
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "6 audio tracks, one per voice" in about and "Tracks engine: zxtune123" in about
    assert "the other voices' key-ons cleared" in about and f"Chips: {chips}" in about
    assert "each with a Sampler and its own instrument loaded" in about
    assert f"each alone as the {chips.split(' × ')[-1]} plays it" in about and "None could be recorded" not in about
    print(f"S98 {name} Logic ZIP: voices sum vs mix {db:.1f} dB; notes {st['notes']}, "
          f"MIDI tracks {st['midi_tracks']}, Samplers loaded {loaded}, instruments {len(insts)}; "
          f"made in {took:.1f} s")
