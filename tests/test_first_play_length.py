# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The length a first play declares while its tune still renders.

A live render's answer states a Content-Length when the length is known; one
longer than the render leaves the body short.  Two renderers declared one they
didn't play to:

* AHX: uade ends a render after 20 s of silence, so a song that stays quiet
  for longer before it loops ends before its song end.
* C64 Sidplayer: the 30-minute cap stood in for a length nobody knows yet.
"""
from __future__ import annotations

import asyncio
import shutil
import stat
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom.api import stream
from soniqboom.core import metadata as md

TD = Path(__file__).resolve().parent.parent / "internal" / "testdata"
AHX = TD / "tracker" / "agony end.ahx"                       # 105.07 s, no silence
LHA = TD / "archives" / "AHXSONGS.LHA"
# (member, song end, where uade ends it: 20 s into its silence)
QUIET = "JaZz^Jolly\\Misc\\AHX.Fun in the Sun.ahx", 57.7, 47.0


def _hvl() -> str:
    binary = asyncio.run(stream._hvl2wav_with_length())
    if not binary:
        pytest.skip("no hvl2wav and no compiler for it")
    return binary


def _quiet_song(tmp_path: Path) -> Path:
    from soniqboom.core.source_bytes import read_source_bytes
    if not LHA.is_file():
        pytest.skip("AHXSONGS.LHA absent")
    data = read_source_bytes(f"{LHA}::{QUIET[0]}")
    if not data:
        pytest.skip("the AHX song can't be read from the archive here")
    f = tmp_path / "fun.ahx"
    f.write_bytes(data)
    return f


def _fake_hvl(tmp_path: Path, wav: "Path | None") -> str:
    """An hvl2wav that writes ``wav`` as its output (None: writes nothing)."""
    f = tmp_path / "hvl2wav"
    f.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in -o*) out="${a#-o}";; esac; done\n'
                 + (f'cp "{wav}" "$out"\n' if wav else ""))
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return str(f)


def _wav(p: Path, *parts: "tuple[float, int]") -> Path:
    """An 8 kHz stereo WAV: (seconds, level) square-wave stretches."""
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        for secs, level in parts:
            hi, lo = level.to_bytes(2, "little", signed=True), (-level).to_bytes(2, "little", signed=True)
            w.writeframes((hi * 2 + lo * 2) * int(secs * 4000))
    return p


@pytest.mark.parametrize("parts,quiet", [
    ([(20, 5000), (14, 0), (5, 5000)], False),               # a pause uade plays through
    ([(20, 5000), (16, 0), (5, 5000)], True),                # … in the middle
    ([(20, 5000), (30, 300)], True),                         # a faint ending (1 % is uade's limit)
    ([(60, 1500)], False),                                   # a quiet tune is not silence
])
def test_a_long_silence_is_found(tmp_path, parts, quiet):
    binary = _fake_hvl(tmp_path, _wav(tmp_path / "in.wav", *parts))
    assert stream._ahx_has_long_silence(binary, AHX, 0) is quiet


def test_a_song_that_cannot_be_checked_counts_as_quiet(tmp_path):
    assert stream._ahx_has_long_silence(_fake_hvl(tmp_path, None), AHX, 0) is True
    assert stream._ahx_has_long_silence(str(tmp_path / "missing"), AHX, 0) is True


def _declared(monkeypatch, src: Path, known: float) -> "tuple[float, float]":
    """(declared length, stop time) of uade's render of ``src``."""
    seen = {}

    async def render(path, *a, **kw):
        seen.update(kw)
        return path
    monkeypatch.setattr(stream, "_render_uade_file", render)
    asyncio.run(stream._render_uade_tune(src, expected_seconds=known))
    return seen["expected_seconds"], seen["stop_after_s"]


def test_an_ahx_song_declares_its_length_unless_silence_ends_it_first(monkeypatch, tmp_path):
    _hvl()
    if AHX.is_file():
        assert _declared(monkeypatch, AHX, 0.0) == (105.07, 105.07)
    song, (_m, end, played) = _quiet_song(tmp_path), QUIET
    declared, stop = _declared(monkeypatch, song, 0.0)
    assert declared == 0.0 and abs(stop - end) < 0.2
    assert _declared(monkeypatch, song, end)[0] == 0.0       # (stored from the song, not a render)
    assert _declared(monkeypatch, song, played)[0] == played  # (learnt from a render)


