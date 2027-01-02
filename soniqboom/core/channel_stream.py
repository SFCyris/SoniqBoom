# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audio of a channel (``core/channels.py``): one endless MP3 / AAC stream.

**One encoder per channel, shared.**  A running channel is a ``StationHub``
(``core/station_hub.py`` — the radio relay's fan-out, burst-on-connect and
slow-listener drop) in a registry of its own, keyed by the channel id.  Its
producer runs ONE long-lived ffmpeg encoder (``-f f32le -ar 44100 -ac 2`` in,
CBR MP3 or ADTS AAC out) for as long as somebody listens; every listener is a
subscriber of that hub.  The first listener starts it, the last one leaving
stops it after the hub's grace (``station_hub._TEARDOWN_GRACE``): encoder,
decoder and renderer processes all end (``forksafe`` process groups).

**Continuous.**  A feeder task (``channel-feed:<id>``) picks the tracks and
feeds the encoder's stdin with 32-bit float PCM, 44.1 kHz stereo, paced at
real time (at most ``LEAD_S`` ahead of the wall clock).  So the stream is one
encode with the same sample rate, channels and bitrate across every track
boundary — never concatenated files.  Where the next audio isn't there in
time (a tune rendering first, a slow network source) the feeder writes
silence instead of letting the stream stall.

**Each track as playback hears it.**  The feeder asks the stream route
(``api/stream.stream_track``) for the track exactly as a share link's player
does — in-process, pre-authorised, ``_SHARE_PLAYER`` set (no VU / Voices
pass) and ``_CHANNEL_PLAYER`` (renders at ``PRIO_CHANNEL``, before
lookahead and exports, and none of the share visitors' render turns or SID
slots; a "busy" 429 is waited out, ``BUSY_WAIT_S``), with the default tune of a
multi-tune file — and decodes what it answers with ffmpeg: the original file
of a normal track, the reference render (same renderer, options and cache
entry as playback) of a retro tune.  A rendered tune gets what every non-web
client gets on a transcode: its ``render_gain`` (an overloaded finished
render; 1 while it still renders, as ``stream._rendered_transcode_variant``)
and the stereo width set for retro tunes.  ReplayGain is not applied (the
server sends no audio with it applied; clients apply it).  Resampling to
44.1 kHz uses soxr when ffmpeg has it.

**Track choice.**  The pool is the playlist's tracks — a smart playlist's
saved search evaluated as the owner (``POOL_MAX`` results), again every
``REEVAL_S``, or after ``MIN_REEVAL_S`` once the library changed
(``store._mutation_seq``) or the owner's library access changed.  Shuffle
without repeats until the pool is used up, then a new shuffle that doesn't
start with the track just played.  When nobody listens the channel stops; the
next listener hears the next track of the same shuffle (kept in memory for
the life of the process).

**Access.**  The feeder runs in a context of its own (``contextvars.Context()``
— nothing of the request that started it) with the owner's library access
bound (``access.bound(access.for_user(owner))``, read again for every track):
a track the owner can't see is never picked, and the stream route refuses it
too.  Every ``LIVE_CHECK_S`` the feeder checks that the channel still answers
(``channels.live``: service on, owner enabled with the role and the password
of the URL, the same token, codec and bitrate) and ends the stream if not.

