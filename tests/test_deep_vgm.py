# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VGM libgme can't play (an X68000's YM2151 + OKIM6258) for a Logic Pro
project: ``api/deep_vgm.py`` and ``core/daw/vgm``'s ``mute`` /
``stream_notes`` / ``merge``."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_vgm, export_audio as ex, export_deep
from soniqboom.core.daw import vgm
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _text

X68 = ROOT / "internal" / "testdata" / "zxtune" / "vgm" / "x68-transitional-age.vgm"
ZXTUNE = shutil.which("zxtune123")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")


def _x68() -> Path:
    if not X68.is_file():
        pytest.skip("no X68000 VGM in internal/testdata")
    return X68


# ── a small file: a YM2151 and an OKIM6258 ──────────────────────────────────

def _small() -> bytes:
    """Two YM2151 notes (channels 1 and 2, their carrier silent: key-on,
    then the carrier's level 5 samples later), an OKIM6258 stream started twice, stopped once."""
    ev = [
        (0, b"\x54\x20\xC0"), (0, b"\x54\x21\xC0"),               # (algorithm 0: op 4 the carrier)
        (0, b"\x54\x78\x7F"), (0, b"\x54\x79\x7F"),               # (op 4 of both: silent first)
        (100, b"\x54\x08\x78"), (105, b"\x54\x78\x10"),           # ch 1 on, then op 4's level
        (200, b"\x54\x08\x79"), (205, b"\x54\x79\x20"),           # ch 2 on, then its level
        (300, b"\x54\x08\x00"), (300, b"\x54\x08\x01"),           # both off
        (0, b"\x90\x00\x17\x00\x01"),                             # stream 0 → OKIM6258 reg 1
        (0, b"\x91\x00\x04\x01\x00"),                             # its data: blocks of type 4
        (400, b"\xB7\x00\x02"), (400, b"\x95\x00\x00\x00\x00"),   # play, block 0
        (600, b"\x94\x00"), (600, b"\xB7\x00\x01"),               # stop
        (700, b"\xB7\x00\x02"), (700, b"\x95\x00\x01\x00\x00"),   # play, block 1
    ]
    raw = bytearray(vgm.build([(0x30, 4000000), (0x90, 8000000)], ev, end=1000))
    return bytes(raw)


def test_a_voice_alone_has_the_other_channels_key_ons_cleared_and_the_okim_kept_quiet():
    v = vgm.read(_small())
    ch = vgm.channels(v)
    assert [c.name for c in ch] == [f"YM2151 FM {i}" for i in range(1, 9)]
    assert [c.label for c in vgm.others(v)] == ["OKIM6258"] and vgm.silenceable(v)
    one = vgm.read(vgm.mute(v, ch[0], others_on=False))
    assert len(one.raw) == len(v.raw) and one.chips == v.chips       # (the header as it was)
    keys = [(w.sample, w.val) for w in vgm.writes(one) if w.chip == "YM2151" and w.reg == 8]
    assert keys == [(100, 0x78), (200, 0x01), (300, 0x00), (300, 0x01)]
    okim = [(w.sample, w.val) for w in vgm.writes(one) if w.chip == "OKIM6258" and w.reg == 0]
    assert okim == [(400, 0x01), (600, 0x01), (700, 0x01)]           # (never plays)
    rest = vgm.read(vgm.mute(v, None, others_on=True))
    assert [w.val for w in vgm.writes(rest) if w.chip == "YM2151" and w.reg == 8] == [0, 1, 0, 1]
    assert [w.val for w in vgm.writes(rest) if w.chip == "OKIM6258" and w.reg == 0] == [2, 1, 2]
    # (the levels, the waits: untouched)
    assert [(w.sample, w.reg, w.val) for w in vgm.writes(one) if w.reg >= 0x20] == \
        [(w.sample, w.reg, w.val) for w in vgm.writes(v) if w.reg >= 0x20]


def test_a_chip_that_cant_be_kept_quiet_leaves_the_file_to_its_mix():
    raw = vgm.build([(0x30, 4000000), (0x98, 1000000)], [(0, b"\x54\x08\x78")], end=100)
    v = vgm.read(raw)
    assert [c.name for c in vgm.others(v)] == ["OKIM6295"] and not vgm.silenceable(v)


