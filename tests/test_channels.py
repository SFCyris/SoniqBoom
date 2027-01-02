# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Channels (core/channels.py, core/channel_stream.py, api/channels.py):
round-the-clock MP3 / AAC streams of a playlist at a capability URL.

Against the real app with a hand-built library of WAV files.  The streams
are read from a real server (uvicorn on an ephemeral 127.0.0.1 port —
Starlette's TestClient buffers a whole body, and a channel's never ends) and
checked with ffprobe / ffmpeg: one continuous encode across track boundaries,
exact ICY framing with the title changing at the track change, one encoder
for two listeners, no process left after a stop / revoke / delete / shutdown.
Policy: service off → 404, the roles that may make channels, revoked or
rotated URLs 404 and cut, a password change, the owner's library access.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import shutil
import socket
import struct
import subprocess
import threading
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from soniqboom.core import channel_stream as cs
from soniqboom.core import channels as chc
from soniqboom.core import store as store_mod
from soniqboom.core import station_hub
from soniqboom.core.data import path_hash
from soniqboom.core.store import TrackStore

PW = "Channel-test-pass-1!"
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ff = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="needs ffmpeg + ffprobe")


def _wav(path: Path, seconds: float, freq: int, rate: int = 22050) -> Path:
    n = int(rate * seconds)
    frames = b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / rate)))
                      for i in range(n))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return path


class Env:
    pass


TRACKS = (("chanAAAA0001", "alpha", 440, "Alpha Song"),
          ("chanBBBB0002", "bravo", 660, "Bravo Song"),
          ("chanCCCC0003", "charlie", 880, "Charlie Song"))


@pytest.fixture()
def env(tmp_data_dir, monkeypatch, tmp_path):
    from soniqboom.core import users as core_users
    import soniqboom.main as main
    old = core_users._instance
    us = core_users.init_user_store(tmp_data_dir)
    e = Env()
    e.us = us
    e.admin = us.create(username="adminuser", password=PW, role="admin")
    e.editor = us.create(username="editoruser", password=PW, role="edit")
    e.reader = us.create(username="readeruser", password=PW, role="readonly")
    st = TrackStore()
    st._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", st)
    music = tmp_path / "music"
    music.mkdir()
    e.dir = str(music)
    e.seconds = 2.0
    for tid, stem, freq, title in TRACKS:
        p = _wav(music / f"{stem}.wav", e.seconds, freq)
        st.upsert_track({"id": tid, "path": str(p), "title": title, "artist": "Chan Artist",
                         "album": "Albm", "duration": e.seconds, "format": "WAV",
                         "added_at": 1, "dir_hash": path_hash(str(music)),
                         "scan_root_hash": path_hash(str(music))})
    st.upsert_scan_dir(str(music)) if hasattr(st, "upsert_scan_dir") else None
    e.store = st
    e.pl = st.create_playlist("plAAAA", "Road Trip", track_ids=[t[0] for t in TRACKS],
                              owner_user_id=e.editor.id)
    e.on = True
    monkeypatch.setattr(chc, "channels_enabled", lambda: e.on)
    # a fresh store and engine state for each test
    monkeypatch.setattr(chc, "_instance", None)
    monkeypatch.setattr(cs, "_registry", station_hub._HubRegistry())
    monkeypatch.setattr(cs, "_shuffles", {})
    monkeypatch.setattr(cs, "_empty_until", {})
    monkeypatch.setattr(station_hub, "_TEARDOWN_GRACE", 0.5)

    def session(user):
        tok, _exp = us.issue_session(user.id)
        c = TestClient(main.app, base_url="http://testserver")
        c.cookies.set("sb_session", tok)
        return c
    e.session = session
    e.as_admin = session(e.admin)
    e.as_editor = session(e.editor)
    e.as_reader = session(e.reader)
    e.anon = TestClient(main.app, base_url="http://testserver")
    yield e
    core_users._instance = old


def _make(e, client=None, **body):
    body.setdefault("playlist_id", e.pl["id"])
    r = (client or e.as_editor).post("/api/channels", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    tok = j["url"].split("/channels/", 1)[1].split("/", 1)[0]
    return j, tok


# ── a real server for the streams ───────────────────────────────────────────

class Server:
    def __init__(self):
        import uvicorn
        import soniqboom.main as main
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        self.server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=self.port,
                                                    log_level="warning", lifespan="off"))
        self.th = threading.Thread(target=self.server.run, daemon=True)
        self.th.start()
        for _ in range(250):
            if self.server.started:
                break
            time.sleep(0.02)
        assert self.server.started
        self.base = f"http://127.0.0.1:{self.port}"

    def call(self, coro_fn, timeout=10):
        """Run ``coro_fn()`` on the server's loop."""
        loop = self.loop()
        return asyncio.run_coroutine_threadsafe(coro_fn(), loop).result(timeout)

    def loop(self):
        return cs._loop

    def close(self):
        self.server.should_exit = True
        self.th.join(10)


@pytest.fixture()
def server(env):
    s = Server()
    yield s
    s.close()


def _read(url: str, seconds: float, headers=None, nbytes: "int | None" = None) -> tuple:
    """GET ``url`` for ``seconds`` (or until ``nbytes``, or until the server
    ends the stream); (status, headers, body)."""
    import httpx
    body = bytearray()
    t0 = time.monotonic()
    with httpx.Client(timeout=20) as cl:
        with cl.stream("GET", url, headers=headers or {}) as r:
            if r.status_code != 200:
                r.read()
                return r.status_code, r.headers, r.content
            try:
                for chunk in r.iter_raw(8192):
                    body += chunk
                    if time.monotonic() - t0 >= seconds or (nbytes and len(body) >= nbytes):
                        break
            except httpx.RemoteProtocolError:
                pass        # (the server ended the stream short of its Content-Length)
            return r.status_code, r.headers, bytes(body)


