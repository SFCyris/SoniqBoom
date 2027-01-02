# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Best match's prominent head (core/search_rank ``prominent_head``,
core/search_sets ``prominent_head``): the first ``HEAD`` rows of a search's
shared, lexical order re-sorted per account among lexical ties only —
derivatives and packages last, then the account's rating and plays, an own
file before a collection copy, then the original signals (an HVSC
composer's folder, its composer in the query, a game named by the query, a
file of several tunes, a compo win).

The four live cases of the UX review (§2 item 7) are rebuilt as synthetic
rows with the same fields; each case also checks that the plain lexical
order (``search_rank.rank``) gets it wrong, so the expectation tests the
prominence and not the fixture.  Also: lexical tiers never cross, the head
is per account (two accounts, one warm set), a request paging the set by its
handle keeps its head, the player's pages read the same head, no catalogue
file is fetched, and the head's cost on a 500K-track library.
"""
from __future__ import annotations

import hashlib
import time

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import library, search, smart
from soniqboom.api import tracks as tracks_api
from soniqboom.core import availability, catalogue, search_rank, search_sets, shuffle_order
from soniqboom.core import store as store_mod
from soniqboom.core import view_scope
from soniqboom.core.store import TrackStore

HVSC = "https://hvsc.invalid/C64Music"
ML = "ftp://ftp.modland.invalid/pub/modules"


class _Source:
    """A collection's file source: reachable (its status probe answers),
    every other call — a read, a listing, a stat — refused and counted."""
    reads = 0
    calls: list = []

    def is_offline(self) -> bool:
        return False

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def call(*a, **kw):
            type(self).calls.append(name)
            type(self).reads += 1
            raise OSError(f"{name}: no file access in a search")
        return call


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    for mod in (tracks_api, search, smart, library):
        app.include_router(mod.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def ph(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


@pytest.fixture
def store(tmp_path, monkeypatch):
    from soniqboom.core import filesource
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    availability.reset_for_tests()
    shuffle_order.clear()
    catalogue.register_root(HVSC, key="hvsc", label="HVSC")
    catalogue.register_root(ML, key="modland", label="Modland")
    _Source.reads = 0
    _Source.calls = []
    import collections
    monkeypatch.setattr(catalogue, "_new_fetches", collections.deque())
    for root in (HVSC, ML):
        monkeypatch.setitem(filesource._active_sources, root, _Source())
    own = tmp_path / "Own"
    own.mkdir()
    for r in (str(own), HVSC, ML):
        s.upsert_scan_dir(r)
    s.own = str(own)
    yield s
    catalogue.unregister_root(HVSC)
    catalogue.unregister_root(ML)
    availability.reset_for_tests()


def _add(s: TrackStore, tid: str, path: str, added: float, **fields) -> None:
    root = HVSC if path.startswith(HVSC) else ML if path.startswith(ML) else s.own
    t = {"id": tid, "path": path, "title": "", "artist": "", "album": "", "album_artist": "",
         "format": "MOD", "added_at": added, "scan_root_hash": ph(root),
         "dir_hash": ph(path.rsplit("/", 1)[0])}
    t.update(fields)
    s.upsert_track(t)


async def _ids(c, q: str, **kw) -> list[str]:
    j = (await c.get("/api/search/page", params={"q": q, "limit": 500, **kw})).json()
    return [t["id"] for t in j["tracks"]]


def _lexical(s, q: str) -> list[str]:
    preds = search.search_predicates(q)
    ids = s.result_ids(**preds)
    return search_rank.rank(s, ids, search_rank.query_terms(preds.get("query")))


# ── The four live cases ──────────────────────────────────────────────────────

def _monty(s):
    g = {"game": "Monty on the Run"}
    _add(s, "orig", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Monty_on_the_Run.sid", 1,
         title="Monty on the Run", artist="Hubbard Rob", format="SID", subsongs=19, year=1985, **g)
    for i in range(3):
        _add(s, f"pt{i}", f"{ML}:/Protracker/Someone {i}/monty on the run.mod", 5 + i,
             title="Monty on the Run", artist=f"Someone {i}", format="ProTracker", **g)
    _add(s, "st1", f"{ML}:/SNDH/Hubbard_Rob/Monty_on_the_Run.sndh", 8,
         title="Monty on the Run", artist="Hubbard Rob", format="SNDH", **g)
    _add(s, "st2", f"{ML}:/SNDH/Converter/Monty_on_the_Run.sndh", 9,
         title="Monty on the Run", artist="Converter", format="SNDH", **g)
    _add(s, "cover", f"{HVSC}:/MUSICIANS/X/Xyz/Monty_on_the_Run_cover.sid", 11,
         title="Monty on the Run", artist="Xyz", format="SID", **g)
    _add(s, "nsf", f"{ML}:/Nintendo Sound Format/Unknown/monty on the run.nsf", 12,
         title="Monty on the Run", format="NSF", subsongs=5, **g)
    _add(s, "remix", f"{ML}:/Protracker/Remixer/monty on the run.mod", 20,
         title="Monty on the Run (Remix)", artist="Remixer", format="ProTracker", **g)


async def test_monty_on_the_run_puts_the_hvsc_original_first(store):
    s = store
    _monty(s)
    lex = _lexical(s, "monty on the run")
    assert lex[0] == "nsf" and lex.index("orig") == 7         # (today: row 8, under the others)
    async with _client() as c:
        got = await _ids(c, "monty on the run")
    assert got[0] == "orig"
    assert got[1] == "nsf"                                   # (two signals: a game, five tunes)
    # every exact title stays above the non-exact derivative; the cover is
    # the last of the exact titles; the rows keep the same members
    assert got[-1] == "remix" and got[-2] == "cover" and sorted(got) == sorted(lex)
    # nothing fetched: no file call, no catalogue fetch counted
    assert _Source.reads == 0, _Source.calls
    assert len(catalogue._new_fetches) == 0


async def test_commando_hubbard_puts_the_original_before_the_remix_and_the_conversion(store):
    s = store
    g = {"game": "Commando"}
    _add(s, "orig", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Commando.sid", 1,
         title="Commando", artist="Hubbard Rob", format="SID", subsongs=3, **g)
    _add(s, "remix", f"{ML}:/Protracker/Rob Hubbard/commando remix.mod", 9,
         title="Commando (Remix)", artist="Rob Hubbard", format="ProTracker", **g)
    _add(s, "st", f"{ML}:/SNDH/Hubbard_Rob/Commando.sndh", 5,
         title="Commando", artist="Hubbard Rob", format="SNDH", duration=5.0, **g)
    assert _lexical(s, "commando hubbard") == ["remix", "st", "orig"]     # (the live order)
    async with _client() as c:
        assert await _ids(c, "commando hubbard") == ["orig", "st", "remix"]


async def test_last_ninja_has_the_daglish_lees_original_in_the_first_three(store):
    s = store
    g = {"game": "The Last Ninja"}
    _add(s, "other1", f"{HVSC}:/MUSICIANS/A/Abc/Last_Ninja.sid", 8, title="Last Ninja",
         artist="Abc", format="SID")
    _add(s, "other2", f"{HVSC}:/MUSICIANS/B/Bcd/Last_Ninja.sid", 7, title="Last Ninja",
         artist="Bcd", format="SID")
    _add(s, "orig", f"{HVSC}:/MUSICIANS/D/Daglish_Ben/Last_Ninja.sid", 1, title="The Last Ninja",
         artist="Ben Daglish & Anthony Lees", format="SID", subsongs=15, **g)
    for i in range(5):
        _add(s, f"copy{i}", f"{ML}:/Protracker/Copier {i}/the last ninja.mod", 10 + i,
             title="The Last Ninja", artist=f"Copier {i}", format="ProTracker", **g)
    _add(s, "two", f"{ML}:/Protracker/Y/last ninja 2.mod", 30, title="Last Ninja 2",
         format="ProTracker")
    lex = _lexical(s, "last ninja")
    assert "orig" not in lex[:3]
    async with _client() as c:
        got = await _ids(c, "last ninja")
    assert got[:2] == ["other1", "other2"]                   # (exact titles: the lexical tier first)
    assert got[2] == "orig"


async def test_hubbard_keeps_the_lexical_tiers_and_the_package_goes_last_in_its_tie(store):
    s = store
    _add(s, "adlib", f"{ML}:/Reality AdLib Tracker/Hannes Seifert/hubbard.rad", 9,
         title="hubbard", artist="Hannes Seifert", format="RAD")
    _add(s, "pkg", f"{ML}:/Amiga/Packs/Hubbard.lha", 10, title="Hubbard", format="LHA package")
    _add(s, "own", f"{s.own}/Rob Hubbard/Delta.sid", 2, title="Delta", artist="Rob Hubbard",
         format="SID")
    _add(s, "hv1", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Delta.sid", 6, title="Delta",
         artist="Rob Hubbard", format="SID")
    _add(s, "hv2", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Sanxion.sid", 7, title="Sanxion",
         artist="Rob Hubbard", format="SID")
    assert _lexical(s, "hubbard") == ["pkg", "adlib", "hv2", "hv1", "own"]
    async with _client() as c:
        got = await _ids(c, "hubbard")
    # the title tier stays above the artist tier (the own tune is no exact
    # title); within each tie: the package last, the own file first
    assert got == ["adlib", "pkg", "own", "hv2", "hv1"]


# ── Tiers, accounts, paging ──────────────────────────────────────────────────

async def test_prominence_never_crosses_a_lexical_tier(store):
    s = store
    # a 5-star own file that is only a prefix match stays under an exact title
    _add(s, "exact", f"{ML}:/Protracker/A/crack.mod", 1, title="Crack", format="ProTracker")
    _add(s, "prefix", f"{s.own}/crackers.mod", 9, title="Crackers")
    _add(s, "word", f"{s.own}/the crack.mod", 8, title="The Crack Song")
    s.set_rating("prefix", 5, uid="")
    s.record_play("prefix", uid="")
    async with _client() as c:
        assert await _ids(c, "crack") == ["exact", "word", "prefix"]


async def test_the_query_asking_for_a_remix_does_not_push_remixes_down(store):
    s = store
    _add(s, "a", f"{s.own}/a.mod", 1, title="Turbo", album="Remix")
    _add(s, "b", f"{s.own}/remix/b.mod", 9, title="Turbo", album="Remix")
    _add(s, "c", f"{s.own}/c.mod", 0, title="Turbo", album="Remix", subsongs=2)
    assert _lexical(s, "turbo") == ["b", "a", "c"]
    async with _client() as c:
        # b's folder marks it a derivative: last of its tie; c's two tunes first
        assert await _ids(c, "turbo") == ["c", "a", "b"]
        # asked for: no derivative mark — c first, then the lexical order
        assert await _ids(c, "turbo remix") == ["c", "b", "a"]


async def _head(store, q, uid, rs=None, **kw):
    return await search.search_page(q=q, rs=rs, offset=kw.pop("offset", 0),
                                    limit=kw.pop("limit", 50), sort=None, order=None,
                                    fields="list", playable=kw.pop("playable", False),
                                    after=None, uid=uid, **kw)


async def test_two_accounts_get_their_own_head_from_one_warm_set(store):
    s = store
    _monty(s)
    s.set_rating("pt2", 5, uid="A")
    for _ in range(3):
        s.record_play("st2", uid="B")
    a1 = await _head(s, "monty on the run", "A")
    assert len(s._result_sets) == 1                          # (one set, warm for the next)
    b = await _head(s, "monty on the run", "B")
    a2 = await _head(s, "monty on the run", "A")
    c = await _head(s, "monty on the run", "C")
    ids = lambda j: [t["id"] for t in j["tracks"]]           # noqa: E731
    assert b["rs"] == a1["rs"] == a2["rs"] and len(s._result_sets) == 1
    assert ids(a1)[0] == "pt2" and ids(b)[0] == "st2" and ids(c)[0] == "orig"
    assert ids(a2) == ids(a1)
    # the shared ranked order itself is untouched (the lexical order)
    o = s._result_sets[a1["rs"]].orders[(search_sets.RANK, False)]
    assert (o.ids or o.out)[:len(ids(c))] == _lexical(s, "monty on the run")


async def test_paging_by_handle_keeps_the_head_and_a_new_search_reads_the_new_rating(store):
    s = store
    _monty(s)
    first = await _head(s, "monty on the run", "A", limit=3)
    assert [t["id"] for t in first["tracks"]][0] == "orig"
    s.set_rating("pt0", 5, uid="A")                          # (between two pages)
    more = await _head(s, "monty on the run", "A", rs=first["rs"], offset=3, limit=50)
    seen = [t["id"] for t in first["tracks"]] + [t["id"] for t in more["tracks"]]
    assert len(seen) == len(set(seen)) == 9 and "pt0" in seen[3:]   # (no row twice or lost)
    fresh = await _head(s, "monty on the run", "A")
    assert fresh["tracks"][0]["id"] == "pt0"                 # (a new search: the new rating)
    # … under a handle of its own: the old handle's pages keep their head
    assert fresh["rs"] != first["rs"]
    again = await _head(s, "monty on the run", "A", rs=first["rs"], offset=0, limit=3)
    assert again["rs"] == first["rs"] and not again["renewed"]
    assert [t["id"] for t in again["tracks"]] == [t["id"] for t in first["tracks"]]
    # the player's page by the old handle starts at the row clicked in it
    q = await _head(s, "monty on the run", "A", rs=first["rs"], offset=1, limit=2,
                    playable=True)
    assert [t["id"] for t in q["tracks"]] == [t["id"] for t in first["tracks"]][1:3]


async def test_the_player_and_the_preview_read_the_same_head(store):
    s = store
    _monty(s)
    async with _client() as c:
        lst = (await c.get("/api/search/page", params={"q": "monty on the run",
                                                       "limit": 200})).json()
        pre = (await c.get("/api/search/page", params={"q": "monty on the run", "limit": 8,
                                                       "fields": "list"})).json()
        q = (await c.get("/api/search/page", params={"q": "monty on the run", "rs": lst["rs"],
                                                     "playable": 1, "limit": 50})).json()
        nxt = (await c.get("/api/search/page", params={"q": "monty on the run", "rs": lst["rs"],
                                                       "playable": 1, "limit": 50,
                                                       "after": "orig"})).json()
    ids = [t["id"] for t in lst["tracks"]]
    assert [t["id"] for t in pre["tracks"]] == ids[:8]
    assert [t["id"] for t in q["tracks"]] == ids
    assert [t["id"] for t in nxt["tracks"]] == ids[1:]
    assert q["top"] is None and _Source.reads == 0, _Source.calls


async def test_a_page_across_the_head_boundary_lists_every_row_once(store, monkeypatch):
    s = store
    monkeypatch.setattr(search_rank, "HEAD", 4)
    _monty(s)
    full = await _ids_direct(s, "monty on the run", 0, 50)
    got = []
    for off, lim in ((0, 3), (3, 2), (5, 50)):
        got += await _ids_direct(s, "monty on the run", off, lim)
    assert got == full and len(full) == 9


async def _ids_direct(s, q, off, lim):
    j = await _head(s, q, "", offset=off, limit=lim)
    return [t["id"] for t in j["tracks"]]


# ── Cost at scale ────────────────────────────────────────────────────────────

N_BIG = 500_000
TIE = 5_000


@pytest.fixture(scope="module")
def big():
    """500K tracks on one own root and one collection root; 5,000 of them are
    an exact-title tie ("Crack Intro") and 3,000 a second tie ("Mega Demo")."""
    root, coll = "/perf/own", ML
    catalogue.register_root(ML, key="modland", label="Modland")
    rows = {}
    for k in range(N_BIG):
        if k < TIE:
            title = "Crack Intro"
        elif k < TIE + 3000:
            title = "Mega Demo"
        else:
            title = f"tune {k}"
        base = root if k % 2 else f"{coll}:/Protracker/x{k % 97}"
        path = f"{base}/d{k // 50}/t{k}.mod"
        tid = ph(path)
        rows[tid] = {"id": tid, "path": path, "title": title, "artist": f"artist {k % 4000}",
                     "album": "", "format": "ProTracker", "added_at": 1_600_000_000 + k,
                     "subsongs": 2 if k % 7 == 0 else 1, "dir_hash": ph(path.rsplit("/", 1)[0]),
                     "scan_root_hash": ph(root if k % 2 else coll), "is_duplicate_primary": True}
    s = TrackStore()
    s.bulk_load(rows, {}, {}, {}, {}, {},
                {root: {"path": root, "status": "ok", "path_hash": ph(root)},
                 coll: {"path": coll, "status": "ok", "path_hash": ph(coll)}}, {}, {})
    s.rebuild_indexes()
    s.tie_ids = [tid for tid, t in rows.items() if t["title"] == "Crack Intro"]
    yield s
    catalogue.unregister_root(ML)


async def test_the_head_costs_little_on_a_500k_library_cold_and_warm(big, monkeypatch):
    from soniqboom.core import filesource
    s = big
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    monkeypatch.setitem(filesource._active_sources, ML, _Source())
    availability.reset_for_tests()
    for tid in s.tie_ids[::25]:                         # (some of the tie rated by A)
        s.set_rating(tid, 4, uid="A")
    timings = {}
    for q in ("crack intro", "mega demo"):               # (two inputs: cold, then warm)
        r = await _head(s, q, "A", limit=200)            # (builds and ranks the set)
        assert r["total"] in (TIE, 3000)
        rset = s._result_sets[r["rs"]]
        first = (rset.orders[(search_sets.RANK, False)].ids
                 or rset.orders[(search_sets.RANK, False)].out)[:search_rank.HEAD]
        view_scope._memo.update(key=None, ids={})        # (the "mine" ids cold for this one)
        rset.heads.clear()
        t0 = time.perf_counter()
        search_sets.prominent_head(s, rset, first, "A")
        cold = (time.perf_counter() - t0) * 1000
        rset.heads.clear()
        t0 = time.perf_counter()
        search_sets.prominent_head(s, rset, first, "A")
        warm = (time.perf_counter() - t0) * 1000
        # the whole first page with the head vs without (HEAD 0: no head)
        t0 = time.perf_counter()
        await _head(s, q, "B", rs=r["rs"], limit=200)
        with_head = (time.perf_counter() - t0) * 1000
        monkeypatch.setattr(search_rank, "HEAD", 0)
        t0 = time.perf_counter()
        await _head(s, q, "B", rs=r["rs"], limit=200)
        without = (time.perf_counter() - t0) * 1000
        monkeypatch.setattr(search_rank, "HEAD", 200)
        timings[q] = (cold, warm, with_head - without)
    print("\nprominent head at 500K (cold ms, warm ms, page added ms):", timings)
    for cold, warm, added in timings.values():
        assert warm <= 40 and added <= 40 and cold <= 400


# ── What is not an original, and what is no derivative ──────────────────────

async def test_a_low_rating_puts_a_row_down_not_up(store):
    s = store
    _monty(s)
    s.set_rating("pt0", 1, uid="A")
    s.set_rating("st2", 2, uid="A")
    got = [t["id"] for t in (await _head(s, "monty on the run", "A"))["tracks"]]
    assert got[0] == "orig"
    # 1–2 stars: below the unrated rows of their tie (the cover is a derivative: last)
    assert got.index("pt0") > got.index("pt1") and got.index("st2") > got.index("pt1")
    assert got.index("st2") < got.index("pt0") < got.index("cover")


async def test_a_composer_folder_shares_no_article_with_the_query(store):
    s = store
    _add(s, "hub", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Monty_on_the_Run.sid", 1,
         title="Monty on the Run", artist="Hubbard Rob", format="SID")
    _add(s, "syn", f"{HVSC}:/MUSICIANS/T/The_Syndrom/Monty_on_the_Run.sid", 2,
         title="Monty on the Run", artist="The Syndrom", format="SID")
    from soniqboom.core.search_rank import original_signals, query_words
    qw = query_words(["monty", "on", "the", "run"])
    assert original_signals(s._tracks["syn"], qw)[1] is False         # ("the" names nobody)
    assert original_signals(s._tracks["hub"], query_words(["rob"]))[1] is True
    j = await _head(s, "monty on the run", "")
    assert j["top"] is None                                  # (nothing tells them apart)


async def test_only_the_file_and_its_folder_can_mark_a_derivative(store):
    s = store
    _add(s, "own", f"{s.own}/Tribute/Rob Hubbard/Commando.sid", 1, title="Commando",
         format="SID", subsongs=3)
    _add(s, "pt", f"{ML}:/Protracker/X/commando.mod", 5, title="Commando", format="ProTracker")
    _add(s, "rmx", f"{s.own}/Remixes/commando.mod", 9, title="Commando")
    async with _client() as c:
        got = await _ids(c, "commando")
    assert got == ["own", "pt", "rmx"]                       # ("Tribute" is two folders up)
