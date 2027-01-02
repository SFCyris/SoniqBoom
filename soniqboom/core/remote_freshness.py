# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Adaptive remote freshness — background polling for remote shares (FTP / SMB /
WebDAV) that don't support push notifications.

Design
──────
Each remote share gets its own async coroutine that sleeps for an
*adaptive* interval, then triggers ``start_remote_scan`` to discover
any changes.  The interval is computed from the EMA of observed
inter-arrival times of changes:

    interval = clamp(median(recent_inter_arrival[-20:]) × 0.5,
                     min=5 min, max=4 h)
              + jitter([-30s, +30s])

A share that changes 5 times per hour gets polled every ~6 min.  A
share that's been stable for a week gets polled every 4 h.  Brand new
shares with no history default to 30 min.  Stage 1 cold-start is
hardcoded to 30 min until enough samples accumulate (≥3).

Pool-budget awareness
─────────────────────
A background tick is *skipped* (interval restarts) if the share's FTP
pool reports any ``waiting_scan > 0``.  User-visible work — manual
re-index, on-demand stream — has priority.  ``check_now`` ignores
this gate (it's user-triggered, the user is actively waiting).

Persistence
───────────
Per-share state (last_check, last_change_seen, change_history) is
written to ``{data_dir}/freshness_state.json`` on every state mutation
so cadence survives restart.  The file is small (<5 KB for 100
shares).  Atomic rename so a crash mid-write doesn't corrupt it.

Triggers
────────
1. **Adaptive background tick** — the main loop above.
2. **check_now(share)** — fire from admin UI / stream 404 hook.  Skips
   the dedupe guard if forced.
3. **on_share_added(share)** — admin adds a new share → arm a fresh
   coroutine.
4. **on_share_removed(share)** — admin removes share → cancel coro.

Telemetry
─────────
Every poll cycle logs a single structured line at INFO:

    freshness: share=ftp://… walked=N fresh=M skip=K mtime_cap_skip=L
                latency_ms=T cadence_min=I.II reason=tick|check_now|stream_404

(``reason`` makes the log searchable for why a given poll happened.)
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import statistics
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Awaitable, Callable

from soniqboom.core.filesource import is_remote_path

log = logging.getLogger(__name__)

# ── Tuning knobs ────────────────────────────────────────────────────────────

# Adaptive cadence bounds (seconds).
_MIN_INTERVAL_S = 5 * 60        # never poll faster than every 5 min
_MAX_INTERVAL_S = 4 * 60 * 60   # never sleep longer than 4 h
_COLD_START_INTERVAL_S = 30 * 60  # default before enough history

# Jitter applied to every computed interval (avoid lock-step polling).
_JITTER_S = 30

# Minimum number of change samples before adaptive math kicks in.
_ADAPTIVE_MIN_SAMPLES = 3

# Maximum number of inter-arrival samples kept per share (recency-weighted).
_CHANGE_HISTORY_CAP = 20

# Skip a background tick if the FTP pool has this many or more callers
# blocked on the scan lane.  Doesn't apply to ``check_now`` triggers.
_POOL_WAIT_SKIP_THRESHOLD = 1

# How long a "check_now" task is allowed to be in-flight before we consider
# it stuck (and refuse to start another concurrent one for the same share).
_INFLIGHT_TIMEOUT_S = 600  # 10 min — large libraries can take this long

# Soft ceiling on the gap between FULL walks (dir_mtime_cap=None).  Only a full
# walk runs ghost cleanup (deleted remote files → purged phantom tracks).  Drift
# sweeps otherwise fire every 5th poll, so once adaptive cadence relaxes toward
# the 4h max a stable/delete-only share could go ~20h (5 × 4h) without one.
# Once a poll fires and it's been longer than this since the last full walk, the
# poll is promoted to a full walk.  Note the effective ghost-cleanup latency is
# therefore ~max(poll_cadence, this): a share relaxed past 3h simply does a full
# walk on EVERY poll (so latency ≈ its ~4h cadence, not 3h) — still far better
# than the ~20h drift-sweep-only bound, and cheap since a relaxed share polls
# rarely.
_FULL_WALK_CEILING_S = 3 * 60 * 60  # 3 h


# ── Per-share state ─────────────────────────────────────────────────────────

@dataclass
class ShareState:
    """Per-share freshness state.

    Persisted across restarts via JSON sidecar.  All time fields are
    Unix epoch seconds.
    """
    scan_root: str
    last_check_ts: float = 0.0
    last_change_ts: float = 0.0
    # Start of the CURRENT no-change spell.  Seeded on first poll and reset
    # to ``now`` on every observed change.  ``adaptive_interval`` uses the
    # elapsed dry spell to relax a quiet share toward the 4 h max — without
    # it, a share that burst-changed once (or never changes at all) stayed
    # pinned near the 5-min floor / 30-min cold-start forever.
    quiet_since_ts: float = 0.0
    # Wall-clock of the last FULL walk (dir_mtime_cap=None) for this share.
    # Ghost cleanup only runs on a full walk; this bounds the gap between them
    # (see _FULL_WALK_CEILING_S) independently of the relaxed poll cadence.
    last_full_walk_ts: float = 0.0
    # Recent inter-arrival times (seconds between change observations).
    # Deque-like list capped at _CHANGE_HISTORY_CAP entries.
    change_intervals: list[float] = field(default_factory=list)
    # Total counters since first arm (for telemetry).
    total_polls: int = 0
    total_new_tracks: int = 0
    # Background ticks only (``reason="tick"``): what the cold start and the
    # every-5th-poll drift sweep count.  One-shot checks (Check now, a folder
    # opened in the browser, app focus, a stream 404) never advance it — they
    # are fast polls, so browsing a share never brings its full walks closer.
    tick_polls: int = 0
    # Computed once per tick — what the NEXT tick will sleep for.
    # Surfaced via /admin/freshness/status so the UI shows "Next in N min".
    next_check_ts: float = 0.0

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict) -> "ShareState":
        return cls(
            scan_root=d.get("scan_root", ""),
            last_check_ts=float(d.get("last_check_ts", 0.0)),
            last_change_ts=float(d.get("last_change_ts", 0.0)),
            quiet_since_ts=float(d.get("quiet_since_ts", 0.0)),
            last_full_walk_ts=float(d.get("last_full_walk_ts", 0.0)),
            change_intervals=[float(x) for x in d.get("change_intervals", [])],
            total_polls=int(d.get("total_polls", 0)),
            total_new_tracks=int(d.get("total_new_tracks", 0)),
            tick_polls=int(d.get("tick_polls", d.get("total_polls", 0))),
            next_check_ts=float(d.get("next_check_ts", 0.0)),
        )

    def record_change(self, count: int, now_ts: float) -> None:
        """Update interval history after a poll finds *count* new tracks."""
        if count <= 0:
            return  # no change → don't update last_change_ts
        if self.last_change_ts > 0:
            delta = now_ts - self.last_change_ts
            if delta > 0:
                self.change_intervals.append(delta)
                # Bound the history (oldest dropped).
                if len(self.change_intervals) > _CHANGE_HISTORY_CAP:
                    self.change_intervals = self.change_intervals[-_CHANGE_HISTORY_CAP:]
        self.last_change_ts = now_ts
        self.quiet_since_ts = now_ts   # a change restarts the dry-spell clock
        self.total_new_tracks += count

    def adaptive_interval(self) -> float:
        """Compute the next sleep interval (seconds) from observed history.

        Cold start (<_ADAPTIVE_MIN_SAMPLES) → 30 min default.
        Otherwise the base is ``median(intervals) × 0.5``.

        Either base is then relaxed by the CURRENT dry spell: an interval of
        ``(now − quiet_since_ts) × 0.5`` is taken whenever it is larger, so a
        share whose changes have stopped eases off toward the 4 h max instead
        of polling at its old busy cadence (or the 30-min cold-start) forever.
        The 0.5 factor matches the median formula, so the relaxation is
        continuous: while changes keep arriving at the historical rate the
        dry term never exceeds the median term and has no effect; only once
        the share goes quieter than usual does it take over.  Clamped to
        [5 min, 4 h].
        """
        if len(self.change_intervals) < _ADAPTIVE_MIN_SAMPLES:
            base = float(_COLD_START_INTERVAL_S)
        else:
            base = statistics.median(self.change_intervals) * 0.5
        if self.quiet_since_ts > 0:
            dry = time.time() - self.quiet_since_ts
            if dry > 0:
                base = max(base, dry * 0.5)
        return max(_MIN_INTERVAL_S, min(_MAX_INTERVAL_S, base))


