# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stream-link signing and the DLNA Media Server's reach (review R1, D1 + D10).

* Cast / DLNA links are signed with a subkey of the random ``credential.key``
  in the data dir — a link signed with the key derived from the host name
  (what earlier releases used) is refused, and so is one without ``exp`` or
  ``jti``.
* Values earlier releases encrypted with that machine key still decrypt; the
  next save encrypts them with the file's key.
* The DLNA UDN stays what earlier releases advertised (kept in ``dlna_udn``).
* ``/dlna/*`` and DLNA ``/cast/`` links answer local-network peers only, and
  no request that came through a proxy.

In-process only: bare routers, a tiny WAV, no network traffic.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
import wave

import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI
from fastapi.testclient import TestClient

from soniqboom.config import settings
from soniqboom.core import cast_tokens, credentials
from soniqboom.core import store as store_mod
from soniqboom.core.data import path_hash
from soniqboom.core.store import TrackStore


@pytest.fixture
def keys(tmp_data_dir, monkeypatch):
    """A fresh data dir with no key file yet, no key-file env variable, and
    no cached signing secret."""
    monkeypatch.delenv("SONIQBOOM_CREDENTIAL_KEY_FILE", raising=False)
    monkeypatch.setattr(credentials, "_key_file_cache", {})
    monkeypatch.setattr(cast_tokens, "_SECRET_CACHE", None)
    monkeypatch.setattr(credentials.platform, "node", lambda: "host-a")
    return tmp_data_dir


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _sign(claims: dict, secret: bytes) -> str:
    h = _b64(b'{"alg":"HS256","typ":"SBC"}')
    b = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
    sig = hmac.new(secret, f"{h}.{b}".encode(), hashlib.sha256).digest()
    return f"{h}.{b}.{_b64(sig)}"


def _claims(**over) -> dict:
    now = int(time.time())
    c = {"tid": "w1", "exp": now + 600, "iat": now, "jti": "abc123", "o": "dlna"}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


# ── Signing secret ──────────────────────────────────────────────────────────

def test_a_link_signed_with_the_machine_key_is_refused(keys):
    machine = base64.urlsafe_b64decode(credentials._machine_key())
    assert cast_tokens.verify_token(_sign(_claims(), machine)) is None
    # nor with the credential key file's Fernet key itself (only its subkey signs)
    tok = cast_tokens.issue_token(track_id="w1")
    file_key = (keys / "credential.key").read_bytes().strip()
    assert cast_tokens.verify_token(_sign(_claims(), base64.urlsafe_b64decode(file_key))) is None
    # control: the server's own link and a link under its real secret verify
    assert cast_tokens.verify_token(tok)["tid"] == "w1"
    assert cast_tokens.verify_token(_sign(_claims(), cast_tokens._server_secret()))["tid"] == "w1"
    assert cast_tokens._server_secret() == hmac.new(
        base64.urlsafe_b64decode(file_key), b"cast-token-v1", hashlib.sha256).digest()


def test_the_signing_secret_does_not_follow_the_host_name(keys, monkeypatch):
    tok = cast_tokens.issue_token(track_id="w1", origin="dlna")
    monkeypatch.setattr(cast_tokens, "_SECRET_CACHE", None)
    monkeypatch.setattr(credentials, "_key_file_cache", {})
    monkeypatch.setattr(credentials.platform, "node", lambda: "host-b")
    assert cast_tokens.verify_token(tok)["tid"] == "w1"          # same key file


@pytest.mark.parametrize("over", [{"exp": None}, {"exp": 0}, {"exp": "9999999999"},
                                  {"exp": True}, {"exp": int(time.time()) - 5},
                                  {"jti": None}, {"jti": ""}, {"jti": 7}])
def test_a_link_without_a_valid_exp_or_jti_is_refused(keys, over):
    assert cast_tokens.verify_token(_sign(_claims(**over), cast_tokens._server_secret())) is None


def test_without_a_key_file_links_use_a_per_process_secret(keys, monkeypatch):
    monkeypatch.setattr(credentials, "_key_path", lambda: "")
    assert cast_tokens._server_secret() is cast_tokens._PROCESS_SECRET
    assert cast_tokens._SECRET_CACHE is None                     # not pinned
    machine = base64.urlsafe_b64decode(credentials._machine_key())
    assert cast_tokens._PROCESS_SECRET != machine


def test_dlna_links_carry_a_day_long_exp(monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "cast_link_max_hours", 24)     # (the default cap)
    assert cast_tokens.max_link_seconds() == 24 * 3600
    tok = cast_tokens.issue_token(track_id="w1", ttl_seconds=cast_tokens.max_link_seconds(),
                                  origin="dlna")
    c = cast_tokens.verify_token(tok)
    assert c["exp"] - c["iat"] == 24 * 3600 and c["jti"]


# ── Stored values ──────────────────────────────────────────────────────────

def _machine_ct(plain: str) -> str:
    return Fernet(credentials._machine_key()).encrypt(plain.encode()).decode()


def test_a_value_saved_with_the_machine_key_reads_in_a_fresh_data_dir(keys):
    # cold: nothing in the data dir yet
    assert not (keys / "credential.key").exists()
    assert credentials.decrypt(_machine_ct("nas-pass-A")) == "nas-pass-A"


def test_the_next_save_of_an_account_uses_the_key_file(keys, monkeypatch):
    from soniqboom.core.users import UserStore
    store = UserStore(keys)
    u = store.create("alice", "Correct-horse-9", "admin")
    raw = json.loads((keys / "users.json").read_text())
    recs = raw["users"] if isinstance(raw, dict) else raw
    rec = next(r for r in recs if r.get("username") == "alice")
    rec["listenbrainz_token"] = "enc:v1:" + _machine_ct("lb-token-A")   # an earlier release's
    (keys / "users.json").write_text(json.dumps(raw))

    store = UserStore(keys)
    assert store.get_by_username("alice").listenbrainz_token == "lb-token-A"   # cold read
    store.update(u.id, lastfm_session_key="lfm-key-B")                          # the next save

    raw = json.loads((keys / "users.json").read_text())
    recs = raw["users"] if isinstance(raw, dict) else raw
    rec = next(r for r in recs if r.get("username") == "alice")
    file_key = Fernet((keys / "credential.key").read_bytes().strip())
    machine = Fernet(credentials._machine_key())
    for field, plain in (("listenbrainz_token", "lb-token-A"), ("lastfm_session_key", "lfm-key-B")):
        ct = rec[field][len("enc:v1:"):].encode()
        assert file_key.decrypt(ct).decode() == plain
        with pytest.raises(InvalidToken):
            machine.decrypt(ct)

    # warm: another host name, the same data dir
    monkeypatch.setattr(credentials, "_key_file_cache", {})
    monkeypatch.setattr(credentials.platform, "node", lambda: "host-b")
    again = UserStore(keys).get_by_username("alice")
    assert (again.listenbrainz_token, again.lastfm_session_key) == ("lb-token-A", "lfm-key-B")


# ── DLNA UDN ───────────────────────────────────────────────────────────────

def _old_udn(seed: bytes) -> str:
    d = hashlib.sha1(seed).digest()
    return f"uuid:{uuid.UUID(bytes=d[:16], version=5)}"


def test_the_udn_stays_what_earlier_releases_advertised(keys, monkeypatch):
    from soniqboom.core.dlna_server import _derive_udn
    before = _old_udn(credentials._machine_key())          # the pre-upgrade formula
    assert _derive_udn() == before                         # cold: computed, then kept
    assert (keys / "dlna_udn").read_text().strip() == before
    credentials.encrypt("x")                               # the key file now exists
    new_key = (keys / "credential.key").read_bytes().strip()
    assert _old_udn(new_key) != before                     # not derived from the new key
    # warm, with a different input: another host name reads the kept value
    monkeypatch.setattr(credentials.platform, "node", lambda: "host-b")
    assert _old_udn(credentials._machine_key()) != before
    assert _derive_udn() == before


def test_the_docker_udn_stays_and_a_fresh_one_is_random(keys, monkeypatch, tmp_path_factory):
    from soniqboom.core.dlna_server import _derive_udn
    kf = tmp_path_factory.mktemp("vol") / "credential.key"
    kf.write_bytes(Fernet.generate_key())
    monkeypatch.setenv("SONIQBOOM_CREDENTIAL_KEY_FILE", str(kf))
    assert _derive_udn() == _old_udn(kf.read_bytes().strip())

    fresh = tmp_path_factory.mktemp("fresh")
    monkeypatch.setattr(settings, "data_dir", str(fresh))
    monkeypatch.setenv("SONIQBOOM_CREDENTIAL_KEY_FILE", str(fresh / "credential.key"))
    udn = _derive_udn()
    assert udn.startswith("uuid:") and not (fresh / "credential.key").exists()
    credentials.encrypt("x")
    assert _derive_udn() == udn != _old_udn((fresh / "credential.key").read_bytes().strip())


def test_an_unreadable_docker_key_file_does_not_fix_a_new_udn(keys, monkeypatch, tmp_path_factory):
    from soniqboom.core.dlna_server import _derive_udn
    kf = tmp_path_factory.mktemp("vol") / "credential.key"
    kf.write_bytes(Fernet.generate_key())
    kf.chmod(0)
    monkeypatch.setenv("SONIQBOOM_CREDENTIAL_KEY_FILE", str(kf))
    try:
        assert _derive_udn().startswith("uuid:")
        assert not (keys / "dlna_udn").exists()            # not kept this run
        kf.chmod(0o600)
        assert _derive_udn() == _old_udn(kf.read_bytes().strip())
    finally:
        kf.chmod(0o600)


def test_subsonic_links_are_signed_with_their_own_subkey(keys, monkeypatch):
    from soniqboom.api import subsonic
    monkeypatch.setattr(subsonic, "_SECRET_CACHE", None)
    sec = subsonic._server_secret()
    file_key = base64.urlsafe_b64decode((keys / "credential.key").read_bytes().strip())
    assert sec == hmac.new(file_key, b"subsonic-token-v1", hashlib.sha256).digest()
    assert sec not in (file_key, base64.urlsafe_b64decode(credentials._machine_key()),
                       cast_tokens._server_secret())
    monkeypatch.setattr(subsonic, "_SECRET_CACHE", None)
    monkeypatch.setattr(credentials, "_key_path", lambda: "")
    # (no key file: a subkey of the per-process secret — never the cast
    # links' own secret, so neither kind of token verifies as the other)
    fallback = subsonic._server_secret()
    assert fallback == hmac.new(cast_tokens._PROCESS_SECRET, b"subsonic-token-v1",
                                hashlib.sha256).digest()
    assert fallback != cast_tokens._server_secret()


# ── LAN only ───────────────────────────────────────────────────────────────

@pytest.fixture
def dlna_app(keys, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "folder_aliases", {})
    root = tmp_path / "lib"
    root.mkdir()
    wav = root / "tone.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * 2 * 4410)
    s = TrackStore()
    s._aof = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    s.upsert_scan_dir(str(root))
    s.upsert_tracks_batch([{"id": "w1", "path": str(wav), "title": "Tone", "artist": "A",
                            "album": "", "format": "WAV", "duration": 0.1,
                            "scan_root_hash": path_hash(str(root)),
                            "dir_hash": path_hash(str(root))}])
    from soniqboom.api import cast_stream, dlna_upnp
    app = FastAPI()
    app.include_router(dlna_upnp.router)
    app.include_router(cast_stream.router)
    return app


def _c(app, ip):
    return TestClient(app, client=(ip, 40000), raise_server_exceptions=False)


_LAN = ["192.168.1.20", "10.0.0.7", "172.17.0.1", "127.0.0.1", "169.254.3.4",
        "::1", "fe80::1%en0", "fd12::5", "::ffff:192.168.1.9"]
_PUBLIC = ["8.8.8.8", "100.64.1.1", "2001:4860::8888", "::ffff:8.8.8.8", "testclient",
           "2001:0:4136:e378::1",          # Teredo (``ipaddress.is_private`` says True)
           "192.0.2.1", "198.18.0.1", "0.0.0.0", "224.0.0.251"]


@pytest.mark.parametrize("ip", _LAN)
def test_dlna_routes_answer_a_lan_peer(dlna_app, ip):
    assert _c(dlna_app, ip).get("/dlna/cds.xml").status_code == 200


@pytest.mark.parametrize("ip", _PUBLIC)
def test_dlna_routes_refuse_a_peer_outside_the_lan(dlna_app, ip):
    c = _c(dlna_app, ip)
    assert c.get("/dlna/cds.xml").status_code == 403
    assert c.get("/dlna/device.xml").status_code == 403
    assert c.post("/dlna/cds/control", content="<x/>").status_code == 403
    assert c.get("/dlna/art/w1.jpg").status_code == 403
    assert c.request("SUBSCRIBE", "/dlna/cds/event").status_code == 403
    assert c.request("UNSUBSCRIBE", "/dlna/cds/event").status_code == 403
    assert c.request("SUBSCRIBE", "/dlna/cm/event").status_code == 403
    assert c.post("/dlna/cm/control", content="<x/>").status_code == 403
    assert c.head("/dlna/art/w1.jpg").status_code == 403


@pytest.mark.parametrize("hdr", ["X-Forwarded-For", "Forwarded", "X-Real-IP"])
def test_dlna_routes_refuse_a_proxied_request(dlna_app, hdr):
    c = _c(dlna_app, "127.0.0.1")
    assert c.get("/dlna/cds.xml", headers={hdr: "203.0.113.9"}).status_code == 403


def test_a_dlna_link_plays_on_the_lan_only(dlna_app):
    path = f"/cast/{cast_tokens.issue_token(track_id='w1', origin='dlna')}/tone.wav"
    r = _c(dlna_app, "192.168.1.30").get(path)
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert _c(dlna_app, "172.17.0.1").head(path).status_code == 200      # Docker bridge
    assert _c(dlna_app, "8.8.8.8").get(path).status_code == 404
    assert _c(dlna_app, "8.8.8.8").head(path).status_code == 404
    assert _c(dlna_app, "192.168.1.30").get(
        path, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 404
    # a link a signed-in sender minted for one target is not LAN-limited
    sender = f"/cast/{cast_tokens.issue_token(track_id='w1')}/tone.wav"
    assert _c(dlna_app, "100.64.1.1").get(sender).status_code == 200