class _UvicornErrors(logging.Handler):
    """Counts uvicorn's "returned without completing response" lines (one
    per listener the server cut) while installed."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.lines: list = []

    def emit(self, record):
        if "without completing response" in record.getMessage():
            self.lines.append(record.getMessage())

    def __enter__(self):
        logging.getLogger("uvicorn.error").addHandler(self)
        return self

    def __exit__(self, *exc):
        logging.getLogger("uvicorn.error").removeHandler(self)


def _ffprobe(data: bytes, tmp: Path, sfx: str) -> dict:
    f = tmp / f"cap.{sfx}"
    f.write_bytes(data)
    out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json",
                          str(f)], capture_output=True, text=True, timeout=30)
    return json.loads(out.stdout)


def _whole_frames(data: bytes, codec: str) -> bytes:
    """``data`` up to its last whole frame (a capture is cut anywhere)."""
    return b"".join(f for f, _s in cs._Framer(codec).feed(data))


def _decode_errors(data: bytes, tmp: Path, sfx: str) -> str:
    data = _whole_frames(data, "aac" if sfx == "aac" else "mp3")
    f = tmp / f"dec.{sfx}"
    f.write_bytes(data)
    r = subprocess.run([FFMPEG, "-v", "error", "-i", str(f), "-f", "null", "-"],
                       capture_output=True, text=True, timeout=60)
    return r.stderr


def _ffmpeg_pids(pattern: str = "f32le -ar 44100") -> set:
    """The channel ffmpeg processes now: encoders (``-i pipe:0`` … ``pipe:1``)
    and decoders (``-f f32le … pipe:1``) both carry ``f32le -ar 44100``."""
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    return {int(x) for x in r.stdout.split()}


def _encoder_pids() -> set:
    return _ffmpeg_pids("f32le -ar 44100 -ac 2 -i pipe:0")


# ── policy ──────────────────────────────────────────────────────────────────

def test_channels_are_off_by_default_in_the_conf():
    from soniqboom.config import _CONF_DEFAULTS, SERVICE_LIVE, SERVICE_NAMES
    assert "channels" in SERVICE_NAMES and "channels" in SERVICE_LIVE
    assert _CONF_DEFAULTS["services"]["channels"] is False


def test_service_off_every_channel_route_404(env):
    j, tok = _make(env)
    for path in (f"/channels/{tok}/listen.m3u", f"/channels/{tok}/listen.pls"):
        assert env.anon.get(path).status_code == 200, path
    assert env.anon.head(f"/channels/{tok}/stream.mp3").status_code == 200
    env.on = False
    for path in (f"/channels/{tok}/listen.m3u", f"/channels/{tok}/listen.pls",
                 f"/channels/{tok}/stream.mp3"):
        assert env.anon.get(path).status_code == 404, path
    assert env.anon.head(f"/channels/{tok}/stream.mp3").status_code == 404
    # making needs the service; listing, revoking and deleting don't
    assert env.as_editor.post("/api/channels", json={"playlist_id": env.pl["id"]}).status_code == 404
    assert env.as_editor.get("/api/channels").status_code == 200
    assert env.as_editor.post(f"/api/channels/{j['id']}/revoke").status_code == 200


def test_roles_and_ownership(env):
    # a read-only account makes none; it sees an empty list
    r = env.as_reader.post("/api/channels", json={"playlist_id": env.pl["id"]})
    assert r.status_code == 403
    assert env.as_reader.get("/api/channels").json()["can_create"] is False
    # a playlist the account can't read is "not found"
    r = env.as_admin.post("/api/channels", json={"playlist_id": env.pl["id"]})
    assert r.status_code == 404
    r = env.as_editor.post("/api/channels", json={"playlist_id": "nope"})
    assert r.status_code == 404
    # bad format / bitrate
    assert env.as_editor.post("/api/channels", json={"playlist_id": env.pl["id"],
                                                     "codec": "ogg"}).status_code == 400
    assert env.as_editor.post("/api/channels", json={"playlist_id": env.pl["id"],
                                                     "bitrate": 999}).status_code in (400, 422)
    j, tok = _make(env, name="Road  Trip\nFM", codec="aac", bitrate=128)
    assert j["name"] == "Road Trip FM" and j["codec"] == "aac" and j["bitrate"] == 128
    assert j["url"].endswith(f"/channels/{tok}/stream.aac")
    assert len(tok) == 43
    # another account can't see or change it; an admin may revoke / delete it
    assert env.as_reader.post(f"/api/channels/{j['id']}/revoke").status_code == 404
    assert env.as_reader.delete(f"/api/channels/{j['id']}").status_code == 404
    assert env.as_admin.post(f"/api/channels/{j['id']}/new-url").status_code == 404
    assert env.as_admin.get("/api/channels?all=1").json()["channels"][0]["owner"] == "editoruser"
    assert env.as_editor.get("/api/channels?all=1").status_code == 403
    assert env.as_admin.post(f"/api/channels/{j['id']}/revoke").status_code == 200
    assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code == 404
    # the suffix must be the channel's
    j2, tok2 = _make(env)
    assert env.anon.head(f"/channels/{tok2}/stream.aac").status_code == 404
    assert env.anon.head(f"/channels/{tok2}/stream.mp3").status_code == 200
    # limit per account
    for _ in range(chc.MAX_PER_USER - 2):
        _make(env)
    assert env.as_editor.post("/api/channels", json={"playlist_id": env.pl["id"]}).status_code == 409


def test_m3u_pls_and_head(env):
    j, tok = _make(env, name="Morning")
    r = env.anon.get(f"/channels/{tok}/listen.m3u")
    assert r.headers["content-type"].startswith("audio/x-mpegurl")
    assert r.text.splitlines() == ["#EXTM3U", "#EXTINF:-1,Morning", j["url"]]
    r = env.anon.get(f"/channels/{tok}/listen.pls")
    assert r.headers["content-type"].startswith("audio/x-scpls")
    assert f"File1={j['url']}" in r.text and "Title1=Morning" in r.text
    h = env.anon.head(f"/channels/{tok}/stream.mp3", headers={"Icy-MetaData": "1"})
    assert h.status_code == 200
    assert h.headers["content-type"] == "audio/mpeg"
    assert h.headers["icy-name"] == "Morning" and h.headers["icy-br"] == "192"
    assert h.headers["icy-metaint"] == "16000"
    assert "content-length" not in h.headers
    # HEAD starts nothing
    assert cs.status(j["id"])["running"] is False and not cs._registry._hubs


def test_revoke_and_rotate_and_password_change(env):
    j, tok = _make(env)
    r = env.as_editor.post(f"/api/channels/{j['id']}/new-url")
    assert r.status_code == 200
    tok2 = r.json()["url"].split("/channels/", 1)[1].split("/", 1)[0]
    assert tok2 != tok
    assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code == 404
    assert env.anon.get(f"/channels/{tok2}/listen.m3u").status_code == 200
    # an admin's reset of the owner's password ends the URL
    env.us.set_password(env.editor.id, "Another-pass-2!")
    assert env.anon.get(f"/channels/{tok2}/listen.m3u").status_code == 404
    rec = chc.get_channel_store().get(j["id"])
    assert rec["token"] is None
    # demotion revokes; deletion deletes
    c = env.session(env.us.get(env.editor.id))
    j3 = c.post("/api/channels", json={"playlist_id": env.pl["id"]}).json()
    tok3 = j3["url"].split("/channels/", 1)[1].split("/", 1)[0]
    assert env.anon.get(f"/channels/{tok3}/listen.m3u").status_code == 200
    env.us.update(env.editor.id, role="readonly")
    assert env.anon.get(f"/channels/{tok3}/listen.m3u").status_code == 404
    assert chc.get_channel_store().get(j3["id"])["token"] is None
    env.us.update(env.editor.id, role="edit")
    assert env.anon.get(f"/channels/{tok3}/listen.m3u").status_code == 404   # (nothing back)
    env.us.delete(env.editor.id)
    assert chc.get_channel_store().list_for(env.editor.id) == []


def test_own_password_change_keeps_the_sessions_urls(env):
    j, tok = _make(env)
    r = env.as_editor.post("/api/auth/change-password",
                           json={"current_password": PW, "new_password": "Another-pass-3!"})
    if r.status_code == 404:
        pytest.skip("no change-password route by that name")
    assert r.status_code == 200, r.text
    assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code == 200


def test_a_disabled_owner_pauses(env):
    j, tok = _make(env)
    env.us.update(env.editor.id, enabled=False)
    assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code == 404
    env.us.update(env.editor.id, enabled=True)
    assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code == 200


# ── the stream ──────────────────────────────────────────────────────────────

@needs_ff
def test_stream_is_one_continuous_encode_across_tracks(env, server, tmp_path):
    j, tok = _make(env)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    st, hdrs, data = _read(url, 9.0)
    assert st == 200
    assert hdrs["content-type"] == "audio/mpeg"
    assert hdrs["icy-name"] == "Road Trip" and hdrs["icy-br"] == "192"
    assert "icy-metaint" not in hdrs
    # (an HTTP/1.1 client gets the plain body too, not chunked framing)
    assert hdrs["content-length"] == "2000000000" and hdrs["connection"] == "close"
    assert "transfer-encoding" not in hdrs
    assert data[:2] == b"\xff\xfb"                      # an MPEG-1 Layer III frame first
    info = _ffprobe(data, tmp_path, "mp3")
    s = info["streams"]
    assert len(s) == 1 and s[0]["codec_name"] == "mp3"
    assert s[0]["sample_rate"] == "44100" and s[0]["channels"] == 2
    assert s[0]["bit_rate"] == "192000"
    assert _decode_errors(data, tmp_path, "mp3") == ""
    # every frame has the same header parameters (CBR, 44.1 kHz, stereo)
    fr = cs._Framer("mp3").feed(data)
    heads = {(f[:3][1], f[:3][2] & 0xFC) for f, smp in fr if smp}
    assert len(heads) == 1, heads
    # the duration of what came is about the bytes' worth at 192 kbps, and
    # more than one track (2 s each) passed
    dur = float(info["format"]["duration"])
    assert abs(dur - len(data) * 8 / 192000) < 0.2
    assert dur > 2 * env.seconds + 0.5


@needs_ff
def test_icy_metadata_framing_and_titles(env, server, tmp_path):
    j, tok = _make(env)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    st, hdrs, raw = _read(url, 10.0, headers={"Icy-MetaData": "1"})
    assert st == 200 and hdrs["icy-metaint"] == "16000"
    audio, titles, pos = bytearray(), [], 0
    while pos + 16000 < len(raw):
        audio += raw[pos:pos + 16000]
        pos += 16000
        n = raw[pos] * 16
        block = raw[pos + 1:pos + 1 + n]
        pos += 1 + n
        if n:
            assert block.startswith(b"StreamTitle='") and block.rstrip(b"\x00").endswith(b"';")
            titles.append((len(audio), block.rstrip(b"\x00")[13:-2].decode()))
    # the audio between the blocks is a clean MP3 stream
    assert _decode_errors(bytes(audio), tmp_path, "mp3") == ""
    names = {f"Chan Artist - {t[3]}" for t in TRACKS}
    assert titles and titles[0][0] == 16000 and titles[0][1] in names
    assert len(titles) >= 2 and all(t in names for _p, t in titles)
    assert len({t for _p, t in titles}) >= 2
    # a title changes where its track starts: at most one block after the
    # byte the server placed it at
    run = cs._registry._hubs[j["id"]].channel_run
    placed = [(off, t) for off, t in run.titles]
    assert placed and all(t in names for _o, t in placed)
    # this listener started the channel, so its audio byte 0 is the stream's
    # byte 0: each title it was told came in the first block after the byte
    # its track starts at (a whole track is 2 s ≈ 48 000 bytes at 192 kbps)
    for at, t in titles:
        assert any(at - 16000 < off <= at and pt == t for off, pt in placed), (at, t, placed)
    starts = [off for off, _t in placed]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps and all(abs(g - 48000) < 1500 for g in gaps), gaps


@needs_ff
def test_two_listeners_one_encoder_and_it_stops_after_the_grace(env, server):
    j, tok = _make(env)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    before = _ffmpeg_pids()
    enc_before = _encoder_pids()
    res = {}

    def listen(name):
        res[name] = _read(url, 4.0)
    errs = _UvicornErrors().__enter__()
    ths = [threading.Thread(target=listen, args=(n,)) for n in ("a", "b")]
    for t in ths:
        t.start()
    time.sleep(2.0)
    encoders = _encoder_pids() - enc_before
    hub = cs._registry._hubs.get(j["id"])
    assert hub is not None and hub.subscriber_count == 2
    assert len(encoders) == 1, encoders               # one encoder for both
    st = env.as_editor.get("/api/channels").json()["channels"][0]
    assert st["running"] is True and st["listeners"] == 2
    assert st["now_playing"].startswith("Chan Artist - ")
    for t in ths:
        t.join(15)
    assert res["a"][0] == 200 and res["b"][0] == 200 and len(res["a"][2]) > 20000
    # the last listener left: after the grace, no hub and no process
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (cs._registry._hubs or (_ffmpeg_pids() - before)):
        time.sleep(0.1)
    assert not cs._registry._hubs
    assert not (_ffmpeg_pids() - before)
    errs.__exit__()
    assert errs.lines == []                 # (listeners that leave log nothing)


@needs_ff
@pytest.mark.parametrize("how", ["revoke", "new-url", "delete", "shutdown", "service-off"])
def test_a_stop_cuts_listeners_and_leaves_no_process(env, server, how):
    j, tok = _make(env)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    before = _ffmpeg_pids()
    got = {}
    th = threading.Thread(target=lambda: got.setdefault("r", _read(url, 30.0)))
    t0 = time.monotonic()
    th.start()
    for _ in range(100):
        if cs._registry._hubs.get(j["id"]) is not None and cs._registry._hubs[j["id"]].subscriber_count:
            break
        time.sleep(0.05)
    time.sleep(1.0)
    assert _ffmpeg_pids() - before
    errs = _UvicornErrors().__enter__()
    t_stop = time.monotonic()
    if how == "revoke":
        assert env.as_editor.post(f"/api/channels/{j['id']}/revoke").status_code == 200
    elif how == "new-url":
        assert env.as_editor.post(f"/api/channels/{j['id']}/new-url").status_code == 200
    elif how == "delete":
        assert env.as_editor.delete(f"/api/channels/{j['id']}").status_code == 200
    elif how == "shutdown":
        server.call(cs.shutdown)
    else:
        env.on = False
    th.join(20)
    cut_s = time.monotonic() - t_stop
    assert not th.is_alive()
    assert time.monotonic() - t0 < 20                  # cut, not read to the end
    assert cut_s < 12, cut_s                            # within seconds of the stop
    assert got["r"][0] == 200
    # (an HTTP/1.1 listener on the plain body, cut by the server: uvicorn
    # logs that one response as not completed — one line, no more)
    assert got["r"][1]["content-length"] == "2000000000"
    assert got["r"][1].get("transfer-encoding") is None
    time.sleep(0.3)
    errs.__exit__()
    assert len(errs.lines) == 1, errs.lines
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (_ffmpeg_pids() - before):
        time.sleep(0.1)
    assert not (_ffmpeg_pids() - before)
    if how != "service-off":
        assert env.anon.get(f"/channels/{tok}/listen.m3u").status_code in (200, 404)


def test_stop_is_admins_only(env):
    """``POST /api/channels/{id}/stop``: an administrator's — the channel's
    owner (an edit account) and a read-only account get 403, a signed-out
    caller 401; an unknown channel 404."""
    j, _tok = _make(env)
    assert env.as_editor.post(f"/api/channels/{j['id']}/stop").status_code == 403
    assert env.as_reader.post(f"/api/channels/{j['id']}/stop").status_code == 403
    assert env.anon.post(f"/api/channels/{j['id']}/stop").status_code == 401
    assert env.as_admin.post("/api/channels/nochannel/stop").status_code == 404
    r = env.as_admin.post(f"/api/channels/{j['id']}/stop")
    assert r.status_code == 200 and r.json()["stopped"] is False   # (nothing played)
    assert r.json()["owner"] == "editoruser" and r.json()["running"] is False


@needs_ff
def test_an_admins_stop_cuts_listeners_and_keeps_the_channel(env, server):
    """Stop: the running hub ends, both listeners are cut within seconds,
    every channel process ends, and the channel and its URL stay — the
    admin's list showed it streaming (2 listeners, since when) before and
    resting after, and a new tune-in on the same URL plays again."""
    j, tok = _make(env)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    before = _ffmpeg_pids()
    got = {}
    ths = [threading.Thread(target=lambda n=n: got.setdefault(n, _read(url, 30.0)))
           for n in ("a", "b")]
    t0 = time.time()
    for t in ths:
        t.start()
    for _ in range(200):
        h = cs._registry._hubs.get(j["id"])
        if h is not None and h.subscriber_count == 2:
            break
        time.sleep(0.05)
    time.sleep(0.5)
    assert _ffmpeg_pids() - before
    row = [c for c in env.as_admin.get("/api/channels?all=1").json()["channels"]
           if c["id"] == j["id"]][0]
    assert row["running"] is True and row["listeners"] == 2 and row["owner"] == "editoruser"
    assert t0 - 2 <= row["since"] <= time.time() + 1
    t_stop = time.monotonic()
    r = _admin_stop(env, server, j["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["stopped"] is True and out["running"] is False and out["listeners"] == 0
    assert out["url"].split("/channels/")[1] == j["url"].split("/channels/")[1]   # the URL stays
    for t in ths:
        t.join(15)
    assert not any(t.is_alive() for t in ths)
    assert time.monotonic() - t_stop < 10               # cut, not read to the end
    assert got["a"][0] == 200 and got["b"][0] == 200
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (_ffmpeg_pids() - before):
        time.sleep(0.1)
    assert not (_ffmpeg_pids() - before)                # encoder + decoders gone
    assert j["id"] not in cs._registry._hubs
    assert not [k for k in chc_listeners() if k[0] == j["id"]]
    row = [c for c in env.as_editor.get("/api/channels").json()["channels"]
           if c["id"] == j["id"]][0]
    assert row["url"] == j["url"] and row["running"] is False and row["since"] is None
    st, _h, b = _read(url, 2.0)                         # tunes in again: plays
    assert st == 200 and len(b) > 10000
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (_ffmpeg_pids() - before):
        time.sleep(0.1)
    assert not (_ffmpeg_pids() - before)


def _admin_stop(env, server, cid: str):
    """The Stop through the real server (its own event loop — where the
    hubs and a start under way live), as the admin."""
    import httpx
    tok = env.as_admin.cookies.get("sb_session")
    return httpx.post(f"{server.base}/api/channels/{cid}/stop", cookies={"sb_session": tok},
                      timeout=40)


def chc_listeners() -> dict:
    from soniqboom.api import channels as api_ch
    return api_ch._listeners


@needs_ff
def test_a_stop_while_a_listener_tunes_in_leaves_nothing_running(env, server, monkeypatch):
    """A Stop that lands while a listener's start is under way (the hub not
    registered yet — a plain stop would find nothing): the Stop waits for
    that start and ends it, the listener is cut or refused, and no hub or
    process is left; one tuning in afterwards plays."""
    j, tok = _make(env)
    real = cs.pool_of

    async def slow_pool(rec, owner):
        await asyncio.sleep(1.5)
        return await real(rec, owner)
    monkeypatch.setattr(cs, "pool_of", slow_pool)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    before = _ffmpeg_pids()
    got = {}
    th = threading.Thread(target=lambda: got.setdefault("r", _read(url, 30.0)))
    t0 = time.monotonic()
    th.start()
    for _ in range(100):
        if j["id"] in cs._registry._creating:
            break
        time.sleep(0.02)
    assert j["id"] in cs._registry._creating and j["id"] not in cs._registry._hubs
    r = _admin_stop(env, server, j["id"])
    assert r.status_code == 200 and r.json()["stopped"] is True
    th.join(20)
    assert not th.is_alive() and time.monotonic() - t0 < 15
    assert got["r"][0] in (200, 503)
    if got["r"][0] == 503:
        assert got["r"][1].get("retry-after")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (cs._registry._hubs or (_ffmpeg_pids() - before)):
        time.sleep(0.1)
    assert not cs._registry._hubs and not (_ffmpeg_pids() - before)
    assert not [k for k in chc_listeners() if k[0] == j["id"]]
    monkeypatch.setattr(cs, "pool_of", real)
    st, _h, b = _read(url, 2.0)
    assert st == 200 and len(b) > 10000


@needs_ff
def test_listener_and_running_limits(env, server, monkeypatch):
    j, tok = _make(env)
    j2, tok2 = _make(env)
    monkeypatch.setattr(chc, "MAX_RUNNING", 1)
    monkeypatch.setattr(chc, "MAX_LISTENERS_PER_CLIENT", 1)
    url = f"{server.base}/channels/{tok}/stream.mp3"
    th = threading.Thread(target=lambda: _read(url, 5.0))
    th.start()
    for _ in range(100):
        h = cs._registry._hubs.get(j["id"])
        if h is not None and h.subscriber_count:
            break
        time.sleep(0.05)
    st, _h, _b = _read(url, 1.0)
    assert st == 429                                    # second from this address
    st, h2, _b = _read(f"{server.base}/channels/{tok2}/stream.mp3", 1.0)
    assert st == 503 and h2.get("retry-after")          # another channel: busy
    th.join(15)


@needs_ff
def test_running_channels_per_account(env, server):
    """An account plays at most ``MAX_RUNNING_PER_USER`` (2) channels at once —
    an admin's too: a third is refused (503, the account's limit) while two
    run, another account still starts one, and a channel that stopped gives
    its place back."""
    assert chc.MAX_RUNNING_PER_USER == 2 and chc.MAX_RUNNING == 4
    pl = env.store.create_playlist("plADMN", "Admin Mix", track_ids=[t[0] for t in TRACKS],
                                   owner_user_id=env.admin.id)
    (a1, t1), (a2, t2), (a3, t3) = (_make(env, client=env.as_admin, playlist_id=pl["id"])
                                    for _ in range(3))
    e1, te = _make(env)                                 # another account's
    url = f"{server.base}/channels/{{}}/stream.mp3".format
    got = {}
    th1 = threading.Thread(target=lambda: got.setdefault(1, _read(url(t1), 4.0)))
    th2 = threading.Thread(target=lambda: got.setdefault(2, _read(url(t2), 14.0)))
    th1.start()
    th2.start()
    for _ in range(200):
        hs = [cs._registry._hubs.get(c["id"]) for c in (a1, a2)]
        if all(h is not None and h.subscriber_count for h in hs):
            break
        time.sleep(0.05)
    assert all(h is not None and h.subscriber_count for h in hs)
    st, h, b = _read(url(t3), 1.0)
    assert st == 503 and h.get("retry-after") == "60"
    assert "account" in json.loads(b)["detail"] and "(2)" in json.loads(b)["detail"]
    assert a3["id"] not in cs._registry._hubs
    st, _h, b = _read(url(te), 1.0)
    assert st == 200 and len(b) > 1000                  # another account: plays
    th1.join(15)
    assert got[1][0] == 200
    deadline = time.monotonic() + 8                     # channel 1 rests after the grace
    while time.monotonic() < deadline and a1["id"] in cs._registry._hubs:
        time.sleep(0.05)
    assert a1["id"] not in cs._registry._hubs and a2["id"] in cs._registry._hubs
    st, _h, b = _read(url(t3), 1.0)
    assert st == 200 and len(b) > 1000                  # its place is free again
    th2.join(20)
    assert got[2][0] == 200


@needs_ff
def test_aac_channel(env, server, tmp_path):
    j, tok = _make(env, codec="aac")
    st, hdrs, data = _read(f"{server.base}/channels/{tok}/stream.aac", 6.0)
    assert st == 200 and hdrs["content-type"] == "audio/aac" and hdrs["icy-br"] == "160"
    s = _ffprobe(data, tmp_path, "aac")["streams"]
    assert s[0]["codec_name"] == "aac" and s[0]["sample_rate"] == "44100" and s[0]["channels"] == 2
    assert _decode_errors(data, tmp_path, "aac") == ""


@needs_ff
def test_empty_playlist_is_a_clean_503(env, server):
    pl = env.store.create_playlist("plEMPTY", "Empty", track_ids=[], owner_user_id=env.editor.id)
    j, tok = _make(env, playlist_id=pl["id"])
    st, h, _b = _read(f"{server.base}/channels/{tok}/stream.mp3", 1.0)
    assert st == 503
    assert not cs._registry._hubs


# ── track choice ────────────────────────────────────────────────────────────

async def test_shuffle_has_no_repeat_until_the_pool_is_used_up(env):
    rec = {"id": "x" * 16, "playlist": env.pl["id"], "token": "t"}
    owner = env.us.get(env.editor.id)
    sh = cs._Shuffle()
    seq = []
    for _ in range(30):
        e = await sh.next(rec, owner)
        seq.append(e[0])
    for i in range(0, 30, 3):
        assert sorted(seq[i:i + 3]) == sorted(t[0] for t in TRACKS), seq
    assert all(seq[i] != seq[i + 1] for i in range(len(seq) - 1)), seq


async def test_no_repeat_across_re_evaluations(monkeypatch):
    """A re-evaluation (every REEVAL_S, or a library change) in the middle of
    a round keeps what this round played: nothing repeats before the whole
    pool played, and a new round never starts with the track just played."""
    pool = [(f"t{i:02d}", None) for i in range(20)]

    async def fake_pool(rec, owner):
        return list(pool)
    monkeypatch.setattr(cs, "pool_of", fake_pool)
    monkeypatch.setattr(cs, "playable", lambda tid: True)
    sh = cs._Shuffle()
    rec = {"playlist": "p"}
    seq = []
    for i in range(60):
        seq.append((await sh.next(rec, None))[0])
        if i % 5 == 4:
            sh.at = 1e-9                            # a re-evaluation is due
    for r in range(3):
        assert len(set(seq[r * 20:(r + 1) * 20])) == 20, seq
    assert all(seq[i] != seq[i + 1] for i in range(len(seq) - 1)), seq


async def test_the_pool_follows_the_playlist(env, monkeypatch):
    rec = {"id": "y" * 16, "playlist": env.pl["id"], "token": "t"}
    owner = env.us.get(env.editor.id)
    env.store.update_playlist(env.pl["id"], {"track_ids": [TRACKS[0][0], TRACKS[1][0]]})
    sh = cs._Shuffle()
    assert {(await sh.next(rec, owner))[0] for _ in range(6)} == {TRACKS[0][0], TRACKS[1][0]}
    # one track leaves the playlist, another joins: at the re-evaluation the
    # channel follows (the library changed: after MIN_REEVAL_S)
    env.store.update_playlist(env.pl["id"], {"track_ids": [TRACKS[1][0], TRACKS[2][0]]})
    assert {(await sh.next(rec, owner))[0] for _ in range(4)} <= {TRACKS[0][0], TRACKS[1][0]}
    monkeypatch.setattr(cs, "MIN_REEVAL_S", 0.0)
    env.store._mutation_seq += 1
    seen = [(await sh.next(rec, owner))[0] for _ in range(12)]
    assert set(seen) == {TRACKS[1][0], TRACKS[2][0]}, seen


async def test_smart_playlist_pool_is_the_saved_search(env):
    pl = env.store.create_playlist("plSMART", "Smart", owner_user_id=env.editor.id,
                                   query="title:Bravo")
    owner = env.us.get(env.editor.id)
    pool = await cs.pool_of({"playlist": pl["id"]}, owner)
    assert pool == [(TRACKS[1][0], None)]


# ── retro tunes: the reference render ───────────────────────────────────────

REPO = Path(__file__).resolve().parent.parent
MOD = REPO / "internal/testdata/tracker/actionplatform.mod"
SID = REPO / "internal/testdata/sid/SX-64_Demo.sid"


def _env_of(data: bytes, tmp: Path, name: str, seconds: float = 30.0, hop: int = 400) -> list:
    """The RMS envelope (50 ms windows every ``hop`` samples, mono 8 kHz) of
    an audio file's start."""
    f = tmp / name
    f.write_bytes(data)
    pcm = subprocess.run([FFMPEG, "-v", "error", "-i", str(f), "-t", str(seconds), "-ac", "1",
                          "-ar", "8000", "-f", "s16le", "-"], capture_output=True,
                         timeout=60).stdout
    n = len(pcm) // 2
    smp = struct.unpack(f"<{n}h", pcm[:n * 2])
    sq = [0]
    for x in smp:
        sq.append(sq[-1] + x * x)
    return [math.sqrt((sq[i + 400] - sq[i]) / 400) for i in range(0, n - 400, hop)]


