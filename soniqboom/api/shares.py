# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Public share links: the management API and the public pages.

``router`` (mounted under ``/api``, behind the session gate and its
same-origin rule like the rest of ``/api``):

    GET    /api/shares            the caller's shares (``?all=1``: an admin's
                                  view of everyone's, with the owner's name)
    POST   /api/shares            make one: ``items`` (track ids or
                                  ``{id, subsong}``) or ``playlist_id``;
                                  ``description``, ``expires_in`` (seconds,
                                  0 = never; default 30 days),
                                  ``allow_download``, ``show_owner``,
                                  ``look`` (``retro`` — the default — or
                                  ``modern``)
    PATCH  /api/shares/{id}       change description / expiry / download /
                                  owner line / look (the owner or an admin)
    DELETE /api/shares/{id}       revoke (the owner or an admin)

``public`` (no prefix) — the ONLY routes a visitor without an account
reaches, all under ``/s/<token>``:

    /s/<token>                 the share page (a small player in the link's
                               look: Retro hi-fi or Modern)
    /s/<token>/embed           the same player made to sit in an <iframe>
    /s/<token>/data            the items' public fields (JSON)
    /s/<token>/stream/<i>      item i's audio (``?tune=<wire>``: a tune of a
                               multi-tune item shared whole)
    /s/<token>/cover/<i>       item i's cover (``?size=sm|lg``)
    /s/<token>/download/<i>    item i's original file (only with "allow
                               download")
    /s/<token>/oembed          oEmbed (JSON, type "rich": the embed iframe)

Every one answers 404 while sharing is off (``services.sharing``) and for an
unknown / revoked token or one whose owner may no longer share; 410 once it
expired.  What leaves: title, artist, album, composer, year, duration, the
format label and file suffix (the medium the player draws), the tunes of a
multi-tune item, the cover — never a path, a library id, another track, or
an account name unless the owner chose "show my name".  Streams go through
the stream route's own pipeline (renders, transcodes, Range) for the share's
own items only: the item's track id comes from the record, never from the
request, and the inner request carries none of the visitor's query, cookies
or credentials.  Response headers are an allowlist.

