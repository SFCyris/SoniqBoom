# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Settings › Stop (``POST /api/admin/scan/stop``, ``scanner.stop_scan``).

A stopped scan keeps what is in the store and what it read before the stop,
deletes NOTHING (no stale / ghost cleanup on a partial walk or extraction)
but the old rows of the moved files it read (paired as a whole scan pairs
them, their user data handed over),
leaves no stuck state (pause cleared, pools killed, no scan registered, the
queue's task done, batch mode closed) and the next scan runs normally — on a
local folder (a re-scan, a first scan, two roots, while paused, while
walking) and on a WebDAV share (while downloading, while walking)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import math
import os
import struct
import sys
import threading
import time
import wave
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from _webdav_server import DavServer  # noqa: E402

from soniqboom.core import scanner  # noqa: E402

_REAL_PROCESS_POOL = scanner._process_pool
_REAL_ENSURE_DUP_RUNNER = scanner._ensure_dup_runner


def _wav(path: Path, freq: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / 8000)))
                               for i in range(800)))


def _names_of(args) -> set[str]:
    out: set[str] = set()
    a = args[0] if args else None
    for x in (a if isinstance(a, (list, tuple)) else [a]):
        if isinstance(x, (str, Path)):
            out.add(os.path.basename(str(x)))
    return out


class _GatePool:
    """A stand-in scan pool: jobs run in threads, except a job over a file
    named in ``block``, which waits until the pool is killed (shut down) and
    then fails as a killed worker's job does."""

    def __init__(self, block=(), unkillable: bool = False) -> None:
        self.block = set(block)
        self.unkillable = unkillable            # (a worker stuck in a read on a hung mount)
        self.gate = threading.Event()
        self.started = threading.Event()
        self.shut = False
        self._tp = concurrent.futures.ThreadPoolExecutor(4)

    def submit(self, fn, *args):
        if _names_of(args) & self.block:
            f: concurrent.futures.Future = concurrent.futures.Future()
            self.started.set()

            def _wait():
                self.gate.wait(30)
                if not f.done():
                    f.set_exception(BrokenProcessPool("killed"))
            threading.Thread(target=_wait, daemon=True).start()
            return f
        return self._tp.submit(fn, *args)

    def shutdown(self, wait=True, cancel_futures=False):
        self.shut = True
        if not self.unkillable:
            self.gate.set()
        self._tp.shutdown(wait=False, cancel_futures=cancel_futures)


@pytest.fixture
def env(tmp_path, monkeypatch, tmp_data_dir):
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore
    monkeypatch.setattr(store_mod, "_store", TrackStore())
    monkeypatch.setattr(scanner, "_scan_count", 0)
    monkeypatch.setattr(scanner, "_progress", scanner.ScanProgress())
    monkeypatch.setattr(scanner, "_pause_event", None)
    monkeypatch.setattr(scanner, "_scan_task", None)
    monkeypatch.setattr(scanner, "_scan_stops", set())
    monkeypatch.setattr(scanner, "_scan_queue", [])
    monkeypatch.setattr(scanner, "SCAN_WORKERS", 4)

    async def _none(*a, **k):
        return None
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", _none)
    monkeypatch.setattr(scanner, "_spawn_scene_autoapply", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "_schedule_folder_album_pass", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "_ensure_dup_runner", lambda *a, **k: None)
    pools: list = []

    def _pool(n, block=()):
        p = _GatePool(env_state["block"], env_state["unkillable"])
        pools.append(p)
        return p
    env_state = {"block": set(), "pools": pools, "unkillable": False}
    monkeypatch.setattr(scanner, "_process_pool", _pool)
    yield tmp_path, store_mod._store, env_state
    for p in pools:
        p.gate.set()


def _names(store) -> set[str]:
    return {os.path.basename(t["path"].split(":", 2)[-1]) for t in store._tracks.values()}


async def _until(cond, limit=20.0) -> None:
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < limit, ("timed out waiting", {k: v for k, v in scanner._progress.to_dict().items()
                                  if k in ("processed", "total", "running", "errors")})
        await asyncio.sleep(0.02)


def _assert_idle(store) -> None:
    """No stuck state after a stop."""
    assert scanner._scan_task is None or scanner._scan_task.done()
    assert not scanner.is_scanning()
    assert scanner._scan_count == 0 and not scanner._progress.running
    assert not scanner.is_scan_paused()
    assert not scanner._scan_stops and not scanner.scans_stopping()
    assert not scanner._current_remote_dirs
    assert store._batch_depth == 0 and not store._batch_mode


