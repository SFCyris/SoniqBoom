# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Under WSL a library folder on a Windows drive (``/mnt/c/…``) is never
watched — WSL delivers no events for edits made in Windows — but ``polled``:
rescanned on a timer that stretches with the rescan's duration, one at a
time, never through the retry path; a drive plugged in is checked at once, an
observer restart leaves its timer alone, and ``summary()`` stays ``ok``.

The real watchdog observer of this platform runs; WSL is faked
(``hostenv.is_wsl`` / ``hostenv.on_windows_drive``), and the scan is a spy
whose queue task takes a set time."""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from soniqboom.core import hostenv, scanner, watcher

pytest.importorskip("watchdog")


def _reset_state(monkeypatch):
    for attr, val in (("enabled", False), ("observer", None), ("watches", {}),
                      ("pending", {}), ("debounce_task", None), ("loop", None),
                      ("supervisor", None), ("arm_lock", None), ("roots", set()),
                      ("status", {}), ("handlers", {}), ("polls", {})):
        monkeypatch.setattr(watcher._state, attr, val)


class Scans:
    """``start_scan`` spy: records each call; the queue task it returns
    takes ``duration`` seconds."""

    def __init__(self):
        self.calls: list = []
        self.duration = 0.0
        self.cancelled = 0

    async def start_scan(self, dirs, on_progress=None, *, scope=None,
                         rescan_if_running=False, light=False):
        self.calls.append({"dirs": sorted(str(d) for d in dirs), "scope": scope,
                           "light": light, "at": time.monotonic()})

        async def _drain():
            try:
                await asyncio.sleep(self.duration)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return asyncio.create_task(_drain())

    def full(self, root) -> list:
        return [c for c in self.calls if not c["scope"] and c["dirs"] == [str(root)]]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Fast timers, the scan spy, and WSL with ``tmp_path/win`` as a
    Windows drive."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(watcher, "_QUIET_SEC", 0.3)
    monkeypatch.setattr(watcher, "_RETRY_BASE_SEC", 0.4)
    monkeypatch.setattr(watcher, "_RETRY_MAX_SEC", 0.8)
    monkeypatch.setattr(watcher, "_RETRY_MISSING_MAX_SEC", 0.8)
    monkeypatch.setattr(watcher, "_FALLBACK_POLL_SEC", 0.6)
    monkeypatch.setattr(watcher, "_SUPERVISE_SEC", 0.1)
    monkeypatch.setattr(watcher, "_WINDOWS_POLL_SEC", 0.5)
    monkeypatch.setattr(watcher, "_WINDOWS_POLL_FACTOR", 20.0)
    monkeypatch.setattr(watcher, "_WINDOWS_POLL_MAX_SEC", 3.0)
    scans = Scans()
    monkeypatch.setattr(scanner, "start_scan", scans.start_scan)
    win = (tmp_path / "win").resolve()
    win.mkdir()
    monkeypatch.setattr(hostenv, "is_wsl", lambda: True)
    monkeypatch.setattr(hostenv, "on_windows_drive",
                        lambda p, mounts=None: p == str(win) or p.startswith(str(win) + "/"))
    # Never armed: a watch scheduled on a Windows-drive root fails the test.
    real = watcher._schedule_blocking
    armed: list = []

    def _spy(observer, handler, abs_p):
        armed.append(abs_p)
        return real(observer, handler, abs_p)
    monkeypatch.setattr(watcher, "_schedule_blocking", _spy)
    return {"scans": scans, "win": win, "armed": armed, "tmp": tmp_path}


async def _until(pred, timeout=8.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


async def test_a_windows_drive_root_is_polled_and_never_armed_beside_a_watched_one(env):
    win, scans = env["win"] / "Music", env["scans"]
    win.mkdir()
    lin = (env["tmp"] / "linux").resolve()
    lin.mkdir()
    await watcher.start([str(win), str(lin)])
    real_arm, rearms = watcher._arm, []

    async def _arm_spy(root, *, retry=False):
        if retry:
            rearms.append(root)
        return await real_arm(root, retry=retry)
    watcher._arm = _arm_spy
    try:
        assert str(win) not in watcher._state.watches
        assert str(lin) in watcher._state.watches
        assert env["armed"] == [str(lin)]
        st = watcher.root_status(str(win))
        assert st["state"] == "polled" and st["reason"] == "Windows drive", st
        assert st["polling"] is True and st["retry_in_s"] is None
        assert st["poll_interval_s"] == 0                  # (int of the patched 0.5 s)
        assert watcher.root_status(str(lin))["state"] == "watching"
        assert watcher.summary() == {"state": "ok", "roots": 2, "watching": 1,
                                     "not_watching": 0, "missing": 0, "polled": 1}
        # Not polled at start (the next check is one interval away)…
        assert scans.full(win) == []
        # …then on the timer, and never re-armed meanwhile.
        assert await _until(lambda: len(scans.full(win)) >= 2), scans.calls
        assert env["armed"] == [str(lin)]
        assert rearms == []                                # never the retry path
        assert watcher.root_status(str(win))["state"] == "polled"
        assert watcher.root_status(str(win))["last_poll_ts"] is not None
    finally:
        watcher._arm = real_arm
        await watcher.stop()


async def test_the_interval_stretches_with_the_rescan_and_one_poll_at_a_time(env):
    win, scans = env["win"], env["scans"]
    scans.duration = 0.1                       # → 20 × 0.1 = 2.0 s (> 0.5 s base)
    await watcher.start([str(win)])
    try:
        assert await _until(lambda: len(scans.full(win)) >= 1)
        st = watcher._state.status[str(win)]
        assert await _until(lambda: st.get("poll_interval", 0) >= 1.9)
        finish_to_next = st["next_poll"] - time.time()
        assert 1.7 < finish_to_next <= 2.1, finish_to_next
        assert watcher.root_status(str(win))["poll_interval_s"] == 2
        # The second poll is the stretched interval after the first finished.
        assert await _until(lambda: len(scans.full(win)) >= 2, timeout=6)
        gap = scans.full(win)[1]["at"] - scans.full(win)[0]["at"]
        assert 2.0 <= gap < 3.5, gap
        # A rescan that takes long: capped at the maximum.
        assert watcher._windows_interval(1000.0) == 3.0
        assert watcher._windows_interval(0.0) == 0.5
    finally:
        await watcher.stop()

    # One at a time: a rescan longer than the base interval is never joined
    # by another poll of the same root.
    scans.calls.clear()
    scans.duration = 1.5
    await watcher.start([str(win)])
    try:
        assert await _until(lambda: len(scans.full(win)) >= 1)
        await asyncio.sleep(1.2)               # base 0.5 s and 12 supervision passes later
        assert len(scans.full(win)) == 1, scans.calls
        assert not watcher._state.polls[str(win)].done()
    finally:
        await watcher.stop()
    # (the stop cancelled the poll, never the scan it waited for)
    assert scans.cancelled == 0


async def test_a_missing_windows_folder_is_polled_at_once_when_it_is_there(env, monkeypatch):
    win, scans = env["win"] / "USB", env["scans"]
    monkeypatch.setattr(watcher, "_WINDOWS_POLL_SEC", 5.0)  # (at once ≠ an interval later)
    scans.duration = 0.1
    await watcher.start([str(win)])
    try:
        assert watcher.root_status(str(win))["state"] == "missing"
        win.mkdir()                                        # the drive is plugged in
        t0 = time.monotonic()
        assert await _until(lambda: scans.full(win))
        assert watcher.root_status(str(win))["state"] == "polled"
        # at the re-arm (≤ 0.8 s retry + a pass), not a whole interval (5 s) later
        assert scans.full(win)[0]["at"] - t0 < 2.5
        # …by its own poll (waits for the scan, stretches: 20 × 0.1 s), not the
        # fallback poll of a root that couldn't be watched.
        st = watcher._state.status[str(win)]
        assert await _until(lambda: st["poll_interval"] >= 1.9, timeout=2.0), st
        assert env["armed"] == []
    finally:
        await watcher.stop()


async def test_the_supervisor_never_waits_for_a_windows_drive_scan(env):
    """While a long rescan of a Windows-drive root is out, another root is
    still re-armed on its own schedule."""
    win, scans = env["win"], env["scans"]
    scans.duration = 6.0
    lin = (env["tmp"] / "plugged").resolve()
    await watcher.start([str(win), str(lin)])
    try:
        assert watcher.root_status(str(lin))["state"] == "missing"
        assert await _until(lambda: scans.full(win))          # the poll is out…
        poll = watcher._state.polls[str(win)]
        lin.mkdir()                                            # …and the other folder appears
        t0 = time.monotonic()
        assert await _until(lambda: watcher.root_status(str(lin))["state"] == "watching",
                            timeout=4.0)
        assert time.monotonic() - t0 < 4.0 and not poll.done()
    finally:
        await watcher.stop()


async def test_an_unplugged_windows_folder_turns_missing_and_comes_back(env):
    win, scans = env["win"] / "Stick", env["scans"]
    win.mkdir()
    await watcher.start([str(win)])
    try:
        assert watcher.root_status(str(win))["state"] == "polled"
        win.rmdir()
        assert await _until(lambda: watcher.root_status(str(win))["state"] == "missing")
        assert scans.full(win) == []                       # (no rescan of a missing folder)
        assert watcher.summary()["missing"] == 1 and watcher.summary()["state"] == "ok"
        st_before = watcher._state.status[str(win)]
        assert st_before.get("poll_interval") == 0.5             # (kept while missing)
        win.mkdir()
        assert await _until(lambda: scans.full(win))
        assert watcher.root_status(str(win))["state"] == "polled"
    finally:
        await watcher.stop()


async def test_an_observer_restart_keeps_the_timer_of_a_polled_root(env):
    win, scans = env["win"], env["scans"]
    lin = (env["tmp"] / "linux").resolve()
    lin.mkdir()
    await watcher.start([str(win), str(lin)])
    try:
        st = watcher._state.status[str(win)]
        st["last_poll"] = 123.0
        st["next_poll"] = time.time() + 60
        await watcher._restart_observer()
        after = watcher._state.status[str(win)]
        assert after is st and after["state"] == "polled"
        assert after["next_poll"] == st["next_poll"] and after["last_poll"] == 123.0
        assert watcher._state.status[str(lin)]["state"] == "retrying"
        # The supervisor re-arms the Linux root, the Windows one stays polled.
        assert await _until(lambda: watcher.root_status(str(lin))["state"] == "watching")
        assert watcher.root_status(str(win))["state"] == "polled"
        assert str(win) not in env["armed"]
    finally:
        await watcher.stop()


async def test_adding_a_polled_root_again_keeps_its_timer(env):
    win = env["win"]
    await watcher.start([str(win)])
    try:
        st = watcher._state.status[str(win)]
        st["next_poll"] = nxt = time.time() + 99
        await watcher.add_root(str(win))
        assert watcher._state.status[str(win)] is st and st["next_poll"] == nxt
    finally:
        await watcher.stop()


async def test_removal_clears_the_state_and_its_poll(env):
    win, scans = env["win"], env["scans"]
    scans.duration = 5.0
    await watcher.start([str(win)])
    try:
        assert await _until(lambda: scans.full(win))
        poll = watcher._state.polls[str(win)]
        await watcher.remove_root(str(win))
        assert watcher.root_status(str(win)) is None
        assert str(win) not in watcher._state.polls
        await asyncio.sleep(0.05)
        assert poll.cancelled() or poll.done()
        n = len(scans.full(win))
        await asyncio.sleep(1.0)
        assert len(scans.full(win)) == n                   # never polled again
        assert watcher.summary() == {"state": "ok", "roots": 0, "watching": 0,
                                     "not_watching": 0, "missing": 0, "polled": 0}
    finally:
        await watcher.stop()
    assert scans.cancelled == 0


async def test_the_start_log_counts_polled_roots_on_their_own(env, caplog):
    win = env["win"]
    caplog.set_level(logging.INFO, logger="soniqboom.core.watcher")
    await watcher.start([str(win)])
    try:
        line = [r.getMessage() for r in caplog.records if "started with" in r.getMessage()]
        assert line == ["watcher: started with 0 watch(es), 1 root(s) on a Windows drive "
                        "checked on a timer"], line
        assert "not watched" not in line[0]
    finally:
        await watcher.stop()


# ── not WSL: exactly as before ───────────────────────────────────────────────

async def test_off_wsl_nothing_is_polled_and_the_answers_are_unchanged(monkeypatch, tmp_path, caplog):
    """macOS / plain Linux: the Windows-drive check is never made, every root
    is armed, ``summary()`` has no ``polled`` key and ``_public`` reports
    the fallback interval as before."""
    _reset_state(monkeypatch)
    monkeypatch.setattr(watcher, "_SUPERVISE_SEC", 0.1)
    monkeypatch.setattr(hostenv, "is_wsl", lambda: False)
    monkeypatch.setattr(hostenv, "on_windows_drive",
                        lambda *a, **k: pytest.fail("Windows-drive check off WSL"))
    calls = []

    async def spy(dirs, *a, **k):
        calls.append(dirs)
    monkeypatch.setattr(scanner, "start_scan", spy)
    root = (tmp_path / "Music").resolve()
    root.mkdir()
    caplog.set_level(logging.INFO, logger="soniqboom.core.watcher")
    await watcher.start([str(root)])
    try:
        assert watcher.root_status(str(root))["state"] == "watching"
        assert watcher.summary() == {"state": "ok", "roots": 1, "watching": 1,
                                     "not_watching": 0, "missing": 0}
        assert [r.getMessage() for r in caplog.records if "started with" in r.getMessage()] \
            == ["watcher: started with 1 watch(es)"]
        st = {"state": "retrying", "polling": True, "attempts": 1}
        assert watcher._public(st)["poll_interval_s"] == int(watcher._FALLBACK_POLL_SEC)
        assert watcher._public({"state": "watching"})["poll_interval_s"] is None
    finally:
        await watcher.stop()
    assert watcher.summary() == {"state": "off", "roots": 0, "watching": 0,
                                 "not_watching": 0, "missing": 0}