**ICY.**  The producer passes whole MP3 / ADTS frames on, counting samples,
so a title change is placed at the byte where its track starts;
``title_at(pos)`` answers which title plays at a stream byte position (the
listeners' ICY metadata blocks, ``api/channels.py``).
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import random
import time
from collections import deque

from soniqboom.core import channels as _ch
from soniqboom.core import forksafe
from soniqboom.core.station_hub import StationHub, _HubRegistry

log = logging.getLogger(__name__)

RATE = 44100
CHANNELS = 2
FRAME_BYTES = 4 * CHANNELS              # one f32le stereo sample frame
BYTES_PER_S = RATE * FRAME_BYTES
CHUNK = 32768                           # PCM read size (~93 ms)
LEAD_S = 3.0                            # at most this far ahead of real time
LOW_S = 0.5                             # below this lead, silence fills a gap
SILENCE = bytes(int(RATE * 0.1) * FRAME_BYTES)   # 100 ms
LIVE_CHECK_S = 2.0
POOL_MAX = 5000
REEVAL_S = 600.0
MIN_REEVAL_S = 30.0
MAX_FAILS = 25                          # tracks in a row that wouldn't play: stop
ENC_DELAY = {"mp3": 1105, "aac": 1024}  # encoder priming, samples
STALL_S = 60.0                          # a playing track's next PCM, at most: else skipped
OPEN_STALL_S = 180.0                    # a track's start (a render queued at background
                                        # priority, a remote file still coming), at most
BUSY_WAIT_S = 180.0                     # a track answered "busy" (429, or 503 with a
                                        # Retry-After) is asked again for this long, then
                                        # skipped — never counted in MAX_FAILS
BUSY_RETRY_MAX_S = 15.0                 # the wait between asks: its Retry-After, at most this
ENC_STALL_S = 30.0                      # the encoder taking no PCM this long: the channel stops
BATCH_BYTES = 8192                      # the stream goes out in pieces of this much …
BATCH_S = 0.25                          # … or this long, whichever comes first

_registry = _HubRegistry()
_shuffles: "dict[str, _Shuffle]" = {}
_TASKS: "set[asyncio.Task]" = set()
# channel id → until when (monotonic) a start found nothing it could play:
# answered at once meanwhile, so a player that reconnects at once doesn't
# start an encoder per try
_empty_until: "dict[str, float]" = {}
EMPTY_HOLD_S = 30.0
_loop: "asyncio.AbstractEventLoop | None" = None


class ChannelBusy(Exception):
    """As many channels run as the server allows."""


class ChannelOwnerBusy(ChannelBusy):
    """As many of the owner's channels run as one account may
    (``channels.MAX_RUNNING_PER_USER``)."""


class ChannelGone(Exception):
    """The channel's URL changed or ended while its stream was starting."""


class ChannelEmpty(Exception):
    """Nothing in the channel's playlist plays."""


class _Stop(Exception):
    """The channel no longer answers (revoked, owner changed, service off)."""


def _ffmpeg() -> str:
    from soniqboom.config import settings
    return settings.ffmpeg_path or "ffmpeg"


# ── the run of one channel (one hub) ─────────────────────────────────────────

class _Run:
    def __init__(self, rec: dict) -> None:
        self.cid = rec["id"]
        self.token = rec["token"]
        self.codec = rec["codec"]
        self.bitrate = rec["bitrate"]
        self.name = rec["name"]
        self.out_bytes = 0                 # bytes the hub distributed
        self.out_samples = 0
        self.pending: deque = deque()      # (input sample, title) not yet placed
        self.titles: deque = deque(maxlen=64)   # (stream byte, title)
        self.now = ""
        self.started = time.time()

    def mark(self, sample: int, title: str) -> None:
        self.now = title
        self.pending.append((sample, title))

    def title_at(self, pos: int) -> str:
        t = ""
        for off, title in self.titles:
            if off <= pos:
                t = title
            else:
                break
        return t


def _check_live(run: _Run):
    """``(record, owner)`` while the channel still answers as ``run`` started;
    else ``_Stop``."""
    rec = _ch.get_channel_store().get(run.cid)
    if (rec is None or rec.get("token") != run.token or rec["codec"] != run.codec
            or rec["bitrate"] != run.bitrate):
        raise _Stop("changed")
    owner = _ch.owner_of(rec)
    if not _ch.live(rec, owner):
        raise _Stop("no longer live")
    return rec, owner


# ── frames ───────────────────────────────────────────────────────────────────

_MP3_BR = {1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
           2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
_MP3_SR = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_frame(b, i: int) -> "tuple[int, int] | None":
    """``(length, samples)`` of the MPEG Layer III frame header at ``b[i]``."""
    if b[i] != 0xFF or (b[i + 1] & 0xE0) != 0xE0:
        return None
    ver = (b[i + 1] >> 3) & 3              # 3: MPEG-1, 2: MPEG-2, 0: MPEG-2.5
    layer = (b[i + 1] >> 1) & 3            # 1: Layer III
    bri = b[i + 2] >> 4
    sri = (b[i + 2] >> 2) & 3
    if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
        return None
    br = _MP3_BR[1 if ver == 3 else 2][bri] * 1000
    sr = _MP3_SR[ver][sri]
    pad = (b[i + 2] >> 1) & 1
    if ver == 3:
        return 144 * br // sr + pad, 1152
    return 72 * br // sr + pad, 576


def _adts_frame(b, i: int) -> "tuple[int, int] | None":
    if b[i] != 0xFF or (b[i + 1] & 0xF6) != 0xF0:
        return None
    n = ((b[i + 3] & 3) << 11) | (b[i + 4] << 3) | (b[i + 5] >> 5)
    if n < 7:
        return None
    return n, 1024 * ((b[i + 6] & 3) + 1)


class _Framer:
    """Splits the encoder's output into whole frames (with their sample
    counts).  Bytes that aren't a frame pass on as they are (0 samples)."""

    def __init__(self, codec: str) -> None:
        self.parse = _mp3_frame if codec == "mp3" else _adts_frame
        self.buf = bytearray()

    def feed(self, data: bytes) -> "list[tuple[bytes, int]]":
        self.buf += data
        out: list = []
        b, i, n = self.buf, 0, len(self.buf)
        while n - i >= 7:
            hit = self.parse(b, i)
            if hit is None:
                j = b.find(b"\xff", i + 1)
                j = n if j < 0 else j
                out.append((bytes(b[i:j]), 0))
                i = j
                continue
            ln, smp = hit
            if n - i < ln:
                break
            out.append((bytes(b[i:i + ln]), smp))
            i += ln
        del self.buf[:i]
        return out


# ── the producer (the hub's upstream) ───────────────────────────────────────

def _encoder_args(codec: str, bitrate: int) -> list[str]:
    # (-probesize: the PCM is described in full; older ffmpegs — 7.1, Debian 13 —
    # still read 4.6 s of it before the first frame went out)
    head = ["-hide_banner", "-loglevel", "error", "-probesize", "32",
            "-f", "f32le", "-ar", str(RATE), "-ac", str(CHANNELS), "-i", "pipe:0"]
    if codec == "aac":
        enc = ["-c:a", "aac", "-b:a", f"{bitrate}k", "-f", "adts"]
    else:
        enc = ["-c:a", "libmp3lame", "-b:a", f"{bitrate}k",
               "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3"]
    return head + enc + ["-ar", str(RATE), "-ac", str(CHANNELS), "-flush_packets", "1", "pipe:1"]


async def _reap(*procs) -> None:
    """Kill each process's group and wait for it (bounded)."""
    waits = []
    for p in procs:
        if p is None:
            continue
        if p.returncode is None:
            try:
                p.kill()
            except (ProcessLookupError, OSError):
                pass
        waits.append(asyncio.get_running_loop().create_task(
            p.wait(), name=f"channel-reap:{getattr(p, 'pid', '?')}"))
    if waits:
        await asyncio.wait(waits, timeout=3.0)


async def _produce(run: _Run, set_info):
    """The hub's producer: one encoder, fed by the feeder task; whole frames
    out."""
    loop = asyncio.get_running_loop()
    enc = await forksafe.spawn(_ffmpeg(), *_encoder_args(run.codec, run.bitrate),
                               stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                               stderr=asyncio.subprocess.DEVNULL)
    # (a context of its own: nothing of the request that started the hub —
    # the owner's access is bound inside, per track)
    feeder = loop.create_task(_feed(run, enc), name=f"channel-feed:{run.cid}",
                              context=contextvars.Context())
    _TASKS.add(feeder)
    feeder.add_done_callback(_TASKS.discard)

    def _feeder_ended(_t) -> None:
        # (the feeder stopped — a live check, a stalled encoder, nothing to
        # play: the encoder goes too, so the read below ends and the hub
        # with it, whatever state the encoder was in)
        if enc.returncode is None:
            try:
                enc.kill()
            except (ProcessLookupError, OSError):
                pass
    feeder.add_done_callback(_feeder_ended)
    framer = _Framer(run.codec)
    delay = ENC_DELAY.get(run.codec, 0)
    # (whole frames, gathered to BATCH_BYTES or BATCH_S: one frame a piece
    # would be ~38 pieces a second per listener, and fill a slow listener's
    # queue — station_hub._QUEUE_MAX pieces — within seconds)
    out, since = bytearray(), 0.0
    try:
        while True:
            data = await enc.stdout.read(16384)
            if not data:
                if feeder.done() and not feeder.cancelled() and feeder.exception() is not None:
                    raise feeder.exception()
                raise RuntimeError("the channel's encoder ended")
            for fr, smp in framer.feed(data):
                if not out:
                    since = time.monotonic()
                while run.pending and run.pending[0][0] + delay <= run.out_samples:
                    run.titles.append((run.out_bytes + len(out), run.pending.popleft()[1]))
                out += fr
                run.out_samples += smp
            if out and (len(out) >= BATCH_BYTES or time.monotonic() - since >= BATCH_S):
                piece = bytes(out)
                out.clear()
                run.out_bytes += len(piece)
                yield piece
    finally:
        feeder.cancel()
        try:
            enc.stdin.close()
        except Exception:                                   # noqa: BLE001
            pass
        await _reap(enc)
        if not feeder.done():
            await asyncio.wait({feeder}, timeout=3.0)


class _Pacer:
    """Writes PCM to the encoder at real time (``LEAD_S`` ahead at most),
    filling gaps with silence, and checks the channel is still live."""

    def __init__(self, run: _Run, stdin) -> None:
        self.run = run
        self.stdin = stdin
        self.t0: "float | None" = None
        self.fed = 0                       # bytes
        self.checked = time.monotonic()

    @property
    def frames(self) -> int:
        return self.fed // FRAME_BYTES

    def ahead(self) -> float:
        if self.t0 is None:
            return 0.0
        return self.fed / BYTES_PER_S - (time.monotonic() - self.t0)

    async def write(self, data: bytes) -> None:
        if self.t0 is None:
            self.t0 = time.monotonic()
        a = self.ahead()
        if a > LEAD_S:
            await asyncio.sleep(a - LEAD_S)
        self.stdin.write(data)
        try:
            await asyncio.wait_for(self.stdin.drain(), ENC_STALL_S)
        except asyncio.TimeoutError:
            raise _Stop("the encoder takes no audio") from None
        self.fed += len(data)
        now = time.monotonic()
        if now - self.checked >= LIVE_CHECK_S:
            self.checked = now
            _check_live(self.run)

    async def silence(self, seconds: float) -> None:
        for _ in range(max(1, int(seconds / 0.1))):
            await self.write(SILENCE)

    async def wait(self, aw, *, limit: "float | None" = None, orphan=None):
        """``await aw``, writing silence meanwhile whenever the stream would
        otherwise run dry.  ``limit``: seconds before it gives up
        (``TimeoutError``).  ``orphan(result)``: called with what ``aw``
        returned when this wait ends without handing it over (stopped in the
        same moment)."""
        task = asyncio.get_running_loop().create_task(
            aw, name=f"channel-wait:{self.run.cid}")
        until = time.monotonic() + limit if limit else None
        handed = False
        try:
            while True:
                left = max(0.02, self.ahead() - LOW_S)
                if until is not None:
                    left = min(left, max(0.0, until - time.monotonic()))
                done, _ = await asyncio.wait({task}, timeout=left)
                if done:
                    handed = True
                    return task.result()
                if until is not None and time.monotonic() >= until:
                    raise asyncio.TimeoutError()
                if self.ahead() < LOW_S:
                    await self.write(SILENCE)
        finally:
            if not task.done():
                task.cancel()
            elif not handed and orphan is not None and not task.cancelled() \
                    and task.exception() is None:
                try:
                    await orphan(task.result())
                except Exception:                           # noqa: BLE001
                    log.debug("Channel: an orphaned answer's clean-up failed", exc_info=True)


class _Shuffle:
    """The channel's track order (kept between runs): each entry of the pool
    once (``played`` — this round's), then a new round, never starting with
    the entry that just played."""

    def __init__(self) -> None:
        self.pool: list = []
        self.order: list = []
        self.pos = 0
        self.played: set = set()
        self.last = None
        self.at = 0.0
        self.seq = None
        self.key = None

    def _due(self, rec: dict) -> bool:
        from soniqboom.core import access
        from soniqboom.core.store import get_store
        key = (rec.get("playlist"), access.token())
        if key != self.key or not self.at:
            return True
        age = time.monotonic() - self.at
        seq = getattr(get_store(), "_mutation_seq", None)
        return age >= REEVAL_S or (seq != self.seq and age >= MIN_REEVAL_S)

    async def _evaluate(self, rec: dict, owner) -> None:
        from soniqboom.core import access
        from soniqboom.core.store import get_store
        seq = getattr(get_store(), "_mutation_seq", None)
        key = (rec.get("playlist"), access.token())
        pool = await pool_of(rec, owner)
        # (stamped only once the pool is in: an evaluation cut short is due again)
        self.seq, self.key, self.at = seq, key, time.monotonic()
        have = set(pool)
        rest = [e for e in self.order[self.pos:] if e in have and e not in self.played]
        in_rest = set(rest)
        fresh = [e for e in pool if e not in self.played and e not in in_rest]
        for e in fresh:
            rest.insert(random.randint(0, len(rest)), e)
        if len(rest) > 1 and rest[0] == self.last:
            j = random.randint(1, len(rest) - 1)
            rest[0], rest[j] = rest[j], rest[0]
        self.pool, self.order, self.pos = pool, rest, 0

    def _reshuffle(self) -> None:
        order = list(self.pool)
        random.shuffle(order)
        if len(order) > 1 and order[0] == self.last:
            j = random.randint(1, len(order) - 1)
            order[0], order[j] = order[j], order[0]
        self.order, self.pos, self.played = order, 0, set()

    async def next(self, rec: dict, owner) -> "tuple | None":
        if self._due(rec):
            await self._evaluate(rec, owner)
        if not self.pool:
            return None
        for _ in range(len(self.pool) + 1):
            if self.pos >= len(self.order):
                self._reshuffle()
            e = self.order[self.pos]
            self.pos += 1
            self.played.add(e)
            if playable(e[0]):
                self.last = e
                return e
        return None


async def pool_of(rec: dict, owner) -> list:
    """The channel's playlist as ``[(track id, tune | None)]`` — read as the
    owner (call it with the owner's access bound): a smart playlist's saved
    search evaluated now, a plain playlist's entries."""
    from soniqboom.core.store import get_store
    store = get_store()
    pl = store.get_playlist(rec.get("playlist") or "")
    if pl is None or owner is None or not store.playlist_readable(pl, owner.id):
        return []
    out, seen = [], set()
    if pl.get("query"):
        from soniqboom.api.search import run_search
        for t in await run_search(pl["query"], limit=POOL_MAX, uid=owner.id):
            tid = getattr(t, "id", None) or (t.get("id") if isinstance(t, dict) else None)
            if tid and (tid, None) not in seen:
                seen.add((tid, None))
                out.append((tid, None))
    else:
        from soniqboom.api.playlist import _entry_id, _entry_sub
        for e in pl.get("track_ids") or ():
            k = (_entry_id(e), _entry_sub(e))
            if isinstance(k[0], str) and k not in seen:
                seen.add(k)
                out.append(k)
    return out


def playable(tid: str) -> bool:
    """Can the channel play ``tid`` now — the library holds it, the bound
    account sees it, its folder isn't being removed, its source is
    reachable?  (Stored state only.)"""
    from soniqboom.core import access, removals
    from soniqboom.core.store import get_store
    row = get_store().get_track(tid)
    if not row or not access.allows_track(row):
        return False
    gone = removals.hidden_ids()[0]
    if gone and tid in gone:
        return False
    try:
        from soniqboom.api.tracks import _source_unreachable
        if _source_unreachable(row.get("path") or ""):
            return False
    except Exception:                                       # noqa: BLE001
        pass
    return True


def _title_of(tid: str) -> str:
    from soniqboom.core.store import get_store
    row = get_store().get_track(tid) or {}
    title = str(row.get("title") or "").strip()
    artist = str(row.get("artist") or "").strip()
    if not title:
        p = str(row.get("path") or "")
        title = p.rsplit("::", 1)[-1].rsplit("/", 1)[-1]
    return f"{artist} - {title}" if artist else title


def _inner_request(run: _Run, tid: str, sub):
    from starlette.requests import Request
    q = b"" if sub is None else f"subsong={int(sub)}".encode()
    return Request({
        "type": "http", "method": "GET", "http_version": "1.1", "scheme": "http",
        "path": f"/api/stream/{tid}", "raw_path": f"/api/stream/{tid}".encode(),
        "root_path": "", "query_string": q,
        "headers": [(b"user-agent", b"SoniqBoom-Channel"), (b"host", b"channel")],
        "client": (f"channel-{run.cid}", 0), "server": ("channel", 0),
        "asgi": {"version": "3.0", "spec_version": "2.4"},
    })


async def _never():
    await asyncio.Event().wait()
    return {"type": "http.disconnect"}


def _backgrounds(resp) -> list:
    """The clean-ups of ``resp`` and of the responses it wraps — taken off
    them (run by the caller however the body ends)."""
    out, obj, seen = [], resp, 0
    while obj is not None and seen < 4:
        bg = getattr(obj, "background", None)
        if bg is not None:
            try:
                obj.background = None
                out.append(bg)
            except Exception:                               # noqa: BLE001
                pass
        obj = getattr(obj, "inner", None)
        seen += 1
    return out


async def _close_answer(resp) -> None:
    """An answer that won't be played (the channel stopped as it came):
    its clean-ups run all the same (a pinned archive member, a temp file)."""
    for bg in _backgrounds(resp):
        await bg()


async def _open(run: _Run, tid: str, sub):
    from soniqboom.api import stream as _st
    return await _st.stream_track(
        track_id=tid, request=_inner_request(run, tid, sub), seek=0.0, subsong=sub,
        file_path=None, target_format=None, max_bitrate_kbps=0, target_sample_rate=0,
        force_transcode=False, sb_session=None, u=f"channel:{run.cid}", p=None, s=None,
        t=None)


def _decoder_args(src: str, gain: float, width: int) -> list[str]:
    from soniqboom.api import stream as _st
    from soniqboom.core import render_options
    af = []
    if gain < 1.0:
        af.append(f"volume={gain:.6f}")
    w = render_options.ffmpeg_width_filter(width)
    if w:
        af.append(w)
    if _st._SOXR_OK:
        af.append(f"aresample={RATE}:resampler=soxr:precision=28")
    else:
        af.append(f"aresample={RATE}:filter_size=64:phase_shift=10")
    af.append("aformat=sample_fmts=flt:channel_layouts=stereo")
    return ["-hide_banner", "-loglevel", "error", "-i", src, "-vn", "-map", "0:a:0",
            "-af", ",".join(af), "-f", "f32le", "-ar", str(RATE), "-ac", str(CHANNELS),
            "pipe:1"]


def _retry_after(exc) -> float:
    """An answer's ``Retry-After`` in seconds (1 … ``BUSY_RETRY_MAX_S``)."""
    try:
        v = float((getattr(exc, "headers", None) or {}).get("Retry-After") or 5)
    except (TypeError, ValueError):
        v = 5.0
    return min(BUSY_RETRY_MAX_S, max(1.0, v))


async def _play(run: _Run, pacer: _Pacer, tid: str, sub) -> "bool | None":
    """Feed one track; True when some of it played, False when it failed,
    None when the server stayed busy for it (``BUSY_WAIT_S``) — not the
    track's failure."""
    from starlette.exceptions import HTTPException
    from starlette.responses import FileResponse
    from soniqboom.api import stream as _st
    from soniqboom.core.store import get_store
    busy_until = time.monotonic() + BUSY_WAIT_S
    while True:
        try:
            resp = await pacer.wait(_open(run, tid, sub), limit=OPEN_STALL_S,
                                    orphan=_close_answer)
            break
        except HTTPException as exc:
            if exc.status_code == 429 or (
                    exc.status_code == 503 and "Retry-After" in (exc.headers or {})):
                # Busy (a render pool full): the track is fine — silence
                # while it waits, then ask again.
                if time.monotonic() >= busy_until:
                    log.info("Channel %s: track %s — the server stayed busy; skipped",
                             run.cid, tid)
                    return None
                await pacer.silence(_retry_after(exc))
                continue
            log.info("Channel %s: track %s skipped (HTTP %s)", run.cid, tid, exc.status_code)
            return False
    bgs = _backgrounds(resp)
    dec = pump = None
    try:
        if getattr(resp, "status_code", 200) not in (200, 206):
            return False
        hdrs = getattr(resp, "headers", {}) or {}
        rendered = "x-rendered" in hdrs
        path = str(resp.path) if isinstance(resp, FileResponse) else None
        if not rendered:
            from soniqboom.core.cast_render import is_rendered_format
            row = get_store().get_track(tid) or {}
            p = str(row.get("path") or "").rsplit("::", 1)[-1]
            rendered = "." in p and is_rendered_format("." + p.rsplit(".", 1)[-1])
        # (a finished render's gain, as every transcode of it gets —
        # ``stream._rendered_transcode_variant``; 1 while it still renders)
        gain = 1.0
        if rendered and path:
            gain = await asyncio.to_thread(_st.render_gain, path)
        elif rendered:
            from soniqboom.api.cast_stream import _cached_render_gain
            row = get_store().get_track(tid) or {}
            p = str(row.get("path") or "").rsplit("::", 1)[-1]
            ext = "." + p.rsplit(".", 1)[-1].lower() if "." in p else ""
            gain = await _cached_render_gain(tid, ext, int(sub or 0))
        from soniqboom.core import render_options
        width = render_options.stereo_width() if rendered else 100
        if _st._SOXR_OK is None:
            await asyncio.to_thread(_st._ffmpeg_has_soxr)
        if path:
            dec = await forksafe.spawn(_ffmpeg(), *_decoder_args(path, gain, width),
                                       stdin=asyncio.subprocess.DEVNULL,
                                       stdout=asyncio.subprocess.PIPE,
                                       stderr=asyncio.subprocess.DEVNULL)
        else:
            dec = await forksafe.spawn(_ffmpeg(), *_decoder_args("pipe:0", gain, width),
                                       stdin=asyncio.subprocess.PIPE,
                                       stdout=asyncio.subprocess.PIPE,
                                       stderr=asyncio.subprocess.DEVNULL)
            pump = asyncio.get_running_loop().create_task(
                _pump(resp, dec.stdin), name=f"channel-pump:{run.cid}")
        title, first, rest = _title_of(tid), True, b""
        while True:
            data = await pacer.wait(dec.stdout.read(CHUNK), limit=STALL_S)
            if not data:
                break
            data = rest + data
            cut = len(data) - len(data) % FRAME_BYTES
            data, rest = data[:cut], data[cut:]
            if not data:
                continue
            if first:
                run.mark(pacer.frames, title)
                first = False
            await pacer.write(data)
        return not first
    finally:
        if pump is not None and not pump.done():
            pump.cancel()
        await _reap(dec)
        if pump is not None:
            await asyncio.wait({pump}, timeout=2.0)
            # (its error read whenever it ends — never "never retrieved")
            pump.add_done_callback(lambda t: t.cancelled() or (
                t.exception() is not None and log.debug(
                    "Channel %s: feeding a track's answer failed: %r", run.cid, t.exception())))
        for bg in bgs:
            try:
                await bg()
            except Exception:                               # noqa: BLE001
                log.debug("Channel: a response clean-up failed", exc_info=True)


async def _pump(resp, stdin) -> None:
    """The body of a streamed answer into the decoder's stdin."""
    async def send(msg):
        if msg.get("type") == "http.response.body":
            body = msg.get("body") or b""
            if body:
                stdin.write(body)
                await stdin.drain()
    scope = {"type": "http", "method": "GET", "headers": [], "path": "/",
             "asgi": {"version": "3.0", "spec_version": "2.4"}, "extensions": {}}
    from starlette.requests import ClientDisconnect
    try:
        await resp(scope, _never, send)
    except (BrokenPipeError, ConnectionResetError, ClientDisconnect):
        pass                               # (the decoder ended first)
    finally:
        try:
            stdin.close()
        except Exception:                                   # noqa: BLE001
            pass


async def _feed(run: _Run, enc) -> None:
    """Pick tracks and feed the encoder until the channel stops."""
    from soniqboom.api import stream as _st
    from soniqboom.core import access
    # (a share link's player — pre-authorised by the channel, no VU / Voices
    # work — that is a channel's: ``_CHANNEL_PLAYER``; set in this task's
    # own context, inherited by what it starts)
    _st._set_cast_internal_bypass(True)
    _st._SHARE_PLAYER.set(True)
    _st._CHANNEL_PLAYER.set(True)
    # (nothing of the library outside the owner's binding below — a fresh
    # context's default would be everything)
    access._current.set(access.nothing())
    pacer = _Pacer(run, enc.stdin)
    shuffle = _shuffles.setdefault(run.cid, _Shuffle())
    fails = 0
    try:
        while True:
            rec, owner = _check_live(run)
            with access.bound(access.for_user(owner)):
                entry = await pacer.wait(shuffle.next(rec, owner))
            if entry is None:
                raise ChannelEmpty("nothing to play")
            rec, owner = _check_live(run)
            try:
                with access.bound(access.for_user(owner)):
                    ok = await _play(run, pacer, *entry)
            except (_Stop, BrokenPipeError, ConnectionResetError):
                raise
            except asyncio.TimeoutError:
                log.info("Channel %s: track %s stalled — skipped", run.cid, entry[0])
                ok = False
            except Exception:                               # noqa: BLE001 — one track
                log.warning("Channel %s: track %s failed", run.cid, entry[0], exc_info=True)
                ok = False
            if ok:
                fails = 0
                continue
            if ok is None:
                continue                   # (busy, not broken: no count)
            fails += 1
            if fails >= MAX_FAILS:
                raise ChannelEmpty("no track of the channel plays")
            await pacer.silence(1.0)
    except _Stop as why:
        log.info("Channel %s stopped: %s", run.cid, why)
        raise
    except (BrokenPipeError, ConnectionResetError):
        pass                               # (the encoder went: the producer ends)
    finally:
        try:
            enc.stdin.close()
        except Exception:                                   # noqa: BLE001
            pass


# ── the registry ────────────────────────────────────────────────────────────

def _running_ids(cid: str) -> list:
    """The channels running or starting now, besides ``cid``."""
    ids = [k for k, h in list(_registry._hubs.items())
           if k != cid and h.alive and not h._closed]
    return ids + [k for k in list(_registry._creating) if k != cid]


def _running_besides(cid: str, owner: "str | None" = None) -> int:
    """How many channels run or start besides ``cid`` — of the account
    ``owner`` only, when given."""
    ids = _running_ids(cid)
    if owner is None:
        return len(ids)
    store = _ch.get_channel_store()
    return sum(1 for k in ids if ((store.get(k) or {}).get("owner")) == owner)


async def hub_for(rec: dict, *, _again: bool = False) -> StationHub:
    """The running hub of channel ``rec`` (started for the first listener).
    ``ChannelBusy`` when too many channels run (``ChannelOwnerBusy``: too many
    of its owner's); the producer's failure to
    start (nothing playable, encoder missing) raises."""
    global _loop
    _loop = asyncio.get_running_loop()
    cid = rec["id"]
    hub = _registry._hubs.get(cid)
    run = getattr(hub, "channel_run", None) if hub is not None else None
    if run is not None and (run.token != rec.get("token") or run.codec != rec["codec"]
                            or run.bitrate != rec["bitrate"]):
        await stop(cid)

    if _empty_until.get(cid, 0.0) > time.monotonic():
        raise ChannelEmpty()

    async def build() -> StationHub:
        if _running_besides(cid) >= _ch.MAX_RUNNING:
            raise ChannelBusy()
        # (admins too: a channel's cost is the same whoever owns it)
        if _running_besides(cid, rec["owner"]) >= _ch.MAX_RUNNING_PER_USER:
            raise ChannelOwnerBusy()
        # The pool first, as the owner (bound here explicitly: this runs in
        # the first listener's request, which is signed in as nobody) — an
        # empty one is a clean 503, not a stream that ends at once.
        from soniqboom.core import access
        owner = _ch.owner_of(rec)
        with access.bound(access.for_user(owner) if owner is not None else access.nothing()):
            sh = _shuffles.setdefault(cid, _Shuffle())
            if sh._due(rec):
                await sh._evaluate(rec, owner)
            # (something in it must be playable now: a pool of hidden,
            # offline or removed tracks would answer 200, then end)
            if owner is None or not any(playable(e[0]) for e in sh.pool):
                _empty_until[cid] = time.monotonic() + EMPTY_HOLD_S
                raise ChannelEmpty()
        _empty_until.pop(cid, None)
        run = _Run(rec)
        mime = _ch.CODECS[rec["codec"]][2]
        h = StationHub(cid, lambda set_info: _produce(run, set_info), media_type=mime,
                       burst=True, on_teardown=_registry._deregister)
        h.channel_run = run
        await h.start()
        if h._reader_task is not None:
            _TASKS.add(h._reader_task)
            h._reader_task.add_done_callback(_TASKS.discard)
        return h
    try:
        hub = await _registry.get_or_create(cid, build)
    except _Stop:
        # (the start this request joined ended itself: its URL / format
        # changed or it stopped answering — this request's own URL decides)
        cur = _ch.get_channel_store().get(cid)
        if (_again or cur is None or not _ch.live(cur) or cur.get("token") != rec.get("token")
                or cur["codec"] != rec["codec"] or cur["bitrate"] != rec["bitrate"]):
            raise ChannelGone() from None
        return await hub_for(cur, _again=True)
    # A revoke / new URL / delete / format change while it started (that
    # stop found no hub yet): this hub is stale.  This request's own URL
    # ended → ChannelGone (404); else (it came with the new URL and joined
    # the old start) the stale hub is closed and this one starts afresh.
    run = getattr(hub, "channel_run", None)
    cur = _ch.get_channel_store().get(cid)
    if (run is None or cur is None or cur.get("token") != run.token
            or cur["codec"] != run.codec or cur["bitrate"] != run.bitrate
            or not _ch.live(cur)):
        await hub._hard_close()             # (this hub: not whatever the key names now)
        hub.release_unused()
        mine = (cur is not None and _ch.live(cur) and cur.get("token") == rec.get("token")
                and cur["codec"] == rec["codec"] and cur["bitrate"] == rec["bitrate"])
        if cur is None:
            forget(cid)
        if not mine or _again:
            raise ChannelGone()
        return await hub_for(cur, _again=True)
    return hub


async def stop(cid: str) -> None:
    hub = _registry._hubs.get(cid)
    if hub is not None:
        await hub._hard_close()


HALT_WAIT_S = 30.0       # an admin's Stop waits at most this long for a start under way


async def halt(cid: str) -> bool:
    """An administrator's Stop (``POST /api/channels/{id}/stop``): the
    channel's stream ends now — every listener is cut and its encoder,
    decoder and renderer processes end — but the channel, its URL and its
    shuffle stay, so the next listener starts it again.

    A start under way when the Stop comes (a listener tuning in that same
    moment) is waited for (at most ``HALT_WAIT_S``) and ended too: a
    listener whose request overlaps the Stop is cut or refused; one that
    comes after it starts the channel afresh.  True when a running stream
    was ended; False when none ran (or a start under way didn't finish in
    ``HALT_WAIT_S``: it goes on)."""
    fut = _registry._creating.get(cid)
    if fut is not None:
        try:
            await asyncio.wait_for(asyncio.shield(fut), HALT_WAIT_S)
        except asyncio.TimeoutError:
            log.warning("Channel %s: a start under way outlasted the Stop's wait", cid)
        except BaseException as e:                          # noqa: BLE001
            if isinstance(e, asyncio.CancelledError) and not fut.done():
                raise                                       # (this request was cancelled)
            # (the start failed: nothing runs)
    hub = _registry._hubs.get(cid)
    if hub is None:
        return False
    ended = hub.alive and not hub._closed
    await hub._hard_close()
    return ended


async def _stop_many(ids) -> None:
    for cid in ids:
        await stop(cid)


def stop_soon(ids) -> None:
    """Stop these channels' streams (from any thread)."""
    loop = _loop
    ids = list(ids)
    if loop is None or loop.is_closed() or not ids:
        return
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(
            _stop_many(ids), name="channel-stop"))
    except RuntimeError:
        pass


def clear_hold(cid: str) -> None:
    """The owner changed the channel (new URL, format): a held "nothing
    plays" answer (``_empty_until``) is looked at again on the next start."""
    _empty_until.pop(cid, None)


def forget(cid: str) -> None:
    """A deleted channel: its shuffle goes too."""
    _shuffles.pop(cid, None)
    _empty_until.pop(cid, None)


async def shutdown() -> None:
    await _stop_many(list(_registry._hubs))


def status(cid: str) -> dict:
    hub = _registry._hubs.get(cid)
    run = getattr(hub, "channel_run", None) if hub is not None else None
    if hub is None or not hub.alive or run is None:
        return {"running": False, "listeners": 0, "now_playing": None, "since": None}
    return {"running": True, "listeners": hub.subscriber_count, "now_playing": run.now or None,
            "since": round(run.started)}


def playback_tasks() -> "set[asyncio.Task]":
    """The channel tasks to stop with the server (``core/playback_stop``)."""
    return {t for t in _TASKS if not t.done()}
