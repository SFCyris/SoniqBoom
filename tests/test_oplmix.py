# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An AdLib tune's Mute / Solo mixes from checkpoints (``oplvoices --serve``,
run by ``api/voices.py``): a branch of a checkpoint mid-tune is the ``-m``
render from the start — every channel heard, sample for sample; channels
left out, but for the first samples after the checkpoint (Nuked OPL3's
output delay) — its file starts on the grid where the chip's 49,716 Hz and
44.1 kHz frames meet (``--align``), and the mixer's resampled branch is the
resampled ``-m`` render from the start but for the dither.  Needs an
oplvoices with ``--serve`` (1.1; on PATH, or OPLVOICES=path) and the
internal/testdata AdLib fixture."""
from __future__ import annotations

import array
import asyncio
import math
import os
import select
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from soniqboom.api import voices

ROOT = Path(__file__).resolve().parent.parent
A2M = ROOT / "internal" / "testdata" / "adlib" / "CLASS05.A2M"
RATE = 49716


def _tool() -> "str | None":
    t = os.environ.get("OPLVOICES") or shutil.which("oplvoices")
    return t if t and voices._oplvoices_serves(t) else None


pytestmark = pytest.mark.skipif(not _tool() or not A2M.is_file(),
                                reason="oplvoices --serve (1.1) / the A2M fixture not present")


def _wav(args: "list[str]", path: Path, secs: float = 60) -> array.array:
    subprocess.run([_tool(), "-r", str(RATE), "-t", str(secs), *args, "-w", str(path), str(A2M)],
                   check=True, capture_output=True, timeout=120)
    a = array.array("h")
    a.frombytes(path.read_bytes()[44:])
    return a


class _Serve:
    def __init__(self, *extra: str, secs: float = 60):
        self.p = subprocess.Popen([_tool(), "--serve", "-r", str(RATE), "-t", str(secs), *extra,
                                   str(A2M)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  start_new_session=True)
        self.buf, self.events, self.snaps = b"", [], []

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


def test_a_branch_is_the_masked_render_from_the_start_on_the_align_grid(tmp_path):
    full = _wav([], tmp_path / "full.wav")
    mask = 0x3FFFE                                     # (channel 1 left out)
    muted = _wav(["-m", str(mask)], tmp_path / "muted.wav")
    s = _Serve("--every=1", "--align=1381")
    try:
        s.until(lambda: s.snaps and s.snaps[-1] >= 25 * RATE)
        assert next(e for e in s.events if e[0] == "ready") == ["ready", str(RATE), "2", "18", "1"]
        assert all(f % 512 == 0 for f in s.snaps)      # (at block boundaries, about a second apart)
        assert all(abs((b - a) - RATE) < 512 for a, b in zip(s.snaps, s.snaps[1:]))
        want = 20 * RATE + 777
        snap = max(f for f in s.snaps if f <= want)
        for bid, m, ref in (("all", 0x3FFFF, full), ("mut", mask, muted)):
            out = tmp_path / f"{bid}.raw"
            s.send(f"branch {bid} {m} {want} {out}")
            s.until(lambda: any(e[:2] == ["done", bid] for e in s.events))
            first = int(next(e for e in s.events if e[:2] == ["branch", bid])[2])
            assert first % 1381 == 0 and snap - 1381 < first <= snap
            got = array.array("h")
            got.frombytes(out.read_bytes())
            assert first + len(got) // 2 == len(ref) // 2              # (to the same end)
            pre = snap - first
            assert got[:2 * pre] == full[2 * first:2 * snap]           # (the run's own samples)
            diff = [i for i in range(2 * pre, len(got)) if got[i] != ref[2 * first + i]]
            if bid == "all":
                assert not diff
            else:
                assert len(diff) <= 8 and (not diff or diff[-1] // 2 - pre < 4), diff[:8]
    finally:
        s.close()


def test_a_branch_into_a_fifo_nobody_reads_gives_up_and_one_whose_file_goes_stops(tmp_path):
    s = _Serve("--every=1", secs=30)
    try:
        s.until(lambda: len(s.snaps) >= 3)
        fifo = tmp_path / "nobody.fifo"
        os.mkfifo(fifo)
        s.send(f"branch f 1 0 {fifo}")
        s.until(lambda: any(e[:2] == ["error", "f"] for e in s.events), 20)
        out = tmp_path / "gone.raw"
        s.send(f"branch g 1 0 {out}")
        s.until(lambda: out.exists() and out.stat().st_size > 4 * RATE)
        out.unlink()
        pid = int(next(e for e in s.events if e[:2] == ["branch", "g"])[3])
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the branch went on after its file was removed")
        assert not any(e[:2] == ["done", "g"] for e in s.events)
    finally:
        s.close()


def test_serve_usage():
    run = lambda *a: subprocess.run([_tool(), *a], capture_output=True, timeout=30)  # noqa: E731
    assert run("--serve", str(A2M)).returncode == 2                     # (no -t)
    assert run("--serve", "-t", "10", "-m", "3", str(A2M)).returncode == 2
    assert run("--serve", "-t", "10", "--align=5000", str(A2M)).returncode == 2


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
    from soniqboom.api import stream
    from soniqboom.core import conversion_cache
    if not shutil.which(stream.settings.ffmpeg_path or "ffmpeg"):
        pytest.skip("ffmpeg not present")
    ref = tmp_path / "ref.wav"
    ref.write_bytes(b"RIFF")
    tool = _tool()
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    monkeypatch.setattr(voices, "_oplvoices_binary", lambda: tool)
    monkeypatch.setattr(voices, "_sidecar_names", lambda t, s: ["OPL 1", "OPL 2", "OPL 3"])
    monkeypatch.setattr(voices, "_wav_frames", lambda w: 60 * 44100)

    async def cached(key):
        return ref
    monkeypatch.setattr(conversion_cache, "get_cached", cached)

    async def subsong(src, s):
        return 0
    monkeypatch.setattr(voices, "_adlib_subsong", subsong)
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    yield {"family": "adlib", "src": A2M, "cache_key": "k", "pin": None}
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None


async def _ready(job, upto: int, limit: float = 60.0):
    end = time.monotonic() + limit
    while job.frames_ready() < upto and not job.error and not job.done:
        assert time.monotonic() < end, (job.base, job.frames_ready(), job.error)
        await asyncio.sleep(0.05)
    assert not job.error, job.error


def _rms(a, b) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)) / max(1, len(a)))


def test_the_mixer_branches_an_adlib_mix_and_resamples_it_as_the_reference(mixer):
    start = 30 * 44100 + 4321

    async def run():
        voices.oplmix_warm("t", 0, mixer)
        await asyncio.sleep(0)
        job = await voices._start_job(None, "t", 0, "mix", 0b101, mixer, start)
        await _ready(job, start + 44100)
        assert job.sidmix and job.base is not None and job.base > 0
        assert job.base % 1225 == 0                         # (49,716 / 44,100 Hz frames meet)
        at = start - int(voices._SIDMIX_PREROLL_S * 44100)
        assert at - 2 * 44100 < job.base <= at
        got = array.array("h")
        got.frombytes(await asyncio.to_thread(job.read, start, 44100))
        # the old way: the -m render from the start, resampled (``_adlib_job``)
        old = voices._Job(("t", 0, "mix", 0b101), "mix", 44100, 2)
        old.task = asyncio.ensure_future(voices._adlib_job(old, mixer, 0, 0b101, "t"))
        await asyncio.wait_for(old.task, 120)
        ref = array.array("h")
        ref.frombytes(await asyncio.to_thread(old.read, start, 44100))
        old.close()
        sig = math.sqrt(sum(x * x for x in ref) / len(ref))
        assert sig > 100 and _rms(got, ref) < 2.0, (_rms(got, ref), sig)   # (the dither)
    _go(run)


def test_an_oplvoices_without_serve_mixes_from_the_start(mixer, monkeypatch):
    monkeypatch.setattr(voices, "_oplvoices_serves", lambda b: False)
    start = 5 * 44100

    async def run():
        job = await voices._start_job(None, "t", 0, "mix", 0b11, mixer, start)
        await _ready(job, start + 44100)
        assert job.base == 0 and not job.sidmix and not voices._SIDMIX_RUNS
    _go(run)
