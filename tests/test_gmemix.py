# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A libgme tune's Mute / Solo mixes from checkpoints (``core/gmemix``, run by
``api/voices.py``): a branch of a checkpoint mid-tune is the render the
mixer made from the start — every voice heard, sample for sample; voices
muted, once the block in hand at the switch is out — and the mixer branches
from the checkpoint before where a mix is asked from instead of rendering
the tune up to there.  The fixtures are real rips under internal/testdata."""
from __future__ import annotations

import array
import asyncio
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

from soniqboom.api import voices
from soniqboom.core import gme_voices

ROOT = Path(__file__).resolve().parent.parent
TD = ROOT / "internal" / "testdata"
NSF = TD / "gme" / "8bp028-b1-nullsleep-axel_f.nsf"
VGZ = TD / "game" / "09.vgz"

pytestmark = pytest.mark.skipif(not gme_voices.is_available(), reason="libgme not available")


def _plan(path: Path):
    data, duration, fade_at = voices.gme_inputs(path, 0)
    lead = gme_voices.lead_in_frames(data, 0)
    total = gme_voices.reference_frames(data, 0, duration, fade_at)
    return data, lead, total, gme_voices.fade_ms(duration, fade_at)


def _from_start(data, lead, fade, mask: int, start: int, count: int) -> array.array:
    r = gme_voices.VoiceRender(data, 0, mask, fade_at_ms=fade, lead_in=lead)
    try:
        r.read(start)
        a = array.array("h")
        a.frombytes(r.read(count))
        return a
    finally:
        r.close()


class _Helper:
    def __init__(self, tmp_path: Path, path: Path):
        self.data, self.lead, self.total, self.fade = _plan(path)
        dp = tmp_path / "tune.bin"
        dp.write_bytes(self.data)
        self.p = subprocess.Popen(
            [sys.executable, "-m", "soniqboom.core.gmemix", "--data", str(dp), "--rm-data",
             "--frames", str(self.total), "--lead", str(self.lead),
             "--fade", f"{self.fade[0]},{self.fade[1]}", "--every", "1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
        self.buf, self.events, self.snaps = b"", [], []
        self.data_file = dp

    def pump(self, timeout: float) -> None:
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        if r:
            self.buf += os.read(self.p.stdout.fileno(), 65536)
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                ev = line.decode().split()
                self.events.append(ev)
                if ev and ev[0] == "snap":
                    self.snaps.append(int(ev[1]))

    def until(self, pred, limit: float = 60.0) -> None:
        end = time.monotonic() + limit
        while not pred():
            assert time.monotonic() < end, self.events[-5:]
            assert self.p.poll() is None, (self.p.returncode, self.events[-5:])
            self.pump(0.05)

    def send(self, line: str) -> None:
        self.p.stdin.write((line + "\n").encode())
        self.p.stdin.flush()

    def close(self) -> None:
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            os.killpg(self.p.pid, 15)
        except OSError:
            pass
        self.p.wait(10)


@pytest.mark.parametrize("path,at_s,mask", [(NSF, 30, 0b01), (VGZ, 40, 0b11)],
                         ids=["nsf", "vgz"])
def test_a_branch_is_the_render_from_the_start(tmp_path, path, at_s, mask):
    if not path.is_file():
        pytest.skip(f"fixture {path.name} not present")
    h = _Helper(tmp_path, path)
    try:
        h.until(lambda: any(e[0] == "ready" for e in h.events))
        assert not h.data_file.exists()                     # (--rm-data: read, then removed)
        ready = next(e for e in h.events if e[0] == "ready")
        assert ready[1:3] == ["44100", "2"] and int(ready[3]) >= 2
        want = at_s * 44100
        h.until(lambda: h.snaps and h.snaps[-1] >= want)
        assert want in h.snaps                              # (a checkpoint every second)
        for bid, m in (("all", (1 << 32) - 1), ("mut", mask)):
            out = tmp_path / f"{bid}.pcm"
            h.send(f"branch {bid} {m} {want + 1000} {out}")  # (from the checkpoint at or before)
            h.until(lambda: any(e[:2] == ["done", bid] for e in h.events))
            assert ["branch", bid, str(want)] == next(e for e in h.events if e[:2] == ["branch", bid])[:3]
            assert any(e == ["done", bid, str(h.total)] for e in h.events)
            got = array.array("h")
            got.frombytes(out.read_bytes())
            n = 20 * 44100
            ref = _from_start(h.data, h.lead, h.fade, m, want, n)
            assert len(got) == (h.total - want) * 2
            diff = [i for i in range(2 * n) if got[i] != ref[i]]
            if bid == "all":
                assert not diff                             # sample for sample
            else:
                # (the block in hand at the switch — at most 4096 frames — is
                # the checkpoint's: after it, the render muted from the start)
                assert diff and diff[-1] // 2 < 4096, (len(diff), diff[-1] // 2)
                assert got[2 * 4096:] != _from_start(h.data, h.lead, h.fade, (1 << 32) - 1,
                                                     want, n)[2 * 4096:]
    finally:
        h.close()


def test_a_branch_stops_when_its_file_is_removed_and_a_bad_ask_says_so(tmp_path):
    if not VGZ.is_file():
        pytest.skip("fixture 09.vgz not present")
    h = _Helper(tmp_path, VGZ)
    try:
        h.until(lambda: len(h.snaps) >= 2)
        out = tmp_path / "gone.pcm"
        h.send(f"branch g 1 0 {out}")
        h.until(lambda: out.exists() and out.stat().st_size > 4 * 44100)
        out.unlink()
        pid = int(next(e for e in h.events if e[:2] == ["branch", "g"])[3])
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the branch went on after its file was removed")
        assert not any(e[:2] == ["done", "g"] for e in h.events)
        h.send("branch")
        h.until(lambda: ["error", "-", "bad", "command"] in h.events)
    finally:
        h.close()


def test_bad_arguments_and_an_unreadable_tune(tmp_path):
    run = lambda *a: subprocess.run([sys.executable, "-m", "soniqboom.core.gmemix", *a],  # noqa: E731
                                    capture_output=True, text=True, timeout=60)
    assert run("--data", "x").returncode == 2                     # (no --frames)
    r = run("--data", str(tmp_path / "none.bin"), "--frames", "44100")
    assert r.returncode == 1 and r.stdout.startswith("error - cannot read")
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"not a tune" * 100)
    r = run("--data", str(junk), "--frames", "44100")
    assert r.returncode == 1 and r.stdout.startswith("error - ")


# ── the mixer ───────────────────────────────────────────────────────────────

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


@pytest.fixture
def mixer(tmp_path, monkeypatch):
    if not VGZ.is_file():
        pytest.skip("fixture 09.vgz not present")
    from soniqboom.core import conversion_cache
    data, lead, total, fade = _plan(VGZ)
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    monkeypatch.setattr(voices, "_wav_frames", lambda w: total)

    async def cached(key):
        return tmp_path / "ref.wav"
    monkeypatch.setattr(conversion_cache, "get_cached", cached)
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    src = {"family": "gme", "src": VGZ, "cache_key": "k", "pin": None}
    yield src, (data, lead, total, fade)
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None


async def _ready(job, upto: int, limit: float = 60.0):
    end = time.monotonic() + limit
    while job.frames_ready() < upto and not job.error:
        assert time.monotonic() < end, (job.base, job.frames_ready(), job.error)
        await asyncio.sleep(0.05)
    assert not job.error, job.error


def test_the_mixer_branches_a_libgme_mix_at_the_checkpoint_before_the_playhead(mixer):
    src, (data, lead, total, fade) = mixer
    start = 45 * 44100 + 12345

    async def run():
        voices.gmemix_warm("t", 0, src)                     # (the voices read ahead)
        await asyncio.sleep(0)
        t0 = time.monotonic()
        job = await voices._start_job(None, "t", 0, "mix", 0b101, src, start)
        await _ready(job, start + 44100)
        took = time.monotonic() - t0
        assert job.sidmix and job.base is not None
        run_ = voices._SIDMIX_RUNS[("t", 0)]
        at = start - int(voices._SIDMIX_PREROLL_S * 44100)
        assert at - run_.every * 44100 < job.base <= at                # (the checkpoint before)
        assert job.base % (run_.every * 44100) == 0 and job.total == total
        assert run_.every == -(-(total // 44100) // voices._GMEMIX_CHECKPOINTS)
        assert len(run_.snaps) <= voices._GMEMIX_CHECKPOINTS + 1
        got = array.array("h")
        got.frombytes(await asyncio.to_thread(job.read, start, 44100))
        ref = _from_start(data, lead, fade, 0b101, start, 44100)
        assert got == ref                                   # (past the pre-roll: the render from 0)
        return took
    took = _go(run)
    assert took < 10, took


def test_without_gmemix_a_libgme_mix_renders_from_the_start(mixer, monkeypatch):
    src, (data, lead, total, fade) = mixer
    monkeypatch.setattr(voices, "_gmemix_ok", lambda: False)
    start = 10 * 44100

    async def run():
        job = await voices._start_job(None, "t", 0, "mix", 0b101, src, start)
        await _ready(job, start + 44100)
        assert job.base == 0 and not job.sidmix and not voices._SIDMIX_RUNS
        got = array.array("h")
        got.frombytes(await asyncio.to_thread(job.read, start, 44100))
        assert got == _from_start(data, lead, fade, 0b101, start, 44100)
    _go(run)


def test_a_gmemix_run_that_cannot_start_falls_back(mixer, monkeypatch):
    src, (data, lead, total, fade) = mixer

    async def no_cmd(src_, subsong):
        return ([sys.executable, "-c", "import sys; print('error - nope'); sys.exit(1)"], total)
    monkeypatch.setattr(voices, "_gmemix_cmd", no_cmd)
    start = 5 * 44100

    async def run():
        job = await voices._start_job(None, "t", 0, "mix", 0b11, src, start)
        await _ready(job, start + 44100)
        assert job.base == 0 and not job.sidmix
        got = array.array("h")
        got.frombytes(await asyncio.to_thread(job.read, start, 44100))
        assert got == _from_start(data, lead, fade, 0b11, start, 44100)
    _go(run)
