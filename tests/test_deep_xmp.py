# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Modules libxmp plays (xmprender) in a Logic Pro project: a channel per
track from xmprender's own render with the other channels muted, the notes
from the rows libxmp plays (``core/daw/xmprows.py``, ``api/deep_xmp.py`` — an
``export_deep`` family).

The real-file tests need xmprender 1.1 (``-k`` / ``-g``): the one named by
``SB_TEST_XMPRENDER``, else the installed one where it is new enough."""
from __future__ import annotations

import array
import asyncio
import math
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_xmp, export_audio as ex, export_deep, stream
from soniqboom.core.daw import midi, timeline, xmprows

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _wholes, _mix_wav

NP = ROOT / "internal" / "testdata" / "nostalgicplayer"


def _tool() -> "str | None":
    t = os.environ.get("SB_TEST_XMPRENDER") or shutil.which("xmprender")
    return t if t and os.path.isfile(t) and deep_xmp.new_enough(t) else None


TOOL = _tool()
needs_tool = pytest.mark.skipif(not TOOL or not shutil.which("ffmpeg"),
                                reason="no xmprender 1.1 (SB_TEST_XMPRENDER) / ffmpeg")


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.setattr(stream.settings, "xmprender_path", TOOL or "")
    return TOOL


LOG = """xmprender-rows 1
rate 44100
channels 3
vol_base 255
ins 1 Bass
ins 2 -
ins 3 \x7fLead
row 0 0 2 0 6 125
ev 0 49 1 0 0 0 0 0
ev 1 61 0 0 0 0 0 0
ev 2 0 3 0 0 0 0 0
row 5292 0 2 1 6 125
ev 0 0 2 0 0 0 0 0
ev 1 0 2 0 0 0 0 0
ev 2 73 0 256 0 0 0 0
row 10584 1 5 0 3 150
ev 0 50 0 129 0 0 0 0
ev 1 61 0 0 0 0 0 0
ev 2 130 0 0 0 0 0 0
ev 7 49 1 0 0 0 0 0
end 15000
"""


def test_the_row_log_gives_rows_notes_and_instruments():
    lg = xmprows.read(LOG)
    assert (lg.rate, lg.channels, lg.vol_base, lg.frames) == (44100, 3, 255, 15000)
    assert lg.instruments == ["Bass", "", "\x7fLead"]
    assert [(r.frame, r.order, r.pattern, r.row, r.speed, r.tempo, r.rpb) for r in lg.rows] == [
        (0, 0, 2, 0, 6, 125.0, 4), (5292, 0, 2, 1, 6, 125.0, 4), (10584, 1, 5, 0, 3, 150.0, 4)]
    on = [[(n.frame, n.note, n.inst, n.vol) for n in c] for c in lg.notes.ons]
    # channel 0: a note with instrument 1, then (instrument 2 named alone) a note that plays it;
    # channel 1: a note before any instrument is no note-on — the next one plays instrument 2;
    # channel 2: the volume column's 255 of 255 is 64 of 64, 128 of 255 is 32; then a cut
    assert on[0] == [(0, 49, 0, -1), (10584, 50, 1, 32)]
    assert on[1] == [(10584, 61, 1, -1)]
    assert on[2] == [(5292, 73, 2, 64)]
    assert lg.notes.offs == [[], [], [10584]]
    # (a channel past the module's own is left out)
    rows, notes = xmprows.scaled(lg, 48000)
    assert [r.frame for r in rows] == [0, 5760, 11520] and notes.ons[2][0].frame == 5760
    assert notes.offs[2] == [11520] and xmprows.scaled(lg, 44100) == (lg.rows, lg.notes)


@pytest.mark.parametrize("text", ["", "xmprender-rows 2\n", "RIFF"])
def test_a_file_that_is_no_row_log_is_refused(text):
    with pytest.raises(ValueError, match="not an xmprender row log"):
        xmprows.read(text)


def test_a_cut_short_log_has_no_end():
    assert xmprows.read(LOG.replace("end 15000\n", "")).frames == -1


def test_the_family_claims_libxmps_modules_and_the_packed_ones(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_xmp",))
    for name, fmt in (("a.musx", "Archimedes Tracker"), ("a.fnk", "Funktracker"),
                      ("a.liq", "Liquid Tracker"), ("a.mgt", "Megatracker"),
                      ("a.coco", "Coconizer"), ("a.tip", "Titanics Player"),
                      ("a.ntc", "NoiseTracker Compressed"), ("a.p30a", "The Player 3.0A")):
        assert export_deep.family_of(NS(path=f"/m/{name}", format=fmt)) == "xmp", name
    # (libopenmpt's and uade's modules are not this family's)
    assert export_deep.family_of(NS(path="/m/a.mod", format="Protracker")) is None
    assert export_deep.family_of(NS(path="/m/a.xm", format="FastTracker 2")) is None


FAKE = """#!/bin/sh
echo "xmprender 1.0 (libxmp 4.7.4)"
"""


def test_an_old_xmprender_a_later_sequence_and_no_xmprender_give_the_mix_alone(tmp_path, monkeypatch):
    old = tmp_path / "xmprender"
    old.write_text(FAKE)
    old.chmod(0o755)
    assert not deep_xmp.new_enough(str(old))
    ref = NS(frames=44100, rate=44100)
    src = tmp_path / "x.fnk"
    src.write_bytes(b"x")
    monkeypatch.setattr(deep_xmp, "_binary", lambda: str(old))
    assert asyncio.run(deep_xmp.prepare(NS(id="t", work=tmp_path, idx=0), NS(), ref, src,
                                        44100)) is None
    monkeypatch.setattr(deep_xmp, "_binary", lambda: None)
    assert asyncio.run(deep_xmp.prepare(NS(id="t", work=tmp_path, idx=0), NS(), ref, src,
                                        44100)) is None
    if TOOL:
        monkeypatch.setattr(deep_xmp, "_binary", lambda: TOOL)
        assert asyncio.run(deep_xmp.prepare(NS(id="t", work=tmp_path, idx=1), NS(), ref, src,
                                            44100)) is None
    assert not (tmp_path / "xmp").exists()


# ── real modules ────────────────────────────────────────────────────────────

def _real(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata")
    return path


def _pcm(path: Path, seconds: float) -> "array.array":
    """The first ``seconds`` of a 16-bit stereo WAV, interleaved."""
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
    """For each note that starts after 5 ms of silence: ms from the note to
    its channel's first millisecond louder than 100 (RMS, both sides)."""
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


