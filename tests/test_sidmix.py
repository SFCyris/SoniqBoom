# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A SID tune's Mute / Solo mix through sidmix (soniqboom/native/sidmix,
api/voices.py): it starts from the run's checkpoint before the asked frame —
heard at once — instead of rendering the tune from its start.

The server side runs against a fake ``sidmix`` that speaks its protocol (no
build needed); the tool itself is checked against sidplayfp when both are
installed (``sidmix`` on PATH, or ``SIDMIX`` naming it)."""
import asyncio
import os
import shutil
import signal
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom.api import stream as s
from soniqboom.api import voices

RATE = 44100


# ── a fake sidmix ───────────────────────────────────────────────────────────

FAKE = r'''
import array, os, sys
args = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
log = open(os.path.join(here, "calls.log"), "a")
log.write("run " + " ".join(args) + "\n"); log.flush()
if os.path.exists(os.path.join(here, "FAIL")):
    sys.exit(1)
dur = next(float(a[2:]) for a in args if a.startswith("-t"))
every = int(next((a.split("=", 1)[1] for a in args if a.startswith("--every=")), "1"))
ch = 2 if "-s" in args else 1
total = int(dur * 44100)
snaps = list(range(0, total, every * 44100))
import time
slow = os.path.exists(os.path.join(here, "SLOW"))
slowsnap = os.path.exists(os.path.join(here, "SLOWSNAP"))
print(f"ready 44100 {ch} 1 {every}", flush=True)
for f in snaps:
    print(f"snap {f}", flush=True)
    if slowsnap:
        time.sleep(0.1)
print(f"end {total}", flush=True)
for line in sys.stdin:
    p = line.rstrip("\n").split(" ", 4)
    if len(p) < 5 or p[0] != "branch":
        continue
    bid, mask, frame, path = p[1], int(p[2]), int(p[3]), p[4]
    base = max(x for x in snaps if x <= frame)
    log.write(f"branch {mask} {frame} {path}\n"); log.flush()
    print(f"branch {bid} {base} {os.getpid()}", flush=True)
    with open(path, "wb") as fh:                 # each frame: its own number (mod 30000)
        n0 = base
        while n0 < total:
            n = min(44100, total - n0)
            fh.write(array.array("h", [(n0 + i) % 30000 for i in range(n) for _ in range(ch)]).tobytes())
            fh.flush()
            n0 += n
            if slow:
                time.sleep(0.15)
    print(f"done {bid} {total}", flush=True)
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """A fake sidmix (``calls.log`` beside it; there ``FAIL``: it fails,
    ``SLOW``: a branch writes 1 s of tune per 0.15 s, ``SLOWSNAP``: the
    checkpoints come 0.1 s apart), a SID tune being played, the mixer's
    state cleared."""
    tool = tmp_path / "bin" / "sidmix"
    tool.parent.mkdir()
    (tool.parent / "fake_sidmix.py").write_text(FAKE)
    # (a shell wrapper: an interpreter path with a space can't go on a #! line)
    tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{tool.parent / "fake_sidmix.py"}" "$@"\n')
    tool.chmod(0o755)
    work = tmp_path / "render dir"            # (a space: paths go as the rest of the line)
    work.mkdir()
    monkeypatch.setattr(voices, "_render_dir", lambda: str(work))
    monkeypatch.setattr(voices, "_sidmix_binary", lambda: str(tool))
    real_find = s._find_renderer
    monkeypatch.setattr(s, "_find_renderer",                   # (the tab needs a sidplayfp)
                        lambda path, name: "sidplayfp" if name == "sidplayfp" else real_find(path, name))
    track = SimpleNamespace(id="t", format="SID", channels=None, path="t.sid")

    async def resolve(track_id, subsong, request):
        return track_id, track, 0
    monkeypatch.setattr(voices, "_resolve", resolve)
    src = {"family": "sid", "cache_key": "k", "src": tmp_path / "t.sid", "pin": None,
           "duration": 10}
    (tmp_path / "t.sid").write_bytes(b"PSID")
    monkeypatch.setitem(voices._SOURCES, ("t", 0), src)
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    state = SimpleNamespace(tool=tool, track=track, src=src,
                            calls=lambda: (tool.parent / "calls.log").read_text().splitlines()
                            if (tool.parent / "calls.log").exists() else [])
    yield state
    for j in list(voices._JOBS.values()):
        j.close()
    voices._JOBS.clear()
    for r in list(voices._SIDMIX_RUNS.values()):
        r.close()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None


async def _settle():
    """End the jobs and runs of a test inside its event loop."""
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
    """``asyncio.run(run())``, the test's jobs and runs ended inside its loop
    whatever happens — a failed assert must not leave a run mid-start for
    the loop's teardown (on the standard loop a cancelled forked start waits
    there for good)."""
    async def main():
        try:
            return await run()
        finally:
            await _settle()
    return asyncio.run(main())


async def _pcm(start, count, mask=0b110):
    r = await voices.get_voice_pcm("t", kind="mix", mask=mask, start=start, count=count,
                                   subsong=None, request=None, _user=None)
    return r


def _frames(body: bytes):
    import array
    a = array.array("h")
    a.frombytes(body)
    return list(a)


def test_a_mix_comes_from_the_checkpoint_before_the_ask(fake):
    """The mix is a branch of the run at the last checkpoint at or before
    the asked frame less the pre-roll; its frames are the tune's from there
    (not from 0)."""
    async def run():
        start = int(7.3 * RATE)
        t0 = time.monotonic()
        r = await _pcm(start, 4410)
        took = time.monotonic() - t0
        assert r.status_code == 200, r.status_code
        assert _frames(r.body) == [(start + i) % 30000 for i in range(4410)]
        job = voices._JOBS[("t", 0, "mix", 0b110)]
        at = start - int(voices._SIDMIX_PREROLL_S * RATE)
        assert job.sidmix and job.base == (at // RATE) * RATE      # (the checkpoint at or before it)
        assert r.headers["X-Voices-Total"] == str(10 * RATE)
        branches = [c for c in fake.calls() if c.startswith("branch")]
        # (voices 2 and 3 heard; the bits past the tune's one chip: heard)
        assert branches == [f"branch {0b110 | 0x1F8} {at} {job.work / 'branch.pcm'}"]
        return took
    took = _go(run)
    assert took < 5


def test_the_voices_tab_starts_the_run_once_and_a_settings_change_replaces_it(fake, monkeypatch):
    async def run():
        info = await voices.voices_info(fake.track, "t", 0)
        assert info["mute"] and len(info["voices"]) == 3
        for _ in range(100):
            if ("t", 0) in voices._SIDMIX_RUNS and voices._SIDMIX_RUNS[("t", 0)].snaps:
                break
            await asyncio.sleep(0.02)
        first = voices._SIDMIX_RUNS[("t", 0)]
        assert first.snaps[:2] == [0, RATE] and not first.dead
        await voices.voices_info(fake.track, "t", 0)          # (open again: the same run)
        await asyncio.sleep(0.1)
        assert voices._SIDMIX_RUNS[("t", 0)] is first
        assert sum(c.startswith("run ") for c in fake.calls()) == 1
        cmd = first.cmd
        assert "--delay=0" in cmd and any(a.startswith("--nice=") for a in cmd)
        assert "-t10" in cmd and "-m" in cmd and cmd[-1] == str(fake.src["src"])
        # another SID setting: another command — the old run goes
        monkeypatch.setattr(s.settings, "sid_filter", False)
        await voices._sidmix_run(fake.track, "t", 0, fake.src)
        second = voices._SIDMIX_RUNS[("t", 0)]
        assert second is not first and first.dead and "-nf" in second.cmd
        await asyncio.wait_for(first.task, 5)                 # (its process ended)
        await _settle()
    _go(run)


def test_a_seek_back_or_far_ahead_branches_again_a_near_ask_does_not(fake):
    async def run():
        key = ("t", 0, "mix", 0b110)
        r = await _pcm(5 * RATE, 4410)
        assert r.status_code == 200
        job = voices._JOBS[key]
        assert job.base == 4 * RATE                           # (5 s less the pre-roll: 4 s)
        for _ in range(200):                                  # (the fake has written it all)
            if job.done:
                break
            await asyncio.sleep(0.02)
        # near: the same branch
        voices._drop_far_sidmix_job("t", 0, 0b110, 6 * RATE)
        assert voices._JOBS.get(key) is job
        # back, before its first frame: a new branch at the checkpoint before it
        r = await _pcm(int(2.5 * RATE), 4410)
        assert r.status_code == 200
        assert _frames(r.body)[:3] == [(int(2.5 * RATE) + i) % 30000 for i in range(3)]
        back = voices._JOBS[key]
        assert back is not job and back.base == 2 * RATE and not job.work.exists()
        # far past a branch that has not got there (not done): a new branch
        back.done = False
        back.files = [(back.work / "missing.pcm", 0, 2, 1)]   # (rendered nothing so far)
        voices._drop_far_sidmix_job("t", 0, 0b110, 9 * RATE)
        assert key not in voices._JOBS
        await _settle()
    _go(run)


def test_without_sidmix_or_when_it_fails_the_mix_is_sidplayfps_from_the_start(fake, monkeypatch):
    made = []

    async def fake_sid_job(job, src, track, subsong, mask):
        made.append((job.key, job.base))
        job.channels, job.measure, job.total = 1, False, 10 * RATE
        job.ready = 10 * RATE
        job.done = True
    monkeypatch.setattr(voices, "_sid_job", fake_sid_job)

    async def run():
        (fake.tool.parent / "FAIL").write_text("")
        r = await _pcm(3 * RATE, 100)
        assert r.status_code == 200
        assert made == [(("t", 0, "mix", 0b110), 0)]          # (sidmix's run failed: sidplayfp)
        voices._JOBS.clear()
        voices._SIDMIX_RUNS.clear()
        voices._LAST_WARM[0] = None
        monkeypatch.setattr(voices, "_sidmix_binary", lambda: None)
        r = await _pcm(3 * RATE, 100, mask=0b011)
        assert r.status_code == 200 and made[-1] == (("t", 0, "mix", 0b011), 0)
        assert not voices._SIDMIX_RUNS
        await _settle()
    _go(run)


def test_closing_a_run_ends_it_and_an_idle_one_is_swept(fake, monkeypatch):
    async def run():
        r = await voices._sidmix_run(fake.track, "t", 0, fake.src)
        await asyncio.wait_for(r.ready.wait(), 5)
        pid = r.proc.pid
        os.kill(pid, 0)                                       # (running)
        r.last -= voices._SIDMIX_IDLE_S + 1
        voices._sweep_jobs()
        assert ("t", 0) not in voices._SIDMIX_RUNS and r.dead
        await asyncio.wait_for(r.task, 5)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        await _settle()
    _go(run)


def test_a_stored_chip_count_short_of_the_files_never_silences_the_other_chips():
    one = SimpleNamespace(channels=None, format="SID")          # (stored: one chip)
    three = SimpleNamespace(channels=3, format="SID")
    assert voices._sidmix_mask(one, 0b110) == 0b110 | 0x1F8     # (chips 2, 3: every voice heard)
    assert voices._sidmix_mask(one, 0b111111111) == 0x1FF
    assert voices._sidmix_mask(three, 0b011111110) == 0b011111110
    assert voices._sidmix_mask(SimpleNamespace(channels=2, format="SID"), 0b101) == 0b101 | 0x1C0


def test_a_run_giving_way_lets_a_mix_being_heard_render_to_its_end(fake, monkeypatch):
    """Another tune's run (the third) or new SID settings close a run — its
    checkpoints, not a branch still rendering: the mix goes on (a 422 would
    put the mixer in its error state, the muted voice back)."""
    (fake.tool.parent / "SLOW").write_text("")

    async def run():
        r = await _pcm(1 * RATE, 4410)
        assert r.status_code == 200
        job = voices._JOBS[("t", 0, "mix", 0b110)]
        first = voices._SIDMIX_RUNS[("t", 0)]
        others = ("u", "v", "w")[:voices._SIDMIX_RUNS_MAX]      # (enough tunes' runs that "t" goes)
        for other in others:
            voices._SOURCES[(other, 0)] = dict(fake.src)
            (await voices._sidmix_run(fake.track, other, 0, fake.src)).used = True   # (mixes made)
        assert ("t", 0) not in voices._SIDMIX_RUNS and first.dead
        for _ in range(300):
            if job.done or job.error:
                break
            await asyncio.sleep(0.05)
        assert job.done and not job.error, job.error
        assert job.frames_ready() == 10 * RATE
        r = await _pcm(9 * RATE, 4410)
        assert r.status_code == 200
        for other in others:
            voices._SOURCES.pop((other, 0), None)
    _go(run)


def test_only_the_newest_run_no_mix_has_used_is_kept(fake, monkeypatch):
    """Runs started ahead (a tune starting on a page) hold their checkpoints'
    memory: of the runs no mix has branched from, only the newest stays; a
    run a mix used stays until the count or the idle time ends it."""
    async def run():
        r = await _pcm(1 * RATE, 4410)                  # ("t": a mix branched from it)
        assert r.status_code == 200
        used = voices._SIDMIX_RUNS[("t", 0)]
        assert used.used
        made = []
        for other in ("u", "v"):
            voices._SOURCES[(other, 0)] = dict(fake.src)
            made.append(await voices._sidmix_run(fake.track, other, 0, fake.src))
        assert list(voices._SIDMIX_RUNS) == [("t", 0), ("v", 0)]
        assert made[0].dead and not made[1].dead and not used.dead
        for other in ("u", "v"):
            voices._SOURCES.pop((other, 0), None)
    _go(run)


def test_a_mix_asked_past_the_run_waits_for_its_checkpoints(fake, monkeypatch):
    """A branch made before the run gets there emulates the same stretch
    beside it, no sooner: it is asked once the run's checkpoints reach the
    frame (minus the pre-roll)."""
    (fake.tool.parent / "SLOWSNAP").write_text("")
    seen = []
    real = voices._SidMixRun.branch

    async def branch(self, mask, frame, path):
        seen.append((frame, self.snaps[-1] if self.snaps else None, self.every))
        return await real(self, mask, frame, path)
    monkeypatch.setattr(voices._SidMixRun, "branch", branch)

    async def run():
        r = await _pcm(8 * RATE, 4410)
        assert r.status_code == 200
        frame, last, every = seen[0]
        assert frame == 8 * RATE - int(voices._SIDMIX_PREROLL_S * RATE)
        assert last is not None and last + every * RATE > frame, seen
        assert voices._JOBS[("t", 0, "mix", 0b110)].base == 7 * RATE
        await _settle()
    _go(run)


def test_a_branch_not_done_is_reused_within_the_rebranch_span_only(fake):
    async def run():
        key = ("t", 0, "mix", 0b110)
        r = await _pcm(5 * RATE, 4410)
        assert r.status_code == 200
        job = voices._JOBS[key]
        p = job.work / "part.pcm"
        p.write_bytes(bytes(2 * RATE))                          # (1 s rendered past its base)
        job.done, job.files = False, [(p, 0, 2, 1)]
        ready = job.frames_ready()
        assert ready == job.base + RATE
        voices._drop_far_sidmix_job("t", 0, 0b110, ready + int((voices._SIDMIX_REBRANCH_S - 0.5) * RATE))
        assert voices._JOBS.get(key) is job                     # (near enough: it gets there)
        voices._drop_far_sidmix_job("t", 0, 0b110, ready + int((voices._SIDMIX_REBRANCH_S + 0.5) * RATE))
        assert key not in voices._JOBS
        await _settle()
    _go(run)


def test_a_seek_while_a_mix_waits_for_the_run_asks_again_from_there(fake):
    """Muted far into the tune, the mix waits for the run; a seek back
    meanwhile must not wait on for the old place (silence, muted)."""
    (fake.tool.parent / "SLOWSNAP").write_text("")

    async def run():
        key = ("t", 0, "mix", 0b110)
        far = asyncio.ensure_future(_pcm(8 * RATE, 4410))
        for _ in range(100):
            if key in voices._JOBS:
                break
            await asyncio.sleep(0.01)
        waiting = voices._JOBS[key]
        assert waiting.base is None and waiting.sidmix_at == 8 * RATE - int(voices._SIDMIX_PREROLL_S * RATE)
        r = await _pcm(2 * RATE, 4410)                       # (the seek back)
        assert r.status_code == 200
        assert _frames(r.body)[:2] == [(2 * RATE) % 30000, (2 * RATE + 1) % 30000]
        now = voices._JOBS[key]
        assert now is not waiting and now.base == 1 * RATE and not waiting.work.exists()
        # near the frame it waits for, the job stays
        await far
        await _settle()
    _go(run)


def test_the_run_in_use_is_the_last_a_new_tunes_run_evicts(fake):
    async def run():
        made = {}
        for tid in ("t", "u", "v"):
            made[tid] = await voices._sidmix_run(fake.track, tid, 0, dict(fake.src))
            made[tid].used = True                            # (mixes made from each)
        voices._sidmix_touch("t", 0)                         # (a listener's ask for "t")
        await voices._sidmix_run(fake.track, "w", 0, dict(fake.src))
        assert set(k for k, _ in voices._SIDMIX_RUNS) == {"t", "v", "w"}
        assert made["u"].dead and not made["t"].dead
        await _settle()
    _go(run)


def test_a_mix_waiting_on_a_run_that_gives_way_takes_the_tunes_new_run(fake, monkeypatch):
    (fake.tool.parent / "SLOWSNAP").write_text("")
    fell_back = []

    async def fake_sid_job(job, src, track, subsong, mask):
        fell_back.append(job.key)
        job.ready, job.done = 10 * RATE, True
    monkeypatch.setattr(voices, "_sid_job", fake_sid_job)

    async def run():
        key = ("t", 0, "mix", 0b110)
        ask = asyncio.ensure_future(_pcm(6 * RATE, 4410))
        for _ in range(100):
            if key in voices._JOBS and ("t", 0) in voices._SIDMIX_RUNS:
                break
            await asyncio.sleep(0.01)
        first = voices._SIDMIX_RUNS[("t", 0)]
        monkeypatch.setattr(s.settings, "sid_filter", False)  # (new settings: another run)
        await voices._sidmix_run(fake.track, "t", 0, fake.src)
        assert first.dead
        r = await ask
        assert r.status_code == 200 and not fell_back, fell_back
        job = voices._JOBS[key]
        assert job.sidmix and job.base == 5 * RATE
        assert sum(c.startswith("run ") and "-nf" in c for c in fake.calls()) == 1
        await _settle()
    _go(run)


def test_a_mix_is_not_reused_from_inside_its_own_pre_roll(fake):
    async def run():
        key = ("t", 0, "mix", 0b110)
        pre = int(voices._SIDMIX_PREROLL_S * RATE)
        r = await _pcm(5 * RATE, 4410)
        job = voices._JOBS[key]
        assert job.base == 4 * RATE
        voices._drop_far_sidmix_job("t", 0, 0b110, job.base + pre + 10)
        assert voices._JOBS.get(key) is job                  # (past its pre-roll: heard as rendered)
        voices._drop_far_sidmix_job("t", 0, 0b110, job.base + pre - 10)
        assert key not in voices._JOBS                       # (inside it: the cut would be heard)
        await _settle()
    _go(run)


def test_a_long_tunes_checkpoints_are_further_apart(fake):
    async def run():
        out = {}
        for dur in (180, 240, 241, 600, 3600):
            src = dict(fake.src, duration=dur)
            r = await voices._sidmix_run(fake.track, f"d{dur}", 0, src)
            out[dur] = next(a for a in r.cmd if a.startswith("--every="))
        assert out == {180: "--every=1", 240: "--every=1", 241: "--every=2",
                       600: "--every=3", 3600: "--every=15"}
        await _settle()
    _go(run)


def test_sidplayfp_renders_with_a_fixed_power_on_delay_once_it_says_it_can(monkeypatch):
    """The saved render, its per-voice passes and a sidmix mix start the C64
    the same way (``--delay=0``) — once the probe said this sidplayfp takes
    it (a binary not probed yet is probed at its first render); one that
    doesn't keeps its random delay; a probe that couldn't render at all is
    asked again ``_SID_DELAY_RETRY_S`` later, not remembered as a "no" — and
    meanwhile holds no render."""
    monkeypatch.setattr(s, "_SID_DELAY_OK", {})
    monkeypatch.setattr(s, "_SID_DELAY_FAILED", {})
    monkeypatch.setattr(s, "_SID_DELAY_PROBES", {})
    cmd = lambda b: s._sid_render_cmd(b, Path("t.sid"), 0, 30, "o.wav")   # noqa: E731
    asked = []
    broken = {"sidplayfp-c"}

    def probe(b, *f, prefix):
        asked.append((b, f))
        if b in broken:
            return False
        return not b.endswith("b") or not f      # (b: renders, but not with --delay)
    monkeypatch.setattr(s, "_sid_probe_render", probe)
    assert cmd("sidplayfp-a")[1] == "--delay=0"                        # (probed at its first render)
    assert "--delay=0" not in cmd("sidplayfp-b")
    assert asked == [("sidplayfp-a", ("--delay=0",)), ("sidplayfp-b", ("--delay=0",)),
                     ("sidplayfp-b", ())]
    asked.clear()
    assert cmd("sidplayfp-a")[1] == "--delay=0" and "--delay=0" not in cmd("sidplayfp-b")
    assert asked == []                                                  # (each answer kept)
    assert "--delay=0" not in cmd("sidplayfp-c")
    broken.clear()
    asked.clear()
    assert "--delay=0" not in cmd("sidplayfp-c") and asked == []      # (within the retry time: not asked)
    monkeypatch.setattr(s, "_SID_DELAY_RETRY_S", 0.0)
    assert cmd("sidplayfp-c")[1] == "--delay=0"                        # (asked again: it renders now)
    assert "--delay=0" not in cmd("/x/sidmix") and ("/x/sidmix", ("--delay=0",)) not in asked
    muted = s._sid_render_cmd("sidplayfp-a", Path("t.sid"), 0, 30, "o.wav", mute=(2, 3), light=True)
    assert "--delay=0" in muted and "--sidlite" in muted


def test_a_hanging_delay_probe_holds_renders_its_wait_once(monkeypatch):
    """``_sid_render_cmd`` runs on the event loop: a sidplayfp whose probe
    hangs holds its first render ``_SID_DELAY_WAIT_S`` (then it renders
    without the flag); once the probe answers, renders have it.  Two
    callers share one probe."""
    import threading
    monkeypatch.setattr(s, "_SID_DELAY_OK", {})
    monkeypatch.setattr(s, "_SID_DELAY_FAILED", {})
    monkeypatch.setattr(s, "_SID_DELAY_PROBES", {})
    monkeypatch.setattr(s, "_SID_DELAY_WAIT_S", 0.3)
    go, calls = threading.Event(), []

    def probe(b, *f, prefix):
        calls.append(f)
        go.wait(10)
        return True
    monkeypatch.setattr(s, "_sid_probe_render", probe)
    cmd = lambda: s._sid_render_cmd("sidplayfp-h", Path("t.sid"), 0, 30, "o.wav")   # noqa: E731
    t0 = time.monotonic()
    assert "--delay=0" not in cmd()
    assert 0.25 < time.monotonic() - t0 < 2.0
    t1 = time.monotonic()
    for _ in range(9):                                   # (a 3SID tune's per-voice passes)
        assert "--delay=0" not in cmd()
    assert time.monotonic() - t1 < 0.1                   # (the probe's wait is spent: no more)
    other = threading.Thread(target=s.sid_delay_ok, args=("sidplayfp-h",))
    other.start()                                        # (the server start's probe: waits for it)
    time.sleep(0.1)
    go.set()
    other.join(5)
    assert calls == [("--delay=0",)]                     # (one probe)
    assert cmd()[1] == "--delay=0"


def test_a_mix_file_reads_from_its_first_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    job = voices._Job(("t", 0, "mix", 1), "mix", RATE, 1)
    p = job.work / "mix.pcm"
    p.write_bytes(struct.pack("<4h", 10, 11, 12, 13))
    job.files, job.measure, job.base, job.total = [(p, 0, 2, 1)], True, 1000, 2000
    assert job.frames_ready() == 1004
    assert _frames(job.read(1001, 2)) == [11, 12]
    assert _frames(job.read(998, 4)) == [0, 0, 10, 11]       # (before its first frame: silence)
    job.base = None
    job.files = []
    assert job.frames_ready() == 0
    job.close()


# ── the tool itself, against sidplayfp ──────────────────────────────────────

def _tune(chips: int = 1) -> bytes:
    """A PSID (v4 for 2 / 3 chips): every 16 frames all voices of every chip
    get a new note (pulse / triangle / saw, gate on), 8 frames later gate off."""
    bases = [0xD400, 0xD420, 0xD440][:chips]
    init = [0xA9, 0x0F]
    for b in bases:
        init += [0x8D, (b + 0x18) & 0xFF, b >> 8]
    for b in bases:
        for reg, val in ((0x05, 0x09), (0x0C, 0x09), (0x13, 0x09),
                         (0x06, 0xF0), (0x0D, 0xF0), (0x14, 0xF0), (0x03, 0x08), (0x0A, 0x08)):
            init += [0xA9, val, 0x8D, (b + reg) & 0xFF, b >> 8]
    init += [0x60]
    ctr = [0xF0, 0x1F]                                         # $1FF0
    on, off = [], []
    for k, b in enumerate(bases):
        for v, (freq, wave_) in enumerate(((0x01, 0x41), (0x08, 0x11), (0x0F, 0x21))):
            on += [0xAD, *ctr, 0x49, (0x55 * (v + 1) + 0x11 * k) & 0xFF,
                   0x8D, (b + 7 * v + 0x01) & 0xFF, b >> 8,
                   0xA9, wave_, 0x8D, (b + 7 * v + 0x04) & 0xFF, b >> 8]
            off += [0xA9, wave_ & 0xF0, 0x8D, (b + 7 * v + 0x04) & 0xFF, b >> 8]
    on += [0x60]
    off += [0x60]
    # play: INC ctr; LDA ctr; AND #$0F; BNE notzero; <on>; notzero: CMP #$08; BNE end; <off>; end: RTS
    head = [0xEE, *ctr, 0xAD, *ctr, 0x29, 0x0F]
    tail_cmp = [0xC9, 0x08, 0xD0, len(off)]
    play = head + [0xD0, len(on)] + on + tail_cmp + off + [0x60]
    play_at = 0x1000 + len(init)
    code = init + play
    data = bytes(code) + bytes(0x1000 - len(code))            # (the counter's page, zeroed)
    h = bytearray(0x7C)
    h[0:4] = b"PSID"
    struct.pack_into(">HHHHHHHI", h, 4, 4 if chips > 1 else 2, 0x7C, 0x1000, 0x1000, play_at, 1, 1, 0)
    h[0x16:0x1A] = b"Test"
    if chips > 1:
        h[0x7A] = 0x42
    if chips > 2:
        h[0x7B] = 0x44
    return bytes(h) + data


def _sidmix_tool() -> "str | None":
    t = os.environ.get("SIDMIX") or shutil.which("sidmix")
    return t if t and os.access(t, os.X_OK) else None


needs_tools = pytest.mark.skipif(not (_sidmix_tool() and shutil.which("sidplayfp")),
                                 reason="sidmix and sidplayfp are not both installed")


def _sidplayfp(sid: Path, out: Path, *flags) -> "list[int]":
    subprocess.run(["sidplayfp", "-q", "--delay=0", "-f44100", *flags, f"-w{out}", str(sid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=True)
    with wave.open(str(out)) as w:
        return _frames(w.readframes(w.getnframes()))


def _branch(tmp_path, sid, flags, mask, frame, name="b.pcm"):
    """Run sidmix, branch once — when its run has a checkpoint at or past
    ``frame`` (or is through) — and return (the checkpoint frame, the
    branch's samples)."""
    out = tmp_path / name
    p = subprocess.Popen([_sidmix_tool(), "--delay=0", *flags, str(sid)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        sent, base = False, None
        for line in p.stdout:
            ev = line.decode().split()
            if not sent and ((ev[0] == "snap" and int(ev[1]) >= frame) or ev[0] == "end"):
                p.stdin.write(f"branch x {mask} {frame} {out}\n".encode())
                p.stdin.flush()
                sent = True
            elif ev[0] == "branch":
                base = int(ev[2])
            elif ev[0] == "done":
                break
            elif ev[0] == "error":
                pytest.fail(line.decode())
        return base, _frames(out.read_bytes())
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # (macOS: a group already gone)
            pass
        p.wait()


def _rms(a):
    import math
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


@needs_tools
def test_every_voice_heard_is_sidplayfps_render_and_a_mute_from_the_start_is_its_u(tmp_path):
    sid = tmp_path / "t.sid"
    sid.write_bytes(_tune(1))
    ref = _sidplayfp(sid, tmp_path / "ref.wav", "-m", "-t8")
    u1 = _sidplayfp(sid, tmp_path / "u1.wav", "-m", "-t8", "-u1")
    base, allon = _branch(tmp_path, sid, ["-m", "-t8", "-f44100"], 0b111, 0)
    assert base == 0 and abs(len(allon) - len(ref)) < 44100
    n = min(len(allon), len(ref))
    diff = [a - b for a, b in zip(allon[:n], ref[:n])]
    assert _rms(ref[:n]) > 500 and _rms(diff) < 4          # (sidplayfp's own run-to-run noise: ~1)
    base, m1 = _branch(tmp_path, sid, ["-m", "-t8", "-f44100"], 0b110, 0, "m1.pcm")
    diff = [a - b for a, b in zip(m1[:n], u1[:n])]
    assert _rms(diff) < 4 and _rms([a - b for a, b in zip(u1[:n], ref[:n])]) > 200


@pytest.mark.skipif(not _sidmix_tool(), reason="sidmix is not installed")
def test_a_branch_whose_writes_fail_ends_in_error_not_done(tmp_path):
    """A branch that can't write its mix (a full disk; here a file-size
    limit) says "error" and exits 1 — sidmix ≤ 1.3 said "done" for the part
    it had written, and the mixer took a short mix for a whole one (1.4).
    (No ``--version`` check: an older sidmix on the PATH fails this test.)"""
    import resource
    sid = tmp_path / "t.sid"
    sid.write_bytes(_tune(1))
    out = tmp_path / "full.pcm"

    def small_files():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)     # (EFBIG, not the signal)
        resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024, resource.RLIM_INFINITY))
    p = subprocess.Popen([_sidmix_tool(), "--delay=0", "-m", "-t8", str(sid)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                         preexec_fn=small_files)
    try:
        sent, events = False, []
        for line in p.stdout:
            ev = line.decode().split()
            if not sent and ev[0] in ("snap", "end"):
                p.stdin.write(f"branch f 7 0 {out}\n".encode())
                p.stdin.flush()
                sent = True
            elif ev and ev[0] in ("done", "error") and len(ev) > 1 and ev[1] == "f":
                events.append(line.decode().strip())
                break
        assert events and events[0].startswith("error f cannot write"), events
        assert out.stat().st_size <= 64 * 1024
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()


@pytest.mark.skipif(not _sidmix_tool(), reason="sidmix is not installed")
def test_a_finished_branch_is_reaped_not_left_a_zombie(tmp_path):
    """A branch is a child of its checkpoint; on macOS a forked process no
    longer has its exited children reaped for it although SIGCHLD stays
    ignored — sidmix 1.0–1.2 left every finished branch a zombie until its
    run ended (1.3: the checkpoint ignores SIGCHLD again)."""
    sid = tmp_path / "t.sid"
    sid.write_bytes(_tune(1))
    out = tmp_path / "z.pcm"
    p = subprocess.Popen([_sidmix_tool(), "--delay=0", "-m", "-t8", str(sid)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        pid = None
        for line in p.stdout:
            ev = line.decode().split()
            if ev[0] == "snap" and int(ev[1]) >= 2 * RATE and pid is None:
                p.stdin.write(f"branch z 7 {2 * RATE} {out}\n".encode())
                p.stdin.flush()
                pid = -1
            elif ev[0] == "branch":
                pid = int(ev[3])
            elif ev[0] == "done":
                break
        state = "?"
        for _ in range(40):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                                   text=True).stdout.strip()
            if not state:
                break
            time.sleep(0.05)
        assert not state, f"the finished branch is still there ({state})"
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()


def _corr(x, y):
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    return sxy / ((sxx * syy) ** 0.5 + 1e-9)


@needs_tools
def test_a_mute_takes_effect_at_the_checkpoint_not_at_the_next_note(tmp_path):
    """The tune's notes: gate on every 16 player calls (50.125 Hz), off 8 calls
    later.  The checkpoint at 9 s falls 3 calls into a note that ends at
    ~9.10 s.  Muted there at once (libsidplayfp patched: the voice's control
    register written again, masked), what the branch has more than the
    muted render is not voice 2 — only the SID's output settling, a slow
    low-frequency swing; unpatched, voice 2 sounds on to its next control
    write (measured: correlation 0.98 with voice 2 alone, patched 0.05)."""
    sid = tmp_path / "t.sid"
    sid.write_bytes(_tune(1))
    ref = _sidplayfp(sid, tmp_path / "ref.wav", "-m", "-t12")
    u2 = _sidplayfp(sid, tmp_path / "u2.wav", "-m", "-t12", "-u2")
    v2 = _sidplayfp(sid, tmp_path / "v2.wav", "-m", "-t12", "-u1", "-u3")
    base, b = _branch(tmp_path, sid, ["-m", "-t12", "-f44100"], 0b101, 9 * RATE)
    assert base == 9 * RATE
    win = slice(int(0.015 * RATE), int(0.085 * RATE))         # (within the note)
    voice = v2[base:][win]
    assert _rms(voice) > 1000                                  # (voice 2 sounds there)
    left = [a - c for a, c in zip(b[win], u2[base:][win])]
    assert abs(_corr(left, voice)) < 0.3, _corr(left, voice)
    heard = [a - c for a, c in zip(ref[base:][win], b[win])]   # (what the mute took away)
    assert _corr(heard, voice) > 0.7, _corr(heard, voice)
    # a second on: the tune with voice 2 muted
    later = slice(1 * RATE, 2 * RATE)
    assert _rms([a - c for a, c in zip(b[later], u2[base:][later])]) < 0.02 * _rms(u2[base:][later])


@needs_tools
def test_a_fade_is_sidplayfps_whole_seconds_and_never_stops_the_branch(tmp_path):
    """``-fob2.5``: the CLI reads whole seconds (a 2 s fade) — and its build
    has no asserts, where the mixer's 16-bit check can fail in a fade."""
    sid = tmp_path / "t.sid"
    sid.write_bytes(_tune(1))
    ref = _sidplayfp(sid, tmp_path / "f.wav", "-m", "-t12", "-fob2.5")
    base, b = _branch(tmp_path, sid, ["-m", "-t12", "-f44100", "-fob2.5"], 0b111, 0)
    assert base == 0 and len(b) == len(ref)                    # (rendered to the end)
    tail = slice(len(ref) - 4 * RATE, len(ref))
    assert _rms(ref[tail]) > 500
    assert _rms([a - c for a, c in zip(b[tail], ref[tail])]) < 4


@needs_tools
def test_a_3sid_mix_mutes_the_voices_of_each_chip_in_stereo(tmp_path):
    sid = tmp_path / "t3.sid"
    sid.write_bytes(_tune(3))
    muted = _sidplayfp(sid, tmp_path / "u.wav", "-s", "-t6", "-u2", "-u5", "-u9")
    mask = 0x1FF & ~((1 << 1) | (1 << 4) | (1 << 8))
    base, b = _branch(tmp_path, sid, ["-s", "-t6", "-f44100"], mask, 0)
    n = min(len(b), len(muted))
    assert base == 0 and _rms(muted[:n]) > 300
    assert _rms([a - c for a, c in zip(b[:n], muted[:n])]) < 4
