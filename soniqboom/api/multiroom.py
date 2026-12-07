# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Multi-room sync — named rooms with master/slave WebSocket sync."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from soniqboom.core import access as _access
from soniqboom.core import radiodir

log = logging.getLogger("soniqboom.multiroom")

router = APIRouter(prefix="/multiroom", tags=["multiroom"])


def _now_ms() -> int:
    return int(time.time() * 1000)


def _mono_ms() -> int:
    return int(time.monotonic() * 1000)


@dataclass
class Client:
    client_id: str
    ws: WebSocket
    label: str
    role: str = "slave"        # "master" | "slave"
    last_ping_ts: int = 0
    # The account behind the socket (None before the first user exists): a
    # hello may take over a live connection's id only for the same account.
    user_id: str | None = None


@dataclass
class Room:
    room_id: str
    room_name: str
    clients: dict[str, Client] = field(default_factory=dict)
    master_id: str | None = None
    last_state: dict[str, Any] | None = None   # most recent state_update from master
    current_track: dict[str, Any] | None = None  # last broadcast track (for landing preview)
    # The id of the track the room plays now (``prepare`` / ``state`` /
    # the jukebox / a station): what each member's library access is
    # checked against (``_member_view``).
    current_tid: str | None = None
    # Serialises the master-promotion check so two clients sending
    # ``take_master`` concurrently can't both win.
    master_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_rooms: dict[str, Room] = {}
_rooms_lock = asyncio.Lock()

# A member's send gets this long before the member is dropped.
_SEND_TIMEOUT_S = 2.0
# Close codes the client reads: its id went to a newer connection (another tab
# that shares the id: the client takes a fresh one), or its sends stalled (the
# client just reconnects).
CLOSE_REPLACED = 4409
CLOSE_TOO_SLOW = 4408
# Socket closes run off the caller (a close waits for the peer's reply, up to
# the server's close timeout on a dead link); strong refs until they finish.
_close_tasks: set = set()


# ── Internal helpers ─────────────────────────────────────────────────────────

def _close_soon(ws: WebSocket, code: int) -> None:
    """Close ``ws`` in the background, quietly (it may be closed already)."""
    async def _close():
        try:
            await ws.close(code=code)
        except Exception:
            pass
    task = asyncio.ensure_future(_close())
    _close_tasks.add(task)
    task.add_done_callback(_close_tasks.discard)


def _detach(room: Room, client: Client) -> bool | None:
    """Take ``client`` out of ``room`` if it still holds its slot (a newer
    connection with the same id may have taken it).  Vacates the master and
    drops an emptied room.  Returns None when ``client`` held no slot, else
    whether the master was vacated."""
    if room.clients.get(client.client_id) is not client:
        return None
    room.clients.pop(client.client_id, None)
    is_jukebox = room.room_id == JUKEBOX_ROOM_ID
    # A real client is never the jukebox room's master (it always joins as a
    # slave), so this is already False there; the guard keeps a departing sink
    # from ever nulling the phantom master or wiping the queue's last_state.
    vacated = not is_jukebox and room.master_id == client.client_id
    if vacated:
        room.master_id = None
        room.last_state = None
    if not room.clients and not is_jukebox and _rooms.get(room.room_id) is room:
        # GC empty room, but never the reserved jukebox room: the bridge keeps
        # it alive across the server lifetime (0 clients is normal) so its
        # last_state survives for the next sink that joins.
        _rooms.pop(room.room_id, None)
        log.info("Room removed (empty): %s", room.room_id)
    return vacated


async def _announce_departure(room: Room, vacated: bool) -> None:
    """Tell the rest of a (still live) room that members left."""
    if _rooms.get(room.room_id) is not room:
        return
    if vacated:
        await _broadcast(room.room_id, {
            "type": "master_changed", "ts": _now_ms(),
            "master_id": None,
        })
        await _broadcast(room.room_id, {
            "type": "pause", "ts": _now_ms(),
            "serverEpochMs": _now_ms(),
        })
    await _send_roster(room)


