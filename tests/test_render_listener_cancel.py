# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GitHub #52, second half: a live render whose last listener left is stopped
once nobody has read it — and nobody has waited for it — for
``stream._IDLE_STOP_GRACE_S`` (``_reap_idle_renders``): its renderer (the whole
``/bin/sh`` pipeline: adplay | filter | ffmpeg) is killed, its temp files are
deleted, nothing is cached.  A listener coming back within the grace keeps it;
a prewarm or a waiter that joined keeps it; a render that finishes is cached as
before.  The in-flight transcode pump (the other live path) stops the same way.

The renderer is a stand-in ``adplay`` (a Python script taking adplay's
arguments, behind a ``/bin/sh`` wrapper because the interpreter's path may hold
spaces) that plays a tone forever — or for ``FAKE_ADPLAY_SECONDS`` — at about
``1 / FAKE_ADPLAY_SLEEP`` times real time, through the real AdLib render path
(``_render_adlib_one`` → ``_tail_render`` → ``_LiveWav``) and the real live
serving (``_serve_live``)."""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
import sys
import time
import types
import uuid
from pathlib import Path

import pytest

from soniqboom.api import stream
from soniqboom.core import conversion_cache

FAKE = r'''import os, struct, sys, time
a = sys.argv[1:]
dev = a[a.index("-d") + 1]
rate = int(a[a.index("-f") + 1])
secs = float(os.environ.get("FAKE_ADPLAY_SECONDS", "0"))   # 0: forever
nap = float(os.environ.get("FAKE_ADPLAY_SLEEP", "0.05"))    # per second of audio
fd = os.open(dev, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600) if dev != "/dev/fd/3" else 3
def w(b):
    while b:
        b = b[os.write(fd, b):]
w(b"RIFF" + struct.pack("<I", 0) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, rate,
  rate * 4, 4, 16) + b"data" + struct.pack("<I", 0))
period = max(2, rate // 440)
frame = struct.pack("<hh", 12000, 12000) * (period // 2) + struct.pack("<hh", -12000, -12000) * (period - period // 2)
tenth = frame * (rate // period // 10)
done = 0.0
while not secs or done < secs - 0.01:
    w(tenth)
    done += (rate // period // 10) * period / rate
    time.sleep(nap / 10)
'''

GRACE = 1.5


def _fake_adplay(tmp_path: Path) -> str:
    (tmp_path / "fake_adplay.py").write_text(FAKE)
    p = tmp_path / "adplay"
    p.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{tmp_path / "fake_adplay.py"}" "$@"\n')
    p.chmod(0o755)
    return str(p)


def _procs(tmp_path: Path) -> "list[tuple[int, int, str]]":
    """``(pid, pgid, command)`` of every process of this test's renders: one
    whose command line names this test's folder, and every process in the
    group of one (the pipeline's tail filter names neither)."""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,pgid=,command="],
                         capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    mine = {r for r in rows if str(tmp_path) in r[2] and "ps -axww" not in r[2]}
    groups = {pg for _, pg, _ in mine if pg != _own_pgid()}
    return sorted(mine | {r for r in rows if r[1] in groups})


def _own_pgid() -> int:
    import os
    return os.getpgid(0)


def _fake_pids(tmp_path: Path) -> "set[int]":
    """The stand-in adplay processes (the python running fake_adplay.py)."""
    return {pid for pid, _, cmd in _procs(tmp_path)
            if str(tmp_path / "fake_adplay.py") in cmd and not cmd.startswith("/bin/sh")}


def _req(headers: "dict | None" = None):
    return types.SimpleNamespace(headers={k.lower(): v for k, v in (headers or {}).items()},
                                 method="GET", cookies={})


async def _until(pred, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return bool(pred())


@pytest.fixture(params=["piped", "adplay-alone"])
def env(request, monkeypatch, tmp_path):
    """A short idle grace, this test's temp folder and cache, and the AdLib
    command shape (``piped``: a ``/bin/sh`` pipeline in a process group of its
    own — adplay | tail filter | ffmpeg; ``adplay-alone``: the macOS app's)."""
    from soniqboom.config import settings
    if request.param == "piped":
        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg not installed")
        monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: False)
    else:
        monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: True)
    rtmp = tmp_path / "rtmp"
    rtmp.mkdir()
    monkeypatch.setattr(stream, "_rtmp", lambda: str(rtmp))
    monkeypatch.setattr(settings, "conversion_cache_dir", str(tmp_path / "conv"))
    monkeypatch.setattr(stream, "_IDLE_STOP_GRACE_S", GRACE)
    monkeypatch.setattr(stream, "_render_sem", stream._RenderSlots(4))
    monkeypatch.delenv("FAKE_ADPLAY_SECONDS", raising=False)
    monkeypatch.setenv("FAKE_ADPLAY_SLEEP", "0.05")          # ~20x real time
    tune = tmp_path / "endless.adl"
    tune.write_bytes(b"\0" * 64)
    ns = types.SimpleNamespace(mode=request.param, tmp=tmp_path, rtmp=rtmp,
                               fake=_fake_adplay(tmp_path), tune=tune)
    yield ns
    for pid, _, _ in _procs(tmp_path):                       # never leave one behind
        with contextlib.suppress(OSError):
            import os
            import signal
            os.kill(pid, signal.SIGKILL)


