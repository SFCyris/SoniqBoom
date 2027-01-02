# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Channels: round-the-clock MP3 / AAC streams built from a playlist.

A channel plays one of its owner's playlists — a smart playlist (a saved
search, evaluated again while it runs) or a plain one — shuffled, as one
endless internet-radio stream at a capability URL
(``/channels/<token>/stream.mp3``, ``.m3u``, ``.pls``) that any device plays
with no sign-in: Sonos, an AV receiver, VLC.  Settings › Services › Channels
(``services.channels``, off by default, read at every request) turns the
feature on; ``api/channels.py`` serves the URLs and the management API,
``core/channel_stream.py`` makes the audio.  This module holds the records.

A record::

    {"id": "<16 chars>",          # management id
     "token": "<43 chars>" | None,# the URL's secret (256 random bits); None: no URL
     "owner": "<user id>",
     "name": "<shown to devices as icy-name>",
     "playlist": "<playlist id>", # what it plays (the owner's, or one shared with it)
     "codec": "mp3" | "aac", "bitrate": <kbps>,
     "created": <unix s>, "rotated": <unix s>,
     "made": {"via": "session", "ref": "<sha256 of the session token>",
              "pw": "<the owner's password binding then — core.users._pw_binding>"}}

**Policy — as share links (``core/shares.py``):** only ``SHARE_ROLES``
(admin, edit) make channels.  A URL answers only while its owner exists, is
enabled, holds one of those roles and has the password the URL was made under
(``made.pw``, checked live — a change in any process ends it at once).  A
password change revokes the URLs (``follow_password``): the owner changing
its own password in the web UI keeps the URLs made by that very session,
re-bound to the new password; any other change (an administrator's reset,
Subsonic, setadm) revokes them all.  A demotion below ``SHARE_ROLES``
revokes every URL of the account (a later promotion brings none back);
deleting the account deletes its channels.  "Revoke" keeps the channel and
drops its URL; "New URL" makes a new one (the old one is dead at once).

Persistence: ``<data dir>/channels.json`` (0600).  Every change is a
read-modify-write of the file under an exclusive ``fcntl`` lock on
``channels.json.lock`` (setadm may change it from another process), written
with ``durable.atomic_write_bytes`` before the call returns.  Lookups use the
records in memory, read again when the file changed (checked at most once a
second).
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

from soniqboom.core.durable import atomic_write_bytes
from soniqboom.core.shares import SHARE_ROLES, _FileLock

log = logging.getLogger(__name__)

FILE_NAME = "channels.json"
LOCK_NAME = "channels.json.lock"
CHANNEL_ROLES = SHARE_ROLES
# Limits.  A running channel costs one encoder (and a decoder / renderer per
# track) for as long as somebody listens; a stopped one costs nothing.
MAX_PER_USER = 10            # channels one account may have
MAX_TOTAL = 1000             # channels on the server
MAX_RUNNING = 4              # channels encoding at once (server-wide)
MAX_RUNNING_PER_USER = 2     # of one account's channels encoding at once
MAX_LISTENERS = 16           # listeners of one channel
MAX_LISTENERS_PER_CLIENT = 3  # of one channel from one address (or IPv6 /48)
NAME_MAX = 80

CODECS = {
    # codec → (bitrates offered, default, Content-Type, file suffix)
    "mp3": ((128, 192, 256, 320), 192, "audio/mpeg", "mp3"),
    "aac": ((96, 128, 160, 192, 256), 160, "audio/aac", "aac"),
}
DEFAULT_CODEC = "mp3"

TOKEN_BYTES = 32
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
ID_RE = re.compile(r"[A-Za-z0-9_-]{16}")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
RECHECK_S = 1.0


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def valid_token(token) -> bool:
    return isinstance(token, str) and TOKEN_RE.fullmatch(token) is not None


def clean_name(name) -> str:
    s = _CTRL_RE.sub(" ", str(name or "")).strip()
    s = re.sub(r"\s+", " ", s)
    return s[:NAME_MAX]


def check_codec(codec, bitrate) -> "tuple[str, int]":
    """``(codec, bitrate)`` as stored; ValueError for anything not offered."""
    codec = (codec or DEFAULT_CODEC)
    if codec not in CODECS:
        raise ValueError("The format must be MP3 or AAC.")
    rates, default, _mime, _sfx = CODECS[codec]
    if bitrate in (None, 0):
        return codec, default
    if not isinstance(bitrate, int) or isinstance(bitrate, bool) or bitrate not in rates:
        raise ValueError(f"The bitrate must be one of {', '.join(map(str, rates))} kbps.")
    return codec, bitrate


