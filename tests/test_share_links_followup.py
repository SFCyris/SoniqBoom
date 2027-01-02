# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Share links, the security review's follow-up and the owner's decisions:
the proxy address only from the trusted proxy, no Host / X-Forwarded-Host
reflection, global limits, a key flood that can't reset a budget, revoking
while sharing is off, Subsonic ``expires`` validation and the 30-day cap of
links made outside the web UI, a running download that stops when downloads
are turned off, one tune never widened to the file, visit counting that
never waits for the store, the watchdog / access log, ``/s`` and a trailing
slash, share renders at background priority with no Voices / VU work, and
links that follow the password (own change keeps this session's links; an
admin reset, Subsonic and setadm end them all — setadm from its own process)
and the role (demotion revokes, disabling pauses).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from soniqboom.api import shares as shares_api
from soniqboom.core import shares as shares_core

from test_share_links import PW, _make, _rest, env  # noqa: F401 — env is a fixture

ROOT = Path(__file__).resolve().parents[1]


def _cached_pw(env):
    from soniqboom.core.users import get_user_store
    get_user_store().check_cached_password = lambda u, p: get_user_store().get_by_username(u) \
        if p == PW else None


# ── 1. The proxy's forwarded address ───────────────────────────────────────

def _client_seen(trusted: str, peer: str, xff: str) -> str:
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    mw = ProxyHeadersMiddleware(app, trusted_hosts=trusted)
    scope = {"type": "http", "client": (peer, 1234), "scheme": "http",
             "headers": [(b"x-forwarded-for", xff.encode())]}
    asyncio.run(mw(scope, None, None))
    return seen["client"]


def test_a_spoofed_leftmost_forwarded_entry_is_not_taken():
    """Trusting exactly the proxy: the address the proxy appended counts, not
    the client-written leftmost entry (with "*" the leftmost one would)."""
    assert _client_seen("172.31.250.2", "172.31.250.2", "6.6.6.6, 203.0.113.9") == "203.0.113.9"
    assert _client_seen("*", "172.31.250.2", "6.6.6.6, 203.0.113.9") == "6.6.6.6"   # (why never *)
    # a client that isn't the proxy can't pick its address at all
    assert _client_seen("172.31.250.2", "198.51.100.7", "6.6.6.6") == "198.51.100.7"


def test_the_https_compose_trusts_exactly_caddy():
    text = (ROOT / "deploy" / "docker-compose.https.yml").read_text()
    allow = re.search(r"FORWARDED_ALLOW_IPS=(\S+)", text).group(1)
    caddy = re.search(r"ipv4_address:\s*([0-9.]+)", text).group(1)
    subnet = re.search(r"subnet:\s*([0-9./]+)", text).group(1)
    import ipaddress
    assert allow == caddy and ipaddress.ip_address(caddy) in ipaddress.ip_network(subnet)
    deploy = (ROOT / "DEPLOY.md").read_text()
    assert "FORWARDED_ALLOW_IPS=*" not in deploy and "FORWARDED_ALLOW_IPS=*" not in text


# ── 6. No Host / X-Forwarded-Host reflection ───────────────────────────────

def test_forwarded_host_is_never_reflected(env, monkeypatch):
    _j, tok = _make(env)
    r = env.anon.get(f"/s/{tok}", headers={"X-Forwarded-Host": "evil.example:444",
                                           "X-Forwarded-Proto": "https"})
    assert "evil.example" not in r.text and f"http://testserver/s/{tok}" in r.text
    r = env.anon.get(f"/s/{tok}/oembed", headers={"Host": 'evil"><x'})
    assert 'evil"' not in r.text and "&gt;&lt;x" not in r.text
    # share_base_url wins over any Host
    from soniqboom import config
    real = config._load_conf
    monkeypatch.setattr(config, "_load_conf",
                        lambda p, **k: {**real(p, **k), "share_base_url": "https://music.example.com"})
    r = env.anon.get(f"/s/{tok}/oembed", headers={"Host": "attacker.test"})
    assert "https://music.example.com/s/" in r.json()["html"] and "attacker" not in r.text


# ── 3. Global limits; a key flood can't reset a budget ─────────────────────

def test_global_request_cap(env, monkeypatch):
    _j, tok = _make(env)
    monkeypatch.setattr(shares_api, "_all_requests", shares_api._Window(5))
    codes = [env.anon.get(f"/s/{tok}/data").status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429, 429]
    assert shares_api.STREAMS_TOTAL < 32


def test_a_key_flood_does_not_reset_a_budget(monkeypatch):
    monkeypatch.setattr(shares_api, "_MAX_CLIENT_KEYS", 10)
    w = shares_api._Window(3)
    for _ in range(3):
        assert w.hit("victim")
    assert not w.hit("victim")
    for i in range(50):
        w.hit(f"2001:db8:{i:x}::/64")          # (a /48's worth of fresh keys)
    assert not w.hit("victim")                 # still out of budget
    assert len(w._hits) <= 10


