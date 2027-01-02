# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Save audio's further ways (api/export_audio.py).

* "Audio and source (ZIP)" (``kind=source``): Save audio's FLAC, About these
  files.txt and the tune's own library files as stored — a two-file module's
  halves, a ZoundMonitor module's ``Samples`` folder above it, a PSF rip's
  ``_lib`` files, an MDX song's PDX, a Sidplayer song's ``.str`` — for every
  account that may play the tune, read-only included (O5); an ordinary
  file's raw download stays the download role's.
* Several tunes in one ZIP (``POST /api/exports``): each tune's Save audio
  FLAC, in list order, About first; rows that can't be saved are left out
  with their reason; the cap, the row limit, a tune named twice.
* One instrument's FLAC (``kind=instrument``) and the Voices info's
  ``instrument_list``.
* The stems cache: a stem found in the conversion cache is the same FLAC,
  byte for byte, as one rendered fresh (cold then warm, on two different
  tunes); a render option that changes the stem misses the cache.
"""
from __future__ import annotations

import hashlib
import io
import shutil
import zipfile
from pathlib import Path

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import conversion_cache as cc

from test_export_audio import (  # noqa: F401 — app is a fixture
    MOD, SID, _about, _leftovers, app, needs_openmpt, write_it_samples,
)

ROOT = Path(__file__).resolve().parent.parent
TD = ROOT / "internal" / "testdata"
TFMX = TD / "uade" / "mdat.acieed1"
TFMX_SMP = TD / "uade" / "smpl.acieed1"
FS = ROOT / "internal" / "format-samples"

needs_uade = pytest.mark.skipif(
    not TFMX.is_file() or not stream._find_renderer(settings.uade123_path, "uade123")
    or not shutil.which("ffmpeg"), reason="uade123 / ffmpeg or the TFMX module not here")
needs_sid = pytest.mark.skipif(
    not SID.is_file() or not stream._find_renderer(settings.sidplayfp_path, "sidplayfp")
    or not shutil.which("ffmpeg"), reason="sidplayfp / ffmpeg or the SID not here")


def _md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def _done(app, r) -> dict:
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    return st


def _file(app, st) -> bytes:
    r = app.c.get(f"/api/exports/{st['id']}/file")
    assert r.status_code == 200
    assert int(r.headers["content-length"]) == len(r.content) == st["size"]
    return r.content


# ── the source files: which ones, where they go ─────────────────────────────

def _names(files) -> "list[str]":
    return [n for n, _p in files]


def test_source_holds_a_two_file_modules_halves_and_nothing_else(tmp_path):
    d = tmp_path / "TFMX"
    d.mkdir()
    shutil.copy(TFMX, d / "mdat.acieed1")
    shutil.copy(TFMX_SMP, d / "smpl.acieed1")
    (d / "readme.txt").write_text("not the tune's")
    (d / "mdat.other").write_bytes(b"another tune")
    files, missing, cut = ex._tune_source_files(d / "mdat.acieed1", "mdat.acieed1",
                                                ".acieed1", True)
    assert _names(files) == ["mdat.acieed1", "smpl.acieed1"] and not missing and not cut


def test_source_keeps_a_sample_folder_above_the_module_where_it_sits(tmp_path):
    """ZoundMonitor loads ``Samples/`` up to two folders above the module
    (Modland keeps it once for the format): ``Source/`` starts at the folder
    that holds it, so unzipped the module finds it again."""
    zm = FS / "Zoundmonitor" / "Sffen" / "universe.sng"
    if not zm.is_file():
        pytest.skip("the ZoundMonitor sample is not here")
    top = tmp_path / "Zoundmonitor"
    (top / "Sffen").mkdir(parents=True)
    (top / "Samples").mkdir()
    shutil.copy(zm, top / "Sffen" / "universe.sng")
    for n in ("bass", "snare"):
        (top / "Samples" / n).write_bytes(n.encode() * 10)
    files, missing, cut = ex._tune_source_files(top / "Sffen" / "universe.sng", "universe.sng",
                                                ".sng", True)
    assert _names(files) == ["Sffen/universe.sng", "Samples/bass", "Samples/snare"], files
    assert not missing and not cut
    # without the folder: named as missing, the module still goes in
    shutil.rmtree(top / "Samples")
    files, missing, _cut = ex._tune_source_files(top / "Sffen" / "universe.sng",
                                                 "universe.sng", ".sng", True)
    assert _names(files) == ["universe.sng"] and missing == ["Samples/"]


def test_source_of_a_psf_rip_holds_its_libs_and_names_a_missing_one(tmp_path):
    rip = TD / "game" / "12 - kiss in the dark.minipsf"
    if not rip.is_file():
        pytest.skip("the PSF rip is not here")
    for n in (rip.name, "driver.psflib", "Vab_m5.psflib", "mmgg-02.spc"):
        shutil.copy(TD / "game" / n, tmp_path / n)
    files, missing, _cut = ex._tune_source_files(tmp_path / rip.name, rip.name, ".minipsf",
                                                 False)
    assert _names(files) == [rip.name, "driver.psflib", "Vab_m5.psflib"] and not missing
    (tmp_path / "Vab_m5.psflib").unlink()
    files, missing, _cut = ex._tune_source_files(tmp_path / rip.name, rip.name, ".minipsf",
                                                 False)
    assert _names(files) == [rip.name, "driver.psflib"] and missing == ["Vab_m5.psflib"]


def _psf(path: Path, *libs: str) -> Path:
    """A minimal PSF rip (empty program) whose [TAG] names ``libs``."""
    tag = "".join(f"_lib{'' if i == 0 else i + 1}={n}\n" for i, n in enumerate(libs))
    path.write_bytes(b"PSF\x01" + bytes(12) + b"[TAG]" + tag.encode())
    return path


def test_source_takes_only_what_a_companion_may_be(tmp_path):
    """A PSF lib must be a PSF file and a PDX a .pdx (a tune's own bytes name
    them); ``keep`` leaves a companion out unnamed; a folder named "..x" is
    no step above the tune's folder (Source/ never climbs to the disk root)."""
    rip = _psf(tmp_path / "a.minipsf", "song.flac", "..x/ok.psflib", "drv.psflib")
    (tmp_path / "song.flac").write_bytes(b"fLaC")
    (tmp_path / "..x").mkdir()
    (tmp_path / "..x" / "ok.psflib").write_bytes(b"PSF\x01" + bytes(12))
    (tmp_path / "drv.psflib").write_bytes(b"PSF\x01" + bytes(12))
    files, missing, _cut = ex._tune_source_files(rip, rip.name, ".minipsf", False)
    # ("..x" is a folder beside the tune — its leading dots dropped in the ZIP)
    assert _names(files) == ["a.minipsf", "x/ok.psflib", "drv.psflib"], files
    assert not missing
    files, _m, _c = ex._tune_source_files(rip, rip.name, ".minipsf", False,
                                          keep=lambda f: f.name != "drv.psflib")
    assert _names(files) == ["a.minipsf", "x/ok.psflib"]
    mdx = tmp_path / "m" / "t.mdx"
    mdx.parent.mkdir()
    mdx.write_bytes(b"Title\r\n\x1asecret.txt\x00" + bytes(16))
    (mdx.parent / "secret.txt").write_text("x")
    files, missing, _c = ex._tune_source_files(mdx, "t.mdx", ".mdx", False)
    assert _names(files) == ["t.mdx"] and not missing


