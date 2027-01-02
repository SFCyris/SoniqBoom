# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A C64 SID render's engine revision in its cache key
(``conversion_cache.SID_ENGINE_PART``, 2.3.2): a render cached by the older
engine (random power-on delay) is never served for a play — the tune is
rendered again, once — and the key parsers read the length of a key with
parts after it (the HVSC purge kept only keys with nothing after the length)."""
from __future__ import annotations

from collections import OrderedDict

import pytest

from soniqboom.config import settings
from soniqboom.core import conversion_cache as cc
from soniqboom.core import loudness as L


@pytest.fixture(autouse=True)
def _fresh_cache_state(monkeypatch):
    monkeypatch.setattr(cc, "_meta", {})
    monkeypatch.setattr(cc, "_lru", OrderedDict())
    monkeypatch.setattr(cc, "_total_bytes", 0)
    monkeypatch.setattr(cc, "_pin_refs", {})
    monkeypatch.setattr(settings, "conversion_cache_max_bytes", 4 * 1024 ** 3)
    monkeypatch.setattr(settings, "conversion_cache_pack", False)


def _wav(seconds: float = 0.2) -> bytes:
    import struct
    n = int(44100 * seconds)
    data = bytes(b"\x10\x00" * n)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 44100, 88200, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


async def _stored(tmp_path, key: str) -> None:
    src = tmp_path / f"{key}.render.wav"
    src.write_bytes(_wav())
    await cc.store_cached(key, "sid", src)


def test_every_sid_key_names_the_engine_revision_right_after_its_length():
    assert cc._cache_key("t", "sid", 0, duration=60) == "t__sub0__dur60__e2"
    assert cc._cache_key("t", "sid", 2, duration=90, variant="st") == "t__sub2__dur90__e2__st"
    # (other formats: unchanged)
    assert "e2" not in cc._cache_key("t", "tracker", 0).split("__")


async def test_an_older_engines_render_is_not_served_nor_a_shorter_version(tmp_path):
    await _stored(tmp_path, "t__sub0__dur60")                 # (cached by 2.3.1)
    assert await cc.get_cached(cc._cache_key("t", "sid", 0, duration=60)) is None
    assert await cc.find_shorter_sid_entry("t", 0, 180) is None
    await _stored(tmp_path, cc._cache_key("t", "sid", 0, duration=60))
    got = await cc.find_shorter_sid_entry("t", 0, 180)
    assert got is not None and got[1] == 60
    # a stereo render's shorter version is a stereo render of this engine
    await _stored(tmp_path, "t__sub0__dur30__st")
    assert await cc.find_shorter_sid_entry("t", 0, 180, "__e2__st") is None
    await _stored(tmp_path, cc._cache_key("t", "sid", 0, duration=30, variant="st"))
    got = await cc.find_shorter_sid_entry("t", 0, 180, "__e2__st")
    assert got is not None and got[1] == 30


async def test_the_hvsc_purge_reads_the_length_of_a_key_with_parts_after_it(tmp_path):
    keep = ["A__sub0__dur111__e2", "A__sub0__dur111__e2__st",
            "A__sub0__dur111__e2__m6581f__nf__fo3", "A__sub0__dur111"]
    gone = ["A__sub0__dur180__e2", "A__sub0__dur180__e2__st", "A__sub0__dur180"]
    for k in keep + gone:
        await _stored(tmp_path, k)
    assert await cc.purge_sid_entries_for(["A"], keep_duration={"A": 111}) == len(gone)
    assert sorted(cc._meta) == sorted(keep)


def test_the_engine_revision_keeps_a_tunes_loudness():
    assert L.variant_of("v__sub0__dur180__e2") == "" == L.variant_of("v__sub0__dur180")
    assert (L.variant_of("v__sub0__dur180__e2__m8580") == L.variant_of("v__sub0__dur180__m8580")
            != "")


def test_the_page_names_the_browser_engine_the_server_takes():
    """The flag-gated browser upload (``POST …/sid-audio``) names its WASM
    engine; the server takes only ``SID_BROWSER_ENGINE`` (an older page's
    render — random power-on delay — never warms an "e2" slot)."""
    from pathlib import Path
    app = (Path(__file__).resolve().parent.parent / "soniqboom/frontend/js/app.js").read_text(
        encoding="utf-8")
    assert f"&engine={cc.SID_BROWSER_ENGINE}" in app
    worker = (Path(__file__).resolve().parent.parent
              / "soniqboom/frontend/js/vu-sid-worker.js").read_text(encoding="utf-8")
    assert "WASM_V = '5'" in worker                # (the libsidplayfp 3.1.2 build)
