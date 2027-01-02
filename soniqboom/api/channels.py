# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Channels (``core/channels.py``, ``core/channel_stream.py``): the URLs a
device plays and the owner's management API.

Public, no sign-in — the token in the path is the capability (as a share
link's): ``GET|HEAD /channels/<token>/stream.mp3`` (``.aac`` for an AAC
channel) — the endless stream; ``GET /channels/<token>/listen.m3u`` and
``listen.pls`` — one-entry playlists naming it, for receivers that take a
playlist file.  Each answers 404 alike for an unknown, revoked or rotated
token, a channel whose owner can't have channels any more, and while
Settings › Services › Channels is off.

The stream's headers are an internet-radio server's: ``Content-Type``
(``audio/mpeg`` / ``audio/aac``), ``icy-name``, ``icy-br``, ``icy-pub: 0``,
``Content-Length: HTTP10_LENGTH`` and ``Connection: close`` (an endless body,
sent plain — not chunked — to every client: see ``_PlainStream``),
``Cache-Control: no-cache``,
``X-Accel-Buffering: no`` (a buffering proxy passes it on as it comes).  A
client that sends ``Icy-MetaData: 1`` gets ``icy-metaint: 16000`` and an ICY
metadata block after every 16 000 audio bytes — ``StreamTitle='Artist -
Title';`` where the title changes (at the byte its track starts), a zero
length byte elsewhere.  ``HEAD`` answers the headers without starting the
channel.  Limits: ``MAX_RUNNING`` channels encoding at once, and
``MAX_RUNNING_PER_USER`` of one account's (503 for a further one, admins'
included), ``MAX_LISTENERS`` per channel (503), ``MAX_LISTENERS_PER_CLIENT``
per channel from one address (429).