# ── Module-level state ──────────────────────────────────────────────────────

class _Registry:
    """All freshness state lives here.  Singleton pattern."""
    states: dict[str, ShareState] = {}
    tasks: dict[str, asyncio.Task] = {}
    inflight: dict[str, float] = {}   # share → ts when current check_now started
    enabled: bool = False
    data_dir: Path | None = None
    state_file: Path | None = None
    # Callback fired after every scan that found new tracks.  Wired by
    # main.py at startup so we can broadcast a WS event.
    on_new_tracks: Callable[[str, int, list[str]], Awaitable[None]] | None = None
    # Set by main.py at startup — used by ``check_now`` to look up the
    # FileSource for the share without importing scanner directly.
    source_lookup: Callable[[str], object] | None = None


_reg = _Registry()


# ── Persistence ─────────────────────────────────────────────────────────────

def _load_state() -> None:
    """Load per-share state from the JSON sidecar (best-effort)."""
    if _reg.state_file is None or not _reg.state_file.exists():
        return
    try:
        data = json.loads(_reg.state_file.read_text("utf-8"))
    except Exception as exc:
        log.warning("freshness: could not read %s: %s", _reg.state_file, exc)
        return
    if not isinstance(data, dict):
        return
    for scan_root, st_dict in data.items():
        try:
            _reg.states[scan_root] = ShareState.from_json(st_dict)
        except Exception as exc:
            log.warning("freshness: skipping malformed entry for %s: %s",
                        scan_root, exc)