# ── Library access (core/access.py) ─────────────────────────────────────────
# A member whose account doesn't see the track the room plays gets neither
# the track nor its playback: its ``prepare`` turns into a pause plus a
# TRACK_NOT_AVAILABLE notice, and the ``state`` / ``play_at`` / ``seek``
# frames of that track don't reach it.  Stations play for everyone.

TRACK_NOT_AVAILABLE = "TRACK_NOT_AVAILABLE"
_TRACK_FRAMES = ("prepare", "state")             # name the track themselves
_PLAYBACK_FRAMES = ("play_at", "seek")           # act on the room's track


def _track_visible(acc, tid) -> bool:
    if acc is None or not tid:
        return True
    tid = str(tid)
    if tid.startswith("station:"):
        return True
    base = tid.rsplit("~", 1)[0] if "~" in tid else tid   # (a tune of a file)
    return acc.allows_id(base)


def _member_access(user_id: "str | None", cache: dict):
    """The library access of member account ``user_id`` (live — an admin's
    change applies to the next frame); None: sees everything (no account:
    a server without accounts yet — or no user store in this process at all,
    where nobody signs in).  An account that can't be looked up (gone, or
    the user store failing) sees nothing — fail closed."""
    if not user_id:
        return None
    if user_id in cache:
        return cache[user_id]
    from soniqboom.core import users as _users
    if _users._instance is None:
        return None
    try:
        user = _users.get_user_store().get(user_id)
    except Exception:                                   # noqa: BLE001
        user = None
    acc = _access.for_user(user) if user is not None else _access.nothing()
    cache[user_id] = acc
    return acc


def _member_view(room: "Room", data: dict, acc) -> "list[dict]":
    """The frames member access ``acc`` gets for room frame ``data``."""
    if acc is None:
        return [data]
    mtype = data.get("type")
    if mtype in _TRACK_FRAMES:
        if _track_visible(acc, data.get("trackId")):
            return [data]
        if mtype == "state":
            return []
        return [{"type": "pause", "ts": data.get("ts") or _now_ms(),
                 "serverEpochMs": _now_ms()},
                {"type": "error", "ts": _now_ms(), "code": TRACK_NOT_AVAILABLE,
                 "message": "The room plays a track your account can't play."}]
    if mtype in _PLAYBACK_FRAMES and not _track_visible(acc, room.current_tid):
        return []
    return [data]


def _state_for(room: "Room", acc):
    """``room.last_state`` as member access ``acc`` may see it."""
    st = room.last_state
    if st and not _track_visible(acc, st.get("trackId")):
        return None
    return st


async def _broadcast(room_id: str, data: dict, exclude: str | None = None) -> None:
    """Send `data` to every client in `room_id` except optionally one.

    Parallel fan-out with per-client timeout — a single back-pressured
    multiroom slave used to stall every other listener (and master) on
    every state_update / play_at tick.  A member whose send fails or times
    out leaves the room as if it had disconnected: its socket is closed (so
    the client reconnects), the master is vacated if it was the master, and
    the rest of the room gets the new roster.
    """
    room = _rooms.get(room_id)
    if not room:
        return
    targets = [
        client for cid, client in list(room.clients.items())
        if not (exclude and cid == exclude)
    ]
    if not targets:
        return

    accs: dict = {}

    async def _send(client):
        try:
            for frame in _member_view(room, data, _member_access(client.user_id, accs)):
                await asyncio.wait_for(client.ws.send_json(frame), timeout=_SEND_TIMEOUT_S)
            return None
        except Exception:
            return client

    results = await asyncio.gather(
        *(_send(client) for client in targets),
        return_exceptions=True,
    )
    dropped, vacated = False, False
    for r in results:
        if isinstance(r, Client):
            v = _detach(room, r)
            if v is None:
                continue          # already gone, or replaced by a reconnect
            dropped, vacated = True, vacated or v
            log.info("multiroom: dropping %s from %s (send failed)", r.client_id, room_id)
            _close_soon(r.ws, CLOSE_TOO_SLOW)
    if dropped:
        await _announce_departure(room, vacated)


