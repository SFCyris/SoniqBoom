# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Library management — scan dirs, WebSocket progress, aggregations."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from soniqboom.api.tracks import json_route, public_tracks
from soniqboom.config import settings
from soniqboom.core.data import (
    delete_scan_dir, rebuild_indexes,
    list_hash_lookups, list_scan_dirs, path_hash, resolve_hash,
    scan_dir_key, upsert_scan_dir,
)
from soniqboom.core import access as _access
from soniqboom.core import browse_order as _order
from soniqboom.core import view_scope as _view_scope
from soniqboom.core.scanner import get_progress, start_scan
from soniqboom.core.store import get_store
from soniqboom.api.users import optional_listener_uid, require_admin

router = APIRouter(prefix="/library", tags=["library"])

_ws_clients: set[WebSocket] = set()
# Parallel dict so the auth re-check on every broadcast tick knows which
# user_id each open socket belongs to (without having to re-parse the
# cookie + hit the user store on every tick).  Populated on accept,
# cleared on disconnect.
_ws_user_id: dict[WebSocket, str] = {}


def _verify_ws_session(ws: WebSocket) -> bool:
    """Re-check that the user behind ``ws`` is still valid.

    Cheap dict lookup against the in-memory session store — runs once per
    broadcast tick so a session revoked / user disabled mid-stream
    immediately stops receiving scan-progress events.
    """
    return _ws_session_user(ws)[0]


def _ws_session_user(ws: WebSocket) -> tuple[bool, object]:
    """``(still valid, its account or None)`` — ``_verify_ws_session`` plus
    the account, whose library access (``core/access.py``) decides what an
    event may tell it."""
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        return False, None          # (no user store yet: very early boot — refused)
    cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
    if not cookie:
        return False, None
    user = store.lookup_session(cookie)
    return (user is not None and user.enabled), user


# Events naming one track (by the key holding its id) and events naming a
# scan root / catalogue root: an account that doesn't see the whole library
# gets them only for what it sees (``_event_for``).
_TRACK_EVENTS = {"track_updated": "id", "art_ready": "track_id",
                 "transcode_progress": "track_id"}
_ROOT_EVENTS = {"catalogue_changed": "root", "catalogue_folder_changed": "root",
                "catalogue_tracks_left": "root", "remote_new_tracks": "scan_root"}


def _scan_frame_for(d: dict, acc, store=None) -> dict:
    """A scan progress frame without the paths an account doesn't see (the
    file being read, the folders scanned and queued, the last plan's root).
    The counts stay: they say how far a scan is, not what it found."""
    ok = lambda p: isinstance(p, str) and acc.overlaps(p, store)    # noqa: E731
    out = dict(d)
    # The counts of a scan that reads a folder the account doesn't see (or
    # none it names) say how big that folder is: left out (0) — the page
    # still shows that a scan runs.
    dirs = [p for p in (out.get("current_dirs") or []) if isinstance(p, str)]
    if not dirs or not all(ok(p) for p in dirs):
        for k in ("total", "processed", "errors", "pct"):
            if k in out:
                out[k] = 0
    if "current_file" in out and not ok(out.get("current_file")):
        out["current_file"] = ""
    for k in ("last_dirs", "current_dirs"):
        if isinstance(out.get(k), list):
            out[k] = [p for p in out[k] if ok(p)]
    if isinstance(out.get("queued"), list):
        out["queued"] = [q for q in ([p for p in grp if ok(p)] for grp in out["queued"]
                                     if isinstance(grp, list)) if q]
    plan = out.get("last_plan")
    if isinstance(plan, dict) and plan and not ok(plan.get("scan_root")):
        out["last_plan"] = {}
    return out


def _event_for(data: dict, acc, store=None) -> "dict | None":
    """``data`` as an account with library access ``acc`` may receive it —
    None: not at all.  ``acc`` None (sees everything): ``data`` itself."""
    if acc is None:
        return data
    ev = data.get("event")
    key = _TRACK_EVENTS.get(ev)
    if key is not None:
        return data if acc.allows_id(data.get(key), store) else None
    key = _ROOT_EVENTS.get(ev)
    if key is not None:
        root = data.get(key) or ""
        if not root:
            return data                     # (the whole library: everyone re-reads)
        return data if acc.overlaps(root, store) else None
    if ev == "scan_progress":
        return _scan_frame_for(data, acc, store)
    if ev == "repair_progress":
        return None                         # (an admin's repair run: file paths)
    if ev == "availability_changed":
        from soniqboom.core import availability
        with _access.bound(acc):
            tok = availability.token(store)
        return {**data, "token": tok}
    return data


async def reconnect_user(user_id: str) -> int:
    """Close the open library WebSockets of one account with 1012 (the
    page reconnects at once and re-reads its lists when the connect
    snapshot's ``lib_gen`` moved) — after an admin changed what the account
    sees.  Returns the sockets closed."""
    targets = [ws for ws, uid in list(_ws_user_id.items()) if uid == user_id]

    async def _close(ws):
        try:
            await asyncio.wait_for(ws.close(code=1012), timeout=1.0)
        except Exception:
            pass
    await asyncio.gather(*(_close(ws) for ws in targets), return_exceptions=True)
    return len(targets)


async def _broadcast(data: dict) -> None:
    """Push *data* to every connected library WebSocket in parallel.

    Sends were previously serial — a single slow / back-pressured client
    blocked every other listener from receiving scan-progress ticks.  Each
    send now has its own 2 s timeout so one stuck socket can't stall the
    whole fan-out.

    Each tick also re-verifies the WebSocket's session; if revoked (the
    user was disabled / had their role removed / explicit logout) we
    close the socket with code ``4401`` before sending.  Without this a
    long-lived WS could keep streaming events well after its owner's
    privileges were revoked.
    """
    if not _ws_clients:
        return
    data = _with_lib_gen(data)
    store = get_store()

    async def _send(ws):
        try:
            ok, user = _ws_session_user(ws)
            if not ok:
                try:
                    await asyncio.wait_for(ws.close(code=4401), timeout=1.0)
                except Exception:
                    pass
                return ws
            acc = _access.for_user(user)
            out = data
            if acc is not None:
                # (an account that doesn't see the whole library: only what
                # it sees, and its own ``lib_gen``)
                out = _event_for(data, acc, store)
                if out is None:
                    return None
                if "lib_gen" in out:
                    with _access.bound(acc):
                        out = {**out, "lib_gen": library_generation()}
            await asyncio.wait_for(ws.send_json(out), timeout=2.0)
            return None
        except Exception:
            return ws

    results = await asyncio.gather(
        *(_send(ws) for ws in list(_ws_clients)),
        return_exceptions=True,
    )
    dead = {r for r in results if r is not None and not isinstance(r, BaseException)}
    if dead:
        _ws_clients.difference_update(dead)
        for ws in dead:
            _ws_user_id.pop(ws, None)


async def send_to_user(user_id: str, data: dict) -> int:
    """Push *data* to the open library WebSockets of ONE account only — the
    channel for anything carrying that user's own data (plays, history):
    ``_broadcast`` reaches every signed-in page.  As ``_broadcast``: a 2 s
    timeout per send, a socket whose session was revoked is closed (4401),
    and a socket that failed is dropped.  Returns the sockets sent to."""
    if not user_id:
        return 0
    targets = [ws for ws, uid in list(_ws_user_id.items()) if uid == user_id]

    store = get_store()

    async def _send(ws):
        try:
            ok, user = _ws_session_user(ws)
            if not ok:
                try:
                    await asyncio.wait_for(ws.close(code=4401), timeout=1.0)
                except Exception:
                    pass
                return ws
            acc = _access.for_user(user)
            out = _event_for(data, acc, store)
            if out is None:
                return None
            if acc is not None and "lib_gen" in out:
                with _access.bound(acc):
                    out = {**out, "lib_gen": library_generation()}
            await asyncio.wait_for(ws.send_json(out), timeout=2.0)
            return None
        except Exception:
            return ws
    results = await asyncio.gather(*(_send(ws) for ws in targets), return_exceptions=True)
    dead = {r for r in results if r is not None and not isinstance(r, BaseException)}
    if dead:
        _ws_clients.difference_update(dead)
        for ws in dead:
            _ws_user_id.pop(ws, None)
    return sum(1 for r in results if r is None)


def _ws_is_admin(ws) -> bool:
    """Is the account behind ``ws`` an enabled admin (now)?"""
    try:
        from soniqboom.core.users import get_user_store
        cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
        user = get_user_store().lookup_session(cookie) if cookie else None
    except Exception:                                   # noqa: BLE001
        return False
    return user is not None and user.enabled and user.role == "admin"


