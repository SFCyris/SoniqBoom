# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How the voice mixer's checkpoint runs (``api/voices.py``: sidmix, gmemix,
``oplvoices --serve``) fail — never into an error the mixer shows when a
render from the start can still make the mix:

* an AdLib branch's "done" may come after the resampler reading its FIFO has
  exited (a low-priority branch on a busy host): the mix is still done;
* a branch that dies part-way gives way to the render from the start;
* a run whose own process has exited counts as gone at once;
* gmemix under a process limit skips the checkpoints it can't fork and runs
  on (it used to end).

Stand-ins speak the helpers' protocol; no real oplvoices is needed."""
from __future__ import annotations

import asyncio
import os
import resource
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from soniqboom.api import voices

ROOT = Path(__file__).resolve().parent.parent
VGZ = ROOT / "internal" / "testdata" / "game" / "09.vgz"
RATE = 49716

_FAKE_OPL = r'''
import os, sys, time, signal
DELAY = float(os.environ.get("FAKE_DONE_DELAY", "0"))
DIE = os.environ.get("FAKE_DIE") == "1"        # (the branch writes 1 s, then dies)
RATE = 49716
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
def say(s):
    os.write(1, (s + "\n").encode())
say(f"ready {RATE} 2 18 1")
for k in range(12):
    say(f"snap {k * RATE}")
say(f"end {12 * RATE}")
buf = b""
while True:
    chunk = os.read(0, 4096)
    if not chunk:
        break
    buf += chunk
    while b"\n" in buf:
        line, buf = buf.split(b"\n", 1)
        p = line.decode().split(" ", 4)
        if p[0] != "branch":
            continue
        bid, frame, path = p[1], int(p[3]), p[4]
        snap = (frame // RATE) * RATE
        first = snap - snap % 1381
        pid = os.fork()
        if pid == 0:
            fd = None
            for _ in range(500):
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError:
                    time.sleep(0.01)
            os.set_blocking(fd, True)
            data = b"\x10\x00\x20\x00" * (RATE * (1 if DIE else 2))
            v = memoryview(data)
            while v:
                v = v[os.write(fd, v):]
            if DIE:
                os._exit(9)
            os.close(fd)
            time.sleep(DELAY)
            say(f"done {bid} {first + 2 * RATE}")
            os._exit(0)
        say(f"branch {bid} {first} {pid}")
'''


@pytest.fixture
def fake_opl(tmp_path, monkeypatch):
    from soniqboom.api import stream
    from soniqboom.core import conversion_cache
    if not shutil.which(stream.settings.ffmpeg_path or "ffmpeg"):
        pytest.skip("ffmpeg not present")
    body = tmp_path / "fake_oplvoices.py"
    body.write_text(_FAKE_OPL)
    tool = tmp_path / "oplvoices"
    tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n')
    tool.chmod(0o755)
    src_file = tmp_path / "t.a2m"
    src_file.write_bytes(b"\0" * 64)
    ref = tmp_path / "ref.wav"
    ref.write_bytes(b"RIFF")
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    monkeypatch.setattr(voices, "_oplvoices_binary", lambda: str(tool))
    monkeypatch.setattr(voices, "_oplvoices_serves", lambda b: True)
    monkeypatch.setattr(voices, "_sidecar_names", lambda t, s: ["OPL 1", "OPL 2", "OPL 3"])
    monkeypatch.setattr(voices, "_wav_frames", lambda w: 12 * 44100)
    monkeypatch.setattr(voices, "_adlib_rate", lambda: RATE)

    async def cached(key):
        return ref
    monkeypatch.setattr(conversion_cache, "get_cached", cached)

    async def subsong(src, s):
        return 0
    monkeypatch.setattr(voices, "_adlib_subsong", subsong)
    fell_back = []

    async def from_start(job, *a, **k):
        fell_back.append(job.key)
        job.ready, job.done = 12 * 44100, True
    monkeypatch.setattr(voices, "_adlib_job", from_start)
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    yield {"family": "adlib", "src": src_file, "cache_key": "k", "pin": None}, fell_back, monkeypatch
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None


async def _settle():
    for j in list(voices._JOBS.values()):
        j.close()
    voices._JOBS.clear()
    runs = list(voices._SIDMIX_RUNS.values())
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    for r in runs:
        r.close()
    for r in runs:
        if not r.task.done():
            await asyncio.wait_for(r.task, 5)


def _go(run):
    async def main():
        try:
            return await run()
        finally:
            await _settle()
    return asyncio.run(main())