Management (``/api/channels``, a signed-in account; admin and edit accounts
make channels — ``channels.CHANNEL_ROLES``): list (own; ``all=1`` every
account's, admins), create from a playlist the account may read, change the
name / format, ``new-url`` (the old URL ends at once), ``revoke`` (the URL
ends; the channel stays), delete.  An administrator may revoke or delete any
account's channel, and ``stop`` one that plays: its listeners are cut and
its processes end; the channel and its URL stay (the next listener starts it
again).
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from soniqboom.api.users import require_admin, require_user
from soniqboom.core import channels as _ch
from soniqboom.core import channel_stream as _cs
from soniqboom.core.station_hub import _SENTINEL
from soniqboom.core.users import User

log = logging.getLogger(__name__)

router = APIRouter(prefix="/channels", tags=["channels"])
public = APIRouter(tags=["channels-public"], include_in_schema=False)

METAINT = 16000
LIVE_CHECK_S = 5.0
_listeners: dict[tuple, int] = {}       # (channel id, client) → open streams


# uvicorn frames every body without a Content-Length as chunked, which an
# HTTP/1.0 client can't take and some HTTP/1.1 internet-radio players and
# receivers handle badly — so every client is told a length this large (as
# the relay's "file" mode does; under 2^31 for a 32-bit parser) and gets the
# audio plain: about 23 h of 192 kbit/s, after which the connection closes
# and the player reconnects.
HTTP10_LENGTH = 2_000_000_000


class _PlainStream(Response):
    """The stream for every client (HTTP/1.0 and 1.1): ``body`` sent as it
    comes, under ``Content-Length: HTTP10_LENGTH`` and ``Connection: close``;
    gives its seat back however it ends.

    It ends when the client goes (an ``http.disconnect``) or the body ends
    (the channel stopped): then it returns without the closing empty body
    message, and uvicorn closes the connection (logging one error line that
    the response wasn't completed — a server-side cut of a listener)."""

    def __init__(self, body, seat, media_type: str, headers: dict):
        super().__init__(status_code=200, media_type=media_type,
                         headers={**headers, "Content-Length": str(HTTP10_LENGTH),
                                  "Connection": "close"})
        self._chunks, self._seat = body, seat

    async def __call__(self, scope, receive, send) -> None:
        async def _gone():
            while (await receive())["type"] != "http.disconnect":
                pass

        async def _pour():
            await send({"type": "http.response.start", "status": self.status_code,
                        "headers": self.raw_headers})
            sent = 0
            async for chunk in self._chunks:
                chunk = chunk[:HTTP10_LENGTH - sent]
                if chunk:
                    await send({"type": "http.response.body", "body": chunk,
                                "more_body": True})
                    sent += len(chunk)
                if sent >= HTTP10_LENGTH:
                    await send({"type": "http.response.body", "body": b"",
                                "more_body": False})
                    return

        loop = asyncio.get_running_loop()
        pour = loop.create_task(_pour(), name="channel-listener")
        gone = loop.create_task(_gone(), name="channel-listener-gone")
        try:
            await asyncio.wait({pour, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (pour, gone):
                t.cancel()
            await asyncio.gather(pour, gone, return_exceptions=True)
            await self._chunks.aclose()
            self._seat.leave()


def _not_found() -> HTTPException:
    return HTTPException(404, "This channel doesn't exist or its URL was revoked.")


def _resolve(token: str) -> dict:
    """The live record behind ``token`` — 404 for anything else."""
    if not _ch.channels_enabled():
        raise HTTPException(404, "Not found")
    rec = _ch.get_channel_store().by_token(token)
    if not _ch.live(rec):
        raise _not_found()
    return rec


def _client(request: Request) -> str:
    from soniqboom.core.users import client_key
    return client_key(request.client.host if request.client else "")


def _latin1(s: str) -> str:
    return s.encode("latin-1", "replace").decode("latin-1")


def _stream_headers(rec: dict, meta: bool) -> dict:
    h = {"icy-name": _latin1(rec["name"]) or "Channel", "icy-br": str(rec["bitrate"]),
         "icy-pub": "0", "icy-description": "SoniqBoom channel",
         "Cache-Control": "no-cache, no-store", "Accept-Ranges": "none",
         "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"}
    if meta:
        h["icy-metaint"] = str(METAINT)
    return h


def meta_block(title: str) -> bytes:
    """One ICY metadata block: the length byte (×16) and
    ``StreamTitle='…';`` padded with NULs."""
    t = "".join(ch for ch in (title or "") if ch >= " ")
    t = t.encode("utf-8")[:4000].decode("utf-8", "ignore")
    body = f"StreamTitle='{t}';".encode("utf-8")
    body += b"\x00" * ((-len(body)) % 16)
    return bytes([len(body) // 16]) + body


def _still_live(token: str, run) -> bool:
    rec = _ch.get_channel_store().by_token(token)
    return rec is not None and rec["id"] == run.cid and _ch.live(rec)


def _release(key: tuple) -> None:
    n = _listeners.get(key, 0) - 1
    if n > 0:
        _listeners[key] = n
    else:
        _listeners.pop(key, None)


class _Seat:
    """One listener's place: its hub subscription and its count in
    ``_listeners`` (reserved by the route before the hub started) — given
    back exactly once by ``leave()`` (from the body's end, or from the
    response when the body never started: a client gone before the first
    byte).  ``start``: the stream byte its first burst byte is, taken with
    the subscription (the ICY titles' positions count from it)."""

    def __init__(self, hub, run, key: tuple):
        self.hub, self.key = hub, key
        self.q, self.burst = hub.subscribe()
        self.start = run.out_bytes - sum(len(b) for b in self.burst)
        self._left = False

    def leave(self) -> None:
        if self._left:
            return
        self._left = True
        self.hub.unsubscribe(self.q)
        _release(self.key)


async def _listen(seat: _Seat, run, token: str, metaint: int):
    """One listener's body: the hub's audio (burst first), with ICY
    metadata interleaved when asked."""
    q, burst = seat.q, seat.burst
    pos = seat.start
    left, said, checked = metaint, None, time.monotonic()

    def framed(chunk: bytes) -> bytes:
        nonlocal left, said, pos
        if not metaint:
            pos += len(chunk)
            return chunk
        out = bytearray()
        while chunk:
            take = chunk[:left]
            out += take
            chunk = chunk[len(take):]
            left -= len(take)
            pos += len(take)
            if left == 0:
                title = run.title_at(pos)
                if title != said:
                    out += meta_block(title)
                    said = title
                else:
                    out += b"\x00"
                left = metaint
        return bytes(out)

    try:
        for chunk in burst:
            yield framed(chunk)
        while True:
            try:
                item = await asyncio.wait_for(q.get(), LIVE_CHECK_S)
            except asyncio.TimeoutError:
                item = None                 # (nothing came: still checked below)
            if item is _SENTINEL:
                break
            now = time.monotonic()
            if now - checked >= LIVE_CHECK_S:
                checked = now
                if not _still_live(token, run):
                    break
            if item is not None:
                yield framed(item)
    finally:
        seat.leave()


@public.api_route("/channels/{token}/stream.{ext}", methods=["GET", "HEAD"])
async def channel_stream(token: str, ext: str, request: Request):
    rec = _resolve(token)
    if ext != _ch.CODECS[rec["codec"]][3]:
        raise _not_found()
    meta = request.headers.get("icy-metadata", "").strip() == "1"
    headers = _stream_headers(rec, meta)
    mime = _ch.CODECS[rec["codec"]][2]
    if request.method == "HEAD":
        resp = Response(status_code=200, media_type=mime, headers=headers)
        del resp.headers["content-length"]
        return resp
    key = (rec["id"], _client(request))
    if _listeners.get(key, 0) >= _ch.MAX_LISTENERS_PER_CLIENT:
        raise HTTPException(429, "Too many streams of this channel from your address.",
                            headers={"Retry-After": "10"})
    # (reserved before the hub starts: requests arriving together while it
    # starts count too; given back below on failure, else by the seat)
    _listeners[key] = _listeners.get(key, 0) + 1
    try:
        seat = await _seat_for(rec, key)
    except BaseException:
        _release(key)
        raise
    run = seat.run
    body = _listen(seat, run, token, METAINT if meta else 0)
    return _PlainStream(body, seat, mime, headers)


async def _seat_for(rec: dict, key: tuple) -> "_Seat":
    try:
        hub = await _cs.hub_for(rec)
    except _cs.ChannelOwnerBusy:
        raise HTTPException(503, "The account this channel belongs to already has as many "
                                 f"channels playing as it may ({_ch.MAX_RUNNING_PER_USER}).",
                            headers={"Retry-After": "60"})
    except _cs.ChannelBusy:
        raise HTTPException(503, "Too many channels are playing on this server right now.",
                            headers={"Retry-After": "60"})
    except _cs.ChannelGone:
        raise _not_found()
    except _cs.ChannelEmpty:
        raise HTTPException(503, "Nothing in this channel's playlist can play right now.",
                            headers={"Retry-After": "60"})
    except HTTPException:
        raise
    except Exception:                                       # noqa: BLE001
        cur = _ch.get_channel_store().get(rec["id"])
        if cur is None or cur.get("token") != rec.get("token") or not _ch.live(cur):
            raise _not_found()          # (its URL ended while it started)
        log.warning("Channel %s could not start", rec["id"], exc_info=True)
        raise HTTPException(503, "This channel could not start.", headers={"Retry-After": "30"})
    run = getattr(hub, "channel_run", None)
    if hub._closed:
        # (an admin's Stop ended this stream while this request joined it)
        raise HTTPException(503, "This channel was just stopped.", headers={"Retry-After": "5"})
    if run is None or hub.subscriber_count >= _ch.MAX_LISTENERS:
        hub.release_unused()
        raise HTTPException(503, "This channel has as many listeners as it can take.",
                            headers={"Retry-After": "60"})
    seat = _Seat(hub, run, key)
    seat.run = run
    return seat


def _base(request: Request) -> str:
    from soniqboom.api.shares import public_base
    return public_base(request)


def _fname(rec: dict) -> str:
    """The channel's name as a plain file name (letters, digits, - _ .)."""
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "-", rec.get("name") or "").strip("-.")[:60] or "channel"


def stream_url(base: str, rec: dict) -> "str | None":
    if not rec.get("token"):
        return None
    return f"{base}/channels/{rec['token']}/stream.{_ch.CODECS[rec['codec']][3]}"


@public.get("/channels/{token}/listen.m3u")
async def channel_m3u(token: str, request: Request):
    rec = _resolve(token)
    name = rec["name"].replace("\n", " ")
    body = f"#EXTM3U\n#EXTINF:-1,{name}\n{stream_url(_base(request), rec)}\n"
    return Response(content=body.encode("utf-8"), media_type="audio/x-mpegurl; charset=utf-8",
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": f'inline; filename="{_fname(rec)}.m3u"'})


@public.get("/channels/{token}/listen.pls")
async def channel_pls(token: str, request: Request):
    rec = _resolve(token)
    body = ("[playlist]\nNumberOfEntries=1\n"
            f"File1={stream_url(_base(request), rec)}\nTitle1={rec['name']}\nLength1=-1\n"
            "Version=2\n")
    return Response(content=body.encode("utf-8"), media_type="audio/x-scpls; charset=utf-8",
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": f'inline; filename="{_fname(rec)}.pls"'})


# ── management ──────────────────────────────────────────────────────────────

def _playlist_info(rec: dict) -> "dict | None":
    from soniqboom.core.store import get_store
    pl = get_store().get_playlist(rec.get("playlist") or "")
    if pl is None:
        return None
    return {"id": pl["id"], "name": str(pl.get("name") or ""), "smart": bool(pl.get("query"))}


def mgmt_record(rec: dict, base: str, *, with_owner: bool = False) -> dict:
    user = _ch.owner_of(rec)
    tok = rec.get("token")
    out = {
        "id": rec["id"], "name": rec["name"], "codec": rec["codec"], "bitrate": rec["bitrate"],
        "playlist": _playlist_info(rec), "created": rec["created"],
        "url": stream_url(base, rec),
        "m3u": f"{base}/channels/{tok}/listen.m3u" if tok else None,
        "pls": f"{base}/channels/{tok}/listen.pls" if tok else None,
        "paused": _ch.paused_reason(rec, user),
        **_cs.status(rec["id"]),
    }
    if with_owner:
        out["owner"] = user.username if user is not None else None
    return out


def _require_on() -> None:
    if not _ch.channels_enabled():
        raise HTTPException(404, "Channels are turned off on this server.")


def _require_maker(user: User) -> None:
    if not _ch.owner_may(user):
        raise HTTPException(403, "Your account can't make channels.")


class CreateChannelBody(BaseModel):
    playlist_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(default="", max_length=200)
    codec: str = Field(default=_ch.DEFAULT_CODEC, max_length=8)
    bitrate: int = Field(default=0, ge=0, le=512)


class UpdateChannelBody(BaseModel):
    name: "str | None" = Field(default=None, max_length=200)
    codec: "str | None" = Field(default=None, max_length=8)
    bitrate: "int | None" = Field(default=None, ge=0, le=512)


def _limits() -> dict:
    return {"per_user": _ch.MAX_PER_USER, "running": _ch.MAX_RUNNING,
            "running_per_user": _ch.MAX_RUNNING_PER_USER,
            "listeners": _ch.MAX_LISTENERS,
            "codecs": {k: {"bitrates": list(v[0]), "default": v[1]} for k, v in _ch.CODECS.items()}}


@router.get("")
async def list_channels(request: Request, all: bool = Query(default=False),
                        user: User = Depends(require_user)):
    # (listed, revoked and deleted while the service is off too: a URL that
    # leaked can be ended without turning channels on first)
    store = _ch.get_channel_store()
    base = _base(request)
    if all:
        if user.role != "admin":
            raise HTTPException(403, "Admins only.")
        recs, own = store.list_all(), False
    else:
        recs, own = store.list_for(user.id), True
    return {"channels": [mgmt_record(r, base, with_owner=not own) for r in recs],
            "can_create": _ch.owner_may(user), "enabled": _ch.channels_enabled(),
            "limits": _limits()}


@router.post("")
async def create_channel(body: CreateChannelBody, request: Request,
                         user: User = Depends(require_user),
                         sb_session: "str | None" = Cookie(default=None)):
    from soniqboom.api.shares import web_made
    from soniqboom.core.store import get_store
    _require_on()
    _require_maker(user)
    made = web_made(user, sb_session)
    store = get_store()
    pl = store.get_playlist(body.playlist_id)
    if pl is None or not store.playlist_readable(pl, user.id):
        raise HTTPException(404, "Playlist not found.")
    try:
        codec, rate = _ch.check_codec(body.codec, body.bitrate or None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    name = _ch.clean_name(body.name) or _ch.clean_name(pl.get("name")) or "Channel"
    try:
        rec = await asyncio.to_thread(_ch.get_channel_store().create, user.id, name=name,
                                      playlist=pl["id"], codec=codec, bitrate=rate, made=made)
    except _ch.ChannelLimit as e:
        raise HTTPException(409, str(e))
    return mgmt_record(rec, _base(request))


def _owned(cid: str, user: User, *, admin_ok: bool = False) -> dict:
    rec = _ch.get_channel_store().get(cid)
    if rec is None or (rec["owner"] != user.id and not (admin_ok and user.role == "admin")):
        raise HTTPException(404, "Channel not found.")
    return rec


@router.patch("/{cid}")
async def update_channel(cid: str, body: UpdateChannelBody, request: Request,
                         user: User = Depends(require_user)):
    _require_on()
    rec = _owned(cid, user)
    _require_maker(user)
    fields: dict = {}
    if body.name is not None:
        fields["name"] = body.name
    if body.codec is not None or body.bitrate is not None:
        try:
            fields["codec"], fields["bitrate"] = _ch.check_codec(
                body.codec if body.codec is not None else rec["codec"], body.bitrate or None)
        except ValueError as e:
            raise HTTPException(400, str(e))
    out = await asyncio.to_thread(_ch.get_channel_store().update, cid, **fields)
    if out is None:
        raise HTTPException(404, "Channel not found.")
    if (out["codec"], out["bitrate"], out["name"]) != (rec["codec"], rec["bitrate"], rec["name"]):
        await _cs.stop(cid)                 # (the next listener gets the new format / name)
    _cs.clear_hold(cid)
    return mgmt_record(out, _base(request))


@router.post("/{cid}/new-url")
async def new_url(cid: str, request: Request, user: User = Depends(require_user),
                  sb_session: "str | None" = Cookie(default=None)):
    from soniqboom.api.shares import web_made
    _require_on()
    _owned(cid, user)
    _require_maker(user)
    made = web_made(user, sb_session)
    out = await asyncio.to_thread(_ch.get_channel_store().rotate, cid, made)
    await _cs.stop(cid)
    _cs.clear_hold(cid)
    if out is None:
        raise HTTPException(404, "Channel not found.")
    return mgmt_record(out, _base(request))


@router.post("/{cid}/revoke")
async def revoke_url(cid: str, request: Request, user: User = Depends(require_user)):
    _owned(cid, user, admin_ok=True)
    out = await asyncio.to_thread(_ch.get_channel_store().revoke, cid)
    await _cs.stop(cid)
    if out is None:
        raise HTTPException(404, "Channel not found.")
    return mgmt_record(out, _base(request), with_owner=out["owner"] != user.id)


@router.delete("/{cid}")
async def delete_channel(cid: str, user: User = Depends(require_user)):
    _owned(cid, user, admin_ok=True)
    gone = await asyncio.to_thread(_ch.get_channel_store().delete, cid)
    await _cs.stop(cid)
    _cs.forget(cid)
    if not gone:
        raise HTTPException(404, "Channel not found.")
    return {"deleted": cid}


@router.post("/{cid}/stop")
async def stop_channel(cid: str, request: Request, user: User = Depends(require_admin)):
    """Admins: end the channel's stream now (``channel_stream.halt``) — its
    listeners are cut, its processes end; the channel, its URL and its
    shuffle stay, and the next listener starts it again.  Works while the
    service is off too (as revoke and delete)."""
    if _ch.get_channel_store().get(cid) is None:
        raise HTTPException(404, "Channel not found.")
    ended = await _cs.halt(cid)
    rec = _ch.get_channel_store().get(cid)
    if rec is None:
        raise HTTPException(404, "Channel not found.")
    log.info("Channel %s stopped by %s", cid, user.username)
    return {**mgmt_record(rec, _base(request), with_owner=True), "stopped": ended}
