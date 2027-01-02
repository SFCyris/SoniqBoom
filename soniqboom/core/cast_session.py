# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Cast-session orchestrator: one ``CastSession`` per active target.

Sits above the three per-protocol controllers (DLNA / Cast / AirPlay)
and provides a uniform play/pause/stop/seek/queue surface for the
API layer.  Also owns:

  • The signed stream-URL minting (delegates to cast_tokens).
  • Codec negotiation between source + renderer (delegates to cast_codecs).
  • Lookahead prewarm for the next queued track (so transcode is
    already started by the time the renderer fetches it).
  • Cancellation: when a session goes away (user picks a different
    output, server shuts down, renderer drops off network), every
    in-flight ffmpeg launched on its behalf is killed.

We hold sessions in a process-global dict keyed by ``target_id``
(the cast_targets.CastTarget.id).  A single user controlling N
targets has N sessions; selecting the same target a second time
re-uses the existing session (idempotent connect).  Sessions
self-evict after 10 minutes of inactivity to free network resources.

Why "session" not "client": a Chromecast object is expensive to
construct (mDNS + WebSocket handshake), and DLNA description-URL
fetches involve a second HTTP round-trip — both want to be cached.
Sessions are also the right scope for queue state, since the
renderer's view of the queue must stay coherent across multiple
play/pause toggles from the SoniqBoom UI.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from soniqboom.core import cast_codecs, cast_tokens
from soniqboom.core.cast_targets import CastTarget
from soniqboom.core.data import get_track


# ── Lookahead prewarm window ────────────────────────────────────────────────
# Mirror the player.js lookahead (Spotify-research-derived: N+3 only pays
# off on uninterrupted queue listening; N+1 + N+2 covers the realistic
# zap pattern with the smallest cache-budget cost).  Each prewarm fires
# in the background via conversion_cache.start_background_render, under the
# web prewarm's background gate (``_start_gated_render``) — so the
# user-facing /play returns immediately and the renderer's GET on track N+1
# hits a warm cache.
_PREWARM_WINDOW = 2

log = logging.getLogger(__name__)


# Session idle timeout — 10 min covers a long pause without forcing a
# manual reconnect, while still freeing dead sessions promptly.
_IDLE_TIMEOUT_S = 10 * 60
# A queued AirPlay track that ended before half its length, within this many
# seconds, was not played (an AirPlay 1 receiver that never starts: ~6 s);
# after so many of them, or failed starts, in a row the queue stops.
_QUICK_END_S, _QUICK_ENDS_MAX = 8.0, 3
_PAUSED_TIMEOUT_S = 2 * 3600       # a paused AirPlay track keeps its session this long

# Time-to-live for the local LAN URL cache (see _server_base_url).
_BASE_URL_TTL_S = 60


# ── AirPlay artwork cache ───────────────────────────────────────────────────
# AirPlay 2 receivers (Apple TV / HomePod / macOS) show cover art on the
# now-playing screen, but pyatv's MediaMetadata.artwork wants raw *bytes*, not
# a URL — the receiver never fetches it itself.  So we resolve the art through
# the canonical pipeline (api.art._resolve_full_art, which already caches +
# falls back embedded→folder), size-cap it so a pathological multi-MB embedded
# cover doesn't get pushed on every track, and keep the last few in a bounded
# LRU so advancing through an album doesn't re-extract.  Negative results
# (no art) are cached as None too, so a tagless track isn't re-probed per skip.
_ART_CACHE_MAX = 24                       # most-recently-used track arts
_ART_MAX_BYTES = 2 * 1024 * 1024          # cap before downscaling (2 MiB)
_ART_DOWNSCALE_PX = 640                   # longest edge when downscaling
_ART_RESOLVE_TIMEOUT_S = 2.0              # hard bound — art must not stall play
_art_cache: "OrderedDict[str, bytes | None]" = OrderedDict()
_art_cache_lock = asyncio.Lock()


def _downscale_art(raw: bytes) -> bytes | None:
    """Downscale an oversized cover to ``_ART_DOWNSCALE_PX`` as JPEG.

    CPU-bound (PIL decode/encode) — call via ``asyncio.to_thread``.  Returns
    ``None`` if Pillow can't process the bytes: the caller only reaches here
    for images already over ``_ART_MAX_BYTES``, so forwarding them un-shrunk
    would violate the cap — dropping the art frame is the safe choice (Pillow
    is a hard dependency, so this path is effectively unreachable in prod).
    """
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.thumbnail((_ART_DOWNSCALE_PX, _ART_DOWNSCALE_PX))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=82)
        data = out.getvalue()
        if data:
            return data
    except Exception:                     # noqa: BLE001 — Pillow missing / decode failed
        log.debug("artwork downscale failed (%d bytes)", len(raw), exc_info=True)
    return None


class _ArtPending(Exception):
    """A track's online cover is being looked up: "no art" is not final."""


async def _resolve_and_cap_art(track_id: str) -> bytes | None:
    """Resolve cover bytes via the canonical art pipeline and size-cap them.
    A track with no cover of its own gets its stored online cover; while one
    can still turn up (its lookup under way, waiting, or cut short),
    ``_ArtPending`` (so the miss is not remembered)."""
    from soniqboom.api.art import FOLDER_WAIT_S, _resolve_full_art, online_cover_for
    raw, _mime = await _resolve_full_art(track_id, wait_folder=FOLDER_WAIT_S)
    if not raw:
        raw, may_come = await online_cover_for(track_id, "full")
        if may_come:
            raise _ArtPending(track_id)
    if not raw:
        return None
    if len(raw) <= _ART_MAX_BYTES:
        return raw
    return await asyncio.to_thread(_downscale_art, raw)


def _art_key(track_id: str) -> str:
    """The now-playing cover's cache key: the track, plus the generated cover's
    own key for a retro track (``gen_cover.spec_for`` — what it prints), so an
    edit or an in-place change that alters that cover is a miss, never the old
    picture until a restart."""
    try:
        from soniqboom.core import gen_cover
        from soniqboom.core.store import get_store
        spec = gen_cover.spec_for(get_store().get_track(track_id))
    except Exception:                     # noqa: BLE001 — art is best-effort
        spec = None
    return f"{track_id}|g{spec.key[:12]}" if spec is not None else track_id


def forget_artwork() -> None:
    """Forget the covers kept for now-playing frames — which cover a track
    gets has changed (the online-cover setting)."""
    _art_cache.clear()


