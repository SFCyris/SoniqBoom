# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A tune whose length only its render tells (an AdLib tune is stored at 3:00):
the render's length is stored AND told to the open pages (``track_updated``),
after a play and after the next tune was rendered ahead — else the queue and
Track Info keep the placeholder."""
from __future__ import annotations

import asyncio
import wave

import pytest

from soniqboom.api import library, stream


class _T:
    def __init__(self, tid, path="/m/x.rol", duration=180.0):
        self.id, self.path, self.duration = tid, path, duration
        self.format = self.title = "t"
        self.genre = []


def _wav(path, secs):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(1000)
        w.writeframes(b"\0\0" * int(1000 * secs))
    return path


@pytest.fixture
def told(monkeypatch):
    from soniqboom.core import store as store_mod
    sent, wrote = [], []

    class _Store:
        def update_track_fields(self, tid, fields):
            wrote.append((tid, dict(fields)))

        def forget_waveforms(self, ids):
            pass

        def get_track(self, tid):
            return None

    async def broadcast(tid):
        sent.append((tid, len(wrote)))
    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())
    monkeypatch.setattr(library, "broadcast_track_updated", broadcast)
    return sent, wrote


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_corrected_length_is_told_once_stored(told, tmp_path):
    sent, wrote = told
    await stream._backfill_rendered_duration("a", _T("a"), _wav(tmp_path / "a.wav", 80.26),
                                             authoritative=True)
    await _settle()
    assert wrote == [("a", {"duration": 80.26})]
    assert sent == [("a", 1)]                       # (after the write, never before)


@pytest.mark.asyncio
async def test_nothing_is_told_when_the_length_stays_or_a_batch_writes_it(told, tmp_path):
    sent, wrote = told
    wav = _wav(tmp_path / "a.wav", 80.26)
    await stream._backfill_rendered_duration("a", _T("a", duration=80.26), wav, authoritative=True)
    await stream._backfill_rendered_duration("r", _T("r", duration=80.26), wav, authoritative=True,
                                             rev=7)          # (its revision only)
    await stream._backfill_rendered_duration("n", _T("n"), wav, subsong=2, authoritative=True)
    batch = []
    await stream._backfill_rendered_duration("b", _T("b"), wav, sink=batch)
    await _settle()
    assert batch == [("b", {"duration": 80.26})]
    assert sent == [] and wrote == [("r", {"duration_rev": 7})]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,ext,stored", [
    ("adlib", ".rol", 180.0), ("gme", ".nsf", None), ("uade", ".fc13", 0.0),
    ("hvl", ".hvl", 0.0), ("sc68", ".sc68", 0.0), ("sndh", ".sndh", 180.0),
    ("psf", ".psf", 0.0), ("midi", ".mid", 0.0), ("tracker", ".mod", 0.0)])
async def test_a_tune_rendered_ahead_stores_and_tells_its_length(told, tmp_path, kind, ext, stored):
    sent, wrote = told
    if stored is None:
        stored = float(stream.settings.sid_default_duration)
    await stream._prewarm_store_length("p", _T("p", "/m/x" + ext, stored),
                                       _wav(tmp_path / "p.wav", 12.5), kind, ext, 0)
    await _settle()
    assert wrote and wrote[0][1]["duration"] == 12.5
    assert sent == [("p", 1)]


@pytest.mark.asyncio
async def test_a_stated_length_survives_rendering_ahead(told, tmp_path):
    sent, wrote = told
    wav = _wav(tmp_path / "p.wav", 12.5)
    for kind, ext in (("midi", ".mid"), ("sc68", ".sc68"), ("sndh", ".sndh"), ("ym", ".ym")):
        await stream._prewarm_store_length("p", _T("p", duration=95.0), wav, kind, ext, 0)
    await _settle()
    assert sent == [] and wrote == []


@pytest.mark.asyncio
async def test_the_prewarm_of_an_adlib_tune_stores_its_length(told, tmp_path, monkeypatch):
    sent, wrote = told
    wav = _wav(tmp_path / "p.wav", 62.87)
    t = _T("p")

    async def render(*a, **k):
        return wav, "key"

    async def bare(tid, track, *a, **k):
        return track
    monkeypatch.setattr(stream, "render_chip_family", render)
    monkeypatch.setattr(stream, "_bare_play_track", bare)
    await stream._do_prewarm_render("p", tmp_path / "x.rol", ".rol", None, track=t)
    await _settle()
    assert wrote == [("p", {"duration": 62.87})] and sent == [("p", 1)]


# ── a first-play read of an online tune that ends after its render ──────────

@pytest.mark.asyncio
@pytest.mark.parametrize("read,kept", [(180.0, 80.26), (None, 80.26), ("default", 80.26),
                                       (95.0, 95.0)])
async def test_a_first_play_read_keeps_the_length_its_render_measured(monkeypatch, tmp_path,
                                                                      read, kept):
    from soniqboom.core import modland_catalog as mc, online_catalog as oc, scanner, source_twins
    if read == "default":
        monkeypatch.setattr(stream.settings, "sid_default_duration", 240)
        read = 240.0
    oc._load()
    cat = next(c for c in oc.REGISTRY.values() if "aminet" in c.key.lower())
    row = {"id": "t", "path": cat.root.rstrip("/") + "/mods/misc/x.rol", "title": "x",
           "format": "AdLib ROL", "dir_hash": "d", "scan_root_hash": "s", "duration": 0}
    merged = []

    class _Store:
        def get_track(self, tid):
            return dict(row)

        def get_config(self, *a):
            return None

        def upsert_tracks_batch(self, rows):
            merged.extend(rows)

    def extract(local, tid, name):
        row["duration"] = 80.26                    # the render ends while the file is read
        return {"title": "x", "format": "AdLib ROL", "duration": read}

    async def told(tid):
        return None
    from soniqboom.core import store as store_mod
    monkeypatch.setattr(oc, "_store", lambda: _Store())
    monkeypatch.setattr(store_mod, "get_store", lambda: _Store())
    monkeypatch.setattr(mc, "_extract_copy", extract)
    monkeypatch.setattr(cat, "loose_facts", lambda rel: None, raising=False)
    monkeypatch.setattr(cat, "after_merge", lambda *a: None, raising=False)
    monkeypatch.setattr(scanner, "_spawn_scene_autoapply", lambda: None)
    monkeypatch.setattr(source_twins, "schedule", lambda: None)
    monkeypatch.setattr(library, "broadcast_track_updated", told)
    f = tmp_path / "x.rol"
    f.write_bytes(b"x")
    await cat._merge("t", f)
    assert [r["duration"] for r in merged] == [kept]
