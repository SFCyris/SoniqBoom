# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Oktalyzer modules cut short (core/oktalyzer.py, GitHub #49).

Copies of some Oktalyzer modules are cut off part-way (the three of the
report, on Modland: ``freestyle.okta`` keeps a third of its stated 130,580
bytes).  uade's Oktalyzer player runs wild on one and never starts playing
— its ``-g`` probe and a render run until killed — while libopenmpt plays
it, the missing parts silent.  So: the scan reads a cut one with libopenmpt
and badges it ``partial`` (``corrupt`` with no sample data at all — its play
answers 415), and a play renders it with libopenmpt, also for a track
indexed before (which then gets the badge, and a length).  A whole one
stays uade's.

The modules here are made by ``_okt`` (two square-wave samples, one
pattern): whole, uade plays it; cut, uade never starts — as the report's.
"""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
import sys
from pathlib import Path

import pytest

from soniqboom.core import oktalyzer


def _chunk(cid: bytes, body: bytes) -> bytes:
    return cid + struct.pack(">I", len(body)) + body


def _okt(samples: int = 2, patterns: int = 1, *, sbod: "int | None" = None,
         pbod: "int | None" = None) -> bytes:
    """An Oktalyzer module: ``samples`` square-wave samples of 4096 bytes,
    ``patterns`` patterns of 64 rows; ``sbod`` / ``pbod``: how many of
    their chunks to write (fewer: missing)."""
    samp = bytearray()
    for i in range(36):
        samp += ((b"synth%d" % i).ljust(20, b"\0") + struct.pack(">IHHBBH", 4096, 0, 0, 0, 64, 1)
                 if i < samples else bytes(32))
    rows, ch = 64, 4
    pat = bytearray(struct.pack(">H", rows) + bytes(rows * ch * 4))
    for r in range(0, rows, 8):
        o = 2 + r * ch * 4
        pat[o:o + 8] = bytes([13 + (r // 8) % 12, 0, 0, 0, 1 + (r // 8) % 12,
                              min(1, max(0, samples - 1)), 0, 0])
    wave = bytes(60 if (i // 16) % 2 else 196 for i in range(4096))
    out = (b"OKTASONG" + _chunk(b"CMOD", bytes(8)) + _chunk(b"SAMP", bytes(samp))
           + _chunk(b"SPEE", struct.pack(">H", 6)) + _chunk(b"SLEN", struct.pack(">H", patterns))
           + _chunk(b"PLEN", struct.pack(">H", patterns))
           + _chunk(b"PATT", bytes(range(patterns)) + bytes(128 - patterns)))
    for _ in range(patterns if pbod is None else pbod):
        out += _chunk(b"PBOD", bytes(pat))
    for _ in range(samples if sbod is None else sbod):
        out += _chunk(b"SBOD", wave)
    return out


WHOLE = _okt()
CUT = WHOLE[:len(WHOLE) - 4096 - 2000]          # 2nd sample gone, the 1st part-way
NO_SAMPLES = _okt(sbod=0, pbod=1)[:-200]        # no sample data, its pattern cut


# ── telling a cut module ─────────────────────────────────────────────────────

@pytest.mark.parametrize("data, want", [
    (WHOLE, None),
    (CUT, (2, 1, 1, 1, 0, 0)),
    (NO_SAMPLES, (2, 2, 0, 1, 0, 1)),
    (_okt(patterns=3, pbod=2)[:-3000], (2, 0, 1, 3, 1, 0)),   # cut in its 2nd sample, a pattern missing
    (WHOLE[:len(WHOLE) - 4096 - 4], (2, 1, 0, 1, 0, 0)),     # cut inside a chunk header
    # (a chunk left out, the file ending where a chunk does: uade never
    # starts on it either — verified with uade 3.05)
    (_okt(sbod=1), (2, 1, 0, 1, 0, 0)),
    (_okt(patterns=3, pbod=1), (2, 0, 0, 3, 2, 0)),
    # (cut only inside its last sample, every chunk there: uade plays it —
    # not judged; nor a file with something else where a chunk header should be)
    (WHOLE[:-100], None),
    (WHOLE[:-2000], None),
    (WHOLE[:2000] + b"\0" + WHOLE[2000:-3000], None),         # (a stray byte: the walk stops)
    (b"M.K." + bytes(2000), None),                    # not an Oktalyzer module
    (b"OKTASONG" + bytes(4), None),                   # no song headers: not ours to judge
])
def test_damage_counts_what_is_missing(data, want):
    c = oktalyzer.damage(data)
    got = None if c is None else (c.samples, c.samples_missing, c.samples_cut,
                                  c.patterns, c.patterns_missing, c.patterns_cut)
    assert got == want


def test_the_badge_words_and_the_file_read_agree(tmp_path):
    f = tmp_path / "x.okta"
    f.write_bytes(CUT)
    c = oktalyzer.file_damage(f)
    assert c == oktalyzer.damage(CUT)
    assert c.detail() == "incomplete module: 1 of its 2 samples is missing, 1 sample is incomplete"
    assert not c.silent
    assert oktalyzer.damage(NO_SAMPLES).silent
    assert oktalyzer.damage(NO_SAMPLES).detail() == "incomplete module: none of its samples are in the file"
    assert oktalyzer.file_damage(tmp_path / "gone.okta") is None


@pytest.mark.parametrize("name, yes", [("freestyle.okta", True), ("okta.freestyle", True),
                                       ("song.okt", False), ("song.mod", False)])
def test_the_names_uade_plays_with_its_oktalyzer_player(name, yes):
    assert oktalyzer.named(name) is yes


# ── the scan ─────────────────────────────────────────────────────────────────

@pytest.fixture
def no_uade_probe(monkeypatch):
    """Records every uade -g probe (none must run on a cut module)."""
    from soniqboom.core import metadata
    seen = []

    def probe(path):
        seen.append(Path(path).name)
        return {"_ok": True, "playername": "Oktalyzer", "subsongs": "cur 0 min 0 max 0"}
    monkeypatch.setattr(metadata, "uade_get_info", probe)
    return seen


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
@pytest.mark.parametrize("data, defect, detail", [
    (CUT, "partial", "incomplete module: 1 of its 2 samples is missing, 1 sample is incomplete"),
    (NO_SAMPLES, "corrupt", "incomplete module: none of its samples are in the file"),
])
def test_a_cut_module_is_read_by_libopenmpt_and_badged(tmp_path, no_uade_probe, data, defect,
                                                       detail):
    from soniqboom.core import metadata
    f = tmp_path / "freestyle.okta"
    f.write_bytes(data)
    m = metadata.extract(f, "t1")
    assert no_uade_probe == []                          # (uade never asked: it would hang)
    assert m.format == "Oktalyzer" and m.defect == defect and m.defect_detail == detail
    if defect == "partial":
        assert m.duration > 1                           # (libopenmpt's length)


def test_a_whole_module_stays_uade_s(tmp_path, no_uade_probe):
    from soniqboom.core import metadata
    f = tmp_path / "whole.okta"
    f.write_bytes(WHOLE)
    m = metadata.extract(f, "t1")
    assert no_uade_probe == ["whole.okta"] and not m.defect


# ── playback ─────────────────────────────────────────────────────────────────

def test_routing_sends_a_local_cut_module_to_libopenmpt(tmp_path):
    from soniqboom.api import stream
    cut, whole = tmp_path / "cut.okta", tmp_path / "okta.whole"
    cut.write_bytes(CUT)
    whole.write_bytes(WHOLE)
    assert stream._render_ident(str(cut)) == (".okt", False)
    assert stream._render_ident(str(whole))[1] is True
    # (a member or a remote file can't be read here: its play reads its copy)
    assert stream._render_ident(f"{tmp_path}/a.zip::cut.okta")[1] is True
    assert stream.okt_cut_route(".okta", True, cut) == oktalyzer.damage(CUT)
    assert stream.okt_cut_route(".okt", False, cut) == oktalyzer.damage(CUT)
    assert stream.okt_cut_route(".okta", True, whole) is None
    assert stream.okt_cut_route(".mod", False, cut) is None


@pytest.fixture
def store(monkeypatch):
    from soniqboom.core import availability, skip_rules, unplayable
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore
    s = TrackStore()
    monkeypatch.setattr(store_mod, "_store", s)
    availability.reset_for_tests()
    skip_rules.reset_for_tests()
    unplayable.reset_for_tests()
    yield s
    availability.reset_for_tests()
    skip_rules.reset_for_tests()
    unplayable.reset_for_tests()


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    from collections import OrderedDict
    from soniqboom.core import conversion_cache as cc
    monkeypatch.setattr(cc, "_meta", {})
    monkeypatch.setattr(cc, "_lru", OrderedDict())
    monkeypatch.setattr(cc, "_total_bytes", 0)
    monkeypatch.setattr(cc, "_recent_failures", OrderedDict())


def _app(monkeypatch):
    from fastapi import FastAPI
    from soniqboom.api import stream

    async def _ok(*a, **k):
        return None
    monkeypatch.setattr(stream, "_require_stream_auth", _ok)
    monkeypatch.setattr(stream, "_spawn_uade_vu", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(stream.router, prefix="/api")
    return app


def _old_track(store, f: Path, **kw) -> None:
    """A track as the scan indexed a cut module before: uade's, no length,
    no badge."""
    d = {"id": "t1", "title": f.stem, "artist": "", "album": "", "genre": ["Amiga", "Module"],
         "duration": 0.0, "format": "Oktalyzer", "path": str(f), "added_at": 1,
         "file_size": f.stat().st_size}
    d.update(kw)
    store.upsert_track(d)


def _audible(wav: bytes) -> float:
    """The RMS of a WAV's samples (16-bit PCM or 32-bit float), full scale 1."""
    fmt = struct.unpack("<H", wav[20:22])[0]
    i = wav.find(b"data")
    body = wav[i + 8:]
    a = array.array("f" if fmt == 3 else "h", body[: len(body) // 4 * 4])
    step = a[::7]
    scale = 1.0 if fmt == 3 else 32768.0
    return math.sqrt(sum((x / scale) ** 2 for x in step) / max(1, len(step)))


async def _get(app, path="/api/stream/t1", headers=None):
    import httpx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 timeout=120) as c:
        return await c.get(path, cookies={"sb_session": "x"}, headers=headers)


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_a_cut_module_plays_with_libopenmpt_and_an_old_track_learns_its_badge(
        tmp_path, store, monkeypatch):
    """Through the real ``/api/stream`` route: rendered by openmpt123 (uade
    never runs — it would not start), audible, and the track indexed before
    gets the scan's badge and libopenmpt's length."""
    from soniqboom.api import stream
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    monkeypatch.setattr(settings, "uade123_path", "/nonexistent/uade123")   # (never started)
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f)
    r = await _get(_app(monkeypatch))
    assert r.status_code == 200 and r.headers["x-rendered"] == "openmpt123"
    assert _audible(r.content) > 0.01
    t = store.get_track("t1")
    assert t["defect"] == "partial" and t["defect_detail"].startswith("incomplete module")
    assert t["duration"] > 1
    assert stream._render_ident(str(f), t) == (".okt", False)


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_a_cut_module_without_sample_data_answers_415_and_is_badged_corrupt(
        tmp_path, store, monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    monkeypatch.setattr(settings, "uade123_path", "/nonexistent/uade123")
    f = tmp_path / "never ending story.okta"
    f.write_bytes(NO_SAMPLES)
    _old_track(store, f)
    r = await _get(_app(monkeypatch))
    assert r.status_code == 415 and "none of its samples" in r.json()["detail"]
    t = store.get_track("t1")
    assert t["defect"] == "corrupt"
    from soniqboom.core import skip_rules
    assert "t1" in skip_rules.skip_ids(store)          # (passed by when a list plays through)


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_the_badge_never_replaces_another_defect_or_a_mark(tmp_path, store, monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f, defect="partial", defect_detail="a listener's words", duration=5.0)
    r = await _get(_app(monkeypatch))
    assert r.status_code == 200
    assert store.get_track("t1")["defect_detail"] == "a listener's words"
    # (nor a length: the backfill itself — a render's own length lands later)
    from soniqboom.api import stream
    store.update_track_fields("t1", {"duration": 5.0})
    assert await stream.okt_cut_note("t1", oktalyzer.damage(CUT), f) == 5.0
    assert store.get_track("t1")["duration"] == 5.0


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_a_play_reads_its_own_copy_when_the_routing_could_not(tmp_path, store, monkeypatch):
    """A share's or an online collection's file can't be read by the O(1)
    routing (``_render_ident``): the play checks the copy it renders."""
    from soniqboom.api import stream
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    monkeypatch.setattr(settings, "uade123_path", "/nonexistent/uade123")
    monkeypatch.setattr(stream, "_local_okt_cut", lambda *a, **k: None)
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f)
    assert stream._render_ident(str(f))[1] is True              # (uade's, as for a remote file)
    r = await _get(_app(monkeypatch))
    assert r.status_code == 200 and r.headers["x-rendered"] == "openmpt123"
    assert store.get_track("t1")["defect"] == "partial"