Limits per client address (``core.users.client_key``: an IPv6 /64 is one
client; behind a reverse proxy uvicorn's ``FORWARDED_ALLOW_IPS`` must name
it, as for the sign-in lockout): ``REQ_PER_MIN`` requests a minute on these
routes, ``PAGES_PER_MIN`` page views, ``STREAMS_PER_CLIENT`` audio / download
bodies open at once and ``STREAMS_TOTAL`` for all visitors — beyond them 429
with ``Retry-After``.  Renders share the server's render slots and its
conversion cache with every other listener (one render per tune, however many
visitors).  A revoke or an expiry also ends a body being sent.
"""
from __future__ import annotations

import collections
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from soniqboom.api.users import require_admin, require_user
from soniqboom.core import shares as _sh
from soniqboom.models.user import User

log = logging.getLogger(__name__)

router = APIRouter(tags=["shares"])
public = APIRouter(tags=["shares-public"], include_in_schema=False)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

REQ_PER_MIN = 300
PAGES_PER_MIN = 30
# For every visitor together: requests and page views a minute, bodies open
# at once — checked FIRST, before a client's key enters its table.
GLOBAL_REQ_PER_MIN = 3000
GLOBAL_PAGES_PER_MIN = 300
STREAMS_TOTAL = 16
# A client (an IPv4 address, an IPv6 /64): bodies open at once — 2, and 1 once
# half the global bodies are open — so a handful of clients never hold them
# all.  A network (an IPv6 /48, where one party can rotate through 65,536
# /64s): WIDE_REQ_PER_MIN requests a minute and WIDE_STREAMS bodies.
STREAMS_PER_CLIENT = 2
WIDE_REQ_PER_MIN = 600
WIDE_STREAMS = 4
_MAX_CLIENT_KEYS = 5_000
# An anonymous body must be READ: below MIN_READ_BPS on average (counted
# after READ_GRACE_S) it is ended — a trickle reader can't hold a slot by
# reading a byte now and then (STALL_S alone ends only a reader that stops).
MIN_READ_BPS = 4096
READ_GRACE_S = 30.0
# A body being sent looks again this often whether its share still answers.
LIVE_CHECK_S = 1.0
# A visitor that stops reading holds its body slot at most this long (then the
# body is ended — a browser asks again with a Range when it resumes); a body
# is sent for at most twice the item's length plus BODY_SLACK_S (BODY_MIN_S at
# least, BODY_MAX_S at most; a download: DOWNLOAD_MAX_S).
STALL_S = 15.0
BODY_SLACK_S = 300.0
BODY_MIN_S = 600.0
BODY_MAX_S = 4 * 3600.0
DOWNLOAD_MAX_S = 1800.0
# The public fields of a share (``/data``, the page) are kept this long.
PAYLOAD_TTL_S = 15.0


def body_lifetime(duration: "float | None") -> float:
    d = float(duration or 0)
    return max(BODY_MIN_S, min(BODY_MAX_S, 2 * d + BODY_SLACK_S)) if d > 0 else BODY_MIN_S * 3


# ── Limits ──────────────────────────────────────────────────────────────────

class _Window:
    """At most ``limit`` hits per ``span`` seconds per key (sliding)."""

    def __init__(self, limit: int, span: float = 60.0) -> None:
        self.limit, self.span = limit, span
        self._hits: "collections.OrderedDict[str, collections.deque]" = collections.OrderedDict()
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                if len(self._hits) >= _MAX_CLIENT_KEYS and not self._evict_idle(now):
                    return False        # (full of active clients: a flood of new keys
                    #                      never resets the budget of one in use)
                q = self._hits[key] = collections.deque()
            else:
                self._hits.move_to_end(key)
            while q and q[0] <= now - self.span:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def _evict_idle(self, now: float) -> bool:
        """Forget the least recently seen keys with no hit left in the window
        (up to a few); False when the oldest ones are all still counting."""
        freed = False
        for k in list(self._hits)[:32]:
            q = self._hits[k]
            while q and q[0] <= now - self.span:
                q.popleft()
            if not q:
                del self._hits[k]
                freed = True
        return freed

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class _Bodies:
    """Audio / download bodies open at once: in all, per network (``wide``:
    an IPv6 /48) and per client — a client's share shrinks to one body once
    half of all are open."""

    def __init__(self) -> None:
        self._per: dict[str, int] = {}
        self._wide: dict[str, int] = {}
        self._total = 0
        self._lock = threading.Lock()

    def take(self, key: str, wide: "str | None" = None) -> bool:
        with self._lock:
            per_cap = STREAMS_PER_CLIENT if self._total < STREAMS_TOTAL // 2 else 1
            if (self._total >= STREAMS_TOTAL or self._per.get(key, 0) >= per_cap
                    or (wide and self._wide.get(wide, 0) >= WIDE_STREAMS)):
                return False
            self._per[key] = self._per.get(key, 0) + 1
            if wide:
                self._wide[wide] = self._wide.get(wide, 0) + 1
            self._total += 1
            return True

    def give(self, key: str, wide: "str | None" = None) -> None:
        with self._lock:
            for table, k in ((self._per, key), (self._wide, wide)):
                if not k:
                    continue
                n = table.get(k, 0)
                if n <= 1:
                    table.pop(k, None)
                else:
                    table[k] = n - 1
            self._total = max(0, self._total - 1)

    def open(self, key: "str | None" = None) -> int:
        with self._lock:
            return self._total if key is None else self._per.get(key, 0)


_requests = _Window(REQ_PER_MIN)
_pages = _Window(PAGES_PER_MIN)
_all_requests = _Window(GLOBAL_REQ_PER_MIN)
_wide_requests = _Window(WIDE_REQ_PER_MIN)
_all_pages = _Window(GLOBAL_PAGES_PER_MIN)
_bodies = _Bodies()


def _client(request: Request) -> str:
    from soniqboom.core.users import client_key
    host = request.client.host if request.client else ""
    return client_key(host)


def _wide(request: Request) -> "str | None":
    """An IPv6 client's /48 (one party's network), None for IPv4 (its address
    is the client already)."""
    import ipaddress
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version != 6 or ip.ipv4_mapped is not None:
        return None
    return str(ipaddress.ip_network(f"{ip}/48", strict=False))


def _too_many(what: str = "requests") -> HTTPException:
    return HTTPException(429, f"Too many {what} — try again in a moment.",
                         headers={"Retry-After": "10"})


# ── Resolving a link ────────────────────────────────────────────────────────

def _not_found() -> HTTPException:
    return HTTPException(404, "This share link doesn't exist or was revoked.")


def _gone() -> HTTPException:
    return HTTPException(410, "This share link has expired.")


def _resolve(token: str, request: Request, *, page: bool = False) -> dict:
    """The live record behind ``token`` — or the HTTP error a visitor gets:
    404 (sharing off, unknown, revoked, owner can't share), 410 (expired),
    429 (limits)."""
    if not _sh.sharing_enabled():
        raise HTTPException(404, "Not found")
    # (all visitors first, then the network, then the client: a key enters a
    # table only once the wider budgets let the request through)
    if not _all_requests.hit("*") or (page and not _all_pages.hit("*")):
        raise _too_many()
    wide = _wide(request)
    if wide and not _wide_requests.hit(wide):
        raise _too_many()
    key = _client(request)
    if not _requests.hit(key) or (page and not _pages.hit(key)):
        raise _too_many()
    rec = _sh.get_share_store().by_token(token)
    if not _sh.live(rec):
        raise _not_found()
    if _sh.expired(rec):
        raise _gone()
    # The link plays what its owner's account sees NOW (library access,
    # core/access.py): a track taken away from it is as one gone from the
    # library — for every read of this request, the stream included.
    from soniqboom.core import access as _access
    owner = _sh.owner_of(rec)
    if owner is None:                   # (gone since ``live``: fail closed)
        raise _not_found()
    _access.bind_user(owner)
    return rec


def _still_live(token: str, download: bool = False) -> bool:
    """For a body being sent: revoked, expired or sharing switched off ends it
    — and for a download, "allow download" turned off."""
    if not _sh.sharing_enabled():
        return False
    rec = _sh.get_share_store().by_token(token)
    return (_sh.live(rec) and not _sh.expired(rec)
            and (not download or bool(rec.get("allow_download"))))


_INDEX_RE = re.compile(r"\d{1,6}")


def _item(rec: dict, idx: str) -> dict:
    """Item ``idx`` (decimal digits, from the URL) of ``rec`` — 404 for
    anything else: the record is the only source of what plays."""
    items = rec.get("items") or []
    if not (isinstance(idx, str) and _INDEX_RE.fullmatch(idx)) or int(idx) >= len(items):
        raise HTTPException(404, "No such item in this share.")
    return items[int(idx)]


def _track_row(track_id: str) -> "dict | None":
    """The store's row of ``track_id`` — None for a track the library doesn't
    hold or (library access, core/access.py) the current account doesn't
    see: the creator at creation, the owner while a link is served."""
    from soniqboom.core import access as _access
    from soniqboom.core.store import get_store
    store = get_store()
    row = store.get_track(track_id)
    return row if row is not None and _access.allows_track(row, store) else None


# ── The public fields ───────────────────────────────────────────────────────

_EXT_RE = re.compile(r"\.([A-Za-z0-9]{1,8})$")
# Of a track's genres only what draws its medium (np_medium.js: an Amiga
# module played by uade) is told — the genre list is not part of a share.
_MEDIUM_GENRES = ("Amiga", "Module")


def _ext(row: dict) -> str:
    raw = str(row.get("path") or "").split("::")[-1]
    m = _EXT_RE.search(raw)
    return m.group(1).lower() if m else ""


def _tune_list(row: dict) -> list[dict]:
    """Every tune of a multi-tune file in tune order: its wire (what
    ``?tune=`` takes), its number and its own length (0: unknown)."""
    from soniqboom.core import subsonic_index as sx
    cnt = row.get("subsongs")
    if not isinstance(cnt, int) or cnt <= 1:
        return []
    s = sx.start_index(row)
    out = []
    for k in range(min(cnt, 256)):
        wire = 0 if k == s else (s if (s and k == 0) else k)
        dur = sx.tune_length(row, k) or (sx.default_duration(row) if k == s else 0.0)
        out.append({"wire": wire, "n": k + 1, "duration": round(float(dur or 0), 2)})
    return out


def _public_item(idx: int, it: dict) -> dict:
    row = _track_row(it["id"])
    if not row:
        return {"i": idx, "available": False, "download": False, "title": "Not available", "artist": "",
                "album": "", "composer": "", "year": None, "duration": 0, "format": "",
                "ext": "", "genre": [], "tune": None, "tunes": []}
    from soniqboom.core import subsonic_index as sx
    title = str(row.get("title") or "") or "Untitled"
    wire = it.get("subsong")
    cnt = row.get("subsongs") if isinstance(row.get("subsongs"), int) else 0
    tune = None
    tunes: list[dict] = []
    if wire is not None and cnt > 1 and 0 <= wire < cnt:
        tune = sx.wire_tune(row, wire) + 1
        dur = sx.wire_length(row, wire) or (sx.default_duration(row) if wire == 0 else 0.0)
        title = f"{title} (Tune {tune}/{cnt})"
    else:
        dur = sx.default_duration(row)
        tunes = _tune_list(row) if wire is None else []
    genre = row.get("genre") if isinstance(row.get("genre"), list) else []
    year = row.get("year")
    return {
        "i": idx, "available": True,
        "title": title,
        "download": _downloadable(it, row),
        "artist": str(row.get("artist") or ""),
        "album": str(row.get("album") or ""),
        "composer": str(row.get("composer") or ""),
        "year": year if isinstance(year, int) and not isinstance(year, bool) else None,
        "duration": round(float(dur or 0), 2),
        "format": str(row.get("format") or ""),
        "ext": _ext(row),
        "genre": [g for g in _MEDIUM_GENRES if g in genre] if all(
            g in genre for g in _MEDIUM_GENRES) else [],
        "tune": tune,
        "tunes": tunes,
    }


def _downloadable(item: dict, row: dict) -> bool:
    """The original file may go out for this item: not for one tune of a
    file (the file holds the other tunes too) — only a file known to hold
    one tune counts as the tune itself."""
    return item.get("subsong") is None or row.get("subsongs") == 1


def _owner_name(rec: dict) -> "str | None":
    if not rec.get("show_owner"):
        return None
    u = _sh.owner_of(rec)
    if u is None:
        return None
    return (getattr(u, "display_name", None) or u.username or "")[:64] or None


def _share_title(rec: dict, items: list[dict]) -> str:
    if rec.get("kind") == "playlist" and rec.get("name"):
        return rec["name"]
    if len(items) == 1:
        return items[0]["title"]
    return f"{len(items)} tracks"


_payload_memo: "dict[str, tuple[float, tuple, dict]]" = {}


def _public_payload(rec: dict) -> dict:
    """``_build_payload`` kept ``PAYLOAD_TTL_S`` per share, made again at once
    when the record changes (its fields are the memo's key)."""
    from soniqboom.core import access as _access
    sig = (rec.get("description"), rec.get("expires"), rec.get("allow_download"),
           rec.get("show_owner"), rec.get("name"),
           _access.token())         # (what the owner's account sees: core/access.py)
    now = time.monotonic()
    hit = _payload_memo.get(rec["id"])
    if hit is not None and hit[1] == sig and now - hit[0] < PAYLOAD_TTL_S:
        return hit[2]
    out = _build_payload(rec)
    if len(_payload_memo) > 2000:
        _payload_memo.clear()
    _payload_memo[rec["id"]] = (now, sig, out)
    return out


def _item_seconds(item: dict, row: dict) -> float:
    from soniqboom.core import subsonic_index as sx
    w = item.get("subsong")
    if w:
        return sx.wire_length(row, w) or float(row.get("duration") or 0)
    return float(row.get("duration") or 0)


def _build_payload(rec: dict) -> dict:
    items = [_public_item(i, it) for i, it in enumerate(rec.get("items") or [])]
    return {
        "title": _share_title(rec, items),
        "description": rec.get("description") or "",
        "kind": rec.get("kind"),
        "shared_by": _owner_name(rec),
        "expires": rec.get("expires"),
        "allow_download": bool(rec.get("allow_download")),
        "items": items if rec.get("allow_download") else [
            {**it, "download": False} for it in items],
    }


# ── Base URL ────────────────────────────────────────────────────────────────

_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def valid_host(host: str) -> bool:
    """``host[:port]`` as a Host header may carry it: a hostname (RFC 1123
    labels, 253 characters at most), an IPv4 address or a bracketed IPv6
    literal, and a port 1–65535."""
    import ipaddress
    if not host or len(host) > 260:
        return False
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        name, rest = host[1:end], host[end + 1:]
        try:
            if ipaddress.ip_address(name).version != 6:
                return False
        except ValueError:
            return False
        port = rest[1:] if rest.startswith(":") else (None if not rest else "x")
    else:
        name, sep, port = host.rpartition(":")
        if not sep:
            name, port = host, None
        if len(name) > 253 or not all(_LABEL_RE.fullmatch(p) for p in name.split(".")):
            return False
        if name.replace(".", "").isdigit():
            try:
                ipaddress.IPv4Address(name)
            except ValueError:
                return False
    if port is not None:
        if not (port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535):
            return False
    return True
_BASE_RE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~\-/]*)?")