def test_the_okims_streamed_samples_are_notes_an_instrument_each():
    v = vgm.read(_small())
    got, names = vgm.stream_notes(v, rate=44100, frames=44100)
    assert names == ["OKIM6258 sample 01", "OKIM6258 sample 02"]
    assert got == [(400, 600, 0), (700, 44100, 1)]                   # (the last: to the end)
    half, _n = vgm.stream_notes(v, rate=22050, frames=22050)
    assert half == [(200, 300, 0), (350, 22050, 1)]


def test_a_notes_levels_set_just_after_its_key_on_are_its_velocity_with_merge():
    v = vgm.read(_small())
    ch = vgm.channels(v)
    late, _l, _s = vgm.notes(v, [[c] for c in ch], rate=44100, frames=1000, streams=False)
    now, _l, _s = vgm.notes(v, [[c] for c in ch], rate=44100, frames=1000, streams=False,
                            merge=32)
    assert [n.frame for n in now.ons[0]] == [100] and [n.frame for n in now.ons[1]] == [200]
    assert [n.frame for n in late.ons[0]] == [100]
    # (the level written 5 samples on: read with the key-on — without it, the silent one's)
    assert late.ons[0][0].vol == 1 and now.ons[0][0].vol > 64
    assert now.ons[1][0].vol < now.ons[0][0].vol                    # (op 4 at 0x20 vs 0x10)


def test_the_family_claims_vgm_files():
    assert deep_vgm.claims(NS(path="/m/a.vgm"), ".vgm") and deep_vgm.claims(NS(), ".vgz")
    assert not deep_vgm.claims(NS(), ".s98")
    assert "deep_vgm" in export_deep._FAMILIES
    assert export_deep._FAMILIES.index("deep_vgm") < export_deep._FAMILIES.index("deep_uade")