class ChannelLimit(ValueError):
    pass


def _num(v) -> float:
    """A stored time (0 for anything a hand edit left that isn't one)."""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0.0
    return f if f == f and abs(f) < 1e12 else 0.0


class ChannelStore:
    """The channel records of one data directory.  Thread-safe; the mutating
    methods write the file before they return (call them off the loop)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FILE_NAME
        self._lock_path = self.data_dir / LOCK_NAME
        self._lock = threading.RLock()      # (memory: held only briefly, never across I/O)
        self._write_lock = threading.Lock() # (this process's writers take turns)
        self._by_id: dict[str, dict] = {}
        self._by_token: dict[str, dict] = {}
        self._stamp_seen: "tuple | None" = None
        self._checked_at = 0.0
        if self.path.exists():
            with _FileLock(self._lock_path):
                self._take(self._read_disk())

    # ── the file ────────────────────────────────────────────────────────────

    def _stamp(self) -> "tuple | None":
        try:
            st = os.stat(self.path)
            return (st.st_size, st.st_mtime_ns, st.st_ino)
        except OSError:
            return None

    def _read_disk(self) -> list[dict]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        try:
            doc = json.loads(raw)
            recs = doc.get("channels") if isinstance(doc, dict) else None
            if not isinstance(recs, list):
                raise ValueError("no channel list")
        except Exception:                                   # noqa: BLE001
            # A broken file: no channel answers (fail closed) — and it is
            # kept for a person to look at; the next change starts afresh.
            aside = self.path.with_name(f"{FILE_NAME}.unreadable-{int(time.time())}")
            log.error("Channels: %s can't be read — kept as %s", self.path, aside.name)
            try:
                self.path.replace(aside)
            except OSError:
                pass
            return []
        out = []
        for r in recs:
            rec = self._normalise(r)
            if rec is not None:
                out.append(rec)
        return out

    @staticmethod
    def _normalise(r) -> "dict | None":
        if not isinstance(r, dict):
            return None
        cid, owner = r.get("id"), r.get("owner")
        if not (isinstance(cid, str) and ID_RE.fullmatch(cid) and isinstance(owner, str) and owner):
            return None
        tok = r.get("token")
        try:
            codec, rate = check_codec(r.get("codec"), r.get("bitrate"))
        except ValueError:
            codec, rate = DEFAULT_CODEC, CODECS[DEFAULT_CODEC][1]
        made = r.get("made") if isinstance(r.get("made"), dict) else {}
        return {
            "id": cid, "token": tok if valid_token(tok) else None, "owner": owner,
            "name": clean_name(r.get("name")) or "Channel",
            "playlist": str(r.get("playlist") or "")[:128],
            "codec": codec, "bitrate": rate,
            "created": _num(r.get("created")), "rotated": _num(r.get("rotated")),
            "made": {k: made.get(k) for k in ("via", "ref", "pw") if isinstance(made.get(k), str)},
        }

    def _take(self, recs: list[dict]) -> None:
        with self._lock:
            self._by_id = {r["id"]: r for r in recs}
            self._by_token = {r["token"]: r for r in recs if r.get("token")}
            self._stamp_seen = self._stamp()
            self._checked_at = time.monotonic()

    def _refresh(self) -> None:
        """Take in a file another process changed (at most once a second)."""
        now = time.monotonic()
        if now - self._checked_at < RECHECK_S:
            return
        self._checked_at = now
        if self._stamp() == self._stamp_seen:
            return
        # (the event loop calls this: it never waits behind a write of this
        # process — that write takes the file in itself.  Lock order
        # everywhere: _write_lock → the file lock → _lock.)
        if not self._write_lock.acquire(blocking=False):
            return
        try:
            with _FileLock(self._lock_path):
                self._take(self._read_disk())
        finally:
            self._write_lock.release()

    def _change(self, fn):
        """Read the file, apply ``fn(records) → result``, write it, take it
        in — all under the file lock."""
        with self._write_lock, _FileLock(self._lock_path):
            recs = self._read_disk()
            out = fn(recs)
            body = json.dumps({"version": 1, "channels": recs}, separators=(",", ":"))
            self.data_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(self.path, body.encode("utf-8"), mode=0o600)
            self._take(recs)
            return out

    # ── reads ───────────────────────────────────────────────────────────────

    def by_token(self, token) -> "dict | None":
        if not valid_token(token):
            return None
        self._refresh()
        with self._lock:
            rec = self._by_token.get(token)
        # (constant-time check of the stored token against the one asked)
        return rec if rec is not None and secrets.compare_digest(rec["token"], token) else None

    def get(self, cid) -> "dict | None":
        if not isinstance(cid, str):
            return None
        self._refresh()
        with self._lock:
            return self._by_id.get(cid)

    def list_for(self, owner: str) -> list[dict]:
        self._refresh()
        with self._lock:
            return sorted((r for r in self._by_id.values() if r["owner"] == owner),
                          key=lambda r: r["created"])

    def list_all(self) -> list[dict]:
        self._refresh()
        with self._lock:
            return sorted(self._by_id.values(), key=lambda r: r["created"])

    # ── changes ─────────────────────────────────────────────────────────────

    def create(self, owner: str, *, name: str, playlist: str, codec: str, bitrate: int,
               made: dict) -> dict:
        now = time.time()
        rec = {"id": secrets.token_urlsafe(12)[:16], "token": new_token(), "owner": owner,
               "name": clean_name(name) or "Channel", "playlist": playlist,
               "codec": codec, "bitrate": bitrate, "created": now, "rotated": now,
               "made": dict(made)}

        def fn(recs):
            if sum(1 for r in recs if r["owner"] == owner) >= MAX_PER_USER:
                raise ChannelLimit(f"An account may have at most {MAX_PER_USER} channels.")
            if len(recs) >= MAX_TOTAL:
                raise ChannelLimit("This server holds as many channels as it can.")
            recs.append(rec)
            return rec
        return self._change(fn)

    def _one(self, cid: str, mutate) -> "dict | None":
        def fn(recs):
            for r in recs:
                if r["id"] == cid:
                    mutate(r)
                    return dict(r)
            return None
        return self._change(fn)

    def update(self, cid: str, **fields) -> "dict | None":
        def mutate(r):
            if "name" in fields:
                r["name"] = clean_name(fields["name"]) or r["name"]
            if "codec" in fields or "bitrate" in fields:
                r["codec"], r["bitrate"] = check_codec(fields.get("codec", r["codec"]),
                                                       fields.get("bitrate", 0))
        return self._one(cid, mutate)

    def rotate(self, cid: str, made: dict) -> "dict | None":
        """A new URL (the old one ends), bound to the session asking."""
        def mutate(r):
            r["token"] = new_token()
            r["rotated"] = time.time()
            r["made"] = dict(made)
        return self._one(cid, mutate)

    def revoke(self, cid: str) -> "dict | None":
        def mutate(r):
            r["token"] = None
        return self._one(cid, mutate)

    def delete(self, cid: str) -> bool:
        def fn(recs):
            n = len(recs)
            recs[:] = [r for r in recs if r["id"] != cid]
            return len(recs) != n
        return self._change(fn)

    def revoke_where(self, owner: str, pred) -> list[str]:
        """Drop the URL of each of ``owner``'s channels ``pred`` names; the
        ids whose URL ended."""
        def fn(recs):
            out = []
            for r in recs:
                if r["owner"] == owner and r.get("token") and pred(r):
                    r["token"] = None
                    out.append(r["id"])
            return out
        return self._change(fn)

    def rebind(self, owner: str, pred, new_pw: str) -> list[str]:
        def fn(recs):
            out = []
            for r in recs:
                if r["owner"] == owner and r.get("token") and pred(r):
                    r["made"] = {**r.get("made", {}), "pw": new_pw}
                    out.append(r["id"])
            return out
        return self._change(fn)

    def delete_owner(self, owner: str) -> list[str]:
        def fn(recs):
            gone = [r["id"] for r in recs if r["owner"] == owner]
            recs[:] = [r for r in recs if r["owner"] != owner]
            return gone
        return self._change(fn)


# ── policy ──────────────────────────────────────────────────────────────────

def channels_enabled() -> bool:
    """Settings › Services › Channels (read at every call: the switch takes
    effect at once).  Off unless set."""
    from soniqboom.config import _CONF_PATH, _load_conf
    try:
        val = (_load_conf(_CONF_PATH).get("services") or {}).get("channels")
    except Exception:                                       # noqa: BLE001
        return False
    return bool(val) if val is not None else False


def owner_may(user) -> bool:
    return bool(user is not None and getattr(user, "enabled", False)
                and getattr(user, "role", None) in CHANNEL_ROLES)


def owner_of(rec: dict):
    try:
        from soniqboom.core.users import get_user_store
        return get_user_store().get(rec["owner"])
    except Exception:                                       # noqa: BLE001
        return None


def password_binding(user) -> "str | None":
    try:
        from soniqboom.core.users import _pw_binding
        return _pw_binding(user.password_hash)
    except Exception:                                       # noqa: BLE001
        return None


def bound(rec: dict, user) -> bool:
    """Was the URL made under ``user``'s current password?  A record with no
    binding never answers (fail closed)."""
    pw = (rec.get("made") or {}).get("pw")
    cur = password_binding(user)
    return pw is not None and cur is not None and secrets.compare_digest(pw, cur)


def live(rec: "dict | None", user=None) -> bool:
    """Does ``rec``'s URL answer now: it has one, the service is on, its
    owner exists, is enabled, may make channels and has the password the URL
    was made under."""
    if rec is None or not rec.get("token") or not channels_enabled():
        return False
    user = user if user is not None else owner_of(rec)
    return owner_may(user) and bound(rec, user)


def paused_reason(rec: dict, user=None) -> "str | None":
    """Why a channel the list shows doesn't answer now (for its owner)."""
    user = user if user is not None else owner_of(rec)
    if not rec.get("token"):
        return "no URL — make a new one"
    if user is not None and not getattr(user, "enabled", True):
        return "account disabled"
    if user is not None and not bound(rec, user):
        return "password changed — make a new URL"
    return None


