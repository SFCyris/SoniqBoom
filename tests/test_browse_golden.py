# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the scoped / letters-first web lists must NOT change: the store's
browse aggregates (every mode the web and the Subsonic / DLNA layers call
them in), the Subsonic ``getGenres`` / ``getArtists`` / ``getAlbumList2`` /
``getIndexes`` bodies, the DLNA Albums / Artists / Genres containers — each
equal to a golden recorded from the code before UX8 P3 on the ``browse_fixture``
library (``tests/data/browse_golden.json``; ``SB_RECORD_GOLDEN=1`` records
it again).  The paramless ``GET /api/library/genres`` is the recorded list
less the names ``names=0`` leaves out (the default since UX8 QA L4)."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import types
from pathlib import Path

from browse_fixture import ML, benv  # noqa: F401 — benv: a fixture

GOLDEN = Path(__file__).parent / "data" / "browse_golden.json"


def _h(obj) -> str:
    if isinstance(obj, (bytes, bytearray)):
        b = bytes(obj)
    else:
        b = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(b).hexdigest()


def _store_aggregates(s) -> dict:
    from soniqboom.core import availability
    out = {}
    hidden = frozenset(r["id"] for r in s._tracks.values() if r["path"].startswith(ML))
    for name, ex in (("none", None), ("ex", hidden)):
        for prim in (False, True):
            kw = {"primary_only": prim, "exclude": ex}
            sfx = f"{name}:{int(prim)}"
            out[f"artists:{sfx}"] = s.aggregate_artists(**kw)
            out[f"album_artists:{sfx}"] = s.aggregate_album_artists(**kw)
            out[f"albums:{sfx}"] = s.aggregate_albums(**kw)
            out[f"albums_a:{sfx}"] = s.aggregate_albums(artist="Band A", **kw)
            out[f"albums_aa:{sfx}"] = s.aggregate_albums(album_artist="Band A", **kw)
            out[f"genres:{sfx}"] = s.aggregate_genres(**kw)
            out[f"years:{sfx}"] = s.aggregate_years(**kw)
            out[f"scene_group:{sfx}"] = s.aggregate_scene_group(**kw)
            for f in ("composer", "game", "platform", "party"):
                out[f"facet_{f}:{sfx}"] = s.aggregate_facet(f, **kw)
            for f in ("artist", "album_artist", "album", "genre"):
                out[f"untagged_{f}:{sfx}"] = s.untagged_count(f, **kw)
            out[f"visible:{sfx}"] = s.visible_track_count(**kw)
    availability.reset_for_tests()
    return out


def _subsonic(benv, monkeypatch, tmp_path) -> dict:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from soniqboom.api import subsonic
    from soniqboom.core import subsonic_state
    subsonic_state.reset_state(tmp_path / "subsonic_state.json")
    monkeypatch.setattr(subsonic, "_CACHE_DEBOUNCE_SEC", 0.0)
    monkeypatch.setattr(subsonic, "__version__", "2.5.2")      # (the version the golden was recorded at)
    user = types.SimpleNamespace(id=benv.accts["adm"].id, username="adm", role="admin",
                                 enabled=True, library_access=None)
    monkeypatch.setattr(subsonic, "_require_user", lambda *a, **k: user)
    monkeypatch.setattr(subsonic, "_require_user_no_cookie", lambda *a, **k: user)
    app = FastAPI()
    app.include_router(subsonic.router)
    c = TestClient(app)
    out = {}
    calls = {"getGenres": {}, "getArtists": {}, "getIndexes": {},
             "getAlbumList2:alpha": {"type": "alphabeticalByName", "size": 500},
             "getAlbumList2:newest": {"type": "newest", "size": 500},
             "getAlbumList2:genre": {"type": "byGenre", "genre": "Pop", "size": 500}}
    for name, params in calls.items():
        r = c.get(f"/rest/{name.split(':')[0]}", params={"f": "json", **params})
        assert r.status_code == 200, r.text
        body = r.json()["subsonic-response"]
        assert body["status"] == "ok", body
        out[f"subsonic:{name}"] = body
    subsonic_state.reset_state()
    return out


