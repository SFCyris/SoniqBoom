# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sharp X68000 MDX song in a Logic Pro project: a track per channel (FM
1-8, the ADPCM channel — or PCM8's eight), each the song played by
mdxrender with the other channels left out of X68Sound's mix (``-M``), and
the notes read from what MXDRV writes and starts (``-n``) —
``core/daw/mdx.py``, ``api/deep_mdx.py`` (an ``export_deep`` family).

The tool tests need mdxrender 1.2 (``SB_TEST_MDXRENDER`` or ``SB_MDXRENDER``
naming one, the ``mdxrender_path`` setting, or one on PATH); they skip
without it."""
from __future__ import annotations

import array
import asyncio
import math
import os
import re
import shutil
import subprocess
from fractions import Fraction
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_mdx, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.config import settings
from soniqboom.core.daw import exs, midi, mdx, s98

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import (_each_project_has_its_instruments, _kept_renders, _logic_zip, _mix_wav, _project,
                               _rebuilds, _smp, _text, _wav_audio, _wholes)

MDX = ROOT / "internal" / "testdata" / "mdx"
DS = ROOT / "internal" / "format-samples" / "MDX" / "- unknown" / "Dragon Spirit"
_CAP = 30                       # (the SID length setting: what an MDX song is cut at)


def _version(binary: str) -> "tuple[int, int]":
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return (0, 0)
    m = re.match(r"mdxrender (\d+)\.(\d+)", out or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _find_tool() -> "str | None":
    for cand in (os.environ.get("SB_TEST_MDXRENDER"), os.environ.get("SB_MDXRENDER"),
                 settings.mdxrender_path or None, shutil.which("mdxrender")):
        if cand and os.access(cand, os.X_OK) and _version(cand) >= deep_mdx.MIN_VERSION:
            return cand
    return None


TOOL = _find_tool()
needs_tool = pytest.mark.skipif(TOOL is None, reason="no mdxrender 1.2 (SB_TEST_MDXRENDER)")


def _real(path):
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/")
    return path


def _render(path, out, *extra: str, cap: int = 180) -> "array.array":
    subprocess.run([TOOL, "-r", "44100", "-l", "2", "-m", str(cap), "-f", "8000", *extra,
                    str(path), str(out)], check=True, timeout=300)
    pcm, rate, bits, ch = _wav_audio(out.read_bytes())
    assert (rate, bits, ch) == (44100, 16, 2)
    a = array.array("h")
    a.frombytes(pcm)
    return a


@pytest.fixture
def mdxr(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_mdx",))
    monkeypatch.setattr(settings, "sid_default_duration", _CAP)
    # (a longer song plays whole — here: cut at _CAP, for short renders)
    from soniqboom.core import metadata
    monkeypatch.setattr(metadata, "mdx_cap", lambda info: _CAP)
    if TOOL:
        monkeypatch.setattr(settings, "mdxrender_path", TOOL)


# ── the log, read on bytes ───────────────────────────────────────────────────

def _log(*lines: str, rate: int = 44100, end: int = 44100) -> str:
    return "\n".join([f"mdx {rate}", *lines, f"end {end}"]) + "\n"


def test_the_log_is_read_and_a_log_that_is_no_log_is_refused():
    lg = mdx.parse(_log("0 20 c7", "10 voice 3 12", "10 08 78", "20 pcm 0 5 08", "30 pcm 2 7 9a"))
    assert (lg.rate, lg.frames) == (44100, 44100)
    assert lg.writes == [(0, 0x20, 0xC7), (10, 0x08, 0x78)]
    assert lg.voices == [(10, 3, 12)] and lg.pcm == [(20, 0, 5, 8), (30, 2, 7, 0x9A)]
    for bad, why in (("", "not an mdxrender"), ("opl 44100\nend 1", "not an mdxrender"),
                     ("mdx 44100\n0 08 78", "no end"), ("mdx 44100\n0 zz 78\nend 1", "bad line"),
                     ("mdx 44100\n0 pcm 1\nend 1", "bad line")):
        with pytest.raises(ValueError, match=why):
            mdx.parse(bad)


def test_the_channels_are_fm_1_to_8_and_the_adpcm_or_pcm8s_eight():
    nine = mdx.parse(_log("5 08 00", "6 08 7b", "9 pcm 0 1 08"))
    assert mdx.names(nine) == [f"FM {c}" for c in range(1, 9)] + ["ADPCM"]
    # (FM 1 keyed with no operator is no note; FM 4 is; the ADPCM channel is)
    assert mdx.keyed(nine) == {3, 8} and not mdx.pcm8(nine)
    sixteen = mdx.parse(_log("9 pcm 0 1 08", "9 pcm 5 2 08"))
    assert mdx.pcm8(sixteen) and mdx.names(sixteen)[8:] == [f"PCM {c}" for c in range(1, 9)]
    assert mdx.keyed(sixteen) == {8, 13}


def test_the_pcm_volume_is_the_velocity_pcm8_plays_it_at():
    assert mdx.pcm_velocity(15) == 127 and mdx.pcm_velocity(8) == round(127 * 8 / 15) == 68
    assert mdx.pcm_velocity(0) == 1                     # (@v0: PCM8's volume 0 — the floor)
    assert mdx.pcm_velocity(0x80) == 127 and mdx.pcm_velocity(0x80 + 0x2A) == 1
    assert mdx.pcm_velocity(0x80 + 0x7F) == 1           # (past the table: the floor)


def test_fm_notes_are_read_as_an_opm_log_and_named_by_their_mxdrv_voice():
    # FM 1, algorithm 7 (all four operators heard), carriers at TL 0: KC octave 4 note A
    setup = ["0 20 c7"] + [f"0 {0x60 + o:02x} 00" for o in (0, 8, 16, 24)]
    lg = mdx.parse(_log(*setup, "0 28 4a", "0 30 00", "100 voice 0 12", "100 08 78",
                        "22050 08 00", "30000 voice 0 3", "30000 08 78",
                        "40000 pcm 0 5 0f", "40000 pcm 0 5 08", "41000 pcm 0 101 08",
                        end=44100))
    notes, labels = mdx.notes(lg, rate=44100, frames=44100)
    assert notes.channels == 9
    on = notes.ons[0]
    # (A at 4 MHz — the X68000's clock: 440 × 4 / 3.579545 Hz, MIDI 70.9)
    assert [(n.frame, n.note - 1, n.vol) for n in on] == [(100, 71, 127), (30000, 71, 127)]
    assert notes.offs[0] == [22050]
    # (one patch — the same registers — keyed with voice @12 first, then @3: its voice
    # is the one most of its notes have; a tie: the first)
    assert labels[on[0].inst] == "Voice 12"
    pcm = notes.ons[8]
    # (two starts in one frame: the later; sample 101 is bank 1's note 5)
    assert [(n.frame, n.note - 1, labels[n.inst], n.vol) for n in pcm] == [
        (40000, 5, "Sample 5", 68), (41000, 5, "Sample 101", 68)]
    # (at another rate, every frame scales as s98.notes places a sync)
    n48, _l = mdx.notes(lg, rate=48000, frames=48000)
    assert [n.frame for n in n48.ons[0]] == [108, 32653] and n48.ons[8][0].frame == 43537
    # (the FM writes are an S98 log of one YM2151 at 4 MHz, a sync a frame)
    s = mdx.fm_log(lg)
    assert [(d.kind, d.clock) for d in s.devices] == [(s98.OPM, 4000000)]
    assert s.sync == Fraction(1, 44100) and s98.length(s) == 44100


def test_two_patches_on_one_voice_are_told_apart():
    a = ["0 20 c7"] + [f"0 {0x60 + o:02x} 00" for o in (0, 8, 16, 24)]
    lg = mdx.parse(_log(*a, "0 28 4a", "10 voice 0 7", "10 08 78", "20 08 00",
                        "30 40 01", "40 voice 0 7", "40 08 78"))
    notes, labels = mdx.notes(lg, rate=44100, frames=44100)
    assert [labels[n.inst] for n in notes.ons[0]] == ["Voice 7", "Voice 7 (2)"]


# ── an instrument recorded alone: a song of its own ─────────────────────────

def test_an_fm_instruments_song_is_its_writes_as_y_commands_at_their_clocks():
    raw = mdx.fm_song([(1, 0, 0x20, 0xC7), (250, 0, 0x08, 0x78), (500, 0, 0x08, 0x00)], 1300)
    count, offs = mdx.tracks(raw)
    assert count == 9 and raw.startswith(b"instrument\r\n\x1a\x00")      # (no PDX file)
    # (timer B 0xFC: a clock is 1.024 ms — 250 ms is clock 244, 500 ms 488, the end 1270)
    assert raw[offs[0]:offs[1]] == bytes.fromhex(
        "ff fc 00 fe 20 c7 7f 72 fe 08 78 7f 73 fe 08 00 7f 7f 7f 7f 7f 7f 0d f1 00")
    assert all(raw[o:o + 2] == b"\xf1\x00" for o in offs[1:])
    assert mdx.clock_s(mdx.TB_FM) == pytest.approx(0.001024)


def test_a_samples_song_plays_its_takes_at_the_songs_rate_and_volumes():
    raw = mdx.pcm_song(101, 2, [(5, 127, 0.25, 0.5), (5, 68, 1.0, 8.0)], {127: 15, 68: 8}, 0.8, 16)
    count, offs = mdx.tracks(raw)
    assert count == 16 and b"\x1ainstrument.pdx\x00" in raw
    # tempo, rate F2, centred, bank 1 (sample 101: bank 1's note 5); each take its volume
    # and its length in 15.6 ms clocks (4 s at most)
    assert raw[offs[8]:offs[9]] == bytes.fromhex(
        "ff c3 ed 02 fc 03 fd 01 0f fb 0f 85 1f 0f fb 08 85 ff 32 f1 00")
    assert mdx.pcm_rates(raw) == {101: {2}}
    assert mdx.clock_s(mdx.TB_PCM) * 256 == pytest.approx(3.998, abs=0.001)


def test_a_samples_rates_are_read_from_the_songs_pcm_tracks():
    def rates(*pcm: str) -> dict:
        return mdx.pcm_rates(mdx.song([b"\xf1\x00"] * 8 + [bytes.fromhex(t) for t in pcm], 16))
    # (MXDRV's first rate: F4; a bank of 96 by @ (FD); E7 01, EC: their operands)
    assert rates("ff c3 81 0f ed 02 81 0f e7 01 05 ed 01 81 0f fd 01 82 0f ec 81 85 0f f1 00") == {
        1: {4, 2, 1}, 98: {1}, 101: {1}}
    # (a repeat in a track of two rates: a pass may start at either — each sample at both)
    assert rates("f6 02 00 81 0f ed 02 82 0f f5 ff f8 f1 00", "ed 03 83 0f f6 02 00 83 0f f5 ff fb f1 00") == {
        1: {4, 2}, 2: {4, 2}, 3: {3}}
    # (E7 00 ends a track; E7 02 has six operands; a command not known: the rest unread)
    assert rates("ed 03 81 0f e7 00 82 0f", "e7 02 01 02 03 04 05 06 84 0f", "ed 01 85 0f e0 86 0f") == {
        1: {3}, 4: {4}, 5: {1}}
    assert mdx.pcm_rates(b"not an mdx") == {} and mdx.tracks(b"x\x1ay\x00") is None
    # PCM8's mode (E8), on any track: a sample's song is played in it too
    assert mdx.pcm8_mode(mdx.song([bytes.fromhex("e8 f1 00")])) and not mdx.pcm8_mode(mdx.song([]))
    raw = mdx.pcm_song(5, 4, [(5, 127, 0.25, 0.5)], {127: 15}, 0.8, pcm8=True)
    assert raw[mdx.tracks(raw)[1][8]:].startswith(bytes.fromhex("ff c3 e8 ed 04 fc 03"))


def _deep(tmp_path, lg: "mdx.Log", pcm: bytes, pdx: bool = True) -> "deep_mdx._Mdx":
    src = tmp_path / "a.mdx"
    src.write_bytes(mdx.song([b"\xf1\x00"] * 8 + [pcm], pdx="a.pdx"))
    (tmp_path / "a.pdx").write_bytes(bytes(768))
    exp = NS(id="t", work=tmp_path)
    return deep_mdx._Mdx(exp, None, [], [], lg, 60, src, tmp_path / "a.pdx" if pdx else None)


def test_the_songs_instruments_are_played_alone_when_each_has_a_recipe(tmp_path):
    setup = ["0 20 c7"] + [f"0 {0x60 + o:02x} 00" for o in (0, 8, 16, 24)]
    fm = _log(*setup, "0 28 4a", "100 voice 0 12", "100 08 78", "22050 08 00")
    both = _log(*setup, "0 28 4a", "100 voice 0 12", "100 08 78", "22050 08 00", "30000 pcm 0 5 0f",
                "31000 pcm 0 5 08")
    one_rate = bytes.fromhex("ed 03 85 0f 85 0f f1 00")
    two_rates = bytes.fromhex("ed 03 85 0f ed 01 85 0f f1 00")
    for lg, pcm, pdx, want, lost in ((fm, one_rate, True, "the YM2151", []),
                                     (both, one_rate, True, "the X68000 (YM2151 and ADPCM)", []),
                                     (both, two_rates, True, None, ["Sample 5"]),
                                     (both, one_rate, False, None, ["Sample 5"])):
        tl = asyncio.run(_deep(tmp_path, mdx.parse(lg), pcm, pdx).timeline(44100, 44100))
        labels, rec = tl["inst_labels"], tl["mdx"]["recipes"]
        assert tl.get("fm") == want, (want, tl.get("fm"))
        assert sorted(lb for i, lb in enumerate(labels) if i not in rec) == lost
        assert rec[labels.index("Voice 12")][0] == "fm" and tl["mdx"]["count"] == 9
        if "Sample 5" not in lost and "Sample 5" in labels:
            # (the sample at its one rate, each velocity at the volume the song plays it)
            assert rec[labels.index("Sample 5")] == ("pcm", 5, 3, {127: 15, 68: 8})


def test_an_mdx_song_is_the_mdx_familys_and_nothing_else(mdxr):
    assert export_deep.family_of(NS(path="/m/x/GLOTECNO.MDX", format="MDX")) == "mdx"
    assert export_deep.family_of(NS(path="/m/x/a.mid", format="MIDI")) is None
    assert export_deep.family_of(NS(path="/m/x/a.pdx", format="")) is None


def test_an_old_mdxrender_or_a_missing_pdx_give_the_mix_alone(tmp_path, monkeypatch):
    src = tmp_path / "Source" / "000"
    src.parent.mkdir()
    src.write_bytes(b"Song\r\n\x1aSONG\x00" + bytes(64))       # (names SONG.PDX)
    exp = NS(id="t", work=tmp_path, idx=0, sources=[("Source/song.mdx", src)])
    ref = NS(frames=44100, rate=44100)
    monkeypatch.setattr(settings, "mdxrender_path", "/bin/sh")    # (a binary that is there)

    async def version(name, binary):
        return got[0], ""
    monkeypatch.setattr(ex, "_tool_version", version)
    got = ["1.1"]
    assert asyncio.run(deep_mdx.prepare(exp, NS(), ref, src, 44100)) is None
    # a new enough one: the song names SONG.PDX, which isn't among its files
    got = ["1.2"]
    assert asyncio.run(deep_mdx.prepare(exp, NS(), ref, src, 44100)) is None
    assert not (tmp_path / "mdx").exists()
    # (found by name in any letter case, else the one PDX there is)
    pdx = tmp_path / "Source" / "001"
    pdx.write_bytes(b"x")
    exp.sources.append(("Source/Song.pdx", pdx))
    assert deep_mdx._pdx(exp, src) == (True, pdx)
    exp.sources[1] = ("Source/Other.PDX", pdx)
    assert deep_mdx._pdx(exp, src) == (True, pdx)
    exp.sources.append(("Source/Third.pdx", pdx))
    assert deep_mdx._pdx(exp, src) == (True, None)
    src.write_bytes(b"Song\r\n\x1a\x00" + bytes(64))
    assert deep_mdx._pdx(exp, src) == (False, None)
    # (a second tune of a file: there is none)
    exp.idx = 1
    assert asyncio.run(deep_mdx.prepare(exp, NS(), ref, src, 44100)) is None


# ── the tool ─────────────────────────────────────────────────────────────────

@needs_tool
@pytest.mark.parametrize("path", [MDX / "Map Scroll.mdx", MDX / "GLOTECNO.MDX", DS / "ds00.mdx"])
def test_the_plays_output_is_the_same_with_every_channel_heard_and_with_the_log(tmp_path, path):
    _real(path)
    full = _render(path, tmp_path / "a.wav", cap=20).tobytes()
    assert _render(path, tmp_path / "b.wav", "-M", "0xffff", cap=20).tobytes() == full
    assert _render(path, tmp_path / "c.wav", "-n", str(tmp_path / "n.txt"), cap=20).tobytes() == full
    lg = mdx.parse((tmp_path / "n.txt").read_text())
    assert lg.frames * 4 == len(full) and lg.writes
    # (-M takes decimal or hex after 0x — not octal — and nothing past 16 bits)
    assert _render(path, tmp_path / "d.wav", "-M", "65535", cap=20).tobytes() == full
    for bad in ("0x10000", "-1", "0x", "12a", "+3"):
        r = subprocess.run([TOOL, "-M", bad, str(path), str(tmp_path / "e.wav")],
                           capture_output=True, timeout=60)
        assert r.returncode == 2, bad
    assert _render(path, tmp_path / "f.wav", "-M", "010", cap=20).tobytes() == \
        _render(path, tmp_path / "g.wav", "-M", "0xa", cap=20).tobytes()


def _old_tool() -> "str | None":
    """An mdxrender before 1.2 (``SB_OLD_MDXRENDER``, else the one on PATH
    when it is older)."""
    for cand in (os.environ.get("SB_OLD_MDXRENDER"), shutil.which("mdxrender")):
        if cand and os.access(cand, os.X_OK) and (0, 0) < _version(cand) < deep_mdx.MIN_VERSION:
            return cand
    return None


@needs_tool
@pytest.mark.skipif(_old_tool() is None, reason="no mdxrender before 1.2 (SB_OLD_MDXRENDER)")
@pytest.mark.parametrize("path", [MDX / "mirai.mdx", MDX / "GLOTECNO.MDX", DS / "ds02.mdx"])
def test_the_plays_output_is_the_old_mdxrenders_to_the_byte(tmp_path, path):
    _real(path)
    new = _render(path, tmp_path / "new.wav").tobytes()
    subprocess.run([_old_tool(), "-r", "44100", "-l", "2", "-m", "180", "-f", "8000", str(path),
                    str(tmp_path / "old.wav")], check=True, timeout=300)
    assert _wav_audio((tmp_path / "old.wav").read_bytes())[0] == new


@needs_tool
@pytest.mark.parametrize("path,heard,cap", [(MDX / "Map Scroll.mdx", 6, 10),
                                            (MDX / "GLOTECNO.MDX", 9, 20)])
def test_the_channels_add_up_to_the_render_that_plays(tmp_path, path, heard, cap):
    _real(path)
    mix = _render(path, tmp_path / "mix.wav", cap=cap)
    total = [0] * len(mix)
    loud = []
    for c in range(16):
        x = _render(path, tmp_path / "c.wav", "-M", str(1 << c), cap=cap)
        assert len(x) == len(mix)
        if any(x):
            loud.append(c)
            total = [t + v for t, v in zip(total, x)]
    assert len(loud) == heard and (heard < 9 or 8 in loud)            # (GLOTECNO's ADPCM)
    rms = lambda xs: math.sqrt(sum(v * v for v in xs) / len(xs))      # noqa: E731
    res = 20 * math.log10(rms([t - m for t, m in zip(total, mix)]) / rms(mix))
    print(f"{path.name}: {heard} channels; their sum against the mix {res:.1f} dB")
    assert res < -45, res                               # (X68Sound's rounding alone)
    # (the falsifying test: one channel left out does not add up)
    first = _render(path, tmp_path / "c.wav", "-M", str(1 << loud[0]), cap=cap)
    res1 = 20 * math.log10(rms([t - f - m for t, f, m in zip(total, first, mix)]) / rms(mix))
    assert res1 > -20, res1


@needs_tool
def test_a_note_is_where_its_channel_starts_to_sound(tmp_path):
    path = _real(MDX / "194301c.mdx")
    lg_path = tmp_path / "n.txt"
    _render(path, tmp_path / "mix.wav", "-n", str(lg_path), cap=40)
    lg = mdx.parse(lg_path.read_text())
    notes, labels = mdx.notes(lg, rate=44100, frames=lg.frames)
    assert set(labels) == {"Voice 24", "Voice 12", "Voice 0"}

    def rises(x, frames):
        env = [abs(x[i]) + abs(x[i + 1]) for i in range(0, len(x), 2)]
        lags = []
        for fr in frames:
            if fr < 500 or fr + 500 > len(env):
                continue
            pre = sum(env[fr - 440:fr - 220]) / 220 + 1
            hit = next((k for k in range(-220, 660) if env[fr + k] > 3 * pre + 20), None)
            if hit is not None:
                lags.append(hit / 44.1)
        return lags
    near = shifted = count = 0
    for c in range(6):
        x = _render(path, tmp_path / "c.wav", "-M", str(1 << c), cap=40)
        frames = [n.frame for n in notes.ons[c]]
        lags = rises(x, frames)
        near += sum(-0.5 <= v <= 5 for v in lags)
        count += len(lags)
        late = rises(x, [f + 1323 for f in frames])     # (the same notes 30 ms later)
        shifted += sum(-0.5 <= v <= 5 for v in late)
    print(f"194301c: {count} notes after quiet, sound within 5 ms: {near / count:.1%}")
    assert count > 300 and near / count >= 0.9
    assert shifted / count < 0.3


@needs_tool
def test_prepare_gives_the_channels_and_their_notes(tmp_path, mdxr):
    path, pdx = _real(MDX / "GLOTECNO.MDX"), _real(MDX / "GLOTECNO.PDX")
    d0 = tmp_path / "Source"
    d0.mkdir()
    src, smp = d0 / "000", d0 / "001"
    shutil.copyfile(path, src)
    shutil.copyfile(pdx, smp)
    mix = _render(path, tmp_path / "mix.wav", cap=_CAP)
    exp = NS(id="t", work=tmp_path / "work", idx=0,
             sources=[("Source/GLOTECNO.MDX", src), ("Source/GLOTECNO.PDX", smp)])
    exp.work.mkdir()
    ref = NS(frames=len(mix) // 2, rate=44100, wav=tmp_path / "mix.wav")

    async def go():
        d = await deep_mdx.prepare(exp, NS(), ref, src, 44100)
        heard = [await d.stem(v, tmp_path / f"v{v}.wav", lambda f: None) for v in range(len(d.names))]
        return d, heard, await d.timeline(44100, ref.frames)
    d, heard, tl = asyncio.run(go())
    assert d.names == [f"FM {c}" for c in range(1, 9)] + ["ADPCM"] and d.unit == "channel"
    assert heard == [True] * 9
    assert "mdxrender 1." in d.engine[0][1] and "X68Sound" in d.engine[0][1]
    # (the channels are the play's command with -M, the PDX given by its path)
    total = [0] * len(mix)
    for v in range(9):
        x = array.array("h")
        x.frombytes(_wav_audio((tmp_path / f"v{v}.wav").read_bytes())[0])
        total = [t + s for t, s in zip(total, x)]
    rms = lambda xs: math.sqrt(sum(v * v for v in xs) / len(xs))      # noqa: E731
    assert 20 * math.log10(rms([t - m for t, m in zip(total, mix)]) / rms(mix)) < -45
    counts = [len(o) for o in tl["notes"].ons]
    print(f"GLOTECNO (first {_CAP} s): notes per channel {counts}")
    assert all(counts) and tl["vol_max"] == 127 and tl["free"]
    assert all(n.frame < ref.frames for o in tl["notes"].ons for n in o)
    assert [tl["inst_labels"][n.inst] for n in tl["notes"].ons[8]][0] == "Sample 1"
    assert all(lb.startswith(("Voice ", "Sample ")) for lb in tl["inst_labels"])
    assert not (exp.work / "mdx" / "notes.txt").exists()       # (the log is read and gone)


@needs_tool
def test_a_real_songs_logic_zip_has_its_channels_and_notes(app, mdxr):
    path = _real(MDX / "GLOTECNO.MDX")
    tid = app.add(id="trkMDX00001", path=str(path), format="MDX", title="Glorious Techno",
                  artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Glorious Techno"
    assert (st["family"], st["layout"], st["projects"]) == ("mdx", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 9 and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == 9
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == 9 and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert len(regs) == st["midi_tracks"] >= 9
    assert sum(len(r["notes"]) for r in regs) == st["notes"] > 300
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    insts = [n for n in names if n.endswith(".exs")]
    assert len(insts) >= 9
    for n in insts:
        ins = exs.read(zf.read(n))
        assert ins["zones"] and all(_smp(zf, folder, s.name) in names for s in ins["samples"])
    assert f"{folder}/00 Full mix.flac" in names and f"{folder}/Source/GLOTECNO.PDX" in names
    # the channels in the project add up to the full mix
    mix, rate, bits, ch = _wav_audio(_mix_wav(zf, folder))
    assert (rate, bits, ch) == (44100, 16, 2)
    total = None
    for n in names:
        if n in wholes:
            pcm = _wav_audio(zf.read(n))[0]
            assert len(pcm) == len(mix)
            a = array.array("h")
            a.frombytes(pcm)
            total = list(a) if total is None else [t + v for t, v in zip(total, a)]
    m_ = array.array("h")
    m_.frombytes(mix)
    rms = lambda xs: math.sqrt(sum(v * v for v in xs) / len(xs))      # noqa: E731
    res = 20 * math.log10(rms([t - v for t, v in zip(total, m_)]) / rms(m_))
    print(f"GLOTECNO zip: 9 channels sum vs mix {res:.1f} dB; {st['notes']} notes, "
          f"{st['midi_tracks']} MIDI tracks, {len(insts)} instruments")
    assert res < -40, res
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "9 audio tracks, one per channel" in about
    assert "Tracks engine: mdxrender 1." in about and "X68Sound" in about


def _side(a: "array.array", at: int, n: int, side: int) -> "list[int]":
    return list(a[2 * at + side:2 * (at + n):2])


@needs_tool
def test_each_instrument_recorded_alone_sounds_as_its_notes_in_the_song(tmp_path, mdxr):
    path, pdx = _real(MDX / "mirai.mdx"), _real(MDX / "mirai.pdx")
    mix = _render(path, tmp_path / "mix.wav", "-p", str(pdx), cap=_CAP)
    exp = NS(id="t", work=tmp_path / "work", idx=0, sources=[("mirai.mdx", path), ("mirai.pdx", pdx)])
    exp.work.mkdir()
    ref = NS(frames=len(mix) // 2, rate=44100, wav=tmp_path / "mix.wav")

    async def go():
        d = await deep_mdx.prepare(exp, NS(), ref, path, 44100)
        heard = [await d.stem(v, tmp_path / f"v{v}.wav", lambda f: None) for v in range(len(d.names))]
        tl = await d.timeline(44100, ref.frames)
        made = await d.instruments(tl, None, lambda: False)
        return d, heard, tl, made
    d, heard, tl, made = asyncio.run(go())
    labels = tl["inst_labels"]
    used = {n.inst for o in tl["notes"].ons for n in o}
    assert tl["fm"] == "the X68000 (YM2151 and ADPCM)" and not tl["opl_missing"]
    assert any(labels[i].startswith("Sample ") for i in used)
    files = dict(made)
    assert sorted(files) == sorted(f"Sampler Instruments/{x}{labels[i]}.{e}" for i in used
                                   for x, e in (("", "exs"), ("Samples/", "wav")))
    stems = {}
    for v, h in enumerate(heard):
        if h:
            stems[v] = array.array("h")
            stems[v].frombytes(_wav_audio((tmp_path / f"v{v}.wav").read_bytes())[0])
    rows = []
    n, lag = 2646, 44                                      # (60 ms; the best of ±1 ms)
    for i in sorted(used):
        rec = array.array("h")
        rec.frombytes(_wav_audio(files[f"Sampler Instruments/Samples/{labels[i]}.wav"].read_bytes())[0])
        takes = d._takes[i]
        for v, ons in enumerate(tl["notes"].ons):
            for j, nt in enumerate(ons):
                take = next((t for t in takes if (t[0], t[1]) == (nt.note - 1, nt.vol)), None)
                end = ons[j + 1].frame if j + 1 < len(ons) else ref.frames
                if nt.inst != i or take is None or end - nt.frame < n or nt.frame > ref.frames - 9 * 44100:
                    continue                            # (the play's fade-out: the last 8 s)
                # a note of the song from silence, its louder side (a note panned to one side:
                # the instrument is centred) against its take
                pk = [sum(x * x for x in _side(stems[v], nt.frame, n, c)) for c in (0, 1)]
                side = pk.index(max(pk))
                a = _side(stems[v], nt.frame, n, side)
                pre = _side(stems[v], max(0, nt.frame - 882), 882, side)
                if not pk[side] or sum(x * x for x in pre) / 882 > 0.0009 * pk[side] / n:
                    continue
                b = _side(rec, round(take[2] * 44100), n, side)
                eb = sum(x * x for x in b)
                corr = max(sum(x * y for x, y in zip(a[max(0, k):], b[max(0, -k):]))
                           for k in range(-lag, lag + 1)) / math.sqrt(pk[side] * eb)
                rows.append((labels[i], nt.note - 1, 10 * math.log10(eb / pk[side]), corr))
                break
    print("mirai: " + "; ".join(f"{lb} {k}: {db:+.2f} dB, corr {c:.3f}" for lb, k, db, c in rows))
    assert {r[0] for r in rows} >= {"Voice 0", "Voice 1"} and any(r[0].startswith("Sample ") for r in rows)
    for lb, k, db, c in rows:
        assert abs(db) < 1.0 and c > 0.95, (lb, k, db, c)


@needs_tool
def test_a_songs_logic_zip_plays_its_own_instruments_on_every_midi_track(app, mdxr, monkeypatch, tmp_path):
    path = _real(MDX / "mirai.mdx")
    _real(MDX / "mirai.pdx")
    tid = app.add(id="trkMDX00002", path=str(path), format="MDX", title="Mirai", artist="Test")
    app.as_("ro1")
    # (the instruments are recordings key by key: the channels whole are not in the ZIP — the
    # renders the export made, kept here)
    kept = _kept_renders(monkeypatch, tmp_path)
    import time
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = "Test - Mirai"
    assert (st["family"], st["layout"], st["projects"]) == ("mdx", "notes", 2)
    assert st["audio_tracks"] == 9 and st["skipped"] == 0
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100, whole=kept)
    assert len(regions) == 9 and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert sum(len(r["notes"]) for r in regs) == st["notes"] > 200      # (its first 30 s)
    per = _each_project_has_its_instruments(zf, folder, base)
    loaded = sum(len(n) for _p, n in per)
    assert loaded == st["instruments_loaded"] == st["midi_tracks"] > 9
    insts = [n for n in zf.namelist() if n.endswith(".exs")]
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "each with a Sampler and its own instrument loaded" in about
    assert "each alone as the X68000 (YM2151 and ADPCM) plays it" in about and "None could be recorded" not in about
    print(f"mirai Logic ZIP: {st['notes']} notes, MIDI tracks {st['midi_tracks']}, Samplers loaded {loaded}, "
          f"instruments {len(insts)}; made in {took:.1f} s")
