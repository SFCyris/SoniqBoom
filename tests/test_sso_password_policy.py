# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
""""Password sign-in for administrators only" (``sso.oidc.hide_password``)
beyond the web page: a non-admin's ACCOUNT password signs in on no path —
Subsonic ``p=`` (plain, ``enc:``, HTTP Basic), Subsonic token mode while the
token secret is the login password's copy, Subsonic account changes, and
``/api/stream`` ``u``+``p`` / ``u``+``t``+``s``.  A generated app password and
an API key keep working; admins are never affected; with the option off every
path takes the account password as before.  In-process (TestClient)."""
from __future__ import annotations

import base64
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from soniqboom.core import sso
from soniqboom.core import users as users_mod
from soniqboom.core.users import UserStore

PW = "Admin-pass-123!"
BOB_PW = "Bob-pass-12345!"
APP_PW = "app-Generated-7f3k2m9q"
BASE = "http://127.0.0.1:8471"
HINT = "app password or an API key"
STREAM_HINT = "use a Subsonic app password here"
STREAM = "/api/stream/no-such-track/render-status"


@pytest.fixture
def env(tmp_data_dir, monkeypatch):
    from soniqboom.main import app
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    admin = st.create("admin", PW, "admin")
    bob = st.create("bob", BOB_PW, "readonly")
    conf = {"oidc": {"enabled": True, "label": "Fake", "issuer": "https://idp.example.test",
                     "client_id": "soniqboom", "hide_password": True},
            "_share_base_url": BASE}
    monkeypatch.setattr(sso, "_read_conf", lambda: json.loads(json.dumps(conf)))
    sso.invalidate()

    class E:
        pass
    E.store, E.admin, E.bob, E.conf, E.app = st, admin, bob, conf, app

    def hide(on: bool):
        conf["oidc"]["hide_password"] = on
        sso.invalidate()
    E.hide = staticmethod(hide)

    def client():
        return TestClient(app, base_url=BASE)
    E.client = staticmethod(client)
    yield E
    sso.invalidate()


def _rest(c, **q):
    q.setdefault("f", "json")
    q.setdefault("v", "1.16.1")
    q.setdefault("c", "test")
    r = c.get("/rest/ping.view", params=q)
    return r.json()["subsonic-response"]


def _ok(doc):
    return doc["status"] == "ok"


def _tok(secret, salt="abc123"):
    return {"s": salt, "t": hashlib.md5((secret + salt).encode()).hexdigest()}


def _basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


# Every path that takes a password, as (name, call(client, user, secret) → signed in?)
def _p_plain(c, u, pw):
    return _ok(_rest(c, u=u, p=pw))


def _p_enc(c, u, pw):
    return _ok(_rest(c, u=u, p="enc:" + pw.encode().hex()))


def _p_basic(c, u, pw):
    r = c.get("/rest/ping.view", params={"f": "json", "v": "1.16.1", "c": "t"},
              headers=_basic(u, pw))
    return _ok(r.json()["subsonic-response"])


def _token(c, u, pw):
    return _ok(_rest(c, u=u, **_tok(pw)))


def _stream_p(c, u, pw):
    return c.get(STREAM, params={"u": u, "p": pw}).status_code != 401


def _stream_token(c, u, pw):
    return c.get(STREAM, params={"u": u, **_tok(pw)}).status_code != 401


PATHS = [_p_plain, _p_enc, _p_basic, _token, _stream_p, _stream_token]


@pytest.mark.parametrize("path", PATHS, ids=lambda f: f.__name__)
def test_account_password_with_the_option_off_signs_in(env, path):
    env.hide(False)
    assert path(env.client(), "bob", BOB_PW)


@pytest.mark.parametrize("path", PATHS, ids=lambda f: f.__name__)
def test_account_password_with_the_option_on_is_refused(env, path):
    assert sso.password_hidden()
    assert not path(env.client(), "bob", BOB_PW)
    # (the cached O(1) copy of a verified password doesn't let it in either)
    env.hide(False)
    assert path(env.client(), "bob", BOB_PW)
    env.hide(True)
    assert not path(env.client(), "bob", BOB_PW)


@pytest.mark.parametrize("path", PATHS, ids=lambda f: f.__name__)
def test_a_generated_app_password_still_signs_in(env, path):
    env.store.set_subsonic_password(env.bob.id, APP_PW)
    assert path(env.client(), "bob", APP_PW)
    assert not path(env.client(), "bob", BOB_PW)      # the account password still not


@pytest.mark.parametrize("path", PATHS, ids=lambda f: f.__name__)
def test_admins_keep_their_account_password(env, path):
    assert path(env.client(), "admin", PW)


def test_a_secret_of_unknown_kind_counts_as_the_account_password(env):
    # An older record: the Subsonic secret is set but whether it's a generated
    # app password isn't known yet — treated as the account password.
    env.store._ss_custom.pop(env.bob.id, None)
    assert env.store.subsonic_password_custom(env.store.get(env.bob.id)) is None
    c = env.client()
    assert not _token(c, "bob", BOB_PW) and not _p_plain(c, "bob", BOB_PW)


def test_api_key_still_signs_in(env):
    key, _ = env.store.create_api_key(env.bob.id, "app")
    doc = _rest(env.client(), apiKey=key)
    assert _ok(doc), doc