def external_base() -> str:
    """The external address in use, without a trailing slash: ``share_base_url``
    in SoniqBoom.conf, while Settings › Services › External access is on
    (``external_access``) and it is a valid http(s) address; else ""."""
    try:
        from soniqboom.config import _CONF_PATH, _load_conf
        conf = _load_conf(_CONF_PATH)
        base = str(conf.get("share_base_url") or "").strip()
    except Exception:                                       # noqa: BLE001
        return ""
    if conf.get("external_access") is False or not _BASE_RE.fullmatch(base):
        return ""
    return base.rstrip("/")


def public_base(request: Request) -> str:
    """The address share links start with: the external address when one is in
    use (``external_base``), else this request's own ``Host`` (validated as
    host[:port]) and scheme.  ``X-Forwarded-Host`` is never read (any client
    can send it); the scheme is the one uvicorn settled — it applies
    ``X-Forwarded-Proto`` only from a trusted proxy (``FORWARDED_ALLOW_IPS``).
    A proxy that changes the Host header needs ``share_base_url``."""
    base = external_base()
    if base:
        return base
    scheme = "https" if request.url.scheme in ("https", "wss") else "http"
    host = (request.headers.get("host") or "").strip()
    if not valid_host(host):
        srv = request.scope.get("server")
        host = f"{srv[0]}:{srv[1]}" if srv and srv[0] else "localhost"
        if not valid_host(host):
            host = "localhost"
    return f"{scheme}://{host}"


