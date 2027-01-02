# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""FLAC files with parts of their audio missing — found when they are decoded.

Every FLAC frame carries a checksum, so a frame ffmpeg can't decode is damage
in the file, never a decoder quirk.  A file an unfinished download left with
holes (zero-filled stretches) is the common case: its size is right, its tags
read fine, and it plays until the first hole.

**Decoding with the gaps kept** (``GAP_FILTER``): ffmpeg drops a frame it
can't decode, which squeezes the rest of the audio together — a 3-minute song
with a minute missing decodes to 2 minutes, and a waveform or transcode made
from that is a minute short and out of step with the file.  ``aresample``
with ``async`` fills each missing stretch with silence from the timestamps of
the frames around it, and ``apad`` fills a missing end, so the decode keeps
the file's length and every sound stays where it is in the file.

**Measuring** (``Probe``): ``ashowinfo`` in front of that filter logs every
decoded frame's timestamp and sample count; the gaps between them are what is
missing.  ffmpeg's own error lines count too: a damaged frame inside an
otherwise contiguous run (its neighbours' timestamps leave no gap) is still a
decode error.

**The mark**: ``defect`` "damaged" (badge "damaged", health.js), with how
much is missing and where it starts in ``defect_detail``, when it was found in
``defect_at``, what found it in ``defect_renderer`` ("found when it was
played" / "library check") and the file it was found on in
``defect_evidence`` (size and modification time — never sent to clients).  A
damaged track still plays (the gaps are silence) and is not passed by when a
list plays through.  A scan-time defect or a renderer's "can't play" mark is
never replaced.  A changed file (another size or modification time) loses the
mark on rescan (``carry``); a decode of the same track that finds nothing
missing takes it off (``clear``).

**Library check** (``start_check``): reads every FLAC in the library once —
local files from disk, network-share files streamed on the ``scan`` lane
straight into ffmpeg (never into the remote cache, which a whole library
would flush), a share's cached copy when it has one — and marks or clears
each.  One run at a time; ``get_status`` reports it, ``request_cancel`` stops
it after the files being read.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DEFECT = "damaged"
FIELDS = ("defect", "defect_detail", "defect_renderer", "defect_at", "defect_evidence")
FOUND_PLAYING = "found when it was played"
FOUND_CHECK = "library check"

# Silence for every missing stretch over 20 ms (timestamps from the frames
# around it), starting at 0 when the first frames are gone.
GAP_FILTER = "aresample=async=1:min_hard_comp=0.02:first_pts=0"
# Below this much missing audio and with no decode error a decode is clean
# (timestamps rounding at a frame edge).
_MIN_MISSING_S = 0.02

_FRAME_RE = re.compile(rb"Parsed_ashowinfo_\d+ @ [^\]]*\] n:\d+ pts:(-?\d+) .*?"
                       rb"rate:(\d+) nb_samples:(\d+)")
_ERROR_RE = re.compile(rb"\b(error|invalid|fail(ed)?|corrupt|crc|lost sync)\b", re.IGNORECASE)


def is_flac(path: str) -> bool:
    return str(path or "").lower().endswith(".flac")


def filters(duration: "float | None") -> str:
    """The ``-af`` chain of a gap-keeping decode: missing stretches inside
    the file as silence, and — with the file's own length — a missing end."""
    chain = GAP_FILTER
    if duration and duration > 0:
        chain += f",apad=whole_dur={float(duration):.6f}"
    return chain


@dataclass
class Damage:
    missing_s: float          # seconds of audio that could not be decoded
    first_s: float            # where the first of them is in the file
    errors: int               # ffmpeg's decode-error lines
    duration: float           # the file's length the measure used

    def detail(self) -> str:
        """"2:56 song: 1:10 is missing, the first gap at 0:07"-style text for
        the badge (it reads on after "Damaged: ")."""
        if self.missing_s >= 1.0:
            what = f"{_mmss(self.missing_s)} of the audio is missing"
            if self.duration > 0:
                pct = min(100, max(1, round(self.missing_s / self.duration * 100)))
                what += f" ({pct} %)"
        elif self.missing_s >= _MIN_MISSING_S:
            what = "a moment of the audio is missing"
        else:
            what = "part of the audio can't be decoded"
        return f"{what}, from {_mmss(self.first_s)} — the gaps play as silence"

    def to_dict(self) -> dict:
        return {"missing_s": round(self.missing_s, 2), "first_s": round(self.first_s, 2),
                "errors": self.errors, "detail": self.detail()}


def _mmss(s: float) -> str:
    s = max(0, int(round(s)))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class Probe:
    """Reads a gap-keeping decode's stderr (``-loglevel info``, ``ashowinfo``
    first in the chain) as it arrives: ``feed`` bytes, then ``result``."""

    def __init__(self) -> None:
        self._carry = b""
        self.frames = 0
        self.errors = 0
        self.rate = 0
        self._end = 0                 # end of the frames read so far, in samples
        self._first_gap: "int | None" = None
        self._missing = 0
        self._first_error_at: "int | None" = None

    def feed(self, data: bytes) -> None:
        buf = self._carry + data
        lines = buf.split(b"\n")
        self._carry = lines.pop()[-4096:]
        for line in lines:
            self._line(line)

    def _line(self, line: bytes) -> None:
        m = _FRAME_RE.search(line)
        if m:
            pts, rate, n = int(m[1]), int(m[2]), int(m[3])
            if not self.rate:
                self.rate = rate
            if rate != self.rate:
                return                # (a FLAC keeps one rate; never mix units)
            if pts > self._end:
                self._missing += pts - self._end
                if self._first_gap is None:
                    self._first_gap = self._end
            self._end = max(self._end, pts + n)
            self.frames += 1
        elif (line.startswith(b"[") and b"ashowinfo" not in line
              and _ERROR_RE.search(line)):
            # (only ffmpeg's own component messages — "[flac @ 0x…] invalid
            # sync code": the file's tags print too, and a song may be called
            # "Fatal Error")
            self.errors += 1
            if self._first_error_at is None:
                self._first_error_at = self._end

    def result(self, duration: "float | None") -> "Damage | None":
        """The damage found (None: the decode was clean).  ``duration``: the
        file's own length (STREAMINFO), for a missing end."""
        if self._carry:
            self._line(self._carry)
            self._carry = b""
        if not self.frames or not self.rate:
            return None               # nothing decoded: not a measure of damage
        missing = self._missing
        first = self._first_gap
        if duration and duration > 0:
            tail = int(round(duration * self.rate)) - self._end
            if tail > int(_MIN_MISSING_S * self.rate):
                missing += tail
                if first is None:
                    first = self._end
        missing_s = missing / self.rate
        # Only missing audio is damage.  The FLAC decoder drops a frame it
        # can't read, so real damage always leaves a gap in the timestamps;
        # an error line alone is a tag after the last frame (ID3v1 / APE), an
        # unreadable embedded cover or trailing junk — the music is whole.
        if missing_s < _MIN_MISSING_S:
            return None
        if first is None:
            first = self._first_error_at or 0
        return Damage(missing_s=missing_s,
                      first_s=first / self.rate, errors=self.errors,
                      duration=float(duration or self._end / self.rate))


# ── The mark ─────────────────────────────────────────────────────────────────

def _store():
    from soniqboom.core.store import get_store
    return get_store()


def _broadcast(track_id: str) -> None:
    from soniqboom.core import unplayable
    unplayable._broadcast(track_id)


def is_marked(t: "dict | None") -> bool:
    return bool(t) and t.get("defect") == DEFECT


def record(track_id: str, damage: "Damage | None", found_by: str, *,
           size: "int | None" = None, store=None) -> bool:
    """Mark ``track_id`` damaged (``damage``) or take its damage mark off
    (None: a clean decode).  ``size``: the bytes of the copy decoded — a copy
    that isn't the size the library knows is not the file it lists, and
    proves nothing either way.  Returns whether the track changed."""
    store = store or _store()
    t = store.get_track(track_id)
    if not t:
        return False
    known = t.get("file_size")
    if size is not None and isinstance(known, int) and known > 0 and size != known:
        log.info("Not judging %s for damage: the copy decoded is %d bytes, the library "
                 "knows %d", track_id, size, known)
        return False
    if damage is None:
        if not is_marked(t):
            return False
        store.update_track_fields(track_id, {f: None for f in FIELDS})
        _broadcast(track_id)
        log.info("Cleared the damaged mark of %s (%s): it decodes whole now",
                 track_id, t.get("title") or "?")
        return True
    if t.get("defect") and not is_marked(t):
        return False                  # a scan-time defect or a can't-play mark stays
    detail = damage.detail()
    if is_marked(t) and t.get("defect_detail") == detail:
        return False
    fields = {
        "defect": DEFECT, "defect_detail": detail, "defect_renderer": found_by,
        "defect_at": round(time.time(), 3),
        "defect_evidence": {"size": known, "mtime": t.get("mtime"),
                            "missing_s": round(damage.missing_s, 2),
                            "first_s": round(damage.first_s, 2), "errors": damage.errors},
    }
    store.update_track_fields(track_id, fields)
    _broadcast(track_id)
    log.warning("Marked %s (%s) damaged: %s (%d decode errors; %s)", track_id,
                t.get("title") or "?", detail, damage.errors, found_by)
    return True


def carry(old: dict, new: dict) -> None:
    """A re-read of ``old``'s file (``new``, mutated): keep the damage mark
    while it is the same file (size and modification time) and the fresh
    read found no defect of its own."""
    if not is_marked(old) or new.get("defect"):
        return
    ev = old.get("defect_evidence")
    if not isinstance(ev, dict):
        return
    size, mtime = ev.get("size"), ev.get("mtime")
    if not (isinstance(size, int) and size > 0 and new.get("file_size") == size):
        return
    if mtime and new.get("mtime") and new.get("mtime") != mtime:
        return
    for f in FIELDS:
        new[f] = old.get(f)


# ── Library check ────────────────────────────────────────────────────────────

_CHECK_TIMEOUT_S = 900.0              # one file's read + decode
_LOCAL_CONCURRENCY = 2
_FEED_CHUNK = 1024 * 1024


@dataclass
class CheckStatus:
    running: bool = False
    total: int = 0
    checked: int = 0
    damaged: int = 0                  # damaged files found by this run
    cleared: int = 0                  # marks this run took off
    unreachable: int = 0
    current: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    cancelled: bool = False
    found: list = field(default_factory=list)    # [{id, title, artist, detail}], capped

    def to_dict(self) -> dict:
        return {"running": self.running, "total": self.total, "checked": self.checked,
                "damaged": self.damaged, "cleared": self.cleared,
                "unreachable": self.unreachable, "current": self.current,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "cancelled": self.cancelled, "found": list(self.found),
                "pct": min(100, int(self.checked / self.total * 100)) if self.total else 0}


_FOUND_CAP = 500
_status = CheckStatus()
_task: "asyncio.Task | None" = None
_cancel: "asyncio.Event | None" = None


def get_status() -> dict:
    return _status.to_dict()


def is_running() -> bool:
    return _status.running


def request_cancel() -> bool:
    if not _status.running or _cancel is None:
        return False
    _cancel.set()
    return True


def candidates(store=None) -> list[dict]:
    """Every FLAC track in the library (not an archive member)."""
    store = store or _store()
    out = []
    for t in store.all_tracks():
        p = t.get("path") or ""
        if is_flac(p) and "::" not in p:
            out.append(t)
    return out


async def _decode(argv_in: list[str], feeder, duration: "float | None") -> "Damage | None":
    """Run a gap-measuring decode (no output) and read its stderr.  ``feeder``:
    an async callable writing the file to ffmpeg's stdin, or None when
    ``argv_in`` names the file."""
    from soniqboom.config import settings
    from soniqboom.core import forksafe
    cmd = [settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-nostats", "-loglevel", "info",
           *argv_in, "-vn", "-af", "ashowinfo", "-f", "null", "-"]
    proc = await forksafe.spawn(
        *cmd, stdin=asyncio.subprocess.PIPE if feeder else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    probe = Probe()

    async def _read() -> None:
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                break
            probe.feed(chunk)

    async def _feed() -> None:
        try:
            await feeder(proc.stdin)
        except (BrokenPipeError, ConnectionResetError):
            pass                      # ffmpeg stopped reading: its stderr says why
        finally:
            try:
                proc.stdin.close()
            except Exception:         # noqa: BLE001
                pass

    try:
        jobs = [_read()] + ([_feed()] if feeder else [])
        await asyncio.wait_for(asyncio.gather(*jobs), timeout=_CHECK_TIMEOUT_S)
        await proc.wait()
    except BaseException:
        try:
            proc.kill()
            await proc.wait()
        except Exception:             # noqa: BLE001
            pass
        raise
    return probe.result(duration)


async def check_local(path: str, duration: "float | None") -> "Damage | None":
    return await _decode(["-i", path], None, duration)


async def check_stream(source, sub: str, duration: "float | None") -> "tuple[Damage | None, int]":
    """Stream a share file into the decode on the scan lane; returns the
    damage and the bytes read."""
    loop = asyncio.get_running_loop()
    st = await asyncio.to_thread(source.open_stream, sub, lane="scan")
    read = 0

    async def feeder(stdin) -> None:
        nonlocal read
        while True:
            if _cancel is not None and _cancel.is_set():
                raise asyncio.CancelledError
            chunk = await loop.run_in_executor(None, st.read, _FEED_CHUNK)
            if not chunk:
                return
            read += len(chunk)
            stdin.write(chunk)
            await stdin.drain()

    try:
        damage = await _decode(["-f", "flac", "-i", "pipe:0"], feeder, duration)
    finally:
        await asyncio.to_thread(st.close)
    return damage, read


async def _check_one(t: dict, sem_for) -> None:
    from soniqboom.core.filesource import is_remote_path, parse_remote_path, get_source
    from soniqboom.core.remote_cache import get_cache
    tid, p = t["id"], t.get("path") or ""
    dur = float(t.get("duration") or 0) or None
    try:
        if is_remote_path(p):
            root, sub = parse_remote_path(p)
            ident = ((t.get("file_size"), t.get("mtime"))
                     if t.get("file_size") and t.get("mtime") else None)
            cached = get_cache().get_cached(root, sub, ident=ident) if sub else None
            if cached is not None:
                async with sem_for(None):
                    damage = await check_local(str(cached), dur)
                size = (await asyncio.to_thread(cached.stat)).st_size
            else:
                source = get_source(root) if sub else None
                if source is None:
                    _status.unreachable += 1
                    return
                async with sem_for(source):
                    _status.current = p.rsplit("/", 1)[-1]
                    damage, size = await check_stream(source, sub, dur)
        else:
            import os
            # (off the event loop: a folder may be a network mount that hangs)
            if not await asyncio.to_thread(os.path.isfile, p):
                _status.unreachable += 1
                return
            async with sem_for(None):
                _status.current = os.path.basename(p)
                damage = await check_local(p, dur)
            size = await asyncio.to_thread(os.path.getsize, p)
    except asyncio.CancelledError:
        raise
    except Exception as exc:          # noqa: BLE001 — one file must not end the run
        log.info("Library check could not read %s: %s", p, exc)
        _status.unreachable += 1
        return
    finally:
        _status.checked += 1
    was = is_marked(t)
    changed = record(tid, damage, FOUND_CHECK, size=size)
    # (listed only when the mark is on the track: a copy of another size, or
    # a track with another defect, is not marked and status:damaged skips it)
    if damage is not None and is_marked(_store().get_track(tid)):
        _status.damaged += 1
        if len(_status.found) < _FOUND_CAP:
            _status.found.append({"id": tid, "title": t.get("title") or p.rsplit("/", 1)[-1],
                                  "artist": t.get("artist") or "",
                                  "album": t.get("album") or "", "detail": damage.detail()})
        if changed and not was:
            _forget_waveform(tid)
    elif changed and was:
        _status.cleared += 1
        _forget_waveform(tid)


# ── A track played with a waveform stored before this check existed ───────────

_PLAY_CHECKED: set = set()          # this run's ids (one look per track and run)
_PLAY_SEM: "asyncio.Semaphore | None" = None


async def check_played(track_id: str) -> None:
    """Judge a FLAC whose stored waveform the waveform endpoint just served
    (stored before damage was looked for, it would never be judged on play):
    from the local file or the share file's cached copy — never a share read
    of its own.  Once per track and server run, one at a time; a newly
    damaged track loses its stored (squeezed) waveform and broadcasts the
    mark (the page warns and draws the waveform again)."""
    global _PLAY_SEM
    if track_id in _PLAY_CHECKED:
        return
    _PLAY_CHECKED.add(track_id)
    import os
    from soniqboom.core.filesource import is_remote_path, parse_remote_path
    from soniqboom.core.remote_cache import get_cache
    try:
        t = _store().get_track(track_id)
        p = (t or {}).get("path") or ""
        if not t or not is_flac(p) or "::" in p:
            return
        if is_remote_path(p):
            root, sub = parse_remote_path(p)
            ident = ((t.get("file_size"), t.get("mtime"))
                     if t.get("file_size") and t.get("mtime") else None)
            cached = get_cache().get_cached(root, sub, ident=ident) if sub else None
            if cached is None:
                return
            local = str(cached)
        else:
            local = p
        if not await asyncio.to_thread(os.path.isfile, local):
            return
        if _PLAY_SEM is None:
            _PLAY_SEM = asyncio.Semaphore(1)
        async with _PLAY_SEM:
            damage = await check_local(local, float(t.get("duration") or 0) or None)
        size = await asyncio.to_thread(os.path.getsize, local)
        was = is_marked(t)
        if record(track_id, damage, FOUND_PLAYING, size=size) and damage is not None and not was:
            _forget_waveform(track_id)
    except Exception:                 # noqa: BLE001 — a look on play must never fail it
        log.debug("Damage check on play of %s failed", track_id, exc_info=True)


def _forget_waveform(track_id: str) -> None:
    """A stored waveform made before the gaps were kept squeezes them out:
    the next play draws it again."""
    try:
        _store().forget_waveforms([track_id])
    except Exception:                 # noqa: BLE001
        log.debug("forget_waveforms failed", exc_info=True)


async def _run(tracks: list[dict]) -> None:
    global _task
    from soniqboom.core.partial_length import _concurrency
    sems: dict = {}

    def sem_for(source):
        key = id(source) if source is not None else None
        if key not in sems:
            sems[key] = asyncio.Semaphore(_LOCAL_CONCURRENCY if source is None
                                          else max(1, _concurrency(source)))
        return sems[key]

    try:
        pending = set()
        for t in tracks:
            if _cancel.is_set():
                _status.cancelled = True
                break
            pending.add(asyncio.create_task(_check_one(t, sem_for)))
            if len(pending) >= 8:
                _done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if _cancel.is_set():
            _status.cancelled = True
    finally:
        _status.running = False
        _status.current = ""
        _status.finished_at = time.time()
        _task = None
        log.info("Library FLAC check %s: %d of %d checked, %d damaged, %d marks taken off, "
                 "%d unreachable", "stopped" if _status.cancelled else "finished",
                 _status.checked, _status.total, _status.damaged, _status.cleared,
                 _status.unreachable)


def start_check() -> dict:
    """Start the library check (``RuntimeError`` when one runs)."""
    global _status, _task, _cancel
    if _status.running:
        raise RuntimeError("A library check is already running")
    tracks = candidates()
    _status = CheckStatus(running=True, total=len(tracks), started_at=time.time())
    _cancel = asyncio.Event()
    _task = asyncio.get_running_loop().create_task(_run(tracks))
    log.info("Library FLAC check started: %d files", len(tracks))
    return _status.to_dict()