def _save_state() -> None:
    """Atomically write state to disk."""
    if _reg.state_file is None:
        return
    try:
        tmp = _reg.state_file.with_suffix(".json.tmp")
        payload = {sr: st.to_json() for sr, st in _reg.states.items()}
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(_reg.state_file)
    except Exception as exc:
        log.warning("freshness: state save failed: %s", exc)


# ── Adaptive math helpers ───────────────────────────────────────────────────

def _next_tick_seconds(st: ShareState) -> float:
    """Compute the next-tick sleep duration with jitter applied."""
    base = st.adaptive_interval()
    jitter = random.uniform(-_JITTER_S, _JITTER_S)
    return max(_MIN_INTERVAL_S, base + jitter)


def _pool_has_scan_pressure(scan_root: str) -> bool:
    """Return True iff the share's FTP pool currently has scan-lane
    waiters.  Means user-visible work is contending for connections;
    a background poll would only make it worse.

    Best-effort: any exception → assume no pressure (don't block the
    poll on diagnostic failures).
    """
    try:
        # Lazy import — freshness loads before scanner sometimes.
        from soniqboom.core.filesource import get_source
        source = get_source(scan_root)
        if source is None or not hasattr(source, "_pool"):
            return False
        status = source._pool.status()
        return int(status.get("waiting_scan", 0)) >= _POOL_WAIT_SKIP_THRESHOLD
    except Exception:
        return False


# ── Per-share polling loop ──────────────────────────────────────────────────