def share_url(request: Request, rec: dict, base: "str | None" = None) -> str:
    return f"{base or public_base(request)}/s/{rec['token']}"


# ── Management API (/api/shares) ────────────────────────────────────────────

def _require_on() -> None:
    if not _sh.sharing_enabled():
        raise HTTPException(404, "Sharing is turned off on this server.")


def _require_sharer(user: User) -> None:
    if not _sh.owner_may_share(user):
        raise HTTPException(403, "Your account can't create share links.")


def _first_title(rec: dict) -> str:
    items = rec.get("items") or []
    if rec.get("kind") == "playlist" and rec.get("name"):
        return rec["name"]
    if not items:
        return ""
    row = _track_row(items[0]["id"]) or {}
    t = str(row.get("title") or "") or "Untitled"
    return t if len(items) == 1 else f"{t} + {len(items) - 1} more"


def mgmt_record(request: Request, rec: dict, *, with_owner: bool = False,
                base: "str | None" = None) -> dict:
    out = {
        "id": rec["id"], "url": share_url(request, rec, base),
        "title": _first_title(rec), "kind": rec.get("kind"),
        "description": rec.get("description") or "",
        "items": len(rec.get("items") or []),
        "created": rec.get("created"), "expires": rec.get("expires"),
        "expired": _sh.expired(rec),
        "allow_download": bool(rec.get("allow_download")),
        "show_owner": bool(rec.get("show_owner")),
        "look": _sh.clean_look(rec.get("look")),
        "visits": int(rec.get("visits") or 0), "last_visited": rec.get("last_visited"),
        # (made in the web UI, or by a Subsonic app — capped expiry)
        "via": ((rec.get("made") or {}).get("via") or "session"),
    }
    u = _sh.owner_of(rec)
    # A link that doesn't play now although it isn't revoked: its owner's
    # account is disabled (enabling it brings the link back).
    out["paused"] = _sh.paused_reason(rec, u)
    if with_owner:
        out["owner"] = u.username if u is not None else None
    return out


def expires_at(expires_in: "int | None") -> "float | None":
    """``expires_in`` seconds from now (0 / None → never); clamped."""
    if not expires_in:
        return None
    return time.time() + max(60, min(int(expires_in), _sh.MAX_TTL_S))


def playlist_items(user: User, playlist_id: str) -> "tuple[list[dict], str]":
    """A snapshot of a playlist the caller may read: its entries whose track
    exists, and its name."""
    from soniqboom.core.store import get_store
    store = get_store()
    pl = store._playlists.get(playlist_id) if isinstance(playlist_id, str) else None
    if not pl or pl.get("smart") or not store.playlist_readable(pl, user.id):
        raise HTTPException(404, "Playlist not found.")
    items = []
    for e in pl.get("track_ids") or ():
        tid = e.get("id") if isinstance(e, dict) else e
        sub = e.get("subsong") if isinstance(e, dict) else None
        row = _track_row(tid) if isinstance(tid, str) else None
        if row:
            items.append({"id": tid, "subsong": snapshot_wire(row, sub)})
    return items, str(pl.get("name") or "")[:200]


_TUNE_MAX = 255           # a wire kept for a file whose tune count isn't known yet


def snapshot_wire(row: dict, sub) -> "int | None":
    """A playlist entry's tune for a share: what the playlist plays — a bare
    entry of a multi-tune file is its default tune (wire 0), never every tune
    of the file; an entry naming a tune keeps it, also while the file's tune
    count is unknown (a later count would otherwise widen it to the file)."""
    cnt = row.get("subsongs") if isinstance(row.get("subsongs"), int) else 0
    explicit = isinstance(sub, int) and not isinstance(sub, bool) and 0 <= sub
    if cnt == 1:
        return None
    if cnt > 1:
        return sub if explicit and sub < cnt else 0
    if explicit:
        return sub if sub <= _TUNE_MAX else 0
    # A bare entry of a file whose tune count isn't known yet: its default
    # tune when the format can hold several (a later count must not widen the
    # link to every tune), the file itself otherwise.
    return 0 if _tune_format(row) else None


def _tune_format(row: dict) -> bool:
    try:
        from soniqboom.core import skip_rules
        return skip_rules._suffix(row) in skip_rules._exts()
    except Exception:                                       # noqa: BLE001
        return True


def checked_items(items: list) -> list[dict]:
    """Only tracks the library holds; a wire only inside the file's tunes."""
    out = []
    for it in _sh.clean_items(items):
        row = _track_row(it["id"])
        if not row:
            raise HTTPException(404, "Track not found.")
        cnt = row.get("subsongs") if isinstance(row.get("subsongs"), int) else 0
        sub = it["subsong"]
        if sub is not None:
            # (a tune named stays that tune: of a file with one tune it is the
            # file; of a file whose tune count is not known yet it is kept as
            # it is — never widened to the whole file)
            if cnt == 1 and sub == 0:
                sub = None
            elif (cnt > 1 and sub >= cnt) or cnt == 1 or (cnt < 1 and sub > _TUNE_MAX):
                raise HTTPException(400, "That tune doesn't exist in this file.")
        out.append({"id": it["id"], "subsong": sub})
    return out


class CreateShareBody(BaseModel):
    items: list = Field(default_factory=list, max_length=_sh.MAX_ITEMS)
    playlist_id: "str | None" = Field(default=None, max_length=128)
    description: str = Field(default="", max_length=2000)
    expires_in: "int | None" = Field(default=_sh.DEFAULT_TTL_S, ge=0, le=_sh.MAX_TTL_S)
    allow_download: bool = False
    show_owner: bool = False
    look: Literal["retro", "modern"] = _sh.DEFAULT_LOOK


