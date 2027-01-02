# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Filesystem-based cover art cache.

Directory structure:
  <cache_dir>/xs/<id[:2]>/<id[2:4]>/<id>.jpg   -- 64px list-row thumbnail (shorter
                                                 side; made from sm, else full)
  <cache_dir>/sm/<id[:2]>/<id[2:4]>/<id>.jpg   -- 200px thumbnail
  <cache_dir>/lg/<id[:2]>/<id[2:4]>/<id>.jpg   -- 550px thumbnail
  <cache_dir>/full/<id[:2]>/<id[2:4]>/<id>.dat  -- original art bytes
  <cache_dir>/src/<id[:2]>/<id[2:4]>/<id>.folder -- marker: the cover is a copy
                                                 of the folder's image (2.1.2)
A folder's shared cover is kept under the id ``folder:<…>`` (``api/art.
_folder_cache_key``); online covers under ``online/`` (``core/online_cover``);
which image each folder holds in ``folders-v1.json`` (``core/folder_art_index``).
"""
from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path

from soniqboom.config import get_art_cache_dir

log = logging.getLogger(__name__)


def _art_path(track_id: str, size: str) -> Path:
    """Build the nested cache path for a given track and size.

    Size is "xs", "sm", "lg", or "full" (``ART_SIZES``).
    Extension is .jpg for xs/sm/lg, .dat for full.
    Nesting uses the first two and next two characters of the track_id
    (before the first dash).
    """
    ext = ".dat" if size == "full" else ".jpg"
    prefix_a = track_id[:2]
    prefix_b = track_id[2:4]
    return get_art_cache_dir() / size / prefix_a / prefix_b / f"{track_id}{ext}"


def _write_art_sync(track_id: str, data: bytes, size: str) -> None:
    """Synchronous art write — runs in a thread to avoid blocking the event loop.
    A new ``sm`` or ``full`` drops the track's ``xs``, which is made from them
    (``XS_SOURCES``): it is made again from the new picture when asked for.
    (Also when the new one is the same picture — an ``sm`` made later from the
    cached ``full`` — at the cost of one 0.6 ms resize and one list re-download:
    ``xs``'s ETag follows its source, api/art.py ``cover_art``.)"""
    if not data:
        return
    p = _art_path(track_id, size)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if size in XS_SOURCES:
        _unlink_quiet(track_id, "xs")


def _unlink_quiet(track_id: str, size: str) -> None:
    try:
        _art_path(track_id, size).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.debug("%s cover of %s not removed: %s", size, track_id, exc)


async def store_art(track_id: str, data: bytes, size: str) -> None:
    """Write art bytes to the filesystem cache (non-blocking)."""
    if not data:
        return
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _write_art_sync, track_id, data, size)


def _read_art_sync(track_id: str, size: str) -> bytes | None:
    """Synchronous art read — runs in a thread to avoid blocking the event loop."""
    from soniqboom.core import cache_stats
    p = _art_path(track_id, size)
    if not p.exists():
        cache_stats.miss("art")
        return None
    try:
        data = p.read_bytes()
        cache_stats.hit("art")
        return data
    except OSError:
        cache_stats.miss("art")
        return None


