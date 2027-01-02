# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""HivelyTracker tunes in a Logic Pro project: a channel per track from the
vendored replay's own render with the other voices left out of the mix, the
notes from the steps it plays (``soniqboom/native/hvl`` ``-m`` / ``-n``,
``core/daw/hvlsteps.py``, ``api/deep_hvl.py`` — an ``export_deep``
family).  hvl2wav is built from the vendored source (as the server does on
first use) into the test's own data dir (``tmp_data_dir``)."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_hvl, export_audio as ex, export_deep, stream
from soniqboom.core.daw import hvlsteps, midi, timeline

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _wholes, _mix_wav

HVL = ROOT / "internal" / "format-samples" / "HivelyTracker" / "Breed" / "testing123.hvl"
needs_tools = pytest.mark.skipif(
    not (shutil.which("cc") or shutil.which("clang") or shutil.which("gcc"))
    or not shutil.which("ffmpeg"), reason="no C compiler / ffmpeg")


LOG = """hvl2wav-steps 1
rate 44100
channels 3
speed 1
ins 1 3 Lead
ins 2 5 \x01Bass
row 0 0 0 6
step 0 0 13 1 0 0 0 0 0
step 0 1 1 2 12 12 32 0 0
row 5292 0 1 6
step 5292 0 15 0 0 3 16 0 0
step 6174 2 25 0 0 0 0 0 0
step 6174 1 13 0 -12 0 0 12 64
row 10584 1 0 3
step 10584 0 13 2 0 0 0 5 1
step 10584 7 13 1 0 0 0 0 0
end 15000
"""


def test_the_step_log_gives_rows_notes_and_instruments():
    lg = hvlsteps.read(LOG)
    assert (lg.rate, lg.channels, lg.speed, lg.frames) == (44100, 3, 1, 15000)
    assert lg.instruments == [(3, "Lead"), (5, "\x01Bass")]
    assert [(r.frame, r.order, r.row, r.speed, r.tempo) for r in lg.rows] == [
        (0, 0, 0, 6, 125.0), (5292, 0, 1, 6, 125.0), (10584, 1, 0, 3, 125.0)]
    on = [[(n.frame, n.note, n.inst, n.vol) for n in c] for c in lg.notes.ons]
    # voice 0: C-2 (13) on "Lead", wave length 3 (32 samples a cycle): C4 - 3 octaves + 1 octave
    # = C2, MIDI 36; then a tone portamento (no note); then E... with fx b 5: no note
    assert on[0] == [(0, 37, 0, -1)]
    # voice 1: C-1 transposed +12 on "Bass" (wave length 5) at volume 0x20: MIDI 60 - 60 + 12 = 12;
    # then C-2 transposed -12 played late (a note delay), at volume 0x40 (fx b C)
    assert on[1] == [(0, 13, 1, 32), (6174, 1, 1, 64)]
    # voice 2: a note before any instrument is no note-on; voice 7 is no voice of the tune
    assert on[2] == []
    rows, notes = hvlsteps.scaled(lg, 48000)
    assert [r.frame for r in rows] == [0, 5760, 11520] and notes.ons[1][1].frame == 6720
    g = timeline.make_grid(rows, 16320, 48000)
    assert [m[1] for m in hvlsteps.markers(rows, g)] == ["Position 000", "Position 001"]


@pytest.mark.parametrize("text", ["", "hvl2wav-steps 2", "RIFF"])
def test_a_file_that_is_no_step_log_is_refused(text):
    with pytest.raises(ValueError, match="not an hvl2wav step log"):
        hvlsteps.read(text)


