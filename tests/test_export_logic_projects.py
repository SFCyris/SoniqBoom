# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every kind of tune with separate voices comes out of the Logic export as
"<base> - Notes.logicx" and "<base> - Instruments.logicx" (and, with more
MIDI tracks than one project holds, "<base> - Instruments 2.logicx" …) —
never a "… - Stems.logicx" or a single "<base>.logicx" — with an audio
region on every audio track of the Notes project, MIDI notes in the
Instruments project and every Sampler there naming an instrument of its
own Media/Sampler Instruments/ (``api/export_daw._make_logic``).  One real
tune of each kind, skipped where its file or tool is missing."""
from __future__ import annotations

import re
import shutil

import pytest

from soniqboom.api import export_deep, stream
from soniqboom.config import settings
from soniqboom.vendor.logicx import ProjectData, session_model

from test_export_audio import MOD, NSF, ROOT, SID, app  # noqa: F401 — app is a fixture
from test_export_logic import (A2M, AHX, GAMEMIDI, SIDMIX, _each_project_has_its_instruments,
                               _logic_zip, _midirender_version, _text, _play, needs_midirender_smf,
                               needs_openmpt, needs_opl_notes, needs_sidplayfp)
import test_deep_ay as _ay
import test_deep_dsf as _dsf
import test_deep_furnace as _fur
import test_deep_goat as _goat
import test_deep_gsf as _gsf
import test_deep_hvl as _hvl
import test_deep_klm as _klm
import test_deep_kss as _kss
import test_deep_mdx as _mdx
import test_deep_nds as _nds
import test_deep_psx as _psx
import test_deep_s98 as _s98
import test_deep_sc68 as _sc68
import test_deep_ssf as _ssf
import test_deep_sunvox as _sv
import test_deep_uade as _uade
import test_deep_v2m as _v2m
import test_deep_xmp as _xmp
import test_deep_zx as _zx
import test_export_logic_smf as _smf


def _need(path) -> str:
    if not path.is_file():
        pytest.skip(f"no {path.name}")
    return str(path)


def _family(monkeypatch, name: str) -> None:
    monkeypatch.setattr(export_deep, "_FAMILIES", (name,))


# (kind, its skip mark, set-up(app, monkeypatch) → track id) — the per-family
# tests' own files, tools and settings
def _module(app, mp):
    _play(app, "trkMOD00001")
    return "trkMOD00001"


def _sid(app, mp):
    if SIDMIX:
        from soniqboom.api import voices
        mp.setattr(voices, "_sidmix_binary", lambda: SIDMIX)
    _play(app, "trkSID00001")
    return "trkSID00001"


def _nsf(app, mp):
    from soniqboom.core import gme_voices
    if not gme_voices.is_available() or not shutil.which("ffmpeg"):
        pytest.skip("no libgme / ffmpeg")
    tid = app.add(id="trkPRJNSF001", path=_need(NSF), format="NSF", title="Axel F", artist="Test")
    _play(app, tid)
    return tid


def _vgm(app, mp):
    import test_vgm_notes as _vgmn
    from soniqboom.core import gme_voices
    if not gme_voices.is_available() or not shutil.which("ffmpeg"):
        pytest.skip("no libgme / ffmpeg")
    _vgmn.patched_make_logic(mp)            # (until the lead's wiring lands: a no-op then)
    return app.add(id="trkPRJVGM001", path=_need(_vgmn.GENESIS), format="VGM", title="09",
                   artist="Test")


def _a2m(app, mp):
    tid = app.add(id="trkPRJA2M001", path=_need(A2M), format="AdLib Tracker 2", title="Alloy Run",
                  artist="Test")
    _play(app, tid)
    return tid


def _game(rel: str, fmt: str):
    def setup(app, mp):
        path = GAMEMIDI / rel
        _need(path)
        if fmt == "HMI MIDI" and _midirender_version() < (1, 2):
            pytest.skip("an HMI song's notes need midirender 1.2")
        return app.add(id=f"trkPRJ{fmt[:3]}01", path=str(path), format=fmt, title=path.stem,
                       artist="Test")
    return setup


def _scale(app, mp):
    mp.setattr(settings, "soundfont_path", str(_smf.SF2))
    mp.setattr(settings, "midi_synth", "soundfont", raising=False)
    return app.add(id="trkPRJSMF001", path=_need(_smf.SMF), format="MIDI", title="Scale",
                   artist="Test")


def _deep(family: str, path, fmt: str, tid: str, **settings_):
    def setup(app, mp):
        _need(path)
        _family(mp, family)
        for k, v in settings_.items():
            mp.setattr(stream.settings, k, v)
        return app.add(id=tid, path=str(path), format=fmt, title=path.stem, artist="Test")
    return setup


def _ts_setup(app, mp):
    """A TurboSound pair (two AY chips) made of star.koz.asc: its first 10
    positions on one chip, all of them backwards on the other."""
    _need(_ay.ASC)
    _family(mp, "deep_ay")
    path = app.data / "pair.pt3"
    path.write_bytes(_ay._ts(_ay._asc(positions=10), _ay._asc(reverse=True)))
    return app.add(id="trkPRJTS0001", path=str(path), format="Pro Tracker 3", title="Pair",
                   artist="Test")


def _pt3_ts_setup(app, mp):
    """A Pro Tracker 3 module that holds both chips' patterns (its notes: read
    from the sound — zxtune dumps no Pro Tracker 3 module's registers)."""
    _family(mp, "deep_ay")
    path = app.data / "two.pt3"
    path.write_bytes(_ay._pt3(5, (0, 1, 2, 3), _ay._PT3_PATTERNS))
    return app.add(id="trkPRJPT3TS1", path=str(path), format="Pro Tracker 3", title="Two",
                   artist="Test")