def _corr(a: list, b: list) -> float:
    n = min(len(a), len(b))
    a, b = a[:n], b[:n]
    ma, mb = sum(a) / n, sum(b) / n
    va = math.sqrt(sum((x - ma) ** 2 for x in a))
    vb = math.sqrt(sum((x - mb) ** 2 for x in b))
    if not va or not vb:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb)


def _best_corr(chan: list, ref: list, n: int = 100, step: int = 8) -> float:
    """The best correlation of ``ref``'s first ``n`` windows anywhere in
    ``chan`` (an envelope ``step`` times finer: the channel's audio starts
    after a moment of silence while the tune renders, at any sample)."""
    best = 0.0
    for lag in range(0, max(1, len(chan) - n * step)):
        best = max(best, _corr(chan[lag::step][:n], ref[:n]))
    return best


def _retro_track(env, tmp_path, src: Path, tid: str, fmt: str, **kw) -> str:
    p = tmp_path / src.name
    p.write_bytes(src.read_bytes())
    env.store.upsert_track({"id": tid, "path": str(p), "title": src.stem, "artist": "Retro",
                            "duration": kw.pop("duration", 60.0), "format": fmt, "added_at": 1,
                            "dir_hash": path_hash(str(tmp_path)),
                            "scan_root_hash": path_hash(str(tmp_path)), **kw})
    return str(p)


