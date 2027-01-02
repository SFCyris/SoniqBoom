# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/home`` on a 500,000-track synthetic library (85 % online
collection tunes, the rest own files on a local folder and an FTP share;
three accounts: 5,000 plays, none, 40,000 played tunes; a Demozoo calendar
with parties on the day), heap frozen as the server does after its load:

* memo hit (nothing changed): ≤ 5 ms;
* the account's part rebuilt (a play), the library part kept: ≤ 20 ms;
* both cold (a library write): ≤ 150 ms, no single loop step > 50 ms.

The budgets asserted are three times those (a loaded test machine) — the
medians, and the worst cold build and loop step; the measured values are
printed (``-s``)."""
from __future__ import annotations

import asyncio
import gc
import random
import statistics
import time

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import home as home_api
from soniqboom.api import library
from soniqboom.api.users import require_user
from soniqboom.core import availability, catalogue, demozoo, view_scope
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

N = 500_000
HVSC = "https://hvsc.invalid/C64Music"
ML = "ftp://ftp.modland.invalid/pub/modules"
SHARE = "ftp://nas.invalid/music"
LOCAL = "/m/music"
NOW = int(time.time())
DAY = 86400
FACTOR = 3
HIT_MS, USER_MS, COLD_MS, STEP_MS = 5, 20, 150, 50


def _ph(s):
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def _rows():
    rnd = random.Random(11)
    rows = {}
    n_hvsc, n_ml = int(N * 0.15), int(N * 0.70)
    n_share = int(N * 0.03)
    n_local = N - n_hvsc - n_ml - n_share
    musicians = [f"Musician {i}" for i in range(4000)]
    hv, mh, sh, lh = _ph(HVSC), _ph(ML), _ph(SHARE), _ph(LOCAL)
    for k in range(n_hvsc):
        m = musicians[k % 1500]
        d = {"id": f"h{k}", "path": f"{HVSC}:/MUSICIANS/X/{m.replace(' ', '_')}/t{k}.sid",
             "title": f"Sid {k}", "artist": m, "format": "SID", "genre": ["SID"],
             "added_at": NOW - 3 * 365 * DAY + rnd.randrange(3 * 365 * DAY - 14 * DAY),
             "mtime": 0, "year": 1984 + k % 30, "scan_root_hash": hv,
             "dir_hash": f"hd{k // 20}", "is_duplicate_primary": True, "duration": 0.0}
        if k % 50 == 0:
            d.update(scene_party=f"Party{k % 400} {1988 + k % 30}", scene_compo="C64 Music",
                     scene_place=1 + (k // 50) % 6)
        rows[d["id"]] = d
    fmts = ["ProTracker", "FastTracker 2", "ScreamTracker 3", "Impulse Tracker", "SNDH",
            "SPC", "NSF", "TFMX Pro", "AY", "VGM"]
    for k in range(n_ml):
        m = musicians[1500 + k % 2500]
        recent = k < 1000                                   # (this week's additions)
        d = {"id": f"m{k}", "path": f"{ML}:/{fmts[k % 10]}/{m}/m{k}.mod", "title": f"Mod {k}",
             "artist": m, "format": fmts[k % 10], "genre": ["Tracker"],
             "added_at": (NOW - rnd.randrange(6 * DAY)) if recent else
             NOW - 3 * 365 * DAY + rnd.randrange(3 * 365 * DAY - 14 * DAY),
             "mtime": 0, "year": 1990 + k % 25, "scan_root_hash": mh,
             "dir_hash": f"md{k // 30}", "is_duplicate_primary": True, "duration": 0.0}
        rows[d["id"]] = d
    for k in range(n_local):
        d = {"id": f"l{k}", "path": f"{LOCAL}/A{k // 400}/Album {k // 12}/{k}.flac",
             "title": f"Song {k}", "artist": f"Band {k // 120}", "album": f"Album {k // 12}",
             "format": "FLAC", "added_at": NOW - 5 * 365 * DAY + k * 400,
             "mtime": 1.7e9, "year": 1970 + k % 50, "scan_root_hash": lh,
             "dir_hash": f"ld{k // 12}", "is_duplicate_primary": True, "duration": 200.0}
        rows[d["id"]] = d
    for k in range(n_share):
        d = {"id": f"s{k}", "path": f"{SHARE}:/S{k // 50}/{k}.mp3", "title": f"Share {k}",
             "artist": f"Act {k // 50}", "album": "" if k % 3 else f"Share Album {k // 10}",
             "format": "MP3", "added_at": NOW - 4 * 365 * DAY + k * 1000, "mtime": 1.7e9,
             "scan_root_hash": sh, "dir_hash": f"sd{k // 50}", "is_duplicate_primary": True,
             "duration": 180.0}
        rows[d["id"]] = d
    return rows


@pytest.fixture(scope="module")
def big():
    t0 = time.perf_counter()
    rows = _rows()
    s = TrackStore()
    s.bulk_load(rows, {}, {}, {}, {}, {}, {}, {}, {})
    s.rebuild_indexes()
    for r in (LOCAL, SHARE, HVSC, ML):
        s.upsert_scan_dir(r)
    s._aof_append = lambda *a, **k: None
    # Two listeners: one with a long history, one new.
    rnd = random.Random(3)
    ids = list(rows)
    uid = "user-a"
    for i in range(5000):
        tid = ids[rnd.randrange(len(ids))]
        s.record_play(tid, at=NOW - rnd.randrange(400 * DAY), uid=uid)
        if i % 25 == 0:
            s.push_history({"track_id": tid, "title": "", "artist": "", "ts": NOW - i}, uid=uid)
    for i in range(500):
        s.set_rating(ids[rnd.randrange(len(ids))], 1 + i % 5, uid=uid)
    # A heavy listener: 40,000 tunes played, 2,000 rated.
    for k, tid in enumerate(rnd.sample(ids, 40_000)):
        s.record_play(tid, at=NOW - rnd.randrange(800 * DAY), uid="user-c")
        if k % 20 == 0:
            s.set_rating(tid, 1 + k % 5, uid="user-c")
        if k % 100 == 0:
            s.push_history({"track_id": tid, "title": "", "artist": "", "ts": NOW - k},
                           uid="user-c")
    # (built at the server's start, in a worker thread — main.py)
    from soniqboom.core import skip_rules
    skip_rules.skip_ids(s)
    build_s = time.perf_counter() - t0
    gc.collect()
    gc.freeze()                              # (as the server does after its load)
    yield s, build_s
    gc.unfreeze()


@pytest.fixture
def installed(big, monkeypatch, tmp_path):
    s, _b = big
    from soniqboom.core import filesource
    from soniqboom.models.user import User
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
    # (parties on 21 December in the synthetic scene_party names: "PartyN YYYY")
    import datetime
    cal = [{"id": i, "name": f"Party{i} {1988 + i % 30}", "series_id": None, "series": "",
            "start": datetime.date(1988 + i % 30, 12, 21), "end": None}
           for i in range(0, 400, 7)]
    monkeypatch.setattr(demozoo, "party_calendar", lambda: cal)
    from soniqboom.core import radiodir
    monkeypatch.setattr(radiodir, "get_favorites", lambda uid: [])
    availability.reset_for_tests()
    home_api.clear()
    users = {u: User(id=u, username=u, password_hash="x", role="admin", created_at=0)
             for u in ("user-a", "user-b", "user-c")}
    yield s, users
    availability.reset_for_tests()
    home_api.clear()
    catalogue.unregister_root(HVSC)
    catalogue.unregister_root(ML)


async def _timed(coro):
    """(result, elapsed ms, the loop's longest pause ms) while ``coro`` runs."""
    gaps: list[float] = []
    done = False

    async def tick():
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(0)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now
    t = asyncio.create_task(tick())
    await asyncio.sleep(0)
    t0 = time.perf_counter()
    res = await coro
    el = (time.perf_counter() - t0) * 1000
    done = True
    await t
    return res, el, max(gaps) * 1000 if gaps else 0.0


def test_home_on_a_500k_library(installed, monkeypatch):
    s, users = installed
    # (each builder's own time, for the printout)
    from soniqboom.core import home as core_home
    steps: dict = {}

    def timed(make):
        def wrap(*a, **kw):
            out = []
            for name, fn in make(*a, **kw):
                def run(o, fn=fn, name=name):
                    t0 = time.perf_counter()
                    fn(o)
                    ms = (time.perf_counter() - t0) * 1000
                    steps[name] = max(steps.get(name, 0.0), ms)
                out.append((name, run))
            return out
        return wrap
    monkeypatch.setattr(core_home, "library_steps", timed(core_home.library_steps))
    monkeypatch.setattr(core_home, "user_steps", timed(core_home.user_steps))
    app = FastAPI()
    app.include_router(home_api.router, prefix="/api")
    who = {"u": users["user-a"]}
    app.dependency_overrides[require_user] = lambda: who["u"]

    async def run():
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            async def get(scope):
                r = await c.get("/api/home", params={"scope": scope, "date": "12-21"})
                assert r.status_code == 200, r.text[:300]
                return r
            # (the composer identities are built at the server's start)
            await s.composer_index_async()
            out = {"cold": [], "user": [], "hit": [], "step": [], "bytes": {}}
            for rnd in range(3):
                for scope in ("mine", "online", "all"):
                    for u in ("user-a", "user-b", "user-c"):
                        who["u"] = users[u]
                        # both parts cold: a library write
                        s.update_track_fields(f"l{rnd}", {"title": f"Song {rnd} again"})
                        r, el, gap = await _timed(get(scope))
                        out["cold"].append(el)
                        out["step"].append(gap)
                        out["bytes"][scope] = len(r.content)
                        body = r.json()
                        assert body["scope"] == scope and not body["warming"]
                        # the account's part only: a play
                        s.record_play(f"m{rnd}", uid=u)
                        _r, el, gap = await _timed(get(scope))
                        out["user"].append(el)
                        out["step"].append(gap)
                        # nothing changed
                        _r, el, gap = await _timed(get(scope))
                        out["hit"].append(el)
            return out, body
    out, body = asyncio.run(run())
    med = {k: statistics.median(v) for k, v in out.items() if k != "bytes"}
    mx = {k: max(v) for k, v in out.items() if k != "bytes"}
    print(f"\n/api/home at {len(s._tracks):,} tracks — median / max ms: "
          f"cold {med['cold']:.1f} / {mx['cold']:.1f}, user part {med['user']:.1f} / "
          f"{mx['user']:.1f}, memo hit {med['hit']:.1f} / {mx['hit']:.1f}; longest loop "
          f"step {mx['step']:.1f} ms; bodies {out['bytes']}; rows "
          f"{[r['id'] for r in body['rows']]}; slowest builders (max ms) "
          f"{ {k: round(v, 1) for k, v in sorted(steps.items(), key=lambda kv: -kv[1])} }")
    assert body["rows"] and any(r["id"] == "rediscover" for r in body["rows"])
    assert med["cold"] <= COLD_MS * FACTOR and mx["cold"] <= COLD_MS * FACTOR
    assert med["user"] <= USER_MS * FACTOR
    assert med["hit"] <= HIT_MS * FACTOR
    assert mx["step"] <= STEP_MS * FACTOR
    assert max(out["bytes"].values()) <= 120_000 * 2