def _render_fn(ns, key: str):
    return lambda: stream._render_adlib_one(ns.fake, ns.tune, 0, live_key=key)


async def _play(ns, tid: str, *, read: int = 64 * 1024, tag: "str | None" = None):
    """A web play of the tune: the response (once audible), its first
    ``read`` bytes, and its open body (still a listener).  ``tag``: the
    listener it plays for (``stream_track`` sets it)."""
    key = conversion_cache._cache_key(tid, "adlib", 0)
    tok = stream._CLIENT_TAG.set(tag)
    try:
        resp = await stream._serve_live(_req(), track_id=tid, format_type="adlib", subsong=0,
                                        key=key, render_fn=_render_fn(ns, key),
                                        web_session=True, background=None, xf=None,
                                        rendered="adplay")
    finally:
        stream._CLIENT_TAG.reset(tok)
    assert resp.headers.get("x-cache") == "miss-progressive", dict(resp.headers)
    it = resp.body_iterator
    got = 0
    async for c in it:
        got += len(c)
        if got >= read:
            break
    return key, it, got


def _tid(tag: str) -> str:
    return f"i52-{tag}-{uuid.uuid4().hex[:8]}"


@pytest.mark.asyncio
async def test_a_render_nobody_listens_to_any_more_stops_after_the_grace(env):
    key, it, got = await _play(env, _tid("stop"))
    assert got >= 64 * 1024
    assert await _until(lambda: len(_fake_pids(env.tmp)) == 1, 5)
    group = _procs(env.tmp)
    await it.aclose()                                     # the listener disconnects
    left_at = time.monotonic()
    # Within the grace it goes on (a seek / reconnect would attach to it) ...
    await asyncio.sleep(GRACE * 0.6)
    assert len(_fake_pids(env.tmp)) == 1
    grown = sum(p.stat().st_size for p in env.rtmp.iterdir())
    assert grown > 0
    # ... then the whole pipeline is gone, its temp files with it, nothing cached.
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)
    assert time.monotonic() - left_at < GRACE + 5
    if env.mode == "piped":
        assert len(group) >= 3, group                     # sh, adplay, filter, ffmpeg
    assert await _until(lambda: not any(env.rtmp.iterdir()), 5), list(env.rtmp.iterdir())
    assert await conversion_cache.get_cached(key) is None
    assert key not in stream._UADE_LIVE
    assert not [e for e in stream._PREEMPTIBLE.values() if e["key"] == key]


@pytest.mark.asyncio
async def test_the_next_play_after_a_stopped_render_renders_afresh(env):
    tid = _tid("again")
    key, it, _ = await _play(env, tid)
    first = _fake_pids(env.tmp)
    await it.aclose()
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5)
    key2, it2, got2 = await _play(env, tid)               # played again later
    assert key2 == key and got2 >= 64 * 1024
    second = _fake_pids(env.tmp)
    assert len(second) == 1 and not (second & first)      # a new renderer
    await it2.aclose()
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5)


@pytest.mark.asyncio
async def test_a_listener_back_within_the_grace_keeps_the_render(env, monkeypatch):
    # 12 s of audio at ~5x real time: ~2.5 s of rendering, longer than the grace.
    monkeypatch.setenv("FAKE_ADPLAY_SECONDS", "12")
    monkeypatch.setenv("FAKE_ADPLAY_SLEEP", "0.2")
    tid = _tid("back")
    key, it, _ = await _play(env, tid)
    pids = _fake_pids(env.tmp)
    assert len(pids) == 1
    await it.aclose()                                     # e.g. a seek: the old body closes
    await asyncio.sleep(GRACE * 0.5)
    key2, it2, got2 = await _play(env, tid, read=1024)    # ... and the new request attaches
    assert _fake_pids(env.tmp) == pids                    # the same render, no second one
    seen = set(pids)
    body = bytearray()
    async for c in it2:                                   # read on to its end (past the grace)
        body += c
        seen |= _fake_pids(env.tmp)
    assert seen == pids, (seen, pids)
    assert await _until(lambda: conversion_cache._meta.get(key) is not None, 10)
    cached = await conversion_cache.get_cached(key)
    assert cached is not None
    secs = (cached.stat().st_size - 44) / (44100 * 4)
    assert abs(secs - 12.0) < 0.1, secs