async def notify_station_meta(payload: dict) -> None:
    """Relay a station ``radio_meta`` / ``radio_art`` event to any room that is
    currently streaming that station.  Multi-room members live on the multiroom
    WS (not the library WS the relay normally broadcasts over), so without this
    they'd never see the live now-playing title / cover — only the station name.
    Cheap no-op when no room is playing the sid."""
    sid = payload.get("sid")
    if not sid:
        return
    mtype = payload.get("event")             # "radio_meta" | "radio_art"
    for room in list(_rooms.values()):
        ct = room.current_track
        if ct and ct.get("sid") == sid:
            await _broadcast(room.room_id, {**payload, "type": mtype})


def _roster_payload(room: Room) -> list[dict]:
    return [
        {"client_id": c.client_id, "label": c.label, "role": c.role}
        for c in room.clients.values()
    ]


async def _send_roster(room: Room) -> None:
    if _rooms.get(room.room_id) is not room:
        return                    # removed (and maybe re-created) meanwhile
    await _broadcast(room.room_id, {
        "type": "roster",
        "ts": _now_ms(),
        "clients": _roster_payload(room),
    })


async def _promote_if_needed(room: Room) -> None:
    """If the room has no master, broadcast master_changed{master_id: null}."""
    await _broadcast(room.room_id, {
        "type": "master_changed",
        "ts": _now_ms(),
        "master_id": room.master_id,
    })


# ── Jukebox → multiroom bridge ───────────────────────────────────────────────
#
# The Subsonic jukeboxControl API is a server-owned queue with no on-box sound
# card (SoniqBoom plays in browsers).  We realise its audio by making the
# jukebox a *virtual master* of a reserved multiroom room: any SoniqBoom browser
# that joins the "Jukebox" room plays whatever jukeboxControl is driving, using
# the exact prepare/play_at/pause/seek/state messages a human master emits — so
# the existing slave sync engine plays it with no frontend change.  master_id is
# a phantom (never a real client) so joiners don't see a "master left" banner.
JUKEBOX_ROOM_ID = "__jukebox__"
JUKEBOX_MASTER_ID = "__jukebox_master__"
# Change-detector baseline, keyed by room id so it resets when the room is
# (re)created; the lock serialises the whole notify so two concurrent
# jukeboxControl requests can't interleave a check-then-act across an await.
_jb_last: dict[str, dict] = {}
_jb_bridge_lock = asyncio.Lock()


