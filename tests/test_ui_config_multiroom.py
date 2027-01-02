# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ui-config tells the pages whether this run serves multi-room (review R1,
U4): the desktop ⋯ menu, the Services row and the phone Settings link show
only then.  The value is the routes' own, read once at start (main.py
``_MULTIROOM_ON``), so a switch flipped in Settings counts from the restart —
as ``/multiroom`` itself does."""
from __future__ import annotations

import pytest

from tests.test_offline_tracks import lib  # noqa: F401  (fixture)


@pytest.mark.asyncio
async def test_ui_config_reports_the_running_multiroom_state(lib, monkeypatch):  # noqa: F811
    from soniqboom import main
    assert isinstance(main._MULTIROOM_ON, bool)
    for on in (True, False):
        monkeypatch.setattr(main, "_MULTIROOM_ON", on)
        assert (await main.ui_config())["multiroom"] is on

