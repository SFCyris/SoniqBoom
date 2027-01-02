# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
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

async def test_pause_ends_our_stream_and_keeps_the_place(no_creds, small_timeouts):
    """The lock is free during the stream, so a pause gets through at once.
    pyatv 0.17 cannot pause a stream: it is ended and its place kept."""
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe)
    ended = []
    await ctrl.play(stream_url=URL, content_type="audio/flac", start_s=40.0,
                    on_ended=lambda: ended.append(1))
    pos = await ctrl.position()
    assert (pos["position_s"], pos["duration_s"], pos["device_state"]) == (43, 240, "playing")
    await asyncio.wait_for(ctrl.pause(), timeout=2.0)
    assert probe.playing_url is None and not ctrl.streaming()
    assert ctrl.paused_at == 41.5            # (sent 1.5 s ahead of what is heard)
    pos = await ctrl.position()
    assert (pos["position_s"], pos["duration_s"], pos["device_state"]) == (41.5, 240, "paused")
    await ctrl.pause()                                  # a second one changes nothing
    assert ctrl.paused_at == 41.5
    await ctrl.stop()
    assert ctrl.paused_at is None and ended == []
    # with no stream of ours the receiver's own controls are used
    await ctrl.pause()
    await ctrl.resume()
    atv.remote_control.pause.assert_awaited_once()
    atv.remote_control.play.assert_awaited_once()


async def test_on_ended_only_when_the_track_ends_by_itself(no_creds, small_timeouts):
    ended = []
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, track_s=0.3)
    await ctrl.play(stream_url=URL, content_type="audio/flac", on_ended=lambda: ended.append("a"))
    await asyncio.sleep(0.6)
    assert ended == ["a"]
    # replaced, stopped and failed streams tell nobody
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/flac", on_ended=lambda: ended.append("b"))
    await ctrl.play(stream_url=URL2, content_type="audio/flac", on_ended=lambda: ended.append("c"))
    await ctrl.stop()
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, fail_after_s=0.2)
    await ctrl.play(stream_url=URL, content_type="audio/flac", on_ended=lambda: ended.append("d"))
    await asyncio.sleep(0.5)
    assert ended == ["a"]


async def test_airplay1_is_told_where_to_start(no_creds, small_timeouts):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe, ap2=False)
    await ctrl.play(stream_url=URL, content_type="audio/mpeg", start_s=61.7)
    assert atv.stream.play_url.await_args.kwargs == {"position": 61}
    assert (await ctrl.position())["position_s"] == 3      # the receiver's own clock
    assert ctrl.needs_start_url is False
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
    await asyncio.wait_for(session.pause(), timeout=2.0)
    assert probe.playing_url is None
    await asyncio.wait_for(session.resume(), timeout=2.0)
    assert probe.playing_url == URL and ctrl.paused_at is None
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


async def test_airplay1_keeps_its_place_by_our_own_clock(no_creds, small_timeouts):
    """pyatv states no position for a URL it was told to play."""
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe, ap2=False)
    atv.metadata.playing.side_effect = None
    atv.metadata.playing.return_value = SimpleNamespace(
        position=None, total_time=None, device_state=DeviceState.Idle)
    await ctrl.play(stream_url=URL, content_type="audio/mpeg", start_s=61.0)
    await asyncio.sleep(0.3)
    await ctrl.pause()
    assert 61.25 <= ctrl.paused_at < 63


# ── a queue on the real controller ────────────────────────────────────────

def _queue_session(monkeypatch, ctrl):
    from soniqboom.core import cast_session, cast_tokens, skip_rules
    from soniqboom.core.cast_targets import CastTarget
    s = cast_session.CastSession(CastTarget(id="t", name="T", protocol="airplay", host="h"))
    s._controller, s._caps, s.links = ctrl, {"flac"}, []

    async def track(tid):
        return SimpleNamespace(id=tid, path=f"/x/{tid}.flac", title=tid, artist="",
                               album="", duration=200.0, format="FLAC")
    monkeypatch.setattr(cast_session, "get_track", track)
    monkeypatch.setattr(cast_session, "_airplay_artwork_bytes", AsyncMock(return_value=None))
    monkeypatch.setattr(cast_tokens, "build_stream_url", lambda **k: (
        s.links.append((k["track_id"], k.get("start_s"))), f"u:{k['track_id']}")[1])
    monkeypatch.setattr(skip_rules, "entry_skipped", lambda *a: False)
    monkeypatch.setattr(cast_session.CastSession, "_prewarm_lookahead",
                        AsyncMock(return_value=None))
    return s, lambda ids: s.queue_load([cast_session.QueueItem(i) for i in ids], base_url="http://b")