async def get_art(track_id: str, size: str) -> bytes | None:
    """Read art bytes from the filesystem cache (non-blocking)."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _read_art_sync, track_id, size)


async def store_art_batch(mapping: dict[str, bytes], size: str) -> None:
    """Batch-write {track_id: raw_bytes} to disk for a single size."""
    if not mapping:
        return
    loop = asyncio.get_event_loop()
    await asyncio.gather(*(
        loop.run_in_executor(None, _write_art_sync, tid, data, size)
        for tid, data in mapping.items()
    ))


async def store_thumbs_batch(
    sm_mapping: dict[str, bytes],
    lg_mapping: dict[str, bytes],
) -> None:
    """Convenience wrapper: write sm and lg thumbnail batches concurrently."""
    if not sm_mapping and not lg_mapping:
        return
    loop = asyncio.get_event_loop()
    tasks = []
    for track_id, data in sm_mapping.items():
        tasks.append(loop.run_in_executor(None, _write_art_sync, track_id, data, "sm"))
    for track_id, data in lg_mapping.items():
        tasks.append(loop.run_in_executor(None, _write_art_sync, track_id, data, "lg"))
    if tasks:
        await asyncio.gather(*tasks)


async def store_full_art_batch(mapping: dict[str, str]) -> None:
    """Write full-size art from {track_id: data_uri_string}.

    Decodes the base64 data-URI and writes raw bytes to full/ concurrently.
    """
    if not mapping:
        return

    def _decode_and_write(track_id: str, data_uri: str) -> None:
        if not data_uri:
            return
        try:
            _header, b64_data = data_uri.split(",", 1)
            raw_bytes = base64.b64decode(b64_data)
            _write_art_sync(track_id, raw_bytes, "full")
        except Exception as exc:
            log.debug("Failed to decode/store full art for %s: %s", track_id, exc)

    loop = asyncio.get_event_loop()
    await asyncio.gather(*(
        loop.run_in_executor(None, _decode_and_write, tid, uri)
        for tid, uri in mapping.items()
    ))


def art_exists(track_id: str, size: str) -> bool:
    """Synchronous check whether cached art exists on disk."""
    return _art_path(track_id, size).exists()


# ── Deletion ────────────────────────────────────────────────────────────────
#
# The art cache is filesystem-backed with no time-based eviction, so we rely
# on track-deletion to reclaim space.  Without this, thumbnails for removed
# tracks orphan forever.

# Every cached size of a track's cover.  ``xs`` (2.5.0) is the list-row tier:
# 64 px on the SHORTER side (rows draw it with ``object-fit: cover``), made
# from the cached ``sm`` (else ``full``) when asked for — ``make_xs``.  Every
# size list that names a size must know it (tests/test_art_xs_tier.py): one
# that does not either serves the full picture for ``xs`` or keeps a stale one.
ART_SIZES = ("xs", "sm", "lg", "full")
_ART_SIZES = ART_SIZES
# (what a new cover replaces; ``xs`` last: a writer that bypasses
# ``_write_art_sync`` — cover_fill — writes its sources first, so an ``xs`` made
# meanwhile from the old ``sm`` is overwritten, never left behind)
THUMB_SIZES = ("sm", "lg", "xs")
XS_SOURCES = ("sm", "full")                   # (what ``xs`` is made from)
XS_PX = 64
XS_LONG_PX = 4 * XS_PX
THUMB_PX = {"sm": 200, "lg": 550}             # (``api/art._SIZE_MAP``: the same)


def make_xs(data: bytes, quality: int = 85) -> bytes:
    """(blocking) ``data`` (any picture) as the ``xs`` JPEG: its shorter side
    ``XS_PX`` (a smaller picture keeps its size), its longer side at most
    ``XS_LONG_PX`` (a strip is cut to its middle: rows only show a square of
    it).  ``b""`` when it cannot be read — a truncated or foreign picture is
    never cached as ``xs``."""
    from io import BytesIO
    try:
        from PIL import Image, ImageFilter
        img = Image.open(BytesIO(data))
        w, h = img.size
        short = min(w, h)
        if short > XS_PX:
            box = (max(1, round(w * XS_PX / short)), max(1, round(h * XS_PX / short)))
            img.thumbnail(box, Image.LANCZOS, reducing_gap=2.0)
        shrunk = short > XS_PX
        w, h = img.size
        if max(w, h) > XS_LONG_PX:
            cw, ch = min(w, XS_LONG_PX), min(h, XS_LONG_PX)
            left, top = (w - cw) // 2, (h - ch) // 2
            img = img.crop((left, top, left + cw, top + ch))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGBA").convert("RGB") if "A" in img.mode or img.mode == "P" \
                else img.convert("RGB")
        if shrunk:
            # (a light unsharp mask and full-resolution colour: the browser
            # draws these 64 px at 28-64 device pixels, beside covers it
            # scales down from 200 px — measured over 120 covers at 56 px
            # against a Lanczos-scaled sm: 4:2:0 25.7 dB, 4:4:4 30.4 dB,
            # 4:4:4 + this mask 32.0 dB, at 0.15 / 0.21 / 0.24 of sm's bytes)
            img = img.filter(ImageFilter.UnsharpMask(radius=0.6, percent=60, threshold=0))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True, subsampling=0)
        return buf.getvalue()
    except Exception:                                   # noqa: BLE001
        return b""


def stamp(track_id: str, size: str) -> int | None:
    """(blocking) The cached ``size``'s mtime in ns, None when there is none."""
    try:
        return _art_path(track_id, size).stat().st_mtime_ns
    except OSError:
        return None


