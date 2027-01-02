# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/search/filter?order=album``: an album's tracks in album order —
disc, track number (none: first, as the desktop's album page sorted them),
title, path — for the phone's album page and the queue it plays, in every
page window and the play queue's ``playable=1`` pages.  Before, ``order``
took ``platform`` / ``compo`` only (``album`` → 422) and the phone listed and
played an album in the library's order."""
from __future__ import annotations

import copy

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import search as search_api
from soniqboom.core import availability
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

# (id, disc, track, title) — added in an order unlike the album's
ALBUM = [
    ("a", 2, 1, "Disc Two Opener"),
    ("b", 1, 10, "Ten"),
    ("c", 1, 2, "Two"),
    ("d", 2, 3, "Disc Two Third"),
    ("e", None, None, "Hidden Intro"),         # (no numbers: first)
    ("f", 1, 2, "another Two"),                # (same disc + track: by title, case-folded)
    ("g", 1, 1, "One"),
]
WANT = ["e", "g", "f", "c", "b", "a", "d"]


@pytest.fixture
def store(monkeypatch):
    s = TrackStore()
    s._aof_append = lambda *x, **k: None
    rows = []
    for n, (tid, disc, trk, title) in enumerate(ALBUM):
        rows.append({"id": tid, "path": f"/m/Album/{tid}.flac", "title": title,
                     "artist": "Band", "album_artist": "Band", "album": "Double",
                     "scene_group": "Crew", "format": "FLAC", "genre": ["Rock"],
                     "disc_number": disc, "track_number": trk, "added_at": 5000 - n * 10})
    # another album by the band, and a track of another band on an album of that name
    rows.append({"id": "x", "path": "/m/Other/x.flac", "title": "Elsewhere", "artist": "Band",
                 "album_artist": "Band", "album": "Single", "format": "FLAC",
                 "disc_number": 1, "track_number": 1, "added_at": 1})
    rows.append({"id": "y", "path": "/m/Other/y.flac", "title": "Cover", "artist": "Other",
                 "album_artist": "Other", "album": "Double", "format": "FLAC",
                 "disc_number": 1, "track_number": 1, "added_at": 2})
    s.upsert_tracks_batch(copy.deepcopy(rows))
    monkeypatch.setattr(store_mod, "_store", s)
    availability.reset_for_tests()
    yield s
    availability.reset_for_tests()


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(search_api.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def _ids(c, **params) -> list[str]:
    r = await c.get("/api/search/filter", params=params)
    assert r.status_code == 200, (params, r.status_code, r.text[:300])
    body = r.json()
    return [t["id"] for t in (body["tracks"] if isinstance(body, dict) else body)]


async def test_album_order_over_discs_and_numbers(store):
    async with _client() as c:
        # (the library's order is not the album's: the test would pass by accident)
        assert await _ids(c, album_artist="Band", album="Double", limit=50) != WANT
        assert await _ids(c, album_artist="Band", album="Double", order="album",
                          limit=50) == WANT
        assert await _ids(c, artist="Band", album="Double", order="album", limit=50) == WANT
        # windows of it
        got = []
        for off in range(0, 9, 3):
            got += await _ids(c, album_artist="Band", album="Double", order="album",
                              limit=3, offset=off)
        assert got == WANT
        # the play queue's pages, in the same order
        got, off = [], 0
        for _ in range(10):
            r = await c.get("/api/search/filter", params=dict(
                album_artist="Band", album="Double", order="album", playable=1, limit=2,
                offset=off))
            page = r.json()
            got += [t["id"] for t in page["tracks"]]
            off = page["next_offset"]
            if page["ended"]:
                break
        assert got == WANT
        # a queue re-anchoring after a track (``after=``) goes on in album order
        for anchor in WANT[:-1]:
            r = await c.get("/api/search/filter", params=dict(
                album_artist="Band", album="Double", order="album", playable=1, limit=3,
                after=anchor))
            nxt = WANT.index(anchor) + 1
            assert [t["id"] for t in r.json()["tracks"]] == WANT[nxt:nxt + 3], anchor
        # with the lean rows too
        assert await _ids(c, album_artist="Band", album="Double", order="album",
                          fields="list", limit=50) == WANT
        # the album by name alone: every band's tracks, album by album (the
        # other band's album after this one — never its 1-1 among disc 1)
        assert await _ids(c, album="Double", order="album", limit=50) == WANT + ["y"]
        # the scene branch's predicates take it as well (a scene group's album)
        assert await _ids(c, scene_group="Crew", album="Double", order="album",
                          limit=50) == WANT


async def test_album_order_with_hidden_copies(store):
    # Duplicates hidden: the album's hidden copy is left out, the order holds.
    store.update_track_fields("f", {"is_duplicate_primary": False,
                                    "duplicate_group_id": "gf"})
    store.update_track_fields("c", {"duplicate_group_id": "gf"})
    store.set_config("filter_duplicates", True)
    async with _client() as c:
        assert await _ids(c, album_artist="Band", album="Double", order="album",
                          limit=50) == [i for i in WANT if i != "f"]


async def test_order_still_refuses_an_unknown_value(store):
    async with _client() as c:
        r = await c.get("/api/search/filter", params={"album": "Double", "order": "disc"})
        assert r.status_code == 422


def _row(tid, path, artist, album, trk, *, aa="", disc=None, title=None, n=0):
    return {"id": tid, "path": path, "title": title or tid, "artist": artist, "album_artist": aa,
            "album": album, "format": "MP3", "disc_number": disc, "track_number": trk,
            "added_at": 9000 - n}


@pytest.fixture
def same_name(monkeypatch):
    """"Greatest Hits" three times — Queen and ABBA without an album artist,
    each in a folder of its own, Elvis with one — and a compilation
    ("Mayday") of four artists in one folder (CD1 / CD2), added in an order
    that interleaves them."""
    s = TrackStore()
    s._aof_append = lambda *x, **k: None
    rows = []
    for k in (1, 2, 3):
        rows.append(_row(f"a{k}", f"/m/ABBA/Greatest Hits/a{k}.mp3", "ABBA", "Greatest Hits", k, disc=1))
        rows.append(_row(f"q{k}", f"/m/Queen/Greatest Hits/q{k}.mp3", "Queen", "Greatest Hits", k, disc=1))
    for k in (1, 2):
        rows.append(_row(f"e{k}", f"/m/Elvis/Greatest Hits/e{k}.mp3", "Elvis", "Greatest Hits", k,
                         aa="Elvis"))
    for d, k, who in ((2, 1, "DJ C"), (1, 2, "DJ B"), (1, 1, "DJ A"), (2, 2, "DJ D")):
        rows.append(_row(f"m{d}{k}", f"/m/Comp/Mayday/CD{d}/{k}.mp3", who, "Mayday", k))
    # a compilation partly tagged: tracks 1, 3, 4 with album artist "Various
    # Artists", track 2 without (one album: 1, 2, 3, 4)
    for k, who, aa in ((4, "P D", "Various Artists"), (2, "P B", ""), (3, "P C", "Various Artists"),
                       (1, "P A", "Various Artists")):
        rows.append(_row(f"p{k}", f"/m/Comp/Party/{k}.mp3", who, "Party", k, aa=aa))
    # two artists' albums of one name in one flat folder, numbers clashing:
    # artist by artist, each 1, 2
    for k, who in ((1, "Yes"), (2, "Rush"), (2, "Yes"), (1, "Rush")):
        rows.append(_row(f"{who[0].lower()}{k}", f"/m/Flat/{who}-{k}.mp3", who, "Live", k))
    for n, r in enumerate(rows):
        r["added_at"] = 9000 - n
    s.upsert_tracks_batch(copy.deepcopy(rows))
    monkeypatch.setattr(store_mod, "_store", s)
    availability.reset_for_tests()
    yield s
    availability.reset_for_tests()


async def test_same_named_albums_never_interleave(same_name):
    async with _client() as c:
        # (the library's order interleaves them: the test would pass by accident)
        lib = await _ids(c, album="Greatest Hits", limit=50)
        assert lib[:2] in (["a1", "q1"], ["q1", "a1"])
        # album by album (ABBA, Elvis, Queen), each 1, 2, 3 — in every window
        want = ["a1", "a2", "a3", "e1", "e2", "q1", "q2", "q3"]
        assert await _ids(c, album="Greatest Hits", order="album", limit=50) == want
        got = []
        for off in range(0, 8, 3):
            got += await _ids(c, album="Greatest Hits", order="album", limit=3, offset=off)
        assert got == want
        # one album of the name, asked by its artist / album artist: itself, in order
        assert await _ids(c, album="Greatest Hits", artist="Queen", order="album") == ["q1", "q2", "q3"]
        assert await _ids(c, album="Greatest Hits", album_artist="Elvis", order="album") == ["e1", "e2"]


async def test_a_compilation_stays_one_album_in_disc_order(same_name):
    # (four artists, no album artist, one album folder over CD1 / CD2: one
    # album — disc 1 before disc 2, not artist by artist)
    async with _client() as c:
        assert await _ids(c, album="Mayday", order="album") == ["m11", "m12", "m21", "m22"]


async def test_a_partly_tagged_album_stays_one_album(same_name):
    # (one folder, one track without the album artist the others carry: one
    # album in its numbers — not that track apart, before or after the rest)
    async with _client() as c:
        assert await _ids(c, album="Party", order="album") == ["p1", "p2", "p3", "p4"]


async def test_two_albums_of_a_name_in_one_folder_stay_apart(same_name):
    # (their track numbers clash: two albums there — artist by artist)
    async with _client() as c:
        assert await _ids(c, album="Live", order="album") == ["r1", "r2", "y1", "y2"]
