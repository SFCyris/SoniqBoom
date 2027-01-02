# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The radio stations (UX8 item 3): ``core/radio.py`` ``build_station`` /
``station_pool`` / ``station_list`` and ``GET /api/smart/stations``,
``GET /api/smart/station``, ``GET /api/smart/recently-added?scope=``.

* the deal's weights, over 200 seeds (5-star, ♥, recent plays, "Not
  this"), own music first in *Everything* (D11), variety;
* the stations a scope lists, Deep cuts (D15), a new account's winners
  first, ``q`` (P9's header Radio key) and its 422, ``exclude``, the seeded
  kind, the scope of Recently Added;
* the memo (cold / warm with different scopes, a library write), library
  access, no file fetched;
* a 500,000-track synthetic library with the heap frozen: ``/smart/station``
  ≤ 50 ms, ``/smart/stations`` ≤ 80 ms cold and ≤ 5 ms warm (asserted ×3,
  measured values printed with ``-s``).

The app-level tests run on ``tests/test_home_api.py``'s ``home`` library:
own music (albums, loose files, 30 SID tunes by Rob Hubbard, 30 ProTracker
modules by Lizardking), an FTP share, HVSC (40 SID tunes by Martin Galway,
10 of them compo winners, and Monty on the Run) and Modland (30 modules by
Jester)."""
from __future__ import annotations

import collections
import random
import statistics

import pytest

from test_home_api import HVSC, ML, home  # noqa: F401 — home is a fixture

from soniqboom.core import radio


@pytest.fixture(autouse=True)
def _fresh_memos():
    radio.clear()
    yield
    radio.clear()


# ── the deal (pure) ─────────────────────────────────────────────────────────

def _pool(n=300, artists=60, prefix="t"):
    return [{"id": f"{prefix}{i}", "artist": f"A{i % artists}"} for i in range(n)]


def _ranks(target: str, runs=200, **kw):
    out = []
    for seed in range(runs):
        cands = kw.pop("cands", None) or _pool()
        dealt = radio.build_station("library", candidates=cands, limit=len(cands),
                                    rng=random.Random(seed), **kw)
        ids = [t["id"] for t in dealt]
        out.append(ids.index(target) if target in ids else len(ids))
        kw["cands"] = cands
    return out


def test_a_five_star_tune_is_dealt_early_and_a_heart_beats_its_unrated_twin():
    n = 300
    five = _ranks("t7", ratings={"t7": 5})
    plain = _ranks("t7")
    heart = _ranks("t7", stars={"t7"})
    twin = _ranks("t8", stars={"t7"})               # (t8: the same, no ♥)
    print(f"\nmean rank of {n}: 5-star {statistics.mean(five):.0f}, unrated "
          f"{statistics.mean(plain):.0f}, ♥ {statistics.mean(heart):.0f} vs its twin "
          f"{statistics.mean(twin):.0f}")
    assert statistics.mean(five) < n / 3
    assert statistics.mean(heart) < statistics.mean(twin)
    assert statistics.mean(heart) < n / 3
    assert n / 3 < statistics.mean(plain) < 2 * n / 3        # (the control)


def test_the_last_plays_and_a_fresh_not_this_wait_for_the_rest():
    recent = [f"t{i}" for i in range(0, 80, 2)]             # 40 plays
    nt = {"t1": 1.0, "t3": 0.9}
    hits = collections.Counter()
    for seed in range(200):
        dealt = radio.build_station("library", candidates=_pool(200), limit=30,
                                    recent_ids=recent, not_this=nt, rng=random.Random(seed))
        ids = {t["id"] for t in dealt}
        assert len(dealt) == 30
        assert not ids & set(recent), seed
        hits.update(ids & set(nt))
    assert hits["t1"] <= 10 and hits["t3"] <= 10, hits     # absent from ≥ 95 %
    # … an old "Not this" (decayed) is dealt again; the pool running out
    # deals the last tier too
    old = radio.not_this_decay({"t1": 0.0}, now=91 * 86400)
    assert old == {}
    dealt = radio.build_station("library", candidates=_pool(50), limit=50,
                                recent_ids=recent[:5], rng=random.Random(1))
    assert {t["id"] for t in dealt[-5:]} == set(recent[:5])


def test_own_music_takes_three_of_four_picks_in_everything():
    own = {f"o{i}" for i in range(300)}
    cands = [{"id": i, "artist": f"A{k % 50}"} for k, i in enumerate(sorted(own))]
    cands += [{"id": f"c{i}", "artist": f"C{i % 50}"} for i in range(900)]
    ratios = []
    for seed in range(50):
        dealt = radio.build_station("library", candidates=cands, own_ids=own, scope="all",
                                    limit=40, rng=random.Random(seed))
        ratios.append(sum(t["id"] in own for t in dealt) / len(dealt))
    print(f"\nown share in all: mean {statistics.mean(ratios):.3f}, "
          f"min {min(ratios):.3f}, max {max(ratios):.3f}")
    assert all(0.65 <= r <= 0.85 for r in ratios)
    # scope mine / online, or another kind: no own-first rule
    dealt = radio.build_station("platform", candidates=cands, own_ids=own, scope="all",
                                limit=40, rng=random.Random(3))
    assert sum(t["id"] in own for t in dealt) < 25


def test_variety_holds_while_other_artists_remain_and_one_composer_still_plays():
    cands = [{"id": f"x{i}", "artist": "Solo" if i < 40 else f"B{i}"} for i in range(60)]
    dealt = radio.build_station("library", candidates=cands, limit=20, rng=random.Random(2))
    arts = [t["artist"] for t in dealt]
    assert arts.count("Solo") <= radio._MAX_PER_ARTIST
    assert all(a != b for a, b in zip(arts, arts[1:]))
    one = [{"id": f"y{i}", "artist": "Solo"} for i in range(30)]
    assert len(radio.build_station("library", candidates=one, limit=30)) == 30


def test_in_everything_the_last_tier_and_variety_come_before_three_of_four_own():
    """(review findings 2–4) Own music that is all recent plays, one artist
    or a "Not this" doesn't jump ahead of the online candidates."""
    own = {f"o{i}" for i in range(30)}
    cands = [{"id": f"o{i}", "artist": f"O{i}"} for i in range(30)]
    cands += [{"id": f"c{i}", "artist": f"C{i % 200}"} for i in range(2000)]
    recent = [f"o{i}" for i in range(20)]
    worst_recent, nt_hits = 30, 0
    for seed in range(200):
        dealt = radio.build_station("library", candidates=cands, own_ids=own, scope="all",
                                    limit=30, recent_ids=recent, not_this={"o25": 1.0},
                                    rng=random.Random(seed))
        ids = [t["id"] for t in dealt]
        hit = [k for k, i in enumerate(ids) if i in set(recent)]
        worst_recent = min([worst_recent, *hit])
        nt_hits += "o25" in ids
        assert sum(i in own for i in ids) == 9          # (the 9 own tunes left, 3 of 4 first)
    assert worst_recent == 30 and nt_hits == 0, (worst_recent, nt_hits)
    # one own artist: the cap holds while the online side has others
    solo = [{"id": f"s{i}", "artist": "Solo"} for i in range(100)]
    rest = [{"id": f"c{i}", "artist": f"C{i % 200}"} for i in range(2000)]
    dealt = radio.build_station("library", candidates=solo + rest,
                                own_ids={f"s{i}" for i in range(100)}, scope="all",
                                limit=30, rng=random.Random(4))
    arts = [t["artist"] for t in dealt]
    assert arts.count("Solo") == radio._MAX_PER_ARTIST
    assert all(a != b for a, b in zip(arts, arts[1:]))


def test_a_not_this_holds_back_even_a_hearted_five_star_tune_for_60_days():
    fav = {"ratings": {"t9": 5}, "stars": {"t9"}}
    for nt, held in ((1.0, True), (0.34, True), (0.3, False)):
        hits = 0
        for seed in range(200):
            dealt = radio.build_station("library", candidates=_pool(300), limit=30,
                                        not_this={"t9": nt}, rng=random.Random(seed), **fav)
            hits += "t9" in {t["id"] for t in dealt}
        print(f"\n5-star ♥ with Not this at decay {nt}: dealt in {hits}/200 mixes of 30")
        assert (hits == 0) if held else hits > 20, (nt, hits)
    # (decay 1/3 of the way = day 60 of 90)
    assert abs((1 - radio.NOT_THIS_HOLD) * 90 - 60) < 1e-9


# ── through the app ─────────────────────────────────────────────────────────

def _stations(home, who, **params):
    r = home.as_(who).get("/api/smart/stations", params=params)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


def _deal(home, who, status=200, **params):
    r = home.as_(who).get("/api/smart/station", params=params)
    assert r.status_code == status, (r.status_code, r.text[:300])
    return r.json()


def _is_cat(home, tid):
    p = home.store.get_track(tid)["path"]
    return p.startswith(HVSC) or p.startswith(ML)


def test_the_stations_a_scope_holds(home):
    got = {sc: _stations(home, "lis", scope=sc) for sc in ("mine", "online", "all")}
    for sc, body in got.items():
        assert body["scope"] == sc
        kinds = [(s["kind"], s["key"]) for s in body["stations"]]
        assert kinds[0] == ("library", "library"), kinds
        assert ("platform", "chip:sid") in kinds and ("platform", "chip:paula") in kinds
        assert all(s["kind"] != "deep" for s in body["stations"])     # (no plays yet)
        lib = body["stations"][0]
        q = {"mine": "source:local,share", "online": "source:collection", "all": ""}[sc]
        assert lib["total"] == home.count("lis", q), (sc, lib["total"])
        for s in body["stations"]:
            assert s["total"] >= 25 and s["label"] and isinstance(s["names"], list)
    sid = {sc: next(s for s in b["stations"] if s["key"] == "chip:sid")
           for sc, b in got.items()}
    assert (sid["mine"]["total"], sid["online"]["total"], sid["all"]["total"]) == (30, 41, 71)
    assert sid["all"]["label"] == "C64 Radio" and "Rob Hubbard" in sid["mine"]["names"]
    print(f"\nstations: { {sc: [(s['key'], s['total']) for s in b['stations']] for sc, b in got.items()} }")
    # the default: the account's view_scope, else all
    assert _stations(home, "lis")["scope"] == "all"
    home.users.set_prefs(home.accts["lis"].id, {"view_scope": "online"})
    assert _stations(home, "lis")["scope"] == "online"
    assert _stations(home, "lis", scope="mine")["scope"] == "mine"
    assert home.as_("lis").get("/api/smart/stations", params={"scope": "x"}).status_code == 422


def test_a_scope_deals_only_its_own_tunes_and_everything_puts_own_music_first(home):
    for _ in range(5):
        mine = _deal(home, "lis", kind="library", scope="mine", limit=40)["tracks"]
        assert len(mine) == 40 and not any(_is_cat(home, t["id"]) for t in mine)
        onl = _deal(home, "lis", kind="library", scope="online", limit=40)["tracks"]
        assert len(onl) == 40 and all(_is_cat(home, t["id"]) for t in onl)
    shares = []
    for _ in range(10):
        body = _deal(home, "lis", kind="library", scope="all", limit=40)
        assert body["kind"] == "library" and body["label"] == "Library Radio"
        shares.append(sum(not _is_cat(home, t["id"]) for t in body["tracks"]) / 40)
    print(f"\nown share (all, 40 picks): {shares}")
    assert all(0.65 <= s <= 0.85 for s in shares)
    # a platform station: its chip only
    sid = _deal(home, "lis", kind="platform", key="chip:sid", scope="all", limit=30)
    assert sid["label"] == "C64 Radio"
    assert {home.store.get_track(t["id"])["format"] for t in sid["tracks"]} == {"SID"}
    assert _deal(home, "lis", 404, kind="platform", key="chip:nothing")
    assert home.as_("lis").get("/api/smart/station", params={"kind": "x"}).status_code == 422


def test_deep_cuts_are_unplayed_tunes_of_the_most_played_composers(home):
    played = home.ids["sid"][:3] + home.ids["ml"][:2]
    for tid in played:
        home.play("lis", tid, n=2)
    home.play("lis", home.ids["album"][0])
    st = _stations(home, "lis", scope="all")["stations"]
    deep = next(s for s in st if s["kind"] == "deep")
    assert deep["label"] == "Deep cuts" and deep["names"][:2] == ["Rob Hubbard", "Jester"]
    # Rob Hubbard 27 + Jester 28 + Band A 5 unplayed
    assert deep["total"] == 27 + 28 + 5, deep
    for _ in range(5):
        got = _deal(home, "lis", kind="deep", scope="all", limit=50)["tracks"]
        assert len(got) == 50
        assert {t["artist"] for t in got} <= {"Rob Hubbard", "Jester", "Band A"}
        assert not {t["id"] for t in got} & set(played + home.ids["album"][:1])
    mine = _deal(home, "lis", kind="deep", scope="mine", limit=60)["tracks"]
    assert mine and not any(_is_cat(home, t["id"]) for t in mine)
    # another account's plays are not this one's
    assert all(s["kind"] != "deep" for s in _stations(home, "ro", scope="all")["stations"])


def test_a_new_account_hears_the_compo_winners_first(home):
    winners = set(home.ids["hvsc"][:10])
    firsts = []
    for _ in range(6):
        got = _deal(home, "ro", kind="library", scope="online", limit=10)["tracks"]
        ids = [t["id"] for t in got]
        assert ids[0] in winners
        firsts.append(sum(i in winners for i in ids[:7]))
    assert all(n >= 4 for n in firsts), firsts           # (one composer: the cap of 4)
    # an account that has played: no winners tier
    home.play("lis", home.ids["sid"][0])
    plain = [sum(t["id"] in winners for t in _deal(home, "lis", kind="library",
                                                   scope="online", limit=7)["tracks"])
             for _ in range(12)]
    print(f"\nwinners in the first 7: new account {firsts}, a listener {plain}")
    assert statistics.mean(plain) < statistics.mean(firsts)


def test_q_narrows_a_station_and_a_search_naming_nothing_is_refused(home):
    got = _deal(home, "lis", kind="library", scope="all", q='artist:"Lizardking"', limit=30)
    assert len(got["tracks"]) == 30 and {t["artist"] for t in got["tracks"]} == {"Lizardking"}
    got = _deal(home, "lis", kind="library", scope="online", q='artist:"Lizardking"')
    assert got["tracks"] == []                                     # (AND-ed with the scope)
    for bad in ("", "   ", "-zebra", "&", "'", '""'):
        r = home.as_("lis").get("/api/smart/station",
                                params={"kind": "library", "q": bad})
        assert r.status_code == 422, (bad, r.status_code, r.text[:200])
    # exclude: what's queued is not dealt again
    first = [t["id"] for t in _deal(home, "lis", kind="library", scope="mine",
                                    q='artist:"Rob Hubbard"', limit=20)["tracks"]]
    again = _deal(home, "lis", kind="library", scope="mine", q='artist:"Rob Hubbard"',
                  limit=30, exclude=",".join(first))["tracks"]
    assert len(again) == 10 and not {t["id"] for t in again} & set(first)


def test_the_seeded_kind_is_the_instant_mix_narrowed_to_the_scope(home):
    seed = home.ids["sid"][0]
    got = _deal(home, "lis", kind="seed", seed=seed, scope="mine", limit=20)
    assert got["kind"] == "seed" and got["key"] == seed and got["label"] == "Own Sid 0"
    ids = [t["id"] for t in got["tracks"]]
    # (the Instant Mix's own rules: at most 4 by one artist — 4 Rob Hubbard)
    assert ids[0] == seed and 6 <= len(ids) <= 21 and len(set(ids)) == len(ids)
    assert not any(_is_cat(home, i) for i in ids)
    again = _deal(home, "lis", kind="seed", seed=seed, scope="mine", exclude=",".join(ids[1:]))
    assert not set(t["id"] for t in again["tracks"][1:]) & set(ids[1:])
    # the seed among the queued ids (autoplay sends them): its label stays
    queued = _deal(home, "lis", kind="seed", seed=seed, scope="mine", exclude=",".join(ids))
    assert queued["label"] == "Own Sid 0" and seed not in [t["id"] for t in queued["tracks"]]
    mix = home.as_("lis").get("/api/smart/radio", params={"seed": seed, "limit": 20}).json()
    assert mix[0]["id"] == seed and any(_is_cat(home, t["id"]) for t in mix)   # (all)
    assert _deal(home, "lis", 422, kind="seed")
    assert _deal(home, "lis", 404, kind="seed", seed="no-such-id")


def test_recently_added_by_scope(home):
    def ids(**p):
        r = home.as_("lis").get("/api/smart/recently-added", params={"limit": 20, **p})
        assert r.status_code == 200, r.text[:200]
        return [t["id"] for t in r.json()]
    plain, every = ids(), ids(scope="all")
    assert plain == every and len(plain) == 20
    mine, onl = ids(scope="mine"), ids(scope="online")
    assert mine and not any(_is_cat(home, i) for i in mine)
    assert onl and all(_is_cat(home, i) for i in onl)
    # the same order as the unscoped list, restricted
    full = [t["id"] for t in home.as_("lis").get("/api/smart/recently-added",
                                                 params={"limit": 500}).json()]
    assert mine == [i for i in full if not _is_cat(home, i)][:20]
    assert onl == [i for i in full if _is_cat(home, i)][:20]
    # (a set small enough to be ranked directly: the same order)
    from soniqboom.api import smart
    small = set(home.ids["hvsc"][:12])
    direct = [t["id"] for t in smart._recent_in(home.store, small, 8, None)]
    assert direct == [i for i in full if i in small][:8]
    # the scope's order is kept per browse state: a track added since is first
    from test_home_api import row
    import time as _t
    r = row(f"{home.music}/New/n.wav", home.music, 901, title="Newest",
            added_at=int(_t.time()) + 60)
    home.store.upsert_track(r)
    assert ids(scope="mine")[0] == r["id"] and ids(scope="online") == onl


def test_a_restricted_account_deals_only_what_it_sees(home):
    for sc in ("all", "mine", "online"):
        st = _stations(home, "res", scope=sc)["stations"]
        if sc == "online":
            assert st == []
        for _ in range(3):
            got = _deal(home, "res", kind="library", scope=sc, limit=60)["tracks"]
            assert all(home.store.get_track(t["id"])["path"].startswith(home.music)
                       for t in got)
    lib = _stations(home, "res", scope="all")["stations"][0]
    assert lib["total"] == home.count("res", "")


def test_deep_cuts_name_no_composer_the_account_cannot_see(home):
    """(review finding 1) Plays of a track the account no longer sees count
    for nothing: neither its composer's name nor its tunes."""
    for tid in home.ids["hvsc"][:6]:
        home.play("res", tid, n=3)                          # (hidden from res)
    for tid in home.ids["sid"][:2]:
        home.play("res", tid)
    deep = next(s for s in _stations(home, "res", scope="all")["stations"]
                if s["kind"] == "deep")
    assert deep["names"] == ["Rob Hubbard"] and deep["total"] == 28, deep
    got = _deal(home, "res", kind="deep", scope="all", limit=60)["tracks"]
    assert {t["artist"] for t in got} == {"Rob Hubbard"} and len(got) == 28
    # the control: an account that sees HVSC gets Martin Galway first
    for tid in home.ids["hvsc"][:6]:
        home.play("lis", tid, n=3)
    for tid in home.ids["sid"][:2]:
        home.play("lis", tid)
    deep = next(s for s in _stations(home, "lis", scope="all")["stations"]
                if s["kind"] == "deep")
    assert deep["names"][:2] == ["Martin Galway", "Rob Hubbard"], deep


def test_the_station_list_memo_cold_warm_and_a_library_write(home, monkeypatch):
    calls = []
    real = radio._listed

    def counted(store, scope, vkey):
        calls.append(scope)
        return real(store, scope, vkey)
    monkeypatch.setattr(radio, "_listed", counted)
    a = _stations(home, "lis", scope="mine")
    b = _stations(home, "lis", scope="online")            # (cold: another scope)
    assert calls == ["mine", "online"] and a != b
    assert _stations(home, "lis", scope="mine") == a        # (warm)
    assert _stations(home, "adm", scope="mine") == a        # (another account, same view)
    assert calls == ["mine", "online"]
    # a library write: built again, and the new track counted
    from test_home_api import row
    r = row(f"{home.music}/New/n.wav", home.music, 900, title="Brand New")
    home.store.upsert_track(r)
    c = _stations(home, "lis", scope="mine")
    assert calls == ["mine", "online", "mine"]
    assert c["stations"][0]["total"] == a["stations"][0]["total"] + 1


def test_listing_and_dealing_stations_fetches_no_collection_file(home, monkeypatch):
    from soniqboom.core import catalogue, filesource
    from test_home_api import _CountingSource
    srcs = {}
    for root in (HVSC, ML):
        srcs[root] = _CountingSource(b"M.K." * 600)
        monkeypatch.setitem(filesource._active_sources, root, srcs[root])
    monkeypatch.setattr(catalogue, "_new_fetches", collections.deque())
    home.play("lis", home.ids["hvsc"][3], n=3)
    home.play("lis", home.ids["ml"][3], n=3)
    dealt = set()
    for sc in ("mine", "online", "all"):
        for s in _stations(home, "lis", scope=sc)["stations"]:
            got = _deal(home, "lis", kind=s["kind"], key=s["key"], scope=sc, limit=60)
            dealt |= {t["id"] for t in got["tracks"]}
        got = _deal(home, "lis", kind="seed", seed=home.ids["hvsc"][5], scope=sc)
        dealt |= {t["id"] for t in got["tracks"]}
    r = home.as_("lis").post("/api/smart/not-this", json={"track_id": home.ids["ml"][4]})
    assert r.status_code == 200
    home.as_("lis").get("/api/smart/recently-added", params={"scope": "online"})
    cat = {t for t in dealt if _is_cat(home, t)}
    assert len(cat) >= 40
    assert all(not s.calls for s in srcs.values()), {k: s.calls[:3] for k, s in srcs.items()}
    assert not catalogue._new_fetches
    print(f"\nno-fetch: {len(cat)} collection tunes dealt, 0 source calls, 0 fetches")


# ── 500,000 tracks ──────────────────────────────────────────────────────────

STATION_MS, LIST_COLD_MS, LIST_WARM_MS, FACTOR = 50, 80, 5, 3


@pytest.fixture(scope="module")
def big500():
    import gc
    import test_home_perf as hp
    from soniqboom.core.store import TrackStore
    rows = hp._rows()
    s = TrackStore()
    s.bulk_load(rows, {}, {}, {}, {}, {}, {}, {}, {})
    s.rebuild_indexes()
    for r in (hp.LOCAL, hp.SHARE, hp.HVSC, hp.ML):
        s.upsert_scan_dir(r)
    s._aof_append = lambda *a, **k: None
    rnd = random.Random(5)
    ids = list(rows)
    for i in range(5000):
        tid = ids[rnd.randrange(len(ids))]
        s.record_play(tid, uid="user-a")
        if i % 25 == 0:
            s.push_history({"track_id": tid, "title": "", "artist": "", "ts": i}, uid="user-a")
    for i in range(500):
        s.set_rating(ids[rnd.randrange(len(ids))], 1 + i % 5, uid="user-a")
    from soniqboom.core import skip_rules
    skip_rules.skip_ids(s)
    gc.collect()
    gc.freeze()
    yield s, hp
    gc.unfreeze()


def test_stations_on_a_500k_library(big500, monkeypatch, tmp_path):
    import asyncio
    import time

    import httpx
    from fastapi import FastAPI

    from soniqboom.api import smart
    from soniqboom.api.users import current_user, listener_uid
    from soniqboom.core import availability, catalogue, filesource, view_scope
    from soniqboom.core import store as store_mod
    from soniqboom.core import subsonic_state
    s, hp = big500
    catalogue.register_root(hp.HVSC, key="hvsc", label="HVSC")
    catalogue.register_root(hp.ML, key="modland", label="Modland")

    class _Up:
        def is_offline(self):
            return False
    for r in (hp.SHARE, hp.HVSC, hp.ML):
        monkeypatch.setitem(filesource._active_sources, r, _Up())
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    subsonic_state.reset_state(tmp_path / "ss.json")
    availability.reset_for_tests()
    app = FastAPI()
    app.include_router(smart.router, prefix="/api")
    who = {"u": "user-a"}
    app.dependency_overrides[listener_uid] = lambda: who["u"]
    app.dependency_overrides[current_user] = lambda: None
    try:
        async def run():
            tr = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
                async def timed(url, **params):
                    t0 = time.perf_counter()
                    r = await c.get(url, params=params)
                    el = (time.perf_counter() - t0) * 1000
                    assert r.status_code == 200, r.text[:300]
                    return r.json(), el
                out = collections.defaultdict(list)
                for rnd in range(3):
                    for sc in ("all", "mine", "online"):        # (cold: each scope new)
                        s.update_track_fields(f"l{rnd}", {"title": f"Song {rnd} again"})
                        body, el = await timed("/api/smart/stations", scope=sc)
                        out["list_cold"].append(el)
                        _b, el = await timed("/api/smart/stations", scope=sc)
                        out["list_warm"].append(el)
                        for st in body["stations"]:
                            got, el = await timed("/api/smart/station", kind=st["kind"],
                                                  key=st["key"], scope=sc)
                            assert len(got["tracks"]) == 30, (st, len(got["tracks"]))
                            out["station"].append(el)
                            out["kinds"].append(st["kind"])
                return out, body
        out, body = asyncio.run(run())
    finally:
        catalogue.unregister_root(hp.HVSC)
        catalogue.unregister_root(hp.ML)
        availability.reset_for_tests()
        subsonic_state.reset_state()
    med = {k: statistics.median(v) for k, v in out.items() if k != "kinds"}
    mx = {k: max(v) for k, v in out.items() if k != "kinds"}
    print(f"\n{len(s._tracks):,} tracks — median / max ms: /smart/stations cold "
          f"{med['list_cold']:.1f} / {mx['list_cold']:.1f}, warm {med['list_warm']:.2f} / "
          f"{mx['list_warm']:.2f}; /smart/station {med['station']:.1f} / "
          f"{mx['station']:.1f} over {len(out['station'])} deals "
          f"{dict(collections.Counter(out['kinds']))}; last list "
          f"{[(x['key'], x['total']) for x in body['stations']]}")
    p90 = {k: sorted(v)[int(len(v) * 0.9)] for k, v in out.items() if k != "kinds"}
    print(f"90th percentile ms: {p90}")
    assert med["list_cold"] <= LIST_COLD_MS * FACTOR
    assert med["list_warm"] <= LIST_WARM_MS * FACTOR
    assert med["station"] <= STATION_MS * FACTOR
    assert p90["station"] <= STATION_MS * FACTOR    # (warm list: median only — one CPU
    #  stall under a parallel suite lifts a 2 ms read's 90th percentile past 15 ms)


def test_deep_cuts_know_one_musician_by_all_spellings(home):
    """Own tunes are tagged "Rob Hubbard", HVSC's file him as "Hubbard Rob":
    one composer — his catalogue tunes are deep cuts too, named once."""
    for tid in home.ids["sid"][:3]:
        home.play("lis", tid)
    assert home.store.composer_index() is not None
    monty = next(i for i in home.ids["hvsc"]
                 if home.store.get_track(i)["title"] == "Monty on the Run")
    deep = next(s for s in _stations(home, "lis", scope="all")["stations"] if s["kind"] == "deep")
    assert deep["names"] == ["Rob Hubbard"] and deep["total"] == 27 + 1, deep
    got = _deal(home, "lis", kind="deep", scope="all", limit=60)["tracks"]
    assert monty in {t["id"] for t in got}
    # played under both spellings: still one name
    home.play("lis", monty)
    deep = next(s for s in _stations(home, "lis", scope="all")["stations"] if s["kind"] == "deep")
    assert deep["names"] == ["Rob Hubbard"] and deep["total"] == 27, deep
    # an account that doesn't see HVSC gets none of it
    home.play("res", home.ids["sid"][0])
    got = _deal(home, "res", kind="deep", scope="all", limit=60)["tracks"]
    assert got and monty not in {t["id"] for t in got}


def test_deep_cuts_without_built_identities_keep_the_tags(home, monkeypatch):
    monkeypatch.setattr(type(home.store), "composer_index_built", lambda self: None)
    for tid in home.ids["sid"][:3]:
        home.play("lis", tid)
    deep = next(s for s in _stations(home, "lis", scope="all")["stations"] if s["kind"] == "deep")
    assert deep["names"] == ["Rob Hubbard"] and deep["total"] == 27, deep


def test_deep_cuts_leave_a_band_that_shares_a_musicians_name_alone(monkeypatch):
    """"Drax" the band and Thomas Mogensen (DRAX), the C64 composer."""
    from test_composer_identity import ROWS, _row
    from soniqboom.core import radio
    from soniqboom.core.store import TrackStore
    store = TrackStore()
    band = [_row(f"/m/pop/drax/{i}.flac", "FLAC", "Drax", title=f"Band {i}") for i in range(4)]
    for r in ROWS + band:
        store.upsert_track(dict(r))
    drax = store.composer_index().find("Drax")
    assert drax is not None and band[0]["id"] not in drax.ids
    titles = {}
    for played in (band[0]["id"], sorted(drax.ids)[0]):
        monkeypatch.setattr(store, "play_stats_view", lambda u, p=played: {p: {"count": 9}})
        radio._DEEP.clear()
        pool, _names = radio.deep_pool(store, "u", "all")
        titles[played] = set(pool.ids())
    by_band, by_drax = titles.values()
    assert {b["id"] for b in band[1:]} <= by_band
    others = {i for i in drax.ids if store.get_track(i)["artist"] != "Drax"}
    assert others and not others & by_band and others & by_drax
    assert not {b["id"] for b in band} & by_drax
