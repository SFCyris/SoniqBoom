# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Settings › System "Show the logo when the page opens": the existing
``display_startup_logo`` config key, saved like the other System switches
(``PUT /api/admin/settings``), read back by ``GET /api/admin/settings`` and
handed to the page by ``/api/ui-config`` from the next load (no restart)."""
from __future__ import annotations

import asyncio
import json

import pytest


@pytest.fixture()
def admin_api(tmp_path, tmp_data_dir, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from soniqboom import config
    from soniqboom.api import admin
    from soniqboom.core import users as core_users
    conf = tmp_path / "SoniqBoom.conf"
    conf.write_text(json.dumps({"offline": True}))
    real_load, real_save = config.load_local_conf, config.save_local_conf
    monkeypatch.setattr(config, "load_local_conf", lambda path=conf: real_load(path))
    monkeypatch.setattr(config, "save_local_conf", lambda data, path=conf: real_save(data, path))
    monkeypatch.setattr(config.settings, "display_startup_logo", True)
    monkeypatch.setattr(core_users, "_instance", None)
    us = core_users.init_user_store(tmp_data_dir)
    pw = "Very-Long-Pass-123!"
    adm = us.create(username="adm", password=pw, role="admin")
    ed = us.create(username="ed", password=pw, role="edit")
    app = FastAPI()
    app.include_router(admin.router, prefix="/api")

    def as_(user):
        c = TestClient(app)
        c.cookies.set("sb_session", us.issue_session(user.id)[0])
        return c
    return {"admin": as_(adm), "edit": as_(ed), "conf": conf}


def _ui_config_logo() -> bool:
    from soniqboom import main
    return asyncio.run(main.ui_config(None))["display_startup_logo"]


def test_the_switch_round_trips_and_reaches_ui_config(admin_api):
    from soniqboom.config import settings
    c = admin_api["admin"]
    assert c.get("/api/admin/settings").json()["display_startup_logo"] is True
    assert _ui_config_logo() is True

    r = c.put("/api/admin/settings", json={"display_startup_logo": False})
    assert r.status_code == 200, r.text
    assert json.loads(admin_api["conf"].read_text())["display_startup_logo"] is False
    assert settings.display_startup_logo is False
    assert c.get("/api/admin/settings").json()["display_startup_logo"] is False
    assert _ui_config_logo() is False                  # the next page load: no logo

    # (sent as text, as some clients do: "on" is on)
    assert c.put("/api/admin/settings", json={"display_startup_logo": "on"}).status_code == 200
    assert c.get("/api/admin/settings").json()["display_startup_logo"] is True
    assert json.loads(admin_api["conf"].read_text())["display_startup_logo"] is True
    assert _ui_config_logo() is True


def test_another_setting_leaves_it_alone_and_only_an_admin_saves_it(admin_api):
    c = admin_api["admin"]
    assert c.put("/api/admin/settings", json={"display_startup_logo": False}).status_code == 200
    assert c.put("/api/admin/settings", json={"startup_reconcile_scan": False}).status_code == 200
    assert c.get("/api/admin/settings").json()["display_startup_logo"] is False
    assert admin_api["edit"].put("/api/admin/settings", json={"display_startup_logo": True}).status_code == 403
    assert c.get("/api/admin/settings").json()["display_startup_logo"] is False


def test_ui_config_says_whether_this_run_serves_cast():
    # (cast_picker.js skips its session probe — a 404 — when Cast is off)
    from soniqboom import main
    cfg = asyncio.run(main.ui_config(None))
    assert cfg["cast"] is main._CAST_ON
    assert isinstance(main._CAST_ON, bool)
