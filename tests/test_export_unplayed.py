# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saving a tune with voices that hasn't played (``api/export_audio.py``:
``start_export`` sets ``exp.prime``; ``_run`` renders the tune as a play
does, ``_primer`` tells the voice mixer what a play tells it and
``_primed`` waits for the voices): the Logic project, the stems, a stem,
the MIDI file and the instrument stems come out as after a play; the
refusals and failures that remain; the archive pin and a cancel while the
voices are awaited."""
from __future__ import annotations

import io
import shutil
import time
import zipfile

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import stream, voices

from test_export_audio import MOD, NSF, SID, app  # noqa: F401 — app is a fixture
from test_export_logic import A2M, _logic_zip, _play, needs_openmpt, needs_opl_notes, needs_sidplayfp


def _summary(zf: zipfile.ZipFile, st: dict) -> tuple:
    """What a Logic ZIP holds, in substance: its counts, its projects, its
    instruments, the Notes project's audio files and every member's name."""
    names = zf.namelist()
    return ({k: st.get(k) for k in ("family", "layout", "projects", "audio_tracks", "midi_tracks",
                                    "notes", "instruments_loaded", "skipped", "notes_project")},
            sorted({n.split("/")[1] for n in names if ".logicx/" in n}),
            sorted(n.rsplit("/", 1)[1] for n in names if n.endswith(".exs")),
            sorted(n for n in names if "/Media/Audio Files/" in n))


def _unplayed(tid: str) -> None:
    assert not any(k[0] == tid for k in voices._SOURCES), "the tune has played"


def _add(app, kind: str) -> str:
    if kind == "module":
        return "trkMOD00001"
    if kind == "sid":
        return "trkSID00001"
    if kind == "nsf":
        from soniqboom.core import gme_voices
        if not gme_voices.is_available() or not NSF.is_file() or not shutil.which("ffmpeg"):
            pytest.skip("no libgme / ffmpeg / NSF")
        return app.add(id="trkUNPNSF001", path=str(NSF), format="NSF", title="Axel F", artist="Test")
    return app.add(id="trkUNPA2M001", path=str(A2M), format="AdLib Tracker 2", title="Alloy Run",
                   artist="Test")


# ── (a) the Logic project of every mixer family, unplayed and played ────────

@pytest.mark.parametrize("kind", [
    pytest.param("module", marks=needs_openmpt), pytest.param("sid", marks=needs_sidplayfp),
    "nsf", pytest.param("a2m", marks=needs_opl_notes)])
def test_a_logic_zip_of_a_tune_that_hasnt_played_is_the_one_after_a_play(app, kind):
    app.as_("ro1")
    tid = _add(app, kind)
    _unplayed(tid)
    r = app.c.post(f"/api/tracks/{tid}/export", params={"kind": "logic"})
    assert r.status_code == 202, r.text                   # (no "Play this tune first.")
    fam = {"module": "tracker", "a2m": "adlib", "nsf": "gme"}.get(kind, kind)
    assert ex._EXPORTS[r.json()["id"]].prime == fam       # (this very job renders it and reads its voices)
    st0 = app.wait(r.json()["id"], limit=600)
    assert st0["state"] == "done", st0
    zf0 = zipfile.ZipFile(io.BytesIO(app.c.get(f"/api/exports/{st0['id']}/file").content))
    assert st0["layout"] == "notes" and st0["notes_project"] is True and st0["projects"] >= 2
    assert st0["family"] == fam
    _play(app, tid)
    zf1, st1, _f = _logic_zip(app, tid)
    a, b = _summary(zf0, st0), _summary(zf1, st1)
    assert a == b, (a[0], b[0])
    # … the same audio, file for file (the project's region files, the instruments' samples)
    for n in zf1.namelist():
        if n.endswith(".wav"):
            assert zf0.read(n) == zf1.read(n), n


# ── (b) the other kinds: stems, a stem, the MIDI file, instrument stems ─────

def _done(app, tid: str, *, cold: bool = False, **params) -> "tuple[dict, bytes]":
    r = app.c.post(f"/api/tracks/{tid}/export", params=params)
    assert r.status_code == 202, r.text
    if cold:                                              # (this job renders it: not played)
        assert ex._EXPORTS[r.json()["id"]].prime is not None, params
    st = app.wait(r.json()["id"], limit=600)
    assert st["state"] == "done", st
    return st, app.c.get(f"/api/exports/{st['id']}/file").content


def _members(blob: bytes) -> "dict[str, bytes]":
    z = zipfile.ZipFile(io.BytesIO(blob))
    return {n: z.read(n) for n in z.namelist()}


def _same_audio(a: bytes, b: bytes) -> None:
    """Two ZIPs of stems: the same members, the same audio files byte for byte."""
    ma, mb = _members(a), _members(b)
    assert sorted(ma) == sorted(mb) and len(ma) >= 3
    flacs = [n for n in ma if n.endswith((".flac", ".wav"))]
    assert flacs and all(ma[n] == mb[n] for n in flacs), [n for n in flacs if ma[n] != mb[n]]


@pytest.mark.parametrize("tid", [pytest.param("trkMOD00001", marks=needs_openmpt),
                                 pytest.param("trkSID00001", marks=needs_sidplayfp)])
def test_a_stem_of_a_tune_that_hasnt_played(app, tid):
    app.as_("ro1")
    _unplayed(tid)
    r = app.c.post(f"/api/tracks/{tid}/export", params={"kind": "stem", "voice": 0})
    assert r.status_code == 202 and r.json()["filename"].endswith(" - voice 1.flac"), r.text
    assert ex._EXPORTS[r.json()["id"]].prime is not None
    st = app.wait(r.json()["id"], limit=600)
    assert st["state"] == "done", st
    stem0 = st["filename"]
    assert not stem0.endswith(" - voice 1.flac")         # (named once its voices are read)
    blob0 = app.c.get(f"/api/exports/{st['id']}/file").content
    _play(app, tid)
    st1, blob1 = _done(app, tid, kind="stem", voice=0)
    assert st1["filename"] == stem0 and blob1 == blob0


@pytest.mark.parametrize("tid", [pytest.param("trkMOD00001", marks=needs_openmpt),
                                 pytest.param("trkSID00001", marks=needs_sidplayfp)])
def test_stems_of_a_tune_that_hasnt_played(app, tid):
    app.as_("ro1")
    _unplayed(tid)
    st0, stems0 = _done(app, tid, cold=True, kind="stems")
    _play(app, tid)
    st1, stems1 = _done(app, tid, kind="stems")
    assert st1["filename"] == st0["filename"]
    _same_audio(stems0, stems1)


@needs_openmpt
@pytest.mark.parametrize("kind", ["midi", "instruments"])
def test_the_midi_file_and_instrument_stems_of_a_module_that_hasnt_played(app, kind):
    app.as_("ro1")
    _unplayed("trkMOD00001")
    st0, blob0 = _done(app, "trkMOD00001", cold=True, kind=kind)
    _play(app, "trkMOD00001")
    st1, blob1 = _done(app, "trkMOD00001", kind=kind)
    if kind == "midi":
        assert (st0["midi_tracks"], st0["notes"]) == (st1["midi_tracks"], st1["notes"]) and blob0 == blob1
    else:
        _same_audio(blob0, blob1)


# ── (c) cold and warm ──────────────────────────────────────────────────────

@needs_openmpt
@needs_sidplayfp
def test_one_tune_unplayed_another_played_and_the_same_tune_unplayed_twice(app):
    app.as_("ro1")
    # tune A (the SID) not played; tune B (the module) played first: both made
    _unplayed("trkSID00001")
    _play(app, "trkMOD00001")
    rb = app.c.post("/api/tracks/trkMOD00001/export", params={"kind": "logic"})
    ra = app.c.post("/api/tracks/trkSID00001/export", params={"kind": "logic"})
    assert ex._EXPORTS[rb.json()["id"]].prime is None and ex._EXPORTS[ra.json()["id"]].prime == "sid"
    sa, sb = app.wait(ra.json()["id"], limit=600), app.wait(rb.json()["id"], limit=600)
    assert sa["state"] == sb["state"] == "done", (sa, sb)
    assert (sa["family"], sb["family"]) == ("sid", "tracker")
    # the SID again: the source the first job noted is found — no render-and-wait this time
    assert any(k[0] == "trkSID00001" for k in voices._SOURCES)
    r2 = app.c.post("/api/tracks/trkSID00001/export", params={"kind": "logic"})
    assert r2.status_code == 202 and ex._EXPORTS[r2.json()["id"]].prime is None
    s2 = app.wait(r2.json()["id"], limit=600)
    assert s2["state"] == "done" and (s2["audio_tracks"], s2["midi_tracks"], s2["notes"]) == (
        sa["audio_tracks"], sa["midi_tracks"], sa["notes"])


# ── (d) what still fails ───────────────────────────────────────────────────

@needs_openmpt
def test_a_voice_beyond_an_unplayed_tunes_is_the_jobs_error(app):
    app.as_("ro1")
    _unplayed("trkMOD00001")
    r = app.c.post("/api/tracks/trkMOD00001/export", params={"kind": "stem", "voice": 9})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)                # (an error, not a job that hangs)
    assert st["state"] == "error" and st["error"] == "No such voice.", st


@needs_openmpt
@pytest.mark.parametrize("kind", ["logic", "stems", "instruments"])
def test_an_unplayed_tune_whose_voices_cant_be_mixed(app, monkeypatch, kind):
    async def none(track, track_id, subsong, warm=False, **kw):
        return {"voices": [], "mute": False, "pending": False}
    monkeypatch.setattr(voices, "voices_info", none)
    app.as_("ro1")
    _unplayed("trkMOD00001")
    r = app.c.post("/api/tracks/trkMOD00001/export", params={"kind": kind})
    assert r.status_code == 202, r.text                    # (not played: the job finds out)
    assert ex._EXPORTS[r.json()["id"]].prime == "tracker"
    s = app.wait(r.json()["id"], limit=300)
    if kind != "logic":
        assert s["state"] == "error" and s["error"] == "Voice mixing is not available for this tune.", s
        # (that job noted the tune's source: now it is known at once)
        r = app.c.post("/api/tracks/trkMOD00001/export", params={"kind": kind})
        assert r.status_code == 422 and r.json()["detail"] == "Voice mixing is not available for this tune."
        return
    # (its Source/ is copied while the tune's file is held — ``_source_hook`` — so the project
    # of the full mix is made also when the voices turn out not to be mixable)
    assert s["state"] == "done", s
    assert (s["family"], s["layout"], s["audio_tracks"], s["midi_tracks"]) == (None, "mix", 1, 0)


# ── (e) the archive pin; (f) a cancel while the voices are awaited ─────────

@needs_openmpt
def test_an_unplayed_archive_members_job_lets_its_pin_go_once(app, monkeypatch, tmp_path):
    pack = tmp_path / "pack.zip"
    with zipfile.ZipFile(pack, "w") as z:
        z.write(MOD, MOD.name)
    tid = app.add(id="trkUNPZIP001", path=f"{pack}::{MOD.name}", format="ProTracker",
                  title="Packed", artist="Test")
    pins: "list[str]" = []
    unpins: "list[str]" = []
    real_pin, real_unpin = stream._zip_pin, stream._zip_unpin

    def pin(pid):
        pins.append(pid)
        return real_pin(pid)

    def unpin(pid):
        unpins.append(pid)
        return real_unpin(pid)
    monkeypatch.setattr(stream, "_zip_pin", pin)
    monkeypatch.setattr(stream, "_zip_unpin", unpin)
    app.as_("ro1")
    r = app.c.post(f"/api/tracks/{tid}/export", params={"kind": "logic"})
    assert r.status_code == 202, r.text
    exp = ex._EXPORTS[r.json()["id"]]
    st = app.wait(r.json()["id"], limit=600)
    assert st["state"] == "done" and st["layout"] == "notes", st
    # the job held the member's pin while it ran and let it go at its end: no pin left over
    # (the voice mixer pins it again only while it reads the file)
    assert exp.pin is None and tid in pins
    assert pins.count(tid) == unpins.count(tid), (pins, unpins)
    assert stream._zip_pin_refs.get(tid, 0) == 0


def test_the_jobs_pin_is_let_go_when_it_ends_however_it_ends(app, monkeypatch):
    """``_run``'s end lets the job's archive pin go — once, done or failed."""
    calls: "list[str]" = []
    monkeypatch.setattr(stream, "_zip_unpin", lambda pid: calls.append(pid))

    async def failing(exp, track, *a, **kw):
        exp.pin = "pin-1"
        raise ex._Fail("rendered nothing")
    monkeypatch.setattr(ex, "_reference", failing)
    app.as_("ro1")
    r = app.c.post("/api/tracks/trkMOD00001/export")
    st = app.wait(r.json()["id"], limit=60)
    assert st["state"] == "error" and calls == ["pin-1"]
    assert ex._EXPORTS[r.json()["id"]].pin is None


@needs_openmpt
def test_a_cancel_while_the_voices_are_awaited_leaves_nothing(app, monkeypatch):
    asked: list = []

    async def pending(track, track_id, subsong, warm=False, **kw):
        asked.append(time.monotonic())
        return {"voices": [], "mute": False, "pending": True}
    monkeypatch.setattr(voices, "voices_info", pending)
    app.as_("ro1")
    _unplayed("trkMOD00001")
    r = app.c.post("/api/tracks/trkMOD00001/export", params={"kind": "logic"})
    eid = r.json()["id"]
    exp = ex._EXPORTS[eid]
    work = exp.work
    end = time.monotonic() + 300
    while len(asked) < 2:                                   # (the job waits for the voices)
        assert time.monotonic() < end and exp.running, exp.error
        time.sleep(0.05)
    assert app.c.delete(f"/api/exports/{eid}").json() == {"ok": True}
    assert eid not in ex._EXPORTS and not work.exists()
    time.sleep(2.0)
    assert exp.task.done() and exp.state == "cancelled" and not work.exists()
    assert not any(e.running for e in ex._EXPORTS.values())


# ── the review's fixes (lead sync 4) ───────────────────────────────────────

@pytest.mark.parametrize("tid", [pytest.param("trkMOD00001", marks=needs_openmpt),
                                 pytest.param("trkSID00001", marks=needs_sidplayfp)])
def test_an_unplayed_tunes_export_starts_no_mix_run(app, monkeypatch, tid):
    """``_primed`` reads the voices with ``runs=False``: no sidmix / trackmix /
    gmemix / oplvoices run is started for a tune nobody plays, no voice job
    is left for it."""
    started: list = []
    for name in ("sidmix_warm", "trackmix_warm", "gmemix_warm", "oplmix_warm"):
        monkeypatch.setattr(voices, name, lambda *a, _n=name, **k: started.append(_n))
    warm_before = list(getattr(voices, "_LAST_WARM", []) or [])
    jobs_before = set(voices._JOBS)
    app.as_("ro1")
    _unplayed(tid)
    r = app.c.post(f"/api/tracks/{tid}/export", params={"kind": "logic"})
    assert r.status_code == 202 and ex._EXPORTS[r.json()["id"]].prime is not None
    st = app.wait(r.json()["id"], limit=600)
    assert st["state"] == "done" and st["layout"] == "notes", st
    assert started == []
    assert list(getattr(voices, "_LAST_WARM", []) or []) == warm_before
    # (no voice job for it the export made: ``voices._JOBS`` is the process's — a job an
    # earlier test's play left for the same id is not this export's)
    assert not [k for k in voices._JOBS if k[0] == tid and k not in jobs_before], list(voices._JOBS)
    # (… where a play's Voices tab does start one)
    voices._SOURCES.clear()
    _play(app, tid)
    app.c.get(f"/api/tracks/{tid}/voices")
    assert started, "a play's voices ask started no run (the spy isn't wired)"


def test_the_primer_keeps_the_jobs_pin_when_a_play_noted_the_same_render(app, monkeypatch):
    """``_primer``: a play has noted the same render meanwhile — nothing noted
    again, and True (the export keeps its own archive pin); the tune's slot
    re-read for the request (``exp.idx``)."""
    import asyncio
    from types import SimpleNamespace as NS
    noted: list = []
    monkeypatch.setattr(voices, "note_voice_source", lambda *a, **k: noted.append(a))
    exp = NS(track_id="trkMOD00001", idx=7, wire=None)
    voices._SOURCES[("trkMOD00001", 0)] = {"cache_key": "k1", "src": MOD, "pin": None}
    hook = ex._primer(exp, NS(path=str(MOD), format="ProTracker"), "tracker")
    got = app.c.portal.call(hook, "k1", MOD, ".mod", "pin-9")
    assert got is True and noted == [] and exp.idx == 0
    # another render than the one noted: noted (as a play notes it), the pin the job's too
    got = app.c.portal.call(hook, "k2", MOD, ".mod", "pin-9")
    assert got is True and len(noted) == 1 and noted[0][3] == "k2"
    assert ex._PRIME_WAIT_S == 300.0