def test_the_family_claims_hivelytracker_not_ahx(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_hvl",))
    assert export_deep.family_of(NS(path="/m/a.hvl", format="HivelyTracker")) == "hvl"
    assert export_deep.family_of(NS(path="/m/a.ahx", format="AHX")) is None


def test_an_hvl2wav_without_the_options_gives_the_mix_alone(tmp_path, monkeypatch):
    old = tmp_path / "hvl2wav"
    old.write_text('#!/bin/sh\necho "HVL2WAV 1.3, replayer v1.9"\necho "  -l     Print the length"\n')
    old.chmod(0o755)
    assert not deep_hvl.has_steps(str(old))
    # (rebuilt in place — the server's data dir one, when the source is newer: asked again)
    old.write_text('#!/bin/sh\necho "HVL2WAV 1.3, replayer v1.9"\n'
                   'echo "  -mn    Leave voices out"\necho "  -nfile Write the rows"\n')
    assert deep_hvl.has_steps(str(old))
    old.write_text('#!/bin/sh\necho "HVL2WAV 1.3, replayer v1.9"\necho "  -l     Print the length"\n')

    async def none():
        return None
    monkeypatch.setattr(deep_hvl, "_binary", none)
    src = tmp_path / "x.hvl"
    src.write_bytes(b"HVL\x01")
    assert asyncio.run(deep_hvl.prepare(NS(id="t", work=tmp_path, idx=0), NS(), NS(frames=1, rate=44100),
                                        src, 44100)) is None


# ── the real tune ───────────────────────────────────────────────────────────

def _real(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/format-samples")
    return path


def _pcm(path: Path, seconds: float) -> "array.array":
    _tag, ch, rate, bits, off, frames = ex._wav_info(path)
    assert bits == 16 and ch == 2
    a = array.array("h")
    with open(path, "rb") as fh:
        fh.seek(off)
        a.frombytes(fh.read(min(frames, int(seconds * rate)) * 4))
    if sys.byteorder == "big":
        a.byteswap()
    return a


def _db(x: float) -> float:
    return 20 * math.log10(max(x, 1e-12))


def _first_sounds(x: "array.array", frames: "list[int]") -> "list[int]":
    def rms(i: int) -> float:
        seg = x[i * 88:i * 88 + 88]
        return math.sqrt(sum(s * s for s in seg) / max(1, len(seg)))
    out = []
    for f in frames:
        p = f // 44
        if p < 8 or (p + 40) * 88 >= len(x) or max(rms(j) for j in range(p - 6, p - 1)) > 30:
            continue
        j = next((j for j in range(p - 5, p + 40) if rms(j) > 100), None)
        if j is not None:
            out.append(j - p)
    return out


@needs_tools
def test_a_real_tunes_channels_add_up_to_the_render_that_plays_and_its_notes_sound(
        tmp_path, tmp_data_dir):
    path = _real(HVL)

    async def go():
        mix = await stream._render_hvl(path)                  # (the play's own render)
        try:
            ref = ex._Ref(mix, ex._wav_info(mix), 1.0)
            exp = NS(id="t", work=tmp_path, idx=0)
            src = tmp_path / "000"
            shutil.copyfile(path, src)
            t0 = time.monotonic()
            d = await deep_hvl.prepare(exp, NS(path=str(path)), ref, src, 44100)
            assert d is not None and d.unit == "channel" and d.key == "hvl"
            assert d.names == [f"Channel {c + 1}" for c in range(5)]
            outs = {v: tmp_path / f"v{v}.wav" for v in range(5)}
            heard = await asyncio.gather(*(d.stem(v, outs[v], lambda f: None) for v in outs))
            took = time.monotonic() - t0
            lens = {v: ex._wav_info(outs[v])[5] for v in outs if heard[v]}
            tl = await d.timeline(44100, ref.frames)
            pcm = await asyncio.to_thread(_pcm, mix, 9999)
            stems = {v: await asyncio.to_thread(_pcm, outs[v], 9999) for v in outs if heard[v]}
            await d.close()
            assert not (tmp_path / "hvl").exists()
            return d, tl, pcm, stems, ref, lens, heard, took
        finally:
            mix.unlink(missing_ok=True)

    d, tl, mix, stems, ref, lens, heard, took = asyncio.run(go())
    assert all(heard) and set(lens.values()) == {ref.frames}
    tot = [sum(col) for col in zip(*stems.values())]
    e_mix = math.sqrt(sum(x * x for x in mix) / len(mix))
    err = math.sqrt(sum((a - b) ** 2 for a, b in zip(mix, tot)) / len(mix))
    clip = [max(-32768, min(32767, x)) for x in tot]
    print(f"{path.name}: 5 channels, tool {took:.1f} s; sum vs mix residual "
          f"{_db(err / e_mix):+.1f} dB, {sum(a != b for a, b in zip(mix, tot))} samples apart "
          f"(the mix clipped), with the sum clipped as the mix is: "
          f"{sum(a != b for a, b in zip(mix, clip))} apart")
    assert clip == list(mix)                                     # (to the sample)
    assert _db(err / e_mix) < -60
    total = sum(len(o) for o in tl["notes"].ons)
    print(f"   notes {total}, per channel {[len(o) for o in tl['notes'].ons]}, rows "
          f"{len(tl['rows'])}, grid exact {tl['grid'].exact}, tempi "
          f"{[round(b, 2) for b in tl['grid'].stretch_bpms()[:4]]}, markers {len(tl['markers'])}")
    assert not tl["free"] and total == 800
    assert tl["inst_labels"][:2] == ["01 aslead", "02 Filtered Bassdrum1"]
    firsts, shifted = [], []
    for v, s in stems.items():
        frames = [n.frame for n in tl["notes"].ons[v]]
        assert frames == sorted(frames)
        firsts += _first_sounds(s, frames)
        shifted += _first_sounds(s, [f + 2205 for f in frames])
    near = sum(abs(x) <= 5 for x in firsts) / max(1, len(firsts))
    print(f"   notes after silence: {len(firsts)}, first sound within 5 ms: {near:.1%}")
    assert len(firsts) >= 10 and near >= 0.9
    assert sum(abs(x) <= 5 for x in shifted) / max(1, len(shifted)) < 0.3


@needs_tools
def test_hvl2wavs_mute_and_step_options(tmp_path, tmp_data_dir):
    path = _real(HVL)
    binary = asyncio.run(deep_hvl._binary())
    assert binary and deep_hvl.has_steps(binary)

    def run(*args) -> bytes:
        out = tmp_path / "o.wav"
        subprocess.run([binary, "-f44100", *args, f"-o{out}", str(path)], capture_output=True,
                       check=True)
        return out.read_bytes()
    plain = run()
    assert run("-m0") == plain                       # (no voice left out: the render as it is)
    silent = run("-m0x1f")
    assert len(silent) == len(plain) and not silent[44:].strip(b"\0")
    r = subprocess.run([binary, "-l", f"-n{tmp_path / 's.txt'}", "-f44100", str(path)],
                       capture_output=True, check=True)
    assert r.stdout.startswith(b"length 3840 1")
    lg = hvlsteps.read((tmp_path / "s.txt").read_text("latin-1"))
    assert lg.frames == (len(plain) - 44) // 4 and lg.rows[0].frame == 0 and len(lg.rows) == 640
    # a tune at 4 calls a frame (the header's speed multiplier): each call makes 220 samples
    # of the 882 written a 50 Hz frame — the log's frames are where the WAV has them
    x4 = tmp_path / "x4.hvl"
    data = bytearray(path.read_bytes())
    data[6] |= 0x60
    x4.write_bytes(bytes(data))
    subprocess.run([binary, "-f44100", f"-o{tmp_path / 'x4.wav'}", str(x4)], capture_output=True,
                   check=True)
    subprocess.run([binary, "-l", f"-n{tmp_path / 'x4.txt'}", "-f44100", str(x4)],
                   capture_output=True, check=True)
    lg4 = hvlsteps.read((tmp_path / "x4.txt").read_text("latin-1"))
    assert (lg4.speed, lg4.frames) == (4, ((tmp_path / "x4.wav").stat().st_size - 44) // 4)
    assert [r.frame for r in lg4.rows[:3]] == [0, 882 + 2 * 220, 3 * 882]


@needs_tools
def test_a_real_tunes_logic_zip_has_its_channels_notes_and_instruments(app, monkeypatch):
    path = _real(HVL)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_hvl",))
    tid = app.add(id="trkHVLtest123", path=str(path), format="HivelyTracker", title=path.stem,
                  artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = f"Test - {path.stem}"
    assert (st["family"], st["layout"], st["projects"]) == ("hvl", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 5 and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == 5
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == 5 and sum(regions.values()) > 100
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] == 800
    held = sum(len(r["notes"]) for r in m["midi_regions"])
    assert st["notes"] - 10 <= held <= st["notes"]
    assert [n for n in names if n.endswith(".exs")]
    mix, rate, bits, ch = _wav_audio(_mix_wav(zf, folder))
    assert (rate, bits, ch) == (44100, 16, 2)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "5 audio tracks, one per channel" in about and "Tracks engine: hvl2wav" in about
    assert "with the tempo and the order list as markers" in about
    print(f"{path.name}: 5 channels, {st['notes']} notes, {st['midi_tracks']} MIDI tracks, "
          f"export {took:.1f} s")