async def broadcast_admins(data: dict) -> int:
    """Push *data* to the open library WebSockets of admin accounts only (the
    update notice and the upgrade's progress); as ``send_to_user``, a 2 s
    timeout per send.  Returns the sockets sent to."""
    targets = [ws for ws in list(_ws_clients) if _ws_is_admin(ws)]

    async def _send(ws):
        try:
            await asyncio.wait_for(ws.send_json(data), timeout=2.0)
            return True
        except Exception:                               # noqa: BLE001
            return False
    results = await asyncio.gather(*(_send(ws) for ws in targets), return_exceptions=True)
    return sum(1 for r in results if r is True)


_USER_PUSHES: set = set()


def push_to_user(user_id: str, data: dict) -> None:
    """``send_to_user`` in the background (on the running loop): a caller
    answering a request (a Subsonic scrobble) never waits for a slow page."""
    if not user_id or not any(uid == user_id for uid in list(_ws_user_id.values())):
        return
    t = asyncio.get_running_loop().create_task(send_to_user(user_id, data))
    _USER_PUSHES.add(t)
    t.add_done_callback(_USER_PUSHES.discard)


def _with_lib_gen(data: dict) -> dict:
    """A ``scan_progress`` frame with ``running`` false (a scan's completion,
    its embedding phase, a silent scan's end) and a ``catalogue_changed``
    event (after which a page re-reads its counts, open view and folder tree)
    carry the :func:`library_generation` they left the library at.  So does
    ``remote_new_tracks`` (sent right after its share check's end frame): a
    page that already re-read at that generation only shows the toast."""
    ev = data.get("event")
    if "lib_gen" not in data and (ev in ("catalogue_changed", "remote_new_tracks")
                                  or (ev == "scan_progress" and not data.get("running"))):
        # (the whole library's: whatever account's request sent the event —
        # each restricted recipient gets its own, ``_broadcast``)
        with _access.unrestricted():
            return {**data, "lib_gen": library_generation()}
    return data


async def broadcast_track_updated(track_id: str) -> None:
    """Tell every open page one track's stored fields changed (a catalogue
    tune read on its first play): pages holding it re-read it."""
    await _broadcast({"event": "track_updated", "id": track_id})


async def broadcast_catalogue_changed(root: str) -> None:
    """Tell every open page a catalogue root's tracks changed (built, refreshed,
    removed): the folder tree and the open view refresh."""
    await _broadcast({"event": "catalogue_changed", "root": root})


async def broadcast_server_restarting() -> None:
    """Tell every open page the server restarts in place now (the source
    install's restart, right before it starts refusing requests): a play
    that fails while it is away is waited out (``player.noteServerRestart``)."""
    await _broadcast({"event": "server_restarting"})


async def broadcast_library_replaced() -> None:
    """Tell every open page the whole library was replaced (a backup import):
    the same event as a catalogue change — the folder tree, the open view and
    the counts are re-read (``root`` is empty: no one root)."""
    await _broadcast({"event": "catalogue_changed", "root": ""})


async def broadcast_silent_scan_end(dirs: "list[str] | None" = None) -> None:
    """The ``running: false`` frame of a scan that sends no progress (the
    folder watcher's rescans, a share's freshness poll): marked ``silent`` —
    no "Done" badge — with the folders it covered (``last_dirs``), so an open
    folder among them is re-read in place, the counts follow and the page
    records the generation it reached (``lib_gen``)."""
    from soniqboom.core.scanner import get_progress as _gp
    frame = {"event": "scan_progress", **_gp().to_dict(),
             "running": False, "embedding": False, "silent": True}
    if dirs is not None:
        frame["last_dirs"] = list(dirs)
    await _broadcast(frame)


async def broadcast_catalogue_tracks_left(root: str, folder: str, ids: list,
                                          reasons: "dict | None" = None) -> None:
    """Tell every open page that rows of a catalogue root left the library
    (a package that holds nothing playable): its lists and counts re-read in
    place, the folder tree stays as it is, and a queue / Track Info holding
    one of ``ids`` shows why (``reasons``: id → sentence)."""
    await _broadcast({"event": "catalogue_tracks_left", "root": root, "folder": folder,
                      "ids": list(ids), "reasons": dict(reasons or {})})


async def broadcast_catalogue_folder_changed(root: str, folder: str) -> None:
    """Tell every open page that ONE folder of a catalogue root changed (a
    package opened into its tunes): a view showing it re-reads it; the folder
    tree stays as it is."""
    await _broadcast({"event": "catalogue_folder_changed", "root": root, "folder": folder})


# ── Aggregation cache (event-driven: cached until scan invalidates) ───────────

# Entry is ``(browse_seq, data)`` — the HTTP cache is gated on the store's
# ``_browse_seq`` (same freshness signal the store's own aggregate cache uses)
# so ANY track mutation a legend can show — not just a scan-complete/reindex/
# filter-toggle — makes a stale legend recompute, while writes no legend reads
# (a play-time duration backfill, a health mark, cover art) keep it.  Without
# the seq gate the Galaxy legend could serve counts from before a retag /
# set-primary / metadata backfill and disagree with the (always-fresh)
# ``/api/tracks?format=X`` drill-down.
_AGG_CACHE: dict[str, tuple[int, list]] = {}
# Parallel dict: cache_key → (etag, raw_json_bytes, gzipped_json_bytes | None).
# Computed lazily on first HTTP hit so we don't pay the hash+serialise cost when
# the cache is populated only via internal helpers; the gzip member on the first
# 200 to a gzip-accepting client (see ``_etag_response``).  One tuple per key, so
# the gzip is dropped in lock-step with the body + ETag it was made from — every
# invalidation pops the whole entry — and can never be served for another body.
_AGG_ETAGS: dict[str, tuple[str, bytes, bytes | None]] = {}

# Mirrors main.py's ``_SelectiveGZipMiddleware(minimum_size=1000)`` /
# ``compresslevel=6``: below the threshold the middleware sends the body as is,
# so we do too (it adds no Vary there either).
_GZIP_MIN_BYTES = 1000
_GZIP_LEVEL = 6


def _current_agg_seq():
    """What an aggregate cache entry is valid for: the store's browse
    sequence (``_browse_seq``), plus — while "Tracks on unavailable drives:
    Hide" or "Tracks that can't be played: Hide" leaves tracks out, or a
    duplicate's copy stands in for a primary that can't play — the
    availability tokens (``hide_token`` / ``swap_token``: the counts follow
    them; a mark moves no ``_browse_seq``)."""
    try:
        store = get_store()
        seq = int(getattr(store, "_browse_seq", getattr(store, "_mutation_seq", 0)))
    except Exception:
        return 0
    try:
        from soniqboom.core import availability
        tok = availability.hide_token(store)
        swap_tok = availability.swap_token(store)
    except Exception:
        tok = swap_tok = None
    return seq if tok is None and swap_tok is None else (seq, tok, swap_tok)


# Library generation (``library_generation``): this server run, the number of
# ``invalidate_agg_cache`` calls, the aggregate cache key above and the store's
# write and duration sequences.
_BOOT_ID = secrets.token_hex(4)
_AGG_EPOCH = 0


def new_server_run() -> None:
    """A server run starts (``main.startup``; the bundled app runs one after
    another in the same process): a new run id for :func:`library_generation`
    — a page connected to the previous run re-reads — and an empty aggregate
    cache (the library is loaded again)."""
    global _BOOT_ID
    _BOOT_ID = secrets.token_hex(4)
    _AGG_CACHE.clear()
    _AGG_ETAGS.clear()


def _duration_seq() -> int:
    """The store's count of duration-only writes (a render-only format's real
    length found at its first play): the lists show durations, so the
    generation follows them — the aggregates (no duration in them) don't."""
    try:
        return int(getattr(get_store(), "_duration_seq", 0))
    except Exception:
        return 0


def _mutation_seq() -> int:
    """The store's write sequence: it also moves for fields the rows show but
    the browse sequence leaves out (health / defect badges, tune counts, track
    and disc numbers, surround channels)."""
    try:
        return int(getattr(get_store(), "_mutation_seq", 0))
    except Exception:
        return 0