def _lib(root: Path, names) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for i, n in enumerate(names):
        _wav(root / n, 300 + 40 * i)
    return root.resolve()


async def _stop_mid_extraction(store, st, roots: list[Path], queued: bool = True) -> None:
    """Start a scan of ``roots`` (through the queue, or ``_run_scan`` itself:
    the roots in this order); once every file but the blocked one is read,
    stop it and wait for its end."""
    if queued:
        await scanner.start_scan([str(r) for r in roots])
        task = scanner._scan_task
    else:
        task = asyncio.create_task(scanner._run_scan([str(r) for r in roots]))
    await _until(lambda: st["pools"] and any(p.started.is_set() for p in st["pools"])
                 and scanner._progress.running
                 and scanner._progress.processed >= scanner._progress.total - 1)
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    res = scanner.stop_scan()
    assert res["stopping"] == 1
    assert scanner._progress.to_dict()["stopping"] is True
    await asyncio.wait_for(task, 10)
    assert time.monotonic() - t0 < 5          # prompt: the blocked job is not waited for
    assert all(p.shut for p in st["pools"])   # (killed — the blocked "worker" too)


async def test_stop_mid_rescan_keeps_rows_prunes_nothing_and_the_next_scan_runs(env):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav", "b.wav", "gone.wav"])
    assert await scanner._run_scan([str(root)]) is True
    assert _names(store) == {"a.wav", "b.wav", "gone.wav"}
    (root / "gone.wav").unlink()                    # an orphan for the stale cleanup
    _lib(root, ["n1.wav", "n2.wav", "slow.wav"])
    st["block"] = {"slow.wav"}
    await _stop_mid_extraction(store, st, [root])
    # nothing pruned; what was read before the stop is committed
    assert _names(store) == {"a.wav", "b.wav", "gone.wav", "n1.wav", "n2.wav"}
    assert scanner._progress.stopped is True
    d = scanner._progress.to_dict()
    assert d["stopped"] is True and d["running"] is False and d["stopping"] is False
    _assert_idle(store)
    assert store.verify_indexes()["index_ok"]
    # the next scan runs normally: the orphan goes, the slow file is read
    st["block"] = set()
    await scanner.start_scan([str(root)])
    await asyncio.wait_for(scanner._scan_task, 20)
    assert _names(store) == {"a.wav", "b.wav", "n1.wav", "n2.wav", "slow.wav"}
    assert scanner._progress.stopped is False
    _assert_idle(store)


async def test_a_root_read_whole_before_the_stop_is_not_pruned_either(env):
    """The commit-level guard: root A was read to its end (its orphan
    queued for removal) before the stop came in root B — still nothing goes."""
    tmp, store, st = env
    ra = _lib(tmp / "A", ["a1.wav", "a_gone.wav"])
    rb = _lib(tmp / "B", ["b1.wav"])
    await scanner._run_scan([str(ra), str(rb)])
    assert _names(store) == {"a1.wav", "a_gone.wav", "b1.wav"}
    (ra / "a_gone.wav").unlink()
    _lib(rb, ["b_slow.wav"])
    st["block"] = {"b_slow.wav"}
    await _stop_mid_extraction(store, st, [ra, rb], queued=False)   # (A, then B)
    assert _names(store) == {"a1.wav", "a_gone.wav", "b1.wav"}
    _assert_idle(store)


async def test_stop_during_a_first_scan_keeps_what_was_written(env):
    """The progressive path (empty library): its batch section is closed."""
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav", "b.wav", "c.wav", "slow.wav"])
    st["block"] = {"slow.wav"}
    await _stop_mid_extraction(store, st, [root])
    assert _names(store) == {"a.wav", "b.wav", "c.wav"}
    _assert_idle(store)
    assert store.verify_indexes()["index_ok"]
    assert len(store.get_sorted_ids("title") if hasattr(store, "get_sorted_ids")
               else store._sorted_title) == 3