async def _until_settled(job, limit=30.0):
    end = time.monotonic() + limit
    while not job.done and not job.error and time.monotonic() < end:
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("delay", [0.0, 0.6])
def test_an_adlib_branch_done_after_its_resampler_exited_is_still_done(fake_opl, delay):
    src, fell_back, mp = fake_opl
    mp.setenv("FAKE_DONE_DELAY", str(delay))

    async def run():
        job = await voices._start_job(None, f"t{delay}", 0, "mix", 0b101, src, 5 * 44100)
        await _until_settled(job)
        assert job.done and not job.error and not fell_back, (job.error, fell_back)
        assert job.base > 0 and job.base % 1225 == 0                # (on the --align grid)
        assert job.frames_ready() > job.base
    _go(run)


def test_an_adlib_branch_that_dies_part_way_gives_way_to_the_render_from_the_start(fake_opl):
    src, fell_back, mp = fake_opl
    mp.setenv("FAKE_DIE", "1")

    async def run():
        job = await voices._start_job(None, "tdie", 0, "mix", 0b11, src, 5 * 44100)
        await _until_settled(job, 60)
        assert not job.error, job.error
        assert fell_back == [("tdie", 0, "mix", 0b11)]
        assert job.base == 0 and not job.sidmix and not (job.work / "branch.pcm").exists()
    _go(run)


class _Run:
    """A stand-in checkpoint run: one checkpoint at 0; its branch "starts"
    and then fails (``finished`` gets an error)."""
    name, rate, channels, every, total = "fake", 44100, 2, 1, 10 * 44100
    sample_bytes = 2                     # (s16 branches, as a SID / libgme run)
    ended, dead = True, False

    def __init__(self):
        self.snaps = [0]
        self.ready = asyncio.Event()
        self.ready.set()
        self.finished: dict = {}
        self.proc = None

    def gone(self):
        return False

    async def branch(self, mask, frame, path):
        Path(path).write_bytes(b"\1\0" * 4 * 1000)
        f = asyncio.get_running_loop().create_future()
        self.finished["b1"] = f
        asyncio.get_running_loop().call_later(0.2, f.set_exception, ValueError("the branch died"))
        return "b1", 0


def test_a_branch_that_fails_after_it_started_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    fell = []

    async def run():
        job = voices._Job(("t", 0, "mix", 1), "mix", 44100, 2)
        job.base = None
        r = _Run()

        async def get_run():
            return r

        async def fallback():
            fell.append(job.files[:])
            job.ready, job.done = 10 * 44100, True
        await voices._branch_job(job, 3 * 44100, get_run, 1, fallback, "x")
        assert fell == [[]] and job.done and not job.error
        assert job.base == 0 and not job.sidmix and not (job.work / "branch.pcm").exists()
        job.close()
    asyncio.run(run())


def test_a_run_whose_process_exited_is_gone():
    r = voices._SidMixRun.__new__(voices._SidMixRun)
    r.dead = False

    class P:
        returncode = None
    r.proc = P()
    assert not r.gone()
    r.proc.returncode = -9
    assert r.gone()


