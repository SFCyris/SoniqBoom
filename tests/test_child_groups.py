# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A child's own children die with it (GitHub #49).

``uade123 -g`` on a tune that never ends was killed by ``forksafe.run``'s
timeout, but its ``uadecore`` went on, re-parented to init, spinning a core
until the next restart.  Every ``forksafe.spawn`` child (on the server's
loop) and every ``forksafe.run`` with a timeout now leads a session of its
own, and its kill — the timeout's included — ends its whole process group.
Here a shell plays ``uade123``: it starts a long ``sleep`` (its "uadecore")
and waits for it."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest

from soniqboom.core import forksafe

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


def _parent(pidfile) -> list[str]:
    """A parent that starts a child of its own (pid written to ``pidfile``)
    and waits for it — as ``uade123`` waits on ``uadecore``."""
    return ["/bin/sh", "-c", f'sleep 300 & echo $! > "{pidfile}"; wait']


def _child_pid(pidfile, within: float = 5.0) -> int:
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            txt = pidfile.read_text().strip()
            if txt:
                return int(txt)
        except OSError:
            pass
        time.sleep(0.02)
    raise AssertionError("the parent never started its child")


def _running(pid: int) -> bool:
    """Whether ``pid`` still runs (a zombie waiting for init to reap it
    counts as ended).  The listing must show this process itself — an empty
    one (``ps`` failed) would make every check below pass."""
    from soniqboom.core import procinfo
    table = procinfo.process_table()
    assert os.getpid() in table, "the process listing is empty"
    row = table.get(pid)
    return bool(row) and not row[1].startswith("Z")


def _gone_within(pid: int, s: float = 3.0) -> bool:
    end = time.monotonic() + s
    while time.monotonic() < end:
        if not _running(pid):
            return True
        time.sleep(0.05)
    return False


def _cleanup(pid: int) -> None:
    """End a test's leftover ``sleep 300`` — only while ``pid`` still runs
    that (it may have ended and its pid be another's)."""
    from soniqboom.core import procinfo
    row = procinfo.process_table().get(pid)
    if row and "sleep 300" in row[2]:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@posix
def test_a_run_cut_short_by_its_timeout_ends_what_its_child_started(tmp_path):
    pidfile = tmp_path / "child.pid"
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        forksafe.run(_parent(pidfile), capture_output=True, timeout=2)
    assert time.monotonic() - t0 < 10
    child = _child_pid(pidfile)
    try:
        assert _gone_within(child), "the timed-out parent's child is still running"
    finally:
        _cleanup(child)


@posix
def test_without_a_session_the_child_outlives_its_parent_as_before(tmp_path):
    """The other side (and proof the check above can fail): asked for no
    session, only the parent is killed."""
    pidfile = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        forksafe.run(_parent(pidfile), capture_output=True, timeout=2, new_session=False)
    child = _child_pid(pidfile)
    try:
        assert _running(child)
    finally:
        _cleanup(child)


@posix
@pytest.mark.parametrize("timeout, kw, own", [(5, {}, True), (None, {}, False),
                                               (5, {"new_session": False}, False),
                                               (5, {"start_new_session": False}, False),
                                               (None, {"new_session": True}, True)])
def test_a_run_has_a_session_of_its_own_only_with_a_timeout(timeout, kw, own):
    """A run without a timeout (an interactive helper of the command line)
    keeps the caller's session and terminal; asked, either way, on every
    platform alike."""
    r = forksafe.run([sys.executable, "-I", "-c", "import os; print(os.getpid(), os.getsid(0))"],
                     capture_output=True, text=True, timeout=timeout, **kw)
    pid, sid = map(int, r.stdout.split())
    assert (sid == pid) is own
    if not own:
        assert sid == os.getsid(0)


@posix
def test_a_run_interrupted_by_an_exception_ends_its_group(tmp_path, monkeypatch):
    """A run whose wait is interrupted (Ctrl-C in a thread's ``communicate``)
    kills the group too."""
    pidfile = tmp_path / "child.pid"
    real = subprocess.Popen.communicate

    def interrupted(self, *a, **k):
        _child_pid(pidfile)
        raise KeyboardInterrupt
    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        forksafe.run(_parent(pidfile), capture_output=True, timeout=30)
    monkeypatch.setattr(subprocess.Popen, "communicate", real)
    child = _child_pid(pidfile)
    try:
        assert _gone_within(child)
    finally:
        _cleanup(child)


def _loops():
    out = ["uvloop"]
    if sys.platform != "darwin":
        out.append("asyncio")       # (macOS' standard loop: a session needs a fork — not given)
    return out


def _on(loop: str, coro_fn):
    if loop == "uvloop":
        import uvloop
        return uvloop.run(coro_fn())
    return asyncio.run(coro_fn())


@posix
@pytest.mark.parametrize("loop", _loops())
@pytest.mark.parametrize("how", ["kill", "terminate", "timeout"])
def test_a_spawned_parent_killed_ends_what_it_started(tmp_path, loop, how):
    pidfile = tmp_path / "child.pid"

    async def go():
        proc = await forksafe.spawn(*_parent(pidfile), stdout=asyncio.subprocess.DEVNULL)
        await asyncio.to_thread(_child_pid, pidfile)
        assert os.getsid(proc.pid) == proc.pid
        if how == "timeout":                 # (the renderers' pattern: wait_for, then kill)
            try:
                await asyncio.wait_for(proc.wait(), 0.3)
            except asyncio.TimeoutError:
                proc.kill()
        else:
            getattr(proc, how)()
        await proc.wait()
        # (ended: signalled again it answers as asyncio does)
        with pytest.raises(ProcessLookupError):
            proc.kill()
    _on(loop, go)
    child = _child_pid(pidfile)
    try:
        assert _gone_within(child), "the killed parent's child is still running"
    finally:
        _cleanup(child)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS' standard asyncio loop")
