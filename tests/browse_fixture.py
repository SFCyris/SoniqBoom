# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A small deterministic mixed library for the browse-list tests
(``test_browse_scope`` / ``test_browse_order`` / ``test_genres_web``): own
files (a local folder and an FTP share) and two online collections (HVSC,
Modland), letters-first names, tag / derived genres, a duplicate group —
fixed ids and paths, so bodies can be compared with a golden recorded from
the code before the scope / order change."""
from __future__ import annotations

from collections import OrderedDict

import pytest

from soniqboom.core.data import path_hash

PW = "Password123!x"
ROOT = "/sbtest/music"
SHARE = "ftp://share.invalid/music"
HVSC = "https://hvsc.invalid/C64Music"
ML = "ftp://ftp.modland.invalid/pub/modules"
BASE = 1_700_000_000


def _t(tid: str, root: str, rel: str, i: int, **kw) -> dict:
    path = f"{root}:/{rel}" if "://" in root else f"{root}/{rel}"
    d = path.rsplit("/", 1)[0]
    t = {"id": tid, "path": path, "title": f"Song {tid}", "artist": "", "album": "",
         "album_artist": "", "genre": [], "year": 1990 + i % 7, "duration": 100.0 + i,
         "format": "MP3", "added_at": BASE + i * 1000, "mtime": 1.7e9, "file_size": 1000,
         "scan_root_hash": path_hash(root), "dir_hash": path_hash(d)}
    t.update(kw)
    return t


def make_rows() -> list[dict]:
    rows: list[dict] = []
    add = rows.append
    # own files: albums with letters-first names
    for i in range(4):
        add(_t(f"fr{i}", ROOT, f"Albums/Fresh/{i}.mp3", 100 + i, album="Fresh",
               artist="Band A", album_artist="Band A", genre=["Pop"]))
    for i in range(3):
        add(_t(f"ol{i}", ROOT, f"Albums/Older/{i}.mp3", 10 + i, album="Older",
               artist="Band B", genre=["Rock", "Pop"]))
    for i in range(2):
        add(_t(f"an{i}", ROOT, f"Albums/Ang/{i}.mp3", 50 + i, album="Ångström Hits",
               artist="Ångström", album_artist="Ångström", genre=["jazz"]))
    add(_t("cy0", ROOT, "Loose/cyke.mp3", 60, album="!cyke", artist="!cyke", genre=["#Siden"]))
    add(_t("dl0", ROOT, "Loose/dollar.mp3", 61, album="$4753", artist="$4753", genre=["Rock"]))
    add(_t("jp0", ROOT, "Loose/jp.mp3", 62, album="日本", artist="日本", genre=["J-Pop"]))
    add(_t("yr0", ROOT, "Loose/1999.mp3", 63, album="1999", artist="Prince", genre=["Funk"]))
    add(_t("ab0", ROOT, "Loose/abba.mp3", 64, album="Gold", artist="abba", genre=["Pop"]))
    add(_t("zd0", ROOT, "Loose/zed.mp3", 65, album="Zed", artist="Zed", genre=["Pop"]))
    add(_t("un0", ROOT, "Loose/untagged.mp3", 66))
    # a duplicate group: the primary is own, a hidden copy beside it
    add(_t("dp0", ROOT, "Dups/a.mp3", 70, album="Dupes", artist="Band A", genre=["Pop"],
           duplicate_group_id="g1", is_duplicate_primary=True))
    add(_t("dp1", ROOT, "Dups/b.mp3", 71, album="Dupes", artist="Band A", genre=["Pop"],
           duplicate_group_id="g1", is_duplicate_primary=False))
    # own retro tunes: derived genres (category, platform, a game name)
    for i in range(3):
        add(_t(f"os{i}", ROOT, f"C64/Hubbard/t{i}.sid", 80 + i, artist="Rob Hubbard",
               format="SID", genre=["SID"], game="Commando",
               genre_derived=["Game", "SID", "Commando"]))
    # an FTP share: own music too
    for i in range(3):
        add(_t(f"sh{i}", SHARE, f"s/{i}.mp3", 120 + i, album="Fresh", artist="Share Artist",
               genre=["Pop"]))
    # HVSC: scene tunes with group / party names as derived genres
    for i in range(5):
        add(_t(f"hv{i}", HVSC, f"MUSICIANS/G/Galway_Martin/h{i}.sid", 200 + i,
               artist="Martin Galway", format="SID", genre=[], duration=0.0,
               scene_group="Fairlight", scene_party="Hushparty 1995",
               genre_derived=["Scene", "SID", "Fairlight", "Hushparty 1995"]))
    add(_t("hv9", HVSC, "GAMES/A/Arkanoid.sid", 209, artist="Martin Galway", format="SID",
           album="Older", game="Arkanoid", genre_derived=["Game", "SID", "Arkanoid"]))
    # Modland: tracker modules, one album name shared with own music
    for i in range(4):
        add(_t(f"ml{i}", ML, f"Protracker/Jester/j{i}.mod", 300 + i, artist="Jester",
               format="ProTracker", album="Gold" if i == 0 else "", genre=["Tracker"],
               genre_derived=["Amiga", "Sanity"] if i else None))
    return rows


class Env:
    pass


@pytest.fixture
def benv(tmp_path, tmp_data_dir, monkeypatch):
    import anyio.from_thread
    from fastapi.testclient import TestClient

    from soniqboom.api import fstree, library, subsonic
    from soniqboom.core import access, availability, catalogue, catalogue_view
    from soniqboom.core import shuffle_order, users, view_scope
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore

    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    for name in ("_TRACKS_META_CACHE", "_SCAN_ROOT_FULL_CACHE", "_STORE_RECURSIVE_CACHE",
                 "_DEDUP_MEMO", "_DIRECT_MEMO", "_BYID_MEMO"):
        if hasattr(fstree, name):
            monkeypatch.setattr(fstree, name, {})
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    monkeypatch.setattr(subsonic, "_MUSIC_FOLDERS", {"sig": None, "rows": [], "by_id": {}})
    monkeypatch.setattr(catalogue_view, "_VIEWS", {})
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    if hasattr(view_scope, "_x_memo"):
        monkeypatch.setattr(view_scope, "_x_memo", OrderedDict())
    availability.reset_for_tests()
    shuffle_order.clear()
    access._instances.clear()
    catalogue.register_root(HVSC, key="hvsc", label="HVSC")
    catalogue.register_root(ML, key="modland", label="Modland")
    from soniqboom.core import filesource

    class _Up:
        def is_offline(self):
            return False

        def __getattr__(self, name):
            if name.startswith("__"):
                raise AttributeError(name)
            raise OSError(f"{name}: not here")
    for r in (SHARE, HVSC, ML):
        monkeypatch.setitem(filesource._active_sources, r, _Up())
    for r in (ROOT, SHARE, HVSC, ML):
        s.upsert_scan_dir(r)
    rows = make_rows()
    for r in rows:
        s.upsert_track(dict(r))

    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    accts = {}
    for name, role in (("adm", "admin"), ("lis", "edit"), ("res", "edit")):
        accts[name] = us.create(name, PW, role)
    us.set_library_access(accts["res"].id, {"roots": [path_hash(ROOT)]})
    tokens = {n: us.issue_session(u.id)[0] for n, u in accts.items()}

    import soniqboom.main as main
    with anyio.from_thread.start_blocking_portal() as portal:
        c = TestClient(main.app, base_url="http://testserver")
        E = Env()
        E.c, E.store, E.users, E.accts, E.tokens, E.rows, E.portal = c, s, us, accts, tokens, rows, portal

        def get(who, url, **params):
            c.cookies.clear()
            c.cookies.set("sb_session", tokens[who])
            headers = params.pop("headers", None) or {}
            return c.get(url, params=params, headers=headers)
        E.get = get

        def js(who, url, **params):
            r = get(who, url, **params)
            assert r.status_code == 200, (url, r.status_code, r.text[:300])
            return r.json()
        E.js = js
        yield E
    availability.reset_for_tests()
    access._instances.clear()
