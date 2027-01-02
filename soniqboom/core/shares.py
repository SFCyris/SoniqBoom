# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Public share links (``/s/<token>``): the records and their file.

A share is a capability: whoever holds its link may play the items it names —
one track, one tune of a multi-tune file, several tracks or a playlist's
tracks — and nothing else, until it expires or is revoked.  Settings ›
Services › "Public share links" (``services.sharing``, off by default) turns
the feature on; ``api/shares.py`` serves the links and the management API,
``api/subsonic.py`` the Subsonic share endpoints.

A record::

    {"id": "<16 chars>",          # management id (lists, Subsonic share id)
     "token": "<43 chars>",       # the link's secret: 256 random bits, URL-safe
     "owner": "<user id>",
     "items": [{"id": "<track id>", "subsong": <wire> | None}, …],
     "kind": "track" | "tracks" | "playlist",
     "name": "<the playlist's name when it was shared>" | "",
     "description": "…", "created": <unix s>, "expires": <unix s> | None,
     "allow_download": bool, "show_owner": bool,
     "look": "retro" | "modern",  # the page's and the embed's look (LOOKS)
     "visits": int, "last_visited": <unix s> | None,
     "made": {"via": "session" | "apikey" | "app_password" | "token" | "password",
              "ref": "<sha256 of the session token | API key id>" | None,
              "pw": "<the owner's password binding then — core.users._pw_binding>"}}

``look`` came in 2.5.0: a record without it (made before) reads as
``DEFAULT_LOOK``, Retro hi-fi, as does every link a Subsonic app makes.  The
file's ``version`` stays 1: an older server reads the file as before (it drops
the field and shows every link as Retro).

The items are a SNAPSHOT taken when the share is made (a playlist's tracks
too): what the owner looked at is what is public — a track added to the
playlist later never becomes public through an old link.  An item with
``subsong`` None of a multi-tune file shares every tune of that file (the
player lists them); with a wire, that tune alone.