@pytest.mark.parametrize("who", ["prewarm", "waiter"])
@pytest.mark.asyncio
async def test_a_render_a_prewarm_or_waiter_joined_is_not_stopped(env, monkeypatch, who):
    monkeypatch.setenv("FAKE_ADPLAY_SECONDS", "30")
    monkeypatch.setenv("FAKE_ADPLAY_SLEEP", "0.2")
    tid = _tid(who)
    key, it, _ = await _play(env, tid)
    pids = _fake_pids(env.tmp)
    want = conversion_cache.PrewarmWant() if who == "prewarm" else None

    async def join():
        tok = conversion_cache.render_interest.set(want) if want is not None else None
        try:
            return await conversion_cache.get_or_render(
                track_id=tid, format_type="adlib", subsong=0, render_fn=_render_fn(env, key))
        finally:
            if tok is not None:
                conversion_cache.render_interest.reset(tok)
    joined = asyncio.ensure_future(join())
    await asyncio.sleep(0.2)
    await it.aclose()                                     # the listener leaves; the joiner stays
    await asyncio.sleep(GRACE + 0.6)
    assert _fake_pids(env.tmp) == pids                    # still rendering past the grace
    path, hit = await asyncio.wait_for(joined, 30)
    assert path.exists()
    secs = (path.stat().st_size - 44) / (44100 * 4)
    assert abs(secs - 30.0) < 0.1, secs
    assert await conversion_cache.get_cached(key) is not None


@pytest.mark.asyncio
async def test_a_render_that_finishes_soon_after_its_listener_left_is_cached(env, monkeypatch):
    # Finishes ~0.7 s after the listener leaves — well within the grace: cached as before.
    monkeypatch.setattr(stream, "_IDLE_STOP_GRACE_S", 4.0)
    monkeypatch.setenv("FAKE_ADPLAY_SECONDS", "4")
    monkeypatch.setenv("FAKE_ADPLAY_SLEEP", "0.2")
    key, it, _ = await _play(env, _tid("short"))
    await it.aclose()
    assert await _until(lambda: conversion_cache._meta.get(key) is not None, 15)
    cached = await conversion_cache.get_cached(key)
    secs = (cached.stat().st_size - 44) / (44100 * 4)
    assert abs(secs - 4.0) < 0.1, secs
    assert await _until(lambda: not _procs(env.tmp), 5)
    assert not any(env.rtmp.iterdir())


@pytest.mark.asyncio
async def test_a_short_tune_read_to_its_end_is_cached(env, monkeypatch):
    monkeypatch.setenv("FAKE_ADPLAY_SECONDS", "2")
    monkeypatch.setenv("FAKE_ADPLAY_SLEEP", "0.5")
    key, it, got = await _play(env, _tid("whole"), read=1024)
    async for c in it:
        got += len(c)
    assert await _until(lambda: conversion_cache._meta.get(key) is not None, 10)
    cached = await conversion_cache.get_cached(key)
    assert cached is not None
    assert abs((cached.stat().st_size - 44) / (44100 * 4) - 2.0) < 0.1


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="ffmpeg missing")
async def test_an_in_flight_transcode_nobody_listens_to_stops_after_the_grace(monkeypatch,
                                                                              tmp_path):
    """The same idle stop for the other live path, the in-flight transcode
    pump (DSD, ALAC, AIFF … played while ffmpeg converts it): an ffmpeg
    stand-in pumping PCM at ~2x real time until killed."""
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "conversion_cache_dir", str(tmp_path / "conv"))
    monkeypatch.setattr(stream, "_IDLE_STOP_GRACE_S", GRACE)
    monkeypatch.setattr(stream, "_render_sem", stream._RenderSlots(4))
    src = tmp_path / "src.aiff"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=30", str(src)], check=True)
    body = tmp_path / "fake_ffmpeg.py"
    body.write_text("import sys, time\nout = sys.stdout.buffer\nchunk = bytes(44100 * 6 // 10)\n"
                    "while True:\n    out.write(chunk); out.flush(); time.sleep(0.05)\n")
    fake = tmp_path / "ffmpeg"
    fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(settings, "ffmpeg_path", str(fake))
    tid = _tid("pump")
    track = types.SimpleNamespace(id=tid, path=str(src), duration=30.0)
    resp = await stream._serve_inflight_wav(_req(), track, src, tid, None, None, "pcm", None)
    inflight = stream._INFLIGHT_TRANSCODES[tid]
    partial, pump = Path(inflight["wav_path"]), inflight["pump_task"]
    it = resp.body_iterator
    got = 0
    async for c in it:
        got += len(c)
        if got > 256 * 1024:
            break
    assert any(str(body) in cmd for _, _, cmd in _procs(tmp_path))
    await it.aclose()                                     # the listener left
    await asyncio.sleep(GRACE * 0.6)
    assert not pump.done()                                # within the grace: goes on
    assert await _until(pump.done, GRACE + 5) and pump.cancelled()
    assert not partial.exists()
    assert await _until(lambda: not _procs(tmp_path), 5), _procs(tmp_path)
    assert await conversion_cache.get_cached(stream._inflight_cache_key(tid, None)) is None
    assert await _until(lambda: tid not in stream._INFLIGHT_TRANSCODES, 3)