def test_payload_cache_follows_a_change_at_once(env):
    j, tok = _make(env, description="one")
    assert env.anon.get(f"/s/{tok}/data").json()["description"] == "one"
    env.as_editor.patch(f"/api/shares/{j['id']}", json={"description": "two"})
    assert env.anon.get(f"/s/{tok}/data").json()["description"] == "two"


def test_body_lifetime_follows_the_item():
    assert shares_api.body_lifetime(60) == shares_api.BODY_MIN_S
    assert shares_api.body_lifetime(180) == 2 * 180 + shares_api.BODY_SLACK_S
    assert shares_api.body_lifetime(3600) == 2 * 3600 + shares_api.BODY_SLACK_S
    assert shares_api.body_lifetime(10 * 3600) == shares_api.BODY_MAX_S
    assert shares_api.STALL_S <= 15


# ── 5. Subsonic expires; the 30-day cap of app-made links ──────────────────

def test_subsonic_huge_or_bad_expires_is_error_10(env):
    _cached_pw(env)
    for bad in ("1" + "0" * 400, "12abc", str(10 ** 15 * 300), "9999999999999999"):
        r = _rest(env, "createShare", id="trkAAAA1111", expires=bad).json()["subsonic-response"]
        assert r["status"] == "failed" and r["error"]["code"] == 10, bad


def test_subsonic_delete_and_list_work_while_sharing_is_off(env):
    _cached_pw(env)
    r = _rest(env, "createShare", id="trkAAAA1111").json()["subsonic-response"]
    sid = r["shares"]["share"][0]["id"]
    env.on = False
    lst = _rest(env, "getShares").json()["subsonic-response"]["shares"]["share"]
    assert [x["id"] for x in lst] == [sid]
    assert _rest(env, "deleteShare", id="nope").json()["subsonic-response"]["error"]["code"] == 70
    assert _rest(env, "deleteShare", id=sid).json()["subsonic-response"]["status"] == "ok"
    assert shares_core.get_share_store().get(sid) is None


def test_a_token_auth_link_expiry_is_clamped(env):
    env.us.update(env.editor.id, subsonic_password=PW, subsonic_password_custom=False)
    salt = "abc123"
    tk = hashlib.md5((PW + salt).encode()).hexdigest()
    far = int((time.time() + 365 * 86400) * 1000)
    for expires in (str(far), "0", None):
        q = {"u": "editoruser", "t": tk, "s": salt, "v": "1.16.1", "c": "t", "f": "json",
             "id": "trkAAAA1111"}
        if expires is not None:
            q["expires"] = expires
        r = env.anon.get("/rest/createShare", params=q).json()["subsonic-response"]
        assert r["status"] == "ok", r
        sh = r["shares"]["share"][0]
        rec = shares_core.get_share_store().get(sh["id"])
        assert rec["made"]["via"] == "token" and rec["expires"]
        assert rec["expires"] <= time.time() + 30 * 86400 + 5
        assert sh["expires"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rec["expires"]))
    # the web UI keeps "never" and longer expiries
    j, _tok = _make(env, expires_in=0)
    assert j["expires"] is None and j["via"] == "session"


# ── 8. A running download stops when downloads are turned off ─────────────

def test_a_download_stops_when_downloads_are_turned_off(env, monkeypatch):
    from starlette.responses import StreamingResponse
    j, tok = _make(env, allow_download=True)
    monkeypatch.setattr(shares_api, "LIVE_CHECK_S", 0.0)
    sent = []

    async def gen():
        for i in range(5):
            if i == 2:
                shares_core.get_share_store().update(j["id"], allow_download=False)
            yield b"x" * 10

    body = shares_api._PublicBody(StreamingResponse(gen()), tok, download=True)

    async def run():
        async def receive():
            await asyncio.sleep(10)

        async def send(msg):
            sent.append(msg)
        await body({"type": "http", "method": "GET", "headers": []}, receive, send)
    asyncio.run(run())
    chunks = [m for m in sent if m["type"] == "http.response.body" and m.get("body")]
    assert 1 <= len(chunks) <= 2
    assert shares_api._still_live(tok) and not shares_api._still_live(tok, download=True)


# ── 9. One tune is never widened to the file ───────────────────────────────

