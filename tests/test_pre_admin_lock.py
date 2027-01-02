# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Before an administrator exists, SoniqBoom is locked: every /api route
but the first-run page's public ones refuses an anonymous caller with 401
"SoniqBoom isn't set up yet" (``main._api_auth_refused``,
``api.admin._require_token``), the stream gate and the WebSockets refuse too.
Both states: a fresh install (no account) and accounts with no enabled
administrator among them.  Then the setup code makes the admin, and the
admin's session opens everything as usual."""
from __future__ import annotations

import logging
import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from soniqboom.core import setup_code
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

_PW = "Longenough-1"
_CODE_RE = re.compile(r"First-run setup code: ([A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4})")
_PEER = ("192.168.1.50", 50123)

# What the first-run page needs (``main._PUBLIC_API_PATHS``) — reviewed one by
# one: health / ui-config / plugins carry nothing private for an anonymous
# caller; the auth routes are the sign-in and setup flows themselves.
_PUBLIC = {
    "/api/health", "/api/ui-config", "/api/plugins",
    "/api/auth/status", "/api/auth/reload", "/api/auth/login", "/api/auth/register",
    "/api/auth/setup", "/api/auth/me", "/api/auth/logout",
    "/api/auth/oidc/start", "/api/auth/oidc/callback",
}


@pytest.fixture()
def locked(tmp_data_dir, monkeypatch, caplog):
    from soniqboom.api import users as api_users
    setup_code._reset_for_tests()
    monkeypatch.setattr(api_users, "_setup_gate", {"loop": None, "lock": None})
    monkeypatch.setattr(setup_code, "WRONG_CODE_DELAY_SEC", 0.0)
    store = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", store)
    caplog.set_level(logging.INFO)
    from soniqboom.main import app
    yield store, app, caplog
    setup_code._reset_for_tests()


def _api_routes():
    """(method, path) for every HTTP route under /api, path parameters
    filled in."""
    import soniqboom.main as main
    out = []

    def add(methods, p):
        if not p.startswith("/api/") or not methods:
            return
        m = sorted(x for x in methods if x != "HEAD") or ["HEAD"]
        out.append((m[0], re.sub(r"\{[^}]+\}", "x", p)))
    for r in main.app.routes:
        if type(r).__name__ == "_IncludedRouter":
            for c in r.effective_route_contexts():
                add(c.methods, c.path or getattr(c.starlette_route, "path", ""))
        elif hasattr(r, "endpoint"):
            add(getattr(r, "methods", None), r.path)
    return out


def _check_all_refused(app, cookies=None):
    c = TestClient(app, client=_PEER)
    if cookies:
        c.cookies.update(cookies)
    routes = _api_routes()
    assert len(routes) > 250
    opened = []
    for method, p in routes:
        if p in _PUBLIC:
            continue
        r = c.request(method, p, json={} if method in ("POST", "PUT", "PATCH") else None)
        if p.startswith(("/api/stream", "/api/rest/")):
            # (gated in their handlers)
            if r.status_code < 400 or r.status_code in (500,):
                opened.append(f"{method} {p} → {r.status_code}")
            continue
        if r.status_code != 401 or "isn't set up yet" not in r.text:
            opened.append(f"{method} {p} → {r.status_code} {r.text[:80]}")
    assert not opened, "open before the first administrator: " + "; ".join(opened)


def test_a_fresh_install_refuses_every_api_route_but_the_first_run_pages(locked):
    store, app, _ = locked
    assert not store.has_any()
    _check_all_refused(app)


def test_accounts_without_an_enabled_admin_refuse_anonymous_calls_too(locked):
    store, app, _ = locked
    store.create("ro", _PW, role="readonly")
    assert store.has_any() and not store.has_any_admin()
    _check_all_refused(app)


def test_a_signed_in_non_admin_keeps_its_own_access_but_no_admin_route(locked):
    """Accounts with no enabled admin: an existing account's session works
    as before (its library), admin routes stay 403."""
    store, app, _ = locked
    store.create("ro", _PW, role="readonly")
    c = TestClient(app, client=_PEER)
    assert c.post("/api/auth/login", json={"username": "ro", "password": _PW}).status_code == 200
    assert c.get("/api/playlists").status_code == 200
    assert c.get("/api/admin/stats").status_code == 403


def test_the_public_routes_answer_before_the_first_admin(locked):
    store, app, _ = locked
    assert setup_code.at_start(store)
    c = TestClient(app, client=_PEER)
    for p in ("/api/health", "/api/ui-config", "/api/plugins", "/api/auth/status"):
        assert c.get(p).status_code == 200, p
    st = c.get("/api/auth/status").json()
    assert st["has_any_user"] is False and st["browser_setup"] is True
    assert c.get("/api/auth/me").status_code == 401
    assert c.get("/api/health").json()["version"] is None       # (not signed in, not local)
    assert c.get("/api/ui-config").json()["folder_aliases"] == {}


@pytest.mark.parametrize("ws_path", ["/api/library/ws", "/api/multiroom/ws"])
def test_websockets_refuse_an_anonymous_caller_before_the_first_admin(locked, ws_path):
    store, app, _ = locked
    c = TestClient(app, client=_PEER)
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect(ws_path) as ws:
            ws.receive_text()


def test_setup_then_the_admin_opens_everything(locked):
    store, app, caplog = locked
    assert setup_code.at_start(store)
    code = [m for r in caplog.records for m in _CODE_RE.findall(r.getMessage())][-1]
    c = TestClient(app, client=_PEER)
    assert c.get("/api/admin/stats").status_code == 401
    r = c.post("/api/auth/setup", json={"code": code, "username": "owner", "password": _PW})
    assert r.status_code == 200, r.text
    assert c.get("/api/admin/stats").status_code == 200
    assert c.get("/api/playlists").status_code == 200
    assert c.get("/api/admin/dirs").status_code == 200
    # Signed out again: the ordinary sign-in answer, not "not set up".
    anon = TestClient(app, client=_PEER)
    r = anon.get("/api/admin/stats")
    assert r.status_code == 401 and "isn't set up yet" not in r.text


def test_before_the_user_store_is_loaded_nothing_but_the_public_paths_answer(monkeypatch):
    """(Security review N2.)  The gate, the admin gate and the WebSockets used
    to let a call through while ``get_user_store()`` raised (very early boot)."""
    monkeypatch.setattr(users_mod, "_instance", None)
    with pytest.raises(RuntimeError):
        users_mod.get_user_store()
    from soniqboom.main import app
    c = TestClient(app, client=_PEER)
    for p in ("/api/playlists", "/api/admin/stats", "/api/tracks"):
        r = c.get(p)
        assert r.status_code == 503 and "starting" in r.text, (p, r.status_code, r.text)
    assert c.get("/api/health").status_code == 200
    for ws_path in ("/api/library/ws", "/api/multiroom/ws"):
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect(ws_path) as ws:
                ws.receive_text()