REAL = [
    # (file, channels, silent channels, sum vs mix: residual dB at most (the mix clips where
    #  it is above -60), notes in the whole module)
    (NP / "coconizer" / "Choir.coco", 4, set(), -70, 851),
    (NP / "funktracker" / "Battleship.fnk", 4, set(), -65, 3176),
    (NP / "archimedestracker" / "8 Trk Tune.musx", 8, set(), -20, 2710),
    (NP / "noisetrackercompressed" / "Suburbia.ntc", 4, set(), -60, 1146),
]


@needs_tool
@pytest.mark.parametrize("path,channels,quiet,resid,count", REAL, ids=[r[0].name for r in REAL])
def test_a_real_modules_channels_add_up_to_the_render_that_plays_and_its_notes_sound(
        tmp_path, tool, path, channels, quiet, resid, count):
    _real(path)
    secs = 30.0

    async def go():
        mix = await stream._render_xmp(path)                   # (the play's own render)
        try:
            ref = ex._Ref(mix, ex._wav_info(mix), 1.0)
            exp = NS(id="t", work=tmp_path, idx=0)
            src = tmp_path / path.name
            shutil.copyfile(path, src)
            d = await deep_xmp.prepare(exp, NS(path=str(path)), ref, src, 44100)
            assert d is not None and d.unit == "channel" and d.key == "xmp"
            assert d.names == [f"Channel {c + 1}" for c in range(channels)]
            assert d.engine[0][0] == "Tracks engine" and "xmprender 1.1" in d.engine[0][1]
            seen: list = []
            outs = {v: tmp_path / f"v{v}.wav" for v in range(channels)}
            heard = await asyncio.gather(*(d.stem(v, outs[v], seen.append) for v in outs))
            assert {v for v, h in enumerate(heard) if not h} == quiet
            lens = {v: ex._wav_info(outs[v])[5] for v in outs if heard[v]}
            tl = await d.timeline(44100, ref.frames)
            pcm = await asyncio.to_thread(_pcm, mix, secs)
            stems = {v: await asyncio.to_thread(_pcm, outs[v], secs) for v in outs if heard[v]}
            await d.close()
            assert not (tmp_path / "xmp").exists()
            return d, tl, pcm, stems, ref, lens
        finally:
            mix.unlink(missing_ok=True)

    d, tl, mix, stems, ref, lens = asyncio.run(go())
    # (as long as the mix: the play's render is cut to the length ``-i`` measures, to the ms)
    assert all(abs(n - ref.frames) <= 45 for n in lens.values())
    # ── all together against the mix (the first 30 s) ──
    tot = [sum(col) for col in zip(*stems.values())]
    e_mix = math.sqrt(sum(x * x for x in mix) / len(mix))
    err = math.sqrt(sum((a - b) ** 2 for a, b in zip(mix, tot)) / len(mix))
    clip = [max(-32768, min(32767, x)) for x in tot]
    err_c = math.sqrt(sum((a - b) ** 2 for a, b in zip(mix, clip)) / len(mix))
    print(f"{path.name}: {len(stems)} channels; sum vs mix: residual {_db(err / e_mix):+.1f} dB, "
          f"with the sum clipped as the mix is {_db(err_c / e_mix):+.1f} dB")
    assert _db(err / e_mix) < resid
    assert _db(err_c / e_mix) < -60                             # (the mix clips; nothing else)
    # ── the notes: a real tempo grid, and each channel's sound starts at its notes ──
    assert tl is not None and not tl["free"] and len(tl["notes"].ons) == len(d.names)
    total = sum(len(o) for o in tl["notes"].ons)
    print(f"   notes {total}, rows {len(tl['rows'])}, grid exact {tl['grid'].exact}, "
          f"tempo {tl['grid'].stretch_bpms()[:3]}, markers {len(tl['markers'])}")
    if count is not None:
        assert total == count
    assert tl["markers"] and tl["markers"][0] == (0, f"Order 00 - Pattern {tl['rows'][0].pattern:02d}")
    firsts, shifted = [], []
    for v, s in stems.items():
        frames = [n.frame for n in tl["notes"].ons[v]]
        assert frames == sorted(frames)
        frames = [f for f in frames if f < secs * 44100 - 4410]
        firsts += _first_sounds(s, frames)
        shifted += _first_sounds(s, [f + 2205 for f in frames])
    near = sum(abs(x) <= 5 for x in firsts) / max(1, len(firsts))
    print(f"   notes after silence: {len(firsts)}, first sound within 5 ms: {near:.1%}")
    assert len(firsts) >= 10 and near >= 0.9
    # (the falsifying test: the same notes 50 ms later are not where the sound starts)
    assert sum(abs(x) <= 5 for x in shifted) / max(1, len(shifted)) < 0.3


