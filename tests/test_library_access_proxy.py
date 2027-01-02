# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library access (core/access.py) for an account a trusted reverse proxy's
user header signs in (api/sso.py): the request gate binds its access on the
very first header request — no cookie yet — and every surface the header
reaches follows it (lists, counts, one track, stream, search, the library
WebSocket).  An account the proxy creates sees everything.  In-process
(TestClient), no server."""
from __future__ import annotations

import hashlib
import json
import struct
import uuid
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from soniqboom.core import access, sso
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

PW = "Admin-pass-123!"
PROXY = "10.9.0.2"
BASE = "http://127.0.0.1:8471"


def ph(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


@pytest.fixture
def env(tmp_path, tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    from soniqboom.api import library
    from soniqboom.api import sso as sso_api
    from soniqboom.core import availability, catalogue_view
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore
    from soniqboom.models.track import Track
    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    monkeypatch.setattr(catalogue_view, "_VIEWS", {})
    availability.reset_for_tests()
    access._instances.clear()
    ids: dict[str, list[str]] = {"A": [], "B": []}
    roots = {k: str(tmp_path / k) for k in ids}
    for k, root in roots.items():
        s.upsert_scan_dir(root)
        for i in range(3):
            p = Path(root) / "d" / f"t{i}.wav"
            p.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(struct.pack("<h", 0) * 800)
            tid = str(uuid.uuid5(uuid.NAMESPACE_URL, str(p)))
            row = Track(id=tid, path=str(p), title=f"{k}song {i}", artist="X", album="Y",
                        duration=10.0 + i, format="WAV", added_at=1000 + i, mtime=1.7e9,
                        file_size=1000, dir_hash=ph(root + "/d"),
                        scan_root_hash=ph(root)).model_dump()
            row.pop("embedding", None)
            s.upsert_track(row)
            ids[k].append(tid)
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    st.create("admin", PW, "admin")
    bob = st.create("bob", PW, "readonly")
    st.set_library_access(bob.id, {"roots": [ph(roots["A"])]})
    conf = {"proxy": {"enabled": True, "trusted": [PROXY], "user_header": "Remote-User",
                      "groups_header": "Remote-Groups", "auto_create": True}}
    monkeypatch.setattr(sso, "_read_conf", lambda: json.loads(json.dumps(conf)))
    monkeypatch.setattr(sso, "PEER_IS_TCP", True)
    sso.invalidate()
    sso_api._recent.clear()

    class E:
        pass
    E.store, E.users, E.bob, E.ids = s, st, bob, ids
    E.client = staticmethod(lambda: TestClient(app, base_url=BASE, client=(PROXY, 40000)))
    yield E
    sso.invalidate()
    availability.reset_for_tests()
    access._instances.clear()


def test_a_restricted_proxy_account_sees_only_its_folders(env):
    h = {"Remote-User": "bob"}
    c = env.client()
    r = c.get("/api/tracks", params={"limit": 100}, headers=h)
    assert r.status_code == 200
    assert {t["id"] for t in r.json()} == set(env.ids["A"])
    assert c.get("/api/tracks/count", headers=h).json()["count"] == 3
    assert c.get(f"/api/tracks/{env.ids['B'][0]}", headers=h).status_code == 404
    assert c.get(f"/api/stream/{env.ids['B'][0]}", headers=h).status_code == 404
    assert c.get(f"/api/stream/{env.ids['A'][0]}", headers=h).status_code in (200, 206)
    # the very first header request of a fresh client (no session cookie yet)
    r = env.client().get("/api/search", params={"q": "Bsong"}, headers=h)
    assert r.status_code == 200 and "Bsong" not in r.text, r.text[:300]
    r = env.client().get("/api/search", params={"q": "Asong"}, headers=h)
    assert "Asong" in r.text
    with env.client().websocket_connect("/api/library/ws", headers=h) as ws:
        first = ws.receive_json()
        assert first.get("event") == "scan_progress" and "lib_gen" in first


def test_an_account_the_proxy_creates_sees_everything(env):
    h = {"Remote-User": "carol"}
    r = env.client().get("/api/tracks", params={"limit": 100}, headers=h)
    assert r.status_code == 200
    assert {t["id"] for t in r.json()} == set(env.ids["A"]) | set(env.ids["B"])
    carol = env.users.get_by_username("carol")
    assert carol is not None and carol.library_access is None and access.for_user(carol) is None
