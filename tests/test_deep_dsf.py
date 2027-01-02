# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Dreamcast / Naomi DSF rip in a Logic Pro project: a track per
instrument (a sample in sound RAM, whichever slots play it) and the key-ons
as notes, from one ``dsfrender -n -s`` run (1.2: ``core/daw/dsfkeys.py``,
``api/deep_dsf.py`` — an ``export_deep`` family).

The real-rip tests need dsfrender 1.2: ``SB_DSFRENDER`` names a build of it
(else the server's dsfrender, when it is new enough); they skip without one.
The tool's own options are tested in ``test_dsfrender.py``."""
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

from soniqboom.api import deep_dsf, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import dsf_render
from soniqboom.core.daw import dsfkeys, kit

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import (_logic_zip, _mix_wav, _project, _rebuilds, _text, _voices,
                               _wav_audio, _wholes)

DSF = ROOT / "internal" / "testdata" / "psf" / "dsf"
JAMBO = DSF / "jambo_002_0C_00_22.dsf"                   # (+ jambo_002_0C.dsflib)
F355 = (ROOT / "internal" / "format-samples" / "Dreamcast Sound Format" / "- unknown"
        / "F355 Challenge - Passione Rossa (Naomi)" / "f355-003-00-00-00.minidsf")


def _version(binary: "str | None") -> "tuple[int, int]":
    if not binary or not os.path.isfile(binary):
        return (0, 0)
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, timeout=10).stdout.decode()
    except (OSError, subprocess.SubprocessError):
        return (0, 0)
    import re
    m = re.match(r"dsfrender (\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _pick(*cands: "str | None", want) -> "str | None":
    return next((c for c in cands if c and want(_version(c))), None)


NEW = _pick(os.environ.get("SB_DSFRENDER"), dsf_render.binary(), want=lambda v: v >= (1, 2))
needs_new = pytest.mark.skipif(not NEW, reason="no dsfrender 1.2 (SB_DSFRENDER)")
needs_13 = pytest.mark.skipif(_version(NEW) < (1, 3), reason="no dsfrender 1.3 (SB_DSFRENDER)")
# Akihabara Dennou-gumi Pata Pies! (the owner's library): its driver runs the DSP before giving
# it a program and delay memory — dsfrender 1.2's instruments started from that (+16 dB)
ADGPP = Path(os.environ.get("SB_DSF_ADGPP", str(DSF / "adgpp-play-00-00.minidsf")))  # (+ adgpp_PLAY.dsflib)


def _need(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/")
    return path


# ── the key log, on bytes ───────────────────────────────────────────────────

HEAD = ("# dsfrender 1.2 key log: FRAME on SLOT SA PCMS LOOP LSA LEA OCT FNS TL DISDL DIPAN "
        "DSPLEVEL DSPCHAN INST / FRAME off SLOT")


def _on(frame, slot, sa, inst, *, pcms=0, oct_=0, fns=0, tl=0, disdl=15, dsplevel=0):
    return (f"{frame} on {slot} {sa:06X} {pcms} 1 0 100 {oct_} {fns} {tl} {disdl} 0 "
            f"{dsplevel} 0 {inst}")


def _log(*lines: str, insts=((0x1000, 0, 100),), frames=44100, residual="-41.50 -40.25") -> str:
    tail = [f"inst {n} {sa:06X} {f} {p}" for n, (sa, f, p) in enumerate(insts)]
    return "\n".join([HEAD, *lines, *tail, f"end {frames} {len(insts)} {residual}"]) + "\n"


def test_the_key_log_is_read_with_its_instruments_and_the_sum_measure():
    log = dsfkeys.parse(_log(_on(3702, 0, 0x03CD74, 0, pcms=2, oct_=14, fns=510, tl=28, disdl=13),
                             "3800 off 0", _on(3900, 5, 0x0C56FC, 1, dsplevel=4, disdl=0),
                             insts=((0x03CD74, 2, 9600), (0x0C56FC, 0, 0)), frames=1323000))
    assert log.version == (1, 2) and log.frames == 1323000
    assert (log.residual_db, log.worst_db) == (-41.5, -40.25)
    assert log.insts == [(0x03CD74, 2, 9600), (0x0C56FC, 0, 0)]
    a, b = log.ons
    assert (a.frame, a.slot, a.sa, a.pcms, a.oct, a.fns, a.tl, a.disdl, a.inst) == (
        3702, 0, 0x03CD74, 2, 14, 510, 28, 13, 0)
    assert (b.dsplevel, b.disdl, b.inst) == (4, 0, 1) and log.offs == [(3800, 0)]
    assert [e[0] for e in log.events] == [3702, 3800, 3900]
    assert dsfkeys.parse(_log(residual="- -")).residual_db is None
    assert dsfkeys.parse(_log(residual="- -")).effects is None
    dry = dsfkeys.parse(_log("effects 0 3595", residual="-64.15 -57.76"))
    assert dry.effects == (0, 3595) and dry.residual_db == -64.15


@pytest.mark.parametrize("text,why", [
    ("", "not a dsfrender key log"), ("# something else\nend 1 0 - -\n", "not a dsfrender key log"),
    (HEAD + "\n" + _on(1, 0, 0x10, 0) + "\n", "cut off"),
    (HEAD + "\n1 on 0 xyz\nend 1 0 - -\n", "bad line"),
    (HEAD + "\nend 1 0 -\n", "bad line"),                       # (1.2's end line has five fields)
    (_log(_on(1, 0, 0x10, 3)), "names an instrument"),
    (HEAD + "\ninst 1 001000 0 5\nend 1 1 - -\n", "out of order"),
    (HEAD + "\ninst 0 001000 0 5\nend 1 2 - -\n", "instrument count")])
def test_a_log_that_isnt_whole_is_refused(text, why):
    with pytest.raises(ValueError, match=why):
        dsfkeys.parse(text)


def test_a_key_is_the_pitch_against_the_samples_own_rate_middle_c():
    k = lambda **kw: dsfkeys.KeyOn(0, 0, 0, kw.get("pcms", 0), 1, kw.get("oct", 0),   # noqa: E731
                                   kw.get("fns", 0), 0, 15, 0, 0, 0, 0)
    assert dsfkeys.key(k()) == 60                                   # (44.1 kHz: its own rate)
    assert dsfkeys.key(k(oct=1)) == 72 and dsfkeys.key(k(oct=15)) == 48   # (an octave up, down)
    assert dsfkeys.key(k(oct=14)) == 36 and dsfkeys.key(k(oct=8)) == 0 and dsfkeys.key(k(oct=7)) == 127
    assert dsfkeys.key(k(fns=512)) == 67                            # (x1.5: a fifth, 7.02 keys)
    # 22.05 kHz sample played at its own rate (oct -1, fns 0): 12 keys down
    assert dsfkeys.ratio(15, 0) == 0.5
    # Highly Theoretical plays ADPCM at twice the rate for octaves +2..+7 (generate_samples:
    # (OCT ^ 8) >= 0xA), not below — and 8-bit or 16-bit never
    assert dsfkeys.ratio(15, 0, pcms=2) == 0.5 and dsfkeys.ratio(9, 0, pcms=2) == 2.0 ** -7
    assert dsfkeys.ratio(1, 0, pcms=2) == 2.0 and dsfkeys.ratio(2, 0, pcms=2) == 8.0
    assert dsfkeys.ratio(7, 0, pcms=2) == 256.0 and dsfkeys.ratio(2, 0, pcms=1) == 4.0
    assert dsfkeys.key(k(oct=15, pcms=2)) == 48 and dsfkeys.key(k(oct=2, pcms=2)) == 96
    # FNS as the register holds its 11 bits: bit 10 takes the leading 1 away (fns ^ 0x400)
    assert dsfkeys.ratio(0, 0x400) == 0.0 and dsfkeys.ratio(0, 0x600) == 0.5
    assert dsfkeys.key(k(fns=0x400)) == 0 and dsfkeys.key(k(fns=0x600)) == 48


def test_a_notes_velocity_is_its_level_and_a_key_on_without_a_send_is_no_note():
    k = lambda tl, disdl, dsp=0: dsfkeys.KeyOn(0, 0, 0, 0, 1, 0, 0, tl, disdl, 0, dsp, 0, 0)  # noqa: E731
    assert dsfkeys.velocity(k(0, 15)) == 127
    assert dsfkeys.level_db(k(32, 13)) == 32 * 0.375 + 6 == 18.0
    assert dsfkeys.velocity(k(32, 13)) == round(127 * 10 ** (-18 / 40)) == 45
    assert dsfkeys.level_db(k(0, 0, 11)) == 12.0                     # (the effect send alone)
    assert dsfkeys.level_db(k(0, 0)) is None and dsfkeys.velocity(k(0, 0)) == 0
    assert dsfkeys.velocity(k(255, 1)) == 1


def test_an_instruments_notes_end_where_its_latest_slot_is_keyed_off_or_taken():
    log = dsfkeys.parse(_log(
        _on(100, 0, 0xA0, 0), _on(200, 1, 0xA0, 0, oct_=1),       # (a second slot: the latest)
        "300 off 0",                                                # (not the latest: no end)
        _on(400, 1, 0xB0, 1),                                       # (slot 1 taken by another)
        _on(500, 2, 0xA0, 0, disdl=0),                              # (no send: not heard)
        "550 off 2",                                                # (its key-off: no note's end)
        _on(600, 3, 0xB0, 1, oct_=1), _on(600, 4, 0xB0, 1),         # (a chord at one frame)
        "700 off 3", _on(44100, 5, 0xA0, 0),                        # (past the end)
        insts=((0xA0, 0, 1), (0xB0, 0, 1))))
    n = dsfkeys.notes(log, voices=[0, 1], rate=44100, frames=44100)
    assert [(x.frame, x.note, x.inst) for x in n.ons[0]] == [(100, 61, 0), (200, 73, 0)]
    assert n.offs[0] == [400]
    # the chord's notes in key order (the last, the highest, is the one a region is for)
    assert [(x.frame, x.note) for x in n.ons[1]] == [(400, 61), (600, 61), (600, 73)]
    assert n.offs[1] == [] and all(x.vol == 127 for x in n.ons[1])
    # (slot 4 is instrument 1's latest at 600: slot 3's key-off isn't its end)
    # at 48 kHz, one instrument
    n48 = dsfkeys.notes(log, voices=[1], rate=48000, frames=48000)
    assert n48.channels == 1 and [x.frame for x in n48.ons[0]] == [435, 653, 653]
    assert [x.inst for x in n48.ons[0]] == [0, 0, 0]
    assert dsfkeys.label(0x0C56FC, 2) == "Sample 0C56FC ADPCM"
    assert dsfkeys.chords(log) == 1
    assert kit.midi_key(n.ons[0][0].note) == 60


def test_the_family_claims_dreamcast_rips_and_not_dsd_audio(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_dsf",))
    fam = lambda p, f: export_deep.family_of(NS(path=p, format=f))           # noqa: E731
    assert fam("/m/f355-003.minidsf", "DSF (Dreamcast)") == "dsf"
    assert fam("/m/jambo.dsf", "DSF (Dreamcast)") == "dsf"
    assert fam("/m/album/01 Song.dsf", "DSD") is None
    assert fam("/m/x.minipsf", "PSF") is None


def test_an_inaudible_key_on_takes_no_note_end_from_the_one_that_sounds():
    log = dsfkeys.parse(_log(_on(100, 0, 0xA0, 0), _on(200, 1, 0xA0, 0, disdl=0), "300 off 0",
                             insts=((0xA0, 0, 1),)))
    n = dsfkeys.notes(log, voices=[0], rate=44100, frames=44100)
    assert [x.frame for x in n.ons[0]] == [100] and n.offs[0] == [300]
    assert dsfkeys.chords(log) == 0


def test_a_dsfrender_without_the_key_log_leaves_the_mix(tmp_path, monkeypatch):
    fake = tmp_path / "dsfrender"
    fake.write_text("#!/bin/sh\necho 'dsfrender 1.1 (Highly Theoretical x, psflib y)'\n")
    fake.chmod(0o755)
    assert not deep_dsf._new_enough(str(fake))
    fake.write_text("#!/bin/sh\necho 'dsfrender 1.2 (Highly Theoretical x, psflib y)'\n")
    os.utime(fake, ns=(1, 2))                                       # (another file: asked again)
    assert deep_dsf._new_enough(str(fake))
    monkeypatch.setattr(dsf_render, "binary", lambda: None)
    assert asyncio.run(deep_dsf.prepare(NS(idx=0), NS(), NS(), tmp_path / "x.dsf", 44100)) is None


def test_a_rip_zxtune_played_or_a_second_tune_leaves_the_mix(tmp_path, monkeypatch):
    fake = tmp_path / "dsfrender"
    fake.write_text("#!/bin/sh\necho 'dsfrender 1.2 (Highly Theoretical x, psflib y)'\n")
    fake.chmod(0o755)
    monkeypatch.setattr(dsf_render, "binary", lambda: str(fake))

    async def never(*a, **k):
        raise AssertionError("prepared")
    monkeypatch.setattr(deep_dsf, "_prepare", never)
    ref = NS(tag=1, channels=2, rate=44100, bits=16)
    exp = NS(idx=0, track_id="trkZX", work=tmp_path, id="t")
    monkeypatch.setitem(stream._RENDERED_BY, "trkZX", "zxtune123")
    assert asyncio.run(deep_dsf.prepare(exp, NS(), ref, tmp_path / "x.dsf", 44100)) is None
    exp2 = NS(idx=1, track_id="trkOther", work=tmp_path, id="t")
    assert asyncio.run(deep_dsf.prepare(exp2, NS(), ref, tmp_path / "x.dsf", 44100)) is None
    exp3 = NS(idx=0, track_id="trkOther", work=tmp_path, id="t")
    mono = NS(tag=1, channels=1, rate=44100, bits=16)
    assert asyncio.run(deep_dsf.prepare(exp3, NS(), mono, tmp_path / "x.dsf", 44100)) is None


# ── the family ──────────────────────────────────────────────────────────────

def _pcm(path: Path) -> "array.array":
    a = array.array("h")
    a.frombytes(_wav_audio(path.read_bytes())[0])
    return a


def _env(tmp_path: Path, path: Path, lib: str) -> NS:
    srcs = []
    (tmp_path / "Source").mkdir(exist_ok=True)
    for i, f in enumerate([path, path.parent / lib]):
        d = tmp_path / "Source" / f"{i:03d}"
        shutil.copyfile(f, d)
        srcs.append((f"Source/{f.name}", d))
    return NS(id="t", work=tmp_path, base="T", idx=0, wire=None, sources=srcs,
              track_id=f"trkDSF{abs(hash(str(path))) % 10 ** 8}")


def test_no_room_on_the_disk_for_the_instruments_files_leaves_the_mix(tmp_path, monkeypatch):
    path = _need(JAMBO)
    exp = _env(tmp_path, path, "jambo_002_0C.dsflib")
    work = tmp_path / "dsf"
    work.mkdir()
    # (a 180 s rip: 31.75 MB an instrument; the cap leaves a gigabyte free)
    monkeypatch.setattr(deep_dsf.shutil, "disk_usage", lambda p: NS(free=(1 << 30) + 60_000_000))

    async def never(*a, **k):
        raise AssertionError("dsfrender ran")
    monkeypatch.setattr(stream, "_await_renderer", never)
    got = asyncio.run(deep_dsf._prepare(exp, NS(), exp.sources[0][1], "dsfrender", work))
    assert got is None


@needs_new
def test_a_real_rips_instruments_line_up_with_the_render_that_plays(tmp_path, monkeypatch):
    path = _need(F355)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)

    async def run():
        wav = Path(await stream._render_psf(path))              # (the play's own render)
        try:
            info = ex._wav_info(wav)
            ref = ex._Ref(wav, info, 1.0)
            exp = _env(tmp_path, path, "f355_003_00.dsflib")
            d = await deep_dsf.prepare(exp, NS(path=str(path), format="DSF (Dreamcast)"), ref,
                                       exp.sources[0][1], 48000)
            assert d is not None and d.unit == "instrument" and d.what == "sample"
            tl = await d.timeline(48000, ref.frames * 48000 // 44100)
            outs = []
            for v in range(len(d.names)):
                out = tmp_path / f"stem{v}.wav"
                assert await d.stem(v, out, lambda f: None)
                outs.append(out)
            # a ref that isn't this render (shorter): no instruments
            short = tmp_path / "short.wav"
            subprocess.run([NEW, "-m", "5", str(path), str(short)], check=True)
            bad = ex._Ref(short, ex._wav_info(short), 1.0)
            (tmp_path / "b").mkdir()
            exp2 = _env(tmp_path / "b", path, "f355_003_00.dsflib")
            none = await deep_dsf.prepare(exp2, NS(path=str(path)), bad, exp2.sources[0][1], 48000)
            await d.close()
            assert not (tmp_path / "dsf").exists() and not (tmp_path / "b" / "dsf").exists()
            return d, tl, outs, ref, none
        finally:
            wav.unlink(missing_ok=True)
    d, tl, outs, ref, none = asyncio.run(run())
    assert none is None
    assert 8 <= len(d.names) <= 14 and d.names[0] == "Instrument 01"
    assert "dB below it" in d.note and "worst second" in d.note and "middle C" in d.note
    assert -60 < d.keys.residual_db < -35 and d.keys.residual_db <= d.keys.worst_db < -30
    notes = tl["notes"]
    assert notes.channels == len(d.names) and sum(map(len, notes.ons)) > 1000
    assert tl["inst_labels"][0].startswith("Sample ") and tl["vol_max"] == 127
    assert all(x.inst == c for c, ons in enumerate(notes.ons) for x in ons)
    assert all(len(_pcm(o)) == 2 * ref.frames for o in outs)
    print(f"F355: {len(d.names)} instruments, sum vs mix {d.keys.residual_db} dB, "
          f"notes {[len(x) for x in notes.ons]}")


@needs_new
def test_a_real_rips_logic_zip_has_its_instruments_and_their_notes(app, monkeypatch):
    path = _need(F355)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_dsf",))
    tid = app.add(id="trkDSF00001", path=str(path), format="DSF (Dreamcast)", title="Race",
                  artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Race"
    assert (st["family"], st["layout"], st["projects"]) == ("dsf", "notes", 2), st
    assert st["notes_project"] is True  # (no Stems project)
    n = st["audio_tracks"]
    assert 8 <= n <= 14 and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == n
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == n and sum(regions.values()) > 1000
    assert st["notes"] > 1000 and f"{folder}/{base}.mid" in names
    assert any(x.endswith(".exs") for x in names)
    assert f"{folder}/Source/{path.name}" in names and f"{folder}/Source/f355_003_00.dsflib" in names
    # the instruments add up to the mix that plays, but for the DSP's rounding
    mix = array.array("h", _wav_audio(_mix_wav(zf, folder))[0])
    parts = [array.array("h", _wav_audio(zf.read(x))[0]) for x in names
             if x in wholes]
    assert len(parts) == n and all(len(p) == len(mix) for p in parts)
    k = 2 * 44100 * 20
    tot = [sum(v) for v in zip(*(p[k:k + 2 * 44100 * 5] for p in parts))]
    seg = mix[k:k + 2 * 44100 * 5]
    db = 10 * math.log10(sum((a - b) ** 2 for a, b in zip(tot, seg)) / sum(x * x for x in seg))
    assert db < -35, db
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{n} audio tracks, one per instrument" in about
    assert "Tracks engine: dsfrender 1." in about and "dB below it" in about
    print(f"F355 ZIP: {n} instruments, {st['notes']} notes, MIDI tracks {st['midi_tracks']}, "
          f"sum vs mix (20-25 s) {db:.1f} dB")


async def _steps(tmp_path, path: Path, lib: str):
    """``prepare`` on a real rip, as an export runs it; (Deep, timeline,
    the stems' files) — Deep None: the mix."""
    wav = Path(await stream._render_psf(path))
    try:
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        exp = _env(tmp_path, path, lib)
        d = await deep_dsf.prepare(exp, NS(path=str(path), format="DSF (Dreamcast)"), ref,
                                   exp.sources[0][1], 44100)
        if d is None:
            return None, None, [], ref
        tl = await d.timeline(44100, ref.frames)
        outs = []
        for v in range(len(d.names)):
            out = tmp_path / f"stem{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            outs.append(_pcm(out))
        await d.close()
        mix = _pcm(wav)
        return d, tl, outs, mix
    finally:
        wav.unlink(missing_ok=True)


@needs_13
def test_the_adgpp_rip_lands_on_instruments_with_their_own_effects(tmp_path, monkeypatch):
    path = _need(ADGPP)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    d, tl, outs, mix = asyncio.run(_steps(tmp_path, path, "adgpp_PLAY.dsflib"))
    assert d is not None and not d.effects and len(d.names) == 20
    assert -40 < d.keys.residual_db < -30 and d.keys.worst_db < -30     # (1.2: +16.34 / +33.46)
    assert sum(map(len, tl["notes"].ons)) > 3000
    print(f"adgpp step 1: {len(d.names)} instruments, {d.keys.residual_db} / {d.keys.worst_db} dB, "
          f"notes {sum(map(len, tl['notes'].ons))}")


@needs_13
def test_where_the_effects_dont_split_the_tracks_are_dry_plus_an_effects_track(tmp_path, monkeypatch):
    path = _need(ADGPP)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    monkeypatch.setattr(deep_dsf, "_RESIDUAL_MAX_DB", -50.0)       # (step 1 refused)
    d, tl, outs, mix = asyncio.run(_steps(tmp_path, path, "adgpp_PLAY.dsflib"))
    assert d is not None and d.effects and d.names[-1] == deep_dsf.EFFECTS
    assert len(d.names) == 21 and d.keys.effects[0] == 0
    assert d.keys.residual_db < -50 and d.keys.worst_db < -40
    # every sample of the mix is the tracks added up
    assert all(sum(v) == x for *v, x in zip(*outs, mix))
    notes = tl["notes"]
    assert notes.channels == 21 and notes.ons[-1] == [] and tl["inst_labels"][-1] == "Effects"
    assert "“Effects (reverb / DSP)” is the rest" in d.note and "exactly" in d.note
    # the same notes as step 1 (the key-ons don't depend on the DSP)
    monkeypatch.setattr(deep_dsf, "_RESIDUAL_MAX_DB", -30.0)
    (tmp_path / "s1").mkdir()
    d1, tl1, _o, _m = asyncio.run(_steps(tmp_path / "s1", path, "adgpp_PLAY.dsflib"))
    assert not d1.effects and tl1["notes"].ons == notes.ons[:-1] and tl1["notes"].offs == notes.offs[:-1]
    print(f"adgpp step 2: {len(d.names)} tracks, dry vs dry mix {d.keys.residual_db} / "
          f"{d.keys.worst_db} dB, Effects peak {d.keys.effects[1]}, mix exact")


@needs_13
def test_where_neither_holds_the_project_is_the_mix(tmp_path, monkeypatch):
    path = _need(F355)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    monkeypatch.setattr(deep_dsf, "_RESIDUAL_MAX_DB", -80.0)
    monkeypatch.setattr(deep_dsf, "_DRY_MAX_DB", -100.0)
    runs, real = [], deep_dsf._run

    async def run(*a, dry):
        got = await real(*a, dry=dry)
        runs.append((dry, got is not None))
        return got
    monkeypatch.setattr(deep_dsf, "_run", run)
    d, _tl, _o, _m = asyncio.run(_steps(tmp_path, path, "f355_003_00.dsflib"))
    assert d is None and not (tmp_path / "dsf").exists()
    # (both steps ran and gave their files: it was their measures that refused them)
    assert runs == [(False, True), (True, True)], runs


def test_a_dsfrender_12_has_no_step_2(tmp_path, monkeypatch):
    keys = dsfkeys.parse(_log(_on(10, 0, 0xA0, 0), residual="-20.00 -10.00", insts=((0xA0, 0, 5),)))
    calls = []

    async def run(exp, ref, binary, main, seconds, fade, cap, out, dry):
        calls.append(dry)
        return keys
    monkeypatch.setattr(deep_dsf, "_run", run)
    monkeypatch.setattr(deep_dsf, "_version", lambda b: (1, 2))
    path = _need(JAMBO)
    exp = _env(tmp_path, path, "jambo_002_0C.dsflib")
    (tmp_path / "dsf").mkdir()
    got = asyncio.run(deep_dsf._prepare(exp, NS(), exp.sources[0][1], "dsfrender", tmp_path / "dsf"))
    assert got is None and calls == [False]


@needs_13
def test_a_dry_plus_effects_logic_zip_has_the_effects_as_a_track_of_the_notes_project(app, monkeypatch):
    path = _need(ADGPP)
    monkeypatch.setattr(settings, "dsfrender_path", NEW)
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_dsf",))
    monkeypatch.setattr(deep_dsf, "_RESIDUAL_MAX_DB", -50.0)       # (step 1 refused: step 2)
    tid = app.add(id="trkDSF00002", path=str(path), format="DSF (Dreamcast)", title="Play",
                  artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Play"
    assert (st["family"], st["layout"], st["notes_project"]) == ("dsf", "notes", True), st
    assert st["audio_tracks"] == 21 and st["notes"] > 3000
    names = zf.namelist()
    assert not [x for x in names if " - Stems.logicx" in x]
    assert f"{folder}/{base} - Instruments.logicx/Alternatives/000/ProjectData" in names
    # the Notes project: 20 instruments cut at their notes, the Effects track whole (one region)
    m = _project(zf, folder, base)
    voices = _voices(zf, folder, base, m, rate=44100)
    assert len(voices) == 21
    whole = [k for k, v in voices.items() if "Effects" in k]
    assert len(whole) == 1 and voices[whole[0]][4] == 1, sorted((k, v[4]) for k, v in voices.items())
    # the tracks add up to the mix that plays, sample for sample (the Effects track by construction)
    mix = array.array("h", _wav_audio(_mix_wav(zf, folder))[0])
    parts = [array.array("h", v[0]) for v in voices.values()]
    assert all(len(p) <= len(mix) for p in parts)
    a, b = 2 * 44100 * 30, 2 * 44100 * 35
    tot = [0] * (b - a)
    for p in parts:
        for i, x in enumerate(p[a:b]):
            tot[i] += x
    worst = max(abs(t - x) for t, x in zip(tot, mix[a:b]))
    assert worst == 0, worst
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert ("21 audio tracks, one per instrument, and “Effects (reverb / DSP)” (whole: it has no "
            "notes)") in about and "is the rest" in about
    print(f"adgpp ZIP step 2: {st['audio_tracks']} tracks, {st['notes']} notes, MIDI tracks "
          f"{st['midi_tracks']}, projects {st['projects']}, one-region tracks {whole}, "
          f"worst sample diff {worst}")


def test_step_2_names_an_instrument_heard_through_the_effects_alone(tmp_path, monkeypatch):
    """An instrument with sound in step 1's run and none dry has no track in
    step 2: the note says so.  And the dry run asks for one track fewer than
    a project holds (the Effects track is one)."""
    from soniqboom.core.daw import logic
    wet = dsfkeys.parse(_log(_on(10, 0, 0xA0, 0), _on(20, 1, 0xB0, 0), residual="-10.00 -5.00",
                             insts=((0xA0, 0, 500), (0xB0, 0, 300))))
    dry = dsfkeys.parse(_log(_on(10, 0, 0xA0, 0), _on(20, 1, 0xB0, 0), "effects 0 900",
                             residual="-60.00 -55.00", insts=((0xA0, 0, 400), (0xB0, 0, 0))))
    caps = []

    async def run(exp, ref, binary, main, seconds, fade, cap, out, dry_):
        caps.append((dry_, cap))
        return dry if dry_ else wet
    monkeypatch.setattr(deep_dsf, "_run", lambda *a, dry: run(*a, dry))
    monkeypatch.setattr(deep_dsf, "_version", lambda b: (1, 3))

    async def ver(name, binary):
        return "1.3", ""
    monkeypatch.setattr(deep_dsf.ex, "_tool_version", ver)
    path = _need(JAMBO)
    exp = _env(tmp_path, path, "jambo_002_0C.dsflib")
    (tmp_path / "dsf").mkdir()
    d = asyncio.run(deep_dsf._prepare(exp, NS(), exp.sources[0][1], "dsfrender", tmp_path / "dsf"))
    assert d is not None and d.effects and d.names == ["Instrument 01", deep_dsf.EFFECTS]
    assert d.extra == deep_dsf.EFFECTS
    assert "Instrument 02 is heard through the effects alone" in d.note
    assert caps[0][0] is False and caps[1][0] is True
    assert caps[1][1] == min(caps[0][1], logic.MAX_TRACKS - 1)