def _decoded_sources(monkeypatch) -> list:
    seen = []
    orig = cs._decoder_args

    def spy(src, gain, width):
        seen.append(src)
        return orig(src, gain, width)
    monkeypatch.setattr(cs, "_decoder_args", spy)
    return seen


async def _web_render(tid: str) -> bytes:
    """What the web player gets for ``tid`` (its default tune) — the
    reference render, read whole (it is cached as it finishes)."""
    from starlette.requests import Request
    from soniqboom.api import stream as st
    req = Request({"type": "http", "method": "GET", "path": f"/api/stream/{tid}",
                   "headers": [(b"user-agent", b"test")], "query_string": b"",
                   "client": ("127.0.0.1", 1)})
    tok = st._set_cast_internal_bypass(True)
    try:
        resp = await st.stream_track(track_id=tid, request=req, seek=0.0, subsong=None,
                                     file_path=None, target_format=None, max_bitrate_kbps=0,
                                     target_sample_rate=0, force_transcode=False,
                                     sb_session=None, u="web", p=None, s=None, t=None)
    finally:
        st._reset_cast_internal_bypass(tok)
    out = bytearray()

    async def send(m):
        if m["type"] == "http.response.body":
            out.extend(m.get("body") or b"")

    async def receive():
        await asyncio.Event().wait()
    await resp({"type": "http", "method": "GET", "headers": [],
                "asgi": {"version": "3.0", "spec_version": "2.4"}}, receive, send)
    return bytes(out)


