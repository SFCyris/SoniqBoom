# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The source install's restart (``main.quiesce_for_exec``, before the journal
is sealed and ``os.execv``) stops what the normal stop stops first: the
conversion-cache packer (before the playback stop closes spawns — no
``SpawnsClosed`` traceback, the entry not given up), the shares' post-start
work (the pending warm-up task, the index re-warm timers, the cover rounds —
and a cover read still running in its worker thread is waited for and stores
nothing).  The cover fill's temporary files live in the art cache's
``.cover-fill-tmp`` folder, one name per write; a start removes those of an
earlier process image.  A later server run in the same process (the bundled
app's Start) warms the shares again (``fstree.reopen_rewarms``)."""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest

from soniqboom.api import fstree
from soniqboom.core import conversion_cache, cover_fill, forksafe


# ── M1 / M5: the quiesce path, its heavy steps stubbed ───────────────────────

@pytest.fixture
def quiesce_stubs(monkeypatch):
    """``quiesce_for_exec`` with the playback stop, the watcher, the freshness
    loops and the scans stubbed: ``order`` records the steps."""
    from soniqboom import main
    from soniqboom.core import (availability, index_health, playback_stop, remote_freshness,
                                scanner, watcher)
    order: list[str] = []

    async def _playback(*a, **k):
        order.append("playback")
        forksafe.close_spawns()                 # (as the real one does)
        return {}

    async def _noop_async(name):
        order.append(name)

    monkeypatch.setattr(playback_stop, "stop_playback_work", _playback)
    monkeypatch.setattr(watcher, "stop", lambda: _noop_async("watcher"))
    monkeypatch.setattr(remote_freshness, "stop", lambda: _noop_async("freshness"))
    monkeypatch.setattr(main, "_stop_share_health_monitor",
                        lambda timeout=1.0: _noop_async("health"))
    monkeypatch.setattr(availability, "uninstall", lambda: order.append("availability"))
    monkeypatch.setattr(index_health, "stop", lambda: order.append("index_health"))
    monkeypatch.setattr(scanner, "cancel_background_tasks", lambda: order.append("dup_runner"))

    async def _writers(tasks=(), timeout=3.0):
        order.append("writers")
        return 0
    monkeypatch.setattr(scanner, "stop_background_writers", _writers)
    monkeypatch.setattr(main, "_reconcile_handle", None)
    monkeypatch.setattr(fstree, "_rewarm_armed", False)
    monkeypatch.setattr(fstree, "_rewarm_stopped", False)
    monkeypatch.setattr(fstree, "_rewarm_timers", {})
    monkeypatch.setattr(cover_fill, "_tasks", {})
    monkeypatch.setattr(cover_fill, "_started", False)
    monkeypatch.setattr(conversion_cache, "_packer_task", None)
    had = getattr(main.app.state, "shares_after_ready", None)
    yield main, order
    main.app.state.shares_after_ready = had
    cover_fill.stop()
    fstree.cancel_rewarms()
    fstree.reopen_rewarms()


def test_the_exec_restart_stops_the_packer_and_the_share_work_first(quiesce_stubs, monkeypatch):
    main, order = quiesce_stubs
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 30.0)

    async def run():
        # the packer, mid-pack (its cancellation kills ffmpeg, removes its temp file)
        async def _packer():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                order.append("packer-ended")
                raise
        conversion_cache._packer_task = asyncio.get_running_loop().create_task(_packer())
        # the shares' post-start task, still waiting to warm / fill
        after = asyncio.get_running_loop().create_task(asyncio.sleep(60))
        main.app.state.shares_after_ready = after
        # a re-warm timer armed, a cover round running
        fstree._rewarm_armed = True
        fstree._arm_rewarm("h1")
        assert "h1" in fstree._rewarm_timers
        cover_fill._started = True
        rnd = asyncio.get_running_loop().create_task(asyncio.sleep(60))
        cover_fill._tasks["ftp://x/s"] = rnd
        await asyncio.sleep(0)
        await main.quiesce_for_exec()
        return after, rnd

    after, rnd = asyncio.run(run())
    assert order.index("packer-ended") < order.index("playback"), order
    assert after.cancelled()
    assert rnd.cancelled() and cover_fill._tasks == {} and not cover_fill._started
    assert fstree._rewarm_timers == {} and fstree._rewarm_stopped and not fstree._rewarm_armed
    assert conversion_cache._packer_task is None


