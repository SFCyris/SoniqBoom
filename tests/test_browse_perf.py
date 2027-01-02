# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scoped web browse lists on a 500,000-track synthetic library (85 %
online collection tunes — Modland ones in 35,000 albums —, the rest own
files on a local folder and an FTP share; an account with 40,000 played
tunes), heap frozen as the server does after its load:

* ``view_scope.exclude_for`` cold ≤ 60 ms — the id sets built, with no
  hidden set, with one (the union), and with the id sets cold too;
* ``/api/library/albums?scope=…`` cold (after a library write) ≤ 250 ms,
  warm (memo hit, 200 with the body) ≤ 5 ms — cold ``mine``, warm ``mine``,
  then cold ``online`` (another input);
* the other scoped lists and ``/counts?scope=`` printed (``-s``).

Budgets asserted ×3 (a loaded test machine), on the medians."""
from __future__ import annotations

import asyncio
import gc
import random
import statistics
import time
from collections import OrderedDict

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import library
from soniqboom.api.users import optional_listener_uid
from soniqboom.core import availability, catalogue, view_scope
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

N = 500_000
HVSC = "https://hvsc.invalid/C64Music"
ML = "ftp://ftp.modland.invalid/pub/modules"
SHARE = "ftp://nas.invalid/music"
LOCAL = "/m/music"
NOW = 1_800_000_000
DAY = 86400
FACTOR = 3
EXCL_MS, COLD_MS, WARM_MS = 60, 250, 5


def _ph(s):
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def _rows():
    rnd = random.Random(11)
    rows = {}
    n_hvsc, n_ml, n_share = int(N * 0.15), int(N * 0.70), int(N * 0.03)
    n_local = N - n_hvsc - n_ml - n_share
    musicians = [f"Musician {i}" for i in range(4000)]
    hv, mh, sh, lh = _ph(HVSC), _ph(ML), _ph(SHARE), _ph(LOCAL)
    for k in range(n_hvsc):
        m = musicians[k % 1500]
        rows[f"h{k}"] = {
            "id": f"h{k}", "path": f"{HVSC}:/MUSICIANS/X/{m.replace(' ', '_')}/t{k}.sid",
            "title": f"Sid {k}", "artist": m, "format": "SID", "genre": [],
            "genre_derived": ["Scene", "SID", f"Group {k % 900}"] if k % 3 else ["Game", "SID"],
            "added_at": NOW - rnd.randrange(3 * 365 * DAY), "mtime": 0, "year": 1984 + k % 30,
            "scan_root_hash": hv, "dir_hash": f"hd{k // 20}", "duration": 0.0}
    fmts = ["ProTracker", "FastTracker 2", "ScreamTracker 3", "Impulse Tracker", "SNDH"]
    for k in range(n_ml):
        m = musicians[1500 + k % 2500]
        rows[f"m{k}"] = {
            "id": f"m{k}", "path": f"{ML}:/{fmts[k % 5]}/{m}/m{k}.mod", "title": f"Mod {k}",
            "artist": m, "format": fmts[k % 5], "genre": ["Tracker"],
            "album": f"{'!#1'[k % 3] if k % 7 == 0 else ''}Game {k // 10}",
            "added_at": NOW - rnd.randrange(3 * 365 * DAY), "mtime": 0, "year": 1990 + k % 25,
            "scan_root_hash": mh, "dir_hash": f"md{k // 30}", "duration": 0.0}
    for k in range(n_local):
        rows[f"l{k}"] = {
            "id": f"l{k}", "path": f"{LOCAL}/A{k // 400}/Album {k // 12}/{k}.flac",
            "title": f"Song {k}", "artist": f"Band {k // 120}", "album": f"Album {k // 12}",
            "genre": ["Rock" if k % 2 else "Pop"], "format": "FLAC",
            "added_at": NOW - 5 * 365 * DAY + k * 400, "mtime": 1.7e9, "year": 1970 + k % 50,
            "scan_root_hash": lh, "dir_hash": f"ld{k // 12}", "duration": 200.0}
    for k in range(n_share):
        rows[f"s{k}"] = {
            "id": f"s{k}", "path": f"{SHARE}:/S{k // 50}/{k}.mp3", "title": f"Share {k}",
            "artist": f"Act {k // 50}", "album": "" if k % 3 else f"Share Album {k // 10}",
            "genre": ["Jazz"], "format": "MP3", "added_at": NOW - 4 * 365 * DAY + k * 1000,
            "mtime": 1.7e9, "scan_root_hash": sh, "dir_hash": f"sd{k // 50}", "duration": 180.0}
    return rows


@pytest.fixture(scope="module")
def big():
    rows = _rows()
    s = TrackStore()
    s.bulk_load(rows, {}, {}, {}, {}, {}, {}, {}, {})
    s.rebuild_indexes()
    for r in (LOCAL, SHARE, HVSC, ML):
        s.upsert_scan_dir(r)
    s._aof_append = lambda *a, **k: None
    rnd = random.Random(3)
    for tid in rnd.sample(list(rows), 40_000):
        s.record_play(tid, at=NOW - rnd.randrange(800 * DAY), uid="user-c")
    gc.collect()
    gc.freeze()
    yield s
    gc.unfreeze()


@pytest.fixture
def installed(big, monkeypatch):
    s = big
    from soniqboom.core import filesource
    catalogue.register_root(HVSC, key="hvsc", label="HVSC")
    catalogue.register_root(ML, key="modland", label="Modland")

    class _Up:
        def is_offline(self):
            return False
    for r in (SHARE, HVSC, ML):
        monkeypatch.setitem(filesource._active_sources, r, _Up())
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    monkeypatch.setattr(view_scope, "_x_memo", OrderedDict())
    availability.reset_for_tests()
    yield s
    availability.reset_for_tests()
    catalogue.unregister_root(HVSC)
    catalogue.unregister_root(ML)


def _ms(fn):
    t0 = time.perf_counter()
    out = fn()
    return out, (time.perf_counter() - t0) * 1000


def test_scoped_lists_on_a_500k_library(installed):
    s = installed
    app = FastAPI()
    app.include_router(library.router, prefix="/api")
    app.dependency_overrides[optional_listener_uid] = lambda: "user-c"
    res: dict = {"excl": [], "excl_hidden": [], "excl_ids": [], "cold": {"mine": [], "online": []},
                 "warm": {"mine": [], "online": []}, "other": {}, "bytes": {}}

    async def run():
        await s.composer_index_async()
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            async def get(url, **params):
                t0 = time.perf_counter()
                r = await c.get(url, params=params)
                el = (time.perf_counter() - t0) * 1000
                assert r.status_code == 200, r.text[:300]
                return r, el
            for rnd in range(3):
                # a library write: every memo cold
                s.update_track_fields(f"l{rnd}", {"title": f"Song {rnd} again"})
                hidden = availability.hidden(s)
                # ``exclude_for`` cold, the scope's id sets already built …
                view_scope.ids(s, "mine")
                _x, el = _ms(lambda: view_scope.exclude_for(s, "mine", hidden))
                res["excl"].append(el)
                _x, el = _ms(lambda: view_scope.exclude_for(s, "online", hidden))
                res["excl"].append(el)
                # … with a hidden set (an offline drive, a restricted account):
                # the union is made
                some = frozenset(f"l{k}" for k in range(rnd, 50_000, 5))
                _x, el = _ms(lambda: view_scope.exclude_for(s, "mine", some))
                res["excl_hidden"].append(el)
                _x, el = _ms(lambda: view_scope.exclude_for(s, "online", some))
                res["excl_hidden"].append(el)
                # … and with them (the ids memo cold too: another write)
                s.update_track_fields(f"l{rnd}", {"title": f"Song {rnd} once more"})
                _x, el = _ms(lambda: view_scope.exclude_for(s, "mine", availability.hidden(s)))
                res["excl_ids"].append(el)
                s.update_track_fields(f"l{rnd}", {"title": f"Song {rnd}"})
                for scope in ("mine", "online"):           # cold mine, warm mine, cold online
                    r, el = await get("/api/library/albums", scope=scope, sort="added")
                    res["cold"][scope].append(el)
                    res["bytes"][scope] = len(r.content)
                    for _ in range(3):
                        _r, el = await get("/api/library/albums", scope=scope, sort="added")
                        res["warm"][scope].append(el)
            # the other lists, cold then warm (printed)
            for url, params in (("/api/library/artists", {"scope": "mine"}),
                                ("/api/library/artists", {"scope": "online"}),
                                ("/api/library/genres", {"scope": "online", "names": "0"}),
                                ("/api/library/composers", {"scope": "online"}),
                                ("/api/library/counts", {"scope": "mine"}),
                                ("/api/library/counts", {"scope": "online"}),
                                ("/api/library/albums", {"scope": "online", "sort": "played"}),
                                ("/api/library/albums", {"scope": "online", "sort": "random",
                                                         "seed": "5"}),
                                ("/api/library/artists", {"scope": "online", "sort": "played"}),
                                ("/api/library/albums", {}),
                                ):
                s.update_track_fields("l9", {"title": f"Song 9 {url}{params}"})
                _r, cold = await get(url, **params)
                _r, warm = await get(url, **params)
                res["other"][f"{url}?{'&'.join(f'{k}={v}' for k, v in params.items())}"] = (
                    round(cold, 1), round(warm, 1))
    asyncio.run(run())
    med = lambda v: statistics.median(v)       # noqa: E731
    print(f"\nscoped lists at {len(s._tracks):,} tracks — exclude_for cold median "
          f"{med(res['excl']):.1f} ms (max {max(res['excl']):.1f}), with a hidden set "
          f"{med(res['excl_hidden']):.1f} ms (max {max(res['excl_hidden']):.1f}), with the id sets "
          f"{med(res['excl_ids']):.1f} ms; /albums?sort=added cold mine "
          f"{med(res['cold']['mine']):.1f} / online {med(res['cold']['online']):.1f} ms, warm "
          f"mine {med(res['warm']['mine']):.2f} / online {med(res['warm']['online']):.2f} ms; "
          f"bodies {res['bytes']}; others (cold, warm ms) {res['other']}")
    assert med(res["excl"]) <= EXCL_MS * FACTOR
    assert med(res["excl_hidden"]) <= EXCL_MS * FACTOR
    # (the realistic cold path: the scope's id sets built too)
    assert med(res["excl_ids"]) <= EXCL_MS * FACTOR
    for scope in ("mine", "online"):
        assert med(res["cold"][scope]) <= COLD_MS * FACTOR, scope
        assert med(res["warm"][scope]) <= WARM_MS * FACTOR, scope
