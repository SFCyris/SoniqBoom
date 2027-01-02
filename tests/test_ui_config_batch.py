# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""/api/ui-config's fields of the UX8 batch (main.py ``ui_config``):

* ``offline`` — offline mode, for everyone (read live);
* ``public_url`` — the Public address, to every signed-in account (decision
  D35: the phone card's QR needs it), never to a signed-out page;
* ``can_create_app_password`` — the account has a login password of its own;
* ``first_run`` — signed-in administrators only: no music folder of the
  server's own and this administrator's ``first_run_done`` not set."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

PW = "Ui-config-pass-1"
HVSC = "https://hvsc.invalid/C64Music"


@pytest.fixture()
def cfg(tmp_path, tmp_data_dir, monkeypatch):
    from soniqboom import config
    from soniqboom.core import catalogue, users
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore

    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    accts = {n: us.create(n, PW, role) for n, role in
             (("adm", "admin"), ("adm2", "admin"), ("lis", "edit"), ("sso", "readonly"))}
    # (an account single sign-on made, no password of its own)
    accts["sso"].auth_source = "oidc"
    accts["sso"].local_password = False
    tokens = {n: us.issue_session(u.id)[0] for n, u in accts.items()}
    conf = tmp_path / "SoniqBoom.conf"
    conf.write_text(json.dumps({"share_base_url": ""}))
    monkeypatch.setattr(config, "_CONF_PATH", conf)
    monkeypatch.delenv("SONIQBOOM_OFFLINE", raising=False)

    import soniqboom.main as main
    c = TestClient(main.app, base_url="http://testserver")

    class Env:
        pass
    E = Env()
    E.store, E.users, E.accts, E.conf, E.music = s, us, accts, conf, tmp_path / "music"
    E.music.mkdir()

    def get(who=None):
        c.cookies.clear()
        if who:
            c.cookies.set("sb_session", tokens[who])
        r = c.get("/api/ui-config")
        assert r.status_code == 200, r.text
        return r.json()
    E.get = get

    def set_public(url):
        conf.write_text(json.dumps({"share_base_url": url}))
        config._load_conf(conf, strict=True)                 # (no stale cached copy)
    E.set_public = set_public
    yield E
    if HVSC in catalogue._roots:
        catalogue.unregister_root(HVSC)


def test_offline_follows_the_switch_for_everyone(cfg, monkeypatch):
    for val, want in (("1", True), ("0", False), ("yes", True)):
        monkeypatch.setenv("SONIQBOOM_OFFLINE", val)
        assert cfg.get()["offline"] is want
        assert cfg.get("lis")["offline"] is want


def test_public_url_signed_in_only(cfg):
    out = cfg.get()
    assert "public_url" not in out and "can_create_app_password" not in out
    assert "first_run" not in out
    assert cfg.get("lis")["public_url"] == ""
    cfg.set_public("https://music.example.org/")
    assert cfg.get("lis")["public_url"] == "https://music.example.org"
    assert cfg.get("sso")["public_url"] == "https://music.example.org"
    assert "public_url" not in cfg.get()
    # (only a valid http(s) address, as the share links use it)
    cfg.set_public("javascript:alert(1)")
    assert cfg.get("lis")["public_url"] == ""


def test_can_create_app_password_needs_a_login_password(cfg):
    assert cfg.get("lis")["can_create_app_password"] is True
    assert cfg.get("adm")["can_create_app_password"] is True
    assert cfg.get("sso")["can_create_app_password"] is False
    cfg.accts["sso"].local_password = True         # (an administrator gave it one)
    assert cfg.get("sso")["can_create_app_password"] is True


def test_first_run_admins_only_until_a_folder_or_done(cfg):
    from soniqboom.core import catalogue
    assert cfg.get("adm")["first_run"] is True
    assert cfg.get("adm2")["first_run"] is True
    assert "first_run" not in cfg.get("lis") and "first_run" not in cfg.get("sso")
    # An online collection is not a folder of one's own.
    catalogue.register_root(HVSC, key="hvsc", label="HVSC")
    cfg.store.upsert_scan_dir(HVSC)
    assert cfg.get("adm")["first_run"] is True
    # Finished (or skipped) by one administrator: off for that one only.
    cfg.users.set_prefs(cfg.accts["adm2"].id, {"first_run_done": True})
    assert cfg.get("adm2")["first_run"] is False and cfg.get("adm")["first_run"] is True
    # A folder of the server's own: off for every administrator.
    cfg.store.upsert_scan_dir(str(cfg.music))
    assert cfg.get("adm")["first_run"] is False
    assert cfg.get("adm2")["first_run"] is False


@pytest.mark.asyncio
async def test_in_process_call_keeps_every_key(cfg):
    from soniqboom import main
    out = await main.ui_config()
    assert {"offline", "public_url", "subsonic", "multiroom", "cast"} <= set(out)
    assert "first_run" not in out                      # (no account: no first start)