def library_generation() -> str:
    """An opaque token that moves whenever the browse lists, counts or the
    All-Tracks list may have changed: a track write a list can show (the
    store's browse sequence, ``_browse_seq``), a duration write
    (``_duration_seq``), an availability change that the lists
    follow, an ``invalidate_agg_cache`` call (scan, reindex, "Hide duplicates"
    toggle, album-cache reset, a library loaded or imported) or a server run
    (``new_server_run``).  A page compares the WebSocket connect snapshot's
    ``lib_gen`` with the one it last synced to (the previous snapshot, the
    last ``scan_progress`` frame with ``running`` false or ``catalogue_changed``
    event) — and, on its first snapshot, with the ``X-SB-Lib-Gen`` its first
    data requests were served at (``LIB_GEN_HEADER``)."""
    gen = (f"{_BOOT_ID}.{_AGG_EPOCH}.{_current_agg_seq()!r}.{_mutation_seq()}"
           f".{_duration_seq()}".replace(" ", ""))
    # A restricted account's lists follow its library access too
    # (core/access.py): its token moves when an admin changes it.
    acc = _access.current()
    return gen if acc is None else f"{gen}.{acc.token()}"


# Response header with the :func:`library_generation` a browse request was
# served at (taken before its handler read anything) — ``main``'s request
# gate adds it to GET requests under ``LIB_GEN_PATHS``.
LIB_GEN_HEADER = "X-SB-Lib-Gen"
LIB_GEN_PATHS = ("/api/library/", "/api/tracks", "/api/fstree/", "/api/search/", "/api/smart/")


def _ck(key: str) -> str:
    """``key`` in the aggregate caches for the request's account: an account
    that doesn't see the whole library (core/access.py) has its own entries
    per allowlist — its requests never replace the entries of the accounts
    that see everything, which keep the plain key."""
    acc = _access.current()
    return key if acc is None else f"{key}|a{acc.key_hash}"


def _cache_get(key: str) -> list | None:
    key = _ck(key)
    entry = _AGG_CACHE.get(key)
    if entry is None:
        return None
    seq, data = entry
    if seq != _current_agg_seq():          # a mutation happened → stale
        _AGG_CACHE.pop(key, None)
        _AGG_ETAGS.pop(key, None)
        return None
    return data


def _cache_set(key: str, data: list) -> None:
    key = _ck(key)
    _AGG_CACHE[key] = (_current_agg_seq(), data)
    # Drop any stale etag entry; it will be recomputed on the next request.
    _AGG_ETAGS.pop(key, None)


def invalidate_agg_cache() -> None:
    """Call after a scan completes to force fresh aggregations."""
    global _AGG_EPOCH
    _AGG_EPOCH += 1
    _AGG_CACHE.clear()
    _AGG_ETAGS.clear()
    # Tell DLNA controllers the tree changed (bumps SystemUpdateID + NOTIFYs
    # any GENA subscribers).  Lazy import to avoid an import cycle.
    try:
        from soniqboom.api.dlna_upnp import notify_library_changed
        notify_library_changed()
    except Exception:                       # noqa: BLE001 — never break a scan
        pass


def _dedup_on(store) -> bool:
    """Whether the web library legends should show primary-only (deduped)
    counts — driven by the ``filter_duplicates`` config.  This is the ONE place
    the config is mapped to the aggregates' ``primary_only`` parameter, so the
    dedup preference reaches the web browse/Galaxy views without leaking into
    the Subsonic / DLNA consumers of the same store methods."""
    return bool(store.get_config("filter_duplicates", False))


def _hidden(store):
    """The ids the web lists leave out ("Tracks on unavailable drives: Hide",
    "Tracks that can't be played: Hide"), or None — the browse counts leave
    them out too."""
    from soniqboom.core import availability
    return availability.hidden(store)


def _swap(store):
    """The duplicate groups the deduped web lists show by another member while
    their primary can't play (``core.availability.primary_swap``), or None —
    the browse counts count those members instead."""
    from soniqboom.core import availability
    return availability.primary_swap(store, dedup=_dedup_on(store))


def _scope_arg(request: Request) -> str:
    """The ``scope=`` of a browse list — ``mine`` (the account's music
    folders and shares), ``online`` (the online collections) or ``all``
    (the default, also for an empty value); 422 for anything else."""
    raw = request.query_params.get("scope")
    if raw is None or raw == "":
        return "all"
    scope = _view_scope.normalize(raw)
    if scope is None:
        raise HTTPException(422, "scope: mine, online or all")
    return scope


def _names_arg(request: Request) -> bool | None:
    """``names=`` of ``/genres`` and ``/counts``: True (``1`` / ``true``),
    False (``0`` / ``false``), None when not given; 422 for anything else."""
    raw = request.query_params.get("names")
    if raw is None:
        return None
    if raw in ("1", "true"):
        return True
    if raw in ("0", "false"):
        return False
    raise HTTPException(422, "names: 0 or 1")


def _choice(request: Request, name: str, allowed: tuple, default: str) -> str:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    if raw not in allowed:
        raise HTTPException(422, f"{name}: one of {', '.join(allowed)}")
    return raw


def _kw(store, scope: str = "all") -> dict:
    """The aggregates' mode for a web list of ``scope``: duplicates hidden or
    not, the stand-ins (``_swap``) and what it leaves out — ``_hidden`` and,
    for ``mine`` / ``online``, the other scope's tracks
    (``view_scope.exclude_for``: one object per state, which the store's
    memos key on)."""
    hidden = _hidden(store)
    if scope != "all":
        hidden = _view_scope.exclude_for(store, scope, hidden)
    return {"primary_only": _dedup_on(store), "exclude": hidden, "swap": _swap(store)}


def _inv(store, kw: dict):
    """The ids a list in mode ``kw`` leaves out (``store._invisible``)."""
    return store._invisible(bool(kw["primary_only"]), kw["exclude"], kw["swap"])


def _sk(key: str, scope: str) -> str:
    """``key`` of a list of ``scope`` in the aggregate caches (``all``: the
    key as before) — with the online collections' registry generation: a
    collection registered or dropped moves tracks between the scopes without
    a browse write (``_current_agg_seq``)."""
    if scope == "all":
        return key
    from soniqboom.core import catalogue
    return f"{key}|scope={scope}@{catalogue.generation()}"


def _no_store(body) -> JSONResponse:
    """A reply that follows the account (its plays): never behind the
    shared, allowlist-keyed ETag."""
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# The per-account sorts' bodies (``browse_order``'s memo hands back the same
# list while the account's plays and the list hold): its JSON and gzip, by
# the list's identity — a 10 MB album list is not encoded again per request.
_PRIVATE_BODIES: dict = {}


def _private_reply(request: Request, body: list) -> Response:
    """``_no_store`` for a per-account list, its encoded body memoised."""
    hit = _PRIVATE_BODIES.get(id(body))
    if hit is None or hit[0] is not body:
        if len(_PRIVATE_BODIES) >= 16:
            _PRIVATE_BODIES.clear()
        # (ASCII escapes, as ``_etag_response``: a lone surrogate in a tag
        # — a name decoded with surrogateescape — still encodes)
        payload = json.dumps(body, separators=(",", ":")).encode()
        hit = _PRIVATE_BODIES[id(body)] = [body, payload, None]
    headers = {"Cache-Control": "no-store"}
    payload = hit[1]
    if len(payload) >= _GZIP_MIN_BYTES and _accepts_gzip(request):
        if hit[2] is None:
            hit[2] = gzip.compress(payload, compresslevel=_GZIP_LEVEL, mtime=0)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=hit[2], media_type="application/json", headers=headers)
    return Response(content=payload, media_type="application/json", headers=headers)


def _untagged_count(store, field: str, kw: dict | None = None, **scope) -> int:
    """Size of a "[No Artist]" / "[No Album Artist]" / "[No Album]" / "[No
    Genre]" catch-all: the rows its drill-down (``GET /api/tracks?untagged=
    <field>``; scoped to ``artist`` / ``album_artist``: ``GET /api/search/
    filter?untagged=<field>&artist=…``) lists, in the same mode — duplicates
    hidden or not, "Tracks on unavailable drives: Hide" or not.
    Counted directly, not as "all tracks minus the tagged buckets": a track
    tagged "A • B" sits in two artist buckets, so that subtraction came out
    short and the bucket vanished while its drill-down still listed tracks."""
    if kw is None:
        kw = {"primary_only": _dedup_on(store), "exclude": _hidden(store), "swap": _swap(store)}
    return store.untagged_count(field, **kw, **scope)


def _accepts_gzip(request: Request) -> bool:
    # The exact test Starlette's GZipMiddleware applies, so a client gets the
    # encoding it got before this body was memoised.
    return "gzip" in request.headers.get("Accept-Encoding", "")