async def test_a_worker_that_outlives_its_kill_is_not_waited_for(env):
    """A worker stuck in a read on a hung mount survives SIGKILL: its job is
    abandoned at the stop, not waited for (90 s)."""
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav", "gone.wav"])
    await scanner._run_scan([str(root)])
    (root / "gone.wav").unlink()
    _lib(root, ["slow.wav"])
    st["block"], st["unkillable"] = {"slow.wav"}, True
    await _stop_mid_extraction(store, st, [root])
    assert _names(store) == {"a.wav", "gone.wav"}
    _assert_idle(store)


async def test_a_stopped_watcher_scan_queues_its_changed_paths_again(env):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav"])
    await scanner._run_scan([str(root)])
    _lib(root, ["n1.wav", "slow.wav"])
    st["block"] = {"slow.wav"}
    await scanner.start_scan([], scope={str(root): [str(root / "n1.wav"), str(root / "slow.wav")]})
    task = scanner._scan_task
    await _until(lambda: any(p.started.is_set() for p in st["pools"]))
    scanner.stop_scan()
    st["block"] = set()                         # (the scan run again reads it)
    await asyncio.wait_for(task, 15)            # (the same queue task runs the re-queued scope)
    assert _names(store) == {"a.wav", "n1.wav", "slow.wav"}
    _assert_idle(store)


async def test_stop_while_paused_resumes_and_ends(env):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav", "gone.wav"])
    await scanner._run_scan([str(root)])
    (root / "gone.wav").unlink()
    _lib(root, ["n1.wav", "slow.wav"])
    st["block"] = {"slow.wav"}
    scanner.pause_scan()
    await scanner.start_scan([str(root)])
    task = scanner._scan_task
    # (a paused scan idles at its runner's gate once the first round is in)
    await _until(lambda: scanner._progress.running and st["pools"])
    await asyncio.sleep(0.5)
    assert scanner.is_scan_paused() and not task.done()
    assert scanner._progress.to_dict()["paused"] is True
    scanner.stop_scan()
    assert not scanner.is_scan_paused()             # the pause flag is cleared
    await asyncio.wait_for(task, 10)
    names = _names(store)
    assert {"a.wav", "gone.wav"} <= names and "slow.wav" not in names   # nothing pruned
    _assert_idle(store)


async def test_stop_while_walking_changes_nothing(env, monkeypatch):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav", "gone.wav"])
    await scanner._run_scan([str(root)])
    (root / "gone.wav").unlink()
    _lib(root / "sub", ["new.wav"])
    reached, go = threading.Event(), threading.Event()
    real = scanner._note_folder_image

    def _slow(dirpath, *a, **k):
        if not reached.is_set():
            reached.set()
            go.wait(10)
        return real(dirpath, *a, **k)
    monkeypatch.setattr(scanner, "_note_folder_image", _slow)
    await scanner.start_scan([str(root)])
    task = scanner._scan_task
    await _until(reached.is_set)
    assert scanner.stop_scan()["stopping"] == 1
    go.set()
    await asyncio.wait_for(task, 10)
    assert _names(store) == {"a.wav", "gone.wav"}
    _assert_idle(store)


async def test_stop_drops_queued_full_scans_and_idle_stop_is_a_no_op(env):
    tmp, store, st = env
    assert scanner.stop_scan() == {"stopping": 0, "dropped": 0}
    assert scanner._progress.stopped is False
    r1 = _lib(tmp / "A", ["a.wav", "slow.wav"])
    r2 = _lib(tmp / "B", ["b.wav"])
    st["block"] = {"slow.wav"}
    await scanner.start_scan([str(r1)])
    await scanner.start_scan([str(r2)])             # queued behind it
    task = scanner._scan_task
    assert len(scanner._scan_queue) == 1
    await _until(lambda: any(p.started.is_set() for p in st["pools"]))
    assert scanner.stop_scan() == {"stopping": 1, "dropped": 1}
    await asyncio.wait_for(task, 10)
    assert "b.wav" not in _names(store)             # the queued scan never ran
    _assert_idle(store)


async def test_a_stop_during_duplicate_detection_ends_the_scan_and_the_pass_goes_on(env, monkeypatch):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav"])
    await scanner._run_scan([str(root)])
    _lib(root, ["b.wav"])
    go, ran = asyncio.Event(), []

    async def _slow_pass(**k):
        await go.wait()                          # (a full pass on a big library: minutes)
        ran.append(1)
    monkeypatch.setattr(scanner, "_regroup_duplicates_now", _slow_pass)
    monkeypatch.setattr(scanner, "_scene_autoapply_tasks", set())
    task = asyncio.create_task(scanner._run_scan([str(root)]))
    await _until(lambda: scanner._progress.current_file == "Detecting duplicates\u2026")
    scanner.stop_scan()
    await asyncio.wait_for(task, 2)
    assert _names(store) == {"a.wav", "b.wav"}       # (committed before the pass)
    _assert_idle(store)
    assert len(scanner._scene_autoapply_tasks) == 1 and not ran
    go.set()
    await _until(lambda: ran and not scanner._scene_autoapply_tasks)