async def notify_jukebox_room() -> None:
    """Push the current jukebox state to the Jukebox room.  Called after every
    jukeboxControl mutation.  Best-effort — a bridge hiccup must never fail the
    Subsonic command."""
    try:
        from soniqboom.core.jukebox import get_jukebox
        from soniqboom.core.store import get_store
        async with _jb_bridge_lock:
            jb = get_jukebox()
            st = jb.status()
            tid = jb.current_id()
            pos = jb.position()          # float seconds — no int-floor sync drift
            track = get_store().get_track(tid) if tid else None

            # Create/fetch under _rooms_lock — the SAME lock the WS hello handler
            # uses to mutate _rooms — so the two room-creation paths never race
            # (defensive: the critical section is await-free, so on the single
            # event loop it is already atomic, but sharing the lock removes the
            # landmine if a worker or an await is ever added here).
            async with _rooms_lock:
                room = _rooms.get(JUKEBOX_ROOM_ID)
                if room is None:
                    room = Room(room_id=JUKEBOX_ROOM_ID, room_name="Jukebox")
                    _rooms[JUKEBOX_ROOM_ID] = room
                    _jb_last.pop(JUKEBOX_ROOM_ID, None)   # fresh room → fresh baseline
                # The jukebox is the (phantom) master of its room; a real WS
                # client can only ever join it as a slave (enforced in the hello
                # handler), so master_id is only ever None or JUKEBOX_MASTER_ID.
                if room.master_id is None or room.master_id == JUKEBOX_MASTER_ID:
                    room.master_id = JUKEBOX_MASTER_ID

            last = _jb_last.get(JUKEBOX_ROOM_ID) or {"trackId": None, "playing": None}

            # Cache the state so a late joiner syncs immediately from `welcome`.
            # `gain` rides along for a future gain-aware sink (the browser sink
            # currently uses its own volume; jukebox gain is control-plane only).
            room.last_state = {
                "trackId":      tid,
                # Float seconds, matching the prepare/play_at/seek broadcasts —
                # a late joiner syncing from `welcome.last_state` gets the same
                # sub-second precision as a live in-room joiner (status()'s int
                # floor here would re-introduce the ~1s drift position() avoids).
                "position":     pos,
                "playing":      st["playing"],
                "gain":         st["gain"],
                "duration":     (track or {}).get("duration", 0),
                "track":        track,
                "serverMonoMs": _mono_ms(),
            }
            room.current_track = track
            room.current_tid = tid

            # Decide, then COMMIT the baseline BEFORE broadcasting — so a
            # mid-broadcast error can't leave the change-detector stale (the lock
            # already rules out a concurrent writer).
            track_changed = tid != last["trackId"]
            was_playing   = last["playing"]
            _jb_last[JUKEBOX_ROOM_ID] = {"trackId": tid, "playing": st["playing"]}

            if track_changed:
                if tid:
                    # Load the new track on every member (barrier prepare), then,
                    # if playing, start it.  Fire-and-forget play_at (no ready-ack
                    # wait): a jukebox sink is typically a single device.
                    await _broadcast(JUKEBOX_ROOM_ID, {
                        "type": "prepare", "ts": _now_ms(),
                        "trackId": tid, "track": track,
                        "seek": pos, "barrierId": str(uuid.uuid4()),
                    })
                    if st["playing"]:
                        await _broadcast(JUKEBOX_ROOM_ID, {
                            "type": "play_at", "ts": _now_ms(),
                            "serverEpochMs": _now_ms() + 600, "positionAtStart": pos,
                        })
                else:
                    # Queue emptied (clear / removed the last track) — stop the
                    # sink instead of leaving it playing the old track.
                    await _broadcast(JUKEBOX_ROOM_ID, {
                        "type": "pause", "ts": _now_ms(), "serverEpochMs": _now_ms(),
                    })
            else:
                # Same track — sync play / pause / position.
                if st["playing"] and was_playing is not True:
                    await _broadcast(JUKEBOX_ROOM_ID, {
                        "type": "play_at", "ts": _now_ms(),
                        "serverEpochMs": _now_ms() + 200, "positionAtStart": pos,
                    })
                elif not st["playing"] and was_playing is not False:
                    await _broadcast(JUKEBOX_ROOM_ID, {
                        "type": "pause", "ts": _now_ms(), "serverEpochMs": _now_ms(),
                    })
                elif st["playing"]:
                    await _broadcast(JUKEBOX_ROOM_ID, {
                        "type": "seek", "ts": _now_ms(),
                        "position": pos, "serverEpochMs": _now_ms(),
                    })
    except Exception:
        log.debug("jukebox→multiroom bridge notify failed", exc_info=True)


# ── REST endpoints ───────────────────────────────────────────────────────────