class UpdateShareBody(BaseModel):
    description: "str | None" = Field(default=None, max_length=2000)
    expires_in: "int | None" = Field(default=None, ge=0, le=_sh.MAX_TTL_S)
    allow_download: "bool | None" = None
    show_owner: "bool | None" = None
    look: 'Literal["retro", "modern"] | None' = None


@router.get("/shares")
async def list_shares(request: Request, all: bool = Query(default=False),
                      user: User = Depends(require_user)):
    # (listed and revoked while sharing is off too: a leaked link can be
    # ended without switching sharing on first)
    store = _sh.get_share_store()
    base = public_base(request)
    if all:
        if user.role != "admin":
            raise HTTPException(403, "Admins only.")
        return {"shares": [mgmt_record(request, r, with_owner=True, base=base)
                           for r in store.list_all()],
                "sharing": _sh.sharing_enabled()}
    return {"shares": [mgmt_record(request, r, base=base) for r in store.list_for(user.id)],
            "can_create": _sh.owner_may_share(user), "sharing": _sh.sharing_enabled()}


def web_made(user: User, sb_session: "str | None") -> dict:
    """A link made in the web UI: this session (its hash) and the password
    binding of THAT SESSION's record (not of the account as it is now: a
    request signed in before a password change must not mint a link bound to
    the new password) — an own password change keeps it, any other ends it
    (core/shares.py ``follow_password``; ``refusal`` checks it on insert)."""
    from soniqboom.core.users import _token_hash, get_user_store
    ref = _token_hash(sb_session) if sb_session else None
    pw = get_user_store().session_pw(ref, user.id) if ref else None
    if ref is None or pw is None:
        raise HTTPException(401, "Sign in again to share.")
    return {"via": "session", "ref": ref, "pw": pw}


@router.post("/shares")
async def create_share(body: CreateShareBody, request: Request,
                       user: User = Depends(require_user),
                       sb_session: "str | None" = Cookie(default=None)):
    import asyncio
    _require_on()
    _require_sharer(user)
    made = web_made(user, sb_session)          # (the session's binding, read first)
    name = ""
    if body.playlist_id:
        items, name = playlist_items(user, body.playlist_id)
        kind = "playlist"
        if not items:
            raise HTTPException(400, "That playlist has no tracks to share.")
    else:
        items = checked_items(body.items)
        if not items:
            raise HTTPException(400, "Nothing to share.")
        kind = "track" if len(items) == 1 else "tracks"
    try:
        rec = await asyncio.to_thread(
            _sh.get_share_store().create, user.id, items, kind=kind, name=name,
            description=body.description, expires=expires_at(body.expires_in),
            allow_download=body.allow_download, show_owner=body.show_owner,
            made=made, look=body.look)
    except _sh.ShareLimit as e:
        raise HTTPException(409, str(e))
    except _sh.ShareRefused as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return mgmt_record(request, rec)


def _owned(share_id: str, user: User) -> dict:
    rec = _sh.get_share_store().get(share_id)
    if rec is None or (rec["owner"] != user.id and user.role != "admin"):
        raise HTTPException(404, "Share not found.")
    return rec


@router.patch("/shares/{share_id}")
async def update_share(share_id: str, body: UpdateShareBody, request: Request,
                       user: User = Depends(require_user)):
    import asyncio
    _require_on()
    rec = _owned(share_id, user)
    if rec["owner"] == user.id:
        _require_sharer(user)
    fields: dict = {}
    if body.description is not None:
        fields["description"] = body.description
    if "expires_in" in body.model_fields_set:
        fields["expires"] = expires_at(body.expires_in)
    if body.allow_download is not None:
        fields["allow_download"] = body.allow_download
    if body.show_owner is not None:
        fields["show_owner"] = body.show_owner
    if body.look is not None:
        fields["look"] = body.look
    out = await asyncio.to_thread(_sh.get_share_store().update, share_id,
                                  via={"via": "session"}, **fields)
    if out is None:
        raise HTTPException(404, "Share not found.")
    return mgmt_record(request, out, with_owner=user.role == "admin")


@router.delete("/shares/{share_id}")
async def revoke_share(share_id: str, user: User = Depends(require_user)):
    import asyncio
    _owned(share_id, user)
    try:
        if not await asyncio.to_thread(_sh.get_share_store().delete, share_id):
            raise HTTPException(404, "Share not found.")
    except _sh.ShareWriteError as e:
        raise HTTPException(500, str(e))
    return {"ok": True}


# ── Public responses ────────────────────────────────────────────────────────

# What a public media answer may carry (anything else — the renderer's
# X-* notes, a Content-Disposition naming the file, an ETag that names the
# track id — is dropped).
_PUBLIC_HEADERS = frozenset({
    b"content-type", b"content-length", b"content-range", b"accept-ranges",
    b"last-modified", b"date", b"vary", b"retry-after",
})
_MEDIA_CC = b"private, no-transform"


