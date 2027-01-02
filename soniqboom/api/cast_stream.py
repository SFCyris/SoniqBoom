# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Anonymous byte-server for Cast / AirPlay / DLNA renderers.

Mounted at ``/cast/{token}/{filename}`` (outside ``/api/*`` so the
session-cookie middleware doesn't gate it).  Auth is the signed token
in the path — see ``soniqboom.core.cast_tokens``.

Two delivery modes:

  • **Cached fast-path** — when the requested ``(track, codec, bitrate,
    sr)`` tuple already lives in the conversion cache (or is a native
    source like FLAC/MP3 played natively).  We range-serve from disk
    via ``stream_track``.  First byte: < 100 ms.

  • **Stream-as-render** — when the tuple is cold AND the requesting
    renderer accepts chunked transfer-encoding.  We pipe ffmpeg
    stdout into a StreamingResponse; the client gets the first byte
    in < 500 ms even for DSD → MP3 conversions that take seconds in
    block-then-serve mode.

The handler also emits DLNA-spec response headers so cheap TV stacks
accept the stream (they sniff Content-Type from the URL extension
plus contentFeatures.dlna.org; both must be present).

Every successful play is timed via ``cast_telemetry.CastTimer`` so
the p95 first-byte dashboard stays honest.
"""
from __future__ import annotations

import asyncio as _asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from soniqboom.core import cast_telemetry, cast_tokens
from soniqboom.core.filesource import is_remote_path
from soniqboom.core.cast_codecs import CODECS, dlna_response_headers
from soniqboom.core.cast_pipe import bare_flac, render_stream
from soniqboom.core.conversion_cache import (
    _cache_key as _ck,
    _cache_path as _ccp,
    get_cached,
    register_existing as _register_existing,
    pin as _conv_pin,
    unpin as _conv_unpin,
)
from soniqboom.core.data import get_track
from soniqboom.config import settings

log = logging.getLogger(__name__)

# IMPORTANT: this router is mounted at the app root, NOT under /api,
# so the cookie-auth middleware (main.py:require_auth_on_api) leaves
# it alone.  Auth = signed token in the URL.
router = APIRouter(tags=["cast"])


# ── Helper: NATIVE-extension fast path ────────────────────────────────────
# Mirrors the small fast-path inside stream_track so we can skip the
# whole "inflight WAV / streaming-transcode" decision tree when the
# source codec equals the requested codec.

_NATIVE_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".opus"}


def _ext_for(track_path: str, track=None) -> str:
    ext = Path(track_path.split("::")[-1] if "::" in track_path else track_path).suffix.lower()
    if ext == ".mpg" and track is not None and getattr(track, "format", None) == "MP3":
        return ".mp3"                    # Aminet MPEG audio read as MP3 (stream._render_ident)
    if ext in (".sng", ".ftm", ".dmf", ".mus", ".st") and track is not None:
        # a GoatTracker song / FamiTracker or DefleMask module / C64 Sidplayer
        # or Sawteeth song: its routing name (".goattracker" / ".famitracker" /
        # ".deflemask" / ".sidplayer" / ".sawteeth" —
        # cast_render.one_tune_route)
        from soniqboom.core.cast_render import one_tune_route
        return one_tune_route(getattr(track, "id", "") or "", track_path, track) or ext
    return ext


def _safe_header_filename(raw: str) -> str:
    """Sanitize a user-controlled filename for reflection into
    ``Content-Disposition``.  The {filename} URL path part is
    URL-decoded by FastAPI — without sanitization a malicious URL
    like ``/cast/<tok>/x%22%0d%0aSet-Cookie:%20x=y.mp3`` could inject
    headers / split the response.  Strip CR/LF/quotes/backslash and
    cap length; replace controls + non-ASCII with ``_``."""
    if not raw:
        return "track.bin"
    cleaned = []
    for ch in raw:
        cp = ord(ch)
        if cp < 0x20 or cp == 0x7F:        # control chars + DEL
            cleaned.append("_")
        elif ch in ('"', "\\", "\r", "\n"):
            cleaned.append("_")
        elif not ch.isascii():
            cleaned.append("_")
        else:
            cleaned.append(ch)
    out = "".join(cleaned)[:128].strip()
    return out or "track.bin"


# ── Main route ────────────────────────────────────────────────────────────

async def _authorize_cast(token: str, request: Request, *, bind: bool = True):
    """Token signature + replay check + user re-auth + track lookup — shared by
    GET and HEAD.  GET binds the link to the first IP that plays it (not a
    DLNA Media Server link, which any LAN device may Browse for —
    ``cast_tokens.replay_ok``); HEAD
    (``bind=False``) is refused for another IP once bound but never binds
    itself — a DLNA control point probing the link must not lock the TV's
    GET out.  Returns ``(claims, track, track_id)``; raises 404 / 410."""
    claims = cast_tokens.verify_token(token)
    if claims is None:
        # Indistinguishable response for "bad signature" / "expired" /
        # "tampered" — same 404 every time so a probe can't enumerate.
        raise HTTPException(404, "Stream link no longer valid.")
    if _from_dlna_server(claims):
        # A DLNA Media Server link plays on the local network only, like the
        # /dlna routes that hand it out (same 404 as an invalid link).
        from soniqboom.api.users import is_lan_request
        if not is_lan_request(request):
            raise HTTPException(404, "Stream link no longer valid.")

    remote_ip = request.client.host if request.client else None
    if not cast_tokens.replay_ok(claims, remote_ip, bind=bind):
        # log.debug rather than .warning — port-scanners hitting bad URLs
        # otherwise drive log volume linearly with the attack rate.
        log.debug(
            "cast: replay rejected for token jti=%s from ip=%s (first-seen elsewhere)",
            claims.get("jti"), remote_ip,
        )
        raise HTTPException(404, "Stream link no longer valid.")

    # Re-auth: the token claims encode the user_id that minted it.  If
    # that user has been disabled / deleted since the token was issued,
    # refuse to keep streaming.  This closes a 30-min window where a
    # token outlived the user record.
    uid = claims.get("uid")
    if not uid:
        # A user-less link (the DLNA Media Server's browse results): nobody
        # vouches for it but the server, and a server in recovery (its
        # accounts can't be loaded) serves nothing.  The link works again
        # once it is unlocked (while it is still valid).
        from soniqboom.core.users import accounts_locked
        if accounts_locked():
            raise HTTPException(503, "The server is locked: its user accounts "
                                     "could not be loaded.")
    if uid:
        try:
            from soniqboom.core.users import get_user_store
            store = get_user_store()
            if store.has_any():
                # Look up by id then by username (cast_tokens accepts
                # either — uid may be set from user.id or user.username).
                u = None
                if hasattr(store, "get_by_id"):
                    try: u = store.get_by_id(str(uid))
                    except Exception: u = None
                if u is None and hasattr(store, "get_by_username"):
                    try: u = store.get_by_username(str(uid))
                    except Exception: u = None
                if u is None or not getattr(u, "enabled", True):
                    raise HTTPException(404, "Stream link no longer valid.")
                # The link plays what its minting account sees NOW (library
                # access, core/access.py): a track taken away answers 410
                # below, as one gone from the library.
                from soniqboom.core import access as _access
                _access.bind_user(u)
        except HTTPException:
            raise
        except Exception:
            # If the user store is down, we'd rather degrade to "trust
            # the token" than fail open every cast request — the token
            # was already signature-validated.  What the account sees can't
            # be known then: the link plays nothing (library access fails
            # closed — the track answers 410 below).
            log.exception("cast: user-store re-auth check failed; trusting token")
            from soniqboom.core import access as _access
            _access.bind(_access.nothing())

    # Track existence: 410 Gone is the right code — the resource WAS
    # valid (token minted against it) but the underlying track is no
    # longer in the library.  Distinguishes from "bad token" 404 so
    # the controlling client knows whether to retry.
    track_id = claims["tid"]
    track = await get_track(track_id)
    if track is None:
        raise HTTPException(410, "Track no longer in library.")

    return claims, track, track_id


async def _open_if_package(track_id: str, track):
    """A package row of an online collection (an archive listed as one row)
    is opened when the renderer asks for it — the cast IS its play — and
    the member it became is cast."""
    from soniqboom.core import catalogue, online_catalog
    cat = online_catalog.owner_of(track.path)
    if cat is None or not cat.is_package(cat.rel_of(track.path)):
        return track
    from soniqboom.core.filesource import get_source
    from soniqboom.api.stream import _refuse_cache_flood
    _refuse_cache_flood(track.path, track)           # (an LHA opens whole)
    if not catalogue.is_cached(track.path) and get_source(cat.root) is None:
        raise HTTPException(503, f"{cat.label} can't be reached right now — tunes played "
                                 "before still play.")
    if not catalogue.permit_play(track.path):
        raise HTTPException(429, "Too many new downloads from the online collections — "
                                 "try again shortly.")
    from soniqboom.api.stream import _catalogue_expand
    await _catalogue_expand(track_id, track.path, "stream")
    return await get_track(track_id) or track


def _cast_delivery(claims: dict, track) -> tuple:
    """(target_codec, bitrate, sample_rate, src_ext, src_codec, native_fastpath)
    — the delivery decision GET and HEAD must agree on."""
    target_codec = (claims.get("c") or "").lower() or None
    target_bitrate = int(claims.get("br") or 0) or None
    target_sample_rate = int(claims.get("sr") or 0) or None
    src_ext = _ext_for(track.path, track)
    src_codec = src_ext.lstrip(".") if src_ext else "?"
    use_native_fastpath = (
        _from_dlna_server(claims)
        or target_codec is None
        or target_codec == src_codec
        or (src_ext in _NATIVE_EXTS and not target_codec)
    )
    return target_codec, target_bitrate, target_sample_rate, src_ext, src_codec, use_native_fastpath


def _from_dlna_server(claims: dict) -> bool:
    """A DLNA Media Server browse link (``issue_token(origin="dlna")``): served
    by the stream endpoint in the codec it names — every format it plays,
    and a render it encodes while it runs (``stream._serve_live_body``)."""
    return claims.get("o") == "dlna"


def _stream_subsong(claims: dict) -> "int | None":
    """The tune the stream endpoint plays: a DLNA Media Server link's own
    (none named: the file's default tune); 0 for every other link."""
    if _from_dlna_server(claims):
        sn = claims.get("sn")
        return int(sn) if sn is not None else None
    return 0


def _stream_request(request: Request, claims: dict) -> Request:
    """The request the stream endpoint is handed: for a DLNA Media Server
    link naming tune 0, one whose query names it — ``stream.explicit_wire``
    takes an in-process 0 as a bare play (the file's default tune) unless the
    request carries ``subsong``."""
    if not (_from_dlna_server(claims) and claims.get("sn") == 0):
        return request
    return Request({**request.scope, "query_string": b"subsong=0"}, request.receive)


def _add_dlna_headers(response: Response, codec: str, claims: dict) -> None:
    """Attach ``dlna_response_headers`` to ``response``.  A DLNA Media Server
    link answered without a length (a render encoded while it runs — its
    HEAD too) offers no seeking: ``DLNA.ORG_OP=00``, ``Accept-Ranges: none``."""
    seekable = not _from_dlna_server(claims) or (
        "content-length" in response.headers
        and response.headers.get("accept-ranges", "bytes") != "none")
    if not seekable:
        response.headers["Accept-Ranges"] = "none"
    for k, v in dlna_response_headers(codec, seekable=seekable).items():
        if v:
            response.headers[k] = v


@router.head("/cast/{token}/{filename}")
async def cast_stream_head(token: str, filename: str, request: Request):
    """HEAD for renderers that probe before playing (some DLNA TVs).  Same
    auth and delivery decision as GET, but never starts a render/transcode:
    a native or cached file answers with its real headers via the stream
    endpoint's HEAD; a to-be-transcoded one with the Content-Type + DLNA
    headers the chunked GET will send."""
    claims, track, track_id = await _authorize_cast(token, request, bind=False)
    filename = _safe_header_filename(filename)
    target_codec, target_bitrate, target_sample_rate, src_ext, src_codec, fast = \
        _cast_delivery(claims, track)
    cached_path = None
    if not fast and target_codec:
        try:
            ck = _ck(track_id=track_id, format_type="transcoded",
                     codec=target_codec, target_rate=target_sample_rate)
            cached_path = await get_cached(ck)
        except Exception:
            cached_path = None
    if fast or cached_path is not None:
        from soniqboom.api.stream import (
            stream_track_head, _set_cast_internal_bypass, _reset_cast_internal_bypass,
        )
        bypass = _set_cast_internal_bypass(True)
        try:
            response = await stream_track_head(
                track_id=track_id, request=_stream_request(request, claims),
                subsong=_stream_subsong(claims),
                target_format=target_codec, max_bitrate_kbps=target_bitrate or 0,
                target_sample_rate=target_sample_rate or 0, force_transcode=False,
                sb_session=None, u=None, p=None, s=None, t=None,
            )
        finally:
            _reset_cast_internal_bypass(bypass)
        _add_dlna_headers(response, target_codec or src_codec, claims)
        response.headers.setdefault("Content-Disposition", f'inline; filename="{filename}"')
        return response
    spec = CODECS.get((target_codec or "mp3").lower())
    headers = {
        "Accept-Ranges": "none",
        "Cache-Control": "no-store",
        "Content-Disposition": f'inline; filename="{filename}"',
    }
    for k, v in dlna_response_headers(target_codec or "mp3").items():
        if v:
            headers[k] = v
    return Response(status_code=200, headers=headers,
                    media_type=spec.content_type if spec else "audio/mpeg")


@router.get("/cast/{token}/{filename}")
async def cast_stream(
    token: str,
    filename: str,
    request: Request,
):
    """Serve a track's bytes to a Cast / AirPlay / DLNA renderer.

    ``filename`` is cosmetic (shows up in some renderers' "Now Playing"
    strings) — we ignore everything except its extension, which we
    use to pick the Content-Type and contentFeatures.dlna.org header.
    """
    claims, track, track_id = await _authorize_cast(token, request)
    track = await _open_if_package(track_id, track)

    # Sanitise the filename before reflecting into Content-Disposition.
    filename = _safe_header_filename(filename)

    target_codec = (claims.get("c") or "").lower() or None
    target_bitrate = int(claims.get("br") or 0) or None
    target_sample_rate = int(claims.get("sr") or 0) or None
    # Bit-depth flows through the token claim (set when the renderer
    # advertises audio/L24 capability).  Defaults to 16 for the WAV
    # path so dither runs — see cast_pipe._build_cmd.
    target_bit_depth = int(claims.get("bd") or 0) or None

    src_ext = _ext_for(track.path, track)
    src_codec = src_ext.lstrip(".") if src_ext else "?"
    proto = claims.get("proto") or "http"  # used only for telemetry tagging
    target_for_tel = target_codec or src_codec
    # An AirPlay 2 link names where it starts (0: the beginning): encoded anew
    # from there with a bare FLAC header (``cast_pipe.bare_flac``), never the
    # file as is nor a cached copy — pyatv's reader waits 10 s on a FLAC with
    # tags and decodes nothing of one with a large picture in front.
    start_s = float(claims["st"]) if claims.get("st") is not None else None

    # ── Cached / native fast-path ────────────────────────────────────────
    # If the target codec is None (native delivery) OR matches the source,
    # OR a cached transcode already exists, defer to stream_track which
    # handles Range serving + the existing in-flight WAV cache.
    use_native_fastpath = start_s is None and (
        _from_dlna_server(claims)
        or target_codec is None
        or target_codec == src_codec
        or (src_ext in _NATIVE_EXTS and not target_codec)
    )

    cached_path: Path | None = None
    if not use_native_fastpath and target_codec and start_s is None:
        try:
            # An overloaded tracker render already cached: its transcode is
            # keyed with the gain that brings it to full scale.
            gain = await _cached_render_gain(
                track_id, src_ext, int(claims.get("sn") or 0))
            ck = _ck(
                track_id=track_id, format_type="transcoded",
                codec=target_codec, target_rate=target_sample_rate,
                variant=(_gain_variant(gain)
                         + (_width_variant(_cast_width(track_id, src_ext))
                            if _rendered_ext(src_ext) else "")) or None,
            )
            cached_path = await get_cached(ck)
        except Exception:
            cached_path = None

    with cast_telemetry.CastTimer(
        protocol=proto,
        target_id=str(claims.get("tg") or "-"),
        source=src_codec,
        target=target_for_tel,
    ) as t:
        if use_native_fastpath or cached_path is not None:
            # Delegate to the proven /api/stream handler — it knows
            # how to range-serve, handle remote FTP/SMB sources, and
            # render SID / MIDI / tracker formats.
            from soniqboom.api.stream import (
                stream_track,
                _set_cast_internal_bypass,
                _reset_cast_internal_bypass,
            )
            t.mark_first_byte()  # native path: first byte effectively immediate
            # The signed token in the URL has already been validated above.
            # We tell stream_track to skip its own _require_stream_auth via a
            # ContextVar (set/reset around the call) — this can NOT be set by
            # any inbound request, closing the anonymous-stream bypass the
            # previous "kwarg toggle" approach would have created.
            bypass_token = _set_cast_internal_bypass(True)
            try:
                response = await stream_track(
                    track_id=track_id,
                    request=_stream_request(request, claims),
                    seek=0.0,
                    subsong=_stream_subsong(claims),
                    file_path=None,
                    target_format=target_codec,
                    max_bitrate_kbps=target_bitrate or 0,
                    target_sample_rate=target_sample_rate or 0,
                    force_transcode=False,
                    sb_session=None,
                    # (who listens — the renders it reads record it: the
                    # token's user and cast target, not only the device's
                    # address; the credential check is bypassed above)
                    u=f"cast:{claims.get('uid') or ''}:{claims.get('tg') or ''}",
                    p=None, s=None, t=None,
                )
            finally:
                _reset_cast_internal_bypass(bypass_token)
            # Attach DLNA headers based on what we actually delivered.
            delivered = target_codec or src_codec
            _add_dlna_headers(response, delivered, claims)
            # ContentDisposition with the cosmetic filename — some
            # renderers display this on the TV.
            response.headers.setdefault(
                "Content-Disposition",
                f'inline; filename="{filename}"',
            )
            t.outcome = "played"
            t.set_bytes(int(response.headers.get("content-length") or 0))
            return response

        # ── Stream-as-render path ─────────────────────────────────────
        # ffmpeg → chunked stdout → renderer.  Side-write to cache so
        # the second play hits the fast path.
        #
        # Resource-lifecycle invariant: every pin we acquire on the way
        # down has a matching unpin in the response's ``_counting_gen``
        # finally clause.  If we throw between pin and response return
        # (e.g. prepare_source_for_stream raises), the per-pin
        # try/except below releases without surfacing as a leak.
        path_obj = Path(track.path)
        # ZIP-contained tracks (modarchive_2007.zip::inner.mod and
        # friends — 42% of the library on this user's box).  Extract
        # the inner file to the stable on-disk cache the existing
        # /api/stream/ path uses, then operate on the extracted path
        # downstream.  Without this, ``path_obj.exists()`` returns
        # False for any ZIP-contained track and the cast call 410s.
        _zip_track_id_for_unpin: str | None = None
        from soniqboom.core.filesource import is_member_path, split_member
        if is_remote_path(track.path) and is_member_path(track.path):
            # COMPOSITE remote archive member — ``ftp://host/share:/a.zip::x.mod``.
            # Partition the ``::`` tail FIRST, fetch only the OUTER archive into
            # the local remote-cache, THEN extract the member with the same
            # machinery a local zip uses.  Mirrors the proven streaming model in
            # stream.stream_track (~5857).  The previous code let the generic
            # ``"::" in track.path`` branch below run first and handed the whole
            # ``…a.zip::x.mod`` string (ftp:// outer) to _get_or_extract_zip_member,
            # which requires a LOCAL outer zip → None → 410.  This is the
            # "remote scheme checked before the archive member" bug for cast.
            from soniqboom.core.filesource import get_source, parse_remote_path
            from soniqboom.api.stream import _get_or_extract_zip_member, _zip_pin
            scan_root, remote_path = parse_remote_path(track.path)
            if not remote_path or "::" not in remote_path:
                raise HTTPException(400, "Remote archive path is malformed.")
            source = get_source(scan_root)
            zip_rel, _member = split_member(remote_path) or remote_path.split("::", 1)
            from soniqboom.core.remote_cache import get_cache as _get_cache
            from soniqboom.core.remote_zip import archive_for_member, cached_subset
            if source is None and not (_get_cache().peek_cached(scan_root, zip_rel)
                                       or cached_subset(scan_root, zip_rel, _member)):
                raise HTTPException(503, "Network share unavailable.")
            from soniqboom.core import catalogue as _cat
            _is_cat_member = _cat.is_catalogue_path(track.path)
            if _is_cat_member:
                from soniqboom.api.stream import _refuse_cache_flood
                _refuse_cache_flood(track.path, track)
            if _is_cat_member and not _cat.permit_play(track.path):
                raise HTTPException(429, "Too many new downloads from the online "
                                         "collections — try again shortly.")
            import asyncio
            loop = asyncio.get_running_loop()
            try:
                from soniqboom.api.stream import _archive_companion_filter
                from soniqboom.api.stream import _remote_cache_half
                _max = _remote_cache_half() if _is_cat_member else None
                _local_zip = await loop.run_in_executor(
                    None, lambda: archive_for_member(
                        scan_root, zip_rel, _member, source,
                        companion=_archive_companion_filter(_member), max_whole=_max),
                )
            except HTTPException:
                raise
            except Exception as exc:
                from soniqboom.core.remote_zip import TooLargeToFetch
                if isinstance(exc, TooLargeToFetch):
                    raise HTTPException(413, f"Too large to download: {exc}.")
                if source is None:              # its cached copy went meanwhile
                    raise HTTPException(503, "Network share unavailable.")
                log.warning("cast: remote archive fetch failed for %s: %s", track.path, exc)
                raise HTTPException(502, "Could not fetch archive from network share.")
            extracted = await _get_or_extract_zip_member(
                f"{_local_zip}::{_member}", track_id,
            )
            if extracted is None:
                raise HTTPException(410, "Track missing inside the remote archive.")
            path_obj = extracted
            # Pin the extracted member so the LRU sweeper can't unlink it
            # mid-render; unpinned in _counting_gen / the early-raise handler.
            _zip_pin(track_id)
            _zip_track_id_for_unpin = track_id
            if _is_cat_member:
                from soniqboom.core import online_catalog
                try:            # (a 2SID / 3SID tune's chips before the render's, then the merge)
                    await online_catalog.note_local_copy(track_id, path_obj)
                except _asyncio.CancelledError:
                    from soniqboom.api.stream import _zip_unpin
                    _zip_unpin(track_id)          # (gone before the handler below)
                    raise
        elif "::" in track.path:
            from soniqboom.api.stream import (
                _get_or_extract_zip_member,
                _zip_pin, _zip_unpin,
            )
            extracted = await _get_or_extract_zip_member(track.path, track_id)
            if extracted is None:
                raise HTTPException(410, "ZIP archive not found or unreadable.")
            path_obj = extracted
            # Pin so the LRU-eviction sweeper can't unlink the inner
            # file mid-stream.  We unpin after the response generator
            # completes (the StreamingResponse's body iterator will
            # do that — same trick the inner /api/stream/ path uses).
            #
            # QA-1 P0 flagged a leak window: if any of the calls between
            # this pin and the StreamingResponse return raise, the
            # pin sticks because the unpin lives inside _counting_gen
            # which never runs.  The handler-level try/except below
            # mirrors the pin into a function-scope cleanup that fires
            # on early-raise; the success path defers to _counting_gen.
            _zip_pin(track_id)
            _zip_track_id_for_unpin = track_id
        elif is_remote_path(track.path):
            # Remote source — pull through cache first (blocking, but
            # the existing remote_cache.fetch already handles streaming
            # the FTP/SMB pull in a thread).
            from soniqboom.core.filesource import get_source, parse_remote_path
            from soniqboom.core.remote_cache import get_cache
            scan_root, remote_path = parse_remote_path(track.path)
            from soniqboom.core import catalogue
            _is_cat = catalogue.is_catalogue_path(track.path)
            source = get_source(scan_root) if scan_root else None
            if source is None and _is_cat:
                cached = get_cache().get_cached(scan_root, remote_path)
                if cached is None:
                    raise HTTPException(
                        503, f"{catalogue.label_of(scan_root) or scan_root} can't be "
                             "reached right now — tunes played before still play.")
                path_obj = cached
            elif source is None:
                raise HTTPException(503, "Network share unavailable.")
            else:
                # The cast device playing a catalogue tune IS its play: open
                # the tune's fetch window (core/catalogue.py).
                if _is_cat:
                    from soniqboom.api.stream import _refuse_cache_flood
                    _refuse_cache_flood(track.path, track)
                if _is_cat and not catalogue.permit_play(track.path):
                    raise HTTPException(429, "Too many new downloads from the online "
                                             "collections — try again shortly.")
                import asyncio
                loop = asyncio.get_running_loop()
                try:
                    path_obj = await loop.run_in_executor(
                        None, get_cache().fetch, scan_root, remote_path, source,
                    )
                except Exception as exc:
                    log.warning("cast: remote fetch failed for %s: %s", track.path, exc)
                    raise HTTPException(502, "Could not fetch remote source.")
            if catalogue.is_catalogue_path(track.path):
                from soniqboom.core import online_catalog
                # (a 2SID / 3SID tune's chips before the render's, then the merge —
                # Modland's too)
                await online_catalog.note_local_copy(track_id, path_obj)
        elif not await _asyncio.to_thread(path_obj.exists):  # (a stat: off the loop)
            raise HTTPException(410, "Source file no longer on disk.")

        # ── Render rendered formats (SID/MIDI/tracker/GME) to WAV ──
        # before feeding to ffmpeg.  Without this step, cast_pipe would
        # hand ffmpeg a binary blob it can't parse and the renderer
        # would receive zero bytes — the symptom users see as "the
        # chiptune just doesn't play on the speaker".  prepare_source
        # is a no-op for ffmpeg-native sources, so the cost is pay-
        # per-rendered-format-track-played (and only on cache miss).
        #
        # We wrap the whole setup in try/except so any early-raise after
        # the ZIP pin (above) releases the pin instead of leaking it —
        # QA-1 P0 flagged the gap between pin and the response generator's
        # finally block.  The cast_render import + the ``is_rendered_source``
        # probe live INSIDE the try (not before it) so even an ImportError on
        # a broken install releases the pin via the ``except BaseException``
        # handler rather than leaking the extracted member until restart.
        #
        # Cache-key for the rendered source (SID/MIDI/tracker/GME WAV).
        # Pinned during stream so a concurrent N+1/N+2 prewarm cannot
        # evict it mid-pump.  Audio-2 P0: without this pin, eviction
        # under cache pressure unlinks the WAV ffmpeg is reading from
        # — Linux/macOS survive via open-fd semantics; Windows breaks.
        _rendered_ck: str | None = None
        # A rendered source still rendering: its WAV as it grows, fed to
        # ffmpeg (``render_stream``'s ``src_feed``) so the first bytes follow
        # the render's first audio, not its end.
        live_feed = None
        try:
            from soniqboom.core.cast_render import (
                prepare_source_for_stream, prepare_live_source, is_rendered_source,
            )
            target_subsong = int(claims.get("sn") or 0)
            # (by suffix, by an Amiga prefix-form name, or — a .dsf — by the
            # local file's magic: every family the web player renders)
            was_rendered = await is_rendered_source(track.path, track, path_obj)
            if was_rendered:
                try:
                    # ALWAYS the RESOLVED LOCAL path — path_obj has already
                    # been materialized to a local file for every shape
                    # above (composite-remote-zip → extracted member,
                    # local-zip → extracted member, plain-remote → fetched
                    # copy, plain-local → itself).  The old code passed the
                    # raw ``track.path`` (an ftp:// URL) for remote sources,
                    # which _render_* can't read → cold remote render + VU
                    # sidecar both failed.
                    live_feed = await prepare_live_source(
                        track_id=track_id, track_path=str(path_obj),
                        subsong=target_subsong)
                    if live_feed is None:
                        path_obj, _eff_src = await prepare_source_for_stream(
                            track_id   = track_id,
                            track_path = str(path_obj),
                            subsong    = target_subsong,
                        )
                    # Phase mark — render done (or, live, its first audible
                    # audio in), transcode about to start.  Audio-2 P1:
                    # dashboard now splits renderer slowness from ffmpeg
                    # slowness.
                    t.mark_render_done()
                except FileNotFoundError:
                    raise HTTPException(410, "Source file no longer on disk.")
                except RuntimeError as exc:
                    # Missing renderer binary (sidplayfp / fluidsynth / openmpt123 /
                    # libgme) — distinct from "device unreachable", surface as
                    # 501 Not Implemented so the controller UI can suggest the
                    # install hint instead of saying "speaker offline".
                    log.info("cast: rendered-format prep failed: %s", exc)
                    raise HTTPException(501, str(exc))
                except HTTPException:
                    raise
                except Exception:
                    log.exception("cast: prepare_source_for_stream failed for %s", track_id)
                    raise HTTPException(500, "Failed to render the source for cast streaming.")
                # Best-effort: figure out which cache key prepare_source
                # populated so we can pin it.  cast_render uses one of
                # several format_types depending on the source codec.
                _rendered_ck = _guess_rendered_ck(track_id, src_ext, target_subsong)
                if _rendered_ck:
                    try:
                        _conv_pin(_rendered_ck)
                    except Exception:
                        _rendered_ck = None

            cache_sink: Path | None = None
            ck: str | None = None
            try:
                # Cache-key for the eventual side-write.  MUST match the
                # key cast_session._prewarm_lookahead builds, otherwise
                # the prewarmed entry never serves the foreground play.
                # target_sample_rate is forced to 88200 for DSD by the
                # token-issuing layer (cast_session.play.forced_sr), so
                # we always thread it through here.
                # An overloaded tracker render (32-bit float past full
                # scale) goes out turned down by exactly its overshoot, and
                # its transcode is keyed so (``stream.render_gain``).
                render_gain_ = 1.0
                if was_rendered and live_feed is None:
                    render_gain_ = await _render_gain_async(path_obj)
                # A retro tune's stereo width (``render_options``), on the
                # stream to the renderer — keyed like the gain.
                width_ = _cast_width(track_id, src_ext) if was_rendered else 100
                ck = _ck(
                    track_id=track_id, format_type="transcoded",
                    codec=target_codec, target_rate=target_sample_rate,
                    variant=(_gain_variant(render_gain_) + _width_variant(width_)) or None,
                )
                cache_sink = _ccp(ck, "transcoded") if start_s is None else None
            except Exception:
                cache_sink = None
                ck = None

            spec = CODECS.get((target_codec or "mp3").lower())
            content_type = spec.content_type if spec else "audio/mpeg"

            headers = {
                "Accept-Ranges": "none",          # chunked stream — no Range first time
                "Cache-Control": "no-store",
                "Content-Disposition": f'inline; filename="{filename}"',
            }
            for k, v in dlna_response_headers(target_codec or "mp3").items():
                if v:
                    headers[k] = v

            # Mark the start of the transcode phase right before we
            # construct the ffmpeg-driving generator — even for native
            # sources this gives a clean baseline for the dashboard.
            t.mark_transcode_started()

            def _mark_first_byte():
                t.mark_first_byte()

            # Callback that registers the side-written file in the
            # conversion-cache index once cast_pipe atomically renames
            # the .partial sink into place.  Without this, second-play
            # range-serving doesn't engage until next server restart —
            # Audio-2 P0.
            _ck_for_register = ck

            async def _on_cache_written(dest_path: Path) -> None:
                if _ck_for_register is None:
                    return
                try:
                    await _register_existing(_ck_for_register, "transcoded", dest_path)
                except Exception:
                    log.exception(
                        "cast: register_existing failed for %s", _ck_for_register,
                    )

            body_gen = render_stream(
                path_obj,
                codec=target_codec or "mp3",
                bitrate_kbps=target_bitrate,
                sample_rate=target_sample_rate,
                bit_depth=target_bit_depth,
                cache_sink=cache_sink,
                cache_register=_on_cache_written if cache_sink is not None else None,
                ffmpeg_path=settings.ffmpeg_path,
                on_first_byte=_mark_first_byte,
                src_feed=live_feed,
                gain=render_gain_,
                width=width_ if ck is not None else 100,
                start_s=start_s or 0.0,
            )
            if start_s is not None and target_codec == "flac":
                body_gen = bare_flac(body_gen)

            # Count bytes for telemetry without buffering — wrap the generator.
            bytes_sent_box = {"n": 0}

            # Capture for the finally block — closure-scope so the unpin
            # fires whether the stream completed cleanly, the client
            # cancelled, or ffmpeg crashed mid-pump.
            _unpin_tid = _zip_track_id_for_unpin
            _unpin_rendered_ck = _rendered_ck

            async def _counting_gen():
                try:
                    async for chunk in body_gen:
                        bytes_sent_box["n"] += len(chunk)
                        yield chunk
                    t.outcome = "played"
                except Exception:
                    t.outcome = "errored"
                    raise
                finally:
                    t.set_bytes(bytes_sent_box["n"])
                    # Release all pins — order doesn't matter, both are
                    # refcounted.  We catch broadly because cleanup
                    # exceptions inside a finally must not mask the
                    # original error.
                    if _unpin_tid is not None:
                        try:
                            from soniqboom.api.stream import _zip_unpin
                            _zip_unpin(_unpin_tid)
                        except Exception:
                            pass
                    if _unpin_rendered_ck is not None:
                        try:
                            _conv_unpin(_unpin_rendered_ck)
                        except Exception:
                            pass

            response = StreamingResponse(
                _counting_gen(),
                status_code=200,
                media_type=content_type,
                headers=headers,
            )
        except BaseException:
            # Any early-raise BEFORE the response is returned must
            # release the pins; ``_counting_gen`` won't run — nor will
            # anything read the live feed (closing it lets a progressive
            # SID render detach / its file descriptor go).
            if live_feed is not None:
                try:
                    await live_feed.aclose()
                except Exception:
                    pass
            if _rendered_ck is not None:
                try:
                    _conv_unpin(_rendered_ck)
                except Exception:
                    pass
            if _zip_track_id_for_unpin is not None:
                try:
                    from soniqboom.api.stream import _zip_unpin
                    _zip_unpin(_zip_track_id_for_unpin)
                except Exception:
                    pass
            raise

        return response


# ── Rendered-source cache-key inference ──────────────────────────────────
# cast_stream must PIN the exact conversion-cache key cast_render populated,
# else the N+1 prewarm's evictor can unlink the rendered WAV mid-stream
# (Audio-2 P0).  Delegated to cast_render.rendered_cache_key — the SINGLE
# source of truth — so the ext sets + per-format key params (SID duration,
# MIDI soundfont, subsong) can never drift from what cast_render renders.
# A divergent inline copy previously omitted .psid, most tracker extensions,
# the SID duration, and the live MIDI soundfont, so those keys never matched
# and the pins silently no-op'd.


def _rendered_ext(src_ext: str) -> bool:
    """``cast_render.is_rendered_format`` (late import)."""
    from soniqboom.core.cast_render import is_rendered_format
    return is_rendered_format(src_ext)


def _width_variant(width: int) -> str:
    """``render_options.width_variant`` (late import)."""
    from soniqboom.core.render_options import width_variant
    return width_variant(width)


def _cast_width(track_id: str, src_ext: str) -> int:
    """The stereo width a cast of rendered ``track_id`` (suffix ``src_ext``)
    goes out at: the setting (``render_options.stereo_width``), except 100
    for a single-chip SID, whose render is mono."""
    from soniqboom.core.render_options import stereo_width
    from soniqboom.api.stream import _SID_EXTS, sid_stereo_by_id
    if src_ext in _SID_EXTS and not sid_stereo_by_id(track_id):
        return 100
    return stereo_width()


async def _cached_render_gain(track_id: str, src_ext: str, subsong: int) -> float:
    """``stream.render_gain`` of the render cast_render would use for this
    track, when it is cached (1.0 otherwise, and for every non-float render)."""
    key = _guess_rendered_ck(track_id, src_ext, subsong)
    if not key:
        return 1.0
    from soniqboom.api.stream import _peek_cached_path
    path = _peek_cached_path(key)
    if path is None:
        return 1.0
    return await _render_gain_async(path)


async def _render_gain_async(path) -> float:
    """``stream.render_gain`` of the WAV at ``path``, off the loop."""
    import asyncio
    from soniqboom.api.stream import render_gain
    return await asyncio.to_thread(render_gain, path)


def _gain_variant(gain: float) -> str:
    from soniqboom.api.stream import _gain_variant as gv
    return gv(gain)


def _guess_rendered_ck(track_id: str, src_ext: str, subsong: int) -> str | None:
    """Build the conversion-cache key cast_render would have populated, or
    ``None`` for ffmpeg-native / unknown sources."""
    try:
        from soniqboom.core.cast_render import rendered_cache_key
        return rendered_cache_key(track_id, src_ext, subsong)
    except Exception:
        return None
