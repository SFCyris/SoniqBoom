# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SunVox projects in a Logic Pro project: a track per voice (a generator
module) from sunvoxrender's own render with the other voices muted, the
notes from the patterns timed by the library's time map
(``core/daw/svnotes.py``, ``api/deep_sunvox.py`` — an ``export_deep``
family).

The real-file tests need sunvoxrender 1.3 (``-M`` / ``-g``): the one named
by ``SB_TEST_SUNVOXRENDER``, else the installed one where it is new enough."""
from __future__ import annotations

import array
import asyncio
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_sunvox, export_audio as ex, export_deep, stream
from soniqboom.core.daw import midi, svnotes, timeline

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _wholes, _mix_wav

SV = ROOT / "internal" / "testdata" / "sunvox"


def _tool() -> "str | None":
    t = os.environ.get("SB_TEST_SUNVOXRENDER") or shutil.which("sunvoxrender")
    return t if t and os.path.isfile(t) and deep_sunvox.new_enough(t) else None


TOOL = _tool()
needs_tool = pytest.mark.skipif(not TOOL or not shutil.which("ffmpeg"),
                                reason="no sunvoxrender 1.3 (SB_TEST_SUNVOXRENDER) / ffmpeg")


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.setattr(stream.settings, "sunvoxrender_path", TOOL or "")
    return TOOL


def _log(*rows: str) -> str:
    return "\n".join(["sunvoxrender-notes 1", "rate\t44100", "frames\t40000", "lines\t4",
                      "line\t0\t0\t125\t6", "line\t1\t10000\t125\t6", "line\t2\t20000\t125\t6",
                      "line\t3\t30000\t125\t3", *rows, "end", ""])


LOG = _log(
    "module\t0\t1\t2,4\t-\t0\t0\tOutput\tOutput",
    "module\t1\t7\t3\t2\t0\t0\tGenerator\tLead",       # (fed notes by the MultiSynth)
    "module\t2\t5\t1,5\t0\t0\t0\tEcho\tEcho",
    "module\t3\t3\t-\t1,4\t0\t0\tMultiSynth\tSeq",
    "module\t4\t3\t-\t0\t12\t0\tFM\t-",                # (no name: its type; an octave up)
    "module\t5\t7\t6\t2\t0\t0\tGenerator\tFx",          # (takes sound in: an effect here)
    "module\t6\t3\t-\t5\t0\t0\tKicker\tKick",
    "module\t7\t3\t-\t-\t0\t0\tKicker\tNowhere",        # (its sound reaches no output)
    "pattern\t0\t0\t0\t3\t4\t0\tIntro",
    "ev\t0\t0\t0\t49\t0\t4\t0\t0",               # (line 0: C4 to the MultiSynth → Lead + FM)
    "ev\t0\t1\t0\t58\t65\t2\t29\t3",             # (Lead A4, velocity 65, 3 ticks late: 1D 03)
    "ev\t0\t0\t1\t128\t0\t0\t0\t0",              # (note off on track 0: the MultiSynth's voices)
    "ev\t0\t1\t2\t60\t0\t2\t3\t0",               # (tone portamento: no new note)
    "ev\t0\t2\t2\t40\t0\t5\t0\t0",               # (module field 5: module 4, FM)
    "ev\t0\t2\t3\t30\t0\t7\t80\t0",              # (Kick, 16/32 of a 3-tick line late: 0x50)
    "pattern\t1\t2\t1\t1\t4\t1\tMuted",
    "ev\t1\t0\t0\t50\t0\t2\t0\t0",
    "pattern\t2\t3\t2\t1\t4\t0\t-",
    "ev\t2\t0\t0\t50\t0\t2\t0\t0",               # (line 3: played)
    "ev\t2\t0\t1\t50\t0\t2\t0\t0")               # (line 4: past the song)


def test_the_notes_file_gives_voices_notes_and_the_time_map():
    p = svnotes.read(LOG)
    assert (p.rate, p.frames, p.complete) == (44100, 40000, True)
    assert p.lines == [(0, 125, 6), (10000, 125, 6), (20000, 125, 6), (30000, 125, 3)]
    assert p.modules[4].name == "" and p.modules[3].outs == [1, 4]
    vs = svnotes.voices(p)
    assert vs == [1, 4, 6] and svnotes.names(p, vs) == ["Lead", "FM", "Kick"]
    n = svnotes.notes(p, vs)
    on = [[(x.frame, x.note, x.inst, x.vol) for x in c] for c in n.ons]
    # Lead: the MultiSynth's C4 (SunVox 49 → 61: MIDI 60), its own A4 3 ticks of 6 into the
    # line (velocity 65 of 129 → 32 of 64), a note in pattern 2; FM: the MultiSynth's C4
    assert on[0] == [(0, 61, 0, -1), (5000, 70, 0, 32), (30000, 62, 0, -1)]
    # FM, an octave up (its relative note): the MultiSynth's C4 sounds C5, its own E2 sounds E3
    assert on[1] == [(0, 73, 1, -1), (20000, 64, 1, -1)]
    # Kick: module field 7 is module 6; 0x50 is 16/32 of the line's 3 ticks → 1 tick
    assert on[2] == [(30000 + 10000 // 3, 42, 2, -1)]
    assert n.offs == [[10000], [10000], []]
    # (at 48 kHz)
    n48 = svnotes.notes(p, vs, 48000)
    assert [x.frame for x in n48.ons[0]] == [0, round(5000 * 48000 / 44100), round(30000 * 48000 / 44100)]
    rows = svnotes.rows(p)
    assert [(r.frame, r.row, r.speed, r.tempo) for r in rows] == [
        (0, 0, 6, 125.0), (10000, 1, 6, 125.0), (20000, 2, 6, 125.0), (30000, 3, 3, 125.0)]
    g = timeline.make_grid(rows, 40000, 44100)
    marks = svnotes.markers(p, g)
    assert [m[1] for m in marks] == ["Pattern 00 Intro", "Pattern 02"]


def test_a_file_that_is_no_notes_file_is_refused():
    with pytest.raises(ValueError, match="not a sunvoxrender notes file"):
        svnotes.read("RIFF")
    assert not svnotes.read(LOG.replace("end\n", "")).complete


def test_the_family_claims_sunvox_projects(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_sunvox",))
    assert export_deep.family_of(NS(path="/m/a.sunvox", format="SunVox")) == "sunvox"
    assert export_deep.family_of(NS(path="/m/a.xm", format="FastTracker 2")) is None


def test_an_old_sunvoxrender_and_none_give_the_mix_alone(tmp_path, monkeypatch):
    old = tmp_path / "sunvoxrender"
    old.write_text('#!/bin/sh\necho "sunvoxrender 1.2 (SunVox Library 2.1.4d)"\n')
    old.chmod(0o755)
    assert not deep_sunvox.new_enough(str(old))
    ref = NS(frames=44100, rate=44100)
    src = tmp_path / "x.sunvox"
    src.write_bytes(b"SVOX")
    for b in (str(old), None):
        monkeypatch.setattr(deep_sunvox, "_binary", lambda b=b: b)
        assert asyncio.run(deep_sunvox.prepare(NS(id="t", work=tmp_path, idx=0), NS(), ref, src,
                                               44100)) is None
    assert not (tmp_path / "sunvox").exists()


# ── real projects ───────────────────────────────────────────────────────────

def _real(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata")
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
    """For each note that starts after 5 ms of silence: ms from the note to
    its voice's first millisecond louder than 100 (RMS, both sides)."""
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
    # (file, voices, silent voices, sum vs mix: residual dB at most, notes, seconds compared)
    (SV / "tiny tune.sunvox", ["Generator", "Generator2", "Generator3", "Generator4", "Kicker"],
     set(), -60, 448, 16.6),
    (SV / "out of time.sunvox", ["bd", "sd", "hh", "bass", "pad", "glass", "lfo", "org", "oh",
                                 "piano", "cry", "vinyl", "FM2", "shaker", "ouch"],
     None, None, 9963, 120.0),
]


