# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""R1 protocol performance (P2: Subsonic song XML fragments; P8: DLNA Browse
memos on the event loop).

P2 — a memo-backed song (``subsonic._MemoSong``) is written from cached XML
fragments (head attributes, tail attributes, children) plus the caller's own
attributes.  Held here: byte identity against the ElementTree reference cold
and warm (different tracks each), invalidation by a tag edit, per-user
fields never cached, a mutated song falls back to the generic writer, and a
ratio budget for the warm path.

P8 — see the DLNA section below.
"""
from __future__ import annotations

import time

import pytest

from soniqboom.api import subsonic as S
from soniqboom.core import subsonic_state

from test_subsonic_pipeline import (  # noqa: F401 — fixtures / reference
    _USER, _ref_envelope_to_xml, _user_state, env, lib,
)


def _xml(payload) -> bytes:
    return S._envelope_to_xml(S._envelope(payload))


def _songs(st, ids=None, user=_USER):
    ctx = S._song_ctx(st, user)
    ids = ids or list(st._tracks)
    return [S._track_to_song(st.get_track(t), ctx) for t in ids]


class _FragCalls:
    """Counts fragment builds (``_xml_frag`` calls for a song's head)."""

    def __init__(self, monkeypatch):
        self.n = 0
        real = S._xml_frag

        def _spy(tag, part):
            self.n += 1
            return real(tag, part)
        monkeypatch.setattr(S, "_xml_frag", _spy)


def test_fragments_cold_and_warm_are_byte_identical(lib, monkeypatch):
    """Cold (fragments built) on half the tracks, warm (fragments reused) on
    them again, cold on the OTHER half — every body equals the ElementTree
    reference byte for byte, and the warm pass really reuses fragments."""
    _user_state()
    S._song_memo_clear()
    ids = sorted(lib._tracks)
    a, b = ids[::2], ids[1::2]
    calls = _FragCalls(monkeypatch)
    songs_a = _songs(lib, a)
    assert all(type(s) is S._MemoSong for s in songs_a)
    env_a = S._envelope({"directory": {"id": "x", "child": songs_a}})
    assert S._envelope_to_xml(env_a) == _ref_envelope_to_xml(env_a)      # cold
    assert all(S._SONG_XML.get(t) is not None for t in a)
    built_cold = calls.n
    assert built_cold >= 2 * len(a)                    # head + tail per song
    songs_a2 = _songs(lib, a)
    env_a2 = S._envelope({"searchResult3": {"song": songs_a2}})
    assert S._envelope_to_xml(env_a2) == _ref_envelope_to_xml(env_a2)    # warm
    # Warm: only the caller's attributes are serialised (≤ 1 call a song).
    assert calls.n - built_cold <= len(a)
    songs_b = _songs(lib, b)
    env_b = S._envelope({"album": {"id": "y", "song": songs_b}})
    assert S._envelope_to_xml(env_b) == _ref_envelope_to_xml(env_b)      # cold, other tracks
    # Per-user fields are present (the comparison isn't vacuous).
    body = _xml({"song": _songs(lib, ["tag1"])})
    assert b'userRating="5"' in body and b"starred=" in body


def test_tag_edit_shows_in_the_next_xml_cold_and_warm(lib):
    """Warm track A's fragments, edit its title: the next XML shows the new
    title.  Track B is edited BEFORE its first XML (cold): also new.  The
    untouched track keeps its fragment entry."""
    S._song_memo_clear()
    _xml({"song": _songs(lib, ["tag1", "comp1"])})
    old_comp = S._SONG_XML["comp1"]
    assert b'title="Title tag1"' in _xml({"song": _songs(lib, ["tag1"])})
    lib.update_track_fields("tag1", {"title": "Retitled & <new>"})
    body = _xml({"song": _songs(lib, ["tag1"])})                         # warm → rebuilt
    assert b'title="Retitled &amp; &lt;new&gt;"' in body and b"Title tag1" not in body
    lib.update_track_fields("ph1", {"title": "Fresh"})                  # cold
    assert b'title="Fresh"' in _xml({"song": _songs(lib, ["ph1"])})
    _xml({"song": _songs(lib, ["comp1"])})
    assert S._SONG_XML["comp1"] is old_comp                             # still warm
    # Same through a re-upsert of a new dict (store identity changes).
    lib.upsert_track({**lib.get_track("comp1"), "album": "Moved"})
    assert b'album="Moved"' in _xml({"song": _songs(lib, ["comp1"])})


def test_caller_fields_are_never_cached(lib):
    """Two users, the same warm fragments: each sees only their own star."""
    import asyncio
    import types
    S._song_memo_clear()
    bob = types.SimpleNamespace(id="u2", username="bob")
    asyncio.run(subsonic_state.get_state().star("u2", "song", ["comp1"]))
    alice = _xml({"song": _songs(lib, ["comp1"])})
    bobs = _xml({"song": _songs(lib, ["comp1"], user=bob)})
    assert b"starred=" not in alice and b"starred=" in bobs
    assert _xml({"song": _songs(lib, ["comp1"])}) == alice


def test_a_mutated_song_is_serialised_generically(lib):
    """getNowPlaying adds keys to the song it got; ``_tune_child`` copies.
    Either way the extra / changed keys are in the XML."""
    S._song_memo_clear()
    (song,) = _songs(lib, ["comp1"])
    _xml({"song": [song]})                                              # fragments built
    (song,) = _songs(lib, ["comp1"])
    song.update({"username": "alice", "minutesAgo": 3})
    assert song._meta is None
    envlp = S._envelope({"nowPlaying": {"entry": [song]}})
    body = S._envelope_to_xml(envlp)
    assert body == _ref_envelope_to_xml(envlp) and b'minutesAgo="3"' in body
    (song,) = _songs(lib, ["comp1"])
    song["title"] = "Changed"
    assert b'title="Changed"' in _xml({"song": song})
    (song,) = _songs(lib, ["tune1"])
    tune = S._tune_child(song, lib.get_track("tune1"), 1, S._song_ctx(lib, _USER))
    assert type(tune) is dict and b"(Tune " in _xml({"song": tune})


def test_json_of_a_memo_song_is_unchanged(lib):
    """The JSON path serialises a ``_MemoSong`` exactly like the plain dict."""
    S._song_memo_clear()
    songs = _songs(lib)
    assert type(songs[0]) is S._MemoSong
    plain = [dict(s) for s in songs]
    j1 = S._ok({"searchResult3": {"song": songs}}, fmt="json").body
    j2 = S._ok({"searchResult3": {"song": plain}}, fmt="json").body
    assert j1 == j2
    # A JSON request (``_SubsonicRoute`` sets the flag) never wraps at all.
    tok = S._SONG_XML_REQ.set(False)
    try:
        assert type(_songs(lib, ["comp1"])[0]) is dict
    finally:
        S._SONG_XML_REQ.reset(tok)


def test_route_sets_the_xml_flag_per_request(env, monkeypatch):
    """Through the real route class: an XML getSong maps a ``_MemoSong``, a
    ``f=json`` one a plain dict."""
    seen = []
    real = S._track_to_song
    monkeypatch.setattr(S, "_track_to_song",
                        lambda t, ctx=None: seen.append(type(r := real(t, ctx))) or r)
    for f in ("xml", "json"):
        r = env.client.get("/rest/getSong.view", params={"id": "q1", "f": f, "u": "x",
                                                         "v": "1.16.1", "c": "t"})
        assert r.status_code == 200 and b"q1" in r.content
    assert seen == [S._MemoSong, dict]


def test_folder_albums_toggle_rebuilds_fragments(lib):
    """A memo-gen change (the folder-albums flag) makes new fragments: an
    album-less song's albumId follows the flag in the next XML."""
    lib.set_config("subsonic_folder_albums", True)
    S._song_memo_clear()
    on = _xml({"song": _songs(lib, ["noalb1"])})
    assert b'albumId="fa:' in on
    lib.set_config("subsonic_folder_albums", False)
    off = _xml({"song": _songs(lib, ["noalb1"])})
    assert b'albumId="fa:' not in off
    envlp = S._envelope({"song": _songs(lib, ["noalb1"])})
    assert S._envelope_to_xml(envlp) == _ref_envelope_to_xml(envlp)


def test_fragments_built_in_the_worker_thread_are_identical(lib):
    """An XML listing of ≥ ``_OFFLOAD_MIN_ITEMS`` songs is serialised in
    ``_ok_async``'s worker thread — fragments built there, then reused on the
    loop — same bytes both times, and as the generic writer."""
    import asyncio
    from test_subsonic_pipeline import _t
    lib.upsert_tracks_batch([_t(lib, f"w{i:04d}", album="Wide") for i in range(450)])
    S._song_memo_clear()
    ids = [f"w{i:04d}" for i in range(450)]
    songs = _songs(lib, ids)
    payload = {"album": {"id": "z", "song": songs}}
    cold = asyncio.run(S._ok_async(payload, n_hint=len(songs))).body
    assert all(S._SONG_XML.get(t) for t in ids)                 # built off the loop
    warm = S._ok({"album": {"id": "z", "song": _songs(lib, ids)}}).body
    plain = S._ok({"album": {"id": "z", "song": [dict(x) for x in songs]}}).body
    assert cold == warm == plain


def test_a_caller_key_in_the_head_is_never_cached(lib, monkeypatch):
    """Guard: if a memo head ever held a caller field, the song is written
    generically and no fragment is cached (it would leak to other users)."""
    real = S._song_static

    def _static(t, ctx):
        head, tail, fa = real(t, ctx)
        head = {"playCount": 99, **head}
        return head, tail, fa
    monkeypatch.setattr(S, "_song_static", _static)
    S._song_memo_clear()
    envlp = S._envelope({"song": _songs(lib, ["comp1"])})
    assert S._envelope_to_xml(envlp) == _ref_envelope_to_xml(envlp)
    assert "comp1" not in S._SONG_XML


def test_search3_maps_the_store_dicts_and_hits_the_memo(env, monkeypatch):
    """search3 maps the store's own track dicts (the ``filter_tracks`` page
    is a copy): its songs are memo-backed, a second search builds nothing,
    and the body equals the copy-mapped one byte for byte."""
    params = {"query": "Queen", "songCount": 50, "artistCount": 0, "albumCount": 0,
              "u": "x", "v": "1.16.1", "c": "t"}
    S._song_memo_clear()
    first = env.client.get("/rest/search3.view", params=params).content
    assert first.count(b"<song ") >= 3
    built = []
    real = S._song_static
    monkeypatch.setattr(S, "_song_static", lambda t, c: built.append(t["id"]) or real(t, c))
    second = env.client.get("/rest/search3.view", params=params).content
    assert second == first and built == []
    # The copy path (the old mapping) gives the same bytes.
    st = env.store
    copies = st.filter_tracks(query="queen", limit=50)
    monkeypatch.setattr(S, "_song_static", real)
    ctx = S._song_ctx(st, env.user)
    old = S._ok({"searchResult3": {"artist": [], "album": [],
                                   "song": [S._track_to_song(t, ctx) for t in copies]}}).body
    assert old == first, (old[:400], first[:400])


def _best(fn, n=3) -> float:
    best = float("inf")
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def test_budget_warm_song_xml_beats_the_generic_writer(lib):
    """2,000 warm memo-backed songs serialise in well under the generic
    writer's time for the same dicts (measured ~0.35x; budget 0.75x)."""
    from test_subsonic_pipeline import _t
    lib.upsert_tracks_batch([_t(lib, f"b{i:05d}", album="Big", genre=["Rock", "Pop"],
                                isrc="US1", replaygain_track_gain=-3.0)
                             for i in range(2000)])
    S._song_memo_clear()
    ids = [f"b{i:05d}" for i in range(2000)]
    songs = _songs(lib, ids)
    plain = [dict(s) for s in songs]
    assert _xml({"song": songs}) == _xml({"song": plain})              # builds fragments
    warm = _best(lambda: _xml({"song": songs}))
    generic = _best(lambda: _xml({"song": plain}))
    assert warm < 0.75 * generic, (warm, generic)


# ═════════════════════════════════════════════════════════════════════════════
# P8 — DLNA Browse: store queries on the event loop (their memos apply), the
# DIDL rendering in a thread; album child counts from the store's counters.
# ═════════════════════════════════════════════════════════════════════════════

import asyncio  # noqa: E402
import html  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from soniqboom.core.data import path_hash  # noqa: E402
from soniqboom.core.store import TrackStore  # noqa: E402

_LIB, _CAT = "/music/lib", "/cat/modland"


def _dlna_rows(n_lib: int, n_cat: int) -> list[dict]:
    rows = []
    for i in range(n_lib + n_cat):
        cat = i % 3 == 2                       # interleaved in every order
        root = _CAT if cat else _LIB
        d = f"{root}/d{i % 50}"
        rows.append({"id": f"{'c' if cat else 't'}{i:06d}", "title": f"Song {i:06d}",
                     "artist": f"Artist {i % 40}", "album_artist": f"Artist {i % 40}",
                     "album": f"Album {i % 301}", "genre": ["Rock"], "format": "MP3",
                     "duration": 100.0, "path": f"{d}/s{i}.mp3",
                     "scan_root_hash": path_hash(root), "dir_hash": path_hash(d),
                     "track_number": i % 20})
    return rows


@pytest.fixture
def dlna_lib(monkeypatch, tmp_data_dir):
    """A store with a hidden catalogue root, owned by THIS thread — the
    browse requests run on an event loop in this thread (as the server's
    loop owns its store), so the store's loop-only memos apply."""
    from soniqboom.core import catalogue
    from soniqboom.core import store as store_mod
    st = TrackStore()
    st._aof = lambda *a, **k: None
    st.upsert_scan_dir(_LIB)
    st.upsert_scan_dir(_CAT)
    st.upsert_tracks_batch(_dlna_rows(8000, 4000))
    st._owner_thread = threading.get_ident()
    monkeypatch.setattr(store_mod, "_store", st)
    monkeypatch.setattr(catalogue, "hidden_roots", lambda: [_CAT])
    return st


def _browse_all(calls, start=0, count=500):
    """Run Browse calls ``[(obj, start, count), …]`` on a loop in this thread;
    → ``[(ids, returned, total, seconds)]``."""
    from soniqboom.api import dlna_upnp
    app = FastAPI()
    app.include_router(dlna_upnp.router)

    async def run():
        tr = httpx.ASGITransport(app=app, client=("192.168.1.20", 40000))
        out = []
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            for obj, s0, n in calls:
                env = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                       '<s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
                       f'<ObjectID>{html.escape(obj)}</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>'
                       f'<Filter>*</Filter><StartingIndex>{s0}</StartingIndex>'
                       f'<RequestedCount>{n}</RequestedCount><SortCriteria></SortCriteria>'
                       '</u:Browse></s:Body></s:Envelope>')
                t0 = time.perf_counter()
                r = await c.post("/dlna/cds/control", content=env, headers={
                    "Content-Type": 'text/xml; charset="utf-8"',
                    "SOAPAction": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'})
                dt = time.perf_counter() - t0
                assert r.status_code == 200, r.text[:300]
                res = html.unescape(r.text)
                ids = re.findall(r'<(?:item|container) id="([^"]+)"', res)
                out.append((ids, int(re.search(r"<NumberReturned>(\d+)<", r.text).group(1)),
                            int(re.search(r"<TotalMatches>(\d+)<", r.text).group(1)), dt))
        return out
    return asyncio.run(run())


def test_music_all_traversal_is_complete_and_uses_the_loop_memos(dlna_lib, monkeypatch):
    """Page through music/all past the deep-page threshold: every visible
    track exactly once, in the store's order, no hidden one — and every
    hidden-catalogue order lookup ran where the memo applies (in a worker
    thread ``_memo_ok`` is False and each deep page re-walked from 0)."""
    from soniqboom.core.catalogue_view import subsonic_store
    seen_ok = []
    real = TrackStore._excluded_order

    def _spy(self, *a, **kw):
        seen_ok.append(self._memo_ok())
        return real(self, *a, **kw)
    monkeypatch.setattr(TrackStore, "_excluded_order", _spy)
    view = subsonic_store(dlna_lib)
    want = [t["id"] for t in view.filter_tracks(limit=100_000)]
    assert len(want) > 5000                     # past _PRIMARY_ORDER_MIN_OFFSET
    got_pages = _browse_all([("music/all", s, 500) for s in range(0, len(want) + 500, 500)])
    got = [i for ids, *_ in got_pages for i in ids]
    assert got == want
    assert not any(i.startswith("c") for i in got)
    assert all(total == len(want) for _, _, total, _ in got_pages)
    assert seen_ok and all(seen_ok), seen_ok[:5]
    assert dlna_lib._excluded_order_memo                        # kept for the next page


def test_albums_aggregate_is_memoised_across_pages(dlna_lib, monkeypatch):
    """music/albums page 1, 2, 1: one aggregate build for the browse
    sequence (was one per page in a worker thread), then a write rebuilds."""
    builds = []
    real = TrackStore._agg_cache_set

    def _spy(self, key, value):
        if str(key).startswith("subsonic_visible_albums"):
            builds.append(key)
        return real(self, key, value)
    monkeypatch.setattr(TrackStore, "_agg_cache_set", _spy)
    pages = _browse_all([("music/albums", 0, 100), ("music/albums", 100, 100),
                         ("music/albums", 0, 100)])
    assert len(builds) == 1, builds
    assert pages[0][0] == pages[2][0] and pages[0][0] != pages[1][0]
    assert pages[0][2] == 301
    dlna_lib.upsert_track({**dlna_lib.get_track("t000000"), "album": "Brand New"})
    pages = _browse_all([("music/albums", 0, 500)])
    assert len(builds) == 2 and pages[0][2] == 302


def test_album_child_counts_from_counters_match_the_aggregates(dlna_lib, monkeypatch):
    """``_child_count`` for every ``al:`` and ``aa:`` id equals the count
    the aggregate rows give — hidden catalogue on and off — without reading
    the aggregate list (it raises here)."""
    from soniqboom.api import dlna_upnp as D
    from soniqboom.core import catalogue
    from soniqboom.core.catalogue_view import SubsonicStoreView, subsonic_store
    for hidden in (True, False):
        monkeypatch.setattr(catalogue, "hidden_roots", (lambda: [_CAT]) if hidden else list)
        st = subsonic_store(dlna_lib)
        assert isinstance(st, SubsonicStoreView) == hidden
        al = {"al:" + D._enc_name(d["album"]): d["count"] for d in st.aggregate_albums()}
        aa = {}
        for a in st.aggregate_album_artists():
            for d in st.aggregate_albums(None, a["album_artist"]):
                aa["aa:" + D._enc_name(a["album_artist"]) + ":" + D._enc_name(d["album"])] = d["count"]
        assert al and aa
        cls = type(st)
        orig = cls.aggregate_albums

        def _boom(*a, **k):
            raise AssertionError("aggregate list scanned")
        monkeypatch.setattr(cls, "aggregate_albums", _boom)
        for oid, n in {**al, **aa}.items():
            assert D._child_count(st, oid) == n, oid
        assert D._child_count(st, "al:" + D._enc_name("No Such")) == 0
        assert D._child_count(st, "aa:" + D._enc_name("Artist 1") + ":" + D._enc_name("")) == 0
        monkeypatch.setattr(cls, "aggregate_albums", orig)
    # Hidden on: the hidden tunes are really left out of a mixed album.
    monkeypatch.setattr(catalogue, "hidden_roots", lambda: [_CAT])
    raw = dlna_lib._agg_albums["album 2"]
    assert 0 < D._child_count(subsonic_store(dlna_lib), "al:" + D._enc_name("Album 2")) < raw


def test_budget_deep_music_all_page_costs_like_a_shallow_one(dlna_lib):
    """After one pass, a page near the end of music/all (offset ~7,900 of the
    visible order, with ~4,000 hidden tunes interleaved) costs about what a
    page at the start does — an O(page) slice of the memoised order.  Best
    of 3; generous margin for a parallel suite."""
    from soniqboom.core.catalogue_view import subsonic_store
    n = subsonic_store(dlna_lib).track_count()
    _browse_all([("music/all", s, 500) for s in range(0, n, 500)])      # warm
    calls = [("music/all", 0, 20), ("music/all", n - 30, 20)] * 3
    res = _browse_all(calls)
    shallow = min(r[3] for r in res[0::2])
    deep = min(r[3] for r in res[1::2])
    assert all(r[1] == 20 for r in res)
    assert deep < max(3 * shallow, shallow + 0.010), (deep, shallow)
