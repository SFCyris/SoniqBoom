# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AY-3-8910 / YM2149 tunes in a Logic Pro project: a track per voice and
the notes read from the chip's registers (``core/daw/aynotes.py``,
``api/deep_ay.py`` — an ``export_deep`` family) for ZX Spectrum modules
(zxtune123) — TurboSound pairs of them too —, Atari ST ``.ym`` (ym2wav)
and SNDH (psgplay)."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_ay, export_audio as ex, export_daw, export_deep
from soniqboom.core.daw import aynotes
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _text, _wav_audio, _wholes, _mix_wav

TD = ROOT / "internal" / "testdata" / "atari"
ASC = (ROOT / "internal" / "format-samples" / "Spectrum" / "ASC Sound Master" / "Aviasoft"
       / "star.koz.asc")
ZXTUNE = shutil.which("zxtune123")
PSGPLAY = shutil.which("psgplay")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")
needs_psgplay = pytest.mark.skipif(not PSGPLAY, reason="no psgplay")
needs_cxx = pytest.mark.skipif(not (shutil.which("ym2wav") or shutil.which("c++")),
                               reason="no ym2wav and no C++ compiler to build it")
C4 = 1750000 / (16 * 261.6256)  # (the tone period of middle C at the ZX's clock)


def _frame(*, a=None, b=None, c=None, mixer=0x3F, noise=0, env=0, shape=0xFF) -> bytes:
    """A frame of the 14 registers: ``a``/``b``/``c`` = (tone period, volume)."""
    r = bytearray(14)
    for v, tv in enumerate((a, b, c)):
        if tv is not None:
            period, vol = tv
            r[2 * v], r[2 * v + 1] = int(period) & 0xFF, (int(period) >> 8) & 15
            r[8 + v] = vol
    r[6], r[7], r[11], r[12], r[13] = noise, mixer, env & 0xFF, env >> 8, shape
    return bytes(r)


TONE_A = 0x3E                   # (mixer: voice A's tone on, everything else off)


def _notes(frames, **kw):
    return aynotes.notes(frames, clock=aynotes.CLOCK_ZX, fps=50, rate=44100,
                         frames_total=10 ** 9, **kw)


def test_an_aydump_is_14_registers_a_frame():
    assert aynotes.read_aydump(bytes(range(28))) == [bytes(range(14)), bytes(range(14, 28))]
    for bad in (b"", bytes(15)):
        with pytest.raises(ValueError):
            aynotes.read_aydump(bad)


def test_a_note_is_where_a_voice_starts_to_sound_not_each_step_of_its_ornament():
    semis = [0, 4, 7] * 4                                  # (an arpeggio, a frame a step)
    frames = [_frame(a=(C4 / 2 ** (s / 12), 15), mixer=TONE_A) for s in semis]
    frames += [_frame(a=(C4, 0), mixer=TONE_A)] * 3        # (volume 0: it stops)
    frames += [_frame(a=(C4, 0), mixer=TONE_A)]
    n = _notes(frames)
    assert [(x.frame, x.note - 1, aynotes.KINDS[x.inst], x.vol) for x in n.ons[0]] == [
        (0, 60, "Tone", 64)]
    assert n.offs[0] == [12 * 882] and n.ons[1] == n.ons[2] == []


