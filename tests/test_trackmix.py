# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mute / Solo for tracker modules (``core/tracker_voices``, ``core/trackmix``,
``api/voices.py``): the mix comes from libopenmpt read exactly as openmpt123
renders the reference — every channel heard, it IS the reference render
``stream._render_tracker`` caches, bit for bit — and a channel muted at a
checkpoint is the render with it muted from the start.  Real libopenmpt and
openmpt123; a ProTracker module from internal/testdata (Amiga resampler) and a
64-channel Impulse Tracker module written here."""
from __future__ import annotations

import array
import asyncio
import math
import os
import select
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from soniqboom.api import stream, voices
from soniqboom.config import settings
from soniqboom.core import tracker_voices, trackmix

ROOT = Path(__file__).resolve().parent.parent
MOD = ROOT / "internal" / "testdata" / "tracker" / "actionplatform.mod"
RATE = 48000

pytestmark = pytest.mark.skipif(
    not tracker_voices.is_available() or not stream._find_renderer(
        settings.openmpt123_path, "openmpt123"),
    reason="libopenmpt / openmpt123 not available")


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for k, v in (("amiga_resampler", "auto"), ("tracker_loops", 0), ("tracker_fade", -1.0)):
        monkeypatch.setattr(settings, k, v)
    for d in (voices._TRACKER_PLANS, voices._TRACKER_NAMES, voices._TRACKMIX_DIFFERS,
              voices._TRACKER_NAMES_BY_KEY):
        d.clear()
    yield
    for d in (voices._TRACKER_PLANS, voices._TRACKER_NAMES, voices._TRACKMIX_DIFFERS,
              voices._TRACKER_NAMES_BY_KEY):
        d.clear()


# ── fixtures ────────────────────────────────────────────────────────────────

def write_it(path: Path, channels: int = 64, patterns: int = 6, names: bool = True) -> Path:
    """A small Impulse Tracker module: ``channels`` channels playing four
    looped waveforms, some channels named (OpenMPT's CNAM block)."""
    nsmp, rows = 4, 64
    orders = list(range(patterns)) + [255]
    hdr = bytearray(0xC0)
    hdr[0:4] = b"IMPM"
    hdr[4:4 + 12] = b"SB test mods"
    struct.pack_into("<HHHHHHHH", hdr, 0x20, len(orders), 0, nsmp, patterns, 0x0214, 0x0214,
                     0x01 | 0x08, 0)
    hdr[0x30:0x36] = bytes([128, 48, 6, 125, 128, 0])
    for c in range(64):
        hdr[0x40 + c] = (c * 7) % 65 if c < channels else 160
        hdr[0x80 + c] = 64
    body = bytearray(hdr) + bytes(orders)
    off_pos = len(body)
    body += bytes(4 * (nsmp + patterns))
    if names:
        body += b"CNAM" + struct.pack("<I", 20 * channels)
        for c in range(channels):
            body += (f"Lead {c + 1}" if c % 3 == 0 else "").encode().ljust(20, b"\0")
    smp_pos = []
    for _ in range(nsmp):
        smp_pos.append(len(body))
        body += bytes(0x50)
    pat_offs = []
    for p in range(patterns):
        packed = bytearray()
        for r in range(rows):
            for c in range(channels):
                if (r + c * 3 + p) % 8 == 0:
                    note = 36 + (c * 5 + r + p * 7) % 48
                    packed += bytes([(c + 1) | 0x80, 0x07, note, 1 + c % nsmp, 20 + c % 30])
            packed += b"\0"
        pat_offs.append(len(body))
        body += struct.pack("<HH4x", len(packed), rows) + packed
    for k in range(nsmp):
        wave = bytearray()
        for i in range(2048):
            ph = (i % 64) / 64.0
            v = (math.sin(2 * math.pi * ph), 1.0 if ph < 0.5 else -1.0, 2 * ph - 1,
                 1 - 4 * abs(ph - 0.5))[k]
            wave += struct.pack("<h", int(v * 12000))
        ptr = len(body)
        body += wave
        h = bytearray(0x50)
        h[0:4] = b"IMPS"
        h[0x11], h[0x12], h[0x13], h[0x2E] = 64, 0x01 | 0x02 | 0x10, 64, 1
        struct.pack_into("<IIIIIII", h, 0x30, 2048, 0, 2048, 8363 * 4, 0, 0, ptr)
        body[smp_pos[k]:smp_pos[k] + 0x50] = h
    struct.pack_into(f"<{nsmp}I", body, off_pos, *smp_pos)
    struct.pack_into(f"<{patterns}I", body, off_pos + 4 * nsmp, *pat_offs)
    path.write_bytes(bytes(body))
    return path


@pytest.fixture(scope="module")
def it64(tmp_path_factory) -> Path:
    return write_it(tmp_path_factory.mktemp("it") / "wide.it")


def _reference(path: Path, subsong: int = 0) -> Path:
    """The reference render, made as a play makes it (``_render_tracker``)."""
    return asyncio.run(stream._render_tracker(path, subsong=subsong))


def _pcm(path: Path) -> bytes:
    lay = trackmix.ref_layout(str(path))
    assert lay and lay[2] == RATE and lay[3] == 2, lay
    with open(path, "rb") as fh:
        fh.seek(lay[0])
        return fh.read(lay[1] * 8)


def _plan(src, subsong=0):
    return asyncio.run(voices._tracker_plan(src, subsong))


def _render(plan, mask=None, start=0, count=None, **kw) -> bytes:
    r = tracker_voices.TrackerRender(plan["data"], subsong=plan["subsong"], repeat=plan["repeat"],
                                     ctls=plan["ctls"], frames=plan["frames"], fade=plan["fade"],
                                     **kw)
    try:
        if mask is not None:
            r.set_audible(mask)
        r.advance(start)
        return r.read(plan["frames"] - start if count is None else count)
    finally:
        r.close()


def _src(path: Path, track_id: str) -> dict:
    """A play's voice source (``voices.note_voice_source``): its render's key
    is the tracker key of the settings in force."""
    return {"family": "tracker", "src": path, "pin": None, "duration": None,
            "track_id": track_id, "cache_key": stream._ck(track_id, "tracker", subsong=0)}


def K(tid: str) -> str:
    return stream._ck(tid, "tracker", subsong=0)


@pytest.fixture
def cached(monkeypatch):
    """``conversion_cache.get_cached`` answering from a dict key → WAV."""
    from soniqboom.core import conversion_cache
    refs: dict = {}

    async def get_cached(key):
        return refs.get(key)
    monkeypatch.setattr(conversion_cache, "get_cached", get_cached)
    monkeypatch.setattr(conversion_cache, "inflight_event", lambda key: None)
    return refs


def _f32(b: bytes) -> array.array:
    a = array.array("f")
    a.frombytes(b)
    return a


def _rms(a, b) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)) / max(1, len(a)))


