# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Share links, the second security review (round 3): links follow the
credential they were made with (an API key, the app password) and survive a
sign-out; a link can't be inserted for an owner who just lost the right or
through a credential a password change just ended; the links an own change
keeps never stop during it, even when the revoke write fails; a plain
playlist entry of a file whose tune count is unknown is its default tune;
Subsonic links signed in by the cookie are app links (capped) and apps change
only app links; the Host header is validated; older links are bound to the
password at load; share renders are the lowest priority and inherit a
listener's when one waits for the same render; and the denial-of-service
limits (global first, an IPv6 /48 as one network, a client's share of the
bodies, a minimum read rate).
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from soniqboom.api import shares as shares_api
from soniqboom.core import shares as shares_core
from soniqboom.core.data import path_hash

from test_share_links import PW, _make, env  # noqa: F401 — env is a fixture

ROOT = Path(__file__).resolve().parents[1]


def _cached_pw(env):
    us = env.us
    us.check_cached_password = lambda u, p: us.get_by_username(u) if p == PW else None


def _rest(e, method, client=None, **params):
    params.update({"v": "1.16.1", "c": "t", "f": "json"})
    return (client or e.anon).get(f"/rest/{method}", params=params).json()["subsonic-response"]


def _tok(r):
    return r["shares"]["share"][0]["url"].rsplit("/", 1)[1]


# ── 2. Links follow the credential; a sign-out keeps them ──────────────────

def test_revoking_the_api_key_ends_its_links(env):
    key, ent = env.us.create_api_key(env.editor.id, "leaked")
    other_key, _e2 = env.us.create_api_key(env.editor.id, "phone")
    r = _rest(env, "createShare", apiKey=key, id="trkAAAA1111")
    tok = _tok(r)
    tok2 = _tok(_rest(env, "createShare", apiKey=other_key, id="trkAAAA1111"))
    rec = shares_core.get_share_store().by_token(tok)
    assert rec["made"]["via"] == "apikey" and rec["made"]["ref"] == ent["id"]
    assert env.us.revoke_api_key(env.editor.id, ent["id"])
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert env.anon.get(f"/s/{tok2}/data").status_code == 200        # (another key's)


@pytest.mark.parametrize("change", ["", "Other-app-pass-1x"])
def test_removing_or_replacing_the_app_password_ends_its_links(env, change):
    _cached_pw(env)
    env.us.set_subsonic_password(env.editor.id, "App-pass-word-9z")
    r = _rest(env, "createShare", u="editoruser", p="App-pass-word-9z", id="trkAAAA1111")
    tok = _tok(r)
    assert shares_core.get_share_store().by_token(tok)["made"]["via"] == "app_password"
    web, web_tok = _make(env)
    env.us.set_subsonic_password(env.editor.id, change)
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert env.anon.get(f"/s/{web_tok}/data").status_code == 200


def test_signing_out_keeps_the_links(env):
    j, tok = _make(env)
    assert env.as_editor.post("/api/auth/logout").status_code == 200
    assert env.anon.get(f"/s/{tok}/data").status_code == 200


# ── 4./5. No insert for an owner who lost the right, or a dead credential ──

def test_a_create_racing_a_demotion_is_refused(env):
    store = shares_core.get_share_store()
    orig = store.create

    def racing(*a, **k):
        env.us.update(env.editor.id, role="readonly")      # lands between check and insert
        return orig(*a, **k)
    store.create = racing
    try:
        r = env.as_editor.post("/api/shares", json={"items": ["trkAAAA1111"]})
    finally:
        store.create = orig
    assert r.status_code == 403
    env.us.update(env.editor.id, role="edit")
    assert store.list_for(env.editor.id) == []


def test_a_request_signed_in_before_a_password_change_mints_nothing(env):
    other = env.session(env.editor)
    from soniqboom.api import shares as api
    orig_made = api.web_made

    def made_after_change(user, sess):
        env.us.set_password(env.editor.id, "Admin-reset-pass-1!")   # (another thread)
        return orig_made(user, sess)
    api.web_made = made_after_change
    try:
        r = other.post("/api/shares", json={"items": ["trkAAAA1111"]})
    finally:
        api.web_made = orig_made
    assert r.status_code in (401, 403)
    assert shares_core.get_share_store().list_for(env.editor.id) == []


def test_the_binding_comes_from_the_session_record(env):
    """made.pw is the session's own binding, not the account's as it is."""
    from soniqboom.core.users import _token_hash
    tokc = env.as_editor.cookies.get("sb_session")
    j, tok = _make(env)
    rec = shares_core.get_share_store().by_token(tok)
    assert rec["made"]["pw"] == env.us.session_pw(_token_hash(tokc), env.editor.id)


