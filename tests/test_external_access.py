# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Settings › Services › External access (``GET/PUT /api/admin/external-access``).

The switch (conf ``external_access``) says whether the external address
(``share_base_url``) is used by share links, channel URLs and ui-config's
``public_url`` (the phone card).  Off keeps the saved address, and OpenID
Connect goes on returning to it.  A conf from before the switch, with an
address set, uses it as before."""
from __future__ import annotations

import json

import pytest

BASE = "https://music.example.org"


@pytest.fixture
def ext(tmp_path, tmp_data_dir, monkeypatch):
    from starlette.testclient import TestClient

    import soniqboom.config as config
    import soniqboom.core.store as store_mod
    from soniqboom.core import sso, users
    from soniqboom.core.store import TrackStore

    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    tokens = {n: us.issue_session(us.create(n, "correct horse battery 9", role).id)[0]
              for n, role in (("adm", "admin"), ("lis", "edit"))}
    conf = tmp_path / "SoniqBoom.conf"
    conf.write_text("{}")
    monkeypatch.setattr(config, "_CONF_PATH", conf)
    # (Sign-in's save names no path: the default was bound when config loaded)
    update = config.update_local_conf
    monkeypatch.setattr(config, "update_local_conf", lambda fn, path=conf: update(fn, path))
    monkeypatch.setattr(sso, "_read_conf", lambda: {
        **(config._load_conf(conf).get("sso") or {}),
        "_share_base_url": config._load_conf(conf).get("share_base_url") or ""})
    sso.invalidate()

    import soniqboom.main as main
    c = TestClient(main.app, base_url="http://testserver")

    class Env:
        path = conf

        def as_(self, who):
            c.cookies.clear()
            if who:
                c.cookies.set("sb_session", tokens[who])
            return c

        def write(self, d):
            conf.write_text(json.dumps(d))
            config._load_conf(conf, strict=True)
            sso.invalidate()

        def saved(self):
            return json.loads(conf.read_text())

        def put(self, body, who="adm"):
            return self.as_(who).put("/api/admin/external-access", json=body,
                                     headers={"X-Requested-With": "SoniqBoom", "Origin": "http://testserver"})

        def get(self):
            r = self.as_("adm").get("/api/admin/external-access")
            assert r.status_code == 200, r.text
            return r.json()

        def public_url(self):
            return self.as_("lis").get("/api/ui-config").json()["public_url"]

        def link_base(self):
            from starlette.requests import Request

            from soniqboom.api.shares import public_base
            return public_base(Request({"type": "http", "scheme": "http", "server": ("10.0.5.1", 8080),
                                        "headers": [(b"host", b"10.0.5.1:8080")], "path": "/",
                                        "query_string": b""}))
    yield Env()
    sso.invalidate()


def test_off_by_default_links_use_the_address_opened(ext):
    assert ext.get() == {"enabled": False, "address": "", "oidc": False, "phone_card": True}
    assert ext.public_url() == ""
    assert ext.link_base() == "http://10.0.5.1:8080"


def test_on_then_off_then_on_again_keeps_the_address(ext):
    r = ext.put({"enabled": True, "address": f" {BASE}/ "})
    assert r.status_code == 200 and r.json() == {"enabled": True, "address": BASE, "oidc": False, "phone_card": True}
    assert (ext.public_url(), ext.link_base()) == (BASE, BASE)
    r = ext.put({"enabled": False})
    assert r.json() == {"enabled": False, "address": BASE, "oidc": False, "phone_card": True}
    assert (ext.public_url(), ext.link_base()) == ("", "http://10.0.5.1:8080")
    assert ext.saved()["share_base_url"] == BASE and ext.saved()["external_access"] is False
    assert ext.put({"enabled": True}).json()["enabled"] is True
    assert (ext.public_url(), ext.link_base()) == (BASE, BASE)


def test_an_address_from_before_the_switch_stays_in_use(ext):
    ext.write({"share_base_url": "http://nas.example.net:8443/sb/"})
    assert ext.get()["enabled"] is True
    assert ext.public_url() == ext.link_base() == "http://nas.example.net:8443/sb"


def test_openid_connect_returns_to_the_saved_address_while_off(ext):
    from soniqboom.core import sso
    ext.write({"share_base_url": BASE, "sso": {"oidc": {"enabled": True, "issuer": "https://id.example.org",
                                                        "client_id": "x"}}})
    assert ext.put({"enabled": False}).json() == {"enabled": False, "address": BASE, "oidc": True, "phone_card": True}
    assert sso.oidc_conf().redirect_uri == f"{BASE}/api/auth/oidc/callback"
    # a new address counts there at once
    assert ext.put({"enabled": True, "address": "https://two.example.org"}).status_code == 200
    assert sso.oidc_conf().redirect_uri == "https://two.example.org/api/auth/oidc/callback"


@pytest.mark.parametrize("typed, stored", [
    ("music.example.org", BASE), ("music.example.org:8443", f"{BASE}:8443"),
    ("HTTPS://Music.Example.org/", BASE), ("https://x.example\n", "https://x.example"),
    ("https://music.example.org/#home", BASE),              # copied from the address bar
    ("https://music.example.org/m", BASE), ("https://music.example.org/sb/m#settings", f"{BASE}/sb"),
    ("https://music.example.org/sb/", f"{BASE}/sb"), ("https://music.example.org/jam", f"{BASE}/jam"),
    ("203.0.113.7:8080", "http://203.0.113.7:8080"), ("https://203.0.113.7", "https://203.0.113.7"),
    ("http://[2001:db8::7]:8080", "http://[2001:db8::7]:8080"),
    ("https://m\u00fcnchen.example", "https://xn--mnchen-3ya.example")])
def test_an_address_as_typed_is_stored_ready_to_open(ext, typed, stored):
    r = ext.put({"enabled": True, "address": typed})
    assert r.status_code == 200, r.text
    assert r.json() == {"enabled": True, "address": stored, "oidc": False, "phone_card": True}
    assert ext.public_url() == ext.link_base() == stored


def test_on_with_a_hand_written_name_stores_what_it_uses(ext):
    ext.write({"share_base_url": "music.example.org", "external_access": False})
    assert ext.put({"enabled": True}).json() == {"enabled": True, "address": BASE, "oidc": False, "phone_card": True}
    assert ext.public_url() == BASE


def _sign_in(ext, address):
    r = ext.as_("adm").put("/api/auth/sso/settings", json={"public_base_url": address},
                           headers={"X-Requested-With": "SoniqBoom", "Origin": "http://testserver"})
    assert r.status_code == 200, r.text


def test_an_address_saved_in_sign_in_never_turns_it_on(ext):
    _sign_in(ext, BASE)
    assert ext.get() == {"enabled": False, "address": BASE, "oidc": False, "phone_card": True}
    assert ext.public_url() == ""
    assert ext.put({"enabled": True}).json()["enabled"] is True
    _sign_in(ext, "https://two.example.org")                # on: it stays on, with the new one
    assert ext.public_url() == "https://two.example.org"
    _sign_in(ext, "")
    _sign_in(ext, BASE)
    assert ext.get()["enabled"] is False


@pytest.mark.parametrize("bad", ["", "   ", "javascript:alert(1)", "ftp://x.example", "https://", "https:", "https://x.example:", "/", "https://.",
                                 "https://a b", "https://u:p@x.example", "https://x.example?q=1",
                                 "https://x.example:99999", "https://x.example:0", "https//x.example",
                                 "http//x.example", "https.//x.example", "http://a..b", "http://256.1.1.1",
                                 "http://127.1", "http://2130706433", "https://my_nas.lan", "ws://x.example",
                                 "http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:8080",
                                 "http://[::ffff:127.0.0.1]", "http://0.0.0.0", "localhost", "http://a.localhost",
                                 "http://[", "https://" + "a" * 600, 5, ["x"]])
def test_an_address_no_phone_can_open_is_refused_and_nothing_saved(ext, bad):
    before = ext.path.read_text()
    r = ext.put({"enabled": True, "address": bad})
    assert r.status_code == 400, (bad, r.text)
    assert ext.path.read_text() == before


def test_on_without_an_address_is_refused(ext):
    assert ext.put({"enabled": True}).status_code == 400
    assert "external_access" not in ext.saved()


def test_administrators_only(ext):
    assert ext.put({"enabled": True, "address": BASE}, who="lis").status_code in (401, 403)
    assert ext.put({"enabled": True, "address": BASE}, who=None).status_code in (401, 403)
    assert ext.as_("lis").get("/api/admin/external-access").status_code in (401, 403)
    assert ext.public_url() == ""


def test_the_phone_card_switch_is_for_every_account_and_changes_nothing_else(ext):
    card = lambda: ext.as_("lis").get("/api/ui-config").json()["phone_card"]     # noqa: E731
    assert card() is True
    assert ext.put({"enabled": True, "address": BASE}).status_code == 200
    r = ext.put({"phone_card": False})
    assert r.json() == {"enabled": True, "address": BASE, "oidc": False, "phone_card": False}
    assert card() is False and ext.public_url() == BASE
    assert ext.put({"enabled": False}).json()["phone_card"] is False
    assert ext.put({"phone_card": True}).json() == {"enabled": False, "address": BASE, "oidc": False,
                                                    "phone_card": True}
    assert card() is True
    assert ext.put({"phone_card": False}, who="lis").status_code in (401, 403)
    assert "phone_card" not in ext.as_(None).get("/api/ui-config").json()
    assert ext.put({}).status_code == 400