# ── the render ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("which", ["mod", "it64"])
def test_every_channel_heard_is_the_reference_render_bit_for_bit(which, it64, cached):
    path = MOD if which == "mod" else it64
    if not path.is_file():
        pytest.skip(f"{path.name} not present")
    ref = _reference(path)
    cached[K("k")] = ref
    plan = _plan(_src(path, "k"))
    if which == "mod":
        assert ("render.resampler.emulate_amiga", "1") in plan["ctls"]      # (the A500 filter in force)
    assert _render(plan) == _pcm(ref)


def test_libopenmpt_read_in_other_blocks_is_not_the_reference(cached):
    """Why ``TrackerRender`` reads 50 ms blocks: other blocks differ (a little)."""
    if not MOD.is_file():
        pytest.skip("fixture not present")
    cached[K("k")] = ref = _reference(MOD)
    plan = _plan(_src(MOD, "k"))
    r = tracker_voices.TrackerRender(plan["data"], ctls=plan["ctls"], frames=plan["frames"])
    r.block = 1777
    try:
        other = r.read(plan["frames"])
    finally:
        r.close()
    want = _pcm(ref)
    assert other != want
    assert trackmix.max_diff(other, want) < trackmix.TOLERANCE


def test_a_loop_count_and_fade_render_the_same_as_the_capture(monkeypatch, cached):
    """``tracker_loops`` / ``tracker_fade``: openmpt123 ``--repeat`` and the
    capture's own fade — the mix plan takes both (``fade`` frames)."""
    if not MOD.is_file():
        pytest.skip("fixture not present")
    monkeypatch.setattr(settings, "tracker_loops", 2)
    monkeypatch.setattr(settings, "tracker_fade", 3.0)
    cached[K("k")] = ref = _reference(MOD)
    plan = _plan(_src(MOD, "k"))
    assert plan["repeat"] == 2 and plan["fade"][1] == 3 * RATE
    assert plan["fade"][0] + plan["fade"][1] == plan["frames"]
    assert _render(plan) == _pcm(ref)


