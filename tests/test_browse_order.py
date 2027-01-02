# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""core/browse_order.py and the web lists' order: letters first ("Ångström"
under A, any script's letters), the rest ("#") after them; the catch-all
rows last; the Albums sorts (added, year, played / plays per account,
random per seed) and the Artists / Composers sorts (tunes, played)."""
from __future__ import annotations

import pytest

from browse_fixture import benv  # noqa: F401 — a fixture

from soniqboom.core import browse_order as bo


def test_letters_first_then_hash_bucket():
    names = ["!cyke", "#Siden", "$4753", "Ångström", "abba", "Zed", "日本", "1999"]
    got = [r["n"] for r in bo.web_order([{"n": x} for x in names], "n")]
    assert got == ["abba", "Ångström", "Zed", "日本", "!cyke", "#Siden", "$4753", "1999"]


def test_name_key_details():
    k = bo.name_key
    assert k("Ångström")[0] == 0 and k("日本")[0] == 0 and k("Ölund")[0] == 0
    assert k("1999")[0] == 1 and k("!x")[0] == 1 and k("")[0] == 1 and k(None)[0] == 1
    assert k("  abba")[0] == 0                   # (leading blanks skipped)
    assert k("The Beatles") > k("Beatles")       # (no article stripping)
    assert k("ångström") < k("Zed") < k("日本") < k("1")
    # (accents fold for the order, case-insensitive; ties broken stably by the
    # case-folded spelling and then the name itself)
    assert sorted(["b", "Á", "a", "A"], key=k) == ["A", "a", "Á", "b"]
    assert sorted(["éa", "eb"], key=k) == ["éa", "eb"]
    # (Latin letters without a combining mark beside their base letter)
    assert sorted(["Zed", "Łódź", "Mia", "Øresund", "Pia", "Ærø", "Bo"], key=k) == [
        "Ærø", "Bo", "Łódź", "Mia", "Øresund", "Pia", "Zed"]


def test_web_order_keeps_label_rows_last_and_is_memoised_by_identity():
    rows = [{"artist": "zed", "count": 1}, {"artist": "", "count": 4, "label": "[No Artist]"},
            {"artist": "1x", "count": 1}, {"artist": "Abba", "count": 2}]
    a = bo.web_order(rows, "artist")
    assert [r.get("label") or r["artist"] for r in a] == ["Abba", "zed", "1x", "[No Artist]"]
    assert bo.web_order(rows, "artist") is a                  # (warm: the same object)
    other = list(rows)
    b = bo.web_order(other, "artist")                         # (another list: its own)
    assert b is not a and b == a
    assert rows[0]["artist"] == "zed"                         # (the input is untouched)


def _albums(benv, who="adm", **params):
    return benv.js(who, "/api/library/albums", **params)


def test_albums_rows_carry_added_and_year(benv):
    rows = {r["album"]: r for r in _albums(benv) if not r.get("label")}
    t = {r["id"]: r for r in benv.rows}
    # (the newest added_at of the album's tracks — own and share copies of "Fresh")
    assert rows["Fresh"]["added"] == max(t[x]["added_at"] for x in ("fr0", "fr1", "fr2",
                                                                    "fr3", "sh0", "sh1", "sh2"))
    assert rows["Fresh"]["year"] == t[rows["Fresh"]["track_id"]]["year"]
    # (the scope's members only: own music leaves the share — also own — in,
    # the online scope has no "Fresh")
    mine = {r["album"]: r for r in _albums(benv, scope="mine") if not r.get("label")}
    online = {r["album"]: r for r in _albums(benv, scope="online") if not r.get("label")}
    assert "Fresh" not in online and mine["Fresh"]["count"] == 7
    # "Older": own tracks ol0..2 and one HVSC tune hv9 (the newest)
    assert rows["Older"]["added"] == t["hv9"]["added_at"]
    assert mine["Older"]["added"] == max(t[f"ol{i}"]["added_at"] for i in range(3))
    assert online["Older"]["added"] == t["hv9"]["added_at"]
    assert mine["Older"]["count"] == 3 and online["Older"]["count"] == 1


def test_album_sorts(benv):
    az = [r.get("label") or r["album"] for r in _albums(benv)]
    named = [x for x in az if x != "[No Album]"]
    assert named == [r["album"] for r in bo.web_order([{"album": x} for x in named], "album")]
    assert az[-1] == "[No Album]"
    assert named.index("Ångström Hits") < named.index("Zed") < named.index("日本") \
        < named.index("!cyke") < named.index("1999")
    added = _albums(benv, sort="added")
    vals = [r["added"] for r in added if not r.get("label")]
    assert vals == sorted(vals, reverse=True) and added[-1].get("label")
    year = [r["year"] for r in _albums(benv, sort="year") if not r.get("label")]
    assert year == sorted(year, reverse=True)
    r1 = [r["album"] for r in _albums(benv, sort="random", seed=1)]
    r1b = [r["album"] for r in _albums(benv, sort="random", seed=1)]
    r2 = [r["album"] for r in _albums(benv, sort="random", seed=2)]
    assert r1 == r1b and r1 != r2 and sorted(r1) == sorted(r2)
    assert r1[-1] == r2[-1] == ""                    # (the "[No Album]" row stays last)
    assert set(r1) == set(r2) == {r.get("album") for r in added}
    with pytest.raises(AssertionError):
        _albums(benv, sort="bogus")
    assert benv.get("adm", "/api/library/albums", sort="bogus").status_code == 422
    assert benv.get("adm", "/api/library/albums", seed="x", sort="random").status_code == 422


def test_album_played_sorts_follow_the_account(benv):
    s = benv.store
    adm, lis = benv.accts["adm"].id, benv.accts["lis"].id
    s.record_play("zd0", at=1_800_000_000, uid=adm)            # Zed: last played by adm
    for _ in range(3):
        s.record_play("cy0", at=1_700_000_100, uid=adm)        # !cyke: most played by adm
    s.record_play("jp0", at=1_800_000_500, uid=lis)            # 日本: lis's only play
    first = lambda who, sort: _albums(benv, who, sort=sort)[0]["album"]   # noqa: E731
    assert first("adm", "played") == "Zed"
    assert first("adm", "plays") == "!cyke"
    assert first("lis", "played") == "日本" and first("lis", "plays") == "日本"
    # (per account: never behind the shared ETag)
    r = benv.get("adm", "/api/library/albums", sort="played")
    assert r.headers.get("cache-control") == "no-store" and "etag" not in r.headers
    # (a play moves the order at once — no browse write, no stale cache)
    s.record_play("ab0", at=1_900_000_000, uid=adm)
    assert first("adm", "played") == "Gold"
    # (the unplayed albums follow, newest first)
    rest = [r for r in _albums(benv, "lis", sort="played")[1:] if not r.get("label")]
    assert [r["added"] for r in rest] == sorted((r["added"] for r in rest), reverse=True)


def test_artist_sorts(benv):
    s = benv.store
    adm, lis = benv.accts["adm"].id, benv.accts["lis"].id
    tunes = benv.js("adm", "/api/library/artists", sort="tunes")
    counts = [r["count"] for r in tunes if not r.get("label")]
    assert counts == sorted(counts, reverse=True) and tunes[-1].get("label") == "[No Artist]"
    for _ in range(2):
        s.record_play("jp0", uid=adm)
    s.record_play("ml1", uid=lis)
    assert benv.js("adm", "/api/library/artists", sort="played")[0]["artist"] == "日本"
    assert benv.js("lis", "/api/library/artists", sort="played")[0]["artist"] == "Jester"
    r = benv.get("lis", "/api/library/artists", sort="played")
    assert r.headers.get("cache-control") == "no-store" and "etag" not in r.headers
    az = [r["artist"] for r in benv.js("adm", "/api/library/artists") if not r.get("label")]
    assert az[0] == "abba" and az.index("Ångström") < az.index("Zed") < az.index("!cyke")
    aa = benv.js("adm", "/api/library/album-artists", sort="tunes")
    assert [r["album_artist"] for r in aa if not r.get("label")][:2] == ["Band A", "Ångström"]
    # (the Composers list takes the same sorts; the other scene views only A–Z)
    tunes = [r["composer"] for r in benv.js("adm", "/api/library/composers", sort="tunes")]
    assert tunes[0] == "Martin Galway"
    for _ in range(3):
        s.record_play("os1", uid=lis)               # (a Rob Hubbard tune)
    s.record_play("hv0", uid=adm)                   # (a Martin Galway tune)
    assert benv.js("lis", "/api/library/composers", sort="played")[0]["composer"] == "Rob Hubbard"
    assert benv.js("adm", "/api/library/composers", sort="played")[0]["composer"] == "Martin Galway"
    # (a scope's played order counts only that scope's plays: os1 is own
    # music, hv0 online — twice against three, yet first online; ml1's one
    # play keeps Jester second)
    s.record_play("hv0", uid=lis)
    s.record_play("hv0", uid=lis)
    assert benv.js("lis", "/api/library/composers", sort="played",
                   scope="online")[0]["composer"] == "Martin Galway"
    assert benv.js("lis", "/api/library/composers", sort="played",
                   scope="mine")[0]["composer"] == "Rob Hubbard"
    r = benv.get("lis", "/api/library/composers", sort="played")
    assert r.headers.get("cache-control") == "no-store" and "etag" not in r.headers
    assert benv.get("adm", "/api/library/games", sort="tunes").status_code == 422
    assert benv.get("adm", "/api/library/artists", sort="plays").status_code == 422
