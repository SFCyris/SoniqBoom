# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""On-demand ingest (a file played before any scan reached it) tags the row
with the scan root that OWNS it: the innermost registered root holding it,
component-wise — the scanner's rule (``scanner._innermost_root``).

Before, a bare ``startswith`` over the listed roots took the first hit:
``/Music2/x.wav`` went to ``/Music`` when ``/Music`` was listed first, and
``/Music``'s next scan pruned the row as an orphan (with its plays/rating),
after which ``/Music2``'s scan added it back as new.  Real scans of
generated files."""
from __future__ import annotations

import math
import struct
import uuid
import wave
from collections import OrderedDict
from pathlib import Path

import pytest

from soniqboom.api import fstree, stream
from soniqboom.core import availability, removals, scanner
from soniqboom.core import store as store_mod
from soniqboom.core.data import path_hash
from soniqboom.core.store import TrackStore


def _wav(p: Path, freq: float) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    rate = 8000
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
                               for i in range(rate)))


@pytest.fixture
def lib(tmp_path, monkeypatch, tmp_data_dir):
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    monkeypatch.setattr(scanner, "_scan_count", 0)
    monkeypatch.setattr(scanner, "_progress", scanner.ScanProgress())
    monkeypatch.setattr(scanner, "_scan_queue", [])
    monkeypatch.setattr(scanner, "_scan_task", None)
    monkeypatch.setattr(scanner, "_current_scan_dirs", frozenset())

    async def _none(*a, **k):
        return None
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", _none)
    monkeypatch.setattr("soniqboom.core.folder_album.refresh_album_caches", _none)
    for name in ("_TRACKS_META_CACHE", "_SCAN_ROOT_FULL_CACHE", "_STORE_RECURSIVE_CACHE",
                 "_DEDUP_MEMO", "_DIRECT_MEMO", "_BYID_MEMO", "_CAT_SORTED", "_ROOT_GEN"):
        monkeypatch.setattr(fstree, name, {})
    monkeypatch.setattr(fstree, "_NAT_LISTINGS", OrderedDict())
    removals.reset_for_tests()
    availability.reset_for_tests()
    base = (tmp_path / "lib").resolve()
    _wav(base / "Music" / "a.wav", 300)
    _wav(base / "Music2" / "b.wav", 360)
    _wav(base / "Music" / "Box" / "CD2" / "c.wav", 420)
    s.base = base
    yield s
    removals.reset_for_tests()
    availability.reset_for_tests()


async def _ingest(path: Path):
    p = str(path)
    return await stream._ingest_on_demand(str(uuid.uuid5(uuid.NAMESPACE_URL, p)), p)


@pytest.mark.asyncio
@pytest.mark.parametrize("music_first", [True, False])
async def test_a_sibling_roots_file_gets_its_own_root_in_either_list_order(lib, music_first):
    music, music2 = str(lib.base / "Music"), str(lib.base / "Music2")
    for r in ([music, music2] if music_first else [music2, music]):
        lib.upsert_scan_dir(r)
    t = await _ingest(lib.base / "Music2" / "b.wav")
    assert t is not None
    assert lib.get_track(t.id)["scan_root_hash"] == path_hash(music2)


@pytest.mark.asyncio
@pytest.mark.parametrize("outer_first", [True, False])
async def test_a_nested_file_gets_the_innermost_root(lib, outer_first):
    outer, inner = str(lib.base / "Music"), str(lib.base / "Music" / "Box" / "CD2")
    for r in ([outer, inner] if outer_first else [inner, outer]):
        lib.upsert_scan_dir(r)
    t = await _ingest(lib.base / "Music" / "Box" / "CD2" / "c.wav")
    assert lib.get_track(t.id)["scan_root_hash"] == path_hash(inner)
    t2 = await _ingest(lib.base / "Music" / "a.wav")
    assert lib.get_track(t2.id)["scan_root_hash"] == path_hash(outer)


@pytest.mark.asyncio
async def test_the_other_roots_scan_keeps_an_ingested_row_and_its_plays(lib):
    music, music2 = str(lib.base / "Music"), str(lib.base / "Music2")
    lib.upsert_scan_dir(music)                     # listed first: the old pick
    lib.upsert_scan_dir(music2)
    t = await _ingest(lib.base / "Music2" / "b.wav")
    lib.update_track_fields(t.id, {"play_count": 7})
    await scanner._run_scan([music])
    row = lib.get_track(t.id)
    assert row is not None, "Music's scan pruned Music2's row as an orphan"
    assert row.get("play_count") == 7
    assert row["scan_root_hash"] == path_hash(music2)