def test_a_channel_muted_part_way_is_the_render_muted_from_the_start(it64, cached):
    cached[K("k")] = _reference(it64)
    plan = _plan(_src(it64, "k"))
    at, n = 20 * RATE, RATE
    mask = ((1 << 64) - 1) & ~(1 << 40) & ~(1 << 3)       # (channels 4 and 41 muted: past 32)
    r = tracker_voices.TrackerRender(plan["data"], ctls=plan["ctls"], frames=plan["frames"])
    try:
        r.advance(at)
        r.set_audible(mask)
        late = r.read(n)
    finally:
        r.close()
    assert late == _render(plan, mask, at, n)
    assert late != _render(plan, None, at, n)              # (and something was muted)


def test_channel_names_are_the_modules_or_channel_n(it64, cached):
    names = asyncio.run(voices._tracker_voices(_src(it64, "k")))
    assert len(names) == 64
    assert names[:4] == ["Lead 1", "Channel 2", "Channel 3", "Lead 4"]
    p = write_it(it64.parent / "plain.it", channels=8, patterns=1, names=False)
    assert asyncio.run(voices._tracker_voices(_src(p, "k2"))) == [f"Channel {i}" for i in range(1, 9)]


# ── trackmix (the helper) ───────────────────────────────────────────────────

class _Helper:
    def __init__(self, tmp_path: Path, plan: dict, ctls=None, every: int = 1):
        dp = tmp_path / "tune.bin"
        dp.write_bytes(plan["data"])
        cmd = [sys.executable, "-m", "soniqboom.core.trackmix", "--data", str(dp), "--rm-data",
               "--frames", str(plan["frames"]), "--ref", str(plan["ref"]),
               "--fade", f"{plan['fade'][0]},{plan['fade'][1]}", "--every", str(every)]
        for k, v in (plan["ctls"] if ctls is None else ctls):
            cmd += ["--ctl", f"{k}={v}"]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  start_new_session=True)
        self.buf, self.events = b"", []

    def pump(self, timeout: float) -> None:
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        if r:
            chunk = os.read(self.p.stdout.fileno(), 65536)
            self.buf += chunk
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                self.events.append(line.decode().split())
            if not chunk:
                time.sleep(timeout)

    def until(self, pred, limit: float = 60.0) -> None:
        end = time.monotonic() + limit
        while not pred():
            assert time.monotonic() < end, self.events[-5:]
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


def test_a_branch_mid_tune_is_the_muted_render_and_the_run_checks_itself(tmp_path, it64, cached):
    cached[K("k")] = _reference(it64)
    plan = _plan(_src(it64, "k"))
    h = _Helper(tmp_path, plan)
    try:
        h.until(lambda: any(e[0] == "ready" for e in h.events))
        assert next(e for e in h.events if e[0] == "ready")[1:] == ["48000", "2", "64", "1", "f32"]
        want = 25 * RATE
        h.until(lambda: any(e[0] == "snap" and int(e[1]) >= want for e in h.events))
        mask = ((1 << 64) - 1) & ~(1 << 33)
        out = tmp_path / "b.pcm"
        h.send(f"branch b {mask} {want + 100} {out}")
        h.until(lambda: any(e[:2] == ["done", "b"] for e in h.events))
        assert next(e for e in h.events if e[:2] == ["branch", "b"])[2] == str(want)
        assert out.read_bytes() == _render(plan, mask, want)
        h.until(lambda: any(e[0] == "end" for e in h.events))       # (compared to its end: same)
        assert not any(e[0] == "error" for e in h.events), h.events
    finally:
        h.close()


def test_a_run_that_differs_from_the_reference_says_so_and_ends(tmp_path, cached):
    if not MOD.is_file():
        pytest.skip("fixture not present")
    cached[K("k")] = _reference(MOD)
    plan = _plan(_src(MOD, "k"))
    h = _Helper(tmp_path, plan, ctls=[])                    # (the Amiga resampler left out)
    try:
        h.until(lambda: h.p.poll() is not None or any(e[0] == "error" for e in h.events))
        h.p.wait(10)
        h.pump(0.1)
        err = next(e for e in h.events if e[0] == "error")
        assert err[1:5] == ["-", "differs", "from", "the"], err
        assert h.p.returncode == 3
    finally:
        h.close()