def test_the_record_routes_a_member_or_a_share_s_cut_file(tmp_path):
    """A share's file or an archive member can't be read by the O(1)
    routing: the record the scan (or a play) badged says so — the waveform,
    the renderer named, cast's cache key follow."""
    from soniqboom.api import stream
    from soniqboom.core import cast_render
    from soniqboom.core import store as store_mod
    t = {"id": "m1", "format": "Oktalyzer", "defect": "partial",
         "defect_detail": oktalyzer.damage(CUT).detail(), "path": "ftp://nas/m/freestyle.okta"}
    assert stream._render_ident(t["path"], t) == (".okt", False)
    assert stream._render_ident(f"{tmp_path}/a.zip::freestyle.okta", t) == (".okt", False)
    other = {**t, "defect_detail": "a listener's words"}
    assert stream._render_ident(t["path"], other)[1] is True
    s = store_mod.TrackStore()
    s.upsert_track({**t, "title": "x", "artist": "", "album": "", "genre": [], "duration": 1.0,
                    "added_at": 1, "file_size": 1})
    old = store_mod._store
    store_mod._store = s
    try:
        from soniqboom.core.conversion_cache import _cache_key
        assert cast_render.rendered_cache_key("m1", ".okta") == _cache_key("m1", "tracker", subsong=0)
    finally:
        store_mod._store = old


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_cast_renders_a_cut_module_with_libopenmpt(tmp_path, store, monkeypatch):
    """Cast / DLNA / AirPlay (``cast_render.prepare_source_for_stream``): a
    WAV libopenmpt rendered — never the raw file for ffmpeg — and 415 for
    one with no sample data."""
    from fastapi import HTTPException
    from soniqboom.config import settings
    from soniqboom.core import cast_render
    monkeypatch.setattr(cast_render, "_CHIP_KEYS", {})      # (this test's keys stay its own)
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    monkeypatch.setattr(settings, "uade123_path", "/nonexistent/uade123")
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f)
    path, kind = await cast_render.prepare_source_for_stream(track_id="t1", track_path=str(f))
    assert kind == "wav" and _audible(Path(path).read_bytes()) > 0.01
    from soniqboom.core.conversion_cache import _cache_key
    assert cast_render.rendered_cache_key("t1", ".okta") == _cache_key("t1", "tracker", subsong=0)
    assert store.get_track("t1")["defect"] == "partial"
    g = tmp_path / "never.okta"
    g.write_bytes(NO_SAMPLES)
    store.upsert_track({**store.get_track("t1"), "id": "t2", "path": str(g),
                        "defect": None, "defect_detail": None, "file_size": len(NO_SAMPLES)})
    with pytest.raises(HTTPException) as exc:
        await cast_render.prepare_source_for_stream(track_id="t2", track_path=str(g))
    assert exc.value.status_code == 415


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_endless_play_of_a_cut_module_is_libopenmpt_s(tmp_path, store, monkeypatch):
    """The web player's endless mode reads its own copy too (a member or a
    share's file the routing can't read)."""
    from soniqboom.api import stream
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    monkeypatch.setattr(settings, "uade123_path", "/nonexistent/uade123")
    monkeypatch.setattr(stream, "_local_okt_cut", lambda *a, **k: None)
    seen = []
    real = stream._endless_family

    async def spy(ext, uade_named, path):
        seen.append((ext, uade_named))
        return await real(ext, uade_named, path)
    monkeypatch.setattr(stream, "_endless_family", spy)
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f)
    # (a part: the whole is 3 hours of PCM, and this client keeps it in memory)
    r = await _get(_app(monkeypatch), "/api/stream/t1/endless", {"Range": "bytes=0-400043"})
    assert seen == [(".okt", False)]
    assert r.status_code in (200, 206) and len(r.content) > 44
    g = tmp_path / "never.okta"
    g.write_bytes(NO_SAMPLES)
    store.upsert_track({**store.get_track("t1"), "id": "t2", "path": str(g),
                        "defect": None, "defect_detail": None, "file_size": len(NO_SAMPLES)})
    r = await _get(_app(monkeypatch), "/api/stream/t2/endless")
    assert r.status_code == 415