def _etag_response(request: Request, cache_key: str, result: list) -> Response:
    """Return either 304 Not Modified or a JSONResponse with an ETag header.

    The ETag is derived from a stable-ordered JSON representation of the
    result and cached in ``_AGG_ETAGS`` keyed by ``cache_key`` so repeated
    hits don't re-hash.  Scan invalidation clears both caches in lock-step
    via :func:`invalidate_agg_cache`.

    The gzipped body is memoised in the same entry: the app's gzip middleware
    used to re-compress the cached body on EVERY 200 (~4 ms on the loop for an
    850 KB album list).  A gzip-accepting client now gets the stored gzip with
    ``Content-Encoding: gzip`` + ``Vary: Accept-Encoding`` — Starlette's
    GZipMiddleware passes a response that already carries Content-Encoding
    through untouched — and any other client the plain body, which the
    middleware sends as before.
    """
    cache_key = _ck(cache_key)
    cached = _AGG_ETAGS.get(cache_key)
    if cached is None or cached[3] is not result:
        # (made from THIS result object: a handler that awaited between its
        # cache read and here — or another account's view of the same list,
        # core/access.py — never gets another result's body)
        payload = json.dumps(result, separators=(",", ":"), sort_keys=True).encode()
        etag = hashlib.md5(payload).hexdigest()  # noqa: S324 — non-cryptographic
        cached = _AGG_ETAGS[cache_key] = (etag, payload, None, result)
    etag, payload, gz, _res = cached

    quoted = f'"{etag}"'
    inm = request.headers.get("if-none-match")
    headers = {
        "ETag": quoted,
        # Private + must-revalidate: the client may cache the body, but must
        # ask us for a fresh etag each time.  The middleware checks for an
        # existing Cache-Control and leaves this alone.
        "Cache-Control": "private, max-age=0, must-revalidate",
    }
    compressible = len(payload) >= _GZIP_MIN_BYTES
    # Parse the If-None-Match header per RFC 7232 instead of using substring
    # ``etag in inm`` — substring match falsely 304s when one md5 is a prefix
    # of another in a multi-tag header, or when a token happens to appear
    # inside another value.  Also strip the optional weak-validator ``W/``
    # prefix so clients that hedge (per RFC 7232) still hit the 304 path.
    def _normalise_etag(token: str) -> str:
        t = token.strip()
        if t.startswith(("W/", "w/")):
            t = t[2:]
        return t.strip('"')

    if inm:
        candidates = {_normalise_etag(e) for e in inm.split(",") if e.strip()}
        if etag in candidates or "*" in candidates:
            if compressible:
                # A 304 carries the Vary its 200 would have (RFC 9110 §15.4.5).
                headers["Vary"] = "Accept-Encoding"
            return Response(status_code=304, headers=headers)
    if compressible and _accepts_gzip(request):
        if gz is None:
            gz = gzip.compress(payload, compresslevel=_GZIP_LEVEL, mtime=0)
            # Stored only into the entry it was made from (never over one an
            # invalidation dropped or replaced meanwhile).
            if _AGG_ETAGS.get(cache_key) is cached:
                _AGG_ETAGS[cache_key] = (etag, payload, gz, _res)
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        return Response(content=gz, media_type="application/json", headers=headers)
    return Response(content=payload, media_type="application/json", headers=headers)


# ── Scan dirs ─────────────────────────────────────────────────────────────────

@json_route(router, "/by-dir")
async def tracks_in_directory(
    path: str = Query(..., description="Exact directory path"),
    recursive: bool = Query(False),
    limit: int = Query(1000, ge=1, le=5000),
):
    """Return all tracks whose parent directory equals *path*.
    If recursive=True, returns all tracks under the scan root that contains this path.

    TrackMeta-shaped rows (``tracks.public_track``) encoded with orjson — the
    same JSON as the ``TrackMeta`` list ``data.tracks_by_dir`` /
    ``tracks_by_scan_root`` build, without a model per row (5000 rows: ~550 ms
    → ~35 ms, half of it the store's own filter).  A stored row the model
    rejects is skipped instead of failing the whole listing with a 500.
    """
    store = get_store()
    hid = _access.hidden(store)             # (an account's library access: None = all)
    if recursive:
        rows = store.filter_tracks(scan_root_hash=path_hash(path), limit=limit, exclude=hid)
    else:
        rows = store.filter_tracks(dir_hash=path_hash(path), limit=limit, exclude=hid)
    return public_tracks(rows)


@router.get("/hashes")
async def get_all_hashes():
    """Return all hash→path mappings (SoniqBoom:Hash:*). Useful for export/import.
    An account with library access to only some folders gets only theirs."""
    out = await list_hash_lookups()
    acc = _access.current()
    if acc is not None:
        store = get_store()
        out = {h: v for h, v in out.items() if acc.allows_path(v, store)}
    return out


@router.get("/hashes/{h}")
async def resolve_hash_value(h: str):
    """Resolve a single hash to its original path value."""
    value = await resolve_hash(h)
    if value is None or not _access.allows_path(value):
        raise HTTPException(404, f"Hash not found: {h}")
    return {"hash": h, "value": value}


@router.post("/reindex")
async def reindex(_admin=Depends(require_admin)):
    """Rebuild the in-memory indexes (use after schema changes).
    Existing track documents are preserved; the index is rebuilt automatically.
    """
    report = await rebuild_indexes()   # diagnoses drift + heals it (atomic swap)
    # A store write landing during the build makes it skip its swap
    # (``skipped``) rather than install indexes that miss the write; retry a
    # couple of times, then report the skip (admin_reindex does the same).
    for _ in range(2):
        # Only a write that raced the build is worth another try; a running
        # scan keeps the batch for minutes.
        if report.get("skipped") != "concurrent-mutation":
            break
        report = await rebuild_indexes()
    from soniqboom.core import index_health
    if not report.get("skipped"):
        index_health.record(report, kind="reindex", healed=True)
    # The HTTP aggregation cache (/library/formats etc.) is keyed on the
    # store's browse sequence (``_browse_seq``), which a swap moves; a skipped
    # rebuild moves nothing.  Invalidated here either way, so no pre-reindex
    # count (the Galaxy legend's "Ken's AdLib · 41" while the rebuilt index
    # answered the filter) is served after a reindex.
    invalidate_agg_cache()
    return {
        "reindexed": not report.get("skipped"),
        "reindex_skipped": report.get("skipped"),
        "drift_detected": not report.get("index_ok", True),
        "drift": report.get("mismatches", []),
    }


@router.get("/availability")
async def get_availability():
    """Settings → "Tracks on unavailable drives" and what it acts on: ``mode``
    (mark / hide / show), ``token`` (changes whenever the set of tracks that
    can't play right now, or the mode, changes — and, with "Tracks that can't
    be played: Hide", whenever those tracks change — clients re-read their
    lists then; also pushed as the ``availability_changed`` WebSocket event),
    ``unavailable`` (how many tracks can't play right now) and the offline
    ``roots`` (path, kind drive / share / catalogue, tracks, unavailable);
    ``unplayable_mode`` (mark / hide) and ``cant_play`` (how many tracks are
    reported broken, corrupt or refused by their player)."""
    from soniqboom.core import availability
    return availability.state()


@router.get("/dirs")
async def get_library_dirs():
    """Return all registered scan directories, each with a live-ish reachability
    ``status`` ('ok' / 'unavailable').  The probe is bounded + cached, so a
    stalled mount marks the folder unavailable instead of hanging the request or
    making it look empty.  A folder being removed is not listed
    (``core/removals``)."""
    from soniqboom.core import removals
    from soniqboom.core.data import refresh_scan_dir_availability
    dirs = await refresh_scan_dir_availability()
    gone = removals.registry()
    acc = _access.current()
    if acc is not None:
        # (only the roots the account sees — library access, core/access.py)
        store = get_store()
        dirs = [d for d in dirs if acc.allows_root(d.get("path_hash") or d.get("path"), store)]
    return {"dirs": [d for d in dirs if d.get("path") not in gone] if gone else dirs}