def test_on_macos_standard_loop_a_spawn_gets_no_session_unasked(tmp_path):
    async def go():
        proc = await forksafe.spawn(sys.executable, "-I", "-c", "pass")
        await proc.wait()
        return proc
    proc = asyncio.run(go())
    assert not getattr(proc, "_sb_group", False)

    async def sid():
        proc = await forksafe.spawn(sys.executable, "-I", "-c", "import os; print(os.getsid(0))",
                                    stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        return int(out)
    assert asyncio.run(sid()) == os.getsid(0)          # (the caller's session: no fork)


@posix
def test_a_reaped_child_s_group_is_never_signalled(monkeypatch):
    """Once the child is reaped its pid (the group's id) may be another's:
    the group is left alone and the call answers as before."""
    sent = []
    monkeypatch.setattr(forksafe.os, "killpg", lambda *a: sent.append(a))
    assert forksafe._signal_group(4242, 0, signal.SIGKILL) is False
    assert forksafe._signal_group(4242, None, signal.SIGKILL) is True
    assert sent == [(4242, signal.SIGKILL)]




def _worker(pidfile) -> subprocess.Popen:
    """A scan worker (its own process group, as ``scanner._worker_init``)
    running a probe with a timeout, whose decoder starts a child."""
    code = f"""
import os, sys
os.setpgid(0, 0)
from soniqboom.core import forksafe
forksafe.run(["/bin/sh", "-c", 'sleep 300 & echo $$ $! > "{pidfile}"; wait'],
             capture_output=True, timeout=120)
"""
    return subprocess.Popen([sys.executable, "-c", code])


def _decoder(pidfile, within=10.0) -> "tuple[int, int]":
    end = time.monotonic() + within
    while time.monotonic() < end:
        try:
            parts = pidfile.read_text().split()
            if len(parts) == 2:
                return int(parts[0]), int(parts[1])
        except OSError:
            pass
        time.sleep(0.05)
    raise AssertionError("the worker's decoder never started")


@posix
def test_a_killed_scan_worker_takes_its_probes_decoder_with_it(tmp_path, monkeypatch):
    """The decoder left the worker's group (a session of its own): killing
    the worker's group alone missed it, and its timeout died with the
    worker.  ``scanner._kill_worker`` kills the worker's whole tree."""
    from soniqboom.core import scanner
    pidfile = tmp_path / "w.pid"
    w = _worker(pidfile)
    sh, sl = _decoder(pidfile)
    try:
        monkeypatch.setattr(scanner, "_ours", lambda pid: pid == w.pid)

        class _Proc:                     # (a pool's worker as _kill_worker sees it)
            pid = w.pid

            @staticmethod
            def is_alive():
                return w.poll() is None

            @staticmethod
            def kill():
                w.kill()
        scanner._kill_worker(_Proc)
        w.wait(10)
        assert _gone_within(sh) and _gone_within(sl), "the killed worker's decoder still runs"
    finally:
        w.kill()
        w.wait()
        _cleanup(sl)


@posix
def test_killing_the_worker_s_group_alone_would_miss_the_decoder(tmp_path):
    """The other side: what ``_kill_worker`` did before (its group only)."""
    pidfile = tmp_path / "w.pid"
    w = _worker(pidfile)
    sh, sl = _decoder(pidfile)
    try:
        os.killpg(w.pid, signal.SIGKILL)
        w.wait(10)
        assert _running(sl)
    finally:
        for pid in (sh, sl):
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        _cleanup(sl)


@posix
def test_the_server_s_stop_ends_the_runs_its_threads_still_wait_for(tmp_path):
    """A run in a thread leads a session of its own — a Ctrl-C (a signal to
    the server's group) no longer reaches it: ``kill_runs`` (the stop) ends
    it, with what it started."""
    import threading
    pidfile = tmp_path / "t.pid"
    got = {}

    def probe():
        got["r"] = forksafe.run(_parent(pidfile), capture_output=True, timeout=120)
    t = threading.Thread(target=probe)
    t.start()
    child = _child_pid(pidfile)
    try:
        assert forksafe.kill_runs() == 1
        t.join(10)
        assert not t.is_alive() and got["r"].returncode == -signal.SIGKILL
        assert _gone_within(child)
        assert forksafe.kill_runs() == 0                # (none left)
    finally:
        _cleanup(child)


@posix
def test_a_mix_run_s_group_is_killed_also_after_its_leader_ended(monkeypatch):
    """``stream._kill_render_proc``: sidmix's forked branches outlive sidmix
    in its group — its group is signalled whatever the leader's state."""
    from soniqboom.api import stream
    sent = []
    monkeypatch.setattr(stream.os, "killpg", lambda *a: sent.append(a))

    class _Ended:
        pid, returncode, _sb_group = 4242, 0, True

        def kill(self):
            raise AssertionError("not the leader alone")
    stream._kill_render_proc(_Ended())
    assert sent == [(4242, signal.SIGKILL)]
