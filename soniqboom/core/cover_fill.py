# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Covers of network-share tracks that the art cache holds no copy of.

A share's scan stores the cover of every file it reads, but tracks read by
older versions, tracks not re-read since, and every track after "Clear image
cache" have an embedded cover (``cover_art`` set) and no cached copy: a share
page then shows placeholders until each row asks (``art_backfill``, on
demand).  This module recovers those covers in the background, per share:

* **Count** — once after a start (``start``) and after a completed scan of
  a share (``after_remote_scan``; at most every ``_RECOUNT_MIN_S`` while the
  share's track count is unchanged, its last round finished and the image
  cache was not cleared): the share's tracks with ``cover_art`` set and no
  ``sm`` / ``full`` copy cached, logged at INFO when it changed.
* **Sweep** — one cover at a time per share on the share's ``scan`` lane,
  ``_PACE_S`` apart, at most ``ROUND_CAP`` covers per share per round (the
  rest wait for the next round: the next completed scan or start, not sooner
  than ``_CAP_GAP_S`` after a round that hit the cap).  Each read
  is an exact tag window (``tag_window``): an MP3's ID3v2 tag
  (``id3_window``), a FLAC's STREAMINFO + first PICTURE
  (``flac_picture_window``), an MP4's ``moov`` (``mp4_window``) — never a
  whole file; other formats, archive members, catalogue roots and sources
  without range reads are left to the on-demand path, as is a file whose
  layout the window walk does not follow.  The full cover (``cap_full_cover``)
  and its ``sm`` / ``lg`` / ``xs`` thumbnails (``art_cache.THUMB_SIZES``) are stored (each written whole under a
  name of its own in the art cache's ``.cover-fill-tmp`` folder, then renamed
  into place); rows pick them up at their next revalidation (no
  ``art_ready`` event).
* **Yielding** — a sweep waits while any scan runs, while ``art_backfill``
  has on-demand work waiting or running, and while its share's stream lane is
  in use (FTP shares: the connection pool's ``_in_use_stream`` /
  ``_waiting_stream``; other protocols have no such signal); it stops on
  a share that is offline (``availability._dead_roots``: stored status and
  the source registry, never a ``stat``) and after ``_MAX_CONSECUTIVE_FAILS``
  failed reads in a row.  A file whose window holds no picture (or can't be
  walked) is not read again in this process; one whose read failed not for
  ``_FAIL_COOLDOWN_S``.