@pytest.mark.skipif(not VGZ.is_file(), reason="fixture 09.vgz not present")
def test_gmemix_under_a_process_limit_runs_on_without_the_checkpoints_it_cant_fork(tmp_path):
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        pytest.skip("libgme not available")
    data, duration, fade_at = voices.gme_inputs(VGZ, 0)
    lead = gme_voices.lead_in_frames(data, 0)
    fade = gme_voices.fade_ms(duration, fade_at)
    dp = tmp_path / "tune.bin"
    dp.write_bytes(data)
    n = int(subprocess.run(["sh", "-c", f"ps -U {os.getuid()} -o pid= | wc -l"],
                           capture_output=True, text=True).stdout.strip())

    def limit():
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        resource.setrlimit(resource.RLIMIT_NPROC, (n + 4, hard))
    p = subprocess.Popen([sys.executable, "-m", "soniqboom.core.gmemix", "--data", str(dp),
                          "--frames", str(40 * 44100), "--lead", str(lead),
                          "--fade", f"{fade[0]},{fade[1]}"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         start_new_session=True, preexec_fn=limit)
    try:
        events, buf = [], b""
        end = time.monotonic() + 30
        while time.monotonic() < end and not any(e.startswith("end") for e in events):
            r, _, _ = select.select([p.stdout], [], [], 0.2)
            if r:
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    events.append(line.decode())
        if not any("fork" in e for e in events):
            pytest.skip("the process limit left room for every checkpoint here")
        assert p.poll() is None, (p.returncode, p.stderr.read1(2000))
        assert any(e.startswith("end") for e in events), events[-3:]
    finally:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
        p.wait(10)


def test_a_read_ahead_waits_for_the_reference_render_in_progress(monkeypatch):
    """The read-ahead 1.5 s into a play finds the tune's reference render
    still rendering (a VGM of minutes: seconds): its mix run starts when
    that render is stored — not never (a run needs the reference's length);
    not when nothing renders it, nor when the render failed."""
    from soniqboom.core import conversion_cache as cc
    cached: dict = {}

    async def get_cached(k):
        return cached.get(k)
    monkeypatch.setattr(cc, "get_cached", get_cached)
    monkeypatch.setattr(cc, "_inflight", {})

    async def run():
        started = []

        async def start():
            started.append(1)
        src = {"cache_key": "k"}
        await voices._after_reference(src, start)                 # (nothing cached nor rendering)
        assert started == []
        ev = asyncio.Event()
        cc._inflight["k"] = ev
        t = asyncio.ensure_future(voices._after_reference(src, start))
        await asyncio.sleep(0.1)
        assert started == [] and not t.done()
        cached["k"] = Path("/x/ref.wav")
        ev.set()
        await asyncio.wait_for(t, 2)
        assert started == [1]
        ev2 = asyncio.Event()                                       # (a render that fails)
        cc._inflight["k2"] = ev2
        t = asyncio.ensure_future(voices._after_reference({"cache_key": "k2"}, start))
        await asyncio.sleep(0.05)
        ev2.set()                                                   # (as the cache does:
        cc._inflight.pop("k2")                                      #  set, then no longer in flight)
        await asyncio.wait_for(t, 2)
        assert started == [1]
        await voices._after_reference(src, start)                 # (cached: at once)
        assert started == [1, 1]
    asyncio.run(run())


def test_a_mute_while_a_read_ahead_found_no_reference_starts_its_own_run(monkeypatch):
    """gmemix: a read-ahead's start that made no run (no reference yet) is
    not the Mute's answer — the Mute asks for a run of its own."""
    monkeypatch.setattr(voices, "_gmemix_ok", lambda: True)
    asked = []

    async def cmd(src, subsong, warm=False):
        asked.append(warm)
        await asyncio.sleep(0.1)
        return None
    monkeypatch.setattr(voices, "_gmemix_cmd", cmd)
    voices._GMEMIX_STARTING.clear()

    async def run():
        src = {"cache_key": "k"}
        a = asyncio.ensure_future(voices._gmemix_run("g", 0, src, warm=True))
        await asyncio.sleep(0.02)
        b = asyncio.ensure_future(voices._gmemix_run("g", 0, src))
        assert await a is None and await b is None
        assert asked == [True, False]
    asyncio.run(run())


def test_a_late_read_ahead_never_takes_the_playing_tunes_place(monkeypatch):
    """Tune A's read-ahead waits for A's render; meanwhile tune B is played
    and its voices read.  When A's render is stored, A's run is not started
    (``_LAST_WARM``) — and a run installed late for A never closes B's
    unused run (``_install_run``)."""
    from soniqboom.core import conversion_cache as cc
    cached: dict = {}

    async def get_cached(k):
        return cached.get(k)
    monkeypatch.setattr(cc, "get_cached", get_cached)
    monkeypatch.setattr(cc, "_inflight", {})
    voices._WARMING.clear()

    async def run():
        started = []

        async def start():
            started.append("A")
        ev = asyncio.Event()
        cc._inflight["kA"] = ev
        voices._LAST_WARM[0] = ("A", 0)                            # (A's voices read: gmemix_warm)
        voices._warm_after_reference("gme", "A", 0, {"cache_key": "kA"}, start)
        await asyncio.sleep(0.05)
        voices._LAST_WARM[0] = ("B", 0)                            # (B played, its voices read)
        cached["kA"] = Path("/x/a.wav")
        ev.set()
        cc._inflight.pop("kA")
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert started == [] and not voices._WARMING
    asyncio.run(run())

    class R:
        def __init__(self, key, used=False):
            self.key, self.used, self.closed = key, used, False

        def close(self, kill=True):
            self.closed = True
    monkeypatch.setattr(voices, "_ensure_sweeper", lambda: None)
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    b = R(("B", 0))
    voices._SIDMIX_RUNS[b.key] = b
    voices._LAST_WARM[0] = ("B", 0)
    a = R(("A", 0))
    voices._install_run(a)                                         # (A's late start)
    assert not b.closed and voices._SIDMIX_RUNS[("B", 0)] is b
    voices._LAST_WARM[0] = ("C", 0)
    c = R(("C", 0))
    voices._install_run(c)                                         # (the newest read's own run)
    assert a.closed and b.closed and list(voices._SIDMIX_RUNS) == [("C", 0)]
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    voices._LAST_WARM[0] = None