@pytest.mark.asyncio
async def test_a_closed_page_retires_the_prewarm_that_started_its_render(env, monkeypatch):
    """The web player prewarms the next track; when it plays, the play attaches
    to the render that prewarm started, and the prewarm is kept while the
    track plays.  The page going away (``/stream/page-gone``) retires it, so
    the render stops once nobody reads it — before, it rendered on to its end."""
    tid = _tid("page")
    key = conversion_cache._cache_key(tid, "adlib", 0)
    page = "pg" + uuid.uuid4().hex[:20]
    sess = "sess-" + uuid.uuid4().hex[:8]
    req = types.SimpleNamespace(headers={}, method="POST", cookies={}, client=None,
                                query_params={"pg": page})
    want = conversion_cache.PrewarmWant()

    async def prewarm():
        tok = conversion_cache.render_interest.set(want)
        try:
            await stream._hold_until_done(
                conversion_cache.get_or_render(track_id=tid, format_type="adlib", subsong=0,
                                               render_fn=_render_fn(env, key)),
                on_cancel=lambda: (want.retire(), stream._poke_slot_waiters()))
        finally:
            conversion_cache.render_interest.reset(tok)
    pk = f"{tid}::.adl::d"
    task = asyncio.ensure_future(prewarm())
    monkeypatch.setitem(stream._prewarm_tasks, pk, task)
    monkeypatch.setitem(stream._prewarm_owner, pk,
                        {stream._prewarm_requester(req, sess, None, page)})
    assert await _until(lambda: key in stream._UADE_LIVE and stream._UADE_LIVE[key]["audible"], 5)
    _, it, _ = await _play(env, tid)                      # the play attaches to it
    pids = _fake_pids(env.tmp)
    assert len(pids) == 1
    await it.aclose()
    await asyncio.sleep(GRACE + 0.6)
    assert _fake_pids(env.tmp) == pids                    # the prewarm still wants it

    async def _auth(*a, **k):
        return None
    monkeypatch.setattr(stream, "_require_stream_auth", _auth)
    resp = await stream.page_gone(req, sb_session=sess, u=None, p=None, s=None, t=None)
    assert resp.status_code == 204
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)
    assert await _until(task.done, 5)
    assert not any(env.rtmp.iterdir())
    assert await conversion_cache.get_cached(key) is None


@pytest.mark.asyncio
async def test_a_want_that_lapses_without_a_word_is_noticed(env, monkeypatch):
    """A prewarm's want can lapse with no poke: the idle stop looks again
    while a render a listener left is still wanted (every grace)."""
    tid = _tid("lapse")
    key, it, _ = await _play(env, tid)
    want = conversion_cache.PrewarmWant()
    tok = conversion_cache.register_interest(key, want)
    try:
        await it.aclose()
        await asyncio.sleep(GRACE + 0.6)
        assert len(_fake_pids(env.tmp)) == 1                # wanted: kept
        want.alive = False                                  # lapses — nobody pokes
        assert await _until(lambda: not _procs(env.tmp), 2 * GRACE + 5), _procs(env.tmp)
        assert await conversion_cache.get_cached(key) is None
    finally:
        conversion_cache.drop_interest(key, tok)


# ── A paused web player keeps its render (it holds no connection) ──────────