def test_the_source_hook_keeps_ordinary_audio_to_the_download_role(monkeypatch, tmp_path):
    """O5 at the hook: a module's sample folder reaches every account that
    may play it, but an ordinary audio file in it (a WAV) only an account
    with the download role; for a tune played from its library folder, a
    companion in a root the account doesn't see (the sample folder in the
    outer root, the account granted only the module's inner root) is left out."""
    import asyncio
    from types import SimpleNamespace
    from soniqboom.core import access
    zm = FS / "Zoundmonitor" / "Sffen" / "universe.sng"
    if not zm.is_file():
        pytest.skip("the ZoundMonitor sample is not here")
    top = tmp_path / "Zoundmonitor"
    (top / "Sffen").mkdir(parents=True)
    (top / "Samples").mkdir()
    mod = top / "Sffen" / "universe.sng"
    shutil.copy(zm, mod)
    for n in ("bass", "loop.wav"):
        (top / "Samples" / n).write_bytes(n.encode() * 10)

    def run(may_download, acc=None):
        exp = ex._Export("u", "source", "t", None, 0, None, 100)
        exp.work = tmp_path / f"w{len(list(tmp_path.glob('w*')))}"
        exp.work.mkdir()
        exp.may_download = may_download

        async def go():
            hook = await ex._source_hook(exp, SimpleNamespace(path=str(mod)))
            await hook(mod, ".sng", True)
        with access.bound(acc):
            asyncio.run(go())
        return sorted(n for n, _p in exp.sources)
    assert run(True) == ["Source/Samples/bass", "Source/Samples/loop.wav",
                         "Source/Sffen/universe.sng"]
    assert run(False) == ["Source/Samples/bass", "Source/Sffen/universe.sng"]
    root, inner = str(top), str(top / "Sffen")
    store = SimpleNamespace(_scan_dirs={root: {"path_hash": access.path_hash(root)},
                                        inner: {"path_hash": access.path_hash(inner)}},
                            _tracks={})
    monkeypatch.setattr(access, "_store", lambda s=None: store)
    assert run(True, access.LibraryAccess([access.path_hash(inner)], [])) == [
        "Source/universe.sng"]                       # (Samples/: the outer root's)
    assert run(True, access.LibraryAccess([access.path_hash(root)], [])) == [
        "Source/Samples/bass", "Source/Samples/loop.wav", "Source/Sffen/universe.sng"]


