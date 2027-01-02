# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One order per column: a small All Tracks (sorted in the browser —
library.js ``[list-sort]``, run under Node), a large All Tracks
(``GET /api/tracks?sort=``, the server's sorted indexes) and a search
(``GET /api/search/page?sort=``) list the same tracks in the same order, for
every column and both directions.

The library is built to break a naive sort: mixed case, blanks (empty, only
whitespace — Python's whitespace, not JavaScript's — missing), accents,
characters past U+FFFF next to U+E000–U+FFFF, numeric-string and YYYYMMDD
years, no / zero / NaN lengths, and many equal keys (ties go by id).  The
columns without a server index (Track, Location) follow the same rule —
checked against it written out here.  Skipped when Node is not installed.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import library, search, smart
from soniqboom.api import tracks as tracks_api
from soniqboom.core import availability, shuffle_order
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

SERVER_KEYS = ("title", "artist", "album_artist", "album", "year", "duration", "format")
BROWSER_ONLY = ("track_number", "path")

_RUNNER = r"""
import { readFileSync } from 'node:fs';
const src = readFileSync(process.argv[process.argv.length - 1], 'utf8');
const m = src.match(/\/\/ \[list-sort:begin\][^\n]*\n([\s\S]*?)\/\/ \[list-sort:end\]/);
if (!m) throw new Error('list-sort region not found');
const { _sortRows } = new Function(`${m[1]}; return { _sortRows };`)();
const { rows, keys } = JSON.parse(readFileSync(0, 'utf8'));
const out = {};
for (const k of keys) for (const asc of [true, false]) {
  out[`${k}:${asc ? 'asc' : 'desc'}`] = _sortRows(rows, k, asc).map((t) => t.id);
}
process.stdout.write(JSON.stringify(out));
"""

TEXT = ["Alpha", "alpha", "ALPHA", "beta", "Beta ", " beta", "Émile", "emile", "Zeta", "zeta",
        "", "   ", "\u00a0", "\x1c", "\ufeffalpha", "\u2003Gamma", "\ufb00", "\U0001F600 smile",
        "\ue000 private", "\uffef last", "ß", "SS", "İstanbul", "istanbul", "10", "9", "_x", "~", None]
YEARS = [None, 1990, 1991, "1992", " 1993 ", 19930101, 1994.0, "x", "", "1_995", "1e3", "inf", 0, -5,
         True, 2001, 2001, "nan", "19940101"]
DURS = [None, 0, 0.0, math.nan, 100.0, 50.5, 50.5, 7, 300, "120", "abc", -1]


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    for mod in (tracks_api, search, smart, library):
        app.include_router(mod.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.fixture
def lib(tmp_path, monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    availability.reset_for_tests()
    shuffle_order.clear()
    tracks_api.clear_drill_orders()      # (a store reusing an old one's id: no kept order)
    root = tmp_path / "A"
    root.mkdir()
    s.upsert_scan_dir(str(root))
    rnd = random.Random(20261018)
    for i in range(900):
        s.upsert_track({
            "id": f"{rnd.choice('abcdef')}{i:04d}",
            "path": f"{root}/{rnd.choice(['Dir', 'dir', 'Ärger', 'z'])}/{rnd.choice(TEXT) or 'f'}{i % 7}.mod",
            "title": rnd.choice(TEXT),
            "artist": rnd.choice(TEXT),
            "album_artist": rnd.choice(TEXT),
            "album": rnd.choice(TEXT),
            "format": rnd.choice(["SID", "sid", "MP3", "", "ProTracker", "protracker", None]),
            "year": rnd.choice(YEARS),
            "duration": rnd.choice(DURS),
            "track_number": rnd.choice([None, 1, 2, 2, 10, "3", 0]),
            "disc_number": rnd.choice([None, 1, 2, "2"]),
            "added_at": rnd.choice([1, 2, 3]),
            "composer": "everyone",                 # (one word every track has: the search lists all)
            "genre": ["Mix"],                       # (one genre: a drill-down of every track)
        })
    yield s
    availability.reset_for_tests()
    tracks_api.clear_drill_orders()


def _browser_orders(rows: list[dict], keys) -> dict:
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", _RUNNER,
         os.environ.get("SB_LIBRARY_JS") or str(ROOT / "soniqboom/frontend/js/library.js")],
        input=json.dumps({"rows": rows, "keys": list(keys)}), capture_output=True, text=True,
        timeout=120, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout)


async def _all_tracks(c, sort, order) -> list[str]:
    ids, off = [], 0
    while True:
        rows = (await c.get("/api/tracks", params={"limit": 200, "offset": off, "sort": sort,
                                                   "order": order})).json()
        ids += [r["id"] for r in rows]
        if len(rows) < 200:
            return ids
        off += 200


async def _search(c, sort, order) -> list[str]:
    ids, rs = [], None
    while True:
        p = {"q": "everyone", "offset": len(ids), "limit": 250, "sort": sort, "order": order,
             "fields": "list"}
        if rs:
            p["rs"] = rs
        j = (await c.get("/api/search/page", params=p)).json()
        rs = j["rs"]
        ids += [t["id"] for t in j["tracks"]]
        if len(ids) >= j["total"]:
            return ids


async def test_small_all_tracks_large_all_tracks_and_search_sort_alike(lib):
    async with _client() as c:
        # the small All Tracks' rows, as the browser fetches them (the default order)
        rows = (await c.get("/api/tracks", params={"limit": 5000})).json()
        assert len(rows) == len(lib._tracks)
        browser = _browser_orders(rows, SERVER_KEYS + BROWSER_ONLY)
        for key in SERVER_KEYS:
            for order in ("asc", "desc"):
                server = await _all_tracks(c, key, order)
                assert browser[f"{key}:{order}"] == server, (key, order)
                assert await _search(c, key, order) == server, (key, order)
        # (the orders are not trivially equal: case and blanks really interleave)
        keys = [_lex(lib._tracks[t]["title"]) for t in browser["title:asc"]]
        blank = [i for i, k in enumerate(keys) if k == "\uffff"]
        assert blank and blank == list(range(blank[0], blank[-1] + 1))      # (one run of blanks,
        assert all(k.startswith("\U0001F600") for k in keys[blank[-1] + 1:])  # after all but U+1F600)
        assert keys[blank[0] - 1].startswith("\uffef")
        near = {lib._tracks[t]["title"] for t in browser["title:asc"][blank[0] - 400:blank[0]]}
        assert keys.index("alpha") < keys.index("beta") and {"ALPHA", "alpha", "Alpha"} <= {
            lib._tracks[t]["title"] for t in browser["title:asc"]} and near


def _lex(v) -> str:
    return (v or "").strip().lower() or "\uffff"


def _num(v):
    return store_mod._num_key(v)


def _track_key(t):
    n = _num(t.get("track_number"))
    if n == math.inf:
        return (math.inf, math.inf)
    d = _num(t.get("disc_number"))
    return (0 if d == math.inf else d, n)


async def test_track_and_location_follow_the_same_rule(lib):
    async with _client() as c:
        rows = (await c.get("/api/tracks", params={"limit": 5000})).json()
    browser = _browser_orders(rows, BROWSER_ONLY)
    tracks = lib._tracks
    for key, keyof in (("path", lambda t: _lex(t.get("path"))), ("track_number", _track_key)):
        want = [tid for _k, tid in sorted((keyof(tracks[tid]), tid) for tid in tracks)]
        assert browser[f"{key}:asc"] == want, key
        assert browser[f"{key}:desc"] == want[::-1], key


async def _drill(c, sort, order, limit=200, **extra) -> list[str]:
    ids, off = [], 0
    while True:
        rows = (await c.get("/api/tracks", params={"genre": "Mix", "limit": limit, "offset": off,
                                                   "sort": sort, "order": order,
                                                   "fields": "list", **extra})).json()
        ids += [r["id"] for r in rows]
        if len(rows) < limit:
            return ids
        off += limit


async def test_a_drill_sorts_track_and_location_on_the_server_as_the_browser_does(lib, monkeypatch):
    """A drill-down of more than one page (B2): ``GET /api/tracks?<preds>&sort=
    track_number|path`` pages the browser's order for those columns over the
    whole set — page by page, no row twice, sized as ``/count``'s ``visible``;
    the sorted ids are kept for the next pages, the ids the list leaves out
    (availability Hide) applied per page, a write sorted again."""
    async with _client() as c:
        rows = (await c.get("/api/tracks", params={"genre": "Mix", "limit": 5000})).json()
        assert len(rows) == len(lib._tracks)
        browser = _browser_orders(rows, BROWSER_ONLY)
        for key in BROWSER_ONLY:
            for order in ("asc", "desc"):
                server = await _drill(c, key, order)
                assert server == browser[f"{key}:{order}"], (key, order)
                # (pages of another size: the same order; none overlaps the next)
                p1 = await _drill(c, key, order, limit=7)
                assert p1 == server
        # the order is not the default one (newest first), nor trivially by id
        assert browser["path:asc"] != [r["id"] for r in rows]
        assert browser["track_number:asc"] != sorted(browser["track_number:asc"])
        p1 = [r["id"] for r in (await c.get("/api/tracks", params={
            "genre": "Mix", "sort": "path", "limit": 300, "offset": 0})).json()]
        p2 = [r["id"] for r in (await c.get("/api/tracks", params={
            "genre": "Mix", "sort": "path", "limit": 300, "offset": 300})).json()]
        assert len(p1) == len(p2) == 300 and not set(p1) & set(p2)
        assert p1 + p2 == browser["path:asc"][:600]
        # the play queue's pages (playable=1) read the same order
        q = (await c.get("/api/tracks", params={"genre": "Mix", "sort": "track_number",
                                                "order": "desc", "limit": 50, "offset": 10,
                                                "playable": 1})).json()
        assert [t["id"] for t in q["tracks"]] == browser["track_number:desc"][10:60]
        assert [t["_pos"] for t in q["tracks"]] == list(range(10, 60))

        # tracks the list leaves out (Hide): left out of every page, the count agrees;
        # another set (no browse write) is applied at once — the kept order isn't stale
        gone = frozenset(browser["path:asc"][::3])
        monkeypatch.setattr(availability, "hidden", lambda store=None: gone)
        want = [t for t in browser["path:asc"] if t not in gone]
        assert await _drill(c, "path", "asc") == want
        cnt = (await c.get("/api/tracks/count", params={"genre": "Mix"})).json()
        assert cnt["visible"] == len(want)
        gone2 = frozenset(browser["path:asc"][1::3])
        monkeypatch.setattr(availability, "hidden", lambda store=None: gone2)
        assert await _drill(c, "path", "asc") == [t for t in browser["path:asc"] if t not in gone2]
        monkeypatch.setattr(availability, "hidden", lambda store=None: None)

        # a write that moves a track: the next page is sorted again
        last = browser["path:asc"][-1]
        t = dict(lib._tracks[last])
        t["path"] = t["path"].rsplit("/", 2)[0] + "/!first.mod"     # (the root's own file: first)
        lib.upsert_track(t)
        moved = await _drill(c, "path", "asc")
        assert moved[0] == last and sorted(moved) == sorted(browser["path:asc"])
        # the plain list (All Tracks) and a search still ignore these keys (default order)
        plain = (await c.get("/api/tracks", params={"limit": 50, "sort": "path"})).json()
        dflt = (await c.get("/api/tracks", params={"limit": 50})).json()
        assert [r["id"] for r in plain] == [r["id"] for r in dflt]


async def test_a_drill_sorted_on_the_server_hides_duplicates_and_reads_on_after_a_track(lib):
    """The same server-sorted drill (B2) with duplicates hidden — a group's
    primary only, and a primary that changes shows on the next page — and
    ``playable=1&after=<id>`` (the queue re-anchoring) reading on right after
    that track in the sorted order.  A file name that isn't UTF-8 (its bytes
    held as lone surrogates, sent to the browser as U+FFFD) sorts as the
    browser sorts what it gets."""
    root = lib._tracks[next(iter(lib._tracks))]["path"].rsplit("/", 2)[0]   # (<root>/<dir>/<file>)
    for i, name in enumerate(["\udce4rger", "\uff71", "\udcc4x", "zz", "\ufffdb"]):
        lib.upsert_track({"id": f"s{i}", "path": f"{root}/{name}.mod", "title": "t",
                          "genre": ["Mix"], "added_at": 4})
    ids = sorted(lib._tracks)
    for n, tid in enumerate(ids[:300]):              # (groups of three, the first the primary)
        t = dict(lib._tracks[tid])
        t["duplicate_group_id"] = f"g{n // 3}"
        t["is_duplicate_primary"] = n % 3 == 0
        lib.upsert_track(t)
    lib.set_config("filter_duplicates", True)
    async with _client() as c:
        rows = (await c.get("/api/tracks", params={"genre": "Mix", "limit": 5000})).json()
        assert len(rows) == len(lib._tracks) - 200
        assert any("\ufffd" in r["path"] for r in rows if r["id"] in ("s0", "s2"))
        browser = _browser_orders(rows, BROWSER_ONLY)
        for key in BROWSER_ONLY:
            for order in ("asc", "desc"):
                assert await _drill(c, key, order, limit=97) == browser[f"{key}:{order}"], (key, order)
        cnt = (await c.get("/api/tracks/count", params={"genre": "Mix"})).json()
        assert cnt["visible"] == len(rows)
        # a group's primary changes (a regroup, nothing else): the next pages follow
        flip = ids[1]
        assert flip not in browser["path:asc"]
        t = dict(lib._tracks[flip])
        t["is_duplicate_primary"] = True
        lib.upsert_track(t)
        again = await _drill(c, "path", "asc", limit=97)
        assert flip in again and len(again) == len(rows) + 1
        # the queue's re-anchor: right after the named track, in the sorted order
        order = await _drill(c, "track_number", "desc", limit=97)
        at = order[123]
        q = (await c.get("/api/tracks", params={"genre": "Mix", "sort": "track_number",
                                                "order": "desc", "limit": 20, "offset": 0,
                                                "playable": 1, "after": at})).json()
        assert [x["id"] for x in q["tracks"]] == order[124:144]


def test_the_drill_sort_keys_are_the_browser_rule_written_out():
    """``tracks_api.drill_sort_ids`` (the server's Track / Location order) is the
    rule ``test_track_and_location_follow_the_same_rule`` checks the browser
    against: the key functions written out here."""
    rnd = random.Random(7)
    tracks = {}
    for i in range(400):
        tracks[f"{rnd.choice('xyz')}{i:03d}"] = {
            "path": rnd.choice(TEXT) or "", "track_number": rnd.choice([None, 1, 2, "3", 0, "x", 2.5, True]),
            "disc_number": rnd.choice([None, 1, 2, "2", "", math.nan])}
    def check(tracks, ids):
        for key, keyof in (("path", lambda t: _lex(t.get("path"))), ("track_number", _track_key)):
            want = [tid for _k, tid in sorted((keyof(tracks[tid]), tid) for tid in ids if tid in tracks)]
            assert tracks_api.drill_sort_ids(tracks, list(ids), key) == want, key
    check(tracks, list(tracks))                                  # (most of the store: read in its order)
    few = list(tracks)[::7] + ["gone"]                           # (a few ids, one the store lacks)
    check(tracks, few)
    # a path holding a NUL: still the pair order
    tracks["y999"] = {"path": "dir\0zz", "track_number": 1}
    tracks["x998"] = {"path": "dir", "track_number": 1}
    tracks["x997"] = {"path": "dir\x01", "track_number": 1}
    got = tracks_api.drill_sort_ids(tracks, list(tracks), "path")
    assert got == [tid for _k, tid in sorted((_lex(t.get("path")), tid) for tid, t in tracks.items())]
    assert got.index("x998") < got.index("y999") < got.index("x997")


def test_the_sort_in_runs_is_sorted():
    """``_sort_in_runs`` (a big drill's sort, no long hold of the GIL) is
    ``sorted`` — runs of any size, merged block by block."""
    rnd = random.Random(11)
    for n in (0, 1, 6, 7, 8, 50, 333, 2000):
        xs = list({f"{rnd.random():.6f}{rnd.choice('ab')}" for _ in range(n)})
        for run in (1, 2, 7, 64, 5000):
            assert tracks_api._sort_in_runs(list(xs), run) == sorted(xs), (n, run)
        pairs = [(rnd.choice("xyz"), t) for t in xs]
        assert tracks_api._sort_in_runs(list(pairs), 5) == sorted(pairs)
    # one list far ahead of the other, and interleaved
    a, b = [f"a{i:05d}" for i in range(300)], [f"b{i:05d}" for i in range(7)]
    assert tracks_api._merge_runs(b, a, 16) == sorted(a + b)
    assert tracks_api._merge_runs(a[::2], a[1::2], 9) == a


def test_a_big_sort_leaves_the_event_loop_free():
    """300,000 paths sorted in a worker thread (``_drill_sort_snapshot``): the
    event loop keeps its turn — its longest wait well under that of one
    ``sorted`` of them in a worker thread (a C call: it holds the GIL to its
    end), measured alongside."""
    rnd = random.Random(3)
    ids = [f"t{i:06d}" for i in range(300_000)]
    vals = [f"/music/{rnd.random():.12f}/{rnd.choice(TEXT) or 'f'}.mod" for _ in ids]

    async def run(fn):
        gaps, done = [], False

        async def tick():
            last = time.perf_counter()
            while not done:
                await asyncio.sleep(0.001)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now
        ticker = asyncio.ensure_future(tick())
        await asyncio.sleep(0.02)
        order = await asyncio.to_thread(fn)
        done = True
        await ticker
        return order, max(gaps)
    cat = [f"{_lex(v)}\0{t}" for v, t in zip(vals, ids)]
    _o, plain = asyncio.run(run(lambda: sorted(cat)))
    order, worst = asyncio.run(run(lambda: tracks_api._drill_sort_snapshot(ids, vals, "path", None)))
    assert len(order) == len(ids)
    assert order == [t for _k, t in sorted(zip(map(_lex, vals), ids))]
    assert worst < plain / 2, (worst, plain)


async def test_a_drill_sorts_off_the_event_loop_and_reads_again_after_a_write(lib, monkeypatch):
    """A drill's cold sort runs in a worker thread: another request is answered
    meanwhile.  A write landing while it sorts is not served stale — the drill
    is read again; a write its set and column don't see keeps the sorted order
    (no sort); one moving a path sorts again."""
    real = tracks_api._drill_order_of
    calls = []
    gate = {"sleep": 0.0, "during": None}

    def slow(ids, vals, key):
        calls.append(key)
        if gate["sleep"]:
            time.sleep(gate["sleep"])                   # (the worker thread: the loop runs on)
        return real(ids, vals, key)
    monkeypatch.setattr(tracks_api, "_drill_order_of", slow)
    async with _client() as c:
        rows = (await c.get("/api/tracks", params={"genre": "Mix", "limit": 5000})).json()
        browser = _browser_orders(rows, BROWSER_ONLY)

        # another request answered while the cold sort runs
        gate["sleep"] = 0.5
        done = []

        async def drill():
            r = await c.get("/api/tracks", params={"genre": "Mix", "sort": "path", "limit": 50})
            done.append("drill")
            return r

        async def other():
            await asyncio.sleep(0.1)
            t = time.perf_counter()
            r = await c.get("/api/tracks/count", params={"genre": "Mix"})
            done.append(("count", time.perf_counter() - t))
            return r
        d, o = await asyncio.gather(drill(), other())
        assert d.status_code == o.status_code == 200
        assert done[0][0] == "count" and done[0][1] < 0.3, done
        assert [r["id"] for r in d.json()] == browser["path:asc"][:50]
        assert calls == ["path"]

        # a write while it sorts: read again, the new order served
        tracks_api.clear_drill_orders()
        calls.clear()
        last = browser["path:asc"][-1]
        t = dict(lib._tracks[last])
        t["path"] = t["path"].rsplit("/", 2)[0] + "/!first.mod"

        async def write():
            await asyncio.sleep(0.15)
            lib.upsert_track(t)
        d, _ = await asyncio.gather(
            c.get("/api/tracks", params={"genre": "Mix", "sort": "path", "limit": 5}), write())
        assert d.json()[0]["id"] == last
        assert len(calls) == 2

        # writes landing all the time (another genre's tracks): two whole reads,
        # the newer served — no third, torn one
        tracks_api.clear_drill_orders()
        calls.clear()
        gate["sleep"] = 0.3
        stop = False

        async def scan():
            n = 0
            while not stop:
                await asyncio.sleep(0.05)
                n += 1
                lib.upsert_track({"id": f"zz-scan{n}", "path": f"/elsewhere/{n}.mod",
                                  "title": "s", "genre": ["Other"], "added_at": 9})

        async def page():
            nonlocal stop
            try:
                return await c.get("/api/tracks", params={"genre": "Mix", "sort": "path",
                                                          "limit": 5})
            finally:
                stop = True
        d, _ = await asyncio.gather(page(), scan())
        assert d.status_code == 200 and d.json()[0]["id"] == last
        assert len(calls) == 1                          # (the second read: the same — kept)
        gate["sleep"] = 0.0

        # a write the drill doesn't see (another genre's track): kept, no sort
        calls.clear()
        lib.upsert_track({"id": "zz-other", "path": "/elsewhere/x.mod", "title": "x",
                          "genre": ["Other"], "added_at": 9})
        again = [r["id"] for r in (await c.get("/api/tracks", params={
            "genre": "Mix", "sort": "path", "limit": 5000})).json()]
        assert again[0] == last and calls == []
        # Hide changes (no browse write): applied to the page, the order kept (no sort)
        gone = frozenset(again[:3])
        monkeypatch.setattr(availability, "hidden", lambda store=None: gone)
        hid = [r["id"] for r in (await c.get("/api/tracks", params={
            "genre": "Mix", "sort": "path", "limit": 5000})).json()]
        assert hid == again[3:] and calls == []
        monkeypatch.setattr(availability, "hidden", lambda store=None: None)
        # one that moves a path of it: sorted again
        t2 = dict(lib._tracks[again[1]])
        t2["path"] = "~~~/zzz.mod"
        lib.upsert_track(t2)
        moved = [r["id"] for r in (await c.get("/api/tracks", params={
            "genre": "Mix", "sort": "path", "limit": 5000})).json()]
        assert calls == ["path"] and moved.index(again[1]) > 1
        assert sorted(moved) == sorted(again)


def test_a_snapshot_is_the_same_only_with_the_same_ids_and_values():
    """``_same_snapshot``: the kept order is reused only when every id reads
    the same value — in the same order or another."""
    same = tracks_api._same_snapshot
    gone = tracks_api._GONE
    ids, vals = ["a", "b", "c"], ["/x", ("1", None), gone]
    assert same(ids, vals, list(ids), list(vals))
    assert same(["c", "a", "b"], [gone, "/x", ("1", None)], ids, vals)
    assert not same(ids, ["/x", ("1", None), "/y"], ids, vals)
    assert not same(["c", "a", "d"], [gone, "/x", ("1", None)], ids, vals)
    assert not same(ids[:2], vals[:2], ids, vals)
    assert not same(["b", "a", "c"], ["/x", ("1", None), gone], ids, vals)
    big = [f"t{i}" for i in range(20000)]
    assert same(big, list(big), big[::-1], big[::-1])
    # an id the kept read lacks, read as gone from the store: not the same
    assert not same(["a", "x"], ["/a", gone], ["y", "a"], ["/y", "/a"])