@router.get("/rooms")
async def list_rooms():
    """Snapshot of all active rooms (for the landing page)."""
    out = []
    acc = _access.current()             # (a track the account can't see: not named)
    for r in _rooms.values():
        # The reserved jukebox room is a phantom-mastered audio sink for the
        # Subsonic jukebox bridge — it must never appear as a user-joinable room
        # in the landing-page list.
        if r.room_id == JUKEBOX_ROOM_ID:
            continue
        ct = r.current_track if _track_visible(acc, r.current_tid) else None
        out.append({
            "room_id":       r.room_id,
            "room_name":     r.room_name,
            "client_count":  len(r.clients),
            "has_master":    r.master_id is not None,
            "current_track": (
                {"title": ct.get("title"),
                 "artist": ct.get("artist")}
                if ct else None
            ),
        })
    return out


@router.get("/state/{room_id}")
async def room_state(room_id: str):
    """Debug snapshot of a single room."""
    r = _rooms.get(room_id)
    # The reserved jukebox room is internal to the Subsonic bridge; don't expose
    # its debug state (keep it fully invisible to the REST surface).
    if not r or room_id == JUKEBOX_ROOM_ID:
        raise HTTPException(404, f"No room: {room_id}")
    return {
        "room_id":   r.room_id,
        "room_name": r.room_name,
        "master_id": r.master_id,
        "clients":   _roster_payload(r),
        "last_state": _state_for(r, _access.current()),
    }


class PlayStationBody(BaseModel):
    sid: str
    v: int = 0


@router.post("/{room_id}/play_station")
async def play_station(room_id: str, body: PlayStationBody):
    """Stream an internet-radio station to every member of a room.

    Unlike library-track playback (master-driven, position-synced), a live
    station has no seekable position: every member just loads the shared,
    hub-backed relay URL and plays at the live edge.  Because they all pull the
    SAME StationHub, one upstream connection feeds the whole room — this is the
    feature the hub was built for.  Any authenticated user may push a station to
    a room (the endpoint is behind the /api auth middleware).
    """
    room = _rooms.get(room_id)
    if not room:
        raise HTTPException(404, f"No room: {room_id}")
    st = await radiodir.resolve_station(body.sid)
    if not st:
        raise HTTPException(404, "Unknown station")
    streams = st.get("streams") or []
    if not streams:
        raise HTTPException(404, "Station has no playable streams")
    v = min(max(body.v, 0), len(streams) - 1)
    # Same-origin, hub-backed URL every member (browser) pulls.  The sid is
    # path-encoded; the relay route re-validates it (SSRF) and shares one hub.
    url = f"/api/stations/relay/{quote(body.sid, safe='')}?v={v}"
    track = {
        "id":         f"station:{body.sid}",
        "sid":        body.sid,
        "title":      st.get("name") or "Live radio",
        "artist":     "Live radio",
        "is_station": True,
        "cover_art":  st.get("favicon") or None,
        "url":        url,
    }
    room.current_track = track
    room.current_tid = track["id"]
    # Broadcast a live-stream directive to EVERY member (master + slaves): load
    # the URL and play now, bypassing the seekable-position sync path.
    await _broadcast(room_id, {
        "type":    "play_station",
        "ts":      _now_ms(),
        "sid":     body.sid,
        "v":       v,
        "url":     url,
        "station": {"name": st.get("name"), "favicon": st.get("favicon")},
        "track":   track,
    })
    log.info("Room %s → play station %s (%s)", room_id, body.sid, st.get("name"))
    return {"ok": True, "room_id": room_id, "sid": body.sid, "v": v, "url": url}


# ── WebSocket endpoint ──────────────────────────────────────────────────────

def _ws_auth_ok(ws: WebSocket) -> bool:
    """Gate a WS on the sb_session cookie.  Pre-bootstrap installs (no
    users at all) keep the old anonymous-open behaviour so single-user
    setups aren't broken on upgrade."""
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        return True
    if not store.has_any():
        return True
    cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
    if not cookie:
        return False
    user = store.lookup_session(cookie)
    return user is not None and user.enabled


