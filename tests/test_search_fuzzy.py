# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Near matches for a search that finds nothing (``core/search_fuzzy``,
``api.search.fuzzy_fallback``, ``GET /api/search/page``).

In-process only: bare routers, a throw-away TrackStore installed as THE store.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from soniqboom.api import search, tracks as tracks_api
from soniqboom.core import availability, search_fuzzy
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

ROWS = [
    ("Commando", "Rob Hubbard", "Commando"),
    ("Monty on the Run", "Rob Hubbard", "Monty"),
    ("Delta", "Rob Hubbard", "Delta"),
    ("Last Ninja", "Ben Daglish", "Ninja"),
    ("Cybernoid", "Jeroen Tel", "Cybernoid"),
    ("Hubbard Tribute", "Jeroen Tel", "Tributes"),
    ("Ocean Loader", "Martin Galway", "Loaders"),
    ("Wizball", "Martin Galway", "Wizball"),
    ("Parallax", "Martin Galway", "Parallax"),
    ("Broken Dreams", "Tim Follin", "Dreams"),
    ("Yeah", "Other Band", "Yeah"),
]


def _app() -> FastAPI:
    app = FastAPI()
    for mod in (tracks_api, search):
        app.include_router(mod.router, prefix="/api")
    return app


@pytest.fixture
def lib(tmp_path, monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    availability.reset_for_tests()
    root = str(tmp_path / "A")
    (tmp_path / "A").mkdir()
    s.upsert_scan_dir(root)
    for i, (title, artist, album) in enumerate(ROWS):
        s.upsert_track({"id": f"t{i}", "path": f"{root}/f{i}.sid", "title": title,
                        "artist": artist, "album": album, "format": "SID",
                        "added_at": i + 1})
    s.root = root
    return s


def _page(q, **extra):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()),
                                     base_url="http://t") as c:
            r = await c.get("/api/search/page", params={"q": q, "limit": 50, **extra})
            assert r.status_code == 200, r.text
            return r.json()
    return asyncio.run(go())


def _titles(j):
    return sorted(t["title"] for t in j["tracks"])


def test_one_typo_is_corrected(lib):
    j = _page("hubbbard")                                   # 8 letters, one extra b
    assert j["corrected"] == {"hubbbard": "hubbard"}
    assert j["corrected_q"] == "hubbard"
    assert j["total"] == 4
    assert "Hubbard Tribute" in _titles(j)


def test_two_typos_in_a_long_word(lib):
    j = _page("cybrenodi")                                  # 9 letters: swap + swap
    assert j["corrected"] == {"cybrenodi": "cybernoid"}
    assert _titles(j) == ["Cybernoid"]


def test_short_words_allow_one_edit_only(lib):
    j = _page("wizbxll")                                    # 7 letters, one edit
    assert j["corrected"] == {"wizbxll": "wizball"} and j["total"] == 1
    j = _page("wxzbxll")                                    # 7 letters, two edits: none
    assert j["total"] == 0 and j["corrected"] is None
    j = _page("hbb")                                        # under 4 letters: never
    assert j["total"] == 0 and j["corrected"] is None


def test_exact_hits_are_not_fuzzed(lib):
    j = _page("hubbard")
    assert j["corrected"] is None and j["corrected_q"] is None
    assert j["total"] == 4
    j = _page("hubb")                                       # a prefix: a hit
    assert j["corrected"] is None and j["total"] == 4
    assert lib._fuzzy is None                               # (the table never needed)


def test_known_words_without_a_common_track_are_not_fuzzed(lib):
    j = _page("wizball cybernoid")                          # both known, no track has both
    assert j["total"] == 0 and j["corrected"] is None


def test_only_exact_turns_the_retry_off(lib):
    j = _page("hubbbard", exact=1)
    assert j["total"] == 0 and j["corrected"] is None


def test_quoted_phrases_are_not_fuzzed(lib):
    j = _page('"monty on the rnu"')
    assert j["total"] == 0 and j["corrected"] is None
    j = _page('"hubbbard"')                                 # a quoted word neither
    assert j["total"] == 0 and j["corrected"] is None


