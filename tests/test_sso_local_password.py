# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""UX6 defect 1: an account the sign-in proxy (or OIDC) created that an
administrator later gave a password can change that password under
Settings › Account.

``auth_source`` stays (the admin-group sync and the provider proof for API keys
depend on it); ``User.local_password`` says a password someone knows exists —
set by ``UserStore.set_password`` (the administrator's reset, the account's own
change, setadm) and by a sign-in with the account password (an account given
one before this was recorded).  The Account page offers the change when it is
true (settings_link.js ``ssoOnlyAccount`` / ``accountPasswordNote``).  The
change still needs the current password; an account without a known password
gets no new way in.  In-process (TestClient), no server."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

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
    st.create("admin", PW, "admin")
    conf = {"proxy": {"enabled": True, "trusted": [PROXY], "user_header": "Remote-User",
                      "groups_header": "Remote-Groups", "auto_create": True,
                      "default_role": "edit"}}
    monkeypatch.setattr(sso, "_read_conf", lambda: json.loads(json.dumps(conf)))
    monkeypatch.setattr(sso, "PEER_IS_TCP", True)
    sso.invalidate()
    from soniqboom.api import sso as sso_api
    sso_api._recent.clear()

    class E:
        pass
    E.store, E.app = st, app

    def client(peer=PROXY):
        return TestClient(app, base_url=BASE, client=(peer, 40000))
    E.client = staticmethod(client)
    yield E
    sso.invalidate()


def _admin(env):
    c = env.client("203.0.113.7")          # (not the proxy: a password sign-in)
    r = c.post("/api/auth/login", json={"username": "admin", "password": PW})
    assert r.status_code == 200, r.text
    return c


def _proxy_account(env, name="carol"):
    c = env.client()
    r = c.get("/api/auth/me", headers={"Remote-User": name})
    assert r.status_code == 200, r.text
    u = r.json()["user"]
    assert u["auth_source"] == "proxy"
    return u


def test_a_proxy_account_given_a_password_changes_it(env):
    u = _proxy_account(env)
    assert u["local_password"] is False           # (a random password nobody knows)
    adm = _admin(env)
    r = adm.post(f"/api/users/{u['id']}/password", json={"new_password": "Given-pass-456!"})
    assert r.status_code == 200, r.text
    assert env.store.get(u["id"]).local_password is True
    assert env.store.get(u["id"]).auth_source == "proxy"   # (kept: admin-group sync, provider proof)
    # the user signs in with it (no proxy) and the Account page offers the change
    c = env.client("203.0.113.8")
    r = c.post("/api/auth/login", json={"username": "carol", "password": "Given-pass-456!"})
    assert r.status_code == 200, r.text
    me = c.get("/api/auth/me").json()["user"]
    assert me["auth_source"] == "proxy" and me["local_password"] is True
    # the change itself: the current password is still required
    r = c.post("/api/auth/change-password",
               json={"current_password": "wrong-one-789!", "new_password": "Own-pass-789!"})
    assert r.status_code == 401
    r = c.post("/api/auth/change-password",
               json={"current_password": "Given-pass-456!", "new_password": "Own-pass-789!"})
    assert r.status_code == 200, r.text
    assert c.get("/api/auth/me").status_code == 200        # (this session stays)
    c2 = env.client("203.0.113.9")
    assert c2.post("/api/auth/login", json={"username": "carol",
                                            "password": "Given-pass-456!"}).status_code == 401
    assert c2.post("/api/auth/login", json={"username": "carol",
                                            "password": "Own-pass-789!"}).status_code == 200


def test_a_proxy_account_without_a_password_gets_no_password_path(env):
    u = _proxy_account(env, "dave")
    # through the proxy: still no known password, nothing to change
    c = env.client()
    me = c.get("/api/auth/me", headers={"Remote-User": "dave"}).json()["user"]
    assert me["local_password"] is False
    r = c.post("/api/auth/change-password", headers={"Remote-User": "dave"},
               json={"current_password": "", "new_password": "Own-pass-789!"})
    assert r.status_code == 401                    # (the current password is required)
    r = c.post("/api/auth/change-password", headers={"Remote-User": "dave"},
               json={"current_password": "guess-123-ABC!", "new_password": "Own-pass-789!"})
    assert r.status_code == 401
    assert env.store.get(u["id"]).local_password is False
    # a wrong password sign-in marks nothing either
    r = env.client("203.0.113.8").post("/api/auth/login",
                                       json={"username": "dave", "password": "guess-123-ABC!"})
    assert r.status_code == 401
    assert env.store.get(u["id"]).local_password is False


def test_a_password_sign_in_records_a_password_given_before(env):
    # An account an administrator gave a password before local_password was
    # recorded (users.json from 2.4.0): signing in with it is the proof.
    u = _proxy_account(env, "erin")
    env.store.set_password(u["id"], "Given-pass-456!")
    rec = env.store.get(u["id"])
    rec.local_password = False                     # (as the older record reads)
    env.store._save()
    c = env.client("203.0.113.8")
    r = c.post("/api/auth/login", json={"username": "erin", "password": "Given-pass-456!"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["local_password"] is True
    assert env.store.get(u["id"]).local_password is True
    assert c.get("/api/auth/me").json()["user"]["local_password"] is True
    # …and it survives a reload of users.json
    assert UserStore(env.store._path.parent).get(u["id"]).local_password is True


def test_older_records_read_as_no_known_password(tmp_data_dir):
    from soniqboom.models.user import User
    d = User(id="x", username="x", password_hash="h", role="edit", created_at=0.0,
             auth_source="oidc").to_storage()
    d.pop("local_password")
    assert User.from_storage(d).local_password is False
    d["local_password"] = "yes"                    # (only a real true counts)
    assert User.from_storage(d).local_password is False
    d["local_password"] = True
    assert User.from_storage(d).local_password is True
