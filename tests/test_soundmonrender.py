# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""soundmonrender (soniqboom/native/soundmonrender): SoundMon modules — "BPSM"
1.0, "V.2" 1.1 – 2.1, "V.3" 2.2 — rendered to WAV, as NostalgicPlayer's
SoundMon player plays them, what is heard as uade's Paula (pitch, period
floor, volume register, sample length, resampling, LED filter).  The
binary is ``SB_SOUNDMONRENDER``, else ``soundmonrender`` on PATH, else built
with its build.sh; the modules are synthesized here (``bp_module``) or read
from internal/format-samples and internal/testdata (skipped without them).
The comparison with uade (per-tick Paula registers, the song's length) runs
where uade123 is installed."""
from __future__ import annotations

import array
import os
import random
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "soniqboom/native/soundmonrender"
SKY = ROOT / "internal/format-samples/BP SoundMon 1/Brian Postma/reaching for the sky.bp"
V2 = {
    "yes.bp": ROOT / "internal/format-samples/BP SoundMon 2/Jaimen/yes.bp",
    "commando - hiscore.bp": ROOT / "internal/testdata/uade/BP SoundMon 2/commando - hiscore.bp",
    "Bach.bp": ROOT / "internal/testdata/nostalgicplayer/soundmon11/Bach.bp",
    "Bagitman Intro.bp": ROOT / "internal/testdata/nostalgicplayer/soundmon11/Bagitman Intro.bp",
}
V3 = ROOT / "internal/format-samples/BP SoundMon 3/- unknown/antidust.bp3"
# name → (identified type, ticks as 1.1 - 2.0 / 2.2: uade's replayers end
# within a tick or two of these, and their per-tick registers match)
REAL = {
    "yes.bp": ("SoundMon 2.1", 7721), "commando - hiscore.bp": ("SoundMon 2.1", 2681),
    "Bach.bp": ("SoundMon 2.1", 3354), "Bagitman Intro.bp": ("SoundMon 2.1", 2040),
}

SQUARE = bytes([0x7F] * 16 + [0x80] * 16)


def bp_module(steps, tracks, *, mark: bytes = b"BPSM", samples=None, waves: bytes = b"",
              name: bytes = b"TEST") -> bytes:
    """A SoundMon module: ``mark`` b"BPSM" (1.0), b"V.2" or b"V.3"; ``steps``
    a list of positions, each four (track, sound transpose, transpose) in the
    file's voice order (voice 0 plays in channel 3); ``tracks`` a list of 16
    rows (note, instrument, optional, data); ``samples`` {instrument 1–15:
    (data, loop start, loop length in bytes, volume)} — the others empty;
    ``waves`` the wave tables (2.x)."""
    samples = samples or {1: (SQUARE, 0, 32, 64)}
    out = bytearray(name.ljust(26, b"\0")[:26])
    out += b"BPSM" if mark == b"BPSM" else mark + bytes([len(waves) // 64])
    out += len(steps).to_bytes(2, "big")
    for i in range(1, 16):
        if i in samples:
            data, ls, ll, vol = samples[i]
            out += b"s".ljust(24, b"\0") + struct.pack(">HHHH", len(data) // 2, ls, ll // 2, vol)
        else:
            out += bytes(24) + struct.pack(">HHHH", 0, 0, 1, 0)
    for pos in steps:
        for t, st, tr in pos:
            out += struct.pack(">Hbb", t, st, tr)
    for track in tracks:
        assert len(track) == 16
        for note, inst, opt, data in track:
            out += bytes([note & 0xFF, (inst << 4) | opt, data])
    out += waves
    for i in sorted(samples):
        out += samples[i][0]
    return bytes(out)


def track(*rows) -> list:
    """16 rows: the given (row, note, instrument, optional, data), the rest empty."""
    t = [(0, 0, 0, 0)] * 16
    for row, *cell in rows:
        t[row] = tuple(cell)
    return t


EMPTY = track()


def one_note(speed: int = 6, note: int = 13, opt: int = 2, data: "int | None" = None,
             mark: bytes = b"BPSM") -> bytes:
    """One position: voice 0 (channel 3) plays ``note`` on the square sample
    in row 0 with optional ``opt`` (default: set speed ``speed``)."""
    return bp_module([[(1, 0, 0), (2, 0, 0), (2, 0, 0), (2, 0, 0)]],
                     [track((0, note, 1, opt, speed if data is None else data)), EMPTY],
                     mark=mark)


@pytest.fixture(scope="session")
def binary(tmp_path_factory) -> str:
    env = os.environ.get("SB_SOUNDMONRENDER")
    if env:
        return env
    found = shutil.which("soundmonrender")
    if found:
        return found
    if not shutil.which(os.environ.get("CC", "cc")):
        pytest.skip("no C compiler to build soundmonrender")
    dest = tmp_path_factory.mktemp("soundmonrender")
    subprocess.run(["sh", str(SRC / "build.sh"), str(dest)], check=True,
                   capture_output=True, timeout=300)
    return str(dest / "soundmonrender")


def run(binary: str, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([binary, *args], capture_output=True, timeout=timeout)


def info(binary: str, path: Path, *opts: str) -> dict[str, str]:
    p = run(binary, "-i", *opts, str(path))
    assert p.returncode == 0, p.stderr
    return dict(line.split("=", 1) for line in p.stdout.decode().splitlines())


def write(tmp_path: Path, body: bytes, name: str = "x.bp") -> Path:
    f = tmp_path / name
    f.write_bytes(body)
    return f


def read_wav(path: Path) -> tuple[int, int, array.array]:
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 2 and w.getsampwidth() == 2
        rate, n = w.getframerate(), w.getnframes()
        pcm = array.array("h")
        pcm.frombytes(w.readframes(n))
    if sys.byteorder == "big":
        pcm.byteswap()
    assert len(pcm) == 2 * n
    return rate, n, pcm


def render(binary: str, src: Path, tmp_path: Path, *opts: str) -> tuple[int, int, array.array]:
    out = tmp_path / "o.wav"
    p = run(binary, *opts, str(src), str(out))
    assert p.returncode == 0, p.stderr
    return read_wav(out)


# ── The binary ───────────────────────────────────────────────────────────────

def test_version(binary):
    p = run(binary, "--version")
    assert p.returncode == 0
    assert p.stdout == b"soundmonrender 1.0 (NostalgicPlayer v3.6.0 18072a5)\n"


def test_usage(binary, tmp_path):
    f = write(tmp_path, one_note())
    for args in ([], [str(f)], ["-i", str(f), "o.wav"], ["-r", "4000", str(f), "o.wav"],
                 ["-m", "0", "-i", str(f)], ["-s", "-1", "-i", str(f)], ["-t", "12", "-i", str(f)],
                 ["-x", "-i", str(f)]):
        assert run(binary, *args).returncode == 2, args


# ── Identification ───────────────────────────────────────────────────────────

def test_the_mark_names_the_version(binary, tmp_path):
    body = one_note()
    assert info(binary, write(tmp_path, body))["format"] == "SoundMon 1.0"
    v3 = one_note(mark=b"V.3")
    assert info(binary, write(tmp_path, v3))["format"] == "SoundMon 2.2"
    # A "V.2" module: 2.1 unless it loops 1.1 - 2.0's way (a repeat count, 6
    # with 1–4, before a jump, 7) …
    plain = one_note(mark=b"V.2")
    assert info(binary, write(tmp_path, plain))["format"] == "SoundMon 2.1"
    loop = bp_module([[(1, 0, 0), (2, 0, 0), (2, 0, 0), (2, 0, 0)]],
                     [track((0, 13, 1, 6, 2), (15, 0, 0, 7, 0)), EMPTY], mark=b"V.2")
    assert info(binary, write(tmp_path, loop))["format"] == "SoundMon 1.1 - 2.0"
    # … or uses effect E or F, which 2.1 brought
    loop_e = bp_module([[(1, 0, 0), (2, 0, 0), (2, 0, 0), (2, 0, 0)]],
                       [track((0, 13, 1, 6, 2), (4, 13, 1, 0xE, 0), (15, 0, 0, 7, 0)), EMPTY],
                       mark=b"V.2")
    assert info(binary, write(tmp_path, loop_e))["format"] == "SoundMon 2.1"


def test_not_a_soundmon_module(binary, tmp_path):
    for body in (b"", b"BPSM", bytes(600), (b"x" * 26 + b"V.4" + bytes(600)),
                 one_note()[:511]):                        # (under 512 bytes)
        p = run(binary, "-i", str(write(tmp_path, body)))
        assert p.returncode == 1 and b"not a SoundMon module" in p.stderr, body[:30]


def test_a_damaged_module(binary, tmp_path):
    good = one_note()
    for cut in (600, len(good) - 1):                       # (tracks, sample data cut short)
        p = run(binary, "-i", str(write(tmp_path, good[:cut])))
        assert p.returncode == 1 and b"a damaged SoundMon module" in p.stderr, cut
    no_positions = good[:30] + b"\0\0" + good[32:]
    p = run(binary, "-i", str(write(tmp_path, no_positions)))
    assert p.returncode == 1 and b"damaged" in p.stderr


def test_the_type_can_be_forced_within_its_mark(binary, tmp_path):
    f = write(tmp_path, one_note(mark=b"V.2"))
    for t, name in (("11", "SoundMon 1.1 - 2.0"), ("21", "SoundMon 2.1"), ("22", "SoundMon 2.2")):
        assert info(binary, f, "-t", t)["format"] == name
    assert run(binary, "-i", "-t", "10", str(f)).returncode == 2       # (V.2 is never 1.0)
    bpsm = write(tmp_path, one_note(), "y.bp")
    assert info(binary, bpsm, "-t", "10")["format"] == "SoundMon 1.0"
    assert run(binary, "-i", "-t", "11", str(bpsm)).returncode == 2    # (BPSM is only 1.0)


# ── Length, sub-songs, the cut ───────────────────────────────────────────────

def test_the_song_ends_on_a_position_played_before(binary, tmp_path):
    """One position at speed 6: row 15's tick reaches position 0 again — the
    end, not played: 15 × 6 ticks of 882 frames."""
    f = write(tmp_path, one_note())
    i = info(binary, f)
    assert i["seconds"] == "1.800" and i["subsongs"] == "1" and i["positions"] == "1"
    rate, n, pcm = render(binary, f, tmp_path)
    assert (rate, n) == (44100, 90 * 882)
    rate, n, _ = render(binary, f, tmp_path, "-r", "22050")
    assert (rate, n) == (22050, 90 * 441)
    assert info(binary, f, "-r", "22050")["seconds"] == "1.800"


def test_positions_the_song_never_reaches_are_subsongs(binary, tmp_path):
    """1.0: a repeat count (6), then in the last row a jump (7) to position 2
    — the row counter runs on, so the step after it, past the end: position
    0 again, the end.  Positions 1 and 2 are a second tune, which ends at
    position 0 (the first tune's)."""
    jump = track((0, 13, 1, 6, 20), (15, 0, 0, 7, 2))
    notes = track((0, 15, 1, 0, 0), (8, 17, 1, 0, 0))
    m = bp_module([[(1, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)],
                   [(2, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)],
                   [(2, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)]], [jump, notes, EMPTY])
    f = write(tmp_path, m)
    a, b = info(binary, f), info(binary, f, "-s", "1")
    assert a["subsongs"] == b["subsongs"] == "2"
    assert a["seconds"] == "1.800"                         # (rows 0–14 of position 0)
    assert b["seconds"] == "3.720"                         # (positions 1 and 2, but row 15 of 2)
    rate, n, pcm = render(binary, f, tmp_path, "-s", "1")
    assert n == 186 * 882 and max(map(abs, pcm)) > 8000
    p = run(binary, "-i", "-s", "2", str(f))
    assert p.returncode == 1 and b"no sub-song 2" in p.stderr


def test_a_long_song_is_cut_and_faded(binary, tmp_path):
    f = write(tmp_path, one_note(speed=255))               # (76.5 s)
    assert info(binary, f)["seconds"] == "76.500"
    assert info(binary, f, "-m", "10")["seconds"] == "10.000"
    rate, n, pcm = render(binary, f, tmp_path, "-m", "10", "-f", "2000")
    assert n == 10 * 44100
    left = pcm[0::2]
    assert max(map(abs, left[7 * 44100:8 * 44100])) > 15000          # (before the fade)
    assert max(map(abs, left[-2205:])) < 1000                        # (faded at the end)


def test_the_pitch_is_paulas(binary, tmp_path):
    """Period 428 plays the 32-byte square at 3546895 / 428 / 32 cycles a
    second (NostalgicPlayer's mixer: 0.23 % lower)."""
    f = write(tmp_path, one_note(speed=255))
    rate, n, pcm = render(binary, f, tmp_path)
    left = pcm[0::2]
    rises = sum(1 for a, b in zip(left, left[1:]) if a < 0 <= b)
    expected = 3546895 / 428 / 32 * n / rate
    assert abs(rises - expected) <= 2, (rises, expected)
    assert max(map(abs, pcm[1::2])) == 0                             # (channel 3 is left)


def test_the_volume_register_keeps_its_low_7_bits(binary, tmp_path):
    """Set volume (1): 0x43 has bit 6 — full volume, as 64; 0x83 plays as 3,
    as 0x03 does (NostalgicPlayer plays every value above 64 at 64)."""
    peaks = {}
    for vol in (0x40, 0x43, 0x83, 0x03):
        f = write(tmp_path, one_note(opt=1, data=vol), f"v{vol}.bp")
        rate, n, pcm = render(binary, f, tmp_path)
        peaks[vol] = max(map(abs, pcm))
    assert peaks[0x43] == peaks[0x40] > 16000
    assert peaks[0x83] == peaks[0x03] == pytest.approx(peaks[0x40] * 3 / 64, rel=0.02)


def test_the_pitch_floor_is_half_a_pal_line(binary, tmp_path):
    """A period under 113.5 (note 40: 90) plays two samples a PAL line of 227
    colour clocks — one DMA word a line — as uade does (NostalgicPlayer: 113)."""
    f = write(tmp_path, one_note(speed=255, note=40))
    rate, n, pcm = render(binary, f, tmp_path, "-m", "20")
    left = pcm[0::2]
    rises = sum(1 for a, b in zip(left, left[1:]) if a < 0 <= b)
    expected = 3546895 / 113.5 / 32 * n / rate
    assert abs(rises - expected) <= 2, (rises, expected)


def test_a_sample_plays_whole_up_to_128_kib(binary, tmp_path):
    """A sample's length is in words, as AUDxLEN takes it: a 96 KiB sample
    plays to its end (NostalgicPlayer's 16-bit byte length wraps it to
    32 KiB).  Its first 64 KiB are silent, the rest a square; the note is
    struck once and plays on through three empty positions."""
    data = bytes(65536) + SQUARE * 1024
    body = bp_module([[(1, 0, 0), (2, 0, 0), (2, 0, 0), (2, 0, 0)]]
                     + [[(2, 0, 0)] * 4] * 3,
                     [track((0, 25, 1, 2, 6)), EMPTY], samples={1: (data, 0, 0, 64)})
    rate, n, pcm = render(binary, write(tmp_path, body), tmp_path)
    left = pcm[0::2]
    at = 65536 / (3546895 / 214)                           # (period 214: the square's start)
    assert max(map(abs, left[int(0.1 * rate):int((at - 0.1) * rate)])) == 0
    assert max(map(abs, left[int((at + 0.1) * rate):int((at + 1.5) * rate)])) > 15000


def test_a_short_sample_keeps_its_16_bit_loop_length(binary, tmp_path):
    """A sample under 64 KiB plays as NostalgicPlayer plays it whatever its
    loop says: a loop of 32768 words wraps to none (each strike, one a
    position, ends with the 1 KiB sample: 0.06 s at period 214), one of 32770
    words to 4 bytes (it plays on between the strikes)."""
    data = SQUARE * 32
    between = {}
    for words in (32768, 32770):
        body = bp_module([[(1, 0, 0), (2, 0, 0), (2, 0, 0), (2, 0, 0)]] * 3,
                         [track((0, 25, 1, 2, 6)), EMPTY], samples={1: (data, 0, words * 2, 64)})
        rate, n, pcm = render(binary, write(tmp_path, body, f"l{words}.bp"), tmp_path, "-f", "0")
        between[words] = max(map(abs, pcm[0::2][int(0.3 * rate):int(1.8 * rate)]))
    assert between[32768] == 0
    assert between[32770] > 10000


def test_the_meter_file(binary, tmp_path):
    f = write(tmp_path, one_note())
    vu = tmp_path / "x.vu"
    p = run(binary, "-i", "-v", str(vu), str(f))
    assert p.returncode == 0
    raw = vu.read_bytes()
    assert raw[:6] == b"VUMR\x01\x04"
    rate, frames = struct.unpack("<II", raw[8:16])
    assert rate == 30 and frames == -(-90 * 882 // 1470)              # (a last partial window)
    assert list(raw[16:20]) == [0, 0, 0, 1]                           # (only channel 3 is heard)
    levels = raw[20:]
    assert len(levels) == frames * 4
    assert max(levels[3::4]) > 200 and max(levels[0::4]) == 0
    # the render writes the same levels
    vu2 = tmp_path / "y.vu"
    assert run(binary, "-v", str(vu2), str(f), str(tmp_path / "o.wav")).returncode == 0
    assert vu2.read_bytes() == raw


def test_malformed_modules_never_crash_it(binary, tmp_path):
    """Truncated and scrambled modules: a render or a refusal (exit 0 or 1),
    never a crash or a hang."""
    rnd = random.Random(5)
    base = [one_note(), one_note(mark=b"V.2"), one_note(mark=b"V.3")]
    if SKY.is_file():
        base.append(SKY.read_bytes())
    for k in range(48):
        b = bytearray(base[k % len(base)])
        if k % 3 == 0:
            b = b[:rnd.randrange(len(b))]
        for _ in range(rnd.randrange(1, 30)):
            if len(b) > 33:
                b[rnd.randrange(30, min(len(b), 1300))] = rnd.choice([0, 1, 15, 0x7F, 0x80, 0xFF,
                                                                       rnd.randrange(256)])
        f = write(tmp_path, bytes(b), "fuzz.bp")
        p = run(binary, "-m", "20", str(f), str(tmp_path / "o.wav"), timeout=60)
        assert p.returncode in (0, 1), (k, p.returncode, p.stderr[:200])


# ── The real modules ─────────────────────────────────────────────────────────

@pytest.mark.skipif(not SKY.is_file(), reason="no SoundMon 1.0 sample")
def test_the_soundmon_1_sample(binary, tmp_path):
    i = info(binary, SKY)
    assert i == {"seconds": "150.300", "title": "REACHING FOR THE SKY", "format": "SoundMon 1.0",
                 "subsongs": "1", "positions": "94", "channels": "4"}
    vu = tmp_path / "s.vu"
    out = tmp_path / "s.wav"
    assert run(binary, "-v", str(vu), str(SKY), str(out)).returncode == 0
    rate, n, pcm = read_wav(out)
    assert n == 7515 * 882
    peak = max(map(abs, pcm))
    assert 20000 < peak < 32767                            # (loud, not clipped)
    raw = vu.read_bytes()
    assert list(raw[16:20]) == [1, 2, 2, 1]                # (all four channels heard)


@pytest.mark.parametrize("name", sorted(REAL))
def test_the_v2_modules(binary, name):
    if not V2[name].is_file():
        pytest.skip("no SoundMon 2 test module")
    kind, ticks = REAL[name]
    assert info(binary, V2[name])["format"] == kind
    i = info(binary, V2[name], "-t", "11")
    assert i["format"] == "SoundMon 1.1 - 2.0"
    assert float(i["seconds"]) == pytest.approx(ticks * 0.02, abs=1e-6)


@pytest.mark.skipif(not V3.is_file(), reason="no SoundMon 3 test module")
def test_the_v3_module(binary):
    i = info(binary, V3)
    assert (i["format"], i["seconds"], i["title"]) == ("SoundMon 2.2", "57.480", "ANTIDUST.BS")


# ── Against uade (its 2.0 replayer, as SoniqBoom runs it) ────────────────────

def _uade_registers(dump: bytes, ticks: int) -> list:
    """Per-tick (period, volume) of the four channels from a uade
    ``--write-audio`` dump: the register writes cluster at each tick; a gap
    of several tick lengths is that many ticks with no changed register."""
    evs, t = [], 0
    for off in range(16, len(dump) - 11, 12):
        td = int.from_bytes(dump[off:off + 4], "big")
        if td & 0x80000000:
            ch, ev = dump[off + 4], dump[off + 5]
            if ev in (1, 2):
                evs.append((t, ch, ev, int.from_bytes(dump[off + 6:off + 8], "big")))
        else:
            t += td
    clusters = []
    for e in evs:
        if not clusters or e[0] - clusters[-1][-1][0] > 20000:
            clusters.append([e])
        else:
            clusters[-1].append(e)
    gaps = sorted(g for g in (b[0][0] - a[0][0] for a, b in zip(clusters, clusters[1:]))
                  if 55000 < g < 85000)
    tick = gaps[len(gaps) // 2]                            # (the median tick length)
    per, vol, out = [0] * 4, [0] * 4, []
    for k, cl in enumerate(clusters):
        if k:
            for _ in range(max(1, round((cl[0][0] - clusters[k - 1][0][0]) / tick)) - 1):
                out.append(list(out[-1]))
        for _, ch, ev, val in cl:
            if ev == 1:
                vol[ch] = min(64, val & 0x7F)
            else:
                per[ch] = val
        out.append([(per[c], vol[c]) for c in range(4)])
    return out[:ticks]


def _left(path: Path) -> array.array:
    return read_wav(path)[2][0::2]


def _corr(a, b) -> float:
    n = min(len(a), len(b))
    num = sum(x * y for x, y in zip(a[:n], b[:n]))
    den = (sum(x * x for x in a[:n]) * sum(y * y for y in b[:n])) ** 0.5
    return num / den if den else 0.0


def _hf(x) -> float:
    """The energy of the first difference over the energy: the share of the
    high frequencies."""
    e = sum(v * v for v in x) or 1
    return sum((x[i] - x[i - 1]) ** 2 for i in range(1, len(x))) / e


@pytest.mark.parametrize("led", [False, True])
def test_what_is_heard_is_uades(binary, tmp_path, led):
    """The output stage is uade's (as SoniqBoom runs it: --filter=A1200
    --panning=0): a looped noise sample at period 214 — each frame the
    channel's average over its time (no aliased images: NostalgicPlayer's
    sample-at-or-before mixing has ~30 % more high-frequency energy) and,
    with the LED on, UAE's three 7000 Hz low-passes (NostalgicPlayer's 3275 Hz
    Butterworth: ~9 % less).  The same signal after uade's later start."""
    uade = shutil.which("uade123")
    if not uade:
        pytest.skip("uade123 is not installed")
    rnd = random.Random(1234)
    noise = bytes(rnd.randrange(256) for _ in range(4096))
    body = bp_module([[(1, 0, 0), (3 if led else 2, 0, 0), (2, 0, 0), (2, 0, 0)]] * 2,
                     [track((0, 25, 1, 2, 6)), EMPTY, track((0, 0, 0, 3, 1))],
                     mark=b"V.2", samples={1: (noise, 0, 4096, 64)})
    mod = write(tmp_path, body, "noise.bp")
    ours, theirs = tmp_path / "ours.wav", tmp_path / "uade.wav"
    assert run(binary, "-t", "11", "-m", "4", "-f", "0", str(mod), str(ours)).returncode == 0
    subprocess.run([uade, "-1", "--filter=A1200", "--panning=0", "-t", "4", "-f", str(theirs),
                    mod.name], cwd=tmp_path, env={**os.environ, "HOME": str(tmp_path)},
                   capture_output=True, timeout=120)
    if not theirs.is_file():
        pytest.skip("uade123 wrote nothing")
    a, b = _left(ours), _left(theirs)
    start = lambda x: next(i for i, v in enumerate(x) if abs(v) > 500)
    lag0 = start(b) - start(a)
    s0, span = int(0.3 * 44100), 44100
    ours_part = a[s0:s0 + span]
    corr, lag = max((_corr(ours_part, b[s0 + lag:s0 + lag + span]), lag)
                    for lag in range(lag0 - 3, lag0 + 4))
    # (the high frequencies' share doesn't depend on where between two
    # samples uade's start falls; the correlation does: 0.98–0.999)
    assert _hf(ours_part) / _hf(b[s0 + lag:s0 + lag + span]) == pytest.approx(1.0, abs=0.02)
    assert corr > 0.97, (corr, lag)


@pytest.mark.parametrize("case", ["V.2 as 1.1 - 2.0", "1.0"])
def test_every_tick_sets_the_registers_uade_sets(binary, tmp_path, case):
    """The first 12 s: each channel's period and volume after each tick equal
    what uade's original 2.0 replayer writes to Paula (its ``--write-audio``
    dump), tick for tick — a "V.2" module played as 1.1 - 2.0, and the 1.0
    sample played as 1.0 against uade on a copy marked "V.2" (it uses only
    effects 0, 1 and 2, which 1.0 and 1.1 - 2.0 play alike, and both play a
    looped sample's loop only)."""
    src = V2["commando - hiscore.bp"] if case.startswith("V.2") else SKY
    if not src.is_file():
        pytest.skip("no test module")
    uade = shutil.which("uade123")
    if not uade or not shutil.which(os.environ.get("CC", "cc")):
        pytest.skip("uade123 or a C compiler missing")
    trace = tmp_path / "smtrace"
    subprocess.run([os.environ.get("CC", "cc"), "-O2", "-std=c99", "-DSM_TRACE",
                    str(SRC / "soundmonrender.c"), "-lm", "-o", str(trace)], check=True,
                   capture_output=True, timeout=120)
    body = src.read_bytes()
    port_mod = tmp_path / "port.bp"
    port_mod.write_bytes(body)
    mod = tmp_path / "bp.module"                           # (what uade plays)
    mod.write_bytes(body if case.startswith("V.2") else body[:26] + b"V.2\0" + body[30:])
    dump = tmp_path / "c.dump"
    env = {**os.environ, "HOME": str(tmp_path)}
    subprocess.run([uade, "-1", "--filter=A1200", "--headphones", f"--write-audio={dump}",
                    "-e", "wav", "-f", os.devnull, "-w", "12", "--", mod.name],
                   cwd=tmp_path, env=env, capture_output=True, timeout=120)
    if not dump.is_file() or dump.stat().st_size < 1000:
        pytest.skip("this uade123 can't dump its voices")
    opts = ["-t", "11"] if case.startswith("V.2") else []
    p = subprocess.run([str(trace), *opts, "-m", "12", str(port_mod), os.devnull],
                       capture_output=True, timeout=60)
    port = []
    for line in p.stderr.decode().splitlines():
        if line.startswith("T "):
            port.append([(int(c.split()[0]), int(c.split()[1])) for c in line.split("|")[1:]])
    ticks = 550                                            # (11 s)
    assert len(port) >= ticks
    assert _uade_registers(dump.read_bytes(), ticks) == port[:ticks]
