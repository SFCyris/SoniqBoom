# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Subsonic API keys and a generated Subsonic app password do not outlive the
login password: a change of one's own password, an administrator's reset (web,
Subsonic ``changePassword``, ``soniqboom-setadm``) revokes both.  Creating
either needs the current login password, so a session cookie alone can't mint
a credential that outlives the session.

In-process only (no server, no network): the real ``/rest`` router over ASGI
(the harness of tests/test_subsonic_parity.py), the real app's ``/api`` routes
through ``TestClient``, and ``UserStore`` instances on a tmp data dir standing
in for a second process.
"""
from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from soniqboom.api import subsonic
from soniqboom.core import users as users_mod
from soniqboom.core.users import PasswordChangedMeanwhile, UserStore

from test_subsonic_parity import (  # noqa: F401 — env / users are fixtures
    _REAL_REQUIRE_NO_COOKIE, _REAL_REQUIRE_USER, env, users,
)


def _real_auth(monkeypatch):
    monkeypatch.setattr(subsonic, "_require_user", _REAL_REQUIRE_USER)
    monkeypatch.setattr(subsonic, "_require_user_no_cookie", _REAL_REQUIRE_NO_COOKIE)


def _tok(user, pw):
    return {"u": user, "s": "salt", "t": hashlib.md5((pw + "salt").encode()).hexdigest()}


# ── Subsonic: what a password change does to the app's credentials ──────────

def test_a_password_change_revokes_keys_and_the_app_password(env, users, monkeypatch):
    _real_auth(monkeypatch)
    bob = users.get_by_username("bob")
    admin = users.get_by_username("admin")
    key, _ = users.create_api_key(bob.id, "DSub")
    key2, _ = users.create_api_key(bob.id, "Amperfy")
    other, _ = users.create_api_key(admin.id, "admin's app")
    users.update(bob.id, subsonic_password="AppPw12345678", subsonic_password_custom=True)
    env.ok("ping.view", apiKey=key)
    env.ok("ping.view", **_tok("bob", "AppPw12345678"))

    users.set_password(bob.id, "bobNewPass9")

    assert env.fail("ping.view", apiKey=key)["code"] == 44
    assert env.fail("ping.view", apiKey=key2)["code"] == 44
    assert env.fail("ping.view", **_tok("bob", "AppPw12345678"))["code"] == 40
    assert users.list_api_keys(bob.id) == []
    assert users.public(bob)["subsonic_password"] is False      # token sign-in off …
    env.ok("ping.view", u="bob", p="bobNewPass9")                # … the password itself works
    env.ok("ping.view", apiKey=other)                             # another account's key stays
    # On disk too.
    again = UserStore(users._data_dir)
    assert again.lookup_api_key(key) is None and again.lookup_api_key(key2) is None
    assert again.get_by_username("bob").subsonic_password == ""
    assert again.lookup_api_key(other) is not None


def test_an_admin_reset_revokes_them_too_and_a_copy_follows(env, users, monkeypatch):
    _real_auth(monkeypatch)
    admin = users.get_by_username("admin")
    key, _ = users.create_api_key(admin.id, "app")
    seeded = users.get(admin.id).subsonic_password               # a copy of the login password
    assert seeded and users.subsonic_password_custom(admin) is False
    users.set_password(admin.id, "adminNew123")                  # no expected_hash: a reset
    assert env.fail("ping.view", apiKey=key)["code"] == 44
    assert users.get(admin.id).subsonic_password == "adminNew123"
    env.ok("ping.view", **_tok("admin", "adminNew123"))
    # A removal stays a removal.
    users.update(admin.id, subsonic_password="", subsonic_password_custom=False)
    users.set_password(admin.id, "adminNew456")
    assert users.get(admin.id).subsonic_password == ""


# ── Two processes (the server and soniqboom-setadm) on one users.json ────────

PW = "Old-pass-123!x"
NEW = "Admin-reset-9!x"


@pytest.fixture
def two(tmp_path):
    a = UserStore(tmp_path)                       # "the server"
    a.create("admin", "Admin-own-pass-5!", "admin")
    bob = a.create("bob", PW, "readonly")
    return a, bob, tmp_path


def test_a_key_made_while_another_process_resets_is_revoked(two):
    a, bob, path = two
    b = UserStore(path)                           # setadm: loaded before the key exists
    key, _ = a.create_api_key(bob.id, "app", expected_hash=bob.password_hash)
    a.set_subsonic_password(bob.id, "AppPw12345678", expected_hash=bob.password_hash)
    b.set_password(bob.id, NEW)                   # its save takes the key and secret in …
    fresh = UserStore(path)                       # … and revokes them
    assert fresh.lookup_api_key(key) is None
    assert fresh.get(bob.id).subsonic_password == ""
    assert fresh.authenticate("bob", NEW) is not None
    a.reload()
    assert a.lookup_api_key(key) is None


def test_a_key_under_a_password_another_process_reset_is_refused(two):
    a, bob, path = two
    old = bob.password_hash
    UserStore(path).set_password(bob.id, NEW)     # setadm, while the server still holds `old`
    with pytest.raises(PasswordChangedMeanwhile):
        a.create_api_key(bob.id, "app", expected_hash=old)
    with pytest.raises(PasswordChangedMeanwhile):
        a.set_subsonic_password(bob.id, "AppPw12345678", expected_hash=old)
    fresh = UserStore(path)
    assert fresh.list_api_keys(bob.id) == []
    assert fresh.get(bob.id).subsonic_password != "AppPw12345678"


def test_a_reset_only_seen_at_the_save_still_refuses_the_key(two, monkeypatch):
    """The reset lands between the check and the write: the save's merge
    brings it in, and the key made under the old password is taken back."""
    a, bob, path = two
    old = bob.password_hash
    real = users_mod._check_password_unchanged
    fired = []

    def check_then_reset(user, expected_hash):    # the check passes, then setadm resets
        real(user, expected_hash)
        if not fired:
            fired.append(1)
            UserStore(path).set_password(bob.id, NEW)     # (a holds only its own _lock here)
    monkeypatch.setattr(users_mod, "_check_password_unchanged", check_then_reset)
    with pytest.raises(PasswordChangedMeanwhile):
        a.create_api_key(bob.id, "app", expected_hash=old)
    assert fired and a.list_api_keys(bob.id) == []
    assert UserStore(path).list_api_keys(bob.id) == []
    # The app password: a's merge takes the reset's "" over its own secret,
    # or the check after the save takes it back — either way it is not kept.
    UserStore(path).set_password(bob.id, PW)
    a.reload()
    old = a.get(bob.id).password_hash
    fired.clear()
    with pytest.raises(PasswordChangedMeanwhile):
        a.set_subsonic_password(bob.id, "AppPw12345678", expected_hash=old)
    assert fired
    assert UserStore(path).get(bob.id).subsonic_password != "AppPw12345678"


# ── The web routes ───────────────────────────────────────────────────────────

ADMIN_PW = "Admin-own-pass-5!"


@pytest.fixture
def web(tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    st = UserStore(tmp_data_dir, persist_sessions=True)
    monkeypatch.setattr(users_mod, "_instance", st)
    admin = st.create("admin", ADMIN_PW, "admin")
    bob = st.create("bob", PW, "readonly")

    def client(name, pw):
        c = TestClient(app, base_url="http://127.0.0.1:8471")
        r = c.post("/api/auth/login", json={"username": name, "password": pw})
        assert r.status_code == 200, r.text
        return c
    return st, admin, bob, client


def test_web_creating_needs_the_password_and_a_change_revokes(web):
    st, admin, bob, client = web
    c = client("bob", PW)
    # Without, or with a wrong, current password: 403 (not 401 — the session is fine).
    assert c.post("/api/me/api-keys", json={"name": "x"}).status_code == 403
    r = c.post("/api/me/api-keys", json={"name": "x", "current_password": "nope-nope-1"})
    assert r.status_code == 403 and r.json()["detail"] == "Current password is incorrect."
    assert c.put("/api/me/subsonic-password", json={"password": "AppPw12345678"}).status_code == 403
    assert st.list_api_keys(bob.id) == [] and st.get(bob.id).subsonic_password != "AppPw12345678"
    # With it: made.
    r = c.post("/api/me/api-keys", json={"name": "DSub", "current_password": PW})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    r = c.put("/api/me/subsonic-password", json={"password": "AppPw12345678",
                                                 "current_password": PW})
    assert r.status_code == 200 and r.json()["user"]["subsonic_password_custom"] is True
    assert st.lookup_api_key(key) is not None
    # Removing one needs no password.
    r = c.put("/api/me/subsonic-password", json={"password": ""})
    assert r.status_code == 200 and r.json()["user"]["subsonic_password"] is False
    r = c.put("/api/me/subsonic-password", json={"password": "AppPw2345678x",
                                                 "current_password": PW})
    assert r.status_code == 200
    # Changing one's own password revokes both; this session stays signed in.
    r = c.post("/api/auth/change-password", json={"current_password": PW, "new_password": NEW})
    assert r.status_code == 200, r.text
    assert c.get("/api/me/api-keys").json()["keys"] == []
    me = c.get("/api/auth/me").json()["user"]
    assert me["subsonic_password"] is False and me["subsonic_password_custom"] is False
    assert st.lookup_api_key(key) is None
    # The new password makes a new key.
    r = c.post("/api/me/api-keys", json={"name": "DSub", "current_password": NEW})
    assert r.status_code == 200
    key2 = r.json()["key"]
    # An administrator's reset revokes it.
    a = client("admin", ADMIN_PW)
    assert a.post(f"/api/users/{bob.id}/password",
                  json={"new_password": "Another-pass-7!"}).status_code == 200
    assert st.lookup_api_key(key2) is None


# ── Every password-change path revokes (Subsonic, setadm) ────────────────────

def test_subsonic_change_password_and_update_user_revoke(env, users, monkeypatch):
    _real_auth(monkeypatch)
    bob = users.get_by_username("bob")
    k1, _ = users.create_api_key(bob.id, "one")
    env.user = bob
    env.ok("changePassword.view", username="bob", password="bobNewPass9", u="bob", p="bobpass12")
    assert env.fail("ping.view", apiKey=k1)["code"] == 44
    k2, _ = users.create_api_key(bob.id, "two")
    users.update(bob.id, subsonic_password="AppPw12345678", subsonic_password_custom=True)
    env.user = users.get_by_username("admin")
    env.ok("updateUser.view", username="bob", password="bobNewer99", u="admin", p="adminpass1")
    assert env.fail("ping.view", apiKey=k2)["code"] == 44
    assert users.get(bob.id).subsonic_password == ""


def test_setadm_password_reset_revokes(two, monkeypatch, capsys):
    from soniqboom import cli_setadm
    from soniqboom.config import settings
    a, bob, path = two
    key, _ = a.create_api_key(bob.id, "app", expected_hash=bob.password_hash)
    monkeypatch.setattr(settings, "data_dir", str(path))
    monkeypatch.setattr(cli_setadm, "_notify_server_reload", lambda *_a, **_k: None)
    assert cli_setadm.main(["-user", "bob", "-passwd", NEW]) == 0
    fresh = UserStore(path)
    assert fresh.lookup_api_key(key) is None
    assert fresh.authenticate("bob", NEW) is not None


# ── The check after set_password's save is precise ───────────────────────────

def test_a_key_made_here_with_the_new_password_meanwhile_stays(two, monkeypatch):
    """Between set_password's write and its check after the save, a key made
    in THIS process with the new password is not one the merge brought in."""
    a, bob, path = two
    made = {}
    real = a._write_sessions

    def write_then_mint():                       # (runs between the save and the check)
        real()
        if not made:
            u = a.get(bob.id)
            made["key"], _ = a.create_api_key(bob.id, "new", expected_hash=u.password_hash)
            a.set_subsonic_password(bob.id, "AppPwNew12345", expected_hash=u.password_hash)
    monkeypatch.setattr(a, "_write_sessions", write_then_mint)
    a.set_password(bob.id, NEW)
    assert a.lookup_api_key(made["key"]) is not None
    assert a.get(bob.id).subsonic_password == "AppPwNew12345"
    assert UserStore(path).lookup_api_key(made["key"]) is not None


def test_a_refused_app_password_leaves_the_resets_copy(two, monkeypatch):
    """The reset lands between the check and the write of an app password:
    the call is refused, and the reset's own result (a copy of the new
    password, for an account that never generated one) stands."""
    a, bob, path = two
    old = bob.password_hash
    assert a.subsonic_password_custom(bob) is False          # a copy of the login password
    real = users_mod._check_password_unchanged
    fired = []

    def check_then_reset(user, expected_hash):
        real(user, expected_hash)
        if not fired:
            fired.append(1)
            UserStore(path).set_password(bob.id, NEW)
    monkeypatch.setattr(users_mod, "_check_password_unchanged", check_then_reset)
    with pytest.raises(PasswordChangedMeanwhile):
        a.set_subsonic_password(bob.id, "AppPw12345678", expected_hash=old)
    fresh = UserStore(path)
    assert fresh.get(bob.id).subsonic_password in (NEW, "")
    assert fresh.get(bob.id).subsonic_password != "AppPw12345678"
    assert a.subsonic_password_custom(a.get(bob.id)) is not True


def test_web_password_check_reports_a_lockout(web, monkeypatch):
    st, admin, bob, client = web
    c = client("bob", PW)
    monkeypatch.setattr(st, "sign_in_wait", lambda *_a, **_k: 125.0)
    r = c.post("/api/me/api-keys", json={"name": "x", "current_password": PW})
    assert r.status_code == 429 and "Try again in about 2 minutes" in r.json()["detail"]
    assert st.list_api_keys(bob.id) == []
