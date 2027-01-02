# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Public share links (api/shares.py, core/shares.py) and the Subsonic share
endpoints, against the real app (its middleware: the session gate, the
framing headers, gzip) with a hand-built library of WAV files.

Security first: sharing off → every share route 404s; a token reaches only
its own items (index tampering, path traversal, injected query parameters,
a visitor's own cookie); no path, library id or account name leaves; an
expired link answers 410, a revoked one 404 at once (a body being sent
stops too); a read-only account can't share; limits answer 429; only the
embed may be framed.
"""
from __future__ import annotations

import base64
import json
import re
import struct
import time
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from soniqboom.api import shares as shares_api
from soniqboom.core import shares as shares_core
from soniqboom.core import store as store_mod
from soniqboom.core.data import path_hash
from soniqboom.core.store import TrackStore

PW = "Share-test-pass-1!"


def _wav(path: Path, seconds: float, freq: int) -> Path:
    rate = 8000
    n = int(rate * seconds)
    import math
    frames = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate)))
                      for i in range(n))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


class Env:
    pass


@pytest.fixture()
def env(tmp_data_dir, monkeypatch, tmp_path):
    from soniqboom.core import users as core_users
    import soniqboom.main as main
    old = core_users._instance
    us = core_users.init_user_store(tmp_data_dir)
    e = Env()
    e.us = us
    e.admin = us.create(username="adminuser", password=PW, role="admin")
    e.editor = us.create(username="editoruser", password=PW, role="edit")
    e.reader = us.create(username="readeruser", password=PW, role="readonly")
    st = TrackStore()
    st._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", st)
    music = tmp_path / "secretmusicdir"
    music.mkdir()
    e.dir = str(music)
    e.a_path = _wav(music / "alpha-file.wav", 1.0, 440)
    e.b_path = _wav(music / "bravo-file.wav", 1.0, 880)
    for tid, p, title in (("trkAAAA1111", e.a_path, "Alpha <Song>"),
                          ("trkBBBB2222", e.b_path, "Bravo Hidden")):
        st.upsert_track({"id": tid, "path": str(p), "title": title, "artist": "Art Ist",
                         "album": "Albm", "composer": "Comp", "year": 1989, "duration": 1.0,
                         "format": "WAV", "genre": ["Chip"], "added_at": 1,
                         "dir_hash": path_hash(str(music)), "scan_root_hash": path_hash(str(music))})
    # A multi-tune file (never streamed here: its data only).
    st.upsert_track({"id": "trkSIDS3333", "path": str(music / "tunes.sid"), "title": "Tunes",
                     "artist": "Rob", "duration": 120.0, "format": "SID", "subsongs": 3,
                     "start_subsong": 1, "hvsc_lengths": [10.0, 20.0, 30.0], "added_at": 1,
                     "dir_hash": path_hash(str(music)), "scan_root_hash": path_hash(str(music))})
    e.store = st
    e.on = True
    monkeypatch.setattr(shares_core, "sharing_enabled", lambda: e.on)
    shares_api._requests.reset()
    shares_api._pages.reset()
    e.client = TestClient(main.app, base_url="http://testserver")
    e.anon = TestClient(main.app, base_url="http://testserver")

    def session(user):
        tok, _exp = us.issue_session(user.id)
        c = TestClient(main.app, base_url="http://testserver")
        c.cookies.set("sb_session", tok)
        return c
    e.session = session
    e.as_admin = session(e.admin)
    e.as_editor = session(e.editor)
    e.as_reader = session(e.reader)
    yield e
    core_users._instance = old


def _make(e, client=None, **body):
    body.setdefault("items", ["trkAAAA1111"])
    r = (client or e.as_editor).post("/api/shares", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    tok = j["url"].rsplit("/s/", 1)[1]
    return j, tok


def _public_routes(tok):
    return [f"/s/{tok}", f"/s/{tok}/embed", f"/s/{tok}/data", f"/s/{tok}/stream/0",
            f"/s/{tok}/cover/0", f"/s/{tok}/download/0", f"/s/{tok}/oembed"]


# ── Off by default ─────────────────────────────────────────────────────────

def test_sharing_is_off_by_default_in_the_conf():
    from soniqboom.config import _CONF_DEFAULTS, SERVICE_NAMES
    assert "sharing" in SERVICE_NAMES
    assert _CONF_DEFAULTS["services"]["sharing"] is False


def test_sharing_off_every_share_route_404(env):
    j, tok = _make(env, allow_download=True)
    for path in _public_routes(tok):
        assert env.anon.get(path).status_code in (200, 204), path      # (204: no cover)
    env.on = False
    for path in _public_routes(tok) + [f"/s/{tok}/stream/0?tune=0", "/s/", "/s/x"]:
        r = env.anon.get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert "<html" not in r.text[:200].lower() or "404" in r.text
    # Making and changing links needs sharing on; listing and revoking don't
    # (a leaked link is ended without switching sharing on first).
    assert env.as_editor.post("/api/shares", json={"items": ["trkAAAA1111"]}).status_code == 404
    assert env.as_editor.patch(f"/api/shares/{j['id']}", json={"description": "x"}).status_code == 404
    lst = env.as_editor.get("/api/shares").json()
    assert lst["sharing"] is False and [x["id"] for x in lst["shares"]] == [j["id"]]
    assert env.as_admin.get("/api/shares?all=1").status_code == 200
    assert env.as_editor.delete(f"/api/shares/{j['id']}").status_code == 200
    env.on = True
    assert env.anon.get(f"/s/{tok}/data").status_code == 404      # stays revoked
    assert env.anon.get("/api/ui-config").json()["sharing"] in (False, True)  # (real conf: off)


def test_the_real_switch_applies_at_once(env, monkeypatch):
    from soniqboom.config import is_service_enabled, set_service_enabled
    monkeypatch.undo()          # (the fixture's stand-in) — read the conf itself
    was = is_service_enabled("sharing")
    try:
        set_service_enabled("sharing", True)
        assert shares_core.sharing_enabled() is True
        assert env.anon.get("/api/ui-config").json()["sharing"] is True
        set_service_enabled("sharing", False)
        assert shares_core.sharing_enabled() is False
        assert env.anon.get("/api/ui-config").json()["sharing"] is False
    finally:
        set_service_enabled("sharing", was)


# ── Tokens ─────────────────────────────────────────────────────────────────

def test_token_entropy_and_format(env):
    toks = {shares_core.new_token() for _ in range(500)}
    assert len(toks) == 500
    for t in toks:
        assert shares_core.TOKEN_RE.fullmatch(t)
        raw = base64.urlsafe_b64decode(t + "=")
        assert len(raw) * 8 >= 256
    j, tok = _make(env)
    assert shares_core.TOKEN_RE.fullmatch(tok)
    assert j["id"] != tok and tok not in j["id"]
    # (a malformed token never reaches the store)
    for bad in ("short", tok[:-1], tok + "A", tok[:-1] + "!", "..%2f..%2fapi"):
        assert env.anon.get(f"/s/{bad}/data").status_code == 404


# ── Expiry and revocation ──────────────────────────────────────────────────

def test_expired_is_410_revoked_is_404_at_once(env):
    j, tok = _make(env, expires_in=3600)
    assert env.anon.get(f"/s/{tok}/data").status_code == 200
    shares_core.get_share_store().update(j["id"], expires=time.time() - 1)
    for path in _public_routes(tok):
        assert env.anon.get(path).status_code == 410, path
    shares_core.get_share_store().update(j["id"], expires=None)
    assert env.anon.get(f"/s/{tok}/data").status_code == 200
    assert env.as_editor.delete(f"/api/shares/{j['id']}").status_code == 200
    for path in _public_routes(tok):
        assert env.anon.get(path).status_code == 404, path


def test_expires_in_zero_is_never(env):
    j, tok = _make(env, expires_in=0)
    assert j["expires"] is None
    j2, _ = _make(env)
    assert abs(j2["expires"] - (time.time() + 30 * 86400)) < 60


def test_revoke_stops_a_body_being_sent(env, monkeypatch):
    import asyncio
    from starlette.responses import StreamingResponse
    j, tok = _make(env)
    monkeypatch.setattr(shares_api, "LIVE_CHECK_S", 0.0)
    sent = []

    async def gen():
        for i in range(5):
            if i == 2:
                shares_core.get_share_store().delete(j["id"])
            yield b"x" * 10

    body = shares_api._PublicBody(StreamingResponse(gen(), media_type="audio/wav"), tok)

    async def run():
        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)
        await body({"type": "http", "method": "GET", "headers": []}, receive, send)
    asyncio.run(run())
    chunks = [m for m in sent if m["type"] == "http.response.body" and m.get("body")]
    assert 1 <= len(chunks) <= 2                     # stopped right after the revoke


# ── A token reaches its own items only ─────────────────────────────────────

def test_stream_serves_the_shared_file(env):
    _j, tok = _make(env)
    r = env.anon.get(f"/s/{tok}/stream/0")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/")
    assert r.content == env.a_path.read_bytes()
    r = env.anon.get(f"/s/{tok}/stream/0", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100
    assert r.headers["content-range"].startswith("bytes 0-99/")
    assert r.headers.get("cache-control") == "private, no-transform"


def test_a_token_for_a_cannot_reach_b(env):
    _j, tok = _make(env, allow_download=True)
    b = env.b_path.read_bytes()
    a = env.a_path.read_bytes()
    bad = [f"/s/{tok}/stream/1", f"/s/{tok}/stream/-1", f"/s/{tok}/stream/99999999999",
           f"/s/{tok}/cover/1", f"/s/{tok}/download/1", f"/s/{tok}/stream/trkBBBB2222",
           f"/s/{tok}/stream/0/../1", f"/s/{tok}/stream/%2e%2e%2f1",
           f"/s/{tok}/stream/0?tune=1", f"/s/{tok}/stream/0?tune=5"]
    for path in bad:
        r = env.anon.get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert r.content != b
    # Injected parameters the inner stream route would read are not passed on.
    for q in ("path=" + str(env.b_path), "subsong=1", "u=adminuser&p=" + PW,
              "format=raw", "track_id=trkBBBB2222", "pg=abcdefgh12"):
        r = env.anon.get(f"/s/{tok}/stream/0?{q}")
        assert r.status_code == 200, q
        assert r.content == a, q
    # A signed-in visitor's own cookie doesn't widen the link either.
    r = env.as_admin.get(f"/s/{tok}/stream/0?path={env.b_path}")
    assert r.content == a
    # The share token is no credential anywhere else.
    for path in (f"/api/stream/trkBBBB2222?token={tok}", f"/api/stream/trkAAAA1111?s={tok}",
                 f"/api/tracks/trkAAAA1111", f"/api/art/trkAAAA1111"):
        r = env.anon.get(path, headers={"Authorization": f"Bearer {tok}"},
                         cookies={"sb_session": tok})
        assert r.status_code == 401, path


def test_every_api_route_still_needs_a_session(env):
    """The share router added no anonymous /api route: every GET route under
    /api (but the public allowlist) answers 401 without a session."""
    import soniqboom.main as main
    from fastapi.routing import APIRoute

    from fastapi.routing import _IncludedRouter

    def walk(routes, prefix=""):
        for r in routes:
            if isinstance(r, _IncludedRouter):
                yield from walk(r.original_router.routes,
                                prefix + (r.include_context.prefix or ""))
            elif isinstance(r, APIRoute):
                yield prefix + r.path, r
    seen = 0
    for path, r in walk(main.app.routes):
        if not path.startswith("/api/") or "GET" not in r.methods:
            continue
        if path in main._PUBLIC_API_PATHS:
            continue
        url = re.sub(r"\{[^}:]+(:path)?\}", "trkAAAA1111", path)
        resp = env.anon.get(url)
        assert resp.status_code == 401, (path, resp.status_code)
        seen += 1
    assert seen > 50


def test_fixed_tune_share_and_tune_list(env):
    _j, tok = _make(env, items=["trkSIDS3333"])
    d = env.anon.get(f"/s/{tok}/data").json()
    it = d["items"][0]
    assert [t["n"] for t in it["tunes"]] == [1, 2, 3]
    # start song 2 (0-based 1): tune 2 is wire 0, tune 1 is wire 1
    assert [t["wire"] for t in it["tunes"]] == [1, 0, 2]
    assert [t["duration"] for t in it["tunes"]] == [10.0, 20.0, 30.0]
    assert env.anon.get(f"/s/{tok}/stream/0?tune=3").status_code == 404
    _j2, tok2 = _make(env, items=[{"id": "trkSIDS3333", "subsong": 2}])
    d2 = env.anon.get(f"/s/{tok2}/data").json()["items"][0]
    assert d2["tune"] == 3 and d2["tunes"] == [] and d2["title"] == "Tunes (Tune 3/3)"
    assert d2["duration"] == 30.0
    assert env.anon.get(f"/s/{tok2}/stream/0?tune=0").status_code == 404
    assert env.anon.get(f"/s/{tok2}/stream/0?tune=1").status_code == 404
    r = env.as_editor.post("/api/shares", json={"items": [{"id": "trkSIDS3333", "subsong": 7}]})
    assert r.status_code == 400


def test_playlist_share_is_a_snapshot(env):
    st = env.store
    pl = {"id": "plX", "name": "My <Mix>", "track_ids": ["trkAAAA1111"],
          "owner_user_id": env.editor.id}
    st._playlists["plX"] = pl
    st.playlist_readable = lambda p, uid: uid == env.editor.id        # noqa: E731
    j, tok = _make(env, items=[], playlist_id="plX")
    assert j["kind"] == "playlist"
    pl["track_ids"].append("trkBBBB2222")                              # added later
    d = env.anon.get(f"/s/{tok}/data").json()
    assert d["title"] == "My <Mix>" and len(d["items"]) == 1
    assert env.anon.get(f"/s/{tok}/stream/1").status_code == 404
    # someone else's playlist: not found
    r = env.as_admin.post("/api/shares", json={"playlist_id": "plX"})
    assert r.status_code == 404


# ── What leaves ────────────────────────────────────────────────────────────

def test_no_path_library_id_or_account_name_in_public_responses(env):
    _j, tok = _make(env, items=["trkAAAA1111", "trkSIDS3333"], allow_download=True,
                    description="for you")
    secrets_ = ["trkAAAA1111", "trkSIDS3333", "trkBBBB2222", "secretmusicdir", "alpha-file",
                env.dir, "editoruser", env.editor.id, "/Users/", "/private/", "tunes.sid"]
    got = []
    for path in (f"/s/{tok}", f"/s/{tok}/embed", f"/s/{tok}/data", f"/s/{tok}/oembed",
                 f"/s/{tok}/cover/0", f"/s/{tok}/cover/0?size=lg&fallback=placeholder",
                 f"/s/{tok}/stream/0", f"/s/{tok}/download/0", f"/s/{tok}/stream/1",
                 f"/s/{tok}/stream/9", f"/s/{tok}/cover/1"):
        r = env.anon.get(path)
        hdrs = "\n".join(f"{k}: {v}" for k, v in r.headers.items())
        body = r.content.decode("utf-8", "replace") if not r.headers.get(
            "content-type", "").startswith("audio") else ""
        got.append((path, r.status_code, hdrs + "\n" + body))
    for path, _st, text in got:
        for s in secrets_:
            assert s not in text, (path, s)
    d = env.anon.get(f"/s/{tok}/data").json()
    assert d["shared_by"] is None
    allowed = {"i", "available", "title", "artist", "album", "composer", "year", "duration",
               "format", "ext", "genre", "tune", "tunes", "download"}
    for it in d["items"]:
        assert set(it) == allowed
    # The download names the file by its title, not its file name.
    r = env.anon.get(f"/s/{tok}/download/0")
    assert "Alpha" in r.headers["content-disposition"]
    # show_owner: the display name / user name, only then
    _j2, tok2 = _make(env, show_owner=True)
    assert env.anon.get(f"/s/{tok2}/data").json()["shared_by"] == "editoruser"


def test_download_only_when_allowed(env):
    _j, tok = _make(env)
    assert env.anon.get(f"/s/{tok}/download/0").status_code == 404
    _j, tok = _make(env, allow_download=True)
    r = env.anon.get(f"/s/{tok}/download/0")
    assert r.status_code == 200 and r.content == env.a_path.read_bytes()
    assert r.headers["content-disposition"].startswith("attachment;")


def test_page_escapes_and_has_link_preview_tags(env):
    _j, tok = _make(env, description='"><script>alert(1)</script>')
    r = env.anon.get(f"/s/{tok}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    t = r.text
    assert "<script>alert" not in t and "Alpha &lt;Song&gt;" in t
    assert 'property="og:title" content="Alpha &lt;Song&gt;"' in t
    assert f'property="og:image" content="http://testserver/s/{tok}/cover/0?size=lg' in t
    assert 'type="application/json+oembed"' in t
    assert re.search(r'<script type="module" src="/assets/js/share/share_page\.js\?v=[0-9a-f]{12}"', t)
    assert "noindex" in r.headers.get("x-robots-tag", "")
    o = env.anon.get(f"/s/{tok}/oembed").json()
    assert o["type"] == "rich" and f"/s/{tok}/embed" in o["html"] and "<iframe" in o["html"]


def test_visits_are_counted_and_listed(env):
    j, tok = _make(env)
    env.anon.get(f"/s/{tok}")
    env.anon.get(f"/s/{tok}/embed")
    env.anon.get(f"/s/{tok}/data")              # (not a visit)
    mine = env.as_editor.get("/api/shares").json()["shares"]
    row = next(s for s in mine if s["id"] == j["id"])
    assert row["visits"] == 2 and row["last_visited"]


# ── Roles ──────────────────────────────────────────────────────────────────

def test_roles(env):
    r = env.as_reader.post("/api/shares", json={"items": ["trkAAAA1111"]})
    assert r.status_code == 403
    assert env.as_reader.get("/api/shares").json()["can_create"] is False
    j_ed, tok_ed = _make(env, env.as_editor)
    j_ad, tok_ad = _make(env, env.as_admin)
    # the editor can't see / change / revoke the admin's share
    assert j_ad["id"] not in [s["id"] for s in env.as_editor.get("/api/shares").json()["shares"]]
    assert env.as_editor.delete(f"/api/shares/{j_ad['id']}").status_code == 404
    assert env.as_editor.patch(f"/api/shares/{j_ad['id']}", json={"description": "x"}).status_code == 404
    assert env.as_editor.get("/api/shares?all=1").status_code == 403
    allv = env.as_admin.get("/api/shares?all=1").json()["shares"]
    assert {s["owner"] for s in allv} >= {"editoruser", "adminuser"}
    # anonymous: the management API is behind the session gate
    assert env.anon.get("/api/shares").status_code == 401
    assert env.anon.post("/api/shares", json={"items": ["trkAAAA1111"]}).status_code in (401, 403)
    # A cross-origin page can't make one with the editor's cookie (CSRF).
    r = env.as_editor.post("/api/shares", json={"items": ["trkAAAA1111"]},
                           headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    # disabling the owner pauses the links ("paused (account disabled)" in
    # the lists); enabling brings them back
    env.us.update(env.editor.id, enabled=False)
    assert env.anon.get(f"/s/{tok_ed}/data").status_code == 404
    allv = {x["id"]: x for x in env.as_admin.get("/api/shares?all=1").json()["shares"]}
    assert allv[j_ed["id"]]["paused"] == "account disabled" and allv[j_ad["id"]]["paused"] is None
    env.us.update(env.editor.id, enabled=True)
    assert env.anon.get(f"/s/{tok_ed}/data").status_code == 200
    # the admin can revoke anyone's
    assert env.as_admin.delete(f"/api/shares/{j_ed['id']}").status_code == 200
    assert env.anon.get(f"/s/{tok_ed}/data").status_code == 404


def test_update_share(env):
    j, tok = _make(env)
    r = env.as_editor.patch(f"/api/shares/{j['id']}",
                            json={"description": "new", "expires_in": 0, "allow_download": True})
    assert r.status_code == 200
    out = r.json()
    assert out["description"] == "new" and out["expires"] is None and out["allow_download"]
    assert env.anon.get(f"/s/{tok}/download/0").status_code == 200


# ── Persistence ────────────────────────────────────────────────────────────

def test_persistence_across_reload_and_user_deletion(env, tmp_data_dir):
    j, tok = _make(env, description="keep me")
    env.anon.get(f"/s/{tok}")
    shares_core.get_share_store().flush()
    f = tmp_data_dir / shares_core.FILE_NAME
    assert f.is_file() and (f.stat().st_mode & 0o777) == 0o600
    again = shares_core.ShareStore(tmp_data_dir)
    rec = again.by_token(tok)
    assert rec and rec["description"] == "keep me" and rec["visits"] == 1
    # an unreadable file is kept aside, not overwritten
    bad = tmp_data_dir / "x"
    bad.mkdir()
    (bad / shares_core.FILE_NAME).write_text("{nope")
    s2 = shares_core.ShareStore(bad)
    assert s2.list_all() == [] and any(p.name.startswith("shares.json.unreadable")
                                       for p in bad.iterdir())
    # deleting the user deletes their shares (memory and file)
    r = env.as_admin.delete(f"/api/users/{env.editor.id}")
    assert r.status_code == 200, r.text
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert shares_core.ShareStore(tmp_data_dir).by_token(tok) is None


# ── Limits ─────────────────────────────────────────────────────────────────

def test_rate_limits(env, monkeypatch):
    _j, tok = _make(env)
    monkeypatch.setattr(shares_api, "_pages", shares_api._Window(3))
    for _ in range(3):
        assert env.anon.get(f"/s/{tok}").status_code == 200
    r = env.anon.get(f"/s/{tok}")
    assert r.status_code == 429 and r.headers.get("retry-after")
    monkeypatch.setattr(shares_api, "_requests", shares_api._Window(5))
    codes = [env.anon.get(f"/s/{tok}/data").status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429, 429]
    monkeypatch.setattr(shares_api, "_requests", shares_api._Window(1000))
    # bodies open at once, per client
    b = shares_api._bodies
    key = "testclient"
    took = [b.take(key) for _ in range(shares_api.STREAMS_PER_CLIENT)]
    try:
        assert all(took)
        r = env.anon.get(f"/s/{tok}/stream/0")
        assert r.status_code == 429 and r.headers.get("retry-after")
    finally:
        for _ in took:
            b.give(key)
    assert env.anon.get(f"/s/{tok}/stream/0").status_code == 200
    assert b.open() == 0                       # every body gave its slot back


# ── Framing ────────────────────────────────────────────────────────────────

def test_only_the_embed_may_be_framed(env):
    _j, tok = _make(env)
    emb = env.anon.get(f"/s/{tok}/embed")
    assert emb.status_code == 200
    assert "x-frame-options" not in emb.headers
    assert "frame-ancestors *" in emb.headers["content-security-policy"]
    gone = env.anon.get(f"/s/{'A' * 43}/embed")
    assert gone.status_code == 404 and "x-frame-options" not in gone.headers
    for path in (f"/s/{tok}", f"/s/{tok}/data", "/api/health", "/"):
        r = env.anon.get(path)
        assert r.headers.get("x-frame-options") == "SAMEORIGIN", path
        assert "frame-ancestors 'self'" in r.headers.get("content-security-policy", ""), path
    assert "frame-ancestors *" not in env.anon.get(f"/s/{tok}").headers["content-security-policy"]


# ── Subsonic ───────────────────────────────────────────────────────────────

def _rest(e, method, user="editoruser", fmt="json", **params):
    params.update({"u": user, "p": PW, "v": "1.16.1", "c": "test", "f": fmt})
    return e.anon.get(f"/rest/{method}", params=params)


def test_subsonic_shares_json(env):
    from soniqboom.core.users import get_user_store
    get_user_store().check_cached_password = lambda u, p: get_user_store().get_by_username(u) \
        if p == PW else None
    ms = int((time.time() + 3600) * 1000)
    r = _rest(env, "createShare", id=["trkAAAA1111", "trkSIDS3333~2"], description="hi",
              expires=str(ms)).json()["subsonic-response"]
    assert r["status"] == "ok", r
    sh = r["shares"]["share"][0]
    assert sh["url"].startswith("http://testserver/s/") and sh["description"] == "hi"
    assert sh["username"] == "editoruser" and sh["visitCount"] == 0
    assert sh["expires"].endswith("Z") and "created" in sh
    assert [e["id"] for e in sh["entry"]] == ["trkAAAA1111", "trkSIDS3333~2"]
    tok = sh["url"].rsplit("/", 1)[1]
    assert env.anon.get(f"/s/{tok}/data").status_code == 200
    lst = _rest(env, "getShares").json()["subsonic-response"]["shares"]["share"]
    assert [x["id"] for x in lst] == [sh["id"]]
    assert _rest(env, "updateShare", id=sh["id"], description="bye", expires="0") \
        .json()["subsonic-response"]["status"] == "ok"
    lst = _rest(env, "getShares").json()["subsonic-response"]["shares"]["share"]
    # (0 asks for no expiry: a Subsonic-made link gets the 30-day cap instead)
    assert lst[0]["description"] == "bye" and lst[0]["expires"] == time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(shares_core.get_share_store().get(sh["id"])["expires"]))
    assert shares_core.get_share_store().get(sh["id"])["expires"] <= time.time() + 30 * 86400 + 5
    assert _rest(env, "deleteShare", id=sh["id"]).json()["subsonic-response"]["status"] == "ok"
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert _rest(env, "getShares").json()["subsonic-response"]["shares"]["share"] == []
    # the reader may not share; shareRole says so
    r = _rest(env, "createShare", user="readeruser", id="trkAAAA1111").json()["subsonic-response"]
    assert r["status"] == "failed" and r["error"]["code"] == 50
    u = _rest(env, "getUser", username="editoruser").json()["subsonic-response"]["user"]
    assert u["shareRole"] is True
    # sharing off: createShare refused, getShares empty, shareRole false
    env.on = False
    r = _rest(env, "createShare", id="trkAAAA1111").json()["subsonic-response"]
    assert r["status"] == "failed" and r["error"]["code"] == 0
    assert _rest(env, "getShares").json()["subsonic-response"]["shares"]["share"] == []
    u = _rest(env, "getUser", username="editoruser").json()["subsonic-response"]["user"]
    assert u["shareRole"] is False


def test_subsonic_shares_xml_and_csrf(env):
    from soniqboom.core.users import get_user_store
    get_user_store().check_cached_password = lambda u, p: get_user_store().get_by_username(u) \
        if p == PW else None
    r = _rest(env, "createShare", fmt="xml", id="trkAAAA1111")
    root = ET.fromstring(r.content)
    ns = {"s": "http://subsonic.org/restapi"}
    assert root.get("status") == "ok", r.text
    share = root.find("s:shares/s:share", ns)
    assert share is not None and share.get("url").startswith("http://testserver/s/")
    assert share.get("visitCount") == "0" and share.get("expires")
    entry = share.find("s:entry", ns)
    assert entry is not None and entry.get("id") == "trkAAAA1111"
    root = ET.fromstring(_rest(env, "getShares", fmt="xml").content)
    assert len(root.findall("s:shares/s:share", ns)) == 1
    # cookie-only mutation: refused (code 10)
    r = env.as_editor.get("/rest/createShare", params={"id": "trkAAAA1111", "f": "json"})
    assert r.json()["subsonic-response"]["error"]["code"] == 10


def test_the_inner_request_carries_nothing_of_the_visitors():
    """What the stream / art route is handed: no cookie, no credentials, no
    query of the visitor's — only the playback headers and the query the
    share route chose."""
    from starlette.requests import Request
    scope = {"type": "http", "method": "GET", "path": "/s/x/stream/0",
             "query_string": b"path=/etc/passwd&u=adminuser&p=pw&subsong=9&pg=abcdefgh12",
             "headers": [(b"cookie", b"sb_session=abc"), (b"authorization", b"Basic eDp5"),
                         (b"range", b"bytes=0-"), (b"user-agent", b"UA"),
                         (b"x-forwarded-for", b"1.2.3.4"), (b"host", b"h")],
             "client": ("127.0.0.1", 1)}
    inner = shares_api._inner_request(Request(scope), b"subsong=2")
    assert dict(inner.query_params) == {"subsong": "2"}
    assert inner.cookies == {}
    assert "authorization" not in inner.headers and "x-forwarded-for" not in inner.headers
    assert inner.headers["range"] == "bytes=0-" and inner.headers["user-agent"] == "UA"
    assert dict(shares_api._inner_request(Request(scope)).query_params) == {}



# ── Review follow-ups ──────────────────────────────────────────────────────

def test_bad_parameters_are_404_not_422_and_off_wins(env):
    """A closed / unknown link is a 404 whatever was asked; a bad parameter on
    a live link is a 404 too (never FastAPI's 422 echoing the input)."""
    _j, tok = _make(env)
    for q in ("cover/0?size=zz", "cover/0?fallback=x", "oembed?maxwidth=1",
              "stream/0?tune=" + "9" * 20, "stream/0?tune=-1", "stream/x1"):
        r = env.anon.get(f"/s/{tok}/{q}")
        assert r.status_code in (200, 404), (q, r.status_code)
        assert r.status_code != 422 and "input" not in r.text
    env.on = False
    for q in ("cover/0?size=zz", "oembed?maxwidth=1", "stream/0?tune=" + "9" * 20):
        assert env.anon.get(f"/s/{tok}/{q}").status_code == 404, q


def test_one_tune_is_never_the_whole_file(env):
    """A tune shared alone can't be downloaded as the file (which holds the
    other tunes); a playlist's bare entry of a multi-tune file shares its
    default tune only; so does a Subsonic bare id."""
    _j, tok = _make(env, items=[{"id": "trkSIDS3333", "subsong": 2}], allow_download=True)
    assert env.anon.get(f"/s/{tok}/data").json()["items"][0]["download"] is False
    assert env.anon.get(f"/s/{tok}/download/0").status_code == 404
    st = env.store
    st._playlists["plT"] = {"id": "plT", "name": "T", "track_ids": ["trkSIDS3333"],
                            "owner_user_id": env.editor.id}
    st.playlist_readable = lambda p, uid: True                          # noqa: E731
    _j, tok2 = _make(env, items=[], playlist_id="plT")
    it = env.anon.get(f"/s/{tok2}/data").json()["items"][0]
    assert it["tunes"] == [] and it["tune"] == 2                        # (wire 0 = tune 2, the start song)
    assert env.anon.get(f"/s/{tok2}/stream/0?tune=1").status_code == 404
    from soniqboom.core.users import get_user_store
    get_user_store().check_cached_password = lambda u, p: get_user_store().get_by_username(u) \
        if p == PW else None
    r = _rest(env, "createShare", id="trkSIDS3333").json()["subsonic-response"]
    rec = shares_core.get_share_store().get(r["shares"]["share"][0]["id"])
    assert rec["items"] == [{"id": "trkSIDS3333", "subsong": 0}]


def test_a_revoke_whose_write_fails_stays_revoked_and_is_written_later(env, monkeypatch, tmp_data_dir):
    j, tok = _make(env)
    store = shares_core.get_share_store()
    import soniqboom.core.shares as core
    real = core.atomic_write_bytes
    monkeypatch.setattr(core, "atomic_write_bytes",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(core, "VISIT_FLUSH_S", 3600.0)
    with pytest.raises(shares_core.ShareWriteError):       # (said so: not saved yet)
        store.delete(j["id"])
    assert env.anon.get(f"/s/{tok}/data").status_code == 404   # but dead at once
    assert store._dirty is True
    monkeypatch.setattr(core, "atomic_write_bytes", real)
    store.flush()                                          # the retry
    assert shares_core.ShareStore(tmp_data_dir).by_token(tok) is None


def test_one_bad_record_does_not_take_sharing_down(tmp_path):
    good = {"id": "A" * 16, "token": "B" * 43, "owner": "u1", "items": [{"id": "t"}]}
    bad = {**good, "id": "C" * 16, "token": "D" * 43, "visits": "lots"}
    (tmp_path / shares_core.FILE_NAME).write_text(json.dumps({"shares": [bad, good]}))
    st = shares_core.ShareStore(tmp_path)
    assert st.by_token("B" * 43) and st.by_token("D" * 43) is None


def test_a_stalled_reader_gives_its_slot_back(env, monkeypatch):
    import asyncio
    from starlette.responses import StreamingResponse
    _j, tok = _make(env)
    monkeypatch.setattr(shares_api, "STALL_S", 0.05)
    released = []

    async def gen():
        for _ in range(3):
            yield b"x" * 10

    cleaned = []

    async def cleanup():
        cleaned.append(True)
    from starlette.background import BackgroundTask
    inner = StreamingResponse(gen(), media_type="audio/wav", background=BackgroundTask(cleanup))
    body = shares_api._PublicBody(inner, tok, release=lambda: released.append(True))

    async def run():
        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.body":
                await asyncio.sleep(100)                   # the visitor stopped reading
        await asyncio.wait_for(body({"type": "http", "method": "GET", "headers": []},
                                    receive, send), timeout=5)
    asyncio.run(run())
    assert released == [True] and cleaned == [True]


def test_page_marks_in_a_title_are_not_filled_in(env):
    env.store.upsert_track({**env.store.get_track("trkAAAA1111"), "title": "x __SB_JS__ y"})
    _j, tok = _make(env)
    t = env.anon.get(f"/s/{tok}").text
    assert "x __SB_JS__ y" in t