@needs_tool
@pytest.mark.parametrize("path,names,quiet,resid,count,secs", REAL, ids=[r[0].name for r in REAL])
def test_a_real_projects_voices_add_up_to_the_render_that_plays_and_its_notes_sound(
        tmp_path, tool, path, names, quiet, resid, count, secs):
    _real(path)

    async def go():
        mix = await stream._render_sunvox(path)                # (the play's own render)
        try:
            ref = ex._Ref(mix, ex._wav_info(mix), 1.0)
            exp = NS(id="t", work=tmp_path, idx=0)
            src = tmp_path / "000"                              # (the export's copy: no suffix)
            shutil.copyfile(path, src)
            t0 = time.monotonic()
            d = await deep_sunvox.prepare(exp, NS(path=str(path)), ref, src, 44100)
            assert d is not None and d.unit == "voice" and d.key == "sunvox"
            assert d.names == names
            assert d.engine[0][0] == "Tracks engine" and "sunvoxrender 1.3" in d.engine[0][1]
            outs = {v: tmp_path / f"v{v}.wav" for v in range(len(names))}
            heard = await asyncio.gather(*(d.stem(v, outs[v], lambda f: None) for v in outs))
            took = time.monotonic() - t0
            lens = {v: ex._wav_info(outs[v])[5] for v in outs if heard[v]}
            tl = await d.timeline(44100, ref.frames)
            pcm = await asyncio.to_thread(_pcm, mix, secs)
            stems = {v: await asyncio.to_thread(_pcm, outs[v], secs) for v in outs if heard[v]}
            # (the same render again: how far two renders of the project are apart)
            again = await stream._render_sunvox(path)
            twice = await asyncio.to_thread(_pcm, again, secs)
            again.unlink(missing_ok=True)
            await d.close()
            assert not (tmp_path / "sunvox").exists()
            return d, tl, pcm, stems, ref, lens, heard, twice, took
        finally:
            mix.unlink(missing_ok=True)

    d, tl, mix, stems, ref, lens, heard, twice, took = asyncio.run(go())
    if quiet is not None:
        assert {v for v, h in enumerate(heard) if not h} == quiet
    assert all(abs(n - ref.frames) <= 45 for n in lens.values())
    tot = [sum(col) for col in zip(*stems.values())]
    e_mix = math.sqrt(sum(x * x for x in mix) / len(mix))
    err = math.sqrt(sum((a - b) ** 2 for a, b in zip(mix, tot)) / len(mix))
    err2 = math.sqrt(sum((a - b) ** 2 for a, b in zip(mix, twice)) / len(mix))
    e_tot = math.sqrt(sum(x * x for x in tot) / len(tot))
    print(f"{path.name}: {len(stems)} of {len(d.names)} voices heard, tool {took:.1f} s; first "
          f"{secs:.0f} s: sum vs mix residual {_db(err / e_mix):+.1f} dB, level "
          f"{_db(e_tot / e_mix):+.2f} dB; a 2nd render vs the mix {_db(err2 / e_mix):+.1f} dB")
    if resid is not None:
        assert _db(err / e_mix) < resid and err2 == 0
    # ── the notes ──
    assert tl is not None and not tl["free"] and len(tl["notes"].ons) == len(d.names)
    total = sum(len(o) for o in tl["notes"].ons)
    print(f"   notes {total}, per voice {[len(o) for o in tl['notes'].ons]}, rows "
          f"{len(tl['rows'])}, grid exact {tl['grid'].exact}, tempi "
          f"{[round(b, 2) for b in tl['grid'].stretch_bpms()[:4]]}, markers {len(tl['markers'])}")
    assert total == count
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
    assert sum(abs(x) <= 5 for x in shifted) / max(1, len(shifted)) < 0.3