def test_path_visible_follows_the_innermost_root(monkeypatch, tmp_path):
    """An account granted only an inner root doesn't see a companion in the
    outer root around it (a sample folder above the tune), nor one outside
    every root; it sees one in its root.  (A root nested in a granted root is
    granted with it — ``access``.)  With no allowlist everything shows."""
    from types import SimpleNamespace
    from soniqboom.core import access
    outer, inner = str(tmp_path / "music"), str(tmp_path / "music" / "private")
    store = SimpleNamespace(_scan_dirs={outer: {"path_hash": access.path_hash(outer)},
                                        inner: {"path_hash": access.path_hash(inner)}},
                            _tracks={})
    monkeypatch.setattr(access, "_store", lambda s=None: store)
    acc = access.LibraryAccess([access.path_hash(inner)], [])
    assert ex._path_visible(outer + "/Samples/bass")            # (no allowlist bound)
    with access.bound(acc):
        assert ex._path_visible(inner + "/Game/x.psflib")
        assert not ex._path_visible(outer + "/Samples/bass")
        assert not ex._path_visible(str(tmp_path / "elsewhere" / "x"))
    with access.bound(access.LibraryAccess([access.path_hash(outer)], [])):
        assert ex._path_visible(inner + "/Game/x.psflib")


def test_source_of_an_mdx_song_and_a_sidplayer_song(tmp_path):
    mdx = TD / "mdx" / "mirai.mdx"
    mus = FS / "Stereo Sidplayer" / "Andrew Hackard" / "jaws.mus"
    if not mdx.is_file() or not mus.is_file():
        pytest.skip("the MDX / Sidplayer samples are not here")
    shutil.copy(mdx, tmp_path / "mirai.mdx")
    shutil.copy(TD / "mdx" / "mirai.pdx", tmp_path / "MIRAI.PDX")          # (any case)
    shutil.copy(TD / "mdx" / "GLOTECNO.PDX", tmp_path / "GLOTECNO.PDX")    # (another song's)
    files, missing, _c = ex._tune_source_files(tmp_path / "mirai.mdx", "mirai.mdx", ".mdx",
                                               False)
    assert _names(files) == ["mirai.mdx", "MIRAI.PDX"] and not missing
    shutil.copy(mus, tmp_path / "jaws.mus")
    shutil.copy(mus.with_suffix(".str"), tmp_path / "jaws.str")
    files, _m, _c = ex._tune_source_files(tmp_path / "jaws.mus", "jaws.mus", ".mus", False)
    assert _names(files) == ["jaws.mus", "jaws.str"]


