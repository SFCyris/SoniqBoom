# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An MSX MGSDRV song in a Logic Pro project: a track per chip voice (PSG,
SCC, OPLL) — kssrender's play with libkss's channel masks — and the voices'
notes read from the register writes kssrender logs (``core/daw/kss.py``,
``api/deep_kss.py`` — an ``export_deep`` family).

The real-file tests need kssrender 1.3 (``-M``, ``-L``, ``-n``): the one
named by ``SB_TEST_KSSRENDER``, else the one on PATH — skipped where it is
older."""
from __future__ import annotations

import array
import asyncio
import math
import os
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_kss, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.core import metadata
from soniqboom.core.daw import kss, midi, s98

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _wholes, _mix_wav

MGS_DIR = ROOT / "internal" / "testdata" / "mgsdrv"
KSSR = os.environ.get("SB_TEST_KSSRENDER") or shutil.which("kssrender")
HAS_KSSR = bool(KSSR and os.path.isfile(KSSR) and deep_kss.tool_ok(KSSR))
needs_kssr = pytest.mark.skipif(not HAS_KSSR or not shutil.which("ffmpeg"),
                                reason="no kssrender 1.3 (SB_TEST_KSSRENDER) / ffmpeg")
R = 44100
# (sha-256 of kssrender 1.2's render of SC-OPEN.MGS with ``metadata.mgs_render_args``)
SC_OPEN_1_2 = "ea11250b522ef12d33adc1df64b767d2d7809d14fc308a5e21739e9b5ee66f05"


# ── the register log ────────────────────────────────────────────────────────

def _log(lines: "list[str]", *, fmpac: int = 1, end: int = 44100, rate: int = R,
         msx_audio: int = 0, kind: str = "mgs") -> bytes:
    head = (f"# kssrender-log 1 rate={rate} cpu=7159090 fmpac={fmpac} msx_audio={msx_audio} "
            f"sn76489=0 pal=0 type={kind}")
    return ("\n".join([head, *lines, f"# end {end}"]) + "\n").encode()


def _psg(frame: int, reg: int, val: int) -> "list[str]":
    return [f"{frame} io a0 {reg:02x}", f"{frame} io a1 {val:02x}"]


def _opll(frame: int, reg: int, val: int) -> "list[str]":
    return [f"{frame} io 7c {reg:02x}", f"{frame} io 7d {val:02x}"]


def _scc_wave(frame: int, ch: int, wave_: "list[int]") -> "list[str]":
    return [f"{frame} scc {32 * ch + i:02x} {b & 0xFF:02x}" for i, b in enumerate(wave_)]


SAW = [(i * 8 - 128) for i in range(32)]
SQUARE = [100] * 16 + [-100] * 16


def test_a_register_log_is_read_with_its_rate_its_writes_and_its_end():
    lg = kss.read_log(_log(["0 io a0 07", "0 io a1 38", "12 scc d0 0f", "13 io aa 80", "x y",
                            "14 io aa 00", "15 io c0 01", "16 io ab 0e"], end=4410))
    assert (lg.rate, lg.fmpac, lg.mgs, lg.end) == (R, True, True, 4410)
    assert lg.io == [(0, 0xA0, 0x07), (0, 0xA1, 0x38)] and lg.scc == [(12, 0xD0, 0x0F)]
    # a key click on the 1-bit DAC sounds (no voice reads it); the PPI's other bits, and
    # MSX-AUDIO's ports where the song has none, don't
    assert lg.other == 1
    assert kss.read_log(_log(["15 io c0 01"], msx_audio=1)).other == 1
    with pytest.raises(ValueError):
        kss.read_log(b"RIFF....")
    with pytest.raises(ValueError):
        kss.read_log(b"# kssrender-log 1 cpu=1\n")


def test_the_voices_are_named_by_chip_and_masked_by_libkss_bits():
    lg = kss.read_log(_log([]))
    names = [v.name for v in kss.all_voices(lg)]
    assert names == (["PSG A", "PSG B", "PSG C"] + [f"SCC {i}" for i in range(1, 6)]
                     + [f"OPLL {i}" for i in range(1, 10)] + ["OPLL Rhythm"])
    assert len(kss.all_voices(kss.read_log(_log([], fmpac=0)))) == 8   # (no FM-PAC: no OPLL)
    v = {x.name: x for x in kss.all_voices(lg)}
    # a set bit mutes: everything but the voice; the other chips off
    assert kss.mask_args(v["PSG B"]) == ["-M", "psg:0x5", "-M", "scc:off", "-M", "opll:off"]
    assert kss.mask_args(v["SCC 5"]) == ["-M", "scc:0xf", "-M", "psg:off", "-M", "opll:off"]
    assert kss.mask_args(v["OPLL 9"]) == ["-M", "opll:0x3eff", "-M", "psg:off", "-M", "scc:off"]
    # (the drums: bits 9-13 kept, the nine FM channels masked)
    assert kss.mask_args(v["OPLL Rhythm"]) == ["-M", "opll:0x1ff", "-M", "psg:off", "-M", "scc:off"]


def test_a_chips_writes_in_one_burst_are_at_its_first_and_bursts_are_apart():
    # (the driver's tick: a burst of writes a few ms long, 1/60 s apart)
    lines = _psg(100, 0, 0x1C) + _psg(150, 8, 0x0F) + _opll(160, 0x10, 0xAC) + _psg(900, 8, 0)
    psg, opll, scc = kss.bursts(kss.read_log(_log(lines)))
    assert psg == [(100, 0, 0x1C), (100, 8, 0x0F), (900, 8, 0)]
    assert opll == [(160, 0x10, 0xAC)] and scc == []
    # (writes that never pause for 3 ms: a burst still ends after a tick, 1/60 s)
    stream = [w for f in range(0, 2205, 100) for w in _psg(f, 8, 0x0F)]
    psg, _o, _s = kss.bursts(kss.read_log(_log(stream)))
    assert sorted({t for t, _r, _v in psg}) == [0, 800, 1600]


def test_psg_and_opll_notes_are_read_by_the_s98_reader_at_their_frames():
    lines = (_psg(0, 7, 0x3E) + _psg(441, 0, 0xFE) + _psg(441, 1, 0x00) + _psg(441, 8, 0x0F)
             + _psg(8820, 8, 0x00)
             # OPLL channel 2: Piano (3), volume 0; A4 (F-num 288, block 4), key on, then off
             + _opll(4410, 0x31, 0x30) + _opll(4410, 0x11, 0x20) + _opll(4410, 0x21, 0x19)
             + _opll(13230, 0x21, 0x09))
    lg = kss.read_log(_log(lines))
    vs = kss.heard(lg)
    assert [v.name for v in vs] == ["PSG A", "OPLL 2"]
    n, labels = kss.notes(lg, vs, rate=R, frames=R)
    (a,), (b,) = n.ons
    # PSG A: period 254 at 1.789773 MHz → 440.4 Hz, A4 (MIDI 69; a note is MIDI + 1)
    # (a sound is named with its chip where the tune plays more than one)
    assert (a.frame, a.note, labels[a.inst], a.vol) == (441, 70, "tone (AY-3-8910)", 127)
    assert n.offs[0] == [8820]
    # OPLL 2: F-num 288 block 4 at 3.579545 MHz → 440.0 Hz; its built-in instrument by name
    assert (b.frame, b.note, labels[b.inst]) == (4410, 70, "Piano (YM2413)") and n.offs[1] == [13230]
    # 48 kHz: the same notes at their times
    n48, _ = kss.notes(lg, vs, rate=48000, frames=48000)
    assert [x.frame for x in n48.ons[0]] == [480] and [x.frame for x in n48.ons[1]] == [4800]


def test_scc_notes_start_where_a_voice_sounds_or_its_waveform_changes_and_pitch_moves_carry():
    lines = (["0 scc e1 1f"] + _scc_wave(0, 0, SAW) + _scc_wave(0, 1, SQUARE)
             # SCC 1: period 253 → 3579545 / (32 · 254) = 440.4 Hz, volume 15
             + ["441 scc c0 fd", "441 scc d0 0f"]
             # a vibrato of a few cents: the same note
             + ["1323 scc c0 fc", "2205 scc c0 fd"]
             # a new waveform at the same pitch: a new note, a new instrument
             + [f"4410 scc {i:02x} {b & 0xFF:02x}" for i, b in enumerate(SQUARE)]
             # quieter: no new note; then a rise of 3 steps or more: a new note
             + ["6615 scc d0 08", "8820 scc d0 0c"]
             # off: volume 0
             + ["11025 scc d0 00"]
             # SCC 2: an octave up (period 126), volume 7 — disabled first, then enabled
             + ["13230 scc e1 1d", "13230 scc c2 7e", "13230 scc d1 07", "17640 scc e1 1f"])
    lg = kss.read_log(_log(lines))
    vs = kss.heard(lg)
    assert [v.name for v in vs] == ["SCC 1", "SCC 2"]
    n, labels = kss.notes(lg, vs, rate=R, frames=2 * R)
    one, two = n.ons
    assert [(x.frame, x.note, labels[x.inst]) for x in one] == [
        (441, 70, "SCC wave 01"), (4410, 70, "SCC wave 02"), (8820, 70, "SCC wave 02")]
    assert one[0].vol == 127 and one[2].vol < 127 and n.offs[0] == [11025]
    assert [(x.frame, x.note, labels[x.inst]) for x in two] == [(17640, 82, "SCC wave 02")]
    assert two[0].vol == s98._vel_db(20 * math.log10(15 / 7))


def test_the_opll_rhythm_is_a_voice_where_channel_7_9_key_ons_key_its_drums():
    # (in rhythm mode the drums also sound by channels 7-9's key-on bits: the
    # rhythm's stem tells whether they did — a silent one is left out)
    lines = _opll(0, 0x0E, 0x20) + _opll(0, 0x16, 0x20) + _opll(0, 0x26, 0x15)
    assert [v.name for v in kss.heard(kss.read_log(_log(lines)))] == ["OPLL 7", "OPLL Rhythm"]
    # rhythm mode set after the key-on: the same
    lines = _opll(0, 0x16, 0x20) + _opll(0, 0x26, 0x15) + _opll(9000, 0x0E, 0x20)
    assert "OPLL Rhythm" in [v.name for v in kss.heard(kss.read_log(_log(lines)))]
    # rhythm mode alone (as a driver sets it up), or channel 7 outside it: no drums
    for lines in (_opll(0, 0x0E, 0x20) + _opll(0, 0x10, 0x20) + _opll(0, 0x20, 0x15),
                  _opll(0, 0x16, 0x20) + _opll(0, 0x26, 0x15)):
        assert "OPLL Rhythm" not in [v.name for v in kss.heard(kss.read_log(_log(lines)))]


def test_a_silent_or_disabled_scc_voice_is_not_heard():
    lines = (["0 scc e1 1e"] + _scc_wave(0, 0, SAW) + ["10 scc c0 fd", "10 scc d0 0f"]   # (disabled)
             + _scc_wave(0, 1, SAW) + ["10 scc c2 08", "10 scc d1 0f"]                  # (period 8)
             + ["10 scc c4 fd", "10 scc d2 0f"])                                        # (no waveform)
    assert kss.heard(kss.read_log(_log(lines))) == []


def test_the_family_claims_mgsdrv_songs_only(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_kss",))
    assert export_deep.family_of(NS(path="/m/x/SC-OPEN.MGS", format="MGSDRV")) == "kss"
    assert export_deep.family_of(NS(path="/m/x/a.s98", format="S98")) is None
    # (a KSS file is libgme's voice family's, whoever renders it)
    assert export_deep.family_of(NS(path="/m/x/arcus 1.kss", format="KSS")) is None


def test_a_kssrender_older_than_1_3_gives_the_mix(tmp_path, monkeypatch):
    old = tmp_path / "kssrender"
    old.write_text("#!/bin/sh\necho 'kssrender 1.2 (libkss 2ed958823237)'\n")
    old.chmod(0o755)
    assert deep_kss.tool_ok(str(old)) is False
    from soniqboom.api import stream as _s
    monkeypatch.setattr(_s.settings, "kssrender_path", str(old))
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[], base="Test")
    got = asyncio.run(deep_kss.prepare(exp, NS(path="/m/a.mgs", format="MGSDRV"), None,
                                       tmp_path / "a.mgs", R))
    assert got is None


def _fake_kssrender(tmp_path: Path) -> Path:
    """A kssrender 1.3 stand-in: ``-n LOG`` gets the text of $KSS_FAKE_LOG."""
    fake = tmp_path / "kssrender"
    fake.write_text("#!/bin/sh\n"
                    "[ \"$1\" = --version ] && { echo 'kssrender 1.3 (libkss 2ed958823237)'; exit 0; }\n"
                    "while [ $# -gt 0 ]; do [ \"$1\" = -n ] && cp \"$KSS_FAKE_LOG\" \"$2\"; shift; done\n"
                    "echo seconds=0.100\n")
    fake.chmod(0o755)
    return fake


def _wav(path: Path, frames: int, level: int = 0) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(R)
        w.writeframes(array.array("h", [level] * (2 * frames)).tobytes())


@pytest.mark.parametrize("why,log,frames,level,made", [
    ("a voice", _log(_psg(0, 7, 0x3E) + _psg(0, 8, 0x0F) + _psg(0, 0, 0x40), end=4410), 4410, 0, True),
    ("a loud mix: the note says so", _log(_psg(0, 7, 0x3E) + _psg(0, 8, 0x0F) + _psg(0, 0, 0x40),
                                          end=4410), 4410, 30000, True),
    ("a key click", _log(_psg(0, 7, 0x3E) + _psg(0, 8, 0x0F) + ["0 io aa 80"], end=4410), 4410, 0,
     False),
    ("another length than the render", _log(_psg(0, 7, 0x3E) + _psg(0, 8, 0x0F), end=8820), 4410, 0,
     False),
    ("not an MGSDRV song", _log(_psg(0, 7, 0x3E) + _psg(0, 8, 0x0F), end=4410, kind="kss"), 4410, 0,
     False),
    ("nothing audible", _log(_psg(0, 7, 0x3F), end=4410), 4410, 0, False)])
def test_prepare_gives_the_voices_or_the_mix(tmp_path, monkeypatch, why, log, frames, level, made):
    from soniqboom.api import stream as _s
    fake = _fake_kssrender(tmp_path)
    (tmp_path / "log.txt").write_bytes(log)
    monkeypatch.setenv("KSS_FAKE_LOG", str(tmp_path / "log.txt"))
    monkeypatch.setattr(_s.settings, "kssrender_path", str(fake))
    _wav(tmp_path / "ref.wav", frames, level)
    ref = ex._Ref(tmp_path / "ref.wav", ex._wav_info(tmp_path / "ref.wav"), 1.0)
    (tmp_path / "s.mgs").write_bytes(b"MGS314\r\n")
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[("x", tmp_path / "s.mgs")], base="Test")
    d = asyncio.run(deep_kss.prepare(exp, NS(path="/m/s.mgs", format="MGSDRV"), ref,
                                     tmp_path / "s.mgs", R))
    assert (d is not None) == made, why
    if d is not None:
        assert d.names == ["PSG A"] and bool(d.note) == (level > deep_kss._SOFT)
        asyncio.run(d.close())
    assert not (tmp_path / "kss").exists()               # (nothing left behind)


# ── real songs ──────────────────────────────────────────────────────────────

def _render(path: Path, out: Path, *extra: str) -> "array.array":
    subprocess.run([KSSR, *metadata.mgs_render_args(), *extra, str(path), str(out)], check=True)
    with wave.open(str(out)) as w:
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return a


def _residual_db(parts, full) -> float:
    tot = [0] * len(full)
    for a in parts:
        for i, x in enumerate(a):
            if x:
                tot[i] += x
    rms = lambda xs: math.sqrt(sum(x * x for x in xs) / max(1, len(xs)))       # noqa: E731
    res = rms([t - m for t, m in zip(tot, full)])
    return 20 * math.log10(max(res, 1e-9) / rms(full))


def _onsets(stem: "array.array", ons, quiet: int = 1323, level: int = 64) -> "list[int]":
    """Frames from each note to its sound, for the notes that start from
    silence (the stem quiet for ``quiet`` frames before): where |x| first
    passes ``level`` within 50 ms after the note (searched from 20 ms
    before it)."""
    mono = [max(abs(stem[2 * i]), abs(stem[2 * i + 1])) for i in range(len(stem) // 2)]
    out = []
    for n in ons:
        f = n.frame
        if f < quiet or f + 2205 > len(mono) or max(mono[f - quiet:f - 882]) > level // 4:
            continue
        hit = next((i for i in range(f - 882, f + 2205) if mono[i] > level), None)
        if hit is not None:
            out.append(hit - f)
    return out


@needs_kssr
@pytest.mark.parametrize("name,voices,db", [
    ("SC-OPEN", ["PSG A", "PSG B", "PSG C", "SCC 1", "SCC 2", "SCC 3", "SCC 4", "SCC 5"]
     + [f"OPLL {i}" for i in range(1, 10)], -50),
    ("Mario-Net - Theme", ["PSG A", "PSG C"] + [f"OPLL {i}" for i in range(1, 7)] + ["OPLL Rhythm"], -50),
    ("Star", [f"OPLL {i}" for i in range(1, 6)], -50)])
def test_a_real_songs_voices_add_up_to_the_render_that_plays_and_its_notes_are_where_they_sound(
        tmp_path, monkeypatch, name, voices, db):
    path = MGS_DIR / f"{name}.MGS"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/mgsdrv")
    from soniqboom.api import stream as _s
    monkeypatch.setattr(_s.settings, "kssrender_path", KSSR)
    full = _render(path, tmp_path / "ref.wav")
    info = ex._wav_info(tmp_path / "ref.wav")
    ref = ex._Ref(tmp_path / "ref.wav", info, 1.0)
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=[("x", path)], base="Test")

    async def go():
        t0 = time.monotonic()
        d = await deep_kss.prepare(exp, NS(path=str(path), format="MGSDRV"), ref, path, R)
        assert d is not None and d.names == voices and d.unit == "voice" and d.key == "kss"
        assert d.engine[0][0] == "Tracks engine" and re.search(r"kssrender 1\.\d", d.engine[0][1])
        parts = []
        for v in range(len(d.names)):
            out = tmp_path / f"v{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            with wave.open(str(out)) as w:
                assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (R, 2, 2)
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
    assert all(n) and tl["vol_max"] == 127 and tl["free"]
    assert all(all(a.frame <= b.frame for a, b in zip(x, x[1:])) for x in tl["notes"].ons)
    # a note that starts from silence sounds from it on, within ~12 ms (the driver's burst)
    offs = [o for v in range(len(parts)) for o in _onsets(parts[v], tl["notes"].ons[v])]
    assert offs and sum(1 for o in offs if 0 <= o <= 530) >= 0.95 * len(offs), sorted(offs)
    assert min(offs) >= -44, sorted(offs)                # (never more than 1 ms after its sound)
    offs.sort()
    print(f"MGS {name}: {len(d.names)} voices; sum vs render {got:.1f} dB; notes "
          f"{dict(zip(d.names, n))}; instruments {len(tl['inst_labels'])}; onsets from silence "
          f"{len(offs)}: min {offs[0] / 44.1:.1f} ms, median {offs[len(offs) // 2] / 44.1:.1f} ms, "
          f"max {offs[-1] / 44.1:.1f} ms; "
          f"voices made in {stems_s:.1f} s")


@needs_kssr
def test_the_default_render_is_1_2s_and_the_same_with_the_register_log_and_all_muted_is_silence(tmp_path):
    path = MGS_DIR / "SC-OPEN.MGS"
    if not path.is_file():
        pytest.skip("no SC-OPEN.MGS in internal/testdata/mgsdrv")
    plain = (tmp_path / "a.wav", tmp_path / "b.wav")
    a = _render(path, plain[0])
    b = _render(path, plain[1], "-n", str(tmp_path / "log.txt"))
    assert plain[0].read_bytes() == plain[1].read_bytes() and any(a) and len(a) == len(b)
    # the play's render is kssrender 1.2's to the byte (libkss at build.sh's pinned commit)
    import hashlib
    assert hashlib.sha256(plain[0].read_bytes()).hexdigest() == SC_OPEN_1_2
    lg = kss.read_log((tmp_path / "log.txt").read_bytes())
    assert 2 * lg.end == len(a) and lg.io and lg.scc
    # every chip muted: silence, as long as the song
    z = _render(path, tmp_path / "z.wav", "-M", "psg:off", "-M", "scc:off", "-M", "opll:off",
                "-L", str(lg.end))
    assert len(z) == len(a) and not any(z)
    # (a bad mask is a usage error)
    r = subprocess.run([KSSR, "-M", "fm:1", str(path), str(tmp_path / "x.wav")], capture_output=True)
    assert r.returncode == 2


@needs_kssr
@pytest.mark.parametrize("name,voices", [("SC-OPEN", 17), ("Star", 5)])
def test_a_real_songs_logic_zip_has_its_voices_notes_and_instruments(app, monkeypatch, name, voices):
    path = MGS_DIR / f"{name}.MGS"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/mgsdrv")
    from soniqboom.api import stream as _s
    monkeypatch.setattr(_s.settings, "kssrender_path", KSSR)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_kss",))
    tid = app.add(id=f"trkMGS{name[:5].replace(' ', '')}", path=str(path), format="MGSDRV",
                  title="Opening", artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = "Test - Opening"
    assert (st["family"], st["layout"], st["projects"]) == ("kss", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == voices and st["skipped"] == 0 and st.get("unit") == "voice"
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=R)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == voices
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=R)
    assert len(regions) == voices and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert st["notes"] * 0.98 <= sum(len(r["notes"]) for r in regs) <= st["notes"]
    assert st["midi_tracks"] == len(regs)
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    insts = [n for n in names if n.endswith(".exs")]
    assert insts
    mix = array.array("h")
    mix.frombytes(_wav_audio(_mix_wav(zf, folder))[0])
    parts = []
    for n in names:
        if n in wholes:
            a = array.array("h")
            a.frombytes(_wav_audio(zf.read(n))[0])
            parts.append(a)
    assert len(parts) == voices and all(len(a) == len(mix) for a in parts)
    db = _residual_db(parts, mix)
    assert db < -50, db
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{voices} audio tracks, one per voice" in about and "Tracks engine: kssrender 1." in about
    assert "libkss's channel masks" in about
    print(f"MGS {name} Logic ZIP: voices sum vs mix {db:.1f} dB; notes {st['notes']}, "
          f"MIDI tracks {st['midi_tracks']}, instruments {len(insts)}; made in {took:.1f} s")
