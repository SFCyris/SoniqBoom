# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saving an online collection's tune that isn't on this server yet
(``api/export_audio.start_export`` / ``_tune_kind``): the export fetches it
as a play does — in a play's fetch window, under the download limit — and
the files it writes still name the online file (collection, its path there,
its address: ``core/tune_provenance``).  The "online" collection is the
Modland of tests/test_modland_catalog.py, served by a local FTP server —
never the network."""
from __future__ import annotations

import functools
import io
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_export_audio import MOD, XM, app  # noqa: E402,F401 — app is a fixture
import test_modland_catalog  # noqa: E402
from test_modland_catalog import ROOT, SERVED, _tid, env  # noqa: E402,F401 — env is a fixture

from soniqboom.api import export_audio as ex  # noqa: E402
from soniqboom.core import catalogue, tune_provenance  # noqa: E402
from soniqboom.core import modland_catalog as mc  # noqa: E402
from soniqboom.core import store as store_mod  # noqa: E402

needs_openmpt = pytest.mark.skipif(not shutil.which("openmpt123") or not shutil.which("ffmpeg"),
                                   reason="no openmpt123 / ffmpeg")

TINY = "Protracker/Test Artist/tiny song.mod"
OTHER = "Protracker/Test Artist/other song.mod"
NAMELESS = "Protracker/- unknown/nameless.mod"


@pytest.fixture(autouse=True)
def audible(monkeypatch):
    """The fake Modland serves real modules for the three tunes (its own
    tiny one renders silence); set before ``env`` writes the files and the
    index."""
    for rel in (TINY, OTHER, NAMELESS):
        monkeypatch.setitem(test_modland_catalog.SERVED, rel, MOD.read_bytes())


def _on(app, env) -> None:
    """The Modland catalogue switched on in the export app's store (the
    ``app`` fixture's store replaces ``env``'s: ``env`` is set up first)."""
    store_mod._store.set_config(mc.CONFIG_SCOPE, "standard")
    app.c.portal.call(functools.partial(mc.enable, local_zip=env["zip"]))
    for t in list(mc._tasks):              # (the refresh loop sleeps a day)
        if "refresh-loop" in (t.get_name() or ""):
            app.c.portal.call(_cancel, t)
    assert store_mod._store.get_track(_tid(TINY)), "the catalogue wasn't built"
    assert not catalogue.is_cached(f"{ROOT}:/{TINY}")


async def _cancel(t):
    t.cancel()


def _retrs(env) -> "list[str]":
    return [p for p, _off in env["srv"].retrs]


def _start(app, tid: str, **params):
    return app.as_("ro1").post(f"/api/tracks/{tid}/export", params=params)


def _zip(app, st) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(app.c.get(f"/api/exports/{st['id']}/file").content))


def _about(zf: zipfile.ZipFile) -> str:
    (name,) = [n for n in zf.namelist() if n.endswith("/About these files.txt")]
    return zf.read(name)[3:].decode("utf-8")


@needs_openmpt
@pytest.mark.parametrize("kind,rel", [("audio", TINY), ("source", OTHER), ("logic", NAMELESS)])
def test_an_unfetched_online_tune_is_fetched_and_its_files_name_the_online_file(env, app, kind, rel):
    _on(app, env)
    tid = _tid(rel)
    before = len(_retrs(env))
    r = _start(app, tid, kind=kind)
    assert r.status_code == 202, r.text                   # (no "Play this tune first.")
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    # the file — and only it (a module has no companions) — fetched from the collection
    assert _retrs(env)[before:] == [f"/pub/modules/{rel}"]
    assert catalogue.is_cached(f"{ROOT}:/{rel}")
    if kind == "audio":
        blob = app.c.get(f"/api/exports/{st['id']}/file").content
        assert blob[:4] == b"fLaC" and len(blob) > 1000
        return
    zf = _zip(app, st)
    src = [n for n in zf.namelist() if "/Source/" in n]
    assert [zf.read(n) for n in src] == [SERVED[rel]], src        # (the fetched file, byte for byte)
    about = " ".join(_about(zf).split())
    # the online file named: its collection, its path there and its address
    _key, want = tune_provenance._collection_source(f"{ROOT}:/{rel}")
    assert want["collection"] == "Modland" and want["url"].startswith("http")
    # (every About file names it: ``export_audio._origin_rows`` for the audio and stems ZIPs,
    # ``export_daw.about_text`` for the Logic one)
    assert f"Source: {want['collection']}, {want['path']}" in about, about
    assert want["url"] in about


@needs_openmpt
def test_at_the_download_limit_an_unfetched_online_tune_is_refused_and_nothing_fetched(env, app,
                                                                                     monkeypatch):
    _on(app, env)
    monkeypatch.setattr(catalogue, "permit_play", lambda path: False)
    before = len(_retrs(env))
    for kind in ("audio", "source", "logic"):
        r = _start(app, _tid(TINY), kind=kind)
        assert r.status_code == 429 and r.json()["detail"] == ex._FETCH_LIMIT, (kind, r.text)
    assert len(_retrs(env)) == before and not ex._EXPORTS
    assert not catalogue.is_cached(f"{ROOT}:/{TINY}")


@needs_openmpt
def test_a_cached_online_tune_needs_no_fetch_window(env, app, monkeypatch):
    _on(app, env)
    st = app.wait(_start(app, _tid(TINY)).json()["id"], limit=300)
    assert st["state"] == "done" and catalogue.is_cached(f"{ROOT}:/{TINY}")
    asked: list = []
    real = catalogue.permit_play
    monkeypatch.setattr(catalogue, "permit_play", lambda p: asked.append(p) or real(p))
    before = len(_retrs(env))
    st = app.wait(_start(app, _tid(TINY)).json()["id"], limit=300)
    assert st["state"] == "done" and asked == [] and len(_retrs(env)) == before


@needs_openmpt
def test_several_tunes_with_an_unfetched_online_one(env, app, monkeypatch):
    _on(app, env)
    c = app.as_("ro1")
    st = app.wait(_start(app, _tid(TINY)).json()["id"], limit=300)     # (TINY now cached)
    assert st["state"] == "done"
    before = len(_retrs(env))
    r = c.post("/api/exports", json={"tunes": [{"id": _tid(TINY)}, {"id": _tid(OTHER)}]})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    zf = _zip(app, st)
    assert len([n for n in zf.namelist() if n.endswith(".flac")]) == 2      # (both saved)
    assert _retrs(env)[before:] == [f"/pub/modules/{OTHER}"]
    # at the download limit: the unfetched one left out, saying why
    monkeypatch.setattr(catalogue, "permit_play", lambda path: False)
    before = len(_retrs(env))
    r = c.post("/api/exports", json={"tunes": [{"id": _tid(TINY)}, {"id": _tid(NAMELESS)}]})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    zf = _zip(app, st)
    assert len([n for n in zf.namelist() if n.endswith(".flac")]) == 1
    about = " ".join(_about(zf).split())
    assert ("— not on this server yet, and too many tunes are being fetched from online "
            "collections right now") in about, about
    assert len(_retrs(env)) == before
    # … and all of them so: refused, with the one reason
    r = c.post("/api/exports", json={"tunes": [{"id": _tid(NAMELESS)}]})
    assert r.status_code == 422 and r.json()["detail"] == (
        "None of these tunes could be saved: they aren’t on this server yet, and too many tunes "
        "are being fetched from online collections right now."), r.text