@needs_tool
def test_sunvoxrenders_mute_and_notes_options(tmp_path):
    path = _real(SV / "tiny tune.sunvox")
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    a = ["-r", "44100", "-m", "1800", "-f", "8000"]

    def run(*args):
        return subprocess.run([TOOL, *args], capture_output=True, text=True, env=env)
    r = run("-M", "99", *a, str(path), str(tmp_path / "o.wav"))
    assert r.returncode == 1 and "module 99 can't be muted" in r.stderr
    assert run("-M", "1,x", *a, str(path), str(tmp_path / "o.wav")).returncode == 2
    assert run("-i", "-M", "1", str(path)).returncode == 2
    # (no voice muted: the file loaded from memory plays as the file does, to the byte)
    assert run(*a, str(path), str(tmp_path / "a.wav")).returncode == 0
    assert run("-M", "", *a, str(path), str(tmp_path / "b.wav")).returncode == 0
    assert (tmp_path / "a.wav").read_bytes() == (tmp_path / "b.wav").read_bytes()
    # (every voice muted: silence, as long)
    assert run("-M", "1,3,4,5,6", *a, str(path), str(tmp_path / "c.wav")).returncode == 0
    c = (tmp_path / "c.wav").read_bytes()
    assert len(c) == len((tmp_path / "a.wav").read_bytes()) and not c[44:].strip(b"\0")
    r = run("-g", str(tmp_path / "n.txt"), *a, str(path))
    assert r.returncode == 0 and not list(tmp_path.glob("*.wav"))[3:]
    p = svnotes.read((tmp_path / "n.txt").read_text())
    assert p.complete and p.frames == (len(c) - 44) // 4 and len(p.lines) == 128
    assert [x for x in tmp_path.iterdir() if x.name.startswith("sunvoxrender.")] == []
    # a project with an empty module slot (a module deleted in SunVox: a "SEND" block alone)
    # numbers its modules by slot — the ones muted are the ones named
    data = path.read_bytes()
    i, first = 8, None
    while i + 8 <= len(data):
        size = int.from_bytes(data[i + 4:i + 8], "little")
        if data[i:i + 4] == b"SEND" and first is None:
            first = i + 8
        i += 8 + size
    gap = tmp_path / "gap.sunvox"
    gap.write_bytes(data[:first] + b"SEND\0\0\0\0" + data[first:])
    assert run("-M", "2,7", "-g", str(tmp_path / "g.txt"), *a, str(gap)).returncode == 0
    q = svnotes.read((tmp_path / "g.txt").read_text())
    assert sorted(q.modules) == [0, 2, 3, 4, 5, 6, 7, 8]
    assert {n for n, m in q.modules.items() if m.flags & svnotes.FLAG_MUTE} == {2, 7}
    assert (q.modules[2].name, q.modules[7].name) == ("Generator", "Kicker")