@needs_tool
@pytest.mark.parametrize("path,fmt,channels", [
    (NP / "coconizer" / "Choir.coco", "Coconizer", 4),
    (NP / "archimedestracker" / "8 Trk Tune.musx", "Archimedes Tracker", 8),
    (NP / "noisetrackercompressed" / "Suburbia.ntc", "NoiseTracker Compressed", 4)])
def test_a_real_modules_logic_zip_has_its_channels_notes_and_instruments(
        app, tool, monkeypatch, path, fmt, channels):
    _real(path)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_xmp",))
    tid = app.add(id=f"trkXMP{fmt[:5]}", path=str(path), format=fmt, title=path.stem, artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = f"Test - {path.stem}"
    assert (st["family"], st["layout"], st["projects"]) == ("xmp", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == channels and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == channels
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == channels and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] > 100
    # (the project's MIDI regions: every note but a few at the very end of the module, past
    # the last recording the kit cuts — as on the tracker path)
    held = sum(len(r["notes"]) for r in regs)
    print(f"   notes {st['notes']}, in the Notes project's MIDI regions {held}")
    assert st["notes"] - 10 <= held <= st["notes"]
    assert [n for n in names if n.endswith(".exs")]
    assert f"{folder}/00 Full mix.flac" in names and f"{folder}/Source/{path.name}" in names
    mix, rate, bits, ch = _wav_audio(_mix_wav(zf, folder))
    assert (rate, bits, ch) == (44100, 16, 2)
    for n in names:
        if n in wholes:
            assert len(_wav_audio(zf.read(n))[0]) == len(mix)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{channels} audio tracks, one per channel" in about
    assert "Tracks engine: xmprender 1.1" in about and "the other channels muted" in about
    assert "with the tempo and the order list as markers" in about
    print(f"{path.name}: {channels} channels, {st['notes']} notes, {st['midi_tracks']} MIDI tracks, "
          f"export {took:.1f} s")


def test_timeline_rows_make_the_trackers_grid():
    # (the rows' own lengths: 6 ticks of 125 BPM = 5292 frames a row at 44.1 kHz — a
    # sixteenth note at 125 BPM, every row cut on its own sample)
    rows = [timeline.Row(i * 5292, 0, i, 0, 6, 125.0, 4) for i in range(16)]
    g = timeline.make_grid(rows, 16 * 5292, 44100)
    assert g.exact and abs(g.stretch_bpms()[0] - 125.0) < 1e-9


@needs_tool
def test_xmprenders_channel_and_row_options(tmp_path):
    import subprocess
    path = _real(NP / "coconizer" / "Choir.coco")
    args = ["-l", "1", "-m", "10", "-f", "0", "-r", "44100"]
    r = subprocess.run([TOOL, "-k", "5", *args, str(path), str(tmp_path / "o.wav")],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "no channel 5 (the module has 4)" in r.stderr
    assert not (tmp_path / "o.wav").exists()
    r = subprocess.run([TOOL, "-g", str(tmp_path / "rows.txt"), *args, str(path)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and not r.stdout and not list(tmp_path.glob("*.wav"))
    lg = xmprows.read((tmp_path / "rows.txt").read_text("latin-1"))
    assert lg.frames == 441000 and lg.channels == 4 and lg.rows[0].frame == 0
    assert all(b.frame > a.frame for a, b in zip(lg.rows, lg.rows[1:]))
    # (-k with nothing to write: usage)
    assert subprocess.run([TOOL, "-k", "1", str(path)], capture_output=True).returncode == 2
