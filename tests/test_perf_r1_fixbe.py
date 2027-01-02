# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Event-loop budgets of the r1-fix-be fixes, on synthetic 270K-track stores:

* #1 — the first DLNA Browse of ``music`` (six child counts) after a library
  write, with a 100K-track hidden online collection: its cold aggregates are
  built in a worker thread (``dlna_upnp._aggregated``), so the loop's share
  stays small — loop-thread CPU under 20 ms and the longest loop stall under
  40 ms, best of 3 (measured 2–4 ms and 14–15 ms on the dev Mac; the build
  on the loop: ~45 ms of each).  Warm, the same Browse is served from the
  memo on the loop (no worker thread) with the same bytes; a write during a
  cold build files nothing (``store.agg_cache_put``'s sequence check).
* #3 — the near-match retry of a search with one or two typos of words on
  every track (three candidates each, four of the nine two-word rewrites
  finding nothing): its own loop-thread CPU under 30 ms, under 10 ms where
  the first rewrite tried finds tracks, best of 3 (measured 0.1–4.5 ms;
  counting every rewrite with ``result_ids``: 20–140 ms).  The corrected
  search itself then costs what typing the words right costs.

CPU time of the loop thread (``time.thread_time``) is the budget that holds
under a parallel run; the stall is checked with a generous margin.
In-process only: bare routers, throw-away TrackStores.
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import html
import threading
import time

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.core import availability, catalogue, search_sets
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

N = 270_000
LIB, CAT = "/perf/lib", "/perf/cat"
DLNA_CPU_MS = 20.0
DLNA_STALL_MS = 40.0
FUZZY_CPU_MS = 30.0
FUZZY_ONE_MS = 10.0     # (one plausible rewrite: found at once)


def _ph(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def _store(rows: dict, roots) -> TrackStore:
    s = TrackStore()
    s._aof = lambda *a, **k: None
    s.bulk_load(rows, {}, {}, {}, {}, {},
                {r: {"path": r, "status": "ok", "path_hash": _ph(r)} for r in roots}, {}, {})
    s.rebuild_indexes()
    return s


# ── #1 DLNA ─────────────────────────────────────────────────────────────────

def _dlna_rows(n: int) -> dict:
    rows = {}
    for i in range(n):
        cat = i % 27 >= 17                       # (100K of 270K: the hidden collection)
        root = CAT if cat else LIB
        d = f"{root}/d{i % 3000}"
        tid = f"{'c' if cat else 't'}{i:06d}"
        rows[tid] = {"id": tid, "title": f"Song {i:06d}", "artist": f"Artist {i % 4000}",
                     "album_artist": f"Artist {i % 4000}", "album": f"Album {i % 20000}",
                     "genre": ["Chiptune" if cat else "Rock"],
                     "format": "MOD" if cat else "MP3", "duration": 100.0,
                     "path": f"{d}/s{i}.{'mod' if cat else 'mp3'}",
                     "scan_root_hash": _ph(root), "dir_hash": _ph(d), "track_number": i % 20,
                     "added_at": 1_600_000_000 + i, "is_duplicate_primary": True}
    return rows


def _env(obj: str) -> str:
    return ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            '<s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
            f'<ObjectID>{html.escape(obj)}</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>'
            '<Filter>*</Filter><StartingIndex>0</StartingIndex><RequestedCount>500</RequestedCount>'
            '<SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>')


class _Lag:
    """The longest gap the loop left a 1 ms sleeper waiting."""

    def __init__(self) -> None:
        self.max = 0.0
        self.stop = False

    async def run(self) -> None:
        last = time.perf_counter()
        while not self.stop:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            self.max = max(self.max, now - last - 0.001)
            last = now


def _dlna_app():
    from soniqboom.api import dlna_upnp
    app = FastAPI()
    app.include_router(dlna_upnp.router)
    return app


async def _browse(c, obj: str, lag: bool = True):
    """``(body, loop-thread CPU ms, longest loop stall ms)`` of one Browse."""
    mon = _Lag()
    t = asyncio.create_task(mon.run()) if lag else None
    await asyncio.sleep(0.01)
    mon.max = 0.0
    c0 = time.thread_time()
    r = await c.post("/dlna/cds/control", content=_env(obj), headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPAction": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'})
    cpu = (time.thread_time() - c0) * 1000
    mon.stop = True
    if t is not None:
        await t
    assert r.status_code == 200, r.text[:300]
    return r.text, cpu, mon.max * 1000


@pytest.fixture(scope="module")
def dlna_big():
    s = _store(_dlna_rows(N), (LIB, CAT))
    gc.collect()
    return s


def _client():
    tr = httpx.ASGITransport(app=_dlna_app(), client=("192.168.1.20", 40000))
    return httpx.AsyncClient(transport=tr, base_url="http://t", timeout=120)


def test_first_music_browse_after_a_write_keeps_the_loop_free(dlna_big, monkeypatch, capsys):
    st = dlna_big
    monkeypatch.setattr(store_mod, "_store", st)
    monkeypatch.setattr(catalogue, "hidden_roots", lambda: [CAT])
    cpu, stall = [], []

    async def run():
        st._owner_thread = threading.get_ident()
        async with _client() as c:
            await _browse(c, "music")
            for k in range(3):
                st.update_track_fields_batch([("t000001", {"album": f"Album X{k}"})])
                _body, a, b = await _browse(c, "music")
                cpu.append(a)
                stall.append(b)
    asyncio.run(run())
    with capsys.disabled():
        print(f"\nfirst `music` Browse after a write at {N:,}: loop CPU "
              f"{[round(x, 1) for x in cpu]} ms, longest stall {[round(x, 1) for x in stall]} ms")
    assert min(cpu) < DLNA_CPU_MS, cpu
    assert min(stall) < DLNA_STALL_MS, stall


@pytest.fixture
def dlna_small(monkeypatch):
    s = _store(_dlna_rows(6000), (LIB, CAT))
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(catalogue, "hidden_roots", lambda: [CAT])
    return s


def _spy_capture(monkeypatch, st, during=None):
    """Record the threads ``agg_capture`` runs in; ``during``: called in the
    worker after the build (a write landing meanwhile)."""
    seen: list[int] = []
    real = TrackStore.agg_capture

    def spy(self, fn):
        out = real(self, fn)
        seen.append(threading.get_ident())
        if during is not None:
            during()
        return out
    monkeypatch.setattr(TrackStore, "agg_capture", spy)
    return seen


def test_a_cold_browse_builds_off_the_loop_and_a_warm_one_on_it(dlna_small, monkeypatch):
    from soniqboom.api import dlna_upnp
    st = dlna_small
    monkeypatch.setattr(dlna_upnp, "_AGG_KEYS", {})
    seen = _spy_capture(monkeypatch, st)
    out = {}

    async def run():
        st._owner_thread = threading.get_ident()
        async with _client() as c:
            for obj in ("music", "music/albums", "music/artists", "music/genres",
                        "ar:" + dlna_upnp._enc_name("Artist 7")):
                out[obj, "cold"] = (await _browse(c, obj, lag=False))[0]
                n_cold = len(seen)
                out[obj, "warm"] = (await _browse(c, obj, lag=False))[0]
                assert len(seen) == n_cold, f"{obj}: the warm Browse went to a thread"
    asyncio.run(run())
    loop_thread = st._owner_thread
    assert seen and all(t != loop_thread for t in seen)          # (cold: worker threads)
    for obj in ("music", "music/albums", "music/artists", "music/genres"):
        assert out[obj, "cold"] == out[obj, "warm"]
    # the counts are the visible ones (the hidden collection left out)
    assert "Chiptune" not in out["music/genres", "warm"]
    # the memo was filed on the loop at the current browse sequence
    assert any(v[0] == st._browse_seq for v in st._agg_cache.values())


def test_a_write_during_a_cold_build_files_nothing(dlna_small, monkeypatch):
    from soniqboom.api import dlna_upnp
    st = dlna_small
    monkeypatch.setattr(dlna_upnp, "_AGG_KEYS", {})
    bumps = []

    def write_meanwhile():
        if not bumps:
            bumps.append(1)
            st._browse_seq += 1                 # (as a write on the loop would)
    seen = _spy_capture(monkeypatch, st, write_meanwhile)

    def learned() -> bool:
        return any(k[1:] == ("albums",) for k in dlna_upnp._AGG_KEYS)

    async def run():
        st._owner_thread = threading.get_ident()
        async with _client() as c:
            await _browse(c, "music/albums", lag=False)
            assert len(seen) == 1
            assert not learned()                                   # (not learned)
            assert not any(v[0] == st._browse_seq for v in st._agg_cache.values())
            await _browse(c, "music/albums", lag=False)              # (cold again)
            assert len(seen) == 2
            assert learned()
            await _browse(c, "music/albums", lag=False)              # (now warm)
            assert len(seen) == 2
    asyncio.run(run())


# ── #3 the near-match retry ─────────────────────────────────────────────────

@pytest.fixture(scope="module")
def words_big():
    """Every track has "album" and "artist"; half "albam" + "artast", half
    "albim" + "artust" — a typo of either word has three candidates on many
    tracks each."""
    rows = {}
    for k in range(N):
        a, b = ("albam", "artast") if k % 2 else ("albim", "artust")
        path = f"{LIB}/d{k // 50}/t{k}.mp3"
        tid = _ph(path)
        rows[tid] = {"id": tid, "path": path, "title": f"album {a} t{k}",
                     "artist": f"artist {b}", "album": f"set {k // 12}",
                     "format": "MP3", "added_at": 1_600_000_000 + k, "duration": 200.0,
                     "dir_hash": _ph(path.rsplit("/", 1)[0]), "scan_root_hash": _ph(LIB),
                     "is_duplicate_primary": True}
    s = _store(rows, (LIB,))
    gc.collect()
    return s


@pytest.mark.parametrize("typed,want,budget", [
    # (measured: 0.1 / 4.5 / 0.1 ms; every rewrite counted in full: 20 / 140 / 28 ms)
    ("albxm", {"albxm": "album"}, FUZZY_ONE_MS),
    ("albxm artxst", {"albxm": "album", "artxst": "artist"}, FUZZY_CPU_MS),
    ("albmu artsit", {"albmu": "album", "artsit": "artist"}, FUZZY_ONE_MS),
])
def test_typo_retry_of_library_wide_words_keeps_the_loop_free(words_big, monkeypatch, capsys,
                                                              typed, want, budget):
    from soniqboom.api import search
    from soniqboom.core import search_fuzzy
    st = words_big
    monkeypatch.setattr(store_mod, "_store", st)
    availability.reset_for_tests()
    search_fuzzy.ensure_sync(st)
    cpu = []

    async def run():
        st._owner_thread = threading.get_ident()
        for _ in range(3):
            state = search_sets.State(st)
            c0 = time.thread_time()
            fixed = await search.fuzzy_fallback(st, typed, None, state)
            cpu.append((time.thread_time() - c0) * 1000)
            assert fixed is not None and fixed[1] == want, fixed
    asyncio.run(run())
    with capsys.disabled():
        print(f"\nnear-match retry {typed!r} at {N:,}: loop CPU {[round(x, 2) for x in cpu]} ms")
    assert min(cpu) < budget, cpu


def test_the_cheap_count_of_a_word_that_starts_many_words_costs_no_more_than_the_set(capsys):
    """``store._query_hits`` with a word that starts thousands of index words
    ("g", typed while a search is being typed) unions that word's sets once,
    as ``_resolve_query`` does — not one set lookup per word per track tested
    (that cost ~1.5 s at 270K): within 3× the result set's own time, best of 3."""
    import random
    rnd = random.Random(1)
    gwords = ["g" + "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(6))
              for _ in range(15000)]
    rows = {}
    for k in range(54_000):
        path = f"{LIB}/d{k // 50}/t{k}.mp3"
        tid = _ph(path)
        rows[tid] = {"id": tid, "path": path, "title": f"song {rnd.choice(gwords)} {rnd.choice(gwords)}",
                     "artist": "hubbard" if k % 54 == 0 else f"artist{k % 3000}",
                     "album": f"set{k // 12}", "format": "MP3", "added_at": 1_600_000_000 + k,
                     "duration": 200.0, "dir_hash": _ph(path.rsplit("/", 1)[0]),
                     "scan_root_hash": _ph(LIB), "is_duplicate_primary": True}
    st = _store(rows, (LIB,))
    for q in ("hubbard g", "hubbard ga"):
        want = len(st._resolve_query(q))
        hits, sets = [], []
        for _ in range(3):
            c0 = time.thread_time()
            n = st._query_hits(q)
            hits.append((time.thread_time() - c0) * 1000)
            c0 = time.thread_time()
            st._resolve_query(q)
            sets.append((time.thread_time() - c0) * 1000)
            assert n == want
        with capsys.disabled():
            print(f"\n{q!r}: _query_hits {min(hits):.2f} ms, _resolve_query {min(sets):.2f} ms")
        assert min(hits) < 3 * min(sets) + 2.0, (q, hits, sets)
