# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Two casts of one track at once: each writes the shared cache copy under a
name of its own, so neither ends up in the other's file.  And a cast link that
starts part-way (AirPlay 2 resume)."""
from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from soniqboom.core import cast_pipe, cast_tokens, conversion_cache

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is missing")


@pytest.fixture()
def tone(tmp_path):
    p = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anoisesrc=d=20:c=pink:r=44100:a=0.3:seed=1", "-ac", "2", str(p)], check=True)
    return p


def _pcm(data: bytes) -> bytes:
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-"],
                          input=data, capture_output=True, check=True).stdout


@pytest.mark.asyncio
async def test_two_casts_at_once_write_their_own_copy(tone, tmp_path):
    sink = tmp_path / "cache" / "k.flac"
    sink.parent.mkdir()
    a = cast_pipe.render_stream(tone, codec="flac", cache_sink=sink)
    b = cast_pipe.render_stream(tone, codec="flac", cache_sink=sink)
    out = [[await anext(a)], [await anext(b)]]
    names = sorted(p.name for p in sink.parent.iterdir())
    assert len(names) == 2, names
    async for c in a:
        out[0].append(c)
    # the first is in place, whole, while the second still writes
    assert sink.read_bytes() == b"".join(out[0])
    async for c in b:
        out[1].append(c)
    assert sink.read_bytes() == b"".join(out[1])
    assert [p.name for p in sink.parent.iterdir()] == ["k.flac"]
    assert len(_pcm(sink.read_bytes())) == 20 * 44100 * 4


@pytest.mark.asyncio
async def test_a_cancelled_cast_leaves_no_temp_file(tone, tmp_path):
    sink = tmp_path / "cache" / "k.flac"
    sink.parent.mkdir()
    g = cast_pipe.render_stream(tone, codec="flac", cache_sink=sink)
    await anext(g)
    await g.aclose()
    await asyncio.sleep(0.1)
    assert list(sink.parent.iterdir()) == []


@pytest.mark.asyncio
async def test_a_stream_can_start_part_way(tone):
    whole = tone.read_bytes()[-20 * 44100 * 4:]
    got = b"".join([c async for c in cast_pipe.render_stream(tone, codec="flac", start_s=12.5)])
    pcm = _pcm(got)
    assert abs(len(pcm) / 176400 - 7.5) < 0.05
    assert pcm[-176400:] == whole[-176400:]


@pytest.mark.asyncio
async def test_a_render_still_running_starts_part_way_too(tone):
    """It is piped to ffmpeg, which can't seek there: cut, to the sample."""
    data = tone.read_bytes()

    async def feed():
        for i in range(0, len(data), 65536):
            yield data[i:i + 65536]
    got = _pcm(b"".join([c async for c in cast_pipe.render_stream(
        tone, codec="flac", start_s=4.0, src_feed=feed())]))
    assert got == data[-20 * 44100 * 4:][4 * 176400:]


def test_the_link_says_where_it_starts():
    for start, want in ((None, None), (0.0, 0.0), (61.234, 61.23)):
        claims = cast_tokens.verify_token(cast_tokens.issue_token(track_id="t1", codec="flac",
                                                                  start_s=start))
        assert claims.get("st") == want


def test_the_start_up_sweep_finds_the_temp_names(monkeypatch, tmp_path):
    seen = []
    sub = tmp_path / "transcoded"
    sub.mkdir()
    real = cast_pipe.secrets.token_hex
    monkeypatch.setattr(cast_pipe.secrets, "token_hex", lambda n: seen.append(n) or real(n))

    async def start():
        g = cast_pipe.render_stream(tmp_path / "missing.wav", codec="flac",
                                    cache_sink=sub / "k__sub0.wav")
        name = None
        monkeypatch.setattr("pathlib.Path.unlink", lambda *a, **k: None)     # (a killed process)
        try:
            async for _ in g:
                pass
        except Exception:
            pass
        name = [p.name for p in sub.iterdir()]
        monkeypatch.undo()
        return name
    names = asyncio.run(start())
    assert len(names) == 1 and names[0].startswith("k__sub0.") and names[0] != "k__sub0.wav.partial"
    assert conversion_cache._sweep_unfinished_writes(tmp_path) == 1
    assert list(sub.iterdir()) == []


@pytest.mark.asyncio
async def test_bare_flac_keeps_the_audio_and_only_the_stream_header(tone):
    whole = b"".join([c async for c in cast_pipe.render_stream(tone, codec="flac")])

    async def pieces(n):
        for i in range(0, len(whole), n):
            yield whole[i:i + n]
    for n in (7, 8192, len(whole)):
        got = b"".join([c async for c in cast_pipe.bare_flac(pieces(n))])
        assert got[:8] == b"fLaC\x80\x00\x00\x22" and got[8:42] == whole[8:42]
        assert got[42:44] in (b"\xff\xf8", b"\xff\xf9")        # the first frame
        assert whole.endswith(got[42:])
    assert _pcm(got) == _pcm(whole)

    async def other():
        yield b"RIFF" + b"\0" * 50
        yield b"x"
    assert b"".join([c async for c in cast_pipe.bare_flac(other())]) == b"RIFF" + b"\0" * 50 + b"x"


@pytest.mark.asyncio
async def test_pyatv_reads_the_link_at_once(tone):
    """pyatv's own reader (no receiver, nothing played): the audio starts well
    before its 10 s tag-reading timeout."""
    pytest.importorskip("pyatv")
    from aiohttp import web
    from pyatv.protocols.raop.audio_source import open_source

    async def h(req):
        r = web.StreamResponse()
        await r.prepare(req)
        async for c in cast_pipe.bare_flac(cast_pipe.render_stream(tone, codec="flac", start_s=5)):
            await r.write(c)
        return r
    app = web.Application()
    app.router.add_get("/x.flac", h)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        src = await asyncio.wait_for(open_source(f"http://127.0.0.1:{port}/x.flac", 44100, 2, 2), 5)
        # (off the loop, which serves it)
        n = await asyncio.to_thread(lambda: sum(len(a) * 2 for a in src.stream_generator))
        await src.close()
        assert abs(n / 176400 - 15) < 0.2
    finally:
        await runner.cleanup()
