# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The web Genres list's real genres (``/api/library/genres?names=0``): the
genres the files name and the derived categories / platforms stay, the game,
group and party names only derivation gave go; ``names=1`` is the whole
list; without ``names`` the list is that of ``names=0`` (without
``scope`` too, in the old reply's shape and order).  The store's
own-tag genre counter (``_agg_genres_tag``) stays exact through index,
unindex and rescans."""
from __future__ import annotations

import random
from collections import Counter

from browse_fixture import ROOT, benv  # noqa: F401 — benv: a fixture


def _genres(benv, who="adm", **params):
    return benv.js(who, "/api/library/genres", **params)


def test_names_0_keeps_tags_and_categories_and_drops_derived_names(benv):
    real = _genres(benv, names="0")
    assert real["names_available"] is True and real["names"] is False
    got = [r.get("label") or r["genre"] for r in real["genres"]]
    assert set(got) == {"Amiga", "Funk", "Game", "J-Pop", "jazz", "Pop", "Rock", "Scene", "SID",
                        "Tracker", "#Siden", "[No Genre]"}
    for name in ("Commando", "Fairlight", "Hushparty 1995", "Arkanoid", "Sanity"):
        assert name not in got
    # (letters first, the label last)
    assert got[-1] == "[No Genre]" and got.index("Tracker") < got.index("#Siden")


def test_names_1_is_the_whole_list_and_paramless_is_real_genres_in_the_old_shape(benv):
    full = _genres(benv, names="1")
    assert full["names"] is True and full["names_available"] is True
    old = _genres(benv)
    assert isinstance(old, list)
    key = lambda r: (r.get("label") or r["genre"], r["count"])          # noqa: E731
    # (real genres by default: the paramless list holds the rows of names=0)
    real = _genres(benv, names="0")["genres"]
    assert sorted(map(key, real)) == sorted(map(key, old))
    assert len(old) < len(full["genres"])
    assert "Commando" not in {r["genre"] for r in old}
    # … and a scope without names: real genres too
    scoped = _genres(benv, scope="all")
    assert scoped["names"] is False and sorted(map(key, scoped["genres"])) == sorted(map(key, old))
    assert [r.get("label") or r["genre"] for r in real] != [r.get("label") or r["genre"]
                                                            for r in old]  # (re-ordered)
    # (the paramless ETag is the old list's own, and stays put)
    r1 = benv.get("adm", "/api/library/genres")
    r2 = benv.get("adm", "/api/library/genres", headers={"If-None-Match": r1.headers["etag"]})
    assert r2.status_code == 304
    r3 = benv.get("adm", "/api/library/genres", names="1")
    assert r3.headers["etag"] != r1.headers["etag"]
    r4 = benv.get("adm", "/api/library/genres", names="1",
                  headers={"If-None-Match": r3.headers["etag"]})
    assert r4.status_code == 304


def test_a_real_tag_keeps_a_name_and_the_setting_off_says_names_unavailable(benv):
    s = benv.store
    s.upsert_track({**benv.rows[0], "id": "tag1", "path": f"{ROOT}/x/tag1.mp3",
                    "genre": ["Arkanoid"]})
    got = {r["genre"]: r["count"] for r in _genres(benv, names="0")["genres"] if not r.get("label")}
    assert got["Arkanoid"] == 2                           # (the tag's track and the derived one)
    s.set_config("genre_names_in_genres", False)
    off = _genres(benv, names="1")
    assert off["names_available"] is False and off["names"] is False
    # (nothing to hide: names=0 is the list as it is — here the store rows
    # still carry derived names, the pass that withdraws them did not run)
    assert [r["genre"] for r in off["genres"]] == [r["genre"] for r in _genres(benv, names="0")
                                                   ["genres"]]


def test_scope_and_names_together(benv):
    online = _genres(benv, scope="online", names="0")["genres"]
    assert {r.get("label") or r["genre"] for r in online} == {"Amiga", "Game", "Scene", "SID",
                                                               "Tracker"}
    mine = _genres(benv, scope="mine", names="1")["genres"]
    assert "Commando" in {r["genre"] for r in mine} and "Fairlight" not in {r["genre"] for r in mine}


def _recount(store) -> Counter:
    from soniqboom.core.store import _own_genre_keys
    c: Counter = Counter()
    for t in store._tracks.values():
        for k in _own_genre_keys(t):
            c[k] += 1
    return c


def test_the_own_tag_counter_stays_exact(tmp_data_dir):
    """Property test: random upserts (new tracks, retags, derived genres
    added / withdrawn), deletes and full rebuilds — the counter always equals
    a recount from the tracks, and the index audit sees no drift."""
    from soniqboom.core.store import TrackStore
    rng = random.Random(7)
    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    vocab = ["Pop", "pop", "Rock", " Jazz ", "SID", "Game", "Turrican", "", "Scene"]
    live: list[str] = []
    for step in range(600):
        op = rng.random()
        if op < 0.55 or not live:
            tid = f"t{rng.randrange(80)}"
            g = rng.sample(vocab, rng.randrange(0, 4))
            d = rng.sample(["Game", "SID", "Fairlight", "Turrican"], rng.randrange(0, 3)) or None
            s.upsert_track({"id": tid, "path": f"/p/{tid}.sid", "title": tid, "artist": "A",
                            "album": "", "format": "SID", "genre": g, "genre_derived": d,
                            "added_at": step})
            if tid not in live:
                live.append(tid)
        elif op < 0.8:
            tid = rng.choice(live)
            s.update_track_fields(tid, {"genre": rng.sample(vocab, rng.randrange(0, 3))})
        elif op < 0.95:
            tid = live.pop(rng.randrange(len(live)))
            s.delete_track(tid)
        else:
            s.rebuild_indexes()
        if step % 25 == 0:
            assert +s._agg_genres_tag == _recount(s), step
    assert +s._agg_genres_tag == _recount(s)
    rep = s.verify_indexes()
    assert rep["indexes"]["_agg_genres_tag"]["ok"], rep["indexes"]["_agg_genres_tag"]
    assert s.genre_tag_count("pop") == _recount(s)["pop"]