class _PublicBody(Response):
    """``inner`` (an answer of the stream / art pipeline) sent with only
    ``_PUBLIC_HEADERS`` (plus ``extra``); stopped as soon as the share stops
    answering, when the visitor stops reading for ``STALL_S`` or after
    ``lifetime`` seconds (``body_lifetime``); its body slot released and the pipeline's own clean-up
    (``background``: a zip member's pin, a temp file) run however it ended."""

    def __init__(self, inner: Response, token: str, *, release=None,
                 extra: "dict[str, str] | None" = None, watch: bool = True,
                 lifetime: float = BODY_MAX_S, download: bool = False) -> None:
        self.inner = inner
        self.token = token
        self.lifetime = float(lifetime)
        self.download = download
        self.release = release
        self.extra = [(k.lower().encode("latin-1"), v.encode("latin-1"))
                      for k, v in (extra or {}).items()]
        self.watch = watch
        self.status_code = getattr(inner, "status_code", 200)
        self.raw_headers = []
        self.background = None
        # The clean-up of the response and of any it wraps: run here, after
        # the body — Starlette skips a response's own when sending raised.
        self._cleanups = []
        obj, seen = inner, 0
        while obj is not None and seen < 4:
            bg = getattr(obj, "background", None)
            if bg is not None:
                self._cleanups.append(bg)
                try:
                    obj.background = None
                except Exception:                           # noqa: BLE001
                    self._cleanups.pop()
            obj = getattr(obj, "inner", None)
            seen += 1

    async def __call__(self, scope, receive, send) -> None:
        import asyncio
        started = time.monotonic()
        last = [started - LIVE_CHECK_S]          # (the first chunk is checked)
        first: list = [None]                     # when the first body chunk went
        sent = [0]                               # body bytes the visitor took

        async def _send(msg) -> None:
            if msg["type"] == "http.response.start":
                hdrs = [(k, v) for k, v in msg.get("headers") or ()
                        if k.lower() in _PUBLIC_HEADERS]
                have = {k.lower() for k, _ in hdrs}
                hdrs += [(k, v) for k, v in self.extra if k not in have]
                if b"cache-control" not in {k for k, _ in self.extra}:
                    hdrs.append((b"cache-control", _MEDIA_CC))
                msg = {**msg, "headers": hdrs}
            elif self.watch and msg["type"] == "http.response.body":
                now = time.monotonic()
                if now - started > self.lifetime:
                    raise _Revoked("too long")
                if first[0] is None:
                    first[0] = now
                elif (now - first[0] > READ_GRACE_S
                      and sent[0] / (now - first[0]) < MIN_READ_BPS):
                    raise _Revoked("read too slowly")
                if now - last[0] >= LIVE_CHECK_S:
                    last[0] = now
                    if not _still_live(self.token, self.download):
                        raise _Revoked("revoked")
            try:
                await asyncio.wait_for(send(msg), timeout=STALL_S)
            except asyncio.TimeoutError:
                raise _Revoked("stalled") from None
            if msg["type"] == "http.response.body":
                sent[0] += len(msg.get("body") or b"")

        try:
            await self.inner(scope, receive, _send)
        except _Revoked as why:
            log.info("Share: a body was ended (%s)", why)
        finally:
            if self.release is not None:
                rel, self.release = self.release, None
                rel()
            for bg in self._cleanups:
                try:
                    await bg()
                except Exception:                           # noqa: BLE001
                    log.debug("Share: a response clean-up failed", exc_info=True)


class _Revoked(Exception):
    pass


def _public_error(exc: HTTPException) -> HTTPException:
    """A pipeline error → what a visitor may read (the pipeline's own text
    can name a server path or a share's address)."""
    st = int(exc.status_code)
    if st == 416:
        return HTTPException(416, "Range not satisfiable.",
                             headers={k: v for k, v in (exc.headers or {}).items()
                                      if k.lower() == "content-range"})
    if st in (404, 410):
        return HTTPException(404, "This track is no longer available.")
    if st == 429:
        return _too_many()
    if st == 503:
        return HTTPException(503, "The music source for this track is offline.",
                             headers={"Retry-After": "30"})
    if st in (415, 422):
        return HTTPException(422, "This track can't be played.")
    log.info("Share: the stream failed (HTTP %s): %s", st, exc.detail)
    return HTTPException(502, "The server could not prepare this track.")


_INNER_HEADERS = frozenset({b"range", b"if-range", b"user-agent", b"accept", b"host"})


def _inner_request(request: Request, query: bytes = b"") -> Request:
    """The request the stream / art route is handed: this one's method and
    client, only the headers playback needs (no cookie, no credentials),
    and ``query`` as its whole query string."""
    hdrs = [(k, v) for k, v in request.scope.get("headers") or () if k.lower() in _INNER_HEADERS]
    return Request({**request.scope, "headers": hdrs, "query_string": query}, request.receive)


def _wire_for(item: dict, row: dict, tune: "int | None") -> "int | None":
    """The wire to play: the item's own tune, or for an item shared whole the
    ``tune`` asked (in range), or None (the file's default tune)."""
    cnt = row.get("subsongs") if isinstance(row.get("subsongs"), int) else 0
    if item.get("subsong") is not None:
        if tune is not None and tune != item["subsong"]:
            raise HTTPException(404, "No such tune in this share.")
        return item["subsong"]
    if tune is None:
        return None
    if not (0 <= tune < max(cnt, 1)):
        raise HTTPException(404, "No such tune in this share.")
    return tune


@public.api_route("/s/{token}/stream/{idx}", methods=["GET", "HEAD"])
async def share_stream(token: str, idx: str, request: Request,
                       tune: "str | None" = Query(default=None),
                       whole: "str | None" = Query(default=None)):
    """``whole=1``: the finished file, waiting for a render still running (the
    page asks so for a seek in a tune it hears while it is rendered)."""
    rec = _resolve(token, request)
    item = _item(rec, idx)
    row = _track_row(item["id"])
    if not row:
        raise HTTPException(404, "This track is no longer available.")
    if tune is not None and not (isinstance(tune, str) and _INDEX_RE.fullmatch(tune)):
        raise HTTPException(404, "No such tune in this share.")
    wire = _wire_for(item, row, None if tune is None else int(tune))
    key, wide = _client(request), _wide(request)
    if not _bodies.take(key, wide):
        raise _too_many("streams")
    from soniqboom.api import stream as _stream
    inner = _inner_request(request, b"" if wire is None else f"subsong={wire}".encode())
    who = f"share:{rec['id']}"
    bypass = _stream._set_cast_internal_bypass(True)
    shp = _stream._SHARE_PLAYER.set(True)
    whl = _stream._SHARE_WHOLE.set(whole == "1")
    try:
        if request.method == "HEAD":
            resp = await _stream.stream_track_head(
                track_id=item["id"], request=inner, subsong=wire, target_format=None,
                max_bitrate_kbps=0, target_sample_rate=0, force_transcode=False,
                sb_session=None, u=None, p=None, s=None, t=None)
        else:
            resp = await _stream.stream_track(
                track_id=item["id"], request=inner, seek=0.0, subsong=wire, file_path=None,
                target_format=None, max_bitrate_kbps=0, target_sample_rate=0,
                force_transcode=False, sb_session=None, u=who, p=None, s=None, t=None)
    except HTTPException as exc:
        _bodies.give(key, wide)
        raise _public_error(exc) from None
    except BaseException:
        _bodies.give(key, wide)
        raise
    finally:
        _stream._SHARE_WHOLE.reset(whl)
        _stream._SHARE_PLAYER.reset(shp)
        _stream._reset_cast_internal_bypass(bypass)
    return _PublicBody(resp, token, release=lambda: _bodies.give(key, wide),
                       lifetime=body_lifetime(_item_seconds(item, row)))


