# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Covers of network-share tracks with no cached copy are recovered in the
background (``core/cover_fill``): per share, one at a time on the ``scan``
lane, paced, capped per round, from exact tag windows (never the whole file,
never the old front budgets of 512 KB – 1.5 MB), waiting while a scan runs or
on-demand covers are being recovered, skipping offline shares and stopping
after repeated read failures.  The on-demand path (``art_backfill``) keeps its
``browse`` lane."""
from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from soniqboom.core import (art_backfill, art_cache, availability, catalogue, cover_fill,
                            filesource, scanner)
from soniqboom.core import store as store_mod
from soniqboom.core.data import path_hash
from soniqboom.core.filesource import FileSource
from soniqboom.core.store import TrackStore

ROOT = "ftp://nas.invalid/Music"


def _jpeg(px: int = 400) -> bytes:
    from PIL import Image
    img = Image.frombytes("RGB", (px, px), os.urandom(px * px * 3))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=60)
    return buf.getvalue()


def _tagged(tmp: Path, name: str, codec: str, *, cover: bytes | None,
            faststart: bool = False, picture_last: bool = False, secs: int = 30) -> Path:
    from mutagen import File as MFile
    from mutagen.flac import Picture
    from mutagen.id3 import APIC
    from mutagen.mp4 import MP4Cover
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")
    f = tmp / name
    args = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=f=440:d={secs}",
            "-c:a", codec, "-metadata", "title=T", "-metadata", "artist=A"]
    if faststart:
        args += ["-movflags", "+faststart"]
    if subprocess.run(args + [str(f)], capture_output=True).returncode:
        pytest.skip(f"ffmpeg can't encode {codec}")
    if cover is not None:
        m = MFile(str(f))
        if f.suffix == ".flac":
            pic = Picture()
            pic.data, pic.type, pic.mime = cover, 3, "image/jpeg"
            m.add_picture(pic)
        elif f.suffix == ".mp3":
            m.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="c", data=cover))
        else:
            m["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        m.save()
        if picture_last:                    # a 200 KB comment block before the PICTURE
            m = MFile(str(f))
            m["lyrics"] = "la " * 70_000
            m.save()
            codes = [b.code for b in MFile(str(f)).metadata_blocks]
            assert codes.index(4) < codes.index(6), codes
    return f


class _Src(FileSource):
    """Serves a local folder as a share with real range reads; records every
    read (path, offset, bytes, lane)."""

    def __init__(self, folder: Path, *, fail: bool = False):
        self.folder, self.fail = folder, fail
        self.reads: list[tuple[str, int, int, str]] = []
        self.whole = 0

    def _data(self, p: str) -> bytes:
        if self.fail:
            raise TimeoutError("share busy")
        return (self.folder / p.lstrip("/")).read_bytes()

    def read_partial(self, p, n, *, lane="scan"):
        d = self._data(p)[:n]
        self.reads.append((p, 0, len(d), lane))
        return d

    def read_at(self, p, off, n, *, lane="scan"):
        d = self._data(p)[off:off + n]
        self.reads.append((p, off, len(d), lane))
        return d

    def read_file(self, p, *, lane="stream"):
        self.whole += 1
        return self._data(p)

    def walk(self, top):
        return iter(())

    def list_dir(self, p):
        return []

    def is_dir(self, p):
        return (self.folder / p.lstrip("/")).is_dir()

    def stat(self, p, **_kw):
        raise AssertionError("no stat: the cover fill reads tag windows only")

    def close(self):
        pass

    def bytes_read(self, p: str | None = None) -> int:
        return sum(n for q, _o, n, _l in self.reads if p is None or q == p)


@pytest.fixture
def env(monkeypatch, tmp_path):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "art_cache_dir", str(tmp_path / "art"))
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(filesource, "_active_sources", {})
    monkeypatch.setattr(scanner, "_current_remote_dirs", set())
    monkeypatch.setattr(scanner, "_current_scan_dirs", frozenset())
    monkeypatch.setattr(scanner, "_scan_queue", [])
    monkeypatch.setattr(cover_fill, "_PACE_S", 0.0)
    monkeypatch.setattr(cover_fill, "_WAIT_POLL_S", 0.01)
    for name in ("_tasks", "_failed_at", "_last_count", "_last_done", "_last_cap", "_sample",
                 "status"):
        monkeypatch.setattr(cover_fill, name, {})
    for name in ("_again", "_no_picture"):
        monkeypatch.setattr(cover_fill, name, set())
    monkeypatch.setattr(cover_fill, "_started", False)
    availability.reset_for_tests()
    share = tmp_path / "share"
    share.mkdir()
    src = _Src(share)
    filesource.register_source(ROOT, src)
    s.upsert_scan_dir(ROOT)
    yield s, share, src
    cover_fill.stop()
    availability.reset_for_tests()


def _add(store, rel: str, tid: str, *, cover=True, size=0) -> str:
    store.upsert_track({"id": tid, "path": f"{ROOT}:/{rel}", "title": tid, "format": "MP3",
                        "duration": 30.0, "file_size": size,
                        "cover_art": f"/api/art/{tid}" if cover else None,
                        "scan_root_hash": path_hash(ROOT)})
    return tid


def _put(share: Path, f: Path, rel: str) -> int:
    dest = share / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(f, dest)
    return dest.stat().st_size


# ── candidates ─────────────────────────────────────────────────────────────

def test_candidates_are_uncached_window_formats_with_a_cover(env, tmp_path):
    store, _share, _src = env
    _add(store, "A/a.mp3", "a")
    _add(store, "A/b.flac", "b")
    _add(store, "A/c.mp3", "c", cover=False)                  # the scan saw no cover
    _add(store, "A/d.m4a", "d")
    art_cache._write_art_sync("d", b"x", "sm")                 # cached already
    _add(store, "A/e.ogg", "e")                                # no exact window
    _add(store, "A/f.zip::g.mp3", "f")                         # an archive member
    _add(store, "A/h.mp3", "h")
    cover_fill._no_picture.add("h")                            # read before: no picture
    local = str(tmp_path.resolve())
    store.upsert_scan_dir(local)
    store.upsert_track({"id": "l", "path": f"{local}/x.mp3", "cover_art": "/api/art/l",
                        "scan_root_hash": path_hash(local)})
    missing, rows = cover_fill.candidates(store, ROOT)
    assert [r["id"] for r in rows] == ["a", "b"]
    assert missing == 5                                        # a, b, e, f, h
    assert cover_fill.candidates(store, local) == (0, [])
    catalogue.register_root("ftp://cat.invalid/pub", key="modland", label="Modland")
    try:
        store.upsert_scan_dir("ftp://cat.invalid/pub")
        assert cover_fill._share_roots(store) == [ROOT]
    finally:
        catalogue.unregister_root("ftp://cat.invalid/pub")


# ── exact windows ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,codec,kw", [
    ("t.mp3", "libmp3lame", {}),
    ("t.flac", "flac", {}),
    ("t.flac", "flac", {"picture_last": True}),       # a 200 KB block before the PICTURE
    ("t.m4a", "aac", {"secs": 180}),                  # moov at the end
    ("t.m4a", "aac", {"faststart": True, "secs": 180}),
])
def test_one_cover_is_read_from_its_tag_window_on_the_scan_lane(env, tmp_path, name, codec, kw):
    store, share, src = env
    cover = _jpeg(300)
    f = _tagged(tmp_path, name, codec, cover=cover, **kw)
    size = _put(share, f, f"A/{name}")
    tid = _add(store, f"A/{name}", "t1", size=size)
    outcome, _n = cover_fill.fill_one({"id": tid, "path": f"{ROOT}:/A/{name}", "file_size": size})
    assert outcome == "stored"
    assert {lane for *_x, lane in src.reads} == {"scan"}
    assert src.whole == 0
    got = src.bytes_read()
    assert got < size
    # the cover's own bytes plus the window's fixed reads (64 KB front, the
    # MP3's first frames; the MP4 front of 256 KB and the moov's sample
    # tables) — never the whole file
    limit = len(cover) + (262_144 + 80_000 if name.endswith(".m4a") else 90_000)
    assert got <= limit, (got, limit)
    for size in ("full", "xs", "sm", "lg"):
        assert art_cache.art_exists(tid, size), size
    from PIL import Image
    with Image.open(art_cache._art_path(tid, "xs")) as im:      # (the list-row tier, UX6 R12)
        assert im.size == (64, 64)
    assert not list((tmp_path / "art").rglob("*.tmp"))
    if name.endswith(".m4a"):
        return
    # what the on-demand path reads for the same cover: its front budget
    src.reads.clear()
    data, _mime = art_backfill._fetch_remote_cover(f"{ROOT}:/A/{name}", size,
                                                   os.path.splitext(name)[1])
    assert data == cover
    assert src.bytes_read() > got
    assert {lane for *_x, lane in src.reads} == {"browse"}      # (on demand: unchanged)


def test_a_file_without_a_picture_is_not_read_again(env, tmp_path):
    store, share, src = env
    f = _tagged(tmp_path, "n.flac", "flac", cover=None)
    size = _put(share, f, "A/n.flac")
    _add(store, "A/n.flac", "n", size=size)
    out = asyncio.run(cover_fill._round(ROOT))
    assert out["none"] == 1 and out["stored"] == 0
    assert src.bytes_read() < 70_000
    src.reads.clear()
    out = asyncio.run(cover_fill._round(ROOT))
    assert src.reads == [] and out["missing"] == 1


# ── rounds ─────────────────────────────────────────────────────────────────

def _share_of_mp3s(env, tmp_path, n: int) -> list[str]:
    store, share, _src = env
    f = _tagged(tmp_path, "m.mp3", "libmp3lame", cover=_jpeg(200))
    ids = []
    for i in range(n):
        size = _put(share, f, f"A/{i:02d}.mp3")
        ids.append(_add(store, f"A/{i:02d}.mp3", f"m{i:02d}", size=size))
    return ids


def test_a_round_stores_every_candidate_up_to_the_cap(env, tmp_path, monkeypatch):
    ids = _share_of_mp3s(env, tmp_path, 5)
    monkeypatch.setattr(cover_fill, "ROUND_CAP", 3)
    out = asyncio.run(cover_fill._round(ROOT))
    assert (out["missing"], out["stored"], out["ended"]) == (5, 3, "cap")
    assert [art_cache.art_exists(t, "full") for t in ids] == [True] * 3 + [False] * 2
    out = asyncio.run(cover_fill._round(ROOT))                 # the next round: the rest
    assert (out["missing"], out["stored"], out["ended"]) == (2, 2, "done")


def test_a_round_waits_while_a_scan_runs_and_while_on_demand_covers_load(env, tmp_path, monkeypatch):
    _store, _share, src = env
    _share_of_mp3s(env, tmp_path, 2)
    from collections import OrderedDict
    monkeypatch.setattr(art_backfill, "_pending", OrderedDict())

    async def go():
        scanner._current_remote_dirs.add("smb://other.invalid/x")
        art_backfill._pending["zz"] = object()
        task = asyncio.ensure_future(cover_fill._round(ROOT))
        await asyncio.sleep(0.2)
        assert src.reads == [] and cover_fill.status[ROOT].get("waiting") == "scan"
        scanner._current_remote_dirs.clear()
        await asyncio.sleep(0.2)
        assert src.reads == [] and cover_fill.status[ROOT].get("waiting") == "on-demand covers"
        art_backfill._pending.pop("zz")
        return await asyncio.wait_for(task, 10)

    out = asyncio.run(go())
    assert out["stored"] == 2


def test_a_round_waits_while_the_share_streams(env, tmp_path):
    _store, _share, src = env
    _share_of_mp3s(env, tmp_path, 1)

    async def go():
        src._in_use_stream = 1
        task = asyncio.ensure_future(cover_fill._round(ROOT))
        await asyncio.sleep(0.2)
        assert src.reads == [] and cover_fill.status[ROOT].get("waiting") == "playback"
        src._in_use_stream = 0
        return await asyncio.wait_for(task, 10)

    assert asyncio.run(go())["stored"] == 1


def test_a_real_ftp_share_streaming_is_seen_on_its_connection_pool(env, monkeypatch):
    # The stream lane's counters live on the share's connection pool (shared by
    # every share of that server and sign-in), not on the source; the pool is
    # looked up, never created (a new pool would open connections).
    monkeypatch.setattr(filesource, "_FTP_POOLS", {})
    ftp = filesource.FTPFileSource("127.0.0.1", port=1, remote_path="/Music")
    filesource.register_source(ROOT, ftp)
    assert cover_fill._stream_busy(ROOT) is False
    assert filesource._FTP_POOLS == {}

    class _Pool:
        _in_use_stream = 0
        _waiting_stream = 0

    pool = _Pool()
    filesource._FTP_POOLS[(ftp._host, ftp._port, ftp._username, ftp._password,
                           ftp._encoding)] = pool
    assert cover_fill._stream_busy(ROOT) is False
    pool._in_use_stream = 1
    assert cover_fill._stream_busy(ROOT) is True
    pool._in_use_stream, pool._waiting_stream = 0, 1
    assert cover_fill._stream_busy(ROOT) is True
    filesource._FTP_POOLS.clear()                          # (nothing to close)


def test_an_offline_share_is_not_read(env, tmp_path):
    store, _share, src = env
    _share_of_mp3s(env, tmp_path, 2)
    store._scan_dirs[ROOT]["status"] = "unavailable"
    availability.reset_for_tests()
    out = asyncio.run(cover_fill._round(ROOT))
    assert out["ended"] == "offline" and src.reads == []
    store._scan_dirs[ROOT]["status"] = None
    filesource._active_sources.pop(ROOT)                       # (no connected source)
    availability.reset_for_tests()
    assert asyncio.run(cover_fill._round(ROOT))["ended"] == "offline"


def test_repeated_read_failures_end_the_round(env, tmp_path):
    _store, _share, src = env
    _share_of_mp3s(env, tmp_path, 9)
    calls = []
    real = src._data

    def failing(p):
        calls.append(p)
        raise TimeoutError("share busy")

    src._data = failing
    out = asyncio.run(cover_fill._round(ROOT))
    assert out["ended"] == "failing" and out["failed"] == cover_fill._MAX_CONSECUTIVE_FAILS
    assert len(calls) == cover_fill._MAX_CONSECUTIVE_FAILS
    src._data = real
    out = asyncio.run(cover_fill._round(ROOT))                 # failed ones cool down
    assert out["stored"] == 9 - cover_fill._MAX_CONSECUTIVE_FAILS


def test_scans_schedule_rounds_only_after_start_and_not_again_for_an_unchanged_share(
        env, tmp_path, monkeypatch):
    store, _share, src = env
    ids = _share_of_mp3s(env, tmp_path, 2)

    async def go():
        cover_fill.after_remote_scan(ROOT)
        assert cover_fill._tasks == {}
        cover_fill.start()                                     # (the server is up)
        assert set(cover_fill._tasks) == {ROOT}
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT]["stored"] == 2
        # a scan of the unchanged share soon after: no round (no count, no stats)
        first = cover_fill.status[ROOT]
        cover_fill.after_remote_scan(ROOT)
        assert cover_fill._tasks == {}
        # a scan that changed the share's track count: a round
        _add(store, "B/new.mp3", "new", cover=False)
        cover_fill.after_remote_scan(ROOT)
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT] is not first
        assert (cover_fill.status[ROOT]["missing"], cover_fill.status[ROOT]["stored"]) == (0, 0)
        # an unchanged share whose last round finished long ago: a round
        art_cache._art_path(ids[1], "sm").unlink()
        art_cache._art_path(ids[1], "full").unlink()
        monkeypatch.setattr(cover_fill, "_RECOUNT_MIN_S", 0.0)
        cover_fill.after_remote_scan(ROOT)
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT]["stored"] == 1

    asyncio.run(go())


def test_a_cleared_image_cache_brings_the_next_scans_round_back(env, tmp_path):
    _store, _share, src = env
    ids = _share_of_mp3s(env, tmp_path, 2)

    async def go():
        cover_fill.start()
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        cover_fill.after_remote_scan(ROOT)
        assert cover_fill._tasks == {}                         # (unchanged: no round)
        for tid in ids:                                        # "Clear image cache"
            for size in ("full", "sm", "lg"):
                art_cache._art_path(tid, size).unlink()
        cover_fill.after_remote_scan(ROOT)
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT]["stored"] == 2

    asyncio.run(go())


def test_a_round_that_hit_the_cap_is_not_followed_by_another_within_the_gap(
        env, tmp_path, monkeypatch):
    _store, _share, src = env
    _share_of_mp3s(env, tmp_path, 3)
    monkeypatch.setattr(cover_fill, "ROUND_CAP", 1)

    async def go():
        cover_fill.start()
        cover_fill.after_remote_scan(ROOT)                     # (asked again while it runs)
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT]["stored"] == 1
        assert cover_fill.status[ROOT]["ended"] == "cap"
        cover_fill.after_remote_scan(ROOT)
        assert cover_fill._tasks == {}                         # (within _CAP_GAP_S)
        monkeypatch.setattr(cover_fill, "_CAP_GAP_S", 0.0)
        cover_fill.after_remote_scan(ROOT)
        await asyncio.wait_for(cover_fill._tasks[ROOT], 10)
        assert cover_fill.status[ROOT]["stored"] == 1

    asyncio.run(go())


def test_a_flac_whose_blocks_cannot_be_walked_is_left_to_the_on_demand_path(env, tmp_path):
    store, share, src = env
    f = share / "A" / "odd.flac"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"fLaC" + bytes([0x7F, 0, 0, 4]) + b"\0" * 4 + b"\0" * 70_000)  # invalid block type
    _add(store, "A/odd.flac", "odd", size=f.stat().st_size)
    out = asyncio.run(cover_fill._round(ROOT))
    assert (out["skipped"], out["none"], out["stored"]) == (1, 0, 0)
    src.reads.clear()
    assert asyncio.run(cover_fill._round(ROOT))["missing"] == 1 and src.reads == []
