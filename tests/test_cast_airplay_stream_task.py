# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""AirPlay play() runs the pyatv stream as a controller-owned task.

pyatv's ``stream.stream_file`` (AirPlay 2 / RAOP) and ``stream.play_url``
(AirPlay 1) only return when the track has ended.  ``play()`` used to wrap
them in ``asyncio.wait_for(..., 10 s)``, which cancelled every cast about
10 s in (and, with no stored credentials, turned that into a false PIN
prompt).  These tests drive the controller with pyatv fully mocked: a
stream call that blocks for an hour, no discovery, no network.
"""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("pyatv")

from pyatv.const import DeviceState  # noqa: E402

from soniqboom.core import airplay_credentials, cast_airplay  # noqa: E402


URL = "http://10.0.0.5:8121/cast/TOK/song.alac"
URL2 = "http://10.0.0.5:8121/cast/TOK2/other.alac"


class _Probe:
    """Records what the fake pyatv stream did."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.playing_url: str | None = None
        self.stop_event: asyncio.Event | None = None
        # pyatv's RAOP playback manager: acquired for the whole stream_file
        # call, released at the very end of its ``finally``.
        self.acquired = False


def _fake_stream(probe: _Probe, *, setup_s: float = 0.0,
                 setup_error: BaseException | None = None,
                 fail_after_s: float | None = None,
                 report_playing: bool = True,
                 track_s: float | None = None,
                 teardown_s: float = 0.0):
    """A pyatv-like stream coroutine that blocks until the 'track' ends.

    ``setup_error`` raises during setup (before playing is reported),
    ``setup_s`` delays setup, ``fail_after_s`` makes the receiver drop the
    stream after it started, ``report_playing=False`` models a receiver that
    hangs in setup (e.g. waiting on /pair-pin-start).  ``track_s`` ends the
    track by itself; ``teardown_s`` models pyatv's awaited teardown: a cancel
    landing there skips the release, like RAOP's ``finally`` does.
    """
    async def _stream(url, *args, **kwargs):
        from pyatv.exceptions import InvalidStateError
        if probe.acquired:
            raise InvalidStateError("already streaming to device")
        probe.acquired = True
        probe.events.append(("start", url))
        try:
            if setup_s:
                await asyncio.sleep(setup_s)
            if setup_error is not None:
                raise setup_error
            if not report_playing:
                await asyncio.sleep(3600)
            probe.playing_url = url
            if fail_after_s is not None:
                await asyncio.sleep(fail_after_s)
                raise RuntimeError("receiver dropped the stream")
            if track_s is not None:
                await asyncio.sleep(track_s)
                probe.events.append(("ended", url))
                return
            if probe.stop_event is not None:
                await probe.stop_event.wait()   # rc.stop() ends it cleanly
                probe.events.append(("ended", url))
                return
            await asyncio.sleep(3600)           # a very long track
        except asyncio.CancelledError:
            probe.events.append(("cancelled", url))
            raise
        finally:
            probe.playing_url = None
            if teardown_s:
                await asyncio.sleep(teardown_s)  # a cancel here skips the release
            probe.acquired = False
    return _stream


def _make_ctrl(probe: _Probe, *, ap2: bool = True, **stream_kw):
    ctrl = cast_airplay.AirPlayController(identifier="ap-test", target_id="ap-test")
    atv = MagicMock()
    fake = _fake_stream(probe, **stream_kw)
    atv.stream.stream_file = AsyncMock(side_effect=fake)
    atv.stream.play_url = AsyncMock(side_effect=fake)

    async def _playing():
        if probe.playing_url:
            return SimpleNamespace(device_state=DeviceState.Playing,
                                   position=3, total_time=200)
        return SimpleNamespace(device_state=DeviceState.Idle,
                               position=None, total_time=None)
    atv.metadata.playing = AsyncMock(side_effect=_playing)

    async def _rc_stop():
        if probe.stop_event is not None:
            probe.stop_event.set()
    atv.remote_control.stop = AsyncMock(side_effect=_rc_stop)
    atv.remote_control.pause = AsyncMock()
    atv.remote_control.play = AsyncMock()
    ctrl._atv = atv
    ctrl._is_airplay2 = ap2
    return ctrl, atv