def test_a_pitch_it_jumps_to_and_holds_is_a_note_a_short_one_is_not():
    def run(steps):
        frames = []
        for semi, count in steps:
            frames += [_frame(a=(C4 / 2 ** (semi / 12), 12), mixer=TONE_A)] * count
        return [(x.frame // 882, x.note - 1) for x in _notes(frames).ons[0]]
    assert run([(0, 5), (5, 3), (0, 3)]) == [(0, 60), (5, 65), (8, 60)]   # (60 ms each: notes)
    assert run([(0, 5), (5, 2), (0, 3)]) == [(0, 60)]                     # (40 ms: no)
    # a slide passes the semitones in small steps: one note
    slide = [(s / 4, 1) for s in range(0, 13)] + [(3, 4)]
    assert run(slide) == [(0, 60)]


def test_the_same_key_again_is_a_note_where_the_volume_leaps_up():
    vols = [15, 13, 11, 9, 15, 14, 13, 15]               # (+6: a new note; +2: no)
    frames = [_frame(a=(C4, v), mixer=TONE_A) for v in vols]
    n = _notes(frames)
    assert [(x.frame // 882, x.vol) for x in n.ons[0]] == [(0, 64), (4, 64)]
    assert [x.vol for x in _notes([_frame(a=(C4, 8), mixer=TONE_A)]).ons[0]] == [round(8 * 64 / 15)]


def test_noise_coming_in_is_a_note_and_its_key_is_its_period():
    frames = ([_frame(a=(C4, 15), mixer=TONE_A)] * 3
              + [_frame(a=(C4, 15), mixer=0x37, noise=5)]            # (voice A: noise alone)
              + [_frame(a=(C4, 15), mixer=TONE_A)] * 3               # (the tone back)
              + [_frame(a=(C4, 14), mixer=0x36, noise=1)])           # (tone and noise)
    n = _notes(frames)
    got = [(x.frame // 882, x.note - 1, aynotes.KINDS[x.inst]) for x in n.ons[0]]
    assert got == [(0, 60, "Tone"), (3, aynotes.NOISE_KEY + 26, "Noise"), (4, 60, "Tone"),
                   (7, 60, "Tone+Noise")]


def test_the_envelope_restarted_is_a_note_restarted_every_frame_a_buzz():
    env_vol = 0x10
    once = [_frame(a=(C4, env_vol), mixer=TONE_A, env=500, shape=14)] + [
        _frame(a=(C4, env_vol), mixer=TONE_A, env=500)] * 3
    n = _notes(once + once)
    assert [(x.frame // 882, aynotes.KINDS[x.inst], x.vol) for x in n.ons[0]] == [
        (0, "Tone+Envelope", 64), (4, "Tone+Envelope", 64)]
    buzz = [_frame(a=(C4, env_vol), mixer=TONE_A, env=500, shape=14)] * 6
    assert len(_notes(buzz).ons[0]) == 1
    # the envelope sounded alone (tone and noise off) is a tone of its period: a
    # repeating saw's period is 256 of the chip's clock ticks
    e = round(1750000 / (256 * 110.0))                   # (A2)
    solo = [_frame(a=(0, env_vol), mixer=0x3F, env=e, shape=8)] * 4
    (x,) = _notes(solo).ons[0]
    assert (x.note - 1, aynotes.KINDS[x.inst]) == (45, "Envelope")


def test_a_frame_is_its_share_of_the_render_at_the_projects_rate():
    frames = [_frame(a=(C4, 15 if i in (0, 1, 50, 51) else 0), mixer=TONE_A) for i in range(60)]
    n = aynotes.notes(frames, clock=aynotes.CLOCK_ZX, fps=50, rate=44100, frames_total=10 ** 9,
                      scale=Fraction(48000, 44100))
    assert [x.frame for x in n.ons[0]] == [0, 48000] and n.offs[0] == [1920, 49920]
    # a note past the render's end is left out
    n = aynotes.notes(frames, clock=aynotes.CLOCK_ZX, fps=50, rate=44100, frames_total=882 * 50)
    assert [x.frame for x in n.ons[0]] == [0]


def _ym5(frames: "list[bytes]", *, drums: "list[bytes]" = (), kind: bytes = b"YM5!",
         interleaved: bool = True) -> bytes:
    """A YM5/YM6 file of ``frames`` (16 registers each)."""
    head = kind + b"LeOnArD!" + struct.pack(">IIHIHIH", len(frames), 1 if interleaved else 0,
                                            len(drums), 2000000, 50, 0, 0)
    for d in drums:
        head += struct.pack(">I", len(d)) + d
    head += b"Song\0Me\0\0"
    if interleaved:
        body = bytes(f[r] for r in range(16) for f in frames)
    else:
        body = b"".join(frames)
    return head + body + b"End!"


def _r16(**regs) -> bytes:
    r = bytearray(16)
    r[13] = 0xFF
    for k, v in regs.items():
        r[int(k[1:])] = v
    return bytes(r)


def test_a_ym5_files_frames_and_its_digidrum_are_read():
    tone = dict(r0=0x8E, r1=0x01, r2=0x8E, r3=0x01, r7=0x3C, r8=15, r9=12, r10=0)
    # frame 1: a digidrum (number 0) on voice B — YM5's second effect slot (R3 bits 4-5:
    # voice 2), its timer from R8 bits 5-7 (prediv 4) and R15 (count 96): 6400 Hz
    drum = dict(tone, r3=0x01 | 0x20, r8=15 | (1 << 5), r9=0, r15=96)
    frames = [_r16(**tone), _r16(**drum)] + [_r16(**tone)] * 3
    for inter in (True, False):                            # (the drum: 256 samples, 40 ms)
        raw = _ym5(frames, drums=[bytes(256)], interleaved=inter)
        ym = aynotes.ym_parse(raw)
        assert (ym.kind, ym.frames, ym.inc, ym.interleaved, ym.clock, ym.rate, ym.drums) == (
            "YM5!", 5, 16, inter, 2000000, 50, (256,))
        regs, fx = aynotes.ym_frames(raw, ym)
        assert regs[1][3] == 0x01 and regs[1][8] == 15            # (the effects' bits taken off)
        assert fx[0] == {} and fx[1] == {1: (aynotes.DRUM, 36.0, True)}
        assert fx[2] == {1: (aynotes.DRUM, 36.0, False)} and fx[3] == fx[4] == {}
        n = aynotes.notes(regs, clock=ym.clock, fps=50, rate=44100, frames_total=10 ** 9, fx=fx)
        assert [(x.frame // 882, x.note - 1, aynotes.KINDS[x.inst]) for x in n.ons[1]] == [
            (0, 63, "Tone"), (1, 36, "Digidrum"), (3, 63, "Tone")]


def test_a_ym_file_of_one_voice_has_the_others_silent_and_the_rest_as_it_was():
    tone = dict(r0=0x8E, r1=0x01, r2=0x8E, r3=0x01, r4=0x40, r7=0x38, r8=15, r9=0x10, r10=9,
                r11=0x34, r12=0x12, r13=8)
    drum_c = dict(tone, r3=0x01 | 0x30, r8=15 | (1 << 5), r10=0, r15=96)   # (drum 0 on C)
    raw = _ym5([_r16(**tone), _r16(**drum_c)], drums=[bytes(64)])
    ym = aynotes.ym_parse(raw)
    keep_a = aynotes.ym_mask(raw, ym, 0)
    assert len(keep_a) == len(raw)
    regs, fx = aynotes.ym_frames(keep_a, ym)
    for f in regs:
        assert f[8] == 15 and f[9] == f[10] == 0           # (A as it was; B, C volume 0 …)
        assert f[7] == 0x38 | 0x36                          # (… and tone and noise off)
        assert f[:6] == regs[0][:6] and f[11:13] == bytes([0x34, 0x12])
    assert fx == [{}, {}]                                  # (C's drum left out)
    _r, fx = aynotes.ym_frames(aynotes.ym_mask(raw, ym, 2), ym)
    assert fx[1] == {2: (aynotes.DRUM, 36.0, True)}        # (… and kept on C's own: its
    # timer's bits, in A's volume register, are kept with A silent)
    assert aynotes.ym_mask(raw, ym, 2)[aynotes._ym_at(ym, 1, 8)] == 1 << 5
    # everything but the frames is the file's own
    assert keep_a[:ym.data] == raw[:ym.data] and keep_a[-4:] == b"End!"
    # a YM6 sync buzzer drives the envelope all three share: kept on a silent voice
    buzz = dict(tone, r1=0x01 | 0xC0 | 0x20, r6=1 << 5, r14=50)        # (on voice B)
    raw6 = _ym5([_r16(**buzz)], kind=b"YM6!")
    ym6 = aynotes.ym_parse(raw6)
    assert aynotes.ym_buzzer(raw6, ym6) and not aynotes.ym_buzzer(raw, ym)
    assert aynotes.ym_mask(raw6, ym6, 0)[aynotes._ym_at(ym6, 0, 1)] == 0x01 | 0xE0


def test_ym2_and_ym3_frames_and_files_that_are_no_register_dump():
    frames = [bytes([0x8E, 1, 0, 0, 0, 0, 0, 0x3E, 15, 0, 0, 7, 0, 0xFF]),
              bytes([0x8E, 1, 0, 0, 0, 0, 0, 0x3E, 15, 0, 0, 7, 0, 4])]
    body = bytes(f[r] for r in range(14) for f in frames)
    ym = aynotes.ym_parse(b"YM3!" + body)
    assert (ym.kind, ym.frames, ym.inc, ym.data) == ("YM3!", 2, 14, 4)
    regs, _fx = aynotes.ym_frames(b"YM3!" + body, ym)
    assert regs == frames
    # YM2 (Mad Max): R13 written means R11, R12 = 0 and shape 10
    y2 = aynotes.ym_parse(b"YM2!" + body)
    regs, fx = aynotes.ym_frames(b"YM2!" + body, y2)
    assert regs[0][11:14] == bytes([0, 0, 0xFF]) and regs[1][11:14] == bytes([7, 0, 10])
    # … R10 bit 7 a digidrum on C (its number the low bits), at the timer R12 sets: StSound's
    # drum 8 is 2108 samples, at 2457600 / 4 / 123 = 4995 Hz 0.42 s — 21 frames
    drum = bytes([0x8E, 1, 0, 0, 0, 0, 0, 0x38, 15, 0, 0x80 | 8, 0, 123, 0xFF])
    quiet = bytes([0x8E, 1, 0, 0, 0, 0, 0, 0x38, 15, 0, 0, 0, 0, 0xFF])
    no_timer = bytes([0x8E, 1, 0, 0, 0, 0, 0, 0x38, 15, 0, 0x80 | 8, 0, 0, 0xFF])
    seq = [drum] + [quiet] * 24 + [no_timer]
    raw = b"YM2!" + bytes(f[r] for r in range(14) for f in seq)
    regs, fx = aynotes.ym_frames(raw, aynotes.ym_parse(raw))
    assert fx[0] == {2: (aynotes.DRUM, 44.0, True)} and regs[0][7] == 0x38 | 0x24
    assert all(fx[f] == {2: (aynotes.DRUM, 44.0, False)} for f in range(1, 22)) and fx[22] == {}
    assert fx[25] == {} and regs[25][7] == 0x38 | 0x24      # (no timer: StSound starts none)
    assert regs[1][7] == 0x38
    for bad in (b"MIX1LeOnArD!" + bytes(40), b"YMT1LeOnArD!" + bytes(40), b"YM4!" + bytes(40),
                b"YM5!LeOnArD!" + bytes(10), b"YM3!"):
        with pytest.raises(ValueError):
            aynotes.ym_parse(bad)


def test_a_ym6_sid_voice_sounds_at_half_its_timer_and_a_sinus_sid_not_at_all():
    # YM6 effect 1 (R1 bits 4-7) on voice A: code 0x10 a SID voice, 0x90 a sinus SID — StSound
    # plays none; its timer: R6 bits 5-7 (prediv 4) and R14 (count 64): 9600 Hz, a 4800 Hz square
    sid = _r16(r0=0x8E, r1=0x01 | 0x10, r6=1 << 5, r7=0x3E, r8=12, r14=64)
    sinus = _r16(r0=0x8E, r1=0x01 | 0x90, r6=1 << 5, r7=0x3E, r8=12, r14=64)
    raw = _ym5([sid, sinus], kind=b"YM6!")
    ym = aynotes.ym_parse(raw)
    regs, fx = aynotes.ym_frames(raw, ym)
    (kind, p, first), = fx[0].values()
    assert (kind, first) == (aynotes.SIDV, False) and round(p, 2) == round(aynotes.pitch(4800), 2)
    assert fx[1] == {} and regs[1][1] == 0x01
    n = aynotes.notes(regs, clock=ym.clock, fps=50, rate=44100, frames_total=10 ** 9, fx=fx)
    assert [(x.frame // 882, aynotes.KINDS[x.inst]) for x in n.ons[0]] == [
        (0, "SID voice"), (1, "Tone")]


def test_ym2wav_plays_a_frame_from_the_start_of_the_buffer_piece_that_ends_it():
    # (``CYmMusic::update``: 882 samples a frame at 50 Hz, 1024 a buffer)
    assert [aynotes.ym2wav_start(i, 44100, 50) for i in range(6)] == [0, 1024, 2048, 3072, 4096,
                                                                     5120]
    assert aynotes.ym2wav_start(0, 44100, 60) == 0 and aynotes.ym2wav_start(7, 44100, 60) == 5145
    frames = [_frame(a=(C4, 15 if i in (1, 2) else 0), mixer=TONE_A) for i in range(4)]
    n = aynotes.notes(frames, clock=aynotes.CLOCK_ZX, fps=50, rate=44100, frames_total=10 ** 9,
                      starts=lambda i: aynotes.ym2wav_start(i, 44100, 50))
    assert [x.frame for x in n.ons[0]] == [1024] and n.offs[0] == [3072]


def test_the_family_claims_the_ay_tunes_by_their_routing_suffix():
    t = lambda p: {"path": p, "format": ""}                # noqa: E731
    assert deep_ay.claims(t("/m/a.pt3"), ".pt3") and deep_ay.claims(t("/m/a.asc"), ".asc")
    assert deep_ay.claims(t("/m/a.ym"), ".ym") and deep_ay.claims(t("/m/a.sndh"), ".sndh")
    # a suffix another engine has too reaches it as the ZX route, by the record's format
    assert deep_ay.claims(t("/m/x.zip::A.STP"), ".zxspectrum")
    assert not deep_ay.claims(t("/m/x.str"), ".zxspectrum")        # (Sample Tracker: digital)
    for ext in (".tfe", ".cop", ".chi", ".dst", ".s98", ".v2m", ".sc68", ".mod", ".sid"):
        assert not deep_ay.claims(t(f"/m/a{ext}"), ext), ext
    # … and by itself it is the other engine's: uade's .stp / .sqt, libopenmpt's .psm
    for ext in (".stp", ".sqt", ".psm", ".str"):
        assert not deep_ay.claims(t(f"/m/a{ext}"), ext), ext
    assert deep_ay._route(t("/m/a.ym")) == "ym" and deep_ay._route(t("/m/x.zip::a.pt2")) == "zx"
    assert deep_ay.NAMES == ["Voice A", "Voice B", "Voice C"]


def test_a_voice_alone_starts_from_the_zxtune_configuration_the_play_reads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert deep_ay._zx_conf() == ""
    (tmp_path / "home" / ".zxtune").mkdir(parents=True)
    (tmp_path / "home" / ".zxtune" / "zxtune.conf").write_text("zxtune.core.aym.type=1")
    assert deep_ay._zx_conf() == "zxtune.core.aym.type=1\n"
    (tmp_path / "zxtune.conf").write_text("zxtune.core.aym.layout=1\n")   # (the working
    assert deep_ay._zx_conf() == "zxtune.core.aym.layout=1\n"             # folder's: first)
    # one that moves the voices against the registers (or their clock): the full mix
    exp = _Exp(tmp_path / "w")
    (tmp_path / "w").mkdir()
    src = tmp_path / "a.pt2"
    src.write_bytes(b"x")
    from soniqboom.api import stream
    monkeypatch.setattr(stream, "_find_renderer", lambda *a: "/nonexistent/zxtune123")
    got = asyncio.run(deep_ay.prepare(exp, {"path": "/m/a.pt2"}, None, src, 44100))
    assert got is None and not (tmp_path / "w" / "ay").exists()


# ── real tunes ────────────────────────────────────────────────────────────

def _pcm(path: Path) -> "tuple[array.array, int, int]":
    """(samples, channels, rate) of a 16-bit PCM or 32-bit float WAV, as floats' scale of 16-bit."""
    info = ex._wav_info(path)
    tag, ch, rate, bits, off, n = info
    with open(path, "rb") as fh:
        fh.seek(off)
        raw = fh.read(n * ch * bits // 8)
    a = array.array("h" if tag == 1 else "f")
    a.frombytes(raw)
    if tag == 3:
        a = array.array("d", (x * 32768 for x in a))
    return a, ch, rate


def _mono(path: Path, start_s: float, secs: float) -> "list[float]":
    a, ch, rate = _pcm(path)
    lo, hi = int(start_s * rate), int((start_s + secs) * rate)
    return [sum(a[i * ch:(i + 1) * ch]) / ch for i in range(lo, min(hi, len(a) // ch))]


def _resid_db(mix: "list[float]", parts: "list[list[float]]", gain: float = 1.0) -> float:
    """What the parts' sum leaves of the mix, in dB under it (the DC of both left out)."""
    n = min([len(mix)] + [len(p) for p in parts])
    s = [gain * sum(p[i] for p in parts) for i in range(n)]
    m = mix[:n]
    mm, sm = sum(m) / n, sum(s) / n
    left = sum(((a - mm) - (b - sm)) ** 2 for a, b in zip(m, s))
    whole = sum((a - mm) ** 2 for a in m)
    return 10 * math.log10(max(left, 1e-9) / whole)


class _Exp:
    def __init__(self, work: Path, idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, []


def _prepared(tmp_path: Path, path: Path, render, idx: int = 0):
    """The play's own render of ``path`` (the reference), and the family
    prepared against it."""
    from soniqboom.api import stream as _s
    work = tmp_path / "work"
    work.mkdir()
    src = work / ("src" + path.suffix.lower())
    shutil.copyfile(path, src)

    async def go():
        wav = Path(await render(_s, src))
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        exp = _Exp(work, idx)
        d = await deep_ay.prepare(exp, {"path": str(path), "format": ""}, ref, src, 44100)
        stems = {}
        tl = None
        if d is not None:
            for v in range(len(d.names)):
                out = work / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems[v] = out
            tl = await d.timeline(44100, ref.frames)
        return d, ref, stems, tl
    return asyncio.run(go())


def _onsets_rise(stem: Path, frames: "list[int]", shift: int = 0) -> float:
    """The mean rise of the stem's level from the 5 ms before each note to the
    5 ms after (``shift`` samples later than the notes)."""
    a, ch, _rate = _pcm(stem)
    w, tot, k = 220, 0.0, 0
    for f in frames[:300]:
        f += shift
        if f - w < 0 or (f + w) * ch > len(a):
            continue
        seg = [sum(a[i * ch:(i + 1) * ch]) for i in range(f - w, f + w)]    # (ZX: C is right)
        mean = sum(seg) / len(seg)
        seg = [abs(x - mean) for x in seg]
        tot += sum(seg[w:]) / w - sum(seg[:w]) / w
        k += 1
    return tot / max(1, k)


def _rise(stems: "dict[int, Path]", notes, shift: int) -> float:
    return sum(_onsets_rise(stems[v], [x.frame for x in notes.ons[v]], shift) for v in stems)


@needs_zxtune
def test_a_zx_modules_voices_add_up_to_its_render_and_its_notes_are_where_they_sound(
        tmp_path, tmp_data_dir, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))     # (no zxtune.conf: the play's own)
    monkeypatch.chdir(tmp_path)
    if not ASC.is_file():
        pytest.skip("no star.koz.asc in internal/format-samples")
    d, ref, stems, tl = _prepared(tmp_path, ASC, lambda s, p: s._render_psf(p))
    assert d is not None and d.names == ["Voice A", "Voice B", "Voice C"]
    assert sorted(stems) == [0, 1, 2]
    assert d.engine[0][0] == "Tracks engine" and "zxtune123" in d.engine[0][1] and d.note == ""
    for p in stems.values():
        assert ex._wav_info(p)[5] == ref.frames             # (as long as the render)
    mix = _mono(ref.wav, 20, 8)
    parts = [_mono(p, 20, 8) for p in stems.values()]
    db = _resid_db(mix, parts)
    assert db < -50, db                                    # (measured: -56 dB)
    # one sample late is far off: the voices are the render's, sample for sample
    assert _resid_db(mix[1:], [p[:-1] for p in parts]) > -20
    notes = tl["notes"]
    counts = [len(x) for x in notes.ons]
    assert counts == [291, 472, 236], counts               # (2.9, 4.8, 2.4 a second)
    assert tl["inst_labels"] == list(aynotes.KINDS) and tl["free"]
    # the notes are where the voices' sound starts: their level rises most at
    # them, not a frame (20 ms) before or after (measured: 2450 against 245 / 455)
    at, before, after = (_rise(stems, notes, s) for s in (0, -882, 882))
    assert at > 2 * max(before, after, 0), (at, before, after)
    asyncio.run(d.close())
    assert not (tmp_path / "work" / "ay").exists()


@needs_cxx
@pytest.mark.parametrize("name,kind,counts", [("gear2.ym", "YM5!", [251, 153, 1280]),
                                               ("gear1.ym", "YM2!", [1862, 1621, 3237])])
def test_a_ym_files_voices_add_up_to_its_render_and_have_notes(tmp_path, tmp_data_dir, name,
                                                                kind, counts):
    path = TD / "ym" / name
    if not path.is_file():
        pytest.skip(f"no {name} in internal/testdata/atari/ym")
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_ym(p))
    assert d is not None and sorted(stems) == [0, 1, 2] and d.ym[1].kind == kind
    mix = _mono(ref.wav, 30, 6)
    db = _resid_db(mix, [_mono(p, 30, 6) for p in stems.values()])
    assert db < -55, db                                    # (measured: -71 / -72 dB)
    assert [len(x) for x in tl["notes"].ons] == counts
    at, before, after = (_rise(stems, tl["notes"], s) for s in (0, -882, 882))
    assert at > 1.5 * max(before, after, 0), (at, before, after)


@needs_cxx
def test_the_ym_file_unpacked_plays_as_the_packed_one(tmp_path, tmp_data_dir):
    path = TD / "ym" / "gear2.ym"
    if not path.is_file():
        pytest.skip("no gear2.ym")
    from soniqboom.api import stream as _s
    raw = deep_ay._ym_raw(path)
    assert raw[:4] == b"YM5!" and path.read_bytes()[2:7] == b"-lh5-"
    plain = tmp_path / "plain.ym"
    plain.write_bytes(raw)

    async def go():
        a = await _s._render_ym(path)
        b = await _s._render_ym(plain)
        return Path(a).read_bytes(), Path(b).read_bytes()
    a, b = asyncio.run(go())
    assert a == b and len(a) > 1_000_000


@needs_psgplay
@pytest.mark.parametrize("rel", ["madmax1.sndh", "Jawx__Funfares.sndh"])
def test_an_sndh_tunes_voices_are_psgplays_each_alone_at_the_plays_level(tmp_path, tmp_data_dir,
                                                                         rel):
    path = TD / "sndh" / rel
    if not path.is_file():
        pytest.skip(f"no {rel}")
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_sndh(p))
    assert d is not None and len(stems) >= 2 and tl is None         # (no notes: no trace)
    assert 1.1 < d.gain < 1.7, d.gain                       # (measured: 1.26 … 1.45)
    assert "non-linearly" in d.note and "dB" in d.note
    assert "psgplay" in d.engine[0][1]
    mix = _mono(ref.wav, 2, 6)
    parts = [_mono(p, 2, 6) for p in stems.values()]
    db = _resid_db(mix, parts)
    assert db < -8, db                                     # (measured: -12 … -25 dB)
    assert _resid_db(mix[1:], [p[:-1] for p in parts]) > db  # (in time with the render)


def test_a_zx_module_of_another_tune_than_the_first_is_left_to_its_mix(tmp_path):
    exp = _Exp(tmp_path, idx=1)
    got = asyncio.run(deep_ay.prepare(exp, {"path": "/m/a.pt2"}, None, tmp_path / "a.pt2", 44100))
    assert got is None and not (tmp_path / "ay").exists()


@needs_zxtune
@pytest.mark.skipif(not hasattr(export_daw, "DEEP_WIRED"), reason="lead wiring")
def test_a_zx_modules_logic_zip_has_its_voices_and_notes(app, monkeypatch):
    if not ASC.is_file():
        pytest.skip("no star.koz.asc")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_ay",))
    assert export_deep.family_of(NS(path=str(ASC), format="ASC Sound Master")) == "ay"
    tid = app.add(id="trkASC00001", path=str(ASC), format="ASC Sound Master",
                  title="Starick", artist="Aviasoft")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Aviasoft - Starick"
    assert (st["family"], st["layout"], st["projects"]) == ("ay", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 3 and st["notes"] > 900
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == 3
    names = zf.namelist()
    assert f"{folder}/{base}.mid" in names and f"{folder}/00 Full mix.flac" in names
    # the three voices whole add up to the full mix
    def mono(member: "str | bytes") -> "array.array":
        pcm, rate, bits, ch = _wav_audio(member if isinstance(member, bytes) else zf.read(member))
        a = array.array("h")
        a.frombytes(pcm[20 * rate * 4:26 * rate * 4])
        return a
    parts = [list(mono(n))[::2] for n in names if n in wholes]
    assert len(parts) == 3
    assert _resid_db(list(mono(_mix_wav(zf, folder)))[::2], parts) < -45
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "Tracks engine: zxtune123" in about


# ── TurboSound: two AY chips ─────────────────────────────────────────────

def _asc(*, reverse: bool = False, positions: "int | None" = None) -> bytes:
    """star.koz.asc, its positions played backwards and / or fewer of them
    (byte 8: how many; the positions follow)."""
    raw = bytearray(ASC.read_bytes())
    n = raw[8]
    if reverse:
        raw[9:9 + n] = raw[9:9 + n][::-1]
    if positions is not None:
        raw[8] = positions
    return bytes(raw)


def _ts(first: bytes, second: bytes, ids=(b"ASC!", b"ASC!")) -> bytes:
    """zxtune's TurboSound file: the two modules and their footer."""
    return (first + second + ids[0] + struct.pack("<H", len(first)) + ids[1]
            + struct.pack("<H", len(second)) + b"02TS")


def test_a_turbosound_file_is_split_into_its_two_modules_where_zxtune_finds_the_footer():
    a, b = bytes(range(256)) * 2, b"\x07" * 300
    assert aynotes.ts_split(_ts(a, b)) == (a, b)
    assert aynotes.ts_split(_ts(a, b, (b"PT3!", b"STC!"))) == (a, b)
    assert aynotes.ts_split(a + b) is None                                   # (no footer)
    bad = bytearray(_ts(a, b))
    bad[-6:-4] = struct.pack("<H", len(b) + 1)                               # (sizes off)
    assert aynotes.ts_split(bytes(bad)) is None
    assert aynotes.ts_split(_ts(a, b, (b"AS\xc3!", b"ASC!"))) is None        # (not 7-bit)
    assert aynotes.ts_split(_ts(b"\x01" * 100, b"\x02" * 100)) is None       # (under 256 bytes)
    # a module that happens to hold "02TS" before its real footer
    a2 = a[:20] + b"02TS" + a[24:]
    assert aynotes.ts_split(_ts(a2, b)) == (a2, b)


def _pt3(mode: int, positions, patterns: dict, rows: int = 32) -> bytes:
    """A small Pro Tracker 3.5 module zxtune plays: header byte 62 ``mode``,
    the positions, and per pattern each voice's notes (an even run of them
    over ``rows`` rows) on one looped square-wave sample."""
    head = bytearray(b"ProTracker 3.5 compilation of " + b"TEST".ljust(32) + b" by "
                     + b"LX6".ljust(32) + bytes([mode, 0, 3, len(positions), 0]))
    head += bytes(2 + 64 + 32)                      # (the pattern, sample and ornament offsets)
    head += bytes(p * 3 for p in positions) + b"\xff"
    table = len(head)                               # (zxtune: right after the positions)
    npat = max(patterns) + 1
    head += bytes(6 * npat)
    struct.pack_into("<H", head, 0x67, table)
    for p in range(npat):
        for v, notes in enumerate(patterns.get(p, [[], [], []])):
            at = len(head)
            notes = notes or ([None] if v == 0 else [])
            head += b"\xd1"                             # (sample 1)
            for n in notes:
                head += (bytes([0xB1, rows, 0xD0]) if n is None
                         else bytes([0xB1, rows // len(notes), 0xCF, 0x50 + n]))
            if v == 0:
                head += b"\x00"                         # (the pattern's end)
            struct.pack_into("<H", head, table + 6 * p + 2 * v, at)
    smp = len(head)
    head += bytes([0, 1, 0x00, 0x8F, 0x00, 0x00])     # (one line, looped: tone, volume 15)
    orn = len(head)
    head += bytes([0, 1, 0])
    for i in range(32):
        struct.pack_into("<H", head, 0x69 + 2 * i, smp)
    for i in range(16):
        struct.pack_into("<H", head, 0xA9 + 2 * i, orn)
    return bytes(head)


_MELODY = [[24, 28, 31, 36], [36, 40], [48]]
_PT3_PATTERNS = {**{p: [[n + p for n in voice] for voice in _MELODY] for p in range(4)},
                 4: [[12, 16, 19, 24] * 2, [], [60, 55]]}


def test_a_pro_tracker_3_module_of_two_chips_is_split_into_one_a_chip():
    raw = _pt3(5, (0, 1, 2, 3), _PT3_PATTERNS)
    one, two = aynotes.pt3_ts_split(raw)
    assert one[0x62] == two[0x62] == 0x20 and len(one) == len(two) == len(raw)
    at = 0xC9
    assert list(one[at:at + 5]) == [0, 3, 6, 9, 0xFF]               # (the first chip's: as they were)
    assert list(two[at:at + 5]) == [12, 9, 6, 3, 0xFF]              # (the second's: 5 - 1 - p)
    assert one[:0x62] == raw[:0x62] and one[at + 5:] == raw[at + 5:] == two[at + 5:]
    with pytest.raises(ValueError):
        aynotes.pt3_ts_split(_pt3(0x20, (0, 1), _PT3_PATTERNS))     # (one chip)
    with pytest.raises(ValueError):
        aynotes.pt3_ts_split(_pt3(2, (0, 1, 2, 3), _PT3_PATTERNS))  # (a pattern under 0)
    no_end = bytearray(raw)
    no_end[at:] = b"\x03" * (len(raw) - at)
    with pytest.raises(ValueError):
        aynotes.pt3_ts_split(bytes(no_end))


def _ts_checked(d, ref, stems, *, at: float = 20):
    assert d is not None and d.names == deep_ay.TS_NAMES and sorted(stems) == list(range(6))
    assert d.gain == 0.5 and "half its level" in d.engine[0][1] and "zxtune123" in d.engine[0][1]
    assert d.engine[1] == ("Chips", "2 × AY-3-8910 (TurboSound)")
    assert "differ from the full mix by a sound" in d.note
    for p in stems.values():
        info = ex._wav_info(p)
        assert info[0] == 3 and info[5] >= ref.frames      # (float: halved; a second over, cut)
    mix = _mono(ref.wav, at, 6)
    parts = [_mono(p, at, 6) for p in stems.values()]
    db = _resid_db(mix, parts)
    assert db < -48, db                                    # (measured: -53 … -58 dB)
    assert _resid_db(mix[1:], [p[:-1] for p in parts]) > -20   # (in time, sample for sample)
    return db


@needs_zxtune
@pytest.mark.parametrize("second_short", [False, True])
def test_a_turbosound_files_six_voices_add_up_to_its_render(tmp_path, tmp_data_dir, monkeypatch,
                                                            second_short):
    """The pair lasts as long as its first module: a shorter second one loops
    in it (its voices too), a longer one is cut."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    if not ASC.is_file():
        pytest.skip("no star.koz.asc")
    first, second = ((_asc(), _asc(reverse=True, positions=10)) if second_short
                     else (_asc(positions=10), _asc(reverse=True)))
    path = tmp_path / "pair.pt3"
    path.write_bytes(_ts(first, second))
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_psf(p))
    assert abs(ref.frames / ref.rate - (99.2 if second_short else 35.2)) < 0.1
    # (35.2 s in: the short module has looped)
    _ts_checked(d, ref, stems, at=40 if second_short else 20)
    if second_short:
        assert tl is None                        # (its dump ends where it loops: from the sound)
    else:
        counts = [len(x) for x in tl["notes"].ons]
        assert len(counts) == 6 and min(counts) > 50, counts     # (measured: 114 179 92 113 179 92)
        assert tl["inst_labels"] == list(aynotes.KINDS)
        at, before, after = (_rise(stems, tl["notes"], s) for s in (0, -882, 882))
        assert at > 2 * max(before, after, 0), (at, before, after)
    asyncio.run(d.close())


@needs_zxtune
def test_a_pro_tracker_3_module_on_two_chips_has_six_voices_one_on_one_chip_three(
        tmp_path, tmp_data_dir, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "two.pt3"
    path.write_bytes(_pt3(5, (0, 1, 2, 3), _PT3_PATTERNS))
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_psf(p))
    _ts_checked(d, ref, stems, at=0.5)
    assert tl is None                          # (no Pro Tracker 3 register dump: from the sound)
    asyncio.run(d.close())
    # header byte 0x62 not a space, yet zxtune plays it on one chip (its render is
    # the module's with a space there): three voices
    from soniqboom.api import stream as _s
    (tmp_path / "work").rename(tmp_path / "work1")
    single = tmp_path / "single.pt3"
    single.write_bytes(_pt3(0x20, (0, 1, 2, 3), _PT3_PATTERNS))
    path.write_bytes(_pt3(9, (0, 1, 2, 3), _PT3_PATTERNS))

    async def both():
        return (Path(await _s._render_psf(single)).read_bytes(),
                Path(await _s._render_psf(path)).read_bytes())
    one_chip, played = asyncio.run(both())
    assert played == one_chip
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_psf(p))
    assert d is not None and d.names == deep_ay.NAMES and sorted(stems) == [0, 1, 2]
    assert d.gain == 1.0 and d.note == "" and not d.chips
    assert not any(p.name.startswith(("pre", "chip")) for p in (tmp_path / "work" / "ay").iterdir())
    assert _resid_db(_mono(ref.wav, 0.5, 3), [_mono(p, 0.5, 3) for p in stems.values()]) < -50
    asyncio.run(d.close())


@needs_zxtune
def test_a_pro_tracker_3_pair_that_doesnt_line_up_is_left_to_its_mix_not_three_voices(
        tmp_path, tmp_data_dir, monkeypatch):
    """(Three voices would each be two chips' voice: ``mixer.3`` mutes both.)"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "two.pt3"
    path.write_bytes(_pt3(5, (0, 1, 2, 3), _PT3_PATTERNS))
    monkeypatch.setattr(deep_ay, "_TS_GAIN", 0.25)
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_psf(p))
    assert d is None and not (tmp_path / "work" / "ay").exists()


def test_the_pairs_check_reads_both_channels(tmp_path):
    """Voice C is right: a pair whose right channel is off fails it."""
    import wave

    def wav(name, left, right):
        p = tmp_path / name
        with wave.open(str(p), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(b"".join(struct.pack("<hh", a, b) for a, b in zip(left, right)))
        return p
    n = 44100
    sine = [int(8000 * math.sin(2 * math.pi * 440 * i / 44100)) for i in range(n)]
    other = [int(8000 * math.sin(2 * math.pi * 660 * i / 44100)) for i in range(n)]
    mix = wav("mix.wav", sine, sine)
    good = wav("good.wav", sine, sine)
    off = wav("off.wav", sine, other)
    assert deep_ay._fit2(mix, [good], 1.0) < -60
    assert deep_ay._fit(mix, [off], 1.0)[1] < -60               # (the first channel alone: fine)
    assert deep_ay._fit2(mix, [off], 1.0) > -10


@needs_zxtune
def test_a_turbosound_pair_that_doesnt_line_up_with_the_render_is_left_to_its_mix(
        tmp_path, tmp_data_dir, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    if not ASC.is_file():
        pytest.skip("no star.koz.asc")
    path = tmp_path / "pair.pt3"
    path.write_bytes(_ts(_asc(), _asc(reverse=True)))
    monkeypatch.setattr(deep_ay, "_TS_GAIN", 0.25)          # (as if zxtune mixed them otherwise)
    d, ref, stems, tl = _prepared(tmp_path, path, lambda s, p: s._render_psf(p))
    assert d is None and not (tmp_path / "work" / "ay").exists()


@needs_zxtune
def test_a_turbosound_zip_has_six_voices(app, monkeypatch, tmp_path):
    if not ASC.is_file():
        pytest.skip("no star.koz.asc")
    path = app.data / "pair.pt3"
    path.write_bytes(_ts(_asc(positions=10), _asc(reverse=True)))
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_ay",))
    tid = app.add(id="trkTS0000001", path=str(path), format="Pro Tracker 3", title="Pair",
                  artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Pair"
    assert (st["family"], st["layout"], st["projects"]) == ("ay", "notes", 2)
    assert st["audio_tracks"] == 6 and st["notes"] > 600
    wholes = _wholes(zf, folder, base, rate=44100)
    assert len(wholes) == 6
    names = zf.namelist()
    assert f"{folder}/{base}.mid" in names and f"{folder}/00 Full mix.flac" in names

    def mono(member: "str | bytes") -> "list[float]":
        """The first channel, 10 to 16 s, at 16-bit's scale (the tracks are 24-bit)."""
        pcm, rate, bits, ch = _wav_audio(member if isinstance(member, bytes) else zf.read(member))
        n = bits // 8
        cut = pcm[10 * rate * ch * n:16 * rate * ch * n]
        return [int.from_bytes(cut[i:i + n], "little", signed=True) / (1 << (bits - 16))
                for i in range(0, len(cut) - n + 1, ch * n)]
    parts = [mono(n) for n in names if n in wholes]
    assert _resid_db(mono(_mix_wav(zf, folder)), parts) < -40
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "Tracks engine: zxtune123" in about and "TurboSound" in about