@router.post("/dirs")
async def add_library_dir(body: dict, _admin=Depends(require_admin)):
    """Add a directory to the scan list and immediately scan it."""
    raw = body.get("path", "").strip()
    if not raw:
        raise HTTPException(400, "path is required")
    from soniqboom.api.admin import _typed_folder
    raw = _typed_folder(raw)                 # (WSL: C:\Music → /mnt/c/Music)
    def _check() -> "tuple[str, bool]":       # (a realpath and a stat: off the loop)
        p = str(Path(raw).expanduser().resolve())
        return p, Path(p).is_dir()
    path, is_dir = await asyncio.to_thread(_check)
    if not is_dir:
        raise HTTPException(400, f"Directory not found: {path}")
    from soniqboom.core import removals
    removals.cancel(path)                   # (added again while its removal waits)
    await upsert_scan_dir(path)

    # Store alias in config file if provided
    alias = body.get("alias", "").strip()
    if alias:
        from soniqboom.config import load_local_conf, save_local_conf, settings
        conf = load_local_conf()
        aliases = conf.get("folder_aliases", {})
        aliases[path] = alias
        conf["folder_aliases"] = aliases
        settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})

    # Automatically scan the newly added folder in the background
    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    await start_scan([path], on_progress=_progress_cb)
    try:
        from soniqboom.core import watcher
        await watcher.add_root(path)
    except Exception:
        __import__("logging").getLogger(__name__).exception("watcher.add_root failed for %s", path)

    return {"dirs": await list_scan_dirs()}


@router.delete("/dirs")
async def remove_library_dir(body: dict, _admin=Depends(require_admin)):
    """Remove a directory from the scan list."""
    raw = body.get("path", "").strip()
    if not raw:
        raise HTTPException(400, "path is required")
    path = await scan_dir_key(raw)          # (no realpath of a listed path: a stalled mount)
    await delete_scan_dir(path)
    try:
        from soniqboom.core import watcher
        from soniqboom.core.scanner import forget_root
        forget_root(path)
        await watcher.remove_root(path)
    except Exception:
        __import__("logging").getLogger(__name__).exception("watcher.remove_root failed for %s", path)
    return {"dirs": await list_scan_dirs()}


# ── Scan ──────────────────────────────────────────────────────────────────────

@router.post("/scan")
async def scan_library(body: dict | None = None, _admin=Depends(require_admin)):
    """Start a library scan.

    - If body contains {"dirs": [...]}, scan those specific dirs.
    - Otherwise scan all registered dirs.
    """
    if body and body.get("dirs"):
        dirs = await asyncio.to_thread(
            lambda: [str(Path(d).expanduser().resolve()) for d in body["dirs"]])
    else:
        scan_dir_docs = await list_scan_dirs()
        dirs = [d["path"] for d in scan_dir_docs]

    if not dirs:
        raise HTTPException(400, "No scan directories registered. Add one via POST /api/library/dirs")

    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    task = await start_scan(dirs, on_progress=_progress_cb)
    return {"started": True, "dirs": dirs}


@router.get("/scan/status")
async def scan_status():
    acc = _access.current()
    d = get_progress().to_dict()
    return d if acc is None else _scan_frame_for(d, acc)


# ── WebSocket ─────────────────────────────────────────────────────────────────

def _ws_auth_ok(ws: WebSocket) -> tuple[bool, object]:
    """Gate a WebSocket on the session cookie — also before the first
    account exists (nobody is signed in then; the first-run page needs no
    socket).

    Returns ``(allowed, user)``, where ``user`` is the account the session
    check looked up, so the caller can record its id and standing in the
    per-user open-socket registry.  ``user`` is None for anonymous-bootstrap
    connections (the registry does nothing for those).
    """
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        return False, None          # (no user store yet: very early boot — refused)
    cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
    if not cookie:
        return False, None
    user = store.lookup_session(cookie)
    if user is None or not user.enabled:
        return False, None
    return True, user


@router.websocket("/ws")
async def library_ws(ws: WebSocket):
    allowed, user = _ws_auth_ok(ws)
    if not allowed:
        await ws.close(code=4401)  # custom code: unauthorized
        return
    user_id = user.id if user is not None else None
    standing = None
    if user is not None:
        # The standing as the session check saw it, taken now because the
        # accept below yields.
        from soniqboom.api.users import ws_standing
        standing = ws_standing(user)
    await ws.accept()
    _ws_clients.add(ws)
    revoked = None
    if user_id is not None:
        _ws_user_id[ws] = user_id
        # Cross-module registry so admin demote/disable can iterate this
        # user's open sockets and slam them shut.
        try:
            from soniqboom.api.users import register_open_ws
            register_open_ws(user_id, ws, standing)
        except Exception:
            pass
        # A change that landed during the accept (with no await between
        # the two calls, a later reload sees the socket registered).
        try:
            from soniqboom.api.users import ws_revoked_since_admitted
            revoked = ws_revoked_since_admitted(user_id, ws)
        except Exception:
            revoked = None
    try:
        if revoked:
            try:
                await ws.close(code=4401)
            except Exception:
                pass                    # (the client went away first)
            return
        # The state on connect, not an event: ``snapshot`` marks it so a page
        # does not take ``running: false`` for a scan that just finished, and
        # ``lib_gen`` tells a reconnecting page whether the library changed
        # since it last synced.
        # A scan running now ends with a ``running: false`` frame, also one
        # that sends no progress (``silent`` — scanner.note_scan_shown).
        snap = get_progress().to_dict()
        if snap.get("running"):
            from soniqboom.core.scanner import note_scan_shown
            note_scan_shown()
        # (an account that doesn't see the whole library: its own view of
        # the scan and its own ``lib_gen`` — core/access.py)
        acc = _access.for_user(user)
        if acc is not None:
            snap = _scan_frame_for(snap, acc)
        with _access.bound(acc):
            await ws.send_json({"event": "scan_progress", **snap,
                                "snapshot": True, "lib_gen": library_generation()})
        # Initial snapshot of any in-flight transcodes so a client that
        # connects mid-render learns the current determinate progress
        # immediately (otherwise its badge would spin until the next ~1 Hz
        # push).  Imported lazily to avoid a stream↔library load-order
        # cycle; skip entries already marked ready (nothing useful to push
        # and they're pruned server-side after a TTL anyway).
        try:
            from soniqboom.api.stream import _TRANSCODE_PROGRESS
            for track_id, entry in list(_TRANSCODE_PROGRESS.items()):
                if entry.get("ready"):
                    continue
                if acc is not None and not acc.allows_id(track_id):
                    continue
                await ws.send_json({
                    "event": "transcode_progress",
                    "track_id": track_id,
                    "percent": float(entry.get("percent") or 0.0),
                    "eta_seconds": entry.get("eta_seconds"),
                    "ready": False,
                })
        except Exception:
            # Snapshot is best-effort — never let it abort the WS accept.
            pass
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(ws)
        _ws_user_id.pop(ws, None)
        if user_id is not None:
            try:
                from soniqboom.api.users import unregister_open_ws
                unregister_open_ws(user_id, ws)
            except Exception:
                pass


# ── Aggregations ──────────────────────────────────────────────────────────────


