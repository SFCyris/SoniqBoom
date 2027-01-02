# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One copy per song in every mix and station (``core/radio.one_per_song``).

A song is a duplicate group (``duplicate_group_id`` — the Duplicates smart
list's grouping).  A seeded mix never deals another file of its seed's
song or of the last play's, a station never another file of the last
play's or of a queued one's, and no deal holds two copies of one song (the
primary is the one kept).  Pure checks of the builders, then the routes
(``/smart/station`` seed / library / deep / platform, ``/smart/radio``)
on ``tests/test_home_api.py``'s ``home`` library with a second file of every
own SID tune."""
from __future__ import annotations

import collections
import random

import pytest

from test_home_api import home  # noqa: F401 — home is a fixture

from soniqboom.core import radio


@pytest.fixture(autouse=True)
def _fresh_memos():
    radio.clear()
    yield
    radio.clear()


# ── pure ────────────────────────────────────────────────────────────────────

def _pairs(n=40):
    """``n`` songs, each as a primary FLAC and a second MP3 copy."""
    out = []
    for i in range(n):
        g = f"g{i}"
        out.append({"id": f"f{i}", "title": f"Song {i}", "artist": f"A{i % 20}",
                    "format": "FLAC", "duration": 200.0, "genre": ["Pop"],
                    "duplicate_group_id": g, "is_duplicate_primary": True})
        out.append({"id": f"m{i}", "title": f"Song {i}", "artist": f"A{i % 20}",
                    "format": "MP3", "duration": 200.0, "genre": ["Pop"],
                    "duplicate_group_id": g, "is_duplicate_primary": False})
    out += [{"id": f"u{i}", "title": f"Lone {i}", "artist": f"B{i}", "format": "MP3",
             "duration": 180.0, "genre": ["Pop"]} for i in range(10)]
    return out


def _songs(rows):
    return [t.get("duplicate_group_id") or t["id"] for t in rows]


def test_one_per_song_keeps_the_primary_else_the_best_copy_in_order():
    rows = [{"id": "m1", "duplicate_group_id": "g", "is_duplicate_primary": False,
             "format": "MP3", "bitrate": 128_000},
            {"id": "x"},
            {"id": "f1", "duplicate_group_id": "g", "is_duplicate_primary": True,
             "format": "FLAC"},
            {"id": "a", "duplicate_group_id": "h", "is_duplicate_primary": False,
             "format": "MP3", "bitrate": 128_000},
            {"id": "b", "duplicate_group_id": "h", "is_duplicate_primary": False,
             "format": "MP3", "bitrate": 320_000}]
    got = radio.one_per_song(rows)
    assert [t["id"] for t in got] == ["f1", "x", "b"]       # (primary; best copy: 320k)
    assert [t["id"] for t in radio.one_per_song(rows, avoid={"g"})] == ["x", "b"]
    plain = [{"id": "p"}, {"id": "q"}]
    assert radio.one_per_song(plain) is plain                # (nothing grouped: as is)


def test_a_mix_never_deals_its_seeds_other_copy_and_holds_one_copy_per_song():
    cands = _pairs()
    seed = next(t for t in cands if t["id"] == "m0")         # the MP3 copy as the seed
    for s in range(60):
        mix = radio.build_instant_mix(seed, cands, limit=40, rng=random.Random(s))
        ids = [t["id"] for t in mix]
        assert "f0" not in ids and "m0" not in ids, s
        songs = _songs(mix)
        assert len(songs) == len(set(songs)), (s, collections.Counter(songs).most_common(2))
        assert not any(i.startswith("m") for i in ids), s   # (the primaries are kept)
    # … nor the last play's song
    mix = radio.build_instant_mix(seed, cands, limit=60, avoid_songs={"g5"},
                                  rng=random.Random(1))
    assert not {"f5", "m5"} & {t["id"] for t in mix}
    # the control: without a group the second copy is a candidate like any other
    bare = [{k: v for k, v in t.items() if k != "duplicate_group_id"} for t in cands]
    mix = radio.build_instant_mix(dict(seed, duplicate_group_id=None), bare, limit=90,
                                  rng=random.Random(1))
    assert "f0" in {t["id"] for t in mix}


def test_a_station_deals_one_copy_per_song_and_never_an_avoided_song():
    cands = _pairs()
    for s in range(60):
        dealt = radio.build_station("library", candidates=cands, limit=45,
                                    avoid_songs={"g3"}, rng=random.Random(s))
        songs = _songs(dealt)
        assert len(songs) == len(set(songs)) == 45, s
        assert "g3" not in songs
        assert all(t.get("is_duplicate_primary", True) for t in dealt)


# ── routes ──────────────────────────────────────────────────────────────────

def _twin_every_own_sid(home):
    """A second file (non-primary) of every own SID tune; the original is
    its group's primary.  → {original id: copy id}."""
    store = home.store
    twins = {}
    for i, tid in enumerate(home.ids["sid"]):
        t = dict(store.get_track(tid))
        g = f"dupsid{i:02d}"
        store.upsert_track({**t, "duplicate_group_id": g, "is_duplicate_primary": True})
        cid = f"copy{i:02d}" + "0" * 26
        store.upsert_track({**t, "id": cid, "path": t["path"].replace(".sid", "_v2.sid"),
                            "duplicate_group_id": g, "is_duplicate_primary": False})
        twins[tid] = cid
    radio.clear()
    return twins


def _deal(home, who="lis", **params):
    r = home.as_(who).get("/api/smart/station", params=params)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()["tracks"]


def _group(home, tid):
    return home.store.get_track(tid).get("duplicate_group_id") or tid


def test_autoplay_seed_with_a_second_encoding_never_comes_back(home):
    twins = _twin_every_own_sid(home)
    orig = home.ids["sid"][0]
    seed = twins[orig]                                  # the second encoding plays
    assert home.store.get_track(seed)["duplicate_group_id"] == \
        home.store.get_track(orig)["duplicate_group_id"]
    home.play("lis", seed)
    for sc in ("mine", "all"):
        for _ in range(8):
            rows = _deal(home, kind="seed", seed=seed, scope=sc, limit=30, exclude=seed)
            ids = [t["id"] for t in rows]
            assert orig not in ids and seed not in ids, (sc, ids[:3])
            songs = [_group(home, i) for i in ids]
            assert len(songs) == len(set(songs)), sc
    mix = home.as_("lis").get("/api/smart/radio", params={"seed": seed, "limit": 40}).json()
    assert mix[0]["id"] == seed and orig not in [t["id"] for t in mix[1:]]
    songs = [_group(home, t["id"]) for t in mix]
    assert len(songs) == len(set(songs))
    # a queued song's other copy is not dealt either: every other Hubbard
    # tune queued as its second file → no Hubbard tune at all (the control:
    # nothing queued deals some)
    queued = [orig, *(twins[i] for i in home.ids["sid"][1:])]
    for _ in range(5):
        rows = _deal(home, kind="seed", seed=orig, scope="mine", limit=100,
                     exclude=",".join(queued))
        assert rows and not {t["artist"] for t in rows[1:]} & {"Rob Hubbard"}, \
            [t["id"] for t in rows[:6]]
    rows = _deal(home, kind="seed", seed=orig, scope="mine", limit=100, exclude=orig)
    assert "Rob Hubbard" in {t["artist"] for t in rows}


@pytest.mark.parametrize("params", [
    dict(kind="library", scope="mine"),
    dict(kind="library", scope="all"),
    dict(kind="platform", key="chip:sid", scope="all"),
    dict(kind="deep", scope="all"),
])
def test_every_station_kind_holds_one_copy_per_song(home, params):
    twins = _twin_every_own_sid(home)
    last = home.ids["sid"][2]
    home.play("lis", home.ids["sid"][5], n=3)           # (Deep cuts: Rob Hubbard)
    home.play("lis", last)                              # the last play
    seen_copies = 0
    for _ in range(8):
        rows = _deal(home, limit=100, **params)     # (past every other tune: the last tier)
        ids = [t["id"] for t in rows]
        assert ids, params
        songs = [_group(home, i) for i in ids]
        assert len(songs) == len(set(songs)), (params, collections.Counter(songs).most_common(2))
        assert twins[last] not in ids and last not in ids, params
        seen_copies += sum(i in twins.values() for i in ids)
    assert seen_copies == 0, "the primary copy is the one dealt"
