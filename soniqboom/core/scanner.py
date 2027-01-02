# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Async directory scanner — discovers audio files, extracts metadata, upserts to store.

Design
──────
Extract metadata in parallel using a **ProcessPoolExecutor** so each worker
gets its own GIL and cannot block the main event loop.  Results are written
to the in-memory store in small chunked batches with ``asyncio.sleep(0)``
yields between chunks, keeping the API and WebSocket fully responsive during
even large scans.

Waveforms are generated on-demand (lazy) when first requested via the
tracks API, not during scanning.

Non-blocking notes
──────────────────
• Metadata extraction runs in **separate processes** (ProcessPoolExecutor)
  — ZIP decompression and mutagen parsing never compete with the event loop.
• Store writes go through upsert_tracks_batch() in sub-batches of
  WRITE_CHUNK tracks, with asyncio.sleep(0) between each chunk.
• The processing loop yields to the event loop every YIELD_EVERY results.
• A local hash cache avoids re-computing deterministic dir/root hashes.
"""
from __future__ import annotations

import asyncio
import base64
import errno
import heapq
import itertools
import json
import logging
import math
import os
import re
import stat
import sys
import weakref
import subprocess
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import (
    BrokenExecutor, ProcessPoolExecutor, ThreadPoolExecutor,
)
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Awaitable, Callable, Iterable

from soniqboom.core.metadata import (
    SID_EXTS, SUPPORTED_EXTENSIONS, extract, is_supported_music_name, size_rate_format,
    title_from_filename,
)


def prepare_worker_forkserver() -> None:
    """macOS: start the multiprocessing forkserver the scan pools fork their
    workers from (``_process_pool``) — at start-up, before the server uses
    the network.  It preloads only the ``soniqboom`` package (version
    strings — no settings), so every worker imports the app itself and reads
    the settings file as it is now, as a spawned worker does, and
    ``soniqboom._forkserver_guard`` (a client that sends nothing no longer
    kills it); a non-empty preload also puts the app's ``sys_path`` and
    ``'soniqboom'`` on the forkserver's command line, which
    ``main._reap_orphaned_forkservers`` matches.  A later start in the same
    process (the bundled app's Stop/Start) finds the forkserver a stop kept
    (``shutdown_worker_pools``) still running — ``ensure_running`` then
    starts nothing — and should it have died, it is started again without a
    fork (``_spawnv_passfds_nofork``).  A no-op outside macOS."""
    if sys.platform != "darwin":
        return
    import multiprocessing
    from multiprocessing import forkserver
    _install_nofork_spawn()
    try:
        multiprocessing.set_forkserver_preload(["soniqboom", "soniqboom._forkserver_guard"])
        forkserver.ensure_running()
    except Exception:                                       # noqa: BLE001
        log.warning("could not start the worker forkserver now — it starts "
                    "with the first scan", exc_info=True)


def _spawnv_passfds_nofork(path, args, passfds):
    """``multiprocessing.util.spawnv_passfds`` without a fork (macOS): the
    stdlib's forks the server before it execs, and once the server has used
    the network Network.framework's fork handler can crash that child — so
    starting the worker forkserver (or the resource tracker) again after one
    died must not fork.  ``posix_spawn`` passes every inheritable
    descriptor, so every other one is swept to close-on-exec first and
    ``passfds`` are made inheritable for the call (all under
    ``forksafe.spawn_lock``) and back again after it."""
    from soniqboom.core import forksafe
    fds = sorted({int(fd) for fd in passfds})
    made: list[int] = []
    with _spawn_lock:
        forksafe._cloexec_locked()              # nothing else passes to the forkserver
        try:
            for fd in fds:
                if not os.get_inheritable(fd):
                    os.set_inheritable(fd, True)
                    made.append(fd)
            return os.posix_spawn(path, list(args), dict(os.environ))
        finally:
            for fd in made:
                try:
                    os.set_inheritable(fd, False)
                except OSError:
                    pass


from soniqboom.core.forksafe import spawn_lock as _spawn_lock   # shared with forksafe._cloexec_all


def _install_nofork_spawn() -> None:
    from multiprocessing import util
    if hasattr(os, "posix_spawn") and util.spawnv_passfds is not _spawnv_passfds_nofork:
        util.spawnv_passfds = _spawnv_passfds_nofork


def _worker_init() -> None:
    """In each scan worker as it starts: its own process group, so
    ``_kill_pool`` kills a decoder it started (uade123, openmpt123 …) with
    it; and no descriptor above stderr left inheritable — the forkserver's
    "alive" pipe and the pool's pipes would otherwise pass to every decoder
    the worker starts, and one that outlives a killed worker would keep the
    forkserver from ever exiting.  It also keeps the inner archives of
    nested zips it reads (``_NestedZips``) until it exits, and reads tracker
    durations with libopenmpt in-process (a decoder crash costs this worker
    — the scan's pool survives it — never the server)."""
    global _NESTED
    try:
        os.setpgid(0, 0)
    except OSError:
        pass
    from soniqboom.core import metadata as _metadata
    _metadata._LIBOPENMPT_IN_PROCESS = True
    try:
        from multiprocessing import util as _mp_util
        _NESTED = _NestedZips()
        # (a worker leaves through ``os._exit``: ``atexit`` would not run)
        _mp_util.Finalize(None, _NESTED.clear, exitpriority=10)
    except Exception:                                       # noqa: BLE001
        _NESTED = None
    try:
        fds = [int(n) for n in os.listdir("/dev/fd")]
    except (OSError, ValueError):
        fds = []
    for fd in fds:
        if fd > 2:
            try:
                os.set_inheritable(fd, False)
            except OSError:
                pass


# Seconds with no extraction finishing before the workers count as hung.
_EXTRACT_STUCK_S = 90
# Once a file hung its worker alone, the source is probed (``_source_answers``,
# ``_PROBE_S`` a try) again with growing pauses (from ``_STALL_PAUSE_S``) for up
# to ``_STALL_GRACE_S`` — a share waking up or reconnecting — before the root is
# given up; while it answers, only the hung file is.  Files in a row that fail
# with a source error before the source is probed.
_PROBE_S = 10
_STALL_PAUSE_S = 5.0
_STALL_GRACE_S = 180.0
_MAX_SOURCE_ERRORS = 20
# Files ahead in the queue looked at for one the probe hasn't read yet.
_PROBE_LOOKAHEAD = 32
# Members of one file on disk in a row that hung alone (nothing extracted in
# between) before the rest of the deepest archive they all lie in is skipped
# (``_common_archive``): they share the cause — a nested archive re-read for
# every member, a share that answers from its cache — and each would cost
# another 90 s.
_MAX_ARCHIVE_HANGS = 5


def _common_archive(paths) -> str:
    """The deepest archive all of ``paths`` (members of one file on disk) lie
    in: ``a.zip::b.zip::x``, ``a.zip::b.zip::y`` → ``a.zip::b.zip``;
    ``a.zip::b.zip::x``, ``a.zip::c.zip::y`` → ``a.zip``."""
    chains = [str(p).split("::")[:-1] for p in paths]
    common: list[str] = []
    for parts in zip(*chains):
        if any(x != parts[0] for x in parts):
            break
        common.append(parts[0])
    return "::".join(common)


def _in_archives(path, archives) -> "str | None":
    """The one of ``archives`` that ``path`` lies in (at any depth), or None."""
    s = str(path)
    for a in archives:
        if s.startswith(a + "::"):
            return a
    return None
_SOURCE_ERRNOS = frozenset(getattr(errno, n) for n in (
    "EIO", "ENXIO", "ETIMEDOUT", "ENOTCONN", "ESTALE", "EHOSTDOWN", "EHOSTUNREACH",
    "ENETDOWN", "ENETUNREACH", "ECONNRESET", "ECONNABORTED") if hasattr(errno, n))
_ERRNO_RE = re.compile(r"\[Errno (\d+)\]")


def _is_source_error(msg: str) -> bool:
    """An extraction error text (``_extract_one``) that says the SOURCE
    failed — the share, not the file: an I/O error, a timeout, a lost
    connection."""
    m = _ERRNO_RE.search(msg or "")
    return (m is not None and int(m.group(1)) in _SOURCE_ERRNOS) or (msg or "").startswith("TimeoutError")


def _read_uncached(path: str) -> None:
    """64 KB from the middle of ``path``, past the file system cache where
    the platform allows it (macOS: ``F_NOCACHE``; elsewhere the range is
    dropped from the page cache first) — a file not read before, so a share
    that stopped answering can't answer from what it cached.  Only a SOURCE
    error (``_SOURCE_ERRNOS``: I/O, a timeout, a lost connection …) is
    raised: any other answer — the file gone, a permission, not a regular
    file (opened without blocking: a FIFO would wait for a writer) — is an
    answer of the file system."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        if exc.errno in _SOURCE_ERRNOS:
            raise
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return
        os.set_blocking(fd, True)
        off = max(0, st.st_size // 2 - 32768) & ~0xFFF
        try:
            if sys.platform == "darwin":
                import fcntl
                fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
            elif hasattr(os, "posix_fadvise"):
                os.posix_fadvise(fd, off, 65536, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass                                # not supported here: a plain read
        os.pread(fd, 65536, off)
    except OSError as exc:
        if exc.errno in _SOURCE_ERRNOS:
            raise
    finally:
        os.close(fd)


def _source_answers(path, timeout: float = _PROBE_S, listing=None, fresh=None) -> bool:
    """Whether the file system holding ``path`` still answers: ``listing``'s
    first entry listed (when given — a folder that is gone doesn't answer),
    ``path``'s first 64 KB read and ``fresh``'s read past the cache
    (``_read_uncached``; each when given — an archive member's: its
    archive's; a file that is gone answers, it was deleted meanwhile),
    within ``timeout`` seconds together.  The reads run in a daemon thread —
    on a share that stopped answering they can block for good.  Any other
    error doesn't answer."""
    real = None if path is None else str(path).split("::", 1)[0]
    unread = None if fresh is None else str(fresh).split("::", 1)[0]
    done = threading.Event()
    ok: list[bool] = []

    def _read() -> None:
        try:
            if listing is not None:
                with os.scandir(listing) as it:
                    next(it, None)
            if real is not None:
                try:
                    with open(real, "rb") as fh:
                        fh.read(65536)
                except FileNotFoundError:
                    pass
            if unread is not None:
                _read_uncached(unread)
            ok.append(True)
        except OSError:
            ok.append(False)
        finally:
            done.set()
    threading.Thread(target=_read, daemon=True, name="scan-source-probe").start()
    return done.wait(timeout) and bool(ok) and ok[0]


# A scan pool being (or that was) killed → the daemon thread killing it
# (``_kill_pool_bg``).  A pool in here is never touched again: its manager
# thread may hold the lock ``submit`` and ``shutdown`` take for good — it
# joins the killed workers, and one stuck in an uninterruptible read on a
# hung share never exits.
_pool_killers: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_pool_killers_lock = threading.Lock()


def _kill_pool_bg(executor) -> threading.Thread:
    """``_kill_pool`` in a daemon thread, never the caller's (it may wait on
    the pool's lock for good; the thread never holds up the process's
    exit).  One per pool: a pool already being killed returns that
    thread."""
    with _pool_killers_lock:
        t = _pool_killers.get(executor)
        if t is None:
            t = threading.Thread(target=_kill_pool, args=(executor,), daemon=True,
                                 name="scan-pool-kill")
            _pool_killers[executor] = t
            t.start()
    return t


def _pool_stopped(executor) -> bool:
    """The pool was killed (``_kill_pool_bg``), broke or was shut down —
    read without its lock (``submit`` waits on it)."""
    return (executor in _pool_killers or bool(getattr(executor, "_broken", False))
            or bool(getattr(executor, "_shutdown_thread", False)))


def _release_pool(executor) -> None:
    """A scan pool whose work is done: shut down (its workers exit once
    idle) in a daemon thread — the caller is the event loop, and a pool a
    stop killed meanwhile may hold its lock for good.  A stopped pool is
    left alone.  A release thread that can't be started is logged, not
    raised (callers run this in their cleanup)."""
    if executor is None or _pool_stopped(executor):
        return
    try:
        threading.Thread(target=lambda: executor.shutdown(wait=False), daemon=True,
                         name="scan-pool-release").start()
    except RuntimeError:
        # ("can't start new thread": the pool is left as it is, not shut down)
        log.warning("A scan pool could not be released (no thread)", exc_info=True)


def _unread_file(requeue: deque, file_iter, avoid=()) -> Path | None:
    """A file a root's scan hasn't read yet, for the source probe
    (``_source_answers``' ``fresh``): the first of the next ones to extract
    — ``requeue``, then ``file_iter`` (what is taken from it goes back, in
    order, at the end of ``requeue``, which runs first; up to
    ``_PROBE_LOOKAHEAD`` looked at) — whose file isn't one of ``avoid``'s
    (an archive member's file: its archive), so what the probe reads of it
    can't come from a cache.  None when there is none."""
    skip = {str(p).split("::", 1)[0] for p in avoid if p is not None}
    for p in list(itertools.islice(requeue, _PROBE_LOOKAHEAD)):
        if str(p).split("::", 1)[0] not in skip:
            return p
    for _ in range(max(0, _PROBE_LOOKAHEAD - len(requeue))):
        p = next(file_iter, None)
        if p is None:
            break
        requeue.append(p)
        if str(p).split("::", 1)[0] not in skip:
            return p
    return None


async def _kill_pool_async(executor, timeout: float = 10.0) -> None:
    """``_kill_pool_bg``, waited for up to ``timeout`` so the pool is gone
    before what comes next (a probe of the source, a new pool) — the scan
    goes on either way.  A pool already being killed isn't waited for
    again: one wait per pool."""
    if executor is None or executor in _pool_killers:
        return
    t = _kill_pool_bg(executor)
    deadline = time.monotonic() + timeout
    step = 0.005
    while t.is_alive() and time.monotonic() < deadline:
        await asyncio.sleep(step)
        step = min(step * 2, 0.1)
    if t.is_alive():
        log.warning("a scan pool is still shutting down (a worker can't exit)")


def _pool_canary() -> bool:
    """A no-op job: a new pool that runs it can start workers at all."""
    return True


def _ours(pid) -> bool:
    """``pid`` is a live scan worker of ours (a forkserver child running the
    app) — checked by its command line, never by the pid alone (it may have
    been reused)."""
    from soniqboom.core import procinfo
    return isinstance(pid, int) and pid > 0 and procinfo.is_our_forkserver_child(pid)


def _kill_worker(proc) -> None:
    """Kill one worker — with its process group (``_worker_init``) when it
    is verifiably ours and leads it, and every process below it with the
    group each leads (``forksafe.kill_tree``), so what it started dies too."""
    import signal
    pid = getattr(proc, "pid", None)
    if sys.platform == "darwin":
        ours = _ours(pid)
    else:
        try:
            ours = bool(proc.is_alive())        # our child, not reaped: the pid is still its
        except Exception:                                   # noqa: BLE001
            ours = False
    if ours and isinstance(pid, int) and pid > 0 and hasattr(os, "killpg"):
        # With everything below it: a decoder a probe runs with a timeout
        # (``forksafe.run``: uade123 -g …) leads a session of its own, out
        # of the worker's group — killing the group alone left it (and its
        # uadecore) running, its timeout gone with the worker (GitHub #49).
        from soniqboom.core import forksafe
        try:
            leads = os.getpgid(pid) == pid
        except OSError:
            leads = False
        try:
            forksafe.kill_tree(pid, group=leads)
        except Exception:                                   # noqa: BLE001
            pass
    try:
        proc.kill()
    except Exception:                                       # noqa: BLE001
        pass
    if sys.platform == "darwin" and _ours(pid):
        # ``proc.kill`` does nothing once the pool thinks the worker is gone
        # (its forkserver died); the process may still run.
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _kill_pool(executor) -> None:
    """Kill a dead or hung pool's workers, then shut it down.  Killing first
    lets the pool's manager thread — which may be waiting for a worker to
    exit, holding the lock ``shutdown`` takes — go on; the process dict is
    read again after the shutdown (which refuses new submits), so a worker a
    racing submit had just started is killed too (``shutdown`` drops the
    pool's reference to the dict, not the dict).  It may still wait on that
    lock for good (a worker that can't exit): the server calls it through
    ``_kill_pool_bg``."""
    procs = getattr(executor, "_processes", None)
    done: set[int] = set()

    def _kill_all() -> None:
        for proc in list((procs or {}).values()):
            if id(proc) not in done:
                done.add(id(proc))
                _kill_worker(proc)
    _kill_all()
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:                                       # noqa: BLE001
        pass
    _kill_all()


# Every scan pool alive → the server run (``begin_run`` epoch) that made it,
# so a stop can end its run's pools (``shutdown_worker_pools``).
_live_pools: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_run_epoch = 0
# Set by a stop: no new scan pool (a scan still running would replace the
# pool the stop just killed while the server exits).  ``begin_run`` clears
# it.  ``_pools_lock`` makes "check the flag + register the pool" and "set
# the flag + list the pools" atomic, so no pool is made after a stop listed
# them.
_pools_closed = False
_pools_lock = threading.Lock()


def begin_run() -> int:
    """A server run starts (``main.startup``): a new run epoch; pools a
    previous run in this process left are killed; the scan state it left
    reset (the bundled app stops and starts the server in one process — the
    old event loop, and every scan task, pause event and queued scan bound
    to it, are gone); scans may make pools again; the worker forkserver made
    ready.  Returns the epoch: ``shutdown_worker_pools(epoch)`` acts on this
    run alone, even if a previous run's stop ends after this start.  The
    stale pools are killed in the background (``_kill_pool_bg``) — one whose
    worker can't exit would hold this start up for good."""
    global _run_epoch, _pools_closed
    with _pools_lock:
        _run_epoch += 1
        epoch = _run_epoch
        _pools_closed = False
        stale = [pool for pool, e in list(_live_pools.items()) if e < epoch]
    for pool in stale:
        _kill_pool_bg(pool)
    _reset_scan_state()
    prepare_worker_forkserver()
    return epoch


def shutdown_worker_pools(epoch: int | None = None, timeout: float = 2.5) -> bool:
    """At a stop: no new scan pools from now on, and every scan pool's
    workers killed — a stop during a scan otherwise leaves them running.  A
    scan still running ends its root (the files left count as not indexed).
    With ``epoch`` (``begin_run``), only that run's pools — and pools stay
    open if a newer run has started meanwhile.  The pools are killed in
    daemon threads (``_kill_pool_bg``), waited for up to ``timeout`` seconds
    together: False when one is still ending then (a worker that can't
    exit — the stop goes on without it).

    The forkserver is KEPT: it exits by itself with the process (its
    "alive" pipe closes once the server and every process it forked are
    gone — the pools killed here, the merger stopped before), and a start
    in the same process (the bundled app's Stop/Start/Restart) reuses it.
    Stopping it would make that start fork a new one from a server that
    has used the network, which can crash in Network.framework's fork
    handler — every pool of every later scan with it."""
    global _pools_closed
    with _pools_lock:
        if epoch is None or epoch == _run_epoch:
            _pools_closed = True
        pools = [pool for pool, e in list(_live_pools.items()) if epoch is None or e <= epoch]
    threads = [_kill_pool_bg(pool) for pool in pools]
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    left = sum(t.is_alive() for t in threads)
    if left:
        log.warning("%d scan pool(s) still shutting down (a worker can't exit)", left)
    return not left


def _process_pool(max_workers: int) -> ProcessPoolExecutor:
    """A process pool for scan work.  On macOS its workers fork from the
    multiprocessing forkserver (``prepare_worker_forkserver``) — a small
    single-threaded process that never used the network — not from the
    server: ``spawn`` forks the server before it execs, and once the server
    has used the network Network.framework's fork handler
    (``nw_settings_child_has_forked``) can crash every new worker, which made
    scans index nothing after a TOSEC / Redump download (crash reports:
    "crashed on child side of fork pre-exec").  Elsewhere the platform's
    default start method, as before.  Each worker runs ``_worker_init``.
    Raises ``RuntimeError`` once the server is stopping
    (``shutdown_worker_pools``)."""
    with _pools_lock:
        if _pools_closed:
            raise RuntimeError("the server is stopping — no new scan workers")
        pool = None
        if sys.platform == "darwin":
            import multiprocessing
            try:
                pool = ProcessPoolExecutor(max_workers=max_workers,
                                           mp_context=multiprocessing.get_context("forkserver"),
                                           initializer=_worker_init)
            except (ValueError, RuntimeError):
                pool = None
        if pool is None:
            pool = ProcessPoolExecutor(max_workers=max_workers, initializer=_worker_init)
        _live_pools[pool] = _run_epoch
    return pool


class _PoolGone(BrokenExecutor):
    """A ``_PoolRunner`` gave its work up (pools that kept dying, a stop):
    what a caller awaiting one of its jobs gets instead of a result."""


class _Group(list):
    """Suspects that run alone TOGETHER: the items of a job whose pool
    crashed.  One that runs through settles them all at once; one that
    kills its worker alone is halved — down to ``_GROUP_SPLIT`` items, which
    then run alone one by one — so a crash in a batch costs a few new pools
    and runs, not one run per file of every job in flight."""


_GROUP_SPLIT = 16


def _units_items(units) -> list:
    """The items of suspects (single items and ``_Group`` s), flattened."""
    out: list = []
    for u in units:
        if isinstance(u, _Group):
            out.extend(u)
        else:
            out.append(u)
    return out


class _PoolRunner:
    """Runs scan jobs in a process pool (``_process_pool``) that outlives its
    workers crashing or hanging — one machinery for every scan pool: the
    local and the remote extraction, the unchanged-file check, duplicate
    grouping.

    A job runs ``fn(*args)`` over one or more ITEMS (files, chunks of paths
    …; ``job`` turns the items into the call).  When the pool dies — its
    workers crashed (at start, or on an item that kills them) or hung — the
    items of its jobs become SUSPECTS (after a hang: those of the jobs a
    worker ran; the ones only queued behind them go back in line,
    ``requeue``).  Every new pool first runs a no-op canary
    (``_pool_canary``); once that works, each suspect runs ALONE in it, so
    one that kills or hangs its worker there is the culprit (``culprit``)
    and the others go on.  Failures that reach the runner from an
    already-replaced pool (one ``asyncio.wait`` round late) become suspects,
    never count against the new pool.  The items of a job that crashed
    run alone together first (``_Group``; halved while they keep killing
    their worker); after a hang they run alone one by one.  A pool a stop
    killed blames nothing.  Three pools in a row that die
    without settling a job (``settled``: a job done or failed, or its
    culprit found — never the canary alone) end the run, as does a pool
    that can't be made (a stop) or ``stalled``: everything left goes to
    ``lost`` — never silently, never an endless run of new pools, and no
    executor error escapes.  A pool that was killed is never touched again
    (``_pool_stopped``: its lock may be held for good).

    Subclasses supply the items and take the outcomes: ``take`` (the next
    job's items, None when there are none now), ``job`` (``alone``: the
    items run alone — the call may then play safe), ``done`` (a job
    that finished — re-raises its pool's failure; returns the items it left
    undone, which go back in line first), ``failed`` (a job that raised),
    ``culprit`` (an item that crashed — ``kind`` "crash" — or hung its
    worker alone), ``solo_hung`` (after a suspect hung alone and its pool
    was killed; may set ``stalled``), ``after_round``, ``lost`` (items
    given up: "stopping", "stalled", "died", or "late" — failures that
    arrived after the run ended), ``drain`` (what ``take`` would still
    have given) and ``hung_split`` (of a job in flight when the workers
    hung, the items that run again alone and those that go back in line —
    its job's progress slot, ``progress_slot``, tells which item it was on).  ``stuck_s``: seconds with no job finishing before the
    workers count as hung — ``_EXTRACT_STUCK_S`` by default, None for jobs
    that may run for minutes.  Without ``feed`` the run ends once ``take``
    has nothing left; with it, items may still arrive (``wake``) until
    ``close``.  ``stop`` (a scan's ``_ScanStop``): once requested, the run
    ends — its pool killed, no new one — and what is left goes to ``lost``
    as "stopped"."""

    name = "Extraction"
    noun = "file(s)"

    def __init__(self, size: int, executor=None, *, where: str = "",
                 stuck_s: "float | None | bool" = True, feed: bool = False,
                 stop: "_ScanStop | None" = None) -> None:
        self.stop = stop
        self.size = max(1, int(size))
        self.executor = executor
        self.where = where
        self._stuck_s = stuck_s
        self.loop = asyncio.get_running_loop()
        self.gen = 0                # the current pool's generation
        self.ok = False             # the current pool's canary (or a job) worked
        self.settled = False        # the current pool settled a job
        self.dead = False           # a new pool is needed before the next submit
        self.gone = False           # gave up: no more pools
        self.stalled = False        # end the run (a source that stopped answering)
        self.bad = 0                # pools in a row that died without settling a job
        self.solo = None            # the suspect (an item or a ``_Group``) running alone in this pool
        self._solo_items = None     # … the items list of its job
        self.active: dict = {}      # future → (items, or None for a canary; generation)
        self.cfs: dict = {}         # … its pool (concurrent) future
        self.suspects: deque = deque()
        self.requeue: deque = deque()
        self._live = 0              # jobs (not canaries) in flight in the current pool
        self.closed = not feed
        self._wake = asyncio.Event()
        self._last = time.monotonic()
        self._progress_path: "str | None" = None
        self._progress_n = 0

    # ── what a user supplies ────────────────────────────────────────────────
    def window(self) -> int:
        return 2 * self.size + 2

    async def take(self) -> "list | None":
        return [self.requeue.popleft()] if self.requeue else None

    def job(self, items: list, alone: bool = False) -> tuple:
        raise NotImplementedError

    async def done(self, items: list, fut) -> list:
        fut.result()
        return []

    async def failed(self, items: list, exc: BaseException) -> None:
        pass

    async def culprit(self, item, kind: str, exc: "BaseException | None") -> None:
        pass

    async def solo_hung(self, item) -> None:
        pass

    async def after_round(self) -> None:
        await asyncio.sleep(0)

    async def lost(self, items: list, why: str) -> None:
        pass

    def drain(self) -> list:
        return []

    def hung_split(self, items: list) -> "tuple[list, list] | None":
        """A job whose worker hung (``_stuck``, not running alone): its items
        that run again ALONE and those that go back in line — None when that
        can't be told (then every item runs alone)."""
        return None

    # ── job progress (``_extract_batch``'s ``progress``) ────────────────────
    def progress_slot(self) -> "tuple[str, int] | None":
        """A new slot in this run's progress file (made on first use) for a
        job to write its position to; None when no file can be made."""
        if self._progress_path is None:
            if self._progress_n < 0:
                return None                     # no file could be made: not tried again
            try:
                import tempfile
                fd, self._progress_path = tempfile.mkstemp(prefix="soniqboom-scan-",
                                                           suffix=".progress")
                os.close(fd)
            except OSError:
                self._progress_n = -1
                return None
        self._progress_n += 1
        return self._progress_path, self._progress_n - 1

    def progress_of(self, slot: "tuple[str, int]") -> "int | None":
        """What the job of ``slot`` wrote last: the 1-based position of the
        item it was on, 0 when it never started; None when unreadable."""
        try:
            with open(slot[0], "rb") as f:
                f.seek(4 * slot[1])
                raw = f.read(4)
        except OSError:
            return None
        return int.from_bytes(raw, "little") if len(raw) == 4 else 0

    def close_progress(self) -> None:
        path, self._progress_path = self._progress_path, None
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass

    # ── the machinery ───────────────────────────────────────────────────────
    def wake(self) -> None:
        self._wake.set()

    def close(self) -> None:
        self.closed = True
        self._wake.set()

    def live(self) -> int:
        return self._live

    def drop_suspects(self, pred) -> list:
        """Take the suspects (also out of ``_Group`` s) ``pred`` picks."""
        dropped: list = []
        kept: deque = deque()
        for u in self.suspects:
            if isinstance(u, _Group):
                rest = _Group(x for x in u if not pred(x))
                dropped.extend(x for x in u if pred(x))
                if len(rest) > 1:
                    kept.append(rest)
                elif rest:
                    kept.append(rest[0])
            elif pred(u):
                dropped.append(u)
            else:
                kept.append(u)
        self.suspects = kept
        return dropped

    def _suspect(self, items: list, front: bool = False) -> None:
        """The items of a job that crashed: a ``_Group`` (or the one item)."""
        unit = _Group(items) if len(items) > 1 else items[0]
        self.suspects.appendleft(unit) if front else self.suspects.append(unit)

    def stuck_s(self) -> "float | None":
        return _EXTRACT_STUCK_S if self._stuck_s is True else self._stuck_s

    def _stopped(self) -> bool:
        return self.stop is not None and self.stop.requested

    def _submit(self, fn, args, items) -> None:
        if _pool_stopped(self.executor):
            raise RuntimeError("the pool was stopped")
        cf = self.executor.submit(fn, *args)
        fut = asyncio.wrap_future(cf, loop=self.loop)
        self.cfs[fut] = cf
        self.active[fut] = (items, self.gen)
        if items is not None:
            self._live += 1

    def _canary(self) -> None:
        self._submit(_pool_canary, (), None)

    def _pop(self, fut):
        items, g = self.active.pop(fut)
        self.cfs.pop(fut, None)
        if items is not None and g == self.gen:
            self._live -= 1
        return items, g

    async def _replace(self) -> None:
        self.bad = 0 if self.settled else self.bad + 1
        await _kill_pool_async(self.executor)
        new = None
        if self.bad < 3 and not self.stalled and not self._stopped():
            try:
                new = _process_pool(self.size)
            except Exception as exc:                        # noqa: BLE001
                log.warning("No new %s pool%s: %s", self.name.lower(), self.where, exc)
        if new is None:
            self.gone = True
            left = _units_items(self.suspects) + list(self.requeue) + self.drain()
            self.suspects.clear()
            self.requeue.clear()
            await self.lost(left, "stopping" if _pools_closed
                            else "stopped" if self._stopped()
                            else "stalled" if self.stalled else "died")
            return
        log.warning("%s pool died%s — starting a new one", self.name, self.where)
        self.executor = new
        self.gen += 1
        self.ok = self.settled = self.dead = False
        self.solo = self._solo_items = None
        self._live = 0
        self._last = time.monotonic()
        try:
            self._canary()
        except (BrokenExecutor, RuntimeError, OSError):
            self.dead = True

    def _alone(self) -> None:
        """Run the next suspect alone (once the pool works and is idle)."""
        if not (self.suspects and self.ok and not self._live):
            return
        unit = self.suspects.popleft()
        items = list(unit) if isinstance(unit, _Group) else [unit]
        try:
            self._submit(*self.job(items, True), items)
        except BaseException:
            self.suspects.appendleft(unit)
            raise
        self.solo, self._solo_items = unit, items

    async def _fill(self) -> None:
        idle = not self.active
        items = None
        try:
            if self.suspects:
                self._alone()
            elif self.ok or self.gen == 0:
                while self._live < self.window():
                    items = None
                    items = await self.take()           # (its own errors are bugs: they rise)
                    if not items:
                        break
                    try:
                        self._submit(*self.job(items), items)
                    except (BrokenExecutor, RuntimeError, OSError):
                        self._suspect(items, front=True)
                        raise
                self._alone()                   # ``take`` may hand suspects over last
        except (BrokenExecutor, RuntimeError, OSError) as exc:
            # The pool can't take work: dead, or its forkserver gone.
            log.debug("%s pool refused work: %s", self.name, exc)
            self.dead = True
        if idle and self.active:
            self._last = time.monotonic()       # the hang clock runs from the first job

    async def _wait(self) -> "set | None":
        """Jobs that finished — an empty set when only new items arrived;
        None when none finished for ``stuck_s`` (the workers hang)."""
        stuck = self.stuck_s()
        if self.closed:
            # (a stop ends the wait too: workers stuck in a read on a hung
            #  mount may outlive their kill — their jobs are then abandoned)
            sf = self.stop.future if self.stop is not None else None
            waits = {*self.active, sf} if sf is not None else self.active.keys()
            done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED,
                                         timeout=stuck)
            if sf is not None:
                done.discard(sf)
                if sf.done():
                    return done
            return done or None
        timeout = None if stuck is None else max(0.0, self._last + stuck - time.monotonic())
        woken = asyncio.ensure_future(self._wake.wait())
        try:
            done, _ = await asyncio.wait({*self.active, woken},
                                         return_when=asyncio.FIRST_COMPLETED, timeout=timeout)
        finally:
            if not woken.done():
                woken.cancel()
        done.discard(woken)
        if woken.done() and not woken.cancelled():
            self._wake.clear()
            return done
        return done or None

    async def _stuck(self) -> None:
        """Nothing finished for ``stuck_s``: the workers hang.  A suspect
        running alone is the culprit; otherwise, of each job a worker ran,
        the item it was on runs again alone in a new pool and the rest goes
        back in line (``hung_split`` — every item alone when the job can't
        tell), and the jobs only queued behind them go back in line."""
        stuck = [(f, it, g) for f, (it, g) in self.active.items() if it is not None]
        cur = [it for _f, it, g in stuck if g == self.gen]
        solo_stuck = (self.ok and self.solo is not None
                      and len(cur) == 1 and cur[0] is self._solo_items)
        ran = [(it, g) for f, it, g in stuck if f in self.cfs and self.cfs[f].running()]
        if ran:
            queued = [it for f, it, g in stuck if not (f in self.cfs and self.cfs[f].running())]
        else:                                   # can't tell: every one is a suspect
            ran, queued = [(it, g) for _f, it, g in stuck], []
        for fut in list(self.active):
            fut.cancel()
        self.active.clear()
        self.cfs.clear()
        self._live = 0
        group_hung = solo_stuck and isinstance(self.solo, _Group)
        alone: list = []                        # items that run again alone
        for it, g in ran:
            if solo_stuck and g == self.gen and not group_hung:
                await self.culprit(it[0], "hang", None)
                self.settled = True
            elif group_hung:
                # (a group that hung alone: one by one — progress too)
                self.suspects.extendleft(reversed(it))
                alone.extend(it)
                self.settled = True
            else:
                # A job in flight when the workers hung: only the item it was
                # on runs alone (when the job tells — ``hung_split``); the
                # rest goes back in line, batched again.
                split = self.hung_split(it)
                lone, again = split if split is not None else (list(it), [])
                self.suspects.extend(lone)
                alone.extend(lone)
                self.requeue.extend(again)
        for it in queued:
            self.requeue.extend(it)
        self.dead = True
        if solo_stuck and not group_hung:
            await _kill_pool_async(self.executor)   # the hung worker goes before anything is probed
            await self.solo_hung(self.solo)
        else:
            n = sum(len(it) for it, _g in ran)
            log.error("%s timed out: %d %s ran — %d tried alone, one at a time: %s", self.name, n,
                      self.noun, len(alone), [str(x) for x in alone][:5])

    async def _settle(self, fut) -> None:
        items, g = self._pop(fut)
        was_solo = items is not None and items is self._solo_items and g == self.gen
        solo = self.solo
        if was_solo:
            self.solo = self._solo_items = None
        if fut.cancelled():                             # its pool was killed
            if items is not None:
                self._suspect(items)
            elif g == self.gen:
                self.dead = True                        # (a canary: the pool is gone)
            return
        if items is None:                               # a canary
            if fut.exception() is None:
                if g == self.gen:
                    self.ok = True
            elif g == self.gen:
                self.dead = True
            return
        try:
            left = await self.done(items, fut)
            if g == self.gen:
                self.ok = self.settled = True
            if left:
                self.requeue.extendleft(reversed(left))
        except BrokenExecutor as exc:
            if g != self.gen:
                self._suspect(items)                    # late news from a replaced pool
                return
            self.dead = True
            if _pools_closed or self.executor in _pool_killers:
                # A stop (or a start) killed the pool: nothing to blame.
                self._suspect(items, front=True)
            elif self.ok and was_solo and isinstance(solo, _Group):
                # A crashed batch, alone: the culprit is in one half — and,
                # down to ``_GROUP_SPLIT`` files, each runs alone (every
                # halving costs a new pool; a lone run, a round trip).
                if len(items) > _GROUP_SPLIT:
                    half = len(items) // 2
                    self._suspect(items[half:], front=True)
                    self._suspect(items[:half], front=True)
                else:
                    self.suspects.extendleft(reversed(items))
                self.settled = True
            elif self.ok and was_solo:
                # Alone in a pool that worked: it killed its worker.
                await self.culprit(items[0], "crash", exc)
                self.settled = True
            else:
                self._suspect(items)
        except Exception as exc:                        # noqa: BLE001
            await self.failed(items, exc)
            if g == self.gen:
                self.settled = True

    async def run(self) -> None:
        if self.stop is not None:
            self.stop.runners.add(self)
        try:
            await self._run()
        finally:
            if self.stop is not None:
                self.stop.runners.discard(self)
            self.close_progress()

    async def _run(self) -> None:
        self._last = time.monotonic()
        try:
            if self.executor is None or _pool_stopped(self.executor):
                # An earlier user gave its pool up (or a stop killed it): a
                # new one, never a submit to the old one.
                self.executor = None
                self.executor = _process_pool(self.size)
            self._canary()
        except (BrokenExecutor, RuntimeError, OSError):
            self.dead = True
        while True:
            if self._stopped() and self.gone and self.active:
                # Stopped: the jobs still in flight (their pool killed; a
                # worker stuck in an unkillable read may never answer) are
                # not waited for — what they hold is not read this time.
                left = [i for items, _g in self.active.values() if items for i in items]
                for fut in self.active:
                    fut.add_done_callback(_drop_result)
                self.active.clear()
                self.cfs.clear()
                self._live = 0
                if left:
                    await self.lost(left, "stopped")
            if self._stopped() and not self.gone:
                self.dead = True                        # (``_replace`` makes no new pool)
            if self.dead and not self.gone:
                await self._replace()
            if not self.gone and not self.dead:
                await self._fill()
            if not self.active:
                if self.dead and not self.gone:
                    continue                            # a new pool, then submit again
                if self.gone or self.closed:
                    break
                await self._wake.wait()                 # an async feed: wait for more
                self._wake.clear()
                self._last = time.monotonic()
                continue
            done = await self._wait()
            if done is None:
                await self._stuck()
                continue
            if done:
                self._last = time.monotonic()
            for fut in done:
                await self._settle(fut)
            await self.after_round()
        if self.suspects or self.requeue:
            # Failures that reached the runner after it gave up (late news
            # from a replaced pool): not done either — handed on, not lost.
            late = _units_items(self.suspects) + list(self.requeue)
            self.suspects.clear()
            self.requeue.clear()
            await self.lost(late, "stopped" if self._stopped() else "late")


from soniqboom.core import diskimage
from soniqboom.core import archive
from soniqboom.core.filesource import is_remote_path
from soniqboom.core.art_cache import store_full_art_batch, store_thumbs_batch
from soniqboom.core.data import (
    delete_track_ids,
    get_track_ids_for_scan_root,
    get_tracks_batch,
    path_hash,
    scan_all_tracks_meta,
    store_hash_lookups_batch,
    track_dicts as _track_dicts,
    upsert_scan_dir,
    upsert_tracks_batch,
)
from soniqboom.core.store import get_store
from soniqboom.models.track import Track, TrackMeta

log = logging.getLogger(__name__)

# ── Tuning knobs ──────────────────────────────────────────────────────────────
# Default to half the usable cores (rounded up, min 2, max 16) — a fixed 8
# over-subscribed 2-core Macs and under-utilised 10+-core M-series machines.
# "Usable" honours a container's CPU limit (GitHub #21); SONIQBOOM_SCAN_WORKERS
# sets the count outright.
def _default_scan_workers() -> int:
    from soniqboom.core import procinfo
    cores = procinfo.usable_cpus()
    return procinfo.env_count("SONIQBOOM_SCAN_WORKERS", max(2, min(16, (cores + 1) // 2)),
                              maximum=64)

SCAN_WORKERS   = _default_scan_workers()
WRITE_BATCH    = 500     # tracks buffered before a store flush
WRITE_CHUNK    = 25      # sub-batch size within a flush (yield between chunks)
INFLIGHT       = 200     # max futures in the asyncio.wait window (keeps wait() O(200) not O(n))
PROGRESS_EVERY = 100     # broadcast WS update every N files
_BATCH_MAX      = 64     # files per extraction job (``_extract_batch``)
_BATCH_TARGET_S = 0.25   # … about this much work, at the pace measured so far
_BATCH_BUDGET_S = 5.0    # a worker stops a batch after this long (the rest is sent again)


def _batch_key(path) -> str:
    """Files that may share an extraction batch have the same key: an
    archive member's archive, a plain file's folder."""
    s = str(path)
    return s.split("::", 1)[0] if "::" in s else os.path.dirname(s)

# Formats where ffmpeg can't directly decode the source file.
# Waveforms for these are computed from the conversion cache WAV instead
# (see tracks.py waveform endpoint).
_SKIP_WAVEFORM_EXTS = {
    ".sid", ".psid", ".rsid",
    ".mid", ".midi",
    ".mod", ".s3m", ".xm", ".it", ".mtm", ".med", ".oct",
    ".669", ".dbm", ".ahx", ".hvl", ".ult", ".stm", ".far",
    ".amf", ".gdm", ".imf", ".okt", ".sfx", ".wow", ".dsm",
}
from soniqboom.core.metadata import (OPENMPT_EXTRA_EXTS as _OPENMPT_EXTRA_EXTS,  # noqa: E402
                                     _TRACKER_ALT_EXTS, XMP_EXT_NAMES, PW_EXT_NAMES)
_SKIP_WAVEFORM_EXTS |= _OPENMPT_EXTRA_EXTS        # (the formats libopenmpt reads, where it does)
# (.ptm and the other names of OctaMED / ChipTracker modules; the modules
# xmprender plays; C64 Sidplayer songs; DefleMask modules; Sawteeth songs)
_SKIP_WAVEFORM_EXTS |= {*_TRACKER_ALT_EXTS, *XMP_EXT_NAMES, *PW_EXT_NAMES, ".mus", ".dmf", ".st"}


# ── Progress state ────────────────────────────────────────────────────────────

@dataclass
class ScanProgress:
    total:        int   = 0
    processed:    int   = 0
    errors:       int   = 0
    running:      bool  = False
    embedding:    bool  = False
    current_file: str   = ""
    started_at:   float = field(default_factory=time.time)
    # Last-scan summary — populated on completion of a remote scan so
    # the UI can show "skipped 16027, refreshed 0, deleted 1928"
    # instead of bare "Scan complete".  Each completion overwrites,
    # so this reflects the most recent scan.  Empty dict pre-first-
    # scan.
    last_plan:    dict = field(default_factory=dict)
    # Resolved absolute paths covered by the most-recent scan.  Unlike
    # ``current_dirs`` (cleared the instant a scan finishes), this SURVIVES
    # completion so the ``running:false`` broadcast tells the frontend which
    # folder(s) just finished — letting it refresh the open folder IN PLACE
    # instead of resetting the whole tree.  Set at scan start.
    last_dirs:    list = field(default_factory=list)
    # The last scan was ended by Settings › Stop (``stop_scan``) — what the
    # ``running: false`` frame says instead of "complete".  A scan with
    # progress starting clears it.
    stopped:      bool = False

    def pct(self) -> int:
        return min(100, int(self.processed / self.total * 100)) if self.total else 0

    def to_dict(self) -> dict:
        d = {
            "total":        self.total,
            "processed":    self.processed,
            "errors":       self.errors,
            "running":      self.running,
            "embedding":    self.embedding,
            "pct":          self.pct(),
            "current_file": self.current_file,
            "paused":       is_scan_paused(),
            "stopped":      self.stopped,
            # A stop was asked for and a scan it stops is still ending.
            "stopping":     any(s.requested for s in _scan_stops),
            "last_plan":    dict(self.last_plan),
            "last_dirs":    list(self.last_dirs),
            # Every running scan is one that sends no progress (the folder
            # watcher's, a freshness poll): pages show no badge for it.
            "silent":       bool(self.running and _scan_count > 0 and _loud_running == 0),
        }
        # Append queue info (combine local + remote active dirs)
        all_active = set(_current_scan_dirs) | _current_remote_dirs
        d["current_dirs"] = sorted(all_active) if all_active else []
        d["queued"] = [sorted(q_dirs) for q_dirs, *_ in _scan_queue]
        d["queue_depth"] = len(_scan_queue)
        return d


_progress  = ScanProgress()
_scan_count: int = 0            # number of active scans (local + remote)

# Scans that send no progress (``on_progress`` None — the folder watcher's
# rescans and fallback polls, remote freshness polls) and the pages: a "busy
# period" runs from the first scan to the moment none runs (``_scan_count``
# back to 0).  ``ScanProgress.silent`` is true while every running scan is
# such a one; when a busy period ends with one, ``_scan_ended`` asks for the
# ``running: false`` frame no callback sends — plain when a scan with progress
# ran in it (its own last frame said running: a silent one was still going),
# else ``silent`` when a silent scan changed the library or a page was told
# a scan was running (``note_scan_shown``, the connect snapshot).
_loud_running: int = 0          # running scans with a progress callback
_busy_loud = False              # … one ran in this busy period
_busy_changed = False           # a silent scan of this busy period changed the library
_busy_shown = False             # a page's connect snapshot said running in it
_busy_dirs: list = []           # the folders the silent scans of this busy period covered


def note_scan_shown() -> None:
    """A page was told a scan is running (the WebSocket's connect snapshot):
    the end of this busy period sends a ``running: false`` frame."""
    global _busy_shown
    if _scan_count > 0:
        _busy_shown = True


def _scan_began(cb, dirs) -> None:
    """Bookkeeping of a scan starting (with ``_scan_count += 1``)."""
    global _loud_running, _busy_loud
    if cb is not None:
        _loud_running += 1
        _busy_loud = True
    else:
        for d in dirs:
            if d not in _busy_dirs:
                _busy_dirs.append(d)


def _scan_ended(cb, changed: bool) -> "tuple[bool, list] | None":
    """Bookkeeping of a scan ending — called right after ``_scan_count`` was
    counted down, with no await in between.  The frame a scan with no
    callback must send (``(silent, folders)``: ``silent`` False = a plain
    completion), or None (more scans run, the scan's own callback sends it,
    or no page needs one).  The busy period's folders are taken here."""
    global _loud_running, _busy_loud, _busy_changed, _busy_shown
    if cb is not None:
        _loud_running = max(0, _loud_running - 1)
    elif changed:
        _busy_changed = True
    if _scan_count > 0:
        return None
    loud, chg, shown = _busy_loud, _busy_changed, _busy_shown
    _busy_loud = _busy_changed = _busy_shown = False
    dirs = list(_busy_dirs)
    _busy_dirs.clear()
    if cb is not None:
        # (its own frame ends the period: it names the silent scans' folders too)
        for d in dirs:
            if d not in _progress.last_dirs:
                _progress.last_dirs.append(d)
        return None
    if loud:
        return (False, dirs)
    return (True, dirs) if (chg or shown) else None


def _count_scan_down(cb, changed: bool) -> "tuple[bool, list] | None":
    """A local scan that counted itself running (``_run_scan_body``) ends:
    count it down, progress idle once no scan runs, then ``_scan_ended``
    (whose frame it returns)."""
    global _scan_count
    _scan_count = max(0, _scan_count - 1)
    if _scan_count == 0:
        _progress.running      = False
        _progress.embedding    = False
        _progress.current_file = ""
    return _scan_ended(cb, changed)


async def _send_scan_end(end: "tuple[bool, list] | None") -> None:
    """Send the frame ``_scan_ended`` asked for (never raises).  A scan that
    started meanwhile (the caller awaited in between) opened a new busy
    period: the end is folded into it — its own end sends the frame."""
    global _busy_loud, _busy_changed
    if end is None:
        return
    silent, dirs = end
    if _scan_count > 0:
        if silent:
            _busy_changed = True
        else:
            _busy_loud = True
        for d in dirs:
            if d not in _busy_dirs:
                _busy_dirs.append(d)
        return
    try:
        from soniqboom.api.library import _broadcast, broadcast_silent_scan_end
        if silent:
            await broadcast_silent_scan_end(dirs)
        else:
            await _broadcast({"event": "scan_progress", **_progress.to_dict()})
    except Exception:                                       # noqa: BLE001
        log.debug("scan end frame not sent", exc_info=True)


_scan_task: asyncio.Task | None = None

# Folder-art prefetch tasks detach from their parent scan (see comment
# in start_remote_scan).  asyncio holds only a WEAK ref to tasks created
# with create_task — without a strong ref here they could be garbage-
# collected mid-flight.  The done_callback discards on completion.
_art_prefetch_tasks: set[asyncio.Task] = set()


def _art_prefetch_done(task: asyncio.Task) -> None:
    """Log + discard finished folder-art prefetch tasks.

    Runs synchronously from the asyncio loop's done-callback dispatch
    (not a coroutine, no await).  Keep it cheap.

    Task name is set to ``scan.art_prefetch[{scan_root}]`` at create
    time so we can recover the scan_root for context in log lines
    without keeping a closure ref to it (which would chain into the
    task's locals and complicate cleanup).
    """
    _art_prefetch_tasks.discard(task)
    name = task.get_name()
    scan_root = "?"
    if name.startswith("scan.art_prefetch[") and name.endswith("]"):
        scan_root = name[len("scan.art_prefetch["):-1]
    if task.cancelled():
        log.info("Folder-art prefetch for %s cancelled", scan_root)
        return
    exc = task.exception()
    if exc is not None:
        log.warning("Folder-art prefetch for %s raised: %s", scan_root, exc)
        return
    try:
        stats = task.result() or {}
    except Exception as exc:  # pragma: no cover — already handled above
        log.warning(
            "Folder-art prefetch for %s result raise: %s", scan_root, exc,
        )
        return
    if stats.get("unique_dirs"):
        log.info(
            "Folder-art prefetch for %s: %d dirs (warmed=%d, cached=%d, "
            "no_art=%d, errors=%d)",
            scan_root,
            stats.get("unique_dirs", 0),
            stats.get("warmed", 0),
            stats.get("skipped_cached", 0),
            stats.get("no_art", 0),
            stats.get("errors", 0),
        )


# ── Pause / resume ──────────────────────────────────────────────────────────
#
# Scanner pause is a soft co-operative gate: workers check the event
# between files and ``await``-wait if it's cleared.  In-flight
# downloads / extractions complete normally; new ones don't start
# until resume.  Implemented as an asyncio.Event that defaults to
# *set* (= NOT paused, work proceeds).  ``pause_scan`` clears it,
# ``resume_scan`` sets it.
#
# Lazy event-loop binding: the Event needs to be attached to the
# running event loop at first use, not module-import time (which may
# happen before uvicorn creates its loop).  We construct on first
# access in ``_pause_event()``.
_pause_event: asyncio.Event | None = None


def _pause_event_or_init() -> asyncio.Event:
    """Return the module-level pause Event, creating it on first call."""
    global _pause_event
    if _pause_event is None:
        _pause_event = asyncio.Event()
        _pause_event.set()  # default: not paused
    return _pause_event


def pause_scan() -> bool:
    """Pause all active and future scans.  Idempotent — returns True
    if the call actually flipped the state (was running, now paused),
    False if it was already paused.
    """
    ev = _pause_event_or_init()
    was_running = ev.is_set()
    ev.clear()
    if was_running:
        log.info("Scan paused — workers will block between files")
    return was_running


def resume_scan() -> bool:
    """Resume all paused scans.  Idempotent — returns True if the
    call actually flipped the state, False if it was already running.
    """
    ev = _pause_event_or_init()
    was_paused = not ev.is_set()
    ev.set()
    if was_paused:
        log.info("Scan resumed — workers will pick up the next file")
    return was_paused


def is_scan_paused() -> bool:
    """True iff the scan is currently paused.  Cheap, lockless."""
    return _pause_event is not None and not _pause_event.is_set()


async def _await_resume() -> None:
    """Block this worker until the scan is un-paused.

    A no-op when the scan isn't paused.  Called at the top of each
    per-file step so a long scan can be quiesced quickly without
    cancelling in-flight downloads.
    """
    ev = _pause_event_or_init()
    if not ev.is_set():
        # The worker is about to yield to other tasks while it waits —
        # update the progress's current_file label so the UI shows the
        # paused state instead of the file we're about to start on.
        await ev.wait()


# ── Stop ────────────────────────────────────────────────────────────────────
#
# Settings › Stop (``POST /admin/scan/stop``).  Every running scan — a local
# one (``_run_scan``) and each share's (``start_remote_scan``) — registers a
# ``_ScanStop`` from its start to its end.  ``stop_scan`` asks them all to
# stop and drops the queued full scans.  A stop is co-operative, never a task
# cancel (a freshness poll runs its scan inside the poller's own task): the
# walk ends at its next folder; the extraction runners (``_PoolRunner`` with
# ``stop``) have their pools killed and give the rest up; a share's
# downloads in flight are no longer waited for.  What is already in the
# store stays, and so does what was read before the stop (it is committed);
# a stopped scan deletes NOTHING — no stale / ghost cleanup, no missing-folder
# marking — because its walk or its extraction is partial; but a local scan
# pairs the files it read under a new name with their old rows (the same
# bytes: ``track_moves.strong_key``), so their user data goes over at once
# and the old row goes.
# A scan starting after the stop has a new ``_ScanStop``: it runs normally.

class _ScanStop:
    """One running scan's stop request.  ``requested`` is a plain flag, also
    read from the walk threads; ``future`` is done once requested (a share's
    downloads race it); ``runners`` are the scan's extraction runners in
    flight (their pools are killed by the request, so a wait for a job ends
    at once)."""

    __slots__ = ("requested", "future", "runners")

    def __init__(self) -> None:
        self.requested = False
        self.future: "asyncio.Future | None" = None
        try:
            self.future = asyncio.get_running_loop().create_future()
        except RuntimeError:
            pass
        self.runners: set = set()

    def __bool__(self) -> bool:
        return self.requested

    def request(self) -> None:
        if self.requested:
            return
        self.requested = True
        if self.future is not None and not self.future.done():
            self.future.set_result(None)
        for r in list(self.runners):
            if r.executor is not None:
                _kill_pool_bg(r.executor)        # (forksafe: with what each worker started)
            r.wake()


class _WalkStopped(Exception):
    """A share's walk ended by a stop (the walk then counts as partial)."""


class _ScanStopped(BaseException):
    """A share's download was cut short by a stop.  A BaseException: the
    per-file ``except Exception`` handlers must not record it as the file's
    failure (a give-up would make it wait for hours)."""


_scan_stops: "set[_ScanStop]" = set()


def _drop_result(f) -> None:
    if not f.cancelled():
        f.exception()                           # (retrieved: nobody waits for it)


async def _unless_stopped(fut, stop: "_ScanStop | None"):
    """``fut`` (a share's download, in a thread) — or ``_ScanStopped`` once
    ``stop`` is requested, whichever comes first.  A download given up this
    way finishes in its thread; its result is dropped."""
    sf = stop.future if stop is not None else None
    if sf is None:
        return await fut
    fut = asyncio.ensure_future(fut)
    if not sf.done():
        try:
            await asyncio.wait((fut, sf), return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            fut.cancel()
            raise
    if fut.done():
        return fut.result()
    fut.add_done_callback(_drop_result)
    raise _ScanStopped()


def stop_scan() -> dict:
    """Stop every running scan (``_ScanStop``) and drop the queued full scans
    (a queued scoped scan — the folder watcher's changed paths — is kept:
    it runs, silently, once the stopped scan has ended).  A paused scan is
    resumed so it can end.  Returns ``{"stopping": n, "dropped": m}``; both 0
    when there was nothing to stop."""
    dropped = [q for q in _scan_queue if q[2] is None]
    if dropped:
        _scan_queue[:] = [q for q in _scan_queue if q[2] is not None]
    running = [s for s in _scan_stops if not s.requested]
    for s in running:
        s.request()
    if running or dropped:
        _progress.stopped = True
        resume_scan()
        log.info("Scan stop: %d running scan(s) stopping, %d queued scan(s) dropped",
                 len(running), len(dropped))
    return {"stopping": len(running), "dropped": len(dropped)}


def scans_stopping() -> bool:
    """A stopped scan is still ending."""
    return any(s.requested for s in _scan_stops)


def _end_pool(pool, stop: "_ScanStop | None") -> None:
    """A scan's pool at its end: killed after a stop (its workers may be in
    the middle of a file), else released (they exit once idle)."""
    if stop is not None and stop.requested and pool is not None:
        _kill_pool_bg(pool)
    else:
        _release_pool(pool)


def get_progress() -> ScanProgress:
    return _progress


# NOTE: ``is_scanning`` is defined once, later in this module
# (``is_scanning(path=None)`` — running OR queued).  A second, earlier
# ``def is_scanning() -> bool: return _progress.running`` used to live here but
# was DEAD CODE: module-scope re-definition meant the later one always won and
# this one was unreachable.  Removed so the name has a single, unambiguous
# meaning and the integrity sweep's scan-gate can't silently change behaviour.


# ── File discovery ─────────────────────────────────────────────────────────────

# OS-generated junk filenames that may carry an audio-looking extension but
# contain no real audio data.  AppleDouble sidecars (``._foo.m4a``) are the
# common one — macOS auto-creates them whenever it writes extended attributes
# to a non-Apple filesystem (FTP / SMB / exFAT).  Indexing them produces
# ghost tracks with random temp-file titles, so we skip them at discovery.
_JUNK_BASENAMES_LOWER = {
    ".ds_store", "thumbs.db", "desktop.ini", "icon\r",
}

def _is_junk_filename(name: str) -> bool:
    """True if ``name`` is an OS metadata sidecar that should never be indexed."""
    if not name:
        return True
    # macOS AppleDouble metadata sidecars (``._<original>``)
    if name.startswith("._"):
        return True
    if name.lower() in _JUNK_BASENAMES_LOWER:
        return True
    return False


def _basename_of(path_str: str) -> str:
    """Last path component, regardless of forward/back slash."""
    if "/" in path_str:
        return path_str.rsplit("/", 1)[-1]
    if "\\" in path_str:
        return path_str.rsplit("\\", 1)[-1]
    return path_str


def _member_basename(path_str: str) -> str:
    """A track's own file name.  For an archive member (``a.zip::b.mod``,
    ``a.zip::n.zip::b.mod``, ``a.zip::SUB\\b.mod``) that is the name after the
    LAST ``::`` and its last ``/`` or ``\\``, never ``a.zip::b.mod``."""
    if "::" in path_str:
        return path_str.rsplit("::", 1)[1].replace("\\", "/").rsplit("/", 1)[-1]
    return _basename_of(path_str)


def _member_stem(path_str: str) -> str:
    """The title fallback from :func:`_member_basename` (Amiga prefix
    naming understood — ``metadata.title_from_filename``)."""
    return title_from_filename(_member_basename(path_str))


# ── HVSC auto-detection ──────────────────────────────────────────────────────
# When a scan turns up SID files and the user hasn't configured an HVSC
# DOCUMENTS folder yet, look for one up the directory tree (DOCUMENTS sits at
# the HVSC root, a sibling of MUSICIANS/DEMOS/GAMES — so walking UP from where
# SID files live always passes through it).  Works for local and remote roots.

_SID_DETECT_EXTS = tuple(sorted(SID_EXTS))

# Scan roots we've already probed for an HVSC DOCUMENTS folder this process —
# so a root that has SID files but NO HVSC tree isn't re-probed (which, on a
# remote share, would mean dozens of slow stat() round-trips) on every scan.
# Cleared on process restart, and by the admin "Re-extract SID metadata" path
# (which calls reset_hvsc_probe_cache()), so a freshly-dropped DOCUMENTS folder
# is re-detected on the next scan without a restart.
_hvsc_probed_roots: set[str] = set()


def reset_hvsc_probe_cache() -> None:
    """Forget which scan roots were probed for HVSC, so the next scan re-detects
    (e.g. after the user dropped a DOCUMENTS folder onto an already-scanned root)."""
    _hvsc_probed_roots.clear()


def _hvsc_downloaded() -> bool:
    """The HVSC card is set to "Download from the internet": a scan looks for
    no DOCUMENTS folder (``hvsc.auto_configure`` would refuse it anyway)."""
    try:
        from soniqboom.core import online_hvsc
        return online_hvsc.online_docs_chosen()
    except Exception:                                   # noqa: BLE001
        return False


def _hvsc_online_only() -> bool:
    """The SID lookups use the online HVSC collection's documents (no HVSC
    folder of the user's own): a folder of their own found by a scan still
    takes over."""
    try:
        from soniqboom.core import online_hvsc
        return online_hvsc.fallback_active()
    except Exception:                                   # noqa: BLE001
        return False


def _detect_hvsc_docs_local(sid_dirs: set[str]) -> str | None:
    """Walk up from each SID directory looking for ``DOCUMENTS/Songlengths*``.
    Returns the DOCUMENTS path (str) or None.  ``seen`` dedupes the shared
    ancestor chains so we probe each directory at most once."""
    from soniqboom.core.hvsc import SONGLENGTHS_NAMES, DOCS_DIR_NAME
    seen: set[str] = set()
    for d in sorted(sid_dirs, key=len):           # shallowest first → fewer hops
        p = Path(d)
        for _ in range(16):
            sp = str(p)
            if sp in seen:
                break
            seen.add(sp)
            docs = p / DOCS_DIR_NAME
            for nm in SONGLENGTHS_NAMES:
                try:
                    if (docs / nm).is_file():
                        return str(docs)
                except OSError:
                    pass
            if p.parent == p:
                break
            p = p.parent
    return None


def _remote_file_exists(source, path: str) -> bool:
    try:
        st = source.stat(path)
        return not getattr(st, "is_dir", False)
    except Exception:
        return False


def _detect_hvsc_docs_remote(source, scan_root: str, sid_rel_dirs: set[str]) -> str | None:
    """Remote analogue of :func:`_detect_hvsc_docs_local`, walking up the
    root-relative tree with ``source.stat`` probes.  Returns a
    ``scan_root:/DOCUMENTS`` path (same addressing as track paths) or None."""
    from soniqboom.core.hvsc import SONGLENGTHS_NAMES, DOCS_DIR_NAME
    seen: set[str] = set()
    # All HVSC SIDs share one root, so a handful of representative chains is
    # plenty — cap the network probing.
    for d in sorted(sid_rel_dirs, key=len)[:8]:
        p = d or "/"
        for _ in range(16):
            if p in seen:
                break
            seen.add(p)
            docs_rel = str(PurePosixPath(p) / DOCS_DIR_NAME)
            for nm in SONGLENGTHS_NAMES:
                if _remote_file_exists(source, str(PurePosixPath(docs_rel) / nm)):
                    return f"{scan_root}:{docs_rel}"
            parent = str(PurePosixPath(p).parent)
            if parent == p:
                break
            p = parent
    return None


async def _apply_hvsc_autoconfig(docs_path: str) -> bool:
    """Auto-configure HVSC from a detected DOCUMENTS path (no-op if a path is
    already set) and tell connected clients so the admin UI updates live.
    Returns whether it configured HVSC just now."""
    from soniqboom.core.hvsc import auto_configure
    loop = asyncio.get_event_loop()
    applied = await loop.run_in_executor(None, auto_configure, docs_path)
    if applied:
        log.info("HVSC auto-configured from scan → %s", docs_path)
        try:
            from soniqboom.api.library import _broadcast
            await _broadcast({"event": "hvsc_configured", "docs_path": docs_path})
        except Exception:
            pass
    return bool(applied)


def _scope_walk(paths, onerror, root: str):
    """``os.walk``-shaped iteration over a SCOPED scan's changed paths, with
    the full walk's semantics: a directory is walked recursively (symlinked
    directories are not followed), an existing file — or a symlink to one —
    yields just itself, a path that no longer exists yields nothing (its
    tracks are pruned by the scoped stale cleanup).

    "Exists" is checked with the EXACT on-disk spelling of every component
    below ``root``: on a case-insensitive filesystem a case-only rename
    (``song.mp3`` → ``Song.mp3``) reports both names and both would stat
    fine, so the old spelling would be indexed alongside the new one.  A path
    whose component is a symlinked directory is outside what the full walk
    indexes and counts as gone.  Any error other than "not found" goes to
    ``onerror`` (→ the root is not pruned) instead of reading as a deletion."""
    import os
    import stat as _stat
    listings: dict[str, "set[str] | None"] = {}
    root = root.rstrip(os.sep) or os.sep

    def _names(d: str) -> "set[str] | None":
        if d not in listings:
            try:
                listings[d] = set(os.listdir(d))
            except (FileNotFoundError, NotADirectoryError):
                listings[d] = None
        return listings[d]

    for sp in sorted(paths):
        try:
            rel = sp[len(root):].strip(os.sep)
            if not rel or not sp.startswith(root):
                continue
            cur, gone = root, False
            comps = rel.split(os.sep)
            for i, comp in enumerate(comps):
                names = _names(cur)
                if names is None or comp not in names:
                    gone = True
                    break
                cur = os.path.join(cur, comp)
                if i < len(comps) - 1 and os.path.islink(cur):
                    gone = True
                    break
            if gone:
                continue
            try:
                st = os.lstat(sp)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if _stat.S_ISLNK(st.st_mode):
                try:
                    if _stat.S_ISREG(os.stat(sp).st_mode):
                        yield os.path.dirname(sp), [], [os.path.basename(sp)]
                except (FileNotFoundError, NotADirectoryError):
                    pass                        # dangling link: gone
                continue
            if _stat.S_ISDIR(st.st_mode):
                yield from os.walk(sp, onerror=onerror)
            elif _stat.S_ISREG(st.st_mode):
                yield os.path.dirname(sp), [], [os.path.basename(sp)]
        except OSError as exc:
            onerror(exc)


def _is_gone(path: str) -> bool:
    """The path no longer exists (not found / a dangling link / a parent that
    became a file) — any OTHER stat error (EACCES on a folder without search
    permission, EIO, ESTALE) means "can't tell", never "deleted"."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _archive_has_members(store, archive_path: str) -> bool:
    """Does the store hold tracks inside ``archive_path`` (``archive::…``)?
    Via the per-folder index — the archive's own folder only."""
    return archive_path in _archives_with_members(store, [archive_path])


def _archives_with_members(store, archive_paths) -> "set[str]":
    """The top-level archives among ``archive_paths`` the store holds tracks
    inside (``archive::…``) — one pass over each archive folder's index, not
    one per archive (a folder of many damaged archives stays linear)."""
    from soniqboom.core.data import path_hash as _ph
    by_dir: dict[str, set[str]] = {}
    for a in archive_paths:
        by_dir.setdefault(os.path.dirname(a), set()).add(a)
    out: set[str] = set()
    for d, wanted in by_dir.items():
        found: set[str] = set()
        for tid in store._tag_dir_hash.get(_ph(d), ()):
            t = store._tracks.get(tid)
            path = (t.get("path") or "") if t is not None else ""
            if "::" in path:
                outer = path.split("::", 1)[0]
                if outer in wanted:
                    found.add(outer)
                    if len(found) == len(wanted):
                        break                   # every archive of this folder has members
        out |= found
    return out


def _in_failed_archive(path: str, failed: "set[str]") -> bool:
    """Is ``path`` (``a.zip::m`` / ``a.zip::n.zip::m``) inside an archive — or a
    nested archive — that couldn't be read this time?  An unreadable NESTED zip
    protects only its own members, not the outer zip's."""
    if not failed or "::" not in path:
        return False
    parts = path.split("::")
    return any("::".join(parts[:k]) in failed for k in range(1, len(parts)))


def _note_folder_image(dirpath: str, filenames, priority: "list[str]", *,
                       complete: bool, gen: int) -> None:
    """Record the cover image of a walked local folder
    (``core/folder_art_index``) from the file names the walk already has —
    no extra listing.  ``complete`` False (a watcher scan lists only what
    changed): only an image seen is recorded, never "none".  One ``stat``
    for a folder that holds an image (its ``mtime`` is part of the cover
    stamp, ``api/art._known_source_mtime``)."""
    from soniqboom.core import folder_art_index as fai
    from soniqboom.core.data import path_hash as _ph
    if not priority:
        return
    name = fai.pick(filenames, priority)
    if name is None and not complete:
        return
    mtime = None
    if name is not None:
        try:
            mtime = os.stat(os.path.join(dirpath, name)).st_mtime
        except OSError:
            return                                  # listed but not readable: unknown
    fai.record(fai.key_for_local_dir(dirpath), name, mtime=mtime,
               dir_hash=_ph(dirpath), gen=gen)


def _find_audio_files(directories: list[str], scan_zips: bool = True,
                      scope: "dict[str, frozenset[str]] | None" = None,
                      known_archives: "dict[str, tuple[float | None, list[str]]] | None" = None,
                      failed_archives: "set[str] | None" = None,
                      prune: "frozenset[str] | None" = None,
                      stop: "_ScanStop | None" = None,
                      ) -> dict[str, list[Path]]:
    """Discover the audio files of each root.  With ``scope`` (root → changed
    paths, from the folder watcher) a root lists only the files under those
    paths, still attributed to the root.

    ``known_archives`` (archive path → (mtime its indexed members carry, their
    virtual paths)): an archive whose mtime is unchanged is listed from that,
    without being opened — an automatic rescan otherwise re-read every nested
    zip in full just to name its members.  Manual scans pass None.

    ``failed_archives`` (optional, filled in): archives that exist but could
    not be read (corrupt, encrypted, permission) — their already-indexed
    members must not be pruned as deleted.

    ``prune`` (the owning local roots: registered, not being removed —
    ``_owning_roots``): nested roots — a file belongs to the innermost
    registered root holding it, so a root's walk skips the folders inside it
    that are roots of their own (their scan lists them), and a scoped path
    inside one.

    ``stop`` (the scan's ``_ScanStop``): once requested the walk ends at the
    next folder; the root being walked counts as one with a read error (its
    listing is partial)."""
    import io
    import os
    import zipfile

    def _is_audio(name: str) -> bool:
        # Extension-supported OR a uade Amiga prefix-form name (mdat.song);
        # companion sample halves are excluded inside the helper.
        return is_supported_music_name(name)

    result: dict[str, list[Path]] = {}
    # The folder cover names, read once for the whole walk (``_note_folder_image``).
    from soniqboom.core import folder_art_index as _fai
    try:
        _folder_names = _fai.folder_image_names()
    except Exception:                               # noqa: BLE001
        _folder_names = []
    _folder_gen = _fai.generation()
    # Roots for which os.walk hit a read error (permission denied, a
    # disconnected network mount, an I/O fault).  os.walk swallows these
    # silently and yields a PARTIAL (or empty) file list that is indistinguishable
    # from "these files were deleted" — so stale-cleanup must NOT prune from such
    # an enumeration (it would delete tracks whose files are merely unreadable).
    walk_errors: set[str] = set()
    for d in directories:
        if stop is not None and stop.requested:
            break
        p = Path(d).expanduser().resolve()
        if not p.is_dir():
            log.warning("Scan dir not found, skipping: %s", p)
            continue

        files: list[Path] = []
        skipped_junk = 0

        _root_key = str(p)
        def _on_walk_error(err, _root=_root_key):
            walk_errors.add(_root)
            log.warning("Scan walk error under %s: %s — file listing is "
                        "incomplete, stale-cleanup will not prune this root", _root, err)

        # Single-pass walk — much faster than N separate rglob calls
        _scoped = scope.get(str(p)) if scope else None
        _walk = (_scope_walk(_scoped, _on_walk_error, str(p)) if _scoped is not None
                 else os.walk(p, onerror=_on_walk_error))
        _inner = frozenset(_roots_pruned_below(_root_key, prune))
        for dirpath, _dirs, filenames in _walk:
            if stop is not None and stop.requested:
                walk_errors.add(_root_key)          # (partial: never pruned from)
                break
            if _inner:
                if any(dirpath == q or dirpath.startswith(q + os.sep) for q in _inner):
                    _dirs[:] = []                   # (a root of its own: its scan lists it)
                    continue
                _dirs[:] = [x for x in _dirs if os.path.join(dirpath, x) not in _inner]
            try:
                _note_folder_image(dirpath, filenames, _folder_names,
                                   complete=_scoped is None, gen=_folder_gen)
            except Exception:                       # noqa: BLE001 — never fails a walk
                log.debug("folder image not recorded for %s", dirpath, exc_info=True)
            for fn in filenames:
                if _is_junk_filename(fn):
                    skipped_junk += 1
                    continue
                full = os.path.join(dirpath, fn)
                lower = fn.lower()
                is_container = scan_zips and (lower.endswith((".zip", ".lha", ".lzh"))
                                              or diskimage.is_disk_image(lower))

                if is_container and known_archives is not None and full in known_archives:
                    k_mtime, k_members = known_archives[full]
                    try:
                        unchanged = (k_mtime is not None
                                     and abs(os.stat(full).st_mtime - k_mtime) < 1.0)
                    except OSError:
                        unchanged = False
                    if unchanged:
                        files.extend(Path(m) for m in k_members)
                        continue

                if scan_zips and lower.endswith(".zip"):
                    # Scan inside ZIP files.  Tried BEFORE the audio-name test:
                    # ``ST.zip`` / ``MA.zip`` match Amiga prefix tokens but are
                    # archives; a name that isn't a readable zip falls through.
                    _before = len(files)
                    try:
                        with zipfile.ZipFile(full, 'r') as zf:
                            def _head_of(real, _zf=zf):
                                with _zf.open(real) as _fh:
                                    return _fh.read(archive.HEAD_BYTES)
                            _shown: set = set()
                            _plain: list = []
                            for member in zf.namelist():
                                member_basename = _basename_of(member)
                                if _is_junk_filename(member_basename):
                                    skipped_junk += 1
                                    continue
                                if member.lower().endswith(".zip"):
                                    # Nested ZIP (e.g. modarchive: outer.zip → track.it.zip → track.it)
                                    try:
                                        inner_data = zf.read(member)
                                    except Exception as exc:    # bad CRC, zlib, encrypted
                                        log.warning("Cannot read nested ZIP %s::%s: %s",
                                                    full, member, exc)
                                        if failed_archives is not None:
                                            failed_archives.add(str(Path(f"{full}::{member}")))
                                        continue
                                    try:
                                        with zipfile.ZipFile(io.BytesIO(inner_data), 'r') as inner_zf:
                                            def _inner_head(real, _zf=inner_zf):
                                                with _zf.open(real) as _fh:
                                                    return _fh.read(archive.HEAD_BYTES)
                                            for inner_name in inner_zf.namelist():
                                                if _is_junk_filename(_basename_of(inner_name)):
                                                    skipped_junk += 1
                                                    continue
                                                if _is_audio(inner_name):
                                                    shown = archive.content_name(inner_name, _inner_head)
                                                    if archive.rejected_by_bytes(inner_name, shown, _inner_head):
                                                        continue
                                                    files.append(Path(f"{full}::{member}::{shown}"))
                                                else:           # mod.Astra_1 → mod.Astra_1.mod
                                                    shown = archive.owned_prefix_name(
                                                        inner_name, _inner_head,
                                                        inner_zf.getinfo(inner_name).file_size,
                                                        taken=inner_zf.NameToInfo)
                                                    if shown is not None:
                                                        files.append(Path(f"{full}::{member}::{shown}"))
                                        continue
                                    except zipfile.BadZipFile:
                                        pass            # not a zip: maybe a module named *.zip
                                    except Exception as exc:    # corrupt / encrypted member
                                        log.warning("Cannot read nested ZIP %s::%s: %s",
                                                    full, member, exc)
                                        if failed_archives is not None:
                                            failed_archives.add(str(Path(f"{full}::{member}")))
                                        continue
                                if _is_audio(member):
                                    # Direct audio file in ZIP (a name that
                                    # reads two ways — ``mod.Opus`` — as its
                                    # bytes say: ``archive.content_name``)
                                    shown = archive.content_name(member, _head_of)
                                    if archive.rejected_by_bytes(member, shown, _head_of):
                                        continue        # (bytes no reading plays)
                                    files.append(Path(f"{full}::{shown}"))
                                    _shown.add(shown)
                                elif archive.sniffable(member):
                                    _plain.append(member)
                                else:
                                    # Named by a prefix only the archive map reads
                                    # (``mod.Astra_1`` → ``mod.Astra_1.mod``) — when
                                    # its bytes hold such a module.
                                    shown = archive.owned_prefix_name(
                                        member, _head_of, zf.getinfo(member).file_size,
                                        taken=zf.NameToInfo)
                                    if shown is not None:
                                        files.append(Path(f"{full}::{shown}"))
                                        _shown.add(shown)
                            # Members only their bytes name (``Antom`` → ``Antom.ftm``),
                            # as the archive layer reads them back.
                            for _disp in archive.sniffed_members(
                                    _plain, _head_of, taken=_shown | set(zf.namelist())):
                                files.append(Path(f"{full}::{_disp}"))
                        continue
                    except zipfile.BadZipFile as exc:
                        del files[_before:]
                        # truncated / damaged: keep what was indexed from it
                        # (only ``full::…`` members are protected — a real
                        # module named like this still indexes below)
                        if failed_archives is not None and not _is_gone(full):
                            failed_archives.add(full)
                        if not _is_audio(fn):
                            log.warning("Cannot read ZIP %s: %s", full, exc)
                            continue
                    except Exception as exc:                # unreadable / corrupt: keep members
                        del files[_before:]
                        log.warning("Cannot read ZIP %s: %s", full, exc)
                        if failed_archives is not None and not _is_gone(full):
                            failed_archives.add(full)       # (vanished / dangling: a deletion)
                        continue

                elif scan_zips and diskimage.is_disk_image(lower):
                    # Crack open vintage disk images (C64 .d64/.d71/.d81,
                    # Amiga .adf) and surface embedded SID / tracker tunes as
                    # ``::``-members — exactly like ZIP entries.  Tried before
                    # the audio-name test (``MA.adf`` matches a prefix token).
                    try:
                        _members = list(diskimage.list_members(full, strict=True))
                    except Exception as exc:
                        if failed_archives is not None and not _is_gone(full):
                            failed_archives.add(full)        # keep its indexed members
                        if isinstance(exc, OSError) or not _is_audio(fn):
                            # (a game disk without a filesystem is routine: once
                            # discovery is done the scan warns only for one that
                            # holds indexed tracks)
                            (log.debug if isinstance(exc, diskimage.NotListable)
                             else log.warning)("Cannot read disk image %s: %s", full, exc)
                            continue
                        _members = []                        # not an image: maybe a module
                    if _members or not _is_audio(fn):
                        files.extend(Path(f"{full}::{m}") for m in _members)
                        continue

                elif scan_zips and lower.endswith((".lha", ".lzh")):
                    # Amiga LHA/LZH archives — surface the modules inside
                    # (handles the ``MOD.title`` Amiga prefix naming).  Tried
                    # before the audio-name test (``ST.lha``).
                    try:
                        _members = list(archive.list_members(full, strict=True))
                    except Exception as exc:
                        if failed_archives is not None and not _is_gone(full):
                            failed_archives.add(full)        # keep its indexed members
                        if isinstance(exc, OSError) or not _is_audio(fn):
                            log.warning("Cannot read LHA archive %s: %s", full, exc)
                            continue
                        _members = []                        # not an archive: maybe a module
                    if _members or not _is_audio(fn):
                        files.extend(Path(f"{full}::{m}") for m in _members)
                        continue

                if _is_audio(fn):
                    files.append(Path(full))

        # Sorted by the path string: comparing Path objects (part by part,
        # in Python) cost ~2.5x as much at 500K files.
        result[str(p)] = sorted(set(files), key=str)
        if skipped_junk:
            log.info("Discovered %d audio files in %s (skipped %d OS junk file(s))",
                     len(files), p, skipped_junk)
        else:
            log.info("Discovered %d audio files in %s", len(files), p)
    return result, walk_errors


def _find_remote_audio_files(
    root_path: str, source: "FileSource",
) -> dict[str, list[str]]:
    """Discover audio files on a remote FileSource.

    Returns {root_path: [remote_path, ...]}.  Paths are strings (not Path
    objects) because remote paths aren't real filesystem paths.
    """
    from soniqboom.core.filesource import FileSource

    files: list[str] = []
    skipped_junk = 0
    try:
        for dirpath, _dirs, filenames in source.walk("/"):
            for fn in filenames:
                if _is_junk_filename(fn):
                    skipped_junk += 1
                    continue
                if is_supported_music_name(fn):
                    fpath = f"{dirpath}/{fn}" if dirpath != "/" else f"/{fn}"
                    files.append(fpath)
    except Exception as exc:
        log.error("Remote walk failed for %s: %s", root_path, exc)
    if skipped_junk:
        log.info("Discovered %d remote audio files in %s (skipped %d OS junk file(s))",
                 len(files), root_path, skipped_junk)
    else:
        log.info("Discovered %d remote audio files in %s", len(files), root_path)
    return {root_path: sorted(set(files))}


# ── One-shot library cleanup ─────────────────────────────────────────────────
#
# Two pre-existing data issues that older builds of SoniqBoom could let into
# the library:
#
#   1. Tracks whose path basename is an OS junk file (``._*`` AppleDouble
#      metadata sidecars on FTP/SMB, ``.DS_Store``, ``Thumbs.db``).  These
#      are not audio.  Discovery now filters them — this purge removes any
#      that already slipped in.
#
#   2. Tracks whose ``title`` is a leaked Python ``tempfile`` basename
#      (``tmp[a-z0-9_]{8}``) because the source had no title tag and the
#      pre-fix extractor used the temp file's stem as the fallback.  We
#      derive the correct title from the path basename instead — no rescan
#      (or network I/O) needed.

import re as _re
_TMP_TITLE_RE = _re.compile(r"^tmp[a-z0-9_]{6,12}$")


async def purge_junk_tracks() -> dict:
    """Remove ghost tracks created by AppleDouble files and repair leaked titles.

    Safe to run on every startup: idempotent and cheap (in-memory scan only).
    Returns counts for logging.
    """
    from soniqboom.core.data import delete_track_ids
    from soniqboom.core.store import get_store

    store = get_store()

    junk_ids: list[str] = []
    title_fixups: list[tuple[str, str]] = []  # (track_id, new_title)

    for t in store.all_tracks():
        path = t.get("path") or ""
        if not path:
            continue
        base = _basename_of(path)

        if _is_junk_filename(base):
            junk_ids.append(t["id"])
            continue

        title = (t.get("title") or "").strip()
        if title and _TMP_TITLE_RE.match(title):
            real_stem = _member_stem(path)
            if real_stem and real_stem != title:
                title_fixups.append((t["id"], real_stem))

    deleted = 0
    if junk_ids:
        deleted = await delete_track_ids(junk_ids)
        log.info("Purged %d ghost track(s) from OS metadata sidecars (._*, .DS_Store, ...)",
                 deleted)

    repaired = 0
    if title_fixups:
        for tid, new_title in title_fixups:
            if store.update_track_fields(tid, {"title": new_title}):
                repaired += 1
        log.info("Repaired %d track title(s) leaked from temp-file basenames", repaired)

    return {"deleted": deleted, "repaired_titles": repaired}


def _extract_one_remote(
    file_data: bytes, remote_path: str, track_id: str,
    pc_program_archive: bool = False, isolate: bool = False,
) -> tuple[str, TrackMeta | str, None, None]:
    """Extract metadata from an already-downloaded file buffer.

    Runs in a worker process like _extract_one.  Writes data to a temp file
    because mutagen requires a seekable file handle for most formats.

    ``pc_program_archive`` is precomputed by the caller (the archive can't be
    re-opened cheaply here in the worker) — True when *remote_path* is a member
    of an archive that also holds a DOS ``MZ`` executable, which vetoes the
    uade lenient fallback (see :func:`soniqboom.core.metadata.extract`).
    ``isolate``: ``_Isolated`` (the file runs alone after its job's pool
    died).
    """
    if isolate:
        with _Isolated():
            return _extract_one_remote(file_data, remote_path, track_id, pc_program_archive)
    import shutil
    import tempfile
    try:
        # The member's own name for an archive member, like the local
        # ``_extract_from_zip`` — ``a.zip::SUB\b.bd`` named its temp file
        # ``a.zip::SUB\b.bd`` and was titled ``SUB\b``.
        real_base = _member_basename(remote_path)
        from soniqboom.core import uade_formats as _uade
        if _uade.classify(real_base) is not None:
            # Amiga prefix-form names (mdat.song) lose their identity in a
            # random-stem temp file (QA M2: tmpXXXX.song classifies as
            # nothing) — preserve the REAL basename in a private temp dir.
            tdir = Path(tempfile.mkdtemp(prefix="sq_remscan_"))
            tmp_path = tdir / real_base
            tmp_path.write_bytes(file_data)
            cleanup = lambda: shutil.rmtree(tdir, ignore_errors=True)  # noqa: E731
        else:
            ext = os.path.splitext(remote_path)[1]
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp.write(file_data)
                tmp_path = Path(tmp.name)
            cleanup = lambda: tmp_path.unlink(missing_ok=True)  # noqa: E731
        try:
            meta = extract(
                tmp_path, track_id,
                pc_program_check=(lambda: True) if pc_program_archive else None,
            )
            meta.path = remote_path
            meta.mtime = 0.0
            meta.file_size = len(file_data)
            # Title fallback inside extract() used the temp file's basename
            # (e.g. ``tmpXXXXXXXX``) when the source had no title tag.  Replace
            # it with the real remote basename so the UI doesn't show garbage.
            real_stem = title_from_filename(real_base)
            if real_stem and meta.title == tmp_path.stem:
                meta.title = real_stem
            return remote_path, meta, None, None
        finally:
            cleanup()
    except Exception as exc:
        return remote_path, f"{type(exc).__name__}: {exc}", None, None


def _not_playable_here(result) -> bool:
    """Is ``result`` (an ``_extract_one`` result) the error of a file this
    install has no player for (``metadata.NotPlayableHere``)?  The scan
    skips such a file without counting an error."""
    from soniqboom.core.metadata import NOT_PLAYABLE_HERE
    return isinstance(result, str) and result.startswith(NOT_PLAYABLE_HERE)


def _window_refusal(result) -> bool:
    """Is ``result`` the NotPlayableHere of libopenmpt or uade's module check
    refusing the bytes it was given (``metadata.LIBOPENMPT_REFUSAL``,
    ``metadata.UADE_CHECK_REFUSAL``) — which a front window of a module can
    earn and the whole file not?"""
    from soniqboom.core.metadata import LIBOPENMPT_REFUSAL, UADE_CHECK_REFUSAL
    return isinstance(result, str) and (LIBOPENMPT_REFUSAL in result
                                        or UADE_CHECK_REFUSAL in result)


class _Culprit(str):
    """The error text of a file that killed or hung its worker alone: the
    remote fetch ladder stops there (a bigger fetch would only do it again)."""


class _RemoteExtractRun(_PoolRunner):
    """A remote scan's extraction (``_extract_one_remote``) on the scan
    pools' recovery machinery: each download awaits its file's result
    (``call``) as it finishes — the runner starts with the first one (a scan
    with nothing to extract starts no worker).  A file that kills or hangs
    its worker alone gets an error text as its result; once the runner
    gives up (pools that keep dying, a stop), every caller still waiting —
    and every later one — gets ``_PoolGone``."""

    def __init__(self, size: int, executor, where: str,
                 stop: "_ScanStop | None" = None) -> None:
        super().__init__(size, executor, where=where, feed=True, stop=stop)
        self.pending: deque = deque()           # (args, the caller's future)
        self._task: "asyncio.Task | None" = None

    async def call(self, *args):
        if self.gone:
            raise _PoolGone("the extraction pool was given up")
        fut = self.loop.create_future()
        self.pending.append((args, fut))
        if self._task is None:
            self._task = self.loop.create_task(self.run(), name="scan.remote_extract")
        else:
            self.wake()
        return await fut

    async def take(self):
        if self.requeue:
            return [self.requeue.popleft()]
        return [self.pending.popleft()] if self.pending else None

    def job(self, items, alone=False):
        args = items[0][0]
        return _extract_one_remote, ((*args, True) if alone else args)

    @staticmethod
    def _answer(fut, result=None, exc: "BaseException | None" = None) -> None:
        if not fut.done():
            fut.set_exception(exc) if exc is not None else fut.set_result(result)

    async def done(self, items, fut):
        res = fut.result()
        self._answer(items[0][1], res)
        return []

    async def failed(self, items, exc):
        for _args, f in items:
            self._answer(f, exc=exc)

    async def culprit(self, item, kind, exc):
        args, f = item
        why = ("extraction hung (> 90 s) — skipped" if kind == "hang"
               else f"{exc} — the file kills its worker; skipped")
        self._answer(f, (args[1], _Culprit(why), None, None))

    async def lost(self, items, why):
        for _args, f in items:
            self._answer(f, exc=_PoolGone(f"the extraction pool was given up ({why})"))

    def drain(self):
        left = list(self.pending)
        self.pending.clear()
        return left

    async def run(self) -> None:
        try:
            await super().run()
        except BaseException as exc:
            # Never leave a download waiting for good on a runner that died
            # — nor a later one queueing for it.
            self.gone = True
            err = exc if isinstance(exc, Exception) else _PoolGone("the extraction was stopped")
            waiting = [*self.pending, *_units_items(self.suspects), *self.requeue,
                       *(i for items, _g in self.active.values() if items for i in items)]
            for _args, f in waiting:
                self._answer(f, exc=err)
            raise

    async def finish(self) -> None:
        """No more files: let the runner end once its jobs are done."""
        self.close()
        if self._task is not None:
            await self._task

    def abort(self) -> None:
        """The scan ended abnormally: stop the runner (its callers are gone)."""
        self.close()
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
            elif not self._task.cancelled():
                self._task.exception()          # (retrieved: its callers had it)


def _pc_memo_key(remote_path: str) -> tuple[str, str]:
    """``(archive_rel, member_dir)`` key for the PC-program-archive memo.

    Keyed by the member's DIRECTORY inside the archive, not the archive alone:
    the PC-executable signal is scoped to the module's own folder (see
    ``archive.has_dos_executable``), so a DOS tool in an unrelated subdir of a
    big compilation must not taint modules in other subdirs.  Both the writer
    (``_fetch_zip_member``) and reader (``_process_one``) derive the key from
    the same ``remote_path`` so they can never disagree.
    """
    from soniqboom.core.filesource import split_member
    arc, member = split_member(remote_path) or (remote_path, "")
    mnorm = member.replace("\\", "/")           # Amiga dirs use backslashes
    mdir = mnorm.rsplit("/", 1)[0] if "/" in mnorm else ""
    return (arc, mdir)


# ── Phase 1 helpers ───────────────────────────────────────────────────────────

def _zip_stored(zf, member: str) -> str:
    """The stored name in open ZIP ``zf`` of member ``member`` (itself, or
    the stored name of a content-decided display name)."""
    if member in zf.NameToInfo:
        return member
    def head_of(real: str) -> bytes:
        with zf.open(real) as fh:
            return fh.read(archive.HEAD_BYTES)
    return archive.stored_name(zf.NameToInfo, member, head_of) or member


class _NestedZips:
    """A scan worker's inner archives, read out of their outer archive
    once: ``outer.zip::inner.zip::member`` used to re-open the outer zip and
    spill ``inner.zip`` to a temp file for EVERY member (~7 ms each in a
    4,000-entry outer zip) — members of one archive arrive together (one
    extraction batch), so the spilled inner archive is kept open for the
    next.  Keyed by the outer file, its mtime and the chain of inner
    archives; beyond ``size`` archives or ``max_bytes`` spilled the least
    recently used one is closed.  Each spill is a temp file deleted as soon
    as it is open (nothing is left behind should the worker be killed),
    written in chunks, never held in memory whole.  The outer archive is
    read through ``archive``'s open-archive cache."""

    def __init__(self, size: int = 4, max_bytes: int = 1 << 30) -> None:
        from collections import OrderedDict
        self.size = size
        self.max_bytes = max_bytes
        self._open: "OrderedDict[tuple, tuple[int, object]]" = OrderedDict()   # key → (bytes, zip)
        self._lock = threading.Lock()

    def read(self, parts: list[str]) -> bytes:
        """The bytes of ``parts[-1]`` inside ``parts[0]::…::parts[-2]``."""
        outer, chain, member = parts[0], tuple(parts[1:-1]), parts[-1]
        mtime = os.stat(outer).st_mtime
        with self._lock:
            zf = self._inner(outer, mtime, chain)
            return zf.read(_zip_stored(zf, member))

    def _inner(self, outer: str, mtime: float, chain: tuple):
        import tempfile
        import zipfile
        parent = None
        for i in range(1, len(chain) + 1):
            key = (outer, mtime, chain[:i])
            hit = self._open.get(key)
            if hit is not None:
                self._open.move_to_end(key)
                parent = hit[1]
                continue
            tmp = tempfile.NamedTemporaryFile(prefix="sb_nested_", suffix=".zip", delete=False)
            try:
                with tmp:
                    if parent is None:
                        with archive._CACHE_LOCK:
                            arc = archive._cached_open(archive._cache_key(outer), outer)
                            with arc.open(chain[0], "r") as src:
                                size = _copy_stream(src, tmp)
                    else:
                        with parent.open(chain[i - 1], "r") as src:
                            size = _copy_stream(src, tmp)
                zf = zipfile.ZipFile(tmp.name, "r")
            finally:
                _unlink_quietly(tmp.name)               # (an open file reads on)
            self._open[key] = (size, zf)
            parent = zf
            total = sum(n for n, _z in self._open.values())
            while len(self._open) > 1 and (len(self._open) > self.size or total > self.max_bytes):
                _k, (n, old) = self._open.popitem(last=False)
                total -= n
                _close_quietly(old)
        return parent

    def clear(self) -> None:
        with self._lock:
            while self._open:
                _k, (_n, zf) = self._open.popitem()
                _close_quietly(zf)


def _copy_stream(src, dst, chunk: int = 1024 * 1024) -> int:
    """Copy in chunks, so peak RAM is one chunk, not the whole member;
    returns the bytes copied."""
    n = 0
    while True:
        buf = src.read(chunk)
        if not buf:
            return n
        dst.write(buf)
        n += len(buf)


def _close_quietly(obj) -> None:
    try:
        obj.close()
    except Exception:                                       # noqa: BLE001
        pass


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# Set in each scan worker (``_worker_init``); None in the server, whose
# reads (playback, art) keep the plain per-read path.
_NESTED: "_NestedZips | None" = None


def _read_from_zip_path(virtual_path: str) -> tuple[bytes, str]:
    """Read raw file bytes from a (possibly nested) ZIP virtual path.

    Supports paths like:
      /path/archive.zip::track.sid
      /path/outer.zip::inner.zip::track.mod
      /path/disk.d64::THE RUNNER.sid          (C64/Amiga disk images)
      /path/pkg.zip::disk.adf::mod.title      (a disk image inside a ZIP)

    Returns (file_bytes, final_member_name).
    """
    # Vintage disk images (C64 .d64/.d71/.d81, Amiga .adf) are read by the
    # diskimage module.  They don't nest, so the member is everything after
    # the first ``::``.
    outer = virtual_path.split("::", 1)[0]
    if diskimage.is_disk_image(outer) and "::" in virtual_path:
        member = virtual_path.split("::", 1)[1]
        return diskimage.read_member(outer, member), member
    # Amiga LHA/LZH (and the same generic path works for a local cached zip):
    # no nesting, so the member is everything after the first ``::``.
    if archive.is_lha_name(outer) and "::" in virtual_path:
        member = virtual_path.split("::", 1)[1]
        first, sep, rest = member.partition("::")
        if not sep:
            return archive.read_member(outer, member), member
        # An archive inside the LHA (an online collection's package lists
        # its members as ``pkg.lha::inner.zip::tune``): read it out, then the
        # rest of the chain from it.
        import tempfile
        inner = archive.read_member(outer, first)
        fd, tmp = tempfile.mkstemp(prefix="sb_lhainner_", suffix=Path(first).suffix or ".zip")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(inner)
            data, _last = _read_from_zip_path(f"{tmp}::{rest}")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return data, rest.rsplit("::", 1)[-1]

    import io
    import zipfile

    parts = virtual_path.split("::")
    if len(parts) >= 3 and diskimage.is_disk_image(parts[1]):
        # A disk image inside a ZIP (an online collection's package lists its
        # tunes as ``pkg.zip::disk.adf::mod.title``): read it out, then the
        # tune from it.
        import tempfile
        inner = archive.read_member(parts[0], parts[1])
        fd, tmp = tempfile.mkstemp(prefix="sb_diskimg_", suffix=Path(parts[1]).suffix.lower())
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(inner)
            return diskimage.read_member(tmp, "::".join(parts[2:])), parts[-1]
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    # First part is always the outer ZIP on disk.  For nested archives
    # we spill each intermediate level to a tempfile rather than keeping
    # the enclosing member in RAM — Audio-2 P1 found that nesting depth
    # > 1 produced a worst-case peak of "sum of all enclosing member
    # sizes" of RAM because we read each level into bytes + wrapped in
    # BytesIO.  For outer.zip(500MB) -> inner.zip(200MB) -> track.mod
    # that was a 700 MB transient.  Tempfile spill bounds it to one
    # member-size of disk IO instead.
    import tempfile, os as _os

    # For 1-deep nesting (common case) stay with the in-memory read —
    # avoids the disk syscall when the member is small.
    if len(parts) == 2:
        # Route the common single-level case through the cached archive reader
        # so a huge LOCAL zip doesn't re-open per member (the same O(n^2) the
        # FTP path hit on a 4491-member archive).
        return archive.read_member(parts[0], parts[1]), parts[-1]
    if _NESTED is not None:
        # A scan worker: each inner archive is read out once, not per member.
        return _NESTED.read(parts), parts[-1]

    # Deeper nesting: pass through tempfiles.
    current_zip_path = parts[0]
    intermediates: list[str] = []
    try:
        for i, member in enumerate(parts[1:], 1):
            if i < len(parts) - 1:
                # Intermediate ZIP — extract to disk, open the next level
                # from the new file path so the prior level can be
                # released (zf.close in the with-block).
                with zipfile.ZipFile(current_zip_path, 'r') as zf:
                    with zf.open(member, 'r') as src:
                        tmp = tempfile.NamedTemporaryFile(
                            suffix='.zip', delete=False,
                        )
                        try:
                            # Stream the inner member in chunks so peak
                            # RAM is one chunk, not the whole file.
                            while True:
                                buf = src.read(1024 * 1024)
                                if not buf:
                                    break
                                tmp.write(buf)
                        finally:
                            tmp.close()
                        intermediates.append(tmp.name)
                current_zip_path = tmp.name
            else:
                # Final level — read into bytes for the caller (a display
                # name — ``mod.Opus.mod`` — read under its stored name).
                with zipfile.ZipFile(current_zip_path, 'r') as zf:
                    return zf.read(_zip_stored(zf, member)), parts[-1]
    finally:
        for p in intermediates:
            try:
                _os.unlink(p)
            except OSError:
                pass

    # Should not reach here — the loop above always returns when it
    # processes the last part.  Defensive return so the function never
    # falls off the end with an undefined value.
    return b"", parts[-1]


def _extract_from_zip(virtual_path: str, track_id: str) -> TrackMeta:
    """Extract metadata from a file inside a (possibly nested) ZIP archive."""
    import shutil
    import tempfile

    data, member_name = _read_from_zip_path(virtual_path)
    real_base = _basename_of(member_name)

    # UADE Amiga members need their REAL basename (detection is name-based:
    # ``mdat.song``; the archive layer may have appended a routing extension
    # → strip it back off) and their companion sample halves extracted
    # alongside (TFMX ``smpl.X`` etc.), or ``uade123 -g`` rejects them.
    # Strip check runs FIRST (QA C2): classify("mdat.X.mdat") matches via the
    # prefix token, so a classify-first order never stripped and uade then
    # derived a nonexistent ``smpl.X.mdat`` companion.
    from soniqboom.core import uade_formats as _uade
    uade_name = real_base
    if "." in real_base:
        _stem, _, _last = real_base.rpartition(".")
        from soniqboom.core.metadata import _UADE_SUFFIX_EXTS
        if ((f".{_last.lower()}" in _UADE_SUFFIX_EXTS
                or _last.lower() == _stem.partition(".")[0].lower())   # md.x.md (#24)
                and _uade.classify(_stem) is not None):
            uade_name = _stem
    is_uade_member = _uade.classify(uade_name) is not None
    if is_uade_member and real_base.lower().endswith(".sng"):
        # (a GoatTracker song in Amiga prefix form — ``sng.NAME``, listed as
        # ``sng.NAME.sng`` — is no uade module: its ``.sng`` name routes it)
        from soniqboom.core.metadata import is_goattracker_song
        is_uade_member = not is_goattracker_song(data[:4])

    if is_uade_member:
        tdir = Path(tempfile.mkdtemp(prefix="sq_uadescan_"))
        tmp_path = tdir / uade_name
        tmp_path.write_bytes(data)
        # Pull companion halves from the SAME archive directory, best-effort.
        # Amiga archives often use BACKSLASH separators (QA m2) — normalize.
        _member_norm = member_name.replace("\\", "/")
        member_dir = _member_norm.rsplit("/", 1)[0] if "/" in _member_norm else ""
        outer = virtual_path.rsplit("::", 1)[0]
        for sib in _uade.companion_sibling_names(uade_name):
            sib_member = f"{member_dir}/{sib}" if member_dir else sib
            try:
                sib_data, _ = _read_from_zip_path(f"{outer}::{sib_member}")
                (tdir / sib).write_bytes(sib_data)
            except Exception:
                continue                            # extras are optional
        try:
            # Veto a lenient uade admit when the archive is a PC program
            # bundle (a DOS ``MZ`` .exe/.com beside the module) — e.g. a
            # demo's ``X.dat`` that only matched PaulRobotham by extension.
            # Lazy: ``extract`` calls this ONLY on a ``-g`` rejection, so a
            # healthy archive never pays the raw-namelist scan.
            meta = extract(
                tmp_path, track_id,
                pc_program_check=lambda: archive.has_dos_executable(
                    outer, member_dir),
            )
            meta.path = virtual_path
            # Aegis Sonix modules pull samples from a sibling ``Instruments/``
            # subdir; when the archive is missing some, the play path fills them
            # with silence (a degraded render).  Flag the track ``partial`` here
            # — while we already hold the .smus bytes + the archive — so the UI
            # can badge it without a first play.  Same "missing" computation the
            # renderer uses (api/stream.py), so badge and render agree.
            if (_uade.classify(uade_name) or (None,))[0] in _uade.SONIX_PLAYERS:
                try:
                    _prefix = (f"{member_dir}/Instruments/"
                               if member_dir else "Instruments/").lower()
                    _present = {
                        r.replace("\\", "/").rsplit("/", 1)[-1].lower()
                        for r in archive.raw_namelist(outer)
                        if r.replace("\\", "/").lower().startswith(_prefix)
                    }
                    _flag = _uade.sonix_defect(
                        data, _uade.sonix_missing_instruments(data, _present))
                    if _flag:
                        meta.defect, meta.defect_detail = _flag
                except Exception:
                    log.debug("Sonix instrument check failed for %s",
                              virtual_path, exc_info=True)
            return meta
        finally:
            shutil.rmtree(tdir, ignore_errors=True)

    suffix = Path(member_name).suffix
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)

    try:
        meta = extract(tmp_path, track_id)
        meta.path = virtual_path
        # Title fallback inside extract() used the temp file's basename when the
        # source had no title tag.  Substitute the real ZIP member name so the
        # UI doesn't show ``tmpXXXXXXXX``.
        real_stem = title_from_filename(real_base)
        if real_stem and meta.title == tmp_path.stem:
            meta.title = real_stem
        return meta
    finally:
        tmp_path.unlink(missing_ok=True)


def _dir_has_dos_executable(directory: Path) -> bool:
    """True iff *directory* holds a DOS ``MZ`` ``.exe``/``.com`` file — the
    loose-file analogue of :func:`archive.has_dos_executable` (see it for why
    an ``MZ`` sibling means "PC program data, not an Amiga module").  Reads
    only the 2-byte magic per candidate.  Best-effort: returns False on any
    OS error so it can never abort a scan.
    """
    try:
        for p in directory.glob("*"):
            if p.suffix.lower() not in (".exe", ".com"):
                continue
            try:
                if not p.is_file():
                    continue
                with open(p, "rb") as fh:
                    if fh.read(2) == b"MZ":
                        return True
            except OSError:
                continue
    except OSError:
        return False
    return False


class _Isolated:
    """In a scan worker, for a file that runs alone after its job's pool
    died: no decoder library in-process (tracker durations from the
    ``openmpt123`` CLI) — a module that only crashes libopenmpt still
    indexes."""

    def __enter__(self):
        from soniqboom.core import metadata as _md
        self._was = _md._LIBOPENMPT_IN_PROCESS
        _md._LIBOPENMPT_IN_PROCESS = False

    def __exit__(self, *exc):
        from soniqboom.core import metadata as _md
        _md._LIBOPENMPT_IN_PROCESS = self._was
        return False


def _scan_thumb(cover_data_uri: "str | None") -> "bytes | None":
    """(worker process) The 200 px list thumbnail of an embedded cover, or
    None.  Made during the scan of a LOCAL file (opportunity "A") so a list
    row's first view is a cache hit instead of opening the file again — on a
    folder mounted from a NAS that is a network read per row.  Only the small
    size is kept: the player's larger sizes are still read from the file when
    first asked for, which keeps the art cache about 15 KB per track."""
    if not cover_data_uri or "," not in cover_data_uri:
        return None
    try:
        import base64 as _b64
        from soniqboom.core.metadata import resize_cover
        raw = _b64.b64decode(cover_data_uri.split(",", 1)[1])
        out = resize_cover(raw, 200) if raw else None
        return out or None
    except Exception:                                   # noqa: BLE001 — a thumbnail never fails a file
        return None


def _extract_one(path: Path, isolate: bool = False) -> tuple[Path, TrackMeta | str, bytes | None, bytes | None]:
    """Run in a **worker process** — extract metadata for a single file
    (``isolate``: ``_Isolated``).

    Returns (path, meta_or_error_string, sm_thumb, lg_thumb).
    Errors are returned as strings (not Exception objects) because they must
    survive pickle serialization across process boundaries.
    """
    if isolate:
        with _Isolated():
            return _extract_one(path)
    try:
        path_str = str(path)
        track_id = str(uuid.uuid5(uuid.NAMESPACE_URL, path_str))

        if '::' in path_str:
            meta = _extract_from_zip(path_str, track_id)
        else:
            # Loose local file: a PC data payload (a demo's ``X.dat`` matching
            # PaulRobotham by extension) sitting beside its ``X.EXE`` in an
            # unpacked demo folder gets the same veto as the archive case.
            # Lazy — ``extract`` calls this only on a ``-g`` rejection.
            meta = extract(
                path, track_id,
                pc_program_check=lambda: _dir_has_dos_executable(path.parent))

        # Stamp mtime — for ZIP files, use the outer archive's mtime
        actual_path = Path(path_str.split('::')[0]) if '::' in path_str else path
        meta.mtime = actual_path.stat().st_mtime
        if '::' not in path_str and not (meta.sid_md5 or meta.file_md5):
            # (what tells this file from another when it moves — track_moves)
            from soniqboom.core.track_moves import content_key
            meta.content_key = content_key(path_str)

        return path, meta, _scan_thumb(getattr(meta, "cover_art", None)), None
    except Exception as exc:
        return path, f"{type(exc).__name__}: {exc}", None, None


def _mark_progress(progress: "tuple[str, int] | None", position: int) -> None:
    """Write ``position`` (1-based) to a job's progress slot ``(file, slot)``
    (``_PoolRunner.progress_slot``) — best effort."""
    if progress is None:
        return
    try:
        fd = os.open(progress[0], os.O_WRONLY)
    except OSError:
        return
    try:
        os.pwrite(fd, position.to_bytes(4, "little"), 4 * progress[1])
    except OSError:
        pass
    finally:
        os.close(fd)


def _extract_one_tracked(path: Path, progress: "tuple[str, int] | None") -> tuple:
    """Run in a **worker process** — ``_extract_one`` for a single-file job,
    its progress slot marked first: after a hang the file counts as run, not
    as only queued behind the workers (``_PoolRunner.hung_split``)."""
    _mark_progress(progress, 1)
    return _extract_one(path)


def _extract_batch(paths: "tuple[str, ...]", budget: float, isolate: bool = False,
                   progress: "tuple[str, int] | None" = None,
                   one=None) -> tuple[list, float]:
    """Run in a **worker process** — ``_extract_one`` for several files of a
    local scan in one job (one round trip, not one per file).  Returns
    ``(results, seconds)``: ``results[i]`` is the i-th file's metadata as a
    plain dict (``TrackMeta.model_dump()``, embedded art reduced to its
    ``/api/art`` URL; the 200 px list thumbnail ``_extract_one`` made of it,
    ~15 KB, rides along as ``_sm_thumb`` — the original stays behind, it
    would cross the process boundary for nothing) or its error text.  Once
    ``budget`` seconds have passed the files left are not extracted (no
    result: the caller sends them again), so a batch of slow files stays far
    below ``_EXTRACT_STUCK_S``.  ``isolate``: ``_Isolated`` (the files run
    alone together after their job's pool died).  ``progress`` (file, slot):
    before each file its 1-based position is written there
    (``_PoolRunner.progress_slot``) — after a hang, the file the batch hung
    on.  ``one`` replaces ``_extract_one`` (tests)."""
    if isolate:
        with _Isolated():
            return _extract_batch(paths, budget, False, progress, one)
    one = one or _extract_one
    t0 = time.monotonic()
    out: list = []
    fd = None
    if progress is not None:
        try:
            fd = os.open(progress[0], os.O_WRONLY)
        except OSError:
            fd = None
    try:
        for i, s in enumerate(paths):
            if fd is not None:
                try:
                    os.pwrite(fd, (i + 1).to_bytes(4, "little"), 4 * progress[1])
                except OSError:
                    pass
            _p, res, _sm, _lg = one(Path(s))
            if not isinstance(res, str):
                res = res.model_dump()
                if res.get("cover_art"):
                    res["cover_art"] = f"/api/art/{res['id']}"
                if _sm:
                    res["_sm_thumb"] = _sm
            out.append(res)
            if time.monotonic() - t0 >= budget:
                break
    finally:
        if fd is not None:
            os.close(fd)
    return out, time.monotonic() - t0


def _scan_row(meta: "dict | TrackMeta", dir_h: str, root_h: str) -> dict:
    """The store row of a local scan's extracted file: what
    ``_build_track(...)`` + ``Track.model_dump()`` (less the empty
    embedding) give, without validating again what ``extract`` validated —
    the dir/root hashes set and embedded art replaced by its ``/api/art``
    URL (a local track's art is read from the file when asked for).  The
    list thumbnail a batch result carries (``_sm_thumb``) never becomes part
    of the row (``_one`` takes it first; dropped here too)."""
    d = meta if isinstance(meta, dict) else meta.model_dump()
    d.pop("_sm_thumb", None)
    d["dir_hash"] = dir_h
    d["scan_root_hash"] = root_h
    d["cover_art"] = f"/api/art/{d['id']}" if d.get("cover_art") else None
    d.pop("embedding", None)
    return d


def _build_track(
    meta: TrackMeta,
    scan_root: str,
    parent: str,
    hash_cache: dict[str, str],
) -> tuple[Track | None, str | None]:
    """Assemble a Track object; resolves dir/root hashes via the local cache.

    Returns (track, raw_art_data_uri).
    Thumbnails are generated in _extract_one (thread pool) to avoid blocking
    the async event loop.
    """
    from soniqboom.config import settings
    try:
        dir_h  = hash_cache[parent]
        root_h = hash_cache[scan_root]
        meta_dict = meta.model_dump()
        meta_dict["dir_hash"]        = dir_h
        meta_dict["scan_root_hash"]  = root_h

        # Strip the embedded base64 art; replace with a URL reference
        raw_art = meta_dict.pop("cover_art", None)
        meta_dict["cover_art"] = f"/api/art/{meta.id}" if raw_art else None

        # Don't store a huge zero embedding — leave empty, Phase 2 fills it
        track = Track(**meta_dict, embedding=[])

        # Persist embedded art during the scan ONLY for remote (FTP/SMB) tracks.
        # On-access extraction (api/art._resolve_full_art) can re-read a LOCAL
        # file at any time, so for local tracks we skip storing here to save
        # scan time + disk.  But a remote file is NOT on local disk unless it's
        # been played, so on-access extraction can't recover its embedded cover
        # — we must persist it now, while we still hold the bytes the scan just
        # fetched.  Without this, embedded-art-only remote tracks (e.g. iTunes
        # ``.m4a``, which carry no folder.jpg) show the placeholder forever.
        is_remote = is_remote_path(meta.path)
        return track, (raw_art if is_remote else None)
    except Exception as exc:
        log.error("Failed to build track %s: %s", meta.path, exc)
        return None, None



# Phase 2 (embedding computation) removed — Python-only mode has no vector search.


def _compute_incremental(
    files_strs: list[str],
    mtime_size_map: dict,
    by_path: bool = False,
) -> tuple[set[str], dict[str, str]]:
    """Determine which files need scanning.  **Runs in a worker process.**

    Receives only primitive data (strings, dicts of tuples) so it can be
    pickled across the process boundary.  Returns (fresh_path_strs,
    track_ids_for_files) where track_ids_for_files maps path_str → track_id.
    ``mtime_size_map``: track id → (mtime, file_size) of the indexed
    tracks; ``by_path``: path → (mtime, file_size, track id) instead — only
    the files of this call need be in it (the scan sends each chunk its own
    entries, never the whole root's), and a file is unchanged only when its
    track is the one its path names (``uuid5``), as with an id-keyed map.
    """
    # Cache stat results by the real filesystem path so that virtual paths
    # sharing the same outer ZIP (e.g. "archive.zip::inner.zip::track.mod")
    # only trigger ONE os.stat() call per unique outer file.  For a library
    # with 122K virtual paths across ~60K ZIPs on a network mount, this can
    # cut stat() calls by half and avoids minutes of blocking.
    outers = list(dict.fromkeys(ps.split("::", 1)[0] for ps in files_strs))
    _stat_cache = dict(zip(outers, _stat_all(outers)))
    path_stats: dict[str, tuple[float, int]] = {}
    for ps in files_strs:
        st = _stat_cache[ps.split("::", 1)[0]]
        if st is not None:
            path_stats[ps] = (st.st_mtime, st.st_size)

    track_ids_for_files = {
        ps: str(uuid.uuid5(uuid.NAMESPACE_URL, ps)) for ps in files_strs
    }

    fresh: set[str] = set()
    for ps, tid in track_ids_for_files.items():
        if ps not in path_stats:
            continue
        if by_path:
            existing = mtime_size_map.get(ps)
            if not existing or existing[2] != tid:
                continue
        else:
            existing = mtime_size_map.get(tid)
            if not existing:
                continue
        stored_mtime, stored_size = existing[0], existing[1]
        actual_mtime, actual_size = path_stats[ps]
        if stored_mtime is None or abs(stored_mtime - actual_mtime) >= 1.0:
            continue
        # An archive member (``a.zip::x.mod``) stores the MEMBER's size but the
        # stat is the outer archive's, so sizes never match — every full scan
        # re-extracted every member.  The archive's mtime (what extraction
        # stamps on its members) decides: a rewritten archive gets a new one.
        if "::" in ps or (stored_size is not None and stored_size == actual_size):
            fresh.add(ps)

    return fresh, track_ids_for_files


_STAT_CHUNK = 1024          # files per job of the unchanged-file check
_STAT_POOL_MIN = 2000       # … which runs in a thread up to this many files


class _CheckRun(_PoolRunner):
    """The unchanged-file check of a big root (``_check_unchanged``) on the
    scan pools' recovery machinery: each item is a chunk of paths."""

    name = "Unchanged-file check"
    noun = "chunk(s)"

    def __init__(self, files_strs: list[str], known: dict, size: int, root: str,
                 stop: "_ScanStop | None" = None) -> None:
        super().__init__(size, where=f" for {root}", stop=stop)
        self.root = root
        self.chunks = deque(files_strs[i : i + _STAT_CHUNK]
                            for i in range(0, len(files_strs), _STAT_CHUNK))
        self.known = known
        self.fresh: set[str] = set()
        self.tids: dict[str, str] = {}
        self.unchecked: list[list[str]] = []

    async def take(self):
        if self.requeue:
            return [self.requeue.popleft()]
        return [self.chunks.popleft()] if self.chunks else None

    def job(self, items, alone=False):
        chunk, known = items[0], self.known
        return _compute_incremental, (chunk, {p: known[p] for p in chunk if p in known}, True)

    async def done(self, items, fut):
        fresh, tids = fut.result()
        self.fresh |= fresh
        self.tids.update(tids)
        return []

    async def failed(self, items, exc):
        log.warning("Unchanged-file check failed for %d file(s)%s: %s",
                    sum(map(len, items)), self.where, exc)
        self.unchecked.extend(items)

    async def culprit(self, item, kind, exc):
        log.warning("Unchanged-file check %s its worker on %d file(s)%s — they are extracted "
                    "again", "hung" if kind == "hang" else "crashed", len(item), self.where)
        self.unchecked.append(item)

    async def solo_hung(self, item):
        """A chunk hung alone: when the root (its listing, a file of a chunk
        not checked yet read past the cache) doesn't answer either, the
        share stopped answering — the rest of the check is given up at once
        (its files are extracted, where a stalled share is waited for and
        given up as a whole), instead of ~2 × 90 s for every chunk."""
        nxt = next((c[0] for c in (*self.requeue, *self.chunks) if c), None)
        if not await asyncio.to_thread(_source_answers, None, _PROBE_S, self.root, fresh=nxt):
            log.warning("%s doesn't answer — the rest of its unchanged-file check is "
                        "given up", self.root)
            self.stalled = True

    async def lost(self, items, why):
        self.unchecked.extend(items)

    def drain(self):
        left = list(self.chunks)
        self.chunks.clear()
        return left


async def _check_unchanged(files_strs: list[str], known: dict, scan_root: str,
                           stop: "_ScanStop | None" = None) -> tuple[set[str], dict[str, str]]:
    """``_compute_incremental`` (``by_path``) over a big root, in chunks in a
    scan pool that outlives its workers (``_PoolRunner``) — a worker that
    crashes, or hangs on a share that stopped answering, used to fail or
    wedge the whole scan.  Files whose check was given up count as changed:
    the extraction reads them again (and finds a hung share itself)."""
    run = _CheckRun(files_strs, known, min(4, max(1, len(files_strs) // 5000)), scan_root,
                    stop=stop)
    try:
        await run.run()
    finally:
        _release_pool(run.executor)
    if run.unchecked:
        left = [p for chunk in run.unchecked for p in chunk]
        run.tids.update(await asyncio.to_thread(
            lambda: {p: str(uuid.uuid5(uuid.NAMESPACE_URL, p)) for p in left}))
    return run.fresh, run.tids


_SLOW_STAT_S = 200e-6       # stats slower than this on average: a network mount
_STAT_THREADS = 16


def _stat_all(paths: list[str]) -> list:
    """``os.stat`` of each of ``paths`` (None where it fails), in order.  The
    first few run one after another; when they are slow (a network mount,
    where each stat waits on a round trip) the rest run in threads — a stat
    releases the GIL."""
    def _st(p: str):
        try:
            return os.stat(p)
        except OSError:
            return None
    head = paths[:32]
    t0 = time.perf_counter()
    out = [_st(p) for p in head]
    rest = paths[32:]
    if not rest:
        return out
    if len(rest) > 64 and (time.perf_counter() - t0) / max(1, len(head)) > _SLOW_STAT_S:
        with ThreadPoolExecutor(_STAT_THREADS, thread_name_prefix="scan-stat") as tp:
            out.extend(tp.map(_st, rest))
    else:
        out.extend(_st(p) for p in rest)
    return out


# ── Phase 3 helper ────────────────────────────────────────────────────────────

def _compute_waveform(path: str, points: int = 200):
    """Extract a compact waveform (peaks + RMS) from an audio file.

    Uses ffmpeg to decode to mono 22.05 kHz 32-bit float PCM, then computes
    both peak-absolute and RMS amplitudes over evenly-sized chunks,
    normalised against the per-axis peak.  8 kHz was below the Nyquist for
    most musical content and lost transient detail; 22 kHz keeps everything
    up to the typical CD bandwidth half-rate while staying small.
    Return shape: ``{"peaks": [...], "rms": [...]}`` (numpy or the
    pure-Python fallback); ``[0.0] * points`` for an empty decode.
    NOTE: still a sync function; callers ``run_in_executor`` it from
    asyncio paths (see ``api/tracks.py`` ``_WAVEFORM_POOL``).  Going async
    would require rewriting every caller and the dedicated thread pool
    that exists precisely to keep this work off the default executor.
    """
    from soniqboom.config import settings

    cmd = [
        settings.ffmpeg_path, "-i", path,
        "-ac", "1", "-ar", "22050", "-f", "f32le", "-",
    ]
    # forksafe: runs in the dedicated _WAVEFORM_POOL threads — plain
    # subprocess.run forks the CF-initialised server from a worker thread.
    from soniqboom.core import forksafe
    proc = forksafe.run(
        cmd, capture_output=True, timeout=60,
    )
    return _pcm_to_waveform(proc.stdout, points)


def _pcm_to_waveform(raw: bytes, points: int = 200):
    """Crunch raw mono 22.05 kHz f32le PCM into a compact waveform.

    Split out from ``_compute_waveform`` so the ffmpeg DECODE can be driven by
    ``forksafe.spawn`` on the event loop (no fork on macOS —
    ``subprocess.run`` fork from a worker thread segfaults once the process has
    initialised Core Foundation, e.g. after the stations relay's outbound
    networking), while this CPU-bound crunch still runs in a worker thread.
    Return shape mirrors ``_compute_waveform``: ``{"peaks", "rms"}`` on both
    the numpy path and the pure-Python fallback (a flat zero list only for
    empty input).

    The fallback reads the samples through a zero-copy ``memoryview`` of the
    f32le bytes (an ``array('f')`` copy on big-endian hosts) — never a Python
    float object per sample, which cost ~1 MB of RAM per second of audio —
    and reduces each bin with C-level ``sum``/``max``/``min``.
    """
    if not raw:
        return [0.0] * points

    # Each sample is a 32-bit (4-byte) float
    n_samples = len(raw) // 4
    if n_samples == 0:
        return [0.0] * points

    # NumPy when available (it is not a declared dependency) — vectorised.
    # Otherwise the pure-Python fallback below, same output shape.
    try:
        import numpy as _np
        samples = _np.frombuffer(raw[: n_samples * 4], dtype=_np.float32)
        chunk_size = max(1, n_samples // points)
        usable = chunk_size * points
        # Truncate the tail < chunk_size and reshape to (points, chunk_size).
        # ``einsum("ij,ij->i", c, c)`` computes the per-row sum-of-squares
        # without materialising the full ``c * c`` intermediate (which was
        # a ~115 MB float32 array for a 60-minute track at 8 kHz mono).
        chunks = samples[:usable].reshape(points, chunk_size)
        sumsq = _np.einsum("ij,ij->i", chunks, chunks)
        rms = _np.sqrt(sumsq / chunk_size)
        peaks = _np.abs(chunks).max(axis=1)
        rms_peak = float(rms.max()) if rms.size else 0.0
        peak_peak = float(peaks.max()) if peaks.size else 0.0
        if rms_peak > 0:
            rms = rms / rms_peak
        if peak_peak > 0:
            peaks = peaks / peak_peak
        return {
            "peaks": peaks.astype(float).tolist(),
            "rms": rms.astype(float).tolist(),
        }
    except ImportError:
        pass

    import operator
    import sys
    if sys.byteorder == "little":
        # Zero-copy view of the f32le bytes (no second buffer the size of
        # the decode — ~317 MB for a 60-minute track).
        samples = memoryview(raw)[: n_samples * 4].cast("f")
    else:
        import array
        samples = array.array("f")
        samples.frombytes(raw[: n_samples * 4])
        samples.byteswap()                      # f32le on the wire
    chunk_size = max(1, n_samples // points)

    rms_values: list[float] = []
    peak_values: list[float] = []
    for i in range(points):
        chunk = samples[i * chunk_size:(i + 1) * chunk_size]
        if not chunk:
            rms_values.append(0.0)
            peak_values.append(0.0)
            continue
        rms_values.append(math.sqrt(sum(map(operator.mul, chunk, chunk)) / len(chunk)))
        peak_values.append(max(max(chunk), -min(chunk)))

    for vals in (rms_values, peak_values):
        top = max(vals) if vals else 0.0
        if top > 0:
            vals[:] = [v / top for v in vals]
    return {"peaks": peak_values, "rms": rms_values}


# ── Non-blocking helpers ──────────────────────────────────────────────────────

async def _sort_yielding(lst: list, run: int = 20_000, slice_: int = 8_000) -> list:
    """``sorted(lst)`` without one long stall: sort ``run``-sized slices, then
    merge them ``slice_`` items at a time with yields; the cyclic GC is paused
    inside each step (the tuples are acyclic — a full collection landing in a
    step was the stall).  Raises TypeError like ``list.sort`` (the caller's
    mixed-type fallback)."""
    import gc
    if len(lst) <= run:
        lst.sort()
        return lst

    runs = []
    for i in range(0, len(lst), run):
        was = gc.isenabled()
        gc.disable()
        try:
            r = lst[i : i + run]
            r.sort()
        finally:
            if was:
                gc.enable()
        runs.append(r)
        await asyncio.sleep(0)
    out: list = []
    merged = heapq.merge(*runs)
    while True:
        was = gc.isenabled()
        gc.disable()
        try:
            part = list(itertools.islice(merged, slice_))
            out.extend(part)
        finally:
            if was:
                gc.enable()
        if not part:
            break
        await asyncio.sleep(0)
    return out


# ``_async_exit_batch_mode``: changes / positions / runs per slice of a merge,
# and the pause after each slice (a timer, not ``sleep(0)``: work that became
# ready meanwhile runs before the next slice).
_MERGE_STEP = 2_048
_MERGE_PAUSE_S = 0.0005


async def _merge_yielding(store, name: str, changed: dict):
    """``store.merged_sorted_list(name, changed)`` with a loop turn between
    its slices (``iter_merged_sorted_list``)."""
    return await _run_list_yielding(
        store, name, store.iter_merged_sorted_list(name, changed, _MERGE_STEP))


async def _filter_yielding(store, name: str, changed):
    """``iter_filtered_sorted_list`` with a loop turn between its slices."""
    return await _run_list_yielding(
        store, name, store.iter_filtered_sorted_list(name, changed, _MERGE_STEP))


async def _run_list_yielding(store, name: str, gen):
    """Run a sorted-list generator of the store to its end (its result) with
    a loop turn between its slices.  The cyclic GC is paused while the new
    list is assembled, and the young generations are collected once it is
    complete: every collection that holds the new n-entry list walks all of
    it (~14 ms at 680K entries) — left to the automatic ones, the half-built
    list was walked again and again and several finished ones in one
    generation-1 pass (a ~70 ms stall).  (Paused from the generator's
    ``ASSEMBLE`` on: the new entries are made with the GC running, its young
    passes untracking their tuples a few thousand at a time.)"""
    import gc
    from soniqboom.core.store import ASSEMBLE
    was = gc.isenabled()
    paused = False
    try:
        while True:
            if next(gen) is ASSEMBLE and was:
                gc.disable()
                paused = True
            await asyncio.sleep(_MERGE_PAUSE_S)
    except StopIteration as stop:
        result = stop.value
    finally:
        if paused:
            gc.enable()
    if paused and result is not None and result is not getattr(store, name):
        await asyncio.sleep(_MERGE_PAUSE_S)    # (not in the last slice's block)
        gc.collect(1)
    return result


async def _build_lists_yielding(store, names) -> dict:
    """The sorted lists ``names`` built anew from every track (unsorted —
    the caller sorts them), 5,000 tracks per loop turn, the cyclic GC paused
    in each chunk (the tuples are acyclic)."""
    import gc
    from soniqboom.core.store import _SORTED_SPECS
    specs = [(name, _SORTED_SPECS[name][1], []) for name in names]
    tracks = store._tracks
    ids = list(tracks)
    for i in range(0, len(ids), 5_000):
        was = gc.isenabled()
        gc.disable()
        try:
            for tid in ids[i:i + 5_000]:
                t = tracks.get(tid)
                if t is None:
                    continue
                for _name, value, out in specs:
                    v = value(t)
                    if v is not None:
                        out.append((v, tid))
        finally:
            if was:
                gc.enable()
        await asyncio.sleep(_MERGE_PAUSE_S)
    return {name: out for name, _value, out in specs}


async def _async_exit_batch_mode(store) -> None:
    """Exit batch mode with yield points between sorted-index rebuilds.

    ``_rebuild_sorted_indexes`` is O(n log n) and freezes the event loop for
    hundreds of milliseconds on large libraries.  By splitting the work into
    slices with loop turns between them, HTTP requests can be served in the
    gaps.  Only the lists marked dirty (``store._dirty_sorted``) are touched:
    the tracks the batch added, removed or re-keyed are merged into each of
    them (``_merge_yielding``); a list past the merge cap, or one the merge
    found out of step, is built anew from every track (``_build_lists_yielding``)
    — every list in one pass when all of them are (a first scan).

    Keep ``_batch_mode = True`` until the freshly-built lists are assigned —
    if we flipped to False first, any ``_index_track`` running concurrently
    during the ``await asyncio.sleep(0)`` points would have written into the
    OLD ``_sorted_*`` lists, only for the rebuilt lists to overwrite them.
    """
    # Reference-counted exit: only the OUTERMOST batch section rebuilds.  The
    # decrement + depth check run synchronously (no await between) so a
    # concurrent scan commit can't race the counter; a nested exit just unwinds
    # one level and leaves the outer section's deferred rebuild intact.
    store._batch_depth -= 1
    if store._batch_depth > 0:
        return
    store._batch_depth = 0
    if not store._dirty_sorted:
        store._batch_mode = False
        return

    # The numeric lists' value functions are the single source of truth for
    # their keys (year collapse, no-value key) — keeps this async/yielding
    # rebuild aligned with TrackStore._index_track and the in-line
    # _rebuild_sorted_indexes path.
    from soniqboom.core.store import (SORTED_LISTS, _game_fold_value, _lex_key_shared,
                                      _year_value, _added_value, _duration_value,
                                      _bpm_value)
    from soniqboom.core.data import _rebuild_lock_for_loop

    EMPTY_SORT_KEY = "\uffff"
    _numeric = frozenset(SORTED_LISTS[:5])
    try:
        # Serialize the actual rebuild against every OTHER index rebuild —
        # concurrent scan-commit exits AND data.rebuild_indexes — under the
        # shared rebuild lock.  The reference count alone can NOT serialize the
        # yielding rebuilds: two non-nested exits can each reach depth 0 and
        # rebuild concurrently off different snapshots, and a slow/stale one
        # could assign LAST and drop the fresher one's tracks (with
        # _sorted_dirty cleared → no repair).  Holding the lock makes rebuilds
        # run one-at-a-time; re-reading _tracks FRESH inside the lock plus a
        # _mutation_seq / _duration_seq generation guard (retry if a track write
        # lands during the build) guarantees the assigned lists match the live
        # track set.
        async with _rebuild_lock_for_loop():
            for _attempt in range(6):
                plan = store.sorted_rebuild_plan()
                if not plan:
                    # A prior lock holder already rebuilt everything up to date.
                    break
                names = frozenset(plan)
                # Duration-only writes (a render / probe backfill) bump only
                # ``_duration_seq`` but still re-key ``_sorted_duration``.
                gen0 = (store._mutation_seq, getattr(store, "_duration_seq", 0))
                built: dict[str, list] = {}         # (not yet sorted)
                merged: dict[str, list] = {}        # (sorted already)
                full = len(names) == len(SORTED_LISTS) and all(v is None for v in plan.values())
                if full:
                    # Build ALL sorted lists (numeric, lexical, the ``game:``
                    # fold side lists) in one pass, mirroring
                    # TrackStore._index_track / _rebuild_sorted_indexes exactly
                    # so this async rebuild produces byte-identical indexes.
                    year, added, added_primary, dur, bpm = [], [], [], [], []
                    title, artist_s, album_artist_s, album_s, fmt = [], [], [], [], []
                    title_fold = []
                    # Snapshot + chunks with yields (the build loop alone was ~2 s
                    # at 263K); a write landing meanwhile fails the generation
                    # guard below and the pass is retried.
                    _tracks = store._tracks
                    _snap = list(_tracks)
                    import gc as _gc
                    for _ci in range(0, len(_snap), 5_000):
                        if _ci:
                            await asyncio.sleep(0)
                        # GC paused per chunk: a full collection landing in one
                        # (the build allocates ~3M acyclic tuples) was the stall.
                        _was_gc = _gc.isenabled()
                        _gc.disable()
                        try:
                            for tid in _snap[_ci:_ci + 5_000]:
                                t = _tracks.get(tid)
                                if t is None:
                                    continue
                                year.append((_year_value(t), tid))
                                a = _added_value(t)
                                added.append((a, tid))
                                if t.get("is_duplicate_primary", True):
                                    added_primary.append((a, tid))
                                dur.append((_duration_value(t), tid))
                                bpm.append((_bpm_value(t), tid))
                                title.append(         ((t.get("title")        or "").strip().lower() or EMPTY_SORT_KEY, tid))
                                artist_s.append(      (_lex_key_shared(t.get("artist")),       tid))
                                album_artist_s.append((_lex_key_shared(t.get("album_artist")), tid))
                                album_s.append(       (_lex_key_shared(t.get("album")),        tid))
                                fmt.append(           (_lex_key_shared(t.get("format")),       tid))
                                tf = _game_fold_value(t.get("title"))
                                if tf is not None:
                                    title_fold.append((tf, tid))
                        finally:
                            if _was_gc:
                                _gc.enable()

                    # In ``SORTED_LISTS`` order (store._SORTED_SPECS).
                    built = dict(zip(SORTED_LISTS, (year, added, added_primary, dur, bpm,
                                                    title, artist_s, album_artist_s,
                                                    album_s, fmt, title_fold)))
                else:
                    # The tracks the batch added, removed or re-keyed, merged
                    # into each list around its untouched entries
                    # (``iter_merged_sorted_list``, in slices with a loop
                    # turn after each), a list none of them moved kept as it
                    # is.  A list past the merge cap — or one the merge found
                    # out of step with its recorded keys — is built anew from
                    # every track, in chunks, and sorted with yields.
                    anew: list[str] = []
                    cap = store.sorted_merge_cap()
                    for name in SORTED_LISTS:
                        if name not in names:
                            continue
                        lst = None
                        if plan[name] is not None:
                            if len(plan[name]) <= cap:
                                lst = await _merge_yielding(store, name, plan[name])
                            if lst is None:
                                # (many re-keyed, or the merge found the list
                                # out of step: every entry of those tracks
                                # replaced, the others' kept)
                                lst = await _filter_yielding(store, name, plan[name])
                        if lst is None:
                            anew.append(name)
                        elif lst is not getattr(store, name):
                            merged[name] = lst
                    if anew:
                        built.update(await _build_lists_yielding(store, anew))
                await asyncio.sleep(0)

                # Sort each list separately, yielding between them.  ALL sorts
                # are TypeError-guarded so a stray mixed-type key can never abort
                # the rebuild mid-flight and strand the store in batch mode.
                for name, lst in list(built.items()):
                    try:
                        built[name] = await _sort_yielding(lst)
                        continue
                    except TypeError:
                        if name in _numeric:
                            for i, (val, tid) in enumerate(lst):
                                try:
                                    lst[i] = (float(val), tid)
                                except (ValueError, TypeError, OverflowError):
                                    lst[i] = (0.0, tid)
                            lst.sort()
                        else:
                            lst.sort(key=lambda kv: (str(kv[0]), kv[1]))
                    await asyncio.sleep(0)

                # Generation guard: if any track-set/field write landed while we
                # were building+sorting (the yield points above), our snapshot is
                # stale — DON'T assign it; loop and rebuild from the fresh set.
                # (Play/rating and cover-art-only writes deliberately don't bump
                # _mutation_seq, and touch no sorted list, so they don't force
                # needless retries.)
                if (store._mutation_seq, getattr(store, "_duration_seq", 0)) != gen0:
                    continue
                built.update(merged)
                _replaced = [getattr(store, name) for name in built]
                for name, lst in built.items():
                    setattr(store, name, lst)
                store._sorted_rebuilt(names)
                log.log(logging.INFO if full else logging.DEBUG,
                        "Sorted indexes rebuilt: %s",
                        ", ".join(f"{n[len('_sorted_'):]} {len(lst)}"
                                  for n, lst in built.items()) or "(none moved)")
                # Free the replaced lists one per yield (all at once was a
                # ~0.2 s deallocation stall) — one held nowhere else a slice
                # at a time: the entries only it still holds (a rebuilt
                # list's every tuple) go with it, ~0.3 s for 680K at once.
                for _i in range(len(_replaced)):
                    _old = _replaced[_i]
                    _replaced[_i] = None
                    if _old is not None and sys.getrefcount(_old) <= 2:
                        while _old:
                            del _old[-8_192:]
                            await asyncio.sleep(0)
                    _old = None
                    await asyncio.sleep(0)
            if store._dirty_sorted:
                # Every yielding pass raced a concurrent write (pathological
                # continuous writer).  One atomic synchronous rebuild under the
                # lock — no yields means no write can interleave — guarantees the
                # sorted indexes match the live set with no further race.
                store._rebuild_sorted_indexes(set(store._dirty_sorted))
                store._sorted_dirty = False
                log.warning("Sorted rebuild raced concurrent writes; did one atomic sync pass")
    finally:
        # Never leave the store stranded in batch mode (a raise, a shielded
        # cancellation, or lock acquisition failing must all clear it).
        if store._batch_depth == 0:
            store._batch_mode = False
    # A large commit (a first scan, a full rescan) grew the long-lived heap:
    # freeze it so the cyclic GC stops re-walking the library.  The collect
    # only walks objects not frozen before, so it costs in proportion to the
    # delta — once per large commit, not on every gen-2 pass afterwards.
    if store._batch_depth == 0:
        from soniqboom.core.store import FREEZE_AFTER_UPSERTS, freeze_long_lived_heap
        if getattr(store, "_upserts_since_freeze", 0) >= FREEZE_AFTER_UPSERTS:
            store._upserts_since_freeze = 0
            freeze_long_lived_heap("a large scan commit")


def _compute_duplicates_in_process(all_tracks: list[dict]) -> dict:
    """Runs in a **subprocess** (own GIL) — no event-loop starvation."""
    from soniqboom.core.duplicates import compute_duplicate_groups
    return compute_duplicate_groups(all_tracks)


class _DupRun(_PoolRunner):
    """The full duplicate grouping (one job) in a pool that outlives its
    worker crashing: run again alone in a new pool; a job that kills its
    worker there, or pools that keep dying, leave ``error`` set."""

    name = "Duplicate-grouping"
    noun = "job(s)"

    def __init__(self, all_tracks: list[dict]) -> None:
        super().__init__(1, stuck_s=None)
        self._job: list | None = [all_tracks]
        self.annotations: dict = {}
        self.error: "BaseException | str | None" = None

    async def take(self):
        if self.requeue:
            return [self.requeue.popleft()]
        job, self._job = self._job, None
        return job

    def job(self, items, alone=False):
        return _compute_duplicates_in_process, (items[0],)

    async def done(self, items, fut):
        self.annotations = fut.result()
        return []

    async def failed(self, items, exc):
        self.error = exc

    async def culprit(self, item, kind, exc):
        self.error = ("it hung its worker" if kind == "hang"
                      else f"it killed its worker ({exc})")

    async def lost(self, items, why):
        self.error = f"no worker could run it ({why})"

    def drain(self):
        job, self._job = self._job, None
        return job or []


async def duplicate_grouping_input(store) -> list[dict]:
    """What the full duplicate grouping (``compute_duplicate_groups``) is
    given: the fields it reads of every track, copied in chunks with yields
    (the whole-track copy stalled the loop ~0.4 s and doubled the pickle)."""
    snap = list(store._tracks.values())
    all_tracks: list[dict] = []
    from soniqboom.core import source_twins
    from soniqboom.core.catalogue import is_catalogue_path
    for i in range(0, len(snap), 20_000):
        # Catalogue tracks (core/catalogue.py) are never grouped — but a tune
        # that is a library file (its twin, core/source_twins.py) joins it, and
        # one still annotated from an earlier group (no longer a twin) is
        # annotated again on its own.  Marked ``online``: the worker can't
        # tell a catalogue path.
        for t in snap[i : i + 20_000]:
            if not is_catalogue_path(t.get("path")):
                all_tracks.append({k: t.get(k) for k in _DUP_INPUT_FIELDS})
            elif (own := source_twins.own_of(t.get("id"))) is not None:
                all_tracks.append({**{k: t.get(k) for k in _DUP_INPUT_FIELDS},
                                   "twin_of": own, "online": True})
            elif (t.get("duplicate_group_id") is not None
                    or t.get("is_duplicate_primary") is False):
                all_tracks.append({**{k: t.get(k) for k in _DUP_INPUT_FIELDS}, "online": True})
        await asyncio.sleep(0)
    return all_tracks


async def _run_duplicate_detection_async() -> int:
    """Detect duplicates: heavy compute in a subprocess, apply in batches.
    Returns how many tracks' annotation changed."""
    store = get_store()
    _drop_dup_key_index(store)          # (it runs for changes no delta holds)
    if not store._tracks:
        return 0
    all_tracks = await duplicate_grouping_input(store)

    # Run the CPU-heavy algorithm in its own process (separate GIL), on the
    # scan pools' recovery machinery: a worker that crashes is replaced (and
    # the job run again alone) instead of failing the pass.  No hang limit —
    # a big library's grouping takes minutes.
    run = _DupRun(all_tracks)
    try:
        await run.run()
    finally:
        _release_pool(run.executor)
    if run.error is not None:
        raise RuntimeError(f"duplicate grouping failed: {run.error}")
    annotations = run.annotations

    updated = await _apply_duplicate_annotations(annotations)
    dup_count = sum(1 for a in annotations.values() if a["duplicate_group_id"] is not None)
    log.info("Duplicate detection: annotated %d tracks (%d in duplicate groups)", updated, dup_count)
    return updated


async def _refresh_browse_after_commit(store, old_versions: "dict[str, dict | None]") -> None:
    """Folder-browse caches are validated by track COUNT / folder mtime, which
    an in-place re-tag doesn't move: re-shape the re-extracted rows in place,
    and patch the per-root listing where tracks came or went
    (``fstree.patch_scan_root_rows``; an out-of-step entry is dropped) — a
    track whose ``scan_root_hash`` changed (nested roots) goes out of its old
    root's listing and into its new one's, rather than being re-shaped in a
    listing that doesn't hold it (which dropped every browse cache); then it
    is re-shaped there like the others (``refresh_album_caches``: the
    aggregations and the folder metadata listings holding it).  Run
    after a local scan's commit, a folder click's refresh, and each flush and
    the ghost purge of a network share's scan, inside their ``root_commit``."""
    try:
        from soniqboom.api import fstree
        from soniqboom.core.folder_album import _drop_browse_disk_cache, refresh_album_caches
        existing: list[str] = []
        added: dict[str, list[dict]] = {}
        removed: dict[str, set[str]] = {}
        for tid, old in old_versions.items():
            new = store._tracks.get(tid)
            if (old is not None and new is not None and old.get("scan_root_hash")
                    and new.get("scan_root_hash")
                    and old.get("scan_root_hash") != new.get("scan_root_hash")):
                removed.setdefault(old["scan_root_hash"], set()).add(old.get("path") or "")
                added.setdefault(new["scan_root_hash"], []).append(new)
                existing.append(tid)        # (its new row, once patched in: re-shaped there)
            elif old is not None and new is not None:
                existing.append(tid)
            elif new is not None and new.get("scan_root_hash"):
                added.setdefault(new["scan_root_hash"], []).append(new)
            elif old is not None and old.get("scan_root_hash"):
                removed.setdefault(old["scan_root_hash"], set()).add(old.get("path") or "")
        from soniqboom.core.folder_album import mark_browse_disk_stale
        same_count_change = False
        changed_roots = set(added) | set(removed)
        for h in changed_roots:
            n_in, n_out = len(added.get(h, ())), len(removed.get(h, ()))
            same_count_change = same_count_change or (n_in == n_out and n_in > 0)
            if not await fstree.patch_scan_root_rows(
                    h, removed.get(h, set()), added.get(h, []),
                    len(store._tag_scan_root_hash.get(h, ()))):
                fstree.invalidate_scan_root(h)
            await asyncio.sleep(0)
        if same_count_change:
            # the on-disk copy is validated by track count only: a same-count
            # change would restore stale rows at boot
            _drop_browse_disk_cache()
        elif changed_roots:
            # count moved (the disk copy invalidates itself at boot); the
            # in-memory rows are current, so a graceful shutdown re-saves them
            mark_browse_disk_stale()
        if existing:
            await refresh_album_caches(existing)
    except Exception:                                   # noqa: BLE001
        # Rows it didn't get to would be served as they were (their counts
        # match): the indexes of the roots it was refreshing and the on-disk
        # browse copy are dropped instead — the next listing builds them from
        # the store.
        log.debug("browse cache refresh after commit failed: dropping its roots",
                  exc_info=True)
        try:
            from soniqboom.api import fstree as _fs
            from soniqboom.core.folder_album import _drop_browse_disk_cache as _drop_disk
            for h in {(t or {}).get("scan_root_hash")
                      for tid, old in old_versions.items()
                      for t in (old, store._tracks.get(tid))} - {None, ""}:
                _fs.invalidate_scan_root(h)
            _drop_disk()
        except Exception:                               # noqa: BLE001
            log.debug("dropping the browse caches failed", exc_info=True)


async def _apply_duplicate_annotations(annotations: dict) -> int:
    """Write duplicate annotations, skipping unchanged ones; returns how many
    tracks changed (their folder-browse rows are refreshed: folder dedup reads
    the flags)."""
    store = get_store()
    _touched: list[str] = []
    # Apply annotations in batches with yield points.  Two anti-bloat
    # measures, both load-bearing on a 170K-track library:
    #   1. SKIP tracks whose annotation is UNCHANGED.  This pass runs at
    #      scan-end AND at shutdown; the shutdown run almost always finds the
    #      annotations already current (the last scan set them), so without
    #      this guard it rewrites all ~170K tracks for nothing — a 170K-entry
    #      AOF that the merger (SIGKILLed at shutdown) never truncates, which
    #      then makes the *next* startup's AOF replay pathological.
    #   2. Use the BATCHED writer (one AOF record per batch, not one per
    #      track) for the tracks that genuinely changed.
    items = list(annotations.items())
    APPLY_BATCH = 200
    updated = 0
    for i in range(0, len(items), APPLY_BATCH):
        batch = items[i : i + APPLY_BATCH]
        changed: list[tuple[str, dict]] = []
        for tid, ann in batch:
            new_fields = {
                "duplicate_group_id": ann["duplicate_group_id"],
                "format_score": ann["format_score"],
                "is_duplicate_primary": ann["is_duplicate_primary"],
            }
            cur = store.get_track(tid)
            if cur is not None and all(cur.get(k) == v for k, v in new_fields.items()):
                continue  # unchanged → no store mutation, no AOF entry
            changed.append((tid, new_fields))
        if changed:
            updated += store.update_track_fields_batch(changed)
            _touched.extend(tid for tid, _f in changed)
        await asyncio.sleep(0)
    if _touched:
        try:
            from soniqboom.core.folder_album import refresh_album_caches
            await refresh_album_caches(_touched)
        except Exception:                               # noqa: BLE001 — cosmetic
            log.debug("browse cache refresh after re-grouping failed", exc_info=True)
    return updated


# ── Main scan coroutine ────────────────────────────────────────────────────────

def _is_container_name(path: str) -> bool:
    """Names whose tracks are ``<file>::<member>`` — the containers
    ``_find_audio_files`` opens (ZIP, LHA/LZH, disk images): their track ids
    can't be derived from the path alone."""
    from soniqboom.core import diskimage
    lower = path.lower()
    return lower.endswith((".zip", ".lha", ".lzh")) or diskimage.is_disk_image(lower)


class _FolderPaths:
    """Sorted paths of every folder that holds tracks, kept in step with the
    store's per-folder index (``_tag_dir_hash``) by diffing its keys on each
    use — a scoped scan finds the folders under a changed path by binary
    search instead of visiting every folder of the library.  A folder's path
    comes from one of its tracks, never from ``_hash_lookups`` (persisted
    only by the clean-shutdown snapshot, and written from a worker thread)."""

    def __init__(self) -> None:
        self.by_hash: dict[str, str] = {}
        self.sorted: list[str] = []

    def sync(self, store) -> list[str]:
        import bisect
        import os
        cur = store._tag_dir_hash
        for h in self.by_hash.keys() - cur.keys():
            p = self.by_hash.pop(h)
            i = bisect.bisect_left(self.sorted, p)
            if i < len(self.sorted) and self.sorted[i] == p:
                del self.sorted[i]
        added = cur.keys() - self.by_hash.keys()
        if added:
            tracks = store._tracks
            fresh: list[str] = []
            for h in added:
                for tid in cur[h]:
                    t = tracks.get(tid)
                    if t is not None:
                        p = os.path.dirname((t.get("path") or "").split("::", 1)[0])
                        self.by_hash[h] = p
                        fresh.append(p)
                        break
            if len(fresh) > 64:
                self.sorted.extend(fresh)
                self.sorted.sort()
            else:
                for p in fresh:
                    bisect.insort(self.sorted, p)
        return self.sorted

    async def sync_sliced(self, store) -> list[str]:
        """``sync``, with a big first build done in slices of the loop (the
        folders of a 263K-track library took ~40 ms in one go).  The list is
        sorted at every yield, so a ``sync`` meanwhile finds it whole."""
        import os
        cur = store._tag_dir_hash
        todo = ([h for h in cur.keys() if h not in self.by_hash]
                if len(cur) - len(self.by_hash) > 2048 else ())
        if len(todo) > 2048:
            from soniqboom.core.modland_catalog import _SLICE_S
            fresh: list[str] = []
            t0 = time.perf_counter()
            for h in todo:
                ids = cur.get(h)
                if ids and h not in self.by_hash:
                    tracks = store._tracks
                    for tid in ids:
                        t = tracks.get(tid)
                        if t is not None:
                            p = os.path.dirname((t.get("path") or "").split("::", 1)[0])
                            self.by_hash[h] = p
                            fresh.append(p)
                            break
                if time.perf_counter() - t0 >= _SLICE_S:
                    self.sorted.extend(fresh)
                    self.sorted.sort()
                    fresh = []
                    await asyncio.sleep(0)
                    t0 = time.perf_counter()
            self.sorted.extend(fresh)
            self.sorted.sort()
        return self.sync(store)


_folder_paths = _FolderPaths()


def _scoped_track_ids(store, root: str, scoped: frozenset[str]) -> set[str]:
    """Ids of the root's tracks that live under a SCOPED scan's changed paths
    (a changed path may be a file — incl. an archive, whose members are
    ``<archive>::<member>`` — or a folder, possibly deleted).

    Touches only the folders that can hold such tracks: a changed file's own
    folder, and every known folder at or under a changed path (found by
    binary search in ``_folder_paths``)."""
    import bisect
    import os
    from soniqboom.core.data import path_hash
    sep = os.sep
    root = root.rstrip(sep) or sep
    scoped_set = set(scoped)
    rootlen = len(root)

    def _under(p: str) -> bool:
        while len(p) > rootlen:
            if p in scoped_set:
                return True
            p = os.path.dirname(p)
        return False

    folders = _folder_paths.sync(store)
    dirs: set[str] = set()
    out: set[str] = set()
    tracks = store._tracks
    for sp in scoped_set:
        # A plain file (not an archive, not a known folder): its only track is
        # uuid5(path) — no need to visit a folder of thousands.
        if (not _is_container_name(sp)
                and path_hash(sp) not in store._tag_dir_hash):
            tid = str(uuid.uuid5(uuid.NAMESPACE_URL, sp))
            if tid in tracks:
                out.add(tid)
            pre = sp.rstrip(sep) + sep
            i = bisect.bisect_left(folders, pre)
            if not (i < len(folders) and folders[i].startswith(pre)):
                continue                        # nothing below it either
        dirs.add(os.path.dirname(sp))
        dirs.add(sp)
        pre = sp.rstrip(sep) + sep
        i = bisect.bisect_left(folders, pre)
        while i < len(folders) and folders[i].startswith(pre):
            dirs.add(folders[i])
            i += 1
    root_ids = store._tag_scan_root_hash.get(path_hash(root), ())   # live set, not a copy
    out = {tid for tid in out if tid in root_ids}
    for d in dirs:
        for tid in store._tag_dir_hash.get(path_hash(d), ()):
            if tid not in root_ids:
                continue
            t = tracks.get(tid)
            if t is None:
                continue
            b = (t.get("path") or "").split("::", 1)[0]
            if b in scoped_set or _under(os.path.dirname(b)):
                out.add(tid)
    return out


# Fields a re-extraction never produces but a stored track carries on: kept
# across a re-extract (and ignored when deciding whether the file changed).
_KEEP_ON_REEXTRACT = ("added_at", "duplicate_group_id", "format_score", "is_duplicate_primary")
_REEXTRACT_VOLATILE = frozenset(_KEEP_ON_REEXTRACT) | {"mtime", "file_size"}
# Fields a later pass writes onto a stored track — art found for it, a rendered
# / probed / HVSC duration, STIL + tune lengths, a playback-detected defect,
# the default tune, content hashes.  A fresh extract differs from them without
# the file having changed, so while the file is the same (size, and hash when
# both sides have one) they don't count as a change — unless the stored track
# has no value at all and the extract has one (a checksum an older build
# didn't compute): that is new information and is written.
_POST_SCAN_FIELDS = frozenset(("cover_art", "duration", "duration_rev", "stil", "hvsc_lengths",
                               "subsongs", "start_subsong", "default_subsong",
                               "sid_md5", "file_md5", "loudness", "loudness_source", "loudness_v",
                               "tune_slots"))
# Post-scan fields whose 0 is a real value (a tune index, a render revision), not "unset".
_POST_SCAN_INDEX_FIELDS = frozenset(("start_subsong", "default_subsong", "duration_rev"))
_SMALL_COMMIT = 2500     # commit deltas up to this size merge into the live sorted indexes
_DRILL_WRITE_CHUNK = 25  # folder-click refresh: rows per store write (a loop turn after each)
_DUP_INPUT_FIELDS = ("id", "title", "artist", "album_artist", "duration", "format",
                     "bitrate", "added_at", "path")   # what compute_duplicate_groups reads
_DUP_INCR_MAX = 20_000   # deltas up to this size re-group duplicates incrementally


def _same_track_content(old: dict, new: dict) -> bool:
    """Would upserting the freshly-extracted ``new`` leave the stored ``old``
    unchanged apart from mtime/size?  Compared after the upsert's own
    enrichment carry-over, over the union of both key sets (a field only the
    stored track has would be dropped by the upsert — that is a change; a
    field the stored track predates, extracted empty, is not)."""
    from soniqboom.core.store import _carry_enrichment, same_file_version
    cand = dict(new)
    _carry_enrichment(old, cand)
    same_file = same_file_version(old, new)
    for k in cand.keys() | old.keys():
        if k in _REEXTRACT_VOLATILE or old.get(k) == cand.get(k):
            continue
        if k not in old and cand[k] in (None, ""):
            continue
        if same_file and k in _POST_SCAN_FIELDS and (
                old.get(k) or (k in _POST_SCAN_INDEX_FIELDS and old.get(k) is not None)):
            continue
        return False
    return True


def _classify_reextract(store, td: dict) -> "tuple[dict | None, dict | None]":
    """A freshly extracted track ``td`` against the stored one — what every
    commit of re-read files (a scan's, a share's freshness scan, a folder
    click's refresh) writes for it.  Returns ``(stored track or None, patch)``:
    ``patch`` is the mtime / size refresh of a file whose metadata is
    unchanged (``_same_track_content`` — no re-index, not a library change);
    None means ``td`` is to be upserted, and a re-extract of a stored track
    then keeps its ``_KEEP_ON_REEXTRACT`` fields (``added_at``: it is not a
    new track; the duplicate annotation, re-grouped after the commit)."""
    old = store._tracks.get(td["id"])
    if old is not None and _same_track_content(old, td):
        return old, {"mtime": td.get("mtime"), "file_size": td.get("file_size")}
    if old is not None:
        for k in _KEEP_ON_REEXTRACT:
            if k in old:
                td[k] = old[k]
    return old, None


def _bucket_spans(lst: list, b: int) -> "list[tuple[int, int]]":
    """The index ranges of ``_sorted_duration`` (``lst``) holding duplicate
    duration bucket ``b``'s tracks: ``[5b, 5b + 5)`` — for bucket 0 every key
    under 5 (a negative length too) and the unknown lengths, keyed
    ``_NO_VALUE_KEY`` past every bucket."""
    import bisect
    if b <= 0:
        from soniqboom.core.store import _NO_VALUE_KEY
        return [(0, bisect.bisect_left(lst, (5,))),
                (bisect.bisect_left(lst, (_NO_VALUE_KEY,)), len(lst))]
    return [(bisect.bisect_left(lst, (5 * b,)), bisect.bisect_left(lst, (5 * (b + 1),)))]


def _span_bucket(t: dict) -> int:
    """The bucket whose ``_bucket_spans`` hold stored track ``t``."""
    from soniqboom.core.store import _NO_VALUE_KEY, _duration_value
    v = _duration_value(t)
    return 0 if v == _NO_VALUE_KEY or v < 5 else int(v // 5)


class _DupKeyIndex:
    """The duplicate-group keys (``duplicates.group_key_for``) of the store's
    tracks, filed by duration bucket and by key, for the incremental
    re-grouping: a key's members are read here instead of normalising every
    track of its bucket.  Built lazily, one bucket the first time a re-group
    needs it (nothing on the startup / commit path), then kept current by
    the re-groups' deltas (every duplicate-relevant write is in one:
    ``TrackStore._note_dup_dirty``).  Each entry keeps the fields its key was
    computed from — a member whose fields moved anyway is re-filed when read
    — and a bucket whose filed count differs from its span in
    ``_sorted_duration`` (a write that was never recorded: a collection
    tune's) is filed again from that span.  Dropped by a full pass (it runs
    for changes no delta holds), for another library (``_tracks`` replaced)
    and when the catalogue roots change (what a path means).  Not followed:
    a key change nothing records — a path-only rewrite of a stored id, a
    path that turns catalogue through a share's sources — until a full pass
    (a new grouping revision, a big change, POST recompute)."""

    def __init__(self, tracks: dict, gen: int) -> None:
        from soniqboom.core.duplicates import group_key_for
        self._key_of = group_key_for
        self.tracks = tracks
        self.gen = gen
        self.filed: dict[str, tuple] = {}           # tid → (inputs, bucket, key)
        self.by_bucket: dict[int, set[str]] = {}
        self.by_key: dict[str, set[str]] = {}
        self.built: set[int] = set()

    def file(self, tid: str, t: "dict | None", b: "int | None" = None) -> str:
        """File ``tid`` (stored track ``t``; None: gone) under its current
        bucket (``b`` when the caller read it from that bucket's span) and
        key; returns the key ("" ungrouped)."""
        entry = self.filed.get(tid)
        if t is None:
            if entry is not None:
                self._unfile(tid, entry)
            return ""
        inp = (t.get("title"), t.get("artist"), t.get("album_artist"), t.get("duration"),
               t.get("path"))
        key = None
        if entry is not None:
            if entry[0] == inp:
                if b is None or entry[1] == b:
                    return entry[2]
                key = entry[2]          # (the same key, read from another bucket's span)
            self._unfile(tid, entry)
        if key is None:
            key = self._key_of(t)
        if b is None:
            b = _span_bucket(t)
        self.filed[tid] = (inp, b, key)
        self.by_bucket.setdefault(b, set()).add(tid)
        if key:
            self.by_key.setdefault(key, set()).add(tid)
        return key

    def _unfile(self, tid: str, entry: tuple) -> None:
        del self.filed[tid]
        _inp, b, key = entry
        ids = self.by_bucket.get(b)
        if ids is not None:
            ids.discard(tid)
        if key:
            ids = self.by_key.get(key)
            if ids is not None:
                ids.discard(tid)
                if not ids:
                    del self.by_key[key]

    async def ensure_bucket(self, lst: list, b: int) -> int:
        """File bucket ``b`` from its span when it never was, or its count
        no longer matches; returns the tracks visited."""
        spans = _bucket_spans(lst, b)
        have = self.by_bucket.get(b, set())
        if b in self.built and len(have) == sum(hi - lo for lo, hi in spans):
            return 0
        span_ids = [tid for lo, hi in spans for _d, tid in lst[lo:hi]]
        for tid in have - set(span_ids):
            self._unfile(tid, self.filed[tid])
        tracks = self.tracks
        for i, tid in enumerate(span_ids, 1):
            self.file(tid, tracks.get(tid), b)
            if i % 1000 == 0:
                await asyncio.sleep(0)
        self.built.add(b)
        return len(span_ids)


def _dup_key_index(store) -> _DupKeyIndex:
    from soniqboom.core import catalogue
    idx = getattr(store, "_dup_key_index", None)
    if idx is None or idx.tracks is not store._tracks or idx.gen != catalogue._gen:
        idx = store._dup_key_index = _DupKeyIndex(store._tracks, catalogue._gen)
    return idx


def _drop_dup_key_index(store) -> None:
    store._dup_key_index = None


async def _run_duplicate_detection_incremental(delta: "dict[str, dict | None]") -> bool:
    """Re-group only the duplicate groups a small commit can have touched.

    A group key is title | artist | 5-second duration bucket, so the only
    groups whose membership can change are the old and new keys of the
    changed / removed tracks.  Their members are read from the key index
    (``_DupKeyIndex``: filed per bucket of the maintained duration index the
    first time one is needed) and re-annotated with the same
    ``compute_duplicate_groups`` the full pass uses.  Returns False (caller
    runs the full pass) when the duration index is mid-rebuild."""
    from soniqboom.core.duplicates import (compute_duplicate_groups, group_key_for,
                                           key_duration_bucket)
    store = get_store()
    if store._batch_mode or "_sorted_duration" in store._dirty_sorted:
        return False
    from soniqboom.core import source_twins
    from soniqboom.core.catalogue import is_catalogue_path
    idx = _dup_key_index(store)
    tracks = store._tracks
    keys: set[str] = set()
    untitled: set[str] = set()
    tunes: set[str] = set()             # online-collection tunes: twins, or no longer
    for tid, old in delta.items():
        if old is not None and not is_catalogue_path(old.get("path")):
            k = group_key_for(old)      # (its earlier values: never filed)
            if k:
                keys.add(k)
        cur = tracks.get(tid)
        k = idx.file(tid, cur)          # (the index follows every change)
        if cur is not None and is_catalogue_path(cur.get("path")):
            tunes.add(tid)
            own_id = source_twins.own_of(tid) or ""
            own = tracks.get(own_id)
            if own is not None:
                k = idx.file(own_id, own)
                if k:
                    keys.add(k)
                else:
                    untitled.add(own_id)
        elif cur is not None:
            if k:
                keys.add(k)
            else:
                untitled.add(tid)
    seen = 0
    lst = store._sorted_duration
    # (a negative length's bucket is below 0: its tracks are in bucket 0's span)
    for b in sorted({max(0, key_duration_bucket(k)) for k in keys}):
        seen += await idx.ensure_bucket(lst, b)
    members: dict[str, dict] = {}
    for k in keys:
        for tid in list(idx.by_key.get(k, ())):
            t = tracks.get(tid)
            if t is not None and idx.file(tid, t) == k:
                members[tid] = t
    for tid in untitled:
        t = tracks.get(tid)
        if t is not None:
            members[tid] = t
    # The twins of the library files re-grouped here go with them; a tune that
    # stopped being a twin is re-annotated on its own (no group).
    rows = list(members.values())
    for own_id in list(members):
        for cid in source_twins.twins_of(own_id):
            t = tracks.get(cid)
            if t is not None and cid not in tunes:
                rows.append({**t, "twin_of": own_id, "online": True})
    for cid in tunes:
        t = tracks.get(cid)
        if t is None:
            continue
        own = source_twins.own_of(cid)
        rows.append({**t, "twin_of": own, "online": True} if own in members
                    else {**t, "online": True})
    annotations = compute_duplicate_groups(rows)
    updated = await _apply_duplicate_annotations(annotations)
    log.info("Duplicate detection (incremental): %d group key(s), %d track(s) filed, "
             "%d track(s) re-grouped, %d annotation(s) changed",
             len(keys), seen, len(members), updated)
    return True


_FP_KEY = "archive_listing_fp:"
_ARCHIVE_LISTING_VERSION = 7      # bump when archive discovery rules change
# 2: re-list every archive once — Linux scans lost members to forked workers
#    sharing the server's open archive (archive._forget_inherited_archives),
#    and an automatic scan lists only the members already indexed.
# 3: members only their bytes name (``archive.sniffed_members``), Face The
#    Music, and LHA archives lhafile turns down (the embedded reader).
# 4: DefleMask ``.dmf`` members (Furnace; ``archive._dmf_plays``) and Sawteeth
#    ``.st`` ones (``archive._st_plays``).
# 5: local ZIP members named by a prefix uade leaves to another engine, when
#    they hold such a module (``mod.Astra_1`` → ``mod.Astra_1.mod``,
#    ``archive.owned_prefix_name``).
# 6: SoundMon 1.0 members (soundmonrender; uade refused them, so no scan
#    indexed them — ``core/soundmon1.py``).
# 7: GMF songs named ``.mus`` (Simon the Sorcerer's ``MOD<n>.MUS``: uade
#    refused them) and HMP songs named ``.hmi`` (``metadata._HMI_HEADS``).


def _content_named(members) -> bool:
    """Does an archive's member list (virtual paths) hold a member whose name
    only its bytes decide (``archive.needs_content_naming``) — or one named as
    an archive (``archive.container_named``: ``AB.zip::abk.mod.zip``, which
    scans before 1.10.0 indexed as an AMOS module; ``abk.mod.zip.abk``, as
    the archive layer listed it)?  (Only listed again: its bytes decide.)"""
    for m in members or ():
        last = re.split(r"[\\/]", str(m).rsplit("::", 1)[-1])[-1]
        if (archive.needs_content_naming(last) or archive.container_named(last)
                or archive.container_named(last.rpartition(".")[0])):
            return True
    return False


def _renamed_member_ids(old_ids, store) -> dict[str, str]:
    """Old id → new id of the archive members in ``old_ids`` that are listed
    under another name now — a name only the member's bytes decide
    (``x.zip::mod.Opus``, now ``x.zip::mod.Opus.mod``), or an LHA member
    lhasa listed under ``/`` directories (``a.lha::DIR/x.mod``, now
    ``a.lha::DIR\\x.mod``) — and whose new row is in the library.  (A track
    id is ``uuid5`` of its path.)"""
    out: dict[str, str] = {}
    for tid in old_ids:
        path = str((store._tracks.get(tid) or {}).get("path") or "")
        _arc, sep, member = path.rpartition("::")
        if not sep:
            continue
        if (archive.is_lha_name(_arc) and "/" in member
                and "\\" not in member and not member.startswith("/")):
            # An LHA archive the ``lha`` program (lhasa) listed — its members
            # under ``/`` directories — now read by the built-in reader, which
            # keeps the archive's own ``\\`` separators.
            new = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{_arc}::{member.replace('/', chr(92))}"))
            if new != tid and new in store._tracks:
                out[tid] = new
                continue
        if not archive.needs_content_naming(member):
            continue
        new = str(uuid.uuid5(uuid.NAMESPACE_URL, path + archive._prefix_alternative(member)))
        if new != tid and new in store._tracks:
            out[tid] = new
    return out


async def _carry_renamed_members(old_ids) -> int:
    """Before the rows ``old_ids`` are deleted: those that are archive
    members listed under another name now (``_renamed_member_ids``) hand
    their rating, plays, history, playlist entries and waveform
    (``store.remap_track_ids``) and Subsonic stars, queue and bookmarks to
    their new rows.  Returns the members moved."""
    store = get_store()
    mapping = _renamed_member_ids(old_ids, store)
    if not mapping:
        return 0
    counts = store.remap_track_ids(mapping)
    try:
        from soniqboom.core.subsonic_state import get_state
        await get_state().remap_track_ids(mapping)
    except Exception:                                   # noqa: BLE001
        log.debug("Subsonic stars / queues of renamed archive members not moved",
                  exc_info=True)
    log.info("Scan: %d archive member(s) listed under a new name keep their user data (%s)",
             len(mapping), counts)
    return len(mapping)


def _healed_smb_rel(scan_root: str, rel: str) -> "str | None":
    """The path an SMB share's track stored with a broken path has — or None.
    Builds whose listing kept the share name in a path gave the share root's
    entries exactly ``/<share>//<name>`` (the doubled separator of the root's
    UNC path); only that spelling is taken: ``/Music//x.mod`` on
    ``smb://nas/Music`` → ``/x.mod``.  (``/Music/x.mod`` is a real folder
    named like the share, never rewritten.)"""
    if not scan_root.lower().startswith("smb://"):
        return None
    share = scan_root.rstrip("/").rsplit("/", 1)[-1]
    head = f"/{share}//"
    if not share or not rel.startswith(head):
        return None
    fixed = "/" + "/".join(p for p in rel[len(head):].split("/") if p)
    return fixed if fixed != "/" else None


async def _carry_healed_smb_paths(scan_root: str, ghost_pairs, purge: set,
                                  seen: set) -> int:
    """Before the rows of an SMB share's broken paths (``_healed_smb_rel``)
    are deleted as ghosts: their rating, plays, history, playlist entries and
    Subsonic stars move to the row of the same file under its right path,
    when this walk found and stored that one."""
    mapping: dict[str, str] = {}
    store = get_store()
    for rel, tid in ghost_pairs:
        if tid not in purge:
            continue
        fixed = _healed_smb_rel(scan_root, rel)
        if fixed is None or fixed not in seen:
            continue
        new = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scan_root}:{fixed}"))
        old_t, new_t = store._tracks.get(tid) or {}, store._tracks.get(new)
        if new == tid or new_t is None:
            continue
        a, b = int(old_t.get("file_size") or 0), int(new_t.get("file_size") or 0)
        if a and b and a != b:
            continue                           # not the same file
        mapping[tid] = new
    if not mapping:
        return 0
    counts = store.remap_track_ids(mapping)
    try:
        from soniqboom.core.subsonic_state import get_state
        await get_state().remap_track_ids(mapping)
    except Exception:                                   # noqa: BLE001
        log.debug("Subsonic stars / queues of healed SMB paths not moved", exc_info=True)
    log.info("Scan of %s: %d track(s) stored under a broken path keep their user data "
             "under the right one (%s)", scan_root, len(mapping), counts)
    return len(mapping)


# ── Moved files and folders that are missing for now ────────────────────────
# A scan that no longer lists a stored file decides, before deleting its row,
# whether it moved (``_hand_over_user_data``: the same file under a new path —
# ``core/track_moves``) or is only missing for now (``_settle_orphans``).

# How long a track whose folder is missing (gone, or reading empty while its
# scan root still lists files) stays in the library as unavailable before it is
# deleted like any removed file: the first scan that found the folder missing
# set ``store.ABSENT_FIELD``; a later scan that still finds it missing at least
# this long after deletes it.  Two weeks: long enough for a NAS that is down
# for maintenance, a USB drive left unplugged over a holiday or a share whose
# server is away — the tracks come back with their user data when the folder
# does — and short enough that the tracks of a folder deleted on purpose stop
# showing as unavailable after a while.  Time the server was not running
# counts too (two scans this far apart both found the folder missing).
ABSENT_GRACE_S = 14 * 86400


def _missing_folders(dirs) -> set:
    """(blocking) The folders of ``dirs`` that are gone, read empty (nothing
    but hidden entries — an unmounted mount point) or can't be read now."""
    out = set()
    for d in dirs:
        try:
            if not os.path.isdir(d):
                out.add(d)
                continue
            with os.scandir(d) as it:
                if not any(not e.name.startswith(".") for e in it):
                    out.add(d)
        except OSError:
            out.add(d)
    return out


async def _settle_orphans(store, ids) -> "tuple[list[str], set[str]]":
    """Of the orphans ``ids`` (stored rows whose files a scan no longer lists,
    under a root that still lists files — not moved files, those were handed
    over): those whose folder is missing now (``_missing_folders``) stay, as
    unavailable, until a scan lists them again or they have been missing for
    ``ABSENT_GRACE_S``.  Returns ``(the ids to mark missing now, the ids to
    delete)`` — the others are missing already and wait.  A folder check that
    doesn't answer (a stalled mount) keeps them all.  A share's rows are
    never kept (its scan has its own rules)."""
    now = time.time()
    ids = list(ids)
    if len(ids) > 20_000:                   # (reads only: off the loop)
        folders, gone = await asyncio.to_thread(_group_orphans, store._tracks, ids, now)
    else:
        folders, gone = _group_orphans(store._tracks, ids, now)
    if not folders:
        return [], gone
    try:
        missing = await _in_daemon_thread(_missing_folders, list(folders),
                                          timeout=_EXTRACT_STUCK_S)
    except asyncio.TimeoutError:
        log.warning("Scan: %d folder(s) of files no longer listed did not answer — "
                    "their tracks are kept for now", len(folders))
        missing = set(folders)
    mark: list[str] = []
    for d, tids in folders.items():
        if d in missing:
            mark.extend(tids)               # missing for now: kept, marked
        else:
            gone.update(tids)               # the folder holds files: these were deleted
    return mark, gone


def _group_orphans(tracks: dict, ids, now: float) -> "tuple[dict, set]":
    """(may run in a thread: reads only) ``_settle_orphans``' first step:
    ``({folder: [ids not marked missing yet]}, ids to delete)`` — a row
    already marked waits (nothing to check) until its period is over (then
    it goes, whatever its folder holds now); a share's row goes."""
    from soniqboom.core.store import ABSENT_FIELD
    folders: dict[str, list[str]] = {}
    gone: set[str] = set()
    for tid in ids:
        t = tracks.get(tid)
        if t is None:
            continue
        since = t.get(ABSENT_FIELD)
        if since:
            try:
                if now - float(since) >= ABSENT_GRACE_S:
                    gone.add(tid)
            except (TypeError, ValueError):
                gone.add(tid)
            continue
        p = str(t.get("path") or "").split("::", 1)[0]
        if not p or is_remote_path(p):
            gone.add(tid)
            continue
        folders.setdefault(os.path.dirname(p), []).append(tid)
    return folders, gone


# The rows added this long ago at most are new candidates of a move whose
# old half a later pass finds (``_recent_ids``), at most this many.
_RECENT_MOVE_S = 7 * 86400
_RECENT_MOVE_MAX = 50_000


def _recent_ids(store, exclude) -> list:
    """The ids of the rows added in the last ``_RECENT_MOVE_S`` (newest
    first, at most ``_RECENT_MOVE_MAX``; the store's added-at order), less
    ``exclude`` — none while a batch section holds that order back."""
    if store._batch_mode or store._sorted_dirty:
        return []
    cutoff = time.time() - _RECENT_MOVE_S
    out: list = []
    lst = store._sorted_added_at
    for i in range(len(lst) - 1, -1, -1):
        key, tid = lst[i]
        if key == math.inf:
            continue                        # (no time: not known to be new)
        if key < cutoff or len(out) >= _RECENT_MOVE_MAX:
            break
        if tid not in exclude:
            out.append(tid)
    return out


def _move_rows(tracks: dict, old_ids, new_rows: dict, recent, ratings=None,
               play_stats=None) -> tuple:
    """(may run in a thread: reads only) ``_find_moves``' matching.  A stored
    row from ``recent`` takes an old row's place only when it was added after
    it (a copy indexed with it is a duplicate, not where it went) and holds
    no rating or plays of its own (nothing of its own is overwritten).
    ``ratings``: the ids any user rated."""
    from soniqboom.core import catalogue, track_moves
    olds = {t: tracks[t] for t in old_ids if t in tracks}
    news = dict(new_rows)
    for t in recent:
        r = tracks.get(t)
        if r is None or t in olds:
            continue
        p = str(r.get("path") or "")
        # (a file of the library's own folders — never a share's or an online
        #  collection's tune that happens to hold the same bytes)
        if p and not is_remote_path(p) and not catalogue.is_catalogue_path(p):
            news.setdefault(t, r)
    found = track_moves.match_moves(olds, news)
    ratings = ratings or {}
    plays = [m for m in (play_stats or {}).values() if isinstance(m, dict)]

    def _added(row) -> float:
        try:
            return float(row.get("added_at") or 0)
        except (TypeError, ValueError):
            return 0.0
    for o, n in list(found.items()):
        if n in new_rows:
            continue
        if (_added(news[n]) <= _added(olds[o]) or n in ratings
                or any(n in m for m in plays)):
            del found[o]
    return found, olds


async def _find_moves(store, old_ids, new_rows: dict, recent=()) -> tuple:
    """``(old id → new id, the old rows)``: ``track_moves.match_moves`` of the
    stored rows ``old_ids`` against ``new_rows`` (not stored yet) and the
    stored rows ``recent`` — off the loop when they are many."""
    args = (store._tracks, list(old_ids), dict(new_rows), list(recent),
            store.rated_track_ids(), store._play_stats)
    if len(old_ids) + len(new_rows) + len(recent) > 5000:
        return await asyncio.to_thread(_move_rows, *args)
    return _move_rows(*args)


async def _mark_absent(store, mark: list, back) -> None:
    """Write the missing-folder marks: ``mark`` missing since now, ``back``
    (listed again) present — in slices, a turn for the loop after each.
    Tells the web clients (``availability``)."""
    from soniqboom.core.store import ABSENT_FIELD
    now = int(time.time())
    gone = [(tid, {ABSENT_FIELD: now}) for tid in mark if tid in store._tracks]
    came = [(tid, {ABSENT_FIELD: None}) for tid in back
            if (store._tracks.get(tid) or {}).get(ABSENT_FIELD)]
    items = gone + came
    if not items:
        return
    for i in range(0, len(items), 500):
        store.update_track_fields_batch(items[i:i + 500])
        await asyncio.sleep(0)
    if gone:
        log.info("Scan: %d track(s) in folders missing for now are kept as unavailable "
                 "(deleted if still missing after %d days)", len(gone),
                 ABSENT_GRACE_S // 86400)
    if came:
        log.info("Scan: %d track(s) of folders that were missing are back", len(came))
    try:
        from soniqboom.core import availability
        availability.notify_changed()
    except Exception:                                   # noqa: BLE001
        pass


async def _hand_over_user_data(mapping: dict, why: str, *, old_rows: "dict | None" = None,
                               carry: bool = True) -> int:
    """Moved files (``mapping`` old id → new id, the new rows stored): the new
    row takes over what the old one carried (``track_moves.carried_fields``,
    unless ``carry`` is False — the caller wrote it into the new row), then
    the rating, every user's plays and history, playlist entries and waveform
    (``store.remap_track_ids``), the Subsonic stars, queues and bookmarks
    (``SubsonicState.remap_track_ids``) and parked playlist entries follow.
    The caller deletes the old rows (or leaves them to their root).  Returns
    the files handed over."""
    from soniqboom.core import track_moves
    from soniqboom.core.store import PARKED_PLAYLIST_IDS
    store = get_store()
    mapping = {o: n for o, n in (mapping or {}).items()
               if isinstance(o, str) and isinstance(n, str) and o != n and n in store._tracks}
    if not mapping:
        return 0
    if carry:
        updates = []
        for o, n in mapping.items():
            old = (old_rows or {}).get(o) or store._tracks.get(o) or {}
            fields = track_moves.carried_fields(old, store._tracks[n])
            if fields:
                updates.append((n, fields))
        # (``added_at`` re-keys sorted lists: many writes go in a batch section,
        #  whose exit merges them in with turns for the loop)
        big = len(updates) > 200
        if big:
            store.enter_batch_mode()
        try:
            for i in range(0, len(updates), 500):
                store.update_track_fields_batch(updates[i:i + 500])
                if big:
                    await asyncio.sleep(0)
        finally:
            if big:
                await asyncio.shield(_async_exit_batch_mode(store))
    counts = store.remap_track_ids(mapping)
    try:
        from soniqboom.core.subsonic_state import get_state
        await get_state().remap_track_ids(mapping)
    except Exception:                                   # noqa: BLE001
        log.debug("Subsonic stars / queues of moved files not moved", exc_info=True)
    parked = store.get_config(PARKED_PLAYLIST_IDS) or []
    if isinstance(parked, list) and any(p in mapping for p in parked):
        store.set_config(PARKED_PLAYLIST_IDS, sorted({mapping.get(p, p) for p in parked}))
    log.info("%s: %d moved / renamed file(s) keep their user data under the new path (%s)",
             why, len(mapping), counts)
    return len(mapping)


def _rerooted_sources(store, root: str) -> list:
    """The roots whose files the files of ``root`` (a root added, or scanned)
    may be, found again under another address: ``[(old root, kept rows or
    None)]`` — None: its rows in the library.  For a share: another address
    of the same share (``track_moves.share_key``) that is offline or being
    removed, or was removed (its rows with user data kept:
    ``track_moves.REMOVED_ROOTS_KEY``).  For a folder: one being removed or
    removed (never one that is only offline — that may be a second copy on
    a drive that is unplugged), and never one inside or around it."""
    from soniqboom.core import track_moves
    remote = is_remote_path(root)
    key = track_moves.share_key(root) if remote else None

    def _fits(r: str) -> bool:
        if r == root or is_remote_path(r) != remote:
            return False
        if remote:
            return track_moves.share_key(r) == key
        return not (_strictly_below(r, root) or _strictly_below(root, r))
    try:
        from soniqboom.core import removals
        removing = set(removals.registry(store))
    except Exception:                                   # noqa: BLE001
        removing = set()
    dead: set = set()
    if remote:
        try:
            from soniqboom.core import availability
            dead = {p for p, _k in availability._dead_roots(store).values()}
        except Exception:                               # noqa: BLE001
            dead = set()
    out: list = [(r, None) for r in sorted((removing | dead) & (set(store._scan_dirs) | removing))
                 if _fits(r)]
    reg = track_moves.prune_ghosts(store.get_config(track_moves.REMOVED_ROOTS_KEY))
    out += [(r, v["rows"]) for r, v in sorted(reg.items()) if _fits(r)]
    return out


def _match_rerooted(tracks: dict, root: str, srcs: list, new_rows: dict) -> tuple:
    """(may run in a thread: reads only) ``_rerooted_moves``' matching."""
    from soniqboom.core import track_moves
    cands: dict = defaultdict(list)
    for nid, row in new_rows.items():
        rel = track_moves.rel_of(root, str(row.get("path") or ""))
        if rel is None:
            continue
        for r, kept in srcs:
            if kept is None:
                oid = track_moves.track_id_for(r, rel)
                old = tracks.get(oid)
            else:
                old = track_moves.ghost_row(rel, kept.get(rel))
                oid = old.get("id") if old else None
            if old is None or not oid or oid == nid:
                continue
            if track_moves.same_file_elsewhere(old, row):
                cands[nid].append((oid, old, r, rel))
    for nid, c in list(cands.items()):
        # (a root being removed is also in the removed roots' registry while
        #  its purge runs: one old row, found twice)
        seen: dict = {}
        for cand in c:
            seen.setdefault(cand[0], cand)
        cands[nid] = list(seen.values())
    picked = [c[0] for c in cands.values() if len(c) == 1]
    uses = Counter(oid for oid, _o, _r, _rel in picked)
    mapping: dict = {}
    olds: dict = {}
    where: dict = {}
    for nid, c in cands.items():
        if len(c) != 1:
            continue
        oid, old, r, rel = c[0]
        if uses[oid] != 1:
            continue                            # (two new files for one old: unclear)
        mapping[oid] = nid
        olds[oid] = old
        where[oid] = (r, rel)
    return mapping, olds, where


async def _rerooted_moves(store, root: str, new_rows: dict) -> int:
    """New rows of ``root`` that are the files of another address of the same
    share (or of a folder being removed / removed: ``_rerooted_sources``) at
    the same path below it — the same size, and the same checksum or (none
    on one side) modification time — take over their user data
    (``_hand_over_user_data``); each only when exactly one old row fits.  The
    kept rows of a removed root that were taken are dropped from the
    registry, and so is ``root``'s own entry (added again under its own
    address: its ids, and its user data, are its own).  Returns the files
    handed over."""
    from soniqboom.core import track_moves
    reg0 = store.get_config(track_moves.REMOVED_ROOTS_KEY)
    srcs = _rerooted_sources(store, root) if new_rows else []
    mapping: dict = {}
    olds: dict = {}
    where: dict = {}
    if srcs:
        if len(new_rows) > 5000:
            mapping, olds, where = await asyncio.to_thread(
                _match_rerooted, store._tracks, root, srcs, dict(new_rows))
        else:
            mapping, olds, where = _match_rerooted(store._tracks, root, srcs, new_rows)
    # (only rows stored now — a commit may have left some out; only the kept
    #  rows of the pairs handed over are used up)
    mapping = {o: n for o, n in mapping.items() if n in store._tracks}
    consumed: dict = defaultdict(set)
    for o in mapping:
        r, rel = where[o]
        consumed[r].add(rel)
    n = await _hand_over_user_data(mapping, f"Scan of {root}", old_rows=olds) if mapping else 0
    if isinstance(reg0, dict) and reg0:
        reg = track_moves.prune_ghosts(store.get_config(track_moves.REMOVED_ROOTS_KEY))
        if root in store._scan_dirs:
            reg.pop(root, None)             # (listed again: its own ids hold its data)
        for r, rels in consumed.items():
            v = reg.get(r)
            if v is not None and rels:
                rows = {k: e for k, e in v["rows"].items() if k not in rels}
                if rows:
                    reg[r] = {**v, "rows": rows}
                else:
                    reg.pop(r, None)
        if reg != reg0:
            store.set_config(track_moves.REMOVED_ROOTS_KEY, reg)
    return n


def _ids_with_user_data(store, counts: bool = False):
    """The track ids anything of a user's names: any user's rating or plays
    or history, a playlist entry, a Subsonic star / queue entry / bookmark.
    ``counts``: ``(those ids, ({id: plays of every user}, the ids given
    something on purpose — a rating, a playlist entry, a Subsonic
    reference))``."""
    from soniqboom.core.store import _entry_tid
    given = store.rated_track_ids()
    for pl in (store._playlists or {}).values():
        if isinstance(pl, dict):
            given.update(_entry_tid(e) for e in (pl.get("track_ids") or ()))
    try:
        from soniqboom.core.subsonic_state import get_state
        given |= get_state().referenced_track_ids()
    except Exception:                                   # noqa: BLE001
        log.debug("Subsonic references not read", exc_info=True)
    plays: dict = {}
    for m in (store._play_stats or {}).values():
        if isinstance(m, dict):
            for tid, st in m.items():
                c = st.get("count", 0) if isinstance(st, dict) else 0
                plays[tid] = plays.get(tid, 0) + (c if isinstance(c, int) else 0)
    ids = given | set(plays)
    for h in (store._history or {}).values():
        if isinstance(h, list):
            ids.update(e.get("track_id") for e in h if isinstance(e, dict))
    ids.discard(None)
    given.discard(None)
    return (ids, (plays, given)) if counts else ids


def remember_removed_root(store, root: str, ids) -> int:
    """A root's tracks are deleted with it (Settings → Remove / Disconnect
    with its tracks): keep the identity and the carried fields of its rows
    that hold user data (``track_moves.REMOVED_ROOTS_KEY``), so the same
    files added again under another address of the share take it over
    (``_rerooted_moves``).  Returns the rows kept."""
    from soniqboom.core import track_moves
    users, plays = _ids_with_user_data(store, counts=True)
    picked: list = []
    for tid in ids:
        t = store._tracks.get(tid)
        if t is None:
            continue
        own = bool(t.get("user_edited") or t.get("health"))
        if tid not in users and not own:
            continue
        rel = track_moves.rel_of(root, str(t.get("path") or ""))
        if rel is not None:
            # (what is kept when there are too many: what the user gave the
            #  track — a rating, a playlist entry, a star, an edit — then the
            #  most played)
            picked.append((own or tid in plays[1], plays[0].get(tid, 0), rel, t))
    if not picked:
        return 0
    picked.sort(key=lambda x: (not x[0], -x[1]))
    rows = {rel: track_moves.ghost_entry(t)
            for _g, _n, rel, t in picked[:track_moves.GHOST_MAX_ROWS]}
    reg = track_moves.prune_ghosts(store.get_config(track_moves.REMOVED_ROOTS_KEY))
    prev = (reg.get(root) or {}).get("rows") or {}
    merged = {**prev, **rows}
    if len(merged) > track_moves.GHOST_MAX_ROWS:
        merged = rows
    reg[root] = {"at": int(time.time()), "rows": merged}
    reg = track_moves.prune_ghosts(reg)
    store.set_config(track_moves.REMOVED_ROOTS_KEY, reg)
    kept = len((reg.get(root) or {}).get("rows") or {})
    log.info("Removed %s: %d track(s) with user data remembered for a re-add under "
             "another address (%d left out)", root, kept, len(picked) - kept)
    return kept


def _listing_fingerprint() -> str:
    """What decides which archive members discovery lists: the supported
    formats, the installed uade's name tokens, the optional libopenmpt
    formats (Face The Music shares ``.ftm`` with FamiTracker, always
    supported — a libopenmpt upgrade must still re-list), the
    owned-extension table and the discovery rules' version."""
    import hashlib
    from soniqboom.core import metadata as _md, uade_formats as _uf
    try:
        tokens = sorted(_uf.player_map())
    except Exception:                                   # noqa: BLE001
        tokens = []
    raw = repr((_ARCHIVE_LISTING_VERSION, sorted(_md.SUPPORTED_EXTENSIONS), tokens,
                sorted(_uf._SUFFIX_OWNED_ELSEWHERE), sorted(_md.OPENMPT_EXTRA_EXTS)))
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


async def _known_archive_members(store, roots: list[str]) -> "dict[str, tuple[float | None, list[str]]]":
    """archive path → (the mtime its indexed members carry — None when they
    disagree —, their virtual paths), for the archives under ``roots``.
    Built on the loop in chunks (store access), from the per-root id sets."""
    from soniqboom.core.data import path_hash
    out: dict[str, list] = {}
    for root in roots:
        ids = list(store._tag_scan_root_hash.get(path_hash(root), ()))
        for i in range(0, len(ids), 5_000):
            for tid in ids[i : i + 5_000]:
                t = store._tracks.get(tid)
                if t is None:
                    continue
                p = t.get("path") or ""
                if "::" not in p:
                    continue
                outer = p.split("::", 1)[0]
                m = t.get("mtime")
                e = out.get(outer)
                if e is None:
                    out[outer] = [m, [p]]
                else:
                    if e[0] is None or m is None or abs(e[0] - m) >= 1.0:
                        e[0] = None
                    e[1].append(p)
            await asyncio.sleep(0)
    return {k: (v[0], v[1]) for k, v in out.items()}


_GIVEUP_KEY = "scan_giveups:"     # + path_hash(root) → {path: [mtime, size, kind, count, time]}
_GIVEUP_BASE_S = 3600.0           # first wait before an automatic scan tries a given-up file again
_GIVEUP_MAX_S = 7 * 86400.0       # … growing ×4 per give-up in a row, up to this
_GIVEUP_MAX = 2000                # records kept per root (the most recent)
_GIVEUP_RETRY_CRASHES = 200       # given-up files tried again per root and scan: crashes …
_GIVEUP_RETRY_HANGS = 20          # … and hangs (each may cost ~2 × _EXTRACT_STUCK_S)
_GIVEUP_RETRY_TIMEOUTS = 20       # … and files whose probe timed out (each ~20 s)
# A file's error text (``_extract_one``: "<exception type>: <message>") when a
# probe of it ran out of time (``metadata.ProbeTimedOut``) — not when the
# file is merely bad, nor when the share timed out (``_is_source_error``).
_TIMED_OUT_PREFIXES = ("ProbeTimedOut:",)


def _probe_timed_out(result) -> bool:
    """Is ``result`` (a file's extraction result) the error of a probe that
    ran out of time?"""
    return isinstance(result, str) and result.startswith(_TIMED_OUT_PREFIXES)


async def _in_daemon_thread(fn, *args, timeout: float):
    """``fn(*args)`` in a daemon thread, awaited for up to ``timeout``
    seconds (``asyncio.TimeoutError`` after) — a call blocked for good on a
    hung share holds a daemon thread, never the loop or the default
    executor (``asyncio.to_thread``'s threads are joined at exit)."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def _settle(res, exc) -> None:
        if not fut.done():
            fut.set_exception(exc) if exc is not None else fut.set_result(res)

    def _work() -> None:
        try:
            res, exc = fn(*args), None
        except BaseException as e:                          # noqa: BLE001
            res, exc = None, e
        try:
            loop.call_soon_threadsafe(_settle, res, exc)
        except RuntimeError:
            pass                                            # the loop is gone
    threading.Thread(target=_work, daemon=True, name="scan-daemon-call").start()
    return await asyncio.wait_for(fut, timeout)


# Daemon threads ``_stats_quick`` may have reading at once: on a share that
# stopped answering each stays blocked — a few at most, never one per scan.
_QUICK_STATS = threading.BoundedSemaphore(4)


def _stats_quick(paths, timeout: float = _PROBE_S) -> "dict[str, tuple[float, int] | None]":
    """(mtime, size) of each of ``paths`` — None for one that is gone (not
    found, or a path through a file); left out when its stat failed
    otherwise (it can't tell) — read in a daemon thread: a hung share must
    not block the scan for good.  {} when the reads don't finish within
    ``timeout``, or when ``_QUICK_STATS`` daemon threads are still blocked
    on earlier reads."""
    if not _QUICK_STATS.acquire(blocking=False):
        return {}
    out: dict = {}
    done = threading.Event()

    def _read() -> None:
        try:
            for p in paths:
                try:
                    st = os.stat(p)
                    out[p] = (st.st_mtime, st.st_size)
                except (FileNotFoundError, NotADirectoryError):
                    out[p] = None
                except OSError:
                    pass
        finally:
            done.set()
            _QUICK_STATS.release()
    try:
        threading.Thread(target=_read, daemon=True, name="scan-giveup-stat").start()
    except BaseException:                               # (no thread: its slot back)
        _QUICK_STATS.release()
        raise
    return dict(out) if done.wait(timeout) else {}


def _giveup_wait(n) -> float:
    """Seconds an automatic scan waits before it tries a file given up
    ``n`` times in a row again: ``_GIVEUP_BASE_S`` × 4ⁿ⁻¹, at most
    ``_GIVEUP_MAX_S``."""
    return min(_GIVEUP_MAX_S, _GIVEUP_BASE_S * 4 ** min(max(0, int(n) - 1), 8))


class _GiveUps:
    """What an earlier scan of one root gave up: files that crashed or hung
    their worker ALONE (kind "crash" / "hang" — a hang only while the
    source answered), files a probe ran out of time on ("timeout":
    ``_probe_timed_out``, e.g. ``uade123 -g`` on a tune it never finishes —
    20 s every scan otherwise, GitHub #49; recorded only while the source
    answers) and archives whose other members
    were skipped after ``_MAX_ARCHIVE_HANGS`` hangs ("skip").  An automatic scan (light or
    watcher-scoped) tries them again only after a growing wait
    (``_giveup_wait``: ``_GIVEUP_BASE_S`` × 4 per give-up in a row, at most
    ``_GIVEUP_MAX_S``) — a file that crashes for good no longer costs a new
    pool on every watcher scan — while a manual scan doesn't wait, and a
    file that changed (mtime, size) is tried at once.  Tried again, a file
    that crashed runs ALONE first (a suspect, ``_PoolRunner``: a repeat
    crash costs one pool, not its batch), one that hung runs alone after
    the rest of the root, and a skipped archive's members after the rest of
    the root in the normal stream, as does a file that timed out; at most
    ``_GIVEUP_RETRY_CRASHES`` / ``_GIVEUP_RETRY_HANGS`` /
    ``_GIVEUP_RETRY_TIMEOUTS`` a scan.  Persisted per root in the store's
    config (``_GIVEUP_KEY``; dropped with the root, ``forget_root``); a
    record goes once its file settles (indexed, or an error that no longer
    takes its worker down) or is found unchanged since it was indexed."""

    def __init__(self, root: str, records: dict) -> None:
        self.root = root
        self.records: dict[str, list] = {}
        for p, rec in (records.items() if isinstance(records, dict) else ()):
            if isinstance(p, str) and isinstance(rec, list) and len(rec) == 5:
                self.records[p] = rec
        self.wait: set[str] = set()         # recorded and still waiting
        self.due: set[str] = set()          # recorded, waited long enough
        self.void: set[str] = set()         # the file changed or is gone: forget it
        self.found: dict[str, str] = {}     # given up in this scan → kind
        self.settled: set[str] = set()      # recorded, and settled in this scan
        self.changed = False
        self._skips = [p for p, r in self.records.items() if r[2] == "skip"]

    @staticmethod
    def outer(path: str) -> str:
        return path.split("::", 1)[0]

    def classify(self, stats: dict, now: float) -> None:
        for p, (m, s, _kind, n, t) in self.records.items():
            st = stats.get(self.outer(p), ())   # () — not read: a share that can't tell
            try:
                wait_s = _giveup_wait(n)
                float(t)
                if st and m is not None:
                    abs(st[0] - m) + (st[1] != s)
            except (TypeError, ValueError):
                self.void.add(p)            # not a record of ours
                continue
            if st is None:
                self.void.add(p)            # gone
            elif st and m is not None and (abs(st[0] - m) >= 1.0 or st[1] != s):
                self.void.add(p)            # changed: try it at once
            elif now >= float(t) + wait_s:
                self.due.add(p)
            else:
                self.wait.add(p)

    def boxes(self, which: set) -> list[str]:
        return [p for p in self._skips if p in which]

    def holds(self, path: str, boxes: list[str]) -> bool:
        """Is ``path`` (a file, or a member of a skipped archive) still waiting?"""
        return path in self.wait or bool(boxes and _in_archives(path, boxes))

    def settle(self, path: str) -> None:
        """``path`` was extracted (or failed without taking its worker
        down): its record — or its skipped archive's — goes."""
        if path in self.records:
            self.settled.add(path)
        elif self._skips and "::" in path:
            box = _in_archives(path, self._skips)
            if box is not None:
                self.settled.add(box)

    def give_up(self, path: str, kind: str) -> None:
        self.found[path] = kind

    async def save(self, store, key: str, wanted=None) -> None:
        """Fold this scan's outcome in and persist it (only when it changed)
        — unless ``wanted()`` says no by then (the root was removed: its
        records went with it, ``forget_root``)."""
        recs = self.records
        for p in self.void | (self.settled - set(self.found)):
            if recs.pop(p, None) is not None:
                self.changed = True
        if self.found:
            now = time.time()
            stats = await asyncio.to_thread(
                _stats_quick, sorted({self.outer(p) for p in self.found}))
            for p, kind in self.found.items():
                st = stats.get(self.outer(p))
                old = recs.get(p)
                try:
                    n = min(int(old[3]) + 1, 99) if old is not None else 1
                except (TypeError, ValueError):
                    n = 1
                recs[p] = [st[0] if st else None, st[1] if st else None, kind, n, now]
            self.changed = True
        if len(recs) > _GIVEUP_MAX:
            keep = sorted(recs.items(), key=lambda kv: kv[1][4], reverse=True)[:_GIVEUP_MAX]
            self.records = recs = dict(keep)
            self.changed = True
        if self.changed and (wanted is None or wanted()):
            if recs:
                store.set_config(key, dict(recs))
            else:
                store.delete_config(key)


async def _load_giveups(store, roots: list[str]) -> "dict[str, _GiveUps]":
    """The roots' give-up records (``_GiveUps``), classified against their
    files as they are now — roots without any are left out, and so are
    records that can't be read (never a reason for a scan to fail)."""
    out: dict[str, _GiveUps] = {}
    for root in roots:
        try:
            recs = store.get_config(_GIVEUP_KEY + path_hash(root))
            if not recs:
                continue
            gu = _GiveUps(root, recs)
            if not gu.records:
                continue
            stats = await asyncio.to_thread(
                _stats_quick, sorted({_GiveUps.outer(p) for p in gu.records}))
            gu.classify(stats, time.time())
            out[root] = gu
        except Exception:                                   # noqa: BLE001
            log.warning("could not read what earlier scans of %s gave up", root, exc_info=True)
    return out


def _root_is_live(root: str) -> bool:
    """A scoped scan may prune tracks under a changed path only while the root
    itself is demonstrably mounted (readable and listing something) — the same
    guard as the full scan's "never prune a zero listing" rule, applied to the
    root rather than to the (possibly genuinely emptied) changed folder."""
    import os
    try:
        with os.scandir(root) as it:
            return next(it, None) is not None
    except OSError:
        return False


def _local_root_keys(store) -> list[str]:
    """The registered LOCAL scan roots (as registered — resolved paths)."""
    return [r for r in store._scan_dirs
            if isinstance(r, str) and r.startswith("/") and not is_remote_path(r)]


def _owning_roots(store) -> frozenset[str]:
    """The registered local roots that own files under the nested-roots rule
    — all but those being removed: a removal hands what another root covers
    over to that root, which owns it until an Undo hands it back."""
    local = _local_root_keys(store)
    if len(local) < 2:
        return frozenset(local)
    from soniqboom.core import removals
    removing = removals.registry(store)
    return frozenset(r for r in local if r not in removing)


def _strictly_below(q: str, r: str) -> bool:
    """Is folder ``q`` inside folder ``r`` (component-wise, not ``r`` itself)?"""
    q, r = q.rstrip("/"), r.rstrip("/")
    return q != r and (q.startswith(r + "/") if r else bool(q))


def _owner_tag_now(store, root: str) -> "str | None":
    """Nested roots: while ``root`` is being removed it owns nothing — the
    path hash of the innermost owning root holding it, else None."""
    try:
        from soniqboom.core import removals
        if root not in removals.registry(store):
            return None
    except Exception:                                   # noqa: BLE001 — a stand-in store
        return None
    o = _innermost_root(root, _owning_roots(store) - {root})
    return path_hash(o) if o is not None else None


def _sorted_roots_inside(path: str, roots: list[str]) -> list[str]:
    """The roots of the sorted list ``roots`` inside folder ``path`` (by
    binary search: a watcher's scope can hold a thousand paths)."""
    import bisect
    pre = path.rstrip("/") + "/"
    i = j = bisect.bisect_left(roots, pre)
    while j < len(roots) and roots[j].startswith(pre):
        j += 1
    return roots[i:j]


def _roots_pruned_below(root: str, prune) -> list[str]:
    """The roots of ``prune`` inside folder ``root``: the ones its walk skips."""
    return [q for q in (prune or ()) if _strictly_below(q, root)]


def _inside_any(path: str, roots) -> bool:
    """Is a track path (an archive member: its archive) inside one of ``roots``?"""
    p = path.split("::", 1)[0]
    return any(p.startswith(r.rstrip("/") + "/") for r in roots)


def _innermost_root(path: str, roots) -> "str | None":
    """The innermost of ``roots`` (paths) that holds ``path``, or None."""
    best = None
    for r in roots:
        rr = r.rstrip("/")
        if (not rr or path == rr or path.startswith(rr + "/")) and (
                best is None or len(rr) > len(best.rstrip("/"))):
            best = r
    return best


async def _root_tracks_under(store, r: str, paths) -> list[str]:
    """Root ``r``'s tracks at or under ``paths`` — a folder's through the
    folder index (``_folder_paths``: the folders below it by binary search,
    their tracks by ``_tag_dir_hash``), in slices of the loop; a file or an
    archive through ``_scoped_track_ids``.  No pass over the root."""
    import bisect
    from soniqboom.core.modland_catalog import _SLICE_S
    h = path_hash(r)
    if not store._tag_scan_root_hash.get(h):
        return []
    allf = await _folder_paths.sync_sliced(store)
    folders: list[str] = []
    others: set[str] = set()
    for p in paths:
        i = bisect.bisect_left(allf, p)
        own = i < len(allf) and allf[i] == p
        pre = p.rstrip("/") + "/"
        i = j = bisect.bisect_left(allf, pre)
        while j < len(allf) and allf[j].startswith(pre):
            j += 1
        if own:
            folders.append(p)
        folders.extend(allf[i:j])                 # (a copy: the index changes meanwhile)
        if not own and j == i:
            others.add(p)
    out: list[str] = list(_scoped_track_ids(store, r, frozenset(others))) if others else []
    t0 = time.perf_counter()
    for f in folders:
        ids = store._tag_dir_hash.get(path_hash(f))
        if ids:
            root_ids = store._tag_scan_root_hash.get(h) or ()    # (live: re-read each folder)
            out.extend(t for t in ids if t in root_ids)
        if time.perf_counter() - t0 >= _SLICE_S:
            await asyncio.sleep(0)
            t0 = time.perf_counter()
    return out


async def _hand_over_inside(store, r: str, paths, inner: list, local: list) -> None:
    """Root ``r``'s tracks under ``paths`` go to the innermost of its deeper
    roots ``inner`` holding each (``data.hand_over_covered``: a re-tag, no
    file read; a track in none of them stays)."""
    from soniqboom.core.data import hand_over_covered
    ids = list(dict.fromkeys(await _root_tracks_under(store, r, paths))) if paths else ()
    if ids:
        await hand_over_covered(store, r, exclude=[q for q in local if q not in inner],
                                only=ids, owning=True)


async def _release_under(store, paths) -> None:
    """``_release_to_inner_roots`` for a watcher's changed paths or a clicked
    folder: each root holding one of ``paths`` hands its tracks under it that
    a deeper root owns over to that root — tags an older scan left: under a
    path inside a deeper root's folder, and in the deeper roots' folders a
    path holds."""
    owning = sorted(_owning_roots(store), key=lambda q: (len(q), q))
    if len(owning) < 2 or not paths:
        return
    local = _local_root_keys(store)
    for r in owning:
        inner = [q for q in owning if _strictly_below(q, r)]
        if not inner:
            continue
        mine = [p for p in paths if p == r or _strictly_below(p, r)]
        look = ({p for p in mine if any(p == q or _strictly_below(p, q) for q in inner)}
                | {q for q in inner if any(_strictly_below(q, p) for p in mine)})
        await _hand_over_inside(store, r, look, inner, local)


async def _release_to_inner_roots(store, roots) -> None:
    """Nested roots (``Music`` and ``Music/Box/CD2`` both registered): a file
    belongs to the innermost registered root holding it.  Before a full scan
    of ``roots``, each local root among, above or below them hands the tracks
    it holds inside a deeper registered root over to that root
    (``data.hand_over_covered``: a re-tag, nothing is read again), outermost
    first, so one pass moves a track to its innermost root.  The scan then
    finds every file already its owner's: none is read again or re-tagged.
    The tracks are found in the deeper roots' folders (``_root_tracks_under``),
    not by a pass over each root.  Roots being removed neither give (their
    removal hands over) nor take."""
    from soniqboom.core import removals
    local = _local_root_keys(store)
    if len(local) < 2:
        return
    wanted = list(roots)
    removing = set(removals.registry(store))
    involved = [r for r in local
                if any(r == s or _strictly_below(r, s) or _strictly_below(s, r) for s in wanted)]
    for r in sorted(involved, key=lambda q: (len(q), q)):
        if r in removing:
            continue
        inner = [q for q in local if _strictly_below(q, r) and q not in removing]
        if inner:
            await _hand_over_inside(store, r, inner, inner, local)


async def _run_scan(
    directories: list[str],
    on_progress: Callable[[ScanProgress], Awaitable[None]] | None = None,
    scope: "dict[str, frozenset[str]] | None" = None,
    light: bool = False,
) -> bool:
    """Scan ``directories``; returns whether the library changed (tracks
    added, updated or removed).  ``scope`` (root → changed paths, from the
    folder watcher) limits a root to those files/folders: discovery, the
    unchanged-file check and orphan pruning then cost what changed, not the
    whole library.  The scan's extraction pools are released however it
    ends — done, failed or cancelled (a stop) — and a scan that failed or
    was cancelled after counting itself running is counted down (only
    such a one: a scan failing before that never touches the count).  A
    failure is logged here; a counted-down one with no progress callback
    then sends the frame ``_scan_ended`` asks for (pages re-read: what it
    wrote before failing is unknown).  A stop sends none.  Settings › Stop
    (``stop_scan``) is not a cancel: the scan registers a ``_ScanStop`` and
    ends early by itself, committing what it read and deleting nothing; its
    pools are then killed, not released."""
    pools: list = []
    counted: list = []          # non-empty while the scan counts as running
    epoch = _run_epoch
    failed = False
    stop = _ScanStop()
    _scan_stops.add(stop)       # (no await since the queue popped it: atomic)
    try:
        return await _run_scan_body(directories, on_progress, scope, light, pools, counted,
                                    stop)
    except Exception:
        failed = True
        log.exception("Scan failed with unhandled error")
        raise
    finally:
        # Counted down first (synchronous, before anything that can raise or
        # yield) — unless a later server run reset the scan state: this is
        # then an earlier run's coroutine, closed only now.
        _end = (_count_scan_down(on_progress, True)
                if counted and epoch == _run_epoch else None)
        _scan_stops.discard(stop)
        seen: set = set()
        for pool in pools:
            if id(pool) not in seen:
                seen.add(id(pool))
                _end_pool(pool, stop)
        if failed and on_progress is None:
            await _send_scan_end(_end)


async def _run_scan_body(directories, on_progress, scope, light, pools: list,
                         counted: list, stop: "_ScanStop | None" = None) -> bool:
    """``_run_scan``'s work; every extraction pool it makes is added to
    ``pools``; ``counted`` holds an entry from counting itself running
    (``_scan_count``) until it counts itself down at its end.  ``stop``
    requested (Settings › Stop): the walk, the unchanged-file check and the
    extraction end early; what was read is committed and nothing is deleted
    (``_ScanStop``)."""
    if stop is None:
        stop = _ScanStop()
    global _progress, _scan_count, _prog_batch_entered
    _changed = False
    _hvsc_new = False          # HVSC auto-configured by THIS scan → apply even if nothing changed
    # {track id: its stored version before this scan (None = new)} for every
    # track the commit added, changed or removed — lets duplicate detection and
    # HVSC re-process just those.  None = unknown (first scan / progressive).
    _dup_delta: "dict[str, dict | None] | None" = None

    loop = asyncio.get_event_loop()

    _res = await _resolve_all(directories)
    _registered0 = set(get_store()._scan_dirs)      # (after the await: current)
    if scope or light:
        # A watcher / automatic scan of a root the user removed meanwhile
        # (queued before the removal) must not re-register and re-index it.
        directories = [d for d in directories if _res[d] in _registered0]
        if scope:
            scope = {r: v for r, v in scope.items() if r in _registered0}

    def _removed_now(root: str) -> bool:
        """Registered when this scan started, removed by the user since."""
        return root in _registered0 and root not in get_store()._scan_dirs

    def _drop_removed_roots(chunk: list) -> list:
        """A commit chunk minus the tracks of roots removed meanwhile (the
        removal's purge may already have run) — but those inside a root
        owning their folder go to that root (``_to_owners``)."""
        chunk = _to_owners(chunk)
        gone = {path_hash(r) for r in _registered0 if r not in get_store()._scan_dirs}
        if not gone:
            return chunk
        return [t for t in chunk if t.get("scan_root_hash") not in gone]

    # Nested roots: scans this one leaves to another root (a root whose
    # owner changed while it ran) — queued once it ends.
    _requeue_full: set[str] = set()                 # roots: a full, light scan
    _requeue_scoped: dict[str, set[str]] = {}       # root → paths: a scoped scan

    def _requeue_to_owner(paths, root: str) -> None:
        """``paths`` (a root's folder, or its changed paths) of ``root``, which
        owns nothing now: each to the owning root holding it, if any."""
        own = _owning_roots(get_store()) - {root}
        for q in paths:
            o = _innermost_root(q, own)
            if o is not None:
                _requeue_scoped.setdefault(o, set()).add(q)

    def _owns_nothing(root: str) -> bool:
        """Nested roots: is ``root`` being removed inside an owning root?
        (Its folder is that root's: a root being removed owns nothing.)"""
        if not _nested:
            return False
        own = _owning_roots(get_store())
        return (root not in own and root in set(_local_root_keys(get_store()))
                and _innermost_root(root, own) is not None)

    def _to_owners(rows: list) -> list:
        """Rows tagged with a root being removed inside an owning root, or
        removed since this scan began (a removal begun while it ran), get the
        innermost owning root holding them instead — not hidden until the
        removal ends, nor dropped with the root: its folder is that root's."""
        if not _nested or not rows:
            return rows
        st = get_store()
        try:
            from soniqboom.core import removals as _rm
            reg = _rm.registry(st)
        except Exception:                               # noqa: BLE001 — a stand-in store
            reg = {}
        gone = ({path_hash(r) for r in (reg or ())}
                | {path_hash(r) for r in _registered0 if r not in st._scan_dirs})
        if not gone or not any(t.get("scan_root_hash") in gone for t in rows):
            return rows
        own = _owning_roots(st)
        out = []
        for t in rows:
            if t.get("scan_root_hash") in gone:
                o = _innermost_root((t.get("path") or "").split("::", 1)[0], own)
                if o is not None:
                    t = {**t, "scan_root_hash": path_hash(o)}
            out.append(t)
        return out

    # Nested roots: a file belongs to the innermost registered root holding
    # it (a root being removed owns none).  Each root's walk skips the roots
    # inside it (``prune``), and a scan first has the roots involved hand the
    # tracks they hold inside a deeper root over to it — a full scan
    # (``_release_to_inner_roots``), a scoped one under its changed paths
    # (``_release_under``) — so no scan reads or re-tags another root's files
    # again.  (The roots as registered — resolved when added: no realpath of
    # every root, a stale mount blocks.)
    _nested = len(_local_root_keys(get_store())) > 1
    _owning = _owning_roots(get_store()) if _nested else frozenset()
    _prune = _owning if _nested else None
    if _nested and scope:
        # A path routed when the scan was queued may have another owner by
        # now (a removal begun or undone meanwhile): it goes to that root's
        # walk — that root's own folder to its full walk (``_scoped_track_ids``
        # can't scope a root's own folder).
        _to: dict[str, set] = {}
        _whole: set[str] = set()
        for _r, _paths in scope.items():
            for _p in _paths:
                _o = _innermost_root(_p, _owning)
                if _o is None or _o == _r:
                    _to.setdefault(_r, set()).add(_p)
                elif _p == _o:
                    _whole.add(_o)
                else:
                    _to.setdefault(_o, set()).add(_p)
        if _whole or {r: frozenset(v) for r, v in _to.items()} != {r: frozenset(v)
                                                                 for r, v in scope.items()}:
            log.info("Scan: %d changed path(s) go to the root owning them now",
                     sum(len(v) for v in scope.values()))
            # (a root's own folder: its full, light scan, queued — with the
            #  hand-over and the give-up records a full scan has)
            _requeue_full |= _whole
            scope = {r: frozenset(v) for r, v in _to.items() if r not in _whole}
            directories = list(scope)
            for _r in directories:
                _res.setdefault(_r, _r)
    elif _nested:
        # A root being removed inside an owning root owns nothing: a full scan
        # of it would re-read its files and tag them with it (hidden until its
        # removal ends).  Its folder goes to the owning root's scoped scan
        # instead, queued: its tracks there were handed over, so only what
        # changed is read.
        _drop = [d for d in directories if _owns_nothing(_res[d])]
        for d in _drop:
            _requeue_to_owner([_res[d]], _res[d])
        directories = [d for d in directories if d not in _drop]
    try:
        if _prune and not scope:
            await _release_to_inner_roots(get_store(), [_res[x] for x in directories])
        elif _prune:
            await _release_under(get_store(), frozenset().union(*scope.values()))
    except Exception:                                   # noqa: BLE001 — never fails the scan
        # (a track left with an outer root is not deleted for it — the stale
        #  cleanup skips the inner roots' folders — at worst read again)
        log.warning("Handing nested roots' tracks over before the scan failed", exc_info=True)

    # ── Discover files ────────────────────────────────────────────────────────
    from soniqboom.config import settings as _settings
    _known_archives = None
    _content_relisted: list[str] = []
    _fp = _listing_fingerprint()
    _full_roots = [] if scope else [_res[x] for x in directories]
    _light: list[str] = []
    if light and _full_roots:
        # Only roots last enumerated in full under the SAME discovery rules
        # (supported formats, uade tokens) may be listed from the store — an
        # upgrade that learned a format re-enumerates once, automatically.
        _light = [d for d in _full_roots
                  if get_store().get_config(_FP_KEY + path_hash(d)) == _fp]
        if _light:
            _known_archives = await _known_archive_members(get_store(), _light)
    # What earlier scans gave up (``_GiveUps``).  An archive with a member
    # whose wait is over is enumerated again, not listed from the store
    # (which never held that member).
    _giveups = await _load_giveups(get_store(), list(scope) if scope else _full_roots)
    if _prune:
        # (nested roots: what a root gave up in a deeper root's folder is that
        #  root's file now — this root's walk never lists it, so it would never
        #  settle; the deeper root records it if it fails there)
        for _r, _gu in _giveups.items():
            _theirs = {p for p in _gu.records
                       if _innermost_root(_GiveUps.outer(p), _prune) not in (_r, None)}
            if _theirs:
                _gu.void |= _theirs
                _gu.due -= _theirs
                _gu.wait -= _theirs
    if _known_archives:
        for _gu in _giveups.values():
            for _p in _gu.due:
                _known_archives.pop(_GiveUps.outer(_p), None)
        # An archive holding a member whose name only its bytes decide
        # (``mod.Opus``) is enumerated again — listed before that rule, its
        # member may now have another name (``archive.needs_content_naming``)
        # — once per naming rules and archive version (``named`` in the
        # enumeration sidecar), not on every scan.
        _named = (await loop.run_in_executor(None, _load_enum_sidecar)).get("named", {})
        for _arc, (_m, mem) in list(_known_archives.items()):
            if not _content_named(mem):
                continue
            _rec = _named.get(f"local|{_arc}")
            if not (isinstance(_rec, list) and len(_rec) == 2
                    and abs(float(_rec[0]) - float(_m or 0)) < 2.0
                    and _rec[1] == archive.MEMBER_NAMING_VERSION):
                _known_archives.pop(_arc, None)
                _content_relisted.append(_arc)
    _failed_archives: set[str] = set()
    dir_files, walk_errors = await loop.run_in_executor(
        None, _find_audio_files, directories, _settings.scan_zips, scope, _known_archives,
        _failed_archives, _prune, stop,
    )
    try:
        from soniqboom.api.art import announce_folder_changes
        await announce_folder_changes()
    except Exception:                                   # noqa: BLE001
        log.debug("folder cover announcements failed", exc_info=True)
    if stop:
        # Stopped while walking: nothing read, nothing counted yet (a scoped
        # scan's changed paths are queued again — see the end of this body).
        log.info("Scan stopped while listing %d folder(s) — nothing changed", len(directories))
        if scope:
            try:
                await start_scan([], scope={r: sorted(v) for r, v in scope.items()})
            except Exception:                           # noqa: BLE001
                log.warning("Queueing the stopped scan's changed paths failed", exc_info=True)
        return False
    if scope:
        # A watcher scan also tries the root's given-up files whose wait is
        # over — the next automatic scan does, wherever they lie.
        for _root, _gu in _giveups.items():
            if _root in dir_files:
                _have = {str(p) for p in dir_files[_root]}
                dir_files[_root].extend(Path(p) for p in sorted(_gu.due)
                                        if _gu.records[p][2] != "skip" and p not in _have)
    # Roots enumerated in full now with no read error: their fingerprint is
    # recorded once this scan has committed (an interrupted scan leaves the
    # old one → the next automatic scan enumerates again).
    _protecting = _archives_with_members(
        get_store(), [a for a in _failed_archives if "::" not in a])
    _images = sorted(a for a in _protecting if diskimage.is_disk_image(a.lower()))
    if _images:
        log.warning("%d unreadable disk image(s) keep their indexed tracks: %s%s",
                    len(_images), ", ".join(_images[:5]), " …" if len(_images) > 5 else "")
    _fp_record = [d for d in _full_roots
                  if d in dir_files and d not in walk_errors and d not in _light
                  and not any(a.startswith(d.rstrip(os.sep) + os.sep) for a in _protecting)]
    _gave_up_roots: set[str] = set()     # roots whose extraction was given up
    total = sum(len(v) for v in dir_files.values())

    # ProcessPoolExecutor: each worker has its own GIL so metadata
    # extraction (zipfile, mutagen) never competes with the event loop.
    # Sized to the work: a watcher scan of one file forks one worker, not
    # SCAN_WORKERS copies of the server (workers start on first submit).
    executor = _process_pool(max(1, min(SCAN_WORKERS, total)))
    pools.append(executor)

    # Additive progress: when a remote scan is already running, add to the
    # existing total instead of overwriting it.
    if _scan_count > 0 and _progress.running:
        _progress.total += total
        if on_progress is not None:
            _progress.stopped = False
    else:
        # A scoped (watcher) scan keeps the previous scan's summary.
        _progress = ScanProgress(total=total, running=True,
                                 last_plan=dict(_progress.last_plan) if scope else {})
    _scan_count += 1
    counted.append(True)                        # (from here a raise or stop is counted down)
    _scan_began(on_progress, [str(d) for d in directories])   # (resolved by start_scan)
    # Remember the resolved dirs this scan covers — survives completion (unlike
    # ``current_dirs``, cleared the instant the scan ends) so the scan-complete
    # WS event lets the frontend refresh the OPEN folder in place rather than
    # resetting the whole tree to root.
    for _d in directories:
        _rd = _res[_d]
        if _rd not in _progress.last_dirs:
            _progress.last_dirs.append(_rd)
    log.info("Scan started: %d files across %d root(s)", total, len(dir_files))

    dir_counts:    dict[str, int] = defaultdict(int)
    all_track_ids: list[str]      = []

    # ── Phase 1: parallel metadata + chunked store writes ─────────────────────
    store = get_store()
    # Non-blocking commit strategy: when the library is already populated (a
    # re-scan / re-index), DEFER the store writes — accumulate the scan's delta
    # (new/changed tracks + orphan ids) in memory and apply it to the live store
    # only at the very end, in one batch.  The live store is left completely
    # untouched for the whole (multi-minute) extract phase, so browse / search /
    # playback never thrash the live read caches while files are being processed.
    #
    # Crucially the delta is APPLIED to the live store via its own
    # ``upsert_tracks_batch`` / ``delete_track_ids`` (which touch only the scan's
    # own track ids), NOT swapped in over a stale snapshot — so any concurrent
    # add / delete / edit to OTHER tracks during the extract window (remote
    # freshness scan, drill-down refresh, single-track edit) is preserved, and
    # memory stays consistent with the AOF.  For the first-ever scan (empty
    # library) there's nothing to protect, so keep the progressive path (which
    # also gives progressive UX and avoids one giant end-of-scan AOF write).
    _deferred: bool = len(store._tracks) > 0
    _pending_tracks: list[dict] = []   # accumulated new/changed track dicts
    _pending_deleted: set[str]  = set()  # accumulated orphan ids to prune
    _back_ids: set[str] = set()        # tracks of folders that were missing, listed again
    if not _deferred:
        store.enter_batch_mode()   # defer O(n) sorted-list rebuilds during scan
        # This enter has no try/finally over the Phase-1 span, so a mid-Phase-1
        # raise would leak the batch level — flag it for the queue crash handler
        # to unwind (see _drain_scan_queue).
        _prog_batch_entered = True

    for scan_root, files in dir_files.items():
        if stop:
            break                               # (Settings › Stop: the roots left are not read)
        _scoped_here = bool(scope) and scan_root in scope
        if _removed_now(scan_root):
            log.info("Scan: %s was removed while scanning — skipped", scan_root)
            if _nested:                         # (its folder's changes: the owner's)
                _requeue_to_owner(sorted(scope[scan_root]) if _scoped_here else [scan_root],
                                  scan_root)
            continue
        if not _scoped_here and _owns_nothing(scan_root):
            # (its removal began while this scan ran: its folder is the
            #  owning root's — reading it now would hide what it tags; the
            #  owner's scoped scan of it is queued)
            log.info("Scan: %s is being removed inside a root that owns its folder — skipped",
                     scan_root)
            _requeue_to_owner([scan_root], scan_root)
            continue
        await upsert_scan_dir(scan_root)
        # Nested roots: a root inside this one whose removal was undone since
        # the walk owns its folder again, which this root's walk listed: its
        # files are left out, its tracks are not this root's to prune, and
        # its own scan is queued (of its folder for a full walk, of those
        # files for a scoped one) — the files listed meanwhile may be new.
        _joined: list[str] = []
        if _nested:
            _joined = [q for q in _roots_pruned_below(scan_root, _owning_roots(store))
                       if q not in (_prune or ())]
            if _joined:
                _left_out = await asyncio.to_thread(
                    lambda fl=files, j=_joined: [f for f in fl if _inside_any(str(f), j)])
                if _left_out:
                    _out = set(_left_out)
                    files = [f for f in files if f not in _out]
                    dir_files[scan_root] = files
                    if _scoped_here:            # (those changed paths: their root's scan)
                        for f in _left_out:
                            _o = _innermost_root(str(f).split("::", 1)[0], _joined)
                            _requeue_scoped.setdefault(_o, set()).add(str(f).split("::", 1)[0])
                    else:                       # (its folder: its full, light scan)
                        _requeue_full |= set(_joined)

        # HVSC auto-detect: if this root has SID files and no HVSC DOCUMENTS
        # path is configured yet, look for one up the tree and auto-configure
        # (self-guards against overriding a user-set path).  Probe at most once
        # per scan_root per process, and never let detection break the scan.
        if (getattr(_settings, "hvsc_autodetect", True)
                and scan_root not in _hvsc_probed_roots):
            from soniqboom.core.hvsc import get_hvsc as _get_hvsc
            if (not _get_hvsc().is_configured() or _hvsc_online_only()) and not _hvsc_downloaded():
                try:
                    sid_dirs = {
                        str(Path(str(p).split("::")[0]).parent)
                        for p in files
                        if str(p).split("::")[0].lower().endswith(_SID_DETECT_EXTS)
                    }
                    if sid_dirs:
                        docs = await loop.run_in_executor(
                            None, _detect_hvsc_docs_local, sid_dirs,
                        )
                        # Mark probed only AFTER detection actually ran — a
                        # transient failure (raises) is caught below and leaves
                        # the root un-probed so the next scan retries.
                        _hvsc_probed_roots.add(scan_root)
                        if docs and await _apply_hvsc_autoconfig(docs):
                            _hvsc_new = True
                except Exception:
                    log.debug("HVSC local auto-detect failed", exc_info=True)

        def _parent_dir(fp: Path) -> str:
            return os.path.dirname(str(fp).split('::', 1)[0])

        def _unique_dirs(fl: list, root: str) -> list[str]:
            return list({os.path.dirname(str(p).split('::', 1)[0]) for p in fl} | {root})

        unique_dirs = (_unique_dirs(files, scan_root) if len(files) < 20_000
                       else await asyncio.to_thread(_unique_dirs, files, scan_root))
        hash_map = await store_hash_lookups_batch(unique_dirs)

        # ── Incremental scan: skip unchanged files ───────────────────────────
        # This involves stat() calls and uuid5 hashing for every file, which
        # is CPU-intensive for 100K+ files (181K uuid5 + 181K os.stat).
        # Running in a ThreadPoolExecutor still blocks the event loop via GIL
        # contention.  Instead we run in a *ProcessPoolExecutor* (own GIL) and
        # pass only a lightweight mtime/size map (10K entries) instead of the
        # full store, keeping pickle overhead trivial.
        #
        # OPTIMISATION: If the store has NO tracks for this scan root, skip
        # the incremental check entirely — every file needs scanning anyway,
        # and the stat() calls for 60-120K files over a network mount cost
        # 60-120+ seconds with zero benefit.

        _scoped = scope.get(scan_root) if scope else None
        if _scoped is not None:
            existing_ids = _scoped_track_ids(store, scan_root, _scoped)
            _scoped_existing = set(existing_ids)
        else:
            existing_ids = await get_track_ids_for_scan_root(scan_root)

        # Convert Path objects to strings for pickling across process boundary
        files_strs = ([str(p) for p in files] if len(files) < 20_000
                      else await asyncio.to_thread(lambda fl=files: [str(p) for p in fl]))

        # Only run incremental check if a meaningful fraction of files might
        # be unchanged.  With 1 existing track out of 60K files, stat-checking
        # all 60K (60+ seconds on a network mount) saves at most 1 extraction.
        # (A small root is always checked: skipping re-extracted every file
        # on every rescan, stamped them new and ran the post-scan passes.)
        _run_incr_check = bool(existing_ids) and len(existing_ids) > len(files) // 50
        if _scoped is not None and existing_ids:
            # A scoped scan touches few files: always compare mtime/size so a
            # touched-but-unchanged file isn't re-extracted and re-written.
            _run_incr_check = True
        if _run_incr_check:
            # {path: (mtime, file_size, track id)} of the root's indexed
            # tracks — bounded by store size, not file count; each chunk of
            # the check gets only its own files' entries.
            known: dict[str, tuple] = {}
            _eids = list(existing_ids)
            for _ci in range(0, len(_eids), 20_000):
                for tid in _eids[_ci : _ci + 20_000]:
                    trk = store._tracks.get(tid)
                    if trk:
                        known[trk.get("path") or ""] = (trk.get("mtime"), trk.get("file_size"), tid)
                await asyncio.sleep(0)

            log.info(
                "Incremental check for %s: stat-checking %d files (%d existing tracks) …",
                scan_root, len(files_strs), len(known),
            )
            _progress.current_file = f"Checking {len(files_strs):,} files for changes…"
            if on_progress:
                await on_progress(_progress)

            t0 = time.time()
            if len(files_strs) <= _STAT_POOL_MIN:
                # A small (scoped) check runs in a thread: spawning a process
                # pool costs more than stat-ing a handful of files.  A daemon
                # thread with a time limit: on a share that stopped answering
                # the files count as changed (the extraction finds the stall).
                try:
                    fresh_strs, tid_map_strs = await _in_daemon_thread(
                        _compute_incremental, files_strs, known, True, timeout=_EXTRACT_STUCK_S)
                except asyncio.TimeoutError:
                    log.warning("Incremental check for %s did not finish in %d s — its files "
                                "count as changed", scan_root, _EXTRACT_STUCK_S)
                    fresh_strs = set()
                    tid_map_strs = await asyncio.to_thread(
                        lambda: {p: str(uuid.uuid5(uuid.NAMESPACE_URL, p)) for p in files_strs})
            else:
                fresh_strs, tid_map_strs = await _check_unchanged(files_strs, known, scan_root,
                                                                  stop)
            log.info(
                "Incremental check done for %s in %.1fs: %d fresh, %d total",
                scan_root, time.time() - t0, len(fresh_strs), len(files_strs),
            )

            # Map string results back to Path keys (a thread for a big root:
            # these per-file passes were seconds of loop time at 170K files)
            def _map_back(files=files, fresh_strs=fresh_strs, tid_map_strs=tid_map_strs):
                str_to_path = {str(p): p for p in files}
                fresh_paths = {str_to_path[s] for s in fresh_strs if s in str_to_path}
                tids = {str_to_path[s]: tid for s, tid in tid_map_strs.items()
                        if s in str_to_path}
                return fresh_paths, tids, [p for p in files if p not in fresh_paths]
            if len(files) < 20_000:
                fresh_paths, track_ids_for_files, files_to_scan = _map_back()
            else:
                fresh_paths, track_ids_for_files, files_to_scan = await asyncio.to_thread(_map_back)
            skipped = len(files) - len(files_to_scan)
            if skipped:
                log.info("Incremental scan: skipping %d unchanged files", skipped)
                _progress.processed += skipped
                # The bulk-add can push ``processed`` past one or more
                # PROGRESS_EVERY multiples without firing the per-file
                # broadcast.  Push one update so the user sees the jump
                # rather than the badge sitting at the prior value
                # while ``processed`` silently advances.
                if on_progress:
                    await on_progress(_progress)
        else:
            # Too few existing tracks to justify stat-checking all files
            log.info(
                "Skipping incremental check for %s: %d existing tracks vs %d files — scanning all",
                scan_root, len(existing_ids), len(files_strs),
            )
            files_to_scan = list(files)
            skipped = 0
            # Still map every discovered file to its uuid5 id so stale cleanup
            # below can prune orphans (deleted files) — previously this was left
            # empty, so a small scan root (≤ the incr-check threshold) NEVER had
            # its deleted files pruned.  (A thread for a big root — a first
            # scan of one: ~2.5 µs a file was a loop stall of seconds.)
            def _ids(fl=files):
                return {p: str(uuid.uuid5(uuid.NAMESPACE_URL, str(p))) for p in fl}
            track_ids_for_files = (_ids() if len(files) < 20_000
                                   else await asyncio.to_thread(_ids))

        # Files an earlier scan gave up (``_GiveUps``): an automatic scan
        # leaves the ones still waiting out.  Of the others, files that
        # crashed their worker run alone first (cheap), members of an archive
        # skipped after hangs and files a probe timed out on go after the
        # rest of the root, and files that hung alone run alone last — at
        # most ``_GIVEUP_RETRY_CRASHES`` / ``_GIVEUP_RETRY_HANGS`` /
        # ``_GIVEUP_RETRY_TIMEOUTS`` a scan (the rest wait for the next), so
        # retries never hold new music up.
        gu = _giveups.get(scan_root) or _GiveUps(scan_root, {})
        first: list[Path] = []          # crash records: alone, before everything
        last: list[Path] = []           # hang records: alone, after everything
        tail: list[Path] = []           # members of a skipped archive: after the rest
        kept = 0                        # held files that keep their (older) track
        if gu.records:
            if _run_incr_check:
                for _r in gu.records.keys() & fresh_strs:
                    gu.settle(_r)       # unchanged since it was indexed: nothing to retry
            _auto = bool(scope) or light
            _wait_boxes = gu.boxes(gu.wait) if _auto else []
            _retry_boxes = [b for b in gu.boxes(set(gu.records)) if b not in _wait_boxes]

            def _split(fl=files_to_scan, gu=gu, auto=_auto, boxes=_wait_boxes, retry=_retry_boxes):
                keep: list = []
                first: list = []
                last: list = []
                tail: list = []
                held: list = []
                timeouts = 0
                for p in fl:
                    s = str(p)
                    rec = gu.records.get(s)
                    if auto and gu.holds(s, boxes):
                        held.append(p)
                    elif rec is not None and rec[2] == "hang":
                        (last if len(last) < _GIVEUP_RETRY_HANGS else held).append(p)
                    elif rec is not None and rec[2] == "timeout":
                        if s in gu.void:        # (changed: tried at once, uncounted)
                            tail.append(p)
                        else:
                            timeouts += 1
                            (tail if timeouts <= _GIVEUP_RETRY_TIMEOUTS else held).append(p)
                    elif rec is not None:
                        (first if len(first) < _GIVEUP_RETRY_CRASHES else held).append(p)
                    elif retry and "::" in s and _in_archives(s, retry):
                        tail.append(p)
                    else:
                        keep.append(p)
                return keep, first, last, tail, held
            files_to_scan, first, last, tail, _held = (
                _split() if len(files_to_scan) < 20_000 else await asyncio.to_thread(_split))
            if _held:
                kept = sum(1 for p in _held if track_ids_for_files.get(p) in existing_ids)
                log.info("%d file(s) of %s that crashed or hung their worker, or took too "
                         "long to read, in an earlier scan are not tried again yet "
                         "(Re-Index tries them sooner)",
                         len(_held), scan_root)
                _progress.processed += len(_held)
                if on_progress:
                    await on_progress(_progress)

        if stop:
            break                               # (stopped during the unchanged-file check)
        log.info(
            "Extraction starting for %s: %d files to scan, %d skipped",
            scan_root, len(files_to_scan) + len(first) + len(last) + len(tail), skipped,
        )

        # ── Extraction ───────────────────────────────────────────────────────
        # In a pool that outlives its workers (``_PoolRunner``: a file that
        # crashes or hangs its worker costs its pool, never the root).  Files
        # go out in BATCHES (``_extract_batch`` — plain files of one folder,
        # or members of one archive; up to ``_BATCH_MAX`` and about ``_BATCH_TARGET_S`` of
        # work at the pace measured so far; a worker stops a batch after
        # ``_BATCH_BUDGET_S`` and the rest is sent again): one round trip per
        # batch, not per file.  A root with few files per worker left goes
        # one file per job.  The culprit hunt stays per FILE: the files of a
        # batch whose pool crashed run again alone, together, halved while
        # they keep killing their worker (``_Group``); after a hang, one at a
        # time, alone.
        # Only a window of jobs is in flight (``INFLIGHT``; batches: one per
        # worker and two waiting), so each wait is O(window), never
        # O(files).  A suspect that hangs alone may be the file — or the
        # SOURCE stopped answering (a hung share): the hung pool is killed,
        # then the root, a file already read from it and one not read yet
        # are tried (``_source_down``); if they don't answer within a grace
        # period the rest of the root is given up (``stalled``), instead of
        # 90 s per remaining file — while they answer, only the hung file
        # is; after ``_MAX_ARCHIVE_HANGS`` members of one archive in a row
        # hung alone, the rest of that archive's members are skipped (not
        # indexed, Re-Index to retry).  So is the rest of the root when
        # ``_MAX_SOURCE_ERRORS`` files in a row failed with a source error
        # (EIO, a timeout …) and the source doesn't answer.

        track_buffer: list[dict] = []           # store rows (``_scan_row``)

        # Cached covers of the files this scan re-read (``_note_scan_art``):
        # ids whose cached cover is stale (the file changed) and the new
        # list thumbnails, written with each buffer flush.
        art_stale: list[str] = []
        art_thumbs: dict[str, bytes] = {}

        def _note_scan_art(row: dict, sm_thumb: "bytes | None") -> None:
            """A local file was (re-)read: when it changed since its cover was
            cached, that cover is stale — a re-tagged file kept showing its
            old picture before — so it is dropped (all sizes; the larger ones
            are read from the file again when asked for); the new list
            thumbnail, when the file has a cover, is stored (opportunity
            "A")."""
            tid = row.get("id")
            if not tid:
                return
            old = store.get_track(tid)
            if old is not None and abs(float(old.get("mtime") or 0)
                                       - float(row.get("mtime") or 0)) >= 1.0:
                art_stale.append(tid)
            if sm_thumb:
                art_thumbs[tid] = sm_thumb

        async def _flush_art() -> None:
            nonlocal art_stale, art_thumbs
            from soniqboom.core import art_cache
            stale, thumbs = art_stale, art_thumbs
            art_stale, art_thumbs = [], {}
            try:
                if stale:
                    await art_cache.delete_art_batch(stale)
                if thumbs:
                    await art_cache.store_art_batch(thumbs, "sm")
            except Exception:                           # noqa: BLE001 — covers never fail a scan
                log.debug("scan covers not written", exc_info=True)

        async def _flush_buffer():
            """Write buffered rows in sub-batches, yielding between chunks."""
            nonlocal track_buffer
            await _flush_art()
            if not track_buffer:
                return
            n = len(track_buffer)
            t0 = time.time()
            try:
                for i in range(0, n, WRITE_CHUNK):
                    chunk = track_buffer[i : i + WRITE_CHUNK]
                    if _deferred:
                        # Accumulate the delta off the live store: the rows
                        # a progressive write stores, byte for byte.
                        _pending_tracks.extend(chunk)
                    else:
                        store.upsert_tracks_batch(_to_owners(chunk))
                    await asyncio.sleep(0)
                log.debug("Flushed %d tracks in %.2fs", n, time.time() - t0)
            except Exception as exc:
                log.error("Flush error after %.2fs: %s", time.time() - t0, exc, exc_info=True)
            track_buffer = []

        taken = [0]                     # files taken from file_iter so far

        def _counted(it):
            for p in it:
                taken[0] += 1
                yield p
        file_iter = _counted(itertools.chain(files_to_scan, tail))
        n_files = len(files_to_scan) + len(tail)
        jobs = [0]                      # jobs formed so far
        pace: list[float] = []          # seconds per file in batches (moving average)
        source_errors = 0               # files in a row that failed with a source error
        last_ok: Path | None = None     # a file of this root read fine (probed when one hangs)
        hang_run: list[str] = []        # members of one file on disk in a row that hung alone (nothing extracted since)
        timed_out: list = []            # files a probe ran out of time on (``_probe_timed_out``)
        skipped_archives: dict[str, int] = {}   # archive whose other members are skipped → how many

        async def _tick() -> None:
            if on_progress and (_progress.processed % PROGRESS_EVERY == 0
                                or _progress.processed == total):
                await on_progress(_progress)

        async def _skip_member(path: Path, archive: str) -> None:
            skipped_archives[archive] += 1
            _progress.errors += 1
            _progress.processed += 1
            await _tick()

        async def _fail(path: Path, why: str) -> None:
            log.error("Worker error for %s: %s", path, why)
            _progress.errors    += 1
            _progress.processed += 1
            await _tick()

        async def _one(path: Path, result, sm_thumb: "bytes | None" = None) -> None:
            """One extracted file (its metadata, or the error text): buffered
            for the store or counted as an error, progress, and what the
            stall checks read.  ``sm_thumb``: its list thumbnail (a batch
            result carries it as ``_sm_thumb``) — see ``_note_scan_art``."""
            nonlocal source_errors, last_ok, hang_run
            if isinstance(result, dict) and "_sm_thumb" in result:
                sm_thumb = result.pop("_sm_thumb")
            if _not_playable_here(result):
                log.debug("Skipped %s: %s", path, result)
            elif isinstance(result, str):
                log.error("Metadata error %s: %s", path, result)
                _progress.errors += 1
                if _probe_timed_out(result):
                    timed_out.append(path)          # (recorded at the end: while the source answers)
            else:
                try:
                    row = _scan_row(result, hash_map[_parent_dir(path)], hash_map[scan_root])
                except Exception as exc:                        # noqa: BLE001
                    log.error("Failed to build track %s: %s", path, exc)
                    row = None
                if row is not None:
                    _note_scan_art(row, sm_thumb)
                    track_buffer.append(row)
                    dir_counts[scan_root] += 1
                    all_track_ids.append(row["id"])
                    if len(track_buffer) >= WRITE_BATCH:
                        await _flush_buffer()
                else:
                    _progress.errors += 1
            if gu.records and not _probe_timed_out(result):
                gu.settle(str(path))            # (an error too: its worker lived)
            _progress.processed    += 1
            _progress.current_file  = path.name
            # ``_tick`` broadcasts on the %PROGRESS_EVERY / ``== total``
            # condition — every path that counts a file does the same, or
            # the badge stalls at e.g. "99% (X/Y)".
            await _tick()
            if isinstance(result, str) and _is_source_error(result):
                source_errors += 1
            else:
                source_errors = 0                   # the source answers
                if not isinstance(result, str):
                    last_ok = path
                    hang_run = []

        async def _source_down(avoid: Path | None = None) -> bool:
            """Whether the source stopped answering: the root's listing, a
            file already read from it and one not read yet (``_unread_file``;
            never the one that hung, ``avoid``) are tried — ``_PROBE_S``
            together — again with growing pauses for up to ``_STALL_GRACE_S``
            (a share that wakes up or reconnects) before the answer is
            "down".  A stop answers "down" at once (nothing is recorded)."""
            if stop:
                return True
            fresh = _unread_file(runner.requeue, file_iter, (avoid, last_ok))
            waited, pause = 0.0, _STALL_PAUSE_S
            while True:
                if await asyncio.to_thread(_source_answers, last_ok, _PROBE_S, scan_root,
                                           fresh=fresh):
                    return False
                if _pools_closed or stop or waited >= _STALL_GRACE_S:
                    return True
                log.warning("%s doesn't answer — waiting for it (%.0f s so far)", scan_root, waited)
                _progress.current_file = f"Waiting for {Path(scan_root).name or scan_root} to answer…"
                if on_progress:
                    await on_progress(_progress)
                await asyncio.sleep(pause)
                waited += pause + _PROBE_S
                pause = min(pause * 2, 60.0)

        class _RootRun(_PoolRunner):
            def batch_n(self) -> int:
                """Files per job: a few jobs per worker for what is left, at
                most ``_BATCH_MAX`` and about ``_BATCH_TARGET_S`` of work.
                While the pace allows single files only, every 16th job is a
                pair — the pace is measured from batches."""
                left = n_files - taken[0] + len(self.requeue)
                most = min(_BATCH_MAX, left // (self.size * 4))
                n = most
                if pace:
                    n = min(n, int(_BATCH_TARGET_S / max(pace[0], 1e-6)))
                    if n < 2 <= most and jobs[0] % 16 == 15:
                        n = 2
                return max(1, n)

            def window(self) -> int:
                n = self.batch_n()
                # Batches: one per worker and two waiting — more in flight only
                # widen what a crash sends back to run alone again.
                return INFLIGHT if n <= 1 else min(INFLIGHT, max(self.size + 2, INFLIGHT // n))

            async def take(self):
                n = self.batch_n()
                items: list[Path] = []
                box = None
                while len(items) < n:
                    if self.requeue:
                        p = self.requeue.popleft()
                    else:
                        p = next(file_iter, None)
                        if p is None:
                            break
                    if skipped_archives and (sk := _in_archives(p, skipped_archives)):
                        await _skip_member(p, sk)
                        continue
                    key = _batch_key(p)
                    if items and key != box:
                        self.requeue.appendleft(p)      # starts the next job
                        break
                    box = key
                    items.append(p)
                if items:
                    jobs[0] += 1
                    return items
                if last:
                    # The main stream is done: the files that hung alone
                    # before run alone now.
                    self.suspects.extend(last)
                    last.clear()
                return None

            def job(self, items, alone=False):
                # (alone: a suspect — tracker durations from the CLI, so a
                # module that only crashes libopenmpt in-process still indexes)
                slot = None if alone else self.progress_slot()
                if slot is not None:
                    self.slots[id(items)] = (items, slot)
                if len(items) == 1:
                    if alone:
                        return _extract_one, (items[0], True)
                    if slot is None:
                        return _extract_one, (items[0],)
                    return _extract_one_tracked, (items[0], slot)
                return _extract_batch, (tuple(str(p) for p in items), _BATCH_BUDGET_S, alone,
                                        slot)

            def hung_split(self, items):
                got = self.slots.pop(id(items), None)
                if got is None or got[0] is not items:
                    return None
                at = self.progress_of(got[1])
                if at is None or at > len(items):
                    return None
                # the item the job was on runs alone; none: it never started
                # (only queued behind the hung workers)
                lone = [items[at - 1]] if at else []
                again = [p for k, p in enumerate(items) if k != at - 1]
                # … and so does an item in its second hung job: a job that
                # can't write its progress reads as never started
                lone += [p for p in again if str(p) in self.hung_before]
                again = [p for p in again if str(p) not in self.hung_before]
                self.hung_before.update(str(p) for p in again)
                return lone, again

            async def done(self, items, fut):
                self.slots.pop(id(items), None)
                if len(items) == 1:
                    path, result, _sm, _lg = await fut
                    await _one(path, result, _sm)
                    return []
                results, secs = await fut
                if results:
                    per = secs / len(results)
                    pace[:] = [per if not pace else 0.7 * pace[0] + 0.3 * per]
                for p, r in zip(items, results):
                    await _one(p, r)
                return items[len(results):]

            async def failed(self, items, exc):
                self.slots.pop(id(items), None)
                if len(items) > 1:
                    # The batch failed, not a file (those report their own
                    # errors): each runs again, alone.
                    self.suspects.extend(items)
                    return
                await _fail(items[0], str(exc))

            async def culprit(self, item, kind, exc):
                if kind == "hang":
                    # (recorded once the source answers — ``solo_hung``)
                    await _fail(item, "extraction hung (> 90 s) — skipped")
                else:
                    await _fail(item, f"{exc} — the file kills its worker; skipped")
                    gu.give_up(str(item), kind)

            async def solo_hung(self, item):
                nonlocal hang_run
                if await _source_down(avoid=item):
                    self.stalled = True             # the share, not the file: nothing recorded
                    return
                gu.give_up(str(item), "hang")
                hung = str(item)
                outer = hung.split("::", 1)[0] if "::" in hung else None
                if outer is None:
                    hang_run = []                   # a plain file never counts
                elif hang_run and hang_run[0].split("::", 1)[0] == outer:
                    hang_run.append(hung)
                else:
                    hang_run = [hung]
                if len(hang_run) >= _MAX_ARCHIVE_HANGS:
                    box = _common_archive(hang_run)
                    skipped_archives.setdefault(box, 0)
                    gu.give_up(box, "skip")
                    for p in self.drop_suspects(lambda p: _in_archives(p, (box,)) is not None):
                        await _skip_member(p, box)
                    hang_run = []

            async def after_round(self):
                nonlocal source_errors
                if source_errors >= _MAX_SOURCE_ERRORS and not self.stalled and not self.gone:
                    if await _source_down():
                        self.stalled = self.dead = True     # the rest of the root is given up
                    else:
                        source_errors = 0                   # the source answers: these files fail
                # Honour the pause flag BEFORE submitting new work — paused
                # scans drain the in-flight window naturally and then idle
                # at this gate until the user clicks Resume.  In-flight
                # jobs keep running; the gate only blocks new submissions.
                await _await_resume()
                await asyncio.sleep(0)  # yield to event loop every iteration

            async def lost(self, items, why):
                n = len(items)
                if why == "late":
                    # Failures that reached us after the root was given up
                    # (late news from a replaced pool): counted, not lost.
                    log.error("%d more file(s) of %s not indexed (Re-Index to retry)", n, scan_root)
                elif why == "stopping":
                    log.info("Server stopping — %d file(s) of %s not indexed "
                             "this time", n, scan_root)
                elif why == "stopped":
                    # (Settings › Stop: not errors — the next scan reads them)
                    log.info("Scan stopped — %d file(s) of %s not read this time", n, scan_root)
                    return
                elif why == "stalled":
                    log.error("Extraction stalled on %s — %d file(s) not indexed "
                              "(Re-Index to retry)", scan_root, n)
                else:
                    log.error("Extraction pool died again while scanning %s — "
                              "%d file(s) not indexed (Re-Index to retry)", scan_root, n)
                _progress.errors += n
                _progress.processed += n
                await _tick()

            def drain(self):
                left = list(file_iter) + last
                last.clear()
                return left

        runner = _RootRun(max(1, min(SCAN_WORKERS, total)), executor,
                          where=f" while scanning {scan_root}", stop=stop)
        runner.slots = {}                   # id(job items) → (items, progress slot)
        runner.hung_before = set()          # files sent back in line after a hang
        runner.suspects.extend(first)       # files that crashed their worker before: alone, first
        try:
            await runner.run()
        finally:
            executor = runner.executor
            pools.append(executor)
        stalled = runner.stalled
        if runner.gone:
            _gave_up_roots.add(scan_root)
        for box, n in skipped_archives.items():
            log.error("Extraction hung on %d members of %s in a row — its other %d member(s) "
                      "were skipped, not indexed (Re-Index to retry)", _MAX_ARCHIVE_HANGS, box, n)

        # Files a probe ran out of time on are remembered (``_GiveUps`` kind
        # "timeout") only while the source answers — a share that was slow
        # to read must not hide good files from the automatic scans.
        if timed_out and not stalled and not stop:
            if await asyncio.to_thread(_source_answers, timed_out[0], listing=scan_root,
                                       fresh=timed_out[-1]):
                for _p in timed_out:
                    gu.give_up(str(_p), "timeout")
            else:
                log.warning("%s didn't answer after %d file(s) took too long to read: "
                            "they are read again at the next scan", scan_root, len(timed_out))

        # Flush any remaining tracks for this root
        await _flush_buffer()
        try:
            await gu.save(store, _GIVEUP_KEY + path_hash(scan_root),
                          wanted=lambda r=scan_root: not _removed_now(r))
        except Exception:                                   # noqa: BLE001 — never fails the scan
            log.warning("could not save what %s's scan gave up", scan_root, exc_info=True)
        if stop and not _deferred:
            # Settings › Stop: what this root read is kept (flushed above),
            # but its extraction is partial — no stale cleanup, no folder
            # count, and the roots after it are not read.
            log.info("Scan stopped in %s — nothing is removed", scan_root)
            break
        # (Stopped, deferred: the root's walk listed it whole, so its stale
        #  rows are worked out below as for a whole scan — but only as the old
        #  halves of moves: the commit pairs them with the files this scan
        #  read and deletes nothing else.  Then the loop ends.)

        # ── Stale track cleanup ──────────────────────────────────────────────
        # ``track_ids_for_files`` maps EVERY discovered file to its uuid5 id (in
        # both the incremental and skip-incremental branches), so ``expected_ids``
        # is the authoritative set of tracks that still have a file under this
        # root.  Anything the store holds under the root that ISN'T in that set is
        # an orphan (its file was deleted) and gets pruned — the fix for small
        # roots whose incremental check was skipped, which the old
        # ``_run_incr_check and track_ids_for_files`` guard silently dropped,
        # leaving deleted files in the index forever.
        #
        # SAFETY — three layers, so a transient/degraded read never wipes tracks:
        #   1. An inaccessible root fails ``is_dir()`` at discovery and never
        #      reaches this loop (absent from ``dir_files``).
        #   2. A root whose walk hit a read error (``walk_errors``) has a PARTIAL
        #      listing → skip pruning entirely.
        #   3. A root that lists ZERO files is ambiguous — genuinely emptied vs a
        #      silent mount failure (SMB/NFS stale handle reads empty without
        #      raising) vs a healthy archive-only root after "scan zips" is turned
        #      off — so never mass-delete on that signal, at ANY count.  Only a
        #      readable root that STILL lists files can have its orphans pruned;
        #      its live siblings prove the enumeration is real.  A genuinely
        #      emptied root is cleared explicitly via "remove folder".
        expected_ids = set(track_ids_for_files.values())
        if store._absent_ids:
            # (files of folders that were missing, listed again: present —
            # written at the commit, ``_mark_absent``)
            _back_ids |= expected_ids & store._absent_ids
        if _scoped is not None:
            # The deferred store is untouched since the lookup above; a
            # progressive write only ADDS this scan's own (expected) ids.
            existing_ids = _scoped_existing
        else:
            existing_ids = await get_track_ids_for_scan_root(scan_root)
        orphan_ids = existing_ids - expected_ids
        _skipped_roots = ([*_roots_pruned_below(scan_root, _prune), *_joined]
                          if orphan_ids else ())
        if _skipped_roots:
            # Nested roots: the walk skipped the roots inside this one, so a
            # track of this root in their folders (a removal begun meanwhile
            # handed it over, or an older scan's tag) is not known to be gone.
            orphan_ids = {tid for tid in orphan_ids
                          if not _inside_any((store._tracks.get(tid) or {}).get("path") or "",
                                             _skipped_roots)}
        if orphan_ids and _failed_archives:
            # An archive that exists but couldn't be read this time: its
            # indexed members are not deletions (a later readable scan decides).
            orphan_ids = {tid for tid in orphan_ids
                          if not _in_failed_archive((store._tracks.get(tid) or {}).get("path") or "",
                                                    _failed_archives)}
        if (_scoped is not None and orphan_ids and scan_root not in walk_errors and not stalled
                and not stop):              # (stopped: no live check — a hung mount)
            # Scoped: the changed file / folder is gone (or lost files) while
            # the root is still mounted → a genuine deletion.  Never on a root
            # that reads empty (a dropped mount looks exactly like that).
            if await asyncio.to_thread(_root_is_live, scan_root):
                if _deferred:
                    _pending_deleted |= orphan_ids
                else:
                    await _carry_renamed_members(orphan_ids)
                    await delete_track_ids(list(orphan_ids))
                    _changed = True
                log.info("Stale cleanup (scoped): %d track(s) removed under %d "
                         "changed path(s) of %s", len(orphan_ids), len(_scoped), scan_root)
            else:
                log.warning("Stale cleanup (scoped): %s reads empty or unreadable — "
                            "not pruning %d track(s)", scan_root, len(orphan_ids))
        elif _scoped is not None:
            pass
        elif scan_root in walk_errors:
            # os.walk hit a read error somewhere under this root, so ``files`` is
            # only a PARTIAL listing — pruning now would delete tracks whose
            # files are merely unreadable (permission denied, a flaky mount),
            # not deleted.  Skip; the next clean scan prunes genuine deletions.
            log.warning(
                "Stale cleanup: skipping %s — its scan hit read errors, so the "
                "file listing is incomplete (won't prune from a partial read).",
                scan_root,
            )
        elif not files:
            # ZERO files enumerated (no read error) is ambiguous — a genuinely
            # emptied folder looks identical to a silently-failed mount (an SMB/NFS
            # stale handle can read as empty rather than raising) or a healthy
            # archive-only root after "scan zips" is turned off.  Never mass-delete
            # on that signal, at ANY track count — this matches the remote
            # ghost-cleanup rule (never prune a zero-entry listing).  A root that
            # was genuinely emptied is cleared explicitly via "remove folder"
            # (DELETE /api/admin/dirs → delete_tracks_by_scan_root), not by a
            # scan that could just as easily be seeing a dropped mount.
            if existing_ids:
                log.info(
                    "Stale cleanup: %s listed 0 files — leaving its %d tracks in "
                    "place (won't prune a zero-listing root; remove the folder to "
                    "clear a genuinely-emptied one).", scan_root, len(existing_ids),
                )
        elif orphan_ids:
            # The root is readable and still lists files, so an orphan here is a
            # genuinely-deleted file (its live siblings prove the enumeration is
            # real).  Prune it — queue for the deferred delta apply, else straight
            # from the live store.
            if _deferred:
                _pending_deleted |= orphan_ids
                log.info("Stale cleanup: %d orphan tracks queued for removal for %s",
                         len(orphan_ids), scan_root)
            else:
                await _carry_renamed_members(orphan_ids)
                orphan_count = await delete_track_ids(list(orphan_ids))
                _changed = _changed or orphan_count > 0
                log.info("Stale cleanup: removed %d orphan tracks for %s", orphan_count, scan_root)
        else:
            log.debug("Stale cleanup: no orphans for %s", scan_root)

        if stop:
            log.info("Scan stopped in %s — only moved files' old rows are removed", scan_root)
            break
        # A scoped scan saw only part of the root: its count is recomputed from
        # the store once the delta is committed (below).
        if not _removed_now(scan_root):
            await upsert_scan_dir(scan_root, track_count_val=(
                None if _scoped is not None else skipped + kept + dir_counts[scan_root]))

    # Publish the scan result.  Re-scan (deferred) path: apply the accumulated
    # delta to the LIVE store in one batch via its own concurrency-safe
    # upsert/delete — the live store was untouched for the whole extract phase,
    # so browse/search/playback stayed responsive; this brief batch at the end
    # is the only moment the live view changes.  Because we apply a delta (only
    # the scan's own ids) rather than overwrite the store, concurrent writes to
    # other tracks during the extract survive, and memory stays consistent with
    # the AOF.  First scan (progressive) path: exit batch mode, rebuilding the
    # live indexes in place with yield points.
    # (rows of a root being removed or removed meanwhile go to the root
    #  owning their folder first: only rows no root owns are dropped below)
    _pending_tracks = _to_owners(_pending_tracks)
    _gone = [r for r in dir_files if _removed_now(r)]
    if _gone:
        from soniqboom.core.data import path_hash as _ph_gone
        _gone_h = {_ph_gone(r) for r in _gone}
        _pending_tracks = [t for t in _pending_tracks if t.get("scan_root_hash") not in _gone_h]
        _pending_deleted = {tid for tid in _pending_deleted
                            if (store._tracks.get(tid) or {}).get("scan_root_hash") not in _gone_h}
    _stop_old: set = set()
    if stop and _pending_deleted:
        # Settings › Stop: a stopped scan deletes nothing — not even the
        # orphans of a root read before the stop (the next whole scan decides)
        # — but the old row of a file it read under a new name (a move,
        # paired below as a whole scan pairs it): its rating, plays and the
        # rest go over to the new row now, before anyone plays the new one.
        _stop_old, _pending_deleted = _pending_deleted, set()
    if _deferred:
        # Disjointness guard: _pending_tracks / _pending_deleted accumulate
        # across ALL roots, so with nested/overlapping registered roots a stale
        # orphan id from one root could otherwise delete a track another root
        # just (re-)extracted.  An upsert always wins over a delete.
        if _pending_deleted or _stop_old:
            _pending_deleted -= {t["id"] for t in _pending_tracks}
            _stop_old -= {t["id"] for t in _pending_tracks}
        from soniqboom.core import track_moves as _tm
        _made_stale: list[str] = []
        # A re-extracted file whose metadata equals the stored track (touched,
        # rewritten identically, copied over itself) only needs its mtime/size
        # refreshed: no re-index, and it is not a library change.  A genuinely
        # changed one keeps the stored ``added_at`` (it is not a new track)
        # and duplicate annotation (re-grouped below).
        _touch: list[tuple[str, dict]] = []
        _material: list[dict] = []
        _old_versions: dict[str, "dict | None"] = {}
        for _i, _td in enumerate(_pending_tracks):
            if _tm.file_changed(store._tracks.get(_td["id"]), _td):
                _made_stale.append(_td["id"])
            _old, _patch = _classify_reextract(store, _td)
            if _patch is not None:
                _touch.append((_td["id"], _patch))
            else:
                _old_versions[_td["id"]] = _old
                _material.append(_td)
            if _i % 2000 == 1999:
                await asyncio.sleep(0)
        # A file that changed on disk (another size, checksum or time) no
        # longer plays what was made from it: its renders, transcodes, VU data
        # and waveform go before the commit — as a share's scan does.
        if _made_stale:
            await _purge_made_from(_made_stale)
        # Moved / renamed files (a folder renamed, tunes an HVSC update moved,
        # a move the watcher saw): a row no longer listed and a new row that
        # are the same file (``track_moves.match_moves``) — the new row takes
        # over what the old one carried here, and its user data at the commit.
        # The two halves of a move may also come in two passes (the watcher
        # scans a folder still receiving events later; a walk with a read error
        # prunes nothing): the rows kept as missing are old candidates too, and
        # while rows are no longer listed, the rows added lately are new ones
        # (``_recent_ids``).
        _new_rows = {_td["id"]: _td for _td in _material if _old_versions.get(_td["id"]) is None}
        _moved: dict = {}                  # → new rows of this pass (carried here)
        _moved_post: dict = {}             # → rows stored by an earlier pass
        _gone_rows: dict = {}
        _seen_now = {_td["id"] for _td in _pending_tracks}
        _absent_old = ((store._absent_ids - _back_ids - _seen_now) if _new_rows and not stop
                       else set())          # (stopped: the roots not read may list them again)
        # (stopped: ``_stop_old`` are old halves only — unpaired, they stay)
        _old_c = _pending_deleted | _stop_old | _absent_old
        if _old_c:
            _recent = (_recent_ids(store, _old_c | _seen_now)
                       if _pending_deleted or _stop_old else [])
            if _new_rows or _recent:
                _all, _gone_rows = await _find_moves(store, _old_c, _new_rows, _recent)
                if stop:
                    # (stopped: the same bytes only — a pair on the size and the
                    #  file's time alone may be a look-alike the scan read
                    #  while the file's real new name was not read yet)
                    _all = {o: n for o, n in _all.items()
                            if (_k := _tm.strong_key(_gone_rows[o])) is not None
                            and _k == _tm.strong_key(_new_rows.get(n) or store._tracks.get(n) or {})}
                _moved = {o: n for o, n in _all.items() if n in _new_rows}
                _moved_post = {o: n for o, n in _all.items() if n not in _new_rows}
            for _o, _n in _moved.items():
                _new_rows[_n].update(_tm.carried_fields(_gone_rows[_o], _new_rows[_n]))
        # The other rows no longer listed: deleted, or kept as unavailable while
        # their folder is missing (``_settle_orphans``).  (Moved rows go.)
        _absent_mark: list[str] = []
        _rest = _pending_deleted - set(_moved) - set(_moved_post)
        _gone_now: set = set()
        if _rest:
            _absent_mark, _gone_now = await _settle_orphans(store, _rest)
        _pending_deleted = set(_moved) | set(_moved_post) | _gone_now
        if _stop_old:
            log.info("Scan stopped — %d stale track(s) are left for the next scan "
                     "(%d moved file(s) handed over)",
                     len(_stop_old - _pending_deleted), len(_stop_old & _pending_deleted))
        _taken = set(_moved.values())
        _by_root: dict[str, dict] = {}
        if _new_rows:
            _root_of = {path_hash(r): r for r in dir_files}
            for _nid, _td in _new_rows.items():
                _r = _root_of.get(_td.get("scan_root_hash"))
                if _r is not None and _nid not in _taken:
                    _by_root.setdefault(_r, {})[_nid] = _td

        async def _hand_over_moves() -> None:
            """(after the upserts, before the deletes)"""
            if _moved:
                await _hand_over_user_data(_moved, "Scan", carry=False)
            if _moved_post:
                await _hand_over_user_data(_moved_post, "Scan", old_rows=_gone_rows)
            for _r, _rows in _by_root.items():
                try:
                    await _rerooted_moves(store, _r, _rows)
                except Exception:                       # noqa: BLE001 — never fails the scan
                    log.warning("Scan: handing user data over from another address of %s "
                                "failed", _r, exc_info=True)
        for _tid in _pending_deleted:
            _old_versions[_tid] = store._tracks.get(_tid)
        for i in range(0, len(_touch), 500):          # cheap: no index is touched
            store.update_track_fields_batch(_touch[i : i + 500])
            await asyncio.sleep(0)
        from soniqboom.api.fstree import root_commit as _root_commit
        # Browse clicks during the commit keep the pre-commit rows (no rebuild
        # from a half-committed store) until the patch below lands — on every
        # root the commit touches, the old root of a re-tagged track too.
        _old_roots = {(o or {}).get("scan_root_hash") for o in _old_versions.values()} - {None, ""}
        _old_roots |= {t.get("scan_root_hash") for t in _material} - {None, ""}
        with _root_commit({path_hash(r) for r in dir_files} | _old_roots):
            if _material or _pending_deleted:
                _changed = True
                _dup_delta = _old_versions
                if len(_material) + len(_pending_deleted) <= _SMALL_COMMIT:
                    # A small delta (a watcher scan, a few edited files) is merged
                    # into the live sorted indexes per track (~1 ms each) — batch
                    # mode would re-sort every sorted index of the whole library.
                    for i in range(0, len(_material), 25):
                        store.upsert_tracks_batch(_drop_removed_roots(_material[i : i + 25]))
                        await asyncio.sleep(0)
                    await _hand_over_moves()
                    await _carry_renamed_members(_pending_deleted)
                    _del = list(_pending_deleted)
                    for i in range(0, len(_del), 50):
                        await delete_track_ids(_del[i : i + 50])
                else:
                    # Batch mode defers the O(n log n) sorted-index rebuild to a single
                    # pass in _async_exit_batch_mode; the per-chunk yields keep the loop
                    # responsive while the delta is applied.
                    #
                    # Self-heal a batch depth leaked by a crashed prior scan: local
                    # scans are queue-serialized, so a nonzero depth with no remote
                    # scan active (``_current_remote_dirs`` is populated at remote-scan
                    # start, before that scan enters batch mode) is stale and would
                    # otherwise wedge every future rebuild at the depth>0 early-return.
                    if store._batch_depth != 0 and not _current_remote_dirs:
                        store._batch_depth = 0
                    store.enter_batch_mode()
                    try:
                        for i in range(0, len(_material), WRITE_CHUNK):
                            store.upsert_tracks_batch(_drop_removed_roots(_material[i : i + WRITE_CHUNK]))
                            await asyncio.sleep(0)
                        await _hand_over_moves()
                        if _pending_deleted:
                            await _carry_renamed_members(_pending_deleted)
                            _del = list(_pending_deleted)
                            for i in range(0, len(_del), 500):
                                await delete_track_ids(_del[i : i + 500])
                    finally:
                        # Mirror the remote-scan wrapper's proven guard: shield so a
                        # cancellation can't interrupt the rebuild mid-flight, and never
                        # let a raise leave the store stuck in batch mode (NEW-6).
                        try:
                            await asyncio.shield(_async_exit_batch_mode(store))
                        except BaseException:
                            store._batch_mode = False
                            log.exception("exit_batch_mode failed after scan commit")
                log.info("Scan commit: applied %d upserts + %d deletes to live store "
                         "(%d unchanged re-reads refreshed)",
                         len(_material), len(_pending_deleted), len(_touch))
                await _refresh_browse_after_commit(store, _old_versions)
            elif _touch:
                log.info("Scan commit: %d re-read file(s) unchanged — mtime refreshed only",
                         len(_touch))
            else:
                # Nothing changed (incremental re-scan, all files skipped) — the live
                # store is already correct, so do NO work at all: no rebuild, no swap.
                log.debug("Scan: no track changes — skipping commit (live unchanged)")
            # Tracks of folders missing for now, and of folders back again
            # (no library change: their rows stay; ``availability`` lists them).
            await _mark_absent(store, [t for t in _absent_mark if t not in _pending_deleted],
                         _back_ids)
    else:
        await _async_exit_batch_mode(store)
        _prog_batch_entered = False   # progressive batch section closed cleanly
        _changed = _changed or bool(all_track_ids)
        # (a first scan into an empty library: a folder removed with its
        #  tracks and added again elsewhere takes its kept user data back)
        _want = [r for r in dir_files if _rerooted_sources(store, r)] if all_track_ids else []
        if _want:
            _hs = {path_hash(r): r for r in _want}
            _by_root_p: dict[str, dict] = {}
            for _i, _tid in enumerate(all_track_ids):
                _t = store._tracks.get(_tid)
                _r = _hs.get((_t or {}).get("scan_root_hash"))
                if _r is not None:
                    _by_root_p.setdefault(_r, {})[_tid] = _t
                if _i % 5000 == 4999:
                    await asyncio.sleep(0)
            for _r, _rows in _by_root_p.items():
                try:
                    await _rerooted_moves(store, _r, _rows)
                except Exception:                       # noqa: BLE001 — never fails the scan
                    log.warning("Scan: handing user data over from another address of %s "
                                "failed", _r, exc_info=True)

    if scope and _changed:
        from soniqboom.core.data import path_hash as _ph
        for _root in scope:
            if _root in dir_files and not _removed_now(_root):
                await upsert_scan_dir(_root, track_count_val=len(
                    store._tag_scan_root_hash.get(_ph(_root), ())))

    if _content_relisted and not stop:
        # (After the commit: a scan cut short lists them again next time.)
        await loop.run_in_executor(None, _note_local_named,
                                   [a for a in _content_relisted if a not in _failed_archives])
    log.info(
        "Phase 1 complete: %d tracks written in %.1fs",
        len(all_track_ids), time.time() - _progress.started_at,
    )

    # ── Phase 1.5: Duplicate detection ──────────────────────────────────────
    # Heavy compute in a subprocess (own GIL — no event loop starvation).
    # Results applied back in small batches with yield points.
    #
    # On a 270K-track library this step takes ~4 min, during which the UI
    # would otherwise show stale state from the extract phase
    # ("Checking 795 files for changes…" with per-share paths listed).
    # Surface the phase via ``_progress.current_file`` and broadcast so
    # the progress label flips to "Detecting duplicates…" immediately —
    # the user sees that something specific is happening instead of
    # assuming the scan is stuck.
    # Nothing added, updated or removed → the duplicate groups, HVSC data and
    # aggregations are all still right: skip the (library-wide) passes.  The
    # folder watcher's rescans are usually exactly this.
    for d in ([] if stop else _fp_record):     # (stopped: the next scan enumerates again)
        if (d not in _gave_up_roots and not _removed_now(d)
                and get_store().get_config(_FP_KEY + path_hash(d)) != _fp):
            get_store().set_config(_FP_KEY + path_hash(d), _fp)
    for d in _gave_up_roots:
        # Files of the root were given up (a stalled share, pools that kept
        # dying, a stop): its next automatic scan enumerates it in full, so
        # archive members never indexed are listed — and tried — again.
        if get_store().get_config(_FP_KEY + path_hash(d)) is not None:
            get_store().set_config(_FP_KEY + path_hash(d), None)

    if not _changed:
        log.info("Scan: nothing changed — skipping duplicate detection and post-scan passes")

    # HVSC: apply per-tune durations + STIL to SID tracks now that they're
    # indexed.  SID extraction runs in worker processes whose HVSC singleton is
    # unconfigured (spawn), so this main-process join — keyed on the cached
    # ``sid_md5`` — is what actually updates the tracks.  Covers both a
    # pre-configured HVSC and one auto-detected during THIS scan.  Idempotent.
    try:
        from soniqboom.core.hvsc import get_hvsc
        if (_changed or _hvsc_new) and get_hvsc().is_configured() and any(
            str(p).split("::")[0].lower().endswith(_SID_DETECT_EXTS)
            for fl in dir_files.values() for p in fl
        ):
            from soniqboom.core.hvsc_apply import apply_hvsc_to_library
            _hvsc_ids = (set(_dup_delta) if (not _hvsc_new and _dup_delta is not None)
                         else None)
            await apply_hvsc_to_library(reload=False, ids=_hvsc_ids)
    except Exception:
        log.debug("HVSC post-scan apply failed", exc_info=True)

    # Duplicate groups: re-group whatever this scan (and the HVSC apply above,
    # and any edit since the last pass) changed — incrementally for a small
    # delta, the full subprocess pass for a big one.
    if (_changed or _hvsc_new) and stop:
        # (stopped: the re-group runs in the background, after the scan —
        # the changes stay pending in the store meanwhile — at once, even
        # a full pass: ``_regroup_after_stop``)
        _regroup_after_stop()
    elif _changed or _hvsc_new:
        _progress.current_file = "Detecting duplicates…"
        if on_progress:
            await on_progress(_progress)
        _dt = asyncio.ensure_future(_regroup_duplicates_now())
        try:
            if stop.future is not None:
                # (a stop meanwhile: the pass ends in the background — a full
                #  one takes minutes on a big library — and the scan now)
                await asyncio.wait((_dt, stop.future), return_when=asyncio.FIRST_COMPLETED)
            if _dt.done():
                _dt.result()
            else:
                _scene_autoapply_tasks.add(_dt)         # (a strong ref; shutdown cancels it)
                _dt.add_done_callback(_scene_autoapply_tasks.discard)
                _dt.add_done_callback(
                    lambda t: t.cancelled() or t.exception() is None
                    or log.error("Duplicate detection failed (non-fatal): %s", t.exception()))
        except asyncio.CancelledError:
            _dt.cancel()
            raise
        except Exception as exc:
            log.error("Duplicate detection failed (non-fatal): %s", exc)

    if _changed:
        _progress.current_file = "Refreshing aggregations…"
        if on_progress:
            await on_progress(_progress)
        from soniqboom.api.library import invalidate_agg_cache
        invalidate_agg_cache()

    # Nested roots: what this scan left to another root (a removal begun or
    # undone while it ran) — that root's scan, queued (it runs after this).
    for _r in _requeue_full:
        _requeue_scoped.pop(_r, None)               # (its full scan covers those paths)
    if stop:
        # (stopped: no full scan is queued — but the folder watcher's changed
        #  paths a stopped scoped scan held are queued again, as a kept
        #  queued scoped scan is: else they would wait for the next full scan)
        _requeue_full.clear()
        _requeue_scoped.clear()
        for _r, _paths in (scope or {}).items():
            if _r in dir_files and not _removed_now(_r):
                _requeue_scoped.setdefault(_r, set()).update(_paths)
    try:
        if _requeue_full:
            await start_scan(sorted(_requeue_full), rescan_if_running=True, light=True)
        if _requeue_scoped:
            await start_scan([], scope={r: sorted(v) for r, v in _requeue_scoped.items()})
    except Exception:                                   # noqa: BLE001 — never fails the scan
        log.warning("Queueing the nested roots' own scans failed", exc_info=True)

    counted.clear()                             # (counted down here, not by _run_scan)
    _scan_stops.discard(stop)                   # (its end frame says stopped, not stopping)
    _end = _count_scan_down(on_progress, _changed)

    if on_progress:
        await on_progress(_progress)
    else:
        await _send_scan_end(_end)

    return _changed


# ── Public API ────────────────────────────────────────────────────────────────

# (dirs, on_progress, scope): ``scope`` None = full scan of every dir; a dict
# root → changed paths = a scoped (folder-watcher) scan of just those paths.
# 4th field ``light``: an AUTOMATIC full scan (startup reconcile, the
# watcher's full fallback) — unchanged archives are listed from the store.
_scan_queue: list[tuple[frozenset[str], Callable | None,
                        "dict[str, frozenset[str]] | None", bool]] = []
_current_scan_dirs: frozenset[str] = frozenset()
_current_scan_scoped: bool = False       # the running local scan is a scoped (watcher) one
_current_scan_light: bool = False        # … an automatic ("light") full one
_SCOPED_MERGE_MAX = 4096                  # merged queued scope per root beyond this → full scan

_current_remote_dirs: set[str] = set()   # active remote scan roots
# True while the PROGRESSIVE (first-scan) path holds an un-try/finally'd
# ``enter_batch_mode`` — lets the queue's crash handler unwind exactly that
# scan's one batch level without clobbering a concurrent remote scan's depth.
_prog_batch_entered: bool = False


def _reset_scan_state() -> None:
    """``begin_run``: the scan state a previous server run in this process
    left behind — its event loop closed under a running scan (one still
    pending then never counted itself down: ``_run_scan`` leaves a later
    run's count alone), its pause event bound
    to that loop — back to idle; a batch level the progressive first-scan
    path left open is unwound (as ``_drain_scan_queue`` does after a crash)."""
    global _pause_event, _scan_count, _scan_task, _progress, _prog_batch_entered
    global _current_scan_dirs, _current_scan_scoped, _current_scan_light
    global _loud_running, _busy_loud, _busy_changed, _busy_shown, _twin_task
    _loud_running = 0
    _twin_task = None
    _busy_loud = _busy_changed = _busy_shown = False
    _busy_dirs.clear()
    _pause_event = None
    _scan_task = None
    _scan_stops.clear()
    _scan_queue.clear()
    _current_scan_dirs = frozenset()
    _current_scan_scoped = False
    _current_scan_light = False
    _current_remote_dirs.clear()
    if _scan_count or _progress.running:
        _scan_count = 0
        _progress = ScanProgress()
    if _prog_batch_entered:
        try:
            store = get_store()
            if store._batch_depth > 0:
                store._batch_depth -= 1
                if store._batch_depth == 0:
                    store._batch_mode = False
                    store._rebuild_sorted_indexes()
                    store._sorted_dirty = False
        except Exception:                                   # noqa: BLE001
            log.exception("could not unwind a scan's batch state")
        _prog_batch_entered = False


# Post-scan scene enrichment — a single COALESCING runner so no scan's
# enrichment delta is ever dropped.  Every drain sets a ``pending`` flag; the
# runner loops while pending is set, so a scan that drains WHILE a prior apply
# is running (or right after one) still gets folded in on the next pass instead
# of being stranded until some unrelated future scan (QA round-1 MAJOR).  Strong
# refs keep the task alive; a settle sleep coalesces bursts so a folder-watch
# storm can't re-churn the whole library back-to-back on a small host.
#
# One runner, fixed order: Modland (fills/corrects the artist Demozoo's
# composer match reads, and sets game albums) → the UADE song database (fills
# what is still empty) → Demozoo → the one-time header
# game backfill → the folder-album pass (after Modland, so a Modland game
# wins over a folder guess without a replace round-trip).
_scene_autoapply_tasks: set = set()
_scene_autoapply_pending = False
_scene_autoapply_running = False
_SCENE_AUTOAPPLY_SETTLE_S = 10
# How long a post-scan pass waits for the local one-time header-game backfill
# to finish before the shares' backfills (``repair.wait_idle``).
_BACKFILL_WAIT_S = 10.0
# ``scan_root_hash`` of the remote roots whose one-time header-game backfill
# (``repair.run_remote_album_backfill``) waits for the runner.
_remote_backfill_pending: set[str] = set()
# Catalogue roots whose open pages re-read once the runner's applies have
# taken their rows in (``announce_after_enrichment``).
_enrichment_announce: set[str] = set()


def _scene_enrichment_wanted() -> bool:
    from soniqboom.core import demozoo, scene_metadata, songdb
    if scene_metadata.has_index():
        return True
    if songdb.has_index() and songdb.auto_apply_enabled():
        return True
    return demozoo.has_index() and demozoo.auto_apply_enabled()


_dup_runner_task: "asyncio.Task | None" = None
_DUP_REGROUP_SETTLE_S = 3.0        # a burst of edits → one re-group
_DUP_FULL_MIN_INTERVAL_S = 600.0   # background full passes (big remote deltas) ≤ 1 / 10 min
_dup_full_last = float("-inf")
# A stopped local scan's changes: the runner's next pass skips the rate limit
# once (``_regroup_after_stop``) — as the scan's own end-of-scan pass would
# have, had it run to its end.  Cleared when a pass takes the changes.
_dup_full_now = False


_DUP_PENDING_KEY = "dup_regroup_pending"   # persisted: changes not yet re-grouped
# Persisted: the grouping revision the stored annotations were made with.
# An older one is healed at start (``_regroup_old_grouping``).
# 1: the Duplicates view of 2.3.3 and before re-grouped the library without
#    paths and twins — a collection's tunes grouped with library files, which
#    an incremental re-group never revisits.
_DUP_GROUPING_REV_KEY = "dup_grouping_rev"
_DUP_GROUPING_REV = 1
_dup_lock_pair: "tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None" = None


def _dup_lock() -> asyncio.Lock:
    """One re-group at a time (per event loop): a background full pass
    computed from an older snapshot must not land over a newer incremental
    result."""
    global _dup_lock_pair
    loop = asyncio.get_running_loop()
    if _dup_lock_pair is None or _dup_lock_pair[0] is not loop:
        _dup_lock_pair = (loop, asyncio.Lock())
    return _dup_lock_pair[1]


from soniqboom.core.access import library_wide as _library_wide  # noqa: E402 — (core/access.py: runs unrestricted)


@_library_wide
async def _regroup_duplicates_now(*, background: bool = False) -> None:
    """Re-group the duplicate groups touched by the store's pending changes
    (``TrackStore.take_dup_dirty``): incrementally for up to
    ``_DUP_INCR_MAX`` tracks, else one full pass.  While a batch section holds
    the sorted indexes (a remote scan) the changes stay pending for the
    runner.  A pass that fails puts the work back (as a full pass)."""
    global _dup_full_last, _dup_full_now
    store = get_store()
    if background:
        # A background FULL pass is rate-limited.  The wait happens outside the
        # lock and before taking the pending set (a scan ending meanwhile takes
        # it and re-groups itself), and scans are re-checked after it.  (In
        # steps: a stopped scan's changes end it early, ``_dup_full_now``.)
        while store._dup_dirty_overflow and not _dup_full_now:
            wait = _dup_full_last + _DUP_FULL_MIN_INTERVAL_S - time.monotonic()
            if wait <= 0:
                break
            await asyncio.sleep(min(wait, _DUP_REGROUP_SETTLE_S))
        while (_scan_task is not None and not _scan_task.done()) or store._batch_mode:
            await asyncio.sleep(2)
    lock = _dup_lock()
    if not background and lock.locked():
        # A background pass is running: this scan's changes stay pending and
        # the runner (which loops while anything is pending) takes them —
        # the scan queue doesn't wait seconds behind a full pass.
        _ensure_dup_runner()
        return
    async with lock:
        if store._batch_mode or "_sorted_duration" in store._dirty_sorted:
            _ensure_dup_runner()
            return
        # Online-collection tunes that are library files follow the library
        # (core/source_twins.py): what changed is marked before it is taken
        # (recomputed only when a write or the collections may have moved it).
        from soniqboom.core import source_twins
        await source_twins.refresh_async(store, regroup=False, if_stale=True)
        delta, overflow = store.take_dup_dirty()
        _dup_full_now = False                   # (taken: a stopped scan's changes too)
        if not delta and not overflow:
            _clear_dup_pending(store)
            return
        try:
            done = False
            if not overflow and len(delta) <= _DUP_INCR_MAX:
                try:
                    done = await _run_duplicate_detection_incremental(delta)
                except Exception:                           # noqa: BLE001 — full pass below
                    log.warning("Incremental duplicate detection failed — running the "
                                "full pass", exc_info=True)
            if not done:
                _dup_full_last = time.monotonic()
                await _run_duplicate_detection_async()
        except BaseException:
            store._dup_dirty_overflow = True             # put the work back
            raise
        _clear_dup_pending(store)


@_library_wide
async def regroup_duplicates_full() -> int:
    """Re-group the whole library now (``POST /api/smart/duplicates/recompute``):
    the full pass, after any re-group in flight (``_dup_lock``), taking the
    pending changes with it.  Returns how many tracks' annotation changed."""
    global _dup_full_last, _dup_full_now
    store = get_store()
    async with _dup_lock():
        from soniqboom.core import source_twins
        await source_twins.refresh_async(store, regroup=False, if_stale=True)
        store.take_dup_dirty()                          # (all of them: a full pass)
        _dup_full_now = False
        try:
            _dup_full_last = time.monotonic()
            updated = await _run_duplicate_detection_async()
        except BaseException:
            store._dup_dirty_overflow = True            # put the work back
            _ensure_dup_runner()
            raise
        _clear_dup_pending(store)
        return updated or 0


def _clear_dup_pending(store) -> None:
    if not store._dup_dirty and not store._dup_dirty_overflow:
        if store.get_config(_DUP_PENDING_KEY):
            store.set_config(_DUP_PENDING_KEY, False)
        if store.get_config(_DUP_PENDING_DELTA_KEY):
            store.set_config(_DUP_PENDING_DELTA_KEY, None)


def _on_dup_dirty() -> None:
    """Store callback: duplicate-relevant changes are pending.  Persist that,
    so a shutdown before the re-group still gets one (a full pass) after the
    next start."""
    store = get_store()
    if not store.get_config(_DUP_PENDING_KEY):
        store.set_config(_DUP_PENDING_KEY, True)
    _ensure_dup_runner()


_twin_task: "asyncio.Task | None" = None


def _on_twin_dirty() -> None:
    """Store callback: a write may have changed the online-collection twins
    (``TrackStore._twin_touch``) — a checksum or a Modland place found after
    the scan, which no duplicate re-grouping may follow.  Recompute them once
    things are quiet (a scan's end or the runner's re-grouping does it first
    when one follows: then nothing is left to do)."""
    global _twin_task
    t = _twin_task
    if t is not None and not t.done() and not t.cancelling():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return                                  # not on the loop (replay, a thread)
    _twin_task = loop.create_task(_twin_refresh_when_quiet(), name="twin-refresh")
    # (however it ends — fresh, failed, cancelled even before it started — a
    # later write that may change the twins asks again)
    store = get_store()
    _twin_task.add_done_callback(lambda _t: setattr(store, "_twin_told", False))


@_library_wide
async def _twin_refresh_when_quiet() -> None:
    from soniqboom.core import source_twins
    store = get_store()
    while True:                                 # (writes during a pass: once more)
        await asyncio.sleep(_DUP_REGROUP_SETTLE_S)
        while (_scan_task is not None and not _scan_task.done()) or store._batch_mode:
            await asyncio.sleep(2)
        before = source_twins._last
        try:
            await source_twins.refresh_async(store, regroup=True, if_stale=True)
        except asyncio.CancelledError:
            raise
        except Exception:                       # noqa: BLE001
            log.exception("Collection twins: refresh failed")
            return
        if not source_twins._stale(store):
            return
        if source_twins._last is before:
            return                              # (its compute failed — logged: no retry loop)


def _regroup_after_stop() -> None:
    """A stopped local scan's changes: the background runner re-groups them
    as soon as the scan has ended, a full pass (a big delta) too — one pass
    past the background rate limit (``_DUP_FULL_MIN_INTERVAL_S``, there for
    the repeated big deltas of share polls), as the scan's own end-of-scan
    pass would have run at once."""
    global _dup_full_now
    _dup_full_now = True
    _ensure_dup_runner()


def _ensure_dup_runner() -> None:
    global _dup_runner_task
    if _dup_runner_alive():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return                                  # not on the loop (replay, a thread)
    _dup_runner_task = loop.create_task(_dup_regroup_runner(), name="dup-regroup")


@_library_wide
async def _dup_regroup_runner() -> None:
    """Background re-grouping for changes made outside a local scan (tag
    edits, duration backfills, enrichment, remote scans).  A running local
    scan re-groups at its own end; a remote scan's batch must close first."""
    global _dup_full_now
    store = get_store()
    while True:
        await asyncio.sleep(_DUP_REGROUP_SETTLE_S)
        while (_scan_task is not None and not _scan_task.done()) or store._batch_mode:
            await asyncio.sleep(2)
        if not store._dup_dirty and not store._dup_dirty_overflow:
            _dup_full_now = False               # (nothing left for the pass it allowed)
            return
        try:
            await _regroup_duplicates_now(background=True)
        except asyncio.CancelledError:
            raise
        except Exception:                               # noqa: BLE001
            log.exception("Background duplicate re-grouping failed")


def install_dup_regroup() -> None:
    """Called right after the library is loaded (the journal replay goes
    through ``bulk_load`` and records nothing): from here on every
    duplicate-relevant write schedules the runner.  Changes a previous run
    recorded but never re-grouped (shutdown inside the settle / rate-limit
    window, an interrupted first scan) are healed by one full pass."""
    store = get_store()
    store._on_dup_dirty = _on_dup_dirty
    store._on_twin_dirty = _on_twin_dirty
    try:
        from soniqboom.core import source_twins
        source_twins.install(asyncio.get_running_loop())
    except RuntimeError:
        pass                                    # not on the loop (tests, a thread)
    if store.get_config(_DUP_PENDING_KEY):
        saved = store.get_config(_DUP_PENDING_DELTA_KEY)
        if saved:
            # consumed now: a crash later in THIS run must not re-use it
            store.set_config(_DUP_PENDING_DELTA_KEY, None)
        if isinstance(saved, dict) and saved:
            log.info("Duplicate groups: re-grouping %d change(s) left by the previous run",
                     len(saved))
            for tid, old in saved.items():
                store._dup_dirty.setdefault(tid, old if isinstance(old, dict) else None)
        else:
            log.info("Duplicate groups: changes from the previous run were not re-grouped — "
                     "scheduling a full pass")
            store._dup_dirty_overflow = True
    if store.get_config(_DUP_GROUPING_REV_KEY) != _DUP_GROUPING_REV:
        _regroup_old_grouping(store)
        store.set_config(_DUP_GROUPING_REV_KEY, _DUP_GROUPING_REV)
    if store._dup_dirty or store._dup_dirty_overflow:
        _ensure_dup_runner()


def _regroup_old_grouping(store) -> None:
    """Grouping revision 1 (``_DUP_GROUPING_REV``): every group an online
    collection's tune is in is re-grouped — the tune (alone, or with the
    library file it is) and the group's library files (their primary)."""
    from soniqboom.core.catalogue import is_catalogue_path
    n = 0
    for tids in list(store._tag_dup_group.values()):
        members = [(tid, store._tracks.get(tid)) for tid in tids]
        if not any(t is not None and is_catalogue_path(t.get("path")) for _tid, t in members):
            continue
        for tid, t in members:
            if t is not None:
                store._note_dup_dirty(tid, t, twin=True)
                n += 1
    if n:
        log.info("Duplicate groups: re-grouping %d track(s) of groups an older build "
                 "formed with online-collection tunes", n)


def _dup_runner_alive() -> bool:
    t = _dup_runner_task
    return t is not None and not t.done() and not t.cancelling()


_DUP_PENDING_DELTA_KEY = "dup_regroup_pending_delta"


def finalize_dup_pending() -> None:
    """Last shutdown step before the journal is flushed: if a duplicate-relevant
    write landed after ``cancel_background_tasks`` saved the pending set, the
    saved set is incomplete — drop it so the next start runs a full pass."""
    try:
        store = get_store()
        saved = store.get_config(_DUP_PENDING_DELTA_KEY)
        busy = ((_dup_lock_pair is not None and _dup_lock_pair[1].locked())
                or (_scan_task is not None and not _scan_task.done()))
        if saved and (busy or store._dup_dirty_overflow
                      or not set(store._dup_dirty) <= set(saved)):
            store.set_config(_DUP_PENDING_DELTA_KEY, None)
    except Exception:                                   # noqa: BLE001
        log.debug("finalizing the pending duplicate re-group failed", exc_info=True)


def cancel_background_tasks() -> None:
    """Shutdown: stop the duplicate re-group runner and keep what it had not
    re-grouped yet — the ids + their previous values (a small set), so the
    next start re-groups just those; after a crash only the flag survives and
    the next start runs one full pass."""
    if _dup_runner_task is not None and not _dup_runner_task.done():
        _dup_runner_task.cancel()
    try:
        store = get_store()
        busy = _dup_lock_pair is not None and _dup_lock_pair[1].locked()
        if store._dup_dirty and not store._dup_dirty_overflow and not busy:
            # (a re-group in flight has taken part of the work: then only the
            # flag survives and the next start runs one full pass)
            store.set_config(_DUP_PENDING_DELTA_KEY, dict(store._dup_dirty))
    except Exception:                                   # noqa: BLE001
        log.debug("saving the pending duplicate re-group failed", exc_info=True)


async def stop_background_writers(extra=(), timeout: float = 3.0) -> int:
    """Shutdown, before the journal's final flush: cancel this run's scans
    (the local scan queue — queued scans dropped — the startup reconcile and
    a folder click's drill-down refresh) and the post-scan passes that write
    the store (the scene
    enrichment runner, the duplicate re-group, the folder-album, game-title
    and art passes, a repair / header-game backfill) plus ``extra`` tasks
    (the caller's: remote scans, an HVSC apply), the one-shot remote freshness
    checks and the default-tune probes, and wait up to ``timeout``
    seconds for them to end.  Their last writes then reach the AOF in its
    final flush — left running, they wrote after it (into the buffer only
    the process's exit flushed: after the next instance had loaded the AOF,
    or in the bundled app after a later run's records).  What a cancelled
    scan had not committed is found again by the next one; a cancelled pass
    runs again (its cursor moves only after its own writes).  Returns how
    many tasks were stopped."""
    global _scene_autoapply_pending
    _scan_queue.clear()
    _scene_autoapply_pending = False
    _enrichment_announce.clear()
    tasks: set = set(extra)
    tasks.add(_scan_task)
    tasks.add(_dup_runner_task)
    tasks.add(_twin_task)
    tasks.update(_scene_autoapply_tasks)
    try:
        from soniqboom.core import art_backfill, folder_album, game_titles, genre_derive, repair
        tasks.update(folder_album._tasks)
        tasks.update(game_titles._bg_tasks)
        tasks.update(genre_derive._bg_tasks)
        get_store().set_enrich_listener(None)      # no pass after the writers stop
        if genre_derive._poke_handle is not None:
            genre_derive._poke_handle.cancel()
            genre_derive._poke_handle = None
        tasks.update(art_backfill._tasks)
        tasks.add(repair._task)
    except Exception:                                   # noqa: BLE001
        log.debug("listing the enrichment passes failed", exc_info=True)
    try:
        from soniqboom.api import fstree                # a folder click's drill-down refresh
        tasks.update(fstree._DRILL_TASKS)
    except Exception:                                   # noqa: BLE001
        log.debug("listing the drill-down refreshes failed", exc_info=True)
    try:
        from soniqboom.core import remote_freshness     # one-shot share checks
        tasks.update(remote_freshness._oneshot_tasks)
    except Exception:                                   # noqa: BLE001
        log.debug("listing the one-shot freshness checks failed", exc_info=True)
    try:
        from soniqboom.api import stream                # default-tune probes (their
        tasks.update(stream._DEFAULT_PROBES.values())   # progress stays in memory)
    except Exception:                                   # noqa: BLE001
        log.debug("listing the default-tune probes failed", exc_info=True)
    me = asyncio.current_task()
    loop = asyncio.get_running_loop()
    live = [t for t in tasks                            # (this run's loop only)
            if isinstance(t, asyncio.Future) and not t.done() and t is not me
            and t.get_loop() is loop]
    for t in live:
        t.cancel()
    if live:
        _done, pending = await asyncio.wait(live, timeout=timeout)
        if pending:
            log.warning("Shutdown: %d scan / enrichment task(s) still ending: %s", len(pending),
                        ", ".join(sorted(t.get_name() for t in pending
                                         if isinstance(t, asyncio.Task))))
        log.info("Shutdown: stopped %d scan / enrichment task(s)", len(live))
    return len(live)


def _spawn_scene_autoapply() -> None:
    """Mark the library dirty for scene enrichment — the Modland join (once an
    index is downloaded), the UADE song database and the Demozoo composer
    groups + canonical release years (each unless the user switched its
    auto-apply off) — and ensure the
    coalescing runner is going, so the manual Admin Apply steps are no longer
    required after a scan.  The runner finishes with the folder-album pass;
    without any index this schedules just that pass.

    Idempotent (a re-apply updates only what changed) and provenance survives
    rescans, so it never fights a user's manual edit."""
    try:
        wanted = _scene_enrichment_wanted()
    except Exception:                               # noqa: BLE001
        log.debug("scene enrichment check failed", exc_info=True)
        wanted = False
    if not wanted and not _remote_backfill_pending:
        _schedule_folder_album_pass()
        return
    global _scene_autoapply_pending
    _scene_autoapply_pending = True
    _ensure_scene_autoapply_runner()


def schedule_startup_reconcile() -> None:
    """One incremental rescan of the local roots after startup (unless
    switched off), so changes made while the server was stopped are indexed.
    Skipped when a full scan is already running or queued."""
    from soniqboom.config import settings
    if not getattr(settings, "startup_reconcile_scan", True):
        log.info("Startup reconcile: switched off in Settings — skipped")
        return

    async def _go() -> None:
        try:
            dirs = [d["path"] for d in get_store().list_scan_dirs()
                    if not is_remote_path(str(d.get("path", "")))]
            # (is_dir off the loop: a hung mount must not freeze it)
            live = await asyncio.to_thread(lambda: [d for d in dirs if Path(d).is_dir()])
            if live:
                log.info("Startup reconcile: incremental rescan of %d local folder(s)", len(live))
                await start_scan(live, light=True)
        except Exception:                               # noqa: BLE001
            log.exception("Startup reconcile scan failed")
    try:
        t = asyncio.get_running_loop().create_task(_go(), name="startup-reconcile")
        _scene_autoapply_tasks.add(t)
        t.add_done_callback(_scene_autoapply_tasks.discard)
    except RuntimeError:
        pass


def schedule_startup_enrichment() -> None:
    """Called once the library has loaded: an upgrade whose Modland apply
    learned something new (``scene_metadata.MODLAND_APPLY_VERSION``) or whose
    extractor now reads console-rip game names (the one-time header-game
    backfill) heals without a manual step or a rescan; an album revert that a
    restart interrupted (``folder_album.resume_pending_revert``) is resumed.
    Never blocks startup — it only schedules background work."""
    try:
        from soniqboom.core import folder_album
        folder_album.resume_pending_revert()
    except Exception:                               # noqa: BLE001
        log.debug("album revert resume failed", exc_info=True)
    try:
        from soniqboom.core import game_titles      # lists or matching may have changed
        game_titles.schedule()
    except Exception:                               # noqa: BLE001
        log.debug("game-title startup pass failed", exc_info=True)
    try:
        # Multi-value tags stored NUL-joined by older builds are repaired
        # once; then the derived genres follow every write they read and get
        # one full pass now (core/genre_derive.py).
        from soniqboom.core import genre_derive

        async def _genres() -> None:
            from soniqboom.core import repair
            try:
                await repair.repair_multi_values_once()
            except Exception:                       # noqa: BLE001
                log.exception("multi-value tag repair failed")
            try:
                # Network-share bitrates a scan's front window set (FLAC …).
                await repair.repair_window_bitrates_once()
            except Exception:                       # noqa: BLE001
                log.exception("network-share bitrate repair failed")
            genre_derive.install()
            genre_derive.schedule()
        t = asyncio.get_running_loop().create_task(_genres(), name="derived-genres-startup")
        _scene_autoapply_tasks.add(t)
        t.add_done_callback(_scene_autoapply_tasks.discard)
    except Exception:                               # noqa: BLE001
        log.debug("derived-genre startup pass failed", exc_info=True)
    try:
        # Stored SNDH / chiptune / AHX lengths from before those renderers
        # honoured the length a file states (GitHub #38), corrected once.
        from soniqboom.core import repair as _repair

        try:
            # The default render length in use now (and the last run's) means
            # "unknown length" for "Skip short tunes".
            from soniqboom.core import skip_rules as _skip_rules
            _skip_rules.note_default_length()
        except Exception:                           # noqa: BLE001
            log.debug("default-length note failed", exc_info=True)

        async def _render_lengths() -> None:
            try:
                await _repair.rename_formats_once()
            except Exception:                       # noqa: BLE001
                log.exception("format relabelling failed")
            try:
                await _repair.fix_render_lengths_once()
            except Exception:                       # noqa: BLE001
                log.exception("render-length correction failed")
            try:
                # SoundMon 1.0 renders of an older soundmonrender, dropped once.
                await _repair.drop_soundmon1_renders_once()
            except Exception:                       # noqa: BLE001
                log.exception("dropping old SoundMon 1.0 renders failed")
            try:
                # Per-tune lengths of multi-tune SNDH / chiptune files and PSF
                # fades still missing ("Skip short tunes"): every start, for
                # the files still missing them.
                await _repair.fill_tune_lengths()
            except Exception:                       # noqa: BLE001
                log.exception("tune-length backfill failed")
        t = asyncio.get_running_loop().create_task(_render_lengths(),
                                                   name="render-lengths-startup")
        _scene_autoapply_tasks.add(t)
        t.add_done_callback(_scene_autoapply_tasks.discard)
    except Exception:                               # noqa: BLE001
        log.debug("render-length startup pass failed", exc_info=True)
    try:
        # Lengths of network-share MP3 / Ogg files stored from the scan's
        # front window by earlier versions, corrected once per share
        # (``core/partial_length.py``; a share not connected yet is checked
        # after its next scan).
        from soniqboom.core import partial_length
        partial_length.schedule_backfill()
    except Exception:                               # noqa: BLE001
        log.debug("length backfill startup pass failed", exc_info=True)
    try:
        from soniqboom.core import scene_metadata, repair
        from soniqboom.core.store import get_store
        need_modland = scene_metadata.has_index() and not scene_metadata.apply_version_current()
        need_backfill = not get_store().get_config(repair.ALBUM_BACKFILL_CONFIG_KEY)
    except Exception:                               # noqa: BLE001
        log.debug("startup enrichment check failed", exc_info=True)
        return
    if need_modland or need_backfill:
        global _scene_autoapply_pending
        _scene_autoapply_pending = True
        _ensure_scene_autoapply_runner()


def announce_after_enrichment(root: str) -> None:
    """Rows of the catalogue root ``root`` were written outside a scan (the
    unplayed tunes' index fill, ``modland_catalog.refill_unplayed``): tell
    every open page (``catalogue_changed`` — its open view, the folder tree
    and the counts re-read in place) once the enrichment runner has taken
    them in, so a page re-reads one time and shows the joined fields too.
    With a runner going or due (call this after ``_spawn_scene_autoapply``)
    the event follows its applies; without one it is sent now."""
    if not root:
        return
    _enrichment_announce.add(root)
    if _scene_autoapply_running:
        return                                  # the runner sends it (``_announce_enriched``)
    try:
        t = asyncio.get_running_loop().create_task(_announce_enriched(),
                                                   name="enrichment-announce")
        _scene_autoapply_tasks.add(t)
        t.add_done_callback(_scene_autoapply_tasks.discard)
    except RuntimeError:
        _enrichment_announce.discard(root)      # not on the loop: no page to tell


async def _announce_enriched() -> None:
    """Send the ``catalogue_changed`` events ``announce_after_enrichment``
    collected — one per root, however many fills asked."""
    roots = sorted(_enrichment_announce)
    _enrichment_announce.clear()
    if not roots:
        return
    try:
        from soniqboom.api import library
        for root in roots:
            await library.broadcast_catalogue_changed(root)
    except Exception:                                   # noqa: BLE001
        log.debug("catalogue-changed broadcast after enrichment failed", exc_info=True)


def _ensure_scene_autoapply_runner() -> None:
    global _scene_autoapply_running
    if _scene_autoapply_running:
        return                                  # a runner is already draining `pending`
    _scene_autoapply_running = True

    async def _run() -> None:
        from soniqboom.core import demozoo, repair, scene_metadata, songdb
        global _scene_autoapply_pending, _scene_autoapply_running
        lock_retries = 0
        try:
            while True:
                while _scene_autoapply_pending:
                    _scene_autoapply_pending = False
                    # Never join a half-written library: wait out a running scan
                    # (its own drain re-triggers this runner anyway).
                    while is_scanning():
                        await asyncio.sleep(_SCENE_AUTOAPPLY_SETTLE_S or 0.05)
                    retry = False
                    if scene_metadata.has_index():
                        try:
                            res = await scene_metadata.apply_to_library(auto=True)
                            if res.get("error") == "apply already running":
                                retry = True
                            elif not res.get("skipped"):
                                la = res.get("last_apply") or {}
                                if la.get("updated"):
                                    log.info("Post-scan Modland apply: %d track(s) "
                                             "updated (%d album changes)",
                                             la["updated"], la.get("albums", 0))
                        except Exception:           # noqa: BLE001 — best-effort
                            log.debug("Post-scan Modland apply failed", exc_info=True)
                    if songdb.has_index() and songdb.auto_apply_enabled():
                        try:
                            res = await songdb.apply_to_library()
                            if res.get("error") == "apply already running":
                                retry = True
                            elif not res.get("skipped"):
                                la = res.get("last_apply") or {}
                                if la.get("updated"):
                                    log.info("Post-scan song-database apply: %d track(s) "
                                             "updated", la["updated"])
                        except Exception:           # noqa: BLE001 — best-effort
                            log.debug("Post-scan song-database apply failed", exc_info=True)
                    # Toggled OFF (e.g. a Reset) — must NOT re-enrich a just-reset
                    # library, not even mid-coalesce.
                    if demozoo.has_index() and demozoo.auto_apply_enabled():
                        try:
                            res = await demozoo.apply_to_library()
                            if res.get("error") == "apply already running":
                                retry = True
                            else:
                                updated = res.get("updated") or 0
                                if updated:
                                    log.info("Post-scan Demozoo auto-apply: %d track(s) "
                                             "enriched", updated)
                        except Exception:           # noqa: BLE001 — best-effort
                            log.debug("Post-scan Demozoo auto-apply failed", exc_info=True)
                    if retry:
                        # A manual Admin apply holds the lock — retry our delta
                        # once it clears (bounded, so a WEDGED manual apply can't
                        # spin this forever; a later scan re-triggers regardless).
                        lock_retries += 1
                        if lock_retries <= 5:
                            _scene_autoapply_pending = True
                    else:
                        lock_retries = 0
                    if _enrichment_announce and not _scene_autoapply_pending:
                        # (with another pass due — a fill that asked while this
                        # one ran, a busy apply lock — the event follows that one)
                        await _announce_enriched()
                    try:
                        if await repair.run_album_backfill_once():
                            # Let it finish (and settle) first, briefly: the
                            # shares' own backfills below would find the task busy
                            # and wait for their next scan.  Bounded — a read
                            # stuck on a hung mount must not hold every later
                            # pass (enrichment, folder pass, the shares).
                            await repair.wait_idle(_BACKFILL_WAIT_S)
                    except Exception:               # noqa: BLE001 — best-effort
                        log.debug("Header-game album backfill failed to start", exc_info=True)
                    await _run_remote_album_backfills()
                    _schedule_folder_album_pass()
                    if _scene_autoapply_pending:
                        # Coalesce a burst of drains (folder-watch) into fewer applies.
                        await asyncio.sleep(_SCENE_AUTOAPPLY_SETTLE_S)
                if not _enrichment_announce:
                    break
                # (asked for during the last pass's tail, after its applies;
                # a pass requested while the event goes out runs next —
                # nothing awaits between the last check and the flag below)
                await _announce_enriched()
        finally:
            _scene_autoapply_running = False

    try:
        t = asyncio.create_task(_run(), name="scene-autoapply")
        _scene_autoapply_tasks.add(t)
        t.add_done_callback(_scene_autoapply_tasks.discard)
    except RuntimeError:
        _scene_autoapply_running = False        # no running loop (shouldn't happen here)


def _queue_remote_album_backfill(scan_root: str, plan: dict) -> bool:
    """After a completed scan of remote root ``scan_root`` (its ``plan``):
    queue its one-time header-game backfill (``repair.run_remote_album_backfill``)
    for the enrichment runner, unless it already ran — one config read then.
    A full walk that extracted every file (a first scan) needs none: the
    current extractor just read them all.  Returns True when queued."""
    import hashlib
    try:
        from soniqboom.core import repair
        root_hash = hashlib.sha256(scan_root.encode()).hexdigest()[:16]
        if repair.remote_album_backfill_done(root_hash):
            return False
        if (plan.get("full_walk_ok") and not plan.get("skip")
                and not plan.get("mtime_refresh")):
            repair.mark_remote_album_backfill_done(root_hash)
            return False
    except Exception:                                   # noqa: BLE001
        log.debug("remote album backfill check failed", exc_info=True)
        return False
    _remote_backfill_pending.add(root_hash)
    return True


async def _run_remote_album_backfills() -> None:
    """The runner's step for the queued remote roots (after the local
    backfill, so the two never compete for the one repair task).  A root that
    has to wait — another repair is running, or the root went offline — stays
    queued for the next runner pass (a later scan of it queues it again)."""
    from soniqboom.core import repair
    for root_hash in sorted(_remote_backfill_pending):
        try:
            res = await repair.run_remote_album_backfill(root_hash)
        except Exception:                               # noqa: BLE001 — best-effort
            log.debug("Remote header-game album backfill failed to start", exc_info=True)
            res = True                                  # a later scan re-queues it
        if res is None:
            break                                       # the repair task is busy
        _remote_backfill_pending.discard(root_hash)


def _schedule_folder_album_pass() -> None:
    """Post-scan hook for the opt-in "album from folder name" pass
    (``core/folder_album.py``) — a no-op while the setting is off; otherwise a
    coalescing background runner that skips work when the library didn't
    change.  Never lets a failure escape into the scan path."""
    try:
        from soniqboom.core import folder_album
        folder_album.schedule_after_scan()
    except Exception:                                   # noqa: BLE001
        log.debug("folder-album post-scan hook failed", exc_info=True)
    try:
        from soniqboom.core import game_titles       # game from the archive name
        game_titles.schedule()
    except Exception:                                   # noqa: BLE001
        log.debug("game-title post-scan hook failed", exc_info=True)
    try:
        from soniqboom.core import genre_derive      # derived genres (after the scan)
        genre_derive.schedule()
    except Exception:                                   # noqa: BLE001
        log.debug("derived-genre post-scan hook failed", exc_info=True)


async def _drain_scan_queue() -> None:
    """Run scans sequentially until the queue is empty."""
    global _scan_task, _current_scan_dirs, _current_scan_scoped, _current_scan_light
    global _prog_batch_entered
    any_changed = False
    while _scan_queue:
        dirs_set, cb, scope, light = _scan_queue.pop(0)
        _current_scan_dirs = dirs_set
        _current_scan_scoped = scope is not None
        _current_scan_light = bool(light) and scope is None
        log.info("Scan queue: starting %s scan of %d dir(s), %d remaining in queue",
                 "scoped" if scope else "full", len(dirs_set), len(_scan_queue))
        try:
            any_changed = bool(await _run_scan(list(dirs_set), cb, scope=scope,
                                               light=_current_scan_light)) or any_changed
        except Exception:
            # (``_run_scan`` has logged it, and counted it down if it had
            #  counted itself running, so the UI doesn't show "scanning"
            #  forever.)
            # The progressive first-scan path enters batch mode with no
            # try/finally over its Phase-1 span, so a mid-Phase-1 raise leaks
            # exactly ONE batch level (``_prog_batch_entered``), which would
            # wedge every future sorted-index rebuild at the depth>0
            # early-return.  Unwind precisely that one level — decrement (never
            # zero), so a CONCURRENT remote freshness scan's own batch level is
            # left intact.  Heal the index only once depth actually reaches 0
            # (i.e. no remote scan still holds it).
            try:
                store = get_store()
                if _prog_batch_entered and store._batch_depth > 0:
                    store._batch_depth -= 1
                    _prog_batch_entered = False
                    if store._batch_depth == 0:
                        store._batch_mode = False
                        store._rebuild_sorted_indexes()
                        store._sorted_dirty = False
            except Exception:
                log.exception("Failed to heal batch state after scan crash")
        _current_scan_dirs = frozenset()
        _current_scan_scoped = False
        _current_scan_light = False
    # Local scan queue drained — fold the results into the scene enrichment
    # (Modland, Demozoo, the header-game backfill) and then the folder-album
    # pass, in that order, in the background.  (Remote scans trigger the same
    # runner from ``start_remote_scan``; the runner waits out any scan still
    # running, local or remote.)  Skipped when no scan changed anything.
    if any_changed:
        _spawn_scene_autoapply()
    _scan_task = None


def forget_root(path: str) -> None:
    """A scan root was removed: drop it from every queued scan, so a scan
    queued before the removal doesn't re-register and re-index it — and
    what its scans gave up (``_GiveUps``).  Nested roots: what was queued for
    it in the folder of a root still owning it (a root above it, or one
    inside it) goes to that root — its changed paths, or for a full scan its
    whole folder — since its watch's changes were routed to it alone.  No
    realpath (a stalled mount would block the caller): ``path`` is the
    folder list's resolved spelling."""
    norm = os.path.normpath(os.path.abspath(path))
    try:
        store = get_store()
        for p in {path, norm}:
            if _GIVEUP_KEY + path_hash(p) in store._config:
                store.delete_config(_GIVEUP_KEY + path_hash(p))
        own = _owning_roots(store) - {path, norm}
    except Exception:                                       # noqa: BLE001
        log.debug("could not drop the give-up records of %s", path, exc_info=True)
        own = frozenset()
    moved: dict[str, set[str]] = {}
    for i in range(len(_scan_queue) - 1, -1, -1):
        dirs, cb, scope, light = _scan_queue[i]
        if norm not in dirs:
            continue
        for q in ([norm] if scope is None else scope.get(norm, ())):
            o = _innermost_root(q, own) if own else None
            if o is not None:
                moved.setdefault(o, set()).add(q)
        rest = frozenset(dirs - {norm})
        if not rest:
            del _scan_queue[i]
        else:
            _scan_queue[i] = (rest, cb, None if scope is None
                              else {r: v for r, v in scope.items() if r != norm}, light)
    for o, qs in moved.items():
        # (a scoped scan of the owner over those paths: its tracks there were
        #  handed over by the removal, so only what changed is read)
        _scan_queue.append((frozenset({o}), None, {o: frozenset(qs)}, False))
        log.info("Scan: %d queued path(s) of removed %s go to %s", len(qs), norm, o)


def full_scan_active() -> bool:
    """A full (not watcher-scoped) scan is running or queued, local or remote —
    whether a manual "scan now" request would be redundant."""
    return ((bool(_current_scan_dirs) and not _current_scan_scoped and not _current_scan_light)
            or bool(_current_remote_dirs)
            or any(q_scope is None and not q_light for _d, _cb, q_scope, q_light in _scan_queue))


async def _resolve_all(paths) -> "dict":
    """``{path: str(Path(path).resolve())}`` (the path itself when that
    fails) — computed in a worker thread: a ``realpath`` stats every
    component, and on a network drive each is a round trip."""
    def _work():
        out = {}
        for p in paths:
            try:
                out[p] = str(Path(p).resolve())
            except (OSError, RuntimeError):
                out[p] = str(p)
        return out
    return await asyncio.to_thread(_work)


def is_scanning(path: str | None = None) -> bool:
    """Check if a path (or any path) is currently being scanned or queued."""
    if path is None:
        return bool(_current_scan_dirs) or bool(_current_remote_dirs) or bool(_scan_queue)
    # Remote paths (ftp://, smb://, WebDAV http(s)://) aren't resolved via Path()
    if is_remote_path(path):
        return path in _current_remote_dirs
    norm = str(Path(path).resolve())
    if norm in _current_scan_dirs:
        return True
    return any(norm in q_dirs for q_dirs, *_ in _scan_queue)


async def start_scan(
    directories: list[str],
    on_progress: Callable[[ScanProgress], Awaitable[None]] | None = None,
    *,
    scope: "dict[str, Iterable[str]] | None" = None,
    rescan_if_running: bool = False,
    light: bool = False,
) -> asyncio.Task:
    """Queue a scan.  If one is already running the request is queued and will
    run automatically once the current scan finishes — duplicates are skipped.

    ``scope`` (root → changed file/folder paths) queues a SCOPED scan of just
    those paths (the folder watcher).  A queued full scan of the same roots
    absorbs it; queued scoped scans of the same roots are merged into one.  A
    scan already RUNNING never absorbs it — it may have walked past the change.
    ``rescan_if_running`` gives a full request the same rule (the watcher's
    full fallback): it queues behind a running full scan of the same roots
    instead of being dropped as a duplicate.  ``light`` marks an automatic
    full scan: archives unchanged since their members were indexed are listed
    from the store instead of re-read (a manual request clears it)."""
    global _scan_task
    from soniqboom.core import catalogue as _catalogue
    # A catalogue root (core/catalogue.py) is never scanned: its index is.
    directories = [d for d in directories if not _catalogue.is_catalogue_root(d)]
    if not directories and not scope:
        return _scan_task
    _res = await _resolve_all([*directories, *(scope or ())])
    norm_dirs = frozenset(_res[d] for d in directories)
    # Nested roots: a file belongs to the innermost registered root holding it
    # (each root's walk skips the roots inside it; a root being removed owns
    # none), so a full scan of a root also scans the roots inside it, and a
    # changed path goes to its owner's scoped scan — not to an outer root's as
    # well, nor to a root being removed.  (The roots as registered — resolved
    # when added: no realpath of every root.)
    _nested = len(_local_root_keys(get_store())) > 1
    _owning = _owning_roots(get_store()) if _nested else frozenset()
    if _nested and not scope:
        # (a root being removed inside an owning root owns nothing: its folder
        #  goes to that root's scoped scan — its tracks there were handed
        #  over, so only what changed is read)
        _locals0 = set(_local_root_keys(get_store()))
        _theirs = {d: _innermost_root(d, _owning) for d in norm_dirs
                   if d in _locals0 and d not in _owning}
        _theirs = {d: o for d, o in _theirs.items() if o is not None}
        if _theirs:
            _sc: dict[str, list[str]] = {}
            for d, o in _theirs.items():
                _sc.setdefault(o, []).append(d)
            await start_scan([], scope=_sc)
        norm_dirs = frozenset(d for d in norm_dirs if d not in _theirs)
        norm_dirs = norm_dirs | {q for q in _owning
                                 if any(_strictly_below(q, d) for d in norm_dirs)}
        if not norm_dirs:
            return _scan_task

    if scope:
        # Changed paths are normalized LEXICALLY (never ``resolve()``d): a
        # symlinked file inside the root is indexed under its in-library path,
        # and resolving it would scan its target — possibly outside the root.
        nscope = {}
        full_roots: list[str] = []
        for r, paths in scope.items():
            nr = _res[r]
            pre = nr.rstrip(os.sep) + os.sep
            keep = frozenset(q for q in (os.path.normpath(os.path.abspath(x)) for x in paths)
                             if q == nr or q.startswith(pre))
            if _nested and nr.startswith("/") and not is_remote_path(nr):
                # (each path to the innermost owning root holding it — this
                #  one or one inside it; for a root being removed, the root
                #  owning its folder now.  That root's own folder changed →
                #  its full scan)
                cands = ([nr, *(o for o in _owning if _strictly_below(o, nr))]
                         if nr in _owning else list(_owning))
                inside = sorted(o for o in cands if o != nr)
                mine = set()
                for q in keep:
                    owner = _innermost_root(q, cands)
                    if owner == nr or owner is None:
                        mine.add(q)
                    elif q == owner:
                        full_roots.append(owner)
                    else:
                        nscope[owner] = nscope.get(owner, frozenset()) | {q}
                    # (a change at a folder holding roots of their own: their
                    #  folders are their walks' — each gets a full, light scan)
                    full_roots.extend(_sorted_roots_inside(q, inside))
                keep = frozenset(mine)
            if nr in keep:
                full_roots.append(nr)           # the root itself changed → full scan
            elif keep:
                nscope[nr] = nscope.get(nr, frozenset()) | keep
        if full_roots:
            await start_scan(full_roots, on_progress, rescan_if_running=True, light=True)
        if not nscope:
            return _scan_task
        norm_dirs = frozenset(nscope)
        for i, (q_dirs, q_cb, q_scope, q_light) in enumerate(_scan_queue):
            if q_scope is None and norm_dirs.issubset(q_dirs):
                log.info("Scoped scan absorbed by a queued full scan: %s", sorted(norm_dirs))
                if _scan_task and not _scan_task.done():
                    return _scan_task
                break
            if q_scope is not None and q_dirs == norm_dirs and q_cb is on_progress:
                merged = {r: q_scope.get(r, frozenset()) | nscope.get(r, frozenset())
                          for r in norm_dirs}
                if any(len(v) > _SCOPED_MERGE_MAX for v in merged.values()):
                    # Too many changed paths piled up behind a running scan:
                    # one full incremental rescan is cheaper than the scope.
                    _scan_queue[i] = (q_dirs, q_cb, None, True)
                    log.info("Queued scoped scan grew past %d paths — full rescan of %s",
                             _SCOPED_MERGE_MAX, sorted(norm_dirs))
                else:
                    _scan_queue[i] = (q_dirs, q_cb, merged, False)
                log.info("Scoped scan merged into a queued one: %s", sorted(norm_dirs))
                if _scan_task and not _scan_task.done():
                    return _scan_task
                break
        else:
            _scan_queue.append((norm_dirs, on_progress, nscope, False))
        if _scan_task and not _scan_task.done():
            return _scan_task
        _scan_task = asyncio.create_task(_drain_scan_queue())
        return _scan_task

    # Skip if these dirs are already being FULLY scanned right now (a running
    # scoped scan covers only a few paths — a full request still queues; a
    # manual request never counts a running AUTOMATIC one as done)
    if (norm_dirs and norm_dirs.issubset(_current_scan_dirs) and not _current_scan_scoped
            and not rescan_if_running and not (_current_scan_light and not light)):
        log.info("Scan skipped — dirs already being scanned: %s", norm_dirs)
        if _scan_task and not _scan_task.done():
            return _scan_task
        # Shouldn't happen, but fall through to create task if needed

    # Skip if these dirs are already queued
    for i, (queued_dirs, q_cb, q_scope, q_light) in enumerate(_scan_queue):
        if q_scope is None and norm_dirs.issubset(queued_dirs):
            if q_light and not light:
                _scan_queue[i] = (queued_dirs, q_cb, None, False)   # manual wins
            log.info("Scan skipped — dirs already queued: %s", norm_dirs)
            if _scan_task and not _scan_task.done():
                return _scan_task
            break

    _scan_queue.append((norm_dirs, on_progress, None, light))

    if _scan_task and not _scan_task.done():
        log.info("Scan already running — queued %d dir(s) (queue depth: %d)",
                 len(norm_dirs), len(_scan_queue))
        return _scan_task
    _scan_task = asyncio.create_task(_drain_scan_queue())
    return _scan_task


# ── Remote scan (SMB / FTP) ─────────────────────────────────────────────────

# Archive-enumeration sidecar.  Every walk used to download EVERY remote
# archive in full just to list its members — 22 GB per rescan observed on
# one share — even though the skip logic then discarded almost all of the
# work.  Unchanged archives are now handled without a single byte:
#   * archives with indexed members → member entries are SYNTHESIZED from
#     the store (see _remote_scan_body's known_archives);
#   * archives with NO indexed members ("barren": zips of text files,
#     archives whose members all failed extraction) have nothing in the
#     store to synthesize from, so this sidecar remembers them keyed on
#     (scan_root, archive, mtime, size).
# The per-scan_root "schema" stamp guards the whole mechanism: member
# lists derived from the store are only valid while the supported-format
# map that produced them is unchanged.  A version upgrade that registers
# new formats changes the fingerprint, which disables the skip for ONE
# full walk per share (deep enumeration surfaces the newly-supported
# members), after which the stamp is refreshed.
_enum_sidecar_lock = threading.Lock()


class _PermanentMemberError(Exception):
    """A member failed to read out of a LOCALLY-present archive (bad CRC,
    unsupported compression method, name-vs-header mismatch).  Distinct
    from network fetch errors so the barren bookkeeping can tell "this
    archive's contents are genuinely unreadable" (eligible for the barren
    sidecar) apart from "the FTP hiccuped" (must never be blacklisted)."""


def _enum_sidecar_path() -> Path:
    from soniqboom.config import get_data_dir
    d = get_data_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / "archive_enum.json"


def _member_schema_fingerprint() -> str:
    import hashlib as _h
    from soniqboom.core.archive import _AMIGA_PREFIX_EXT
    from soniqboom.core.metadata import SUPPORTED_EXTENSIONS
    blob = (",".join(sorted(e.lower() for e in SUPPORTED_EXTENSIONS))
            + "|" + ",".join(sorted(_AMIGA_PREFIX_EXT)))
    return _h.sha1(blob.encode()).hexdigest()[:12]


def _load_enum_sidecar() -> dict:
    try:
        d = json.loads(_enum_sidecar_path().read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _stamp_enum_sidecar_utc(d: dict) -> None:
    """Every ftp:// time this build writes into the sidecar is UTC: mark the
    file so the one-time conversion (``core.ftp_mtime_migration``) never
    shifts it — the conversion runs at startup, before any scan writes."""
    from soniqboom.core.ftp_mtime_migration import SIDECAR_MARKER
    d[SIDECAR_MARKER] = 1


def _update_enum_sidecar(
    scan_root: str,
    *,
    enum_report: dict,
    indexed_arcs: set,
    failed_fetch_arcs: set,
    stamp_schema: bool,
    schema_pending: "list | None" = None,
) -> None:
    """Fold one finished scan's enumeration results into the sidecar.

    ``enum_report`` holds every archive DOWNLOADED and enumerated this
    scan (arc_rel → (mtime, size, member_count)).  An arc is barren iff
    none of its members ended up indexed — but never mark one barren when
    its fetches failed (transient FTP outage must not blacklist a real
    archive until its mtime happens to change).

    ``stamp_schema``: a full walk enumerated the share by the current
    format map — except below ``schema_pending`` (folders whose listing
    failed): their archives are enumerated again by the next walk, the rest
    are synthesized from the store.
    """
    with _enum_sidecar_lock:
        d = _load_enum_sidecar()
        barren = d.setdefault("barren", {})
        named = d.setdefault("named", {})
        for arc, (m, s, _n) in enum_report.items():
            key = f"{scan_root}|{arc}"
            if arc in indexed_arcs:
                barren.pop(key, None)
            elif arc not in failed_fetch_arcs:
                barren[key] = [m, s]
            if arc not in failed_fetch_arcs:
                # Listed by the current member naming rules (an archive whose
                # names only its bytes decide is not listed again for that).
                named[key] = [m, s, archive.MEMBER_NAMING_VERSION]
        if stamp_schema:
            d.setdefault("schemas", {})[scan_root] = _member_schema_fingerprint()
            pend = d.setdefault("schema_pending", {})
            if schema_pending:
                pend[scan_root] = sorted(set(schema_pending))
            else:
                pend.pop(scan_root, None)
        _stamp_enum_sidecar_utc(d)
        path = _enum_sidecar_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(path)


def _note_local_named(arcs) -> None:
    """Local archives ``arcs`` were enumerated by the current member naming
    rules (``named`` in the sidecar, keyed ``local|<path>``, with their
    mtime)."""
    if not arcs:
        return
    with _enum_sidecar_lock:
        d = _load_enum_sidecar()
        named = d.setdefault("named", {})
        for arc in arcs:
            try:
                m = os.stat(arc).st_mtime
            except OSError:
                continue
            named[f"local|{arc}"] = [m, archive.MEMBER_NAMING_VERSION]
        _stamp_enum_sidecar_utc(d)
        path = _enum_sidecar_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(path)


def _list_remote_zip_members(root_path: str, zip_fe, source,
                             enum_report: dict | None = None,
                             fetch_failed: "dict | None" = None,
                             precise_dates: bool = False) -> list:
    """Download a remote ``.zip`` (once, via the local remote-cache) and return
    a ``DirEntry`` per audio member.

    Each member carries the OUTER archive's ``size``+``mtime`` so the
    incremental-skip logic re-extracts a zip's members iff the archive itself
    changed.  Member ``path`` is ``<zip_rel>::<member>``; the caller prepends
    the ``ftp://host/share:`` prefix exactly as it does for a loose file.
    Best-effort: a broken/oversized archive logs + yields ``[]`` — and is
    put in ``fetch_failed`` (archive rel → (why, size, mtime): why "fetch"
    when the server refuses that file, "unreadable" when its copy can't be
    opened, "" for a passing failure): its stored members are kept, not
    purged.

    ``precise_dates`` (the share's stored times are precise ones,
    ``_stored_times_precise``): an archive a LIST listing found
    (``DirEntry.coarse``) takes its ``MDTM`` date first, so its members and
    its enumeration record carry the date the next MLSD listing shows.
    """
    from soniqboom.core.filesource import DirEntry
    from soniqboom.core.remote_cache import get_cache

    out: list = []
    if (precise_dates and getattr(zip_fe, "coarse", False)
            and callable(getattr(source, "mdtm", None))
            and not getattr(source, "mdtm_unsupported", False)):
        try:
            _m = float(source.mdtm(zip_fe.path) or 0.0)
        except Exception:                                   # noqa: BLE001 — best effort
            _m = 0.0
        if _m > 0:
            zip_fe = DirEntry(name=zip_fe.name, path=zip_fe.path, is_dir=False,
                              size=zip_fe.size, mtime=_m)
    # Walk-phase feedback: archive enumeration is the most expensive part
    # of a large scan (each un-skipped archive is a full download) and it
    # runs BEFORE total/processed are known — surface the current archive
    # name so /admin/scan/status shows life instead of a frozen counter.
    # Plain attribute write from the walk thread; readers only display it.
    _progress.current_file = (
        f"Reading archive {PurePosixPath(zip_fe.path).name}…"
    )
    from soniqboom.core.filesource import is_permanent_fetch_error
    try:
        # Changed-on-remote guard: drop a stale cached copy before
        # enumerating, or the members of the OLD archive get indexed.
        get_cache().validate_size(root_path, zip_fe.path, zip_fe.size)
        local_archive = get_cache().fetch(root_path, zip_fe.path, source,
                                          lane="scan")
    except Exception as exc:
        # Not read this walk: its members are unknown, not gone — the caller
        # keeps their tracks (``fetch_failed``) instead of deleting them.
        log.warning("Cannot fetch remote archive %s: %s", zip_fe.path, exc)
        if fetch_failed is not None:
            fetch_failed[zip_fe.path] = ("fetch" if is_permanent_fetch_error(exc) else "",
                                         zip_fe.size, zip_fe.mtime)
        return out
    try:
        # ``archive.list_members`` dispatches ZIP vs LHA, handles the Amiga
        # ``MOD.title`` prefix naming, and already filters to playable members.
        members = archive.list_members(local_archive)
    except Exception as exc:
        log.warning("Cannot read remote archive %s: %s", zip_fe.path, exc)
        if fetch_failed is not None:
            fetch_failed[zip_fe.path] = ("unreadable", zip_fe.size, zip_fe.mtime)
        return out
    for member in members:
        out.append(DirEntry(
            name=_basename_of(member),
            path=f"{zip_fe.path}::{member}",
            is_dir=False,
            size=zip_fe.size,
            mtime=zip_fe.mtime,
            coarse=getattr(zip_fe, "coarse", False),
            mtime_res=getattr(zip_fe, "mtime_res", 0.0),
        ))
    if enum_report is not None:
        # Record that this archive was actually downloaded + enumerated —
        # the scan's tail folds this into the enumeration sidecar (barren
        # archives get remembered; see _update_enum_sidecar).
        enum_report[zip_fe.path] = (zip_fe.mtime, zip_fe.size, len(out))
    return out


_REMOTE_GIVEUP_KEY = "remote_giveups:"   # + scan_root hash → {rel: [mtime, size, kind, count, time]}
_REMOTE_GIVEUP_MAX = 50_000            # records kept per share (the most recent)
_TRANSIENT_GIVEUPS = 3      # passing failures in a row of one listed file before it waits…
_TRANSIENT_WAIT_MAX_S = 24 * 3600.0     # …at most this long
_HVSC_PENDING_KEY = "remote_hvsc_pending:"   # + scan_root hash → SID track ids not joined yet


class _RemoteGiveUps:
    """Files of one remote share that could not be stored — a download the
    server refuses for that file (FTP 550, access denied …), an extraction
    error, a file that kills or hangs its worker, a file nothing can be made
    of — remembered with the (mtime, size) the listing showed.  An automatic
    scan (a freshness poll) leaves such a file alone until it changes (then
    it is tried at once) or its wait is over (``_giveup_wait``: an hour,
    × 4 per failure in a row, at most a week); a manual one tries it again.
    A held file is no new track and no work.  A download that failed for a
    passing reason (a timeout, a dropped connection: kind "transient") is
    tried again by the next scans; only after ``_TRANSIENT_GIVEUPS`` such
    failures in a row of the same, listed file while the share otherwise
    works (other downloads did, or the walk listed every folder and only a
    few files failed) does it wait too (at most ``_TRANSIENT_WAIT_MAX_S``).
    Persisted in the store's config (``_REMOTE_GIVEUP_KEY``)."""

    def __init__(self, store, root_hash: str, *, auto: bool) -> None:
        self.key = _REMOTE_GIVEUP_KEY + root_hash
        self.auto = auto
        self.now = time.time()
        self.changed = False
        recs = None
        try:
            recs = store.get_config(self.key)
        except Exception:                                   # noqa: BLE001
            recs = None
        self.records: dict[str, list] = {}
        for p, r in (recs.items() if isinstance(recs, dict) else ()):
            if (isinstance(p, str) and isinstance(r, list) and len(r) == 5
                    and isinstance(r[3], int) and isinstance(r[4], (int, float))):
                self.records[p] = r

    @staticmethod
    def _same(rec: list, size: int, mtime: float, res: float = 0.0) -> bool:
        try:
            if int(rec[1]) != int(size):
                return False
            m = float(rec[0] or 0)
        except (TypeError, ValueError):
            return False
        return (m <= 0 and float(mtime or 0) <= 0) or _listed_time_same(m, float(mtime or 0), res)

    def held(self, rel: str, size: int, mtime: float, res: float = 0.0) -> bool:
        """Leave ``rel`` (listed at ``size`` / ``mtime``) alone this scan?
        ``res``: the precision of a coarse LIST date (``_coarse_res``) — it
        is compared at that precision (``_listed_time_same``)."""
        rec = self.records.get(rel)
        if rec is None:
            return False
        if not self._same(rec, size, mtime, res):
            self.records.pop(rel, None)                     # changed: tried at once
            self.changed = True
            return False
        n = int(rec[3])
        if rec[2] == "transient":
            if n < _TRANSIENT_GIVEUPS:
                return False                    # (a passing failure: tried again)
            n -= _TRANSIENT_GIVEUPS - 1
            return self.auto and self.now < float(rec[4]) + min(_TRANSIENT_WAIT_MAX_S,
                                                                 _giveup_wait(n))
        return self.auto and self.now < float(rec[4]) + _giveup_wait(n)

    def fail(self, rel: str, size: int, mtime: float, kind: str,
             res: float = 0.0) -> None:
        old = self.records.get(rel)
        same = old is not None and self._same(old, size, mtime, res)
        n = min(int(old[3]) + 1, 99) if same else 1
        if same and res > 0:
            mtime = float(old[0] or 0)      # (keeps the precise date it was listed at)
        self.records[rel] = [float(mtime or 0), int(size or 0), kind, n, time.time()]
        self.changed = True

    def settle(self, rel: str) -> None:
        if self.records.pop(rel, None) is not None:
            self.changed = True

    def prune(self, listed) -> None:
        """A complete full walk listed ``listed``: records of files it did not
        list (gone) go."""
        gone = [p for p in self.records if p not in listed]
        for p in gone:
            self.records.pop(p, None)
        self.changed = self.changed or bool(gone)

    def save(self, store) -> None:
        if not self.changed:
            return
        recs = self.records
        if len(recs) > _REMOTE_GIVEUP_MAX:
            recs = dict(sorted(recs.items(), key=lambda kv: kv[1][4],
                               reverse=True)[:_REMOTE_GIVEUP_MAX])
            self.records = recs
        try:
            if recs:
                store.set_config(self.key, dict(recs))
            else:
                store.delete_config(self.key)
        except Exception:                                   # noqa: BLE001
            log.debug("remote give-up records not saved", exc_info=True)
        self.changed = False


def _mtime_matches_tolerant(stored_mtime: float, listed_mtime: float) -> bool:
    """True iff a stored mtime and a freshly-listed mtime denote the SAME
    modification, tolerant of the MLSD(seconds)↔LIST(minutes) precision gap.

    MLSD carries seconds; a Unix LIST fallback carries only minutes (seconds
    truncated to :00).  So when a source flips MLSD↔LIST the same unchanged
    file's stored vs listed mtime can differ by up to 59 s — far past the 2 s
    tolerance — which would re-extract ~the whole share on every latch
    transition.  When EITHER value is minute-aligned (a LIST value, or an MLSD
    file modified exactly on the minute) we compare at MINUTE granularity so
    the transition is a no-op; otherwise full-second precision is kept so a
    genuine sub-minute re-tag is still detected.  Blind spot: a same-minute
    re-tag of a file whose mtime lands on :00 (~1-in-60 × same-minute).
    """
    if stored_mtime <= 0:
        return False
    a, b = stored_mtime, listed_mtime
    if int(stored_mtime) % 60 == 0 or int(listed_mtime) % 60 == 0:
        a -= int(a) % 60
        b -= int(b) % 60
    return abs(a - b) < 2.0


def _coarse_res(fe) -> float:
    """The precision (seconds) of a listed entry's date: 0 for an exact one;
    for a coarse FTP LIST date (``DirEntry.coarse``) its ``mtime_res`` — the
    minute, or the day once the file is older than about six months —
    else read from the value (midnight: a day; on a minute: a minute)."""
    if not getattr(fe, "coarse", False):
        return 0.0
    res = float(getattr(fe, "mtime_res", 0.0) or 0.0)
    if res > 0:
        return res
    m = int(float(getattr(fe, "mtime", 0.0) or 0.0))
    return 86400.0 if m > 0 and m % 86400 == 0 else 60.0


# A LIST printed in the server's local time is off a UTC date (MLSD, MDTM)
# by a whole number of hours, at most this many (``_listed_time_same``).
_ZONE_MAX_H = 14


def _listed_time_same(stored_mtime: float, listed_mtime: float, res: float = 0.0) -> bool:
    """Does a listed date mean the stored time?

    * An exact date (``res`` 0: MLSD, a local or WebDAV file):
      ``_mtime_matches_tolerant``; against a stored LIST day (midnight — a
      file older than about six months when it was listed) any time of that
      day, give or take ``_ZONE_MAX_H`` hours, is the same (a re-tag makes
      the file recent, far from that day).
    * A coarse FTP LIST date (``_coarse_res``) only says the real time lies
      within ``res`` seconds from it (``ls`` cuts the time to the minute, or
      shows only the day): a stored time in that span — the MLSD seconds,
      MDTM, an earlier LIST date of the same file — is the same.  So a
      folder that falls to LIST, after a restart too, is no change, and a
      file whose LIST date turns from minutes to its day as it ages is none
      either.  A same-size re-tag makes the file recent: a new minute,
      outside.  A precise stored time (not on a minute: MLSD, MDTM — UTC)
      is also the same that span a whole number of hours away, up to
      ``_ZONE_MAX_H`` (a LIST in the server's local time, as
      ``folder_art_index._same_time``).  Blind spot: in a folder listed with
      LIST, a same-size re-tag within the minute N whole hours (≤ 14) after
      the stored time."""
    if _mtime_matches_tolerant(stored_mtime, listed_mtime):
        return True
    if stored_mtime <= 0 or listed_mtime <= 0:
        return False
    zone = _ZONE_MAX_H * 3600.0
    if res <= 0:
        return (int(stored_mtime) % 86400 == 0
                and stored_mtime - zone - 2.0 <= listed_mtime < stored_mtime + 86400.0 + zone + 2.0)
    if listed_mtime - 2.0 <= stored_mtime < listed_mtime + res + 2.0:
        return True
    if int(stored_mtime) % 60 == 0:
        return False            # (a stored LIST date: printed in the listing's own zone)
    off = stored_mtime - listed_mtime
    for k in range(-_ZONE_MAX_H, _ZONE_MAX_H + 1):
        if k and k * 3600.0 - 2.0 <= off < k * 3600.0 + res + 2.0:
            return True
    return False


def _stored_times_precise(existing_map: dict, source) -> bool:
    """Are a share's stored times precise ones (MLSD seconds, MDTM)?  Then a
    file a LIST listing finds new or changed is stored with its ``MDTM``
    date, and a same-size one whose LIST date moved past its stored time is
    asked ``MDTM`` before it counts as changed (``_ask_mdtm``).  Else — a
    share without MLSD, its stored times LIST dates — a LIST date is stored
    and compared as it is.  Yes when an MLSD listing of the source worked in
    this process, or when at least one in ten stored times is not on a whole
    minute (MLSD's seconds; a LIST date always is) — which a restart keeps."""
    if getattr(source, "mlsd_seen_ok", False) is True:
        return True
    n = fine = 0
    for m, _s, _t in existing_map.values():
        try:
            m = float(m or 0)
        except (TypeError, ValueError):
            continue
        if m <= 0:
            continue
        n += 1
        if int(m) % 60:
            fine += 1
        if n >= 5000:
            break
    return n > 0 and fine * 10 >= n


# MDTM asks of one scan (``_ask_mdtm``): at most this many, in this long;
# this many passing failures in a row end them (a struggling server).
_MDTM_MAX = 1000
_MDTM_BUDGET_S = 60.0
_MDTM_FAIL_BAIL = 3


def _ask_mdtm(source, entries: list, stop=None) -> "dict[str, float]":
    """In a worker thread: the ``MDTM`` dates of ``entries`` (path →
    seconds; 0.0 when the server can't tell — no MDTM, no such file).  A
    path missing from the result was not asked: Settings › Stop, more than
    ``_MDTM_MAX`` asks or ``_MDTM_BUDGET_S`` seconds, or ``_MDTM_FAIL_BAIL``
    passing failures in a row (4xx, a dropped connection, a timeout).  A
    server that answers it has no MDTM is asked no more: the rest can't
    tell either."""
    out: dict[str, float] = {}
    deadline = time.monotonic() + _MDTM_BUDGET_S
    asked = fails = 0
    for fe in entries:
        if getattr(source, "mdtm_unsupported", False):
            out[fe.path] = 0.0
            continue
        if (stop is not None and stop.requested) or asked >= _MDTM_MAX \
                or time.monotonic() > deadline or fails >= _MDTM_FAIL_BAIL:
            continue
        asked += 1
        try:
            out[fe.path] = float(source.mdtm(fe.path, strict=True) or 0.0)
            fails = 0
        except Exception as exc:                            # noqa: BLE001
            fails += 1
            if fails >= _MDTM_FAIL_BAIL:
                log.info("MDTM asks ended after %d failures in a row (%s); the "
                         "files not asked are checked by the next scan", fails, exc)
    return out


def _rel_under_any_dir(rel: str, dirs: set[str]) -> bool:
    """True iff root-relative file path *rel* lies within any directory in
    *dirs* (also root-relative).  A dir of "" or "/" (the whole root failed
    to list) matches everything.  Used by ghost cleanup to protect tracks
    under a subtree whose listing hard-failed — those files only LOOK deleted
    because their directory couldn't be listed, not because they were removed.
    """
    for d in dirs:
        f = d.rstrip("/")
        if f in ("", "/"):
            return True
        if rel == f or rel.startswith(f + "/"):
            return True
    return False


def _dirstate_norm(path: str) -> str:
    from soniqboom.core.remote_dirstate import norm
    return norm(path)


def _find_remote_audio_entries(
    root_path: str, source: "FileSource",
    *,
    dir_mtime_cap: float | None = None,
    scan_zips: bool = True,
    archive_skip: dict | None = None,
    walk_plan=None,
    commit_plan: bool = True,
    stop: "_ScanStop | None" = None,
) -> tuple[list, int, bool, set]:
    """Discover audio files via ``walk_with_stat`` — yields DirEntry
    objects preserving ``size`` and ``mtime`` from the underlying
    directory-listing response.

    ``dir_mtime_cap`` (optional, Unix epoch seconds) enables the dir-
    mtime fast path: any subtree whose dir.mtime ≤ cap is pruned from
    the walk entirely.  On a stable 30 K-file share this turns a
    30 K-entry walk into ~50 dir-mtime checks.

    ``walk_plan`` (a ``remote_dirstate.WalkPlan``) replaces that cap check:
    a folder's mtime only reflects entries DIRECTLY inside it, so the plan
    lists every folder with subfolders, every folder whose mtime differs
    from the one recorded by the last walk, and a rotating set of leaf
    folders, and prunes the rest.  Every listing is recorded into it (full
    walks too) for the next fast walk — committed here unless
    ``commit_plan`` is False (the remote scan commits it once its changes
    are stored).  Without a plan the bare cap check is used (it misses
    changes below an unchanged folder).

    Returns ``(entries, pruned_subtree_count, walk_completed, failed_dirs)``.
    ``walk_completed`` is False only when the walk itself DIED midway (an
    exception escaped the whole walk) — the entries list is then PARTIAL in
    an unknown shape and ghost cleanup must be skipped entirely.
    ``failed_dirs`` is the set of ROOT-RELATIVE directory paths whose listing
    hard-failed (borrow timeout / socket / transient 5xx) while the rest of
    the walk succeeded; ghost cleanup must skip tracks under those subtrees
    (they only LOOK deleted) but may still purge cleanly-walked subtrees, so
    one flaky directory can't disable ghost cleanup for the whole share.

    Used by ``start_remote_scan`` to decide which files actually need
    re-extraction (mtime+size match → skip) vs. which need a fresh
    download.  Without this, every re-index re-downloads every byte.
    """
    from soniqboom.core.filesource import DirEntry, FileSource  # noqa
    entries = []
    skipped_junk = 0
    pruned = [0]  # mutable holder for closure
    synth_arcs = 0        # archives satisfied from the store (no download)
    barren_skips = 0      # archives skipped via the barren sidecar

    def _skip(dir_entry) -> bool:
        # Prune subtree iff dir.mtime exists AND is ≤ cap (i.e. hasn't
        # been touched since the cap timestamp).  mtime of 0 / unknown
        # → can't make a safe call → don't prune.
        if dir_mtime_cap is None or dir_mtime_cap <= 0:
            return False
        if dir_entry.mtime <= 0:
            return False
        if dir_entry.mtime > dir_mtime_cap:
            return False
        pruned[0] += 1
        return True

    from soniqboom.core.filesource import is_system_folder, split_member
    listing_errors: list = []
    system_skips = [0]

    def _skip_system(dir_entry) -> bool:
        if is_system_folder(dir_entry.name):
            system_skips[0] += 1
            return True                 # @eaDir, #recycle …: never listed
        return False
    _inner = (walk_plan.skip if walk_plan is not None
              else _skip if dir_mtime_cap is not None and dir_mtime_cap > 0 else None)

    def _skip_any(dir_entry) -> bool:
        return _skip_system(dir_entry) or (_inner is not None and _inner(dir_entry))
    # B: each folder this walk lists is recorded in core/folder_art_index
    # from the listing in hand (its image, or that it holds none) — the
    # folder-cover warm-up then downloads known images by name and lists
    # nothing again.  A folder whose listing failed is not recorded.
    from soniqboom.core import folder_art_index as _fai
    from soniqboom.core.data import path_hash as _ph
    try:
        _img_names = _fai.folder_image_names()
    except Exception:                                   # noqa: BLE001
        _img_names = []
    _img_gen = _fai.generation()
    try:
        walk_kwargs: dict = {"error_sink": listing_errors, "skip_subtree_fn": _skip_any}
        # Folders whose listing failed, by path.  (Matched by path, not by
        # "errors since the last folder": an FTP walk lists several folders
        # at once, so a folder's error can be reported while another one is
        # yielded first.  A folder's error always lands before the folder
        # itself is yielded.)
        _failed_paths: set[str] = set()
        n_errors = 0
        for _dirpath, _dir_entries, file_entries in source.walk_with_stat("/", **walk_kwargs):
            if stop is not None and stop.requested:
                # Settings › Stop: a walk cut short is a partial one (no ghost
                # cleanup — ``walk_completed`` False).
                raise _WalkStopped(f"scan of {root_path} stopped")
            if len(listing_errors) > n_errors:
                _failed_paths.update(_dirstate_norm(p) for p, _ in listing_errors[n_errors:])
                n_errors = len(listing_errors)
            _this_failed = _dirstate_norm(_dirpath) in _failed_paths
            if _img_names and not _this_failed:
                try:
                    _d = str(PurePosixPath("/" + str(_dirpath).lstrip("/")))
                    _img = _fai.pick([fe.name for fe in file_entries], _img_names)
                    # (the image's date from the listing: a replaced image is
                    # a change — ``folder_art_index.take_changed``)
                    # (a LIST date with only the day says nothing about a
                    # replacement: None keeps the recorded one; a minute is
                    # compared by the minute — ``folder_art_index._same_time``)
                    _img_mt = next((None if _coarse_res(fe) >= 86400
                                    else getattr(fe, "mtime", None)
                                    for fe in file_entries if fe.name == _img),
                                   None) if _img else None
                    _fai.record(_fai.key_for_remote_dir(root_path, _d), _img,
                                mtime=_img_mt or None, dir_hash=_ph(_d), gen=_img_gen)
                except Exception:                       # noqa: BLE001 — never fails a walk
                    log.debug("folder image not recorded for %s", _dirpath, exc_info=True)
            # A system folder is not one of the library's: not recorded as a
            # subfolder either (an album with an ``@eaDir`` stays a leaf).
            _dir_entries = [d for d in _dir_entries if not is_system_folder(d.name)]
            if walk_plan is not None:
                # A listing that failed is reported to ``error_sink`` (FTP
                # then yields the folder as empty): never record it as empty.
                walk_plan.record(_dirpath, _dir_entries, file_entries,
                                 failed=_this_failed)
            for fe in file_entries:
                if _is_junk_filename(fe.name):
                    skipped_junk += 1
                    continue
                if (is_supported_music_name(fe.name)
                        and not (scan_zips and fe.name.lower().endswith((".zip", ".lha", ".lzh")))):
                    entries.append(fe)
                elif scan_zips and fe.name.lower().endswith((".zip", ".lha", ".lzh")):
                    # (a coarse LIST date — ``DirEntry.coarse`` — is compared
                    # at its precision: ``_listed_time_same``)
                    _coarse = getattr(fe, "coarse", False)
                    _res = _coarse_res(fe)
                    if _res and archive_skip is not None:
                        archive_skip.setdefault("res", {})[fe.path] = _res
                    if archive_skip is not None:
                        ka = archive_skip["known"].get(fe.path)
                        if (ka and fe.size == ka[1]
                                and (abs(fe.mtime - ka[0]) < 2.0
                                     or _listed_time_same(ka[0], fe.mtime, _res))):
                            # Archive unchanged since its members were
                            # indexed — synthesize the member entries from
                            # the store instead of downloading the archive
                            # just to re-list it (the old behaviour cost a
                            # full download per archive per walk).
                            for rel in ka[2]:
                                entries.append(DirEntry(
                                    name=_basename_of((split_member(rel) or ("", rel))[1]),
                                    path=rel,
                                    is_dir=False,
                                    size=fe.size,
                                    mtime=fe.mtime,
                                    coarse=_coarse,
                                    mtime_res=getattr(fe, "mtime_res", 0.0),
                                ))
                            synth_arcs += 1
                            continue
                        ba = archive_skip["barren"].get(fe.path)
                        if (ba and fe.size == ba[1]
                                and (abs(fe.mtime - ba[0]) < 2.0
                                     or _listed_time_same(ba[0], fe.mtime, _res))):
                            # Known to contain no playable members at this
                            # (mtime, size) — nothing to download.
                            barren_skips += 1
                            continue
                    _gu = (archive_skip or {}).get("giveups")
                    if _gu is not None and _gu.held(fe.path, fe.size, fe.mtime, _res):
                        # Couldn't be read before, unchanged since: left
                        # alone (its stored members kept) until it changes or
                        # its wait is over.
                        _ff = (archive_skip or {}).get("fetch_failed")
                        if _ff is not None:
                            _ff.setdefault(fe.path, ("held", fe.size, fe.mtime))
                        continue
                    if stop is not None and stop.requested:
                        raise _WalkStopped(f"scan of {root_path} stopped")
                    # Crack open the remote archive (ZIP or Amiga LHA/LZH) and
                    # surface its audio members as ``<archive_rel>::<member>``.
                    entries.extend(_list_remote_zip_members(
                        root_path, fe, source,
                        enum_report=(archive_skip or {}).get("report"),
                        fetch_failed=(archive_skip or {}).get("fetch_failed"),
                        precise_dates=(bool((archive_skip or {}).get("precise"))
                                       or getattr(source, "mlsd_seen_ok", False) is True),
                    ))
    except _WalkStopped as exc:
        log.info("Remote walk ended: %s", exc)
        walk_completed = False
    except Exception as exc:
        log.error("Remote walk_with_stat failed for %s: %s", root_path, exc)
        walk_completed = False
    else:
        walk_completed = True
    if walk_plan is not None:
        for p, _ in listing_errors:
            walk_plan.record(p, [], [], failed=True)
        if commit_plan:
            try:
                walk_plan.finish()
            except Exception:                               # noqa: BLE001
                log.warning("Recording the folder state of %s failed", root_path,
                            exc_info=True)
        pruned[0] = walk_plan.stats["pruned"]
    # A per-directory listing that HARD-FAILED (borrow timeout / socket /
    # transient 5xx) is swallowed to [] inside the source so an interactive
    # browse renders empty instead of crashing — but for a WALK that means the
    # failed subtree's files are absent from ``entries`` and would look
    # deleted.  We surface the ROOT-RELATIVE paths that failed so the caller
    # can protect EXACTLY those subtrees from ghost cleanup (per-subtree),
    # rather than the old all-or-nothing suppression that let one reliably-
    # failing directory disable ghost cleanup for the whole share forever.
    failed_dirs = {p for p, _ in listing_errors}
    if failed_dirs:
        log.warning(
            "Remote walk of %s had %d directory listing failure(s) — "
            "ghost cleanup will SKIP those subtree(s) only; first: %s",
            root_path, len(failed_dirs), sorted(failed_dirs)[:3],
        )
    if system_skips[0]:
        log.info("Remote walk of %s left out %d system folder(s) (@eaDir, #recycle …)",
                 root_path, system_skips[0])
    if synth_arcs or barren_skips:
        log.info(
            "Archive skip for %s: %d archive(s) synthesized from the store, "
            "%d barren archive(s) skipped — zero bytes downloaded for them",
            root_path, synth_arcs, barren_skips,
        )
    if skipped_junk:
        log.info(
            "Discovered %d remote audio entries in %s (skipped %d junk, pruned %d subtree(s))",
            len(entries), root_path, skipped_junk, pruned[0],
        )
    else:
        log.info(
            "Discovered %d remote audio entries in %s (pruned %d subtree(s))",
            len(entries), root_path, pruned[0],
        )
    return entries, pruned[0], walk_completed, failed_dirs


async def _prefetch_folder_art_remote(
    scan_root: str,
    source,
    entries: list,
    *,
    inflight: "int | None" = None,
) -> dict:
    """Warm the shared folder-art cache for every unique parent directory
    observed during the walk.

    ``inflight`` None (the default) follows the share's measured link
    (``core/link_speed``): 1 folder at a time on a fast link or one not
    measured, 4 on a slow one — on the internet test rig 4 at a time warmed
    40 folders in 6.5 s instead of 25.4 s, while on the intranet rig one at
    a time already took 0.67 s.  Every outcome is recorded in
    ``core/folder_art_index`` — the image found, or (after a listing that
    worked) that the folder holds none — so a cover request never lists a
    folder the warm-up saw.  Higher values let the prefetch
    contend with the main extract loop for FTP-pool slots.  Observed
    on a re-index of a large share: a 4-wide prefetch combined with
    the 6-wide extract window pushed an 8-slot pool to saturation
    (``in_use=8 idle=0 waiting_scan=8``), which throttled download
    throughput in the menubar (7.8 MB/s observed against a gigabit
    LAN).  Single-flight prefetch leaves at most 7/8 pool slots for
    the user-visible extract path and lets prefetch progress on the
    slack capacity that's left when extract workers escalate between
    partial-fetch stages.

    The art endpoint looks up the folder's shared cover (``api/art.
    _folder_cache_key`` — for a share ``folder:<index key>``, share root
    included; ``folder:{dir_hash}`` before 2.1.2) before doing a fresh
    ``list_dir`` + ``read_file`` (see ``_try_folder_art`` in
    ``soniqboom/api/art.py``).  Lazy population works for the *second*
    track in a folder; for the *first* track the user still pays a
    full FTP round trip.  Warming here turns "first track is slow,
    rest are instant" into "every track is instant" — and at the
    cost of one extra MLSD per directory (we already pay one for the
    walk; this just adds a single RETR per dir on a small image).

    ``dir_hash`` MUST be computed the same way as ``_build_track``
    (which reads it from ``hash_cache`` populated by
    ``store_hash_lookups_batch``):
      * ``hashlib.sha256(parent_dir.encode()).hexdigest()[:16]``
      * ``parent_dir = str(PurePosixPath(remote_path).parent)`` —
        for entries from ``walk_with_stat`` (always slash-prefixed,
        e.g. ``/REOL/foo.flac``) this is ``/REOL`` for nested
        files and ``/`` for root-level files.

    Concurrency: bounded by ``inflight`` (see above) so the prefetch
    doesn't starve the main extract loop that's competing for the
    same FTP pool.  All reads use ``lane='scan'`` for the same reason.

    Returns a stats dict: ``{unique_dirs, warmed, skipped_cached,
    no_art, errors}``.  Logged by the caller; not currently surfaced
    on the WebSocket.
    """
    from soniqboom.core import art_cache
    from soniqboom.core.data import get_config
    from soniqboom.api.art import _parse_folder_art_names

    stats = {
        "unique_dirs": 0, "warmed": 0,
        "skipped_cached": 0, "no_art": 0, "errors": 0,
    }
    if not entries:
        return stats

    # Unique parent dirs in the form PurePosixPath produces on the
    # _process_one path — so the hash here matches what _build_track
    # stamps onto each track.
    parents: set[str] = set()
    for fe in entries:
        rel = fe.path or ""
        if not rel:
            continue
        if "::" in rel:
            # Archive members: ``…/x.zip::sub/track.mod``'s "parent" is a
            # pseudo-path inside the zip — LISTing it costs a 550 round
            # trip per archive.  The real on-disk folder that could hold
            # a folder.jpg is the archive's own parent.
            rel = rel.split("::", 1)[0]
        parents.add(str(PurePosixPath(rel).parent))
    stats["unique_dirs"] = len(parents)
    if not parents:
        return stats

    csv = await get_config("folder_art_names", "")
    priority = _parse_folder_art_names(csv if isinstance(csv, str) else "")
    if not priority:
        # No candidate filenames → nothing to prefetch.  Don't log
        # at INFO so this stays quiet on stripped-down installs.
        log.debug(
            "Folder-art prefetch skipped for %s: folder_art_names empty",
            scan_root,
        )
        return stats

    if inflight is None:
        from soniqboom.core import link_speed
        try:
            await asyncio.to_thread(link_speed.ensure_measured, source)
        except Exception:                               # noqa: BLE001
            pass
        inflight = link_speed.limits(source).warm_width
    from soniqboom.core import folder_art_index as _fai
    _fgen = _fai.generation()
    sem = asyncio.Semaphore(max(1, int(inflight)))
    loop = asyncio.get_event_loop()
    stats_lock = asyncio.Lock()

    # (run_in_executor forwards no keyword arguments: the reads below pass
    # ``lane='scan'`` positionally or through a partial)
    import functools as _ft
    from soniqboom.api.art import _find_folder_art_remote_named

    async def _warm_one(parent_dir: str) -> None:
        dir_h = path_hash(parent_dir)
        # (the shared cache id of a share folder holds the share root —
        # ``api/art._folder_cache_key``; ``dir_h`` alone is the same for
        # every share's folder of that name)
        cache_key = f"folder:{_fai.key_for_remote_dir(scan_root, parent_dir or '/')}"
        try:
            cached = await art_cache.get_art(cache_key, "full")
        except Exception:
            cached = None
        if cached:
            async with stats_lock:
                stats["skipped_cached"] += 1
            return
        await _await_resume()
        remote_dir = parent_dir if parent_dir else "/"
        known = _fai.lookup(_fai.key_for_remote_dir(scan_root, remote_dir))
        if known is not None and known.name is None:
            async with stats_lock:
                stats["no_art"] += 1                    # this scan's walk saw none: nothing to fetch
            return
        async with sem:
            try:
                if known is not None:
                    # The walk saw the image: download it by name, no listing.
                    _img = str(PurePosixPath("/" + remote_dir.lstrip("/")) / known.name)
                    data = await loop.run_in_executor(
                        None, _ft.partial(source.read_file, _img, lane="scan"))
                    _name, _listed = known.name, True
                else:
                    data, _mime, _name, _listed = await loop.run_in_executor(
                        None, _find_folder_art_remote_named,
                        remote_dir, source, priority, "scan",
                    )
                if _listed:
                    # (an image that would not download stays unknown)
                    if data or _name is None:
                        _fai.record(_fai.key_for_remote_dir(scan_root, remote_dir),
                                    _name if data else None, dir_hash=dir_h, gen=_fgen)
            except Exception as exc:
                log.debug(
                    "Folder-art prefetch list failed for %s: %s",
                    parent_dir, exc,
                )
                async with stats_lock:
                    stats["errors"] += 1
                return
        if data:
            try:
                from soniqboom.core.metadata import cap_full_cover
                # (no ``loop = …`` here: assigning the name made it local to
                # ``_warm_one`` and the listing above failed with
                # UnboundLocalError for every folder — the warm-up warmed
                # nothing from 1.7.0 to 2.1.1)
                capped = await asyncio.get_running_loop().run_in_executor(
                    None, cap_full_cover, data)
                await art_cache.store_art(cache_key, capped, "full")
                async with stats_lock:
                    stats["warmed"] += 1
            except Exception as exc:
                log.debug(
                    "Folder-art cache store failed for %s: %s",
                    cache_key, exc,
                )
                async with stats_lock:
                    stats["errors"] += 1
        else:
            async with stats_lock:
                stats["no_art"] += 1

    await asyncio.gather(
        *(_warm_one(p) for p in parents),
        return_exceptions=True,
    )
    try:
        from soniqboom.api.art import announce_folder_changes
        await announce_folder_changes()
    except Exception:                                   # noqa: BLE001
        log.debug("folder cover announcements failed", exc_info=True)
    # Completion logging is handled by ``_art_prefetch_done`` (the
    # done_callback the caller attaches) so the log line appears
    # AFTER the task finishes from the event loop's perspective —
    # no double-log if the caller awaits this synchronously somewhere
    # in tests.
    return stats


async def start_remote_scan(
    share_id: str,
    scan_root: str,
    source: "FileSource",
    on_progress: Callable[[ScanProgress], Awaitable[None]] | None = None,
    *,
    dir_mtime_cap: float | None = None,
    auto: bool = False,
) -> dict:
    """Scan a remote FileSource — download files, extract metadata, upsert.

    Returns this scan's plan dict (``scan_root``/``walked``/``extract``/
    ``new``/``skip``/``mtime_refresh``/``ghosts``), or an empty dict if the
    scan was deduped away OR raised at any point (including a crash mid-
    extraction, AFTER the plan was computed).  Returning {} on a crashed
    scan is deliberate: a scan that died part-way did not fully index its
    discoveries, so the freshness poller must not record its ``new`` count
    into the cadence or fire a "N new tracks" toast for tracks that may not
    all have landed.  Callers (the
    freshness poller) MUST use this return value rather than the process-
    global ``get_progress().last_plan`` — that global is last-writer-wins
    and a concurrent sibling-share scan overwrites it, which would attribute
    one share's new-track count (and its "N new tracks" toast) to another
    and mis-tighten the wrong share's poll cadence.

    ``dir_mtime_cap`` (optional, Unix epoch seconds) enables the fast-
    path walk: subtrees whose parent dir.mtime hasn't changed since
    the cap timestamp are skipped entirely.  Freshness loop passes
    ``last_check_ts - safety_buffer`` here.  Pass ``None`` for a full
    walk (manual re-index, first-time arming, periodic drift sweep).

    ``auto``: an automatic scan (the freshness poller) — files earlier
    scans could not store are left alone until they change or their wait
    is over (``_RemoteGiveUps``); a manual scan (the default) tries them.

    Per-scan_root dedupe
    --------------------
    Rapid Re-Index clicks used to fire concurrent scans on the same
    share.  Each finished fast (because the optimisation skipped
    most files), but they raced on the AOF flush and produced
    confusing "drift" items on the third or fourth scan.  Now: if
    this scan_root already appears in ``_current_remote_dirs``, log
    and return immediately — the in-flight scan will broadcast its
    own completion when done.

    Unlike the local scan which farms out file paths to worker processes,
    this downloads files via the source (which holds the connection) on a
    thread pool, then extracts metadata in worker processes.

    Incremental optimisation
    -------------------------
    Before the partial-fetch + mtime-skip work, this function blindly
    re-downloaded every file in the share on every re-index.  For a
    48K-file FLAC library on FTP, that's hours of network IO to
    re-read tag headers that hadn't changed.

    Now we:

      1. ``walk_with_stat`` returns ``(name, size, mtime)`` per file in
         the same MLSD response that already listed names — zero extra
         round trips.
      2. Pre-load the store's existing ``(mtime, size)`` per path under
         this scan_root.
      3. Classify each walked entry into one of three buckets:
           * **skip** — store mtime > 0 AND matches listing mtime+size
             → no work.
           * **mtime-refresh** — store mtime == 0 (legacy entry from
             before this change) AND size matches listing size → bump
             stored mtime so the NEXT scan can skip, no download.
           * **extract** — new file, or size/mtime drift → full path:
             partial fetch (if format budget allows) → mutagen → upsert.
      4. After processing, any store track under this scan_root whose
         path didn't appear in the walk is a ghost (file deleted on the
         remote) and gets purged.
    """
    global _progress, _scan_count
    from soniqboom.core import catalogue as _catalogue
    if _catalogue.is_catalogue_root(scan_root):
        # A catalogue root is NEVER walked or scanned (core/catalogue.py):
        # its index refresh replaces scanning, and nothing but a play may
        # fetch one of its files.
        log.info("Remote scan of catalogue root %s refused (index-managed)", scan_root)
        return {}

    # Dedupe: drop if this scan_root is already being scanned.  The
    # in-flight task will broadcast its own completion event when
    # done; the user's rapid clicks shouldn't spawn parallel scans
    # against the same share (they raced on the AOF flush and produced
    # phantom "drift" items on subsequent scans).
    if scan_root in _current_remote_dirs:
        log.info(
            "Remote scan for %s already in progress — ignoring duplicate trigger",
            scan_root,
        )
        if on_progress:
            # Send a synthetic broadcast so the UI's "Re-Index" button
            # gets feedback instead of looking unresponsive.
            await on_progress(_progress)
        # Deduped: the in-flight scan owns the plan.  Return an EMPTY plan so
        # a freshness poller records no change / fires no toast off a stale
        # global (the dedupe-skip stale-last_plan contamination path).
        return {}

    # Register BEFORE the walk.  The walk/enumeration phase — which
    # downloads remote archives just to list their members — is the most
    # expensive part of a large scan; registering only after it (the old
    # order) meant (a) /admin/scan/status showed the PREVIOUS scan's
    # final state for the entire phase ("not progressing"), and (b) the
    # dedupe gate above couldn't see a walk-phase scan, so a double
    # trigger started a parallel walk against the same share.  The pool
    # comes first (it raises once the server is stopping: nothing counted
    # yet); from the registration on, everything that can fail or yield is
    # inside the ``try`` whose ``finally`` undoes it — else the share would
    # stay "in progress" for the dedupe gate until a restart.
    epoch = _run_epoch                          # (this server run's — see the finally)
    executor = _process_pool(SCAN_WORKERS)
    _scan_count += 1
    _scan_began(on_progress, [scan_root])
    _current_remote_dirs.add(scan_root)
    stop = _ScanStop()                          # (Settings › Stop — co-operative)
    _scan_stops.add(stop)
    if not _progress.running:
        _progress = ScanProgress(total=0, running=True)
    elif on_progress is not None:
        _progress.stopped = False
    _progress.current_file = f"Discovering files in {scan_root}…"

    batch_state = {"entered": False}
    plan: dict = {}
    try:
        if on_progress:
            await on_progress(_progress)
        plan = await _remote_scan_body(
            share_id, scan_root, source, on_progress,
            dir_mtime_cap=dir_mtime_cap, executor=executor,
            batch_state=batch_state, auto=auto, stop=stop,
        ) or {}
    except Exception:
        # A dead scan must NEVER leave zombie state.  Before this guard,
        # one unhandled BrokenProcessPool left running=true forever,
        # silently blocked every re-trigger of the share via the dedupe
        # gate, and orphaned thousands of sibling download tasks (the
        # 22 GB eviction storm of 2026-07-02).
        log.exception("Remote scan for %s aborted", scan_root)
    finally:
        # SYNCHRONOUS state cleanup FIRST.  If this task was CANCELLED,
        # the first ``await`` in this finally re-raises CancelledError at
        # its suspension point and everything after it would be skipped —
        # re-creating the exact zombie state this wrapper exists to
        # prevent.  Only after the flags are safe do we attempt the
        # (shielded) awaits, each swallowing BaseException so a
        # cancellation can't abort the remaining cleanup steps.  (The pool
        # is released after the flags.)  For a scan of an earlier server run
        # in this process (``begin_run`` reset the scan state while it ran)
        # this finally leaves what the new run owns alone — its flags,
        # counts and pages (and the post-scan passes below are skipped); its
        # pool and batch level are its own.
        _current = epoch == _run_epoch
        _lib_changed, _end = False, None
        _scan_stops.discard(stop)
        if _current:
            _current_remote_dirs.discard(scan_root)
            _scan_count = max(0, _scan_count - 1)
            if _scan_count == 0:
                _progress.running = False
                _progress.embedding = False
                _progress.current_file = ""
                # Snap processed up to total ONLY when the last scan finishes
                # (see the parallel-scan display bug note in _run_scan).
                if _progress.processed < _progress.total and not stop:
                    _progress.processed = _progress.total
            # (a freshness poll that added, changed or removed tracks changed
            # the library — open pages re-read: ``_send_scan_end`` below;
            # re-read files found unchanged are no change.  The body counts
            # what the store took in ``batch_state`` — also when it died
            # half-way — and puts it in its plan; a plan without that count
            # says what it planned.)
            _lib_changed = (bool(plan.get("extract") or plan.get("ghosts"))
                            if plan and "changed" not in plan
                            else bool(batch_state.get("changed")))
            _end = _scan_ended(on_progress, _lib_changed)
        _end_pool(executor, stop)
        if batch_state["entered"]:
            try:
                # shield: on cancellation the await raises immediately but
                # the exit itself still completes in the background.
                await asyncio.shield(_async_exit_batch_mode(get_store()))
            except BaseException:
                log.exception(
                    "exit_batch_mode failed after remote scan of %s", scan_root)
        if on_progress and _current:
            try:
                await on_progress(_progress)
            except BaseException:
                pass
        else:
            try:
                await _send_scan_end(_end)
            except BaseException:
                pass
    if epoch != _run_epoch:
        return plan                             # (an earlier run's scan: see the finally)
    # Reached on the normal and handled-exception paths (a cancellation
    # re-raises out of the finally above and never gets here).  ``plan`` is
    # this scan's own plan, or {} if the body died before building one.
    # A scan that added, changed or removed tracks feeds the same post-scan
    # enrichment runner as a local scan (Modland → Demozoo → header-game
    # backfill → folder pass); a no-change freshness poll (only skips / mtime
    # refreshes, re-read files found unchanged) just gets the cheap, seq-gated
    # folder pass — unless this share's one-time header-game backfill is still
    # due (a completed scan that listed files proves the share reachable).
    if stop:
        # Stopped: no pass that reads the share again now (the one-time
        # header-game / length backfills wait for a scan that ran through).
        if _lib_changed:
            _spawn_scene_autoapply()
        return plan
    backfill_due = (bool(plan.get("walked"))
                    and _queue_remote_album_backfill(scan_root, plan))
    if plan.get("walked"):
        # Lengths stored from a front window by earlier versions
        # (``core/partial_length.py``): checked once per root.
        try:
            from soniqboom.core import partial_length
            partial_length.after_remote_scan(scan_root, plan)
        except Exception:                               # noqa: BLE001
            log.debug("length backfill check failed", exc_info=True)
        try:                                            # (index re-warm + uncached covers)
            from soniqboom.core import cover_fill
            cover_fill.after_remote_scan(scan_root)
        except Exception:                               # noqa: BLE001
            log.debug("share follow-up after a scan failed", exc_info=True)
    if _lib_changed or backfill_due:
        _spawn_scene_autoapply()
    else:
        _schedule_folder_album_pass()
    return plan


async def _purge_made_from(track_ids: "list[str]") -> None:
    """Drop what was made from these tracks' files — renders, transcodes, VU
    data, stored waveforms, a ranged Track Info read: their files changed at
    the source (as ``online_catalog``'s re-uploaded files)."""
    if not track_ids:
        return
    try:
        from soniqboom.core import conversion_cache
        await conversion_cache.purge_tracks(track_ids)
        get_store().forget_waveforms(track_ids)
        import sys as _sys
        st = _sys.modules.get("soniqboom.api.stream")
        ids = set(track_ids)
        if st is not None:
            for tid in track_ids:
                st._RANGED_INFO_DONE.discard(tid)
                # (per-file facts read from the old content: a rewritten uade
                # module's subsong base, a SID's start song)
                st._UADE_BASE_MEMO.pop(tid, None)
                st._SID_START_SONG.pop(tid, None)
                st.forget_sid_vu_no_result(tid)
        cr = _sys.modules.get("soniqboom.core.cast_render")
        if cr is not None:
            # (cast's memo of a chip render's cache key: the old content's key
            # would pin the wrong entry while the new render plays)
            for k in [k for k in list(cr._CHIP_KEYS) if k[0] in ids]:
                cr._CHIP_KEYS.pop(k, None)
    except Exception:
        log.debug("purging what was made from changed files failed", exc_info=True)


async def _remote_scan_body(
    share_id: str,
    scan_root: str,
    source: "FileSource",
    on_progress: Callable[[ScanProgress], Awaitable[None]] | None,
    *,
    dir_mtime_cap: float | None,
    executor: ProcessPoolExecutor,
    batch_state: dict,
    auto: bool = False,
    stop: "_ScanStop | None" = None,
) -> dict:
    """The working half of :func:`start_remote_scan`.

    Returns this scan's plan dict (the same one stashed in
    ``_progress.last_plan`` for the admin UI) so the wrapper can hand it
    straight back to the caller without a racy global read.

    Split out so the wrapper can guarantee scan-state cleanup (progress
    flags, ``_current_remote_dirs``, ``_scan_count``, executor shutdown,
    store batch mode) in ONE ``finally`` no matter where this body dies.
    ``batch_state["entered"]`` tracks store batch mode across the split:
    set True right after ``enter_batch_mode`` and back to False after the
    body's own successful exit call, so the wrapper only force-exits it
    when the body died in between.

    ``stop`` requested (Settings › Stop): the walk ends at its next folder
    (the scan then ends with nothing changed); later, no new download starts,
    downloads in flight are not waited for, what was read is stored — and no
    ghost is purged, no archive marked barren, no "full walk" reported.
    """
    global _progress
    if stop is None:
        stop = _ScanStop()
    from soniqboom.core.filesource import FileSource
    from soniqboom.core.metadata import HEADER_BUDGET
    from soniqboom.core.remote_cache import get_cache

    loop = asyncio.get_event_loop()
    cache = get_cache()

    # ── Store map (BEFORE the walk — the walk needs it too) ─────────────
    #
    # Build the existing (path → (mtime, size, track_id)) map for this
    # scan_root so we can decide skip / refresh / extract in one in-
    # memory pass.  ``get_track_ids_for_scan_root`` is O(1) via the
    # scan_root_hash tag index, then we materialise the small subset.
    # Built ahead of the walk so unchanged archives can have their member
    # entries synthesized from the store instead of being re-downloaded.
    import hashlib
    from soniqboom.core.filesource import parse_remote_path

    scan_root_hash = hashlib.sha256(scan_root.encode()).hexdigest()[:16]
    store_local = get_store()
    existing_ids = store_local.get_track_ids_for_scan_root(scan_root_hash)
    existing_map: dict[str, tuple[float, int, str]] = {}
    if existing_ids:
        # Materialise track metas to read mtime + path + size.
        records = store_local.get_tracks_batch(list(existing_ids))
        for r in records:
            if not r:
                continue
            p = r.get("path") or ""
            # Stored path is the canonical ``ftp://host/share:/relative``.
            # Use parse_remote_path to extract the relative tail — the
            # earlier ``p.split(":", 1)[-1]`` mishandled this because
            # ``split(":", 1)`` peels off the SCHEME ("ftp"), leaving
            # ``//host/share:/relative`` — which can never match the
            # walked entry path ``/relative`` and so EVERY track
            # silently got re-extracted.  Local paths (no scheme) fall
            # through to ``p`` unchanged.
            try:
                _scan_root, rel = parse_remote_path(p)
            except ValueError:
                rel = p
            if not rel:
                # Bare share root with no file tail — skip; can't be a track.
                continue
            existing_map[rel] = (
                float(r.get("mtime", 0) or 0),
                int(r.get("file_size", 0) or 0),
                r.get("id", ""),
            )

    # ── Archive skip plumbing ────────────────────────────────────────────
    # known: arc_rel → (mtime, size, [member rel paths]) from the store;
    # members inherit the outer archive's stat at index time, so any one
    # member's (mtime, size) is the archive's.
    #
    # An arc is only skippable when EVERY stored member carries the same
    # valid stat.  Synthesizing a PARTIAL member list (e.g. dropping a
    # legacy mtime==0 member) would leave the dropped member out of
    # ``seen_rel_paths`` — the ghost cleanup below would then delete a
    # perfectly healthy track (QA 2026-07-02).  Mixed/invalid stats →
    # the arc simply enumerates like before.
    from soniqboom.core.filesource import (is_member_path, is_permanent_fetch_error,
                                           member_container, split_member)
    _arc_members: dict[str, list[str]] = {}
    _arc_stat: dict[str, tuple[float, int] | None] = {}
    for rel, (m, s, _tid) in existing_map.items():
        _sp = split_member(rel) if "::" in rel else None
        if _sp is None:
            continue                 # no archive member ("Artist :: Album/x.mod")
        arc = _sp[0]
        _arc_members.setdefault(arc, []).append(rel)
        if m <= 0 or s <= 0:
            _arc_stat[arc] = None                    # invalid → never skip
        elif arc not in _arc_stat:
            _arc_stat[arc] = (m, s)
        else:
            prev = _arc_stat[arc]
            if prev is not None and (abs(prev[0] - m) >= 2.0 or prev[1] != s):
                _arc_stat[arc] = None                # inconsistent → never skip
    _sidecar = await loop.run_in_executor(None, _load_enum_sidecar)
    _named = _sidecar.get("named", {})
    known_archives: dict[str, tuple[float, int, list[str]]] = {}
    for arc, members in _arc_members.items():
        st = _arc_stat.get(arc)
        if st is None:
            continue
        if _content_named(members):
            rec = _named.get(f"{scan_root}|{arc}")
            if not (isinstance(rec, list) and len(rec) == 3
                    and abs(float(rec[0]) - st[0]) < 2.0 and int(rec[1]) == st[1]
                    and rec[2] == archive.MEMBER_NAMING_VERSION):
                continue    # listed before the content rule: enumerated once more
        known_archives[arc] = (st[0], st[1], members)

    _schema_now = _member_schema_fingerprint()
    _schema_ok = _sidecar.get("schemas", {}).get(scan_root) == _schema_now
    # Folders the last stamp could not vouch for (their listing failed in the
    # walk that stamped it): the archives below them are enumerated by the
    # current rules once more — not every archive of the share.
    _schema_pending = {str(d) for d in (_sidecar.get("schema_pending", {})
                                        .get(scan_root) or ()) if isinstance(d, str)}
    if _schema_ok and _schema_pending:
        known_archives = {a: v for a, v in known_archives.items()
                          if not _rel_under_any_dir(a, _schema_pending)}
    enum_report: dict[str, tuple[float, int, int]] = {}
    if not _schema_ok and known_archives:
        log.info(
            "Archive skip disabled for %s this pass: supported-format map "
            "changed — deep enumeration will surface newly-supported "
            "members (one-time cost after an upgrade)", scan_root,
        )
    archive_skip = {
        # Synthesis only while the format map that produced the stored
        # member lists is still current — otherwise force enumeration.
        "known": known_archives if _schema_ok else {},
        "barren": {
            k.split("|", 1)[1]: (float(v[0]), int(v[1]))
            for k, v in _sidecar.get("barren", {}).items()
            if k.startswith(scan_root + "|") and isinstance(v, list)
            and not _rel_under_any_dir(k.split("|", 1)[1], _schema_pending)
        } if _schema_ok else {},
        "report": enum_report,
        # Archives this walk could not read: their stored members are kept.
        "fetch_failed": {},
        # Files (and archives) earlier scans could not store (``_RemoteGiveUps``).
        "giveups": _RemoteGiveUps(store_local, scan_root_hash, auto=auto),
        # The share's stored times are precise ones: an archive a LIST
        # listing finds takes its MDTM date (``_list_remote_zip_members``).
        "precise": _stored_times_precise(existing_map, source),
        # Archive rel → its coarse LIST date's precision (``_coarse_res``).
        "res": {},
    }

    # Walk with stat — preserves mtime+size per file from MLSD.
    #
    # ``dir_mtime_cap`` (when supplied by the freshness loop) prunes
    # subtrees whose dir.mtime is unchanged since the cap timestamp.
    # On the first walk OR when caller passes None, the full walk
    # runs unchanged.  Wrapped in ``functools.partial`` because
    # ``run_in_executor`` doesn't forward kwargs.
    import functools as _ft
    from soniqboom.config import settings as _settings   # local bind — not a module global
    from soniqboom.core import remote_dirstate as _dirstate
    # The folder state recorded by earlier walks decides what a fast walk
    # lists (core/remote_dirstate.py); without it the walk is full.
    _walk_plan = _dirstate.WalkPlan(scan_root, cap=dir_mtime_cap)
    if dir_mtime_cap is not None and not _walk_plan.fast:
        log.info("Fast walk of %s: no folder state from an earlier walk yet — "
                 "walking it fully", scan_root)
        dir_mtime_cap = None
    _walk_fn = _ft.partial(
        _find_remote_audio_entries,
        dir_mtime_cap=dir_mtime_cap,
        scan_zips=_settings.scan_remote_zips,
        archive_skip=archive_skip,
        walk_plan=_walk_plan,
        commit_plan=False,          # committed below, once the changes are stored
        stop=stop,
    )
    _lists0 = getattr(source, "list_listings", 0)
    entries, _pruned, walk_completed, walk_failed_dirs = await loop.run_in_executor(
        None, _walk_fn, scan_root, source,
    )
    if stop:
        # Stopped while walking: nothing downloaded, nothing changed (the
        # folder state isn't recorded either — the next walk lists again).
        log.info("Remote scan of %s stopped while listing (%d entries so far)",
                 scan_root, len(entries))
        return {"stopped": True}
    walk_failed_dirs = set(walk_failed_dirs)
    # An FTP walk that fell back to LIST for some folders: most servers' LIST
    # hides dot-files and dot-folders that MLSD shows — their absence is no
    # deletion in this walk.
    _hidden_dots = getattr(source, "list_listings", 0) != _lists0
    if walk_completed:
        # A folder that listed EMPTY (no error) although it held tracks is not
        # believed once: it counts as a failed listing (its tracks are kept,
        # it is listed again) until a second walk lists it empty too.
        _stored_dirs: "set[str] | None" = None

        def _holds(key: str) -> bool:
            nonlocal _stored_dirs
            if _stored_dirs is None:
                _stored_dirs = set()
                for _r in existing_map:
                    d = str(PurePosixPath("/" + member_container(_r).lstrip("/")).parent)
                    while d not in _stored_dirs:
                        _stored_dirs.add(d)
                        if d == "/":
                            break
                        d = str(PurePosixPath(d).parent)
            return key in _stored_dirs
        _empty = _walk_plan.unconfirmed_empty(_holds)
        if _empty:
            log.warning("Remote walk of %s: %d folder(s) that held tracks listed empty "
                        "(%s) — kept until a later walk lists them empty again",
                        scan_root, len(_empty), sorted(_empty)[:3])
            walk_failed_dirs |= _empty
    # ``walk_ok`` (strict): a complete walk with zero listing failures.  Ghost
    # cleanup and the enum-sidecar stamp use the finer ``walk_completed`` +
    # ``walk_failed_dirs`` signal (per subtree — see the gates below).
    walk_ok = walk_completed and not walk_failed_dirs
    _giveups: _RemoteGiveUps = archive_skip["giveups"]
    _fetch_failed: dict = archive_skip["fetch_failed"]
    if not walk_completed:
        log.warning(
            "Walk of %s died midway — the %d entries collected are "
            "PARTIAL: ghost cleanup and sidecar updates are disabled "
            "for this scan", scan_root, len(entries),
        )

    # HVSC auto-detect (remote): SID files on this share + no DOCUMENTS path
    # configured → probe up the tree for DOCUMENTS/Songlengths.* and
    # auto-configure (reads the DB through the FileSource).  Once per scan_root
    # per process (remote stat() probes are slow), and never breaks the scan.
    if (getattr(_settings, "hvsc_autodetect", True)
            and scan_root not in _hvsc_probed_roots):
        from soniqboom.core.hvsc import get_hvsc as _get_hvsc
        if (not _get_hvsc().is_configured() or _hvsc_online_only()) and not _hvsc_downloaded():
            try:
                sid_rel_dirs = {
                    str(PurePosixPath("/" + str(fe.path).lstrip("/")).parent)
                    for fe in entries
                    if str(fe.path).lower().endswith(_SID_DETECT_EXTS)
                }
                if sid_rel_dirs:
                    docs = await loop.run_in_executor(
                        None, _detect_hvsc_docs_remote, source, scan_root, sid_rel_dirs,
                    )
                    # Mark probed only AFTER the (slow, network) detection ran —
                    # a transient failure is caught below and leaves the root
                    # un-probed so the next scan retries.
                    _hvsc_probed_roots.add(scan_root)
                    if docs and await _apply_hvsc_autoconfig(docs):
                        batch_state["hvsc_new"] = True
            except Exception:
                log.debug("HVSC remote auto-detect failed", exc_info=True)

    # ── Classify against the store ────────────────────────────────────────
    # (existing_map was built before the walk — see above.)
    to_extract: list = []                          # full extract path
    to_refresh: list[tuple[str, float]] = []       # (track_id, new_mtime)
    seen_rel_paths: set[str] = set()
    new_count = 0                                  # genuinely-new files (not yet in the store)
    held = 0                                       # left alone: earlier scans couldn't store them
    # A same-size file whose coarse LIST date (``DirEntry.coarse``) lies
    # outside its stored time, on a share whose stored times are precise
    # ones: asked ``MDTM`` below before it counts as changed.
    _precise = _stored_times_precise(existing_map, source)
    to_confirm: list = []                          # (entry, stored mtime)
    for fe in entries:
        rel = fe.path  # already root-relative from walk_with_stat
        seen_rel_paths.add(rel)
        existing = existing_map.get(rel)
        res = _coarse_res(fe)
        if existing is None:
            if _giveups.held(rel, fe.size, fe.mtime, res):
                held += 1
                continue
            to_extract.append(fe)
            new_count += 1
            continue
        stored_mtime, stored_size, tid = existing
        if stored_size == fe.size and _listed_time_same(stored_mtime, fe.mtime, res):
            # Genuine match — skip entirely.  The tolerant compare absorbs the
            # MLSD(seconds)↔LIST(minutes) precision gap so a latch transition
            # doesn't re-extract the whole share (see _mtime_matches_tolerant);
            # the old EXACT float equality flipped an entire share (21,197
            # files) to full re-download on any precision shift.  A coarse
            # LIST date is compared at its precision (the minute, or the day
            # for an older file): the stored MLSD time stays, nothing is
            # written — after a restart too (``_listed_time_same``).
            continue
        if (res and _precise and stored_size == fe.size and stored_mtime > 0
                and not is_member_path(rel)):
            # Same size, a LIST date past the stored precise time (and not a
            # whole-hour zone off it): a re-tag, or a date LIST could not
            # print right — MDTM tells (below).
            to_confirm.append((fe, stored_mtime))
            continue
        if stored_size == fe.size and stored_mtime == 0 and fe.mtime > 0:
            # Legacy entry: size matches, mtime never captured.  Bump
            # it without re-downloading so the NEXT scan can skip.
            to_refresh.append((tid, fe.mtime))
            continue
        if _giveups.held(rel, fe.size, fe.mtime, res):
            held += 1                      # its new version couldn't be stored
            continue
        # Drift — re-extract.
        to_extract.append(fe)

    # MDTM (bounded, ``_ask_mdtm``): the same-size files above, then the
    # files a coarse LIST listing found new or changed on such a share — so
    # each is stored with its precise date, the one the next MLSD listing
    # shows (stored with the LIST date, that listing would see a change
    # again and read it, and drop what was made from it, a second time).
    # (Archive members carry their archive's date: ``_list_remote_zip_members``.)
    _ask = [fe for fe, _m in to_confirm]
    if _precise:
        _ask += [fe for fe in to_extract
                 if getattr(fe, "coarse", False) and not is_member_path(fe.path)]
    _dates: dict[str, float] = {}
    if _ask and callable(getattr(source, "mdtm", None)):
        try:
            _dates = await loop.run_in_executor(None, _ask_mdtm, source, _ask, stop)
        except Exception:                                   # noqa: BLE001
            log.debug("MDTM dates of LIST-listed files not read", exc_info=True)
    # Folders of same-size files MDTM did not settle this scan (not asked):
    # the stored time stays and the next fast walk lists them again.
    coarse_dirs: set[str] = set()
    coarse_kept = coarse_same = 0
    for fe, stored_mtime in to_confirm:
        m = _dates.get(fe.path)
        if m is None:
            _cd = str(PurePosixPath(_dirstate.container(str(fe.path))).parent)
            if _cd != "/":
                # (the root has subfolders: fast walks list it anyway, and an
                # unknown root would make the next one a full walk)
                coarse_dirs.add(_cd)
            coarse_kept += 1
            continue
        if m > 0:
            if _mtime_matches_tolerant(stored_mtime, m):
                coarse_same += 1           # the same file: nothing written
                continue
            fe.mtime, fe.coarse, fe.mtime_res = m, False, 0.0
        # (0.0: the server can't tell — the LIST date decides, as on a share
        # without MLSD)
        if _giveups.held(fe.path, fe.size, fe.mtime, _coarse_res(fe)):
            held += 1
            continue
        to_extract.append(fe)
    for fe in to_extract:
        m = _dates.get(fe.path) if getattr(fe, "coarse", False) else None
        if m is not None and m > 0:
            fe.mtime, fe.coarse, fe.mtime_res = m, False, 0.0
    if coarse_same or coarse_kept:
        log.info("Remote scan of %s: %d file(s) listed with LIST and a date past "
                 "their stored one are unchanged by MDTM; %d not asked yet (kept, "
                 "listed again by the next poll)", scan_root, coarse_same, coarse_kept)

    # Ghosts: store paths not seen on the remote → delete after scan.  Keep
    # the rel with each id so ghost cleanup can protect the ones under a
    # subtree whose listing hard-failed (they only LOOK deleted).
    ghost_pairs: list[tuple[str, str]] = [
        (rel, tid) for rel, (_m, _s, tid) in existing_map.items()
        if rel not in seen_rel_paths and tid
        # (the members of an archive this walk could not read are unknown,
        # not gone)
        and not (_fetch_failed and "::" in rel and member_container(rel) in _fetch_failed)
        and not (_hidden_dots and any(p.startswith(".") for p in
                                      member_container(rel).split("/")))
    ]
    if dir_mtime_cap is not None:
        # A fast walk listed only part of the share: a stored path it didn't
        # see is gone only where the folder above it was listed without it.
        ghost_pairs = ([(rel, tid) for rel, tid in ghost_pairs
                        if _walk_plan.confirmed_absent(rel)]
                       if walk_completed else [])
    ghost_ids: list[str] = [tid for _rel, tid in ghost_pairs]
    total = len(to_extract)
    scan_plan = {
        "scan_root":     scan_root,
        "walked":        len(entries),
        "extract":       total,
        "new":           new_count,
        "mtime_refresh": len(to_refresh),
        "skip":          len(entries) - total - len(to_refresh),
        "ghosts":        len(ghost_ids),
        "held":          held,
        # True iff this was a FULL walk that completed and saw real ground
        # truth — i.e. the exact condition under which ghost cleanup is
        # authorized to run below.  The freshness poller stamps its full-walk
        # ceiling clock ONLY on this, never on "a full walk was requested":
        # a deduped/crashed/partial walk must not reset the clock (it ran no
        # cleanup) or ghost cleanup could be deferred indefinitely.
        "full_walk_ok":  (dir_mtime_cap is None and walk_completed
                          and len(entries) > 0),
        # How the walk went: "fast" (folder state) or "full"; listings made,
        # folders pruned / re-listed by rotation.
        "walk": {"mode": "fast" if dir_mtime_cap is not None else "full",
                 **{k: _walk_plan.stats[k] for k in ("listed", "pruned", "rotated")}},
    }
    log.info(
        "Remote scan plan for %s: walked=%d, extract=%d (new=%d), "
        "mtime_refresh=%d, skip=%d, ghosts_to_delete=%d",
        scan_root, scan_plan["walked"], scan_plan["extract"], scan_plan["new"],
        scan_plan["mtime_refresh"], scan_plan["skip"], scan_plan["ghosts"],
    )
    # Self-diagnosing anomaly check: a plan that wants to re-extract most
    # of an ALREADY-INDEXED share almost always means the listing mtimes
    # shifted en masse (MLSD→LIST precision change, server timezone jump)
    # rather than 20k files genuinely changing.  Log the delta histogram
    # so the operator can see the shift instead of a silent full re-download.
    if len(existing_map) > 50 and total > 0.5 * max(1, len(entries)):
        _deltas = Counter()
        for fe in to_extract:
            _ex = existing_map.get(fe.path)
            if _ex and _ex[1] == fe.size and _ex[0] > 0:
                _deltas[int(round(fe.mtime - _ex[0]))] += 1
        if _deltas:
            log.warning(
                "Scan plan for %s wants %d/%d re-extracts of indexed files — "
                "mtime delta histogram (s: count): %s",
                scan_root, total, len(entries),
                dict(_deltas.most_common(8)),
            )

    # What was made from stored files that changed at the source goes before
    # anything reads them again (the extraction below, a play): the remote
    # cache's copies (an archive member's: its archive's), and the renders,
    # transcodes, VU data and waveforms of their tracks — a file replaced in
    # place never plays its old audio.
    changed_rels = [fe.path for fe in to_extract if fe.path in existing_map]
    if changed_rels:
        drop = sorted({member_container(rel) for rel in changed_rels})
        try:
            await loop.run_in_executor(None, cache.forget, scan_root, drop,
                                       "changed at the source")
        except Exception:
            log.debug("dropping changed files' cached copies failed", exc_info=True)
        await _purge_made_from(sorted({existing_map[rel][2] for rel in changed_rels
                                       if existing_map[rel][2]}))

    # Apply mtime-refresh in a single batched store call (no network).
    if to_refresh:
        from soniqboom.core.store import get_store as _gs
        _gs().update_track_fields_batch(
            [(tid, {"mtime": m}) for tid, m in to_refresh]
        )

    # Build remote_paths list (preserving order) for _process_one.
    remote_paths = [fe.path for fe in to_extract]
    # Map path → (size, mtime) so _process_one can stamp meta.mtime from
    # the listing without paying for an extra MDTM round trip.
    entry_stat_map: dict[str, tuple[int, float]] = {
        fe.path: (fe.size, fe.mtime) for fe in to_extract
    }

    # Registration (running=True, _scan_count, _current_remote_dirs)
    # happened in the wrapper BEFORE the walk — here we only add this
    # scan's share of the work to the aggregate total.
    _progress.total += total
    _progress.last_plan = scan_plan
    log.info("Remote scan started: %d files to extract in %s", total, scan_root)

    await upsert_scan_dir(scan_root, network_share_id=share_id, status="ok")
    hash_map = await store_hash_lookups_batch([scan_root])

    store = get_store()
    store.enter_batch_mode()
    batch_state["entered"] = True

    track_buffer: list[Track] = []
    art_buffer: dict[str, str] = {}
    track_count = 0
    changed_ids: set[str] = set()       # tracks this scan added or changed
    # "A scan of this share wrote SIDs whose HVSC join (below) has not run to
    # its end" — set (once) as the first SIDs are written, cleared once the
    # join ran against loaded documents; while set, the next scan joins every
    # SID of the share, so a join that failed or never ran (a stop, a
    # shutdown, documents that couldn't be read) is made up.
    _hvsc_key = _HVSC_PENDING_KEY + scan_root_hash
    try:
        _hvsc_due = bool(store.get_config(_hvsc_key))
    except Exception:                                   # noqa: BLE001
        _hvsc_due = False
    _hvsc_marked = [_hvsc_due]
    try:
        from soniqboom.core.hvsc import get_hvsc as _get_hvsc_cfg
        _hvsc_on = bool(_get_hvsc_cfg().is_configured())
    except Exception:                                   # noqa: BLE001
        _hvsc_on = False
    _gave_up: dict[str, str] = {}       # rel → why this scan could not store it
    _fetched_ok = [0]                   # downloads that worked
    # The share's folder index (``fstree._SCAN_ROOT_FULL_CACHE``: the folder
    # tree, the recursive listings, a share folder's own listing) is patched
    # with what each flush and the ghost purge below wrote — as a local scan's
    # commit patches it — inside a commit window, so listings keep the rows
    # from before a flush until its patch (``fstree.root_commit``).  Without
    # it a change that kept the share's track count (a file re-tagged on the
    # share, or moved: one add, one purge) never reached the index.
    from soniqboom.api.fstree import root_commit as _root_commit
    _browse_added = [0]                 # tracks this scan added (for the disk copy, below)
    _scan_new_ids: set[str] = set()     # … their ids (moved files: ``_hand_over_user_data``)

    async def _flush():
        nonlocal track_buffer, art_buffer
        if not track_buffer:
            return
        # A re-read file whose metadata is unchanged (touched, rewritten
        # identically) only has its mtime / size refreshed — no re-index, not
        # a library change; a changed one keeps its ``added_at`` and duplicate
        # annotation (``_classify_reextract``, as a local scan's commit).
        _old_versions: dict[str, "dict | None"] = {}
        _wrote = [False]                # (an upsert of this flush began)
        with _root_commit({scan_root_hash}):
            try:
                for i in range(0, len(track_buffer), WRITE_CHUNK):
                    touch: list[tuple[str, dict]] = []
                    material: list[dict] = []
                    for td in _track_dicts(track_buffer[i : i + WRITE_CHUNK]):
                        _old, patch = _classify_reextract(store, td)
                        if patch is not None:
                            touch.append((td["id"], patch))
                        else:
                            material.append(td)
                            _old_versions.setdefault(td["id"], _old)
                            if _old is None:
                                _scan_new_ids.add(td["id"])
                    if touch:
                        store.update_track_fields_batch(touch)
                    if material:
                        # A changed file's cached thumbnails were made from its old
                        # cover — dropped before the new full cover below is stored
                        # (they are made again from it when asked for).
                        try:
                            from soniqboom.core import art_cache as _ac
                            await _ac.delete_art_batch([td["id"] for td in material])
                        except Exception:                       # noqa: BLE001
                            log.debug("stale covers not dropped", exc_info=True)
                        _wrote[0] = True
                        await upsert_tracks_batch(material)
                    batch_state["changed"] = batch_state.get("changed", 0) + len(material)
                    batch_state["unchanged"] = batch_state.get("unchanged", 0) + len(touch)
                    changed_ids.update(td["id"] for td in material)
                    if (_hvsc_on and not _hvsc_marked[0]
                            and any(str(td.get("path") or "").lower().endswith(_SID_DETECT_EXTS)
                                    for td in material)):
                        _hvsc_marked[0] = True
                        try:
                            store.set_config(_hvsc_key, True)
                        except Exception:                       # noqa: BLE001
                            log.debug("HVSC join bookkeeping not saved", exc_info=True)
                    await asyncio.sleep(0)
                if _old_versions:
                    _browse_added[0] += sum(1 for o in _old_versions.values() if o is None)
                    await _refresh_browse_after_commit(store, _old_versions)
            except BaseException:
                # Cut short — a cancel (shutdown, the share removed) or a write
                # error, during the writes or their patch: what this flush stored
                # may not be (all) in the share's index.  The index and the
                # on-disk browse copy (checked by count alone at the next boot)
                # are both dropped, so the next listing and the next boot read
                # the store.
                if _wrote[0]:
                    from soniqboom.api.fstree import invalidate_scan_root as _drop_index
                    from soniqboom.core.folder_album import _drop_browse_disk_cache
                    _drop_index(scan_root_hash)
                    _drop_browse_disk_cache()
                raise
        # The full cover of every re-read file that has one is written anew:
        # its thumbnails were made from the old one (a file whose only change
        # is its picture is a "touch" above, not a material change).
        try:
            from soniqboom.core import art_cache as _ac
            await _ac.delete_thumbs_batch(list(art_buffer))
            # (the file's own picture: no longer marked as a copy of its
            # folder's image — ``art_cache.mark_from_folder``)
            await asyncio.to_thread(lambda ids=list(art_buffer): [_ac.unmark_from_folder(i) for i in ids])
        except Exception:                               # noqa: BLE001
            log.debug("stale thumbnails not dropped", exc_info=True)
        await store_full_art_batch(art_buffer)
        track_buffer = []
        art_buffer = {}

    # Sliding-window concurrency for remote downloads + metadata extraction —
    # the local scan path already uses INFLIGHT, but the remote path was
    # strictly serial.  Limit to ``_REMOTE_INFLIGHT`` concurrent transfers
    # so a slow share doesn't get hammered, but still overlap network I/O
    # with metadata extraction.
    #
    # Size the semaphore to follow the share's configured scan budget so
    # raising the slider in the FTP-pool UI actually widens the in-flight
    # download window.  Falls back to a sane default (8) when the pool
    # config / source backend doesn't expose a scan-lane budget.
    try:
        from soniqboom.core.filesource import _resolve_pool_size as _rps
        host = getattr(source, "_host", "")
        port = int(getattr(source, "_port", 0))
        if host and port:
            _max, _min, configured_total, detected = _rps(host, port)
            # Scan workers ≈ configured_total minus the 2 reserved-stream
            # default; clamp to the live effective_max so a server-cap
            # detection doesn't push us above the actual pool ceiling.
            _REMOTE_INFLIGHT = max(2, min(_max, configured_total - 2 or _max))
        else:
            _REMOTE_INFLIGHT = 8
    except Exception:
        _REMOTE_INFLIGHT = 8
    sem = asyncio.Semaphore(_REMOTE_INFLIGHT)
    log.info(
        "Remote scan window: %d concurrent transfers (pool-derived)",
        _REMOTE_INFLIGHT,
    )
    flush_lock = asyncio.Lock()

    # Live concurrency counters — separate from the FTP pool's in_use
    # because the pool tracks borrow scope, but we want to know how
    # many workers are in each phase (download vs extract vs flush).
    # Snapshot logged every 15 s by a background task so the operator
    # can confirm parallelism without running py-spy.
    _phase_counts = {"download": 0, "extract": 0, "flush": 0}
    _phase_lock = threading.Lock()  # cheap — bumped from coroutines only

    async def _phase_logger() -> None:
        """Print pool + per-phase worker stats every 10 s during the
        scan so concurrency can be observed in the log.

        Without this it's hard to tell from a single UI snapshot
        whether the scanner is bottlenecked on download (FTP pool
        saturated, ``in_use=6``) or on extract (workers in
        ProcessPool, ``in_use=0``) or genuinely serialised
        (``in_use=1`` consistently).  First sample at 5 s so the
        operator sees feedback quickly; steady-state at 10 s.
        """
        try:
            await asyncio.sleep(5)
            while True:
                with _phase_lock:
                    phases = dict(_phase_counts)
                try:
                    pool_status = source._pool.status()  # FTP pool only
                    pool_str = (
                        f"pool[in_use={pool_status.get('in_use', '?')}"
                        f" idle={pool_status.get('idle', '?')}"
                        f" max={pool_status.get('max_size', '?')}"
                        f" waiting_scan={pool_status.get('waiting_scan', '?')}"
                        f" waiting_stream={pool_status.get('waiting_stream', '?')}]"
                    )
                except (AttributeError, Exception):
                    pool_str = "pool[n/a]"
                log.info(
                    "scan concurrency: workers[download=%d extract=%d flush=%d]"
                    " window=%d/%d %s  processed=%d/%d",
                    phases["download"], phases["extract"], phases["flush"],
                    _REMOTE_INFLIGHT - sem._value, _REMOTE_INFLIGHT,  # noqa: SLF001
                    pool_str,
                    _progress.processed, _progress.total,
                )
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            return

    # Compiled once.  Mutagen's title-fallback path uses
    # ``tempfile.NamedTemporaryFile`` whose stem is ``tmp[8 alnum]``;
    # observing that title means extract() FAILED and the fallback
    # kicked in — a definitive partial-fetch undershoot signal that
    # doesn't depend on guessing what "looks like" the filename stem.
    import re as _re_inc
    _TEMPFILE_TITLE_RE = _re_inc.compile(r"^tmp[a-zA-Z0-9_]{6,12}$")

    def _extract_looks_incomplete(meta, remote_path: str) -> bool:
        """Heuristic: did a partial fetch under-shoot the budget?

        Three signals, any of which means "the bytes we got weren't
        enough to read the tag block":

        1. ``meta.title`` matches ``tmp[alnum]+`` — that's mutagen's
           internal tempfile basename leaking through because the
           real tag parse failed and ``extract()`` fell back to
           ``path.stem``.  Definitive: a real song will never be
           titled that.

        2. ``meta.title`` equals the REMOTE-side filename stem
           combined with ``duration == 0`` — weaker signal but
           catches the case where mutagen returned cleanly but
           with no useful data.

        3. ``meta.title`` empty AND ``duration == 0`` — same idea.

        Only consulted on the partial-fetch path; a successful full
        fetch with the same minimal data means the source really has
        no tags, which is not a failure.
        """
        if _TEMPFILE_TITLE_RE.match(meta.title or ""):
            return True
        stem = os.path.splitext(os.path.basename(remote_path))[0]
        title_missing = (not meta.title) or (meta.title == stem)
        duration_missing = (meta.duration or 0) == 0
        return title_missing and duration_missing

    # Growing-budget escalation ladder.  We start at ``HEADER_BUDGET[ext]``
    # and on insufficient-data we step UP rather than jumping to a full
    # fetch.  4× the base is enough for the long-tail of Hi-Res FLACs
    # with 1–3 MB embedded cover art; anything past that is almost
    # certainly multi-MB art for which the full fetch wins anyway.
    from soniqboom.core.metadata import HEADER_BUDGET_MULTIPLIERS
    _GROWING_BUDGET_MULTIPLIERS = HEADER_BUDGET_MULTIPLIERS
    # The ladder stage of an MP4 file's front + ``moov`` index (see below).
    _MP4_INDEX_STAGE = -1

    async def _fetch_zip_member(remote_path: str) -> bytes:
        """Fetch one member of a remote archive (.zip/.lha/.lzh): download the
        outer archive via the local remote-cache (once per archive), then
        extract the member.  ``remote_path`` is ``<archive_rel>::<member>``."""
        arc_rel, member = split_member(remote_path) or remote_path.split("::", 1)

        def _read() -> bytes:
            from soniqboom.core.remote_cache import get_cache
            # Fetch errors (network) propagate as-is; a member that fails
            # to read out of the LOCAL archive copy is a permanent defect
            # of the archive and gets the distinctive wrapper type.
            # Members inherit the OUTER archive's listing size — use it to
            # drop a stale cached archive before extracting from it.
            arc_size = entry_stat_map.get(remote_path, (0, 0.0))[0]
            get_cache().validate_size(scan_root, arc_rel, arc_size)
            local_archive = get_cache().fetch(scan_root, arc_rel, source,
                                              lane="scan")
            # Memoize (per archive) whether this is a PC program bundle — a
            # DOS ``MZ`` .exe/.com in the module's own directory.  Computed
            # here where the archive is already local: one raw-namelist scan
            # per archive, not per member.  _process_one reads it to veto a
            # lenient uade admit for a PC data payload (e.g. a demo's X.dat
            # that matched PaulRobotham purely by extension).
            _pc_key = _pc_memo_key(remote_path)
            if _pc_key not in _arc_pc_exe:
                _arc_pc_exe[_pc_key] = archive.has_dos_executable(
                    local_archive, _pc_key[1])
            try:
                return archive.read_member(local_archive, member)
            except Exception as exc:
                raise _PermanentMemberError(str(exc)) from exc

        return await _unless_stopped(loop.run_in_executor(None, _read), stop)

    async def _fetch_partial(remote_path: str, budget: int) -> bytes:
        """One stage of partial fetch.  Logs the actual bytes returned
        so the operator can see whether the file was smaller than the
        budget (early-EOF) or the server delivered the full request.
        """
        if is_member_path(remote_path):        # ZIP member — fetch the whole member
            return await _fetch_zip_member(remote_path)
        return await _unless_stopped(loop.run_in_executor(
            None, lambda: source.read_partial(
                remote_path, budget, lane="scan",
            ),
        ), stop)

    async def _fetch_full(remote_path: str) -> bytes:
        if is_member_path(remote_path):
            return await _fetch_zip_member(remote_path)
        return await _unless_stopped(loop.run_in_executor(
            None, lambda: source.read_file(remote_path, lane="scan"),
        ), stop)

    async def _fix_window_length(meta, remote_path: str, head: bytes, size: int) -> None:
        """Replace ``meta.duration`` when the front window ``head`` of a
        ``size``-byte file capped it (``core/partial_length.py``): an MP3
        without a frame count is re-computed from the listing size and the
        ID3v2 tag size; a WAV the length of its data chunk as long as the
        file is (``metadata.wav_window_length``); an Ogg Vorbis / Opus file
        gets the length of its
        last page, read from its end (``OGG_TAIL`` bytes) — not from a
        source without real range reads (its ``read_at`` reads the whole
        file).  When that end read fails the window length is kept, logged,
        and the root's length backfill is due again
        (``partial_length.note_pending``).  A result over
        ``partial_length._MAX_LENGTH_S`` is not believed."""
        from soniqboom.core import partial_length as _pl
        from soniqboom.core.tag_window import supports_ranges
        ext = os.path.splitext(remote_path.lower())[1]
        if ext == _pl.MP3_EXT:
            full = _pl.mp3_length(head, size, meta.duration or 0, meta.bitrate or 0)
        elif ext == ".wav":
            from soniqboom.core.metadata import wav_window_length
            full = wav_window_length(head, size)
        elif ext in _pl.OGG_EXTS and supports_ranges(source):
            off = max(0, size - _pl.OGG_TAIL)
            try:
                tail = await loop.run_in_executor(
                    None, lambda: source.read_at(remote_path, off, _pl.OGG_TAIL, lane="scan"))
            except Exception as exc:                    # noqa: BLE001
                log.warning("Length of %s: reading its end failed (%s) — keeping the "
                            "length of its first %d KB until the length backfill "
                            "reads it", remote_path, exc, len(head) // 1024)
                _pl.note_pending(scan_root_hash)
                return
            full = _pl.ogg_length(head, tail)
            if full is None:
                log.debug("Length of %s: no Vorbis / Opus end page — keeping the "
                          "window length", remote_path)
        else:
            return
        if full and (meta.duration or 0) < full <= _pl._MAX_LENGTH_S:
            meta.duration = full

    # One-way latch flipped when the extraction is given up: remaining
    # queued tasks must not keep DOWNLOADING files nobody can extract
    # (pre-fix, ~19K orphaned siblings pulled 22 GB of archives against
    # a broken pool).  List-wrapped so the closure can assign it.
    _pool_dead = [False]
    # The extraction pool, on the scan pools' recovery machinery.
    extractor = _RemoteExtractRun(SCAN_WORKERS, executor, f" while scanning {scan_root}",
                                  stop=stop)
    # Sidecar bookkeeping: archives that produced at least one indexed
    # track this scan, and archives whose member fetches failed (the
    # latter must never be barren-marked off a transient outage).
    _indexed_arcs: set[str] = set()
    _failed_fetch_arcs: set[str] = set()
    # Per-(archive, member-dir) "is this a PC program bundle (holds a DOS MZ
    # .exe/.com in that dir)?" memo, populated in _fetch_zip_member (where the
    # archive is already local) and read in _process_one to veto a lenient
    # uade admit for a PC data payload misindexed by extension (e.g. a demo's
    # X.dat).  Keyed by member dir — see _pc_memo_key — so a DOS tool in one
    # subfolder can't taint modules in a sibling subfolder.
    _arc_pc_exe: dict[tuple[str, str], bool] = {}

    async def _process_one(remote_path: str) -> None:
        nonlocal track_count
        if stop:
            return                              # (Settings › Stop: not read this time)
        if _pool_dead[0]:
            _progress.errors += 1
            _progress.processed += 1
            return
        # Honour the pause flag BEFORE acquiring the semaphore so a
        # paused scan doesn't tie up the in-flight window with workers
        # parked on the gate — let other slots stay free for any
        # higher-priority work that comes in.
        await _await_resume()
        async with sem:
            # Re-check after sem acquisition: a pause could have been
            # requested while we were queueing.  Cheap; resumes
            # instantly when running.
            await _await_resume()
            if stop:
                return
            # Decide the fetch strategy based on extension + listing size.
            #   * ``HEADER_BUDGET[ext] is None`` → must fetch full.
            #   * File smaller than ~2× base budget → cheaper to fetch
            #     full (ABOR overhead exceeds the bytes saved).
            #   * Else → growing partial: try base budget, then 4×,
            #     then full.  Each stage extracts and re-checks the
            #     "looks incomplete" heuristic; we only escalate if
            #     the current stage's bytes didn't satisfy mutagen.
            from soniqboom.core.metadata import HEADER_BUDGET as _HB
            from soniqboom.core import tag_window as _tw
            ext = os.path.splitext(remote_path.lower())[1]
            base_budget = _HB.get(ext)
            listing_size = entry_stat_map.get(remote_path, (0, 0.0))[0]

            track_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scan_root}:{remote_path}"))
            parent_dir = str(PurePosixPath(remote_path).parent) if "/" in remote_path else scan_root

            # Build the budget ladder: a list of (label, budget_bytes
            # or None) to try in order.  ``None`` budget = full fetch.
            stages: list[tuple[str, int | None]] = []
            _member = is_member_path(remote_path)
            if _member:
                # Archive members have NO partial path: _fetch_partial
                # short-circuits to _fetch_zip_member, so every ladder
                # stage performed the identical full member read — and a
                # permanent zipfile error (bad CRC, unsupported
                # compression method, name-vs-header mismatch) was
                # "escalated" through three identical attempts, each able
                # to re-trigger a full archive download under cache
                # pressure.  One stage, one verdict.
                stages.append(("full", None))
            elif (ext in _tw.MP4_EXTS and _tw.supports_ranges(source)
                  and listing_size > 2 * _tw.MP4_FRONT):
                # MP4 / M4A (2.1.2): the tags, length, codec and cover all
                # sit in the ``moov`` index, at the start or the end of the
                # file — fetch the front and the index (``tag_window
                # .mp4_window``), not the audio.  Before, every .m4a was
                # downloaded whole (no front window works: the index may be
                # at the end).  Measured on a simulated link (suite FTP
                # server behind a delay proxy), an 8 MB AAC file with a
                # 289 KB cover: 8.07 MB → 0.33–0.40 MB per file, 100 →
                # 24–29 ms on a 1 ms LAN and 3.16 → 0.85 s at 60 ms, with
                # the same title / artist / album / length / cover.  An
                # unexpected layout (``mp4_window`` → None) or a window
                # that reads as incomplete falls back to the whole file.
                stages.append(("index", _MP4_INDEX_STAGE))
                stages.append(("full", None))
            elif base_budget is None or (listing_size and listing_size <= base_budget * 2):
                stages.append(("full", None))
            else:
                for mult in _GROWING_BUDGET_MULTIPLIERS:
                    b = base_budget * mult
                    if listing_size and b >= listing_size:
                        # No point fetching more than the file size — promote
                        # this stage straight to full so we benefit from the
                        # simpler RETR (no ABOR dance).
                        stages.append(("full", None))
                        break
                    stages.append((f"{b//1024}KB", b))
                else:
                    stages.append(("full", None))

            file_data: bytes | None = None
            result = None
            was_partial = False
            for stage_idx, (label, stage_budget) in enumerate(stages):
                if stop:
                    return                      # (stopped: no bigger fetch starts)
                with _phase_lock:
                    _phase_counts["download"] += 1
                try:
                    if stage_budget is None:
                        file_data = await _fetch_full(remote_path)
                        was_partial = False
                    elif stage_budget == _MP4_INDEX_STAGE:
                        file_data = await _unless_stopped(loop.run_in_executor(
                            None, lambda: _tw.mp4_window(
                                source, remote_path, listing_size, lane="scan")), stop)
                        if file_data is None:
                            log.debug("No MP4 index window for %s — fetching it whole",
                                      remote_path)
                            with _phase_lock:
                                _phase_counts["download"] -= 1
                            continue
                        was_partial = True
                    else:
                        file_data = await _fetch_partial(remote_path, stage_budget)
                        was_partial = True
                except Exception as exc:
                    with _phase_lock:
                        _phase_counts["download"] -= 1
                    # If a PARTIAL fetch fails (e.g. ABOR glitch), step
                    # to the next stage — don't drop the file.  If the
                    # FULL fetch fails, or the server refuses the file
                    # (it would at every stage), we're out of options.
                    _refused = is_permanent_fetch_error(exc)
                    if stage_budget is None or _refused:
                        log.error("Download failed %s: %s", remote_path, exc)
                        if _member and not isinstance(exc, _PermanentMemberError):
                            # Network failure — shield this archive from
                            # barren marking.  Permanent member defects
                            # deliberately stay eligible: an archive whose
                            # every member is unreadable IS barren.
                            _failed_fetch_arcs.add(member_container(remote_path))
                        _gave_up[remote_path] = (
                            "fetch" if _refused or isinstance(exc, _PermanentMemberError)
                            else "transient")
                        _progress.errors += 1
                        _progress.processed += 1
                        if on_progress and (
                            _progress.processed % PROGRESS_EVERY == 0
                            or _progress.processed == total
                        ):
                            await on_progress(_progress)
                        return
                    log.warning(
                        "Partial fetch %s failed for %s: %s — escalating",
                        label, remote_path, exc,
                    )
                    continue
                with _phase_lock:
                    _phase_counts["download"] -= 1
                    _phase_counts["extract"] += 1
                _fetched_ok[0] += 1
                try:
                    _pc_arc = (
                        _arc_pc_exe.get(_pc_memo_key(remote_path), False)
                        if _member else False
                    )
                    _, result, _, _ = await extractor.call(
                        file_data, remote_path, track_id, _pc_arc,
                    )
                except BrokenExecutor:
                    if stop:
                        return                  # (Settings › Stop ended the extraction)
                    # The extraction was given up (``_RemoteExtractRun``:
                    # pools that kept dying, a stop) — a pool that dies is
                    # replaced, and a file that kills or hangs its worker is
                    # the only one lost.  Flip the latch so queued siblings
                    # stop downloading, count this file as errored, and let
                    # the scan drain to a clean, retriggerable completion.
                    if not _pool_dead[0]:
                        _pool_dead[0] = True
                        log.error(
                            "Extraction pool for %s died — aborting the "
                            "remaining files of this scan (re-Index the "
                            "share to retry)", scan_root,
                        )
                    _progress.errors += 1
                    _progress.processed += 1
                    return
                finally:
                    with _phase_lock:
                        _phase_counts["extract"] -= 1
                # Was that stage's data enough?  Only escalate on
                # PARTIAL fetches — a full fetch that returns minimal
                # data is the source's real metadata, not under-shoot.  A file
                # that killed or hung its worker alone (``_Culprit``) stops
                # here too: more bytes would only run it again.
                # (a libopenmpt refusal of a front window judged a part of
                # the module: the bigger fetch is tried)
                if not was_partial or isinstance(result, _Culprit) or (
                        _not_playable_here(result) and not _window_refusal(result)):
                    break
                bad = isinstance(result, str) or (
                    not isinstance(result, str)
                    and _extract_looks_incomplete(result, remote_path)
                )
                if not bad:
                    break
                # Escalate to next stage if any, else give up.
                if stage_idx < len(stages) - 1:
                    next_label = stages[stage_idx + 1][0]
                    log.info(
                        "Partial fetch %s insufficient for %s — escalating to %s",
                        label, remote_path, next_label,
                    )

            if _not_playable_here(result):
                log.debug("Skipped %s: %s", remote_path, result)
                _gave_up[remote_path] = "error"     # (waits like a refused file; no error)
            elif isinstance(result, str):
                log.error("Metadata error %s: %s", remote_path, result)
                _progress.errors += 1
                _gave_up[remote_path] = "crash" if isinstance(result, _Culprit) else "error"
            else:
                meta: TrackMeta = result
                meta.path = f"{scan_root}:{remote_path}"
                if was_partial and meta.file_md5:
                    # A partial fetch that parsed "complete enough" still
                    # hashed TRUNCATED bytes — that md5 would be a
                    # permanently wrong Modland join key.  Only full
                    # fetches may carry one; the lazy scene-apply path
                    # simply skips tracks without an md5.
                    meta.file_md5 = None
                # Stamp mtime + file_size from the directory listing.
                # Without this, the NEXT scan would see ``stored mtime
                # == 0`` and re-extract every file, defeating the
                # whole point of the mtime-skip optimisation.  Listing
                # values are canonical (MLSD response) and don't drift
                # between the directory call and the per-file fetch.
                listing_size, listing_mtime = entry_stat_map.get(
                    remote_path, (0, 0.0),
                )
                if listing_mtime > 0:
                    meta.mtime = listing_mtime
                if listing_size > 0:
                    meta.file_size = listing_size
                if was_partial and file_data is not None and listing_size > len(file_data):
                    # A length mutagen measured over the front window only
                    # (CBR MP3, Ogg) becomes the whole file's.
                    await _fix_window_length(meta, remote_path, file_data, listing_size)
                if (was_partial and listing_size > 0 and (meta.duration or 0) > 0
                        and size_rate_format(meta.format)):
                    # These formats' bitrate is the file's size over its length
                    # (``metadata``: FLAC, ALAC, WMA Lossless, WavPack / APE /
                    # TTA) — the fetched window's size isn't the file's.
                    meta.bitrate = int(listing_size * 8 / meta.duration)
                if parent_dir not in hash_map:
                    new_hashes = await store_hash_lookups_batch([parent_dir])
                    hash_map.update(new_hashes)
                track, raw_art = _build_track(meta, scan_root, parent_dir, hash_map)
                if not track:
                    _gave_up[remote_path] = "unstorable"
                if track:
                    if _member:
                        _indexed_arcs.add(member_container(remote_path))
                    # Serialise buffer growth + flush so two concurrent
                    # workers can't both observe ``len(track_buffer) ==
                    # WRITE_BATCH`` and double-flush the same chunk.
                    async with flush_lock:
                        track_buffer.append(track)
                        if raw_art:
                            art_buffer[track.id] = raw_art
                        track_count += 1
                        if len(track_buffer) >= WRITE_BATCH:
                            await _flush()

            _progress.processed += 1
            _progress.current_file = PurePosixPath(remote_path).name
            if on_progress and (
                _progress.processed % PROGRESS_EVERY == 0
                or _progress.processed == total
            ):
                await on_progress(_progress)

    # Kick off the phase-logger so we get periodic concurrency stats
    # in the log while the gather runs.  Cancel + await on exit so a
    # dangling task doesn't leak across scans.
    _phase_task = asyncio.create_task(_phase_logger(), name="scan.phase_logger")

    # Warm the shared folder-art cache for every unique parent
    # directory observed in the walk.  Runs CONCURRENTLY with the
    # main extract gather so we overlap idle FTP slots (a 1000-track
    # album walks one dir and produces one prefetch task, while the
    # extract loop saturates the pool with 1000 file fetches).
    # Bounded to a small in-flight window so we don't compete too
    # hard with the extract path for pool slots.
    #
    # DETACHED — we do NOT await this in the scan's finally block.
    # Reason: large shares can have thousands of dirs, and prefetching
    # all of them takes minutes.  Earlier code awaited with a 60 s
    # timeout, which blocked the scan-complete WebSocket broadcast
    # for 60 s on every re-index of a large share (observed on the
    # "Anime Music" share).  The prefetch is best-effort cache
    # warming; the scan should report "complete" as soon as the
    # extract work is done.  The prefetch task continues in the
    # background; if it's still running when the next scan starts,
    # both run in parallel (bounded by per-task semaphores) and the
    # cache writes are idempotent.
    #
    # We register the task in a module-level set so it isn't garbage-
    # collected while still running (asyncio holds only a weak ref to
    # tasks created by create_task).  The done_callback discards on
    # completion and logs at INFO so the stats land in the log.
    _art_task = None
    if entries:
        _art_task = asyncio.create_task(
            _prefetch_folder_art_remote(scan_root, source, entries),
            name=f"scan.art_prefetch[{scan_root}]",
        )
        _art_prefetch_tasks.add(_art_task)
        _art_task.add_done_callback(_art_prefetch_done)
    try:
        # return_exceptions so one dying task can't detach its ~20K
        # siblings from the coroutine (the pre-fix failure mode: the
        # first BrokenProcessPool killed the gather + this coroutine
        # while every sibling kept downloading archives nobody could
        # extract).  Individual failures are counted per-file inside
        # _process_one; anything that still leaks out is summarised.
        results = await asyncio.gather(
            *(_process_one(p) for p in remote_paths),
            return_exceptions=True,
        )
        leaked = [r for r in results if isinstance(r, BaseException)
                  and not isinstance(r, _ScanStopped)]
        if leaked:
            log.error(
                "Remote scan %s: %d file task(s) raised unexpectedly; "
                "first: %r", scan_root, len(leaked), leaked[0],
            )
        await extractor.finish()
    finally:
        extractor.abort()
        if extractor.executor is not executor:
            _release_pool(extractor.executor)       # a replacement (the wrapper ends the first)
        _phase_task.cancel()
        try:
            await _phase_task
        except (asyncio.CancelledError, Exception):
            pass
        if stop and _art_task is not None and not _art_task.done():
            _art_task.cancel()                  # (stopped: no more folder-cover downloads)

    await _flush()
    await _async_exit_batch_mode(store)
    batch_state["entered"] = False

    # HVSC: apply per-tune durations + STIL to SID tracks now they're indexed —
    # a main-process join keyed on the cached ``sid_md5`` (worker processes run
    # an unconfigured HVSC singleton).  Only the SIDs this scan added or
    # changed (an unchanged one already has its data) — every SID of the
    # share while an earlier scan's join didn't finish (``_hvsc_key``), every
    # SID of the library when this scan configured HVSC.  The mark goes only
    # once a join ran to its end with documents to join against.
    try:
        from soniqboom.core.hvsc import get_hvsc
        hvsc_new = bool(batch_state.get("hvsc_new"))
        _sid_changed = {t for t in changed_ids
                        if str((store._tracks.get(t) or {}).get("path") or "")
                        .lower().endswith(_SID_DETECT_EXTS)}
        _hv = get_hvsc()
        if _hv.is_configured() and (hvsc_new or _sid_changed or _hvsc_due):
            from soniqboom.core.hvsc_apply import apply_hvsc_to_library
            ids = (None if hvsc_new else
                   set(store.get_track_ids_for_scan_root(scan_root_hash)) if _hvsc_due
                   else _sid_changed)
            await apply_hvsc_to_library(reload=False, ids=ids)
            # (no documents loaded — unreadable for now: the mark stays)
            if getattr(_hv, "_songlengths", None) != {} and _hvsc_marked[0]:
                store.delete_config(_hvsc_key)
        elif _hvsc_due and not _hv.is_configured():
            store.delete_config(_hvsc_key)          # (HVSC was switched off)
    except Exception:
        log.debug("HVSC post-scan apply failed (remote) — its SIDs are joined by "
                  "the next scan", exc_info=True)

    # Ghost-track cleanup: any track in the store under this scan_root
    # whose path didn't appear in the live walk is a file that was
    # deleted (or moved out from under us) on the remote since the last
    # index.  Drop them so they don't show up in the library forever as
    # "phantom" entries that fail to play.
    #
    # SAFETY: only purge when the walk produced AT LEAST ONE entry.
    # An empty entries list usually means the share is unreachable
    # mid-scan (auth expired, FTP server bounced) and we'd otherwise
    # nuke the entire share's tracks.  ``len(entries) > 0`` is the
    # signal that we're looking at real ground truth, not a network
    # failure.
    #
    # SAFETY 2 (QA 2026-07-02): NEVER purge an UNVISITED path on a capped
    # walk.  A ``dir_mtime_cap`` walk PRUNES unchanged subtrees — their
    # files are absent from ``entries`` because they weren't visited, not
    # because they were deleted.  The production log showed capped freshness
    # polls planning ghosts_to_delete=44,792 on a healthy share; only
    # the scan crashing first prevented a mass index wipe.  A capped walk's
    # ``ghost_pairs`` are therefore narrowed to SAFETY 5's confirmed ones
    # above (before the plan was built); everything else waits for a full
    # walk (manual re-index, cold start, drift sweep every 5th poll).
    # SAFETY 3: a walk that DIED midway (``walk_completed`` False) returned
    # PARTIAL entries of unknown shape — skip entirely, same as the cap.
    # SAFETY 4 (per-subtree): a walk that completed but had per-directory
    # listing failures is trustworthy EXCEPT under the failed subtrees.  We
    # purge the ghosts that are NOT under any ``walk_failed_dirs`` path and
    # protect the rest — so one reliably-failing directory (a permission-
    # denied subdir, a symlink that 550s on LIST, a load-shed borrow timeout)
    # can no longer disable ghost cleanup for the WHOLE share indefinitely.
    # SAFETY 5 (fast walks): ``ghost_pairs`` holds only paths whose folder
    # (or an ancestor) this walk LISTED without them (``confirmed_absent``)
    # — a pruned folder's files are never candidates, and an empty listing
    # never confirms anything.  SAFETY 1 (entries > 0) applies to them too.
    if ghost_ids and len(entries) > 0 and not walk_completed:
        log.info(
            "Ghost cleanup for %s skipped (partial walk): %d absent path(s) are "
            "unverified (next clean full walk decides)", scan_root, len(ghost_ids),
        )
    elif ghost_ids and stop:
        # SAFETY 6 (Settings › Stop): a stopped scan purges nothing.
        log.info("Ghost cleanup for %s skipped (scan stopped): %d absent path(s) are "
                 "left for the next scan", scan_root, len(ghost_ids))
    _browse_removed = 0                 # tracks this scan's ghost purge removed
    if ghost_ids and len(entries) > 0 and walk_completed and not stop:
        if walk_failed_dirs:
            purge_ids = [tid for rel, tid in ghost_pairs
                         if not _rel_under_any_dir(rel, walk_failed_dirs)]
            protected = len(ghost_ids) - len(purge_ids)
        else:
            purge_ids = ghost_ids
            protected = 0
        try:
            if purge_ids and _scan_new_ids:
                # Files moved / renamed on the share: the same file under a
                # new path (``track_moves.match_moves``) keeps its user data.
                from soniqboom.core import track_moves as _tm
                _olds = {t: store._tracks[t] for t in purge_ids if t in store._tracks}
                _news = {t: store._tracks[t] for t in _scan_new_ids if t in store._tracks}
                if len(_olds) + len(_news) > 5000:          # (reads only: off the loop)
                    _moved = await asyncio.to_thread(_tm.match_moves, _olds, _news)
                else:
                    _moved = _tm.match_moves(_olds, _news)
                if _moved:
                    await _hand_over_user_data(_moved, f"Scan of {scan_root}")
                    _scan_new_ids.difference_update(_moved.values())
            if purge_ids:
                await _carry_renamed_members(purge_ids)
                await _carry_healed_smb_paths(scan_root, ghost_pairs, set(purge_ids),
                                              seen_rel_paths)
            # (Their rows as stored: the folder index's patch takes them out.)
            _gone = {tid: store._tracks.get(tid) for tid in purge_ids}
            if _browse_added[0] and _browse_added[0] == sum(
                    1 for t in _gone.values() if t is not None):
                # (This purge brings the count back to where the on-disk
                # browse copy has it — a move: drop that copy first, so no
                # crash between the delete and the check below restores it.)
                from soniqboom.core.folder_album import _drop_browse_disk_cache
                _drop_browse_disk_cache()
            with _root_commit({scan_root_hash}):
                removed = await delete_track_ids(purge_ids) if purge_ids else 0
                if purge_ids:
                    await _refresh_browse_after_commit(store, _gone)
            _browse_removed = removed
            batch_state["changed"] = batch_state.get("changed", 0) + removed
            if purge_ids:
                # … and their copies in the remote cache (an archive member's:
                # only once no stored member of that archive is left).
                gone = set(purge_ids)
                gone_rels = [rel for rel, tid in ghost_pairs if tid in gone]
                kept_arcs = {member_container(rel) for rel, (_m, _s, tid) in existing_map.items()
                             if "::" in rel and tid not in gone}
                drop = sorted({member_container(r) for r in gone_rels} - kept_arcs)
                try:
                    await loop.run_in_executor(None, cache.forget, scan_root, drop,
                                               "removed at the source")
                except Exception:
                    log.debug("dropping removed files' cached copies failed", exc_info=True)
            log.info(
                "Ghost cleanup for %s: removed %d track(s) whose remote "
                "files no longer exist%s",
                scan_root, removed,
                (f" ({protected} under failed subtree(s) protected)"
                 if protected else ""),
            )
        except Exception as exc:
            log.warning("Ghost cleanup for %s failed: %s", scan_root, exc)

    # The share added again under another address (or a removed one's files
    # found here): its new rows take the old address's user data
    # (``_rerooted_moves``).
    try:
        _rows_new = ({t: store._tracks[t] for t in _scan_new_ids if t in store._tracks}
                     if _scan_new_ids and _rerooted_sources(store, scan_root) else {})
        await _rerooted_moves(store, scan_root, _rows_new)
    except Exception:                                   # noqa: BLE001 — never fails the scan
        log.warning("Handing user data over from another address of %s failed", scan_root,
                    exc_info=True)

    # A scan that added as many tracks as it purged (a move: the add in a
    # flush, the purge above) leaves the share's count as it was, so the
    # on-disk browse copy — checked by count alone at the next boot — would
    # bring the rows from before it back: drop it, as a same-count commit does
    # (each patch above saw only one half).
    if _browse_added[0] and _browse_added[0] == _browse_removed:
        from soniqboom.core.folder_album import _drop_browse_disk_cache
        _drop_browse_disk_cache()

    # The walk's folder listings become the state the next fast walk prunes
    # by — only now that its changes are stored.  A folder whose new or
    # changed files are not in the store (download / extraction failed) stays
    # unknown, so the next fast walk lists it again.
    _new_unstored = 0
    # A passing download failure counts against its file only while the
    # share otherwise works: other downloads of this scan did, or the walk
    # listed every folder and only a few files failed (not an outage).
    _n_transient = (sum(1 for k in _gave_up.values() if k == "transient")
                    + sum(1 for w, _s, _m in _fetch_failed.values() if w == ""))
    _transient_counts = _fetched_ok[0] > 0 or (walk_ok and _n_transient <= 3)
    try:
        _unstored = set()
        if to_extract:
            _want = {str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scan_root}:{fe.path}")): fe
                     for fe in to_extract}
            _have = {r.get("id"): r for r in store.get_tracks_batch(list(_want)) if r}
            for _tid, fe in _want.items():
                r = _have.get(_tid)
                if r is None or not _mtime_matches_tolerant(
                        float(r.get("mtime", 0) or 0), fe.mtime):
                    _unstored.add(str(PurePosixPath(
                        _dirstate.container(str(fe.path))).parent))
                    if fe.path not in existing_map:
                        _new_unstored += 1
                    kind = _gave_up.get(fe.path)
                    if kind and (kind != "transient" or _transient_counts):
                        _giveups.fail(fe.path, fe.size, fe.mtime, kind,
                                      _coarse_res(fe))
                else:
                    _giveups.settle(fe.path)
        # Archives: one the server refuses / that can't be opened waits like
        # a file; one read this walk is settled.
        _arc_res = archive_skip.get("res") or {}
        for _arc, (_why, _sz, _mt) in _fetch_failed.items():
            if _why in ("fetch", "unreadable"):
                _giveups.fail(_arc, _sz, _mt, _why, _arc_res.get(_arc, 0.0))
            elif _why == "" and _transient_counts:
                _giveups.fail(_arc, _sz, _mt, "transient", _arc_res.get(_arc, 0.0))
            if _why != "held":
                _unstored.add(str(PurePosixPath(_arc).parent))
        for _arc in enum_report:
            _giveups.settle(_arc)
        if dir_mtime_cap is None and walk_ok and entries:
            _giveups.prune(seen_rel_paths | set(_fetch_failed) | set(enum_report))
        _giveups.save(store)
        _walk_plan.finish(forget=_unstored | coarse_dirs)
        if _unstored:
            log.info("Folder state of %s: %d folder(s) with files not stored are "
                     "listed again by the next poll", scan_root, len(_unstored))
    except Exception:                                       # noqa: BLE001
        log.warning("Recording the folder state of %s failed", scan_root, exc_info=True)

    await upsert_scan_dir(scan_root, track_count_val=track_count,
                          network_share_id=share_id, status="ok")

    # Fold this scan's enumeration results into the archive sidecar:
    # newly-confirmed barren archives get remembered, revived ones get
    # unmarked, and a completed FULL walk stamps the schema fingerprint
    # (re-enabling store-synthesis after an upgrade's deep pass).
    # Skipped when the pool died mid-scan — members never got their
    # extraction attempt, so a "barren" verdict would be wrong, and the
    # deep pass must rerun.  ``known_archives`` counts as indexed: an
    # unchanged archive re-enumerated by the deep pass has its members
    # SKIPPED by classification, not re-indexed — it is not barren.
    # walk_completed gate: a walk that died enumerated who-knows-what —
    # neither barren verdicts nor the "deep pass done" schema stamp are valid.
    # A walk whose listing failed for some folders vouches for the rest: the
    # stamp names those folders (``schema_pending``), and only the archives
    # below them are enumerated again — one unreadable folder (``#recycle``,
    # ``lost+found``) no longer costs the whole share its archive skip.
    # ``entries`` must also be non-empty for the stamp: a full walk that
    # found nothing (share unreachable at connect) proved nothing.
    if ((enum_report or dir_mtime_cap is None)
            and walk_completed and not _pool_dead[0] and not stop):
        try:
            _upd = _ft.partial(
                _update_enum_sidecar, scan_root,
                enum_report=dict(enum_report),
                indexed_arcs=_indexed_arcs | set(known_archives),
                failed_fetch_arcs=set(_failed_fetch_arcs) | set(_fetch_failed),
                stamp_schema=(dir_mtime_cap is None and len(entries) > 0),
                schema_pending=sorted(walk_failed_dirs),
            )
            await loop.run_in_executor(None, _upd)
        except Exception:
            log.debug("archive-enum sidecar update failed", exc_info=True)

    # De-registration, the final progress broadcast, and executor
    # shutdown all live in start_remote_scan's ``finally`` — they must
    # run on the abort path too, not just here on success.
    log.info("Remote scan complete: %d tracks from %s", track_count, scan_root)
    # What the store took: tracks added, changed or removed, and re-read files
    # found unchanged (their mtime refreshed only).
    scan_plan["changed"] = batch_state.get("changed", 0)
    scan_plan["unchanged_rereads"] = batch_state.get("unchanged", 0)
    # New = new files now in the library: one that could not be stored is no
    # new track (no "new tracks" notice, no faster polling for it).
    scan_plan["new"] = max(0, scan_plan["new"] - _new_unstored)
    if stop:
        scan_plan["stopped"] = True
        scan_plan["full_walk_ok"] = False       # (no ghost cleanup ran)
    # Hand this scan's own plan back to the wrapper (and thence to the
    # freshness poller) so cadence/toast never read the racy global.
    return scan_plan


# ── Drill-down freshness ──────────────────────────────────────────────────────

@_library_wide
async def refresh_subtree_under_root(
    root: str, subdir: str, max_files: int = 5000,
) -> dict:
    """Freshness pass for ONE folder subtree under an EXISTING scan root.

    The redesign the disabled drill-down refresh was waiting for: unlike
    ``start_scan([subdir])`` this never calls ``upsert_scan_dir`` (so browsed
    folders don't appear as top-level roots) and every track keeps its
    attribution to *root*.  New and changed files are extracted and upserted;
    index entries whose files vanished are removed.

    Nested roots: the folder belongs to the innermost registered root holding
    it (a root being removed owns none), which refreshes it (the client's
    tree root may be an outer one).  Tags an older scan left there are handed
    over first (``_release_under``: no file read); the roots inside it are
    left out of the walk and refreshed in passes of their own, so no track
    moves to another root.

    Safety rails:
      * subtrees above ``max_files`` are skipped (use Re-Index for those) —
        with roots inside the folder, its passes share that budget: one that
        would go over it is skipped (``skipped`` in the result);
      * removals only happen when ``subdir`` still exists as a directory
        (an unmounted share must never mass-orphan its tracks), and are
        capped per pass — a partial walk on a flaky mount can't wipe a
        folder's index.
    """
    from soniqboom.config import settings as _settings

    loop = asyncio.get_event_loop()
    store = get_store()
    _res = await _resolve_all([subdir, root])
    sub = _res[subdir]
    # (the roots as registered: resolved when added; a root being removed owns none)
    _nested = (len(_local_root_keys(store)) > 1 and sub.startswith("/")
               and not is_remote_path(sub))
    _owning = _owning_roots(store) if _nested else frozenset()
    _prune = _owning if _nested else None
    if _nested:
        _owner = _innermost_root(sub, _owning)
        if _owner is not None and _owner != _res[root]:
            root = _owner
            _res[root] = _owner
        try:
            await _release_under(store, [sub])          # (tags an older scan left)
        except Exception:                               # noqa: BLE001 — at worst read again
            log.warning("Handing nested roots' tracks over before refreshing %s failed",
                        sub, exc_info=True)
    res = await _refresh_subtree_once(store, loop, root, sub, _res, max_files, _prune)
    # (the roots inside the folder as they own now — a removal begun or
    #  undone during the first pass — each in a pass of its own)
    _inner = _roots_pruned_below(sub, _owning_roots(store)) if _nested else []
    if _inner:
        left = max_files - (0 if res.get("skipped") else res.get("checked", 0))
        for k in sorted(_inner, key=lambda q: (len(q), q)):   # (outermost first, in order)
            if any(_strictly_below(k, o) for o in _inner if o != k):
                continue                        # (refreshed with the root it sits in)
            if res.get("skipped") or left <= 0:
                res["skipped"] = True           # (over the budget: Re-Index for those)
                break
            more = await refresh_subtree_under_root(k, k, left)
            for f in ("checked", "added", "updated", "removed", "errors", "unchanged"):
                res[f] = res.get(f, 0) + more.get(f, 0)
            if more.get("skipped"):
                res["skipped"] = True
            else:
                left -= more.get("checked", 0)
    return res


async def _refresh_subtree_once(store, loop, root: str, sub: str, _res: dict,
                                max_files: int, _prune) -> dict:
    """``refresh_subtree_under_root``'s pass over ``sub`` for ``root``, the
    roots inside ``sub`` left out of the walk (``prune``)."""
    from soniqboom.config import settings as _settings
    _failed_archives: set[str] = set()
    dir_files, walk_errors = await loop.run_in_executor(
        None, _find_audio_files, [sub], _settings.scan_zips, None, None, _failed_archives,
        _prune,
    )
    files_strs = [str(p) for fl in dir_files.values() for p in fl]
    # (nested roots: a root inside ``sub`` whose removal was undone since the
    #  walk owns its folder again — its files are its own pass's, and its
    #  tracks not this pass's to prune)
    _joined = ([q for q in _roots_pruned_below(sub, _owning_roots(store)) if q not in _prune]
               if _prune is not None else [])
    if _joined:
        files_strs = [x for x in files_strs if not _inside_any(x, _joined)]
    _old_versions: dict[str, "dict | None"] = {}
    if len(files_strs) > max_files:
        return {"skipped": True, "checked": len(files_strs),
                "added": 0, "updated": 0, "removed": 0, "errors": 0}
    found = set(files_strs)

    # Existing index entries under this subtree (scoped to the parent root) —
    # not in the folders of the roots inside it, which the walk skipped (a
    # track of this root there is not known to be gone).
    prefix = sub.rstrip("/") + "/"
    _skipped_roots = [*_roots_pruned_below(sub, _prune), *_joined]
    existing: dict[str, dict] = {}
    # (from the root's cached sorted browse rows when they are in step — a
    # binary search instead of visiting every track of the root per click)
    from soniqboom.api.fstree import cached_ids_under
    _ids = cached_ids_under(store, path_hash(_res[root]), prefix)
    for tid in (_ids if _ids is not None else await get_track_ids_for_scan_root(root)):
        t = store._tracks.get(tid)
        if t:
            p_str = t.get("path") or ""
            if p_str.startswith(prefix) and not (_skipped_roots
                                                 and _inside_any(p_str, _skipped_roots)):
                existing[p_str] = t

    mtime_size_map = {
        t["id"]: (t.get("mtime"), t.get("file_size")) for t in existing.values()
    }
    fresh, _tid_map = await loop.run_in_executor(
        None, _compute_incremental, files_strs, mtime_size_map,
    )
    to_scan = [s for s in files_strs if s not in fresh]

    added = updated = errors = 0
    _root_keys = {root, _res[root]}
    return await _drill_down_apply(store, root, sub, to_scan, existing, found, walk_errors,
                                   _failed_archives, _old_versions, len(files_strs), loop,
                                   registered=bool(_root_keys & set(store._scan_dirs)),
                                   root_keys=_root_keys)


async def _drill_down_apply(store, root, sub, to_scan, existing, found, walk_errors,
                            _failed_archives, _old_versions, n_checked, loop, *,
                            registered: bool = False, root_keys: "set[str] | None" = None) -> dict:
    """The second half of ``refresh_subtree_under_root``: extract, then write
    and patch the browse cache inside the root's commit window."""
    added = updated = errors = 0
    ready: list = []
    _art_stale: list[str] = []
    _art_thumbs: dict[str, bytes] = {}
    if to_scan:
        def _pdir(s: str) -> str:
            return str(Path(s.split("::")[0]).parent) if "::" in s else str(Path(s).parent)

        unique_dirs = list({_pdir(s) for s in to_scan} | {root})
        hash_map = await store_hash_lookups_batch(unique_dirs)
        for s in to_scan:
            _p, result, _sm, _lg = await loop.run_in_executor(None, _extract_one, Path(s))
            if _not_playable_here(result):
                continue
            if isinstance(result, str):
                errors += 1
                continue
            track, _art = _build_track(result, root, _pdir(s), hash_map)
            if not track:
                errors += 1
                continue
            ready.append(track)
            # As a full local scan (``_note_scan_art``): a changed file's
            # cached cover is stale; its new list thumbnail is kept.
            _old = store.get_track(track.id)
            if _old is not None and abs(float(_old.get("mtime") or 0)
                                        - float(track.mtime or 0)) >= 1.0:
                _art_stale.append(track.id)
            if _sm:
                _art_thumbs[track.id] = _sm
        try:
            from soniqboom.core import art_cache as _ac
            if _art_stale:
                await _ac.delete_art_batch(_art_stale)
            if _art_thumbs:
                await _ac.store_art_batch(_art_thumbs, "sm")
        except Exception:                               # noqa: BLE001
            log.debug("refreshed folder's covers not written", exc_info=True)

    gone = [t["id"] for p_str, t in existing.items()
            if p_str not in found and not _in_failed_archive(p_str, _failed_archives)]
    # (tracks of folders that were missing, listed again — ``_mark_absent``)
    _back = [t["id"] for p_str, t in existing.items() if p_str in found and t.get("absent_since")]
    # A file that changed on disk no longer plays what was made from it (as a
    # scan's commit: ``_purge_made_from``).
    from soniqboom.core import track_moves as _tm
    _made_stale = [t.id for t in ready
                   if _tm.file_changed(store.get_track(t.id),
                                       {"file_size": t.file_size, "mtime": t.mtime,
                                        "sid_md5": t.sid_md5, "file_md5": t.file_md5})]
    if _made_stale:
        await _purge_made_from(_made_stale)

    def _sub_state() -> "tuple[str, bool]":
        # (a realpath and a stat — a network drive: off the loop)
        return str(Path(sub).expanduser().resolve()), bool(gone) and Path(sub).is_dir()
    _sub_resolved, _sub_dir = await asyncio.to_thread(_sub_state)
    prune = False
    if _sub_resolved in walk_errors:
        # Incomplete listing (a read error under this subtree) — don't prune, or
        # we'd delete tracks whose files are merely unreadable, not deleted.
        log.warning(
            "Drill-down refresh %s: scan hit read errors, file listing is "
            "incomplete — skipping prune (a clean scan will reconcile).", sub,
        )
    elif gone and _sub_dir:
        cap = max(20, len(existing) // 3)
        if len(gone) <= cap:
            prune = True
        else:
            log.warning(
                "Drill-down refresh %s: %d of %d tracks vanished — over the "
                "safety cap (%d), leaving the index untouched (full Re-Index "
                "will reconcile).", sub, len(gone), len(existing), cap,
            )

    # Writes + browse patch inside the root's commit window (clicks meanwhile
    # get the pre-commit rows, never a rebuild from a half-written store).
    from soniqboom.api.fstree import root_commit as _root_commit
    removed = 0

    def _root_removed() -> bool:
        # the folder was removed while this refresh ran: write nothing (more)
        return registered and not ((root_keys or set()) & set(store._scan_dirs))
    if _root_removed():
        return {"added": 0, "updated": 0, "removed": 0,
                "checked": n_checked, "errors": errors, "skipped": True}
    stopped = False
    unchanged = 0
    _new_ids: list[str] = []
    # (the old root of a track this pass re-tags too: nested roots — and the
    #  root owning this one's folder while this one is being removed)
    _olds = {(store._tracks.get(t.id) or {}).get("scan_root_hash") for t in ready} - {None, ""}
    _to0 = _owner_tag_now(store, root)
    with _root_commit({path_hash(root)} | _olds | ({_to0} if _to0 else set())):
        # Small chunks with a loop turn after each: a store upsert doesn't
        # yield, so 200-row chunks blocked the loop ~1.9 s for 5,000 new files
        # (perf round 7).  The removal check runs before every chunk.  A
        # re-read file whose metadata is unchanged only has its mtime / size
        # refreshed (no re-index, not counted as updated); a changed one keeps
        # its ``added_at`` and duplicate annotation (``_classify_reextract``).
        for i in range(0, len(ready), _DRILL_WRITE_CHUNK):
            if _root_removed():
                stopped = True
                break
            touch: list[tuple[str, dict]] = []
            material: list[dict] = []
            # (a removal of this root begun meanwhile: what it reads is the
            #  owning root's — not hidden until the removal ends)
            _to = _owner_tag_now(store, root)
            _mine = path_hash(root)
            for td in _track_dicts(ready[i : i + _DRILL_WRITE_CHUNK]):
                if _to is not None and td.get("scan_root_hash") == _mine:
                    td = {**td, "scan_root_hash": _to}
                _prev, patch = _classify_reextract(store, td)
                if patch is not None:
                    touch.append((td["id"], patch))
                    continue
                if _prev is None:
                    added += 1
                    _new_ids.append(td["id"])
                else:
                    updated += 1
                _old_versions.setdefault(td["id"], _prev)
                material.append(td)
            if touch:
                store.update_track_fields_batch(touch)
                unchanged += len(touch)
            if material:
                await upsert_tracks_batch(material)
            await asyncio.sleep(0)
        if not stopped and _root_removed():
            stopped = True
        _absent_mark: list[str] = []
        if prune and not stopped:
            from soniqboom.core.data import delete_track_ids
            # Moved files hand their user data to their new rows; the rest are
            # deleted, or kept as unavailable while their folder is missing
            # (``_settle_orphans``).
            # (as a scan's commit: the rows kept as missing are old candidates,
            #  the rows added lately new ones — ``_recent_ids``)
            _seen = set(_back) | {t.id for t in ready}
            _absent_old = (store._absent_ids - _seen) if _new_ids else set()
            _here = {t: store._tracks[t] for t in _new_ids if t in store._tracks}
            _cands = (_recent_ids(store, set(gone) | _absent_old | _seen | set(_here))
                      if gone else [])
            _moved, _olds = await _find_moves(store, set(gone) | _absent_old, _here, _cands)
            if _moved:
                await _hand_over_user_data(_moved, f"Refresh of {sub}", old_rows=_olds)
            _absent_mark, _gone_now = await _settle_orphans(
                store, [t for t in gone if t not in _moved])
            gone = [t for t in gone if t in _gone_now] + list(_moved)
            for _tid in gone:
                _old_versions.setdefault(_tid, store._tracks.get(_tid))
            if gone:
                await _carry_renamed_members(gone)
            removed = await delete_track_ids(gone) if gone else 0
        if not stopped:
            await _mark_absent(store, _absent_mark, _back)
        if _old_versions and not stopped:
            await _refresh_browse_after_commit(store, _old_versions)
    return {"added": added, "updated": updated, "removed": removed,
            "unchanged": unchanged,
            "checked": n_checked, "errors": errors, "skipped": stopped}
