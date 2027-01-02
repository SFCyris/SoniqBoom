# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Network shares' folder indexes are built after a start
(``fstree.warm_remote_roots``, run by ``main.py`` once the server is up), so
the first open of a share's folders is warm — from the stored rows alone: no
listing, ``stat`` or download (an offline share warms like any other, an
online collection from the rows it holds).  A share whose index is dropped
later, or whose scan completed, gets it rebuilt ``_REWARM_DELAY_S`` later,
when no scan of it runs."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict

import pytest

from soniqboom.api import fstree
from soniqboom.core import availability, cache_stats, catalogue, filesource, scanner
from soniqboom.core import store as store_mod
from soniqboom.core.data import path_hash
from soniqboom.core.store import TrackStore

SHARE = "smb://nas.invalid/Music"
CAT = "ftp://cat.invalid/pub/modules"


class _NoIO:
    """A share source whose every read fails the test."""

    def close(self):
        pass

    def __getattr__(self, name):
        raise AssertionError(f"share I/O during warm-up: {name}")


@pytest.fixture
def store(monkeypatch, tmp_path):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    for name in ("_TRACKS_META_CACHE", "_SCAN_ROOT_FULL_CACHE", "_STORE_RECURSIVE_CACHE",
                 "_DEDUP_MEMO", "_DIRECT_MEMO", "_BYID_MEMO", "_CAT_SORTED", "_ROOT_GEN"):
        monkeypatch.setattr(fstree, name, {})
    monkeypatch.setattr(fstree, "_NAT_LISTINGS", OrderedDict())
    monkeypatch.setattr(fstree, "_rewarm_armed", False)
    monkeypatch.setattr(fstree, "_rewarm_stopped", False)
    monkeypatch.setattr(fstree, "_rewarm_timers", {})
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 0.05)
    monkeypatch.setattr(fstree, "_WARM_GAP_S", 0.0)
    monkeypatch.setattr(filesource, "_active_sources", {})
    monkeypatch.setattr(scanner, "_current_remote_dirs", set())
    availability.reset_for_tests()
    filesource.register_source(SHARE, _NoIO())
    s.upsert_scan_dir(SHARE)
    for n in range(3):
        s.upsert_track({"id": f"s{n}", "path": f"{SHARE}:/Artist {n}/Album/0{n}.mod",
                        "title": f"S{n}", "format": "MOD", "duration": 10.0,
                        "scan_root_hash": path_hash(SHARE)})
    local = tmp_path.resolve()
    s.upsert_scan_dir(str(local))
    s.upsert_track({"id": "l0", "path": f"{local}/A/x.mod", "title": "L", "format": "MOD",
                    "duration": 10.0, "scan_root_hash": path_hash(str(local))})
    yield s
    fstree.cancel_rewarms()
    catalogue.unregister_root(CAT)
    availability.reset_for_tests()


def _misses() -> int:
    return cache_stats._C["scan_root"][1]


def _wait(cond, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_shares_are_warmed_from_the_store_alone_and_catalogues_are_left_out(store, tmp_path):
    catalogue.register_root(CAT, key="modland", label="Modland")
    filesource.register_source(CAT, _NoIO())
    store.upsert_scan_dir(CAT)
    for n in range(4):
        store.upsert_track({"id": f"c{n}", "path": f"{CAT}:/Fmt/Composer {n}/t{n}.mod",
                            "title": f"C{n}", "format": "MOD", "duration": 10.0,
                            "scan_root_hash": path_hash(CAT)})
    counts = fstree.warm_remote_roots(store)
    assert counts == {SHARE: 3}
    assert path_hash(SHARE) in fstree._SCAN_ROOT_FULL_CACHE
    # (a catalogue's lean index is one long GIL-holding sort: built on first browse)
    assert path_hash(CAT) not in fstree._CAT_SORTED
    assert path_hash(CAT) not in fstree._SCAN_ROOT_FULL_CACHE
    fstree.invalidate_scan_root_cache(CAT)
    fstree.schedule_rewarm(CAT)
    assert path_hash(CAT) not in fstree._rewarm_timers
    assert path_hash(str(tmp_path.resolve())) not in fstree._SCAN_ROOT_FULL_CACHE   # (local: at boot)
    # The share's first folder open afterwards builds nothing.
    before = _misses()
    kids = fstree._remote_children_from_store(store, SHARE, "/")
    assert [k["name"] for k in kids] == ["Artist 0", "Artist 1", "Artist 2"]
    assert _misses() == before


def test_an_offline_share_is_warmed_too(store):
    filesource._active_sources.pop(SHARE)                 # (no connected source)
    assert fstree.warm_remote_roots(store) == {SHARE: 3}


def test_a_share_being_scanned_or_committed_is_skipped_and_built_after(store):
    h = path_hash(SHARE)
    scanner._current_remote_dirs.add(SHARE)
    assert fstree.warm_remote_roots(store) == {}
    assert h not in fstree._SCAN_ROOT_FULL_CACHE
    time.sleep(0.2)                                      # (re-armed while it scans)
    assert h not in fstree._SCAN_ROOT_FULL_CACHE and h in fstree._rewarm_timers
    scanner._current_remote_dirs.discard(SHARE)
    assert _wait(lambda: h in fstree._SCAN_ROOT_FULL_CACHE)
    fstree._SCAN_ROOT_FULL_CACHE.pop(h)
    with fstree.root_commit([h]):
        assert fstree.warm_remote_roots(store) == {}
    assert fstree.warm_remote_roots(store) == {SHARE: 3}


def test_a_drop_during_the_warm_up_keeps_its_rows_out_of_the_index(store, monkeypatch):
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 60.0)        # (no re-warm in this test)
    at, go = threading.Event(), threading.Event()
    real = fstree._shape_row

    def held(d):
        if d.get("id") == "s1":
            at.set()
            assert go.wait(5)
        return real(d)

    monkeypatch.setattr(fstree, "_shape_row", held)
    th = threading.Thread(target=fstree.warm_remote_roots, args=(store,))
    th.start()
    assert at.wait(5)
    fstree.invalidate_scan_root(path_hash(SHARE))       # (a commit too big to patch in)
    go.set()
    th.join(5)
    assert path_hash(SHARE) not in fstree._SCAN_ROOT_FULL_CACHE


