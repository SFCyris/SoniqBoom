# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Standard MIDI file in a Logic Pro project: its notes as MIDI tracks,
its instruments recorded from the SoundFont the server plays it on, and the
file itself as the MIDI file (``export_daw._gm_kit``)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core.daw import exs

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import (_check_cut, _each_project_has_its_instruments, _kept_kits, _kept_renders,
                               _logic_zip, _project, _smp, _text)

SMF = ROOT / "internal" / "format-samples" / "mainstream" / "scale.mid"
# (``SB_TEST_SF2``: a SoundFont elsewhere — a worktree has no soundfonts/ of its own; only read)
SF2 = Path(os.environ.get("SB_TEST_SF2") or ROOT / "soundfonts" / "MuseScore_General.sf2")
needs = pytest.mark.skipif(
    not SMF.is_file() or not SF2.is_file() or not shutil.which("fluidsynth")
    or not shutil.which("midirender") or not stream.midirender_smf_ok(),
    reason="no scale.mid / SoundFont / fluidsynth / midirender 1.1")


@needs
def test_a_standard_midi_files_logic_zip_has_its_notes_and_soundfont_instruments(app, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "soundfont_path", str(SF2))
    monkeypatch.setattr(settings, "midi_synth", "soundfont", raising=False)
    tid = app.add(id="trkSMF00001", path=str(SMF), format="MIDI", title="Scale", artist="Test")
    app.as_("ro1")
    kept = _kept_renders(monkeypatch, tmp_path)
    kits = _kept_kits(monkeypatch)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Scale"
    # the part's audio cut at its notes ("… - Notes.logicx"), the MIDI track with its
    # instrument loaded ("… - Instruments.logicx")
    assert (st["layout"], st["projects"], st["audio_tracks"], st["unit"]) == ("notes", 2, 1, "part")
    assert st["notes_project"] is True and st["instruments_loaded"] == 1
    assert not [n for n in zf.namelist() if " - Stems.logicx" in n or f"/{base}.logicx/" in n]
    m = _project(zf, folder, base)
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert len(regs) == st["midi_tracks"] == 1 and len(regs[0]["notes"]) == st["notes"] == 8
    (kit,) = kits
    (part, notes), = kit["tracks"]
    ticks = _check_cut(zf, folder, base, {f"{part}.wav": kept[f"{part}.wav"]},
                       {f"{part}.wav": [t for t, *_r in notes]}, parts=[part])
    # (the scale's 8 notes one after the other: a region each, the first from the start)
    assert 8 <= len(ticks[f"{part}.wav"]) <= 9
    _each_project_has_its_instruments(zf, folder, base)
    names = zf.namelist()
    (inst,) = [n for n in names if n.endswith(".exs")]
    assert inst.endswith("/Sampler Instruments/Ch01 - 001 Acoustic Grand Piano.exs")
    ins = exs.read(zf.read(inst))
    (smp,) = ins["samples"]
    assert len(ins["zones"]) >= 8 and _smp(zf, folder, smp.name) in names
    # the file itself is the MIDI file: its own tempo and bars
    assert zf.read(f"{folder}/{base}.mid") == SMF.read_bytes()
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert ("1 audio track, one per part: that part alone, cut at its notes — a region runs from one "
            "note's start to the next.") in about
    assert "Stems.logicx" not in about
    assert "1 MIDI track, one per MIDI channel and instrument, with the song's notes" in about
    assert "as the SoundFont “MuseScore_General.sf2” plays them" in about
    assert "with the song's tempo." in about and "120 BPM" not in about
    assert "program numbers are the song's own" not in about