def _dlna(benv) -> dict:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from soniqboom.api import dlna_upnp
    app = FastAPI()
    app.include_router(dlna_upnp.router)
    c = TestClient(app, client=("192.168.1.20", 40000))
    out = {}
    for obj in ("music/albums", "music/artists", "music/genres"):
        env = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
               '<s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
               f'<ObjectID>{html.escape(obj)}</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>'
               '<Filter>*</Filter><StartingIndex>0</StartingIndex>'
               '<RequestedCount>0</RequestedCount><SortCriteria></SortCriteria>'
               '</u:Browse></s:Body></s:Envelope>')
        r = c.post("/dlna/cds/control", content=env,
                   headers={"Content-Type": 'text/xml; charset="utf-8"',
                            "SOAPAction": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'})
        assert r.status_code == 200, r.text
        res = re.search(r"<Result>(.*?)</Result>", r.text, re.S).group(1)
        # (the links carry signed, time-limited tokens: titles and ids only)
        res = re.sub(r"https?://[^<\"]*", "URL", html.unescape(res))
        out[f"dlna:{obj}"] = res
    return out


def _web_genres(benv) -> dict:
    """The paramless ``/api/library/genres`` was recorded as the whole list;
    since the owner's "real genres by default" (UX8 QA L4) it is the old
    shape and order with the rows of ``names=0``.  Checked against the
    golden: the recorded list, less the names ``names=0`` leaves out, in
    its order — and ``names=1`` holds every recorded row."""
    r = benv.get("adm", "/api/library/genres")
    assert r.status_code == 200
    bare = r.json()
    assert isinstance(bare, list)
    want = json.loads(GOLDEN.read_text())["samples"]["web:genres"]
    key = lambda x: (x.get("label") or x["genre"], x["count"])          # noqa: E731
    real = {key(x) for x in benv.js("adm", "/api/library/genres", names="0")["genres"]}
    full = sorted(map(key, benv.js("adm", "/api/library/genres", names="1")["genres"]))
    assert full == sorted(map(key, want))
    assert [key(x) for x in bare] == [key(x) for x in want if key(x) in real]
    assert len(bare) < len(want)                       # (the fixture has derived names)
    r2 = benv.get("adm", "/api/library/genres", headers={"If-None-Match": r.headers["etag"]})
    assert r2.status_code == 304
    return {}


def _canon(got: dict, store) -> dict:
    """What varies between runs out of the bodies: an album row's
    representative (``next(iter(set))``: the set's order follows the string
    hash seed — kept only after checking it is one of the album's tracks) and
    ``getIndexes``' ``lastModified`` (the time)."""
    out = {}
    for k, v in got.items():
        if k.startswith("albums") and isinstance(v, list):
            rows = []
            for r in v:
                r = dict(r)
                tid = r.pop("track_id", None)
                if tid is not None:
                    t = store._tracks[tid]
                    assert (t.get("album") or "").strip().lower() == r["album"].lower(), (k, r)
                    r["track_id"] = "<member>"
                rows.append(r)
            v = rows
        elif k == "subsonic:getIndexes":
            v = json.loads(json.dumps(v))
            v.get("indexes", {}).pop("lastModified", None)
        out[k] = v
    return out


def test_store_subsonic_dlna_and_paramless_genres_equal_the_golden(benv, monkeypatch, tmp_path):
    got = {}
    got.update(_web_genres(benv))
    got.update(_store_aggregates(benv.store))
    got.update(_subsonic(benv, monkeypatch, tmp_path))
    got.update(_dlna(benv))
    got = _canon(got, benv.store)
    hashed = {k: _h(v) for k, v in sorted(got.items())}
    if os.environ.get("SB_DUMP"):
        Path(os.environ["SB_DUMP"]).write_text(json.dumps(got, sort_keys=True, ensure_ascii=False, indent=1))
    if os.environ.get("SB_RECORD_GOLDEN") == "1":
        old = json.loads(GOLDEN.read_text())
        samples = {k: got[k] for k in ("genres:none:0", "artists:ex:1")}
        samples["web:genres"] = old["samples"]["web:genres"]      # (the recorded list stays)
        hashed.update({k: v for k, v in old["hashes"].items() if k.startswith("web:genres")})
        GOLDEN.write_text(json.dumps({"hashes": hashed, "samples": samples},
                                     indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    want = {k: v for k, v in json.loads(GOLDEN.read_text())["hashes"].items()
            if not k.startswith("web:genres")}          # (checked in _web_genres)
    diff = sorted(k for k in set(want) | set(hashed) if want.get(k) != hashed.get(k))
    assert not diff, " ".join(diff)
