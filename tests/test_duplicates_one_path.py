# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One duplicate-grouping path: the Duplicates view re-groups through the
scanner (incremental for what is pending, nothing when nothing is), so an
online collection's tune is grouped only with the library file it is; POST
recompute runs the scanner's full pass; the incremental pass reads a key's
members from the lazily filed key index (``scanner._DupKeyIndex``), which
follows title / artist / length changes."""
from __future__ import annotations

import asyncio

import pytest

from soniqboom.api import smart
from soniqboom.core import availability, catalogue, duplicates, modland_catalog, scanner
from soniqboom.core import source_twins
from soniqboom.core import store as store_mod
from soniqboom.core.store import TrackStore

ML = modland_catalog.ROOT


def _own(tid, path, **kw):
    t = {"id": tid, "path": path, "title": tid, "artist": "A", "duration": 100.0,
         "format": "ProTracker", "bitrate": 0, "added_at": 10}
    t.update(kw)
    return t


def _tune(rel, **kw):
    t = {"id": modland_catalog.track_id(rel), "path": modland_catalog.track_path(rel),
         "title": rel.rsplit("/", 1)[-1], "artist": "Somebody", "duration": 99.0,
         "format": "ProTracker", "bitrate": 0, "added_at": 1}
    t.update(kw)
    return t


@pytest.fixture
def store(monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    catalogue.register_root(ML, key="modland", label="Modland")
    source_twins.reset_for_tests()
    availability.reset_for_tests()
    yield s
    source_twins.reset_for_tests()
    availability.reset_for_tests()
    catalogue.unregister_root(ML)


async def _settle():
    """The base code re-grouped in a detached task: wait for it, so a test
    that must fail there does (no-op on the scanner path)."""
    task = getattr(smart, "_dup_task", None)
    if task is not None and not task.done():
        await task


def _gid(store, tid):
    return store.get_track(tid).get("duplicate_group_id")


def _library(store):
    """Two library copies of "Song"; a Modland tune with the same tags that
    is NOT one of them; a library file and the Modland tune it is (a twin by
    its scene path, with other tags)."""
    a = _own("a", "/m/a/song.flac", title="Song", format="FLAC")
    b = _own("b", "/m/b/song.mp3", title="Song", format="MP3", bitrate=320_000)
    c = _tune("Protracker/Y/song.mod", title="Song", artist="A", duration=100.0)
    e = _own("e", "/m/e.mod", title="Echo", scene_path="Protracker/X/echo.mod")
    t = _tune("Protracker/X/echo.mod")
    store.upsert_tracks_batch([a, b, c, e, t])
    return c["id"], t["id"]


async def test_the_duplicates_view_never_groups_a_catalogue_tune(store):
    c, t = _library(store)
    groups = await smart.list_duplicate_groups(limit=100)
    await _settle()
    got = sorted(sorted(m["id"] for m in g["tracks"]) for g in groups)
    assert got == [["a", "b"], sorted(["e", t])]
    assert _gid(store, c) is None and store.get_track(c).get("is_duplicate_primary") is not False
    # the library file stays the primary of its twin's group
    assert store.get_track("e")["is_duplicate_primary"] is True
    assert store.get_track(t)["is_duplicate_primary"] is False
    one = await smart.get_duplicate_group(_gid(store, "a"))
    assert sorted(m["id"] for m in one) == ["a", "b"]


async def test_the_view_does_no_regroup_when_nothing_is_pending(store, monkeypatch):
    store.upsert_tracks_batch([_own("a", "/m/a/song.flac", title="Song", format="FLAC"),
                               _own("b", "/m/b/song.mp3", title="Song", format="MP3"),
                               _own("e", "/m/e.flac", title="Echo", format="FLAC"),
                               _own("f", "/m/f.mp3", title="Echo", format="MP3")])
    first = await smart.list_duplicate_groups(limit=100)
    await _settle()
    assert len(first) == 2
    grouped, full = [], []
    real = duplicates.compute_duplicate_groups

    def spy(rows):
        grouped.append(len(rows))
        return real(rows)

    async def no_full():
        full.append(1)
        return 0
    monkeypatch.setattr(duplicates, "compute_duplicate_groups", spy)
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", no_full)
    # writes no grouping input reads (a library write all the same)
    store.update_track_fields("a", {"genre": ["Rock"]})
    store.set_rating("b", 4, uid="")
    for _ in range(3):
        again = await smart.list_duplicate_groups(limit=100)
        await smart.get_duplicate_group(_gid(store, "a"))
        await _settle()
        assert [g["group_id"] for g in again] == [g["group_id"] for g in first]
    assert grouped == [] and full == []
    assert store._agg_cache_get("dup_groups_by_size") is not None     # (the ranking memo)
    # an edit IS re-grouped before the view reads the groups
    store.update_track_fields("b", {"title": "Another song"})
    after = await smart.list_duplicate_groups(limit=100)
    assert grouped and full == []
    assert [sorted(m["id"] for m in g["tracks"]) for g in after] == [["e", "f"]]
    assert _gid(store, "a") is None and _gid(store, "b") is None


async def test_a_big_pending_change_is_left_to_the_background_runner(store, monkeypatch):
    _library(store)
    await smart.list_duplicate_groups(limit=100)
    await _settle()
    asked, full = [], []

    async def no_full():
        full.append(1)
        return 0
    monkeypatch.setattr(scanner, "_ensure_dup_runner", lambda: asked.append(1))
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", no_full)
    store._dup_dirty_overflow = True                  # (more changes than an incremental takes)
    groups = await smart.list_duplicate_groups(limit=100)
    assert len(groups) == 2 and asked and full == []  # served as they are; the runner re-groups


async def test_a_view_leaves_many_pending_changes_or_a_scan_to_the_scanner(store, monkeypatch):
    _library(store)
    await smart.list_duplicate_groups(limit=100)
    await _settle()
    asked, regrouped = [], []

    async def no_regroup(**kw):
        regrouped.append(1)
    monkeypatch.setattr(scanner, "_ensure_dup_runner", lambda: asked.append(1))
    monkeypatch.setattr(scanner, "_regroup_duplicates_now", no_regroup)
    monkeypatch.setattr(smart, "_VIEW_REGROUP_MAX", 2)
    for tid in ("a", "b", "e"):
        store.update_track_fields(tid, {"title": f"Renamed {tid}"})
    assert len(await smart.list_duplicate_groups(limit=100)) == 2   # (as they were)
    assert asked == [1] and regrouped == []
    store.take_dup_dirty()
    store.update_track_fields("a", {"title": "Song"})               # one change ...
    monkeypatch.setattr(scanner, "_scan_task", asyncio.get_running_loop().create_future())
    await smart.list_duplicate_groups(limit=100)                     # ... while a scan runs
    assert regrouped == []
    scanner._scan_task.cancel()


async def test_groups_an_older_build_formed_with_a_tune_are_healed_at_start(store, monkeypatch):
    """2.3.3's view grouped a collection's tune with library files by its tags
    (and could make it the primary): the next start re-groups those groups
    (grouping revision 1), incrementally."""
    c, _t = _library(store)
    store.take_dup_dirty()                            # (as loaded: nothing pending)
    store.update_track_fields_batch([("a", {"duplicate_group_id": "668d05100b64",
                                            "is_duplicate_primary": False}),
                                     ("b", {"duplicate_group_id": "668d05100b64",
                                            "is_duplicate_primary": False}),
                                     (c, {"duplicate_group_id": "668d05100b64",
                                          "is_duplicate_primary": True})])
    full = []

    async def no_full():
        full.append(1)
        return 0
    monkeypatch.setattr(scanner, "_ensure_dup_runner", lambda: None)
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", no_full)
    monkeypatch.setattr(source_twins, "install", lambda loop: None)
    monkeypatch.setattr(store, "_on_dup_dirty", None)
    scanner.install_dup_regroup()
    assert {"a", "b", c} <= set(store._dup_dirty) and not store._dup_dirty_overflow
    assert store.get_config(scanner._DUP_GROUPING_REV_KEY) == scanner._DUP_GROUPING_REV
    await scanner._regroup_duplicates_now()
    assert full == []
    assert _gid(store, c) is None and store.get_track(c)["is_duplicate_primary"] is True
    assert _gid(store, "a") and _gid(store, "a") == _gid(store, "b")
    assert [store.get_track(x)["is_duplicate_primary"] for x in ("a", "b")] == [True, False]
    # the next start: nothing left to heal
    scanner.install_dup_regroup()
    assert not store._dup_dirty


async def test_post_recompute_runs_the_scanners_full_pass(store, monkeypatch):
    c, t = _library(store)
    store.take_dup_dirty()                            # nothing pending
    # stale annotations an older build wrote: the tune grouped with a library copy
    store.update_track_fields_batch([("a", {"duplicate_group_id": "stale"}),
                                     (c, {"duplicate_group_id": "stale",
                                          "is_duplicate_primary": False})])
    runs = []
    real = scanner._run_duplicate_detection_async

    async def spy():
        runs.append(1)
        return await real()
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", spy)
    out = await asyncio.wait_for(smart.recompute_duplicates(_user=None), 120)
    assert runs == [1]
    assert out["groups"] == 2 and out["updated"] >= 4
    assert _gid(store, c) is None and store.get_track(c)["is_duplicate_primary"] is True
    assert _gid(store, "a") and _gid(store, "a") == _gid(store, "b")
    assert _gid(store, "e") and _gid(store, "e") == _gid(store, t)
    assert not store._dup_dirty and not store._dup_dirty_overflow


async def test_regroups_follow_title_artist_and_length_cold_and_warm(store, monkeypatch):
    """Each change is re-grouped right; a bucket's first re-group files it
    (cold), a later one of ANOTHER track in it reads the filed keys (warm:
    no track of the bucket normalised again)."""
    rows = [_own("x1", "/m/x1.flac", title="Alpha", duration=200.0, format="FLAC"),
            _own("x2", "/m/x2.mp3", title="Alpha", duration=201.0, format="MP3"),
            _own("y1", "/m/y1.flac", title="Beta", duration=202.0),
            _own("y2", "/m/y2.flac", title="Gamma", duration=203.0),
            _own("y3", "/m/y3.flac", title="Delta", duration=204.0),
            _own("w1", "/m/w1.flac", title="Alpha", duration=300.0),
            _own("z1", "/m/z1.mod", title="Zed", duration=None),
            _own("z2", "/m/z2.mod", title="Zulu", duration=None),
            _own("z3", "/m/z3.mod", title="Zap", duration=0)]
    rows += [_own(f"f{i}", f"/m/f{i}.flac", title=f"Fill {i}", duration=200.0 + i % 5)
             for i in range(60)]
    store.upsert_tracks_batch(rows)
    await scanner._regroup_duplicates_now()
    assert _gid(store, "x1") and _gid(store, "x1") == _gid(store, "x2")
    assert _gid(store, "y1") is None
    scanner._drop_dup_key_index(store)               # (as after a full pass: start cold)
    visited: list[int] = []
    real = scanner._DupKeyIndex.ensure_bucket

    async def spy(self, lst, b):
        n = await real(self, lst, b)
        visited.append(n)
        return n
    monkeypatch.setattr(scanner._DupKeyIndex, "ensure_bucket", spy)

    async def regroup():
        visited.clear()
        await scanner._regroup_duplicates_now()
        return sum(visited)

    # title — cold (bucket 40 filed), then warm with another track
    store.update_track_fields("y1", {"title": "Alpha"})
    assert await regroup() >= 60
    assert _gid(store, "y1") == _gid(store, "x1")
    store.update_track_fields("y2", {"title": "alpha!"})        # (the same key, normalised)
    assert await regroup() == 0
    assert _gid(store, "y2") == _gid(store, "x1")
    # artist — warm: x2 leaves, the others stay
    store.update_track_fields("x2", {"artist": "Somebody else"})
    assert await regroup() == 0
    assert _gid(store, "x2") is None and _gid(store, "x1") == _gid(store, "y1") == _gid(store, "y2")
    # length — x1 moves to bucket 60 (cold there) and joins w1
    store.update_track_fields("x1", {"duration": 301.0})
    assert await regroup() >= 1
    assert _gid(store, "x1") and _gid(store, "x1") == _gid(store, "w1")
    assert _gid(store, "y1") == _gid(store, "y2") != _gid(store, "x1")
    # length + title of another track — warm in both buckets
    store.update_track_fields("y3", {"duration": 302.0, "title": "Alpha"})
    assert await regroup() == 0
    assert _gid(store, "y3") == _gid(store, "x1") == _gid(store, "w1")
    # bucket 0 (unknown / zero length): cold, then warm with another track
    store.update_track_fields("z1", {"title": "Zulu"})
    assert await regroup() >= 3
    assert _gid(store, "z1") and _gid(store, "z1") == _gid(store, "z2")
    store.update_track_fields("z3", {"title": "ZULU"})
    assert await regroup() == 0
    assert _gid(store, "z3") == _gid(store, "z1")
    # a track nothing recorded (its pending change dropped): the bucket's count
    # no longer matches its span, so the next re-group there files it again
    store.upsert_tracks_batch([_own("z4", "/m/z4.mod", title="Zulu", duration=None)])
    store.take_dup_dirty()
    store.update_track_fields("z2", {"format": "MOD"})
    assert await regroup() >= 4
    assert _gid(store, "z4") == _gid(store, "z1")
    # a delete leaves the index and the group
    store.delete_track("z3")
    await regroup()
    assert "z3" not in store._dup_key_index.filed
    assert _gid(store, "z4") == _gid(store, "z1") == _gid(store, "z2")


async def test_a_full_pass_drops_the_key_index(store, monkeypatch):
    store.upsert_tracks_batch([_own("a", "/m/a.flac", title="Song"),
                               _own("b", "/m/b.mp3", title="Song", format="MP3")])
    await scanner._regroup_duplicates_now()
    assert store._dup_key_index is not None and "a" in store._dup_key_index.filed
    monkeypatch.setattr(scanner, "_DupRun", None)    # (never reached: the store is empty)
    store.delete_track_ids(["a", "b"])
    assert await scanner._run_duplicate_detection_async() == 0
    assert store._dup_key_index is None
