"""Seams between the review-batch R1 wave-1 fixes (found by the integration
review): the duplicates heal's place in startup, and the AirPlay stream task
against the idle-session reaper and a time-boxed shutdown step."""
import asyncio
import inspect
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from test_cast_airplay_stream_task import _Probe, _make_ctrl, no_creds, URL  # noqa: E402,F401
from test_duplicates_one_path import _library, _gid, ML  # noqa: E402

from soniqboom.core import availability, cast_session, catalogue, scanner, source_twins  # noqa: E402
from soniqboom.core import store as store_mod  # noqa: E402
from soniqboom.core.cast_targets import CastTarget  # noqa: E402
from soniqboom.core.store import TrackStore  # noqa: E402


def test_the_duplicates_heal_is_installed_after_the_catalogue_roots():
    """The one-time heal (dup_grouping_rev) tells online-collection tunes by
    path, so main's startup must register the catalogue roots first."""
    import soniqboom.main as main
    src = inspect.getsource(main)
    install = src.index("install_dup_regroup()")
    assert src.index("modland_catalog.register_at_startup()") < install
    assert src.index("online_catalog.register_at_startup()") < install


async def test_the_heal_in_startup_order_ungroups_an_online_tune(monkeypatch):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    source_twins.reset_for_tests()
    availability.reset_for_tests()
    catalogue.register_root(ML, key="modland", label="Modland")
    try:
        c, _t = _library(s)
        s.take_dup_dirty()
        # (2.3.3's Duplicates view grouped the online tune with library files)
        s.update_track_fields_batch([
            ("a", {"duplicate_group_id": "g", "is_duplicate_primary": False}),
            ("b", {"duplicate_group_id": "g", "is_duplicate_primary": False}),
            (c, {"duplicate_group_id": "g", "is_duplicate_primary": True})])
        s.take_dup_dirty()
        monkeypatch.setattr(scanner, "_ensure_dup_runner", lambda: None)
        monkeypatch.setattr(source_twins, "install", lambda loop: None)
        monkeypatch.setattr(s, "_on_dup_dirty", None)
        scanner.install_dup_regroup()        # roots registered first, as main now does
        await scanner._regroup_duplicates_now()
        assert _gid(s, c) is None
        assert s.get_config(scanner._DUP_GROUPING_REV_KEY)
    finally:
        catalogue.unregister_root(ML)


def _session(ctrl):
    s = cast_session.CastSession(CastTarget(id="ap-test", name="AP", protocol="airplay",
                                            host="192.168.1.5"))
    s._controller = ctrl
    return s


async def test_the_idle_reaper_leaves_a_playing_airplay_stream(no_creds):  # noqa: F811
    probe = _Probe()
    probe.stop_event = asyncio.Event()
    ctrl, _atv = _make_ctrl(probe)
    await ctrl.play(stream_url=URL, content_type="audio/mp4", title="long")
    s = _session(ctrl)
    cast_session._sessions["ap-test"] = s
    try:
        s.state.last_activity = time.time() - cast_session._IDLE_TIMEOUT_S - 1
        assert await cast_session.reap_idle_sessions() == 0
        assert probe.playing_url == URL
        assert "ap-test" in cast_session._sessions
    finally:
        cast_session._sessions.pop("ap-test", None)
        await ctrl.disconnect()
    # …and once the stream has ended, an idle session is reaped as before
    s2 = _session(ctrl)
    cast_session._sessions["ap-test"] = s2
    try:
        s2.state.last_activity = time.time() - cast_session._IDLE_TIMEOUT_S - 1
        assert await cast_session.reap_idle_sessions() == 1
    finally:
        cast_session._sessions.pop("ap-test", None)


async def test_a_time_boxed_stop_keeps_the_stream_owned_and_closes_the_session(no_creds):  # noqa: F811
    probe = _Probe()                     # a receiver that ignores stop
    ctrl, atv = _make_ctrl(probe, teardown_s=30)
    await ctrl.play(stream_url=URL, content_type="audio/mp4", title="t")
    task = ctrl._play_task
    s = _session(ctrl)
    cast_session._sessions["ap-test"] = s
    try:
        try:
            await asyncio.wait_for(cast_session.close_session("ap-test"), timeout=3.0)
        except asyncio.TimeoutError:
            pass                         # (the shutdown step gives up)
        assert task.done() or task in ctrl._stray_tasks
        assert atv.close.called
    finally:
        cast_session._sessions.pop("ap-test", None)
        if not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), 0.5)
            except BaseException:        # noqa: BLE001
                pass