def test_bad_arguments_and_a_reference_that_is_not_float(tmp_path):
    run = lambda *a: subprocess.run([sys.executable, "-m", "soniqboom.core.trackmix", *a],  # noqa: E731
                                    capture_output=True, text=True, timeout=60)
    assert run("--data", "x").returncode == 2
    dp = tmp_path / "m.bin"
    dp.write_bytes(b"junk")
    wav = tmp_path / "r.wav"
    wav.write_bytes(b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 2, 48000, 192000, 4, 16) + b"data" + struct.pack("<I", 0))
    r = run("--data", str(dp), "--frames", "48000", "--ref", str(wav))
    assert r.returncode == 1 and "not a float stereo render" in r.stdout


# ── the server ──────────────────────────────────────────────────────────────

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


async def _ready(job, upto: int, limit: float = 60.0):
    end = time.monotonic() + limit
    while job.frames_ready() < upto and not job.error:
        assert time.monotonic() < end, (job.base, job.frames_ready(), job.error)
        await asyncio.sleep(0.005)
    assert not job.error, job.error


@pytest.fixture
def server(tmp_path, monkeypatch, cached):
    monkeypatch.setattr(voices, "_render_dir", lambda: str(tmp_path))
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None
    yield cached
    voices._JOBS.clear()
    voices._SIDMIX_RUNS.clear()
    voices._LAST_WARM[0] = None


def test_the_family_follows_the_engine_that_plays_the_tune():
    class T:
        def __init__(self, path, fmt="ProTracker"):
            self.path, self.format = path, fmt
    for name in ("a.mod", "b.xm", "c.it", "d.s3m", "e.mptm", "f.669", "g.MOD"):
        assert voices._voice_family(T(f"/m/{name}")) == "tracker", name
    assert voices._voice_family(T("/m/mod.anything")) is None          # (uade's prefix form)
    assert voices._voice_family(T("/m/x.imf")) == "adlib"              # (as before)
    assert voices._voice_family(T("/m/x.ahx", "AHX")) is None          # (uade)
    assert voices._openmpt_plays(b"MMD0") and voices._openmpt_plays(b"M.K.")
    assert not voices._openmpt_plays(b"MED\x04") and not voices._openmpt_plays(b"DSM\x10")


def test_a_mix_branches_at_the_checkpoint_before_the_playhead_cold_and_warm(server, it64, tmp_path):
    """Cold (no run yet) on one tune, warm (read ahead) on another: the mix
    of the voices asked for, from the playhead, f32 at 48 kHz."""
    other = write_it(tmp_path / "other.it", channels=40, patterns=20)
    server[K("k1")], server[K("k2")] = _reference(it64), _reference(other)
    src1, src2 = _src(it64, "k1"), _src(other, "k2")
    plan1, plan2 = _plan(src1), _plan(src2)

    async def run():
        out = {}
        # cold: no run — the first Mute starts it
        start = 40 * RATE + 777
        mask = ((1 << 64) - 1) & ~1
        t0 = time.monotonic()
        job = await voices._start_job(None, "a", 0, "mix", mask, src1, start)
        await _ready(job, start + RATE)
        out["cold"] = time.monotonic() - t0
        assert job.sidmix and job.fmt == "f32" and job.rate == RATE and job.channels == 2
        got = await asyncio.to_thread(job.read, start, RATE)
        assert got == _render(plan1, mask, start, RATE)
        # warm: the voices were read ahead — the run is past the playhead
        voices.trackmix_warm("b", 0, src2)
        end = time.monotonic() + 30
        while not (("b", 0) in voices._SIDMIX_RUNS and voices._SIDMIX_RUNS[("b", 0)].ended):
            assert time.monotonic() < end
            await asyncio.sleep(0.02)
        start2 = 120 * RATE + 4321
        mask2 = ((1 << 40) - 1) & ~(1 << 35)
        t0 = time.monotonic()
        job2 = await voices._start_job(None, "b", 0, "mix", mask2, src2, start2)
        await _ready(job2, start2 + RATE)
        out["warm"] = time.monotonic() - t0
        run2 = voices._SIDMIX_RUNS[("b", 0)]
        at = start2 - int(voices._SIDMIX_PREROLL_S * RATE)
        assert at - run2.every * RATE < job2.base <= at
        got2 = await asyncio.to_thread(job2.read, start2, RATE)
        assert got2 == _render(plan2, mask2, start2, RATE)
        assert not run2.failed
        return out
    took = _go(run)
    print("time to 1 s of mix:", {k: f"{v * 1000:.0f} ms" for k, v in took.items()})
    assert took["warm"] < 2.0 and took["cold"] < 10.0, took


