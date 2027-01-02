# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/tracks`` and ``/api/tracks/count`` take the drill-downs' EXACT
predicates (``tracks.exact_predicates``): a genre / year / artist / album
artist / platform / composer / chip list is windowed (``offset`` / ``limit``)
and sorted on the server over the whole matching set, and ``/count`` with the
same parameters is the list's length.

* exact means exact: ``genre=Rock`` is never "Rock and Roll" (the search
  box's ``genre:`` is a word start — the search-set store is not used);
* the windows of one sort never overlap and together are the whole set, in
  the requested order (the inversion of "the params are ignored": before,
  every window was a slice of the WHOLE library);
* ``/count``'s ``visible`` agrees with the rows paged through under hidden
  duplicates, "Tracks on unavailable drives: Hide" / Mark and a restricted
  account's library access;
* a request without the new parameters answers exactly as before.
"""
from __future__ import annotations

import hashlib

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import search as search_api
from soniqboom.api import tracks as tracks_api
from soniqboom.core import availability, remote_cache, search_sets, shuffle_order
from soniqboom.core import store as store_mod
from soniqboom.core.data import ft_search_dicts
from soniqboom.core.store import TrackStore, normalise_year
from soniqboom.models.track import Track

GENRES = ["Rock", "Rock and Roll", "Pop", "Rock Opera", "Chiptune"]
FORMATS = ["SID", "ProTracker", "MP3", "FLAC"]
N = 240


def _ph(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()[:16]


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """Two local roots (A: 160 tracks, B: 80) with the genre trap ("Rock" /
    "Rock and Roll" / "Rock Opera"), years with gaps, two tracks in ten a
    hidden duplicate copy (some of them Rock), installed as THE store."""
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    s = TrackStore()
    s._aof_append = lambda *x, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(remote_cache, "_cache", remote_cache.RemoteCache(tmp_path / "rc", 512))
    availability.reset_for_tests()
    shuffle_order.clear()
    ra, rb = str(a), str(b)
    s.upsert_scan_dir(ra)
    s.upsert_scan_dir(rb)
    ids = {ra: [], rb: []}
    for i in range(N):
        root = ra if i < 160 else rb
        row = Track(id=f"id{i:03d}", path=f"{root}/d{i % 6}/t{i}.x",
                    title=f"Song {(i * 37) % N:03d}", artist=f"Artist {i % 7}",
                    album_artist=f"AA {i % 3}" if i % 2 else "",
                    album=f"Album {i % 9}", genre=[GENRES[i % 5]],
                    year=None if i % 6 == 0 else 1980 + i % 11,
                    duration=30.0 + (i * 13) % 200, format=FORMATS[i % 4],
                    composer=f"Comp {i % 4}", added_at=1000 + (i * 7) % N,
                    track_number=(i * 5) % 17 + 1, disc_number=1 + i % 3,
                    mtime=1.7e9, file_size=1000,
                    dir_hash=_ph(f"{root}/d{i % 6}"), scan_root_hash=_ph(root)).model_dump()
        row.pop("embedding")
        if i % 10 in (4, 5):                             # (a hidden duplicate copy)
            row.update(is_duplicate_primary=False, duplicate_group_id=f"g{i}")
        s.upsert_track(row)
        ids[root].append(row["id"])
    # One real duplicate group: its primary (id200) on root B, its hidden copy
    # (id005) on A — while B is unavailable the copy stands in (``swap``).
    s.update_track_fields("id200", {"duplicate_group_id": "gswap"})
    s.update_track_fields("id005", {"duplicate_group_id": "gswap"})

    class Lib:
        store = s
        root_b = rb
        ids_a, ids_b = ids[ra], ids[rb]
    yield Lib()
    availability.reset_for_tests()
    shuffle_order.clear()


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(tracks_api.router, prefix="/api")
    app.include_router(search_api.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def _get(c: httpx.AsyncClient, url: str, **params):
    r = await c.get(url, params=params)
    assert r.status_code == 200, (url, params, r.status_code, r.text[:300])
    return r.json()


async def _windows(c, step: int, **params) -> list[list[str]]:
    """Every window of the list, ``step`` rows each, until an empty one."""
    pages, off = [], 0
    while True:
        rows = await _get(c, "/api/tracks", limit=step, offset=off, **params)
        if not rows:
            return pages
        pages.append([r["id"] for r in rows])
        off += step
        assert off < 4 * N


def _matches(t: dict, key: str, val) -> bool:
    if key == "genre":
        return any(g.lower() == val.lower() for g in t.get("genre") or [])
    if key == "year":
        return normalise_year(t.get("year")) == val
    if key == "artist":
        return (t.get("artist") or "").lower() == val.lower()
    if key == "album_artist":
        return (t.get("album_artist") or "").lower() == val.lower()
    if key == "format":
        return t.get("format") == val
    raise AssertionError(key)


def _sort_key(t: dict, sort: str):
    if sort == "title":
        return (t.get("title") or "").strip().lower()
    if sort == "artist":
        return (t.get("artist") or "").strip().lower()
    if sort == "year":
        y = normalise_year(t.get("year"))
        return (y is None, y or 0)                        # (no year: after every year)
    raise AssertionError(sort)


# ── exact, not word start ────────────────────────────────────────────────────

async def test_genre_is_exact_not_a_word_start(lib):
    s = lib.store
    exact = {tid for tid, t in s._tracks.items() if _matches(t, "genre", "Rock")}
    # (the trap is real: a word-start genre match holds the other Rock genres too)
    assert s.filter_track_ids(genre_match="Rock") and set(s.filter_track_ids(
        genre_match="Rock")) > exact
    async with _client() as c:
        rows = await _get(c, "/api/tracks", genre="Rock", sort="title", limit=10000)
        got = [r["id"] for r in rows]
        assert set(got) == exact and len(got) == len(exact)
        assert all(r["genre"] == ["Rock"] for r in rows)
        cnt = await _get(c, "/api/tracks/count", genre="Rock")
        assert cnt == {"count": len(exact), "visible": len(exact)}
        # case-insensitive, still exact
        assert {r["id"] for r in await _get(c, "/api/tracks", genre="rock", limit=10000)} == exact
        assert await _get(c, "/api/tracks", genre="Roc", limit=10000) == []
        assert (await _get(c, "/api/tracks/count", genre="Roc"))["visible"] == 0


async def test_scene_facets_and_chip_lists_match_their_count(lib):
    s = lib.store
    async with _client() as c:
        for params, want in (
            ({"platform": "SID"}, {t for t, r in s._tracks.items() if r["format"] == "SID"}),
            ({"q": "chip:sid"}, {t for t, r in s._tracks.items() if r["format"] == "SID"}),
            ({"composer": "Comp 1"}, set(s.filter_track_ids(composer_is="Comp 1"))),
            ({"format": "MP3", "genre": "Pop"},
             {t for t, r in s._tracks.items() if r["format"] == "MP3" and r["genre"] == ["Pop"]}),
        ):
            assert want, params
            got = [r["id"] for r in await _get(c, "/api/tracks", limit=10000, sort="title",
                                               **params)]
            assert set(got) == want and len(got) == len(want), params
            assert (await _get(c, "/api/tracks/count", **params))["visible"] == len(want)


# ── windows: no overlap, the whole set, in order ─────────────────────────────

@pytest.mark.parametrize("sort", ["title", "year", "artist"])
@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("pred", [("genre", "Rock"), ("year", 1985), ("artist", "Artist 3"),
                                  ("album_artist", "AA 1")])
@pytest.mark.parametrize("walk", [False, True])
async def test_windows_tile_the_whole_sorted_set(lib, monkeypatch, sort, order, pred, walk):
    # ``walk``: no candidate set counts as small — the pages walk the sorted
    # index and deeper ones resume the kept walk (``store._FilterWalk``), as
    # on a big library; else the small set is sorted directly.
    if walk:
        monkeypatch.setattr(store_mod, "_SMALL_CANDIDATE_SET", 0)
    s = lib.store
    key, val = pred
    params = ({"year_min": val, "year_max": val} if key == "year" else {key: val})
    want = {tid for tid, t in s._tracks.items() if _matches(t, key, val)}
    assert len(want) > 7
    async with _client() as c:
        pages = await _windows(c, 7, sort=sort, order=order, **params)
        flat = [tid for p in pages for tid in p]
        # no window shares a row with another; together they are the whole set
        for i, p in enumerate(pages):
            for q in pages[i + 1:]:
                assert not set(p) & set(q), (sort, order, pred)
        assert len(flat) == len(set(flat)) == len(want) and set(flat) == want
        # in the requested order across window borders
        keys = [_sort_key(s._tracks[tid], sort) for tid in flat]
        assert keys == sorted(keys, reverse=(order == "desc")), (sort, order, pred)
        # one big page is the same order
        big = [r["id"] for r in await _get(c, "/api/tracks", limit=10000, sort=sort,
                                           order=order, **params)]
        assert big == flat
        cnt = await _get(c, "/api/tracks/count", **params)
        assert cnt["visible"] == len(flat)


async def test_a_deep_window_resumes_and_a_jump_matches_the_walk(lib, monkeypatch):
    # A window jumped to directly is the same rows as the one reached page by
    # page (the index walk, as on a big library: no set counts as small).
    monkeypatch.setattr(store_mod, "_SMALL_CANDIDATE_SET", 0)
    async with _client() as c:
        whole = [r["id"] for r in await _get(c, "/api/tracks", limit=10000, genre="Pop",
                                             sort="title", order="desc")]
        jump = [r["id"] for r in await _get(c, "/api/tracks", limit=5, offset=30,
                                            genre="Pop", sort="title", order="desc")]
        assert jump == whole[30:35]
        # a different filter right after: its own rows (no reuse of the walk)
        other = [r["id"] for r in await _get(c, "/api/tracks", limit=5, offset=30,
                                             genre="Chiptune", sort="title", order="desc")]
        assert not set(other) & set(whole)


# ── list and count agree under every exclusion ──────────────────────────────

@pytest.mark.parametrize("mode", ["show", "mark", "hide"])
@pytest.mark.parametrize("dedup", [False, True])
@pytest.mark.parametrize("walk", [False, True])
async def test_count_is_the_number_of_rows_paged(lib, monkeypatch, mode, dedup, walk):
    if walk:
        monkeypatch.setattr(store_mod, "_SMALL_CANDIDATE_SET", 0)
    s = lib.store
    s.set_scan_dir_status(lib.root_b, "unavailable")
    s.set_config(availability.MODE_KEY, mode)
    s.set_config("filter_duplicates", dedup)
    every = {tid for tid, t in s._tracks.items() if _matches(t, "genre", "Rock")}
    want = {tid for tid in every
            if (mode != "hide" or tid in lib.ids_a)
            and (not dedup or s._tracks[tid].get("is_duplicate_primary", True))}
    if dedup and mode != "show":                        # (the stand-in for id200)
        assert {"id005", "id200"} <= every
        want = (want - {"id200"}) | {"id005"}
    assert (want != every) == (dedup or mode == "hide")  # (something is left out)
    async with _client() as c:
        cnt = await _get(c, "/api/tracks/count", genre="Rock")
        assert cnt["visible"] == len(want)
        assert cnt["count"] == len(every)                # (before Hide / hidden copies)
        flat = [tid for p in await _windows(c, 6, genre="Rock", sort="year") for tid in p]
        assert len(flat) == len(set(flat)) == cnt["visible"] and set(flat) == want
        rows = await _get(c, "/api/tracks", genre="Rock", limit=10000)
        offline = {r["id"] for r in rows if r.get("offline")}
        assert offline == (want & set(lib.ids_b) if mode == "mark" else set())
        # the play queue's pages (``playable=1``) reach the same rows that can play
        got, off = [], 0
        for _ in range(60):
            page = await _get(c, "/api/tracks", playable=1, limit=7, offset=off,
                              genre="Rock", sort="title")
            got += [r["id"] for r in page["tracks"]]
            off = page["next_offset"]
            if page["ended"]:
                break
        playable = want - (set(lib.ids_b) if mode != "show" else set())
        assert len(got) == len(set(got)) and set(got) == playable
        # and the shuffle of the same filter deals the same set (show: the list's)
        if mode == "show":
            sh = await _get(c, "/api/tracks/shuffled", seed=3, limit=500, genre="Rock")
            assert {t["id"] for t in sh["tracks"]} == want == set(flat)


@pytest.mark.parametrize("unplay", ["mark", "hide"])
async def test_count_agrees_with_cant_play_hide(lib, monkeypatch, unplay):
    # "Tracks that can't be played: Hide" leaves the broken tracks out of the
    # list and the count alike (Mark: listed, counted).
    from soniqboom.core import skip_rules
    monkeypatch.setattr(skip_rules, "_STALE_OK_S", 0.0)
    monkeypatch.setattr(skip_rules, "_BACKGROUND", False)
    skip_rules.reset_for_tests()
    s = lib.store
    rock = sorted(tid for tid, t in s._tracks.items() if _matches(t, "genre", "Rock"))
    broken = set(rock[:4])
    for tid in broken:
        s.update_track_fields(tid, {"health": "broken"})
    s.set_config(availability.UNPLAY_KEY, unplay)
    want = set(rock) - (broken if unplay == "hide" else set())
    try:
        async with _client() as c:
            cnt = await _get(c, "/api/tracks/count", genre="Rock")
            flat = [tid for p in await _windows(c, 5, genre="Rock", sort="title") for tid in p]
            assert len(flat) == len(set(flat)) == cnt["visible"] and set(flat) == want
            assert cnt["count"] == len(rock)
    finally:
        skip_rules.reset_for_tests()


# ── old callers: unchanged ──────────────────────────────────────────────────

async def test_requests_without_the_new_parameters_are_unchanged(lib):
    s = lib.store
    s.set_config("filter_duplicates", True)
    async with _client() as c:
        for params in ({"limit": 50}, {"limit": 13, "offset": 26, "sort": "title"},
                       {"limit": 40, "format": "SID", "sort": "year", "order": "desc"},
                       {"limit": 40, "untagged": "album_artist"},
                       # (an empty value is "not given")
                       {"limit": 50, "genre": "", "q": ""}):
            r = await c.get("/api/tracks", params=params)
            assert r.status_code == 200
            fmt = params.get("format")
            old = await ft_search_dicts(
                f"@format:{{{fmt}}}" if fmt else "*", limit=params["limit"],
                offset=params.get("offset", 0), sort_by=params.get("sort"),
                sort_order=params.get("order"), exclude=availability.hidden(s),
                untagged=params.get("untagged"),
                swap=availability.primary_swap(s, dedup=True))
            assert r.content == tracks_api.json_bytes(availability.mark_rows(old, s)), params
        cnt = await _get(c, "/api/tracks/count")
        assert cnt == {"count": N, "visible": s.visible_track_count(primary_only=True)}
    # the direct callers' signature: no new argument needed
    body = await tracks_api.count_tracks()
    assert body == cnt


# ── /api/search/filter?fields=list ──────────────────────────────────────────

async def test_search_filter_fields_list_drops_the_unread_fields(lib):
    async with _client() as c:
        full = await _get(c, "/api/search/filter", genre="Pop", limit=50)
        lean = await _get(c, "/api/search/filter", genre="Pop", limit=50, fields="list")
        assert [r["id"] for r in full] == [r["id"] for r in lean] and full
        assert all("dir_hash" in r for r in full)
        assert all(not (search_sets.LIST_DROP & r.keys()) for r in lean)
        assert [{k: v for k, v in r.items() if k not in search_sets.LIST_DROP}
                for r in full] == lean
        page = await _get(c, "/api/search/filter", genre="Pop", limit=50, fields="list",
                          playable=1)
        assert [r["id"] for r in page["tracks"]] == [r["id"] for r in full]
        assert all(not (search_sets.LIST_DROP & r.keys()) for r in page["tracks"])
        # (the scene branch too)
        lean = await _get(c, "/api/search/filter", platform="SID", limit=50, fields="list")
        assert lean and all(not (search_sets.LIST_DROP & r.keys()) for r in lean)