def test_the_exec_restart_waits_for_a_cover_read_under_way(quiesce_stubs, monkeypatch):
    """A cover read running in its worker thread when the restart quiesces is
    waited for (``os.execv`` would cut it mid-write) and stores nothing."""
    main, order = quiesce_stubs
    started, release = threading.Event(), threading.Event()
    wrote: list[str] = []
    monkeypatch.setattr(cover_fill, "_write", lambda tid, data, size: wrote.append(size))

    def _slow_fill(row, gen=None):
        started.set()
        release.wait(5)
        time.sleep(0.05)
        # (what fill_one does once its window is read: stored only while its round's run is on)
        if gen is not None and gen != cover_fill._stop_gen:
            return "stopped", 10
        cover_fill._write(row["id"], b"x", "full")
        return "stored", 10
    monkeypatch.setattr(cover_fill, "fill_one", _slow_fill)

    async def run():
        loop = asyncio.get_running_loop()
        gen = cover_fill._stop_gen
        fut = loop.run_in_executor(None, cover_fill._fill_counted, {"id": "t"}, gen)
        while not started.is_set():
            await asyncio.sleep(0.01)
        assert cover_fill.inflight() == 1
        loop.call_later(0.3, release.set)
        t0 = time.monotonic()
        await main.quiesce_for_exec()
        waited = time.monotonic() - t0
        return waited, await fut

    waited, res = asyncio.run(run())
    assert waited >= 0.3, waited                    # (the quiesce waited for the read)
    assert cover_fill.inflight() == 0
    assert res == ("stopped", 10) and wrote == []


def test_a_read_cut_short_by_the_stop_stores_nothing(monkeypatch, tmp_path):
    """The real ``fill_one``: a read that answers after ``stop`` writes no
    cover (its round's run is over)."""
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "art_cache_dir", str(tmp_path / "art"))
    from soniqboom.core import art_backfill, filesource, tag_window
    ev = threading.Event()

    class _Src:
        pass
    monkeypatch.setattr(filesource, "get_source", lambda root: _Src())
    monkeypatch.setattr(tag_window, "supports_ranges", lambda s: True)

    def _window(source, rp):
        ev.wait(5)
        return b"ID3window"
    monkeypatch.setattr(tag_window, "id3_window", _window)
    monkeypatch.setattr(art_backfill, "_cover_from_bytes", lambda w, ext: (b"JPEG", "image/jpeg"))
    from soniqboom.core import metadata
    monkeypatch.setattr(metadata, "cap_full_cover", lambda d: d)
    monkeypatch.setattr(metadata, "resize_cover", lambda d, px: d)
    row = {"id": "abcd1234", "path": "ftp://nas.invalid/M:/a.mp3", "file_size": 1}
    gen = cover_fill._stop_gen
    out: list = []
    t = threading.Thread(target=lambda: out.append(cover_fill.fill_one(row, gen)))
    t.start()
    cover_fill.stop()
    ev.set()
    t.join(5)
    assert out == [("stopped", len(b"ID3window"))]
    assert not (tmp_path / "art").exists() or not any((tmp_path / "art").rglob("*.*"))
    # the same read in a run that goes on: stored, its temporary files gone
    ev.set()
    assert cover_fill.fill_one(row, cover_fill._stop_gen) == ("stored", 9)
    from soniqboom.core import art_cache
    assert all(art_cache.art_exists("abcd1234", s) for s in ("full", "sm", "lg"))
    tmp_dir = tmp_path / "art" / cover_fill._TMP_DIR
    assert tmp_dir.is_dir() and list(tmp_dir.iterdir()) == []
    assert not list((tmp_path / "art").rglob("*.tmp"))


def test_a_start_removes_the_temporary_files_an_earlier_image_left(monkeypatch, tmp_path):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "art_cache_dir", str(tmp_path / "art"))
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore
    monkeypatch.setattr(store_mod, "_store", TrackStore())
    monkeypatch.setattr(cover_fill, "_tasks", {})
    d = tmp_path / "art" / cover_fill._TMP_DIR
    d.mkdir(parents=True)
    old = d / "abcd.jpg.0badf00d.1a2b3c4d.tmp"                 # an exec'd-away image's
    mine = d / f"abcd.jpg.{cover_fill._IMAGE}.5e6f7a8b.tmp"     # a write of this image, under way
    other = d / "keep.txt"
    for f in (old, mine, other):
        f.write_bytes(b"x")
    cover_fill.start()
    try:
        assert not old.exists() and mine.exists() and other.exists()
    finally:
        cover_fill.stop()