def test_a_dropped_share_index_is_rebuilt_later_and_a_local_one_is_not(store, tmp_path):
    h = path_hash(SHARE)
    fstree.invalidate_scan_root(h)
    assert fstree._rewarm_timers == {}, "re-warm armed before the first warm-up"
    fstree.warm_remote_roots(store)
    fstree.invalidate_scan_root(h)
    assert h not in fstree._SCAN_ROOT_FULL_CACHE
    assert _wait(lambda: h in fstree._SCAN_ROOT_FULL_CACHE)
    local_h = path_hash(str(tmp_path.resolve()))
    fstree.invalidate_scan_root(local_h)
    assert local_h not in fstree._rewarm_timers
    time.sleep(0.2)
    assert local_h not in fstree._SCAN_ROOT_FULL_CACHE


def test_a_re_warm_waits_for_the_share_scan_to_end(store):
    h = path_hash(SHARE)
    fstree.warm_remote_roots(store)
    scanner._current_remote_dirs.add(SHARE)
    fstree.invalidate_scan_root(h)
    time.sleep(0.3)                                      # several delays: still scanning
    assert h not in fstree._SCAN_ROOT_FULL_CACHE
    assert h in fstree._rewarm_timers                    # (armed again, not dropped)
    scanner._current_remote_dirs.discard(SHARE)
    assert _wait(lambda: h in fstree._SCAN_ROOT_FULL_CACHE)


def test_a_build_that_a_commit_raced_is_tried_again(store, monkeypatch):
    h = path_hash(SHARE)
    real = fstree._install_index
    refused = []

    def once(rh, stamp, entry):
        if not refused:
            refused.append(rh)
            return False                                 # (a commit moved the stamp)
        return real(rh, stamp, entry)

    monkeypatch.setattr(fstree, "_install_index", once)
    assert fstree.warm_remote_roots(store) == {}
    assert refused == [h] and h not in fstree._SCAN_ROOT_FULL_CACHE
    assert _wait(lambda: h in fstree._SCAN_ROOT_FULL_CACHE)


def test_an_empty_share_counts_as_warm_and_is_not_tried_again(store):
    empty = "ftp://nas.invalid/Empty"
    filesource.register_source(empty, _NoIO())
    store.upsert_scan_dir(empty)
    counts = fstree.warm_remote_roots(store)
    assert counts == {SHARE: 3, empty: 0}
    assert fstree._rewarm_timers == {}


def test_shutdown_cancels_pending_re_warms(store, monkeypatch):
    h = path_hash(SHARE)
    fstree.warm_remote_roots(store)
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 0.3)
    fstree.invalidate_scan_root(h)
    assert h in fstree._rewarm_timers
    fstree.cancel_rewarms()
    assert fstree._rewarm_timers == {} and not fstree._rewarm_armed
    time.sleep(0.5)
    assert h not in fstree._SCAN_ROOT_FULL_CACHE
    fstree.invalidate_scan_root(h)                       # (after shutdown: nothing armed)
    assert fstree._rewarm_timers == {}
    assert fstree.warm_remote_roots(store) == {}         # (a warm-up after the stop: none)
    assert not fstree._rewarm_armed


def test_a_completed_share_scan_schedules_a_re_warm(store):
    from soniqboom.core import cover_fill
    h = path_hash(SHARE)
    fstree.warm_remote_roots(store)
    fstree._SCAN_ROOT_FULL_CACHE.pop(h)                  # (e.g. a first scan: never built)
    cover_fill.after_remote_scan(SHARE)                  # (the scanner's hook; cover rounds off)
    assert _wait(lambda: h in fstree._SCAN_ROOT_FULL_CACHE)