Rounds run as asyncio tasks (one per share); the reads and the image work run
in worker threads.  ``stop`` (shutdown) cancels every round; a read still
under way in its thread then stores nothing.  ``stop_and_wait`` (the source
install's restart, before ``os.execv``) also waits for those reads to end.
``start`` removes the temporary files an earlier process image left behind
(one ended mid-write: a crash, an exec that didn't wait)."""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import threading
import time

log = logging.getLogger(__name__)

ROUND_CAP = 5_000                 # covers recovered per share per round at most
_PACE_S = 0.3                     # between two reads of one share
_WAIT_POLL_S = 2.0                # re-check of a pause (scan / on-demand / stream)
_MAX_CONSECUTIVE_FAILS = 5        # failed reads in a row end a share's round
_FAIL_COOLDOWN_S = 3600.0         # a failed read is not retried sooner
_NO_PICTURE_MAX = 200_000         # bound on the "window holds no picture" set
_RECOUNT_MIN_S = 6 * 3600         # after-scan rounds of an unchanged, finished share
_CAP_GAP_S = 3600                 # after a round that hit ROUND_CAP: the next one not sooner

MP3_EXTS = frozenset({".mp3"})
FLAC_EXTS = frozenset({".flac"})
MP4_EXTS = frozenset({".m4a", ".mp4", ".m4b", ".m4p"})
WINDOW_EXTS = MP3_EXTS | FLAC_EXTS | MP4_EXTS

_tasks: "dict[str, asyncio.Task]" = {}     # share root → its running round
_again: set[str] = set()                   # roots asked again while their round runs
_no_picture: set[str] = set()              # ids whose window held no picture
_failed_at: dict[str, float] = {}          # id → monotonic time of its failed read
_last_count: dict[str, int] = {}           # root → the count last logged at INFO
_last_done: dict[str, tuple[float, int]] = {}  # root → (when a round finished, root size)
_last_cap: dict[str, float] = {}           # root → when a round ended at ROUND_CAP
_sample: dict[str, list[str]] = {}         # root → a few ids with a cached copy (cleared cache?)
status: dict[str, dict] = {}               # root → the last round's numbers
_started = False                           # (``start`` ran: scans schedule rounds)
_stop_gen = 0                              # (``stop`` bumps it: reads of before store nothing)
_inflight = 0                              # reads (``fill_one``) running in worker threads
_inflight_lock = threading.Lock()
_TMP_DIR = ".cover-fill-tmp"               # (in the art cache: one name per write)
_IMAGE = secrets.token_hex(4)              # this process image's mark on its temporary files


def _root_hash(root: str) -> str:
    from soniqboom.core.data import path_hash
    return path_hash(root)


def _share_roots(store) -> list[str]:
    """Registered network-share roots that hold their own files (no
    catalogue)."""
    from soniqboom.core import catalogue
    from soniqboom.core.filesource import is_remote_path
    sds = getattr(store, "_scan_dirs", None)
    if not isinstance(sds, dict):
        return []
    return [p for p in list(sds) if isinstance(p, str) and p and is_remote_path(p)
            and not catalogue.is_catalogue_root(p)]


def _offline(store, h: str) -> bool:
    from soniqboom.core import availability
    try:
        return h in availability._dead_roots(store)
    except Exception:                                   # noqa: BLE001
        return True


def _root_size(store, h: str) -> int:
    return len((getattr(store, "_tag_scan_root_hash", None) or {}).get(h) or ())


def _has_copy(tid: str) -> bool:
    from soniqboom.core import art_cache
    return art_cache.art_exists(tid, "sm") or art_cache.art_exists(tid, "full")


def candidates(store, root: str) -> tuple[int, list[dict]]:
    """``(missing, rows)`` of share ``root``: how many of its tracks have an
    embedded cover (``cover_art``) and no cached copy, and those of them the
    sweep reads (a window format, not an archive member, not given up / cooling
    down), in path order.  Blocking (an ``exists`` per track with a cover)."""
    from soniqboom.core.filesource import is_remote_path
    h = _root_hash(root)
    ids: list = []
    src = (getattr(store, "_tag_scan_root_hash", None) or {}).get(h) or ()
    for _ in range(5):
        try:
            ids = list(src)
            break
        except RuntimeError:                            # (written meanwhile — again)
            continue
    get = store._tracks.get
    now = time.monotonic()
    missing = 0
    rows: list[dict] = []
    sample: list[str] = []
    for tid in ids:
        t = get(tid)
        if not t or not t.get("cover_art"):
            continue
        p = t.get("path") or ""
        if not is_remote_path(p):
            continue
        if _has_copy(tid):
            if len(sample) < 3:
                sample.append(tid)
            continue
        missing += 1
        if "::" in p or os.path.splitext(p)[1].lower() not in WINDOW_EXTS:
            continue
        if tid in _no_picture or now - _failed_at.get(tid, -1e18) < _FAIL_COOLDOWN_S:
            continue
        rows.append({"id": tid, "path": p, "file_size": int(t.get("file_size") or 0)})
    rows.sort(key=lambda r: r["path"])
    _sample[root] = sample
    return missing, rows


def fill_one(row: dict, gen: "int | None" = None) -> tuple[str, int]:
    """Read ``row``'s cover from its tag window and store it.  Returns
    ``(outcome, window bytes)``: ``stored``, ``none`` (the window holds no
    picture), ``skipped`` (no window for this file, its layout or its
    source), ``stopped`` (``gen``, the ``_stop_gen`` its round started in, is
    over: ``stop`` ran before the cover was written — nothing is written; once
    the first size is written the rest follow, ``stop_and_wait`` waits for
    them).  Raises on a read
    failure or a share without a connected source.  Blocking."""
    from soniqboom.core import art_backfill, art_cache, tag_window
    from soniqboom.core.filesource import get_source, parse_remote_path
    from soniqboom.core.metadata import cap_full_cover
    tid, p = row["id"], row["path"]
    ext = os.path.splitext(p)[1].lower()
    root, rp = parse_remote_path(p)
    source = get_source(root)
    if source is None:
        raise ConnectionError(f"share not connected: {root}")
    if not tag_window.supports_ranges(source):
        return "skipped", 0
    if ext in MP3_EXTS:
        window = tag_window.id3_window(source, rp)
    elif ext in FLAC_EXTS:
        window = tag_window.flac_picture_window(source, rp)
    elif ext in MP4_EXTS:
        window = tag_window.mp4_window(source, rp, row.get("file_size") or 0, lane="scan")
        ext = ".m4a"
    else:
        return "skipped", 0
    if not window:
        return "skipped", 0                             # (a layout the walk doesn't follow)
    data, _mime = art_backfill._cover_from_bytes(window, ext)
    if not data:
        return "none", len(window)
    data = cap_full_cover(data)
    if gen is not None and gen != _stop_gen:
        return "stopped", len(window)
    _write(tid, data, "full")
    for size in art_cache.THUMB_SIZES:
        thumb = art_cache.make_thumb(data, size)
        if thumb:
            _write(tid, thumb, size)
    art_cache.unmark_from_folder(tid)                   # (the file's own picture)
    return "stored", len(window)


def _fill_counted(row: dict, gen: int) -> tuple[str, int]:
    """``fill_one`` counted in ``_inflight`` while it runs (``stop_and_wait``)."""
    global _inflight
    with _inflight_lock:
        _inflight += 1
    try:
        return fill_one(row, gen)
    finally:
        with _inflight_lock:
            _inflight -= 1


def _tmp_dir():
    from soniqboom.config import get_art_cache_dir
    return get_art_cache_dir() / _TMP_DIR


def _write(tid: str, data: bytes, size: str) -> None:
    """Write one cached size whole under a name of its own (``_TMP_DIR``),
    then rename it into place — a request reading it meanwhile gets the old
    state or the whole picture."""
    from soniqboom.core import art_cache
    dest = art_cache._art_path(tid, size)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = _tmp_dir()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{dest.name}.{_IMAGE}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def sweep_tmp() -> int:
    """Remove the temporary files of another process image (``_IMAGE``) from
    ``_TMP_DIR`` — left by one that ended mid-write.  Returns how many.
    Blocking (one ``scandir`` of that folder)."""
    n = 0
    try:
        with os.scandir(_tmp_dir()) as it:
            for e in it:
                if e.name.endswith(".tmp") and f".{_IMAGE}." not in e.name:
                    try:
                        os.unlink(e.path)
                        n += 1
                    except OSError:
                        pass
    except OSError:                                     # (no such folder: nothing left)
        return 0
    if n:
        log.info("Cover fill: removed %d temporary file(s) an earlier run left", n)
    return n


def _stream_busy(root: str) -> bool:
    """Is something streaming from ``root``'s FTP server with the same
    sign-in (its connection pool's stream lane)?  The pool is looked up,
    never created."""
    try:
        from soniqboom.core import filesource
        src = filesource.get_source(root)
        if src is None:
            return False
        objs = [src]
        if isinstance(src, filesource.FTPFileSource):
            key = (src._host, src._port, src._username, src._password, src._encoding)
            with filesource._FTP_POOLS_LOCK:
                pool = filesource._FTP_POOLS.get(key)
            if pool is not None:
                objs.append(pool)
        return any(getattr(o, "_in_use_stream", 0) or getattr(o, "_waiting_stream", 0)
                   for o in objs)
    except Exception:                                   # noqa: BLE001
        return False


def _paused(root: str) -> str | None:
    """Why the sweep of ``root`` waits right now, or None."""
    from soniqboom.core import art_backfill, scanner
    if scanner.is_scanning():
        return "scan"
    if art_backfill._pending or art_backfill._running:
        return "on-demand covers"
    if _stream_busy(root):
        return "playback"
    return None


async def _round(root: str) -> dict:
    """One round of ``root``: count, then sweep (see the module docstring)."""
    from soniqboom.core import art_backfill
    from soniqboom.core.store import get_store
    store = get_store()
    h = _root_hash(root)
    out = {"root": root, "missing": 0, "stored": 0, "none": 0, "skipped": 0,
           "failed": 0, "bytes": 0, "seconds": 0.0, "ended": "done"}
    status[root] = out
    if _offline(store, h):
        out["ended"] = "offline"
        log.debug("Cover fill: %s is offline — skipped", root)
        return out
    missing, rows = await asyncio.to_thread(candidates, store, root)
    out["missing"] = missing
    if not rows:
        _last_done[root] = (time.monotonic(), _root_size(store, h))
    if missing != _last_count.get(root):
        _last_count[root] = missing
        log.info("Cover fill: %s: %d track(s) with an embedded cover have no cached copy%s",
                 root, missing,
                 f" — reading {min(len(rows), ROUND_CAP)} now" if rows else "")
    if not rows:
        return out
    t0 = time.perf_counter()
    fails = 0
    gen = _stop_gen
    for i, row in enumerate(rows[:ROUND_CAP]):
        if i:
            await asyncio.sleep(_PACE_S)
        while (why := _paused(root)) is not None:
            out["waiting"] = why
            await asyncio.sleep(_WAIT_POLL_S)
        out.pop("waiting", None)
        if _offline(store, h):
            out["ended"] = "offline"
            break
        tid = row["id"]
        if (tid not in store._tracks or art_backfill.pending(tid)
                or art_backfill.failed_recently(tid) or _has_copy(tid)):
            continue
        try:
            outcome, n = await asyncio.to_thread(_fill_counted, row, gen)
        except Exception as exc:                        # noqa: BLE001 — a read failed
            out["failed"] += 1
            _failed_at[tid] = time.monotonic()
            fails += 1
            log.debug("Cover fill: %s failed: %s", row["path"], exc)
            if fails >= _MAX_CONSECUTIVE_FAILS:
                out["ended"] = "failing"
                break
            continue
        if outcome == "stopped":                        # (``stop`` ran: the task is cancelled)
            out["ended"] = "stopped"
            break
        fails = 0
        out[outcome] += 1
        out["bytes"] += n
        if outcome == "stored" and len(_sample.setdefault(root, [])) < 3:
            _sample[root].append(tid)
        if outcome != "stored" and len(_no_picture) < _NO_PICTURE_MAX:
            _no_picture.add(tid)                        # (not read again in this process)
    else:
        if len(rows) > ROUND_CAP:
            out["ended"] = "cap"
            _last_cap[root] = time.monotonic()
    out["seconds"] = round(time.perf_counter() - t0, 2)
    if out["ended"] == "done":
        _last_done[root] = (time.monotonic(), _root_size(store, h))
    log.info("Cover fill: %s: %d cover(s) stored, %d without a picture, %d failed, "
             "%.1f MB read in %.0f s%s", root, out["stored"], out["none"], out["failed"],
             out["bytes"] / 1e6, out["seconds"],
             {"cap": f" — {len(rows) - ROUND_CAP} left for the next round",
              "failing": " — stopped after repeated read failures",
              "offline": " — the share went offline"}.get(out["ended"], ""))
    if len(_failed_at) > _NO_PICTURE_MAX:
        now = time.monotonic()
        for k in [k for k, t in _failed_at.items() if now - t >= _FAIL_COOLDOWN_S]:
            _failed_at.pop(k, None)
    return out


def schedule(root: str) -> None:
    """Run a round of share ``root`` — once more after the running one when
    called while it runs.  No-op without a running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    t = _tasks.get(root)
    if t is not None and not t.done():
        _again.add(root)
        return

    async def _run() -> None:
        try:
            while True:
                _again.discard(root)
                try:
                    await _round(root)
                except asyncio.CancelledError:
                    raise
                except Exception:                       # noqa: BLE001
                    log.exception("Cover fill of %s failed", root)
                if root not in _again or root in _capped_recently():
                    return
        finally:
            if _tasks.get(root) is task:
                _tasks.pop(root, None)

    task = loop.create_task(_run(), name=f"cover-fill:{root}")
    _tasks[root] = task


def _capped_recently() -> set[str]:
    """Shares whose last round hit ``ROUND_CAP`` less than ``_CAP_GAP_S`` ago
    (their next round waits: at most ``ROUND_CAP`` covers per share an hour)."""
    now = time.monotonic()
    return {r for r, t in _last_cap.items() if now - t < _CAP_GAP_S}


def _unchanged(scan_root: str) -> bool:
    """Did share ``scan_root``'s last round finish less than
    ``_RECOUNT_MIN_S`` ago, with the same track count as now and the covers it
    saw cached still cached (else the image cache was cleared)?"""
    done = _last_done.get(scan_root)
    if done is None or time.monotonic() - done[0] >= _RECOUNT_MIN_S:
        return False
    from soniqboom.core.store import get_store
    if _root_size(get_store(), _root_hash(scan_root)) != done[1]:
        return False
    return all(_has_copy(tid) for tid in _sample.get(scan_root, ()))


def start() -> None:
    """A round for every network share (after a start); from now on each
    completed share scan schedules one too (``after_remote_scan``).  First
    the temporary files an earlier process image left (``sweep_tmp``)."""
    global _started
    _started = True
    try:
        sweep_tmp()
    except Exception:                                   # noqa: BLE001 — best effort
        log.debug("cover fill: temporary files not swept", exc_info=True)
    from soniqboom.core.store import get_store
    for root in _share_roots(get_store()):
        schedule(root)


def after_remote_scan(scan_root: str) -> None:
    """After a completed scan of share ``scan_root``: its folder index is
    re-warmed (``fstree.schedule_rewarm``) and a cover round scheduled (once
    ``start`` ran) — unless the share's last round finished less than
    ``_RECOUNT_MIN_S`` ago, its track count is unchanged and a few covers it
    had cached still are (a scan stores the covers of the files it reads
    itself), or its last round hit ``ROUND_CAP`` less than ``_CAP_GAP_S``
    ago."""
    try:
        from soniqboom.api import fstree
        fstree.schedule_rewarm(scan_root)
    except Exception:                                   # noqa: BLE001
        log.debug("share index re-warm not scheduled", exc_info=True)
    from soniqboom.core import catalogue
    if not _started or catalogue.is_catalogue_root(scan_root):
        return
    if _unchanged(scan_root) or scan_root in _capped_recently():
        return                                          # (nothing new / not yet again)
    schedule(scan_root)


def stop() -> None:
    """Cancel every running round; no new one until ``start``.  A read still
    under way in its worker thread stores nothing (``fill_one``)."""
    global _started, _stop_gen
    _started = False
    _stop_gen += 1
    for t in list(_tasks.values()):
        t.cancel()
    _tasks.clear()
    _again.clear()


def inflight() -> int:
    """Reads (``fill_one`` of a round) running in worker threads now."""
    with _inflight_lock:
        return _inflight


async def stop_and_wait(timeout: float) -> bool:
    """``stop``, then wait (up to ``timeout`` s) for the reads still running
    in worker threads to end — the source install's restart, before
    ``os.execv`` ends them mid-read.  True when none is left."""
    stop()
    t0 = time.monotonic()
    n0 = inflight()
    while inflight():
        if time.monotonic() - t0 >= timeout:
            log.info("Cover fill: %d read(s) still running at the stop", inflight())
            return False
        await asyncio.sleep(0.05)
    if n0:
        log.info("Cover fill: waited %d ms at the stop for %d read(s) under way",
                 (time.monotonic() - t0) * 1000, n0)
    return True