def test_the_packer_meeting_closed_spawns_is_no_error_and_keeps_the_entry(monkeypatch, caplog):
    """M5: the packer starting its ffmpeg while the server stops
    (``SpawnsClosed``) logs no traceback and doesn't give the entry up."""
    calls = {"n": 0}

    def _next():
        calls["n"] += 1
        return "k1" if calls["n"] == 1 else None
    monkeypatch.setattr(conversion_cache, "_next_pack_key", _next)
    monkeypatch.setattr(conversion_cache, "_busy", lambda: False)
    monkeypatch.setattr(conversion_cache, "_check_adopted_packs", lambda: 0)
    monkeypatch.setattr(conversion_cache, "_any_unchecked", lambda: False)
    monkeypatch.setattr(conversion_cache, "_unpackable", set())
    queued: list = []
    monkeypatch.setattr(conversion_cache, "_queue_pack", lambda k, d: queued.append((k, d)))

    async def _pack(key, preempt):
        raise forksafe.SpawnsClosed("not starting ffmpeg: the server is stopping")
    monkeypatch.setattr(conversion_cache, "_pack", _pack)

    async def run():
        t = asyncio.get_running_loop().create_task(conversion_cache._packer_loop())
        deadline = time.monotonic() + 5
        while calls["n"] < 1 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    with caplog.at_level(logging.DEBUG, logger="soniqboom.core.conversion_cache"):
        asyncio.run(run())
    assert calls["n"] >= 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], \
        [r.getMessage() for r in caplog.records]
    assert "k1" not in conversion_cache._unpackable
    assert queued and queued[0][0] == "k1"


def test_stop_packer_and_wait_ends_the_task(monkeypatch):
    ended = []

    async def run():
        async def _packer():
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(0.05)          # (its cleanup: ffmpeg killed, temp file removed)
                ended.append(True)
        conversion_cache._packer_task = asyncio.get_running_loop().create_task(_packer())
        await asyncio.sleep(0)
        return await conversion_cache.stop_packer_and_wait(1.0)
    monkeypatch.setattr(conversion_cache, "_packer_task", None)
    assert asyncio.run(run()) is True
    assert ended == [True] and conversion_cache._packer_task is None


# ── M2: a second server run in the process warms the shares again ────────────

class _FakeStore:
    _scan_dirs = {"ftp://127.0.0.1/share": {"path_hash": "h1"}}
    _tag_scan_root_hash = {"h1": set()}


def test_a_later_run_in_the_process_warms_the_shares_again(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(fstree, "_warm_one", lambda store, root, h: calls.append(root) or 0)
    monkeypatch.setattr(fstree, "_rewarm_armed", False)
    monkeypatch.setattr(fstree, "_rewarm_stopped", False)
    monkeypatch.setattr(fstree, "_rewarm_timers", {})
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 30.0)
    try:
        assert fstree.warm_remote_roots(_FakeStore()) == {"ftp://127.0.0.1/share": 0}
        fstree.cancel_rewarms()                                 # run 1 stops
        assert fstree.warm_remote_roots(_FakeStore()) == {}     # (its own late warm-up: none)
        fstree.reopen_rewarms()                                 # run 2 starts (main.startup)
        calls.clear()
        assert fstree.warm_remote_roots(_FakeStore()) == {"ftp://127.0.0.1/share": 0}
        assert calls == ["ftp://127.0.0.1/share"] and fstree._rewarm_armed
        fstree.schedule_rewarm("ftp://127.0.0.1/share")
        assert len(fstree._rewarm_timers) == 1
    finally:
        fstree.cancel_rewarms()
        fstree.reopen_rewarms()


def test_an_earlier_runs_late_warm_up_never_arms_a_timer_in_the_next(monkeypatch):
    """A warm-up of run 1 still under way at its stop (a share skipped while
    scanning arms its re-warm) arms nothing — also once run 2 started."""
    monkeypatch.setattr(fstree, "_rewarm_armed", False)
    monkeypatch.setattr(fstree, "_rewarm_stopped", False)
    monkeypatch.setattr(fstree, "_rewarm_timers", {})
    monkeypatch.setattr(fstree, "_REWARM_DELAY_S", 30.0)
    monkeypatch.setattr(fstree, "_WARM_GAP_S", 0.0)
    inside, go = threading.Event(), threading.Event()

    def _warm_one(store, root, h):
        inside.set()
        go.wait(5)
        return None                                  # (scanning: re-warm later)
    monkeypatch.setattr(fstree, "_warm_one", _warm_one)
    try:
        t = threading.Thread(target=fstree.warm_remote_roots, args=(_FakeStore(),))
        t.start()
        assert inside.wait(5)
        fstree.cancel_rewarms()                      # run 1 stops
        fstree.reopen_rewarms()                      # run 2 starts …
        fstree._rewarm_armed = True                  # … and its warm-up armed the re-warm
        go.set()
        t.join(5)
        assert fstree._rewarm_timers == {}           # (run 1's late arm: refused)
    finally:
        fstree.cancel_rewarms()
        fstree.reopen_rewarms()


def test_the_server_start_reopens_the_re_warm():
    from soniqboom import main
    import inspect
    src = inspect.getsource(main.startup)
    assert "reopen_rewarms()" in src.split("_claim_server()", 1)[1][:2000]
