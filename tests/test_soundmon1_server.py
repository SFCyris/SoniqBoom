# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SoundMon 1.0 modules in the server (``core/soundmon1.py``): a module uade is
given by a SoundMon name (``song.bp``, ``bp.song``, ``song.bp1`` …) whose
content is a 1.0 module ("BPSM" at byte 26) is read with ``soundmonrender -i``
(title, length, tunes) and stays on the uade route, where
``stream._render_uade`` renders it — and its meters — with soundmonrender;
every other SoundMon module stays uade's.  It is an Amiga module like uade's
(genre, the Paula family).  The renderer: ``SB_SOUNDMONRENDER``, else on
PATH, else built with its build.sh (tests/test_soundmonrender.py); the
modules: synthesized, and the samples under internal/ where present."""
from __future__ import annotations

import array
import shutil
import subprocess
import sys
import wave
import zipfile
from pathlib import Path
import pytest

from soniqboom.core import metadata as md
from soniqboom.core import soundmon1
from tests.test_soundmonrender import (EMPTY, SKY, V2, binary, bp_module,  # noqa: F401  (fixture)
                                       one_note, track)

ROOT = Path(__file__).resolve().parents[1]
COMMANDO = V2["commando - hiscore.bp"]


@pytest.fixture
def renderer(binary, monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "soundmonrender_path", binary)
    return binary


@pytest.fixture
def uade():
    from soniqboom.core import uade_formats as uf
    if not uf.player_map() or not shutil.which("uade123"):
        pytest.skip("uade not installed")


needs_sky = pytest.mark.skipif(not SKY.is_file(), reason="no SoundMon 1.0 sample")


def two_tunes() -> bytes:
    """Position 0 jumps past the end in its last row (1.0's jump runs on a
    step): positions 1 and 2 are a second tune."""
    jump = track((0, 13, 1, 6, 20), (15, 0, 0, 7, 2))
    notes = track((0, 15, 1, 0, 0), (8, 17, 1, 0, 0))
    return bp_module([[(1, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)],
                      [(2, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)],
                      [(2, 0, 0), (3, 0, 0), (3, 0, 0), (3, 0, 0)]], [jump, notes, EMPTY],
                     name=b"TWO TUNES")


def _sqsh(data: bytes) -> bytes:
    """An XPK-SQSH file of one stored chunk (as tests/test_uade_player_fixes
    makes one)."""
    padded = data + bytes(-len(data) % 4)
    x = 0
    for i in range(0, len(padded), 4):
        x ^= int.from_bytes(padded[i:i + 4], "big")
    csum = (x ^ (x >> 16)) & 0xFFFF
    body = (bytes([0, 0]) + csum.to_bytes(2, "big") + len(data).to_bytes(2, "big")
            + len(data).to_bytes(2, "big") + data)
    head = b"XPKF" + (36 + len(body) - 8).to_bytes(4, "big") + b"SQSH" + len(data).to_bytes(4, "big")
    return head + bytes(20) + body


def _secs(path: Path) -> "tuple[float, int]":
    with wave.open(str(path)) as w:
        n, rate = w.getnframes(), w.getframerate()
        a = array.array("h")
        a.frombytes(w.readframes(n))
    return n / rate, max(map(abs, a), default=0)


# ── What a SoundMon 1.0 module is ────────────────────────────────────────────

def test_the_mark_and_the_names(uade):
    assert soundmon1.is_module(one_note()) and not soundmon1.is_module(one_note(mark=b"V.2"))
    assert not soundmon1.is_module(b"BPSM")
    for name in ("song.bp", "bp.song", "song.bp1", "song.bp2", "song.bp3", "bp3.song",
                 "sndmon.song", "SONG.BP"):
        assert soundmon1.is_soundmon_name(name), name
    for name in ("song.mod", "mdat.song", "song.st", "readme.txt"):
        assert not soundmon1.is_soundmon_name(name), name


# ── Scan ─────────────────────────────────────────────────────────────────────

@needs_sky
def test_scan_reads_the_module(renderer, uade, tmp_path):
    from soniqboom.core.conversion_cache import _RENDER_REVS
    for name in ("reaching for the sky.bp", "bp.reaching", "sky.bp1", "sndmon.sky"):
        (tmp_path / name).write_bytes(SKY.read_bytes())
        t = md.extract(tmp_path / name, "s").model_dump()
        assert (t["format"], t["title"], t["duration"], t["genre"]) == (
            "SoundMon 1.0", "REACHING FOR THE SKY", 150.3, ["Amiga", "Module"]), name
        assert t["duration_rev"] == _RENDER_REVS["uade"]
        assert not t.get("subsongs")


def test_scan_finds_its_tunes(renderer, uade, tmp_path):
    f = tmp_path / "twotunes.bp"
    f.write_bytes(two_tunes())
    t = md.extract(f, "t").model_dump()
    assert (t["format"], t["title"], t["duration"], t["subsongs"], t["subsong_base"]) == (
        "SoundMon 1.0", "TWO TUNES", 1.8, 2, 0)


@pytest.mark.skipif(not COMMANDO.is_file(), reason="no SoundMon 2 test module")
def test_a_later_version_stays_uades(renderer, uade, tmp_path):
    f = tmp_path / "commando.bp"
    f.write_bytes(COMMANDO.read_bytes())
    t = md.extract(f, "c").model_dump()
    assert t["format"] == "SoundMon 2.0" and t["duration"] == 0.0     # (uade's: its render's)


def test_a_1_0_module_under_another_name_isnt_routed_here(renderer, tmp_path):
    """Not a SoundMon name: ``song.mod`` (libopenmpt's), ``two.bp`` (uade's
    NTSP-system prefix ``two.``)."""
    for name in ("song.mod", "two.bp"):
        f = tmp_path / name
        f.write_bytes(one_note())
        try:
            fmt = md.extract(f, "m").model_dump()["format"]
        except (ValueError, md.NotPlayableHere):
            fmt = None
        assert fmt != "SoundMon 1.0", name


def test_without_the_renderer_it_isnt_listed(uade, tmp_path, monkeypatch):
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "soundmonrender_path", "")
    monkeypatch.setattr(soundmon1, "binary", lambda: None)
    f = tmp_path / "x.bp"
    f.write_bytes(one_note())
    with pytest.raises(md.NotPlayableHere):
        md.extract(f, "x")


def test_a_damaged_module_isnt_listed(renderer, uade, tmp_path):
    f = tmp_path / "x.bp"
    f.write_bytes(one_note()[:600])
    with pytest.raises(md.NotPlayableHere):
        md.extract(f, "x")


@pytest.mark.asyncio
async def test_a_packed_module_is_read_and_rendered(renderer, uade, tmp_path):
    """An XPK-SQSH packed 1.0 module: the scan and the play unpack it, as
    uade's route does for the modules uade plays."""
    from soniqboom.api import stream
    f = tmp_path / "packed.bp"
    f.write_bytes(_sqsh(one_note()))
    assert f.read_bytes()[:4] == b"XPKF" and soundmon1.file_is_module(f)
    t = md.extract(f, "p").model_dump()
    assert (t["format"], t["title"], t["duration"]) == ("SoundMon 1.0", "TEST", 1.8)
    out = await stream._render_uade(f)
    try:
        assert _secs(out)[0] == pytest.approx(1.8, abs=1e-6)
    finally:
        out.unlink(missing_ok=True)