@needs_tool
def test_a_real_projects_logic_zip_has_its_voices_notes_and_instruments(app, tool, monkeypatch):
    path = _real(SV / "tiny tune.sunvox")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_sunvox",))
    tid = app.add(id="trkSVOXtiny", path=str(path), format="SunVox", title=path.stem, artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = f"Test - {path.stem}"
    assert (st["family"], st["layout"], st["projects"]) == ("sunvox", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == 5 and st["skipped"] == 0
    names = zf.namelist()
    wholes = _wholes(zf, folder, base, rate=44100)   # (each voice whole: rebuilt from the Notes project)
    assert len(wholes) == 5
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == 5 and sum(regions.values()) > 100
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] == 448
    held = sum(len(r["notes"]) for r in m["midi_regions"])
    assert st["notes"] - 10 <= held <= st["notes"]
    # (the Kicker's first note: SunVox's C3 (37) → MIDI 48)
    first = {p.split(" - ")[0]: n[0][1] for p, n in mf["parts"] if n}
    print("   first MIDI key per part:", first)
    assert [n for n in names if n.endswith(".exs")]
    mix, rate, bits, ch = _wav_audio(_mix_wav(zf, folder))
    assert (rate, bits, ch) == (44100, 16, 2)
    for n in names:
        if n in wholes:
            assert len(_wav_audio(zf.read(n))[0]) == len(mix)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "5 audio tracks, one per voice" in about
    assert "Tracks engine: sunvoxrender 1.3" in about and "the other voices muted" in about
    assert "with the tempo and the order list as markers" in about
    print(f"{path.name}: 5 voices, {st['notes']} notes, {st['midi_tracks']} MIDI tracks, "
          f"export {took:.1f} s")