# ── the store of this process ───────────────────────────────────────────────

_instance: "ChannelStore | None" = None
_instance_dir: "str | None" = None
_inst_lock = threading.Lock()


def get_channel_store() -> ChannelStore:
    global _instance, _instance_dir
    from soniqboom.config import get_data_dir, settings
    key = str(settings.data_dir or "")
    inst = _instance
    if inst is not None and _instance_dir == key:
        return inst
    with _inst_lock:
        if _instance is None or _instance_dir != key:
            _instance = ChannelStore(Path(get_data_dir()))
            _instance_dir = key
        return _instance


def _store_for(data_dir: Path) -> "ChannelStore | None":
    inst = _instance
    if inst is not None and inst.data_dir.resolve() == Path(data_dir).resolve():
        return inst
    if not (Path(data_dir) / FILE_NAME).exists():
        return None
    return ChannelStore(Path(data_dir))


def _stop_running(ids) -> None:
    """End the streams of these channels in this process now (their URL
    ended): a server's running channel — nothing in a CLI process."""
    if not ids:
        return
    try:
        from soniqboom.core import channel_stream
        channel_stream.stop_soon(ids)
    except Exception:                                       # noqa: BLE001
        log.debug("Channels: could not stop a running channel", exc_info=True)


def follow_password(data_dir: Path, owner: str, new_pw: str,
                    keep_session: "str | None" = None) -> int:
    """``owner``'s password changed: the URLs made by ``keep_session`` (the
    sha256 of the session that changed its own password in the web UI) are
    re-bound to ``new_pw``; every other URL of the account is revoked."""
    store = _store_for(data_dir)
    if store is None:
        return 0

    def kept(r):
        m = r.get("made") or {}
        return keep_session is not None and m.get("via") == "session" and m.get("ref") == keep_session
    if keep_session is not None:
        store.rebind(owner, kept, new_pw)
    gone = store.revoke_where(owner, lambda r: not kept(r))
    _stop_running(gone)
    if gone:
        log.info("Channels: a password change revoked %d channel URL(s)", len(gone))
    return len(gone)


def revoke_owner(data_dir: Path, owner: str, *, delete: bool = False) -> int:
    """Every URL of ``owner`` (demoted below ``CHANNEL_ROLES``) — or, with
    ``delete`` (the account deleted), every channel."""
    store = _store_for(data_dir)
    if store is None:
        return 0
    gone = store.delete_owner(owner) if delete else store.revoke_where(owner, lambda r: True)
    _stop_running(gone)
    if delete and gone:
        try:
            from soniqboom.core import channel_stream
            for cid in gone:
                channel_stream.forget(cid)          # (their shuffles go too)
        except Exception:                                   # noqa: BLE001
            pass
    if gone:
        log.info("Channels: %d channel(s) of an account %s", len(gone),
                 "deleted with it" if delete else "lost their URL with its rights")
    return len(gone)