def store_xs_sync(track_id: str, data: bytes, sources: dict[str, int | None]) -> None:
    """(blocking) Store ``data`` as ``track_id``'s ``xs``, made from what
    ``sources`` (``{size: stamp(...)}`` taken BEFORE the source was read)
    stamped.  A source written meanwhile dropped ``xs`` before this write
    (``_write_art_sync``): then this ``xs`` is of the old picture and goes
    again — made from the new one at the next ask.  (A first ask of a cover
    not cached yet stamps no source; the extraction then caches ``full`` and
    ``sm``, so that ``xs`` goes too and is made from ``sm`` at the art_ready
    re-ask: one more 0.6 ms resize.)"""
    if not data:
        return
    _write_art_sync(track_id, data, "xs")
    if any(stamp(track_id, s) != st for s, st in sources.items()):
        _unlink_quiet(track_id, "xs")


def make_thumb(data: bytes, size: str) -> bytes:
    """(blocking) ``data`` as the ``size`` thumbnail (``THUMB_SIZES``); for
    ``xs`` ``b""`` when it cannot be read (``make_xs``)."""
    if size == "xs":
        return make_xs(data)
    from soniqboom.core.metadata import resize_cover
    return resize_cover(data, THUMB_PX[size])


# ── Where a track's cached cover came from ────────────────────────────────
#
# A track whose file has no picture shows its folder's image, cached under the
# TRACK's id like any other cover.  When that image is replaced or removed,
# those copies are stale (``api/art.refresh_changed_folders``) — but a cover
# the file itself carries must stay.  So a cover copied from the folder image
# gets an empty marker file beside the cache: ``src/<id[:2]>/<id[2:4]>/<id>.folder``.
# Removed with the track's covers (``_delete_art_sync``) and by
# ``unmark_from_folder`` when the track's own picture is cached.

def _folder_mark_path(track_id: str) -> Path:
    return get_art_cache_dir() / "src" / track_id[:2] / track_id[2:4] / f"{track_id}.folder"


def mark_from_folder(track_id: str) -> None:
    """(blocking) Note that ``track_id``'s cached cover is its folder's image."""
    p = _folder_mark_path(track_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    except OSError as exc:
        log.debug("folder mark of %s not written: %s", track_id, exc)


def unmark_from_folder(track_id: str) -> None:
    """(blocking) ``track_id``'s cached cover is its own (not the folder's)."""
    try:
        _folder_mark_path(track_id).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.debug("folder mark of %s not removed: %s", track_id, exc)


def is_from_folder(track_id: str) -> bool:
    """(blocking) Was ``track_id``'s cached cover copied from its folder's
    image (and marked so — covers cached before 2.1.2 carry no mark)?"""
    return _folder_mark_path(track_id).exists()


def _delete_art_sync(track_id: str) -> int:
    """Remove every cached art variant for one track.  Returns bytes freed."""
    unmark_from_folder(track_id)
    freed = 0
    for size in _ART_SIZES:
        p = _art_path(track_id, size)
        try:
            if p.exists():
                freed += p.stat().st_size
                p.unlink()
        except OSError:
            pass
    return freed


async def delete_art(track_id: str) -> int:
    """Remove cached art (every ``ART_SIZES``) for a single track.  Returns bytes freed."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _delete_art_sync, track_id)


def _delete_thumbs_sync(track_id: str) -> None:
    for size in THUMB_SIZES:
        _unlink_quiet(track_id, size)


async def delete_thumbs_batch(track_ids: list[str]) -> None:
    """Remove the xs / sm / lg thumbnails (not the full cover) of many tracks —
    for covers whose full image was just replaced; the thumbnails are made
    again from it when asked for."""
    if not track_ids:
        return
    loop = asyncio.get_event_loop()

    def _chunk(ids: list[str]) -> None:
        for tid in ids:
            _delete_thumbs_sync(tid)
    await asyncio.gather(*(
        loop.run_in_executor(None, _chunk, track_ids[i : i + 256])
        for i in range(0, len(track_ids), 256)
    ))


async def delete_art_batch(track_ids: list[str]) -> tuple[int, int]:
    """Remove cached art for many tracks in parallel.

    Returns ``(tracks_touched, bytes_freed)``.  A track counts as touched
    even if it had no cached art (call is still cheap — three stat() calls).
    """
    if not track_ids:
        return 0, 0
    loop = asyncio.get_event_loop()

    def _chunk(ids: list[str]) -> int:
        return sum(_delete_art_sync(tid) for tid in ids)
    # ~256 ids per executor job: one job per id queued 60K futures on the loop.
    freed_list = await asyncio.gather(*(
        loop.run_in_executor(None, _chunk, track_ids[i : i + 256])
        for i in range(0, len(track_ids), 256)
    ))
    return len(track_ids), sum(freed_list)