def _listener(page: "str | None"):
    """A listener's request and tag: a web player page (``pg``) or a bare
    client (no ``pg``: Subsonic, DLNA, curl)."""
    req = types.SimpleNamespace(headers={"user-agent": "Mozilla/5.0 Chrome/131"},
                                method="GET", cookies={}, client=None,
                                query_params={"pg": page} if page else {})
    sess = "sess-" + uuid.uuid4().hex[:8]
    return req, sess, stream._client_tag(req, sess, None)


async def _start_and_leave(env, *, page: "str | None"):
    """A play start of an endless tune by a listener, read a little, then its
    body closes (Chromium ~15 s into a pause; WebKit between two ranges; a
    seek; a skip)."""
    tid = _tid("pause")
    req, sess, tag = _listener(page)
    stream._note_client_play(tag, tid)                  # its play start (``stream_track``)
    key, it, _ = await _play(env, tid, tag=tag)
    assert len(_fake_pids(env.tmp)) == 1
    await it.aclose()
    return tid, key, req, sess, tag, time.monotonic()


@pytest.mark.asyncio
async def test_a_paused_web_player_keeps_its_render_up_to_the_backstop(env, monkeypatch):
    monkeypatch.setattr(stream, "_IDLE_PAUSED_BACKSTOP_S", 5.0)
    tid, key, _, _, _, left = await _start_and_leave(env, page="pg" + uuid.uuid4().hex[:16])
    await asyncio.sleep(GRACE + 1.5)
    assert len(_fake_pids(env.tmp)) == 1                 # paused past the grace: kept
    # (a resume — ``Range: bytes=N-`` — attaches to it, see the reconnect test)
    assert await _until(lambda: not _procs(env.tmp), 10), _procs(env.tmp)
    assert time.monotonic() - left >= 5.0 - 0.2           # stopped at the backstop
    assert await conversion_cache.get_cached(key) is None
    assert not any(env.rtmp.iterdir())


@pytest.mark.asyncio
async def test_a_paused_player_resuming_after_the_grace_reads_the_same_render(env, monkeypatch):
    page = "pg" + uuid.uuid4().hex[:16]
    tid, key, req, sess, tag, _ = await _start_and_leave(env, page=page)
    pids = _fake_pids(env.tmp)
    await asyncio.sleep(GRACE + 1.0)
    t0 = time.monotonic()
    _, it2, got = await _play(env, tid, read=1024, tag=tag)   # the resume
    assert time.monotonic() - t0 < 1.0
    assert _fake_pids(env.tmp) == pids                    # no restart
    await it2.aclose()
    stream._note_client_play(tag, "another-track")        # then it plays something else
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)


@pytest.mark.asyncio
async def test_a_web_player_that_moved_on_stops_the_render_after_the_grace(env, monkeypatch):
    tid, key, req, sess, tag, _ = await _start_and_leave(env, page="pg" + uuid.uuid4().hex[:16])
    await asyncio.sleep(GRACE + 0.5)
    assert len(_fake_pids(env.tmp)) == 1                 # paused: kept
    moved = time.monotonic()
    stream._note_client_play(tag, _tid("next"))            # plays another track
    await asyncio.sleep(GRACE * 0.6)
    assert len(_fake_pids(env.tmp)) == 1                 # the grace counts from the move
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)
    assert time.monotonic() - moved < GRACE + 5
    assert await conversion_cache.get_cached(key) is None


@pytest.mark.asyncio
async def test_a_page_that_went_away_stops_the_render_after_the_grace(env, monkeypatch):
    page = "pg" + uuid.uuid4().hex[:16]
    tid, key, req, sess, tag, _ = await _start_and_leave(env, page=page)
    await asyncio.sleep(GRACE + 0.5)
    assert len(_fake_pids(env.tmp)) == 1                 # paused: kept

    async def _auth(*a, **k):
        return None
    monkeypatch.setattr(stream, "_require_stream_auth", _auth)
    gone = time.monotonic()
    resp = await stream.page_gone(req, sb_session=sess, u=None, p=None, s=None, t=None)
    assert resp.status_code == 204
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)
    assert time.monotonic() - gone < GRACE + 5
    assert await conversion_cache.get_cached(key) is None


@pytest.mark.asyncio
async def test_a_client_without_a_page_gets_the_plain_grace(env):
    """Subsonic / DLNA / a bare GET say neither a pause nor a move: 20 s."""
    tid, key, req, sess, tag, left = await _start_and_leave(env, page=None)
    assert tag not in stream._PAGED_TAGS
    assert await _until(lambda: not _procs(env.tmp), GRACE + 5), _procs(env.tmp)
    assert time.monotonic() - left < GRACE + 5