@needs_sky
def test_an_archived_module_is_read(renderer, uade, tmp_path):
    from soniqboom.core import scanner
    z = tmp_path / "pack.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("music/sky.bp", SKY.read_bytes())
    meta = scanner._extract_from_zip(f"{z}::music/sky.bp", "z")
    assert (meta.format, meta.title, meta.duration) == ("SoundMon 1.0", "REACHING FOR THE SKY",
                                                        150.3)
    assert meta.path == f"{z}::music/sky.bp"


# ── Routing ──────────────────────────────────────────────────────────────────

def test_it_stays_on_the_uade_route(uade):
    from soniqboom.api import stream
    rec = {"id": "1", "path": "/m/sky.bp", "format": "SoundMon 1.0"}
    assert stream._render_ident(rec["path"], rec) == (".bp", True)
    assert stream.renderer_key_for(rec) == "soundmonrender"
    assert stream.renderer_key_for({**rec, "format": "SoundMon 2.0"}) == "uade123"
    assert stream._render_ident("/a.zip::bp.sky", rec)[1] is True


def test_families_and_rules_know_it():
    from soniqboom.core import retro, unplayable
    for fmt in ("SoundMon 1.0", "SoundMon 2.0", "SoundMon 2.2"):
        assert retro.is_retro_format(fmt) and retro.chip_family(fmt) == "paula", fmt
        assert retro.coarse_family(fmt) == "chiptune"
        assert not retro.lyrics_lookup_ok(fmt)
    assert unplayable.KIND_KEYS["SoundMon 1.0"] == "soundmonrender"
    assert "soundmonrender" in unplayable.NAMES
    assert unplayable.classify("SoundMon 1.0", 1, "soundmonrender: x.bp: not a SoundMon module") \
        == ("soundmonrender", "doesn't recognise this file as a SoundMon module", True)
    assert unplayable.classify("SoundMon 1.0", 1,
                               "soundmonrender: x.bp: a damaged SoundMon module")[0] \
        == "soundmonrender"
    assert unplayable.classify("SoundMon 1.0", 1, "soundmonrender: can't write /x.wav") is None