@needs_ff
@pytest.mark.skipif(not shutil.which("openmpt123") or not MOD.exists(),
                    reason="openmpt123 or the module fixture is missing")
def test_a_module_channel_plays_the_reference_render_cold(env, server, tmp_path, monkeypatch):
    """Cold: nothing rendered yet — the channel plays the render as it
    renders (piped), and the cache then holds the web player's render."""
    from soniqboom.core import cast_render, conversion_cache
    tid = "chanMOD00001"
    _retro_track(env, tmp_path, MOD, tid, "MOD")
    pl = env.store.create_playlist("plMOD", "Mods", track_ids=[tid], owner_user_id=env.editor.id)
    srcs = _decoded_sources(monkeypatch)
    j, tok = _make(env, playlist_id=pl["id"])
    st, _h, data = _read(f"{server.base}/channels/{tok}/stream.mp3", 14.0)
    assert st == 200 and srcs and srcs[0] == "pipe:0"
    key = cast_render.rendered_cache_key(tid, ".mod", 0)
    cached = server.call(lambda: conversion_cache.get_cached(key), timeout=60)
    assert cached is not None                          # the web player's render, cached
    chan = _env_of(_whole_frames(data, "mp3"), tmp_path, "chan.mp3", hop=50)
    ref = _env_of(Path(cached).read_bytes(), tmp_path, "ref.wav")
    assert _best_corr(chan, ref) > 0.95
    assert max(chan) > 300                             # not silence
    # (inversion: the same envelope run backwards — same levels, other
    # shape — is not found: the measure tells audio apart)
    assert _best_corr(chan, ref[:100][::-1]) < 0.9


@needs_ff
@pytest.mark.skipif(not shutil.which("sidplayfp") or not SID.exists(),
                    reason="sidplayfp or the SID fixture is missing")
def test_a_sid_channel_plays_the_cached_reference_render_warm(env, server, tmp_path, monkeypatch):
    """Warm: the web player rendered the tune first — the channel decodes that
    very cache file, and sounds like it."""
    tid = "chanSID00001"
    _retro_track(env, tmp_path, SID, tid, "SID", subsongs=1, start_subsong=1)
    pl = env.store.create_playlist("plSID", "Sids", track_ids=[tid], owner_user_id=env.editor.id)
    j, tok = _make(env, playlist_id=pl["id"])
    # the web play first (on the server's loop: start the loop by a HEAD-less
    # warm-up listener is not needed — run it in a loop of its own)
    ref_bytes = asyncio.run(_web_render(tid))
    assert ref_bytes[:4] == b"RIFF" and len(ref_bytes) > 1_000_000
    srcs = _decoded_sources(monkeypatch)
    from soniqboom.core import forksafe
    spawned = []
    orig_spawn = forksafe.spawn

    async def spy(program, *args, **kw):
        spawned.append(Path(str(program)).name)
        return await orig_spawn(program, *args, **kw)
    monkeypatch.setattr(forksafe, "spawn", spy)
    st, _h, data = _read(f"{server.base}/channels/{tok}/stream.mp3", 12.0)
    assert st == 200 and srcs
    # the web player's render was played: no SID render ran for the channel
    assert "ffmpeg" in spawned and not any("sidplay" in s for s in spawned), spawned
    chan = _env_of(_whole_frames(data, "mp3"), tmp_path, "chan.mp3", hop=50)
    ref = _env_of(ref_bytes, tmp_path, "ref.wav")
    assert _best_corr(chan, ref) > 0.95
    assert max(chan) > 300


# ── access (core/access.py): what the owner sees, also mid-run ──────────────