async def _share_poll_loop(scan_root: str) -> None:
    """One asyncio.Task per share — sleep, poll, repeat.

    Cancellation propagates from the parent (``stop()``).
    """
    st = _reg.states.setdefault(scan_root, ShareState(scan_root=scan_root))
    # On startup, honour any persisted next_check_ts so we don't poll
    # everything in unison.  If the persisted time has passed, run
    # immediately.  Add a small random offset to handle the case where
    # many shares were saved with the same timestamp.
    initial_sleep = max(0.0, st.next_check_ts - time.time())
    if initial_sleep > 0:
        # Always respect at least 5s grace so the server has time to
        # finish startup before we hammer it with polls.
        initial_sleep = max(5.0, initial_sleep + random.uniform(0, 30))
    else:
        # Stagger the first polls across shares so we don't all fire
        # in the same instant.
        initial_sleep = random.uniform(10, 60)
    log.info(
        "freshness: arm %s (first poll in %.0fs, samples=%d)",
        scan_root, initial_sleep, len(st.change_intervals),
    )

    try:
        await asyncio.sleep(initial_sleep)
        while _reg.enabled:
            # Skip if user work is loading the pool.
            if _pool_has_scan_pressure(scan_root):
                log.info(
                    "freshness: %s skip tick — pool has scan waiters",
                    scan_root,
                )
                await asyncio.sleep(60)  # short retry — pool may free up soon
                continue
            await _poll_share(scan_root, reason="tick")
            # Compute next interval, persist, sleep.
            interval = _next_tick_seconds(st)
            st.next_check_ts = time.time() + interval
            _save_state()
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        log.info("freshness: %s loop cancelled", scan_root)
        raise
    except Exception:
        log.exception("freshness: %s loop crashed — will not restart", scan_root)