def test_the_pcm_endpoint_takes_a_wide_mask_and_says_f32(server, it64, monkeypatch):
    server[K("k")] = _reference(it64)
    src = _src(it64, "k")

    class T:
        path, format = str(it64), "Impulse Tracker"

    async def resolve(track_id, subsong, request):
        return "t", T(), 0
    monkeypatch.setattr(voices, "_resolve", resolve)
    voices._SOURCES[("t", 0)] = src
    plan = _plan(src)
    mask = ((1 << 64) - 1) & ~(1 << 63)

    async def run():
        start = 30 * RATE
        for _ in range(100):
            r = await voices.get_voice_pcm("t", kind="mix", mask=mask, start=start, count=RATE,
                                           subsong=None, request=None, _user=None)
            if r.status_code == 200 and int(r.headers["X-Voices-Frames"]) == RATE:
                break
            await asyncio.sleep(0.05)
        assert r.status_code == 200 and r.headers["X-Voices-Format"] == "f32"
        assert r.headers["X-Voices-Rate"] == "48000"
        assert r.body == _render(plan, mask, start, RATE)
        info = await voices.voices_info(T(), "t", 0)
        assert info["family"] == "tracker" and info["mute"] and len(info["voices"]) == 64
        assert info["rate"] == RATE and info["scope_rate"] == 8000
        # a run found its render differs: no mix of it from then on
        voices._trackmix_differs(("trackmix", await voices._src_ident(src)),
                                 "differs from the reference at frame 9")
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as e:
            await voices.get_voice_pcm("t", kind="mix", mask=mask, start=start, count=RATE,
                                       subsong=None, request=None, _user=None)
        assert e.value.status_code == 422
        info = await voices.voices_info(T(), "t", 0)
        assert not info["mute"] and info["reason"] == "unsupported"
    try:
        _go(run)
    finally:
        voices._SOURCES.pop(("t", 0), None)
    import inspect
    q = inspect.signature(voices.get_voice_pcm).parameters["mask"].default
    assert any(getattr(m, "le", 0) >= (1 << 127) for m in q.metadata)    # (127 channels)


def test_without_the_helper_a_mix_renders_from_the_start(server, it64, monkeypatch):
    monkeypatch.setattr(voices, "_trackmix_ok", lambda: False)
    server[K("k")] = _reference(it64)
    src = _src(it64, "k")
    plan = _plan(src)

    async def run():
        start = 12 * RATE
        job = await voices._start_job(None, "t", 0, "mix", 0b1010, src, start)
        await _ready(job, start + RATE)
        assert job.base == 0 and not job.sidmix and not voices._SIDMIX_RUNS
        got = await asyncio.to_thread(job.read, start, RATE)
        assert got == _render(plan, 0b1010, start, RATE)
    _go(run)


