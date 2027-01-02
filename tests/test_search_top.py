# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Top result of ``GET /api/search/page`` (``top``;
core/search_rank ``top_result``): only on a confident match, null otherwise.

Confident: the query's words are the head row's title or its game's (case,
accents and punctuation aside), the head is strictly ahead of row 2 (on the
lexical tier or on prominence), it is no derivative or package, and it has
something beyond its words (an original signal, an own file, the account's
rating or plays).  Else a game whose name is the query's words → a game
result; else null.  Only on the first page of a Best match order.
"""
from __future__ import annotations

import pytest

from soniqboom.core import search_rank

from test_search_prominence import HVSC, ML, _add, _head, _monty, store  # noqa: F401 — store: a fixture


async def _top(s, q, uid="", **kw):
    return (await _head(s, q, uid, **kw))["top"]


async def test_a_confident_track_the_original(store):
    s = store
    _monty(s)
    top = await _top(s, "monty on the run")
    assert top == {"kind": "track", "id": "orig", "title": "Monty on the Run",
                   "artist": "Hubbard Rob", "platform": "SID", "year": 1985,
                   "why": ["original"]}
    # case, accents and punctuation aside
    assert (await _top(s, "MONTY  on-the RUN!"))["id"] == "orig"
    # not on a later page, not in a column sort, not on the player's pages
    assert await _top(s, "monty on the run", offset=1) is None
    j = await _head(s, "monty on the run", "", playable=True)
    assert j["top"] is None


async def test_the_composer_named_in_the_query_is_said(store):
    s = store
    _add(s, "orig", f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Commando.sid", 1, title="Commando",
         artist="Hubbard Rob", format="SID", subsongs=3, game="Commando")
    _add(s, "st", f"{ML}:/SNDH/Hubbard_Rob/Commando.sndh", 5, title="Commando",
         artist="Hubbard Rob", format="SNDH", game="Commando")
    top = await _top(s, "commando")
    assert top["id"] == "orig" and top["why"] == ["original"]
    # "commando hubbard": its words are no title — but they are no game
    # either; still none
    assert await _top(s, "commando hubbard") is None


async def test_an_ambiguous_head_gives_none(store):
    s = store
    # two exact titles that nothing tells apart (no signal, no rating)
    _add(s, "a", f"{ML}:/Protracker/A/crack intro.mod", 1, title="Crack Intro",
         format="ProTracker", subsongs=2)
    _add(s, "b", f"{ML}:/Protracker/B/crack intro.mod", 2, title="Crack Intro",
         format="ProTracker", subsongs=2)
    assert await _top(s, "crack intro") is None
    # the account's rating tells them apart: a Top result for that account only
    s.set_rating("a", 4, uid="A")
    assert (await _top(s, "crack intro", "A"))["id"] == "a"
    assert await _top(s, "crack intro", "B") is None


async def test_a_lone_title_without_anything_beyond_its_words_gives_none(store):
    s = store
    # "hubbard": the AdLib tune titled so is ahead of the package, but nothing
    # says it is what the query means (the composer is)
    _add(s, "adlib", f"{ML}:/Reality AdLib Tracker/Hannes Seifert/hubbard.rad", 9,
         title="hubbard", artist="Hannes Seifert", format="RAD")
    _add(s, "pkg", f"{ML}:/Amiga/Packs/Hubbard.lha", 10, title="Hubbard", format="LHA package")
    assert await _top(s, "hubbard") is None
    # once the account played it, it stands on that
    s.record_play("adlib", uid="P")
    assert (await _top(s, "hubbard", "P"))["id"] == "adlib"


async def test_a_derivative_or_package_head_gives_none(store):
    s = store
    _add(s, "pkg", f"{ML}:/Amiga/Packs/Turbo.lha", 10, title="Turbo", format="LHA package")
    _add(s, "pre", f"{s.own}/turbo outrun.mod", 1, title="Turbo Outrun")
    j = await _head(s, "turbo", "")
    assert [t["id"] for t in j["tracks"]][0] == "pkg" and j["top"] is None
    _add(s, "rmx", f"{s.own}/turbo.mod", 3, title="Turbo Remix", album="Turbo")
    _add(s, "rmx2", f"{s.own}/remix/turbo.mod", 2, title="Turbo")
    assert await _top(s, "turbo") is None                     # (a remix folder's own file)


async def test_a_game_named_by_the_query(store):
    s = store
    for i, part in enumerate(("Title", "Level 1", "Level 2")):
        _add(s, f"t{i}", f"{ML}:/Protracker/Huelsbeck/turrican {part}.mod", 5 + i,
             title=f"Turrican - {part}", artist="Chris Huelsbeck", format="ProTracker",
             game="Turrican")
    _add(s, "t2x", f"{ML}:/Protracker/Other/turrican 2.mod", 20, title="Turrican II Theme",
         format="ProTracker", game="Turrican II")
    top = await _top(s, "turrican")
    assert top == {"kind": "game", "name": "Turrican", "count": 3}
    # the article aside ("the last ninja" and "last ninja" name the same game)
    _add(s, "n1", f"{ML}:/Protracker/X/ninja a.mod", 1, title="Ninja A", game="The Last Ninja")
    _add(s, "n2", f"{ML}:/Protracker/X/ninja b.mod", 2, title="Ninja B", game="The Last Ninja")
    assert await _top(s, "last ninja") == {"kind": "game", "name": "The Last Ninja", "count": 2}
    assert await _top(s, "the last ninja") == {"kind": "game", "name": "The Last Ninja",
                                               "count": 2}
    # words that only start the game's are no match
    assert await _top(s, "turri") is None


async def test_a_track_wins_over_its_game(store):
    s = store
    _monty(s)
    assert (await _top(s, "monty on the run"))["kind"] == "track"


async def test_the_reply_shape_for_a_search_without_free_text(store):
    s = store
    _monty(s)
    j = await _head(s, "format:SID", "")
    assert j["ranked"] is False and j["top"] is None


@pytest.mark.parametrize("q", ["", "the"])
def test_no_terms_no_top(store, q):
    assert search_rank.top_result(store, [], search_rank.query_terms(q)) is None


async def test_one_more_sid_of_the_title_is_no_top_result(store):
    """The review's "two other SIDs titled Last Ninja": an HVSC tune of
    another composer, several tunes, ahead of the other — still no Top track
    (nothing ties it to the query beyond its words); the game is."""
    s = store
    _add(s, "other1", f"{HVSC}:/MUSICIANS/A/Abc/Last_Ninja.sid", 8, title="Last Ninja",
         artist="Abc", format="SID", subsongs=2)
    _add(s, "other2", f"{HVSC}:/MUSICIANS/B/Bcd/Last_Ninja.sid", 7, title="Last Ninja",
         artist="Bcd", format="SID")
    _add(s, "orig", f"{HVSC}:/MUSICIANS/D/Daglish_Ben/Last_Ninja.sid", 1, title="The Last Ninja",
         artist="Ben Daglish & Anthony Lees", format="SID", subsongs=15, game="The Last Ninja")
    j = await _head(s, "last ninja", "")
    assert [t["id"] for t in j["tracks"]][0] == "other1"
    assert j["top"] == {"kind": "game", "name": "The Last Ninja", "count": 1}
    # an HVSC tune titled like the query, of a composer the query doesn't name
    _add(s, "h", f"{HVSC}:/MUSICIANS/S/Someone/Hubbard.sid", 3, title="Hubbard",
         artist="Someone", format="SID", subsongs=4)
    assert await _top(s, "hubbard") is None


async def test_a_low_rating_backs_no_top_result(store):
    s = store
    _add(s, "a", f"{ML}:/Protracker/A/crack intro.mod", 1, title="Crack Intro", format="ProTracker")
    _add(s, "b", f"{ML}:/Protracker/B/crack intro.mod", 2, title="Crack Intro", format="ProTracker")
    s.set_rating("b", 1, uid="A")
    j = await _head(s, "crack intro", "A")
    assert [t["id"] for t in j["tracks"]] == ["a", "b"] and j["top"] is None


async def test_a_mainstream_files_top_result_names_no_catch_all_platform(store):
    """An own MP3 (``platform_of`` → its catch-all "Other formats"): the Top
    result leaves the platform out; a SID keeps "SID"."""
    s = store
    _add(s, "mp3", f"{s.own}/Kevin MacLeod/Furious Freak.mp3", 3, title="Furious Freak",
         artist="Kevin MacLeod", format="MP3", year=2016)
    top = await _top(s, "furious freak")
    assert top["id"] == "mp3" and top["why"] == ["own"]
    assert top["platform"] == "" and top["year"] == 2016
    from soniqboom.core.composers import OTHER_PLATFORM, platform_of
    assert platform_of("MP3") == OTHER_PLATFORM           # (the control: the fallback hit)
    _add(s, "sid", f"{s.own}/Rob Hubbard/Delta.sid", 4, title="Delta", artist="Rob Hubbard",
         format="SID")
    assert (await _top(s, "delta"))["platform"] == "SID"
