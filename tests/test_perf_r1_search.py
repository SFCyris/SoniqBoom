# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Budget of the near-match retry of a search that finds nothing (U5 of the
R1 review; ``api.search.fuzzy_fallback``, ``core/search_fuzzy``) on a
synthetic 270K-track library with about 300K distinct words:

* warm (the table built): a ``/api/search/page`` request for a misspelt word
  — the empty search, the correction and the corrected search — under 50 ms
  of CPU time, best and median of 4 with a different typo each time
  (measured 3–4 ms on the dev Mac);
* cold: the first such request builds the table on a worker thread — its
  time is printed (measured ~0.9 s, 2.3M table keys, ~170 MB) and held under
  a generous 20 s;
* a search that finds something, or finds nothing with every word known,
  never builds the table (``_fuzzy`` stays None) — normal searches do the
  same work as before.

CPU time (``time.process_time``, every thread) so a parallel run passes.
In-process only: bare routers, a throw-away TrackStore.
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import random
import time

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import search, tracks as tracks_api
from soniqboom.api import users as users_api
from soniqboom.core import availability
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

N = 270_000
WORDS = 300_000
BUDGET_MS = 50


def _ph(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


@pytest.fixture(scope="module")
def big():
    rnd = random.Random(20261129)
    letters = "abcdefghijklmnopqrstuvwxyz"
    vocab: set[str] = set()
    while len(vocab) < WORDS:
        vocab.add("".join(rnd.choice(letters) for _ in range(rnd.choice((4, 5, 6, 7, 8, 9, 10, 12)))))
    vocab = sorted(vocab)
    rnd.shuffle(vocab)
    root = "/perf/lib"
    rows = {}
    for k in range(N):
        a, b = vocab[(2 * k) % WORDS], vocab[(2 * k + 1) % WORDS]
        path = f"{root}/d{k // 50}/t{k}.mp3"
        tid = _ph(path)
        rows[tid] = {"id": tid, "path": path, "title": f"{a} {b}",
                     "artist": f"artist {vocab[k % 4000]}", "album": f"album {k // 12}",
                     "format": "MP3", "added_at": 1_600_000_000 + k, "duration": 200.0,
                     "dir_hash": _ph(path.rsplit("/", 1)[0]), "scan_root_hash": _ph(root),
                     "is_duplicate_primary": True}
    # the words the typos are made from: each on a few tracks
    targets = ["hubbardian", "galwayesque", "daglishtune", "commandoes", "cybernoids"]
    for i, w in enumerate(targets):
        for j in range(3):
            tid = f"target{i}-{j}"
            rows[tid] = {"id": tid, "path": f"{root}/x/{tid}.mp3", "title": f"{w} {j}",
                         "artist": "x", "format": "MP3", "added_at": 1, "duration": 1.0,
                         "dir_hash": _ph(f"{root}/x"), "scan_root_hash": _ph(root),
                         "is_duplicate_primary": True}
    s = TrackStore()
    s.bulk_load(rows, {}, {}, {}, {}, {},
                {root: {"path": root, "status": "ok", "path_hash": _ph(root)}}, {}, {})
    s.rebuild_indexes()
    saved = store_mod._store
    store_mod._store = s
    gc.collect()
    gc.freeze()
    yield s, vocab
    gc.unfreeze()
    store_mod._store = saved


def _app() -> FastAPI:
    a = FastAPI()
    for m in (tracks_api, search):
        a.include_router(m.router, prefix="/api")
    a.dependency_overrides[users_api.optional_listener_uid] = lambda: None
    return a


async def _get(c, q, **extra):
    c0, w0 = time.process_time(), time.perf_counter()
    r = await c.get("/api/search/page", params={"q": q, "limit": 8, "fields": "list", **extra})
    ms = (time.process_time() - c0) * 1000
    wall = (time.perf_counter() - w0) * 1000
    assert r.status_code == 200, r.text
    return r.json(), ms, wall


def test_fuzzy_fallback_budget(big, monkeypatch, capsys):
    s, vocab = big
    monkeypatch.setattr(store_mod, "_store", s)
    availability.reset_for_tests()
    assert len(s._word_index) > WORDS

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()),
                                     base_url="http://t", timeout=120) as c:
            # normal searches: a hit, a prefix, known words with no common track
            for q in (vocab[0], vocab[1][:3], f"{vocab[0]} {vocab[5]}"):
                j, _ms, _w = await _get(c, q)
                assert j["corrected"] is None
            assert s._fuzzy is None                      # (never built for them)
            # cold: the first misspelt search builds the table
            j, cold_cpu, cold_wall = await _get(c, "hubbardain")
            assert j["corrected"] == {"hubbardain": "hubbardian"} and j["total"] == 3
            build_s = s._fuzzy.build_s
            # warm: other typos, other words
            warm = []
            for typo, fixed in (("galwayesqeu", "galwayesque"), ("daglishtuen", "daglishtune"),
                                ("comandoes", "commandoes"), ("cybrenoids", "cybernoids")):
                j, ms, _w = await _get(c, typo)
                assert j["corrected"] == {typo: fixed}, (typo, j["corrected"])
                warm.append(ms)
            return cold_cpu, cold_wall, build_s, warm
    cold_cpu, cold_wall, build_s, warm = asyncio.run(run())
    with capsys.disabled():
        print(f"\n[U5 fuzzy] {N:,} tracks, {len(s._word_index):,} words, "
              f"{len(s._fuzzy.table):,} table keys: cold {cold_wall:.0f} ms wall "
              f"({cold_cpu:.0f} ms CPU, build {build_s * 1000:.0f} ms); "
              f"warm {', '.join(f'{m:.1f}' for m in warm)} ms CPU")
    assert min(warm) < BUDGET_MS, warm
    assert sorted(warm)[len(warm) // 2] < BUDGET_MS, warm
    assert cold_wall < 20_000, cold_wall