def test_the_renderer_is_a_setting():
    from soniqboom.api import admin
    from soniqboom.config import settings
    assert hasattr(settings, "soundmonrender_path")
    assert ("soundmonrender", "soundmonrender_path") in admin._PROBE_RENDERER_SPECS
    html = (ROOT / "soniqboom/frontend/index.html").read_text()
    assert 'id="renderer-soundmonrender"' in html and 'id="setting-path-soundmonrender"' in html
    js = (ROOT / "soniqboom/frontend/js/admin.js").read_text()
    # (once in the Renderers probe list, once in _RENDERER_PATH_NAMES, which
    # the engine-path fill, save and unsaved-changes guard all read)
    assert js.count("'soundmonrender'") == 2
    assert "const _RENDERER_PATH_NAMES" in js


# ── Renders (the uade route) ─────────────────────────────────────────────────

@needs_sky
@pytest.mark.asyncio
async def test_render_is_soundmonrenders_and_the_scanned_length(renderer, uade, tmp_path):
    from soniqboom.api import stream
    f = tmp_path / "sky.bp"
    f.write_bytes(SKY.read_bytes())
    out = await stream._render_uade(f)
    try:
        secs, peak = _secs(out)
        assert secs == pytest.approx(150.3, abs=1e-6) and peak > 20000
    finally:
        out.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_a_tune_renders_and_a_missing_one_is_a_404(renderer, uade, tmp_path):
    from fastapi import HTTPException
    from soniqboom.api import stream
    f = tmp_path / "twotunes.bp"
    f.write_bytes(two_tunes())
    out = await stream._render_uade(f, subsong=1)
    try:
        assert _secs(out)[0] == pytest.approx(3.72, abs=1e-6)
    finally:
        out.unlink(missing_ok=True)
    with pytest.raises(HTTPException) as e:
        await stream._render_uade(f, subsong=5)
    assert e.value.status_code == 404


@pytest.mark.skipif(not COMMANDO.is_file(), reason="no SoundMon 2 test module")
@pytest.mark.asyncio
async def test_a_later_version_still_renders_with_uade(renderer, uade, tmp_path):
    """uade's render of a "V.2" module runs a tick past soundmonrender's
    song end (53.62 s) and starts a tick later: 53.66 s."""
    from soniqboom.api import stream
    f = tmp_path / "commando.bp"
    f.write_bytes(COMMANDO.read_bytes())
    out = await stream._render_uade(f)
    try:
        secs, peak = _secs(out)
        assert secs == pytest.approx(53.66, abs=0.03) and peak > 5000
    finally:
        out.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_a_module_it_cant_load_is_a_refusal(renderer, uade, tmp_path):
    from soniqboom.api import stream
    from soniqboom.core import unplayable
    f = tmp_path / "bad.bp"
    f.write_bytes(one_note()[:600])
    with pytest.raises(unplayable.RenderRefusal) as e:
        await stream._render_uade(f)
    assert e.value.renderer == "soundmonrender"


@pytest.mark.asyncio
async def test_no_renderer_is_a_501(uade, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from soniqboom.api import stream
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "soundmonrender_path", "")
    real = stream._find_renderer
    monkeypatch.setattr(stream, "_find_renderer",
                        lambda p, name: None if name == "soundmonrender" else real(p, name))
    f = tmp_path / "x.bp"
    f.write_bytes(one_note())
    with pytest.raises(HTTPException) as e:
        await stream._render_uade(f)
    assert e.value.status_code == 501 and "soundmonrender" in e.value.detail


@pytest.mark.asyncio
async def test_it_has_no_endless_engine(renderer, uade, tmp_path):
    """Repeat-One / endless play asks ``_endless_family``: uade refuses a 1.0
    module, so none (the player then plays the render); a later SoundMon
    module is uade's."""
    from soniqboom.api import stream
    f = tmp_path / "sky.bp"
    f.write_bytes(one_note())
    assert await stream._endless_family(".bp", True, f) is None
    p = tmp_path / "packed.bp"
    p.write_bytes(_sqsh(one_note()))
    assert await stream._endless_family(".bp", True, p) is None
    if COMMANDO.is_file():
        assert await stream._endless_family(".bp", True, COMMANDO) == "uade"


@pytest.mark.asyncio
async def test_its_first_tune_is_a_real_one(renderer, uade, tmp_path):
    """The default-tune probe of a multi-tune file: tune 0 of a 1.0 module
    starts at position 0, the song itself — no uade probe."""
    from soniqboom.api import stream
    f = tmp_path / "twotunes.bp"
    f.write_bytes(two_tunes())
    assert await stream._tune_audible("uade", f, 0) is True


# ── Meters ───────────────────────────────────────────────────────────────────