async def _poll_share(scan_root: str, *, reason: str) -> dict:
    """Trigger one freshness scan for *scan_root*.

    Returns the scan plan dict from the scanner (or an empty dict on
    early-skip / failure).
    """
    from soniqboom.core import catalogue
    if catalogue.is_catalogue_path(scan_root):
        return {}       # a catalogue root is never walked (core/catalogue.py)
    st = _reg.states.setdefault(scan_root, ShareState(scan_root=scan_root))
    now = time.time()
    # Seed the dry-spell clock so even a never-changing share relaxes toward
    # the 4h max (adaptive_interval reads quiet_since_ts).  Prefer a persisted
    # last_change_ts so an already-quiet share doesn't restart the relaxation
    # clock on every restart/upgrade.
    if st.quiet_since_ts <= 0:
        st.quiet_since_ts = st.last_change_ts or now

    # Concurrency guard: don't start a second poll for the same share
    # if one is in-flight.  The scanner itself dedupes via
    # _current_remote_dirs but we want to avoid even invoking the
    # scanner if we already kicked it off.
    inflight_started = _reg.inflight.get(scan_root)
    if inflight_started is not None:
        age = now - inflight_started
        if age < _INFLIGHT_TIMEOUT_S:
            log.info(
                "freshness: %s skip (%s) — already in-flight for %.0fs",
                scan_root, reason, age,
            )
            return {}
        log.warning(
            "freshness: %s stale inflight marker (age=%.0fs) — clearing",
            scan_root, age,
        )

    # Look up the FileSource — registry is owned by filesource.get_source.
    source_lookup = _reg.source_lookup
    if source_lookup is None:
        log.warning("freshness: no source_lookup configured — skipping %s",
                    scan_root)
        return {}
    try:
        source = source_lookup(scan_root)
    except Exception as exc:
        log.warning("freshness: source_lookup(%s) failed: %s", scan_root, exc)
        return {}
    if source is None:
        log.debug("freshness: %s has no source (probably disconnected)", scan_root)
        return {}

    # Compute dir-mtime cap for the fast-path walk.
    #
    # A fast walk lists what the folder state of earlier walks says may
    # have changed (core/remote_dirstate.py: every folder with subfolders,
    # every folder whose mtime moved, a rotating set of leaf folders); the
    # cap additionally re-lists any folder whose mtime is >= our last walk
    # start.  Safety buffer (15 min) absorbs clock skew between client and
    # server and any 1-tick-late writes.  Without folder state (first poll
    # after a restart) the scanner walks fully.
    #
    # On the FIRST TWO background ticks we pass ``None`` to force full walks.
    # After that, every 5th tick is also a full walk (drift sweep): a file
    # rewritten in place (same name, so its folder's mtime doesn't move) in
    # a leaf folder the rotation hasn't reached, and members of a changed
    # archive that vanished, are only seen by a full walk.  At 30-min
    # adaptive cadence, drift sweep fires every 2.5 hours; at the 5-min
    # lower bound it fires every 25 min.
    #
    # Reason= telemetry surfaces 'fast' vs 'full' so the operator
    # can see what the cap is actually saving.
    DRIFT_SWEEP_EVERY = 5
    SAFETY_BUFFER_S = 15 * 60
    cap_reason = "fast"
    tick = reason == "tick"
    full_walk_overdue = (
        st.last_full_walk_ts > 0
        and (now - st.last_full_walk_ts) > _FULL_WALK_CEILING_S
    )
    if not tick:
        # A one-shot check (a folder opened, Check now, app focus, a stream
        # 404) is a fast poll: it never takes a full walk's turn, and never
        # advances the drift sweep (``tick_polls``).  Without the folder state
        # of an earlier walk the scanner walks fully anyway.
        dir_mtime_cap = max(0.0, (st.last_check_ts or now) - SAFETY_BUFFER_S)
        cap_reason = "one_shot"
    elif st.last_check_ts <= 0 or st.tick_polls < 2:
        dir_mtime_cap = None
        cap_reason = "cold_start"
    elif st.tick_polls > 0 and (st.tick_polls % DRIFT_SWEEP_EVERY) == 0:
        dir_mtime_cap = None
        cap_reason = "drift_sweep"
        log.info("freshness: %s drift sweep (full walk) — poll #%d",
                 scan_root, st.tick_polls)
    elif full_walk_overdue:
        # Wall-clock ceiling: even a heavily-relaxed share (cadence pushed
        # toward the 4h max) must run a full walk — and thus ghost cleanup —
        # at least this often, or deleted remote files would linger for ~20h.
        dir_mtime_cap = None
        cap_reason = "full_walk_ceiling"
        log.info("freshness: %s forced full walk — %.1fh since last (ceiling %.1fh)",
                 scan_root, (now - st.last_full_walk_ts) / 3600.0,
                 _FULL_WALK_CEILING_S / 3600.0)
    else:
        dir_mtime_cap = max(0.0, st.last_check_ts - SAFETY_BUFFER_S)

    # The scanner needs (share_id, scan_root, source, on_progress).
    # For freshness polls we don't surface progress on the scan WebSocket;
    # the scanner will broadcast scan_progress anyway via its on_progress
    # callback — pass None to keep that quiet for the freshness path.
    _reg.inflight[scan_root] = now
    t0 = time.time()
    plan: dict = {}
    try:
        from soniqboom.core.scanner import start_remote_scan

        # Use the plan RETURNED by this scan — never get_progress().last_plan.
        # That global is process-wide + last-writer-wins, so a concurrent
        # sibling-share scan (background tick vs. a folder-open check_now)
        # would overwrite it and make THIS share record the OTHER share's
        # new-track count into its cadence + fire a mis-attributed toast.
        plan = dict(await start_remote_scan(
            share_id="",  # freshness-triggered scans don't need share_id
            scan_root=scan_root,
            source=source,
            on_progress=None,  # quiet — freshness doesn't drive scan badge
            dir_mtime_cap=dir_mtime_cap,
            # files earlier scans couldn't store wait until they change
            auto=True,
        ) or {})
    except Exception as exc:
        log.warning("freshness: scan of %s failed: %s", scan_root, exc)
    finally:
        latency_ms = (time.time() - t0) * 1000
        _reg.inflight.pop(scan_root, None)
        st.last_check_ts = time.time()
        st.total_polls += 1
        if tick and not plan.get("stopped"):
            # (a poll Settings › Stop ended doesn't use up its turn: a drift
            #  sweep / cold-start walk it was is still due)
            st.tick_polls += 1
        # Reset the full-walk ceiling clock ONLY on the scanner's authoritative
        # "a full walk completed and ghost cleanup was authorized" signal —
        # NOT merely because we requested dir_mtime_cap=None.  A deduped scan
        # (concurrent admin re-index) or a crashed scan returns {} → falsy; a
        # partial/zero-listing walk returns full_walk_ok False.  Stamping on
        # any of those would defer ghost cleanup by another ceiling interval
        # (indefinitely, on a chronically-degraded share) while telemetry
        # falsely reported a clean full walk.
        if plan.get("full_walk_ok"):
            st.last_full_walk_ts = st.last_check_ts

    # Telemetry: structured one-liner.
    walked  = int(plan.get("walked", 0))
    extract = int(plan.get("extract", 0))
    # "new" = genuinely-new files (store misses).  Cadence is driven off
    # THIS, not extract: extract also counts re-extracts (drift / a share
    # stuck on mtime=0), which would otherwise pin a churning share to the
    # 5-min floor forever.  Fall back to extract for pre-"new" scan plans.
    new     = int(plan.get("new", extract))
    skip    = int(plan.get("skip", 0))
    mtime_refresh = int(plan.get("mtime_refresh", 0))
    log.info(
        "freshness: share=%s walked=%d fresh=%d new=%d skip=%d mtime_refresh=%d "
        "latency_ms=%.0f cadence_min=%.1f reason=%s cap=%s",
        scan_root, walked, extract, new, skip, mtime_refresh,
        latency_ms, st.adaptive_interval() / 60.0, reason, cap_reason,
    )

    # Record change for adaptive cadence + fire toast callback.  Use NEW
    # arrivals, not extract (re-extracts must not tighten the cadence).
    if new > 0:
        st.record_change(new, time.time())
        _save_state()
        cb = _reg.on_new_tracks
        if cb is not None:
            try:
                # Sample new track titles from the plan (if available).  The
                # scanner doesn't currently expose this; the WS event just
                # carries the count + scan_root, frontend can fetch detail.
                await cb(scan_root, new, [])
            except Exception:
                log.exception("freshness: on_new_tracks callback raised")

    return plan