def test_exclusions_and_numbers_are_not_fuzzed(lib):
    j = _page("-hubbbard galway")                           # every Galway; nothing to fix
    assert j["corrected"] is None and j["total"] == 3
    j = _page("year:19999 commando")
    assert j["corrected"] is None


def test_operators_keep_their_field(lib):
    j = _page("artist:hubbbard")
    assert j["corrected"] == {"hubbbard": "hubbard"}
    assert j["corrected_q"] == "artist:hubbard"
    # artist: — the tribute titled "Hubbard" by Jeroen Tel is not listed
    assert _titles(j) == ["Commando", "Delta", "Monty on the Run"]
    j = _page('artist:"hubbbard"')                          # the phone's scoped search
    assert j["corrected_q"] == 'artist:"hubbard"' and j["total"] == 3
    j = _page("title:hubbbard")
    assert _titles(j) == ["Hubbard Tribute"]
    j = _page("artist:galway parallxa")                     # free text fixed, operator kept
    assert j["corrected"] == {"parallxa": "parallax"}
    assert _titles(j) == ["Parallax"]
    j = _page("format:sid hubbbard")
    assert j["corrected_q"] == "format:sid hubbard" and j["total"] == 4


def test_status_and_numeric_operator_values_stay(lib):
    assert _page("brokne")["corrected"] == {"brokne": "broken"}     # (free text: fixed)
    j = _page("status:brokne")                              # a status word: never fuzzed
    assert j["corrected"] is None and j["total"] == 0
    j = _page("year:19x9 brokne")       # (year: kept as typed, so "broken" alone finds nothing)
    assert j["corrected"] is None
    j = _page("bpm:12o")
    assert j["corrected"] is None


def test_a_spaced_operator_stays_an_operator(lib):
    # ``year: 1985`` is ``year:1985`` (``_tighten_ranges``): "year" is no word
    # to fix (into "yeah"), only the misspelt name is
    lib.update_track_fields("t0", {"year": 1985})
    j = _page("year: 1985 hubbbard")
    assert j["corrected"] == {"hubbbard": "hubbard"}
    assert j["corrected_q"] == "year:1985 hubbard"
    assert _titles(j) == ["Commando"]


def test_a_failed_build_is_tried_again(lib):
    real = search_fuzzy.FuzzyIndex.build

    def boom(self, words):
        raise RuntimeError("no memory")
    search_fuzzy.FuzzyIndex.build = boom
    try:
        j = _page("hubbbard")
        assert j["total"] == 0 and j["corrected"] is None  # (as before the fallback)
        assert lib._fuzzy is None
    finally:
        search_fuzzy.FuzzyIndex.build = real
    assert _page("hubbbard")["corrected"] == {"hubbbard": "hubbard"}


def test_correction_ranks_by_closeness_then_results(lib):
    # "galwey": one edit from "galway" (3 tracks)
    j = _page("galwey")
    assert j["corrected"] == {"galwey": "galway"} and j["total"] == 3


def test_playable_pages_and_later_pages_follow_the_correction(lib):
    j = _page("hubbbard", playable=1)
    assert j["corrected"] == {"hubbbard": "hubbard"} and j["total"] == 4
    first = _page("hubbbard")
    nxt = _page("hubbbard", rs=first["rs"], offset=2)
    assert nxt["rs"] == first["rs"] and nxt["renewed"] is False
    assert len(nxt["tracks"]) == 2


def _add(lib, i, title, artist="Someone"):
    lib.upsert_track({"id": f"n{i}", "path": f"{lib.root}/n{i}.sid", "title": title,
                      "artist": artist, "album": "", "format": "SID", "added_at": 100 + i})


def test_a_new_track_adds_its_words_cold_and_warm(lib):
    # cold: no table yet — the first fuzzy search builds it (a word added
    # before the build is in the snapshot)
    assert lib._fuzzy is None
    _add(lib, 1, "Zoolook")
    j = _page("zoolok")
    assert j["corrected"] == {"zoolok": "zoolook"}
    fz = lib._fuzzy
    assert fz is not None and fz.ready
    # warm: the table is built; a DIFFERENT word added now reaches it through
    # ``_word_appeared``, with no rebuild
    assert _page("quadrophnia")["corrected"] is None
    _add(lib, 2, "Quadrophenia")
    j = _page("quadrophnia")
    assert j["corrected"] == {"quadrophnia": "quadrophenia"}
    assert lib._fuzzy is fz                                 # (the same table, fed)
    # a vanished word is no correction any more
    lib.delete_track("n2")
    assert _page("quadrophnia")["corrected"] is None