async def test_stop_kills_real_workers_a_hung_file_holds(env, monkeypatch):
    """Real process pools (the forkserver on macOS): a worker hung on a file
    is killed by the stop (forksafe kill path) — no worker is left."""
    import _scan_crash
    tmp, store, st = env
    from test_scan_pool_recovery import _all_gone, _kill_workers
    real = _REAL_PROCESS_POOL
    workers: dict = {}

    def wrapped(n):
        pool = real(n)
        submit = pool.submit

        def via(fn, *args, **kw):
            swap = {scanner._extract_one: _scan_crash.extract,
                    scanner._extract_one_tracked: _scan_crash.extract_tracked}
            if fn is scanner._extract_batch:
                args = (*args, _scan_crash.extract)
            fut = submit(swap.get(fn, fn), *args, **kw)
            workers.update(getattr(pool, "_processes", None) or {})
            return fut
        pool.submit = via
        return pool
    monkeypatch.setattr(scanner, "_process_pool", wrapped)
    root = _lib(tmp / "lib", ["a.wav", "b.wav"])
    (root / "hang0.wav").write_bytes(b"x")
    try:
        task = asyncio.create_task(scanner._run_scan([str(root)]))
        await _until(lambda: scanner._progress.running and workers
                     and scanner._progress.processed >= scanner._progress.total - 1, 60)
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        scanner.stop_scan()
        await asyncio.wait_for(task, 15)
        assert time.monotonic() - t0 < 5
        assert _names(store) == {"a.wav", "b.wav"}
        assert await asyncio.to_thread(_all_gone, workers)
        _assert_idle(store)
    finally:
        _kill_workers(workers)


# ── A share (WebDAV test server) ────────────────────────────────────────────

def _mod(title: bytes) -> bytes:
    samples = b"square".ljust(22, b"\0") + struct.pack(">HBBHH", 512, 0, 64, 0, 512)
    samples += (b"\0" * 22 + struct.pack(">HBBHH", 0, 0, 0, 0, 1)) * 30
    pat = bytearray(1024)
    pat[0:4] = bytes([0x01, 0xAC, 0x10, 0])
    return (title[:20].ljust(20, b"\0") + samples + bytes([1, 127]) + bytes(128)
            + b"M.K." + bytes(pat) + bytes(([100] * 16 + [156] * 16) * 32))


@pytest.fixture
def share(env, monkeypatch):
    from soniqboom.core.filesource import register_source, remove_source
    from soniqboom.core.filesource_webdav import WebDAVFileSource
    tmp, store, st = env
    monkeypatch.setattr(scanner, "_process_pool",
                        lambda n: concurrent.futures.ThreadPoolExecutor(2))
    lib = tmp / "share"
    for rel in ("A/x1.mod", "A/x2.mod", "A/ghost.mod"):
        p = lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_mod(rel.encode()))
    old = time.time() - 7200
    for p in lib.rglob("*"):
        os.utime(p, (old, old))
    srv = DavServer(lib).start()
    root = srv.url
    src = WebDAVFileSource(root + "/")
    register_source(root, src)
    release = threading.Event()
    try:
        yield lib, root, src, store, release
    finally:
        release.set()
        remove_source(root)
        srv.stop()


def _share_names(store) -> set[str]:
    return {t["path"].rsplit("/", 1)[-1] for t in store._tracks.values()}


