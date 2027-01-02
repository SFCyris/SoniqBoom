# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Sega Saturn SSF rip in a Logic Pro project (``api/deep_ssf.py``): the
play is zxtune123's (Highly Theoretical's SCSP + 68000); dsfrender 1.4 builds
the same emulation, so one of its ``-n -s`` (or ``-D``) runs gives a track
per instrument that lines up with the play's render to the sample, and the
key-ons as notes (``core/daw/dsfkeys.py``, as for a Dreamcast rip).

The real-rip tests need dsfrender 1.4 (``SB_DSFRENDER`` names a build; else
the server's when it is new enough) and zxtune123; they skip without them."""
from __future__ import annotations

import array
import asyncio
import math
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_dsf, deep_ssf, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import dsf_render
from soniqboom.core.daw import dsfkeys

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _mix_wav, _project, _text, _voices, _wav_audio
from test_deep_dsf import _log, _on, _version

SSF = ROOT / "internal" / "testdata" / "psf" / "ssf"
BGM04 = SSF / "BGM04.ssf"            # 53.6 s, no effects: 15 instruments, the sum exact
BGM05 = SSF / "BGM05.ssf"            # 7 s, 2 instruments
MENU = (ROOT / "internal" / "format-samples" / "Saturn Sound Format" / "- unknown"
        / "Bootleg Sampler" / "main menu.ssf")   # 408 s + 10 s fade, the chip's reverb

NEW = next((c for c in (os.environ.get("SB_DSFRENDER"), dsf_render.binary())
            if c and _version(c) >= (1, 4)), None)
ZX = shutil.which("zxtune123") or (settings.zxtune123_path or None)
needs_new = pytest.mark.skipif(not NEW or not ZX, reason="no dsfrender 1.4 (SB_DSFRENDER) or zxtune123")


def _need(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/")
    return path


def _pcm(path: Path) -> "array.array":
    a = array.array("h")
    a.frombytes(_wav_audio(path.read_bytes())[0])
    return a


def _env(tmp_path: Path, path: Path) -> NS:
    (tmp_path / "Source").mkdir(exist_ok=True)
    d = tmp_path / "Source" / "000"
    shutil.copyfile(path, d)
    return NS(id="t", work=tmp_path, base="T", idx=0, wire=None,
              sources=[(f"Source/{path.name}", d)],
              track_id=f"trkSSF{abs(hash(str(path))) % 10 ** 8}")


def _fake_tool(tmp_path: Path, version: str) -> str:
    fake = tmp_path / f"dsfrender-{version}"
    fake.write_text(f"#!/bin/sh\necho 'dsfrender {version} (Highly Theoretical x, psflib y)'\n")
    fake.chmod(0o755)
    return str(fake)


# ── the family, without a real render ───────────────────────────────────────

def test_the_family_claims_saturn_rips_only(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_ssf",))
    fam = lambda p, f: export_deep.family_of(NS(path=p, format=f))           # noqa: E731
    assert fam("/m/BGM04.ssf", "SSF") == "ssf" and fam("/m/song.minissf", "SSF") == "ssf"
    assert fam("/m/f355.minidsf", "DSF (Dreamcast)") is None and fam("/m/x.minipsf", "PSF") is None


def test_a_dsfrender_before_14_leaves_the_mix(tmp_path, monkeypatch):
    """dsfrender 1.3 has the key log but no Saturn: no tracks, the mix."""
    monkeypatch.setattr(dsf_render, "binary", lambda: _fake_tool(tmp_path, "1.3"))

    async def never(*a, **k):
        raise AssertionError("prepared")
    monkeypatch.setattr(deep_ssf, "_prepare", never)
    ref = NS(tag=1, channels=2, rate=44100, bits=16)
    exp = NS(idx=0, track_id="trkSSFold", work=tmp_path, id="t")
    assert asyncio.run(deep_ssf.prepare(exp, NS(), ref, tmp_path / "x.ssf", 44100)) is None
    monkeypatch.setattr(dsf_render, "binary", lambda: None)
    assert asyncio.run(deep_ssf.prepare(exp, NS(), ref, tmp_path / "x.ssf", 44100)) is None


def test_another_renderer_a_second_tune_or_a_mono_render_leaves_the_mix(tmp_path, monkeypatch):
    monkeypatch.setattr(dsf_render, "binary", lambda: _fake_tool(tmp_path, "1.4"))
    ran = []

    async def fake(*a, **k):
        ran.append(1)
        return None
    monkeypatch.setattr(deep_ssf, "_prepare", fake)
    ref = NS(tag=1, channels=2, rate=44100, bits=16)
    monkeypatch.setitem(stream._RENDERED_BY, "trkSSFx", "dsfrender")
    assert asyncio.run(deep_ssf.prepare(NS(idx=0, track_id="trkSSFx", work=tmp_path, id="t"),
                                        NS(), ref, tmp_path / "x.ssf", 44100)) is None
    assert asyncio.run(deep_ssf.prepare(NS(idx=1, track_id="trkSSFy", work=tmp_path, id="t"),
                                        NS(), ref, tmp_path / "x.ssf", 44100)) is None
    mono = NS(tag=1, channels=1, rate=44100, bits=16)
    assert asyncio.run(deep_ssf.prepare(NS(idx=0, track_id="trkSSFy", work=tmp_path, id="t"),
                                        NS(), mono, tmp_path / "x.ssf", 44100)) is None
    assert ran == []
    # (played by zxtune123, the play's own renderer: prepared)
    monkeypatch.setitem(stream._RENDERED_BY, "trkSSFz", "zxtune123")
    assert asyncio.run(deep_ssf.prepare(NS(idx=0, track_id="trkSSFz", work=tmp_path, id="t"),
                                        NS(), ref, tmp_path / "x.ssf", 44100)) is None
    assert ran == [1] and not (tmp_path / "ssf").exists()


def test_a_file_that_isnt_a_saturn_rip_leaves_the_mix(tmp_path, monkeypatch):
    src = tmp_path / "x.ssf"
    src.write_bytes(b"PSF\x12" + b"\0" * 12)          # (a Dreamcast header under .ssf)
    exp = NS(id="t", work=tmp_path, base="T", idx=0, wire=None, sources=[("Source/x.ssf", src)])

    async def never(*a, **k):
        raise AssertionError("dsfrender ran")
    monkeypatch.setattr(deep_dsf, "_run", never)
    (tmp_path / "ssf").mkdir()
    assert asyncio.run(deep_ssf._prepare(exp, NS(), src, "dsfrender", tmp_path / "ssf")) is None


def test_the_steps_are_the_dreamcast_familys(tmp_path, monkeypatch):
    """Step 1 refused (the effects don't split): step 2, dry + the Effects
    track; its note speaks of the Saturn's 32 slots."""
    logs = {False: dsfkeys.parse(_log(_on(10, 0, 0xA0, 0), _on(20, 1, 0xB0, 0, dsplevel=7),
                                      residual="2.95 23.01",
                                      insts=((0xA0, 1, 32767), (0xB0, 1, 32767)))),
            True: dsfkeys.parse(_log(_on(10, 0, 0xA0, 0), _on(20, 1, 0xB0, 0, dsplevel=7),
                                     "effects 0 29142", residual="-62.35 -57.05",
                                     insts=((0xA0, 1, 2499), (0xB0, 1, 0))))}
    calls = []

    async def run(exp, ref, binary, main, seconds, fade, cap, out, dry):
        calls.append((dry, seconds, fade))
        return logs[dry]
    monkeypatch.setattr(deep_dsf, "_run", run)

    async def ver(name, binary):
        return "1.4", ""
    monkeypatch.setattr(deep_ssf.ex, "_tool_version", ver)
    path = _need(BGM05)
    exp = _env(tmp_path, path)
    (tmp_path / "ssf").mkdir()
    d = asyncio.run(deep_ssf._prepare(exp, NS(), exp.sources[0][1], "dsfrender", tmp_path / "ssf"))
    assert d is not None and d.key == "ssf" and d.effects and d.names == ["Instrument 01", deep_dsf.EFFECTS]
    assert [c[0] for c in calls] == [False, True] and calls[0][1:] == (7.0, 0.0)   # (the play's plan)
    assert "32 slots" in d.note and "+3 dB against the mix" in d.note and "62 dB" in d.note
    assert "Instrument 02 is heard through the effects alone" in d.note
    assert "zxtune123" in d.engine[0][1] and "as one track" in d.engine[0][1]


# ── real rips ───────────────────────────────────────────────────────────────

async def _steps(tmp_path, path: Path):
    """``prepare`` on a real rip against the play's own render (zxtune123's);
    (Deep, timeline, the stems, the mix) — Deep None: the mix."""
    wav = Path(await stream._render_psf(path))
    try:
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        exp = _env(tmp_path, path)
        d = await deep_ssf.prepare(exp, NS(path=str(path), format="SSF"), ref, exp.sources[0][1],
                                   44100)
        if d is None:
            return None, None, [], _pcm(wav)
        tl = await d.timeline(44100, ref.frames)
        outs = []
        for v in range(len(d.names)):
            out = tmp_path / f"stem{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            outs.append(_pcm(out))
        await d.close()
        return d, tl, outs, _pcm(wav)
    finally:
        wav.unlink(missing_ok=True)


@needs_new
def test_a_rip_without_effects_splits_into_instruments_that_are_the_mix_exactly(tmp_path, monkeypatch):
    path = _need(BGM04)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    d, tl, outs, mix = asyncio.run(_steps(tmp_path, path))
    assert d is not None and not d.effects and len(d.names) == 15
    assert d.names[0] == "Instrument 01" and d.unit == "instrument" and d.what == "sample"
    # every sample of the play's render is the instruments added up
    assert all(len(o) == len(mix) for o in outs)
    assert all(sum(v) == x for *v, x in zip(*outs, mix))
    assert "Added together the tracks are the full mix." in d.note and "32 slots" in d.note
    notes = tl["notes"]
    assert notes.channels == 15 and sum(map(len, notes.ons)) > 600
    assert all(x.inst == c for c, ons in enumerate(notes.ons) for x in ons)
    # a note is where its instrument's sound starts: an instrument silent before its first
    # note sounds within 64 frames of it
    for c, ons in enumerate(notes.ons):
        first = ons[0].frame
        lead = next(i for i in range(0, len(outs[c]), 2) if outs[c][i] or outs[c][i + 1]) // 2
        assert first <= lead < first + 64, (c, first, lead)
    assert not (tmp_path / "ssf").exists()
    print(f"BGM04: {len(d.names)} instruments, exact sum, {sum(map(len, notes.ons))} notes")


@needs_new
def test_a_render_that_isnt_the_plays_gives_no_tracks(tmp_path, monkeypatch):
    path = _need(BGM05)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)

    async def run():
        short = tmp_path / "short.wav"
        subprocess.run([NEW, "-m", "5", str(path), str(short)], check=True)
        ref = ex._Ref(short, ex._wav_info(short), 1.0)
        exp = _env(tmp_path, path)
        return await deep_ssf.prepare(exp, NS(path=str(path)), ref, exp.sources[0][1], 44100)
    assert asyncio.run(run()) is None and not (tmp_path / "ssf").exists()


@needs_new
def test_a_rip_whose_effects_dont_split_has_dry_instruments_and_the_effects_track(tmp_path,
                                                                                 monkeypatch):
    """main menu.ssf: run apart, the instruments' effects are far from the
    chip's (step 1 refused); dry + "Effects (reverb / DSP)" add up to the
    play's render sample for sample (its 10 s fade included)."""
    path = _need(MENU)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    d, tl, outs, mix = asyncio.run(_steps(tmp_path, path))
    assert d is not None and d.effects and d.names[-1] == deep_dsf.EFFECTS
    assert d.keys.effects[0] == 0 and d.keys.residual_db < -50 and d.keys.worst_db < -40
    assert all(sum(v) == x for *v, x in zip(*outs, mix))
    notes = tl["notes"]
    assert notes.ons[-1] == [] and tl["inst_labels"][-1] == "Effects" and sum(map(len, notes.ons)) > 2000
    assert "“Effects (reverb / DSP)” is the rest" in d.note and "32 slots" in d.note
    print(f"main menu: {len(d.names)} tracks, dry vs dry mix {d.keys.residual_db} / "
          f"{d.keys.worst_db} dB, Effects peak {d.keys.effects[1]}, notes {sum(map(len, notes.ons))}")


@needs_new
def test_a_real_rips_logic_zip_has_its_instruments_and_their_notes(app, monkeypatch):
    path = _need(BGM04)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_ssf",))
    tid = app.add(id="trkSSF00001", path=str(path), format="SSF", title="BGM04", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - BGM04"
    assert (st["family"], st["layout"], st["notes_project"]) == ("ssf", "notes", True), st
    assert st["audio_tracks"] == 15 and st["notes"] > 600 and st["skipped"] == 0
    names = zf.namelist()
    assert f"{folder}/{base}.mid" in names and any(x.endswith(".exs") for x in names)
    assert f"{folder}/{base} - Instruments.logicx/Alternatives/000/ProjectData" in names
    assert f"{folder}/Source/{path.name}" in names
    m = _project(zf, folder, base)
    voices = _voices(zf, folder, base, m, rate=44100)
    assert len(voices) == 15
    # the instruments rebuilt from the Notes project add up to the mix in the ZIP
    mix = array.array("h", _wav_audio(_mix_wav(zf, folder))[0])
    parts = [array.array("h", v[0]) for v in voices.values()]
    a, b = 2 * 44100 * 20, 2 * 44100 * 25
    tot = [0] * (b - a)
    for p in parts:
        for i, x in enumerate(p[a:b]):
            tot[i] += x
    seg = mix[a:b]
    err = sum((t - x) ** 2 for t, x in zip(tot, seg))
    db = 10 * math.log10(err / sum(x * x for x in seg)) if err else -200.0
    assert db < -60, db
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "15 audio tracks, one per instrument" in about and "Tracks engine: dsfrender 1." in about
    print(f"BGM04 ZIP: {st['audio_tracks']} tracks, {st['notes']} notes, MIDI tracks "
          f"{st['midi_tracks']}, projects {st['projects']}, sum vs mix (20-25 s) {db:.1f} dB")