@needs_ff
def test_an_access_change_mid_run_takes_effect(env, server, tmp_path):
    from soniqboom.core.access import path_hash as ph
    other = tmp_path / "other"
    other.mkdir()
    p = _wav(other / "delta.wav", env.seconds, 1200)
    env.store.upsert_track({"id": "chanDDDD0004", "path": str(p), "title": "Delta Secret",
                            "artist": "Chan Artist", "duration": env.seconds, "format": "WAV",
                            "added_at": 1, "dir_hash": path_hash(str(other)),
                            "scan_root_hash": path_hash(str(other))})
    for d in (env.dir, str(other)):
        env.store.upsert_scan_dir(d)
    env.store.update_playlist(env.pl["id"], {"track_ids": [t[0] for t in TRACKS] + ["chanDDDD0004"]})
    j, tok = _make(env)
    got = {}
    th = threading.Thread(target=lambda: got.setdefault("r", _read(
        f"{server.base}/channels/{tok}/stream.mp3", 22.0)))
    th.start()
    for _ in range(200):
        h = cs._registry._hubs.get(j["id"])
        if h is not None and len(h.channel_run.titles) >= 4:
            break
        time.sleep(0.05)
    run = cs._registry._hubs[j["id"]].channel_run
    before = [t for _o, t in run.titles]
    assert "Chan Artist - Delta Secret" in before      # (4 tracks: it came up in the first 4)
    env.us.set_library_access(env.editor.id, {"roots": [ph(env.dir)]})
    n = len(run.titles)
    th.join(30)
    after = [t for _o, t in list(run.titles)[n + 1:]]   # (the one playing on may finish)
    assert len(after) >= 4, after
    assert "Chan Artist - Delta Secret" not in after, after


@needs_ff
def test_http10_clients_get_a_plain_body(env, server):
    """An HTTP/1.0 request (as old internet-radio clients send) gets the audio
    as a plain, close-delimited body — no chunked framing in the bytes."""
    j, tok = _make(env)
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as s:
        s.sendall(f"GET /channels/{tok}/stream.mp3 HTTP/1.0\r\nHost: x\r\n"
                  "Icy-MetaData: 1\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf or len(buf) < 40000:
            got = s.recv(65536)
            if not got:
                break
            buf += got
        # revoking the URL cuts this listener too: the connection closes
        env.as_editor.post(f"/api/channels/{j['id']}/revoke")
        s.settimeout(15)
        t0 = time.monotonic()
        while s.recv(65536):
            pass
        cut_s = time.monotonic() - t0
    assert cut_s < 12
    head, body = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").lower().split("\r\n")
    assert lines[0].split()[1] == "200"
    assert "transfer-encoding: chunked" not in lines and "icy-metaint: 16000" in lines
    assert "content-length: 2000000000" in lines and "connection: close" in lines
    assert body[:2] == b"\xff\xfb"                      # audio from the first body byte
    assert body[16001:16001 + 13] == b"StreamTitle='"   # the first metadata block


def test_subsonic_lists_the_accounts_live_channels(env):
    j, tok = _make(env, name="Night Drive")
    key = env.us.create_api_key(env.editor.id, "t")[0]
    q = {"apiKey": key, "f": "json", "v": "1.16.1", "c": "test"}
    rows = env.anon.get("/rest/getInternetRadioStations", params=q).json()[
        "subsonic-response"]["internetRadioStations"].get("internetRadioStation", [])
    mine = [r for r in rows if r["id"] == f"channel-{j['id']}"]
    assert mine and mine[0]["name"] == "Night Drive" and mine[0]["streamUrl"] == j["url"]
    # another account doesn't get it; a revoked channel isn't listed
    key2 = env.us.create_api_key(env.admin.id, "t")[0]
    rows2 = env.anon.get("/rest/getInternetRadioStations", params={**q, "apiKey": key2}).json()[
        "subsonic-response"]["internetRadioStations"].get("internetRadioStation", [])
    assert not [r for r in rows2 if r["id"].startswith("channel-")]
    env.as_editor.post(f"/api/channels/{j['id']}/revoke")
    rows = env.anon.get("/rest/getInternetRadioStations", params=q).json()[
        "subsonic-response"]["internetRadioStations"].get("internetRadioStation", [])
    assert not [r for r in rows if r["id"].startswith("channel-")]


def test_a_listener_gone_before_the_first_byte_gives_its_seat_back():
    """A client that leaves before its body starts (the generator never runs,
    so its ``finally`` can't) still gives back its hub subscription and its
    per-address count."""
    import asyncio
    from soniqboom.api import channels as api

    class Hub:
        def __init__(self):
            self.subs = 0

        def subscribe(self):
            self.subs += 1
            return asyncio.Queue(), []

        def unsubscribe(self, q):
            self.subs -= 1

    async def go():
        hub, key = Hub(), ("cid", "client")

        class Run:
            out_bytes = 0

        api._listeners[key] = 1                 # (the route reserves it)
        seat = api._Seat(hub, Run(), key)
        assert api._listeners[key] == 1 and hub.subs == 1

        body = api._listen(seat, Run(), "tok", 0)
        resp = api._PlainStream(body, seat, "audio/mpeg", {})

        async def receive():
            return {"type": "http.disconnect"}

        async def send(msg):
            await asyncio.sleep(3600)          # the client never reads

        await asyncio.wait_for(resp({"type": "http", "http_version": "1.1"}, receive, send), 5)
        return hub, key

    hub, key = asyncio.run(go())
    assert hub.subs == 0 and key not in api._listeners


def test_a_store_read_never_waits_behind_a_write(tmp_path):
    """The event loop's reads (``by_token`` / ``get``, which take in a file
    another process changed) never wait for a write of this process — the
    lock order is write lock → file lock → memory lock everywhere."""
    a = chc.ChannelStore(tmp_path)
    rec = a.create("u1", name="a", playlist="p", codec="mp3", bitrate=192, made={"pw": "x"})
    chc.ChannelStore(tmp_path).create("u2", name="b", playlist="p", codec="mp3", bitrate=192,
                                     made={"pw": "x"})          # (another process)
    held = threading.Event()
    release = threading.Event()

    def writer():
        with a._write_lock:                         # a write of this process, under way
            held.set()
            release.wait(5)
    th = threading.Thread(target=writer)
    th.start()
    held.wait(5)
    a._checked_at = 0.0
    t0 = time.monotonic()
    assert a.get(rec["id"])["name"] == "a"
    assert time.monotonic() - t0 < 0.5
    release.set()
    th.join(5)
    a._checked_at = 0.0
    assert len(a.list_all()) == 2                   # (taken in once the write is done)


def test_channel_tokens_are_cut_in_the_access_log():
    import logging
    from soniqboom.core import log_control
    tok = "A" * 43
    assert log_control.redact_query(f"/channels/{tok}/stream.mp3") == "/channels/AAAAAA…/stream.mp3"
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "GET", f"/channels/{tok}/listen.m3u", "1.1", 404), None)
    log_control._redact_record(rec)
    assert tok not in rec.getMessage() and "/channels/AAAAAA…/listen.m3u" in rec.getMessage()


@needs_ff
def test_a_pool_with_nothing_playable_starts_nothing(env, server, monkeypatch):
    """Tracks in the playlist but none playable (hidden, offline, removed):
    a clean 503 without an encoder — and a player that reconnects at once
    gets the same answer for EMPTY_HOLD_S without a new try."""
    j, tok = _make(env)
    calls = []
    monkeypatch.setattr(cs, "playable", lambda tid: calls.append(tid) or False)
    enc_before = _encoder_pids()
    url = f"{server.base}/channels/{tok}/stream.mp3"
    assert _read(url, 1.0)[0] == 503
    n = len(calls)
    assert n >= 1 and not (_encoder_pids() - enc_before) and not cs._registry._hubs
    assert _read(url, 1.0)[0] == 503
    assert len(calls) == n                          # (held: not evaluated again)


@needs_ff
def test_a_revoke_while_the_stream_starts_cuts_it(env, server, monkeypatch):
    """A revoke that lands while the channel's hub is still starting (its stop
    finds no hub yet): the listener gets 404 and nothing keeps running."""
    j, tok = _make(env)
    real = cs.pool_of

    async def slow_pool(rec, owner):
        await asyncio.sleep(1.5)
        return await real(rec, owner)
    monkeypatch.setattr(cs, "pool_of", slow_pool)
    before = _ffmpeg_pids()
    got = {}
    th = threading.Thread(target=lambda: got.setdefault(
        "r", _read(f"{server.base}/channels/{tok}/stream.mp3", 5.0)))
    th.start()
    time.sleep(0.5)
    assert env.as_editor.post(f"/api/channels/{j['id']}/revoke").status_code == 200
    th.join(20)
    assert got["r"][0] == 404
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and (cs._registry._hubs or (_ffmpeg_pids() - before)):
        time.sleep(0.1)
    assert not cs._registry._hubs and not (_ffmpeg_pids() - before)


