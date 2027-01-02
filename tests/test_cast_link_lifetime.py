# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cast links outlive the playback they were minted for.

A link is minted once per play (and once per entry of a Chromecast
QUEUE_LOAD) and never refreshed, while the renderer re-requests it with Range
on a seek or after a pause.  It lived a fixed 30 min, so a seek in minute 31
of a long mix, or a queue entry starting more than 30 min after the load, got
404 "Stream link no longer valid".  Now: start offset + 2 x duration + 30 min,
an unknown duration counted as an hour, capped at 24 h.  A queued DSD track
also carries the 88.2 kHz rate a single play pins (and the prewarm warms).
Fully mocked: no device, no network."""
from __future__ import annotations

import time

import pytest

from soniqboom.core import cast_session, cast_tokens
from soniqboom.core.cast_session import CastSession, QueueItem
from soniqboom.core.cast_targets import CastTarget

MIN = 60


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setattr(cast_tokens, "_SECRET_CACHE", b"k" * 32)
    cast_tokens._reset_replay_state_for_tests()


def _claims_at(url: str, monkeypatch, later_s: float):
    tok = url.split("/cast/", 1)[1].split("/", 1)[0]
    now = time.time()
    with monkeypatch.context() as m:
        m.setattr(cast_tokens.time, "time", lambda: now + later_s)
        return cast_tokens.verify_token(tok)


class _TM:
    def __init__(self, tid, secs, ext="mp3"):
        self.id, self.path, self.title, self.artist, self.album = tid, f"/m/{tid}.{ext}", tid, "", ""
        self.duration, self.format = float(secs), ext


class _Ctrl:
    def __init__(self):
        self.played, self.loaded = [], []

    async def play(self, stream_url, **kw):
        self.played.append(stream_url)

    async def queue_load(self, metas):
        self.loaded = metas


@pytest.fixture()
def lib(monkeypatch):
    tracks: dict = {}

    async def get_track(tid):
        return tracks.get(tid)

    async def base(*_host):
        return "http://h"
    monkeypatch.setattr(cast_session, "get_track", get_track)
    monkeypatch.setattr(cast_session, "_server_base_url", base)
    monkeypatch.setattr("soniqboom.core.skip_rules.entry_skipped", lambda *a, **k: False)
    return tracks


def _session(ctrl, caps=("mp3", "flac")):
    s = CastSession(CastTarget(id="t", name="T", protocol="cast", host="h"))

    async def ensure():
        return ctrl
    s._ensure_controller = ensure
    s._caps = set(caps)

    async def no_prewarm(*a, **k):
        return None
    s._prewarm_lookahead = no_prewarm
    return s


@pytest.mark.asyncio
async def test_a_90_minute_tracks_link_still_verifies_at_minute_60_and_after_it_ends(lib, monkeypatch):
    lib["mix"] = _TM("mix", 90 * MIN)
    ctrl = _Ctrl()
    out = await _session(ctrl).play_track(track_id="mix", user_id="u1")
    url = out["stream_url"]
    for later in (31 * MIN, 60 * MIN, 95 * MIN):          # a seek, a resume after the end
        c = _claims_at(url, monkeypatch, later)
        assert c is not None, f"link refused {later // MIN} min in"
        assert c["tid"] == "mix" and c["uid"] == "u1" and c["tg"] == "t" and c["jti"]
    assert _claims_at(url, monkeypatch, 3.6 * 3600) is None   # 2 x 90 + 30 min = 3.5 h


def test_the_lifetime_formula_and_its_bounds():
    assert cast_tokens.ttl_for_playback(90 * MIN) == (2 * 90 + 30) * MIN
    assert cast_tokens.ttl_for_playback(3 * MIN) == 36 * MIN
    assert cast_tokens.ttl_for_playback(0) == (2 * 60 + 30) * MIN      # unknown: an hour
    assert cast_tokens.ttl_for_playback(None) == (2 * 60 + 30) * MIN
    assert cast_tokens.ttl_for_playback(float("nan")) == (2 * 60 + 30) * MIN
    assert cast_tokens.ttl_for_playback(5 * MIN, start_in_s=40 * MIN) == 80 * MIN
    assert cast_tokens.ttl_for_playback(30 * 3600) == 24 * 3600         # the cap
    assert cast_tokens.ttl_for_playback(MIN, start_in_s=float("inf")) == 24 * 3600


def test_a_link_past_the_cap_is_refused(monkeypatch):
    tok = cast_tokens.issue_token(track_id="t", ttl_seconds=7 * 24 * 3600)
    url = f"http://h/cast/{tok}/x.mp3"
    assert _claims_at(url, monkeypatch, 23.9 * 3600) is not None
    assert _claims_at(url, monkeypatch, 24 * 3600 + 5) is None


def test_exp_stays_mandatory():
    import base64
    import hashlib
    import hmac
    import json

    def enc(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    h = enc(b'{"alg":"HS256","typ":"SBC"}')
    body = enc(json.dumps({"tid": "t", "jti": "n"}).encode())
    sig = enc(hmac.new(b"k" * 32, f"{h}.{body}".encode(), hashlib.sha256).digest())
    assert cast_tokens.verify_token(f"{h}.{body}.{sig}") is None


@pytest.mark.asyncio
async def test_queue_entries_late_in_a_long_queue_verify_when_they_start(lib, monkeypatch):
    # 12 entries of 20 min: the last one starts 220 min after the load.
    ids = [f"q{i}" for i in range(12)]
    for i in ids:
        lib[i] = _TM(i, 20 * MIN)
    ctrl = _Ctrl()
    await _session(ctrl).queue_load([QueueItem(track_id=i) for i in ids], user_id="u1")
    urls = [m["stream_url"] for m in ctrl.loaded]
    assert len(urls) == 12
    for n, url in enumerate(urls):
        start = n * 20 * MIN
        # mid-track and right at its end (a seek back after a pause)
        for later in (start + 10 * MIN, start + 20 * MIN):
            c = _claims_at(url, monkeypatch, later)
            assert c is not None, f"entry {n} refused {later // MIN} min after the load"
            assert c["uid"] == "u1" and c["tg"] == "t"
    jtis = {_claims_at(u, monkeypatch, 0)["jti"] for u in urls}
    assert len(jtis) == 12                                   # one nonce per entry, as before


@pytest.mark.asyncio
async def test_a_queued_dsd_track_carries_88200_like_a_single_play(lib, monkeypatch):
    lib["d"] = _TM("d", 4 * MIN, ext="dsf")
    lib["m"] = _TM("m", 4 * MIN)
    ctrl = _Ctrl()
    s = _session(ctrl)
    await s.queue_load([QueueItem(track_id="m"), QueueItem(track_id="d")])
    queued = {m["title"]: _claims_at(m["stream_url"], monkeypatch, 0) for m in ctrl.loaded}
    assert queued["d"].get("sr") == 88200
    assert "sr" not in queued["m"]
    single = await s.play_track(track_id="d")
    assert _claims_at(single["stream_url"], monkeypatch, 0)["sr"] == 88200
    # (cast_stream keys the render by the claim's rate: ar88200, the prewarm's key)


# ── the admin's cap (conf ``cast_link_max_hours``, Settings → System → Cast) ──

@pytest.fixture()
def cap(monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "cast_link_max_hours", 24)
    return settings


@pytest.mark.asyncio
async def test_a_2_hour_cap_ends_a_90_minute_tracks_link_at_2_hours(lib, monkeypatch, cap):
    cap.cast_link_max_hours = 2
    lib["mix"] = _TM("mix", 90 * MIN)
    ctrl = _Ctrl()
    url = (await _session(ctrl).play_track(track_id="mix", user_id="u1"))["stream_url"]
    assert _claims_at(url, monkeypatch, 119 * MIN) is not None
    assert _claims_at(url, monkeypatch, 121 * MIN) is None


@pytest.mark.asyncio
async def test_a_48_hour_cap_keeps_queue_entries_20_and_30_hours_out_valid(lib, monkeypatch, cap):
    ids = [f"q{i}" for i in range(31)]                       # 1 h each: entry n starts n hours in
    for i in ids:
        lib[i] = _TM(i, 60 * MIN)
    for hours, n, ok in ((48, 20, True), (48, 30, True), (24, 30, False), (12, 20, False)):
        cap.cast_link_max_hours = hours
        ctrl = _Ctrl()
        await _session(ctrl).queue_load([QueueItem(track_id=i) for i in ids])
        got = _claims_at(ctrl.loaded[n]["stream_url"], monkeypatch, n * 3600 + 30 * MIN)
        assert (got is not None) is ok, f"cap {hours} h, entry starting {n} h in"
    # Under the cap an entry's link still ends at its own need: 20 + 2 + 0.5 h.
    cap.cast_link_max_hours = 48
    ctrl = _Ctrl()
    await _session(ctrl).queue_load([QueueItem(track_id=i) for i in ids])
    assert _claims_at(ctrl.loaded[20]["stream_url"], monkeypatch, 22 * 3600) is not None
    assert _claims_at(ctrl.loaded[20]["stream_url"], monkeypatch, 23 * 3600) is None


def test_a_bad_conf_value_is_clamped_or_the_default(cap):
    from soniqboom.config import normalize_cast_link_max_hours as n
    assert [n(0), n(1), n(500), n("6"), n(None), n("x"), n(True)] == [1, 1, 168, 6, 24, 24, 24]
    cap.cast_link_max_hours = 9999                           # (an env override past the range)
    assert cast_tokens.ttl_for_playback(100 * 3600) == 168 * 3600


def _dlna_link(track_id="d1"):
    """A DLNA Media Server Browse ``<res>`` link, as ``dlna_upnp._res`` mints it."""
    from soniqboom.api import dlna_upnp
    xml = dlna_upnp._res({"id": track_id, "title": "T", "path": "/m/t.flac"}, "http://h",
                         codec=None, ext="flac", mime="audio/flac", bitrate=None,
                         subsong=None, dur_attr="")
    return xml.split(">", 1)[1].split("<", 1)[0]


@pytest.mark.parametrize("hours, ok_at, refused_at", [
    (2, 119 * MIN, 121 * MIN),            # a 2 h cap: refused at 2 h 1 min
    (48, 30 * 3600, 48 * 3600 + 60),      # 48 h: still valid at 30 h
    (24, 23.9 * 3600, 24 * 3600 + 60),    # the default: a day, as before
])
def test_dlna_browse_links_live_the_cap(monkeypatch, cap, hours, ok_at, refused_at):
    cap.cast_link_max_hours = hours
    url = _dlna_link()
    assert "/cast/" in url
    c = _claims_at(url, monkeypatch, ok_at)
    assert c is not None and c.get("o") == "dlna" and "uid" not in c
    assert c["exp"] - c["iat"] == hours * 3600
    assert _claims_at(url, monkeypatch, refused_at) is None


def test_a_dlna_link_keeps_the_life_it_was_made_with(monkeypatch, cap):
    cap.cast_link_max_hours = 48
    old = _dlna_link()
    cap.cast_link_max_hours = 2                          # lowered afterwards
    assert _claims_at(old, monkeypatch, 30 * 3600) is not None
    assert _claims_at(_dlna_link(), monkeypatch, 121 * MIN) is None


@pytest.fixture()
def admin_api(tmp_path, tmp_data_dir, monkeypatch, cap):
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from soniqboom import config
    from soniqboom.api import admin
    from soniqboom.core import users as core_users
    conf = tmp_path / "SoniqBoom.conf"
    conf.write_text(json.dumps({"offline": True}))
    real_load, real_save = config.load_local_conf, config.save_local_conf
    monkeypatch.setattr(config, "load_local_conf", lambda path=conf: real_load(path))
    monkeypatch.setattr(config, "save_local_conf", lambda data, path=conf: real_save(data, path))
    monkeypatch.setattr(core_users, "_instance", None)
    us = core_users.init_user_store(tmp_data_dir)
    pw = "Very-Long-Pass-123!"
    adm = us.create(username="adm", password=pw, role="admin")
    ed = us.create(username="ed", password=pw, role="edit")
    app = FastAPI()
    app.include_router(admin.router, prefix="/api")

    def as_(user):
        c = TestClient(app)
        c.cookies.set("sb_session", us.issue_session(user.id)[0])
        return c
    return {"admin": as_(adm), "edit": as_(ed), "anon": TestClient(app), "conf": conf}


def test_the_admin_sets_the_cap_live_and_it_is_stored(admin_api, cap):
    import json
    c = admin_api["admin"]
    assert c.get("/api/admin/settings").json()["cast_link_max_hours"] == 24
    r = c.put("/api/admin/settings", json={"cast_link_max_hours": 48})
    assert r.status_code == 200, r.text
    assert cap.cast_link_max_hours == 48
    assert json.loads(admin_api["conf"].read_text())["cast_link_max_hours"] == 48
    assert c.get("/api/admin/settings").json()["cast_link_max_hours"] == 48
    assert cast_tokens.ttl_for_playback(30 * 3600) == 48 * 3600       # (no restart)


@pytest.mark.parametrize("bad", [0, 169, 1.5, -3, "abc", None, True, [], "2.5"])
def test_out_of_range_caps_are_refused_and_nothing_changes(admin_api, cap, bad):
    import json
    c = admin_api["admin"]
    r = c.put("/api/admin/settings",
              json={"cast_link_max_hours": bad, "zip_extract_cache_max_mb": 4096})
    assert r.status_code == 422
    assert cap.cast_link_max_hours == 24
    stored = json.loads(admin_api["conf"].read_text())
    assert "cast_link_max_hours" not in stored and "zip_extract_cache_max_mb" not in stored


def test_only_an_admin_sets_the_cap(admin_api, cap):
    assert admin_api["edit"].put("/api/admin/settings", json={"cast_link_max_hours": 2}).status_code == 403
    assert admin_api["anon"].put("/api/admin/settings", json={"cast_link_max_hours": 2}).status_code == 401
    assert admin_api["edit"].get("/api/admin/settings").status_code == 403
    assert cap.cast_link_max_hours == 24