@pytest.fixture()
def no_creds(monkeypatch):
    monkeypatch.setattr(airplay_credentials, "get", lambda ident: None)


@pytest.fixture()
def with_creds(monkeypatch):
    monkeypatch.setattr(airplay_credentials, "get", lambda ident: "stored-creds")


@pytest.fixture()
def small_timeouts(monkeypatch):
    """Shrink the setup budget so 'outlives the setup timeout' is cheap."""
    monkeypatch.setattr(cast_airplay, "_OP_TIMEOUT_S", 0.3)
    # Constants the fixed controller adds; absent on the old code.
    monkeypatch.setattr(cast_airplay, "_START_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(cast_airplay, "_START_CONFIRM_S", 0.1, raising=False)
    monkeypatch.setattr(cast_airplay, "_START_WINDOW_S", 0.1, raising=False)
    monkeypatch.setattr(cast_airplay, "_STOP_GRACE_S", 0.1, raising=False)


def _other_tasks() -> list[asyncio.Task]:
    me = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not me and not t.done()]


# ── play returns at start; the stream outlives the setup timeout ─────────

@pytest.mark.parametrize("ap2", [True, False], ids=["airplay2", "airplay1"])
async def test_play_returns_quickly_with_default_timeouts(no_creds, ap2):
    """Unpatched constants: play() returns once the stream has started,
    long before the 10 s setup budget, and the stream keeps running."""
    probe = _Probe()
    probe.stop_event = asyncio.Event()      # rc.stop() ends it, as in pyatv
    ctrl, atv = _make_ctrl(probe, ap2=ap2)
    t0 = time.monotonic()
    await asyncio.wait_for(ctrl.play(stream_url=URL, content_type="audio/mp4",
                                     title="T"), timeout=5.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 4.0, f"play() took {elapsed:.2f}s"
    called = atv.stream.stream_file if ap2 else atv.stream.play_url
    assert called.await_count == 1
    assert probe.playing_url == URL, "stream must still be running after play()"
    await asyncio.wait_for(ctrl.stop(), timeout=2.0)
    assert probe.playing_url is None
    assert ("ended", URL) in probe.events


@pytest.mark.parametrize("ap2", [True, False], ids=["airplay2", "airplay1"])
async def test_stream_outlives_setup_timeout(no_creds, small_timeouts, ap2):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, ap2=ap2)
    t0 = time.monotonic()
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert time.monotonic() - t0 < 0.3 * 0.9 + 0.2
    # Well past the (patched) 0.3 s setup timeout.
    await asyncio.sleep(1.0)
    assert probe.playing_url == URL
    assert ("cancelled", URL) not in probe.events
    pos = await ctrl.position()
    assert pos.get("device_state") == "playing"
    assert "error" not in pos
    await ctrl.disconnect()


# ── stop / disconnect / replace ───────────────────────────────────────────