@pytest.mark.skipif(not shutil.which("openmpt123"), reason="needs openmpt123")
async def test_a_copy_that_is_not_the_listed_file_is_never_badged(tmp_path, store, monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "openmpt123_path", shutil.which("openmpt123"))
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f, file_size=len(CUT) + 5000)            # (the library knows another size)
    r = await _get(_app(monkeypatch))
    assert r.status_code == 200 and r.headers["x-rendered"] == "openmpt123"
    assert store.get_track("t1").get("defect") is None


async def test_a_badged_module_whose_file_reads_whole_now_is_uade_s_again(tmp_path, store,
                                                                        monkeypatch):
    """Replaced or repaired: the play clears the badge and plays it with uade."""
    from soniqboom.api import stream
    seen = []

    async def uade_render(path, *a, **k):
        seen.append(Path(path).name)
        raise stream.HTTPException(599, "(the uade render was reached)")
    monkeypatch.setattr(stream, "_render_uade", uade_render)
    f = tmp_path / "freestyle.okta"
    f.write_bytes(CUT)
    _old_track(store, f, defect="partial", defect_detail=oktalyzer.damage(CUT).detail(),
               duration=7.0)                       # (indexed cut …)
    f.write_bytes(WHOLE)                           # (… repaired since: another size)
    assert stream._render_ident(str(f), store.get_track("t1")) == (".okt", False)   # (the record)
    r = await _get(_app(monkeypatch))
    assert seen == ["freestyle.okta"] and r.status_code == 599
    t = store.get_track("t1")
    assert t.get("defect") is None and t.get("defect_detail") is None
    assert stream._render_ident(str(f), t)[1] is True