@router.get("/counts")
async def library_counts(request: Request):
    """The sidebar badge numbers in one small reply (ETag / 304).

    ``tracks`` / ``visible`` as ``GET /api/tracks/count``; ``artists``,
    ``album_artists``, ``albums``, ``genres``, ``years`` = the rows of the
    matching list endpoint, without its "[No Artist]"-style bucket row
    (``label``); ``scene_groups`` = the rows of ``/library/scene-groups``;
    ``composers`` / ``games`` / ``platforms`` / ``parties`` = the rows of the
    scene browse views (``/library/composers`` …) — ``composers`` and
    ``parties`` null while a start still builds the search indexes.
    Same mode as the lists ("Hide duplicates", "Tracks on unavailable
    drives: Hide", "Tracks that can't be played: Hide").

    ``scope=mine|online|all`` (default ``all``): the numbers of the lists of
    that scope (``tracks`` / ``visible``: the scope's tracks the account
    sees / its lists show).  ``genres`` counts the list of
    ``/library/genres?names=0`` (the genres without the game, group and
    party names only derivation gave) unless ``names=1`` (the whole list)."""
    scope = _scope_arg(request)
    real = _names_arg(request) is not True
    ck = _sk("counts", scope) + ("|names=0" if real else "")
    cached = _cache_get(ck)
    store = get_store()
    # (the composer identities, built off the loop: none yet after a start —
    # the count is not known yet, asked again — never a wait here)
    composers_ready = await store.composer_index_async(cold=False) is not None
    kw = _kw(store, scope)
    from soniqboom.core import composers
    # (the scene browse views follow writes the counts' key may not see — a
    # party or composer found later: read from the store's own memo each time;
    # the Artists count folds with the composer identities built last)
    facets = {name: (None if (facet in _SX_FACETS and store._sx_todo is not None)
                     or (facet == "composer" and not composers_ready)
                     else len(store.aggregate_facet(facet, **kw)))
              for facet, name in _FACET_LISTS.items()}
    facets["chips"] = None if store._sx_todo is not None else len(_chip_rows(store, kw))
    cv = composers.version_of(store)
    if cached is not None and (_COUNTS_CV.get(ck) != cv
                               or any(cached.get(n) != v for n, v in facets.items())):
        cached = None
    if cached is None:
        from soniqboom.core.data import track_count

        def rows(agg) -> int:
            return sum(1 for r in agg if not r.get("label"))

        acc = _access.current()
        if scope == "all":
            # (an account that doesn't see the whole library: what it sees)
            tracks = (await track_count()) if acc is None else len(acc.visible_ids(store))
            visible = store.visible_track_count(**kw)
        else:
            ids = _view_scope.ids(store, scope)
            tracks = len(ids) if acc is None else len(ids & acc.visible_ids(store))
            plain = _kw(store)                  # (the account's own exclude, unscoped)
            visible = _view_scope.visible_count(ids, _inv(store, plain))
        genres = store.aggregate_genres(**kw)
        cached = {
            "tracks": tracks,
            "visible": visible,
            "artists": _artist_count(store, kw),
            "album_artists": rows(store.aggregate_album_artists(**kw)),
            "albums": rows(store.aggregate_albums(artist=None, album_artist=None, **kw)),
            "genres": rows(_real_genres(store, genres) if real else genres),
            "years": rows(store.aggregate_years(**kw)),
            "scene_groups": len(store.aggregate_scene_group(**kw)),
        }
        # (composers / parties read search indexes a start may still be
        # building: unknown — null — until then, never a wait here)
        cached.update(facets)
        if any(v is None for v in facets.values()):
            return JSONResponse(cached, headers={"Cache-Control": "no-store"})
        _cache_set(ck, cached)
        _COUNTS_CV[ck] = cv               # (the composer identities the counts fold with)
    return _etag_response(request, ck, cached)


_COUNTS_CV: dict = {}


def _artist_rows(store, kw: dict) -> list:
    """The Artists view's rows: ``aggregate_artists`` with each scene
    musician's spellings folded into one row (``composers.fold_artist_rows``
    — its ``composer`` key opens his page; the Subsonic / DLNA artist lists
    keep the tags as they are).  A start still building the search indexes
    lists the tags unfolded (the counts ask again)."""
    rows = store.aggregate_artists(**kw)
    if store._sx_todo is not None or store._facet_memo.get("composer:index") is None:
        return rows
    from soniqboom.core import composers
    try:
        return composers.fold_artist_rows(store, rows, **kw)
    except Exception:                                   # noqa: BLE001
        __import__("logging").getLogger(__name__).warning(
            "Artists: scene musicians not folded", exc_info=True)
        return rows


def _artist_count(store, kw: dict) -> int:
    """How many rows ``_artist_rows`` lists (without a label) — counted, not
    built (``composers.folded_artist_count``: no list, no sort)."""
    rows = store.aggregate_artists(**kw)
    if store._sx_todo is not None or store._facet_memo.get("composer:index") is None:
        return sum(1 for r in rows if not r.get("label"))
    from soniqboom.core import composers
    try:
        return composers.folded_artist_count(store, rows, **kw)
    except Exception:                                   # noqa: BLE001
        __import__("logging").getLogger(__name__).warning(
            "Artists: scene musicians not counted folded", exc_info=True)
        return sum(1 for r in rows if not r.get("label"))


def _names_reply(request: Request, store, ck: str, rows: list, field: str, sort: str,
                 uid, kw: dict) -> Response:
    """An Artists / Album Artists / Composers list in ``sort`` order
    (``browse_order.name_sorted``): ``az`` / ``tunes`` behind the list's
    ETag, ``played`` (the account's plays) never."""
    if sort in _order.PER_ACCOUNT:
        return _private_reply(request, _order.name_sorted(store, rows, field, sort, uid=uid,
                                                          inv=_inv(store, kw)))
    # (``kw`` None: the rows came from the cache — not needed)
    return _etag_response(request, f"{ck}|sort={sort}",
                          _order.name_sorted(store, rows, field, sort))


@router.get("/artists")
async def list_artists(request: Request, uid: str | None = Depends(optional_listener_uid)):
    """The Artists list — ``[{artist, count[, composer]}]`` letters first,
    then "[No Artist]".  ``scope=mine|online|all``; ``sort=az|tunes|played``
    (``played``: the account's most played first — never cached)."""
    from soniqboom.core import composers
    scope = _scope_arg(request)
    sort = _choice(request, "sort", _order.NAME_SORTS, "az")
    # (the scene rows follow the Demozoo index file too)
    store = get_store()
    # (none built yet after a start: the tags unfolded, not kept)
    ready = await store.composer_index_async(cold=False) is not None
    ck = _sk(f"artists\0{composers.version_of(store)}", scope)
    cached = _cache_get(ck)
    kw = _kw(store, scope) if cached is None or sort in _order.PER_ACCOUNT else None
    if cached is None:
        # ``list(...)`` copies the store's MEMOISED aggregate before we append
        # the synthetic "[No Artist]" bucket — appending to the returned list
        # in place would corrupt the store's cache (the same object is served
        # to Subsonic / DLNA) until the next mutation.
        cached = list(_artist_rows(store, kw))
        untagged = _untagged_count(store, "artist", kw)
        if untagged > 0:
            cached.append({"artist": "", "count": untagged, "label": "[No Artist]"})
        if not ready:
            # (unfolded while a start builds what they read: not kept)
            return _no_store(_order.name_sorted(store, cached, "artist", sort, uid=uid,
                                                inv=_inv(store, kw)))
        _cache_set(ck, cached)
    return _names_reply(request, store, ck, cached, "artist", sort, uid, kw)


@router.get("/album-artists")
async def list_album_artists(request: Request,
                             uid: str | None = Depends(optional_listener_uid)):
    """The Album Artists list — as ``/artists`` (``scope=``, ``sort=``)."""
    scope = _scope_arg(request)
    sort = _choice(request, "sort", _order.NAME_SORTS, "az")
    ck = _sk("album_artists", scope)
    cached = _cache_get(ck)
    store = get_store()
    kw = _kw(store, scope) if cached is None or sort in _order.PER_ACCOUNT else None
    if cached is None:
        cached = list(store.aggregate_album_artists(**kw))
        untagged = _untagged_count(store, "album_artist", kw)
        if untagged > 0:
            cached.append({"album_artist": "", "count": untagged, "label": "[No Album Artist]"})
        _cache_set(ck, cached)
    return _names_reply(request, store, ck, cached, "album_artist", sort, uid, kw)


@router.get("/albums")
async def list_albums(
    request: Request,
    artist: str | None = None,
    album_artist: str | None = None,
    uid: str | None = Depends(optional_listener_uid),
):
    """The Albums list — ``[{album, count, track_id, added, year, artist,
    album_artist}]`` then "[No Album]" (``added``: the newest ``added_at`` of
    the album's tracks the list shows; ``year``: the cover track's).

    ``scope=mine|online|all``; ``sort=az`` (letters first — the default),
    ``added`` (newest first), ``year``, ``played`` (the account's last
    played first) / ``plays`` (its most played first) — both never cached —
    or ``random`` (``seed=``: the same order for the same seed)."""
    scope = _scope_arg(request)
    sort = _choice(request, "sort", _order.ALBUM_SORTS, "az")
    try:
        seed = int(request.query_params.get("seed") or 0)
    except ValueError:
        raise HTTPException(422, "seed: a number")
    cache_key = _sk(f"albums:{artist}:{album_artist}", scope)
    cached = _cache_get(cache_key)
    store = get_store()
    members = (store._tag_artist.get(artist.lower()) or set() if artist
               else store._tag_album_artist.get(album_artist.lower()) or set() if album_artist
               else None)
    kw = inv = None
    if cached is None or sort in _order.PER_ACCOUNT:
        kw = _kw(store, scope)
        inv = _inv(store, kw)
    if cached is None:
        rows = store.aggregate_albums(artist=artist, album_artist=album_artist, **kw)
        # New dicts (don't mutate the store's memoised album rows in place).
        cached = [
            {**d, "artist": artist or "", "album_artist": album_artist or ""}
            for d in rows
        ]
        _order.album_fields(store, cached, inv, members)
        # The tracks without an album tag (of this artist / album artist, the
        # same scope and precedence as the rows above).
        scope_kw = ({"artist": artist} if artist
                    else {"album_artist": album_artist} if album_artist else {})
        untagged = _untagged_count(store, "album", kw, **scope_kw)
        if untagged > 0:
            cached.append({"album": "", "count": untagged, "label": "[No Album]",
                           "artist": artist or "", "album_artist": "" if artist else album_artist or ""})
        _cache_set(cache_key, cached)
    out = _order.album_sorted(store, cached, sort, uid=uid, seed=seed, inv=inv, scope=members)
    if sort in _order.PER_ACCOUNT:
        return _private_reply(request, out)
    return _etag_response(request, f"{cache_key}|sort={sort}", out)


