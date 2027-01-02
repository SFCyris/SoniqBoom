# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""R1 wave 3 — the Subsonic song memo on every song-listing route.

Only the store's own track dict is memoised (``_track_to_song`` keeps an
entry when ``store.get_track(id) is t``), so a route that maps a copy is
mapped cold on every request.  Held here: a sweep of the song-listing routes
(a smart playlist included) maps only store dicts; the smart playlist's body
equals the old copy-mapped one byte for byte (XML and JSON), and a second
request builds no song; the ``TrackMeta`` round-trip a smart playlist's
results go through changes no song field for any mapper shape.
"""
from __future__ import annotations

from soniqboom.api import subsonic as S
from soniqboom.core.data import TrackMeta

from test_subsonic_parity import env  # noqa: F401 — fixture
from test_subsonic_pipeline import _USER, _user_state, lib  # noqa: F401


def _metas(st, ids):
    out = []
    for tid in ids:
        d = {k: v for k, v in st.get_track(tid).items()
             if k in TrackMeta.model_fields and k != "embedding"}
        out.append(TrackMeta(**d))
    return out


def _smart(env, monkeypatch):
    """A smart playlist over every track; ``run_search`` returns TrackMeta
    models, as ``data.ft_search`` does."""
    import soniqboom.api.search as search_mod
    ids = sorted(env.store._tracks)

    async def _run(q, limit=500, uid=None):
        return _metas(env.store, ids)[:limit]
    monkeypatch.setattr(search_mod, "run_search", _run)
    env.store.create_playlist("sp1", "Smart", owner_user_id=env.user.id, query="a")
    return ids


def test_song_routes_map_only_store_dicts(env, monkeypatch):
    _smart(env, monkeypatch)
    real = S._track_to_song
    seen: dict[str, int] = {}
    copies: list[tuple[str, str]] = []
    cur = [""]

    def _spy(t, ctx=None):
        seen[cur[0]] = seen.get(cur[0], 0) + 1
        if ctx is not None and ctx.store.get_track(t["id"]) is not t:
            copies.append((cur[0], t["id"]))
        return real(t, ctx)
    monkeypatch.setattr(S, "_track_to_song", _spy)
    env.folder_albums(True)
    song0 = env.ok("getRandomSongs.view", size=50)["randomSongs"]["song"][0]["id"]
    env.ok("star.view", id=song0)
    alb = env.ok("getAlbumList2.view", type="newest", size=50)["albumList2"]["album"]
    calls = [("getRandomSongs.view", {"size": 50}), ("getRandomSongs.view", {"genre": "Rock"}),
             ("search3.view", {"query": "a"}), ("search2.view", {"query": "a"}),
             ("getStarred.view", {}), ("getStarred2.view", {}),
             ("getSongsByGenre.view", {"genre": "Rock"}), ("getTopSongs.view", {"artist": "Queen"}),
             ("getSimilarSongs2.view", {"id": song0}), ("getSong.view", {"id": song0}),
             ("getPlaylist.view", {"id": "sp1"})]
    calls += [("getAlbum.view", {"id": a["id"]}) for a in alb]
    calls += [("getMusicDirectory.view", {"id": a["id"]}) for a in alb]
    for m, p in calls:
        cur[0] = m
        assert env.client.get(f"/rest/{m}", params=p).status_code == 200
    assert seen.get("getPlaylist.view", 0) >= 3, seen        # not vacuous
    assert len(seen) >= 8, seen
    assert copies == [], copies


def test_smart_playlist_hits_the_memo_with_identical_bytes(env, monkeypatch):
    ids = _smart(env, monkeypatch)
    for fmt in ("xml", "json"):
        S._song_memo_clear()
        params = {"id": "sp1", "f": fmt}
        first = env.client.get("/rest/getPlaylist.view", params=params).content
        built = []
        real = S._song_static
        monkeypatch.setattr(S, "_song_static",
                            lambda t, c: built.append(t["id"]) or real(t, c))
        second = env.client.get("/rest/getPlaylist.view", params=params).content
        monkeypatch.setattr(S, "_song_static", real)
        assert second == first and built == [], (fmt, built)
        # The old mapping (the TrackMeta copies) gives the same bytes.
        S._song_memo_clear()
        ctx = S._song_ctx(env.store, env.user)
        old = [S._track_to_song(m.model_dump(), ctx) for m in _metas(env.store, ids)]
        new = [S._track_to_song(env.store.get_track(i), ctx) for i in ids]
        assert S._ok({"e": old}, fmt=fmt).body == S._ok({"e": new}, fmt=fmt).body


def test_trackmeta_round_trip_changes_no_song_field(lib):
    """Every mapper shape (folder albums off and on): the song from a
    ``TrackMeta`` copy serialises like the song from the store dict."""
    _user_state()
    checked = 0
    for fa in (False, True):
        lib.set_config("subsonic_folder_albums", fa)
        S._song_memo_clear()
        ctx = S._song_ctx(lib, _USER)
        for tid, t in lib._tracks.items():
            d = {k: v for k, v in t.items() if k in TrackMeta.model_fields and k != "embedding"}
            try:
                m = TrackMeta(**d).model_dump()
            except ValueError:
                continue          # (a NaN added_at fails validation: never a search result)
            for fmt in ("xml", "json"):
                a = S._ok({"song": [S._track_to_song(m, ctx)]}, fmt=fmt).body
                b = S._ok({"song": [S._track_to_song(t, ctx)]}, fmt=fmt).body
                assert a == b, (tid, fmt, a[:300], b[:300])
            checked += 1
    assert checked >= 20


def test_smart_playlist_warm_budget(env, monkeypatch):
    """500 songs (the smart-playlist cap): a warm getPlaylist (memo hit) is
    well under a cold one (memo cleared before each run).  Best of 3; a
    ratio, so it holds under a loaded parallel suite."""
    import time
    from test_subsonic_parity import _tr
    env.store.upsert_tracks_batch([
        _tr(store=env.store, tid=f"s{i:04d}", title=f"Song {i}", artist=f"Band {i % 40}",
            album=f"LP {i % 60}", genre=["Rock"], added=100 + i, track_number=i % 12 + 1)
        for i in range(500)])
    _smart(env, monkeypatch)
    params = {"id": "sp1", "f": "xml"}

    def _req():
        t0 = time.perf_counter()
        r = env.client.get("/rest/getPlaylist.view", params=params)
        assert r.status_code == 200
        return time.perf_counter() - t0

    def _cold():
        S._song_memo_clear()
        return _req()
    cold = min(_cold() for _ in range(3))
    _req()
    warm = min(_req() for _ in range(3))
    print(f"getPlaylist smart 500 xml: cold {cold * 1e3:.1f} ms, warm {warm * 1e3:.1f} ms")
    assert warm < cold * 0.8, (cold, warm)