async def test_stop_mid_share_scan_keeps_rows_purges_no_ghost(share, monkeypatch):
    lib, root, src, store, release = share
    assert (await scanner.start_remote_scan("", root, src)).get("full_walk_ok")
    assert _share_names(store) == {"x1.mod", "x2.mod", "ghost.mod"}
    (lib / "A" / "ghost.mod").unlink()        # (its folder still lists files)
    for rel in ("C/n1.mod", "C/n2.mod", "C/slow.mod"):
        p = lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_mod(rel.encode()))
    entered = threading.Event()
    real_full, real_part = src.read_file, src.read_partial

    def _gate(path):
        if path.endswith("slow.mod"):
            entered.set()
            release.wait(30)                    # a download that doesn't end

    monkeypatch.setattr(src, "read_file", lambda p, **k: (_gate(p), real_full(p, **k))[1])
    monkeypatch.setattr(src, "read_partial",
                        lambda p, n, **k: (_gate(p), real_part(p, n, **k))[1])
    done = []
    real_x = scanner._extract_one_remote

    def _counted(*a, **k):
        r = real_x(*a, **k)
        done.append(a[1])
        return r
    monkeypatch.setattr(scanner, "_extract_one_remote", _counted)
    task = asyncio.create_task(scanner.start_remote_scan("", root, src))
    await _until(lambda: entered.is_set() and len(done) >= 2)
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    assert scanner.stop_scan()["stopping"] == 1
    plan = await asyncio.wait_for(task, 10)
    assert time.monotonic() - t0 < 3            # the hung download is not waited for
    assert plan.get("stopped") is True and plan.get("full_walk_ok") is False
    assert _share_names(store) == {"x1.mod", "x2.mod", "ghost.mod", "n1.mod", "n2.mod"}
    _assert_idle(store)
    release.set()
    plan = await scanner.start_remote_scan("", root, src)
    assert plan.get("full_walk_ok") and not plan.get("stopped")
    assert _share_names(store) == {"x1.mod", "x2.mod", "n1.mod", "n2.mod", "slow.mod"}
    _assert_idle(store)


async def test_stop_while_a_share_is_walked_changes_nothing(share, monkeypatch):
    lib, root, src, store, release = share
    await scanner.start_remote_scan("", root, src)
    (lib / "A" / "ghost.mod").unlink()        # (its folder still lists files)
    (lib / "A" / "new.mod").write_bytes(_mod(b"new"))
    reached = threading.Event()
    real_walk = src.walk_with_stat

    def _walk(top, **k):
        for i, item in enumerate(real_walk(top, **k)):
            if i == 1:
                reached.set()
                release.wait(10)
            yield item
    monkeypatch.setattr(src, "walk_with_stat", _walk)
    task = asyncio.create_task(scanner.start_remote_scan("", root, src))
    await _until(reached.is_set)
    assert scanner.stop_scan()["stopping"] == 1
    release.set()
    assert await asyncio.wait_for(task, 10) == {"stopped": True}
    assert _share_names(store) == {"x1.mod", "x2.mod", "ghost.mod"}
    _assert_idle(store)


# ── The route ───────────────────────────────────────────────────────────────

