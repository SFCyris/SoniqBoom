# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The seam between the Logic export and the families that read a tune's own
file (``api/export_deep.py`` → ``export_daw._make_logic``), with a family
made up here: what the export does when a family's voices can't be made,
what the texts say when instruments are missing, and that every Sampler of
the Instruments project names an instrument that is in the ZIP."""
from __future__ import annotations

import shutil
import types

import pytest

from soniqboom.api import export_deep
from soniqboom.core.daw import logic as _logic
from soniqboom.core.daw import sampler_seed as _seed
from soniqboom.vendor.logicx import ProjectData

from test_export_audio import app  # noqa: F401 — app is a fixture
from test_export_logic import AHX, _logic_zip, _play, _project, _text


def _fake(monkeypatch, *, names, stem_fail=(), silent=(), kit=None):
    mod = types.ModuleType("fakefam")
    mod.KEY = "fake"
    mod.claims = lambda track, ext: True

    class D(export_deep.Deep):
        key = "fake"
        unit = "voice"

        def __init__(self, ref):
            self.ref = ref
            self.names = list(names)
            self.engine = [("Tracks engine", "fake")]

        async def stem(self, v, out, report):
            if v in stem_fail:
                raise OSError("tool rendered nothing")
            if v in silent:
                return False
            shutil.copyfile(self.ref.wav, out)
            report(1.0)
            return True

        async def midi_kit(self, rate):
            return kit(self) if kit else None

    async def prepare(exp, track, ref, src, rate):
        d = D(ref)
        d.exp = exp
        return d
    mod.prepare = prepare
    monkeypatch.setattr(export_deep, "_modules", lambda: [mod])


def _start(app):
    if not AHX.is_file() or not shutil.which("ffmpeg"):
        pytest.skip("no AHX / ffmpeg")
    tid = app.add(id="trkAHX000001", path=str(AHX), format="AHX", title="Agony End", artist="Test")
    app.as_("ro1")
    return tid




@pytest.mark.parametrize("how", ["a voice's render fails", "every voice is silent"])
def test_a_family_whose_voices_cant_be_made_leaves_the_project_of_the_full_mix(app, monkeypatch, how):
    if how.startswith("a voice"):
        _fake(monkeypatch, names=["A", "B", "C"], stem_fail=(1,))
    else:
        _fake(monkeypatch, names=["A", "B"], silent=(0, 1))
    tid = _start(app)
    zf, st, folder = _logic_zip(app, tid)
    assert (st["family"], st["layout"], st["projects"], st["audio_tracks"], st["midi_tracks"]) == (
        None, "mix", 1, 1, 0)
    assert st["skipped"] == 0 and "unit" not in st
    names = zf.namelist()
    assert f"{folder}/00 Full mix.flac" not in names and f"{folder}/Source/{AHX.name}" in names
    (r,) = _project(zf, folder, "Test - Agony End")["audio_regions"]
    assert r["file"] == "Full mix.wav"
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "one audio track: the tune as SoniqBoom plays it" in about and "Tracks engine" not in about


def test_midi_tracks_without_an_instrument_are_said_to_have_none(app, monkeypatch):
    def kit(d):
        mid = d.exp.work / "x.mid"
        mid.write_bytes(b"MThd")
        return {"tracks": [("Part 1", [(0, 60, 100, 480)]), ("Part 2", [(0, 62, 100, 480)])],
                "extra": [(f"{d.exp.base}.mid", mid)], "instruments": 0, "notes": 2,
                "dropped": 0, "synth": "X synth", "general": False, "own": True}
    _fake(monkeypatch, names=["A", "B"], kit=kit)
    tid = _start(app)
    zf, st, folder = _logic_zip(app, tid)
    assert (st["layout"], st["projects"], st["midi_tracks"]) == ("stems", 1, 2)
    assert "instruments_loaded" not in st
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "They are silent: no instrument could be recorded for this tune." in about
    assert "see README.txt" not in about and "Import Mapping" not in readme
    assert not any("Sampler Instruments" in n for n in zf.namelist())


def _sampler_names(zf, folder: str, base: str) -> "list[str]":
    """The instrument each Sampler of the Instruments project names."""
    pd = ProjectData.parse(zf.read(
        f"{folder}/{base} - Instruments.logicx/Alternatives/000/ProjectData"))
    o = _seed.SAMPLER_NAME_OFFS[0]
    names = [r.raw[o:o + _seed.SAMPLER_NAME_FIELD].split(b"\0")[0].decode()
             for r in pd.records
             if r.tag == b"UCuA" and _logic._u32(r.raw, _logic.REC_HEADER + 4) & 0xFFFF == 1]
    return [n for n in names if n.endswith(".exs")]       # (not the base's own metronome preset)


def test_only_the_instruments_that_exist_and_fit_are_loaded_and_the_texts_say_how_many(app, monkeypatch):
    long = "L" * 58                                         # (one byte more than a Sampler holds)

    def kit(d):
        w = d.exp.work
        extra = []
        for n in ("Short", long):
            e, s = w / f"{n[:5]}.exs", w / f"{n[:5]}.wav"
            e.write_bytes(b"exs")
            shutil.copyfile(d.ref.wav, s)
            extra += [(f"Sampler Instruments/{n}.exs", e), (f"Sampler Instruments/Samples/{n}.wav", s)]
        mid = w / "x.mid"
        mid.write_bytes(b"MThd")
        extra.append((f"{d.exp.base}.mid", mid))
        return {"tracks": [("Short", [(0, 60, 100, 480)]), (long, [(0, 62, 100, 480)]),
                           ("Nothing", [(0, 64, 100, 480)])],
                "extra": extra, "instruments": 2, "notes": 3,
                "dropped": 0, "synth": "X synth", "general": False, "own": True}
    _fake(monkeypatch, names=["A", "B"], kit=kit, silent=(1,))
    tid = _start(app)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Agony End"
    assert (st["projects"], st["midi_tracks"], st["instruments_loaded"], st["skipped"]) == (2, 3, 1, 1)
    assert _sampler_names(zf, folder, base) == ["Short.exs"]
    d = f"{folder}/{base} - Instruments.logicx/Media/Sampler Instruments/"
    have = {n[len(d):] for n in zf.namelist() if n.startswith(d)}
    assert have == {"Short.exs", "Short.wav", f"{long}.exs", f"{long}.wav"}
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "The MIDI tracks alone, 1 of 3 with a Sampler and its own instrument loaded" in about
    assert "has the MIDI tracks alone, 1 of 3 with their own instrument loaded in a Sampler" in readme


def test_every_sampler_of_a_modules_instruments_project_names_an_instrument_in_it(app):
    app.as_("ro1")
    _play(app, "trkMOD00001")
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    base = "Test - Action Platform"
    names = _sampler_names(zf, folder, base)
    d = f"{folder}/{base} - Instruments.logicx/Media/Sampler Instruments/"
    have = {n[len(d):] for n in zf.namelist() if n.startswith(d)}
    assert len(names) == st["instruments_loaded"] == st["midi_tracks"] == 16
    assert len(set(names)) == 16 and set(names) <= have
    assert sorted(x for x in have if x.endswith(".wav")) == [f"Ch0{i}.wav" for i in (1, 2, 3, 4)]