async def test_a_play_that_joins_a_prewarm_s_stopped_render_takes_it_as_its_look(
        tmp_path, monkeypatch):
    """A play waiting on a prewarm's render that never started gets that
    refusal (not a generic error) and counts it: its next play marks."""
    from soniqboom.core import unplayable
    from soniqboom.core import conversion_cache as cc
    unplayable.reset_for_tests()
    first = unplayable.RenderRefusal(502, "no sound", renderer="uade123",
                                     why="never starts playing this file", diagnosed=False,
                                     slow=True)
    first.from_prewarm = True
    calls = []

    async def verify(exc, render_fn, fmt, ctx, took):
        calls.append((exc.why, ctx.track_id, ctx.prewarm))
        raise exc
    monkeypatch.setattr(unplayable, "_verify", verify)
    unplayable.set_play("t1", tmp_path / "x.okta", bare=True, remote=False)
    with pytest.raises(unplayable.RenderRefusal) as exc:
        await unplayable.joined(first, "uade")
    assert exc.value.detail == "no sound" and calls == [("never starts playing this file", "t1", False)]
    calls.clear()
    first.from_prewarm = False                     # (another play's render: never a second look)
    with pytest.raises(unplayable.RenderRefusal):
        await unplayable.joined(first, "uade")
    assert calls == []
    first.from_prewarm = True                      # (two waiters on one render: one look)
    for _ in range(2):
        with pytest.raises(unplayable.RenderRefusal):
            await unplayable.joined(first, "uade")
    assert len(calls) == 1
    try:
        cc._note_failure_from("k1", first)
        assert cc._recent_refusals.get("k1") is first   # (kept for a waiter …)
        cc.note_render_failure("k1", 502, "no sound")
        assert cc.recent_refusal("k1") is None          # (… /render-status names verified ones only)
    finally:
        cc._recent_refusals.pop("k1", None)
        cc._recent_failures.pop("k1", None)
        unplayable.reset_for_tests()