# ── Public API ──────────────────────────────────────────────────────────────

async def start(
    *,
    data_dir: Path,
    source_lookup: Callable[[str], object],
    on_new_tracks: Callable[[str, int, list[str]], Awaitable[None]] | None = None,
) -> None:
    """Initialise the freshness system and launch a poll loop per remote share.

    Call once at server startup, after the FileSource registry is loaded.
    """
    if _reg.enabled:
        return
    _reg.enabled = True
    _reg.data_dir = data_dir
    _reg.state_file = data_dir / "freshness_state.json"
    _reg.source_lookup = source_lookup
    _reg.on_new_tracks = on_new_tracks
    _load_state()

    # Bootstrap a poll loop for every share that's already registered
    # in the persistence dirs list.  We re-arm via add_share() when the
    # admin adds new shares later.
    try:
        from soniqboom.core.data import list_scan_dirs as _list_dirs
        dirs = await _list_dirs()
        for d in dirs:
            path = str(d.get("path", ""))
            if is_remote_path(path):
                await add_share(path)
    except Exception:
        log.exception("freshness: initial share discovery failed")

    # Prune stale non-mountpoint states left over from a previous run.  One-shot
    # triggers (folder-open / stream-404 / app-focus) persist a ShareState for
    # whatever SUBFOLDER they ran on; those are not configured shares.  Now that
    # every real share is armed, any loaded state without a matching poll-loop
    # task is such an orphan — drop it so the freshness file + admin UI only
    # ever reflect real share mountpoints (and the file stops growing).
    orphans = [sr for sr in list(_reg.states) if sr not in _reg.tasks]
    for sr in orphans:
        _reg.states.pop(sr, None)
    if orphans:
        _save_state()
        log.info("freshness: pruned %d stale non-mountpoint state(s)", len(orphans))

    log.info("freshness: started (%d share(s) armed)", len(_reg.tasks))


