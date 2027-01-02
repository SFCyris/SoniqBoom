# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Settings defect fixes (UX5 W1), server side.

* ``PUT /api/me/tokens`` changes only the tokens the body names: a body with
  only the ListenBrainz token keeps the last.fm key (and the other way round),
  an empty body changes nothing, and an explicit ``""`` still removes one.
* ``GET /api/admin/services`` says, per service, whether it runs in this
  process (``running``): a restart-bound service keeps its startup state until
  the next restart, so its switch can differ from it ("restart pending"); a
  service that applies at once always runs as switched.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI


# ── scrobble tokens ─────────────────────────────────────────────────────────

@pytest.fixture()
def tokens_client(tmp_path, monkeypatch):
    from soniqboom.api import users as users_api
    from soniqboom.core import users as core_users
    st = core_users.UserStore(tmp_path)
    u = st.create("ann", "pw-correct-horse", "readonly")
    monkeypatch.setattr(core_users, "_instance", st)
    app = FastAPI()
    app.include_router(users_api.router, prefix="/api")
    tok, _ = st.issue_session(u.id)

    def put(body):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                         cookies={"sb_session": tok}) as c:
                return await c.put("/api/me/tokens", json=body)
        r = asyncio.run(run())
        assert r.status_code == 200, r.text
        stored = st.get(u.id)
        return r.json()["user"], (stored.listenbrainz_token, stored.lastfm_session_key)
    return put


def test_a_token_saved_alone_keeps_the_other(tokens_client):
    _, both = tokens_client({"listenbrainz_token": "lb-1", "lastfm_session_key": "fm-1"})
    assert both == ("lb-1", "fm-1")
    pub, stored = tokens_client({"listenbrainz_token": "lb-2"})          # ListenBrainz only
    assert stored == ("lb-2", "fm-1")
    assert pub["listenbrainz_token"] is True and pub["lastfm_session_key"] is True
    _, stored = tokens_client({"lastfm_session_key": "fm-2"})            # last.fm only
    assert stored == ("lb-2", "fm-2")


def test_an_empty_body_changes_nothing(tokens_client):
    tokens_client({"listenbrainz_token": "lb-1", "lastfm_session_key": "fm-1"})
    pub, stored = tokens_client({})
    assert stored == ("lb-1", "fm-1")
    assert pub["listenbrainz_token"] is True and pub["lastfm_session_key"] is True


def test_an_explicit_blank_removes_only_that_token(tokens_client):
    tokens_client({"listenbrainz_token": "lb-1", "lastfm_session_key": "fm-1"})
    pub, stored = tokens_client({"lastfm_session_key": ""})              # Remove (last.fm)
    assert stored == ("lb-1", None)
    assert pub["listenbrainz_token"] is True and pub["lastfm_session_key"] is False
    _, stored = tokens_client({"listenbrainz_token": ""})                 # Remove (ListenBrainz)
    assert stored == (None, None)


# ── services: running vs switched ───────────────────────────────────────────

@pytest.fixture()
def conf(monkeypatch):
    from soniqboom import config
    data: dict = {"services": {"subsonic": True, "multiroom": True, "cast": True,
                               "dlna_server": False, "sharing": False, "channels": False}}
    monkeypatch.setattr(config, "load_local_conf", lambda *a, **k: {
        "services": dict(data["services"])})

    def save(d, *a, **k):
        data["services"] = dict(d.get("services") or {})
        return d
    monkeypatch.setattr(config, "save_local_conf", save)
    monkeypatch.setattr(config, "_RUNNING_SERVICES", None)
    return config


def _listed():
    from soniqboom.api.admin import admin_services_list
    out = asyncio.run(admin_services_list(_tok="t"))
    return {s["name"]: s for s in out["services"]}


def test_running_is_the_startup_state_of_a_restart_bound_service(conf):
    conf.record_running_services()
    conf.set_service_enabled("cast", False)            # switched off: runs until the restart
    conf.set_service_enabled("dlna_server", True)      # switched on: starts at the restart
    s = _listed()
    assert (s["cast"]["enabled"], s["cast"]["running"]) == (False, True)
    assert (s["dlna_server"]["enabled"], s["dlna_server"]["running"]) == (True, False)
    assert (s["subsonic"]["enabled"], s["subsonic"]["running"]) == (True, True)
    conf.set_service_enabled("cast", True)             # switched back: nothing pending
    s = _listed()
    assert s["cast"]["enabled"] is s["cast"]["running"] is True


def test_a_service_that_applies_at_once_runs_as_switched(conf):
    conf.record_running_services()
    conf.set_service_enabled("sharing", True)
    conf.set_service_enabled("channels", True)
    s = _listed()
    for n in ("sharing", "channels"):
        assert s[n]["live"] is True
        assert s[n]["enabled"] is s[n]["running"] is True