@pytest.fixture
def admin_client(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from soniqboom.api import admin
    from soniqboom.core import users
    ustore = users.UserStore(tmp_path)
    monkeypatch.setattr(users, "_instance", ustore)
    toks = {}
    for name, role in (("adm1", "admin"), ("ed1", "edit"), ("ro1", "readonly")):
        u = ustore.create(name, "Password123!x", role)
        toks[role] = ustore.issue_session(u.id)[0]
    sent: list = []

    async def _bc(msg):
        sent.append(msg)
    monkeypatch.setattr("soniqboom.api.library._broadcast", _bc)
    app = FastAPI()
    app.include_router(admin.router, prefix="/api")
    return TestClient(app), toks, sent


def test_stop_route_idle_is_409_and_non_admins_are_refused(admin_client, monkeypatch):
    client, toks, sent = admin_client
    monkeypatch.setattr(scanner, "_scan_stops", set())
    monkeypatch.setattr(scanner, "_scan_queue", [])
    client.cookies.set("sb_session", toks["admin"])
    r = client.post("/api/admin/scan/stop")
    assert r.status_code == 409 and sent == []
    for role in ("edit", "readonly"):
        client.cookies.set("sb_session", toks[role])
        assert client.post("/api/admin/scan/stop").status_code == 403
    client.cookies.clear()
    assert client.post("/api/admin/scan/stop").status_code == 401


def test_stop_route_stops_and_broadcasts(admin_client, monkeypatch):
    client, toks, sent = admin_client
    calls = []
    monkeypatch.setattr(scanner, "stop_scan",
                        lambda: calls.append(1) or {"stopping": 1, "dropped": 2})
    monkeypatch.setattr(scanner, "scans_stopping", lambda: False)
    client.cookies.set("sb_session", toks["admin"])
    r = client.post("/api/admin/scan/stop")
    assert r.status_code == 200, r.text
    assert r.json() == {"stopped": True, "ended": True, "stopping": 1, "dropped": 2}
    assert calls == [1] and sent and sent[0]["event"] == "scan_progress"


def test_stop_route_while_a_stop_is_still_ending_is_no_409(admin_client, monkeypatch):
    client, toks, sent = admin_client
    left = [True]
    monkeypatch.setattr(scanner, "stop_scan", lambda: {"stopping": 0, "dropped": 0})
    monkeypatch.setattr(scanner, "scans_stopping", lambda: left.pop() if left else False)
    client.cookies.set("sb_session", toks["admin"])
    r = client.post("/api/admin/scan/stop")
    assert r.status_code == 200 and r.json()["ended"] is True, r.text


# ── Stop × moved files (r1-fix-be #2) ───────────────────────────────────────
# A file renamed and read by a stopped scan: the stopped commit pairs it with
# its old row as a whole scan does (``track_moves``) — the rating and plays go
# over to the new row at once, the old row goes — so a play of the new row
# before the next scan can't cost the old rating.  Unpaired stale rows stay.

def _id_of(store, name):
    return next(t for t, r in store._tracks.items() if os.path.basename(r["path"]) == name)


def _slow(path: Path) -> None:
    with wave.open(str(path), "wb") as w:             # (another size than the others)
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(bytes(range(256)) * 25)


async def _rated(tmp, store, name="song.wav"):
    root = _lib(tmp / "lib", [name])
    assert await scanner._run_scan([str(root)]) is True
    old = _id_of(store, name)
    store.set_rating(old, 5, uid="")
    store.record_play(old, uid="u1")
    store.update_track_fields(old, {"added_at": 1_000_000})     # (indexed long ago)
    return root, old


async def test_a_file_renamed_and_read_by_a_stopped_scan_takes_its_user_data_at_once(env):
    tmp, store, st = env
    root, old = await _rated(tmp, store)
    os.rename(root / "song.wav", root / "renamed.wav")
    (root / "zz").mkdir()
    _slow(root / "zz" / "slow.wav")
    st["block"] = {"slow.wav"}
    await _stop_mid_extraction(store, st, [root])
    assert _names(store) == {"renamed.wav"}            # paired: the old row went
    new = _id_of(store, "renamed.wav")
    assert old not in store._tracks
    assert store.get_rating(new, uid="") == 5
    assert store.get_play_stats(new, uid="u1")["count"] == 1
    assert store._tracks[new].get("added_at") == 1_000_000     # (not new to the library)
    _assert_idle(store)
    assert store.verify_indexes()["index_ok"]
    # the user plays the renamed tune before the next scan: nothing is lost
    store.record_play(new, uid="u1")
    st["block"] = set()
    assert await scanner._run_scan([str(root)]) is True
    assert _names(store) == {"renamed.wav", "slow.wav"}
    assert store.get_rating(new, uid="") == 5
    assert store.get_play_stats(new, uid="u1")["count"] == 2


async def test_a_stopped_scan_pairs_a_move_in_a_root_it_read_whole_before_the_stop(env):
    tmp, store, st = env
    ra, old = await _rated(tmp, store, "a_song.wav")
    rb = (tmp / "B")
    rb.mkdir()
    _wav(rb / "b1.wav", 555)                          # (other bytes than a_song.wav)
    rb = rb.resolve()
    assert await scanner._run_scan([str(ra), str(rb)]) is True
    os.rename(ra / "a_song.wav", ra / "a_renamed.wav")
    _slow(rb / "b_slow.wav")
    st["block"] = {"b_slow.wav"}
    await _stop_mid_extraction(store, st, [ra, rb], queued=False)   # (A, then B)
    assert _names(store) == {"a_renamed.wav", "b1.wav"}
    assert store.get_rating(_id_of(store, "a_renamed.wav"), uid="") == 5
    _assert_idle(store)


async def test_a_stopped_scan_never_takes_a_copy_for_a_move(env):
    """The old file is still there (a copy was added, then a deleted file
    left an orphan): a copy is no move — the rated row stays, so does the
    orphan (unpaired: the next whole scan decides)."""
    tmp, store, st = env
    root, old = await _rated(tmp, store)
    _wav(root / "gone.wav", 777)                      # (other bytes than song.wav)
    assert await scanner._run_scan([str(root)]) is True
    import shutil
    shutil.copy2(root / "song.wav", root / "copy.wav")
    (root / "gone.wav").unlink()
    (root / "zz").mkdir()
    _slow(root / "zz" / "slow.wav")
    st["block"] = {"slow.wav"}
    await _stop_mid_extraction(store, st, [root])
    assert _names(store) == {"song.wav", "copy.wav", "gone.wav"}
    assert old in store._tracks and store.get_rating(old, uid="") == 5
    assert store.get_rating(_id_of(store, "copy.wav"), uid="") == 0
    _assert_idle(store)



async def test_a_stopped_scan_never_pairs_a_look_alike_for_an_unread_move(env):
    """An old row without a checksum (indexed before content keys), renamed
    into a folder the scan did not reach before the stop, while another tune
    of the same size and second was read: no pair on size and time alone —
    the rated row stays for the next whole scan, the other tune gets nothing."""
    from soniqboom.core import track_moves
    tmp, store, st = env
    root, old = await _rated(tmp, store)
    store.update_track_fields(old, {track_moves.CONTENT_KEY: None})
    m = os.stat(root / "song.wav").st_mtime
    (root / "zz").mkdir()
    os.rename(root / "song.wav", root / "zz" / "renamed.wav")      # (read last: blocked)
    _wav(root / "other.wav", 999)                                  # another tune, same size
    os.utime(root / "other.wav", (m, m))                           # (the same second)
    assert os.path.getsize(root / "other.wav") == os.path.getsize(root / "zz" / "renamed.wav")
    st["block"] = {"renamed.wav"}
    await _stop_mid_extraction(store, st, [root])
    assert old in store._tracks and store.get_rating(old, uid="") == 5
    assert store.get_rating(_id_of(store, "other.wav"), uid="") == 0
    _assert_idle(store)

# ── Stop × the background duplicate re-group (r1-fix-be #4) ────────────────

def _dup_runner_env(monkeypatch):
    """The real runner, a recording full pass that ran a moment ago (the
    background rate limit holds), every pending change an overflow."""
    from soniqboom.core import store as store_mod
    calls: list = []

    async def _full(*a, **k):
        calls.append(time.monotonic())
        return 0
    monkeypatch.setattr(scanner, "_ensure_dup_runner", _REAL_ENSURE_DUP_RUNNER)
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", _full)
    monkeypatch.setattr(scanner, "_dup_runner_task", None)
    monkeypatch.setattr(scanner, "_dup_full_now", False)
    monkeypatch.setattr(scanner, "_DUP_REGROUP_SETTLE_S", 0.05)
    monkeypatch.setattr(scanner, "_dup_full_last", time.monotonic())
    monkeypatch.setattr(store_mod, "_DUP_DIRTY_MAX", 1)
    return calls


async def test_a_stopped_scans_full_regroup_runs_at_once_past_the_rate_limit(env, monkeypatch):
    tmp, store, st = env
    root = _lib(tmp / "lib", ["a.wav"])
    assert await scanner._run_scan([str(root)]) is True
    calls = _dup_runner_env(monkeypatch)
    _lib(root, ["n1.wav", "n2.wav", "slow.wav"])
    st["block"] = {"slow.wav"}
    await _stop_mid_extraction(store, st, [root])
    assert {"n1.wav", "n2.wav"} <= _names(store)
    assert store._dup_dirty_overflow                     # (a big delta: a full pass)
    await _until(lambda: calls, limit=5)                 # (not 600 s later)
    assert not store._dup_dirty_overflow and scanner._dup_full_now is False
    t = scanner._dup_runner_task
    if t is not None:
        await asyncio.wait_for(t, 5)


async def test_other_background_full_regroups_keep_the_rate_limit(env, monkeypatch):
    tmp, store, st = env
    calls = _dup_runner_env(monkeypatch)
    store._dup_dirty_overflow = True                     # (e.g. a share poll's big delta)
    scanner._ensure_dup_runner()
    await asyncio.sleep(0.6)
    assert calls == []                                   # waits for the 10-minute limit
    scanner._regroup_after_stop()                        # a stopped scan's changes join
    await _until(lambda: calls, limit=5)
    t = scanner._dup_runner_task
    if t is not None:
        await asyncio.wait_for(t, 5)