def test_an_index_rebuild_drops_the_table(lib):
    assert _page("hubbbard")["corrected"]
    old = lib._fuzzy
    lib.rebuild_indexes()
    assert search_fuzzy.valid(lib) is None
    assert _page("hubbbard")["corrected"] == {"hubbbard": "hubbard"}
    assert lib._fuzzy is not old and lib._fuzzy.ready


def test_an_index_swap_is_noticed(lib):
    search_fuzzy.ensure_sync(lib)
    lib._word_index = dict(lib._word_index)                 # (a heal's swap: a new dict)
    assert search_fuzzy.valid(lib) is None


def test_words_added_during_a_build_are_kept():
    wi = {"alpha": {"a"}, "bravo": {"b"}}
    fz = search_fuzzy.FuzzyIndex(wi)
    fz.add("charlie")                                       # (while building)
    wi["charlie"] = {"c"}
    fz.build(["alpha", "bravo"])
    fz.finish()
    assert [c[0] for c in fz.candidates("charlei", 1)] == ["charlie"]


@pytest.mark.parametrize("a,b,d", [("hubbard", "hubbard", 0), ("hubbard", "hubard", 1),
                                   ("hubbard", "hubbadr", 1), ("hubbard", "hbubadr", 2),
                                   ("kitten", "sitting", 3), ("abc", "abcdef", 3)])
def test_osa_distance(a, b, d):
    assert search_fuzzy.osa_distance(a, b, 3) == d
    assert search_fuzzy.osa_distance(a, b, 1) == min(d, 2)


def test_max_distance():
    assert [search_fuzzy.max_distance(w) for w in ("abc", "abcd", "abcdefg", "abcdefgh", "12345")] \
        == [0, 1, 1, 2, 0]


def test_query_hits_counts_as_the_result_set_does(lib):
    """``store._query_hits`` (the retry's cheap count, r1-fix-be #3) agrees
    with the result set it stands for: ``len(_resolve_query(q) - skip)``;
    past ``cap`` it only answers "some" (-1) or "not known" (None)."""
    import itertools
    import random
    words = sorted(lib._word_index)
    rnd = random.Random(5)
    queries = ["rob", "hub", "rob hubbard", "martin galway", "jeroen tel", "zzz", "a",
               "rob ninja", "the", "o"]
    for _ in range(60):
        k = rnd.choice((1, 2, 3))
        queries.append(" ".join(w[:rnd.randint(1, len(w))] for w in rnd.sample(words, k)))
    for q, skip in itertools.product(queries, (None, {"t0", "t5"}, set(f"t{i}" for i in range(11)))):
        want = lib._resolve_query(q)
        if want is None:
            assert lib._query_hits(q, skip) is None
            continue
        n = len(want - (skip or set()))
        assert lib._query_hits(q, skip) == n, (q, skip)
        got = lib._query_hits(q, skip, cap=1)
        assert got in (None, -1, n), (q, skip, got)
        if got == -1:
            assert n > 0
        if got is not None and got >= 0:
            assert got == n


def test_a_build_task_left_by_another_event_loop_is_not_awaited(lib):
    """A build task pending on another (closed) event loop — an in-process
    restart that kept the store — is never awaited from this one (r1-fix-be
    #5): a new build runs here and the typo is corrected."""
    old_loop = asyncio.new_event_loop()
    try:
        stale = old_loop.create_task(asyncio.sleep(3600))   # (never runs: pending for ever)
        lib._fuzzy = search_fuzzy.FuzzyIndex(lib._word_index)   # (not ready)
        lib._fuzzy_task = stale
        assert _page("hubbbard")["corrected"] == {"hubbbard": "hubbard"}
        assert lib._fuzzy.ready and lib._fuzzy_task is not stale
    finally:
        stale.cancel()
        old_loop.run_until_complete(asyncio.sleep(0))
        old_loop.close()