def _ws_session_still_valid(ws: WebSocket) -> bool:
    """Cheap revalidation called on every incoming message.

    Without this, a user disabled or demoted mid-session would keep
    pushing state_update / play_at messages to other clients in the
    room until they disconnected on their own.  Looking the session up
    in the in-memory dict is a single read, so the overhead is
    negligible vs the cost of an audio decision being driven by a
    revoked operator.
    """
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        return True
    if not store.has_any():
        return True
    cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
    if not cookie:
        return False
    user = store.lookup_session(cookie)
    return user is not None and user.enabled


def _resolve_ws_user(ws: WebSocket):
    """Return the account (``User``) behind the WS cookie, or None
    (pre-bootstrap, no cookie, or a session that no longer resolves).

    Used to register the socket with ``api.users`` so an admin demote /
    disable / delete on the user can broadcast-close the socket
    immediately — without this, the multiroom socket survived
    revocation until the next inbound message (R2 finding).
    """
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        return None
    if not store.has_any():
        return None
    cookie = ws.cookies.get("sb_session") if hasattr(ws, "cookies") else None
    if not cookie:
        return None
    return store.lookup_session(cookie)


@router.websocket("/ws")
async def multiroom_ws(ws: WebSocket):
    """One WS endpoint handles all rooms; first `hello` message assigns room."""
    if not _ws_auth_ok(ws):
        await ws.close(code=4401)
        return
    # Register this socket with the user registry so admin-driven
    # revocation can close it.  Lazy-import to avoid circular deps.  The
    # account and its standing as this session lookup sees them, taken now
    # because the accept below yields.
    _user = _resolve_ws_user(ws)
    _account_id: str | None = _user.id if _user is not None else None
    _registered_user_id: str | None = _account_id
    _standing = None
    if _user is not None:
        try:
            from soniqboom.api.users import ws_standing
            _standing = ws_standing(_user)
        except Exception:
            pass
    await ws.accept()
    _revoked = None
    if _registered_user_id:
        try:
            from soniqboom.api.users import register_open_ws
            register_open_ws(_registered_user_id, ws, _standing)
        except Exception:
            _registered_user_id = None
    if _registered_user_id:
        # A change that landed during the accept (with no await between
        # the two calls, a later reload sees the socket registered).
        try:
            from soniqboom.api.users import ws_revoked_since_admitted
            _revoked = ws_revoked_since_admitted(_registered_user_id, ws)
        except Exception:
            _revoked = None
    client: Client | None = None
    room: Room | None = None

    try:
        if _revoked:
            await ws.close(code=4401)
            return
        while True:
            msg = await ws.receive_json()
            # Per-message auth re-check: a user disabled/demoted between
            # initial WS accept and now must stop driving the room.  Close
            # with 4401 (custom "auth revoked") so the client surfaces it
            # distinctly from a transport error.
            if not _ws_session_still_valid(ws):
                try:
                    await ws.close(code=4401)
                except Exception:
                    pass
                return
            mtype = msg.get("type")

            # ── First message must be `hello` ──────────────────────────────
            if client is None:
                if mtype != "hello":
                    await ws.send_json({
                        "type": "error", "ts": _now_ms(),
                        "code": "NO_HELLO", "message": "First message must be 'hello'",
                    })
                    await ws.close(code=1008)
                    return

                client_id   = msg.get("client_id") or str(uuid.uuid4())
                room_id     = msg.get("room_id")   or str(uuid.uuid4())
                room_name   = (msg.get("room_name") or "Room").strip()[:64]
                role_wanted = msg.get("role_wanted", "slave")
                label       = (msg.get("label") or "Device").strip()[:64]

                replaced: Client | None = None
                took_free_master = False
                async with _rooms_lock:
                    room = _rooms.get(room_id)
                    if room is None:
                        room = Room(room_id=room_id, room_name=room_name)
                        _rooms[room_id] = room
                        log.info("Room created: %s (%s)", room_id, room_name)

                    old = room.clients.get(client_id)
                    if old is not None and (old.user_id != _account_id
                                            or not msg.get("id_per_tab")):
                        # Never take a live member's slot for another account
                        # (an id read off the roster, say), nor for a build
                        # that shares one id between its tabs (two such tabs
                        # would take each other's slot on every reconnect):
                        # this socket joins under a fresh id instead (the
                        # welcome carries it, and the client keeps it).
                        client_id, old = str(uuid.uuid4()), None
                    client = Client(client_id=client_id, ws=ws, label=label,
                                    user_id=_account_id)

                    if room_id == JUKEBOX_ROOM_ID:
                        # Reserved jukebox room: the Subsonic jukebox is the
                        # permanent phantom master.  A real WS client may only
                        # ever be a slave sink here — it can neither seize
                        # mastership on join nor (see take_master) via take_master,
                        # so it can never hijack or, on leaving, vacate the room.
                        room.master_id = JUKEBOX_MASTER_ID
                        client.role = "slave"
                    elif old is not None and room.master_id == client_id:
                        # A reconnect (or a second tab sharing the id) while
                        # the old socket is still open: the new connection
                        # takes the old one's place, so a master stays master.
                        client.role = "master"
                    elif role_wanted == "master" and room.master_id is None:
                        client.role = "master"
                        room.master_id = client_id
                        took_free_master = True
                    else:
                        client.role = "slave"

                    room.clients[client_id] = client
                    replaced = old
                if replaced is not None:
                    # The old socket's handler sees it lost its slot and ends
                    # without vacating anything; the client behind it (if
                    # any is left) reads the close code.
                    _close_soon(replaced.ws, CLOSE_REPLACED)

                # Snapshot reply to this client
                await ws.send_json({
                    "type": "welcome", "ts": _now_ms(),
                    "your_role":   client.role,
                    "client_id":   client.client_id,
                    "room_id":     room.room_id,
                    "room_name":   room.room_name,
                    "master_id":   room.master_id,
                    "clients":     _roster_payload(room),
                    "last_state":  _state_for(room, _access.for_user(_user)),
                    # The room had no master and this socket became it: a
                    # master that rejoins restarts the members it left paused.
                    "master_was_vacant": took_free_master,
                })
                if (took_free_master and len(room.clients) > 1
                        and _rooms.get(room.room_id) is room):
                    # A master back in a room it left (its link dropped, or the
                    # room dropped it for a stalled send): the members still
                    # show "master left", so tell them it is back.
                    await _broadcast(room.room_id, {
                        "type": "master_changed", "ts": _now_ms(),
                        "master_id": room.master_id,
                    }, exclude=client.client_id)
                # Tell the rest of the room who joined
                await _send_roster(room)
                continue

            # ── Subsequent messages ────────────────────────────────────────

            if room.clients.get(client.client_id) is not client:
                # This socket's slot went to a newer connection with its id,
                # or the room dropped it (a stalled send): it no longer
                # speaks for anyone.
                break

            if mtype == "ping":
                # Echo pong back with server monotonic for skew estimation
                await ws.send_json({
                    "type": "pong", "ts": _now_ms(),
                    "nonce":         msg.get("nonce"),
                    "clientMonoMs":  msg.get("clientMonoMs"),
                    "serverMonoMs":  _mono_ms(),
                })
                continue

            if mtype == "pong":
                # Server-initiated probes — not used in v1; accept silently.
                continue

            if mtype == "bye":
                break

            if mtype == "take_master":
                if room.room_id == JUKEBOX_ROOM_ID:
                    # The reserved jukebox room is always phantom-mastered by the
                    # Subsonic bridge; a client can never take it.
                    await ws.send_json({
                        "type": "error", "ts": _now_ms(),
                        "code": "MASTER_LOCKED",
                        "message": "The jukebox room is controlled by the server.",
                    })
                    continue
                # Serialised check-then-set so two clients sending
                # ``take_master`` at the same time can't both become master.
                async with room.master_lock:
                    if room.master_id is None:
                        room.master_id = client.client_id
                        client.role = "master"
                        promoted = True
                    else:
                        promoted = False
                if promoted:
                    await _broadcast(room.room_id, {
                        "type": "master_changed", "ts": _now_ms(),
                        "master_id": room.master_id,
                    })
                    await _send_roster(room)
                else:
                    await ws.send_json({
                        "type": "error", "ts": _now_ms(),
                        "code": "MASTER_LOCKED",
                        "message": "Room already has a master",
                    })
                continue

            if mtype == "ready":
                # Slave finished preloading — forward to the room's master so
                # the barrier can release play_at once all slaves are ready.
                master = room.clients.get(room.master_id) if room.master_id else None
                if master is not None and master.ws is not ws:
                    try:
                        await master.ws.send_json({
                            "type":      "ready",
                            "ts":        _now_ms(),
                            "clientId":  client.client_id,
                            "barrierId": msg.get("barrierId"),
                            "trackId":   msg.get("trackId"),
                        })
                    except Exception:
                        pass
                continue

            # The following messages are master-only.
            if client.role != "master":
                # Slaves silently ignore state-writing messages they shouldn't send.
                continue

            if mtype == "state_update":
                # Authoritative state from master — cache + relay to room.
                room.last_state = {
                    "trackId":         msg.get("trackId"),
                    "position":        msg.get("position", 0),
                    "playing":         msg.get("playing", False),
                    "duration":        msg.get("duration", 0),
                    "track":           msg.get("track"),
                    "sampledAtServer": msg.get("sampledAtServer"),
                    "serverMonoMs":    _mono_ms(),
                }
                room.current_track = msg.get("track")
                room.current_tid = msg.get("trackId")
                await _broadcast(room.room_id, {
                    "type": "state", "ts": _now_ms(),
                    **room.last_state,
                }, exclude=client.client_id)
                continue

            if mtype == "prepare":
                # Master initiated a track-change barrier.
                barrier_id = msg.get("barrierId") or str(uuid.uuid4())
                room.current_tid = msg.get("trackId")
                await _broadcast(room.room_id, {
                    "type": "prepare", "ts": _now_ms(),
                    "trackId":   msg.get("trackId"),
                    "path":      msg.get("path"),
                    "seek":      msg.get("seek", 0),
                    "barrierId": barrier_id,
                    "track":     msg.get("track"),
                }, exclude=client.client_id)
                continue

            if mtype == "play_at":
                # Master picked an absolute wall-clock start time; relay to slaves.
                await _broadcast(room.room_id, {
                    "type": "play_at", "ts": _now_ms(),
                    "serverEpochMs":    msg.get("serverEpochMs"),
                    "positionAtStart":  msg.get("positionAtStart", 0),
                }, exclude=client.client_id)
                continue

            if mtype == "seek":
                await _broadcast(room.room_id, {
                    "type": "seek", "ts": _now_ms(),
                    "position":      msg.get("position", 0),
                    "serverEpochMs": msg.get("serverEpochMs"),
                }, exclude=client.client_id)
                continue

            if mtype == "pause":
                await _broadcast(room.room_id, {
                    "type": "pause", "ts": _now_ms(),
                    "serverEpochMs": msg.get("serverEpochMs"),
                }, exclude=client.client_id)
                continue

            # Unknown message type — ignore silently.

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("multiroom ws error: %s", exc)
    finally:
        if _registered_user_id:
            try:
                from soniqboom.api.users import unregister_open_ws
                unregister_open_ws(_registered_user_id, ws)
            except Exception:
                pass
        if client is not None and room is not None:
            # Only while this socket still holds its slot: the late cleanup of
            # a socket a reconnect replaced (or the room already dropped) must
            # neither evict the new connection nor vacate its master.
            vacated = _detach(room, client)
            if vacated is not None:
                await _announce_departure(room, vacated)