# ── "Audio and source (ZIP)" ────────────────────────────────────────────────

def test_options_say_who_may_save_the_source_and_the_cap(app):
    """O5: every account that may play a rendered tune may save its source —
    a read-only one too; an ordinary file is neither saved this way nor
    downloaded raw by a read-only account (the download role, unchanged)."""
    assert app.as_(None).get("/api/exports/options").status_code == 401
    ro = app.as_("ro1").get("/api/exports/options").json()
    adm = app.as_("adm").get("/api/exports/options").json()
    from soniqboom.api import stream as _stream
    assert ro == {"source": True, "source_for": ex.SOURCE_FOR, "tunes_max": 50, "logic": True,
                  "gm": _stream.midirender_smf_ok()}
    assert adm["source"] is True and adm["tunes_max"] == ex._TUNES_MAX == 50
    assert app.as_(None).post("/api/tracks/trkMOD00001/export",
                              params={"kind": "source"}).status_code == 401
    r = app.as_("ro1").post("/api/tracks/trkMP300001/export", params={"kind": "source"})
    assert r.status_code == 422, r.text                    # (an MP3: not a rendered tune)
    r = app.as_("ro1").get("/rest/download.view", params={"id": "trkMP300001", "f": "json"})
    err = r.json()["subsonic-response"]
    assert err["status"] == "failed" and err["error"]["code"] == 50, err


@needs_openmpt
def test_a_read_only_account_saves_a_tunes_source(app):
    st = _done(app, app.as_("ro1").post("/api/tracks/trkMOD00001/export",
                                         params={"kind": "source", "width": 100}))
    assert st["source"] is True and st["source_files"] == 1
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    src = [n for n in zf.namelist() if "/Source/" in n]
    assert src == ["Test - Action Platform/Source/actionplatform.mod"], zf.namelist()
    assert _md5(zf.read(src[0])) == _md5(MOD.read_bytes())


@needs_uade
def test_audio_and_source_of_a_tfmx_module(app):
    tid = app.add(id="trkTFMX00001", path=str(TFMX), format="TFMX", title="acieed1",
                  artist="")
    c = app.as_("adm")
    before = _leftovers()
    audio = _file(app, _done(app, c.post(f"/api/tracks/{tid}/export",
                                         params={"kind": "audio", "width": 100})))
    st = _done(app, c.post(f"/api/tracks/{tid}/export", params={"kind": "source", "width": 100}))
    assert st["filename"] == "acieed1.zip" and st["source"] is True
    assert st["source_files"] == 2 and "source_missing" not in st
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    assert zf.testzip() is None
    assert zf.namelist() == ["acieed1/acieed1.flac", "acieed1/About these files.txt",
                             "acieed1/Source/mdat.acieed1", "acieed1/Source/smpl.acieed1"]
    assert zf.read("acieed1/acieed1.flac") == audio                    # (Save audio's file)
    assert _md5(zf.read("acieed1/Source/mdat.acieed1")) == _md5(TFMX.read_bytes())
    assert _md5(zf.read("acieed1/Source/smpl.acieed1")) == _md5(TFMX_SMP.read_bytes())
    about = _about(zf, "acieed1")
    flat = " ".join(about.split())
    assert "Engine: uade123" in flat, about
    assert f"mdat.acieed1 ({TFMX.stat().st_size:,} bytes)" in about
    assert f"smpl.acieed1 ({TFMX_SMP.stat().st_size:,} bytes)" in about
    assert "byte for byte" in flat and "Stereo width: 100 %" in flat
    for e in list(ex._EXPORTS):
        assert c.delete(f"/api/exports/{e}").status_code == 200
    assert _leftovers() == before