@needs_sky
@pytest.mark.asyncio
async def test_the_meter_pass_gets_soundmonrenders_levels(renderer, uade, tmp_path):
    """The uade meter pass (``_uade_vu_dump``) of a SoundMon 1.0 module runs
    no uade: soundmonrender's levels as an Amiga sidecar — four Paula
    channels LRRL, scaled by the tune's loudest frame, floor(length × 30)
    frames — at any length (uade's pass stops at 420 s)."""
    from soniqboom.api import stream
    f = tmp_path / "sky.bp"
    f.write_bytes(SKY.read_bytes())
    wav = await stream._render_uade(f)
    try:
        res = await stream._uade_vu_dump("uade123", f, 0, wav)
        assert (res.channels, res.sample_rate, res.pan) == (4, 30, bytes((1, 2, 2, 1)))
        assert res.frames == int(150.3 * 30 + 1e-6)
        assert max(res.mono) == 255
        for c in range(4):
            col = res.mono[c::4]
            assert max(col) > 100 and len(set(col)) > 10    # (audible, and it moves)
        assert await stream._uade_vu_finish(res, wav, "sky.bp")
        assert wav.with_suffix(".vu").read_bytes()[:4] == b"VUMR"
    finally:
        wav.unlink(missing_ok=True)
        wav.with_suffix(".vu").unlink(missing_ok=True)


def test_a_quiet_module_meters_like_uades(renderer, tmp_path):
    """One quiet note (volume 8) on channel 3 only: scaled to 255 at its
    loudest; the other channels silent, their sides still Paula's."""
    m = tmp_path / "quiet.bp"
    m.write_bytes(one_note(opt=1, data=8))
    res = soundmon1.vu_result(m)
    assert res.pan == bytes((1, 2, 2, 1)) and res.frames == 54            # (1.8 s)
    assert max(res.mono[3::4]) == 255 and max(res.mono[0::4]) == 0


def test_the_build_gate_renders_its_module(binary):
    r = subprocess.run([sys.executable, "-I",
                        str(ROOT / "scripts/render_selftest.py"), "--only", "soundmonrender",
                        "--soundmonrender", binary], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "soundmonrender (SoundMon 1.0): ok" in r.stdout


@pytest.mark.asyncio
async def test_a_new_render_revision_drops_the_cached_renders_once(monkeypatch, tmp_path):
    """soundmonrender's renders are cached under uade's key: a new
    ``soundmon1.RENDER_REV`` drops those of every track under a SoundMon
    name (the route reads the content: a catalogue row still labelled
    "SoundMon" may hold one) — and only theirs — once
    (``repair.drop_soundmon1_renders_once``)."""
    from collections import OrderedDict
    from soniqboom.config import settings
    from soniqboom.core import conversion_cache as cc, repair
    monkeypatch.setattr(settings, "conversion_cache_dir", str(tmp_path / "conv"))
    monkeypatch.setattr(cc, "_meta", {})
    monkeypatch.setattr(cc, "_lru", OrderedDict())
    monkeypatch.setattr(soundmon1, "is_soundmon_name",
                        lambda n: n.lower().endswith(".bp") or n.lower().startswith("bp."))
    for key in ("sm__sub0", "sm__sub1__b1", "cat__sub0", "zip__sub0", "mod__sub0"):
        p = cc._cache_path(key, "uade")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"RIFF")
        cc._meta[key] = {"path": str(p), "format_type": "uade", "size": 4}

    class _Store:
        def __init__(self):
            self._tracks = {
                "sm": {"format": "SoundMon 1.0", "path": "/m/x.bin"},
                "cat": {"format": "SoundMon", "path": "modland://BP SoundMon 1/a/sky.bp"},
                "zip": {"format": "SoundMon2.0", "path": "/m/pack.zip::songs/bp.tune"},
                "mod": {"format": "ProTracker", "path": "/m/bp.mod.d/song.mod"}}
            self.conf = {}

        def get_config(self, k, default=None):
            return self.conf.get(k, default)

        def set_config(self, k, v):
            self.conf[k] = v

    s = _Store()
    assert await repair.drop_soundmon1_renders_once(s) == {"dropped": 4}
    assert sorted(cc._meta) == ["mod__sub0"]
    assert not cc._cache_path("sm__sub0", "uade").exists()
    p = cc._cache_path("sm__sub0", "uade")                 # (rendered again)
    p.write_bytes(b"RIFF")
    cc._meta["sm__sub0"] = {"path": str(p), "format_type": "uade", "size": 4}
    assert await repair.drop_soundmon1_renders_once(s) == {"skipped": True}     # (once)
    assert "sm__sub0" in cc._meta
    monkeypatch.setattr(soundmon1, "RENDER_REV", soundmon1.RENDER_REV + 1)
    assert await repair.drop_soundmon1_renders_once(s) == {"dropped": 1}        # (a new one)
