# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""libgme stems and fades of a tune whose song slot isn't its index (a HES /
KSS file's ``tune_slots``, ``stream.gme_slot``): the stems come from the slot
the play rendered — the one ``gme_slot`` gives, as playback hands libgme —
so they sum to the full mix; the stem cache key carries the slot (a stem of
the slot before a remap is never found for the new one) and the remap's
purge drops the track's stems with its renders.

The file is a real GBS (44 song slots, no lengths) with a ``tune_slots`` map
stored on its record: the same field a HES / KSS probe writes."""
import asyncio
import io
import time
import zipfile

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import stream as _s
from soniqboom.api import voices as _v

from test_export_audio import (  # noqa: F401 — app is a fixture
    ROOT, _sums_to_the_mix, app,
)

GBS = ROOT / "internal" / "testdata" / "game" / "hello kitty no happy house.gbs"


def _gme_ok() -> bool:
    from soniqboom.core import gme_voices
    return GBS.is_file() and gme_voices.is_available()


needs_gme = pytest.mark.skipif(not _gme_ok(), reason="libgme or the GBS sample is not here")


def _stems_of(app, tid: str, tune: int) -> "tuple[zipfile.ZipFile, dict]":
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}", params={"subsong": tune}).status_code == 200
    for _ in range(100):
        if c.get(f"/api/tracks/{tid}/voices", params={"subsong": tune}).json().get("mute"):
            break
        time.sleep(0.2)
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "stems", "width": 100, "subsong": tune})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done", st
    z = c.get(f"/api/exports/{st['id']}/file")
    assert z.status_code == 200
    return zipfile.ZipFile(io.BytesIO(z.content)), st


def _check(app, tid: str, tune: int, slot: int, made: list) -> None:
    made.clear()
    zf, st = _stems_of(app, tid, tune)
    names = zf.namelist()
    mix = next(n for n in names if n.endswith("/00 Full mix.flac"))
    stems = [n for n in names if n.endswith(".flac") and n != mix]
    assert len(stems) == st["stems"] >= 4
    # (every stem rendered from the slot the play rendered — none from the index)
    assert made and set(made) == {slot}, (made, slot)
    # (libgme's voices don't add up exactly — the chip's output — but closely;
    # another slot's stems don't come near the mix)
    assert _sums_to_the_mix(zf, stems, mix) < -20, (tid, tune, slot)


@needs_gme
def test_stems_of_an_identity_tune_and_a_remapped_one_come_from_the_slot_played(app, monkeypatch):
    import functools
    from soniqboom.core import gme_voices
    made: list = []
    real = ex._built

    # (the export's own libgme renders — the song slot each is handed; the
    # Voices tab's mixer and scopes render on their own, not counted here)
    async def built(fn):
        if isinstance(fn, functools.partial) and fn.func is gme_voices.VoiceRender:
            made.append(fn.args[1])
        return await real(fn)
    monkeypatch.setattr(ex, "_built", built)
    # an identity tune (no map): tune 2 is slot 2
    plain = app.add(id="trkGBSPLAIN1", path=str(GBS), format="GBS", title="Kitty", artist="Test",
                    subsongs=44)
    _check(app, plain, 2, 2, made)
    # a remapped tune (another record of the same file — cold, its own key):
    # tune 1 plays slot 9
    mapped = app.add(id="trkGBSMAP001", path=str(GBS), format="GBS", title="Kitty", artist="Test",
                     subsongs=3, tune_slots=[5, 9, 12])
    assert _s.gme_slot(mapped, 1) == 9 and _s.gme_slot(plain, 1) == 1
    _check(app, mapped, 1, 9, made)


def _exp(track_id: str, idx: int) -> "ex._Export":
    e = ex._Export("u", "stems", track_id, idx, idx, None, 100)
    e.family = "gme"
    e.src = {"src": GBS, "cache_key": f"{track_id}__sub{idx}__gme"}
    return e


def test_the_fade_is_read_from_the_slot_played(app, monkeypatch):
    asked: list = []

    async def inputs(path, subsong):
        asked.append(subsong)
        return b"x", 150.0, 140.0
    monkeypatch.setattr(_v, "_gme_inputs_async", inputs)
    app.add(id="trkGBSFADE01", path=str(GBS), format="GBS", title="K", subsongs=3,
            tune_slots=[5, 9, 12])
    app.add(id="trkGBSFADE02", path=str(GBS), format="GBS", title="K", subsongs=44)
    for tid, idx, slot in (("trkGBSFADE01", 2, 12), ("trkGBSFADE02", 2, 2)):
        asked.clear()
        e = _exp(tid, idx)
        asyncio.run(ex._gme_fade(e))
        assert asked == [slot] and e.gme_fade_ms > 0, (tid, asked)


def test_the_stem_key_carries_the_slot_and_a_remap_purge_drops_the_stems(app, monkeypatch, tmp_path):
    from soniqboom.core import conversion_cache as cc
    from soniqboom.core.store import get_store
    ref = ex._Ref(GBS, (1, 2, 44100, 16, 44, 44100 * 10), 1.0)
    tid = app.add(id="trkGBSKEY001", path=str(GBS), format="GBS", title="K", subsongs=44)
    e = _exp(tid, 0)
    before = asyncio.run(ex._stem_key(e, get_store().get_track(tid), ref, 1))
    # (no map — identity — and a map whose tune 0 is slot 0: the key as before)
    get_store().update_track_fields(tid, {"tune_slots": [0, 3, 7], "subsongs": 3})
    assert asyncio.run(ex._stem_key(e, get_store().get_track(tid), ref, 1)) == before
    # remapped: tune 0 is slot 3 now — another key
    get_store().update_track_fields(tid, {"tune_slots": [3, 7]})
    after = asyncio.run(ex._stem_key(e, get_store().get_track(tid), ref, 1))
    assert after and after != before
    # the purge a remap runs (gme renders) drops the track's stems too
    def wav(name):
        import wave
        p = tmp_path / name
        with wave.open(str(p), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
            w.writeframes(b"\x01\x00" * 2 * 4410)
        return p
    other = "trkOTHER0001__stem__" + "0" * 24

    async def go():
        await cc.store_cached(before, "stem", wav("a.wav"), cold=True)
        await cc.store_cached(other, "stem", wav("b.wav"), cold=True)
        assert await cc.get_cached(before) is not None
        n = await _s.purge_gme_renders(tid)
        return n, await cc.get_cached(before), await cc.get_cached(other)
    n, gone, kept = asyncio.run(go())
    assert n >= 1 and gone is None and kept is not None