@public.api_route("/s/{token}/cover/{idx}", methods=["GET", "HEAD"])
async def share_cover(token: str, idx: str, request: Request,
                      size: "str | None" = Query(default=None),
                      fallback: "str | None" = Query(default=None)):
    # (the parameters are checked after the link: a closed or unknown link is
    # a 404 whatever was asked)
    rec = _resolve(token, request)
    item = _item(rec, idx)
    size = size or "sm"
    fallback = fallback or "none"
    if size not in ("sm", "lg") or fallback not in ("none", "placeholder"):
        raise HTTPException(404, "Not found")
    if _track_row(item["id"]) is None:
        # (gone from the library, or from what the owner's account sees)
        raise HTTPException(404, "This track is no longer available.")
    from soniqboom.api import art as _art
    try:
        resp = await _art.cover_art(item["id"], _inner_request(request), size=size,
                                    fallback=fallback)
    except HTTPException as exc:
        raise _public_error(exc) from None
    return _PublicBody(resp, token, watch=False,
                       extra={"Cache-Control": "private, max-age=300"})


@public.get("/s/{token}/download/{idx}")
async def share_download(token: str, idx: str, request: Request):
    rec = _resolve(token, request)
    if not rec.get("allow_download"):
        raise HTTPException(404, "Downloads are off for this share.")
    item = _item(rec, idx)
    row = _track_row(item["id"])
    if not row:
        raise HTTPException(404, "This track is no longer available.")
    if not _downloadable(item, row):
        raise HTTPException(404, "This tune can't be downloaded on its own.")
    key, wide = _client(request), _wide(request)
    if not _bodies.take(key, wide):
        raise _too_many("downloads")
    from starlette.background import BackgroundTask
    from soniqboom.api.stream import _range_file_response, _resolve_play_source, _zip_unpin
    from soniqboom.core.data import get_track
    pin = None
    try:
        model = await get_track(item["id"])
        if model is None:
            raise HTTPException(404, "This track is no longer available.")
        path, _e, _n, pin = await _resolve_play_source(item["id"], model)
        ext = _ext(row) or "bin"
        stem = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]+", " ", str(row.get("title") or "")).strip()[:120]
        fname = f"{stem or 'track'}.{ext}"
        disp = "attachment; filename*=UTF-8''" + quote(fname, safe="")
        resp = await _range_file_response(
            _inner_request(request), path, media_type="application/octet-stream",
            background=BackgroundTask(_zip_unpin, pin) if pin else None)
    except HTTPException as exc:
        if pin:
            _zip_unpin(pin)
        _bodies.give(key, wide)
        raise _public_error(exc) from None
    except BaseException:
        if pin:
            _zip_unpin(pin)
        _bodies.give(key, wide)
        raise
    return _PublicBody(resp, token, release=lambda: _bodies.give(key, wide),
                       extra={"Content-Disposition": disp}, lifetime=DOWNLOAD_MAX_S,
                       download=True)


@public.api_route("/s/{token}/data", methods=["GET", "HEAD"])
async def share_data(token: str, request: Request):
    rec = _resolve(token, request)
    return JSONResponse(_public_payload(rec),
                        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


@public.api_route("/s/{token}/oembed", methods=["GET", "HEAD"])
async def share_oembed(token: str, request: Request, maxwidth: "str | None" = Query(default=None)):
    rec = _resolve(token, request)
    payload = _public_payload(rec)
    base = public_base(request)
    mw = int(maxwidth) if isinstance(maxwidth, str) and maxwidth.isdigit() and len(maxwidth) <= 5 else 560
    w = max(200, min(mw, 560))
    h = _embed_height(payload)
    src = f"{base}/s/{token}/embed"
    out = {
        "version": "1.0", "type": "rich", "provider_name": "SoniqBoom",
        "title": payload["title"], "width": w, "height": h,
        "html": _iframe(src, payload["title"], h),
        "thumbnail_url": f"{base}/s/{token}/cover/0?size=lg&fallback=placeholder",
        "thumbnail_width": 550, "thumbnail_height": 550,
    }
    first = payload["items"][0] if payload["items"] else {}
    if first.get("artist"):
        out["author_name"] = first["artist"]
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _embed_height(payload: dict) -> int:
    items = payload.get("items") or []
    many = len(items) > 1 or (len(items) == 1 and len(items[0].get("tunes") or []) > 1)
    return 340 if many else 176


def _iframe(src: str, title: str, height: int) -> str:
    return (f'<iframe src="{html.escape(src, quote=True)}" width="100%" height="{height}" '
            f'style="border:0;max-width:560px" allow="autoplay; encrypted-media" '
            f'loading="lazy" title="{html.escape("SoniqBoom player: " + title, quote=True)}">'
            f'</iframe>')


# ── The pages ───────────────────────────────────────────────────────────────

_asset_memo: dict[str, tuple[int, int, str]] = {}


def _asset_url(rel: str) -> str:
    """``/assets/<rel>?v=<content hash>`` (re-hashed when the file changes)."""
    full = FRONTEND_DIR / rel
    try:
        st = os.stat(full)
    except OSError:
        return f"/assets/{rel}"
    hit = _asset_memo.get(rel)
    if hit is None or hit[0] != st.st_size or hit[1] != st.st_mtime_ns:
        h = hashlib.sha256(full.read_bytes()).hexdigest()[:12]
        hit = (st.st_size, st.st_mtime_ns, h)
        _asset_memo[rel] = hit
    return f"/assets/{rel}?v={hit[2]}"


_PAGE_CSP_SELF = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                  "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
                  "font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; "
                  "frame-ancestors ")