# The real-genres view (``names=0``): rows → its rows, by the identity of the
# rows (the same object while they are — the ETag holds).
_REAL_GENRES: dict = {}


def _real_genres(store, rows: list) -> list:
    """``rows`` (genre rows) without the game, group and party names that only
    genre derivation gave (``core/genre_derive.py``): a genre stays when a
    track's own tag names it (``store.genre_tag_count``) or it is one of the
    derived categories / platforms (``genre_derive.vocabulary``); the
    "[No Genre]" row stays."""
    hit = _REAL_GENRES.get(id(rows))
    if hit is not None and hit[0] is rows:
        return hit[1]
    from soniqboom.core import genre_derive
    vocab = genre_derive.vocabulary()
    out = []
    for r in rows:
        if r.get("label"):
            out.append(r)
            continue
        key = (r.get("genre") or "").strip().lower()
        if store.genre_tag_count(key) > 0 or key.casefold() in vocab:
            out.append(r)
    if len(_REAL_GENRES) > 32:
        _REAL_GENRES.clear()
    _REAL_GENRES[id(rows)] = (rows, out)
    return out


_GENRES_REPLY: dict = {}


@router.get("/genres")
async def list_genres(request: Request):
    """The Genres list: real genres unless ``names=1``.  Without ``names``
    and ``scope``: ``[{genre, count}]`` then "[No Genre]" in the store's
    order — the old reply's shape, its rows those of ``names=0``.

    With either: ``{"genres": [...], "names_available": bool, "names":
    bool}`` letters first.  ``names=0`` (also the default) leaves out the
    game, group and party names only genre derivation gave
    (``_real_genres``), ``names=1`` lists them; ``names_available`` is false
    while the server setting "Game and group names as genres"
    (``genre_names_in_genres``) is off — then there are none, and ``names``
    is false.  ``scope=mine|online|all``."""
    names_arg = _names_arg(request)
    legacy = names_arg is None and "scope" not in request.query_params
    scope = _scope_arg(request)
    ck = _sk("genres", scope)
    cached = _cache_get(ck)
    if cached is None:
        store = get_store()
        kw = _kw(store, scope)
        # (a copy: the store's memoised list is served to Subsonic too)
        cached = list(store.aggregate_genres(**kw))
        untagged = _untagged_count(store, "genre", kw)
        if untagged > 0:
            cached.append({"genre": "", "count": untagged, "label": "[No Genre]"})
        _cache_set(ck, cached)
    from soniqboom.core import genre_derive
    available = genre_derive.names_enabled()
    names = available and names_arg is True
    rows = cached if names else _real_genres(get_store(), cached)
    if legacy:
        return _etag_response(request, f"{ck}|bare|names=0", rows)
    ordered = _order.web_order(rows, "genre")
    rk = f"{ck}|names={int(names)}"
    hit = _GENRES_REPLY.get(_ck(rk))
    if hit is None or hit[0] is not ordered or hit[1] != available:
        body = {"genres": ordered, "names_available": available, "names": names}
        hit = _GENRES_REPLY[_ck(rk)] = (ordered, available, body)
    return _etag_response(request, rk, hit[2])


@router.get("/years")
async def list_years(request: Request):
    """``[{year, count}]``, newest first.  ``scope=mine|online|all``."""
    scope = _scope_arg(request)
    ck = _sk("years", scope)
    cached = _cache_get(ck)
    if cached is None:
        store = get_store()
        cached = store.aggregate_years(**_kw(store, scope))
        _cache_set(ck, cached)
    return _etag_response(request, ck, cached)


@router.get("/formats")
async def list_formats(request: Request):
    """Per-format track counts + coarse family — drives the library Galaxy view.

    Each entry is ``{format, count, family}`` where ``family`` is the coarse
    browse-by-family bucket (trackers/chiptune/lossless/lossy/other) the Galaxy
    family filter groups by.
    """
    cached = _cache_get("formats")
    if cached is None:
        store = get_store()
        cached = store.aggregate_formats(primary_only=_dedup_on(store),
                                         exclude=_hidden(store), swap=_swap(store))
        _cache_set("formats", cached)
    return _etag_response(request, "formats", cached)


# The scene browse views: store facet → list name (``/library/<name>``, the
# counts key).  Each row is ``{<facet>: name, count}``; the drill-down is
# ``/search/filter?<facet>=name`` (``store.FACETS``).
_FACET_LISTS = {"composer": "composers", "game": "games", "platform": "platforms",
                "party": "parties"}
_SX_FACETS = frozenset(("composer", "party"))


def _facet_route(facet: str, name: str):
    async def list_facet(request: Request, uid: str | None = Depends(optional_listener_uid)):
        scope = _scope_arg(request)
        # (Composers: the Artists sorts; the other scene views list A–Z)
        sort = _choice(request, "sort", _order.NAME_SORTS if facet == "composer" else ("az",),
                       "az")
        store = get_store()
        if facet in _SX_FACETS:
            await store.search_indexes_ready()
        if facet == "composer":
            await store.composer_index_async()       # (built off the loop)
        # (the store's memo knows when the list changed — some of its writes
        # move no ``_current_agg_seq``; the same rows object while it holds)
        kw = _kw(store, scope)
        rows = store.aggregate_facet(facet, **kw)
        ck = _sk(name, scope)
        entry = _AGG_CACHE.get(_ck(ck))
        if entry is None or entry[1] is not rows:
            _cache_set(ck, rows)
        return _names_reply(request, store, ck, rows, facet, sort, uid, kw)
    list_facet.__name__ = f"list_{name}"
    list_facet.__doc__ = (f"The {name} of the library with track counts — "
                          f"``[{{{facet}, count}}]``, letters first "
                          f"(``store.aggregate_facet``, ``browse_order.web_order``); "
                          f"``scope=mine|online|all``"
                          + ("; ``sort=az|tunes|played`` as ``/artists``" if facet == "composer"
                             else "") + ".")
    router.add_api_route(f"/{name}", list_facet, methods=["GET"])


for _facet, _name in _FACET_LISTS.items():
    _facet_route(_facet, _name)


def _chip_rows(store, kw: dict) -> list:
    """``[{chip, key, count}]`` — the sound chips the library's retro tunes are
    written for (``store.format_chip``: the ``chip:`` operator's keys), in
    ``search_values.CHIP_NAMES``' order; counts as ``chip:<key>`` lists them
    (in the mode of the lists).  The SID models (6581 / 8580) stay search
    values of their own."""
    from soniqboom.core.search_values import CHIP_NAMES
    if store._sx_todo is not None:
        return []
    hide = kw.get("primary_only")
    out = []
    for key, name in CHIP_NAMES.items():
        tids = store._tag_chip.get(key)
        if not tids:
            continue
        n = store._bucket_count(tids, hide, kw.get("exclude"), kw.get("swap") if hide else None)
        if n is None:
            n = store._count_primaries(tids) if hide else len(tids)
        if n:
            out.append({"chip": name, "key": key, "count": n})
    return out


@router.get("/chips")
async def list_chips():
    """The Scene view's Chips list (``_chip_rows``); a row opens
    ``chip:<key>``."""
    store = get_store()
    await store.search_indexes_ready()
    return _chip_rows(store, {"primary_only": _dedup_on(store), "exclude": _hidden(store),
                              "swap": _swap(store)})


def _today():
    import datetime
    return datetime.date.today()


def _search_count(store, q: str, uid: str | None = None) -> int:
    from soniqboom.api.search import search_predicates
    from soniqboom.core import availability
    preds = search_predicates(q, uid)
    ids = store.filter_track_ids(filter_duplicates=_dedup_on(store), swap=_swap(store), **preds)
    excl = availability.hidden(store)
    return sum(1 for i in ids if not (excl and i in excl)) if excl else len(ids)


