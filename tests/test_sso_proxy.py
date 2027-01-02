# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign-in through a reverse proxy's user header (core/sso.py, api/sso.py,
main._PeerMiddleware): honoured only from a trusted TCP peer — never from an
address taken from X-Forwarded-For —, the header identity wins over another
user's stale cookie, unknown / disabled accounts are refused, auto-create and
the admin group, WebSockets, and /rest, share links and cast links ignore the
header.  In-process (TestClient), no server."""
from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from soniqboom.core import sso
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

PW = "Admin-pass-123!"
PROXY = "10.9.0.2"
BASE = "http://127.0.0.1:8471"


@pytest.fixture
def env(tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    admin = st.create("admin", PW, "admin")
    bob = st.create("bob", PW, "readonly")
    conf = {"proxy": {"enabled": True, "trusted": [PROXY], "user_header": "Remote-User",
                      "groups_header": "Remote-Groups", "auto_create": False}}
    monkeypatch.setattr(sso, "_read_conf", lambda: json.loads(json.dumps(conf)))
    monkeypatch.setattr(sso, "PEER_IS_TCP", True)
    sso.invalidate()
    sso._untrusted_log.clear()
    from soniqboom.api import sso as sso_api
    sso_api._recent.clear()

    class E:
        pass
    E.store, E.admin, E.bob, E.conf, E.app = st, admin, bob, conf, app

    def set_proxy(**kw):
        conf["proxy"].update(kw)
        sso.invalidate()
    E.set_proxy = staticmethod(set_proxy)

    def client(peer=PROXY):
        return TestClient(app, base_url=BASE, client=(peer, 40000))
    E.client = staticmethod(client)
    yield E
    sso.invalidate()


def H(user, groups=None):
    h = {"Remote-User": user}
    if groups is not None:
        h["Remote-Groups"] = groups
    return h


def _me(c, headers=None):
    r = c.get("/api/auth/me", headers=headers or {})
    return r.json()["user"]["username"] if r.status_code == 200 else None


def test_trusted_peer_with_the_header_is_signed_in(env):
    c = env.client()
    r = c.get("/api/auth/me", headers=H("bob"))
    assert r.status_code == 200 and r.json()["user"]["username"] == "bob"
    tok = r.cookies.get("sb_session")
    assert tok and env.store.lookup_session(tok).username == "bob"
    # the next request with that cookie keeps the session (no new cookie)
    r2 = c.get("/api/auth/me", headers=H("bob"))
    assert r2.status_code == 200 and "sb_session" not in r2.cookies
    # the user name matches case-insensitively
    assert _me(env.client(), H("BOB")) == "bob"


def test_the_admin_gates_see_the_header_session(env):
    c = env.client()
    assert c.get("/api/admin/stats", headers=H("admin")).status_code == 200
    assert env.client().get("/api/admin/stats", headers=H("bob")).status_code == 403


def test_untrusted_peer_with_the_header_is_ignored_and_logged_once(env, caplog):
    caplog.set_level(logging.WARNING, logger="soniqboom.core.sso")
    c = env.client("203.0.113.9")
    for _ in range(3):
        assert c.get("/api/auth/me", headers=H("admin")).status_code == 401
    assert c.get("/api/library/counts", headers=H("admin")).status_code == 401
    msgs = [r for r in caplog.records if "Ignored a Remote-User header" in r.getMessage()]
    assert len(msgs) == 1 and "203.0.113.9" in msgs[0].getMessage()


def test_the_untrusted_header_log_is_capped_in_all(env, caplog):
    caplog.set_level(logging.WARNING, logger="soniqboom.core.sso")
    for i in range(40):                                  # one IPv6 /64
        env.client(f"2001:db8::{i + 1:x}").get("/api/auth/me", headers=H("admin"))
    for i in range(60):                                  # many IPv4 addresses
        env.client(f"198.51.100.{i + 1}").get("/api/auth/me", headers=H("admin"))
    lines = [r for r in caplog.records if "header" in r.getMessage()]
    assert 2 <= len(lines) <= sso._UNTRUSTED_LINES + 1
    assert sum("2001:db8::" in r.getMessage() for r in lines) == 1


def test_untrusted_peer_keeps_its_own_password_session(env):
    c = env.client("203.0.113.9")
    c.post("/api/auth/login", json={"username": "bob", "password": PW})
    assert _me(c, H("admin")) == "bob"      # the header never lifts it to admin


def test_x_forwarded_for_cannot_fake_the_trusted_peer(env):
    # A client on the server's host (127.0.0.1 — trusted for X-Forwarded-For
    # by uvicorn's default) claims to be the proxy: scope["client"] becomes
    # 10.9.0.2, the TCP peer stays 127.0.0.1.
    c = env.client("127.0.0.1")
    r = c.get("/api/auth/me", headers={**H("admin"), "X-Forwarded-For": PROXY})
    assert r.status_code == 401


def test_proxy_on_the_same_host_with_x_forwarded_for(env):
    # The proxy runs on this host (trusted 127.0.0.1) and sends the real
    # client: header sign-in works, and the client address is the real one.
    env.set_proxy(trusted=["127.0.0.1"])
    c = env.client("127.0.0.1")
    r = c.get("/api/auth/me", headers={**H("bob"), "X-Forwarded-For": "198.51.100.7"})
    assert r.status_code == 200 and r.json()["user"]["username"] == "bob"


def test_peer_not_known_exactly_means_no_header_sign_in(env, monkeypatch):
    monkeypatch.setattr(sso, "PEER_IS_TCP", False)
    assert env.client().get("/api/auth/me", headers=H("bob")).status_code == 401


def test_header_wins_over_a_stale_cookie_of_another_user(env):
    c = env.client()
    old = c.post("/api/auth/login", json={"username": "admin", "password": PW}).cookies["sb_session"]
    c.cookies.set("sb_session", old)
    r = c.get("/api/auth/me", headers=H("bob"))
    assert r.json()["user"]["username"] == "bob"
    new = r.cookies.get("sb_session")
    assert new and new != old
    assert env.store.lookup_session(old) is None          # the other user's session ended
    # an admin route with the old cookie and bob's header: bob (403), not admin
    c.cookies.set("sb_session", old)
    assert c.get("/api/admin/stats", headers=H("bob")).status_code == 403


def test_unknown_user_is_refused_and_strips_a_stale_session(env):
    c = env.client()
    tok = c.post("/api/auth/login", json={"username": "admin", "password": PW}).cookies["sb_session"]
    c.cookies.set("sb_session", tok)
    r = c.get("/api/auth/me", headers=H("mallory"))
    assert r.status_code == 401
    assert 'sb_session=""' in r.headers.get("set-cookie", "") or "sb_session=;" in r.headers.get("set-cookie", "")
    st = env.client().get("/api/auth/status", headers=H("mallory")).json()
    assert "no SoniqBoom account" in st["sso"]["proxy_refused"]
    assert env.store.get_by_username("mallory") is None


def test_disabled_account_is_refused(env):
    env.store.update(env.bob.id, enabled=False)
    assert env.client().get("/api/auth/me", headers=H("bob")).status_code == 401
    st = env.client().get("/api/auth/status", headers=H("bob")).json()
    assert "disabled" in st["sso"]["proxy_refused"]


def test_two_user_headers_are_refused(env):
    c = env.client()
    r = c.get("/api/auth/me", headers=[("Remote-User", "bob"), ("Remote-User", "admin")])
    assert r.status_code == 401


def test_auto_create_on(env):
    env.set_proxy(auto_create=True, default_role="edit")
    assert _me(env.client(), H("carol")) == "carol"
    u = env.store.get_by_username("carol")
    assert u.role == "edit" and u.auth_source == "proxy" and u.subsonic_password == ""
    assert _me(env.client(), H("not valid!")) is None      # not a valid user name
    assert env.store.count() == 3


def test_admin_group(env):
    env.set_proxy(auto_create=True, admin_group="sb-admins")
    assert _me(env.client(), H("dora", "users, sb-admins")) == "dora"
    assert env.store.get_by_username("dora").role == "admin"
    c = env.client()
    assert _me(c, H("dora", "users")) == "dora"            # out of the group: demoted
    assert env.store.get_by_username("dora").role == "readonly"
    # a password account an administrator made is promoted, never demoted
    assert _me(env.client(), H("bob", "sb-admins")) == "bob"
    assert env.store.get_by_username("bob").role == "admin"
    _me(env.client(), H("bob", "users"))
    assert env.store.get_by_username("bob").role == "admin"
    # no groups header at all: no change (either way)
    _me(env.client(), H("dora"))
    assert env.store.get_by_username("dora").role == "readonly"
    _me(env.client(), H("dora", "sb-admins"))
    _me(env.client(), H("dora"))
    assert env.store.get_by_username("dora").role == "admin"
    # an empty groups header: out of every group
    _me(env.client(), H("dora", ""))
    assert env.store.get_by_username("dora").role == "readonly"


def test_two_groups_headers_are_refused_never_merged(env):
    env.set_proxy(admin_group="sb-admins")
    r = env.client().get("/api/auth/me", headers=[
        ("Remote-User", "bob"), ("Remote-Groups", "sb-admins"), ("Remote-Groups", "users")])
    assert r.status_code == 401
    assert env.store.get_by_username("bob").role == "readonly"
    st = env.client().get("/api/auth/status", headers=[
        ("Remote-User", "bob"), ("Remote-Groups", "a"), ("Remote-Groups", "b")]).json()
    assert "more than once" in st["sso"]["proxy_refused"]


def test_a_name_outside_the_user_name_rules_is_refused(env):
    env.store.create("kevin", PW, "readonly")
    assert _me(env.client(), H("\u212aevin".encode())) is None


def test_a_malformed_cookie_of_another_app_keeps_one_session(env):
    c = env.client()
    tok = c.get("/api/auth/me", headers=H("bob")).cookies["sb_session"]
    before = len(env.store._sessions)
    for _ in range(5):
        r = c.get("/api/auth/me", headers={**H("bob"),
                  "Cookie": f'prefs={{"a":1}}; sb_session={tok}'})
        assert r.status_code == 200 and "sb_session" not in r.cookies
    assert len(env.store._sessions) == before


async def _first_sign_ins_at_once(env, n):
    import asyncio
    from soniqboom.api import sso as sso_api
    idents = [sso.Identity(method="proxy", username="newbie", groups=None) for _ in range(n)]
    return await asyncio.gather(*(sso_api.resolve_proxy(i, sso.proxy_conf()) for i in idents),
                                return_exceptions=True)


def test_first_sign_ins_at_once_make_one_account(env):
    import asyncio
    env.set_proxy(auto_create=True)
    got = asyncio.run(_first_sign_ins_at_once(env, 4))
    assert all(getattr(u, "username", None) == "newbie" for u in got), got
    assert len({u.id for u in got}) == 1


def test_rest_share_and_cast_paths_ignore_the_header(env):
    from soniqboom.api import sso as sso_api
    for p in ("/rest", "/rest/ping.view", "/s/abc", "/s", "/cast/tok/f.mp3", "/dlna/x.xml",
              "/assets/js/app.js"):
        assert not sso_api._proxy_applies({"path": p}), p
    for p in ("/", "/m", "/api/auth/me", "/api/library/ws"):
        assert sso_api._proxy_applies({"path": p}), p
    c = env.client()
    r = c.get("/rest/ping.view?f=json", headers=H("admin"))
    assert "sb_session" not in r.cookies
    body = r.json().get("subsonic-response", {}) if r.headers.get("content-type", "").startswith("application/json") else {}
    assert body.get("status") != "ok"


def test_websocket_handshake_uses_the_header_identity(env):
    c = env.client()
    with c.websocket_connect("/api/library/ws", headers=H("bob")) as ws:
        first = ws.receive_json()
        assert first.get("event")
    with pytest.raises(WebSocketDisconnect) as ei:
        with env.client("203.0.113.9").websocket_connect(
                "/api/library/ws", headers=H("bob")) as ws:
            ws.receive_json()
    assert ei.value.code == 4401


def test_logout_returns_the_proxy_logout_address(env):
    env.set_proxy(logout_url="https://auth.example.test/logout")
    c = env.client()
    c.get("/api/auth/me", headers=H("bob"))
    r = c.post("/api/auth/logout", headers=H("bob"))
    assert r.json()["redirect"] == "https://auth.example.test/logout"
    # a password sign-in from elsewhere: no redirect
    c2 = env.client("203.0.113.9")
    c2.post("/api/auth/login", json={"username": "bob", "password": PW})
    assert c2.post("/api/auth/logout").json()["redirect"] is None


def test_api_key_for_a_proxy_account_needs_the_proxy(env):
    env.set_proxy(auto_create=True)
    c = env.client()
    assert _me(c, H("erin")) == "erin"
    r = c.post("/api/me/api-keys", json={"name": "app", "current_password": ""}, headers=H("erin"))
    assert r.status_code == 200 and r.json()["key"]
    # the same session without the proxy (cookie only) can't mint one
    tok = c.cookies.get("sb_session")
    other = env.client("203.0.113.9")
    other.cookies.set("sb_session", tok)
    r = other.post("/api/me/api-keys", json={"name": "x", "current_password": ""})
    assert r.status_code == 403


def test_parse_networks():
    assert [str(n) for n in sso.parse_networks("10.0.0.5, 172.18.0.0/16 ::1")] == \
        ["10.0.0.5/32", "172.18.0.0/16", "::1/128"]
    for bad in ("0.0.0.0/0", "10.0.0.0/8", "::/0", "fd00::/8", "nope", "1.2.3.4/33"):
        with pytest.raises(ValueError):
            sso.parse_networks(bad)


def test_off_by_default(env):
    env.conf.clear()
    sso.invalidate()
    assert env.client().get("/api/auth/me", headers=H("bob")).status_code == 401
