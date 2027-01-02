# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/stream/{id}/render-status`` names the SID fidelity chip model
(``sid_model`` / ``sid_model_force``) — the Track Info Piano tab
(js/sidview/sid_view.js) plays the tune in the browser's engine on the same
chips as the server's render (sidplayfp -mo / -mn [f]), so its registers are
the heard render's.  Run: pytest tests/test_sid_view_render_status.py"""
from __future__ import annotations

from pathlib import Path

import pytest

from soniqboom.config import settings
from soniqboom.core import store as S


class _Req:
    def __init__(self, qs):
        self.query_params = qs


@pytest.mark.asyncio
@pytest.mark.parametrize("model,force,want", [
    ("auto", False, ("auto", False)),
    ("6581", False, ("6581", False)),
    ("8580", True, ("8580", True)),
    ("", False, ("auto", False)),
])
async def test_render_status_names_the_sid_chip_model(monkeypatch, model, force, want):
    from soniqboom.api import stream
    monkeypatch.setattr(S, "_store", S.TrackStore())
    S.get_store().upsert_tracks_batch([{
        "id": "s1", "path": "/m/s1.sid", "title": "s1", "artist": "x", "album": "",
        "format": "SID", "duration": 60.0, "added_at": 1, "file_size": 1000, "mtime": 5}])

    async def _auth(*a, **k):
        return None
    monkeypatch.setattr(stream, "_require_stream_auth", _auth)
    monkeypatch.setattr(settings, "sid_model", model)
    monkeypatch.setattr(settings, "sid_model_force", force)
    out = await stream.render_status("s1", subsong=None, request=_Req({}))
    assert (out["sid_model"], out["sid_model_force"]) == want


def test_the_server_command_and_the_field_read_the_same_settings(monkeypatch):
    """The render's -mo / -mn [f] flag follows the two settings the field reports."""
    from soniqboom.api import stream
    monkeypatch.setattr(settings, "sid_model", "8580")
    monkeypatch.setattr(settings, "sid_model_force", False)
    cmd = stream._sid_render_cmd("sidplayfp", Path("/m/s1.sid"), 0, 60, "/tmp/o.wav")
    assert "-mn" in cmd and "-mnf" not in cmd
    monkeypatch.setattr(settings, "sid_model_force", True)
    assert "-mnf" in stream._sid_render_cmd("sidplayfp", Path("/m/s1.sid"), 0, 60, "/tmp/o.wav")