def _starts(probe):
    return [u for e, u in probe.events if e == "start"]


async def test_queue_passes_a_track_that_does_not_start(with_creds, small_timeouts, monkeypatch):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe, track_s=0.2)
    s, load = _queue_session(monkeypatch, ctrl)
    ok, bad = atv.stream.stream_file.side_effect, {"u:b"}

    async def stream(url, *a, **k):
        if url in bad:
            raise RuntimeError("could not decode")
        return await ok(url, *a, **k)
    atv.stream.stream_file.side_effect = stream
    await load("abc")
    await asyncio.sleep(0.5)
    assert _starts(probe) == ["u:a", "u:c"]
    # … but not a whole queue of them; the reason is told
    bad |= {f"u:{c}" for c in "defgh"}
    s._quick_ends = 0
    await load("adefgh")
    await asyncio.sleep(0.5)
    assert s.state.queue_index < 5
    assert (await s.position())["error"] == "could not decode"
    await s.stop()
    assert "error" not in await s.position()


async def test_queue_goes_on_from_a_track_that_ended_in_setup(
        with_creds, small_timeouts, monkeypatch):
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, track_s=0.02)
    s, load = _queue_session(monkeypatch, ctrl)
    await load("ab")
    await asyncio.sleep(0.3)
    assert _starts(probe) == ["u:a", "u:b"]


async def test_airplay1_receiver_that_never_plays_stops_the_queue(
        with_creds, small_timeouts, monkeypatch):
    """The call returns cleanly after a while: far too soon for the track."""
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, ap2=False, track_s=0.2)
    s, load = _queue_session(monkeypatch, ctrl)
    await load("abcdef")
    await asyncio.sleep(1.5)
    assert len(_starts(probe)) == 3 and (await s.position())["error"]


async def test_pause_as_the_track_ends_holds_the_queue(with_creds, small_timeouts, monkeypatch):
    probe = _Probe()
    ctrl, atv = _make_ctrl(probe, track_s=0.3)
    s, load = _queue_session(monkeypatch, ctrl)
    await load("ab")
    ask = atv.metadata.playing.side_effect

    async def slow():                       # the track ends while pause asks
        r = await ask()
        await asyncio.sleep(0.35)
        return r
    atv.metadata.playing.side_effect = slow
    await s.pause()
    atv.metadata.playing.side_effect = ask
    await asyncio.sleep(0.2)
    assert _starts(probe) == ["u:a"] and (await s.position())["device_state"] == "paused"
    await s.resume()
    assert _starts(probe) == ["u:a", "u:b"] and ctrl.paused_at is None


async def test_failed_play_leaves_the_paused_track(with_creds, small_timeouts, monkeypatch):
    probe = _Probe()
    probe.stop_event = asyncio.Event()
    ctrl, atv = _make_ctrl(probe)
    s, _load = _queue_session(monkeypatch, ctrl)
    await s.play_track(track_id="a", base_url="http://b")
    await s.pause()
    ok = atv.stream.stream_file.side_effect
    atv.stream.stream_file.side_effect = RuntimeError("receiver busy")
    with pytest.raises(RuntimeError):
        await s.play_track(track_id="b", base_url="http://b")
    atv.stream.stream_file.side_effect = ok
    probe.stop_event.clear()
    await s.resume()
    assert s.links[-1] == ("a", 1.5)
    await s.stop()


async def test_the_gap_between_two_tracks_is_not_idle(with_creds, small_timeouts, monkeypatch):
    from soniqboom.core import cast_session
    probe = _Probe()
    ctrl, _atv = _make_ctrl(probe, track_s=0.3)
    s, load = _queue_session(monkeypatch, ctrl)
    monkeypatch.setattr(cast_session, "_sessions", {"t": s})
    await load("ab")
    s.state.last_activity -= cast_session._IDLE_TIMEOUT_S + 60

    async def art(_tid):
        await asyncio.sleep(0.3)
    monkeypatch.setattr(cast_session, "_airplay_artwork_bytes", art)
    while ctrl.streaming():
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert await cast_session.reap_idle_sessions() == 0
    await asyncio.sleep(0.4)
    assert _starts(probe) == ["u:a", "u:b"]
    await s.stop()