@needs_uade
def test_audio_and_source_names_a_companion_it_could_not_read(app, monkeypatch):
    """A companion that can't be read is left out and named; none readable:
    no Source/ at all — never a failed export."""
    d = app.data / "tfmx"
    d.mkdir()
    shutil.copy(TFMX, d / "mdat.acieed1")
    shutil.copy(TFMX_SMP, d / "smpl.acieed1")
    tid = app.add(id="trkTFMX00002", path=str(d / "mdat.acieed1"), format="TFMX",
                  title="acieed1", artist="X")
    real = shutil.copyfile

    def flaky(a, b, *k, **kw):
        if Path(a).name.startswith("smpl"):
            raise PermissionError("no")
        return real(a, b, *k, **kw)
    monkeypatch.setattr(ex.shutil, "copyfile", flaky)
    c = app.as_("adm")
    st = _done(app, c.post(f"/api/tracks/{tid}/export", params={"kind": "source"}))
    assert st["source"] is True and st["source_files"] == 1 and st["source_missing"] == 1
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    assert [n.split("/", 1)[1] for n in zf.namelist()] == [
        "X - acieed1.flac", "About these files.txt", "Source/mdat.acieed1"]
    assert "couldn't be read when this ZIP was made: smpl.acieed1." in " ".join(
        _about(zf, "X - acieed1").split())

    monkeypatch.setattr(ex.shutil, "copyfile",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    st = _done(app, c.post(f"/api/tracks/{tid}/export", params={"kind": "source"}))
    assert st["source"] is False and st["source_files"] == 0 and st["source_missing"] == 2
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    assert [n.split("/", 1)[1] for n in zf.namelist()] == ["X - acieed1.flac",
                                                           "About these files.txt"]
    assert "The source couldn't be read, so it isn't included" in " ".join(
        _about(zf, "X - acieed1").split())


# ── several tunes in one ZIP ────────────────────────────────────────────────

def _tunes(app, who, rows, width=100):
    return app.as_(who).post("/api/exports", json={"tunes": rows, "width": width})


@needs_openmpt
@needs_sid
def test_several_tunes_in_one_zip_each_its_save_audio(app):
    c = app.as_("ro1")
    before = _leftovers()
    singles = {}
    for tid in ("trkMOD00001", "trkSID00001"):
        singles[tid] = _file(app, _done(app, c.post(f"/api/tracks/{tid}/export",
                                                    params={"kind": "audio", "width": 100})))
    rows = [{"id": "trkMOD00001"}, {"id": "trkMP300001"}, {"id": "nosuchtrack"},
            {"id": "trkSID00001"}, {"id": "trkMOD00001"}]           # (named twice: once)
    r = _tunes(app, "ro1", rows)
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["kind"] == "tunes" and j["files_total"] == 2 and j["skipped"] == 1, j
    st = _done(app, r)
    assert st["saved"] == 2 and st["skipped"] == 1 and st["files_done"] == 2
    assert st["filename"] == "2 tunes.zip" and st["current_title"] == ""
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    assert zf.testzip() is None
    assert zf.namelist() == ["2 tunes/About these files.txt",
                             "2 tunes/01 Test - Action Platform.flac",
                             "2 tunes/02 SX-64 Demo.flac"]
    assert zf.read("2 tunes/01 Test - Action Platform.flac") == singles["trkMOD00001"]
    assert zf.read("2 tunes/02 SX-64 Demo.flac") == singles["trkSID00001"]
    about = _about(zf, "2 tunes")
    flat = " ".join(about.split())
    assert "Tunes: 2, one FLAC file each" in flat and "Stereo width: 100 %" in flat
    assert "01 Test - Action Platform.flac" in about and "02 SX-64 Demo.flac" in about
    assert "Engine: openmpt123" in flat and "Engine: sidplayfp" in flat, about
    assert "SID chip:" in flat
    assert "Left out -------- A song — not a tune the server renders (an ordinary audio file)" in flat, about
    assert "nosuchtrack" not in about
    for e in list(ex._EXPORTS):
        assert c.delete(f"/api/exports/{e}").status_code == 200
    assert _leftovers() == before


def test_several_tunes_refusals(app, monkeypatch):
    # nothing to save
    r = _tunes(app, "ro1", [{"id": "trkMP300001"}])
    assert r.status_code == 422
    assert r.json()["detail"] == ("None of these tunes could be saved: they aren’t tunes the server renders "
                                  "(ordinary audio files).")
    assert _tunes(app, "ro1", [{"id": "nosuch"}]).json()["detail"] == "Select tunes to save."
    assert _tunes(app, "ro1", []).status_code == 422
    assert app.as_("ro1").post("/api/exports", json={"x": 1}).status_code == 422
    assert _tunes(app, "ro1", [{"id": "trkMOD00001"}], width=999).status_code == 422
    assert app.as_(None).post("/api/exports", json={"tunes": [{"id": "trkMOD00001"}]}
                              ).status_code == 401
    # the row limit and the cap (50 savable tunes)
    r = _tunes(app, "ro1", [{"id": "trkMP300001"}] * 2001)
    assert r.status_code == 422 and r.json()["detail"] == "Select fewer tracks."
    for i in range(51):
        app.add(id=f"trkCAP{i:05d}", path=str(MOD), format="ProTracker", title=f"T{i}",
                artist="A")
    rows = [{"id": f"trkCAP{i:05d}"} for i in range(51)] + [{"id": "trkMP300001"}]
    r = _tunes(app, "ro1", rows)
    assert r.status_code == 422 and r.json()["detail"] == (
        "Select at most 50 tunes to save at once — 51 of the selected tracks can be saved.")
    assert not ex._EXPORTS

    async def slow(exp):                    # (jobs that stay under way)
        exp.state = "rendering"
        import asyncio
        await asyncio.sleep(60)
    monkeypatch.setattr(ex, "_run_tunes", slow)
    r = _tunes(app, "ro1", rows[:50])
    assert r.status_code == 202, r.text
    assert r.json()["filename"] == "A - 50 tunes.zip"
    assert _tunes(app, "ro1", rows[:2]).status_code == 202
    r = _tunes(app, "ro1", rows[:2])                       # (two under way: one job each)
    assert r.status_code == 429
    eid = next(iter(ex._EXPORTS))
    assert app.as_("ro2").get(f"/api/exports/{eid}").status_code == 404
    assert app.as_("ro1").delete(f"/api/exports/{eid}").status_code == 200
    assert app.as_("ro1").get(f"/api/exports/{eid}").status_code == 404


@needs_openmpt
def test_several_tunes_cancelled_leave_nothing(app):
    it = write_it_samples(app.data / "long.it", samples=4, patterns=24)
    tid = app.add(id="trkLONGIT001", path=str(it), format="Impulse Tracker", title="Long",
                  artist="Z")
    before = _leftovers()
    r = _tunes(app, "ro1", [{"id": tid}, {"id": "trkMOD00001"}])
    assert r.status_code == 202
    eid = r.json()["id"]
    assert app.as_("ro1").delete(f"/api/exports/{eid}").status_code == 200
    assert app.as_("ro1").get(f"/api/exports/{eid}/file").status_code == 404
    assert _leftovers() == before


@needs_openmpt
def test_several_tunes_stop_at_the_size_limit_and_ship_what_is_made(app, monkeypatch):
    c = app.as_("ro1")
    one = _done(app, c.post("/api/tracks/trkMOD00001/export", params={"kind": "audio"}))
    app.add(id="trkMOD00002", path=str(MOD), format="ProTracker", title="Again",
            artist="Test")
    # (room for the first tune's estimate only)
    exp = ex._EXPORTS[one["id"]]
    monkeypatch.setattr(ex, "_MAX_BYTES", exp.estimate + 1)
    r = _tunes(app, "ro1", [{"id": "trkMOD00001"}, {"id": "trkMOD00002"}])
    st = _done(app, r)
    assert st["saved"] == 1 and st["skipped"] == 1
    zf = zipfile.ZipFile(io.BytesIO(_file(app, st)))
    assert zf.namelist() == ["Test - 1 tune/About these files.txt",
                             "Test - 1 tune/01 Test - Action Platform.flac"]
    assert "Again — the ZIP reached its size limit" in " ".join(
        _about(zf, "Test - 1 tune").split())


def test_the_zip_name_follows_album_then_artist():
    from types import SimpleNamespace as T
    a = T(album="Alb", album_artist="", artist="Art")
    b = T(album="Alb", album_artist="", artist="Art")
    assert ex._tunes_name([a, b]) == "Art - Alb"
    assert ex._tunes_name([a, T(album="Alb", album_artist="", artist="Other")]) == "2 tunes"
    assert ex._tunes_name([T(album="X", album_artist="VA", artist="P"),
                           T(album="X", album_artist="VA", artist="Q")]) == "VA - X"
    assert ex._tunes_name([a, T(album="B", album_artist="", artist="Art")]) == "Art - 2 tunes"
    assert ex._tunes_name([T(album="", album_artist="", artist="?")]) == "1 tune"
    assert ex._none_saved(["offline", "offline"]) == (
        "None of these tunes could be saved: their shares are offline.")
    assert ex._none_saved(["offline", "failed"]) == "None of these tunes could be saved."


# ── one instrument, and the instruments list ────────────────────────────────

@needs_openmpt
def test_one_instrument_alone_is_its_stem_in_the_instrument_zip(app):
    c = app.as_("ro1")
    assert c.get("/api/stream/trkMOD00001").status_code == 200
    info = c.get("/api/tracks/trkMOD00001/voices").json()
    lst = info["instrument_list"]
    assert len(lst) == info["instruments"] > 1
    assert all(set(x) == {"n", "nn", "name"} for x in lst) and [x["n"] for x in lst] == sorted(
        x["n"] for x in lst)
    # (the number as the instrument ZIP names its file: padded to the highest)
    assert all(x["nn"] == f"{x['n']:02d}" for x in lst)
    zf = zipfile.ZipFile(io.BytesIO(_file(app, _done(app, c.post(
        "/api/tracks/trkMOD00001/export", params={"kind": "instruments", "width": 100})))))
    folder = "Test - Action Platform - instrument stems"
    pick = lst[1]
    label = f"{pick['nn']} {pick['name']}"
    member = f"{folder}/{label}.flac"
    assert member in zf.namelist()
    st = _done(app, c.post("/api/tracks/trkMOD00001/export",
                           params={"kind": "instrument", "instrument": pick["n"], "width": 100}))
    assert st["filename"] == f"Test - Action Platform - {label}.flac" and st["instrument"] == pick["n"]
    assert _file(app, st) == zf.read(member)
    # an instrument the patterns never play
    used = {x["n"] for x in lst}
    unused = next(n for n in range(1, 32) if n not in used)
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "instrument",
                                                          "instrument": unused})
    st = app.wait(r.json()["id"])
    assert st["state"] == "error" and st["error"].endswith("is never heard in this tune."), st
    assert st["error"].startswith(f"“{unused:02d} ")
    assert c.post("/api/tracks/trkMOD00001/export",
                  params={"kind": "instrument"}).status_code == 422
    assert c.post("/api/tracks/trkSID00001/export",
                  params={"kind": "instrument", "instrument": 1}).status_code in (409, 422)