def _goat_setup(app, mp):
    _family(mp, "deep_goat")
    mp.setattr(settings, "sid_default_duration", _goat._CAP)
    return app.add(id="trkPRJGOAT01", path=_need(_goat.GOAT / "sanction.sng"), format="GoatTracker",
                   title="sanction", artist="Test")


def _mdx_setup(app, mp):
    _family(mp, "deep_mdx")
    mp.setattr(settings, "sid_default_duration", _mdx._CAP)
    if _mdx.TOOL:
        mp.setattr(settings, "mdxrender_path", _mdx.TOOL)
    return app.add(id="trkPRJMDX001", path=_need(_mdx.MDX / "GLOTECNO.MDX"), format="MDX",
                   title="Glorious Techno", artist="Test")



def _sc68_setup(app, mp):
    _family(mp, "deep_sc68")
    if _sc68.TOOL:
        mp.setattr(_sc68.deep_sc68, "_tool", lambda: _sc68.TOOL)
    return app.add(id="trkPRJSC6801", path=_need(_sc68.BEACH), format="SC68",
                   title="beachtro music", artist="Test")


KINDS = [
    pytest.param(_module, id="tracker module", marks=needs_openmpt),
    pytest.param(_sid, id="SID", marks=needs_sidplayfp),
    pytest.param(_nsf, id="NSF"),
    pytest.param(_vgm, id="VGM (register notes)"),
    pytest.param(_a2m, id="AdLib A2M", marks=needs_opl_notes),
    pytest.param(_deep("deep_klm", _klm.KLM / "01 - Apogee.klm", "KLM", "trkPRJKLM001"), id="KLM",
                 marks=_klm.needs_tools),
    pytest.param(_game("xmidi/Ultima Underworld/uw06.xmi", "XMIDI"), id="XMIDI", marks=needs_midirender_smf),
    pytest.param(_game("hmi/Abuse/ABUSE00.HMI", "HMI MIDI"), id="HMI", marks=needs_midirender_smf),
    pytest.param(_game("mus/Raptor/mainmenu.mus", "DMX MUS"), id="DMX MUS", marks=needs_midirender_smf),
    pytest.param(_scale, id="Standard MIDI file", marks=_smf.needs),
    pytest.param(_deep("deep_v2m", _v2m.V2M / "female.v2m", "V2M", "trkPRJV2M001"), id="V2M",
                 marks=_v2m.needs_zxtune),
    pytest.param(_deep("deep_ay", _ay.ASC, "ASC Sound Master", "trkPRJASC001"), id="ZX module",
                 marks=_ay.needs_zxtune),
    pytest.param(_ts_setup, id="ZX TurboSound", marks=_ay.needs_zxtune),
    pytest.param(_pt3_ts_setup, id="ZX Pro Tracker 3 TurboSound", marks=_ay.needs_zxtune),
    pytest.param(_deep("deep_zx", _zx.COP / "d.cop", "E-Tracker (SAM Coupé)", "trkPRJCOP001"),
                 id="SAM Coupé E-Tracker", marks=_zx.needs_zxtune),
    pytest.param(_deep("deep_ay", _ay.TD / "ym" / "gear2.ym", "YM", "trkPRJYM0001"), id="YM", marks=_ay.needs_cxx),
    pytest.param(_deep("deep_ay", _ay.TD / "sndh" / "madmax1.sndh", "SNDH", "trkPRJSNDH01"), id="SNDH",
                 marks=_ay.needs_psgplay),
    pytest.param(_deep("deep_s98", _s98.S98_DIR / "th5-00.s98", "S98", "trkPRJS98001"), id="S98",
                 marks=_s98.needs_zx),
    pytest.param(_mdx_setup, id="MDX", marks=_mdx.needs_tool),
    pytest.param(_deep("deep_kss", _kss.MGS_DIR / "Star.MGS", "MGSDRV", "trkPRJMGS001",
                       kssrender_path=_kss.KSSR or ""), id="MGSDRV", marks=_kss.needs_kssr),
    pytest.param(_deep("deep_furnace", _fur.FTM / "short_boss_theme.ftm", "FamiTracker", "trkPRJFTM001"),
                 id="FamiTracker", marks=_fur.needs_furnace),
    pytest.param(_deep("deep_furnace", _fur.DMF / "JonTron.dmf", "DefleMask", "trkPRJDMF001"),
                 id="DefleMask", marks=_fur.needs_furnace),
    pytest.param(_deep("deep_uade", AHX, "AHX", "trkPRJAHX001"), id="AHX (uade)", marks=_uade.needs_uade),
    pytest.param(_deep("deep_uade", _uade.TFMX, "TFMX", "trkPRJTFMX01"), id="TFMX (uade)",
                 marks=_uade.needs_uade),
    pytest.param(_goat_setup, id="GoatTracker", marks=_goat.needs_tools),
    pytest.param(_deep("deep_dsf", _dsf.F355, "DSF (Dreamcast)", "trkPRJDSF001",
                       dsfrender_path=_dsf.NEW or ""), id="Dreamcast DSF", marks=_dsf.needs_new),
    pytest.param(_deep("deep_ssf", _ssf.BGM04, "SSF", "trkPRJSSF001", dsfrender_path=_ssf.NEW or ""),
                 id="Saturn SSF", marks=_ssf.needs_new),
    pytest.param(_deep("deep_xmp", _xmp.NP / "coconizer" / "Choir.coco", "Coconizer", "trkPRJXMP001",
                       xmprender_path=_xmp.TOOL or ""), id="libxmp module", marks=_xmp.needs_tool),
    pytest.param(_deep("deep_sunvox", _sv.SV / "tiny tune.sunvox", "SunVox", "trkPRJSVOX01",
                       sunvoxrender_path=_sv.TOOL or ""), id="SunVox", marks=_sv.needs_tool),
    pytest.param(_deep("deep_hvl", _hvl.HVL, "HivelyTracker", "trkPRJHVL001"), id="HivelyTracker",
                 marks=_hvl.needs_tools),
    pytest.param(_sc68_setup, id="SC68", marks=_sc68.needs_tool),
    pytest.param(_deep("deep_nds", _nds.JGL, "2SF", "trkPRJNDS001"), id="Nintendo DS 2SF",
                 marks=_nds.needs_zx),
    pytest.param(_deep("deep_nds", _nds.NCSF, "NCSF", "trkPRJNCSF01"), id="Nintendo DS NCSF",
                 marks=_nds.needs_zx),
    pytest.param(_deep("deep_gsf", _gsf.NIGHTS, "GSF", "trkPRJGSF001"), id="GSF (MusicPlayer2000)",
                 marks=_gsf.needs_zxtune),
    pytest.param(_deep("deep_psx", _psx.GEOSEQ, "PSF", "trkPRJPSF001"), id="PSF",
                 marks=_psx.needs_zxtune),
    pytest.param(_deep("deep_psx", _psx.AC, "PSF2", "trkPRJPSF201"), id="PSF2",
                 marks=_psx.needs_zxtune),
]