@pytest.mark.skipif(not shutil.which("uade123"), reason="uade123 missing")
def test_the_quiet_ahx_render_ends_where_no_length_was_promised(tmp_path):
    _hvl()
    song = _quiet_song(tmp_path)
    out = asyncio.run(stream._render_uade(song))
    try:
        with wave.open(str(out)) as w:
            assert abs(w.getnframes() / w.getframerate() - QUIET[2]) < 1.0
    finally:
        out.unlink()


def test_a_sidplayer_song_declares_only_a_length_a_render_had(monkeypatch, tmp_path):
    song = tmp_path / "a.mus"
    song.write_bytes(b"\0" * 64)
    seen = []

    async def tail(cmd, src, live_key, **kw):
        seen.append((kw["expected_seconds"], kw["stop_after_s"]))
        return src
    monkeypatch.setattr(stream, "_renderer_or_501", lambda *a: "sidplayfp")
    monkeypatch.setattr(stream, "_tail_render", tail)
    for known in (0.0, 204.3):
        asyncio.run(stream._render_sidplayer(song, live_key="k", expected_seconds=known)).unlink()
    assert seen == [(0.0, float(md.SIDPLAYER_MAX_S)), (204.3, float(md.SIDPLAYER_MAX_S))]


def test_the_stored_sidplayer_length_is_the_one_declared():
    t = SimpleNamespace(format=md.C64_SIDPLAYER_FORMAT, duration=204.3)
    assert stream._sidplayer_seconds(t) == 204.3
    assert stream._sidplayer_seconds({"format": md.C64_SIDPLAYER_FORMAT, "duration": None}) == 0.0
    # (3.23 s: what an older render of a song with a quiet intro stored)
    assert stream._sidplayer_seconds({"format": md.C64_SIDPLAYER_FORMAT, "duration": 3.23}) == 0.0
    assert stream._sidplayer_seconds({"format": "PSF", "duration": 90.0}) == 0.0
    assert stream._sidplayer_seconds(None) == 0.0


# ── The answer itself ─────────────────────────────────────────────────────────

MUS = [TD / "nostalgicplayer" / "sidplay" / "hells angel.mus",         # ends at ~213 s
       # ends at ~163 s; measured 1.7 s shorter (the release of its last notes)
       TD / "nostalgicplayer" / "sidplay-stereo" / "girl youll be a woman soon.mus"]
SAFARI = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/18.0 Safari/605.1.15")


@pytest.mark.parametrize("ua,rng,measured,stored,declares", [
    ("Chrome", None, None, 0.0, 0.0),              # plays while the length is unknown
    (SAFARI, "bytes=0-1", 213.1, 0.0, 213.1),      # WebKit: measured first
    ("AppleWebKit app", "bytes=0-1", 213.1, 0.0, 213.1),
    (SAFARI, "bytes=0-1", 0.0, 0.0, 0.0),          # not found: the finished render
    (SAFARI, "bytes=0-1", None, 204.3, 204.3),     # an earlier render's length
])
def test_what_a_sidplayer_play_tells_its_render(monkeypatch, tmp_path, ua, rng, measured,
                                                stored, declares):
    """``measured`` None: must not be measured."""
    song = tmp_path / "a.sidplayer"
    song.write_bytes(b"\0" * 64)
    seen = []

    async def measure(path):
        assert measured is not None, "measured"
        return measured

    async def render(path, tune, **kw):
        seen.append(kw["expected_seconds"])
        return path

    async def serve(request, *, render_fn, **kw):
        await render_fn()

    monkeypatch.setattr(stream, "_sidplayer_measure", measure)
    monkeypatch.setattr(stream, "_render_psf", render)
    monkeypatch.setattr(stream, "_serve_live", serve)
    req = SimpleNamespace(method="GET", headers={"user-agent": ua, **({"range": rng} if rng else {})})
    track = SimpleNamespace(id="t", format=md.C64_SIDPLAYER_FORMAT, duration=stored)
    asyncio.run(stream._serve_psf(req, "t-first-play", track, song, 0, web_session=True,
                                  background=None, xf=None))
    assert seen == [declares]