def test_the_subsonic_error_says_what_to_do_and_is_the_same_for_every_name(env):
    c = env.client()
    bob = _rest(c, u="bob", p=BOB_PW)
    nobody = _rest(c, u="nobody", p=BOB_PW)
    tok = _rest(c, u="bob", **_tok(BOB_PW))
    for doc in (bob, nobody, tok):
        assert doc["status"] == "failed" and doc["error"]["code"] == 40
        assert HINT in doc["error"]["message"]
    assert bob["error"]["message"] == nobody["error"]["message"] == tok["error"]["message"]
    # option off: the usual text, no hint
    env.hide(False)
    doc = _rest(c, u="nobody", p="x")
    assert HINT not in doc["error"]["message"]


def test_the_stream_refusal_says_what_to_do(env):
    c = env.client()
    for u in ("bob", "nobody"):
        r = c.get(STREAM, params={"u": u, "p": BOB_PW})
        assert r.status_code == 401 and STREAM_HINT in r.json()["detail"]
        assert "API key" not in r.json()["detail"]          # (stream URLs take none)


def test_subsonic_account_changes_refuse_the_account_password(env):
    c = env.client()
    q = {"f": "json", "v": "1.16.1", "c": "t", "u": "bob", "p": BOB_PW,
         "username": "bob", "password": "Brand-new-pass-1!"}
    doc = c.get("/rest/changePassword.view", params=q).json()["subsonic-response"]
    assert doc["status"] == "failed" and HINT in doc["error"]["message"]
    assert env.store.authenticate("bob", BOB_PW) is not None       # unchanged
    env.hide(False)
    doc = c.get("/rest/changePassword.view", params=q).json()["subsonic-response"]
    assert _ok(doc), doc


def test_web_sign_in_refuses_the_non_admin_password(env):
    c = env.client()
    right = c.post("/api/auth/login", json={"username": "bob", "password": BOB_PW})
    wrong = c.post("/api/auth/login", json={"username": "bob", "password": "Nope-nope-123!"})
    nobody = c.post("/api/auth/login", json={"username": "nobody", "password": BOB_PW})
    assert right.status_code == wrong.status_code == nobody.status_code == 401
    assert right.json() == wrong.json() == nobody.json()
    assert "sb_session" not in right.cookies
    assert env.store.get(env.bob.id).last_login_at is None    # (no sign-in bookkeeping)
    assert c.post("/api/auth/login", json={"username": "admin", "password": PW}).status_code == 200


# ── the refusal gives nothing away: timing, lockout ───────────────────────

@pytest.mark.parametrize("call", [
    lambda c: _rest(c, u="bob", p=BOB_PW),
    lambda c: c.get(STREAM, params={"u": "bob", "p": BOB_PW}),
    lambda c: c.post("/api/auth/login", json={"username": "bob", "password": BOB_PW}),
    lambda c: c.get("/rest/changePassword.view", params={
        "f": "json", "v": "1.16.1", "c": "t", "u": "bob", "p": BOB_PW,
        "username": "bob", "password": "Brand-new-pass-1!"}),
], ids=["rest", "stream", "web", "account_change"])
def test_a_refusal_takes_a_password_checks_time(env, monkeypatch, call):
    # A wrong password costs one scrypt check: so does a refusal, or a fast
    # answer would tell "an account without admin rights" from "no account".
    burnt = []
    real = sso.burn_password_check
    monkeypatch.setattr(sso, "burn_password_check", lambda pw: (burnt.append(pw), real(pw))[1])
    call(env.client())
    assert burnt == [BOB_PW]


def test_refusals_count_no_further_while_the_client_is_locked(env, monkeypatch):
    counted = []
    monkeypatch.setattr(env.store, "note_failed_attempt",
                        lambda u, scope="", client=None: counted.append((u, scope)))
    c = env.client()
    _rest(c, u="bob", p=BOB_PW)
    c.get(STREAM, params={"u": "bob", "p": BOB_PW})
    assert counted == [("bob", "p"), ("bob", "p")]          # (a wrong guess: counted)
    counted.clear()
    monkeypatch.setattr(env.store, "is_locked", lambda u, scope="", client=None: True)
    _rest(c, u="bob", p=BOB_PW)
    c.get(STREAM, params={"u": "bob", "p": BOB_PW})
    assert counted == []


def test_an_app_password_equal_to_the_login_password_is_refused(env):
    env.hide(False)
    c = env.client()
    assert c.post("/api/auth/login", json={"username": "bob", "password": BOB_PW}).status_code == 200
    r = c.put("/api/me/subsonic-password", json={"password": BOB_PW, "current_password": BOB_PW})
    assert r.status_code == 400
    assert env.store.subsonic_password_custom(env.store.get(env.bob.id)) is False
    r = c.put("/api/me/subsonic-password", json={"password": APP_PW, "current_password": BOB_PW})
    assert r.status_code == 200
    assert env.store.subsonic_password_custom(env.store.get(env.bob.id)) is True


def test_the_option_needs_oidc_available(env):
    # OIDC off: the option has no effect (nobody could sign in otherwise)
    env.conf["oidc"]["enabled"] = False
    sso.invalidate()
    assert _p_plain(env.client(), "bob", BOB_PW)


def test_the_app_password_path_binds_the_accounts_library_access(env, monkeypatch):
    from soniqboom.core import access as _access
    seen = []
    real = _access.bind_user
    monkeypatch.setattr(_access, "bind_user", lambda u: (seen.append(u.username), real(u))[1])
    env.store.set_subsonic_password(env.bob.id, APP_PW)
    c = env.client()
    assert _p_plain(c, "bob", APP_PW) and _stream_p(c, "bob", APP_PW)
    assert seen.count("bob") >= 2