@pytest.mark.parametrize("setup", KINDS)
def test_every_kind_of_tune_with_voices_has_a_notes_and_an_instruments_project(app, monkeypatch, setup):
    app.as_("ro1")
    tid = setup(app, monkeypatch)
    zf, st, folder = _logic_zip(app, tid)
    names = zf.namelist()
    projects = sorted({n[len(folder) + 1:].split("/", 1)[0] for n in names if ".logicx/" in n})
    notes = [p for p in projects if p.endswith(" - Notes.logicx")]
    assert len(notes) == 1, (st.get("family"), st.get("layout"), projects)
    base = notes[0][:-len(" - Notes.logicx")]
    others = set(projects) - {notes[0]}
    assert f"{base} - Instruments.logicx" in others, (st.get("family"), st.get("layout"), projects)
    assert all(re.fullmatch(re.escape(base) + r" - Instruments( \d+)?\.logicx", p) for p in others), projects
    assert st["layout"] == "notes" and st["notes_project"] is True and st["projects"] == len(projects)
    # the Notes project: an audio region on every audio track
    m = session_model(ProjectData.parse(zf.read(f"{folder}/{notes[0]}/Alternatives/000/ProjectData")))
    per_track: dict = {}
    for r in m["audio_regions"]:
        per_track[r["track"]] = per_track.get(r["track"], 0) + 1
    assert len(per_track) == st["audio_tracks"] >= 1 and min(per_track.values()) >= 1
    # the Instruments project(s): MIDI notes, instruments loaded, each named in its own folder
    assert st["instruments_loaded"] >= 1
    per = _each_project_has_its_instruments(zf, folder, base)
    assert sum(len(n) for _p, n in per) == st["instruments_loaded"]
    mi = session_model(ProjectData.parse(zf.read(f"{folder}/{base} - Instruments.logicx/Alternatives/000/ProjectData")))
    assert [r for r in mi["midi_regions"] if r["notes"]]
    # the texts: no Stems project; the voices whole are the Voices tab's stems download — for a
    # tune with a voice mixer only (not a family that reads its own file, not a MIDI song)
    # (width=False: a file name's line isn't wrapped — the 76-column rule is pinned, and found
    # broken for long names, in test_export_logic's tests of several Instruments projects)
    about = " ".join(_text(zf, f"{folder}/About these files.txt", width=False).split())
    readme = " ".join(_text(zf, f"{folder}/README.txt", width=False).split())
    assert "Stems.logicx" not in about + readme and f"{base} - Notes.logicx" in about
    if st.get("family") in ("tracker", "sid", "gme", "adlib"):
        assert "on the tune's Voices tab" in readme, readme
    else:
        assert "Voices tab" not in readme and "stems (ZIP)" not in readme, readme
    print(f"{st.get('family') or st.get('unit')}: {projects}, {st['audio_tracks']} audio tracks, "
          f"{sum(per_track.values())} regions, {st['midi_tracks']} MIDI tracks, "
          f"{st['instruments_loaded']} instruments loaded")