# ── the stems cache ─────────────────────────────────────────────────────────

def _stem_entries() -> "set[str]":
    return {k for k, e in cc._meta.items() if e.get("format_type") == "stem"}


@needs_openmpt
def test_a_cached_stem_is_the_fresh_render_byte_for_byte(app, monkeypatch):
    """Cold then warm on two different tunes: the warm FLAC is the cold one's
    bytes and no stem renders again, and the kept stems stay at the cache's
    eviction end (behind the renders that were played) both after the store
    and after a hit; a render option that changes the stems misses the cache."""
    renders = []
    real = ex._STEMS["tracker"]

    async def counted(exp, track, ref, v, out, report):
        renders.append((exp.track_id, v))
        return await real(exp, track, ref, v, out, report)
    monkeypatch.setitem(ex._STEMS, "tracker", counted)
    a = app.add(id="trkCACHEA001", path=str(write_it_samples(app.data / "a.it", samples=4)),
                format="Impulse Tracker", title="A", artist="T")
    b = app.add(id="trkCACHEB001", path=str(MOD), format="ProTracker", title="B",
                artist="T")
    c = app.as_("ro1")

    def stem(tid, v, width=100):
        return _file(app, _done(app, c.post(f"/api/tracks/{tid}/export",
                                            params={"kind": "stem", "voice": v,
                                                    "width": width})))
    for tid in (a, b):
        assert c.get(f"/api/stream/{tid}").status_code == 200
        assert c.get(f"/api/tracks/{tid}/voices").json()["voices"]
    n0 = len(_stem_entries())

    def stems_first() -> bool:
        # every kept stem sits on the eviction side of the played renders
        order = list(cc._lru)
        played = [order.index(k) for k in order
                  if cc.key_matches(k, a) or cc.key_matches(k, b)]
        return bool(played) and all(order.index(k) < min(played) for k in _stem_entries())
    cold_a = stem(a, 1)
    cold_b = stem(b, 2)
    assert renders == [(a, 1), (b, 2)] and len(_stem_entries()) == n0 + 2
    assert stems_first()                                   # (stored cold, not read back warm)
    warm_a = stem(a, 1)
    warm_b = stem(b, 2)
    assert renders == [(a, 1), (b, 2)]                     # (no render: found)
    assert warm_a == cold_a and warm_b == cold_b and cold_a != cold_b
    assert stems_first()                                   # (a hit leaves it there)
    # the width is the FLAC's, not the stem's: found, encoded narrower
    narrow = stem(b, 2, width=0)
    assert renders == [(a, 1), (b, 2)] and narrow != cold_b
    # a stem the ZIP made is found by the single stem (and the other way)
    zf = zipfile.ZipFile(io.BytesIO(_file(app, _done(app, c.post(
        f"/api/tracks/{b}/export", params={"kind": "stems", "width": 100})))))
    assert len(renders) == 2 + 3                            # (channels 1, 3, 4 rendered)
    assert zf.read([n for n in zf.namelist() if "/03 " in n][0]) == cold_b
    # a changed stem revision misses
    monkeypatch.setattr(ex, "STEM_REV", ex.STEM_REV + 1)
    stem(a, 1)
    assert renders[-1] == (a, 1) and len(renders) == 6
    # a changed render option: another reference render, another stem
    monkeypatch.setattr(settings, "amiga_resampler", "a500" if settings.amiga_resampler
                        != "a500" else "off")
    assert c.get(f"/api/stream/{b}").status_code == 200
    assert c.get(f"/api/tracks/{b}/voices").json()["voices"]
    stem(b, 2)
    assert renders[-1] == (b, 2) and len(renders) == 7