def test_scopes_fill_around_the_playhead_the_channels_shown_first(server, tmp_path, monkeypatch):
    """Scope windows: the playhead's window for the channels shown (``vis``)
    first, then the other channels', then the next window ahead; a seek and
    another ``vis`` re-order what comes next; windows out of range are
    dropped; one answer is bounded (frames × channels)."""
    p = write_it(tmp_path / "s.it", channels=64, patterns=20)            # (64 ch, 2:33)
    server[K("k")] = _reference(p)
    src = _src(p, "k")

    class T:
        path, format, duration = str(p), "Impulse Tracker", 153.6

    async def resolve(track_id, subsong, request):
        return "t", T(), 0
    monkeypatch.setattr(voices, "_resolve", resolve)
    monkeypatch.setattr(voices, "_SCOPE_AHEAD_WINS", 2)
    voices._SOURCES[("t", 0)] = src
    order = []
    real_next = voices._scope_next

    def spy(job, nwin):
        got = real_next(job, nwin)
        if got is not None:
            order.append(got)
        return got
    monkeypatch.setattr(voices, "_scope_next", spy)

    async def ask(start, vis, count=None):
        return await voices.get_voice_pcm("t", kind="scope", mask=0, start=start,
                                          count=count or rate, subsong=None, vis=vis,
                                          request=None, _user=None)
    rate = 8000                                                          # (> 32 channels)
    wf = int(voices._SCOPE_WIN_S * rate)

    async def run():
        assert (await voices.voices_info(T(), "t", 0))["scope_rate"] == rate
        head = 125 * rate
        k0 = head // wf
        for _ in range(200):
            r = await ask(head, "10-20")
            if r.status_code == 200 and "X-Voices-Partial" not in r.headers:
                break
            await asyncio.sleep(0.05)
        assert "X-Voices-Partial" not in r.headers, r.headers
        assert order[:11] == [(v, k0) for v in range(10, 21)], order[:12]
        assert {o for o in order[11:64]} == {(v, k0) for v in range(64) if not 10 <= v <= 20}
        assert order[64] == (10, k0 + 1)                                  # (then ahead)
        job = voices._JOBS[("t", 0, "scope", 0)]
        body = r.body
        n = int(r.headers["X-Voices-Frames"])
        assert n == rate and len(body) == 64 * 2 * n
        a = array.array("h")
        a.frombytes(body)
        assert all(any(a[v * n:(v + 1) * n]) for v in range(64))        # (every channel plays here)
        # the window as one instance renders it: that channel alone, from the window's start
        plan = await voices._tracker_plan(src, 0)
        r1 = tracker_voices.TrackerRender(plan["data"], rate=rate, mono=True)
        try:
            r1.solo(15)
            r1.seek_frame(k0 * wf)
            want = r1.read(wf)
        finally:
            r1.close()
        off = head - k0 * wf
        assert a[15 * n:16 * n].tobytes() == want[2 * off:2 * (off + n)]
        # a seek back and other channels shown: those first, there
        del order[:]
        r = await ask(5 * rate, "40-45")
        for _ in range(200):
            if r.status_code == 200 and "X-Voices-Partial" not in r.headers:
                break
            await asyncio.sleep(0.05)
            r = await ask(5 * rate, "40-45")
        assert order[:6] == [(v, 0) for v in range(40, 46)], order[:8]
        assert all(k not in job.wins[15] for k in range(k0, k0 + 3))  # (out of range: dropped)
        # bounded answers: 64 channels × at most _READ_SAMPLES_MAX / 64 frames
        r = await ask(5 * rate, "40-45", count=20 * rate)
        assert int(r.headers["X-Voices-Frames"]) == voices._READ_SAMPLES_MAX // 64
    try:
        _go(run)
    finally:
        voices._SOURCES.pop(("t", 0), None)


def test_the_plan_is_dropped_when_the_settings_change_while_it_is_made(monkeypatch, cached):
    """The settings flip while the plan is built (after the key check at the
    top): no plan, nothing cached, nothing marked as differing."""
    if not MOD.is_file():
        pytest.skip("fixture not present")
    src = _src(MOD, "k")
    cached[src["cache_key"]] = _reference(MOD)
    real = stream.tracker_render_plan

    async def flip(*a, **kw):
        monkeypatch.setattr(settings, "amiga_resampler", "off")
        return await real(*a, **kw)
    monkeypatch.setattr(stream, "tracker_render_plan", flip)
    assert _plan(src) is None
    assert not voices._TRACKER_PLANS and not voices._TRACKMIX_DIFFERS


def test_a_verdict_holds_for_that_file_an_edited_module_is_looked_at_again(it64, cached, tmp_path):
    p = tmp_path / "edit.it"
    p.write_bytes(it64.read_bytes())
    src = _src(p, "e")
    cached[src["cache_key"]] = _reference(p)
    ident = asyncio.run(voices._src_ident(src))
    voices._trackmix_differs(("trackmix", ident), "differs from the reference at frame 1")
    assert asyncio.run(voices._differs(src))
    assert asyncio.run(voices._tracker_voices(src)) is None
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 10**9))             # (edited in place)
    assert not asyncio.run(voices._differs(src))
    assert len(asyncio.run(voices._tracker_voices(src))) == 64


def test_a_cancel_while_the_module_is_written_leaves_no_temp_file(server, it64, tmp_path, monkeypatch):
    src = _src(it64, "k")
    server[K("k")] = _reference(it64)
    import builtins
    real_fdopen = os.fdopen

    class Slow:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.fh.close()

        def write(self, b):
            time.sleep(0.5)
            return self.fh.write(b)
    monkeypatch.setattr(os, "fdopen", lambda fd, mode="r", *a, **k: Slow(real_fdopen(fd, mode)))

    async def run():
        t = asyncio.ensure_future(voices._trackmix_cmd(src, 0))
        await asyncio.sleep(0.2)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    _go(run)
    assert not list(tmp_path.glob("sbtrackmix*"))