@pytest.mark.parametrize("setup,cls", [
    pytest.param(_goat_setup, "_Goat", id="GoatTracker", marks=_goat.needs_tools),
    pytest.param(_deep("deep_xmp", _xmp.NP / "coconizer" / "Choir.coco", "Coconizer", "trkPRJXMP002",
                       xmprender_path=_xmp.TOOL or ""), "_Xmp", id="libxmp module", marks=_xmp.needs_tool),
])
def test_a_familys_tune_whose_own_notes_fail_has_them_read_from_the_sound(app, monkeypatch, setup, cls):
    """``sound_notes`` families: their ``timeline`` gives nothing — the notes
    are read from the voices' sound, and the ZIP still has Notes + Instruments."""
    import importlib
    mod = importlib.import_module("soniqboom.api.deep_goat" if cls == "_Goat" else "soniqboom.api.deep_xmp")
    klass = getattr(mod, cls)
    assert klass.sound_notes is True

    async def none(self, rate, frames):
        return None
    monkeypatch.setattr(klass, "timeline", none)
    app.as_("ro1")
    tid = setup(app, monkeypatch)
    zf, st, folder = _logic_zip(app, tid)
    projects = sorted({n[len(folder) + 1:].split("/", 1)[0] for n in zf.namelist() if ".logicx/" in n})
    assert len(projects) == 2 and projects[0].endswith(" - Instruments.logicx") and projects[1].endswith(
        " - Notes.logicx"), projects
    assert st["layout"] == "notes" and st["instruments_loaded"] >= 1
    about = " ".join(_text(zf, f"{folder}/About these files.txt", width=False).split())
    assert "The notes are read from the sound: each voice's starts, pitches and levels are measured" in about
