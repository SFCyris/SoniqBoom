# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Save audio: a rendered tune as heard, and its stems.

* **Save audio** (``kind=audio``): the tune (the subsong asked for) exactly as
  playback renders it — the conversion cache's reference render, made the way
  a play makes it (``stream._do_prewarm_render``: the same routing, cache key,
  engine and render options — chip model, loops / fade, length) — at the
  overloaded tracker render's ``render_gain`` and the listener's stereo width
  (``width``; the web player applies both in its Web Audio chain), as FLAC:
  16-bit for the 16-bit renders (bit for bit), 24-bit for a tracker's 32-bit
  float render (below -144 dBFS from it).
* **Stems** (``kind=stem`` with ``voice``, ``kind=stems``): each voice of the
  tune alone, as the Voices tab's mixer plays it (``api/voices.py``): the
  same engine with every other voice muted, from the first frame — sidplayfp
  with ``-u`` (reSIDfp, the reference's command), libgme's output-stage mutes
  (``gme_voices.VoiceRender``), oplvoices' channel mask through the
  reference's resampler, libopenmpt's channel mutes (``TrackerRender``, after
  a check of the tune's first seconds against the reference).  Every stem is
  padded / cut to the reference's frame count, with its gain and width: they
  line up sample for sample, and a stem holds a voice where the mix has it.
  ``stems``: one ZIP (stored — FLAC is compressed already) of the full mix
  and every voice, streamed from the finished files.  Stems are made for the
  tune being played (its voices are the Voices tab's), never on a visual-only
  engine (sidlite).
* **Instrument stems** (``kind=instruments``, a tracker module libopenmpt
  plays): the full mix and one FLAC per instrument (per sample for a module
  without instruments) heard in the render — libopenmpt's instrument mutes
  (``TrackerRender.set_instruments_audible``) on the same checked render
  plan as the channel stems, every other instrument muted from the first
  frame.  Instruments the order list's patterns never name are not rendered
  (``TrackerRender.used_instruments``); a stem that comes out digital
  silence over the whole render is left out.
* **Source files**: both ZIPs (``stems``, ``instruments``) carry the tune's
  file(s) as the library stores them under ``Source/`` — the file the play
  rendered (a local file, an archive member as extracted, a share's or an
  online collection's cached copy; never a depacked or rewritten copy) and,
  for an AdLib tune, the companion banks its player looks for beside it (a
  ROL's own-named ``.bnk`` and ``standard.bnk``, a Sierra song's
  ``<abc>patch.003``; the other formats' ``stream._ADLIB_COMPANION_GLOBS``).
  Copied into the export first thing after the reference render; a source
  that can't be read then makes the ZIP without ``Source/`` (``source:
  false``, ``source_missing``), never a failed export.  A tracker's channel
  ZIP is "… - channel stems", its instrument ZIP "… - instrument stems".
* **Samples/** (a tracker module's two ZIPs): each sample of the module as
  stored in it, decoded from its storage form but never rendered
  (``core/tracker_samples``: MOD, S3M, XM, IT, MPTM, read from the very
  bytes libopenmpt plays) — one WAV per slot holding sample data, named by
  the module's own sample number (``sample01.wav``), at its bit depth,
  channels and middle-C rate with its loops in a ``smpl`` chunk; and
  ``Samples.txt`` (UTF-8 with its mark, CRLF): number, name (libopenmpt's),
  file and format of each slot.  A slot over 64 MiB, or past the export's
  or the folder's size limit (``_samples_budget``), is listed as not
  saved; a module the reader can't take makes the ZIP without ``Samples/``
  and the About file says why — never a failed export.
* **Logic Pro project** (``kind=logic``) and **MIDI file** (``kind=midi``):
  the tune as a DAW session — ``api/export_daw.py`` (the tracks and files)
  on ``core/daw`` (the timeline, the ``.logicx``, the Sampler instruments,
  the MIDI file).  The same job, limits and stems cache as the kinds above;
  switched for the whole server by ``DAW_EXPORTS_KEY``.
* **About these files.txt** (``ABOUT_NAME``): both ZIPs carry it beside the
  full mix — UTF-8 (with its mark) in CRLF lines, the labelled lines and
  the prose wrapped at 76 columns (a file name is never split): the
  tune, the engine(s) and versions as they state them (``--version``, the
  libraries' own), the chip / ending / resampler settings the render used,
  rate, depth, length, gain and width, every file and the instruments left
  out, how the stems relate to the mix (per family, as measured), the
  SoniqBoom version and the date.  Written after the stems, before
  ``Source/``; an ordinary stored member (CRC and size up front).

Progress (``public()``): ``phase`` "render" (the reference render — and the
instruments to make — not in yet: no fraction is told) then "files";
``progress`` is the files phase's, ``files_done`` / ``files_total`` count the
outputs (the mix and the stems; fixed once the files phase starts — an
instrument found silent ends its part without a file, ``skipped``).

An export runs as a background job (``POST /api/tracks/{id}/export`` →
``GET /api/exports/{id}`` for its progress → ``GET /api/exports/{id}/file``;
``DELETE`` cancels): every render under the background render gate
(``stream._bg_render_sem`` at ``PRIO_AHEAD``: a play, the next track's
prewarm and a channel's track — ``PRIO_CHANNEL`` — are served first) and the render slots (``_await_renderer``); the
stems and mixes of all exports together hold at most all background slots
but one (``_export_sem``), so a prewarm never waits for every slot; temp files in
the server's render temp folder, removed on every path — done, failed,
cancelled, abandoned (no progress read for ``_ABANDON_S``), or
``_KEEP_DONE_S`` after it was finished or last downloaded.

Access: any signed-in user (``require_user`` — the users who may play the
tune; readonly accounts too).  Save audio and a single stem are a render of
what they may hear; the stems ZIPs also hand out the tune's source file(s)
(``Source/``) to every account that may make them, readonly included — the
owner's decision (2026-12-02: "include the source file in the whole
collection zip"; these are retro / MIDI tunes).  A job is its owner's only
(another's id answers 404).  Share link visitors have no session: no exports.
"""
from __future__ import annotations

import array
import asyncio
import contextlib
import functools
import io
import logging
import os
import re
import secrets
import shutil
import struct
import tempfile
import textwrap
import time
import zlib
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from soniqboom.api.users import require_user

log = logging.getLogger(__name__)

from soniqboom.api.access_gate import visible_track as _visible_track  # noqa: E402

# (library access: a track id the account can't see is a 404 — api/access_gate.py)
router = APIRouter(tags=["export"], dependencies=[Depends(_visible_track)])

_PER_USER = 2                 # exports under way per user
_RUNNING_MAX = 4              # … on the server
_KEEP_DONE_S = 900.0          # a finished export's files stay this long (after its last download)
_ABANDON_S = 150.0            # a running export nobody asked about for this long is stopped
_KEEP_PER_USER = 4            # finished exports kept per user (the oldest go first)
_SLICE_S = 10.0               # in-process renders (libgme, libopenmpt): audio per gate hold
_TRACKER_CHECK_S = 10.0       # a tracker's first seconds, compared with the reference
_MAX_BYTES = 8 << 30          # largest export (its files as written)
_FREE_MARGIN = 512 << 20      # free space left in the temp folder
_REF_WAIT_S = 1800.0          # a render a play is making: waited for this long at most
_CHUNK = 1 << 20
_OPEN_MAX = 24                # a download of more files than this opens only its large ones
_SMALL = 512 << 10            # … the others (this size at most) are read into memory
_PACK_MAX = 8 << 20           # a Logic ZIP's audio file up to this size goes into the one pack file
# Several tunes in one ZIP (``POST /api/exports``): at most this many tunes
# it can save (O4 — the owner's call; the web page reads it from
# ``GET /api/exports/options``), from at most ``_TUNES_ROWS_MAX`` rows.
_TUNES_MAX = 50
_TUNES_ROWS_MAX = 2000
# "Audio and source (ZIP)" (``kind=source``) is offered for: "all" — every
# rendered tune — or "no-voices" — only the tunes without a voice mix (O3 —
# the owner's call; the web page reads it from ``GET /api/exports/options``).
SOURCE_FOR = "all"
_SOURCE_MAX_FILES = 256       # files in one Source/ (a companion folder is cut first)
# The stems cache's revision: part of every stem's cache key — raised when a
# stem's render changes, so no stem cached before is used again.  2: a voice
# that adds nothing is never kept (a stem found is one heard), where 1 kept
# a silent voice's stem.
STEM_REV = 2

# "Offer Logic Pro and MIDI exports" (Settings; server-wide, on by default):
# off, ``kind=logic`` / ``kind=midi`` answer 403 and the pages offer neither
# (``GET /api/exports/options``: ``logic``).
DAW_EXPORTS_KEY = "daw_exports"


async def daw_exports_enabled() -> bool:
    from soniqboom.core.data import get_config
    return bool(await get_config(DAW_EXPORTS_KEY, True))


_EXPORTS: "OrderedDict[str, _Export]" = OrderedDict()
_SEM: "tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None" = None


def _export_sem() -> asyncio.Semaphore:
    """The renders and encodes of every export together: all background
    slots but one (a prewarm or a Voices mix never waits for all of them)."""
    global _SEM
    from soniqboom.api import stream as _s
    loop = asyncio.get_running_loop()
    if _SEM is None or _SEM[0] is not loop:
        _SEM = (loop, asyncio.Semaphore(max(1, _s._BG_SLOTS - 1)))
    return _SEM[1]


def _rm(p: Path) -> None:
    """Remove a work folder (several GB, maybe): in a worker thread when
    called on the event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        shutil.rmtree(p, ignore_errors=True)
        return
    loop.run_in_executor(None, functools.partial(shutil.rmtree, p, ignore_errors=True))


async def _built(fn):
    """``fn()`` — a libgme / libopenmpt render's constructor — in a worker
    thread; a cancel waits for it and closes what it made."""
    fut = asyncio.get_running_loop().run_in_executor(None, fn)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait({fut})
        if not fut.cancelled() and fut.exception() is None:
            with contextlib.suppress(Exception):
                fut.result().close()
        raise


class _Fail(Exception):
    """An export that can't be made — its message is the listener's."""


class _Export:
    def __init__(self, owner: str, kind: str, track_id: str, wire, idx: int,
                 voice: "int | None", width: int):
        self.id = secrets.token_urlsafe(12)
        self.owner, self.kind, self.track_id = owner, kind, track_id
        self.wire, self.idx, self.voice, self.width = wire, idx, voice, width
        self.state = "queued"          # queued → rendering → done | error | cancelled
        self.error: "str | None" = None
        self.parts: "list[float]" = []  # per output file, 0..1
        self.files: "list[tuple[str, Path, int, int]]" = []   # (name, path, size, crc32)
        self.filename = ""
        self.folder = ""
        self.estimate = 0
        self.work = Path(tempfile.mkdtemp(prefix="sbexport", dir=_render_dir()))
        self.task: "asyncio.Future | None" = None
        self.last = time.monotonic()   # last progress read / download
        self.ended: "float | None" = None
        self.made = time.time()               # the ZIP entries' date: when it ended
        # stems: the play's voice source, family and voice names
        self.src: "dict | None" = None
        self.family: "str | None" = None
        self.names: "list[str]" = []
        self.adlib: "dict | None" = None      # (``_adlib_prepare``)
        # kind=logic of a tune without a voice mixer whose family reads its
        # own file (``api/export_deep.py``): the tune prepared, while it runs
        self.deep = None
        # a tune with voices that isn't playing (or whose voices are still
        # being read): its family — the job renders it, tells the voice mixer
        # what a play tells it and waits for the voices (``_primed``)
        self.prime: "str | None" = None
        self.pin: "str | None" = None         # (the tune's archive pin, held for the job)
        self.tracker: "dict | None" = None    # (``_tracker_prepare``)
        self.inst: "list[int]" = []           # instruments rendered (kind=instruments)
        self.silent: "list[int]" = []         # … found silent, left out (stems: the voices)
        # a SID / AdLib export's render with every voice muted (``_adds_nothing``)
        self.muted: "asyncio.Future | None" = None
        self.muted_path: "Path | None" = None
        self.unsure: "set[int]" = set()      # (stems kept with no all-muted render to tell: not cached)
        self.inst_width = 2                   # digits of their numbers
        self.inst_named: "set[int]" = set()   # … the module names (an empty slot has no name)
        self.inst_kind = "instrument"         # … or "sample" (a module without instruments)
        # … the samples that hold sound (sample data, or an AdLib / synth
        # voice) — None where that can't be told (instruments: the named ones)
        self.inst_filled: "set[int] | None" = None
        self.sid_settings: "dict | None" = None  # (``_sid_settings`` at the render's check)
        self.gme_fade_ms = 0                  # a libgme render's fade length, ms (the About file)
        # a tracker's Samples/: its members ((name, path), Samples.txt last),
        # the WAVs among them, or why there is none ("": not a tracker ZIP)
        self.samples: "list[tuple[str, Path]]" = []
        self.sample_wavs = 0
        self.samples_unsaved = 0              # (slots with data not saved: Samples.txt says why)
        self.samples_why = ""
        self.written = 0                      # bytes of the files made so far
        # the ZIPs' Source/: in it (False: it could not be read — the ZIP
        # is made without it, ``source_missing``), and how many files
        self.source = kind in ("stems", "instruments", "source", "logic")
        self.source_missing = False
        self.source_files = 0
        self.cleanup_tmp: "Path | None" = None
        self.reserve = 0                      # disk this running export may still need
        # kind=source: the Source/ files copied ((member, copy)), and the
        # ones that couldn't be read (their names in Source/)
        self.sources: "list[tuple[str, Path]]" = []
        self.source_lost: "list[str]" = []
        self.source_capped = ""               # (a companion folder cut at its limits: its name)
        self.may_download = False             # (the download role: subsonic._can_download)
        self.instrument: "int | None" = None  # kind=instrument: its index (0-based)
        self.base = ""
        self.ref_ft = ""                      # the reference render's cache format type
        # kind=tunes: one entry per tune asked for and savable, in list
        # order, and the rows left out — ``(title, reason)``
        self.tunes: "list[dict]" = []
        self.left: "list[tuple[int, str, str, str]]" = []   # (row, title, why, detail)
        self.track_ids: "list[str]" = []      # every row it names (library access)
        self.current_title = ""
        self.tunes_done = 0
        # kind=logic / midi (api/export_daw.py): the audio-track layout asked
        # for ("channel" | "instrument": a tracker's), and what was made —
        # ``layout`` ("notes" | "stems" | "mix"), ``audio_tracks``,
        # ``midi_tracks``, ``notes``
        self.tracks_mode = "channel"
        # kind=midi of a game MIDI song (``gm_format``): the song's own file,
        # copied while its render's source is held — midirender writes it as
        # a Standard MIDI File
        self.gm = False
        self.gm_src: "Path | None" = None
        self.daw: dict = {}
        # ZIP members held as a deflate stream: name → unpacked size
        # (``_deflated``; every other member is stored)
        self.packed: "dict[str, int]" = {}
        # ZIP members that are a stretch of their file (a Logic project's many
        # note files, deflated into one file): name → where it starts in it
        self.spans: "dict[str, int]" = {}

    @property
    def running(self) -> bool:
        return self.state in ("queued", "rendering")

    @property
    def phase(self) -> str:
        """"render" until the reference render is in (and, for instrument
        stems, the instruments to make are known), then "files"."""
        return "files" if self.parts and self.parts[0] >= 1.0 else "render"

    def progress(self) -> float:
        """The files phase's: the mean of the output files' parts (0 while
        the reference renders — its length can't be told ahead)."""
        if self.state == "done":
            return 1.0
        if self.phase != "files" or len(self.parts) < 2:
            return 0.0
        out = self.parts[1:]
        return max(0.0, min(0.999, sum(out) / len(out)))

    def public(self) -> dict:
        if self.kind == "tunes":
            return self._public_tunes()
        files = self.phase == "files"
        out = {"id": self.id, "kind": self.kind, "state": self.state,
               "phase": self.phase, "progress": round(self.progress(), 4),
               "files_done": sum(1 for f in self.parts[1:] if f >= 1.0) if files else 0,
               "files_total": max(0, len(self.parts) - 1) if files else 0,
               "filename": self.filename, "estimate_bytes": self.estimate,
               "width": self.width}
        if self.voice is not None:
            out["voice"] = self.voice
        if self.instrument is not None:
            out["instrument"] = self.instrument + 1
        if self.kind == "source":
            # (Source/: the files in it; ``source_missing`` how many couldn't be read)
            out["source"] = self.source
            if self.source_lost:
                out["source_missing"] = len(self.source_lost)
            if self.state == "done":
                out["source_files"] = self.source_files
        if self.kind in ("stems", "instruments"):
            out["source"] = self.source
            if self.source_missing:
                out["source_missing"] = True
            if self.state == "done":
                out["source_files"] = self.source_files
                out["stems"] = sum(1 for n, *_ in self.files
                                   if not n.startswith(("Source/", "Samples/"))
                                   and n not in ("00 Full mix.flac", ABOUT_NAME))
                # (a tracker's Samples/: the WAVs in it — 0 without one)
                out["samples"] = self.sample_wavs
        if self.kind == "stems" and self.silent:
            out["skipped"] = len(self.silent)          # (the voices that add nothing: left out)
        if self.kind in ("logic", "midi"):
            out["family"] = self.family
            if self.state == "done":
                for k in ("layout", "audio_tracks", "midi_tracks", "notes", "projects", "unit",
                          "instruments_loaded", "notes_project", "project_midi_tracks"):
                    if k in self.daw:
                        out[k] = self.daw[k]
            if self.kind == "logic":
                out["source"] = self.source
                if self.source_missing or self.source_lost:
                    out["source_missing"] = True
                if self.state == "done":
                    out["source_files"] = self.source_files
                    out["skipped"] = len(self.silent)
        if self.kind == "instruments" and self.inst:
            out["skipped"] = len(self.left_out())
            if self.state == "done":
                out["instruments"] = len(self.inst) - len(self.silent)
        if self.error:
            out["error"] = self.error
        if self.state == "done":
            out["size"] = _download_size(self)
        return out

    def _public_tunes(self) -> dict:
        """Several tunes in one ZIP: ``files_total`` the savable tunes,
        ``files_done`` those finished (saved or left out), ``skipped`` the
        rows left out so far, ``current_title`` the tune being made."""
        total = len(self.tunes)
        out = {"id": self.id, "kind": self.kind, "state": self.state, "phase": "files",
               "progress": 1.0 if self.state == "done" else round(
                   min(0.999, self.tunes_done / max(1, total)), 4),
               "files_done": self.tunes_done, "files_total": total,
               "skipped": len(self.left), "current_title": self.current_title,
               "filename": self.filename, "estimate_bytes": self.estimate,
               "width": self.width}
        if self.error:
            out["error"] = self.error
        if self.state == "done":
            out["saved"] = sum(1 for t in self.tunes if t.get("file"))
            out["size"] = _download_size(self)
        return out

    def left_out(self) -> "list[int]":
        """The instruments of an instrument ZIP never heard: found silent,
        or never played by the patterns and holding sound — a module without
        instruments: every sample with data, named or not (an empty slot,
        named or not, is no instrument: most of a MOD's 31, or a line of its
        text); else, or where the samples can't be read, the ones the module
        names (libopenmpt can't tell a named slot without a sample from an
        instrument)."""
        inst = set(self.inst)
        have = self.inst_filled if self.inst_filled is not None else self.inst_named
        return sorted(set(self.silent) | {i for i in have if i not in inst})

    def close(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
        _rm(self.work)


def _render_dir() -> str:
    from soniqboom.core import render_tmp
    return str(render_tmp.path())


# ── housekeeping ────────────────────────────────────────────────────────────

def _sweep() -> None:
    now = time.monotonic()
    for k, exp in list(_EXPORTS.items()):
        if exp.running and now - exp.last > _ABANDON_S:
            log.info("export %s (%s) stopped: its page stopped asking", k, exp.track_id)
            exp.state, exp.error = "cancelled", "stopped: nobody was waiting for it"
            exp.ended = now
            if exp.task is not None:
                exp.task.cancel()
            continue
        if not exp.running and now - max(exp.ended or 0.0, exp.last) > _KEEP_DONE_S:
            _EXPORTS.pop(k, None)
            exp.close()


_SWEEPER: "asyncio.Future | None" = None


def _ensure_sweeper() -> None:
    global _SWEEPER
    if _SWEEPER is not None and not _SWEEPER.done():
        return

    async def run():
        while _EXPORTS:
            await asyncio.sleep(15.0)
            _sweep()
    from soniqboom.api import stream as _s
    _SWEEPER = asyncio.ensure_future(run())
    _s._bg_keep(_SWEEPER)


# ── names ───────────────────────────────────────────────────────────────────

_BAD = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


def _clean(name: str, limit: int = 120) -> str:
    """``name`` as a file name on every system: no path or reserved
    characters, no leading / trailing dots or spaces, at most ``limit``."""
    s = _BAD.sub(" ", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:limit].rstrip(" .") or "tune"


def _base_name(track, wire) -> str:
    """"Artist - Title" (the tune's number for one of several)."""
    from soniqboom.api import stream as _s
    title = str(getattr(track, "title", "") or "").strip() or Path(
        str(getattr(track, "path", "") or "")).stem
    artist = str(getattr(track, "artist", "") or "").strip()
    if artist in ("<?>", "?"):
        artist = ""
    base = f"{artist} - {title}" if artist else title
    count = _s._tune_count(track)
    if wire is not None and count > 1:
        start = getattr(track, "start_subsong", None) or 1
        base += f" (tune {_s.sid_wire_tune(int(wire), start, count)})"
    return _clean(base)


def _disposition(name: str) -> str:
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "'")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


# ── the reference render ────────────────────────────────────────────────────

async def _reference(exp: _Export, track, at: "tuple | None" = None,
                     on_resolved=None, on_rendered=None) -> str:
    """Make (or find) the tune's reference render exactly as a play makes it,
    and answer its cache key (its format type: ``exp.ref_ft``).  ``at``:
    ``(track id, wire, tune index)`` of another tune than the export's (one
    of several); ``on_resolved(file, ext, uade_named)`` is awaited once the
    tune's file is resolved, while it is held (the source files' copy);
    ``on_rendered(key, file, ext, pin)`` once the render is there — True
    from it: the file's archive pin is the caller's now (``exp.pin``)."""
    from soniqboom.api import stream as _s
    from soniqboom.core import conversion_cache as cc
    track_id, wire, idx = at or (exp.track_id, exp.wire, exp.idx)
    file_path, ext, uade_named, pin = await _s._resolve_for_prewarm(track_id, track)
    try:
        if not (_s._is_rendered_ext(ext, uade_named) or (
                ext == ".dsf" and await _s._pb(_s._dsf_is_dreamcast, file_path))):
            raise _Fail("Only tunes the server renders can be saved this way.")
        if on_resolved is not None:
            await on_resolved(Path(file_path), ext, uade_named)
        results: list = []
        want = _Want()
        tok = cc.render_results.set(results)
        itok = cc.render_interest.set(want)

        def _gone() -> None:
            want.retire()                         # (cancelled: nobody else may want it)
            _s._poke_slot_waiters()
        try:
            for attempt in range(2):
                async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                    # (held as long as the render runs — it goes on after a
                    # cancel when it was started: get_or_render detaches it)
                    await _s._hold_until_done(_s._do_prewarm_render(
                        track_id, file_path, ext, wire, uade_named=uade_named,
                        track=track), on_cancel=_gone)
                got = [(k, ft) for k, ft, _p in results if ft != "transcoded"]
                if got:
                    exp.ref_ft = got[-1][1]
                    if on_rendered is not None and await on_rendered(
                            got[-1][0], Path(file_path), ext, pin):
                        exp.pin, pin = pin, None
                    return got[-1][0]
                if (await _s.chip_family(ext, file_path, uade_named, track)) == "psf" \
                        and not _s._prewarm_enabled():
                    # (the prewarm skips the PSF route with "Prepare upcoming
                    # tracks" off: the play's own dispatch then)
                    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                        _path, key = await _s._hold_until_done(_s.render_chip_family(
                            "psf", track_id, file_path, ext, idx, track=track),
                            on_cancel=_gone)
                    exp.ref_ft = "psf"
                    return key
                # A play renders it now (a SID's progressive render): wait for
                # that to end, then look again — once.
                waited = 0.0
                while _s._render_state(track_id, idx, wire=wire) in (
                        "rendering", "ready_for_playback", "queued") and waited < _REF_WAIT_S:
                    await asyncio.sleep(1.0)
                    waited += 1.0
                if not waited:
                    break
        finally:
            cc.render_interest.reset(itok)
            cc.render_results.reset(tok)
        fail = cc.recent_failure(track_id, idx)
        raise _Fail(str(fail["detail"]) if fail else "This tune could not be rendered.")
    finally:
        if pin:
            with contextlib.suppress(Exception):
                _s._zip_unpin(pin)


def _wav_info(path: Path) -> "tuple[int, int, int, int, int, int] | None":
    """``(format tag, channels, rate, bits, data offset, frames)`` of a WAV.
    Blocking."""
    from soniqboom.core.silence import wav_layout
    lay = wav_layout(path)
    if lay is None:
        return None
    tag, ch, bits, off, length = lay
    try:
        with open(path, "rb") as fh:
            head = fh.read(min(off, 4096))
    except OSError:
        return None
    i = head.find(b"fmt ")
    if i < 0 or i + 16 > len(head) or not ch or not bits:
        return None
    rate = struct.unpack_from("<I", head, i + 12)[0]
    return tag, ch, rate, bits, off, length // (ch * bits // 8)


# ── encoding ────────────────────────────────────────────────────────────────

def _flac_args(*, float_src: bool, channels: int, frames: int, gain: float,
               width: int) -> "list[str]":
    """ffmpeg output arguments of an export's FLAC: ``render_gain`` first (as
    every transcode of a render, ``stream._gain_args``), then the stereo width
    (``render_options.width_af_args``; a mono render stays mono, as playback
    leaves it), then exactly ``frames`` frames — 24-bit for a float render."""
    from soniqboom.api import stream as _s
    from soniqboom.core import render_options
    af = f"apad=whole_len={int(frames)},atrim=end_sample={int(frames)}"
    args = _s._gain_args(["-af", af], gain)
    if channels == 2:
        flt = render_options.ffmpeg_width_filter(width)
        if flt:
            i = args.index("-af") + 1
            parts = args[i].split(",")
            # (after the gain, before the pad: the same chain as a transcode)
            pos = 1 if parts[0].startswith("volume=") else 0
            args[i] = ",".join(parts[:pos] + [flt] + parts[pos:])
    args += ["-c:a", "flac", "-compression_level", "5"]
    args += (["-sample_fmt", "s32", "-bits_per_raw_sample", "24"] if float_src
             else ["-sample_fmt", "s16"])
    return args


async def _encode(exp: _Export, inp: "list[str]", out: Path, *, float_src: bool,
                  channels: int, frames: int, gain: float, tags: dict) -> None:
    from soniqboom.api import stream as _s
    meta = []
    for k, v in tags.items():
        if v:
            meta += ["-metadata", f"{k}={v}"]
    cmd = ([_s.settings.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-nostdin", "-y"] + inp + ["-vn", "-map_metadata", "-1"]
           + _flac_args(float_src=float_src, channels=channels, frames=frames, gain=gain,
                        width=exp.width)
           + meta + ["-f", "flac", str(out)])
    secs = frames / 44100.0
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        await _s._await_renderer(cmd, out, timeout=max(120.0, secs), kind="Export",
                                 require_audio=False)


async def _wrote(exp: _Export, path: Path) -> None:
    """Count a file the export made: past ``_MAX_BYTES`` in all, it stops
    (the estimate before it is an upper bound — the PCM — far above what
    FLAC makes of quiet stems; this is the size the download would be)."""
    size = (await asyncio.to_thread(path.stat)).st_size
    exp.written += size                  # (after the await: stems finish side by side)
    if exp.written > _MAX_BYTES:
        raise _Fail(f"Too large to save (over {_MAX_BYTES / 2**30:.0f} GB).")


async def _finish_file(exp: _Export, name: str, path: Path) -> None:
    def _crc() -> "tuple[int, int]":
        c, n = 0, 0
        with open(path, "rb") as fh:
            while True:
                b = fh.read(_CHUNK)
                if not b:
                    break
                c = zlib.crc32(b, c)
                n += len(b)
        return n, c & 0xFFFFFFFF
    size, crc = await asyncio.to_thread(_crc)
    exp.files.append((name, path, size, crc))


# ── stems, per family ───────────────────────────────────────────────────────

class _Want:
    """The export's ``render_interest``: it wants its reference render until
    it is cancelled (not a prewarm's: a play doesn't stop it)."""
    __slots__ = ("alive",)

    def __init__(self) -> None:
        self.alive = True

    def __call__(self) -> bool:
        return self.alive

    def retire(self) -> None:
        self.alive = False


class _Ref:
    """The reference render a stem lines up with."""

    def __init__(self, wav: Path, info: tuple, gain: float):
        self.wav, self.gain = wav, gain
        self.tag, self.channels, self.rate, self.bits, self.offset, self.frames = info

    @property
    def float_src(self) -> bool:
        return self.tag == 3


async def _grow_watch(path: Path, total_bytes: int, report) -> None:
    """``report(fraction)`` as a file another process writes grows."""
    while True:
        try:
            n = (await asyncio.to_thread(path.stat)).st_size
        except OSError:
            n = 0
        report(min(1.0, n / max(1, total_bytes)))
        await asyncio.sleep(0.5)


async def _sid_cmd(exp: _Export, track, v: int, out: Path,
                   mask: "int | None" = None) -> "tuple[list[str], int, str]":
    """sidplayfp's command of voice ``v`` alone into ``out`` (``mask``: the
    voices heard instead — 0 every one muted), the render's length (s) and
    the binary."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    binary = _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp")
    if not binary:
        raise _Fail("sidplayfp is not installed on the server.")
    src = exp.src
    dur = int(src.get("duration") or _s._sid_target_seconds(track, exp.idx))
    start = await _s._psid_start_song(src["src"]) if exp.idx > 0 else 1
    cmd = _v._sid_voice_cmds(binary, src["src"], track, exp.idx, dur, start, "mix",
                             1 << v if mask is None else mask, [str(out)])[0]
    return cmd, dur, binary


async def _sid_render(exp: _Export, track, ref: _Ref, mask: int, out: Path, report) -> None:
    """sidplayfp's render of the voices in ``mask`` (the others muted) into ``out``."""
    from soniqboom.api import stream as _s
    cmd, dur, _b = await _sid_cmd(exp, track, 0, out, mask=mask)
    watch = asyncio.ensure_future(_grow_watch(out, 44 + ref.frames * 2 * ref.channels, report))
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=dur + 120, kind="SID stem",
                                     require_audio=False)
    finally:
        watch.cancel()


async def _sid_stem(exp: _Export, track, ref: _Ref, v: int, out: Path,
                    report) -> "list[str] | None":
    """Voice ``v`` alone — None when it adds nothing (``_adds_nothing``)."""
    await _sid_render(exp, track, ref, 1 << v, out, report)
    return None if await _adds_nothing(exp, v, out) else ["-i", str(out)]


def _same_audio(a: Path, b: Path) -> bool:
    """Do WAVs ``a`` and ``b`` hold the very same samples (format, length
    and every byte of their audio)?  Blocking."""
    ia, ib = _wav_info(a), _wav_info(b)
    if ia is None or ib is None or ia[:4] != ib[:4] or ia[5] != ib[5]:
        return False
    n = ia[5] * ia[1] * ia[3] // 8
    with open(a, "rb") as fa, open(b, "rb") as fb:
        fa.seek(ia[4])
        fb.seek(ib[4])
        while n > 0:
            k = min(n, 1 << 20)
            x, y = fa.read(k), fb.read(k)
            if x != y or len(x) < k:
                return False
            n -= k
    return True


def _muted_maker(exp: _Export, track, ref: _Ref):
    """``render(path, report)`` of the export's tune with EVERY voice muted
    (``_adds_nothing``) — None for a tracker (libopenmpt's is digital
    silence: ``_pump``'s heard flag tells)."""
    if exp.family == "sid":
        return functools.partial(_sid_render, exp, track, ref, 0)
    if exp.family == "adlib":
        return functools.partial(_adlib_render, exp, ref, 0)
    if exp.family == "gme":
        return functools.partial(_gme_render, exp, track, ref, 0)
    return None


def _start_muted(exp: _Export, track, ref: _Ref) -> None:
    """Start the all-muted render (once per export), beside the first stem
    rendered — not after it: every stem waits for it."""
    if exp.muted is not None or exp.kind not in ("stems", "stem", "logic"):
        return
    mk = _muted_maker(exp, track, ref)
    if mk is None:
        return
    path = exp.work / "muted.wav"
    exp.muted_path = path
    exp.muted = asyncio.ensure_future(mk(path, lambda _f: None))
    exp.muted.add_done_callback(lambda f: f.cancelled() or f.exception())


async def _adds_nothing(exp: _Export, v: int, out: Path) -> bool:
    """Is the stem in ``out`` the chip's output with EVERY voice muted, byte
    for byte — a voice that adds nothing to the tune?  That output isn't
    always digital silence (reSIDfp: the volume register's click and DC,
    and its samples; an OPL render: clicks, or the resampler's dither; a
    SNES SPC: a few LSBs), so a silent voice is told by that render
    (``_start_muted``: one per export).  When it can't be made the stem is
    kept, and not cached (``exp.unsure``): it may yet be silent."""
    if exp.muted is None:
        exp.unsure.add(v)
        return False
    try:
        await asyncio.shield(exp.muted)
    except asyncio.CancelledError:
        if not exp.muted.cancelled():
            raise                                       # (this stem's own cancel)
        exp.unsure.add(v)
        return False
    except Exception:                                   # noqa: BLE001 — the stem is kept
        log.info("export %s: the all-muted render failed", exp.id, exc_info=True)
        exp.unsure.add(v)
        return False
    return await asyncio.to_thread(_same_audio, out, exp.muted_path)


def _gme_slot(exp: _Export, track=None) -> int:
    """The libgme song slot of the export's tune, as playback hands it to
    libgme (``stream.gme_slot``: a HES / KSS file's ``tune_slots`` entry,
    else the tune index) — the slot its reference render played."""
    from soniqboom.api import stream as _s
    return _s.gme_slot(track if track is not None else exp.track_id, exp.idx)


async def _gme_fade(exp: _Export) -> None:
    """``exp.gme_fade_ms``: the fade a libgme render of this tune ends with
    (0: none or unknown) — for the About file, also when every stem comes
    from the stems cache (``_gme_stem`` never runs)."""
    from soniqboom.api import voices as _v
    from soniqboom.core import gme_voices
    try:
        inputs = await _v._gme_inputs_async(exp.src["src"], _gme_slot(exp))
    except Exception:                                   # noqa: BLE001 — the stems say why
        return
    if inputs is None:
        return
    _data, duration, fade_at = inputs
    fade = gme_voices.fade_ms(duration, fade_at)
    exp.gme_fade_ms = int(fade[1]) if fade else 0       # ((start, length) in ms)


async def _gme_render(exp: _Export, track, ref: _Ref, mask: int, out: Path,
                      report) -> bool:
    """libgme's render of the voices in ``mask`` (the others muted) into
    ``out``; whether any of it is not digital silence."""
    from soniqboom.api import voices as _v
    from soniqboom.core import gme_voices
    slot = _gme_slot(exp, track)                        # (the song slot the play rendered)
    inputs = await _v._gme_inputs_async(exp.src["src"], slot)
    if inputs is None or not gme_voices.is_available():
        raise _Fail("libgme does not make this tune's render.")
    data, duration, fade_at = inputs
    lead = await _v._owned(gme_voices.lead_in_frames, data, slot)
    if lead is None:
        raise _Fail("libgme found no start of this tune.")
    fade = gme_voices.fade_ms(duration, fade_at)
    exp.gme_fade_ms = int(fade[1]) if fade else 0       # ((start, length) in ms)
    r = await _built(functools.partial(gme_voices.VoiceRender, data, slot, mask,
                                       fade_at_ms=fade, lead_in=lead))
    try:
        return await _pump(r, out, ref.frames, int(_SLICE_S * _v.MIX_RATE), report,
                           rate=_v.MIX_RATE)
    finally:
        r.close()


async def _gme_stem(exp: _Export, track, ref: _Ref, v: int, out: Path,
                    report) -> "list[str] | None":
    """Voice ``v`` alone — None when it is digital silence or adds nothing
    (``_adds_nothing``: a SNES SPC's muted DSP isn't zeros)."""
    if not await _gme_render(exp, track, ref, 1 << v, out, report):
        return None
    return None if await _adds_nothing(exp, v, out) else ["-i", str(out)]


def _heard(pcm: bytes, float_src: bool) -> bool:
    """Is any sample of ``pcm`` not zero (``-0.0`` is silence too)?"""
    if not pcm.strip(b"\0"):
        return False
    if not float_src:
        return True
    a = array.array("f")
    a.frombytes(pcm[:len(pcm) - len(pcm) % 4])
    return any(x != 0.0 for x in a)


def _wav_head(rate: int, channels: int, float_src: bool, data: int) -> bytes:
    """A plain RIFF/WAVE header (``fmt `` of 16 bytes) of ``data`` bytes of
    interleaved 16-bit PCM or 32-bit float samples."""
    bits = 32 if float_src else 16
    block = channels * bits // 8
    return (b"RIFF" + struct.pack("<I", 36 + data) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 3 if float_src else 1, channels, rate,
                                    rate * block, block, bits)
            + b"data" + struct.pack("<I", data))


async def _pump(render, out: Path, frames: int, step: int, report,
                float_src: bool = False, rate: int = 0) -> bool:
    """Read ``frames`` frames of an in-process (stereo) render into ``out``,
    a WAV at ``rate``, a slice per hold of the background gate (a play's
    render gets in between).  Answers whether any of it was not digital
    silence."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    fh = await asyncio.to_thread(open, out, "wb")
    heard = False
    try:
        await asyncio.to_thread(fh.write, _wav_head(rate, 2, float_src, 0))
        done = 0
        while done < frames:
            k = min(step, frames - done)

            def _one(k=k) -> bool:
                pcm = render.read(k)
                fh.write(pcm)
                return heard or _heard(pcm, float_src)
            async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
                heard = await _v._owned(_one)
            done += k
            report(done / frames)

        def _sizes() -> None:
            n = fh.tell() - 44
            fh.seek(0)
            fh.write(_wav_head(rate, 2, float_src, n))
        await asyncio.to_thread(_sizes)
    finally:
        await asyncio.to_thread(fh.close)
    return heard


async def _adlib_prepare(exp: _Export) -> dict:
    """What every AdLib stem of the tune shares: the oplvoices base command,
    the file it plays (a DRO v1 rewritten: removed at the end) and the OPL
    channel of each voice."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    binary = _v._oplvoices_binary()
    if not binary:
        raise _Fail("oplvoices is not installed on the server.")
    job = asyncio.ensure_future(_s._pb_at(exp.src["src"], _v._adlib_source, exp.src["src"]))
    try:
        got = await asyncio.shield(job)
    except asyncio.CancelledError:
        # (a DRO v1 rewritten meanwhile: removed all the same)
        while not job.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait({job})
        if not job.cancelled() and job.exception() is None and job.result() \
                and job.result()[1] is not None:
            with contextlib.suppress(OSError):
                Path(job.result()[1]).unlink()
        raise
    if got is None:
        raise _Fail("This is not an AdLib tune.")
    render_path, tmp = got
    if tmp is not None:
        exp.cleanup_tmp = tmp
    chans = _v._opl_channels(exp.names)
    if not chans or min(chans) < 0:
        raise _Fail("The tune's OPL channels are not known yet — try again shortly.")
    rate = _v._adlib_rate()
    if _s._SOXR_OK is None:
        await asyncio.to_thread(_s._ffmpeg_has_soxr)
    ss = await _v._adlib_subsong(exp.src, exp.idx)
    base = [binary, "-r", str(rate), "-t", str(int(_v._MAX_TUNE_S) + 10)]
    if ss > 0:
        base += ["-s", str(ss)]
    return {"base": base, "path": render_path, "chans": chans, "rate": rate}


async def _adlib_stem(exp: _Export, track, ref: _Ref, v: int, out: Path,
                      report) -> "list[str] | None":
    """One OPL channel heard: the voice mixer's AdLib mix command
    (``voices._adlib_job``) with only that channel in its mask — None when
    it adds nothing (``_adds_nothing``)."""
    await _adlib_render(exp, ref, 1 << exp.adlib["chans"][v], out, report)
    return None if await _adds_nothing(exp, v, out) else ["-i", str(out)]


async def _adlib_render(exp: _Export, ref: _Ref, chmask: int, out: Path, report) -> None:
    """The OPL channels in ``chmask`` (bit c: channel c) rendered into ``out``,
    the others muted."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    import shlex
    p = exp.adlib
    if p["rate"] == _v.MIX_RATE:
        cmd = p["base"] + ["-m", str(chmask), "-w", str(out), str(p["path"])]
        new_session = False
    else:
        ff = shutil.which(_s.settings.ffmpeg_path or "ffmpeg")
        tool = " ".join(shlex.quote(a) for a in p["base"] + ["-m", str(chmask), "-w", "-",
                                                             str(p["path"])])
        resample = " ".join(shlex.quote(a) for a in [
            ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "wav", "-ignore_length", "1", "-i", "pipe:0",
            "-af", _s._opl_resample_filter(), "-c:a", "pcm_s16le",
            "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "wav", str(out)])
        cmd = ["/bin/sh", "-c", f"{tool} 2>/dev/null | exec {resample}"]
        new_session = True
    watch = asyncio.ensure_future(_grow_watch(out, ref.frames * 4, report))
    try:
        async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
            await _s._await_renderer(cmd, out, timeout=_v._OPL_TIMEOUT_S, kind="AdLib stem",
                                     require_audio=False, new_session=new_session)
    finally:
        watch.cancel()


async def _tracker_prepare(exp: _Export, ref: _Ref) -> dict:
    """The module's render plan (the reference's settings), checked: its
    first ``_TRACKER_CHECK_S`` with every channel heard must be the
    reference's (``trackmix.TOLERANCE``) — else the stems would not be the
    render that plays."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    from soniqboom.core import tracker_voices, trackmix
    plan = await _v._tracker_plan(exp.src, exp.idx)
    if plan is None or plan["ident"] in _v._TRACKMIX_DIFFERS:
        raise _Fail("The tracker mixer can't make this render's stems.")
    if plan["frames"] != ref.frames:
        raise _Fail("The render changed meanwhile — play the tune again.")
    mk = functools.partial(tracker_voices.TrackerRender, plan["data"], subsong=plan["subsong"],
                           repeat=plan["repeat"], ctls=plan["ctls"], frames=plan["frames"],
                           fade=plan["fade"])
    n = min(ref.frames, int(_TRACKER_CHECK_S * _v._TRACKER_RATE))

    def _check() -> float:
        r = mk()
        try:
            got = r.read(n)
        finally:
            r.close()
        with open(ref.wav, "rb") as fh:
            fh.seek(ref.offset)
            want = fh.read(len(got)).ljust(len(got), b"\0")
        return 0.0 if got == want else trackmix.max_diff(got, want)
    async with _s._bg_render_sem.slot(_s.PRIO_AHEAD):
        d = await _v._owned(_check)
    if d > trackmix.TOLERANCE:
        _v._trackmix_differs(("trackmix", plan["ident"]), f"differs from the reference (by {d:.3g})")
        raise _Fail("This module's render differs from the one that plays — no stems.")
    return {"mk": mk, "plan": {k: plan[k] for k in ("repeat", "fade", "ctls")},
            "data": plan["data"]}               # (the module's bytes: Samples/)


async def _tracker_stem(exp: _Export, track, ref: _Ref, v: int, out: Path, report) -> "list[str]":
    from soniqboom.api import voices as _v
    r = await _built(exp.tracker["mk"])
    try:
        r.set_audible(1 << v)
        heard = await _pump(r, out, ref.frames, int(_SLICE_S * _v._TRACKER_RATE), report,
                            float_src=True, rate=_v._TRACKER_RATE)
    finally:
        r.close()
    # (libopenmpt with every channel muted: digital silence — a channel
    # silent alone adds nothing)
    return ["-i", str(out)] if heard else None


_NO_INSTRUMENT = "No instrument of this module is heard in this tune."


async def _instrument_prepare(exp: _Export, ref: _Ref) -> None:
    """The module's instruments (else samples) and those its patterns name:
    ``exp.names`` (one per instrument, "Instrument NN" / "Sample NN" where
    the module names none) and ``exp.inst`` (the ones rendered)."""
    exp.tracker = await _tracker_prepare(exp, ref)

    def _read() -> "tuple[str, list[str], set[int]] | None":
        r = exp.tracker["mk"]()               # (it opened for the check: it opens)
        try:
            if r._set_inst_mute is None:
                return None
            try:
                kind, names = r.instrument_names()
                return kind, names, r.used_instruments()
            except ValueError:
                return None
        finally:
            r.close()
    got = await asyncio.to_thread(_read)
    if got is None:
        raise _Fail("This module's instruments can't be muted one by one here.")
    kind, names, used = got
    exp.names, exp.inst_named, w = instrument_labels(kind, names)
    exp.inst_kind = kind
    if kind == "sample":
        exp.inst_filled = await asyncio.to_thread(
            _filled_samples, (exp.tracker or {}).get("data"), len(names))
    exp.inst = sorted(i for i in used if 0 <= i < len(names))
    exp.inst_width = w
    if not exp.inst:
        raise _Fail(_NO_INSTRUMENT)


def _filled_samples(data: "bytes | None", n: int) -> "set[int] | None":
    """The samples (0-based) of a module without instruments that hold
    sound: sample data, or a synth voice (an S3M's AdLib one) — ``None``
    when the sample reader can't tell (its count not libopenmpt's ``n``)."""
    from soniqboom.core import openmpt_vu
    from soniqboom.core import tracker_samples as ts
    if not data:
        return None
    try:
        meta = openmpt_vu.sample_slots(data)
        if meta is None:
            return None
        slots = ts.read_samples(data, meta["type"])
    except Exception:                                      # noqa: BLE001 (Unsupported included)
        return None
    if len(slots) != n:
        return None
    return {i for i, sl in enumerate(slots) if sl.frames or sl.synth}


def instrument_labels(kind: str, names: "list[str]") -> "tuple[list[str], set[int], int]":
    """``(labels, named, width)`` of a module's instruments (``kind``
    "instrument") or samples: each one's name, "Instrument NN" / "Sample NN"
    where the module names none (a name of only dots, spaces or control
    characters is no name), the ones it names, and the digits of their
    numbers (at least 2: the highest number's).  The instrument ZIP's and the
    Voices tab's list's (``voices_info``' ``instrument_list``)."""
    w = max(2, len(str(len(names))))
    label = "Instrument" if kind == "instrument" else "Sample"
    named = [_clean(n, 80) != "tune" or n.strip().lower() == "tune" for n in names]
    labels = [n if named[i] else f"{label} {i + 1:0{w}d}" for i, n in enumerate(names)]
    return labels, {i for i, ok in enumerate(named) if ok}, w


def instrument_label(exp: _Export, i: int) -> str:
    """"NN Name" of instrument ``i`` (0-based): as its file is named."""
    return f"{i + 1:0{exp.inst_width}d} {_plain(exp.names[i])}"


async def _instrument_stem(exp: _Export, track, ref: _Ref, i: int, out: Path,
                           report) -> "list[str] | None":
    """Instrument ``i`` alone (every other one muted from the first frame),
    or None when it is digital silence over the whole render."""
    from soniqboom.api import voices as _v
    r = await _built(exp.tracker["mk"])
    try:
        await asyncio.to_thread(r.set_instruments_audible, {i}, len(exp.names))
        heard = await _pump(r, out, ref.frames, int(_SLICE_S * _v._TRACKER_RATE), report,
                            float_src=True, rate=_v._TRACKER_RATE)
    finally:
        r.close()
    if not heard:
        return None
    return ["-i", str(out)]


_STEMS = {"sid": _sid_stem, "gme": _gme_stem, "adlib": _adlib_stem, "tracker": _tracker_stem}


# ── the source files ────────────────────────────────────────────────────────

_SRC_BAD = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def _source_name(name: str, fallback: str = "tune") -> str:
    """A source file's own name, as a ZIP member's: only what no system can
    store replaced (a name read from a non-UTF-8 folder: its bytes as
    UTF-8, else U+FFFD), no leading / trailing dots or spaces."""
    s = str(name or "").encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    s = _SRC_BAD.sub("_", s).strip(" .")
    if s:
        return s
    return _source_name(fallback) if fallback != "tune" else "tune"


def _source_files(exp: _Export, track) -> "list[tuple[str, Path]]":
    """``(name, file)`` of the tune's source: the file the play rendered
    (named as the library names it) and, for an AdLib tune, the companion
    banks its player reads beside it — found as the render finds them
    (``stream._ADLIB_COMPANION_GLOBS`` in the render's folder).  Blocking."""
    import posixpath
    from soniqboom.api import stream as _s
    src = Path(exp.src["src"])
    lib_path = str(getattr(track, "path", "") or "")
    own = posixpath.basename(lib_path.split("::")[-1].replace("\\", "/")) or src.name
    if not src.is_file():
        raise _Fail("The tune's file left the cache.")
    out = [(own, src)]
    if exp.family == "sid" and Path(own).suffix.lower() == ".mus":
        # (a Stereo Sidplayer song's second SID, found as its render finds
        # it — no voices family plays Sidplayer songs today: for when one does)
        st = _s._sidplayer_str_beside(src)
        if st is not None:
            out.append((st.name, st))
    if exp.family == "adlib":
        out += _adlib_banks(src, own)
    return out


def _adlib_banks(src: Path, own: str) -> "list[tuple[str, Path]]":
    """The companion banks AdPlug's player reads beside an AdLib tune: a
    ROL's own-named ``.bnk`` and ``standard.bnk``, a Sierra song's "<first
    three letters>patch.003"; any other format: what the render stages beside
    it (``stream._ADLIB_COMPANION_GLOBS``).  Blocking."""
    import fnmatch
    from soniqboom.api import stream as _s
    out: "list[tuple[str, Path]]" = []
    ext = Path(own).suffix.lower()
    globs = _s._ADLIB_COMPANION_GLOBS.get(ext) or ()
    stems = {Path(own).stem.lower(), src.stem.lower()}
    wanted = ({f"{st}.bnk" for st in stems} | {"standard.bnk"} if ext == ".rol"
              else {f"{st[:3]}patch.003" for st in stems} if ext == ".sci" else None)
    if globs:
        try:
            sibs = sorted(src.parent.iterdir())
        except OSError:
            sibs = []
        for f in sibs:
            low = f.name.lower()
            if f != src and f.is_file() and (low in wanted if wanted is not None else any(
                    fnmatch.fnmatch(low, g.lower()) for g in globs)):
                out.append((f.name, f))
    return out


_PSF_LIB_EXTS = (".psf", ".minipsf", ".psf2", ".minipsf2", ".usf", ".miniusf", ".gsf",
                 ".minigsf", ".2sf", ".mini2sf", ".ssf", ".minissf", ".minidsf", ".dsf",
                 ".ncsf", ".minincsf", ".psflib", ".psf2lib", ".usflib", ".gsflib",
                 ".2sflib", ".ssflib", ".dsflib", ".ncsflib")


def _ci_file(folder: Path, name: str) -> "Path | None":
    """The file ``name`` (any case) in ``folder``, else None."""
    try:
        for entry in os.scandir(folder):
            if entry.name.lower() == name.lower() and entry.is_file():
                return Path(entry.path)
    except OSError:
        pass
    return None


def _mdx_pdx_name(path: Path) -> str:
    """The PDX sample bank an X68000 MDX song names (after its title and
    its 0x1A mark; ".pdx" added when the name has no suffix), else ""."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return ""
    i = head.find(b"\x1a")
    if i < 0:
        return ""
    raw = head[i + 1:].split(b"\0", 1)[0].strip()
    name = raw.decode("cp932", "replace").strip()
    if not name or "/" in name or "\\" in name:
        return ""
    return name if "." in name else f"{name}.pdx"


# Ordinary audio files (``skip_rules._AUDIO_EXTS``) that a companion lookup
# may meet (a sample folder, a lib a tune names): their download stays the
# download role's (O5).  Amiga IFF samples (8SVX / 16SV) are a tune's own
# instrument data (a Sonix ``Instruments`` folder): kept.
_ORDINARY_AUDIO_EXTS = frozenset({
    ".mp3", ".flac", ".m4a", ".mp4", ".m4b", ".aac", ".alac", ".ogg", ".oga", ".opus",
    ".wav", ".wave", ".aif", ".aiff", ".aifc", ".wma", ".ape", ".wv", ".mpc", ".dff",
    ".dsf", ".wsd", ".caf", ".mka", ".webm", ".ac3", ".eac3", ".ec3", ".dts", ".dtshd",
    ".thd", ".truehd", ".mlp", ".mp1", ".mp2", ".m2a"})


def _path_visible(path: str) -> bool:
    """Does the account bound now (``core/access``) see the file ``path`` —
    the root that owns it (the innermost registered root holding it) is one
    it sees?  False outside every root.  For a companion file that isn't a
    library track (a sample, a bank, a lib), judged as a track there would be."""
    from soniqboom.core import access
    from soniqboom.core.scanner import _innermost_root
    acc = access.current()
    if acc is None:
        return True
    store = access._store()
    _sig, rows, _cats = access._registry(store)
    owner = _innermost_root(path, [r for r, _h in rows])
    if owner is None:
        return False
    h = dict(rows)[owner]
    return acc.allows_track({"scan_root_hash": h, "path": path}, store)


def _tune_source_files(src: Path, own: str, ext: str, uade_named: bool, keep=None
                       ) -> "tuple[list[tuple[str, Path]], list[str], str]":
    """The tune's own library files, as stored — ``(files, missing, cut)``:
    ``(path in Source/, file)`` of the file the play renders (named ``own``,
    as the library names it) and the companions the playback staging gives
    it (``xpk.stage_for_uade``: a two-file module's other half, a TFMX
    ``.sam``, a companion the module names inside itself, the sample folder
    its player loads from — a Sonix score's ``Instruments`` files, a
    ZoundMonitor ``Samples`` folder up to two folders above; a PSF rip's
    ``_lib`` files; a Sidplayer song's ``.str``; an MDX song's PDX; an AdLib
    tune's banks), their folders as they sit (``Source/`` starts at the
    highest folder one of them is in); the names of companions the tune
    names that aren't there; and the name of a companion folder cut at
    ``uade_formats``' limits ("" none).  Never engine data.  ``keep(file)``
    False leaves a companion out, unnamed (``_source_hook``: one the account
    may not have).  A PSF lib must carry a PSF suffix, a PDX ``.pdx``.
    Blocking."""
    from soniqboom.api import stream as _s
    from soniqboom.core import uade_formats as uf
    from soniqboom.core import xpk
    here = src.parent
    found: "dict[Path, None]" = {}          # (insertion order: the files' order)
    missing: "list[str]" = []
    cut = ""
    try:
        beside = sorted((e.name, Path(e.path)) for e in os.scandir(here) if e.is_file())
    except OSError:
        beside = []
    if uade_named or ext in _s._UADE_EXTS:
        names = {n.lower() for n in uf.companion_sibling_names(src.name)}
        sam = uf.tfx_sample_name(src.name)
        if sam:
            names.add(sam.lower())
        for n, p in beside:
            if n.lower() in names and p != src:
                found[p] = None
        try:
            with open(src, "rb") as fh:
                head = fh.read(uf._EMBEDDED_SCAN)
                body = head
                if head[:4] == b"FORM" and head[8:12] == b"SMUS":
                    body = head + fh.read(xpk._WHOLE_READ_MAX)
        except OSError:
            head = body = b""
        if xpk.xpk_method(head) is not None:
            with contextlib.suppress(Exception):
                body = xpk.unpack_file(src)       # (a packed module: what it names)
        for want in uf.embedded_companions(body):
            same = [p for n, p in beside if n == want] or [
                p for n, p in beside if uf.companion_key(n) == uf.companion_key(want)]
            if same:
                found[same[0]] = None
            else:
                missing.append(want)
        for want, up, stems in uf.companion_dirs(src.name, body):
            d = xpk._find_dir(here, want, up)
            if d is None:
                missing.append(f"{want}/")
                continue
            try:
                files = sorted(Path(e.path) for e in os.scandir(d) if e.is_file())
            except OSError:
                files = []
            if stems is not None:
                files = [f for f in files if f.stem.lower() in stems]
                have = {f.stem.lower() for f in files}
                missing += [f"{want}/{n}" for n in stems if n not in have]
            else:
                total = 0
                kept = []
                for f in files:
                    try:
                        total += f.stat().st_size
                    except OSError:
                        continue
                    if len(kept) >= uf._FOLDER_ALL_MAX_FILES or total > uf._FOLDER_ALL_MAX_BYTES:
                        cut = d.name
                        break
                    kept.append(f)
                files = kept
            for f in files:
                found[f] = None
    if Path(own).suffix.lower() == ".mus" or src.suffix.lower() == ".mus":
        st = _s._sidplayer_str_beside(src)
        if st is not None:
            found[st] = None
    if ext in _PSF_LIB_EXTS or Path(own).suffix.lower() in _PSF_LIB_EXTS:
        todo, seen = [src], {src}
        while todo and len(seen) < 32:
            cur = todo.pop(0)
            for line in _s._psf_tag_lines(cur):
                key, sep, val = line.partition("=")
                if not (sep and _s._PSF_LIB_TAG_RE.match(key.strip()) and val.strip()):
                    continue
                rel = val.strip().replace("\\", "/").strip("/")
                sub, _, base = rel.rpartition("/")
                lib = None
                if sub and ".." not in sub.split("/"):
                    lib = _ci_file(cur.parent / sub, base)
                lib = lib or _ci_file(cur.parent, base)
                if lib is not None and lib.suffix.lower() not in _PSF_LIB_EXTS:
                    continue                    # (a PSF lib is a PSF file)
                if lib is None:
                    missing.append(rel)
                elif lib not in seen:
                    seen.add(lib)
                    found[lib] = None
                    todo.append(lib)
    if Path(own).suffix.lower() == ".mdx" or src.suffix.lower() == ".mdx":
        pdx = _mdx_pdx_name(src)
        if pdx and Path(pdx).suffix.lower() == ".pdx":
            got = _ci_file(here, pdx)
            if got is not None:
                found[got] = None
            else:
                missing.append(pdx)
    if Path(own).suffix.lower() in (".sci", ".rol", ".ksm"):       # (AdLib banks)
        for _n, f in _adlib_banks(src, own):
            found[f] = None
    found.pop(src, None)
    if keep is not None:
        found = {f: None for f in found if keep(f)}
    extra = list(found)[:_SOURCE_MAX_FILES - 1]
    # (Source/ starts at the highest folder a companion sits in: unzipped,
    # the module finds its folders where the player looks)
    root = here
    for f in extra:
        try:
            rel = os.path.relpath(f.parent, root)
        except ValueError:
            continue
        while (rel == ".." or rel.startswith(".." + os.sep)) and root.parent != root:
            root = root.parent              # (a folder named "..x" is no step up)
            rel = os.path.relpath(f.parent, root)
    def member(f: Path, name: str) -> str:
        parts = Path(os.path.relpath(f.parent, root)).parts
        return "/".join([_source_name(p, "folder") for p in parts if p not in (".", "")]
                        + [_source_name(name, f.name)])
    out = [(member(src, own), src)] + [(member(f, f.name), f) for f in extra]
    return out, missing, cut


async def _copy_sources(exp: _Export, track) -> "list[tuple[str, Path]]":
    """Copy the source files into the export, first thing after the
    reference render (the play's copy — an archive member's extraction, a
    share's or collection's cached file — can leave its cache while the
    stems are made).  ``(ZIP member name, copy)``; the ZIP's ``Source/``."""
    d = exp.work / "Source"
    out = []
    try:
        files = await asyncio.to_thread(_source_files, exp, track)
        await asyncio.to_thread(d.mkdir, exist_ok=True)
        seen: "set[str]" = set()
        for name, f in files:
            name = _source_name(name, f.name)
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            dst = d / f"{len(seen):03d}"
            await asyncio.to_thread(shutil.copyfile, f, dst)
            out.append((f"Source/{name}", dst))
    except (OSError, _Fail) as e:
        # (an offline share, an evicted cache copy: the ZIP is made without
        # its source — all of it, never half a set — and says so)
        log.info("export %s: no source file (%s)", exp.id, e)
        await asyncio.to_thread(_rm, d)
        exp.source, exp.source_missing = False, True
        return []
    for _n, dst in out:
        await _wrote(exp, dst)
    exp.source_files = len(out)
    return out


async def _source_hook(exp: _Export, track):
    """``_reference``'s ``on_resolved`` for "Audio and source (ZIP)": copy
    the tune's own files into the export while its resolved copy is held
    (``_tune_source_files``).  A file that can't be read is left out and
    named (``exp.source_lost``); none readable: no ``Source/``."""
    import posixpath

    async def hook(src: Path, ext: str, uade_named: bool) -> None:
        lib_path = str(getattr(track, "path", "") or "")
        own = posixpath.basename(lib_path.split("::")[-1].replace("\\", "/")) or src.name
        # (O5: the tune's companions go to whoever may play it — but never an
        # ordinary audio file without the download role, and, for a tune
        # played from its library folder, never a file in a root the account
        # doesn't see.  A share's or an archive's staged copy holds only what
        # the play staged beside it, from the tune's own place.)
        local = (bool(lib_path) and "::" not in lib_path and "://" not in lib_path
                 and os.path.normpath(str(src)) == os.path.normpath(lib_path))

        def keep(f: Path) -> bool:
            if f.suffix.lower() in _ORDINARY_AUDIO_EXTS and not exp.may_download:
                return False
            return not local or _path_visible(str(f))
        files, missing, cut = await asyncio.to_thread(_tune_source_files, src, own, ext,
                                                      uade_named, keep)
        exp.source_lost = list(missing)
        exp.source_capped = cut
        d = exp.work / "Source"
        await asyncio.to_thread(d.mkdir, exist_ok=True)
        seen: "set[str]" = set()
        for i, (name, f) in enumerate(files):
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            dst = d / f"{i:03d}"
            try:
                await asyncio.to_thread(shutil.copyfile, f, dst)
            except OSError as e:
                log.info("export %s: source file %s not read (%s)", exp.id, name, e)
                exp.source_lost.append(name)
                continue
            exp.sources.append((f"Source/{name}", dst))
            await _wrote(exp, dst)
        exp.source_files = len(exp.sources)
        exp.source = bool(exp.sources)
        if not exp.sources:
            await asyncio.to_thread(shutil.rmtree, d, True)
    return hook


# ── the job ─────────────────────────────────────────────────────────────────

# ── the ZIPs' "About these files.txt" ───────────────────────────────────────

from soniqboom import __url__  # noqa: E402

ABOUT_NAME = "About these files.txt"
# The last line of every text file a ZIP carries: where the files come from.
GENERATED = f"Generated by SoniqBoom · {__url__}"
_ABOUT_COLS = 76
_TOOLS: "dict[tuple, tuple[str, str]]" = {}     # (path, mtime) → (version, its library line)


async def _tool_version(name: str, binary: "str | None") -> "tuple[str, str]":
    """``(version, library line)`` that renderer ``binary`` states
    (``--version``, as Settings → Renderers reads it); ("", "") unknown."""
    if not binary:
        return "", ""
    try:
        st = await asyncio.to_thread(os.stat, binary)
    except OSError:
        return "", ""
    k = (binary, st.st_mtime_ns)
    if k not in _TOOLS:
        from soniqboom.api.admin import probe_renderer, renderer_version
        try:
            runs, text = await probe_renderer(binary)
        except Exception:                               # noqa: BLE001 — a nicety
            runs, text = False, ""
        v, detail = renderer_version(name, text) if runs else ("", "")
        lib = next((m.group(0) for m in (re.search(r"\blib\w+\s+v?\d[\w.\-+]*", ln)
                                           for ln in (detail or text or "").splitlines()) if m), "")
        m = re.search(r"^oplvoices\s+\S+\s+\((\d[\w.]*)\)", text or "", re.M) if runs else None
        if m:
            lib = f"AdPlug {m.group(1)}"          # (oplvoices states the libadplug it uses)
        _TOOLS[k] = (v, lib)
    return _TOOLS[k]


def _sid_settings() -> dict:
    """The SID settings a render is made with (``stream._sid_render_cmd``;
    all of them in its cache key) — taken when the export's render is
    checked, so the About file states those, not a later change."""
    from soniqboom.api import stream as _s
    from soniqboom.core import render_options
    st = _s.settings
    return {"model": (st.sid_model or "auto").lower(), "force": bool(st.sid_model_force),
            "filter": bool(st.sid_filter), "curve": float(getattr(st, "sid_filter_curve", -1.0)),
            "digiboost": bool(st.sid_digiboost), "fade": render_options.sid_fade_s()}


def _named(what: str, version: str, lib: str = "") -> str:
    out = f"{what} {version}".strip() if version else what
    lib = re.sub(r"^v", "", lib.strip())
    return f"{out} ({lib})" if lib and lib.split()[0].lower() != what.lower() else out


def _db(gain: float) -> str:
    import math
    return f"{20 * math.log10(gain):.1f} dB" if 0 < gain < 1.0 else "0 dB"


def _when(t: float) -> str:
    lt = time.localtime(t)
    off = time.strftime("%z", lt)
    off = f"UTC{off[:3]}:{off[3:]}" if len(off) == 5 else "local time"
    return time.strftime("%Y-%m-%d %H:%M", lt) + f" ({off})"


def _length(frames: int, rate: int) -> str:
    secs = frames / float(rate or 1)
    m, s = divmod(secs, 60.0)
    return f"{int(m)}:{s:06.3f} ({frames:,} samples per channel)"


def _sid_rows(track, snap: dict) -> "list[tuple[str, str]]":
    """The About file's SID chip, filter and ending lines of a render made
    with SID settings ``snap`` (``_sid_settings``)."""
    from soniqboom.api import stream as _s
    rows: "list[tuple[str, str]]" = []
    chips = _s.sid_chips(track)
    tune = str(getattr(track, "sid_model", "") or "")
    model, force = snap["model"], snap["force"]
    if model in ("6581", "8580") and force:
        chip = f"MOS {model}, set on the server for every tune"
    elif tune in ("6581", "8580"):
        chip = f"MOS {tune}, as the tune states"
    else:
        # (a tune for either chip, or naming none: libsidplayfp's default model)
        chip = (f"MOS {model if model in ('6581', '8580') else '6581'}, "
                + ("the server's choice" if model in ("6581", "8580") else "sidplayfp's default")
                + (" for a tune that runs on either" if tune else " for a tune that names none"))
    rows.append(("SID chip", chip + (f"; {chips} chips" if chips > 1 else "; 1 chip")))
    curve = snap["curve"]
    rows.append(("SID filter", ("on" if snap["filter"] else "off")
                 + (f", filter curve {curve:g}" if snap["filter"] and 0.0 <= curve <= 1.0
                    else "")))
    if snap["digiboost"]:
        rows.append(("Digi boost", "on (8580 sample playback made louder)"))
    fade = snap["fade"]
    meta = track if isinstance(track, dict) else getattr(track, "__dict__", {})
    # A SID file states no length: it is HVSC's, or the server's default
    # (the track's ``duration`` then holds that default, so it says nothing).
    if meta.get("hvsc_lengths"):
        known = "the tune's length from the HVSC song lengths"
    else:
        known = "the server's default length for a tune with no known length"
    rows.append(("Ending", f"stops at {known}, "
                 + (f"fading out over its last {fade:g} s" if fade > 0 else "no fade")))
    return rows


async def _about_render(exp: _Export, track, ref: _Ref) -> "list[tuple[str, str]]":
    """The render lines: engine(s), chip, ending — what this export used."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    fam, rows = exp.family, []
    if fam == "sid":
        binary = _s._find_renderer(_s.settings.sidplayfp_path, "sidplayfp")
        v, lib = await _tool_version("sidplayfp", binary)
        eng = _named("sidplayfp", v, lib) + ", reSIDfp emulation"
        rows.append(("Engine", f"{eng} — the full mix and every stem"))
        rows += _sid_rows(track, exp.sid_settings or _sid_settings())
    elif fam == "gme":
        from soniqboom.core import gme_render
        lib = gme_render.lib_version()
        rows.append(("Engine", f"{_named('libgme', lib)} — the full mix and every stem"))
        fmt = str(getattr(track, "format", "") or "")
        if fmt:
            rows.append(("Format", fmt))
        rows.append(("Ending", f"fades out over the last {exp.gme_fade_ms / 1000:g} s"
                     if exp.gme_fade_ms > 0 else "no fade"))
    elif fam == "adlib":
        player = await asyncio.to_thread(_s._adlib_player)
        ov, ol = await _tool_version("oplvoices", _v._oplvoices_binary())
        if _s._is_oplvoices(player or ""):
            rows.append(("Engine", f"{_named('oplvoices', ov, ol)} — the full mix"))
        else:
            v, _lib = await _tool_version("adplay", player)
            rows.append(("Engine", f"{_named('adplay', v)} (AdPlug) — the full mix"))
        rows.append(("Stems engine", (_named("oplvoices", ov, ol) if ol
                                      else f"{_named('oplvoices', ov)} (AdPlug)")
                     + " — the same player, "
                     "one OPL channel heard at a time"))
        rows.append(("OPL emulation", "Nuked OPL3"))
        if exp.adlib and exp.adlib.get("rate") != _v.MIX_RATE:
            how = ("SoX (soxr)" if _s._SOXR_OK else "ffmpeg's resampler")
            rows.append(("Resampling", f"from the OPL chip's {exp.adlib['rate']:,} Hz to "
                         f"{_v.MIX_RATE:,} Hz with {how}, dithered to 16 bits"))
    elif fam == "tracker":
        v, lib = await _tool_version("openmpt123", _s._find_renderer(
            getattr(_s.settings, "openmpt123_path", "") or "", "openmpt123"))
        from soniqboom.core import tracker_voices
        rows.append(("Engine", f"{_named('openmpt123', v, lib)} — the full mix"))
        own = tracker_voices.library_version()
        rows.append(("Stems engine", f"{_named('libopenmpt', own)} — the same render, "
                     + ("one instrument heard at a time" if exp.kind == "instruments"
                        else "one channel heard at a time")))
        plan = (exp.tracker or {}).get("plan") or {}
        ctls = dict(plan.get("ctls") or [])
        # (libopenmpt applies it to the Amiga module formats only: said for a MOD)
        amiga = (Path(str(getattr(track, "path", "") or "").split("::")[-1]).suffix.lower()
                 in (".mod", ".m15", ".stk", ".nst") or "protracker" in
                 str(getattr(track, "format", "") or "").lower())
        if amiga and ctls.get("render.resampler.emulate_amiga") in ("1", "true"):
            t = ctls.get("render.resampler.emulate_amiga_type", "auto")
            rows.append(("Amiga resampler", {"auto": "A500 or A1200, by the module's format",
                                             "a500": "A500", "a1200": "A1200"}.get(t, t)))
        rep = int(plan.get("repeat") or 0)
        fade = plan.get("fade") or (0, 0)
        # (openmpt123's --repeat as the render plan sets it: the passes it captures)
        end = "plays once" if rep <= 1 else f"plays {rep} times"
        if fade and fade[1] > 0:
            end += f", then fades out over {fade[1] / float(ref.rate or 1):g} s"
        rows.append(("Ending", end))
    return rows


async def _origin_rows(track, track_id: str) -> "list[tuple[str, str]]":
    """The public collection a tune comes from, for an About file: a "Source"
    row — the collection and the file's place in it — and the file's address
    (``core/tune_provenance``: local data only; [] where it is in none)."""
    try:
        from soniqboom.core.tune_provenance import tune_provenance
        prov = await asyncio.wait_for(tune_provenance(track, track_id), 5.0) or {}
    except Exception:                                   # noqa: BLE001 — a nicety
        return []
    src = prov.get("source") or None
    if not (src and src.get("collection")):
        return []
    rows = [("Source", ", ".join(x for x in (src.get("collection"), src.get("path")) if x))]
    if src.get("url") and re.match(r"https?://", str(src["url"])):
        rows.append(("", str(src["url"])))
    return rows


def _about_text(exp: _Export, track, ref: _Ref, render: "list[tuple[str, str]]",
                sources: "list[tuple[str, Path]]", made: float,
                origin: "list[tuple[str, str]]" = ()) -> str:
    """The text of the ZIP's ``ABOUT_NAME``: CRLF lines (it opens in any
    editor, Notepad included)."""
    from soniqboom import __version__
    from soniqboom.api import stream as _s
    title = str(getattr(track, "title", "") or "").strip() or Path(
        str(getattr(track, "path", "") or "")).stem
    artist = str(getattr(track, "artist", "") or "").strip()
    lines = ["About these files", "=================", ""]
    rows = []
    if artist and artist not in ("<?>", "?"):
        rows.append(("Artist", artist))
    rows.append(("Title", title))
    count = _s._tune_count(track)
    if exp.wire is not None and count > 1:
        start = getattr(track, "start_subsong", None) or 1
        rows.append(("Tune", f"{_s.sid_wire_tune(int(exp.wire), start, count)} of {count}"))
    if sources:
        rows.append(("Source file" + ("s" if len(sources) > 1 else ""),
                     ", ".join(n for n, _p in sources)))
    elif exp.source_missing:
        rows.append(("Source file", "not included — it couldn't be read when this ZIP was made"))
    rows += list(origin)
    rows.append(("Made", f"{_when(made)} by SoniqBoom {__version__}"))
    depth = "24-bit (from the engine's 32-bit float output)" if ref.float_src else "16-bit"
    width = (f"{exp.width} % (100 % is the render as it is)" if ref.channels == 2
             else "— (a mono render)")
    render = render + [
        ("Sample rate", f"{ref.rate:,} Hz"),
        ("Bit depth", f"{depth}, FLAC"),
        ("Channels", "stereo" if ref.channels == 2 else "mono"),
        ("Length", _length(ref.frames, ref.rate)),
        ("Render gain", _db(ref.gain) + (" (the render peaks above full scale: every file "
                                         "is lowered by the same amount)" if ref.gain < 1.0
                                         else "")),
        ("Stereo width", width),
    ]
    w = max(len(k) for k, _v in rows + render) + 2

    def block(rs):
        # (wrapped: Notepad doesn't wrap long lines unless asked to)
        out = []
        for k, v in rs:
            out += textwrap.wrap(_plain(v), _ABOUT_COLS, initial_indent=f"{k + ':':<{w}}",
                                 subsequent_indent=" " * w, break_on_hyphens=False,
                                 break_long_words=False) or [k + ":"]
        return out
    lines += block(rows) + ["", "How it was rendered", "-------------------"]
    lines += block(render)
    unit = ("instrument" if exp.kind == "instruments" else
            "channel" if exp.family == "tracker" else "voice")
    if exp.kind == "instruments" and exp.inst_kind == "sample":
        unit = "sample"
    # (a tracker's words: its channels — or its instruments, the ZIP of them)
    lines += ["", "The files", "---------", "00 Full mix.flac",
              f"    The whole tune, every {unit} heard."]
    stems = [n for n, *_ in exp.files if n not in ("00 Full mix.flac",) and not
             n.startswith(("Source/", "Samples/"))]
    quiet = sorted(exp.silent) if exp.kind == "stems" else []
    if stems:
        lines += _para(f"One file per {unit}"
                       + (" heard" if exp.kind == "instruments" or quiet else "")
                       + f", that {unit} alone with every other one muted:")
        lines += [f"    {_plain(n)}" for n in stems]
    if quiet:
        # (a voice that adds nothing: no file — the others keep their numbers)
        plural = unit + ("s" if len(quiet) > 1 else "")
        why = ("alone, it gives" if len(quiet) == 1 else "each one alone gives")
        why = (f"{why} exactly what the chip gives with every voice muted"
               if exp.family in ("sid", "adlib", "gme") else
               ("alone, it is" if len(quiet) == 1 else "each one alone is") + " digital silence")
        lines += _para(f"Left out — silent all through this tune ({len(quiet)} {plural}: {why}; "
                       f"the other files keep their numbers):")
        nw = max(2, len(str(len(exp.names))))
        lines += [f"    {v + 1:0{nw}d} {_plain(exp.names[v])}" for v in quiet]
    if exp.kind == "instruments":
        gone = exp.left_out()
        if gone:
            unplayed = exp.inst_filled is None and any(i not in exp.inst for i in gone)
            lines += _para(f"Left out — never heard in this tune ({len(gone)}"
                           + ("; a named slot the tune never plays may hold only text"
                              if unplayed else "") + "):")
            lines += [f"    {i + 1:0{exp.inst_width}d} {_plain(exp.names[i])}" for i in gone]
    if exp.samples:
        n, k = exp.sample_wavs, exp.samples_unsaved
        said = (f"The module's own samples, decoded from it (a packed sample is unpacked), "
                f"not rendered: one WAV per sample ({n} in all), at its own bit depth, "
                f"channels and middle-C rate, its loops marked in the file. The stems are "
                f"renders of the tune; these are the sounds it is made of: every sample that "
                f"holds data, whether this tune plays it or not." if n else
                "None of the module's samples could be saved." if k else
                "None of the module's samples holds sample data.")
        if n and k:
            said += f" {k} more couldn't be saved."
        lines += ["Samples/"] + textwrap.wrap(_plain(
            said + f" {SAMPLES_LIST} gives each sample's number, its name in the module and "
                   "its file name (a module's sample names don't always make usable file "
                   "names)" + (", and why one wasn't saved." if k else ".")),
            _ABOUT_COLS, initial_indent="    ", subsequent_indent="    ",
            break_on_hyphens=False, break_long_words=False)
    elif exp.samples_why:
        lines += _para(f"Samples/ isn't included: {exp.samples_why}.")
    if sources:
        lines += ["Source/",
                  "    The tune's file" + ("s" if len(sources) > 1 else "")
                  + " as the library stores " + ("them" if len(sources) > 1 else "it")
                  + ", byte for byte."]
    lines += ["", "How the stems relate to the full mix", "------------------------------------"]
    if exp.family == "tracker":
        lines += _para("Played together, the stems add up to the full mix, to within rounding.")
    elif exp.family in ("sid", "gme"):
        lines += _para("The stems are close to the full mix but don't add up to it exactly: "
                       "the sound chip's filter and output stage don't simply add its voices "
                       "together.")
    elif exp.family == "adlib":
        lines += _para("Played together, the stems equal the full mix, apart from the dither "
                       "each file gets." if exp.adlib and exp.adlib.get("rate") != 44100 else
                       "Played together, the stems add up to the full mix, to within rounding.")
    lines += [""] + _para(f"Every file is exactly as long as the full mix, sample for sample "
                          f"({ref.frames:,} samples), and starts at the same moment: placed at "
                          "the same start in an audio editor, they line up.")
    return "\r\n".join(lines + ["", GENERATED]) + "\r\n"


def _para(text: str, indent: int = 0) -> "list[str]":
    """``text`` wrapped at ``_ABOUT_COLS``, the indent counted in."""
    pad = " " * indent
    return textwrap.wrap(_plain(text), _ABOUT_COLS, initial_indent=pad, subsequent_indent=pad,
                         break_on_hyphens=False, break_long_words=False)


def _plain(s: str) -> str:
    """A name as one line of text: no control characters (a CR / LF in a
    module's name would break the lines)."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or "")).strip()


async def _write_about(exp: _Export, track, ref: _Ref,
                       sources: "list[tuple[str, Path]]") -> Path:
    render = await _about_render(exp, track, ref)
    text = _about_text(exp, track, ref, render, sources, time.time(),
                       await _origin_rows(track, exp.track_id))
    out = exp.work / "about.txt"
    await asyncio.to_thread(out.write_bytes, b"\xef\xbb\xbf" + text.encode("utf-8"))
    await _wrote(exp, out)
    return out


# ── a tracker's Samples/ ────────────────────────────────────────────────────

SAMPLES_LIST = "Samples/Samples.txt"
_SAMPLES_ROOM = 64 << 10      # (kept under the export's limit for Samples.txt and the About file)


def _samples_budget(module_size: int) -> int:
    """The most a module's Samples/ may hold in all: a sample never makes
    more frames than its stored bytes can (``tracker_samples``: IT's
    compression, a bit a sample at best — 16 times the bytes), but a
    crafted module can name the same data in every slot: it stops here."""
    return 16 * module_size + (16 << 20)


def _samples_text(slots: list, names: "list[str]", files: "dict[int, str]",
                  why: "dict[int, str]", width: int) -> str:
    """``Samples.txt``: one block per slot that holds data or a name, in
    the module's order (CRLF lines)."""
    from soniqboom.core import tracker_samples as ts
    lines = ["The samples of this module", "==========================", ""]
    lines += _para("Each sample as the module holds it (a packed one unpacked), not "
                   "rendered: its own bit depth and channels, at its middle-C (C-5) rate, "
                   "its loops marked in the "
                   "WAV (a \"smpl\" chunk). A sample's name in the module doesn't always "
                   "make a usable file name, so the files are numbered:") + [""]
    for s in slots:
        name = _plain(names[s.number - 1] if s.number - 1 < len(names) else "")
        if not (s.frames or name or s.synth):
            continue                                       # (an empty slot)
        lines.append(f"Sample #{s.number} : " + (f"\"{name}\"" if name else "(no name)"))
        if s.number in files:
            lines.append(f"Filename: {files[s.number]}")
            lines.append(f"Format:   {ts.describe(s)}")
        elif s.number in why:
            lines.append(f"Filename: (not saved: {why[s.number]})")
        else:
            lines.append("Filename: (no sample data"
                         + (f": {s.synth})" if s.synth else ")"))
        lines.append("")
    return "\r\n".join(lines + [GENERATED]) + "\r\n"


async def _samples(exp: _Export) -> None:
    """A tracker ZIP's ``Samples/`` (``exp.samples``), or why there is none
    (``exp.samples_why``) — never a failed export: each sample is decoded
    on its own (off the event loop; a cancel lands between two), written,
    counted toward the export's size; a folder that can't be made (the
    disk full, say) is left out whole."""
    before = exp.written
    try:
        await _samples_made(exp)
    except Exception:                                      # noqa: BLE001 (_Fail included)
        log.warning("export %s: the Samples folder failed", exp.id, exc_info=True)
        await asyncio.to_thread(shutil.rmtree, exp.work / "samples", True)
        exp.written = before
        exp.samples, exp.sample_wavs, exp.samples_unsaved = [], 0, 0
        exp.samples_why = "the samples couldn't be written"


async def _samples_made(exp: _Export) -> None:
    from soniqboom.core import openmpt_vu
    from soniqboom.core import tracker_samples as ts
    data = exp.tracker.get("data") if exp.tracker else None
    if not data:
        exp.samples_why = "the module's data wasn't at hand"
        return

    def _read():
        meta = openmpt_vu.sample_slots(data)
        if meta is None:
            raise ts.Unsupported("libopenmpt couldn't list the module's samples")
        slots = ts.read_samples(data, meta["type"])
        if len(slots) != len(meta["names"]):
            raise ts.Unsupported(f"the sample reader finds {len(slots)} samples where the "
                                 f"player finds {len(meta['names'])}")
        return slots, meta["names"]
    try:
        slots, names = await asyncio.to_thread(_read)
    except ts.Unsupported as e:
        exp.samples_why = str(e)
        return
    except Exception:                                      # noqa: BLE001
        log.warning("export %s: reading the samples failed", exp.id, exc_info=True)
        exp.samples_why = "the module's samples couldn't be read"
        return
    width = max(2, len(str(len(slots))))
    folder = exp.work / "samples"
    await asyncio.to_thread(folder.mkdir, exist_ok=True)
    budget = _samples_budget(len(data))
    room = _SAMPLES_ROOM + 256 * len(slots)                 # (Samples.txt, the About file)
    planned = sum(s.nbytes for s in slots if s.frames and not s.problem
                  and s.nbytes <= ts.MAX_SAMPLE_BYTES)
    free = await asyncio.to_thread(lambda: shutil.disk_usage(folder).free)
    roomy = min(planned, budget) + _FREE_MARGIN <= free
    files: "dict[int, str]" = {}
    why: "dict[int, str]" = {}
    used = 0
    members: "list[tuple[str, Path]]" = []
    for s in slots:
        if not s.frames:
            continue
        if s.problem:
            why[s.number] = s.problem
            continue
        size = s.nbytes
        if size > ts.MAX_SAMPLE_BYTES:
            why[s.number] = "larger than 64 MiB"
            continue
        if not roomy:
            why[s.number] = "not enough free space on the server"
            continue
        if used + size > budget:
            why[s.number] = "the size limit of this ZIP's Samples folder was reached"
            continue
        if exp.written + size + room > _MAX_BYTES:
            why[s.number] = "the size limit of this export was reached"
            continue
        fname = f"sample{s.number:0{width}d}.wav"
        out = folder / fname

        def _write(s=s, out=out) -> None:
            pcm = s.decode()
            with open(out, "wb") as fh:
                fh.write(ts.wav_header(s))
                fh.write(pcm)
                fh.write(ts.wav_trailer(s))
        try:
            await asyncio.to_thread(_write)
        except ValueError as e:                            # (the reader's own reason)
            why[s.number] = str(e)
            await asyncio.to_thread(out.unlink, missing_ok=True)
            continue
        except Exception:                                  # noqa: BLE001
            log.warning("export %s: sample %d failed", exp.id, s.number, exc_info=True)
            why[s.number] = "it couldn't be written"
            await asyncio.to_thread(out.unlink, missing_ok=True)
            continue
        used += size
        await _wrote(exp, out)
        files[s.number] = fname
        members.append((f"Samples/{fname}", out))
    if not members and not any(n.strip() for n in names) and not any(s.synth for s in slots):
        exp.samples_why = "the module has no samples"
        return
    text = _samples_text(slots, names, files, why, width)
    lst = folder / "Samples.txt"
    await asyncio.to_thread(lst.write_bytes, b"\xef\xbb\xbf" + text.encode("utf-8"))
    await _wrote(exp, lst)
    exp.samples = members + [(SAMPLES_LIST, lst)]
    exp.sample_wavs = len(members)
    exp.samples_unsaved = len(why)


# ── N1 / N2: the About file of "Audio and source" and of several tunes ─────

def _block(rows: "list[tuple[str, str]]", w: int, indent: int = 0) -> "list[str]":
    """Labelled lines, wrapped at ``_ABOUT_COLS`` (a value's words never split)."""
    pad = " " * indent
    out: "list[str]" = []
    for k, v in rows:
        # (a row without a label goes on under the one before: an address)
        out += textwrap.wrap(_plain(v), _ABOUT_COLS,
                             initial_indent=f"{pad}{k + ':':<{w}}" if k else pad + " " * w,
                             subsequent_indent=pad + " " * w, break_on_hyphens=False,
                             break_long_words=False) or [pad + k + ":"]
    return out


def _tune_rows(track, wire) -> "list[tuple[str, str]]":
    """Artist, Title and Tune ("2 of 5") lines of a tune."""
    from soniqboom.api import stream as _s
    title = str(getattr(track, "title", "") or "").strip() or Path(
        str(getattr(track, "path", "") or "").split("::")[-1]).stem
    artist = str(getattr(track, "artist", "") or "").strip()
    rows = []
    if artist and artist not in ("<?>", "?"):
        rows.append(("Artist", artist))
    rows.append(("Title", title))
    count = _s._tune_count(track)
    if wire is not None and count > 1:
        start = getattr(track, "start_subsong", None) or 1
        rows.append(("Tune", f"{_s.sid_wire_tune(int(wire), start, count)} of {count}"))
    return rows


def _audio_rows(ref: _Ref, width: int, *, one: bool = True) -> "list[tuple[str, str]]":
    depth = "24-bit (from the engine's 32-bit float output)" if ref.float_src else "16-bit"
    return [
        ("Sample rate", f"{ref.rate:,} Hz"),
        ("Bit depth", f"{depth}, FLAC"),
        ("Channels", "stereo" if ref.channels == 2 else "mono"),
        ("Length", _length(ref.frames, ref.rate)),
        ("Render gain", _db(ref.gain) + (
            (" (the render peaks above full scale: it is lowered by that much)" if one
             else " (the render peaks above full scale)") if ref.gain < 1.0 else "")),
    ] + ([("Stereo width", f"{width} % (100 % is the render as it is)" if ref.channels == 2
           else "— (a mono render)")] if one else [])


async def _engine_rows(exp: _Export, track_id: str, track) -> "list[tuple[str, str]]":
    """The engine that made a tune's render, as installed now ("uade123
    3.05"; ``admin.renderer_label`` of ``stream.renderer_key_for``), and for
    a C64 SID the chip, filter and ending."""
    from soniqboom.api import stream as _s
    rows: "list[tuple[str, str]]" = []
    try:
        from soniqboom.core.store import get_store
        row = get_store().get_track(track_id) or track.model_dump()
        key = await asyncio.to_thread(_s.renderer_key_for, row)
    except Exception:                                   # noqa: BLE001 — a nicety
        key = None
    if key:
        cache = exp.__dict__.setdefault("_labels", {})
        if key not in cache:
            from soniqboom.api.admin import renderer_label
            try:
                cache[key] = await renderer_label(key) or key
            except Exception:                           # noqa: BLE001
                cache[key] = key
        rows.append(("Engine", cache[key]))
    if exp.ref_ft == "sid":
        rows += _sid_rows(track, _sid_settings())
    return rows


def _about_source_text(exp: _Export, track, ref: _Ref, engine: "list[tuple[str, str]]",
                       sizes: "list[tuple[str, int]]", made: float,
                       origin: "list[tuple[str, str]]" = ()) -> str:
    """The About file of "Audio and source (ZIP)" (``kind=source``)."""
    from soniqboom import __version__
    rows = (_tune_rows(track, exp.wire) + list(origin)
            + [("Made", f"{_when(made)} by SoniqBoom {__version__}")])
    render = engine + _audio_rows(ref, exp.width)
    w = max(len(k) for k, _v in rows + render) + 2
    lines = ["About these files", "=================", ""] + _block(rows, w)
    lines += ["", "How it was rendered", "-------------------"] + _block(render, w)
    lines += ["", "The files", "---------", _plain(exp.filename[:-4] + ".flac"),
              "    The tune as SoniqBoom plays it, at the stereo width above."]
    if sizes:
        n = len(sizes)
        lines += ["Source/"] + _para(
            ("The tune's own file" if n == 1 else f"The tune's own {n} files")
            + " as the library stores " + ("it" if n == 1 else "them")
            + ", byte for byte, in " + ("its folder" if n == 1 else "their folders")
            + " as they sit beside each other:", indent=4)
        lines += [f"    {_plain(name[len('Source/'):])} ({size:,} bytes)" for name, size in sizes]
    if exp.source_lost:
        lines += _para(("The source couldn't be read, so it isn't included: " if not sizes
                        else "Not included — couldn't be read when this ZIP was made: ")
                       + ", ".join(_plain(n) for n in exp.source_lost) + ".")
    if exp.source_capped:
        lines += _para(f"{exp.source_capped}/ is a shared folder: only its first files "
                       "are included (at most 200 files, 4 MB in all).")
    return "\r\n".join(lines + ["", GENERATED]) + "\r\n"


_FETCH_LIMIT = ("Too many tunes are being fetched from online collections right now — "
                "try again in a few minutes.")
# What "Left out" says of a row (N6) — and the one-reason text of a job
# that saved none (``_none_saved``).
_WHY = {
    "rendered": "not a tune the server renders (an ordinary audio file)",
    "offline": "its share is offline",
    "fetch": "not on this server yet, and too many tunes are being fetched from online "
             "collections right now",
    "unplayable": "it can’t be played (marked so in the library)",
    "size": "the ZIP reached its size limit",
}
_WHY_ALL = {
    "rendered": "they aren’t tunes the server renders (ordinary audio files)",
    "offline": "their shares are offline",
    "fetch": "they aren’t on this server yet, and too many tunes are being fetched from "
             "online collections right now",
    "unplayable": "they can’t be played",
    "failed": "the renders failed",
}


def _none_saved(reasons: "list[str]") -> str:
    kinds = {r for r in reasons}
    if len(kinds) == 1 and next(iter(kinds)) in _WHY_ALL:
        return f"None of these tunes could be saved: {_WHY_ALL[next(iter(kinds))]}."
    return "None of these tunes could be saved."


def _about_tunes_text(exp: _Export, made: float) -> str:
    """The About file of several tunes in one ZIP (``kind=tunes``): a
    header, one block per FLAC in ZIP order, and the rows left out."""
    from soniqboom import __version__
    saved = [t for t in exp.tunes if t.get("file")]
    head = [("Tunes", f"{len(saved)}, one FLAC file each"),
            ("Stereo width", f"{exp.width} % (100 % is the render as it is; a mono render "
                             "stays mono)"),
            ("Made", f"{_when(made)} by SoniqBoom {__version__}")]
    lines = ["About these files", "=================", ""] + _block(head, 14)
    lines += [""] + _para("Every file is a tune as SoniqBoom plays it: its render, at the "
                          "stereo width above.")
    for t in saved:
        lines += ["", _plain(t["file"]), "-" * min(_ABOUT_COLS, len(_plain(t["file"])))]
        rows = t["rows"]
        lines += _block(rows, max(len(k) for k, _v in rows) + 2)
    if exp.left:
        lines += ["", "Left out", "--------"]
        for _pos, title, kind, detail in sorted(exp.left, key=lambda x: x[0]):
            why = _WHY.get(kind) or f"the render failed: {detail}"
            lines += textwrap.wrap(f"{_plain(title)} — {_plain(why)}", _ABOUT_COLS,
                                   subsequent_indent="    ", break_on_hyphens=False,
                                   break_long_words=False)
    return "\r\n".join(lines + ["", GENERATED]) + "\r\n"


async def _write_text(exp: _Export, text: str) -> Path:
    out = exp.work / "about.txt"
    await asyncio.to_thread(out.write_bytes, b"\xef\xbb\xbf" + text.encode("utf-8"))
    await _wrote(exp, out)
    return out


def _tags(track, extra: str = "") -> dict:
    title = str(getattr(track, "title", "") or "")
    return {"title": f"{title} ({extra})" if extra and title else (title or extra),
            "artist": str(getattr(track, "artist", "") or ""),
            "album": str(getattr(track, "album", "") or ""),
            "date": str(getattr(track, "year", "") or ""),
            "comment": "Rendered by SoniqBoom"}


def _estimate(exp: _Export, ref: _Ref, outputs: int) -> int:
    """An upper bound of the disk the export needs: its PCM at the FLAC's
    depth, and for stems the raw renders of those made at once (32-bit
    float stereo at most)."""
    from soniqboom.api import stream as _s
    depth = 3 if ref.float_src else 2
    size = outputs * ref.frames * max(ref.channels, 2) * depth
    if exp.kind == "midi":
        return 1 << 20
    if exp.kind == "logic":
        # (every voice's PCM once as it is made, once in the project of the
        # voices — the Sampler instruments play its files — and once more as
        # the note files of the project of the notes; and the mix)
        size = (3 * max(0, outputs - 1) + 2) * ref.frames * 2 * depth
    if exp.kind not in ("audio", "source", "tunes"):
        size += min(outputs, max(1, _s._BG_SLOTS - 1)) * ref.frames * 8
        if exp.family in ("sid", "adlib", "gme") and exp.kind in ("stems", "stem", "logic"):
            size += ref.frames * 8                  # (the all-muted render: _adds_nothing)
    return size


_PRIME_WAIT_S = 300.0             # the longest a tune's voices are waited for


def _primer(exp: _Export, track, fam: str):
    """``_reference``'s ``on_rendered`` for a tune with voices that isn't
    playing: the voice mixer is told what a play of it tells it — the render,
    the file it was made from (``voices.note_voice_source`` /
    ``note_chip_vu_wanted``, as ``stream`` calls them when it serves the
    tune) — unless a play has told it meanwhile.  The file's archive pin
    stays held for the job."""
    async def hook(key: str, file: Path, ext: str, pin) -> bool:
        from soniqboom.api import stream as _s
        from soniqboom.api import voices as _v
        from soniqboom.core.data import get_track
        # (a rip of several tunes asked for without one: the render's probe
        # may have found which tune it starts with only now)
        now = await get_track(exp.track_id)
        if now is not None:
            exp.idx = _s.tune_index(exp.track_id, now, exp.wire)
        have = _v._SOURCES.get((exp.track_id, exp.idx))
        if have is not None and have.get("cache_key") == key:
            return True                   # (a play has noted it meanwhile: the pin is still the job's)
        if fam == "sid":
            _v.note_voice_source("sid", exp.track_id, exp.idx, key, file, pin,
                                 duration=_s._sid_target_seconds(track, exp.idx))
        elif fam == "tracker":
            _v.note_voice_source("tracker", exp.track_id, exp.idx, key, file, pin)
        else:
            _v.note_chip_vu_wanted("imf" if fam == "adlib" and ext == ".imf" else fam,
                                   exp.track_id, exp.idx, key, file, pin)
        return True
    return hook


async def _primed(exp: _Export, track, fam: str) -> None:
    """The voices of the tune ``_primer`` noted, read as the Voices tab reads
    them (a console chiptune's and an AdLib tune's by their per-voice pass:
    asked for and waited for).  A tune whose voices can't be mixed here: a
    Logic project of its full mix; any other kind fails, saying so."""
    from soniqboom.api import voices as _v
    src = _v._SOURCES.get((exp.track_id, exp.idx))
    info: dict = {}
    end = time.monotonic() + _PRIME_WAIT_S
    while src is not None:
        # (read only: no mix run is started for a tune nobody listens to)
        info = await _v.voices_info(track, exp.track_id, exp.idx, runs=False)
        if not info.get("pending") or time.monotonic() > end:
            break
        await asyncio.sleep(1.0)
    names = list(info.get("voices") or []) if info.get("mute") else []
    if names:
        exp.src, exp.family, exp.names = dict(src), fam, names
    elif exp.kind != "logic":
        raise _Fail("The voices are still being read — try again shortly."
                    if info.get("pending") else "Voice mixing is not available for this tune.")
    if exp.kind == "stem":
        if exp.voice is None or exp.voice >= len(exp.names):
            raise _Fail("No such voice.")
        exp.filename = f"{exp.base} - {_clean(exp.names[exp.voice], 80)}.flac"


async def _run(exp: _Export, track) -> None:
    from soniqboom.api import stream as _s
    from soniqboom.core import conversion_cache as cc
    try:
        exp.state = "rendering"
        n_out = len(exp.names) + 1 if exp.kind == "stems" else (
            2 if exp.kind == "instruments" else 1)
        if exp.kind == "logic":
            # (a stem per voice, then the project; a tune without voices: the project)
            n_out = len(exp.names) + 1 if exp.family else 1
        exp.parts = [0.0] * (n_out + 1)            # (+ the reference)
        prime = exp.prime
        hooked = exp.kind == "source" or (exp.kind == "logic" and exp.family is None
                                          and not prime)
        if exp.kind == "midi" and exp.gm:
            key = await _reference(exp, track, on_resolved=_gm_hook(exp))
        elif prime:
            # A tune with voices that no play has told the voice mixer of:
            # rendered here as a play renders it, noted as its source, its
            # voices read — then the export goes on as for a tune that plays.
            # (a Logic project's Source/ is copied while the tune's file is held,
            # as for a tune without voices: whether its voices can be mixed is
            # known only afterwards)
            key = await _reference(
                exp, track, on_rendered=_primer(exp, track, prime),
                on_resolved=await _source_hook(exp, track) if exp.kind == "logic" else None)
            await _primed(exp, track, prime)
            n_out = len(exp.names) + 1 if exp.kind == "stems" else (
                2 if exp.kind == "instruments" else 1)
            if exp.kind == "logic":
                n_out = len(exp.names) + 1 if exp.family else 1
            exp.parts = [0.0] * (n_out + 1)
        else:
            key = (await _reference(exp, track, on_resolved=await _source_hook(exp, track))
                   if hooked else await _reference(exp, track))
        if exp.kind not in ("instruments", "instrument"):
            exp.parts[0] = 1.0                     # (instruments: once they are known)
        async with cc.open_cached_audio(key) as wav:
            if wav is None:
                raise _Fail("The render left the cache — try again.")
            info = await asyncio.to_thread(_wav_info, Path(wav))
            if info is None or info[5] <= 0:
                raise _Fail("The render could not be read.")
            gain = await asyncio.to_thread(_s.render_gain, wav)
            ref = _Ref(Path(wav), info, gain)
            if exp.src is not None and exp.src.get("cache_key") != key:
                raise _Fail("The render settings changed — play the tune again.")
            if exp.family == "sid":
                exp.sid_settings = _sid_settings()
            sources = (await _copy_sources(exp, track)
                       if exp.kind in ("stems", "instruments")
                       or (exp.kind == "logic" and exp.family and not prime) else [])
            if exp.kind == "instruments":
                await _instrument_prepare(exp, ref)
                n_out = len(exp.inst) + 1
                # (files_total fixed here: an instrument found silent ends
                # its part without a file)
                exp.parts = [1.0] + [0.0] * n_out
            elif exp.kind == "instrument":
                i = exp.instrument
                await _instrument_prepare(exp, ref)
                if i is None or not 0 <= i < len(exp.names):
                    raise _Fail("This module has no such instrument.")
                label = instrument_label(exp, i)
                exp.filename = f"{exp.base} - {_clean(label, 90)}.flac"
                if i not in exp.inst:
                    raise _Fail(f"“{label}” is never heard in this tune.")
                exp.inst = [i]
                exp.parts = [1.0, 0.0]
            exp.estimate = _estimate(exp, ref, n_out)
            free = await asyncio.to_thread(lambda: shutil.disk_usage(exp.work).free)
            # (the other exports under way may still need theirs)
            others = sum(e.reserve for e in _EXPORTS.values() if e is not exp and e.running)
            if exp.estimate + others + _FREE_MARGIN > free:
                raise _Fail(f"Not enough free space on the server for this "
                            f"(up to {exp.estimate / 2**30:.1f} GB).")
            exp.reserve = exp.estimate
            if exp.kind in ("logic", "midi"):
                from soniqboom.api import export_daw
                await export_daw.run(exp, track, ref, sources)
            if exp.kind in ("audio", "stems", "instruments", "source"):
                out = exp.work / "mix.flac"
                async with _export_sem():
                    await _encode(exp, ["-i", str(ref.wav)], out, float_src=ref.float_src,
                                  channels=ref.channels, frames=ref.frames, gain=gain,
                                  tags=_tags(track))
                exp.parts[1] = 1.0
                await _wrote(exp, out)
                await _finish_file(exp, (exp.filename if exp.kind == "audio"
                                         else f"{exp.base}.flac" if exp.kind == "source"
                                         else "00 Full mix.flac"), out)
            if exp.kind == "source":
                # (the FLAC, then what the files are, then Source/)
                engine = await _engine_rows(exp, exp.track_id, track)
                sizes = [(n, (await asyncio.to_thread(p.stat)).st_size) for n, p in exp.sources]
                text = _about_source_text(exp, track, ref, engine, sizes, time.time(),
                                          await _origin_rows(track, exp.track_id))
                await _finish_file(exp, ABOUT_NAME, await _write_text(exp, text))
                for name, dst in exp.sources:
                    await _finish_file(exp, name, dst)
            elif exp.kind not in ("audio", "logic", "midi"):
                await _stems(exp, track, ref)
            if exp.kind == "instruments" and len(exp.silent) >= len(exp.inst):
                raise _Fail(_NO_INSTRUMENT)
            if exp.kind == "instrument" and exp.silent:
                raise _Fail(f"“{instrument_label(exp, exp.instrument)}” is never heard "
                            "in this tune.")
            if exp.kind == "stem" and exp.silent:
                raise _Fail(f"“{_plain(exp.names[exp.voice])}” is silent all through "
                            "this tune.")
            if exp.kind in ("stems", "instruments") and exp.tracker is not None:
                await _samples(exp)
            if exp.kind in ("stems", "instruments"):
                # (beside the mix, before Samples/ and Source/: what the files are)
                await _finish_file(exp, ABOUT_NAME, await _write_about(exp, track, ref, sources))
            for name, dst in exp.samples:
                await _finish_file(exp, name, dst)
            for name, dst in sources:
                await _finish_file(exp, name, dst)
        exp.state = "done"
    except asyncio.CancelledError:
        if exp.state != "cancelled":
            exp.state, exp.error = "cancelled", "cancelled"
        _drop_files(exp)
        raise
    except _Fail as e:
        exp.state, exp.error = "error", str(e)
        _drop_files(exp)
    except HTTPException as e:
        exp.state, exp.error = "error", str(e.detail)
        _drop_files(exp)
    except Exception as e:                              # noqa: BLE001
        log.warning("export %s of %s failed", exp.id, exp.track_id, exc_info=True)
        exp.state, exp.error = "error", f"The export failed ({type(e).__name__})."
        _drop_files(exp)
    finally:
        exp.ended = time.monotonic()
        exp.made = time.time()
        exp.reserve = 0
        pin, exp.pin = exp.pin, None
        if pin:
            with contextlib.suppress(Exception):
                from soniqboom.api import stream as _st
                _st._zip_unpin(pin)
        tmp, exp.cleanup_tmp = exp.cleanup_tmp, None
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()


# ── several tunes in one ZIP (``kind=tunes``) ────────────────────────────────

def _tune_title(track, wire) -> str:
    """A tune's title as its row shows it ("Title (tune 2)")."""
    from soniqboom.api import stream as _s
    title = str(getattr(track, "title", "") or "").strip() or Path(
        str(getattr(track, "path", "") or "").split("::")[-1]).stem
    count = _s._tune_count(track)
    if wire is not None and count > 1:
        start = getattr(track, "start_subsong", None) or 1
        title += f" (tune {_s.sid_wire_tune(int(wire), start, count)})"
    return title


def _who(track) -> str:
    a = str(getattr(track, "artist", "") or "").strip()
    return "" if a in ("<?>", "?") else a


def _tunes_name(tracks: list) -> str:
    """The ZIP's name (and its folder's) for these tunes: "Album artist -
    Album" when they share the album (and its artist), "Artist - k tunes"
    when they share the artist, else "k tunes"."""
    k = len(tracks)
    n = f"{k} tune" + ("" if k == 1 else "s")
    albums = {str(getattr(t, "album", "") or "").strip() for t in tracks}
    owners = {(str(getattr(t, "album_artist", "") or "").strip() or _who(t)) for t in tracks}
    if len(albums) == 1 and "" not in albums and len(owners) == 1:
        owner, album = next(iter(owners)), next(iter(albums))
        return _clean(f"{owner} - {album}" if owner else album)
    artists = {_who(t) for t in tracks}
    if len(artists) == 1 and "" not in artists:
        return _clean(f"{next(iter(artists))} - {n}")
    return _clean(n)


def _tune_kind(track, track_id: str) -> str:
    """Why a tune can't go in a ZIP of several ("rendered", "offline",
    "fetch", "unplayable"), or "" when it can — the one rule for the
    request, About's "Left out" and the job."""
    from soniqboom.api import stream as _s
    from soniqboom.core import availability, catalogue
    path = str(getattr(track, "path", "") or "")
    ext, uade_named = _s._render_ident(path, track)
    dreamcast = ext == ".dsf" and str(getattr(track, "format", "") or "").upper().startswith(
        "DSF (DREAMCAST")
    if not (_s._is_rendered_ext(ext, uade_named) or dreamcast):
        return "rendered"
    if availability.offline_kinds([track_id]):
        return "offline"
    if (catalogue.is_catalogue_path(path) and not catalogue.is_cached(path)
            and not catalogue.permit_play(path)):
        return "fetch"                  # (it is fetched like a play's: the download limit is reached)
    if getattr(track, "defect", None) in ("corrupt", "empty", "unplayable"):
        return "unplayable"
    return ""


async def _run_tunes(exp: _Export) -> None:
    """Each savable tune's Save audio FLAC, one after the other (a tune in
    the conversion cache costs only its encode), then the ZIP's About file.
    A tune that fails is left out with its reason; one that would pass the
    size limit or the free space stops the job (it and the rest are left
    out) and the ZIP made so far ships.  Fails only when no tune is saved."""
    from soniqboom.api import stream as _s
    from soniqboom.core import conversion_cache as cc
    try:
        exp.state = "rendering"
        full = False
        for t in exp.tunes:
            track = t["track"]
            if full:
                exp.left.append((t["pos"], t["title"], "size", ""))
                exp.tunes_done += 1
                continue
            exp.current_title = t["title"]
            try:
                key = await _reference(exp, track, at=(t["id"], t["wire"], t["idx"]))
                async with cc.open_cached_audio(key) as wav:
                    if wav is None:
                        raise _Fail("The render left the cache — try again.")
                    info = await asyncio.to_thread(_wav_info, Path(wav))
                    if info is None or info[5] <= 0:
                        raise _Fail("The render could not be read.")
                    gain = await asyncio.to_thread(_s.render_gain, wav)
                    ref = _Ref(Path(wav), info, gain)
                    est = _estimate(exp, ref, 1)
                    free = await asyncio.to_thread(lambda: shutil.disk_usage(exp.work).free)
                    others = sum(e.reserve for e in _EXPORTS.values()
                                 if e is not exp and e.running)
                    if exp.written + est > _MAX_BYTES or est + others + _FREE_MARGIN > free:
                        full = True
                        exp.left.append((t["pos"], t["title"], "size", ""))
                        exp.tunes_done += 1
                        continue
                    exp.reserve = est
                    out = exp.work / f"t{t['pos']:04d}.flac"
                    async with _export_sem():
                        await _encode(exp, ["-i", str(ref.wav)], out, float_src=ref.float_src,
                                      channels=ref.channels, frames=ref.frames, gain=gain,
                                      tags=_tags(track))
                    size = (await asyncio.to_thread(out.stat)).st_size
                    exp.written += size
                    t["rows"] = (_tune_rows(track, t["wire"])
                                 + await _engine_rows(exp, t["id"], track)
                                 + _audio_rows(ref, exp.width, one=False))
                    t["out"] = out
            except (_Fail, HTTPException) as e:
                msg = str(e.detail) if isinstance(e, HTTPException) else str(e)
                exp.left.append((t["pos"], t["title"], "failed", msg))
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001
                log.warning("export %s: %s failed", exp.id, t["id"], exc_info=True)
                exp.left.append((t["pos"], t["title"], "failed",
                                 f"the export failed ({type(e).__name__})"))
            finally:
                exp.reserve = 0
            if not full:
                exp.tunes_done += 1
        exp.current_title = ""
        saved = [t for t in exp.tunes if t.get("out")]
        if not saved:
            raise _Fail(_none_saved([k for _p, _t, k, _d in exp.left]))
        w = max(2, len(str(len(saved))))
        for i, t in enumerate(saved):
            t["file"] = f"{i + 1:0{w}d} {t['base']}.flac"
        name = _tunes_name([t["track"] for t in saved])
        exp.filename, exp.folder = f"{name}.zip", name
        # (About at the top: what the files are, and what was left out)
        await _finish_file(exp, ABOUT_NAME, await _write_text(
            exp, _about_tunes_text(exp, time.time())))
        for t in saved:
            await _finish_file(exp, t["file"], t["out"])
        exp.state = "done"
    except asyncio.CancelledError:
        if exp.state != "cancelled":
            exp.state, exp.error = "cancelled", "cancelled"
        _drop_files(exp)
        raise
    except _Fail as e:
        exp.state, exp.error = "error", str(e)
        _drop_files(exp)
    except Exception as e:                              # noqa: BLE001
        log.warning("export %s (several tunes) failed", exp.id, exc_info=True)
        exp.state, exp.error = "error", f"The export failed ({type(e).__name__})."
        _drop_files(exp)
    finally:
        exp.current_title = ""
        exp.ended = time.monotonic()
        exp.made = time.time()
        exp.reserve = 0


def _drop_files(exp: _Export) -> None:
    exp.files = []
    _rm(exp.work)


# ── the stems cache ─────────────────────────────────────────────────────────
# A stem's render (before its gain, width and length: those are the FLAC's)
# is kept in the conversion cache as a ``"stem"`` entry, keyed on everything
# that makes it: the reference render's cache key (the tune, its tune, its
# render settings), the voice / instrument, the engine as installed (its
# binary's size and date, the library's version), the source file's size and
# date, the stem command or render plan, and ``STEM_REV``.  A stem's FLAC is
# always encoded from that WAV — made now or found — so a stem found is the
# same file, byte for byte, as one rendered fresh.  Stems go in at the
# eviction end of the cache (``cold``): a played render is never pushed out
# for one.  A stem found digital silence is remembered for this run.

_SILENT_STEMS: "OrderedDict[str, None]" = OrderedDict()
_SILENT_STEMS_MAX = 4096
_OUT_MARK = "/sb-stem-out.wav"


def _stat_ident(p) -> "tuple | None":
    try:
        st = os.stat(p)
    except (OSError, TypeError, ValueError):
        return None
    return (str(p), st.st_size, st.st_mtime_ns)


async def _stem_key(exp: _Export, track, ref: _Ref, v: int) -> "str | None":
    """The cache key of stem ``v``'s render (``"stem"``), or None when its
    source can't be told apart (not cached then)."""
    import hashlib
    from soniqboom.api import stream as _s
    fam = exp.family
    src = await asyncio.to_thread(_stat_ident, (exp.src or {}).get("src"))
    ref_key = (exp.src or {}).get("cache_key")
    if src is None or not ref_key or not exp.track_id:
        return None
    inst = exp.kind in ("instruments", "instrument")
    parts: list = [STEM_REV, fam, "instrument" if inst else "voice", v, ref_key,
                   ref.frames, ref.rate, ref.channels, ref.tag, src]
    if fam == "sid":
        cmd, _dur, binary = await _sid_cmd(exp, track, v, Path(_OUT_MARK))
        parts += [await asyncio.to_thread(_stat_ident, binary),
                  [a.replace(_OUT_MARK, "") for a in cmd]]
    elif fam == "gme":
        from soniqboom.core import gme_render
        parts += [gme_render.lib_version(), exp.idx]
        # (a HES / KSS tune remapped to another song slot: the slot too — a
        # stem of the slot played before is never found for it; an identity
        # slot keeps the key it had)
        slot = _gme_slot(exp, track)
        if slot != exp.idx:
            parts.append(("slot", slot))
    elif fam == "adlib":
        from soniqboom.api import voices as _v
        p = exp.adlib or {}
        ff = shutil.which(_s.settings.ffmpeg_path or "ffmpeg")
        parts += [p.get("base"), (p.get("chans") or [None] * (v + 1))[v], p.get("rate"),
                  _s._opl_resample_filter(), bool(_s._SOXR_OK),
                  await asyncio.to_thread(_stat_ident, _v._oplvoices_binary()),
                  await asyncio.to_thread(_stat_ident, ff)]
    elif fam == "tracker":
        from soniqboom.core import tracker_voices
        plan = (exp.tracker or {}).get("plan") or {}
        parts += [tracker_voices.library_version(),
                  sorted((k, repr(plan[k])) for k in plan)]
        if inst:
            parts.append(len(exp.names))
    else:
        return None
    digest = hashlib.sha1(repr(parts).encode("utf-8", "surrogateescape")).hexdigest()[:24]
    return f"{exp.track_id}__stem__{digest}"


@contextlib.asynccontextmanager
async def _no_cache():
    yield None


async def _stem_flac(exp: _Export, track, ref: _Ref, v: int, make, report,
                     out: Path, tags: dict) -> bool:
    """Stem ``v`` as FLAC in ``out``: its render found in the stems cache or
    made now (and cached).  False when it adds nothing — digital silence, or
    a voice the same as every voice muted (``_adds_nothing``): no file,
    and nothing cached — nor a stem that couldn't be told (``exp.unsure``) —
    so a stem found in the cache is one heard."""
    from soniqboom.core import conversion_cache as cc
    fam = exp.family
    skey = await _stem_key(exp, track, ref, v)
    if skey is not None and skey in _SILENT_STEMS:
        _SILENT_STEMS.move_to_end(skey)
        return False

    async def encode(wav) -> None:
        await _encode(exp, ["-i", str(wav)], out, float_src=ref.float_src,
                      channels=2 if fam in ("gme", "adlib", "tracker") else ref.channels,
                      frames=ref.frames, gain=ref.gain, tags=tags)
    raw = exp.work / f"v{v}.wav"
    try:
        # (touch=False: a kept stem stays at the cache's eviction end, read or
        # not — it never pushes out a render that was played)
        async with (cc.open_cached_audio(skey, touch=False) if skey else _no_cache()) as found:
            if found is not None:
                report(0.9)
                await encode(found)
                return True
            _start_muted(exp, track, ref)           # (beside this stem, not after it)
            inp = await make(exp, track, ref, v, raw, report)
            if inp is None:
                if skey is not None:
                    _SILENT_STEMS[skey] = None
                    while len(_SILENT_STEMS) > _SILENT_STEMS_MAX:
                        _SILENT_STEMS.popitem(last=False)
                return False
            # Encoded from the fresh render first, then kept (the store moves
            # ``raw`` into the cache at the eviction end: ``cold``).
            await encode(raw)
            if skey is not None and v not in exp.unsure \
                    and (await asyncio.to_thread(_wav_info, raw)) is not None:
                try:
                    await cc.store_cached(skey, "stem", raw, cold=True)
                except Exception:                       # noqa: BLE001 — the FLAC is made
                    log.info("export %s: stem %s not cached", exp.id, v, exc_info=True)
            return True
    finally:
        await asyncio.to_thread(lambda: raw.unlink(missing_ok=True))


async def _stems(exp: _Export, track, ref: _Ref) -> None:
    fam = exp.family
    if exp.kind in ("instruments", "instrument"):
        make = _instrument_stem                  # (prepared: _instrument_prepare)
        voices = list(exp.inst)
    else:
        if fam == "adlib":
            exp.adlib = await _adlib_prepare(exp)
        elif fam == "tracker":
            exp.tracker = await _tracker_prepare(exp, ref)
        elif fam == "gme":
            await _gme_fade(exp)          # (the About file's ending, stems cached or not)
        make = _STEMS[fam]
        voices = [exp.voice] if exp.kind == "stem" else list(range(len(exp.names)))
    # (exp.parts: the reference, [the mix,] the voices)
    first = 1 if exp.kind in ("stem", "instrument") else 2
    # (stems at once, of every export together: the background slots but
    # one — the next track's prewarm never waits for a stem to end)
    sem = _export_sem()
    done: "dict[int, tuple[str, Path]]" = {}

    async def one(i: int, v: int) -> None:
        part = first + i

        def report(f: float) -> None:
            exp.parts[part] = 0.9 * f
        async with sem:
            out = exp.work / f"v{v}.flac"
            name = exp.names[v]
            heard = await _stem_flac(exp, track, ref, v, make, report, out, _tags(track, name))
            if heard:
                await _wrote(exp, out)
            exp.parts[part] = 1.0
            if not heard:
                exp.silent.append(v)              # (never heard: no file)
                return
            # (zero-padded to the count's digits: "001 …" past 99 voices —
            # "00 Full mix" still sorts first)
            w = (exp.inst_width if exp.kind == "instruments"
                 else max(2, len(str(len(exp.names)))))
            fname = (exp.filename if exp.kind in ("stem", "instrument")
                     else f"{v + 1:0{w}d} {_clean(name, 80)}.flac")
            done[v] = (fname, out)
    tasks = [asyncio.ensure_future(one(i, v)) for i, v in enumerate(voices)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        # (the all-muted render: with the stems, it ends — and its file goes)
        if exp.muted is not None:
            exp.muted.cancel()
            await asyncio.gather(exp.muted, return_exceptions=True)
            muted = exp.muted_path
            exp.muted = exp.muted_path = None
            await asyncio.to_thread(lambda: muted.unlink(missing_ok=True))
    for v in voices:
        if v in done:
            await _finish_file(exp, *done[v])


# ── the ZIP (stored, streamed from the finished files) ──────────────────────

def _dos_time(t: float) -> "tuple[int, int]":
    lt = time.localtime(t)
    if lt.tm_year < 1980:
        return 0, (1 << 5) | 1
    return ((lt.tm_hour << 11) | (lt.tm_min << 5) | (lt.tm_sec // 2),
            ((lt.tm_year - 1980) << 9) | (lt.tm_mon << 5) | lt.tm_mday)


def _zip_plan(files: "list[tuple]", *, force64: bool = False,
              when: "float | None" = None) -> "tuple[list[bytes], bytes]":
    """The local headers of ``files`` and the central directory with its end
    records — ZIP64 where a size or an offset needs it (``force64``: always,
    for tests).  A file is ``(name, size, crc32)``, stored — or ``(name,
    size, crc32, unpacked size)``: ``size`` bytes of a raw deflate stream
    (``_deflated``) of a file of that CRC and unpacked size.  Sizes and CRCs
    are known before a byte is sent, so no data descriptors and an exact
    length."""
    tm, dt = _dos_time(time.time() if when is None else when)
    heads, central, off = [], [], 0
    for item in files:
        name, size, crc = item[:3]
        packed = len(item) > 3 and item[3] is not None
        usize = int(item[3]) if packed else size
        method = 8 if packed else 0
        nb = name.encode("utf-8")
        big = force64 or size >= 0xFFFFFFFF or usize >= 0xFFFFFFFF
        far = force64 or off >= 0xFFFFFFFF
        ver = 45 if (big or far) else 20
        lx = struct.pack("<HHQQ", 1, 16, usize, size) if big else b""
        head = struct.pack("<IHHHHHIIIHH", 0x04034B50, ver, 0x0800, method, tm, dt, crc,
                           0xFFFFFFFF if big else size, 0xFFFFFFFF if big else usize,
                           len(nb), len(lx)) + nb + lx
        cx_fields = (struct.pack("<QQ", usize, size) if big else b"") + \
            (struct.pack("<Q", off) if far else b"")
        cx = struct.pack("<HH", 1, len(cx_fields)) + cx_fields if cx_fields else b""
        central.append(struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, ver | (3 << 8), ver, 0x0800, method, tm, dt, crc,
            0xFFFFFFFF if big else size, 0xFFFFFFFF if big else usize, len(nb), len(cx),
            0, 0, 0, 0o100644 << 16, 0xFFFFFFFF if far else off) + nb + cx)
        heads.append(head)
        off += len(head) + size
    cd = b"".join(central)
    n = len(files)
    tail = b""
    if force64 or n >= 0xFFFF or off >= 0xFFFFFFFF or len(cd) >= 0xFFFFFFFF:
        tail += struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0, n, n, len(cd), off)
        tail += struct.pack("<IIQI", 0x07064B50, 0, off + len(cd), 1)
        tail += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 0xFFFF, 0xFFFF,
                            0xFFFFFFFF, 0xFFFFFFFF, 0)
    else:
        tail += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, n, n, len(cd), off, 0)
    return heads, cd + tail


_ZIPPED = frozenset(("stems", "instruments", "source", "tunes", "logic"))


def _zip_entries(exp: _Export) -> "list[tuple[str, Path, int, int]]":
    return [(f"{exp.folder}/{name}", p, size, crc) for name, p, size, crc in exp.files]


def _zip_members(exp: _Export) -> "list[tuple]":
    """``_zip_plan``'s files of the export (a member in ``exp.packed``: a
    deflate stream)."""
    return [(f"{exp.folder}/{name}", size, crc, exp.packed.get(name))
            for name, _p, size, crc in exp.files]


def _deflated(src: Path, dst: Path, should_stop=None, append: bool = False) -> "tuple[int, int, int]":
    """``src`` as a raw deflate stream in ``dst`` (a ZIP member's data, method
    8) — with ``append`` at ``dst``'s end, after what it holds: ``(packed
    size, crc32, size)`` of it.  Blocking (``should_stop()`` true: it ends
    early — the caller drops ``dst``).  PCM of chip and tracker voices packs
    to a third … two thirds: the Logic ZIPs' audio."""
    z = zlib.compressobj(1, zlib.DEFLATED, -15)
    crc = n = packed = 0
    with open(src, "rb") as fin, open(dst, "ab" if append else "wb") as out:
        while True:
            if should_stop is not None and should_stop():
                break
            b = fin.read(_CHUNK)
            if not b:
                break
            crc = zlib.crc32(b, crc)
            n += len(b)
            c = z.compress(b)
            packed += len(c)
            out.write(c)
        c = z.flush()
        packed += len(c)
        out.write(c)
    return packed, crc & 0xFFFFFFFF, n


# The game MIDI formats a MIDI file is made of (``kind=midi``): MIDI songs in
# another container ("General MIDI file" in the menus for those whose
# instrument numbers are General MIDI's — ``export_daw._GM_PROGRAMS``).  Not
# KLM (OPL register writes: no MIDI events).
GM_FORMATS = frozenset({"XMIDI", "HMI MIDI", "HMP MIDI", "GMF MIDI", "DMX MUS"})


def gm_format(track) -> bool:
    return str(getattr(track, "format", "") or "") in GM_FORMATS


# A Standard MIDI file (``.mid`` / ``.midi`` / ``.kar``, a RIFF MIDI ``.rmi``):
# a Logic Pro project of one has its notes as MIDI tracks and its instruments
# as the server's synth plays them, like a game MIDI song's
# (``export_daw._gm_kit``); it is its own MIDI file.
SMF_FORMATS = frozenset({"MIDI", "RIFF MIDI"})


def smf_format(track) -> bool:
    return str(getattr(track, "format", "") or "") in SMF_FORMATS


def _gm_hook(exp: _Export):
    """``_reference``'s ``on_resolved`` for a game MIDI song's MIDI file: its
    own file copied into the export while the resolved copy is held."""
    async def hook(src: Path, ext: str, uade_named: bool) -> None:
        dst = exp.work / f"song{ext if re.fullmatch(r'\.[A-Za-z0-9]{1,8}', ext or '') else ''}"
        await asyncio.to_thread(shutil.copyfile, src, dst)
        exp.gm_src = dst
    return hook


def _stream_mod():
    from soniqboom.api import stream
    return stream


def _download_size(exp: _Export) -> int:
    if exp.kind not in _ZIPPED:
        return sum(f[2] for f in exp.files)
    heads, tail = _zip_plan(_zip_members(exp), when=exp.made)
    return sum(len(h) for h in heads) + sum(f[2] for f in exp.files) + len(tail)


async def _stream(exp: _Export):
    """The download's bytes: the FLAC, or the ZIP of the stems."""
    zipped = exp.kind in _ZIPPED
    entries = _zip_entries(exp) if zipped else [
        (exp.filename, exp.files[0][1], exp.files[0][2], exp.files[0][3])]
    handles: list = []
    shared: dict = {}
    try:
        # (all opened first: the export's files can be removed while this
        # runs — the user's oldest export, the sweep, a cancel — and an open
        # file is read to its end all the same)
        # (… a ZIP of many members — a Logic project's — keeps its small files
        # in memory instead: an open file each would be hundreds of them)
        many = len(entries) > _OPEN_MAX
        spans = [exp.spans.get(f[0]) for f in exp.files] if zipped else [None]
        reads: list = []                              # (file, where its member starts, its size)
        for (_n, p, sz, _c), at in zip(entries, spans):
            if at is not None:
                # (a stretch of a file many members share: one open file for them all)
                if p not in shared:
                    shared[p] = await asyncio.to_thread(open, p, "rb")
                    handles.append(shared[p])
                reads.append((shared[p], at, sz))
                continue
            if many and sz <= _SMALL:
                fh = io.BytesIO(await asyncio.to_thread(p.read_bytes))
            elif many and p in shared:
                fh = shared[p]                        # (a file the ZIP holds twice: read again)
            else:
                fh = await asyncio.to_thread(open, p, "rb")
                shared.setdefault(p, fh)
            handles.append(fh)
            reads.append((fh, 0, None))
        # (dated when the export ended: Download again sends the same bytes)
        heads, tail = (_zip_plan(_zip_members(exp), when=exp.made)
                       if zipped else ([b""], b""))
        for head, (fh, at, size) in zip(heads, reads):
            if head:
                yield head
            await asyncio.to_thread(fh.seek, at)
            async for chunk in _read(fh, size):
                exp.last = time.monotonic()      # (a download under way: not swept)
                yield chunk
        if tail:
            yield tail
    finally:
        exp.last = time.monotonic()
        for fh in handles:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(fh.close)


async def _read(fh, size: "int | None" = None):
    """``fh`` from where it is to its end — or ``size`` bytes of it."""
    left = size
    while left is None or left > 0:
        chunk = await asyncio.to_thread(fh.read, _CHUNK if left is None else min(_CHUNK, left))
        if not chunk:
            break
        if left is not None:
            left -= len(chunk)
        yield chunk


# ── endpoints ───────────────────────────────────────────────────────────────

def _mine(export_id: str, user) -> _Export:
    from soniqboom.core import access
    exp = _EXPORTS.get(export_id)
    ids = exp.track_ids if exp is not None and exp.kind == "tunes" else (
        [exp.track_id] if exp is not None else [])
    if exp is None or exp.owner != user.id or not all(access.allows_id(t) for t in ids):
        # (also an export of a track the account no longer sees — of any of
        # several tunes' rows — core/access.py)
        raise HTTPException(404, "No such export.")
    return exp


def source_allowed(user) -> bool:
    """May ``user`` make "Audio and source (ZIP)" (``kind=source``)?  O5,
    the owner's rule: a rendered tune's own files go to every signed-in
    account that may play it — read-only included, as for the stems ZIPs'
    ``Source/`` (the track route's library access still decides which tunes
    it sees).  Ordinary files (MP3, FLAC …) are never saved this way (Save
    audio's path takes rendered tunes only); their download stays the
    download role's (``subsonic._can_download``)."""
    return user is not None


def _too_busy(user) -> bool:
    mine = [e for e in _EXPORTS.values() if e.running and e.owner == user.id]
    return len(mine) >= _PER_USER or sum(e.running for e in _EXPORTS.values()) >= _RUNNING_MAX


def _keep_room(user) -> None:
    kept = [e for e in _EXPORTS.values() if not e.running and e.owner == user.id]
    for old in kept[:max(0, len(kept) - _KEEP_PER_USER + 1)]:
        _EXPORTS.pop(old.id, None)                 # (a user's oldest finished exports)
        old.close()


@router.post("/tracks/{track_id}/export")
async def start_export(track_id: str,
                       kind: str = Query("audio", pattern=(
                           "^(audio|source|stem|stems|instruments|instrument|logic|midi)$")),
                       tracks: str = Query("channel", pattern="^(channel|instrument)$"),
                       subsong: "int | None" = Query(None, ge=0, le=1024),
                       voice: "int | None" = Query(None, ge=0, le=255),
                       instrument: "int | None" = Query(None, ge=1, le=4096),
                       width: "int | None" = Query(None, ge=0, le=200),
                       request: Request = None, user=Depends(require_user)):
    """Start saving a rendered tune: ``kind=audio`` — the tune as heard
    (FLAC); ``kind=source`` — that FLAC, About these files.txt and the
    tune's own files as stored (``Source/``) in one ZIP, no play needed
    (``source_allowed``: 403 otherwise); ``kind=stem`` — voice ``voice``
    alone (FLAC); ``kind=stems`` — the full mix and every voice in one ZIP;
    ``kind=instruments`` (a tracker module) — the full mix and every
    instrument heard in one ZIP; ``kind=instrument`` — instrument number
    ``instrument`` (the module's, from 1) alone (FLAC); ``kind=logic`` — a
    Logic Pro project of the tune in one ZIP ("… - LogicPro.zip":
    ``api/export_daw.py``; ``tracks``: a tracker module's audio tracks per
    ``channel`` or per channel and ``instrument``); ``kind=midi`` — a tracker
    module's notes as a MIDI file.  The last two answer 403 when the server's
    "Offer Logic Pro and MIDI exports" switch is off.  Both stems ZIPs hold
    the tune's source file(s) under ``Source/``.  ``subsong`` as for the
    stream; ``width``: the stereo width the listener hears (percent; default
    the server's setting).  A tune with voices that isn't playing is rendered
    for it as a play renders it, and its voices read (``_primed``); an online
    collection's tune not fetched yet is fetched as for a play (429 at the
    download limit).  202 with the export's state; 422
    for a tune the server doesn't render or that has no voices; 429 when too
    many exports run."""
    from soniqboom.api import stream as _s
    from soniqboom.api import voices as _v
    from soniqboom.api.tracks import _as_played
    from soniqboom.core import render_options
    from soniqboom.core.data import get_track
    _sweep()
    track_id = _as_played(track_id)
    track = await get_track(track_id)
    if not track:
        raise HTTPException(404, "Track not found")
    ext, uade_named = _s._render_ident(getattr(track, "path", "") or "", track)
    if not (_s._is_rendered_ext(ext, uade_named) or ext == ".dsf"):
        raise HTTPException(422, "Only tunes the server renders can be saved this way.")
    from soniqboom.core import catalogue
    if catalogue.is_catalogue_path(track.path) and not catalogue.is_cached(track.path):
        # An online collection's tune that isn't on this server yet: saving it
        # fetches it, as a play does — in a play's fetch window, under the
        # same limit on downloads (the files then name where it came from:
        # ``tune_provenance``).
        if not catalogue.permit_play(track.path):
            raise HTTPException(429, _FETCH_LIMIT)
    if kind == "source" and not source_allowed(user):
        raise HTTPException(403, "Saving a tune’s source is for accounts that may download "
                                 "files.")
    if kind == "instrument" and instrument is None:
        raise HTTPException(422, "Name the instrument to save.")
    if kind in ("logic", "midi") and not await daw_exports_enabled():
        raise HTTPException(403, "Logic Pro and MIDI exports are turned off on this server.")
    wire = _s.explicit_wire(subsong, request)
    idx = _s.tune_index(track_id, track, wire)
    if _too_busy(user):
        raise HTTPException(429, "Other exports are still being made — try again when they are done.")
    w = render_options.stereo_width() if width is None else render_options.normalize_width(width)
    exp = None
    try:
        exp = _Export(user.id, kind, track_id, wire, idx, voice if kind == "stem" else None, w)
        from soniqboom.api.subsonic import _can_download
        exp.may_download = _can_download(user)
        base = _base_name(track, wire)
        exp.base = base
        if kind == "instrument":
            exp.instrument = instrument - 1
        fam = _v._voice_family(track) if kind not in ("audio", "source") else None
        if kind == "midi" and fam != "tracker":
            # (a game MIDI song — XMIDI, HMI, DMX MUS …: its events as a
            # Standard MIDI File, where midirender writes one)
            if not (gm_format(track) and await asyncio.to_thread(_s.midirender_smf_ok)):
                raise HTTPException(422, "A MIDI file is made for tracker modules and game "
                                         "MIDI songs (XMIDI, HMI, HMP, GMF, DMX MUS) only.")
            exp.gm = True
        exp.tracks_mode = tracks
        if kind == "logic" and fam is not None:
            # A tune with voices: its stems are those of the tune this server
            # plays, or renders for the export (``_primed``).  A tune whose
            # voices can't be mixed here (a visual-only engine, a render the
            # mixer doesn't match): the project of its full mix, like a tune
            # without voices.
            src = _v._SOURCES.get((track_id, idx))
            info = await _v.voices_info(track, track_id, idx) if src is not None else {}
            names = list(info.get("voices") or [])
            if src is None or info.get("pending"):
                # (not playing, or its voices not read yet: the job renders
                # the tune and reads them — ``_primed``)
                exp.prime = fam
            elif names and info.get("mute"):
                exp.src, exp.family, exp.names = dict(src), fam, names
        elif kind not in ("audio", "source", "logic") and not exp.gm:
            if fam is None:
                raise HTTPException(422, "This tune has no voices to save.")
            if kind in ("instruments", "instrument") and fam != "tracker":
                raise HTTPException(422, "Instrument stems are made for tracker modules only.")
            src = _v._SOURCES.get((track_id, idx))
            info = await _v.voices_info(track, track_id, idx) if src is not None else {}
            names = list(info.get("voices") or [])
            if kind == "stem" and voice is None:
                raise HTTPException(422, "No such voice.")
            if src is None or info.get("pending"):
                exp.prime = fam                 # (as above: the job renders it and reads its voices)
            else:
                if not names or not info.get("mute"):
                    raise HTTPException(422, "Voice mixing is not available for this tune.")
                if kind == "stem" and voice >= len(names):
                    raise HTTPException(422, "No such voice.")
                exp.src, exp.family, exp.names = dict(src), fam, names
        if kind == "audio":
            exp.filename = f"{base}.flac"
        elif kind == "source":
            exp.filename, exp.folder = f"{base}.zip", base
        elif kind == "logic":
            exp.filename, exp.folder = f"{base} - LogicPro.zip", f"{base} - LogicPro"
        elif kind == "midi":
            exp.filename = f"{base}.mid"
        elif kind == "instrument":
            # (named once the module's instruments are read: "… - 03 Bass.flac")
            exp.filename = f"{base} - {instrument:02d}.flac"
        elif kind == "stem":
            # (a tune not playing: named once its voices are read)
            exp.filename = (f"{base} - {_clean(exp.names[voice], 80)}.flac" if exp.names
                            else f"{base} - voice {voice + 1}.flac")
        else:
            label = ("instrument stems" if kind == "instruments"
                     else "channel stems" if fam == "tracker" else "stems")
            exp.filename, exp.folder = f"{base} - {label}.zip", f"{base} - {label}"
    except BaseException:
        if exp is not None:
            exp.close()
        raise
    _keep_room(user)
    _EXPORTS[exp.id] = exp
    exp.task = asyncio.ensure_future(_run(exp, track))
    _s._bg_keep(exp.task)
    _ensure_sweeper()
    return Response(content=_json(exp.public()), status_code=202,
                    media_type="application/json", headers={"Cache-Control": "no-store"})


def _json(d: dict) -> str:
    import json
    return json.dumps(d)


@router.get("/exports/options")
async def export_options(user=Depends(require_user)):
    """What this account may save: ``source`` — "Audio and source (ZIP)"
    (``source_allowed``), offered for ``source_for`` tunes ("all" rendered
    tunes, or "no-voices": those without a voice mix — ``SOURCE_FOR``);
    ``tunes_max`` — tunes in one ZIP of several; ``logic`` — the server
    offers Logic Pro and MIDI exports (``DAW_EXPORTS_KEY``)."""
    return Response(content=_json({"source": source_allowed(user), "source_for": SOURCE_FOR,
                                   "tunes_max": _TUNES_MAX,
                                   "logic": await daw_exports_enabled(),
                                   "gm": await asyncio.to_thread(_stream_mod().midirender_smf_ok)}),
                    media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("/exports")
async def start_tunes_export(request: Request, user=Depends(require_user)):
    """Save several tunes as FLAC files in one ZIP: ``{"tunes": [{"id",
    "subsong"}, …], "width"}`` (the selection, in list order; at most
    ``_TUNES_ROWS_MAX`` rows: 422 "Select fewer tracks.").  A row the account
    can't see (library access) or that isn't there is dropped as if it
    weren't sent; a tune named twice counts once.  Every other row is
    savable — a tune the server renders, on this server, playable — or left
    out with its reason (About these files.txt lists it).  More than
    ``_TUNES_MAX`` savable: 422; none: 422 with the reason.  202 with the
    job (``kind`` "tunes"), which is one export toward the per-user limit;
    progress, file and cancel as for one tune."""
    from soniqboom.api import stream as _s
    from soniqboom.api.tracks import _as_played
    from soniqboom.core import access, render_options
    from soniqboom.core.data import get_track
    try:
        body = await request.json()
    except Exception:                                   # noqa: BLE001
        body = None
    rows = body.get("tunes") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise HTTPException(422, "Select tunes to save.")
    if len(rows) > _TUNES_ROWS_MAX:
        raise HTTPException(422, "Select fewer tracks.")
    width = body.get("width")
    if width is not None and (isinstance(width, bool) or not isinstance(width, int)
                              or not 0 <= width <= 200):
        raise HTTPException(422, "The stereo width is 0 to 200.")
    _sweep()
    if _too_busy(user):                 # (before the rows' lookups: refused cheaply)
        raise HTTPException(429, "Other exports are still being made — try again when they are done.")
    tunes: "list[dict]" = []
    left: "list[tuple[int, str, str, str]]" = []
    ids: "list[str]" = []
    seen: "set[tuple[str, int]]" = set()
    for pos, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        tid, sub = row.get("id"), row.get("subsong")
        if not isinstance(tid, str) or not tid or len(tid) > 200:
            continue
        if sub is not None and (isinstance(sub, bool) or not isinstance(sub, int)
                                or not 0 <= sub <= 1024):
            sub = None
        if not access.allows_id(tid):
            continue                       # (never counted, named or told apart)
        played = _as_played(tid)
        if played != tid and not access.allows_id(played):
            continue
        track = await get_track(played)
        if not track:
            continue
        wire = None if sub is None else int(sub)
        idx = _s.tune_index(played, track, wire)
        if (played, idx) in seen:
            continue
        seen.add((played, idx))
        ids.append(played)
        title = _tune_title(track, wire)
        why = _tune_kind(track, played)
        if why:
            left.append((pos, title, why, ""))
            continue
        tunes.append({"pos": pos, "id": played, "track": track, "wire": wire, "idx": idx,
                      "title": title, "base": _base_name(track, wire)})
    if not tunes:
        raise HTTPException(422, _none_saved([k for _p, _t, k, _d in left]) if left
                            else "Select tunes to save.")
    if len(tunes) > _TUNES_MAX:
        raise HTTPException(422, f"Select at most {_TUNES_MAX} tunes to save at once — "
                                 f"{len(tunes)} of the selected tracks can be saved.")
    if _too_busy(user):
        raise HTTPException(429, "Other exports are still being made — try again when they are done.")
    w = render_options.stereo_width() if width is None else render_options.normalize_width(width)
    exp = _Export(user.id, "tunes", "", None, 0, None, w)
    exp.tunes, exp.left, exp.track_ids = tunes, left, ids
    name = _tunes_name([t["track"] for t in tunes])
    exp.filename, exp.folder = f"{name}.zip", name
    _keep_room(user)
    _EXPORTS[exp.id] = exp
    exp.task = asyncio.ensure_future(_run_tunes(exp))
    _s._bg_keep(exp.task)
    _ensure_sweeper()
    return Response(content=_json(exp.public()), status_code=202,
                    media_type="application/json", headers={"Cache-Control": "no-store"})


@router.get("/exports/{export_id}")
async def export_state(export_id: str, user=Depends(require_user)):
    """An export's ``state`` (queued, rendering, done, error, cancelled),
    ``progress`` (0..1), ``filename``, ``size`` once done, ``error``."""
    _sweep()
    exp = _mine(export_id, user)
    exp.last = time.monotonic()
    return Response(content=_json(exp.public()), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@router.get("/exports/{export_id}/file")
async def export_file(export_id: str, user=Depends(require_user)):
    """The finished export: the FLAC, or the ZIP of the stems (stored,
    streamed, exact Content-Length)."""
    exp = _mine(export_id, user)
    if exp.state != "done" or not exp.files:
        raise HTTPException(409, "This export is not finished.")
    exp.last = time.monotonic()
    size = _download_size(exp)
    media = ("application/zip" if exp.kind in _ZIPPED else
             "audio/midi" if exp.kind == "midi" else "audio/flac")
    return StreamingResponse(_stream(exp), media_type=media, headers={
        "Content-Disposition": _disposition(exp.filename),
        "Content-Length": str(size), "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff"})


@router.delete("/exports/{export_id}")
async def cancel_export(export_id: str, user=Depends(require_user)):
    """Stop an export and remove its files."""
    exp = _mine(export_id, user)
    _EXPORTS.pop(exp.id, None)
    if exp.running:
        exp.state, exp.error = "cancelled", "cancelled"
    task = exp.task
    exp.close()
    if task is not None and not task.done():
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(asyncio.shield(task), 10.0)
    await asyncio.to_thread(shutil.rmtree, exp.work, True)
    return {"ok": True}