def test_a_branch_renders_no_further_than_the_want_file(tmp_path, it64, cached):
    cached[K("k")] = _reference(it64)
    plan = _plan(_src(it64, "k"))
    h = _Helper(tmp_path, plan)
    try:
        h.until(lambda: any(e[0] == "snap" and int(e[1]) >= 10 * RATE for e in h.events))
        out = tmp_path / "paced.pcm"
        Path(str(out) + ".want").write_text(str(13 * RATE))
        h.send(f"branch p {(1 << 64) - 2} {10 * RATE} {out}")
        h.until(lambda: any(e[:2] == ["branch", "p"] for e in h.events))
        time.sleep(1.0)
        size = out.stat().st_size
        assert size == 3 * RATE * 8, size                     # (seconds 10, 11, 12: up to the 13 s asked)
        time.sleep(0.5)
        assert out.stat().st_size == size                     # (and no further)
        Path(str(out) + ".want").write_text(str(20 * RATE))
        h.until(lambda: out.stat().st_size >= 10 * RATE * 8, 10)
        assert not any(e[:2] == ["done", "p"] for e in h.events)
    finally:
        h.close()


def test_the_read_ahead_starts_a_run_only_once_the_tune_has_played_a_while(server, it64, monkeypatch):
    monkeypatch.setattr(voices, "_TRACKMIX_WARM_AFTER_S", 0.6)
    server[K("a")] = _reference(it64)
    src = _src(it64, "a")
    src["noted_at"] = time.monotonic()
    skipped = _src(it64, "b")
    skipped["noted_at"] = time.monotonic()
    server[K("b")] = server[K("a")]

    async def run():
        voices._SOURCES[("b", 0)] = skipped
        voices.trackmix_warm("b", 0, skipped, at_once=False)
        voices._SOURCES[("a", 0)] = src
        voices.trackmix_warm("a", 0, src, at_once=False)        # (b skipped: a read since)
        await asyncio.sleep(0.1)
        voices._SOURCES[("a", 0)] = dict(src)                   # (the stream asked again: re-noted)
        await asyncio.sleep(0.2)
        assert not voices._SIDMIX_RUNS                            # (not yet)
        end = time.monotonic() + 10
        while ("a", 0) not in voices._SIDMIX_RUNS:
            assert time.monotonic() < end
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        assert ("b", 0) not in voices._SIDMIX_RUNS
        assert "--nice" in voices._SIDMIX_RUNS[("a", 0)].cmd
        assert voices._SIDMIX_RUNS[("a", 0)].cmd[voices._SIDMIX_RUNS[("a", 0)].cmd.index("--nice") + 1] == "19"
    try:
        _go(run)
    finally:
        voices._SOURCES.pop(("a", 0), None)
        voices._SOURCES.pop(("b", 0), None)


def test_the_cap_is_thirty_minutes_for_modules_only(monkeypatch, cached):
    assert voices._TRACKER_MAX_S == 1800 and voices._MAX_TUNE_S == 900
    if not MOD.is_file():
        pytest.skip("fixture not present")
    src = _src(MOD, "k")
    cached[src["cache_key"]] = _reference(MOD)
    assert _plan(src) is not None
    monkeypatch.setattr(voices, "_TRACKER_MAX_S", 60.0)              # (a 96 s module past a 60 s cap)
    voices._TRACKER_PLANS.clear()
    assert _plan(src) is None


def test_a_settings_change_since_the_play_offers_no_mix_of_the_old_render(monkeypatch, cached):
    """The play's render was made with the Amiga resampler on; set off since:
    no plan for it (never a run that would differ, never marked as differing)."""
    if not MOD.is_file():
        pytest.skip("fixture not present")
    src = _src(MOD, "k")
    cached[src["cache_key"]] = _reference(MOD)
    monkeypatch.setattr(settings, "amiga_resampler", "off")
    assert _plan(src) is None
    assert not voices._TRACKMIX_DIFFERS
    monkeypatch.setattr(settings, "amiga_resampler", "auto")
    assert _plan(src) is not None