# ── 6./7. Kept links never stop during an own change ───────────────────────

def test_kept_links_stay_live_while_the_change_is_saved(env):
    j, tok = _make(env, env.as_editor)
    seen = {}
    real = shares_core.follow_password

    def spy(data_dir, owner, new_pw, keep_session=None):
        seen["live"] = shares_core.live(shares_core.get_share_store().by_token(tok))
        return real(data_dir, owner, new_pw, keep_session=keep_session)
    shares_core.follow_password = spy
    try:
        r = env.as_editor.post("/api/auth/change-password",
                               json={"current_password": PW, "new_password": "New-pass-word-77!"})
    finally:
        shares_core.follow_password = real
    assert r.status_code == 200 and seen["live"] is True
    assert env.anon.get(f"/s/{tok}/data").status_code == 200
    m = shares_core.get_share_store().by_token(tok)["made"]
    assert "pw_next" not in m and shares_core.bound({"made": m}, env.us.get(env.editor.id))


def test_a_failed_revoke_write_still_keeps_the_kept_links(env, monkeypatch, tmp_data_dir):
    j, tok = _make(env, env.as_editor)
    other = env.session(env.editor)
    _j2, tok2 = _make(env, other)
    import soniqboom.core.shares as m
    real = m.atomic_write_bytes
    n = {"fail": 1}

    def flaky(*a, **k):
        if n["fail"]:
            n["fail"] -= 1
            raise OSError(28, "No space left on device")
        return real(*a, **k)
    monkeypatch.setattr(m, "atomic_write_bytes", flaky)
    monkeypatch.setattr(m, "VISIT_FLUSH_S", 3600.0)
    r = env.as_editor.post("/api/auth/change-password",
                           json={"current_password": PW, "new_password": "New-pass-word-77!"})
    assert r.status_code == 200
    assert env.anon.get(f"/s/{tok}/data").status_code == 200        # kept
    assert env.anon.get(f"/s/{tok2}/data").status_code == 404       # ended
    shares_core.get_share_store().flush()                           # the retry
    disk = json.loads((tmp_data_dir / shares_core.FILE_NAME).read_text())["shares"]
    assert [d["token"] for d in disk] == [tok]


# ── 15. Older links are bound at load ──────────────────────────────────────

def test_older_links_are_bound_at_load_and_stay_dead_after_a_failed_revoke(env, tmp_data_dir,
                                                                          monkeypatch):
    rec = {"id": "L" * 16, "token": "T" * 43, "owner": env.editor.id,
           "items": [{"id": "trkAAAA1111", "subsong": None}], "created": time.time()}
    (tmp_data_dir / shares_core.FILE_NAME).write_text(json.dumps({"shares": [rec]}))
    monkeypatch.setattr(shares_core, "_instance", None)
    store = shares_core.get_share_store()
    made = store.by_token("T" * 43)["made"]
    assert made["pw"] == shares_core.password_binding(env.us.get(env.editor.id))
    disk = json.loads((tmp_data_dir / shares_core.FILE_NAME).read_text())["shares"]
    assert disk[0]["made"]["pw"] == made["pw"]                       # persisted
    # a password change whose revoke write fails, then a restart: still dead
    import soniqboom.core.shares as m
    monkeypatch.setattr(m, "atomic_write_bytes",
                        lambda *a, **k: (_ for _ in ()).throw(OSError(28, "full")))
    monkeypatch.setattr(m, "VISIT_FLUSH_S", 3600.0)
    env.us.set_password(env.editor.id, "Another-pass-word-3!")
    monkeypatch.undo()
    again = shares_core.ShareStore(tmp_data_dir)
    assert again.by_token("T" * 43) is not None                      # (the file wasn't written)
    assert not shares_core.live(again.by_token("T" * 43))            # but it doesn't play


# ── 8. A plain playlist entry is the default tune ──────────────────────────