class _Exp:
    def __init__(self, work: Path, idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, []
        self.kind, self.family, self.estimate, self.reserve, self.running = "logic", None, 0, 0, True


def _samples(path: Path) -> "array.array":
    tag, ch, _r, bits, off, n = ex._wav_info(path)
    assert (tag, bits) == (1, 16)
    a = array.array("h")
    with open(path, "rb") as fh:
        fh.seek(off)
        a.frombytes(fh.read(n * ch * 2))
    return a


@needs_zxtune
def test_an_x68000_vgms_voices_add_up_and_have_their_notes_and_instruments(tmp_path, tmp_data_dir,
                                                                          monkeypatch):
    from soniqboom.api import stream as _s
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    src = work / "src.vgm"
    shutil.copyfile(_x68(), src)

    async def go():
        wav = Path(await _s._render_zxtune_capped(src, kind="VGM"))
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        t0 = time.monotonic()
        d = await deep_vgm.prepare(_Exp(work), {"path": str(X68)}, ref, src, 44100)
        assert d is not None
        stems = {}
        for v in range(len(d.names)):
            out = work / f"out{v}.wav"
            if await d.stem(v, out, lambda f: None):
                stems[v] = out
        tl = await d.timeline(44100, ref.frames)
        made = await d.instruments(tl, None, lambda: False)
        return d, ref, stems, tl, made, time.monotonic() - t0
    d, ref, stems, tl, made, secs = asyncio.run(go())
    assert d.names == [f"YM2151 FM {i}" for i in range(1, 9)] + ["OKIM6258"]
    assert d.engine[1] == ("Chips", "YM2151, OKIM6258")
    assert sorted(stems) == list(range(9))
    # the nine add up to the play's render (measured: −56.9 dB; the YM2151's rounding)
    mix = _samples(ref.wav)
    parts = [_samples(p) for p in stems.values()]
    assert all(len(p) == len(mix) for p in parts)
    diff = [sum(p[i] for p in parts) - mix[i] for i in range(0, len(mix), 5)]
    e_d, e_m = sum(x * x for x in diff), sum(mix[i] ** 2 for i in range(0, len(mix), 5))
    assert 10 * math.log10(e_d / e_m) < -50
    assert "57 dB below" in d.note
    # the notes: FM from the registers, the OKIM6258's streamed samples
    labels, notes = tl["inst_labels"], tl["notes"]
    counts = [len(x) for x in notes.ons]
    assert counts[8] == 848 and all(c > 200 for c in counts[:8]), counts
    assert {labels[n.inst] for n in notes.ons[8]} == {f"OKIM6258 sample {i:02d}" for i in range(1, 12)}
    assert all(labels[n.inst].startswith("Patch") for ons in notes.ons[:8] for n in ons)
    # (a driver that sets the levels just after the key-on: read with it — measured, 3 of
    # 2,645 notes still at velocity 1 or so, against 28 without ``merge``)
    low = sum(1 for ons in notes.ons[:8] for n in ons if n.vol <= 4)
    assert low <= 5, low
    assert tl["fm"] == "the YM2151"
    assert tl["cut_note"].startswith("The OKIM6258 samples are each cut from the OKIM6258 track")
    # every instrument: 7 FM patches recorded alone, 11 samples cut from their track
    exs_names = sorted(m.rsplit("/", 1)[1][:-4] for m, _p in made if m.endswith(".exs"))
    assert exs_names == sorted([f"Patch {i:02d}" for i in range(1, 8)]
                               + [f"OKIM6258 sample {i:02d}" for i in range(1, 12)])
    assert tl["opl_missing"] == []
    # the FM instruments as loud as the tracks that play them (recorded from a VGM with the
    # tune's header: from an S98 log of its own, Patch 01 peaked at 2× its one track's)
    peak = {v: max(abs(x) for x in _samples(p)) for v, p in stems.items()}
    by_name = {m.rsplit("/", 1)[1][:-4]: p for m, p in made if m.endswith(".wav")}
    ratios = {}
    for i in {n.inst for ons in notes.ons[:8] for n in ons}:
        top = max(peak[v] for v in range(8) if any(n.inst == i for n in notes.ons[v]))
        got = max(abs(x) for x in _samples(by_name[labels[i]]))
        ratios[labels[i]] = round(got / top, 2)
    assert all(r <= 1.05 for r in ratios.values()) and ratios["Patch 01"] == 1.0, ratios
    print(f"X68000 VGM: notes {counts}, {len(exs_names)} instruments, {secs:.1f} s, "
          f"instrument / track peaks {ratios}")
    asyncio.run(d.close())


def test_a_tune_of_a_vgm_other_than_the_first_or_one_libgme_plays_isnt_the_familys(tmp_path):
    got = asyncio.run(deep_vgm.prepare(_Exp(tmp_path, idx=1), {"path": "/m/a.vgm"}, None,
                                       tmp_path / "a.vgm", 44100))
    assert got is None
    mega = tmp_path / "mega.vgm"
    mega.write_bytes(vgm.build([(0x2C, 7670453)], [(0, b"\x52\x28\xF0")], end=100))
    got = asyncio.run(deep_vgm.prepare(_Exp(tmp_path), {"path": "/m/mega.vgm"}, None, mega, 44100))
    assert got is None and not (tmp_path / "vgm").exists()


@needs_zxtune
def test_an_x68000_vgms_logic_zip_has_its_voices_notes_and_instruments(app, monkeypatch):
    path = _x68()
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_vgm",))
    tid = app.add(id="trkVGMX68001", path=str(path), format="VGM", title="Transitional Age",
                  artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    assert (st["family"], st["layout"], st["projects"]) == ("vgm", "notes", 2)
    assert st["audio_tracks"] == 9 and st["instruments_loaded"] == st["midi_tracks"] > 9
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "the VGM played once per voice" in about and "YM2151, OKIM6258" in about
    assert "None could be recorded" not in about
    assert ("each alone as the YM2151 plays it, recorded key by key" in about
            and "The OKIM6258 samples are each cut from the OKIM6258 track" in about)
    print(f"X68000 VGM ZIP: {st['audio_tracks']} audio, {st['midi_tracks']} MIDI tracks, "
          f"{st['notes']} notes")


def test_a_vgm_zxtune_plays_is_named_so_for_an_exports_about(tmp_path):
    from soniqboom.api import stream as _s
    ym = tmp_path / "ym.vgm"
    ym.write_bytes(_small())
    mega = tmp_path / "mega.vgm"
    mega.write_bytes(vgm.build([(0x2C, 7670453)], [(0, b"\x52\x28\xF0")], end=100))
    who = asyncio.run(_s._gme_rendered_by("trkVGMwho01", ym, ".vgm"))
    assert who == "zxtune123"
    assert _s.renderer_key_for({"id": "trkVGMwho01", "path": str(ym)}) == "zxtune123"
    # (one libgme plays: its own, and nothing remembered)
    assert asyncio.run(_s._gme_rendered_by("trkVGMwho02", mega, ".vgm")) == "gme"
    assert _s.renderer_key_for({"id": "trkVGMwho02", "path": str(mega)}) == "gme"