@needs_ff
@pytest.mark.parametrize("codec", ["mp3", "aac"])
def test_the_encoder_sends_its_first_sound_at_once(codec):
    """Two seconds of PCM are enough for the first frames: ffmpeg 7.1 first
    read 4.6 s of it, which is silence for the listener."""
    p = subprocess.Popen([cs._ffmpeg(), *cs._encoder_args(codec, 192)], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    got = []
    th = threading.Thread(target=lambda: got.append(p.stdout.read1(65536)))
    th.start()
    try:
        p.stdin.write(bytes(2 * cs.BYTES_PER_S))         # (left open: more would follow)
        p.stdin.flush()
        th.join(10)
        assert got and got[0]
    finally:
        p.kill()
        th.join(10)
        p.stdin.close()
        p.stdout.close()
        p.wait(10)


@needs_ff
def test_a_track_that_never_starts_is_skipped_and_the_channel_ends(env, server, monkeypatch):
    """A track whose answer never comes (a hung render or remote fetch)
    is given up after OPEN_STALL_S — silence meanwhile — and counts as a failure:
    MAX_FAILS in a row end the channel instead of dead air for ever."""
    j, tok = _make(env)
    monkeypatch.setattr(cs, "OPEN_STALL_S", 1.0)
    monkeypatch.setattr(cs, "MAX_FAILS", 2)

    async def hang(run, tid, sub):
        await asyncio.sleep(3600)
    monkeypatch.setattr(cs, "_open", hang)
    before = _ffmpeg_pids()
    t0 = time.monotonic()
    st, _h, body = _read(f"{server.base}/channels/{tok}/stream.mp3", 30.0)
    took = time.monotonic() - t0
    assert st == 200 and took < 15, took            # (ended: not 30 s of silence)
    assert len(body) > 5000                         # (silence was sent meanwhile)
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and (cs._registry._hubs or (_ffmpeg_pids() - before)):
        time.sleep(0.1)
    assert not (_ffmpeg_pids() - before)


@needs_ff
def test_the_stream_goes_out_in_batches(env, server):
    """Whole frames gathered to BATCH_BYTES / BATCH_S — not one frame per
    piece (a slow listener's queue would otherwise fill in seconds)."""
    j, tok = _make(env)
    seen = {}

    def peek():
        time.sleep(3.0)
        hub = cs._registry._hubs.get(j["id"])
        seen["sizes"] = [len(b) for b in hub._ring] if hub is not None else []
    th = threading.Thread(target=peek)
    th.start()
    _read(f"{server.base}/channels/{tok}/stream.mp3", 4.0)
    th.join(10)
    sizes = sorted(seen["sizes"])
    assert sizes and sizes[len(sizes) // 2] >= 4000, sizes   # (192 kbit/s: 0.25 s = 6000 B)


@needs_ff
def test_a_stalled_encoder_ends_the_channel(env, server, monkeypatch):
    """An encoder that stops taking audio (stopped here with SIGSTOP): after
    ENC_STALL_S the feeder ends, the encoder is killed, and the hub with it —
    no dead channel holding a running slot with listeners hearing nothing."""
    import os
    import signal
    monkeypatch.setattr(cs, "ENC_STALL_S", 2.0)
    j, tok = _make(env)
    enc_before = _encoder_pids()
    got = {}
    th = threading.Thread(target=lambda: got.setdefault(
        "r", _read(f"{server.base}/channels/{tok}/stream.mp3", 40.0)))
    th.start()
    deadline = time.monotonic() + 10
    pids = set()
    while time.monotonic() < deadline and not pids:
        pids = _encoder_pids() - enc_before
        time.sleep(0.1)
    assert len(pids) == 1, pids
    time.sleep(1.0)
    os.kill(int(next(iter(pids))), signal.SIGSTOP)
    t_stop = time.monotonic()
    th.join(30)
    # (the server ended the stream — not the client's 20 s read timeout)
    assert "r" in got and got["r"][0] == 200
    assert time.monotonic() - t_stop < 12, time.monotonic() - t_stop
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and (cs._registry._hubs or (_encoder_pids() - enc_before)):
        time.sleep(0.1)
    assert not cs._registry._hubs and not (_encoder_pids() - enc_before)


@needs_ff
def test_a_listener_with_the_new_url_during_a_start_gets_the_stream(env, server, monkeypatch):
    """A new URL lands while the old URL's stream starts, and a listener with
    the new URL joins that start: the old start is dropped (its listener gets
    404) and the new URL's listener gets a fresh stream (200)."""
    j, tok = _make(env)
    real = cs.pool_of

    async def slow_pool(rec, owner):
        await asyncio.sleep(1.5)
        return await real(rec, owner)
    monkeypatch.setattr(cs, "pool_of", slow_pool)
    got = {}
    ta = threading.Thread(target=lambda: got.setdefault(
        "a", _read(f"{server.base}/channels/{tok}/stream.mp3", 3.0)))
    ta.start()
    time.sleep(0.4)
    j2 = env.as_editor.post(f"/api/channels/{j['id']}/new-url").json()
    tok2 = j2["url"].split("/channels/", 1)[1].split("/", 1)[0]
    tb = threading.Thread(target=lambda: got.setdefault(
        "b", _read(f"{server.base}/channels/{tok2}/stream.mp3", 3.0)))
    tb.start()
    ta.join(20)
    tb.join(20)
    assert got["a"][0] == 404
    assert got["b"][0] == 200 and len(got["b"][2]) > 10000


# ── render pools and priorities: channels beside share visitors and exports ──

class _Admitted(Exception):
    pass


async def _sid_admit(monkeypatch, key: str, *, channel: bool) -> dict:
    """``stream._serve_sid_progressive`` up to its pool admission (no render:
    it stops at the first step after it) — the pools' counts it saw there."""
    from soniqboom.api import stream as st
    seen = {}

    async def stop_here(full_key):
        seen.update(share=st._SID_SHARE_ACTIVE[0], chan=st._SID_CHANNEL_ACTIVE[0],
                    prog=st._SID_PROG_ACTIVE[0])
        raise _Admitted()
    monkeypatch.setattr(st, "_retire_sid_prewarm", stop_here)
    monkeypatch.setattr(st, "_find_renderer", lambda *a, **k: "/usr/bin/true")

    async def go():
        st._SHARE_PLAYER.set(True)            # (a channel's feeder sets both)
        st._CHANNEL_PLAYER.set(channel)
        return await st._serve_sid_progressive(None, Path("/nonexistent.sid"), 1, 20, key,
                                               {}, None, web=False)
    with pytest.raises(_Admitted):
        await asyncio.get_running_loop().create_task(go())
    return seen


async def test_a_channels_sid_render_takes_no_share_visitor_slot(monkeypatch):
    """Two share visitors hold both of the visitors' progressive SID slots: a
    visitor's next play is busy (429), a channel's plays all the same — in
    the channels' own pool, the listeners' pool untouched."""
    from fastapi import HTTPException
    from soniqboom.api import stream as st
    monkeypatch.setattr(st, "_SID_SHARE_ACTIVE", [st._SHARE_SID_SLOTS])
    monkeypatch.setattr(st, "_SID_CHANNEL_ACTIVE", [0])
    monkeypatch.setattr(st, "_SID_PROG_ACTIVE", [0])
    with pytest.raises(HTTPException) as ei:
        await _sid_admit(monkeypatch, "visitor3__sid__x", channel=False)
    assert ei.value.status_code == 429
    for n in range(3):                       # a third (and more) channel's SID
        seen = await _sid_admit(monkeypatch, f"chan{n}__sid__x", channel=True)
        assert seen == {"share": 2, "chan": 1, "prog": 0}, seen
        assert st._SID_CHANNEL_ACTIVE[0] == 0           # (given back as it stopped)
    # the channels' pool full (never with MAX_RUNNING channels): busy, not
    # the visitors' slots nor the listeners'
    monkeypatch.setattr(st, "_SID_CHANNEL_ACTIVE", [st._sid_channel_slots()])
    with pytest.raises(HTTPException) as ei:
        await _sid_admit(monkeypatch, "chanX__sid__x", channel=True)
    assert ei.value.status_code == 429
    assert st._SID_SHARE_ACTIVE[0] == 2 and st._SID_PROG_ACTIVE[0] == 0


def test_a_detached_render_is_evicted_only_for_its_own_pool(monkeypatch):
    from soniqboom.api import stream as st
    freed = []

    class Done:
        returncode = 0
    monkeypatch.setattr(st, "_SID_DETACHED", {
        "c": {"proc": Done(), "release": lambda: freed.append("c"), "t": 1.0, "share": "channel"},
        "v": {"proc": Done(), "release": lambda: freed.append("v"), "t": 2.0, "share": True}})
    assert st._evict_oldest_detached() is False                # a listener's play: none
    assert st._evict_oldest_detached(share=True) is True and freed == ["v"]
    assert st._evict_oldest_detached(share=True) is False      # (not the channel's)
    assert st._evict_oldest_detached(share="channel") is True and freed == ["v", "c"]


@pytest.mark.requires_sidplayfp
async def test_a_sid_slot_is_free_once_sidplayfp_ends(tmp_data_dir, tmp_path, have_sidplayfp):
    """A reader that takes a finished render slowly (a channel, at real time)
    no longer holds the render's pool slot: two share visitors reading still,
    their renders done, a third visitor's cold play is admitted."""
    from fastapi import HTTPException
    from soniqboom.api import stream as st
    sid = Path(__file__).resolve().parent.parent / "internal" / "testdata" / "sid" / "SX-64_Demo.sid"
    if not have_sidplayfp or not sid.exists():
        pytest.skip("needs sidplayfp and the SID fixture")
    for n in "ABC":
        shutil.copyfile(sid, tmp_path / f"{n}.sid")

    async def open_share(n):
        st._SHARE_PLAYER.set(True)
        return await st._serve_sid_progressive(None, tmp_path / f"{n}.sid", 1, 20,
                                               f"slot{n}{time.time_ns()}__sid__x", {}, None,
                                               web=False)
    hold = asyncio.Event()

    async def slow(resp):
        it = resp.body_iterator
        got = 0
        async for chunk in it:
            got += len(chunk)
            if got > 64 * 1024:
                await hold.wait()           # still reading, slowly
                break
        await it.aclose()

    loop = asyncio.get_running_loop()
    before = st._SID_SHARE_ACTIVE[0]
    resps = [await loop.create_task(open_share(n)) for n in "AB"]
    readers = [asyncio.create_task(slow(r)) for r in resps]
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and st._SID_SHARE_ACTIVE[0] > before:
            await asyncio.sleep(0.1)
        assert st._SID_SHARE_ACTIVE[0] == before            # both renders ended: free
        assert all(not r.done() for r in readers)            # … their readers still read
        third = await loop.create_task(open_share("C"))      # (no 429)
        assert third is not None and hasattr(third, "body_iterator")
        await third.body_iterator.aclose()
    except HTTPException as exc:
        pytest.fail(f"a third play was refused: {exc.status_code}")
    finally:
        hold.set()
        await asyncio.gather(*readers, return_exceptions=True)
        for t in list(st._SID_PROG_FINALISERS):
            await asyncio.wait({t}, timeout=20)


def test_channel_priority_sits_after_the_next_track_and_before_exports():
    from soniqboom.api import stream as st
    # (the player's and the background work's own order unchanged)
    assert (st.PRIO_NEXT, st.PRIO_AHEAD, st.PRIO_PROBE, st.PRIO_VU, st.PRIO_SHARE) == (0, 1, 2, 3, 4)
    assert st.PRIO_NEXT < st.PRIO_CHANNEL < st.PRIO_AHEAD


async def test_a_channel_render_goes_before_queued_exports(monkeypatch):
    """The one background slot busy, two exports (``PRIO_AHEAD``) queued, then
    a channel's render, then the owner's next track: the slot goes to the next
    track, then the channel, then the exports — and the channel takes no turn
    of the share visitors' gate (both held by visitors here)."""
    from soniqboom.api import stream as st
    monkeypatch.setattr(st, "_bg_render_sem", st._PriorityGate(1))
    monkeypatch.setattr(st, "_share_gate", asyncio.Semaphore(0))     # visitors hold both
    order = []
    await st._bg_render_sem.acquire(st.PRIO_NEXT)                    # a render under way

    async def export(n):
        async with st._bg_render_sem.slot(st.PRIO_AHEAD):
            order.append(f"export{n}")

    async def next_track():
        async with st._bg_render_sem.slot(st.PRIO_NEXT):
            order.append("next")

    async def channel():
        st._SHARE_PLAYER.set(True)
        st._CHANNEL_PLAYER.set(True)
        slots = st._RenderSlots(3)
        await slots.acquire()
        order.append("channel")
        slots.release()

    tasks = [asyncio.create_task(export(1)), asyncio.create_task(export(2))]
    await asyncio.sleep(0.02)
    tasks.append(asyncio.create_task(channel()))
    await asyncio.sleep(0.1)
    tasks.append(asyncio.create_task(next_track()))
    await asyncio.sleep(0.02)
    st._bg_render_sem.release()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert order == ["next", "channel", "export1", "export2"], order
    assert st._bg_render_sem._free == 1 and st._share_gate._value == 0


class _FakePacer:
    def __init__(self, *a):
        self.silences, self.fed = [], 0

    @property
    def frames(self):
        return self.fed // cs.FRAME_BYTES

    async def wait(self, aw, *, limit=None, orphan=None):
        return await aw

    async def silence(self, seconds):
        self.silences.append(seconds)

    async def write(self, data):
        self.fed += len(data)


def _busy(after="2"):
    from fastapi import HTTPException
    return HTTPException(429, "Busy — try again in a moment.", headers={"Retry-After": after})


@needs_ff
async def test_a_busy_track_is_asked_again_not_skipped(env, monkeypatch):
    """A track answered 429 ("busy") is asked again after its Retry-After and
    plays — the same track, not the next one."""
    from starlette.responses import FileResponse
    calls = []

    async def fake_open(run, tid, sub):
        calls.append(tid)
        if len(calls) <= 2:
            raise _busy()
        return FileResponse(Path(env.dir) / "alpha.wav", media_type="audio/wav")
    monkeypatch.setattr(cs, "_open", fake_open)
    run = cs._Run({"id": "b" * 16, "token": "t", "codec": "mp3", "bitrate": 192, "name": "n"})
    pacer = _FakePacer()
    ok = await cs._play(run, pacer, TRACKS[0][0], None)
    assert ok is True and calls == [TRACKS[0][0]] * 3
    assert pacer.silences == [2.0, 2.0]                 # (waited out, as silence)
    assert pacer.fed > cs.BYTES_PER_S                    # the track played (2 s of it)
    # busy for longer than BUSY_WAIT_S: given up — "busy", not "failed"
    monkeypatch.setattr(cs, "BUSY_WAIT_S", 0.0)
    calls.clear()

    async def always_busy(run, tid, sub):
        calls.append(tid)
        raise _busy("1")
    monkeypatch.setattr(cs, "_open", always_busy)
    assert await cs._play(run, _FakePacer(), TRACKS[0][0], None) is None
    assert calls == [TRACKS[0][0]]


async def test_busy_tracks_never_count_toward_max_fails(env, monkeypatch):
    """``_play`` answering "busy" (None) more than ``MAX_FAILS`` times in a row
    doesn't stop the channel as unplayable."""
    owner = env.us.get(env.editor.id)
    rec = {"id": "f" * 16, "token": "t", "codec": "mp3", "bitrate": 192, "name": "n",
           "playlist": env.pl["id"], "owner": env.editor.id}
    run = cs._Run(rec)
    n = {"plays": 0}

    class Shuffle:
        async def next(self, rec, owner):
            return (TRACKS[0][0], None)

    async def busy_play(run, pacer, tid, sub):
        n["plays"] += 1
        if n["plays"] > cs.MAX_FAILS + 5:
            raise cs._Stop("enough")
        return None

    class Enc:
        class stdin:
            @staticmethod
            def close():
                pass
    monkeypatch.setattr(cs, "_check_live", lambda run: (rec, owner))
    monkeypatch.setattr(cs, "_Pacer", _FakePacer)
    monkeypatch.setattr(cs, "_play", busy_play)
    cs._shuffles[run.cid] = Shuffle()
    with pytest.raises(cs._Stop):
        await asyncio.get_running_loop().create_task(cs._feed(run, Enc()))
    assert n["plays"] == cs.MAX_FAILS + 6