def test_the_in_process_mix_checks_itself_against_the_reference(server, monkeypatch):
    """Without the helper the mix renders from the start beside the every-
    channel render, which is compared with the reference: a difference (here:
    the Amiga resampler left out of the plan) ends it — 422, and no mix of
    that render from then on."""
    if not MOD.is_file():
        pytest.skip("fixture not present")
    monkeypatch.setattr(voices, "_trackmix_ok", lambda: False)
    src = _src(MOD, "k")
    server[src["cache_key"]] = _reference(MOD)
    real = voices._tracker_plan

    async def no_amiga(src_, subsong, wait=True):
        p = await real(src_, subsong, wait)
        return {**p, "ctls": []}
    monkeypatch.setattr(voices, "_tracker_plan", no_amiga)

    async def run():
        job = await voices._start_job(None, "t", 0, "mix", 0b1110, src, 5 * RATE)
        end = time.monotonic() + 30
        while not job.error and time.monotonic() < end:
            await asyncio.sleep(0.02)
        assert job.error == "the tracker render failed"
        assert await voices._differs(src)
    _go(run)


def test_a_paced_branch_is_not_a_stalled_one_and_a_seek_forward_is_rendered(server, it64, monkeypatch):
    """A branch waiting at its ``.want`` frame (nothing read for a while — a
    pause, a kept mask) is not taken for a failed one; an ask far past what
    it may render moves the limit before it waits (with the helper and
    without)."""
    monkeypatch.setattr(voices, "_SIDMIX_STALL_S", 1.0)
    monkeypatch.setattr(voices, "_TRACKMIX_AHEAD_S", 5.0)
    server[K("k")] = _reference(it64)
    src = _src(it64, "k")

    class T:
        path, format, duration = str(it64), "Impulse Tracker", 46.0

    async def resolve(track_id, subsong, request):
        return "t", T(), 0
    monkeypatch.setattr(voices, "_resolve", resolve)
    voices._SOURCES[("t", 0)] = src
    mask = ((1 << 64) - 1) & ~1

    async def ask(start):
        for _ in range(300):
            r = await voices.get_voice_pcm("t", kind="mix", mask=mask, start=start, count=RATE,
                                           subsong=None, request=None, _user=None)
            if r.status_code == 200 and int(r.headers["X-Voices-Frames"]) == RATE:
                return r
            await asyncio.sleep(0.05)
        raise AssertionError(r.status_code)

    async def run():
        await ask(5 * RATE)
        job = voices._JOBS[("t", 0, "mix", mask)]
        base = job.base
        assert job.sidmix and job.pace_to == 11 * RATE
        await asyncio.sleep(3.0)                                  # (no reads: the branch waits)
        assert job.sidmix and job.base == base and not job.error
        assert (job.files[0][0].stat().st_size // 8) + base <= job.pace_to + RATE
        r = await ask(8 * RATE)                                   # (within its file: the same branch)
        assert r.body == _render(await voices._tracker_plan(src, 0), mask, 8 * RATE, RATE)
    _go(run)
    monkeypatch.setattr(voices, "_trackmix_ok", lambda: False)    # the in-process render: paced alike

    async def run2():
        await ask(2 * RATE)
        job = voices._JOBS[("t", 0, "mix", mask)]
        assert not job.sidmix
        await asyncio.sleep(0.5)
        assert job.ready <= job.pace_to + int(voices._SLICE_S * RATE)
        r = await ask(30 * RATE)                                  # (a seek far past the limit)
        assert r.body == _render(await voices._tracker_plan(src, 0), mask, 30 * RATE, RATE)
    try:
        _go(run2)
    finally:
        voices._SOURCES.pop(("t", 0), None)


def test_a_module_not_readable_now_is_not_called_unsupported(monkeypatch):
    """A share / ZIP member / online file that can't be read this moment:
    ``_NotReadable`` (voices_info answers "pending"), never "no mixer"."""
    import asyncio
    from soniqboom.api import voices
    from soniqboom.core import tracker_voices

    async def ident(src):
        return ("not-readable-now", 1)

    async def no_bytes(src):
        return None
    monkeypatch.setattr(tracker_voices, "is_available", lambda: True)
    monkeypatch.setattr(voices, "_src_ident", ident)
    monkeypatch.setattr(voices, "_src_bytes", no_bytes)
    voices._TRACKER_NAMES.pop(("not-readable-now", 1), None)
    with pytest.raises(voices._NotReadable):
        asyncio.run(voices._tracker_voices({"src": None}))