async def stop() -> None:
    """Cancel all per-share loops and flush state."""
    if not _reg.enabled:
        return
    _reg.enabled = False
    tasks = list(_reg.tasks.values())
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
    _reg.tasks.clear()
    _save_state()
    log.info("freshness: stopped")


async def add_share(scan_root: str) -> None:
    """Arm a poll loop for *scan_root* (idempotent)."""
    if not _reg.enabled:
        return
    if scan_root in _reg.tasks:
        return
    if not is_remote_path(scan_root):
        return
    from soniqboom.core import catalogue
    if catalogue.is_catalogue_root(scan_root):
        return          # index-managed: never polled (core/catalogue.py)
    _reg.tasks[scan_root] = asyncio.create_task(
        _share_poll_loop(scan_root),
        name=f"freshness.poll[{scan_root}]",
    )


async def remove_share(scan_root: str) -> None:
    """Disarm a poll loop (e.g. admin removed the share)."""
    task = _reg.tasks.pop(scan_root, None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    _reg.states.pop(scan_root, None)
    _save_state()
    try:
        from soniqboom.core import remote_dirstate
        remote_dirstate.forget(scan_root)
    except Exception:                                   # noqa: BLE001
        pass


# The one-shot checks running now (``check_now``) — the shutdown's "scans"
# step cancels them with the other store writers
# (``scanner.stop_background_writers``).
_oneshot_tasks: "set[asyncio.Task]" = set()


async def check_now(scan_root: str, *, reason: str = "user") -> dict:
    """Fire an immediate freshness scan for *scan_root*.

    Returns the plan dict (walked/extract/skip/...) from the scanner.
    Used by:
      * admin "Check now" button (reason="user")
      * stream-404 hook (reason="stream_404")
      * on-folder-open frontend trigger (reason="folder_open")
      * on-app-focus frontend trigger (reason="app_focus")

    Unlike the background loop, this BYPASSES the pool-pressure gate —
    the user is actively waiting on the result.
    """
    if not is_remote_path(scan_root):
        return {}
    from soniqboom.core import catalogue
    if catalogue.is_catalogue_path(scan_root):
        return {}       # a catalogue root or folder: never walked (core/catalogue.py)
    # Ensure a state object exists even for shares we haven't auto-armed
    # (e.g. share was added since startup).
    _reg.states.setdefault(scan_root, ShareState(scan_root=scan_root))
    me = asyncio.current_task()
    if me is not None:
        _oneshot_tasks.add(me)
    try:
        return await _poll_share(scan_root, reason=reason)
    finally:
        if me is not None:
            _oneshot_tasks.discard(me)


def get_status() -> list[dict]:
    """Return per-share status for the admin UI.

    Each entry: {scan_root, last_check_ts, next_check_ts,
                 cadence_seconds, total_polls, total_new_tracks,
                 inflight, samples}
    """
    now = time.time()
    out = []
    for scan_root, st in _reg.states.items():
        # Only surface configured share mountpoints — those with a live poll
        # loop armed via add_share().  One-shot triggers (folder-open /
        # stream-404 / app-focus) call check_now() on a SUBFOLDER, which
        # setdefault()s a ShareState to run the poll; those are internal and
        # must NOT appear in the admin list as if they were shares.
        if scan_root not in _reg.tasks:
            continue
        out.append({
            "scan_root":         scan_root,
            "last_check_ts":     st.last_check_ts,
            "next_check_ts":     st.next_check_ts,
            "cadence_seconds":   round(st.adaptive_interval(), 1),
            "total_polls":       st.total_polls,
            "total_new_tracks":  st.total_new_tracks,
            "inflight":          scan_root in _reg.inflight,
            "samples":           len(st.change_intervals),
            "armed":             scan_root in _reg.tasks,
            "seconds_since_check": (
                round(now - st.last_check_ts, 1) if st.last_check_ts > 0 else None
            ),
            "seconds_until_next":  (
                round(max(0, st.next_check_ts - now), 1)
                if st.next_check_ts > 0 else None
            ),
        })
    out.sort(key=lambda d: d["scan_root"])
    return out


def is_enabled() -> bool:
    return _reg.enabled