async def _airplay_artwork_bytes(track_id: str) -> bytes | None:
    """Cover-art bytes for an AirPlay now-playing frame, or ``None``.

    Bounded LRU over recent tracks; oversized images are downscaled so the
    pushed frame never exceeds ``_ART_MAX_BYTES``.  Art is best-effort and now
    sits in the playback-start critical path (awaited under the session lock),
    so resolution is hard-bounded by ``_ART_RESOLVE_TIMEOUT_S`` — a slow or
    hung art source (stalled SMB/FTP mount, mutagen on a huge file) can never
    stall playback.  A timeout / transient error returns ``None`` WITHOUT
    caching, so a later play retries; only a definitive result (bytes, or a
    genuine "no art") is cached (negative cache suppresses re-probing tagless
    tracks on every skip).
    """
    key = _art_key(track_id)
    async with _art_cache_lock:
        if key in _art_cache:
            _art_cache.move_to_end(key)
            return _art_cache[key]

    try:
        art = await asyncio.wait_for(
            _resolve_and_cap_art(track_id), timeout=_ART_RESOLVE_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.debug("airplay artwork resolve timed out track=%s — skipping", track_id)
        return None
    except Exception:                     # noqa: BLE001 — art is best-effort
        log.debug("airplay artwork resolve failed track=%s", track_id, exc_info=True)
        return None

    async with _art_cache_lock:
        _art_cache[key] = art
        _art_cache.move_to_end(key)
        while len(_art_cache) > _ART_CACHE_MAX:
            _art_cache.popitem(last=False)
    return art


# ── Public types ───────────────────────────────────────────────────────────

@dataclass
class QueueItem:
    track_id:        str
    title:           str = ""
    artist:          str = ""
    album:           str = ""
    duration_s:      float = 0.0
    album_art_url:   str = ""
    # Sub-song selector for SID / tracker / GME formats — ignored for
    # everything else.  Defaults to 0 (the first / only sub-song).
    subsong:         int = 0


@dataclass
class SessionState:
    target:          CastTarget
    last_activity:   float = field(default_factory=time.time)
    delivered_codec: str | None = None
    source_codec:    str | None = None
    transcode_used:  bool = False
    queue:           list[QueueItem] = field(default_factory=list)
    queue_index:     int = 0
    user_pref:       str = "auto"          # 'auto' | 'force-mp3' | 'force-flac' | 'force-original'

    def touch(self) -> None:
        self.last_activity = time.time()

    def to_public(self) -> dict:
        return {
            "target":          self.target.to_public(),
            "delivered_codec": self.delivered_codec,
            "source_codec":    self.source_codec,
            "transcode":       self.transcode_used,
            "queue_size":      len(self.queue),
            "queue_index":     self.queue_index,
            "user_pref":       self.user_pref,
        }


async def _start_gated_render(priority: int, cache_key: str, format_type: str,
                              render_fn) -> None:
    """``conversion_cache.start_background_render`` under the web prewarm's
    background gate (``stream._bg_render_sem``).

    The slot is taken BEFORE the render registers as in flight: a foreground
    play of the same track that arrives meanwhile renders it itself instead of
    waiting on a render still queued behind background work.  The render task
    releases the slot when it ends; nothing is started (and the slot is handed
    straight back) when the entry is already cached or being rendered."""
    from soniqboom.api import stream as _stream
    from soniqboom.core import conversion_cache as _cc
    gate = _stream._bg_render_sem
    await gate.acquire(priority)
    handed_off = False
    try:
        if cache_key in _cc._bg_renders or cache_key in _cc._inflight:
            return
        if await _cc.get_cached(cache_key) is not None:
            return
        if cache_key in _cc._bg_renders or cache_key in _cc._inflight:
            return                      # started while the cache lookup ran

        async def _gated():
            # The render is background work at ``priority`` (it may stop a
            # render nobody listens to only as the web prewarm may).
            prio_tok = _stream._BG_PRIO.set(priority)
            try:
                return await render_fn()
            finally:
                _stream._BG_PRIO.reset(prio_tok)
                gate.release()
        # No await between the check above and the registration inside.
        await _cc.start_background_render(cache_key, format_type, _gated)
        handed_off = True
    finally:
        if not handed_off:
            gate.release()


class CastSession:
    """Wraps a per-target protocol controller + holds the running
    state we need across multiple API calls."""

    def __init__(self, target: CastTarget) -> None:
        self.target = target
        self.state  = SessionState(target=target)
        self._controller: Any | None = None
        self._caps: set[str] | None  = None
        self._lock = asyncio.Lock()
        # Strong-reference set for fire-and-forget prewarm tasks.
        # asyncio.create_task without a strong reference is GC-eligible
        # the moment the coroutine yields; on a stressed event loop the
        # background prewarm can silently disappear before the renderer
        # finishes — Audio-2 P1.  Add to the set on schedule, discard
        # via done-callback on completion.
        self._prewarm_tasks: set[asyncio.Task] = set()
        # AirPlay: what was started last (``_play_track_locked``'s arguments),
        # for a resume and the next queue entry, and a count of starts and
        # stops — a stream that ended before the newest one moves nothing on.
        self._now: dict | None = None
        self._play_gen = 0
        self._started_at = 0.0
        self._length_s = 0.0            # what was left to play at that start (0: not known)
        self._quick_ends = 0            # tracks in a row that did not play
        self._ended_gen = 0             # the start whose end waits for ``_advance``
        self._resume_next = False       # paused as a track ended: a resume starts the next
        self._queue_error: str | None = None    # why the queue stopped (``position``)

    # ── Controller lazy-init ───────────────────────────────────────────

    async def _ensure_controller(self) -> Any:
        if self._controller is not None:
            return self._controller
        proto = self.target.protocol.lower()
        if proto == "dlna":
            from soniqboom.core.cast_dlna import DLNAController
            # SSDP's LOCATION header gives us the renderer's real
            # description URL; cast_targets.CastTarget now plumbs it
            # through.  Fall back to a host:port synthesis only when
            # discovery somehow returned a target without one (manual
            # add via Settings, for example).
            desc_url = (
                self.target.description_url
                or f"http://{self.target.host}:{self.target.port or 80}/description.xml"
            )
            ctrl = DLNAController(description_url=desc_url, target_id=self.target.id)
        elif proto == "cast":
            from soniqboom.core.cast_chromecast import ChromecastController
            ctrl = ChromecastController(
                host=self.target.host,
                port=self.target.port or 8009,
                uuid=self.target.id,
                target_id=self.target.id,
            )
        elif proto == "airplay":
            from soniqboom.core.cast_airplay import AirPlayController
            ctrl = AirPlayController(
                identifier=self.target.id,
                target_id=self.target.id,
            )
        else:
            raise ValueError(f"Unknown cast protocol: {self.target.protocol}")
        try:
            await ctrl.connect()
        except Exception:
            # connect() raised — release whatever resources the
            # controller may have already opened (aiohttp session,
            # pychromecast worker thread, pyatv session) before
            # propagating.  Without this every failed connect leaks
            # a controller object that holds OS-level handles open
            # until GC.
            try:
                await ctrl.disconnect()
            except Exception:
                pass
            raise
        self._controller = ctrl
        # First post-connect: probe capabilities once and cache.
        try:
            self._caps = await ctrl.capabilities()
        except Exception:
            log.warning("Capability probe failed for %s; using protocol default", self.target.id)
            self._caps = set(cast_codecs.DEFAULT_CAPS.get(proto, {"mp3"}))
        return ctrl

    # ── Public surface ─────────────────────────────────────────────────

    async def play_track(
        self,
        *,
        track_id: str,
        user_id: str | int | None = None,
        base_url: str | None = None,
        subsong: int = 0,
    ) -> dict:
        """Play a single track on the target.  Returns a dict with the
        delivered codec, transcode flag, and stream URL (for debug).

        ``subsong`` selects the sub-tune index for SID / tracker / GME
        formats.  Defaults to 0; the API layer plumbs the user-picked
        value through here, and we encode it in the signed cast URL so
        the renderer's GET resolves to the same sub-tune the user
        clicked in the SoniqBoom UI.
        """
        async with self._lock:
            return await self._play_track_locked(
                track_id=track_id, user_id=user_id, base_url=base_url,
                subsong=subsong,
            )

    async def _play_track_locked(
        self,
        *,
        track_id: str,
        user_id: str | int | None = None,
        base_url: str | None = None,
        subsong: int = 0,
        from_queue: bool = False,
        start_s: float = 0.0,
    ) -> dict:
        """Lock-already-held variant of play_track.  Callers that already
        hold ``self._lock`` (e.g. queue_next) must use this — re-entering
        play_track would deadlock since asyncio.Lock isn't reentrant.

        AirPlay only: ``from_queue`` — the queue moves on when the track has
        ended; ``start_s`` — where in the track to start (a resume)."""
        self._play_gen += 1
        gen = self._play_gen
        self._resume_next, self._queue_error = False, None
        ctrl = await self._ensure_controller()
        track = await get_track(track_id)
        if not track:
            raise LookupError(f"Track {track_id} not in library")

        src_ext = (track.path or "").rsplit(".", 1)[-1].lower()
        src_codec = _NORMALISE_SRC.get(src_ext, src_ext)

        target_codec, needs_transcode = cast_codecs.negotiate_codec(
            source_codec   = src_codec,
            renderer_caps  = self._caps,
            protocol       = self.target.protocol,
            user_pref      = self.state.user_pref,
        )

        # AirPlay 2: always a FLAC encoded for it, from ``start_s`` on
        # (``cast_airplay.capabilities`` / ``needs_start_url``).
        piped = (self.target.protocol == "airplay"
                 and getattr(ctrl, "needs_start_url", False) is True)
        if piped:
            target_codec, needs_transcode = "flac", True

        forced_sr = _dsd_forced_sr(src_codec)

        url = cast_tokens.build_stream_url(
            base_url     = base_url or await _server_base_url(self.target.host),
            track_id     = track_id,
            track_meta   = _track_meta(track),
            codec        = target_codec if needs_transcode else None,
            sample_rate  = forced_sr,
            subsong      = int(subsong or 0),
            user_id      = user_id,
            target_id    = self.target.id,
            ttl_seconds  = cast_tokens.ttl_for_playback(getattr(track, "duration", 0)),
            start_s      = start_s if piped else None,
        )
        spec = cast_codecs.CODECS.get(target_codec)
        content_type = spec.content_type if spec else "audio/mpeg"

        # Build a DIDL-Lite payload only for DLNA — Cast / AirPlay
        # take their own metadata dicts.
        didl = ""
        if self.target.protocol == "dlna":
            from soniqboom.core.cast_dlna import build_didl_lite
            protocol_info = f"http-get:*:{content_type}:{cast_codecs.content_features(target_codec)}"
            didl = build_didl_lite(
                track_id       = track_id,
                title          = getattr(track, "title", "") or "",
                artist         = getattr(track, "artist", "") or "",
                album          = getattr(track, "album", "") or "",
                album_art_url  = "",
                duration_s     = float(getattr(track, "duration", 0) or 0),
                stream_url     = url,
                protocol_info  = protocol_info,
            )

        # Dispatch to the right controller signature.
        if self.target.protocol == "dlna":
            await ctrl.play(stream_url=url, didl_metadata=didl)
        elif self.target.protocol == "cast":
            await ctrl.play(
                stream_url    = url,
                content_type  = content_type,
                title         = getattr(track, "title", "") or "",
                artist        = getattr(track, "artist", "") or "",
                album         = getattr(track, "album", "") or "",
                duration_s    = float(getattr(track, "duration", 0) or 0),
            )
        elif self.target.protocol == "airplay":
            # (before the play: a stream can end while it is being started)
            before = self._now
            length = float(getattr(track, "duration", 0) or 0)
            self._length_s = max(0.01, length - start_s) if length > 0 else 0.0
            self._now = {"track_id": track_id, "user_id": user_id, "base_url": base_url,
                         "subsong": subsong, "from_queue": from_queue}
            self._started_at = time.monotonic()
            try:
                await ctrl.play(
                    stream_url    = url,
                    content_type  = content_type,
                    title         = getattr(track, "title", "") or "",
                    artist        = getattr(track, "artist", "") or "",
                    album         = getattr(track, "album", "") or "",
                    album_art     = await _airplay_artwork_bytes(track_id),
                    start_s       = start_s,
                    on_ended      = lambda: self._track_ended(gen),
                )
            except BaseException:
                if self._paused_at() is not None:
                    self._now = before      # (still paused: a resume plays that one)
                raise

        self.state.delivered_codec = target_codec
        self.state.source_codec    = src_codec
        self.state.transcode_used  = needs_transcode
        self.state.touch()

        # Fire lookahead prewarm for N+1 / N+2 in the queue (if we
        # have one).  Bounded — the helper is a no-op for tracks the
        # cache already holds, so spamming is cheap.  Schedule
        # asynchronously so the user-facing /play response doesn't
        # block on the prewarm setup.  Strong-ref via _prewarm_tasks
        # so a stressed loop can't GC the task before it completes.
        _pt = asyncio.create_task(self._prewarm_lookahead(track_id))
        self._prewarm_tasks.add(_pt)
        _pt.add_done_callback(self._prewarm_tasks.discard)

        return {
            "stream_url":       url,
            "delivered_codec":  target_codec,
            "source_codec":     src_codec,
            "transcode":        needs_transcode,
            "content_type":     content_type,
        }

    async def _prewarm_lookahead(self, current_track_id: str) -> None:
        """Speculatively render the next N tracks in the cast queue
        so the renderer's GET on track N+1 hits a warm cache.

        Mirrors player.js's lookahead loop (which already powers the
        web UI via /api/stream/{id}/prewarm).  The renderer's
        ``/cast/{token}`` GET will then short-circuit through the
        ``cached_path is not None`` branch in cast_stream.cast_stream,
        which range-serves the existing on-disk WAV at < 100 ms first
        byte — same UX as a hot replay.

        No-op when the queue is empty or has a single item; bounded
        by ``_PREWARM_WINDOW`` so a 200-track queue load doesn't
        spawn 200 simultaneous renders.  With "Prepare upcoming tracks"
        (``render_prewarm``) off, rendered formats (retro, Amiga) are
        skipped and conversions still prepared, like the web player's
        lookahead.  Each render runs under the web prewarm's background gate
        (``stream._bg_render_sem``: the next track at ``PRIO_NEXT``, the
        rest at ``PRIO_AHEAD``), so cast lookahead never takes the render
        slot a live play needs; a source download happens before the gate.
        """
        if not self.state.queue:
            return
        # Find current track's position in the queue (it may have moved
        # since /queue was last set, or play_track was called outside
        # a queue context).
        try:
            cur_idx = next(
                i for i, q in enumerate(self.state.queue)
                if q.track_id == current_track_id
            )
        except StopIteration:
            return
        upcoming = self.state.queue[cur_idx + 1 : cur_idx + 1 + _PREWARM_WINDOW]
        if not upcoming:
            return

        # Late imports so a transient init failure in stream.py doesn't
        # take down the cast session — prewarm is best-effort.
        try:
            from soniqboom.api.stream import (
                _SID_EXTS, _MIDI_EXTS, _TRACKER_EXTS, _UADE_EXTS, _HVL_EXTS,
                _GME_EXTS_STREAM, _DSD_EXTS, NATIVE,
                _render_sid, _render_midi, _render_tracker, _render_uade,
                _render_hvl, _render_gme, _render_to_transcoded_flac, gme_slot,
                PRIO_NEXT, PRIO_AHEAD,
                _prewarm_enabled, _render_ident, _is_rendered_ext,
            )
            from soniqboom.core.conversion_cache import (
                _cache_key as _ck,
                is_cache_ready,
            )
            from soniqboom.core.cast_render import materialize_source
            from soniqboom.config import settings as _settings
        except Exception:
            log.exception("cast prewarm: import of render helpers failed")
            return
        # "Prepare upcoming tracks" gates the rendered formats only.
        render_ok = _prewarm_enabled()

        for pos, item in enumerate(upcoming):
            prio = PRIO_NEXT if pos == 0 else PRIO_AHEAD
            try:
                track = await get_track(item.track_id)
                if not track:
                    continue
                src_ext = "." + (track.path.rsplit(".", 1)[-1].lower())
                src_codec = src_ext.lstrip(".")
                # ``item.subsong`` names a tune; 0 is the bare play — the
                # file's default tune, which for a multi-tune Amiga / libgme
                # file is probed once (``stream.ensure_default_tune``) on the
                # materialised file before its key is known.  Every render
                # but SID is keyed by the tune index (``stream.tune_index``).
                from soniqboom.api.stream import (
                    _bare_play_track, _probe_family, default_tune_known,
                    tune_index as _tune_index, _tune_count,
                )
                if (not item.subsong and _tune_count(track) > 1
                        and default_tune_known(item.track_id, track) is None
                        and _probe_family(src_ext, False) is not None):
                    _src0 = await materialize_source(track.path, item.track_id, lane="scan")
                    if _src0 is None:
                        continue
                    track = await _bare_play_track(item.track_id, track, _src0,
                                                   _probe_family(src_ext, False, _src0))
                _idx = _tune_index(item.track_id, track, int(item.subsong or 0) or None)

                # Skip native pass-through formats — they don't need
                # prewarm (range-served straight off disk).  EXCEPT
                # when the negotiator would transcode anyway (e.g.
                # FLAC source + MP3-only renderer caps).
                target_codec, needs_transcode = cast_codecs.negotiate_codec(
                    source_codec  = src_codec,
                    renderer_caps = self._caps,
                    protocol      = self.target.protocol,
                    user_pref     = self.state.user_pref,
                )
                if not needs_transcode and src_ext in NATIVE:
                    continue
                rendered = _is_rendered_ext(*_render_ident(track.path, track))
                if rendered and not render_ok:
                    continue
                if not rendered and getattr(self._controller, "needs_start_url", False) is True:
                    continue            # (AirPlay 2: encoded as it plays, no copy is used)

                # NOTE: each branch below resolves the source to a LOCAL path via
                # ``_local_src()`` ONLY after its ``is_cache_ready`` check passes
                # — i.e. exactly where the old ``Path(track.path)`` sat.  Keeping
                # the resolve after the cache-check means an already-prewarmed
                # upcoming track is NOT re-fetched.  ``_local_src`` handles the
                # "remote scheme checked before the archive member" bug: it
                # partitions the ``::`` archive tail FIRST so a composite path
                # (``ftp://…a.zip::x.mod``) fetches only the OUTER container then
                # extracts the member, and lands a plain ``ftp://…`` source in the
                # local cache — a raw virtual path can't be handed to the
                # renderers / ffmpeg.  Returns ``None`` (→ skip this item) on a
                # miss; the foreground play will still resolve it.
                async def _local_src(_t=track, _it=item):
                    return await materialize_source(_t.path, _it.track_id, lane="scan")

                # Build the cache-key matching what cast_stream / the
                # main stream handler use.  If the entry is already
                # cached (or in-flight), _start_gated_render is a fast
                # no-op.
                from soniqboom.core.cast_render import one_tune_route
                from soniqboom.api import stream as _stream_routes
                if _render_ident(track.path, track)[0] in (
                        _stream_routes._DMXMUS_ROUTE, _stream_routes._ADLIB_ROUTE,
                        _stream_routes._ZX_ROUTE):
                    # A DMX MUS / GMF / AdLib / ZX file under a suffix another engine
                    # owns (its record's format names it): the web prewarm,
                    # which routes it as a play does — never that engine.
                    _stream_routes._schedule_prewarm(
                        item.track_id, track, int(item.subsong or 0) or None, prio,
                        f"cast:{self.target.id}")
                    continue
                _one = one_tune_route(item.track_id, track.path, track)
                if _one is not None:
                    # MDX, SunVox, MGSDRV, GoatTracker, FamiTracker — their own
                    # renderer, under the key a play renders to (cast_render).
                    from soniqboom.api.stream import (
                        _own_engine, _own_variant, _psf_tuned, _render_psf, tune_index,
                    )
                    # (per tune for a GoatTracker / FamiTracker file with several)
                    _tuned = _psf_tuned(_one, track)
                    _tune = (tune_index(item.track_id, track, int(item.subsong or 0) or None)
                             if _tuned else 0)
                    ck = _ck(track_id=item.track_id, format_type="psf", subsong=_tune,
                             variant=_own_variant(_own_engine(_one)[0]), tuned=_tuned)
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    await _start_gated_render(
                        prio, ck, "psf", lambda p=path, n=_tune: _render_psf(p, n))
                elif src_ext in _SID_EXTS:
                    target_dur = int(getattr(_settings, "sid_default_duration", 180))
                    from soniqboom.api.stream import sid_stereo as _sid_stereo
                    _sid_st = _sid_stereo(track)          # (a 2SID / 3SID tune: stereo)
                    ck = _ck(
                        track_id=item.track_id, format_type="sid",
                        subsong=int(item.subsong or 0), duration=target_dur,
                        variant="st" if _sid_st else None,
                    )
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    from soniqboom.api import stream as _stream_mod
                    from soniqboom.core import online_catalog
                    # (a catalogue 2SID / 3SID tune not yet read on a play:
                    # its chip count from the file's header, as the cast's
                    # own play will render it — stereo, under "st")
                    await online_catalog.store_sid_chips(item.track_id, path)
                    if not _sid_st and _stream_mod.sid_stereo_by_id(item.track_id):
                        _sid_st = True
                        ck = _ck(track_id=item.track_id, format_type="sid",
                                 subsong=int(item.subsong or 0), duration=target_dur,
                                 variant="st")
                        if await is_cache_ready(ck):
                            continue
                    if not await asyncio.to_thread(_stream_mod._is_c64_sid, path):
                        # A SidMon (Amiga) .sid: uade, as the play renders it.
                        _stream_mod._schedule_prewarm(
                            item.track_id, track, int(item.subsong or 0) or None, prio,
                            f"cast:{self.target.id}")
                        continue
                    await _start_gated_render(
                        prio, ck, "sid",
                        lambda p=path, ss=int(item.subsong or 0), d=target_dur, st=_sid_st:
                            _render_sid(p, subsong=ss, duration=d, stereo=st),
                    )
                elif src_ext in _MIDI_EXTS:
                    # (the synth it plays on now: ``stream.midi_variant``)
                    # (tune by tune for an XMIDI file holding several songs:
                    # ``stream.midi_cache_key``)
                    from soniqboom.api.stream import (
                        midi_cache_key, midi_tune_plan, midi_variant_async,
                    )
                    _msf = await midi_variant_async(src_ext)
                    ck = midi_cache_key(item.track_id, track, _idx, _msf)
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    _mtrack, _mt, _, _msong = await midi_tune_plan(
                        item.track_id, track, path, src_ext, _idx)
                    ck = midi_cache_key(item.track_id, _mtrack, _mt, _msf)
                    await _start_gated_render(
                        prio, ck, "midi",
                        lambda p=path, s=_msong: _render_midi(p, song_args=s),
                    )
                elif src_ext in _HVL_EXTS:
                    # HivelyTracker — bundled hvl2wav (uade/openmpt can't
                    # decode HVL).  Checked before the uade + tracker branches.
                    ck = _ck(
                        track_id=item.track_id, format_type="hvl",
                        subsong=_idx,
                    )
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    await _start_gated_render(
                        prio, ck, "hvl",
                        lambda p=path, ss=_idx:
                            _render_hvl(p, subsong=ss),
                    )
                elif src_ext in _UADE_EXTS:
                    # AHX — uade123, not openmpt123.  Checked before the
                    # tracker branch (same priority as the foreground path
                    # in stream.py).
                    # Tune N > 0 of a module numbered from 1 renders under
                    # its own key (see stream.uade_cache_variant).
                    from soniqboom.api.stream import (
                        _uade_resolve_base, uade_cache_key, uade_cache_key_known,
                    )
                    _ss = _idx
                    ck = uade_cache_key_known(item.track_id, _ss, track)
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    # (an Oktalyzer module cut short: libopenmpt's, under the
                    # key the cast play renders — never a uade render that
                    # doesn't start; with no sample data, nothing to prepare)
                    from soniqboom.api.stream import _render_tracker, okt_cut_route
                    _okt = await asyncio.to_thread(okt_cut_route, src_ext, True, path)
                    if _okt is not None:
                        ck = _ck(track_id=item.track_id, format_type="tracker", subsong=_ss)
                        if not _okt.silent and not await is_cache_ready(ck):
                            await _start_gated_render(
                                prio, ck, "tracker",
                                lambda p=path, ss=_ss: _render_tracker(p, subsong=ss),
                            )
                        continue
                    _base = await _uade_resolve_base(item.track_id, track, path, _ss)
                    ck = uade_cache_key(item.track_id, _ss, _base)
                    if await is_cache_ready(ck):
                        continue
                    await _start_gated_render(
                        prio, ck, "uade",
                        lambda p=path, ss=_ss, b=_base:
                            _render_uade(p, subsong=ss, subsong_base=b),
                    )
                elif src_ext in _TRACKER_EXTS and src_ext != ".imf":
                    ck = _ck(
                        track_id=item.track_id, format_type="tracker",
                        subsong=_idx,
                    )
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    await _start_gated_render(
                        prio, ck, "tracker",
                        lambda p=path, ss=_idx:
                            _render_tracker(p, subsong=ss),
                    )
                elif src_ext in _GME_EXTS_STREAM:
                    from soniqboom.api.stream import _gme_variant
                    ck = _ck(
                        track_id=item.track_id, format_type="gme",
                        subsong=_idx, variant=_gme_variant(src_ext),
                    )
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    await _start_gated_render(
                        prio, ck, "gme",
                        lambda p=path, ss=_idx:
                            _render_gme(p, subsong=gme_slot(item.track_id, ss)),
                    )
                elif _is_rendered_ext(*_render_ident(track.path, track)):
                    # The other rendered families (PSF, SNDH, YM, SC68,
                    # AdLib / IMF, the uade family): the web player's own
                    # prewarm renders them — under its background gate, after
                    # fetching the source on the scan lane — to the keys the
                    # cast play reads (``stream.render_chip_family``).
                    from soniqboom.api import stream as _stream_mod
                    _stream_mod._schedule_prewarm(
                        item.track_id, track, int(item.subsong or 0) or None, prio,
                        f"cast:{self.target.id}")
                else:
                    # ffmpeg-native sources that still need transcoding
                    # to match the renderer's codec (FLAC→MP3, DSD→FLAC,
                    # ALAC→MP3, etc.).  Same cache namespace as the
                    # main stream handler so a foreground play hits
                    # the warmed entry.
                    #
                    # Audio-2 P0: DSD sources have their target_sample_rate
                    # forced to 88200 by self.play (line 226-231 here),
                    # and the cast_stream layer threads that forced value
                    # into _ck.  Without matching it in the prewarm key
                    # the entry we prewarm at "ar0" never serves the
                    # foreground play at "ar88200" — every DSD cold start
                    # re-renders despite the N+1 prewarm "completing".
                    _prewarm_forced_sr: int | None = None
                    # src_ext is DOTTED (".dsf") — the old dotless tuple never
                    # matched, so every DSD cast track cold-started despite a
                    # "completed" prewarm (QA 2026-07-02, cache-key mismatch).
                    if src_ext in (".dsf", ".dff", ".wsd"):
                        _prewarm_forced_sr = 88200
                    ck = _ck(
                        track_id=item.track_id, format_type="transcoded",
                        codec=target_codec, target_rate=_prewarm_forced_sr,
                    )
                    if await is_cache_ready(ck):
                        continue
                    path = await _local_src()
                    if path is None:
                        continue
                    from soniqboom.api import stream as _stream_mod
                    if src_ext == ".dsf" and await asyncio.to_thread(
                            _stream_mod._dsf_is_dreamcast, path):
                        # A Dreamcast rip, not DSD: rendered like a play.
                        _stream_mod._schedule_prewarm(
                            item.track_id, track, int(item.subsong or 0) or None, prio,
                            f"cast:{self.target.id}")
                        continue
                    src_dur = float(getattr(track, "duration", 0) or 0) or None
                    await _start_gated_render(
                        prio, ck, "transcoded",
                        lambda p=path, c=target_codec, d=src_dur, sr=_prewarm_forced_sr:
                            _render_to_transcoded_flac(
                                p, codec=c, source_duration=d, target_rate=sr,
                            ),
                    )
            except Exception:
                log.exception(
                    "cast prewarm: skipping track %s after exception",
                    item.track_id,
                )

    def _track_ended(self, gen: int) -> None:
        """An AirPlay stream ended by itself (on the event loop): start the
        next queue entry, when the track was one."""
        if gen != self._play_gen or not (self._now or {}).get("from_queue"):
            return
        self.state.touch()              # (nobody may have asked for minutes: not idle)
        played = time.monotonic() - self._started_at
        limit = min(_QUICK_END_S, self._length_s / 2) if self._length_s else _QUICK_END_S
        self._quick_ends = self._quick_ends + 1 if played < limit else 0
        if self._quick_ends >= _QUICK_ENDS_MAX:
            self._stop_queue("The receiver ended the stream at once.")
            return
        self._ended_gen = gen
        t = asyncio.create_task(self._advance(gen))
        self._prewarm_tasks.add(t)                  # (a strong reference)
        t.add_done_callback(self._prewarm_tasks.discard)

    def _stop_queue(self, why: str) -> None:
        """The queue goes no further by itself; ``position`` says why."""
        log.warning("cast: the queue on %s stopped (%d tracks in a row did not play): %s",
                    self.target.id, self._quick_ends, why)
        self._quick_ends = 0
        self._queue_error = why

    async def _advance(self, gen: int) -> None:
        """Start the queue entry after the one that ended.  One that does not
        start is passed by, up to ``_QUICK_ENDS_MAX`` in a row; a receiver
        that wants a PIN ends the queue at once."""
        async with self._lock:
            if (gen != self._play_gen or self._controller is None or not self._now
                    or self._resume_next):
                return                  # (something else was started, stopped or paused)
            now = dict(self._now)
            while True:
                try:
                    got = await self._queue_step_locked(
                        user_id=now["user_id"], base_url=now["base_url"])
                    if got is None:
                        log.info("cast: the queue of %s has ended", self.target.id)
                    return
                except LookupError:
                    continue            # (gone from the library: the one after it)
                except Exception as exc:
                    log.exception("cast: the next track did not start on %s", self.target.id)
                    from soniqboom.core.cast_airplay import PairingRequiredError
                    self._quick_ends += 1
                    if (isinstance(exc, PairingRequiredError)
                            or self._quick_ends >= _QUICK_ENDS_MAX):
                        self._stop_queue(str(exc) or type(exc).__name__)
                        return

    async def pause(self) -> None:
        async with self._lock:
            ctrl = await self._ensure_controller()
            if not self._between_tracks():
                await ctrl.pause()
            # (the track can end while the receiver is asked)
            self._resume_next = self._between_tracks()
            self.state.touch()

    async def resume(self) -> None:
        async with self._lock:
            ctrl = await self._ensure_controller()
            at = self._paused_at()
            if self._resume_next and self._now:
                # Paused just as a queued track ended: the next one.
                self._resume_next = False
                if await self._queue_step_locked(
                        user_id=self._now["user_id"],
                        base_url=self._now["base_url"]) is None and at is not None:
                    await ctrl.stop()           # (the queue's end: nothing is paused)
            elif at is not None and self._now:
                # AirPlay: the pause ended the stream — play on from there.
                await self._play_track_locked(**self._now, start_s=at)
            else:
                await ctrl.resume()
            self.state.touch()

    def _between_tracks(self) -> bool:
        """Has a queued AirPlay track ended and the next one not begun?"""
        return self._ended_gen == self._play_gen > 0

    def _paused_at(self) -> float | None:
        at = getattr(self._controller, "paused_at", None)
        return float(at) if isinstance(at, (int, float)) else None

    async def stop(self) -> None:
        async with self._lock:
            ctrl = await self._ensure_controller()
            self._play_gen += 1
            self._resume_next, self._queue_error = False, None
            await ctrl.stop()
            self.state.touch()

    async def seek(self, *, seconds: float) -> None:
        async with self._lock:
            ctrl = await self._ensure_controller()
            await ctrl.seek(seconds=seconds)
            self.state.touch()

    async def position(self) -> dict:
        async with self._lock:
            ctrl = await self._ensure_controller()
            self.state.touch()
            try:
                pos = await ctrl.position()
            except Exception:
                return {}
            if self._resume_next:
                pos = {**pos, "device_state": "paused"}
            if self._queue_error:
                pos = {**pos, "error": self._queue_error}
            return pos

    async def queue_load(
        self,
        items: list[QueueItem],
        *,
        user_id: str | int | None = None,
        base_url: str | None = None,
    ) -> None:
        """Replace the device queue with ``items``.

        For Cast (which has a real queue API) this issues a single
        QUEUE_LOAD.  For DLNA / AirPlay we stash the queue locally
        and use the lookahead prewarm to make track-to-track
        transitions feel gapless even without a native queue."""
        async with self._lock:
            ctrl = await self._ensure_controller()
            base = base_url or await _server_base_url(self.target.host)
            urls_meta: list[dict] = []
            kept: list[QueueItem] = []
            from soniqboom.core import skip_rules
            starts_in = 0.0          # seconds until the entry plays (the ones before it)
            for it in items:
                track = await get_track(it.track_id)
                if not track:
                    continue
                # The first entry is the one asked for — it plays; the rest
                # are dealt, and pass a reported-broken / undecodable track or
                # (with "Skip short tunes" on) a short tune by, as the web
                # player's queue does (GitHub #36/#37).
                if kept and skip_rules.entry_skipped(it.track_id, int(it.subsong or 0)):
                    continue
                kept.append(it)
                src_ext = (track.path or "").rsplit(".", 1)[-1].lower()
                src_codec = _NORMALISE_SRC.get(src_ext, src_ext)
                target_codec, needs_transcode = cast_codecs.negotiate_codec(
                    source_codec  = src_codec,
                    renderer_caps = self._caps,
                    protocol      = self.target.protocol,
                    user_pref     = self.state.user_pref,
                )
                dur = it.duration_s or float(getattr(track, "duration", 0) or 0)
                # Each link lives until its entry has played: QUEUE_LOAD
                # hands the device every URL now, and none is minted again.
                url = cast_tokens.build_stream_url(
                    base_url    = base,
                    track_id    = it.track_id,
                    track_meta  = _track_meta(track),
                    codec       = target_codec if needs_transcode else None,
                    sample_rate = _dsd_forced_sr(src_codec),
                    subsong     = int(it.subsong or 0),
                    user_id     = user_id,
                    target_id   = self.target.id,
                    ttl_seconds = cast_tokens.ttl_for_playback(dur, starts_in),
                )
                starts_in += dur if dur and dur > 0 else cast_tokens._UNKNOWN_DURATION_S
                spec = cast_codecs.CODECS.get(target_codec)
                urls_meta.append({
                    "stream_url":     url,
                    "content_type":   spec.content_type if spec else "audio/mpeg",
                    "title":          it.title or getattr(track, "title", "") or "",
                    "artist":         it.artist or getattr(track, "artist", "") or "",
                    "album":          it.album or getattr(track, "album", "") or "",
                    "album_art_url":  it.album_art_url,
                    "duration_s":     dur,
                })

            items = kept
            self.state.queue = list(items)
            self.state.queue_index = 0

            # Fire lookahead prewarm starting from index 0 so the
            # first AND subsequent tracks have warm cache by the time
            # the renderer fetches them.  We don't await — the
            # foreground play call below races ahead to give the
            # renderer audio immediately, while the background renders
            # of N+1 / N+2 complete in parallel.  Strong-ref the task
            # — see __init__ comment on _prewarm_tasks.
            if items:
                _pt = asyncio.create_task(self._prewarm_lookahead(items[0].track_id))
                self._prewarm_tasks.add(_pt)
                _pt.add_done_callback(self._prewarm_tasks.discard)

            if self.target.protocol == "cast" and urls_meta:
                await ctrl.queue_load(urls_meta)
            elif urls_meta:
                # First item plays immediately; rest are managed by us.
                first = urls_meta[0]
                if self.target.protocol == "dlna":
                    from soniqboom.core.cast_dlna import build_didl_lite
                    didl = build_didl_lite(
                        track_id      = items[0].track_id,
                        title         = first["title"],
                        artist        = first["artist"],
                        album         = first["album"],
                        album_art_url = first["album_art_url"],
                        duration_s    = first["duration_s"],
                        stream_url    = first["stream_url"],
                        protocol_info = f'http-get:*:{first["content_type"]}:',
                    )
                    await ctrl.play(stream_url=first["stream_url"], didl_metadata=didl)
                elif self.target.protocol == "airplay":
                    await self._play_track_locked(
                        track_id=items[0].track_id, user_id=user_id, base_url=base,
                        subsong=int(items[0].subsong or 0), from_queue=True)

            self.state.touch()

    async def queue_next(
        self,
        *,
        user_id: str | int | None = None,
        base_url: str | None = None,
    ) -> dict | None:
        """Advance to the next queued track manually (for renderers
        without native queue support).  Cast handles this itself via
        the QUEUE_LOAD ``autoplay=true`` flag, so this is a no-op
        there.

        Held under self._lock for the duration — uses _play_track_locked
        rather than re-entering play_track (asyncio.Lock isn't
        reentrant, the old release-then-reacquire dance race'd against
        any concurrent set_user_pref / queue_load).
        """
        async with self._lock:
            ctrl = await self._ensure_controller()
            self.state.touch()
            if self.target.protocol == "cast":
                await ctrl.queue_next()
                return None
            return await self._queue_step_locked(user_id=user_id, base_url=base_url)

    async def _queue_step_locked(self, *, user_id, base_url) -> dict | None:
        """Start the queue entry after the current one (lock held); None when
        there is none."""
        if not self.state.queue:
            return None
        # Pass what became skippable since the queue was loaded (a new
        # report, the setting turned on) by, as at load.  Nothing playable
        # left: the index stays where it is (so a "prev" still works).
        i = self.state.queue_index + 1
        while i < len(self.state.queue) and self._entry_skipped(i):
            i += 1
        if i >= len(self.state.queue):
            return None
        self.state.queue_index = i
        item = self.state.queue[i]
        return await self._play_track_locked(
            track_id=item.track_id, user_id=user_id, base_url=base_url,
            subsong=int(item.subsong or 0), from_queue=True,
        )

    def _entry_skipped(self, i: int) -> bool:
        """Does the skip-rules contract pass queue entry ``i`` by?"""
        from soniqboom.core import skip_rules
        it = self.state.queue[i]
        return skip_rules.entry_skipped(it.track_id, int(it.subsong or 0))

    async def queue_prev(
        self,
        *,
        user_id: str | int | None = None,
        base_url: str | None = None,
    ) -> dict | None:
        """Go back to the previous queued track manually (for renderers
        without native queue support).  Cast handles this itself via the
        receiver's QUEUE_UPDATE ``jump: -1`` message, so we delegate there.

        Mirror of :meth:`queue_next`.  Held under ``self._lock`` for the
        duration and uses ``_play_track_locked`` (the lock is not
        reentrant).  Going ``prev`` at the head of the queue clamps at
        index 0 and restarts the first track — the conventional media
        behaviour and harmless if the queue is a single item.
        """
        async with self._lock:
            ctrl = await self._ensure_controller()
            self.state.touch()
            if self.target.protocol == "cast":
                await ctrl.queue_prev()
                return None
            if not self.state.queue:
                return None
            cur = max(0, min(self.state.queue_index, len(self.state.queue) - 1))
            # Back past entries the queue passes by (as the web player's
            # previous does); none playable before: restart the current one.
            i = cur - 1
            while i >= 0 and self._entry_skipped(i):
                i -= 1
            self.state.queue_index = i if i >= 0 else cur
            item = self.state.queue[self.state.queue_index]
            return await self._play_track_locked(
                track_id=item.track_id, user_id=user_id, base_url=base_url,
                subsong=int(item.subsong or 0), from_queue=True,
            )

    async def set_user_pref(self, pref: str) -> None:
        if pref not in {"auto", "force-mp3", "force-flac", "force-original"}:
            raise ValueError(f"unknown user_pref: {pref!r}")
        async with self._lock:
            self.state.user_pref = pref
            self.state.touch()

    async def close(self) -> None:
        async with self._lock:
            if self._controller is not None:
                try:
                    await self._controller.disconnect()
                except Exception:
                    log.exception("disconnect failed for %s", self.target.id)
                self._controller = None
            self._caps = None


# ── Process-global session registry ────────────────────────────────────────

_sessions: dict[str, CastSession] = {}
_sessions_lock = asyncio.Lock()


async def get_session(target: CastTarget) -> CastSession:
    """Get-or-create a session for ``target``.  Idempotent."""
    async with _sessions_lock:
        s = _sessions.get(target.id)
        if s is None:
            s = CastSession(target)
            _sessions[target.id] = s
        return s


async def get_session_by_id(target_id: str) -> CastSession | None:
    async with _sessions_lock:
        return _sessions.get(target_id)


async def list_sessions() -> list[CastSession]:
    async with _sessions_lock:
        return list(_sessions.values())


async def close_session(target_id: str) -> None:
    async with _sessions_lock:
        s = _sessions.pop(target_id, None)
    if s is not None:
        await s.close()


def _streams_itself(s: "CastSession") -> bool:
    """Does this session's controller feed the receiver itself and is it
    doing so now (AirPlay: the stream is a task in this process — closing the
    session ends the track)?  Renderers that fetch the stream on their own
    (Chromecast, DLNA) don't say so and are reaped as before."""
    fn = getattr(s._controller, "streaming", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:                                   # noqa: BLE001
        return False


async def reap_idle_sessions() -> int:
    """Close sessions whose last_activity is older than _IDLE_TIMEOUT_S.
    Returns the number reaped.  Cheap to call frequently; intended for
    a periodic background task."""
    now = time.time()
    dead: list[CastSession] = []
    async with _sessions_lock:
        for tid, s in list(_sessions.items()):
            if now - s.state.last_activity > _IDLE_TIMEOUT_S:
                if _streams_itself(s):
                    continue        # (an AirPlay track still playing)
                if ((s._paused_at() is not None or s._resume_next)
                        and now - s.state.last_activity <= _PAUSED_TIMEOUT_S):
                    continue        # (paused: its place lives in the session)
                dead.append(_sessions.pop(tid))
    for s in dead:
        try:
            await s.close()
        except Exception:
            log.exception("reap close failed")
    return len(dead)


# ── Helpers ────────────────────────────────────────────────────────────────

# Map library "format" strings → canonical lowercase codec.
_NORMALISE_SRC = {
    "mp3":  "mp3",
    "flac": "flac",
    "wav":  "wav",
    "ogg":  "ogg",
    "opus": "opus",
    "m4a":  "m4a",   # may be ALAC or AAC; cast_codecs.negotiate_codec handles
    "aac":  "aac",
    "dsf":  "dsf",
    "dff":  "dff",
    "wsd":  "wsd",
}


def _dsd_forced_sr(src_codec: str) -> int | None:
    """DSD source: the cast link pins 88.2 kHz so the renderer accepts the
    PCM stream (ffmpeg's default for DSD256 is 352.8 kHz, which no consumer
    renderer decodes) — the rate ``_prewarm_lookahead`` warms (``ar88200``)."""
    return 88200 if src_codec in ("dsf", "dff", "wsd") else None


def _track_meta(track) -> dict:
    return {
        "title":  getattr(track, "title", "") or "",
        "artist": getattr(track, "artist", "") or "",
        "album":  getattr(track, "album", "") or "",
        "format": getattr(track, "format", "") or "",
    }


# renderer host ("" = none known) → (base URL, when it was picked)
_BASE_URL_CACHE: dict[str, tuple[str, float]] = {}


async def _server_base_url(target_host: str | None = None) -> str:
    """The base URL the renderer at ``target_host`` calls back to: our
    address on the interface the kernel routes to that renderer
    (``_pick_lan_ip``).  One address for every renderer — the route to a
    public address — was unreachable for a renderer on another interface (a
    Mac on Wi-Fi and Ethernet, a VPN up, a Docker host on several networks).

    Cached per renderer host for 60 s — interface discovery isn't free and
    the network state doesn't change between songs.
    """
    now = time.time()
    key = (target_host or "").strip()
    hit = _BASE_URL_CACHE.get(key)
    if hit is not None and now - hit[1] < _BASE_URL_TTL_S:
        return hit[0]
    from soniqboom.config import settings
    port = int(getattr(settings, "port", 8080) or 8080)
    ip = await asyncio.to_thread(_pick_lan_ip, key or None)
    base = f"http://{ip}:{port}"
    if len(_BASE_URL_CACHE) > 256:
        _BASE_URL_CACHE.clear()
    _BASE_URL_CACHE[key] = (base, now)
    return base


def _route_source_ip(dest: str) -> str | None:
    """The local IPv4 the kernel would send from to reach ``dest`` (UDP
    ``connect`` sends no packet), or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((dest, 9))
            return s.getsockname()[0]
    except (OSError, UnicodeError):
        return None


def _pick_lan_ip(target_host: str | None = None) -> str:
    """Pick a non-loopback IPv4 the renderer at ``target_host`` can reach:
    the source address of the route to it; without a (usable) host, the
    route to a public address.  Falls back to 127.0.0.1 only when no other
    interface is available — renderers typically can't dial that back (a
    renderer on this very host, whose route is loopback, gets it)."""
    if target_host:
        ip = _route_source_ip(target_host)
        if ip and ip != "0.0.0.0":
            return ip
    # Trick: open a UDP socket to a public address (no packets sent
    # since UDP is connectionless), then read the local endpoint
    # the kernel picked.  Works on macOS + Linux + most BSDs.
    return _route_source_ip("8.8.8.8") or "127.0.0.1"