def _page_headers(embed: bool, script_src: str = "") -> dict:
    # The embed may sit in any page's frame; the share page keeps the app's
    # policy (main.py adds X-Frame-Options to everything but the embed).
    # ``script_src``: one more source for ``script-src`` (the page's import
    # map, by its hash).
    extra = " ".join(o for o in os.environ.get("SONIQBOOM_FRAME_ANCESTORS", "")
                     .replace(",", " ").split() if o)
    fa = "*" if embed else ("'self'" + (f" {extra}" if extra else ""))
    csp = _PAGE_CSP_SELF + fa
    if script_src:
        csp = csp.replace("script-src 'self';", f"script-src 'self' {script_src};", 1)
    return {"Content-Security-Policy": csp,
            "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}


_MARK_RE = re.compile(r"__SB_([A-Z_]+?)__")
_tpl_memo: list = [None, ""]


def _template() -> str:
    f = FRONTEND_DIR / "share.html"
    st = os.stat(f)
    key = (st.st_size, st.st_mtime_ns)
    if _tpl_memo[0] != key:
        _tpl_memo[1] = f.read_text(encoding="utf-8")
        _tpl_memo[0] = key
    return _tpl_memo[1]


# Each look's stylesheets, in order (the Retro medium's drawing first).
_LOOK_CSS = {
    "retro": ("css/np-medium.css", "css/share.css"),
    "modern": ("css/share-modern.css",),
}


def _render_page(request: Request, token: str, rec: dict, *, embed: bool,
                 importmap: str = "") -> str:
    payload = _public_payload(rec)
    base = public_base(request)
    title = payload["title"] or "Shared music"
    first = payload["items"][0] if payload["items"] else {}
    desc_bits = [first.get("artist") or ""] if len(payload["items"]) == 1 else [
        f"{len(payload['items'])} tracks"]
    if payload["description"]:
        desc_bits.append(payload["description"])
    desc = " — ".join(b for b in desc_bits if b) or "Music shared from SoniqBoom"
    page_url = f"{base}/s/{token}"
    img = f"{base}/s/{token}/cover/0?size=lg&fallback=placeholder"
    e = lambda s: html.escape(str(s), quote=True)               # noqa: E731
    meta = [
        f'<meta name="description" content="{e(desc)}">',
        '<meta property="og:site_name" content="SoniqBoom">',
        f'<meta property="og:type" content="{"music.song" if len(payload["items"]) == 1 else "music.playlist"}">',
        f'<meta property="og:title" content="{e(title)}">',
        f'<meta property="og:description" content="{e(desc)}">',
        f'<meta property="og:url" content="{e(page_url)}">',
        f'<meta property="og:image" content="{e(img)}">',
        '<meta property="og:image:width" content="550">',
        '<meta property="og:image:height" content="550">',
        f'<meta property="og:image:alt" content="{e("Cover of " + title)}">',
        '<meta name="twitter:card" content="summary">',
        f'<meta name="twitter:title" content="{e(title)}">',
        f'<meta name="twitter:description" content="{e(desc)}">',
        f'<meta name="twitter:image" content="{e(img)}">',
        f'<link rel="alternate" type="application/json+oembed" '
        f'href="{e(page_url + "/oembed")}" title="{e(title)}">',
        f'<link rel="canonical" href="{e(page_url)}">',
    ]
    if first.get("duration") and len(payload["items"]) == 1:
        meta.append(f'<meta property="music:duration" content="{int(first["duration"])}">')
    tpl = _template()
    look = _sh.clean_look(rec.get("look"))
    fills = {
        "TITLE": e(title + " — SoniqBoom"),
        "META": "\n  ".join(meta),
        "MODE": "sb-share-embed" if embed else "sb-share-page",
        "LOOK": look,
        # (Retro hi-fi is dark in every scheme; Modern follows the visitor's)
        "SCHEME": "light dark" if look == "modern" else "dark",
        "STYLES": "\n  ".join(f'<link rel="stylesheet" href="{e(_asset_url(css))}">'
                              for css in _LOOK_CSS[look]),
        "JS": e(_asset_url("js/share/share_page.js")),
        # every module by its hashed URL, as in the app's pages
        # (core/shell_html.py): the modules share_page.js imports are the
        # server's current ones, kept by no cache under an older URL
        "IMPORTMAP": importmap,
    }
    # (one pass: a mark inside a filled-in title is never filled in again)
    return _MARK_RE.sub(lambda m: fills.get(m.group(1), m.group(0)), tpl)


def _error_page(status: int, message: str, embed: bool) -> Response:
    body = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex, nofollow\">"
            f"<title>SoniqBoom</title><link rel=\"stylesheet\" href=\"{_asset_url('css/share.css')}\">"
            "</head><body class=\"sb-share-error\"><main class=\"sh-error\" role=\"alert\">"
            f"<p class=\"sh-error-code\">{status}</p><p>{html.escape(message)}</p>"
            "</main></body></html>")
    hdrs = _page_headers(embed)
    if status == 429:
        hdrs["Retry-After"] = "10"
    return Response(body, status_code=status, media_type="text/html; charset=utf-8",
                    headers=hdrs)


async def _page(token: str, request: Request, embed: bool) -> Response:
    try:
        rec = _resolve(token, request, page=True)
    except HTTPException as exc:
        return _error_page(exc.status_code, str(exc.detail), embed)
    if request.method == "GET":
        _sh.get_share_store().note_visit(rec)
    from soniqboom.core import shell_html
    importmap, script_src = shell_html.import_map(FRONTEND_DIR / "js")
    body = _render_page(request, token, rec, embed=embed, importmap=importmap)
    return Response(body, media_type="text/html; charset=utf-8",
                    headers=_page_headers(embed, script_src))


@public.api_route("/s/{token}", methods=["GET", "HEAD"])
async def share_page(token: str, request: Request):
    return await _page(token, request, False)


@public.api_route("/s/{token}/embed", methods=["GET", "HEAD"])
async def share_embed(token: str, request: Request):
    return await _page(token, request, True)


_SLASHED_RE = re.compile(r"[A-Za-z0-9_-]{43}(/embed)?/")


@public.api_route("/s", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
@public.api_route("/s/{rest:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def share_other(request: Request, rest: str = ""):
    # ``/s/<token>/`` and ``/s/<token>/embed/``: the page without the slash
    # (a relative, same-origin redirect).  Anything else under /s — and /s
    # itself — is a 404, never the SPA page.
    if request.method in ("GET", "HEAD") and _SLASHED_RE.fullmatch(rest):
        from fastapi.responses import RedirectResponse
        return RedirectResponse(f"/s/{rest[:-1]}", status_code=308,
                                headers={"Cache-Control": "no-store"})
    raise HTTPException(404, "Not found")