def test_without_a_startup_record_running_follows_the_switch(conf):
    conf.set_service_enabled("cast", False)
    assert _listed()["cast"]["running"] is False


def test_main_records_the_startup_state_before_it_mounts_the_services():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "soniqboom" / "main.py").read_text(encoding="utf-8")
    rec = src.index("_record_running_services()")
    assert rec < src.index('_MULTIROOM_ON = bool(_svc_on("multiroom"))')
    assert rec < src.index('if _svc_on("subsonic"):')


# ── frontend: in-dialog scrolling, confirms, labels, the menubar window ─────

import re  # noqa: E402
from pathlib import Path  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
_FE = _ROOT / "soniqboom" / "frontend"


def _read(rel: str) -> str:
    return (_FE / rel).read_text(encoding="utf-8")


def test_nothing_in_settings_scrolls_the_dialog_box_itself():
    # scrollIntoView scrolls every ancestor — the clipped panel too, which took
    # its header and close button out of view; the body is scrolled instead.
    for rel in ("js/admin.js", "js/share_dialog.js", "js/channels.js", "js/sso_settings.js"):
        src = _read(rel)
        assert not re.search(r"\.scrollIntoView\s*\(", src), rel
    css = _read("css/app.css")
    panel = css[css.index("#admin-panel {"):]
    panel = panel[:panel.index("}")]
    assert "overflow: hidden;" in panel and "overflow: clip;" in panel
    assert panel.index("overflow: hidden;") < panel.index("overflow: clip;")   # (clip wins; hidden: fallback)


def test_settings_asks_with_its_own_confirm_never_the_browsers():
    src = _read("js/admin.js")
    code = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", src)          # (comments aside)
    assert not re.search(r"(?<![\w.])confirm\s*\(|window\.confirm\s*\(", code), "a native confirm() is back"
    html = _read("index.html")
    dlg = html[html.index('id="confirm-dialog"'):]
    dlg = dlg[:dlg.index("</div>\n    </div>")]
    assert 'id="btn-confirm-alt" hidden' in dlg
    # shown above the panel, which stays in view but inert
    sc = src[src.index("function _showConfirmDialog("):src.index("function styledConfirm(")]
    assert "adminPanel.inert = true;" in sc and "confirm-over-panel" in sc
    assert "adminPanel.classList.add('hidden')" not in sc
    rel = src[src.index("function _confirmReleasePanel()"):]
    assert "adminPanel.inert = false;" in rel[:200]


def test_every_network_share_field_has_a_visible_label():
    html = _read("index.html")
    form = html[html.index('id="admin-add-network"'):html.index('id="btn-net-test"')]
    ids = re.findall(r'<(?:input|select)\b[^>]*\bid="(net-[\w-]+)"', form)
    assert set(ids) >= {"net-protocol", "net-host", "net-share", "net-path", "net-webdav-url",
                        "net-user", "net-pass", "net-alias"}
    for el_id in ids:
        if el_id == "net-anonymous":
            continue
        m = re.search(rf'<label class="net-field-label" for="{el_id}">([^<]+)</label>', form)
        assert m and m.group(1).strip(), f"#{el_id} has no visible label"


def test_the_restart_banner_starts_hidden():
    html = _read("index.html")
    m = re.search(r'<div class="services-restart-banner"[^>]*>', html)
    assert m and " hidden" in m.group(0)
    assert "Service changes apply on next restart." not in html
    css = _read("css/app.css")
    assert ".services-restart-banner[hidden] { display: none; }" in css


def _menubar_css() -> str:
    src = (_ROOT / "soniqboom-menubar.py").read_text(encoding="utf-8")
    ns: dict = {}
    exec(src[src.index("_SETTINGS_SHOWN = ("):src.index("def _show_webview_window")], ns)
    return ns["_SETTINGS_INJECT_JS"]


def test_the_menubar_settings_window_shows_what_settings_opens():
    js = _menubar_css()
    rule = re.search(r"'body > \*([^{]*)\{ display: none !important; \}'", js).group(1)
    shown = set(re.findall(r":not\(([^)]+)\)", rule))
    assert {"#admin-overlay", "#password-dialog", "#auth-overlay", "#restart-overlay",
            ".pl-modal-backdrop", ".sb-toast-host"} <= shown, shown
    assert "__SHOWN__" not in js


def test_escape_in_a_dialog_over_settings_leaves_settings_open():
    src = _read("js/admin.js")
    esc = src[src.index("document.addEventListener('keydown', (e) => {\n  if (e.key !== 'Escape') return;"):]
    esc = esc[:esc.index("\n});")]
    assert "if (!_pwDialog.classList.contains('hidden')) return;" in esc
    assert esc.index("_pwDialog") < esc.index("close();")
    alias = src[src.index("aliasInput.addEventListener('keydown'"):]
    assert "if (e.key === 'Escape') { e.stopPropagation(); closeAliasDialog(); }" in alias[:300]