def test_a_plain_entry_of_an_unknown_count_file_is_its_default_tune(env):
    st = env.store
    st.upsert_track({"id": "trkNSF00001", "path": env.dir + "/game.nsf", "title": "Game",
                     "artist": "X", "duration": 60.0, "format": "NSF", "added_at": 1,
                     "dir_hash": path_hash(env.dir), "scan_root_hash": path_hash(env.dir)})
    st._playlists["plN"] = {"id": "plN", "name": "PL", "owner_user_id": env.editor.id,
                            "track_ids": ["trkNSF00001", "trkAAAA1111"]}
    st.playlist_readable = lambda p, uid: True                          # noqa: E731
    j, tok = _make(env, items=[], playlist_id="plN")
    items = shares_core.get_share_store().by_token(tok)["items"]
    assert items == [{"id": "trkNSF00001", "subsong": 0}, {"id": "trkAAAA1111", "subsong": None}]
    row = dict(st.get_track("trkNSF00001"))
    row["subsongs"] = 4
    st.upsert_track(row)
    shares_api._payload_memo.clear()
    d = env.anon.get(f"/s/{tok}/data").json()
    assert d["items"][0]["tunes"] == [] and d["items"][0]["tune"] == 1


# ── 12./13. /rest is an app channel; apps change only app links ────────────

def test_a_rest_call_signed_in_by_the_cookie_is_an_app_link(env):
    r = _rest(env, "createShare", client=env.as_editor, id="trkAAAA1111", expires="0")
    # (cookie-only mutations are refused unless same-origin)
    assert r["status"] == "failed"
    r = env.as_editor.get("/rest/createShare", params={"id": "trkAAAA1111", "expires": "0",
                                                       "v": "1.16.1", "c": "x", "f": "json"},
                          headers={"Origin": "http://testserver"}).json()["subsonic-response"]
    assert r["status"] == "ok", r
    rec = shares_core.get_share_store().get(r["shares"]["share"][0]["id"])
    assert rec["made"]["via"] == "rest_session"
    assert rec["expires"] and rec["expires"] <= time.time() + 30 * 86400 + 5


def test_an_app_cannot_change_a_web_link(env):
    j, tok = _make(env, expires_in=3600)
    key, _ent = env.us.create_api_key(env.editor.id, "leaked")
    r = _rest(env, "updateShare", apiKey=key, id=j["id"], expires="0")
    assert r["status"] == "failed" and r["error"]["code"] == 50
    exp = shares_core.get_share_store().get(j["id"])["expires"]
    assert exp < time.time() + 3700
    app = _rest(env, "createShare", apiKey=key, id="trkAAAA1111")
    sid = app["shares"]["share"][0]["id"]
    assert _rest(env, "updateShare", apiKey=key, id=sid, description="ok")["status"] == "ok"
    assert _rest(env, "deleteShare", apiKey=key, id=j["id"])["status"] == "ok"   # (revoke: fine)


# ── 11. Host validation ────────────────────────────────────────────────────

def test_host_header_is_validated(env):
    j, tok = _make(env)
    for bad in ("evil.example:99999", "evil.example:0", "-x.example", "a..b", "1.2.3.999",
                "[::1", "[1.2.3.4]:80", "ex ample.com", "x" * 64 + ".com"):
        r = env.anon.get(f"/s/{tok}", headers={"Host": bad})
        assert bad not in r.text, bad
    for good in ("music.example.com:8443", "192.168.1.5:8080", "[::1]:8080", "localhost"):
        assert shares_api.valid_host(good), good


# ── 3. Priorities ──────────────────────────────────────────────────────────

def test_share_priority_is_below_all_background_work():
    from soniqboom.api import stream
    assert stream.PRIO_SHARE > max(stream.PRIO_NEXT, stream.PRIO_AHEAD, stream.PRIO_PROBE,
                                   stream.PRIO_VU)


def test_a_visitors_queued_render_takes_a_listeners_priority(monkeypatch):
    from soniqboom.api import stream
    from soniqboom.core import conversion_cache as cc
    monkeypatch.setattr(stream, "_bg_render_sem", stream._PriorityGate(1))
    monkeypatch.setattr(stream, "_share_gate", None)
    slots = stream._RenderSlots(3)
    log = []

    async def visitor_render(key, hold):
        stream._SHARE_PLAYER.set(True)
        cc.rendering_key.set(key)
        await slots.acquire()
        log.append(("got", key, time.monotonic()))
        await asyncio.sleep(hold)
        slots.release()

    async def run():
        a = asyncio.create_task(visitor_render("k-busy", 0.6))       # holds the bg turn
        await asyncio.sleep(0.02)
        b = asyncio.create_task(visitor_render("k-same", 0.01))      # queued behind it
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        tok = cc.register_interest("k-same")                         # the owner joins it
        try:
            await b
        finally:
            cc.drop_interest("k-same", tok)
        took = time.monotonic() - t0
        await a
        return took
    took = asyncio.run(run())
    assert took < 0.3                     # (not the 0.6 s the first visitor holds)
    assert slots.free() == 3 and stream._bg_render_sem._free == 1


