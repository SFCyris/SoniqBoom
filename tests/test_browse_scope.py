# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``scope=mine|online|all`` on the web browse lists and ``/library/counts``:
*My music* and *Online collections* split *Everything* — per row their
counts add up, no row is lost —, each scope's counts are its lists' rows, a
restricted account sees its own subset, "Hide duplicates" and "Tracks on
unavailable drives: Hide" move a warm scoped list, and the scoped memos keep
apart from the unscoped ones."""
from __future__ import annotations

import pytest

from browse_fixture import ML, ROOT, SHARE, benv  # noqa: F401 — benv: a fixture

# list → (url, the row's name field, the counts key)
LISTS = {
    "artists": ("/api/library/artists", "artist", "artists"),
    "album_artists": ("/api/library/album-artists", "album_artist", "album_artists"),
    "albums": ("/api/library/albums", "album", "albums"),
    "years": ("/api/library/years", "year", "years"),
    "scene_groups": ("/api/library/scene-groups", "scene_group", "scene_groups"),
    "composers": ("/api/library/composers", "composer", "composers"),
    "games": ("/api/library/games", "game", "games"),
    "platforms": ("/api/library/platforms", "platform", "platforms"),
    "parties": ("/api/library/parties", "party", "parties"),
}


def _rows(benv, who, name, scope=None, **params):
    url, field, _ = LISTS[name] if name in LISTS else ("/api/library/genres", "genre", "genres")
    if scope:
        params["scope"] = scope
    if name == "genres":
        params.setdefault("names", "1")
    body = benv.js(who, url, **params)
    rows = body["genres"] if isinstance(body, dict) else body
    return {(r.get("label") or r[field]): r["count"] for r in rows}, rows


@pytest.mark.parametrize("name", [*LISTS, "genres"])
@pytest.mark.parametrize("who", ["adm", "res"])
def test_mine_and_online_split_everything_row_by_row(benv, name, who):
    every, _ = _rows(benv, who, name)
    mine, _ = _rows(benv, who, name, "mine")
    online, _ = _rows(benv, who, name, "online")
    same, _ = _rows(benv, who, name, "all")
    assert same == every
    assert set(mine) | set(online) == set(every), name
    for k, n in every.items():
        assert mine.get(k, 0) + online.get(k, 0) == n, (name, k)
    assert all(v > 0 for v in (*mine.values(), *online.values()))


def test_the_fixture_has_rows_on_both_sides(benv):
    for name in ("artists", "albums", "genres", "games", "platforms", "years"):
        mine, _ = _rows(benv, "adm", name, "mine")
        online, _ = _rows(benv, "adm", name, "online")
        assert mine and online, name
    # (the restricted account sees only the local folder: no share, no online)
    online, _ = _rows(benv, "res", "artists", "online")
    assert online == {}
    mine, _ = _rows(benv, "res", "artists", "mine")
    assert "Share Artist" not in mine and "Band A" in mine
    adm, _ = _rows(benv, "adm", "artists", "mine")
    assert "Share Artist" in adm and "Jester" not in adm and "Martin Galway" not in adm


@pytest.mark.parametrize("who", ["adm", "res"])
@pytest.mark.parametrize("scope", ["mine", "online", "all"])
def test_counts_are_the_scoped_lists_rows(benv, who, scope):
    c = benv.js(who, "/api/library/counts", scope=scope)
    for name, (_, _, key) in LISTS.items():
        rows, raw = _rows(benv, who, name, scope)
        assert c[key] == sum(1 for r in raw if not r.get("label")), (scope, name)
    # (genres: real genres unless names=1 — the default is names=0's)
    full = benv.js(who, "/api/library/counts", scope=scope, names="1")
    _, raw = _rows(benv, who, "genres", scope)
    assert full["genres"] == sum(1 for r in raw if not r.get("label"))
    real = benv.js(who, "/api/library/counts", scope=scope, names="0")
    _, raw0 = _rows(benv, who, "genres", scope, names="0")
    assert real["genres"] == c["genres"] == sum(1 for r in raw0 if not r.get("label"))
    from soniqboom.core import view_scope as vs
    q = vs.query(scope)
    cnt = benv.js(who, "/api/tracks/count", **({"q": q} if q else {}))
    assert c["visible"] == cnt["visible"], (scope, c, cnt)
    if scope != "all":
        full = benv.js(who, "/api/library/counts")
        assert c["tracks"] <= full["tracks"]


def test_counts_add_up(benv):
    m = benv.js("adm", "/api/library/counts", scope="mine")
    o = benv.js("adm", "/api/library/counts", scope="online")
    a = benv.js("adm", "/api/library/counts")
    assert m["tracks"] + o["tracks"] == a["tracks"] == len(benv.rows)
    assert m["visible"] + o["visible"] == a["visible"]


def test_a_bad_scope_is_refused(benv):
    for url in ("/api/library/artists", "/api/library/albums", "/api/library/genres",
                "/api/library/counts", "/api/library/composers", "/api/library/years"):
        assert benv.get("adm", url, scope="everything").status_code == 422, url
        assert benv.get("adm", url, scope="").status_code == 200, url


def test_hide_duplicates_and_hide_offline_move_a_warm_scoped_list(benv):
    from soniqboom.core import availability
    s = benv.store
    url = "/api/library/albums"

    def body(**p):
        r = benv.get("adm", url, scope="mine", **p)
        assert r.status_code == 200
        return r.content

    def dupes():
        return {r["album"]: r["count"] for r in benv.js("adm", url, scope="mine")}

    b0 = body()
    assert body() == b0                                  # (warm)
    assert dupes()["Dupes"] == 2 and dupes()["Fresh"] == 7
    s.set_config("filter_duplicates", True)
    from soniqboom.api import library
    library.invalidate_agg_cache()                       # (as the setting's handler does)
    b1 = body()
    assert b1 != b0 and dupes()["Dupes"] == 1
    s.set_config(availability.MODE_KEY, "hide")
    s.set_scan_dir_status(SHARE, "unavailable")
    b2 = body()
    assert b2 not in (b0, b1) and dupes()["Fresh"] == 4  # (the share's 3 copies hidden)
    s.set_scan_dir_status(SHARE, "ok")
    assert body() == b1
    s.set_config("filter_duplicates", False)
    library.invalidate_agg_cache()
    assert body() == b0


def test_scoped_aggregates_keep_their_own_memo_entries(benv):
    """A scoped list never replaces the unscoped (Subsonic's) results in the
    store's one-entry-per-key memo: after asking every scope, each is still
    the very object it was."""
    from soniqboom.core import availability, view_scope as vs
    s = benv.store
    plain = s.aggregate_artists()
    hidden = availability.hidden(s)
    ex_m = vs.exclude_for(s, "mine", hidden)
    ex_o = vs.exclude_for(s, "online", hidden)
    assert vs.exclude_for(s, "mine", hidden) is ex_m          # (the same object: warm)
    assert vs.exclude_for(s, "all", hidden) is hidden
    assert vs.suffix_of(ex_m) == ":scope=mine" and vs.suffix_of(ex_o) == ":scope=online"
    assert vs.suffix_of(hidden) == "" and vs.suffix_of(None) == ""
    m = s.aggregate_artists(exclude=ex_m)
    o = s.aggregate_artists(exclude=ex_o)
    assert s.aggregate_artists(exclude=ex_m) is m and s.aggregate_artists(exclude=ex_o) is o
    assert s.aggregate_artists() is plain
    fm = s.aggregate_facet("game", exclude=ex_m)
    fo = s.aggregate_facet("game", exclude=ex_o)
    assert s.aggregate_facet("game", exclude=ex_m) is fm and fm != fo
    # (a write: new sets, new rows)
    s.upsert_track({**benv.rows[0], "id": "new1", "path": f"{ROOT}/new1.mp3", "artist": "Newbie"})
    ex_m2 = vs.exclude_for(s, "mine", availability.hidden(s))
    assert ex_m2 is not ex_m
    assert "Newbie" not in {r["artist"] for r in s.aggregate_artists(exclude=vs.exclude_for(
        s, "online", availability.hidden(s)))}
    assert "Newbie" in {r["artist"] for r in s.aggregate_artists(exclude=ex_m2)}


def test_a_restricted_account_gets_its_own_subset_and_cache(benv):
    a = _rows(benv, "adm", "albums", "mine")[0]
    r = _rows(benv, "res", "albums", "mine")[0]
    assert set(r) <= set(a) and r != a
    assert r["Fresh"] == 4 and a["Fresh"] == 7                # (the share is not res's)
    # (asked again after the other account: each its own)
    assert _rows(benv, "adm", "albums", "mine")[0] == a


def test_the_online_scope_registry_change_moves_the_lists(benv):
    from soniqboom.core import catalogue
    before = _rows(benv, "adm", "artists", "online")[0]
    assert "Jester" in before
    catalogue.unregister_root(ML)            # (Modland's root is an FTP share now)
    try:
        after_o = _rows(benv, "adm", "artists", "online")[0]
        after_m = _rows(benv, "adm", "artists", "mine")[0]
        assert "Jester" not in after_o and "Jester" in after_m
    finally:
        catalogue.register_root(ML, key="modland", label="Modland")
    assert _rows(benv, "adm", "artists", "online")[0] == before


def test_each_account_keeps_its_own_scoped_exclude_set(benv):
    """A restricted account's scoped set and an admin's live side by side:
    asking as one never makes the other's cold (``view_scope._x_memo`` per
    scope and library access)."""
    from soniqboom.core import access, availability, view_scope as vs
    s = benv.store
    res = access.for_user(benv.accts["res"])

    def as_res():
        with access.bound(res):
            return vs.exclude_for(s, "mine", availability.hidden(s))
    r1 = as_res()
    a1 = vs.exclude_for(s, "mine", availability.hidden(s))
    r2 = as_res()
    a2 = vs.exclude_for(s, "mine", availability.hidden(s))
    assert r1 is r2 and a1 is a2 and r1 is not a1
    assert vs.suffix_of(r1) != vs.suffix_of(a1) and vs.suffix_of(r1).startswith(":scope=mine|a")
    # (through the API too: each account's rows, asked alternately)
    a = _rows(benv, "adm", "games", "mine")[0]
    r = _rows(benv, "res", "games", "mine")[0]
    assert _rows(benv, "adm", "games", "mine")[0] == a and _rows(benv, "res", "games", "mine")[0] == r


def test_bad_names_values_are_refused(benv):
    for url in ("/api/library/genres", "/api/library/counts"):
        assert benv.get("adm", url, names="2").status_code == 422
        assert benv.get("adm", url, names="").status_code == 422
        assert benv.get("adm", url, names="true").status_code == 200


def test_a_lone_surrogate_in_a_name_does_not_break_the_per_account_sorts(benv):
    s = benv.store
    s.upsert_track({**benv.rows[0], "id": "sg1", "path": f"{ROOT}/x/sg1.mp3",
                    "album": "Bad\udcff", "artist": "Odd\udcff"})
    s.record_play("sg1", uid=benv.accts["adm"].id)
    for url, params in (("/api/library/albums", {"sort": "played"}),
                        ("/api/library/albums", {"sort": "plays"}),
                        ("/api/library/artists", {"sort": "played"}),
                        ("/api/library/albums", {}),
                        ("/api/library/albums", {"sort": "random", "seed": "3"})):
        r = benv.get("adm", url, **params)
        assert r.status_code == 200, (url, params)
    assert benv.js("adm", "/api/library/albums", sort="played")[0]["album"] == "Bad\udcff"