def test_one_tune_of_a_file_with_unknown_tunes_stays_one_tune(env):
    row = dict(env.store.get_track("trkSIDS3333"))
    row.update(id="trkUNKN4444", subsongs=None, start_subsong=None, hvsc_lengths=None,
               path=row["path"].replace("tunes.sid", "other.sid"))
    env.store.upsert_track(row)
    j, tok = _make(env, items=[{"id": "trkUNKN4444", "subsong": 0}], allow_download=True)
    rec = shares_core.get_share_store().get(j["id"])
    assert rec["items"] == [{"id": "trkUNKN4444", "subsong": 0}]
    env.store.upsert_track({**env.store.get_track("trkUNKN4444"), "subsongs": 4})  # (a backfill)
    shares_api._payload_memo.clear()
    it = env.anon.get(f"/s/{tok}/data").json()["items"][0]
    assert it["tunes"] == [] and it["download"] is False and it["tune"] == 1
    assert env.anon.get(f"/s/{tok}/download/0").status_code == 404
    assert env.anon.get(f"/s/{tok}/stream/0?tune=1").status_code == 404
    # a playlist entry naming a tune of such a file keeps that tune too
    env.store.upsert_track({**env.store.get_track("trkUNKN4444"), "subsongs": None})
    env.store._playlists["plU"] = {"id": "plU", "name": "U", "owner_user_id": env.editor.id,
                                   "track_ids": [{"id": "trkUNKN4444", "subsong": 2}]}
    env.store.playlist_readable = lambda p, uid: True                  # noqa: E731
    j2, _t2 = _make(env, items=[], playlist_id="plU")
    assert shares_core.get_share_store().get(j2["id"])["items"] == [{"id": "trkUNKN4444", "subsong": 2}]


# ── 7. Visit counting never waits for the store ────────────────────────────

def test_a_visit_never_waits_for_the_store_lock(env):
    j, tok = _make(env)
    store = shares_core.get_share_store()
    held = threading.Event()
    release = threading.Event()

    def hold():
        with store._lock:
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold)
    t.start()
    held.wait(2)
    t0 = time.monotonic()
    store.note_visit(store.get(j["id"]))
    took = time.monotonic() - t0
    release.set()
    t.join()
    assert took < 0.2
    assert [s["visits"] for s in store.list_for(env.editor.id) if s["id"] == j["id"]] == [1]
    assert shares_core.VISIT_FLUSH_S >= 300


# ── 10. Watchdog and access log ────────────────────────────────────────────

def test_watchdog_and_access_log_keep_the_token_out():
    from soniqboom.core import deadlock_watchdog as wd
    from soniqboom.core.log_control import redact_query
    tok = "A" * 43
    assert wd.begin_request("GET", f"/s/{tok}/stream/0") is None
    assert wd.begin_request("GET", f"/s/{tok}/download/0") is None
    rid = wd.begin_request("GET", f"/s/{tok}/data")
    try:
        assert tok not in wd._inflight[rid].path and wd._inflight[rid].path.startswith("/s/AAAAAA")
    finally:
        wd.end_request(rid)
    assert redact_query(f"/s/{tok}/stream/0?tune=1") == "/s/AAAAAA…/stream/0?tune=1"


# ── 13. /s and a trailing slash ────────────────────────────────────────────