def test_a_visitors_interest_lifts_nothing():
    from soniqboom.api import stream
    from soniqboom.core import conversion_cache as cc
    tok = stream._SHARE_PLAYER.set(True)
    try:
        t = cc.register_interest("k-visitor")
    finally:
        stream._SHARE_PLAYER.reset(tok)
    try:
        assert not cc.listener_waits("k-visitor")
    finally:
        cc.drop_interest("k-visitor", t)


# ── 10. Denial of service ──────────────────────────────────────────────────

class _Req:
    def __init__(self, host):
        self.client = type("C", (), {"host": host})()


def test_an_ipv6_48_is_one_network():
    assert shares_api._wide(_Req("2001:db8:1:2::5")) == shares_api._wide(_Req("2001:db8:1:ffff::9"))
    assert shares_api._wide(_Req("2001:db8:2::1")) != shares_api._wide(_Req("2001:db8:1::1"))
    assert shares_api._wide(_Req("203.0.113.9")) is None


def test_bodies_per_client_shrink_and_per_network_cap(monkeypatch):
    b = shares_api._Bodies()
    assert b.take("c1") and b.take("c1") and not b.take("c1")       # 2 a client
    for i in range(6):
        b.take(f"x{i}")                                              # half full now
    assert b.open() == 8
    assert b.take("c2") and not b.take("c2")                         # 1 a client from here
    w = shares_api._Bodies()
    got = [w.take(f"2001:db8:1:{i:x}::/64", "2001:db8:1::/48") for i in range(6)]
    assert got == [True] * shares_api.WIDE_STREAMS + [False] * (6 - shares_api.WIDE_STREAMS)


def test_the_global_check_comes_before_a_key_enters_the_table(env, monkeypatch):
    _j, tok = _make(env)
    monkeypatch.setattr(shares_api, "_all_requests", shares_api._Window(0))
    before = len(shares_api._requests._hits)
    assert env.anon.get(f"/s/{tok}/data").status_code == 429
    assert len(shares_api._requests._hits) == before


def test_the_network_window_counts_a_48(env, monkeypatch):
    _j, tok = _make(env)
    monkeypatch.setattr(shares_api, "_wide_requests", shares_api._Window(3))
    monkeypatch.setattr(shares_api, "_wide", lambda req: "2001:db8:1::/48")
    codes = [env.anon.get(f"/s/{tok}/data").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_a_trickle_reader_is_ended(monkeypatch):
    from starlette.responses import StreamingResponse
    monkeypatch.setattr(shares_api, "READ_GRACE_S", 0.2)
    monkeypatch.setattr(shares_api, "_still_live", lambda *a, **k: True)
    released = []

    async def gen():
        for _ in range(100):
            yield b"x" * 10

    body = shares_api._PublicBody(StreamingResponse(gen()), "T" * 43,
                                  release=lambda: released.append(1))
    sent = []

    async def run():
        async def receive():
            await asyncio.sleep(10)

        async def send(msg):
            if msg["type"] == "http.response.body":
                await asyncio.sleep(0.05)                # 200 bytes/s
            sent.append(msg)
        await asyncio.wait_for(body({"type": "http", "method": "GET", "headers": []},
                                    receive, send), timeout=5)
    asyncio.run(run())
    chunks = [m for m in sent if m["type"] == "http.response.body"]
    assert len(chunks) < 20 and released == [1]


# ── 14. One share-player flag ──────────────────────────────────────────────

def test_the_share_player_flag_is_defined_once():
    src = (ROOT / "soniqboom" / "api" / "stream.py").read_text()
    assert src.count("_SHARE_PLAYER: \"contextvars.ContextVar[bool]\"") == 1


# ── 1. The compose network ─────────────────────────────────────────────────

def test_compose_reserves_caddys_address():
    import ipaddress
    text = (ROOT / "deploy" / "docker-compose.https.yml").read_text()
    import re
    subnet = ipaddress.ip_network(re.search(r"subnet:\s*([0-9./]+)", text).group(1))
    ip_range = ipaddress.ip_network(re.search(r"ip_range:\s*([0-9./]+)", text).group(1))
    caddy = ipaddress.ip_address(re.search(r"ipv4_address:\s*([0-9.]+)", text).group(1))
    allow = re.search(r"FORWARDED_ALLOW_IPS=(\S+)", text).group(1)
    assert ip_range.subnet_of(subnet) and caddy in subnet and caddy not in ip_range
    assert allow == str(caddy)
    assert not subnet.subnet_of(ipaddress.ip_network("172.16.0.0/12"))   # (Docker's default pool)