@router.get("/discover")
async def list_discover(date: str | None = Query(None, max_length=10),
                        weeks: int = Query(6, ge=1, le=26),
                        uid: str | None = Depends(optional_listener_uid)):
    """The Scene view's Discover list: ``[{discover, count, kind, …}]`` —
    ``kind`` ``winners`` (``place_max``: the compo winners / top three of
    every party), ``on-this-day`` (``date`` "MM-DD": the listener's day),
    ``upcoming`` (``weeks``: the party series coming up — ``count`` their
    past editions' tunes, ``parties`` how many series), ``search`` (``q``:
    a preset search, ``scene_discovery.presets``).  Rows of no tracks are
    left out; ``needs_index`` rows say the Demozoo index lacks the party
    dates (an older layout — Settings refreshes it)."""
    from soniqboom.core import demozoo, scene_discovery as sd
    store = get_store()
    await store.search_indexes_ready()
    today = _today()
    rows = []
    for pm, label in ((1, "Compo winners — every party"), (3, "Top three at every party")):
        n = _search_count(store, f"place:<={pm}", uid)
        if n:
            rows.append({"discover": label, "count": n, "kind": "winners", "place_max": pm})
    has_parties = bool(store._facet_sets("party"))
    cal = demozoo.party_calendar() if has_parties else None
    if has_parties and cal is None and demozoo.has_index():
        rows.append({"discover": "On this day and parties coming up — refresh the Demozoo "
                     "index (Settings › Metadata)", "count": 0, "kind": "needs-index"})
    elif cal:
        mo, d = sd.parse_day(date, today)
        on = sd.parties_on(cal, mo, d, today)
        n = len(_visible(store, list(sd.party_ids(store, [p["name"] for p in on]))))
        if n:
            import calendar
            rows.append({"discover": f"On this day — {d} {calendar.month_name[mo]}",
                         "count": n, "kind": "on-this-day", "date": f"{mo:02d}-{d:02d}"})
        ids: set = set()
        n_up = 0
        for u in sd.upcoming(cal, today, weeks):
            mine = sd.party_ids(store, u["past"])
            if mine:
                ids |= mine
                n_up += 1
        n = len(_visible(store, list(ids))) if ids else 0
        if n:
            rows.append({"discover": f"Parties coming up — {n_up} in the next {weeks} weeks",
                         "count": n, "kind": "upcoming", "weeks": weeks, "parties": n_up})
    for pr in sd.presets(today):
        n = _search_count(store, pr["q"], uid if isinstance(uid, str) else None)
        if n:
            rows.append({"discover": pr["label"], "count": n, "kind": "search", "q": pr["q"]})
    return rows


def _rows_of(store, ids, limit: int) -> list:
    from soniqboom.api.tracks import public_tracks
    from soniqboom.core import availability
    return availability.mark_rows(public_tracks([store._meta_dict(i) for i in ids[:limit]]), store)


def _acc_ids(store, ids):
    """``ids`` (a set) without the tracks the current account doesn't see
    (library access, core/access.py) — ``ids`` itself for one that sees all."""
    acc = _access.current()
    if acc is None or not ids:
        return ids
    return {i for i in ids if acc.allows_id(i, store)}


def _visible(store, ids) -> list:
    from soniqboom.core import availability
    excl = availability.hidden(store)
    hide = _dedup_on(store)
    swap = _swap(store)
    if hide:
        keep = set(store.filter_track_ids(filter_duplicates=True, swap=swap))
        ids = [i for i in ids if i in keep]
    return [i for i in ids if not (excl and i in excl)]


@router.get("/on-this-day")
async def on_this_day(date: str | None = Query(None, max_length=10),
                      limit: int = Query(2000, ge=1, le=2000)):
    """The tunes released at the parties held on this month and day in past
    years (``scene_discovery``; ``date`` "MM-DD" — the listener's day, else
    the server's): ``{date, needs_index, parties: [{name, date, count}],
    total, tracks}``, newest party first, by competition and place."""
    from soniqboom.core import demozoo, scene_discovery as sd
    store = get_store()
    await store.search_indexes_ready()
    today = _today()
    mo, d = sd.parse_day(date, today)
    cal = demozoo.party_calendar()
    if cal is None:
        return {"date": f"{mo:02d}-{d:02d}", "needs_index": True, "parties": [], "total": 0,
                "tracks": []}
    parties = []
    ids: set = set()
    for p in sd.parties_on(cal, mo, d, today):
        mine = _acc_ids(store, sd.party_ids(store, [p["name"]]))
        if mine:
            ids |= mine
            parties.append({"name": p["name"], "date": p["start"].isoformat(),
                            "count": len(_visible(store, list(mine)))})
    order = _visible(store, sd.party_order(store, ids))
    return {"date": f"{mo:02d}-{d:02d}", "needs_index": False, "parties": parties,
            "total": len(order), "tracks": _rows_of(store, order, limit)}


@router.get("/upcoming-parties")
async def upcoming_parties(weeks: int = Query(6, ge=1, le=26),
                           series: str | None = Query(None, max_length=200),
                           limit: int = Query(2000, ge=1, le=2000)):
    """The party series whose next edition starts in the coming ``weeks``
    (``scene_discovery.upcoming``, from the Demozoo index's dates — offline):
    ``{needs_index, series: [{key, series, next, date, scheduled, count}]}``
    — ``count``: the library's tunes from its past editions.  With
    ``series`` (a row's ``key``): ``{series, next, date, scheduled, total,
    tracks}`` — those tunes, newest edition first, by competition and
    place."""
    from soniqboom.core import demozoo, scene_discovery as sd
    store = get_store()
    await store.search_indexes_ready()
    cal = demozoo.party_calendar()
    if cal is None:
        return {"needs_index": True, "series": []}
    rows = []
    for u in sd.upcoming(cal, _today(), weeks):
        ids = _acc_ids(store, sd.party_ids(store, u["past"]))
        if not ids:
            continue
        if series is not None:
            if u["key"] != series:
                continue
            order = _visible(store, sd.party_order(store, ids))
            return {"series": u["series"], "next": u["next"], "date": u["date"],
                    "scheduled": u["scheduled"], "total": len(order),
                    "tracks": _rows_of(store, order, limit)}
        n = len(_visible(store, list(ids)))
        if n:
            rows.append({"key": u["key"], "series": u["series"], "next": u["next"],
                         "date": u["date"], "scheduled": u["scheduled"], "count": n})
    if series is not None:
        return {"series": series, "total": 0, "tracks": []}
    return {"needs_index": False, "series": rows}


@router.get("/compo-summary")
async def compo_summary(place_max: int = Query(1, ge=1, le=100)):
    """The compo winners' filters: ``{total, chips: [{key, chip, count}],
    years: [{year, count}], compos: [{name, count}]}`` over the tunes placed
    ``place_max`` or better (``place:<=N``) — the sound chip (``chip:``: the
    list narrows by ``q=place:<=N chip:<key>``), the tune's year (as
    ``year:`` reads it), the competitions most common first (at most 40)."""
    from collections import Counter

    from soniqboom.core.search_values import CHIP_NAMES
    from soniqboom.core.store import format_chip
    store = get_store()
    await store.search_indexes_ready()
    from soniqboom.api.search import search_predicates
    ids = _visible(store, list(store.filter_track_ids(**search_predicates(f"place:<={place_max}"))))
    chips: Counter = Counter()
    years: Counter = Counter()
    comps: Counter = Counter()
    for i in ids:
        t = store._tracks.get(i) or {}
        c = format_chip(t.get("format"))
        if c:
            chips[c] += 1
        y = t.get("year")                # (what the list's ``year:`` key reads)
        if isinstance(y, int) and 1970 <= y <= 2100:
            years[y] += 1
        c = (t.get("scene_compo") or "").strip()
        if c:
            comps[c] += 1
    return {"total": len(ids),
            "chips": [{"key": k, "chip": CHIP_NAMES.get(k, k), "count": n}
                      for k, n in chips.most_common()],
            "years": [{"year": y, "count": years[y]} for y in sorted(years, reverse=True)],
            "compos": [{"name": n, "count": c} for n, c in comps.most_common(40)]}


@router.get("/scene-groups")
async def list_scene_groups(request: Request):
    """Demoscene groups with track counts — the browse facet over the Demozoo
    ``scene_group`` enrichment, letters first.  Empty until the Demozoo apply
    has run.  ``scope=mine|online|all``."""
    scope = _scope_arg(request)
    ck = _sk("scene_groups", scope)
    cached = _cache_get(ck)
    if cached is None:
        store = get_store()
        cached = store.aggregate_scene_group(**_kw(store, scope))
        _cache_set(ck, cached)
    return _etag_response(request, ck, _order.web_order(cached, "scene_group"))