def test_s_and_trailing_slash(env):
    _j, tok = _make(env)
    r = env.anon.get(f"/s/{tok}/", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == f"/s/{tok}"
    r = env.anon.get(f"/s/{tok}/embed/", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == f"/s/{tok}/embed"
    for path in ("/s", "/s/"):
        r = env.anon.get(path)
        assert r.status_code == 404 and "<html" not in r.text.lower()


# ── 2. Share renders give way to the owner's plays ─────────────────────────

def test_share_renders_wait_behind_the_owner(monkeypatch):
    from soniqboom.api import stream
    monkeypatch.setattr(stream, "_bg_render_sem", stream._PriorityGate(1))
    monkeypatch.setattr(stream, "_share_gate", None)
    slots = stream._RenderSlots(2)
    order = []

    async def share_render(name):
        stream._SHARE_PLAYER.set(True)
        await slots.acquire()
        order.append(name)
        await asyncio.sleep(0.05)
        slots.release()

    async def owner():
        await slots.acquire()
        order.append("owner")
        slots.release()

    async def run():
        a = asyncio.create_task(share_render("visitor1"))
        await asyncio.sleep(0.01)
        b = asyncio.create_task(share_render("visitor2"))
        await asyncio.sleep(0.01)
        # one visitor holds a slot, the other waits for the background gate:
        # the owner's play takes the free slot at once
        t0 = time.monotonic()
        await owner()
        took = time.monotonic() - t0
        await asyncio.gather(a, b)
        return took
    took = asyncio.run(run())
    assert took < 0.02 and order.index("owner") < order.index("visitor2")
    assert slots.free() == 2 and stream._bg_render_sem._free == 1


def test_a_share_play_is_no_voices_source_and_spawns_no_meter(monkeypatch, tmp_path):
    from soniqboom.api import stream
    tok = stream._SHARE_PLAYER.set(True)
    try:
        stream._spawn_sid_vu("k-share", tmp_path / "x.wav", tmp_path / "x.sid", 0, 60)
        assert "k-share" not in stream._SID_VU_INFLIGHT
        stream._note_uade_vu_wanted("u-share", tmp_path / "x.mod", 0, None)
        assert "u-share" not in stream._UADE_VU_WANTED
    finally:
        stream._SHARE_PLAYER.reset(tok)


# ── Owner decision 1: links follow the password ────────────────────────────

def _links(env):
    a, tok_a = _make(env, env.as_editor)                  # this session
    other = env.session(env.editor)
    b, tok_b = _make(env, other)                          # another session
    _cached_pw(env)
    r = _rest(env, "createShare", id="trkAAAA1111").json()["subsonic-response"]
    c = r["shares"]["share"][0]
    tok_c = c["url"].rsplit("/", 1)[1]
    return tok_a, tok_b, tok_c


def test_own_change_keeps_this_sessions_links_and_ends_the_rest(env, tmp_data_dir):
    tok_a, tok_b, tok_c = _links(env)
    r = env.as_editor.post("/api/auth/change-password",
                           json={"current_password": PW, "new_password": "New-pass-word-77!"})
    assert r.status_code == 200, r.text
    assert env.anon.get(f"/s/{tok_a}/data").status_code == 200
    assert env.anon.get(f"/s/{tok_b}/data").status_code == 404
    assert env.anon.get(f"/s/{tok_c}/data").status_code == 404
    # the kept link follows the new password; the file agrees
    disk = json.loads((tmp_data_dir / shares_core.FILE_NAME).read_text())["shares"]
    assert [d["token"] for d in disk] == [tok_a]
    again = shares_core.ShareStore(tmp_data_dir).by_token(tok_a)
    assert shares_core.bound(again, env.us.get(env.editor.id))


def test_admin_reset_ends_every_link(env):
    tok_a, tok_b, tok_c = _links(env)
    r = env.as_admin.post(f"/api/users/{env.editor.id}/password",
                          json={"new_password": "Reset-pass-word-55!"})
    assert r.status_code == 200, r.text
    for tok in (tok_a, tok_b, tok_c):
        assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert shares_core.get_share_store().list_for(env.editor.id) == []


def test_a_password_change_elsewhere_ends_links_by_their_binding(env):
    """A change this process never saw being made (users.json changed under
    it): the link no longer matches the password it was made under."""
    j, tok = _make(env)
    from soniqboom.core.users import hash_password
    env.us.get(env.editor.id).password_hash = hash_password("Elsewhere-pass-1!")
    assert env.anon.get(f"/s/{tok}/data").status_code == 404


def test_setadm_ends_the_links_from_its_own_process(env, tmp_data_dir):
    j, tok = _make(env)
    keep, keep_tok = _make(env, env.as_admin)
    envv = {**os.environ, "SONIQBOOM_DATA_DIR": str(tmp_data_dir), "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys; from soniqboom.cli_setadm import main; "
         "sys.exit(main(['-user', 'editoruser', '-passwd', 'Setadm-pass-word-3!']))"],
        cwd=str(ROOT), env=envv, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    disk = json.loads((tmp_data_dir / shares_core.FILE_NAME).read_text())["shares"]
    assert [d["token"] for d in disk] == [keep_tok]            # gone from the file
    store = shares_core.get_share_store()
    store._checked_at = 0.0
    assert env.anon.get(f"/s/{tok}/data").status_code == 404   # and from this process
    assert env.anon.get(f"/s/{keep_tok}/data").status_code == 200
    # a later write here never brings it back (the merge keeps the removal)
    _make(env, env.as_admin)
    disk = json.loads((tmp_data_dir / shares_core.FILE_NAME).read_text())["shares"]
    assert tok not in [d["token"] for d in disk] and len(disk) == 2


# ── Owner decision 2: demotion revokes, disabling pauses ───────────────────

def test_demotion_revokes_and_promotion_brings_nothing_back(env):
    j, tok = _make(env)
    env.us.update(env.editor.id, role="readonly")
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    env.us.update(env.editor.id, role="edit")
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    assert shares_core.get_share_store().list_for(env.editor.id) == []


def test_disabling_pauses_and_the_lists_say_so(env):
    j, tok = _make(env)
    env.us.update(env.editor.id, enabled=False)
    assert env.anon.get(f"/s/{tok}/data").status_code == 404
    row = next(s for s in env.as_admin.get("/api/shares?all=1").json()["shares"] if s["id"] == j["id"])
    assert row["paused"] == "account disabled"
    env.us.update(env.editor.id, enabled=True)
    assert env.anon.get(f"/s/{tok}/data").status_code == 200
    again = env.session(env.us.get(env.editor.id))       # (disabling ended its sessions)
    mine = next(s for s in again.get("/api/shares").json()["shares"] if s["id"] == j["id"])
    assert mine["paused"] is None
