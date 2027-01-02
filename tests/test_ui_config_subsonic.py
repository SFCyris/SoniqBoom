# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ui-config tells the pages whether this run serves the Subsonic API
(``subsonic``): Settings › Account says so when apps can't connect.  The value
is the routes' own, read once at start (main.py ``_SUBSONIC_ON``, the same
switch that mounts /rest), so a switch flipped in Settings counts from the
restart — as /rest itself does.  Every key ui-config had stays."""
from __future__ import annotations

import pytest

from tests.test_offline_tracks import lib  # noqa: F401  (fixture)


@pytest.mark.asyncio
async def test_ui_config_reports_whether_this_run_serves_subsonic(lib, monkeypatch):  # noqa: F811
    from soniqboom import main
    assert isinstance(main._SUBSONIC_ON, bool)
    for on in (True, False):
        monkeypatch.setattr(main, "_SUBSONIC_ON", on)
        cfg = await main.ui_config()
        assert cfg["subsonic"] is on
        # (additive: the keys the pages read before are all still there)
        assert {"multiroom", "cast", "sharing", "channels"} <= set(cfg), sorted(cfg)


def test_the_flag_is_the_switch_that_mounts_rest():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "soniqboom" / "main.py").read_text(encoding="utf-8")
    assert '_SUBSONIC_ON = bool(_svc_on("subsonic"))\nif _SUBSONIC_ON:\n' in src
    assert '"subsonic": _SUBSONIC_ON,' in src


def test_the_menubar_settings_window_opens_at_a_settings_address():
    """The menubar's Settings window loads ``/#settings`` (the page opens
    Settings itself once signed in) and no longer clicks the gear."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "soniqboom-menubar.py").read_text(encoding="utf-8")
    assert '_SETTINGS_PATH = "/#settings"' in src
    assert "path=_SETTINGS_PATH," in src
    assert 'NSURL.URLWithString_(f"http://127.0.0.1:{PORT}{path}")' in src
    ns: dict = {}
    exec(src[src.index("_SETTINGS_SHOWN = ("):src.index("def _show_webview_window")], ns)
    js = ns["_SETTINGS_INJECT_JS"]
    assert "btn-admin" not in js and ".click()" not in js
    # closes the window only once Settings was shown and then hidden
    assert "if (shown) closeNative();" in js