@needs_sid
def test_a_sid_stem_is_cached_and_found_the_same(app, monkeypatch):
    renders = []
    real = ex._STEMS["sid"]

    async def counted(exp, track, ref, v, out, report):
        renders.append(v)
        return await real(exp, track, ref, v, out, report)
    monkeypatch.setitem(ex._STEMS, "sid", counted)
    c = app.as_("ro1")
    assert c.get("/api/stream/trkSID00001").status_code == 200
    info = c.get("/api/tracks/trkSID00001/voices").json()
    if not info.get("mute"):
        pytest.skip("SID voice mixing is not available here")

    def stem(v):
        return _file(app, _done(app, c.post("/api/tracks/trkSID00001/export",
                                            params={"kind": "stem", "voice": v, "width": 100})))
    cold = stem(0)
    warm = stem(0)
    assert renders == [0] and warm == cold
    assert stem(2) != cold and renders == [0, 2]


def test_stem_keys_are_no_render_of_the_tune():
    """A stem's cache entry never makes the tune look rendered (``render_state``)."""
    key = "trkX__stem__abc"
    assert not cc.key_matches(key, "trkX") and not cc.key_matches(key, "trkX", 0)
    assert cc.key_matches("trkX__sub0__r3", "trkX", 0)
    assert "stem" in cc.FORMAT_TYPES and "stem" in cc._SILENCE_EXEMPT

