# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/search/names``: the artists and albums a search's words name
(the desktop search's Artists / Albums rows, its preview, the phone search).

* a word start, case and accents folded ("beat" → The Beatles, "BJO" → Björk,
  never "eatles");
* the Artists / Albums views' mode: hidden duplicates, "Tracks on unavailable
  drives: Hide" and the account's library access leave names out (the
  restricted-account probe is in test_library_access_routes.py);
* ``limit`` per list; the name itself first;
* an album name stands for each album it is — by album artist, a compilation
  folder without album artist (one row, the album opened whole), an artist's
  own — each with the track the Album link opens it by;
* a signed-in account only.
"""
from __future__ import annotations

import hashlib

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import library as library_api
from soniqboom.api import search as search_api
from soniqboom.api import users as users_api
from soniqboom.core import availability, remote_cache, shuffle_order
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore
from soniqboom.models.track import Track


def _ph(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()[:16]


def _row(tid, path, **kw):
    d = Track(id=tid, path=path, title=kw.pop("title", tid), duration=60.0, format="MP3",
              mtime=1.7e9, file_size=1000, dir_hash=_ph(path.rsplit("/", 1)[0]),
              **kw).model_dump()
    d.pop("embedding")
    return d


@pytest.fixture
def lib(tmp_path, monkeypatch):
    a, b = str(tmp_path / "A"), str(tmp_path / "B")
    s = TrackStore()
    s._aof_append = lambda *x, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(remote_cache, "_cache", remote_cache.RemoteCache(tmp_path / "rc", 512))
    monkeypatch.setattr(library_api, "_AGG_CACHE", {})
    monkeypatch.setattr(library_api, "_AGG_ETAGS", {})
    availability.reset_for_tests()
    shuffle_order.clear()
    s.upsert_scan_dir(a)
    s.upsert_scan_dir(b)
    rows = []
    # The Beatles: an album of their own (folder of one artist, no album artist).
    for i in range(4):
        rows.append(_row(f"bt{i}", f"{a}/Beatles/Abbey Road/{i}.mp3", artist="The Beatles",
                         album="Abbey Road", track_number=i + 1))
    rows.append(_row("bj0", f"{a}/Bjork/Debut/0.mp3", artist="Björk", album="Debut"))
    rows.append(_row("bj1", f"{a}/Bjork/Debut/1.mp3", artist="Björk", album="Debut"))
    # A compilation without album artist: one folder, several artists, two discs.
    for i in range(6):
        disc = "CD1" if i < 3 else "CD2"
        rows.append(_row(f"cp{i}", f"{a}/Mayday Hits/{disc}/{i}.mp3", artist=f"Raver {i}",
                         album="Mayday Hits", track_number=i % 3 + 1))
    # "Greatest Hits": two artists' own albums (album artist set) + the compilation trap.
    for i in range(3):
        rows.append(_row(f"ga{i}", f"{a}/Alpha/GH/{i}.mp3", artist="Alpha Band",
                         album_artist="Alpha Band", album="Greatest Hits"))
    for i in range(2):
        rows.append(_row(f"gb{i}", f"{a}/Beta/GH/{i}.mp3", artist="Beta Crew",
                         album="Greatest Hits"))
    # Two artists' "Best Of" in ONE flat folder, track numbers colliding: two
    # albums (the Album link opens each artist's own), not a compilation.
    for i in range(3):
        rows.append(_row(f"lg{i}", f"{a}/Loose/g{i}.mp3", artist="Gamma", album="Best Of",
                         track_number=i + 1))
        rows.append(_row(f"ld{i}", f"{a}/Loose/d{i}.mp3", artist="Delta", album="Best Of",
                         track_number=i + 1))
    # …and one more Gamma "Best Of" track in a folder of his own: the Album link
    # from a Loose track lists all four (one row, opened by a Loose track).
    rows.append(_row("lg9", f"{a}/Gamma/Best/9.mp3", artist="Gamma", album="Best Of",
                     track_number=9))
    # "Live" by Xeno: three tracks with album artist Xeno, two without in
    # another folder — one album to the Album link (five tracks).
    for i in range(3):
        rows.append(_row(f"xa{i}", f"{a}/Xeno/Live/{i}.mp3", artist="Xeno", album_artist="Xeno",
                         album="Live At Xeno", track_number=i + 1))
    for i in range(2):
        rows.append(_row(f"xb{i}", f"{a}/Xeno/Live extra/{i}.mp3", artist="Xeno",
                         album="Live At Xeno", track_number=i + 4))
    # Names the words must NOT match (inside a word only).
    rows.append(_row("x0", f"{a}/x/0.mp3", artist="Seatles Beatbox", album="Repeat"))
    rows.append(_row("x1", f"{a}/x/1.mp3", artist="Heartbeat", album="Upbeat"))
    # On drive B only (hidden when B is unavailable in Hide mode).
    rows.append(_row("bo0", f"{b}/o/0.mp3", artist="Beat Offline", album="Beat Offline LP"))
    # A hidden duplicate copy: its album exists only through the copy.
    dup = _row("dp0", f"{a}/d/0.mp3", artist="Beat Copy", album="Beat Copy Album",
               duplicate_group_id="g1")
    dup["is_duplicate_primary"] = False
    rows.append(dup)
    rows.append(_row("dp1", f"{a}/e/0.mp3", artist="Beat Copy", album="Other",
                     duplicate_group_id="g1"))
    # Many "Beat N" artists for the limit.
    for i in range(10):
        rows.append(_row(f"bn{i}", f"{a}/n/{i}.mp3", artist=f"Beat {i:02d}", album=f"Beats {i:02d}"))
    for r in rows:
        r["scan_root_hash"] = _ph(b if r["path"].startswith(b + "/") else a)
        s.upsert_track(r)

    class Lib:
        store = s
        root_b = b
    yield Lib()
    availability.reset_for_tests()
    shuffle_order.clear()


def _client(signed_in=True) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(search_api.router, prefix="/api")
    app.dependency_overrides[users_api.current_user] = (
        (lambda: object()) if signed_in else (lambda: None))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def _names(q, **params):
    async with _client() as c:
        r = await c.get("/api/search/names", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _artists(j):
    return [r["artist"] for r in j["artists"]]


async def test_word_start_case_and_accent_folded(lib):
    assert _artists(await _names("beatl")) == ["The Beatles"]
    assert _artists(await _names("THE BEA")) == ["The Beatles"]
    assert _artists(await _names("bjo")) == ["Björk"]
    assert _artists(await _names("björk")) == ["Björk"]
    # inside a word is no match: "eatles" / "eat" start no word of The Beatles,
    # Heartbeat, Seatles Beatbox's "eat…" is no word start
    assert await _names("eatles") == {"artists": [], "albums": []}
    assert "Heartbeat" not in _artists(await _names("beat", limit=20))
    albums = [r["album"] for r in (await _names("beat", limit=20))["albums"]]
    assert "Upbeat" not in albums and "Repeat" not in albums
    # every word must start a word of the name
    assert _artists(await _names("the beatbox")) == []
    assert _artists(await _names("beatbox sea")) == ["Seatles Beatbox"]


async def test_operators_exclusions_and_short_text_are_left_out(lib):
    assert _artists(await _names("year:>1990 beatl")) == ["The Beatles"]
    assert _artists(await _names('artist:"x" beatl -live')) == ["The Beatles"]
    assert await _names("b") == {"artists": [], "albums": []}
    assert await _names("year:2000") == {"artists": [], "albums": []}


async def test_limit_and_rank(lib):
    j = await _names("beat", limit=3)
    assert len(j["artists"]) == 3 and len(j["albums"]) <= 3
    # The name that IS the words comes first, then the names starting with them
    # (the most tracks first), then names where a later word starts with them.
    j = await _names("beat 03", limit=20)
    assert _artists(j)[0] == "Beat 03"
    # (starting with the words: the most tracks first, then A–Z; a later word
    # starting with them after those, again the most tracks first)
    assert _artists(await _names("beat", limit=20)) == [
        "Beat Copy", *[f"Beat {i:02d}" for i in range(10)], "Beat Offline",
        "The Beatles", "Seatles Beatbox"]
    async with _client() as c:
        assert (await c.get("/api/search/names", params={"q": "beat", "limit": 0})).status_code == 422
        assert (await c.get("/api/search/names", params={"q": "beat", "limit": 21})).status_code == 422


async def test_an_album_without_album_artist(lib):
    # A compilation folder (several artists, disc folders): ONE row, opened whole.
    j = await _names("mayday")
    assert len(j["albums"]) == 1
    al = j["albums"][0]
    assert al["album"] == "Mayday Hits" and al["compilation"] is True
    assert al["artist"] == "" and al["album_artist"] == "" and al["count"] == 6
    assert al["of"]["album_artist"] == "" and al["of"]["path"].endswith(".mp3")
    assert al["of"]["id"] == al["track_id"] and al["of"]["id"].startswith("cp")
    # An artist's own album without album artist: by that artist.
    al = (await _names("abbey"))["albums"]
    assert [(a["album"], a["artist"], a["compilation"], a["count"]) for a in al] == [
        ("Abbey Road", "The Beatles", False, 4)]


async def test_one_name_several_albums(lib):
    al = (await _names("greatest"))["albums"]
    got = {(a["artist"], a["album_artist"], a["count"]) for a in al}
    assert got == {("Alpha Band", "Alpha Band", 3), ("Beta Crew", "", 2)}
    assert [a["count"] for a in al] == [3, 2]                 # (the largest first)
    beta = next(a for a in al if a["artist"] == "Beta Crew")
    assert beta["of"]["artist"] == "Beta Crew" and beta["of"]["id"].startswith("gb")


async def test_two_albums_of_a_name_in_one_folder(lib):
    al = (await _names("best of"))["albums"]
    assert sorted((a["artist"], a["compilation"], a["count"]) for a in al) == [
        ("Delta", False, 3), ("Gamma", False, 4)]
    # (Gamma's row opens by a track in the shared folder: the Album link then
    # lists his tracks of the name in both folders — the row's four)
    gamma = next(a for a in al if a["artist"] == "Gamma")
    assert gamma["of"]["id"].startswith("lg") and gamma["of"]["id"] != "lg9"


async def test_an_artists_album_with_and_without_album_artist_is_one(lib):
    al = (await _names("live at"))["albums"]
    assert [(a["artist"], a["album_artist"], a["count"]) for a in al] == [("Xeno", "", 5)]
    assert al[0]["of"]["album_artist"] == "" and al[0]["of"]["id"].startswith("xb")


async def test_hidden_duplicates_and_unavailable_drives_are_left_out(lib):
    s = lib.store
    # Duplicates shown: the copy's album is there.
    assert "Beat Copy Album" in [a["album"] for a in (await _names("beat copy"))["albums"]]
    s.set_config("filter_duplicates", True)
    library_api._AGG_CACHE.clear()
    j = await _names("beat copy")
    assert "Beat Copy Album" not in [a["album"] for a in j["albums"]]
    assert _artists(j) == ["Beat Copy"]                     # (still on its primary)
    assert all(a["count"] == 1 for a in j["albums"])
    # Unavailable drive, Hide: its names go; Show: they stay.
    s.set_scan_dir_status(lib.root_b, "unavailable")
    s.set_config(availability.MODE_KEY, "show")
    library_api._AGG_CACHE.clear()
    assert _artists(await _names("beat off")) == ["Beat Offline"]
    s.set_config(availability.MODE_KEY, "hide")
    library_api._AGG_CACHE.clear()
    assert await _names("beat off") == {"artists": [], "albums": []}


async def test_signed_in_only(lib):
    async with _client(signed_in=False) as c:
        r = await c.get("/api/search/names", params={"q": "beatl"})
    assert r.status_code == 401
