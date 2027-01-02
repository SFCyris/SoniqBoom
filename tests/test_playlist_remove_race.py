# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""R1 U3: removing playlist tracks with Undo — the server side.

The desktop removes a track at once and offers Undo, which re-reads the
playlist and saves it back in the old order (PUT, the reorder path).  Two fast
removals arrive as two DELETEs at nearly the same time: each read-modify-write
of the playlist has no suspension point between its read and its write, so
neither undoes the other (no lost update), and the Undo's PUT then restores the
exact order — subsong entries included.  (The client sends removals and Undos
one at a time, in order: tests/js/playlist_remove_undo.test.mjs.)
"""
from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import playlist as playlist_api
from soniqboom.api import users as users_api
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore
from soniqboom.models.track import Track


@pytest.fixture
def pl(monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    ids = []
    for i in range(6):
        path = f"/music/t{i}.mod"
        row = Track(id=str(uuid.uuid5(uuid.NAMESPACE_URL, path)), path=path, title=f"T{i}",
                    duration=100.0, format="ProTracker", mtime=1.7e9, file_size=1000).model_dump()
        row.pop("embedding", None)
        s.upsert_track(row)
        ids.append(row["id"])
    entries = [ids[0], ids[1], {"id": ids[2], "subsong": 3}, ids[3], ids[4], ids[5]]
    s.create_playlist("p1", "Mix", track_ids=entries)
    monkeypatch.setattr(playlist_api, "_can_read", lambda p, u: True)
    monkeypatch.setattr(playlist_api, "_can_write", lambda p, u: True)
    app = FastAPI()
    app.include_router(playlist_api.router, prefix="/api")
    app.dependency_overrides[users_api.listener_uid] = lambda: "u1"
    app.dependency_overrides[users_api.current_user] = lambda: None
    return app, s, entries


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.asyncio
async def test_two_concurrent_deletes_both_land_and_the_undo_put_restores_the_order(pl):
    app, s, entries = pl
    async with _client(app) as c:
        r1, r2 = await asyncio.gather(
            c.request("DELETE", "/api/playlists/p1/tracks", json={"track_ids": [entries[1]]}),
            c.request("DELETE", "/api/playlists/p1/tracks", json={"track_ids": [entries[2]]}),
        )
        assert r1.status_code == r2.status_code == 200
        assert s.get_playlist("p1")["track_ids"] == [entries[0], entries[3], entries[4], entries[5]]
        # The Undo: the list as read now, the two entries back at their places.
        now = (await c.get("/api/playlists/p1")).json()["tracks"]
        back = [t["id"] if "subsong" not in t else {"id": t["id"], "subsong": t["subsong"]} for t in now]
        back[1:1] = [entries[1], entries[2]]
        r = await c.put("/api/playlists/p1", json={"track_ids": back})
        assert r.status_code == 200
    assert s.get_playlist("p1")["track_ids"] == entries