async def test_stop_cancels_stream_and_leaves_no_task(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert probe.playing_url == URL
    await asyncio.wait_for(ctrl.stop(), timeout=2.0)
    atv.remote_control.stop.assert_awaited()
    assert ("cancelled", URL) in probe.events
    assert probe.playing_url is None
    assert _other_tasks() == []


async def test_stop_lets_a_cleanly_ending_stream_finish(no_creds, small_timeouts):
    """When rc.stop() makes pyatv end the stream itself (RAOP), stop()
    waits for that instead of cancelling pyatv's teardown mid-way."""
    probe = _Probe()
    probe.stop_event = asyncio.Event()
    ctrl, _atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    await asyncio.wait_for(ctrl.stop(), timeout=2.0)
    assert ("ended", URL) in probe.events
    assert ("cancelled", URL) not in probe.events
    assert _other_tasks() == []


async def test_disconnect_cancels_stream(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    await asyncio.wait_for(ctrl.disconnect(), timeout=2.0)
    assert ("cancelled", URL) in probe.events
    atv.close.assert_called_once()
    assert ctrl._atv is None
    assert _other_tasks() == []


async def test_second_play_replaces_first(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    await asyncio.sleep(0.5)
    await ctrl.play(stream_url=URL2, content_type="audio/mp4")
    # The first stream was cancelled (and awaited) before the second began.
    assert probe.events[:3] == [("start", URL), ("cancelled", URL), ("start", URL2)]
    assert probe.playing_url == URL2
    assert atv.stream.stream_file.await_count == 2
    assert len(_other_tasks()) == 1          # only the second stream
    await ctrl.stop()
    assert _other_tasks() == []


# ── pause / resume while streaming ────────────────────────────────────────

async def test_pause_resume_reach_pyatv_while_streaming(no_creds, small_timeouts):
    """The lock is free during the stream, so pause/resume reach pyatv at
    once.  What the receiver does with them is pyatv's: in 0.17 RAOP's
    pause ends the stream and RAOP has no resume (see KNOWN-ISSUES)."""
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    await asyncio.wait_for(ctrl.pause(), timeout=0.5)
    await asyncio.wait_for(ctrl.resume(), timeout=0.5)
    atv.remote_control.pause.assert_awaited_once()
    atv.remote_control.play.assert_awaited_once()
    assert probe.playing_url == URL
    await ctrl.stop()


# ── setup failures keep their old error types ─────────────────────────────

async def test_setup_error_is_raised_unchanged(no_creds, small_timeouts):
    from pyatv.exceptions import AuthenticationError
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, setup_s=0.05,
                            setup_error=AuthenticationError("bad credentials"))
    with pytest.raises(AuthenticationError):
        await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert _other_tasks() == []


async def test_setup_hang_without_credentials_asks_for_pin(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, report_playing=False)
    t0 = time.monotonic()
    with pytest.raises(cast_airplay.PairingRequiredError):
        await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert time.monotonic() - t0 < 2.0
    assert ("cancelled", URL) in probe.events
    assert _other_tasks() == []


async def test_setup_hang_with_credentials_times_out(with_creds, small_timeouts):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, report_playing=False)
    with pytest.raises(asyncio.TimeoutError):
        await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert ("cancelled", URL) in probe.events
    assert _other_tasks() == []


# ── failure after start: logged + surfaced via position() ─────────────────

async def test_failure_after_start_is_logged_and_surfaced(no_creds, small_timeouts, caplog):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, fail_after_s=0.3)
    caplog.set_level(logging.WARNING, logger="soniqboom.core.cast_airplay")
    await ctrl.play(stream_url=URL, content_type="audio/mp4")   # started fine
    await asyncio.sleep(0.6)
    pos = await ctrl.position()
    assert pos.get("device_state") == "idle"
    assert "receiver dropped" in pos.get("error", "")
    assert any("after start" in r.getMessage() for r in caplog.records)
    # The next play clears the error.
    probe2 = _Probe()
    ctrl2, _ = _make_ctrl(probe2)
    ctrl._atv = ctrl2._atv
    await ctrl.play(stream_url=URL2, content_type="audio/mp4")
    assert "error" not in await ctrl.position()
    await ctrl.stop()


# ── cast_session sees the same contract as for Chromecast / DLNA ──────────