@pytest.mark.skipif(not shutil.which("sidplayfp"), reason="sidplayfp missing")
@pytest.mark.parametrize("song", MUS, ids=lambda p: p.stem.split()[0])
def test_the_measured_length_is_the_one_the_render_has(song):
    """A render under the measured length ends on exactly it."""
    if not song.is_file():
        pytest.skip(f"{song.name} absent")
    if not stream.sidlite_ok(shutil.which("sidplayfp")):
        pytest.skip("this sidplayfp has no sidlite")
    secs = asyncio.run(stream._sidplayer_measure(song))
    assert 150.0 < secs < 216.0
    out = asyncio.run(stream._render_sidplayer(song, live_key="first-play-test",
                                               expected_seconds=secs))
    try:
        with wave.open(str(out)) as w:
            assert w.getnframes() == round(secs * 44100)
    finally:
        out.unlink()


@pytest.mark.parametrize("webkit,busy,measures", [(True, False, True), (False, False, False),
                                                  (True, True, False)])
def test_a_prewarm_for_webkit_measures_a_sidplayer_song(monkeypatch, tmp_path, webkit, busy,
                                                        measures):
    """Hover-to-click renders it ahead of the play, which then attaches."""
    from soniqboom.core import conversion_cache as cc
    song = tmp_path / "a.mus"
    song.write_bytes(b"\0" * 64)
    seen = []

    async def measure(path):
        return 213.1

    async def render(path, tune, **kw):
        seen.append(kw["expected_seconds"])
        return path

    async def get_or_render(*, render_fn, **kw):
        if busy:
            assert stream._UADE_LIVE
        return await render_fn(), False
    monkeypatch.setattr(stream, "_sidplayer_measure", measure)
    monkeypatch.setattr(stream, "_render_psf", render)
    monkeypatch.setattr(cc, "get_or_render", get_or_render)
    track = SimpleNamespace(id="p", format=md.C64_SIDPLAYER_FORMAT, duration=0.0)
    if busy:
        key = stream._ck("p", "psf", subsong=0, variant=stream._route_variant(song), tuned=False)
        monkeypatch.setitem(stream._UADE_LIVE, key, {})

    async def go():
        stream._WEBKIT_PREWARM.set(webkit)
        await stream.render_chip_family("psf", "p", song, ".sidplayer", 0, track=track)
    asyncio.run(go())
    assert seen == [213.1 if measures else 0.0]


@pytest.mark.parametrize("off,aligned", [(-2.0, True), (2.0, True), (4.0, False)])
def test_a_render_is_aligned_within_the_tolerance_it_was_given(off, aligned):
    lw = stream._LiveWav(None, expected_seconds=10.0, align_s=2.5)
    lw.feed(b"\1\0" * 2 * int((10.0 + off) * 44100))
    out = lw.finish()
    lw.close()
    try:
        with wave.open(str(out)) as w:
            assert w.getnframes() / 44100 == (10.0 if aligned else 10.0 + off)
    finally:
        out.unlink()


IPHONE_APP = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
CHROME = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/140.0 Safari/537.36")


@pytest.mark.parametrize("ua,webkit", [(SAFARI, True), (IPHONE_APP, True), (CHROME, False)])
def test_the_prewarm_endpoint_tells_its_job_a_webkit_page_asked(monkeypatch, ua, webkit):
    seen = []

    async def ok(*a, **k):
        return None

    async def track(_id):
        return SimpleNamespace(id="p", path="/m/a.mus", format=md.C64_SIDPLAYER_FORMAT,
                               duration=0.0, defect=None)
    monkeypatch.setattr(stream, "_require_stream_auth", ok)
    monkeypatch.setattr(stream, "_hidden_from_account", lambda *a: False)
    monkeypatch.setattr(stream, "_library_twin", lambda i: None)
    monkeypatch.setattr(stream, "get_track", track)
    monkeypatch.setattr(stream, "_prewarm_allowed", lambda *a: True)
    monkeypatch.setattr(stream, "_remote_bytes_local", lambda p: True)
    monkeypatch.setattr(stream, "_prewarm_requester", lambda *a: "me")
    monkeypatch.setattr(stream, "_prewarm_serve", lambda *a, **k: None)
    monkeypatch.setattr(stream, "explicit_wire", lambda *a: None)
    monkeypatch.setattr(stream, "_schedule_prewarm",
                        lambda *a, **k: seen.append(stream._WEBKIT_PREWARM.get()) or {})
    req = SimpleNamespace(headers={"user-agent": ua}, query_params={}, cookies={})
    asyncio.run(stream.prewarm("p", subsong=None, priority="ahead", file_path=None, pw="x",
                               hover=True, request=req))
    assert seen == [webkit]