**Links follow the password** (as API keys do): a link answers only while
its owner's password is the one it was made under (``made.pw`` — checked at
every request, so a change made in any process ends it at once).  The change
itself also removes the links from the file (``follow_password``, called by
``UserStore.set_password`` in whatever process changed it — the server or
``soniqboom-setadm``): an account changing its own password in the web UI
keeps the links made by that very session (re-bound to the new password);
every other change (an administrator's reset, Subsonic, setadm) removes them
all.  **Demotion revokes**: an owner whose role drops below ``SHARE_ROLES``
loses every link (``revoke_owner`` from ``UserStore.update``) — a later
promotion brings nothing back.  Disabling an account only pauses its links.
Deleting an account removes them.  Links made outside the web UI (Subsonic:
an API key, the app password, token or password sign-in) expire within
``NON_WEB_TTL_MAX_S`` — never "never" (``capped_expiry``).

Persistence: ``<data dir>/shares.json`` (mode 0600), replaced with
``durable.atomic_write_bytes`` under an exclusive ``fcntl`` lock on
``shares.json.lock`` (another process — setadm — may change the file).  Each
write first takes in the file as it is on disk (``_reconcile``): a record
another process removed since this one last read the file is dropped here
too, one it added is taken in — so a revoke made elsewhere is never written
back by a later write here.  A changed file is also taken in at the next
lookup (at most once a second).  Every create / update / revoke is written
before the call returns; one whose write fails is undone (create, update) or,
a revoke, stays in force in memory and raises ``ShareWriteError``: its write
is retried every ``VISIT_FLUSH_S`` and at shutdown, but if the process ends
before one succeeds, the link answers again after the restart unless the
password / role checks above end it.  Visit counts are counted in memory
under a lock of their own (``_visit_lock``, never held across I/O) and written
at most every ``VISIT_FLUSH_S`` by a timer thread (and at shutdown,
``flush``); a crash loses at most that window of counts.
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

try:
    import fcntl
except ImportError:                     # pragma: no cover - not POSIX
    fcntl = None                        # type: ignore[assignment]

log = logging.getLogger(__name__)

FILE_NAME = "shares.json"
LOCK_NAME = "shares.json.lock"
# The roles that may create shares (Subsonic ``shareRole``).  Not configurable:
# a read-only account publishes nothing.
SHARE_ROLES = ("admin", "edit")
DEFAULT_TTL_S = 30 * 86400
MAX_TTL_S = 10 * 365 * 86400
# Links made outside the web UI (a Subsonic sign-in: an API key, the app
# password, token or password mode — credentials a client stores, some of them
# replayable from a captured URL): at most 30 days, the web UI's default, and
# never "never".
NON_WEB_TTL_MAX_S = 30 * 86400
WEB_VIAS = ("session",)
# ("rest_session": a Subsonic call signed in by the web session's cookie — an
# app channel like the others: capped, and not kept by an own password change)
MADE_VIAS = ("session", "apikey", "app_password", "token", "password", "rest_session")
MAX_ITEMS = 500
# A link's page and embed: the Retro hi-fi player (the default, and every link
# made before there was a choice or by a Subsonic app) or the desktop's Modern
# look — chosen per link in the share dialog.
LOOKS = ("retro", "modern")
DEFAULT_LOOK = "retro"
MAX_PER_USER = 1000
MAX_TOTAL = 20000
MAX_DESCRIPTION = 500
VISIT_FLUSH_S = 300.0
RECONCILE_EVERY_S = 1.0

# 32 random bytes → 43 URL-safe base64 characters (256 bits).
TOKEN_BYTES = 32
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
ID_RE = re.compile(r"[A-Za-z0-9_-]{16}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX_RE = re.compile(r"[0-9a-f]{1,64}")


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def valid_token(token: str) -> bool:
    return isinstance(token, str) and TOKEN_RE.fullmatch(token) is not None


def clean_description(text) -> str:
    s = _CTRL_RE.sub("", str(text or "")).strip()
    return s[:MAX_DESCRIPTION]


def clean_look(look) -> str:
    """A record's look: one of ``LOOKS``; anything else (missing, unknown) is
    ``DEFAULT_LOOK``."""
    return look if isinstance(look, str) and look in LOOKS else DEFAULT_LOOK


def clean_items(items) -> list[dict]:
    """``[{"id": str, "subsong": int | None}]`` from what a caller sent: a bare
    id string or ``{id, subsong}``; duplicates kept (a list may repeat a
    track), at most ``MAX_ITEMS``."""
    out: list[dict] = []
    for it in items or ():
        if isinstance(it, str):
            tid, sub = it, None
        elif isinstance(it, dict):
            tid, sub = it.get("id"), it.get("subsong")
        else:
            continue
        if not isinstance(tid, str) or not tid or len(tid) > 256:
            continue
        if isinstance(sub, bool) or not isinstance(sub, int) or sub < 0 or sub > 100_000:
            sub = None
        out.append({"id": tid, "subsong": sub})
        if len(out) >= MAX_ITEMS:
            break
    return out


def clean_made(made) -> "dict | None":
    if not isinstance(made, dict) or made.get("via") not in MADE_VIAS:
        return None
    ref, pw = made.get("ref"), made.get("pw")
    out = {"via": made["via"],
           "ref": str(ref)[:80] if isinstance(ref, str) and ref else None,
           "pw": pw if isinstance(pw, str) and _HEX_RE.fullmatch(pw) else None}
    nxt = made.get("pw_next")
    if isinstance(nxt, str) and _HEX_RE.fullmatch(nxt):
        out["pw_next"] = nxt
    return out


def is_web(made: "dict | None") -> bool:
    """Made in the web UI (a signed-in session) — or before ``made`` was
    recorded."""
    return made is None or made.get("via") in WEB_VIAS


def capped_expiry(made: "dict | None", expires: "float | None",
                  now: "float | None" = None) -> "float | None":
    """``expires`` for a link made through ``made``: as it is for the web UI;
    within ``NON_WEB_TTL_MAX_S`` (None — never — becomes the cap) for a
    Subsonic-made one."""
    if is_web(made):
        return float(expires) if expires else None
    now = time.time() if now is None else now
    cap = now + NON_WEB_TTL_MAX_S
    return cap if not expires else min(float(expires), cap)


class ShareWriteError(OSError):
    """A revoke is in force in memory but could not be written yet."""


class ShareRefused(ValueError):
    """The owner may no longer share, or the credential the link was asked
    with ended meanwhile (checked under the store lock as it is inserted)."""


class ShareLimit(ValueError):
    """Too many shares (per user or in all)."""


class _FileLock:
    """Exclusive ``fcntl.flock`` on ``shares.json.lock`` — the server and a
    CLI process (setadm) never write the file at once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.f = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "ab")
        if fcntl is not None:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            if fcntl is not None:
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        finally:
            try:
                self.f.close()
            except Exception:                               # noqa: BLE001
                pass


class ShareStore:
    """The share records of one data directory (see the module docstring).
    Every method is thread-safe; the mutating ones write the file before they
    return (call them off the event loop)."""

    def __init__(self, data_dir: Path, users=None) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FILE_NAME
        self._lock_path = self.data_dir / LOCK_NAME
        self._lock = threading.RLock()          # the records in memory
        self._write_lock = threading.Lock()     # one file write at a time (fsync outside _lock)
        self._by_id: dict[str, dict] = {}
        self._by_token: dict[str, dict] = {}
        self._dirty = False                     # memory is ahead of the file
        self._timer: "threading.Timer | None" = None
        self._timer_lock = threading.Lock()
        # Page views not yet folded into the records: id → [count, last time].
        self._visit_lock = threading.Lock()
        self._visits: dict[str, list] = {}
        # The ids the file held when this process last read or wrote it, and
        # its (size, mtime) then: what another process changed since.
        self._disk_ids: set[str] = set()
        self._disk_stamp: "tuple | None" = None
        self._checked_at = 0.0
        with _FileLock(self._lock_path):
            recs = self._read_disk(set_aside=True)
            for rec in recs or ():
                self._by_id[rec["id"]] = rec
                self._by_token[rec["token"]] = rec
            self._disk_ids = set(self._by_id)
            self._disk_stamp = self._stamp()
        self.bind_legacy(users)

    def bind_legacy(self, users=None, owner: "str | None" = None) -> int:
        """Links from before ``made`` was recorded follow the password from now
        on: bound to their owner's CURRENT password (``users``: the account
        store to read it from — default the server's), written at once.  So a
        later change ends them even if its own write fails and the process
        restarts.  ``owner``: that account's links only."""
        if users is None:
            try:
                from soniqboom.core.users import get_user_store
                users = get_user_store()
            except Exception:                               # noqa: BLE001
                return 0
        n = 0
        with self._lock:
            for rec in self._by_id.values():
                if rec.get("made") is not None or (owner is not None and rec["owner"] != owner):
                    continue
                user = users.get(rec["owner"]) if hasattr(users, "get") else None
                if user is None:
                    continue
                rec["made"] = {"via": "session", "ref": None, "pw": password_binding(user)}
                n += 1
        if n:
            try:
                self._write()
            except OSError:
                log.exception("Shares: binding %d older link(s) to their owner's password "
                              "could not be written yet — retried", n)
                self._write_later()
        return n

    # -- file ----------------------------------------------------------------
    def _stamp(self) -> "tuple | None":
        try:
            st = os.stat(self.path)
            return (st.st_size, st.st_mtime_ns, st.st_ino)
        except OSError:
            return None

    def _read_disk(self, *, set_aside: bool = False) -> "list[dict] | None":
        """The records on disk (under the file lock); None when there is no
        file or it can't be read (an unreadable one is set aside at load)."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError:
            log.exception("Shares: could not read %s", self.path)
            return None
        try:
            doc = json.loads(raw)
            recs = doc.get("shares") if isinstance(doc, dict) else None
            if not isinstance(recs, list):
                raise ValueError("no share list")
        except Exception:                                   # noqa: BLE001
            if not set_aside:
                return None
            aside = self.path.with_name(f"{FILE_NAME}.unreadable-{int(time.time())}")
            log.error("Shares: %s can't be read — kept as %s; starting with no shares",
                      self.path, aside.name)
            try:
                self.path.replace(aside)
            except OSError:
                pass
            return []
        out = []
        for r in recs:
            try:
                rec = self._normalise(r)
            except (TypeError, ValueError, OverflowError):
                rec = None                          # (one bad record: left out)
            if rec is not None:
                out.append(rec)
        return out

    @staticmethod
    def _normalise(r) -> "dict | None":
        if not isinstance(r, dict):
            return None
        sid, tok, owner = r.get("id"), r.get("token"), r.get("owner")
        if not (isinstance(sid, str) and ID_RE.fullmatch(sid) and valid_token(tok)
                and isinstance(owner, str) and owner):
            return None
        exp = r.get("expires")
        return {
            "id": sid, "token": tok, "owner": owner,
            "items": clean_items(r.get("items")),
            "kind": r.get("kind") if r.get("kind") in ("track", "tracks", "playlist") else "tracks",
            "name": clean_description(r.get("name"))[:200],
            "description": clean_description(r.get("description")),
            "created": float(r.get("created") or 0),
            "expires": float(exp) if isinstance(exp, (int, float)) and exp > 0 else None,
            "allow_download": bool(r.get("allow_download")),
            "show_owner": bool(r.get("show_owner")),
            "look": clean_look(r.get("look")),
            "visits": int(r.get("visits") or 0),
            "last_visited": (float(r["last_visited"]) if isinstance(r.get("last_visited"), (int, float))
                             else None),
            "made": clean_made(r.get("made")),
        }

    def _reconcile(self, disk: "list[dict] | None") -> None:
        """Take in what another process changed in the file since this one
        last read or wrote it (under the file lock): its removals are dropped
        here too, its additions taken in, a record it changed (re-bound to a
        new password, say) taken as it is there."""
        if disk is None:
            return
        disk_by_id = {r["id"]: r for r in disk}
        with self._lock:
            for sid in self._disk_ids - set(disk_by_id):
                rec = self._by_id.pop(sid, None)       # (removed elsewhere)
                if rec is not None:
                    self._by_token.pop(rec["token"], None)
            for sid, rec in disk_by_id.items():
                mine = self._by_id.get(sid)
                if mine is None:
                    if sid not in self._disk_ids:      # (added elsewhere)
                        self._by_id[sid] = rec
                        self._by_token[rec["token"]] = rec
                elif mine.get("made") != rec.get("made"):
                    mine["made"] = rec.get("made")     # (re-bound or revoked-by-binding there)
            self._disk_ids = set(disk_by_id)

    def take_in(self, *, force: bool = False) -> None:
        """The file changed on disk (another process): take it in.  Cheap when
        it didn't (one stat, at most every ``RECONCILE_EVERY_S``)."""
        now = time.monotonic()
        if not force and now - self._checked_at < RECONCILE_EVERY_S:
            return
        self._checked_at = now
        if self._stamp() == self._disk_stamp and not force:
            return
        # (never waits behind a write of this process — the event loop calls
        # this; that write takes the file in itself)
        if not self._write_lock.acquire(blocking=force):
            return
        try:
            with _FileLock(self._lock_path):
                self._reconcile(self._read_disk())
                self._disk_stamp = self._stamp()
        finally:
            self._write_lock.release()

    def _write(self) -> None:
        """The whole file as memory has it now, merged with the file's own
        changes (``_reconcile``) under the file lock.  Writers in this process
        take turns (``_write_lock``), each snapshotting memory after its turn
        came; the fsync runs outside ``_lock`` (a page view never waits)."""
        with self._write_lock, _FileLock(self._lock_path):
            if self._stamp() != self._disk_stamp:
                self._reconcile(self._read_disk())
            self._fold_visits()
            with self._lock:
                recs = list(self._by_id.values())
                body = json.dumps({"version": 1, "shares": recs},
                                  separators=(",", ":")).encode("utf-8")
                ids = {r["id"] for r in recs}
                self._dirty = False
            try:
                atomic_write_bytes(self.path, body, mode=0o600)
            except BaseException:
                with self._lock:
                    self._dirty = True
                raise
            self._disk_ids = ids
            self._disk_stamp = self._stamp()

    def _fold_visits(self) -> None:
        """The page views counted since the last write go into the records."""
        with self._visit_lock:
            pending, self._visits = self._visits, {}
        if not pending:
            return
        with self._lock:
            for sid, (n, at) in pending.items():
                rec = self._by_id.get(sid)
                if rec is not None:
                    rec["visits"] = int(rec.get("visits") or 0) + n
                    rec["last_visited"] = at
            self._dirty = True

    def _schedule(self) -> None:
        with self._timer_lock:
            if self._timer is None:
                t = threading.Timer(VISIT_FLUSH_S, self.flush)
                t.daemon = True
                self._timer = t
                t.start()

    def _write_later(self) -> None:
        """Memory is ahead of the file: written within ``VISIT_FLUSH_S``."""
        with self._lock:
            self._dirty = True
        self._schedule()

    def flush(self) -> None:
        """Write what memory has that the file hasn't (visit counts; a revoke
        whose write failed) — the timer thread, and shutdown."""
        with self._timer_lock:
            self._timer = None
        self._fold_visits()
        with self._lock:
            if not self._dirty:
                return
        try:
            self._write()
        except OSError:
            log.exception("Shares: could not write %s — trying again later", self.path)
            self._write_later()

    # -- reads ---------------------------------------------------------------
    def by_token(self, token: str) -> "dict | None":
        if not valid_token(token):
            return None
        try:
            self.take_in()
        except OSError:
            log.debug("Shares: could not take in %s", self.path, exc_info=True)
        return self._by_token.get(token)

    def get(self, share_id: str) -> "dict | None":
        return self._by_id.get(share_id) if isinstance(share_id, str) else None

    def _with_visits(self, rec: dict) -> dict:
        out = dict(rec)
        p = self._visits.get(rec["id"])
        if p is not None:
            out["visits"] = int(out.get("visits") or 0) + p[0]
            out["last_visited"] = p[1]
        return out

    def list_for(self, owner: str) -> list[dict]:
        with self._lock:
            return sorted((self._with_visits(r) for r in self._by_id.values()
                           if r["owner"] == owner), key=lambda r: -r["created"])

    def list_all(self) -> list[dict]:
        with self._lock:
            return sorted((self._with_visits(r) for r in self._by_id.values()),
                          key=lambda r: -r["created"])

    # -- writes --------------------------------------------------------------
    def create(self, owner: str, items: list[dict], *, kind: str = "tracks",
               name: str = "", description: str = "", expires: "float | None" = None,
               allow_download: bool = False, show_owner: bool = False,
               made: "dict | None" = None, look: str = DEFAULT_LOOK) -> dict:
        items = clean_items(items)
        if not items:
            raise ValueError("Nothing to share.")
        made = clean_made(made)
        with self._lock:
            # (under the store lock: a demotion's or a password change's
            # revoke of this owner's links runs under it too — a link is either
            # in before it, and revoked, or refused here)
            why = refusal(owner, made)
            if why:
                raise ShareRefused(why)
            if len(self._by_id) >= MAX_TOTAL:
                raise ShareLimit("This server holds as many share links as it can — "
                                 "revoke some first.")
            if sum(1 for r in self._by_id.values() if r["owner"] == owner) >= MAX_PER_USER:
                raise ShareLimit(f"You have {MAX_PER_USER} share links — revoke some first.")
            sid = secrets.token_urlsafe(12)[:16]
            while sid in self._by_id or not ID_RE.fullmatch(sid):
                sid = secrets.token_urlsafe(12)[:16]
            tok = new_token()
            while tok in self._by_token:                    # (never, at 256 bits)
                tok = new_token()
            rec = {
                "id": sid, "token": tok, "owner": owner, "items": items,
                "kind": kind if kind in ("track", "tracks", "playlist") else "tracks",
                "name": clean_description(name)[:200],
                "description": clean_description(description),
                "created": time.time(),
                "expires": capped_expiry(made, expires),
                "allow_download": bool(allow_download), "show_owner": bool(show_owner),
                "look": clean_look(look),
                "visits": 0, "last_visited": None, "made": made,
            }
            self._by_id[sid] = rec
            self._by_token[tok] = rec
        try:
            self._write()
        except BaseException:
            with self._lock:
                self._by_id.pop(sid, None)
                self._by_token.pop(tok, None)
            raise
        return dict(rec)

    _UPDATABLE = ("description", "expires", "allow_download", "show_owner", "look")

    def update(self, share_id: str, *, via: "dict | None" = None, **fields) -> "dict | None":
        """Change a record's description / expiry / download / owner line /
        look.
        An expiry is capped (``capped_expiry``) when the link was made — or
        is changed now (``via``) — outside the web UI."""
        with self._lock:
            rec = self._by_id.get(share_id)
            if rec is None:
                return None
            old = dict(rec)
            for k, v in fields.items():
                if k not in self._UPDATABLE:
                    continue
                if k == "description":
                    rec[k] = clean_description(v)
                elif k == "expires":
                    exp = capped_expiry(rec.get("made"), v)
                    rec[k] = capped_expiry(clean_made(via), exp)
                elif k == "look":
                    rec[k] = clean_look(v)
                else:
                    rec[k] = bool(v)
        try:
            self._write()
        except BaseException:
            with self._lock:
                rec.clear()
                rec.update(old)
            raise
        return dict(rec)

    def _persist_removal(self) -> None:
        """A revoke is in force once memory dropped the record.  Its write is
        made before the caller is answered; one that fails is retried
        (``_write_later``) and reported (``ShareWriteError``)."""
        try:
            self._write()
        except OSError as exc:
            log.exception("Shares: a revoke could not be written to %s yet — the link is "
                          "stopped now; trying the write again", self.path)
            self._write_later()
            raise ShareWriteError(
                "The link is stopped now, but the change could not be saved yet "
                f"({exc.strerror or exc}); it is retried — if the server stops before "
                "that, the link works again after the restart.") from exc

    def _drop(self, recs: list[dict]) -> None:
        with self._lock:
            for r in recs:
                self._by_id.pop(r["id"], None)
                self._by_token.pop(r["token"], None)

    def delete(self, share_id: str) -> bool:
        """Revoke: the link answers 404 from this moment on (the record leaves
        memory before the file is written)."""
        with self._lock:
            rec = self._by_id.get(share_id)
            if rec is None:
                return False
            self._drop([rec])
        self._persist_removal()
        return True

    def delete_owner(self, owner: str, *, keep=None) -> int:
        """Revoke every link of ``owner`` (``keep(rec)`` True: kept).  The
        file is taken in first, so links another process made are revoked
        too."""
        try:
            self.take_in(force=True)
        except OSError:
            log.debug("Shares: could not take in %s", self.path, exc_info=True)
        with self._lock:
            gone = [r for r in self._by_id.values()
                    if r["owner"] == owner and not (keep is not None and keep(r))]
            self._drop(gone)
        if gone:
            self._persist_removal()
        return len(gone)

    def rebind(self, owner: str, keep, new_pw: str, *, write: bool = True) -> int:
        """The kept links of ``owner`` (``keep(rec)``) follow a new password."""
        with self._lock:
            hit = [r for r in self._by_id.values() if r["owner"] == owner and keep(r)]
            for r in hit:
                m = dict(r.get("made") or {"via": "session", "ref": None})
                m.pop("pw_next", None)
                m["pw"] = new_pw
                r["made"] = m
        if hit and write:
            self._write()
        return len(hit)

    def prepare_keep(self, owner: str, keep, new_pw: str) -> int:
        """Before a password change: the links ``keep`` names stay valid under
        the new password too (``made.pw_next``, as a kept session's
        ``pw_next``) — no gap between the new hash and ``rebind``.  Memory
        only."""
        with self._lock:
            hit = [r for r in self._by_id.values() if r["owner"] == owner and keep(r)]
            for r in hit:
                r["made"] = {**(r.get("made") or {"via": "session", "ref": None, "pw": None}),
                             "pw_next": new_pw}
        return len(hit)

    def drop_where(self, owner: str, pred) -> list[dict]:
        """Remove ``owner``'s records ``pred`` names from memory (the caller
        writes)."""
        try:
            self.take_in(force=True)
        except OSError:
            log.debug("Shares: could not take in %s", self.path, exc_info=True)
        with self._lock:
            gone = [r for r in self._by_id.values() if r["owner"] == owner and pred(r)]
            self._drop(gone)
        return gone

    def note_visit(self, rec: dict) -> None:
        """A page view of ``rec``: counted now, written within
        ``VISIT_FLUSH_S``."""
        sid = rec.get("id")
        if sid not in self._by_id:
            return
        with self._visit_lock:
            p = self._visits.get(sid)
            if p is None:
                self._visits[sid] = [1, time.time()]
            else:
                p[0] += 1
                p[1] = time.time()
        self._schedule()


def expired(rec: dict, now: "float | None" = None) -> bool:
    exp = rec.get("expires")
    return bool(exp) and (now if now is not None else time.time()) >= exp


def owner_may_share(user) -> bool:
    return bool(user is not None and getattr(user, "enabled", False)
                and getattr(user, "role", None) in SHARE_ROLES)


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
    """Was ``rec`` made under ``user``'s current password (or is it kept
    across the change being made — ``pw_next``)?  (A record from before
    ``made`` was kept, not yet bound by ``bind_legacy``: True.)"""
    m = rec.get("made") or {}
    pw = m.get("pw")
    if pw is None:
        return True
    cur = password_binding(user)
    return pw == cur or m.get("pw_next") == cur


def refusal(owner: str, made: "dict | None") -> "str | None":
    """Why a link for ``owner`` made through ``made`` can't be stored now:
    the owner may not share, or the credential it was asked with is gone or
    was made under another password (``made.pw``).  None: fine.  Without an
    account store (a CLI process) nothing is checked."""
    try:
        from soniqboom.core.users import get_user_store
        users = get_user_store()
    except Exception:                                       # noqa: BLE001
        return None
    user = users.get(owner)
    if not owner_may_share(user):
        return "Your account can't create share links."
    if made is None:
        return None
    if made.get("pw") is not None and made["pw"] != password_binding(user):
        return "Your password changed meanwhile — sign in again to share."
    via, ref = made.get("via"), made.get("ref")
    if via in ("session", "rest_session") and ref:
        if getattr(users, "session_pw", lambda h, u: True)(ref, owner) is None:
            return "Your session ended meanwhile — sign in again to share."
    elif via == "apikey" and ref:
        if not getattr(users, "api_key_alive", lambda u, k: True)(owner, ref):
            return "That API key was revoked."
    elif via == "app_password":
        if not getattr(users, "app_password_live", lambda u: True)(owner):
            return "The Subsonic app password was removed or replaced."
    return None


def live(rec: "dict | None") -> bool:
    """Does ``rec`` still answer (not revoked; its owner exists, is enabled,
    may share, and has the password it was made under)?  Expiry is told apart
    by the caller (410, not 404)."""
    if rec is None:
        return False
    user = owner_of(rec)
    return owner_may_share(user) and bound(rec, user)


def paused_reason(rec: dict, user=None) -> "str | None":
    """Why a link the lists show doesn't play now, for its owner and admins."""
    user = user if user is not None else owner_of(rec)
    if user is not None and not getattr(user, "enabled", True):
        return "account disabled"
    return None


def sharing_enabled() -> bool:
    """Settings › Services › Public share links (read at every request: the
    switch takes effect at once)."""
    from soniqboom.config import _CONF_PATH, _load_conf
    try:
        val = (_load_conf(_CONF_PATH).get("services") or {}).get("sharing")
    except Exception:                                       # noqa: BLE001
        return False
    return bool(val) if val is not None else False


_instance: "ShareStore | None" = None
_instance_dir: "str | None" = None
_inst_lock = threading.Lock()


def get_share_store() -> ShareStore:
    """The store of the current data directory (made again when it changed —
    tests point the data dir elsewhere)."""
    global _instance, _instance_dir
    from soniqboom.config import get_data_dir, settings
    key = str(settings.data_dir or "")
    inst = _instance
    if inst is not None and _instance_dir == key:
        return inst
    with _inst_lock:
        if _instance is None or _instance_dir != key:
            if _instance is not None:
                _instance.flush()
            _instance = ShareStore(Path(get_data_dir()))
            _instance_dir = key
        return _instance


def _store_for(data_dir: Path, users=None) -> "ShareStore | None":
    """This process's store when it serves ``data_dir``, else one made for
    the call (a CLI process: setadm) — None when the folder has no share file
    (nothing to revoke; nothing is created)."""
    inst = _instance
    if inst is not None and inst.data_dir.resolve() == Path(data_dir).resolve():
        return inst
    if not (Path(data_dir) / FILE_NAME).exists():
        return None
    return ShareStore(Path(data_dir), users)


def _keeper(keep_session: "str | None"):
    def keep(r: dict) -> bool:
        m = r.get("made") or {}
        return (keep_session is not None and m.get("via") == "session"
                and m.get("ref") == keep_session)
    return keep


def prepare_password(data_dir: Path, owner: str, old_pw: str, new_pw: str,
                     keep_session: "str | None" = None, users=None) -> None:
    """Called by ``UserStore.set_password`` BEFORE the new hash is set: the
    account's links from before ``made`` was kept are bound to the OLD
    password and written (``bind_legacy`` — a failed revoke write later can't
    bring them back unbound), and the links the own change keeps are made
    valid under the new password too (``prepare_keep``)."""
    store = _store_for(data_dir, users)
    if store is None:
        return
    store.bind_legacy(users, owner)
    if keep_session is not None:
        store.prepare_keep(owner, _keeper(keep_session), new_pw)


def follow_password(data_dir: Path, owner: str, new_pw: str,
                    keep_session: "str | None" = None) -> int:
    """``owner``'s password changed (in this process — the server or setadm):
    revoke the links made through what the change ended.  ``keep_session``
    (the sha256 of the session that changed its own password in the web UI):
    the links that session made are kept, re-bound to ``new_pw``; with None
    (an administrator's reset, Subsonic, setadm) every link goes.  Removal
    and rebinding happen in memory together, then one write — a write that
    fails is retried (``ShareWriteError``) and the kept links stay kept."""
    store = _store_for(data_dir)
    if store is None:
        return 0
    keep = _keeper(keep_session)
    gone = store.drop_where(owner, lambda r: not keep(r))
    if keep_session is not None:
        store.rebind(owner, keep, new_pw, write=False)
    store._persist_removal()
    if gone:
        log.info("Shares: a password change revoked %d share link(s)", len(gone))
    return len(gone)


def revoke_made(data_dir: Path, owner: str, via: str, ref: "str | None" = None) -> int:
    """The links of ``owner`` made through a credential that just ended: an
    API key (``via`` "apikey", ``ref`` its id) or the Subsonic app password
    ("app_password") — links follow the credential they were made with."""
    store = _store_for(data_dir)
    if store is None:
        return 0

    def made_by(r: dict) -> bool:
        m = r.get("made") or {}
        return m.get("via") == via and (ref is None or m.get("ref") == ref)
    gone = store.drop_where(owner, made_by)
    if gone:
        store._persist_removal()
        log.info("Shares: %d share link(s) revoked with the credential they were made with",
                 len(gone))
    return len(gone)


def revoke_owner(data_dir: Path, owner: str) -> int:
    """Every link of ``owner`` (demoted below ``SHARE_ROLES``, deleted)."""
    store = _store_for(data_dir)
    n = store.delete_owner(owner) if store is not None else 0
    if n:
        log.info("Shares: %d share link(s) revoked with the account's sharing rights", n)
    return n


def flush() -> None:
    if _instance is not None:
        _instance.flush()