async def test_cast_session_play_track_returns_and_close_cancels(
        no_creds, small_timeouts, monkeypatch):
    from soniqboom.core import cast_session, cast_tokens
    from soniqboom.core.cast_targets import CastTarget

    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe)
    target = CastTarget(id="ap-test", name="Test AirPlay", protocol="airplay",
                        host="10.0.0.5")
    session = cast_session.CastSession(target)
    session._controller = ctrl
    session._caps = {"alac", "aac", "mp3", "wav"}

    track = SimpleNamespace(path="/x/song.flac", title="T", artist="A",
                            album="B", format="flac", duration=200)
    monkeypatch.setattr(cast_session, "get_track", AsyncMock(return_value=track))
    monkeypatch.setattr(cast_session, "_server_base_url",
                        AsyncMock(return_value="http://10.0.0.5:8121"))
    monkeypatch.setattr(cast_session, "_airplay_artwork_bytes",
                        AsyncMock(return_value=None))
    monkeypatch.setattr(cast_tokens, "build_stream_url", lambda **kw: URL)
    monkeypatch.setattr(cast_session.CastSession, "_prewarm_lookahead",
                        AsyncMock(return_value=None))

    res = await asyncio.wait_for(session.play_track(track_id="t1"), timeout=2.0)
    assert res["stream_url"] == URL
    assert probe.playing_url == URL
    # The session lock is free again: transport controls go through.
    await asyncio.wait_for(session.pause(), timeout=0.5)
    await asyncio.sleep(0.5)
    assert probe.playing_url == URL
    await asyncio.wait_for(session.close(), timeout=2.0)
    assert ("cancelled", URL) in probe.events
    assert _other_tasks() == []


async def test_stream_that_returns_at_once_still_plays(no_creds):
    """A stream call that returns immediately (the AsyncMock shape older
    mocked tests use, or a receiver that ends the session at once) makes
    play() return normally, with the metadata passed through."""
    ctrl = cast_airplay.AirPlayController(identifier="ap-test", target_id="ap-test")
    atv = MagicMock()
    atv.stream.stream_file = AsyncMock()
    atv.stream.play_url = AsyncMock()
    ctrl._atv = atv
    ctrl._is_airplay2 = True
    await asyncio.wait_for(ctrl.play(stream_url=URL, content_type="audio/mp4",
                                     title="Test Track"), timeout=1.0)
    assert atv.stream.stream_file.await_count == 1
    assert not atv.stream.play_url.called
    if cast_airplay._MEDIA_METADATA_AVAILABLE:
        assert atv.stream.stream_file.call_args.kwargs["metadata"].title == "Test Track"
    assert ctrl._play_task is None
    assert _other_tasks() == []


# ── reviewer-found edges ──────────────────────────────────────────────────

async def test_next_play_during_natural_teardown_waits_for_it(
        no_creds, small_timeouts, monkeypatch):
    """Track ends by itself and pyatv is still in its awaited teardown when
    the next play arrives: the controller must let that teardown finish
    (a cancel there would leave pyatv 'already streaming to device')."""
    monkeypatch.setattr(cast_airplay, "_STOP_GRACE_S", 1.0)   # > teardown_s
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, track_s=0.2, teardown_s=0.3)
    await ctrl.play(stream_url=URL, content_type="audio/mp4")
    while ("ended", URL) not in probe.events:   # track over, teardown running
        await asyncio.sleep(0.005)
    assert probe.acquired
    await ctrl.play(stream_url=URL2, content_type="audio/mp4")
    assert probe.playing_url == URL2
    assert ("cancelled", URL) not in probe.events
    await ctrl.stop()
    assert not probe.acquired
    assert _other_tasks() == []


async def test_play_cancelled_mid_setup_leaves_no_stream(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, report_playing=False)
    t = asyncio.create_task(ctrl.play(stream_url=URL, content_type="audio/mp4"))
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert ("cancelled", URL) in probe.events
    assert ctrl._play_task is None
    assert not ctrl._lock.locked()
    assert _other_tasks() == []


async def test_failure_right_after_playing_is_a_setup_failure(no_creds, small_timeouts):
    """pyatv reports Playing just before RECORD; a RECORD rejected right
    after must still fail play(), not count as started."""
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, fail_after_s=0.005)
    with pytest.raises(RuntimeError, match="receiver dropped"):
        await ctrl.play(stream_url=URL, content_type="audio/mp4")
    assert ctrl._play_task is None
    assert _other_tasks() == []
