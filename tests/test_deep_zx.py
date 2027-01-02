# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SAM Coupé E-Tracker modules (``.cop``, the SAA1099's six voices) in a
Logic Pro project: each voice alone — the module rewritten with the other
five at full attenuation (``core/daw/etracker.py``) and played by zxtune123
as the play plays it — and the module's own notes (``api/deep_zx.py``, an
``export_deep`` family)."""
from __future__ import annotations

import array
import asyncio
import shutil
import struct
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_ay, deep_zx, export_audio as ex, export_deep
from soniqboom.core.daw import etracker
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _mix_wav, _text, _wav_audio, _wholes

COP = ROOT / "internal" / "format-samples" / "Sam Coupe COP" / "- unknown"
ZXTUNE = shutil.which("zxtune123")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")


def _cop(name: str) -> Path:
    p = COP / name
    if not p.is_file():
        pytest.skip(f"no {name} in internal/format-samples")
    return p


# ── the module ────────────────────────────────────────────────────────────

def _module(patterns: "list[list[bytes]]", positions: bytes, *, player: bytes = b"") -> bytes:
    """A small E-Tracker module: a header of five words, the text, the
    positions, a pattern table and each pattern's six voices' data."""
    head = bytearray(10) + etracker.MAGIC
    pos = len(head)
    head += positions + b"\xff"
    table = len(head)
    head += bytes(12 * len(patterns))
    seen: "dict[bytes, int]" = {}
    for p, voices in enumerate(patterns):
        for v, data in enumerate(voices):
            if data not in seen:                        # (the same data: one copy, as a tracker saves it)
                seen[data] = len(head)
                head += data
            struct.pack_into("<H", head, table + 12 * p + 2 * v, seen[data])
    struct.pack_into("<HH", head, 0, pos, table)
    return player + bytes(head)


_QUIET_VOICE = b"\xd9\x51"                      # (7 rows' rest, then the end: never the first to end)


def test_a_module_is_found_after_its_player_and_its_positions_read():
    pat = [b"\x05\x7e\xd5\x51"] + [_QUIET_VOICE] * 5    # (speed 6, a note, 3 rows' rest, the end)
    raw = _module([pat, pat], b"\x00\x63\x03\xfe\x00", player=b"\xc3" * 7)
    mod = etracker.parse(raw)
    assert mod.at == 7 and mod.positions == [(0, 0), (1, 3), (0, 3)]
    assert sorted(mod.patterns) == [0, 1]
    with pytest.raises(ValueError):
        etracker.parse(b"no module here" * 10)
    with pytest.raises(ValueError):
        etracker.parse(_module([pat], b"\x01"))         # (a position that isn't a pattern)
    with pytest.raises(ValueError):
        etracker.parse(_module([pat], b"\x03"))         # (a pattern past the table)


def test_a_patterns_rows_end_where_a_voice_whose_turn_it_is_reads_its_end():
    # voice 1 rests 3 rows (D5) then ends: the pattern ends after the 4th row
    pat = [b"\x7e\xd5\x51", b"\x52\x7e\xd2\x7f\xd2\x80\xd2\x81\xd2\x82\xd2\x51"] + [b"\xd9\x51"] * 4
    mod = etracker.parse(_module([pat], b"\x00"))
    m = mod.raw[mod.at:]
    rows = list(etracker._rows(m, mod.patterns[0]))
    assert len(rows) == 4
    assert etracker.frames(mod) == 4 * 6                            # (speed 6 to begin with)
    spans = etracker._spans(mod)
    assert spans[(0, 0)] == 3                                       # (its end mark included)
    assert spans[(0, 1)] == 9                                       # (up to the 5th row, unread)


def test_a_voice_alone_is_the_module_with_the_others_quiet_and_their_notes_kept():
    pat = [b"\x05\x11\x52\x7e\xd5\x51", b"\x14\x7f\xd5\x51"] + [_QUIET_VOICE] * 4
    ends = [b"\x7e\xd2\x51", b"\x51"] + [_QUIET_VOICE] * 4          # (a voice that ends at once)
    raw = _module([pat, ends], b"\x00\x03")
    mod = etracker.parse(raw)
    out = etracker.mute(mod, 0)
    # the original is untouched but for the pattern table; the copies follow it
    assert out[:mod.table] == raw[:mod.table]
    assert out[mod.table + 24:len(raw)] == raw[mod.table + 24:]
    offs = struct.unpack_from("<6H", out, mod.table)
    assert offs[0] == struct.unpack_from("<H", raw, mod.table)[0]   # (the voice kept: as it was)
    assert out[offs[1]:offs[1] + 5] == b"\x20\x20\x7f\xd5\x51"      # (attenuation 15, the note kept)
    assert out[offs[2]:offs[2] + 2] == b"\x20\xd9"                  # (its rows' rest kept)
    # the same data for several voices is copied once
    assert offs[2] == offs[3] == offs[4] == offs[5] and offs[1] != offs[2]
    second = struct.unpack_from("<6H", out, mod.table + 12)
    assert out[second[1]:second[1] + 1] == b"\x51"                 # (one that ends at once: so)
    assert etracker.parse(out).positions == mod.positions
    none = etracker.mute(mod, None)
    assert struct.unpack_from("<H", none, mod.table)[0] != offs[0]


def test_an_end_mark_inside_a_row_or_a_module_too_large_to_rewrite_is_refused():
    pat = [b"\x7e\x51\x80\xd2\x51"] + [_QUIET_VOICE] * 5         # (an end mark after a note)
    mod = etracker.parse(_module([pat], b"\x00"))
    with pytest.raises(ValueError):
        etracker.mute(mod, None)
    pat = [b"\x7e\xd2\x51"] + [_QUIET_VOICE] * 5
    big = etracker.parse(_module([pat], b"\x00") + bytes(0x10000))  # (the copies past 64 KB)
    with pytest.raises(ValueError):
        etracker.mute(big, 0)


def test_a_voice_alone_has_the_rows_of_the_module_in_every_pattern():
    for name in ("bd.cop", "d.cop", "duck1.cop"):
        mod = etracker.parse(_cop(name).read_bytes())
        rows = {p: len(list(etracker._rows(mod.raw[mod.at:], offs))) for p, offs in mod.patterns.items()}
        for keep in [None, *range(6)]:
            muted = etracker.parse(etracker.mute(mod, keep))
            assert muted.positions == mod.positions
            assert {p: len(list(etracker._rows(muted.raw[muted.at:], offs)))
                    for p, offs in muted.patterns.items()} == rows, (name, keep)
            assert etracker.frames(muted) == etracker.frames(mod)


def test_the_notes_are_the_modules_own_at_their_rows_first_frame():
    # speed 3 (02) from the first row
    pat = [b"\x02\x14\x53\x7e\xd2\x50\xd2\x80\xd2\x51"] + [_QUIET_VOICE] * 5
    mod = etracker.parse(_module([pat], b"\x63\x00"))              # (transposed 3 semitones)
    assert etracker.frames(mod) == 3 * 3
    n = etracker.notes(mod, rate=44100, frames_total=10 ** 9)
    assert [(x.frame, x.note, x.inst, x.vol) for x in n.ons[0]] == [
        (0, 0x7E - 0x72 + 3 + etracker.KEY_BASE + 1, 1, round(12 * 64 / 15)),
        (2 * 3 * 882, 0x80 - 0x72 + 3 + etracker.KEY_BASE + 1, 1, round(12 * 64 / 15))]
    assert n.offs[0] == [3 * 882]                                   # (the rest)
    # at the project's rate: the frames scaled
    from fractions import Fraction
    n48 = etracker.notes(mod, rate=44100, frames_total=10 ** 9, scale=Fraction(48000, 44100))
    assert [x.frame for x in n48.ons[0]] == [0, 2 * 3 * 960]
    assert etracker.labels()[1] == "Sample 02" and len(etracker.labels()) == 32


def test_the_family_claims_e_tracker_modules_and_the_ay_family_doesnt(monkeypatch):
    t = lambda p: {"path": p, "format": ""}                # noqa: E731
    assert deep_zx.claims(t("/m/a.cop"), ".cop")
    assert deep_zx.claims(t("/m/x.zip::A.COP"), ".zxspectrum")
    for ext in (".pt3", ".asc", ".tfe", ".tfd", ".sng", ".ym"):
        assert not deep_zx.claims(t(f"/m/a{ext}"), ext), ext
    assert not deep_ay.claims(t("/m/a.cop"), ".cop")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_ay", "deep_zx"))
    assert export_deep.family_of(NS(path="/m/a.cop", format="E-Tracker (SAM Coupé)")) == "zx"
    assert export_deep.family_of(NS(path="/m/a.pt3", format="Pro Tracker 3")) == "ay"


# ── real modules ──────────────────────────────────────────────────────────

class _Exp:
    def __init__(self, work: Path, idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, []


def _prepared(tmp_path: Path, path: Path):
    from soniqboom.api import stream as _s
    work = tmp_path / "work"
    work.mkdir()
    src = work / ("src" + path.suffix.lower())
    shutil.copyfile(path, src)

    async def go():
        wav = Path(await _s._render_psf(src))
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        t0 = time.monotonic()
        d = await deep_zx.prepare(_Exp(work), {"path": str(path), "format": ""}, ref, src, 44100)
        stems, tl = {}, None
        if d is not None:
            for v in range(len(d.names)):
                out = work / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems[v] = out
            tl = await d.timeline(44100, ref.frames)
        return d, ref, stems, tl, time.monotonic() - t0
    return asyncio.run(go())


def _samples(path: Path) -> "array.array":
    tag, ch, _rate, bits, off, n = ex._wav_info(path)
    assert (tag, bits) == (1, 16)
    with open(path, "rb") as fh:
        fh.seek(off)
        a = array.array("h")
        a.frombytes(fh.read(n * ch * 2))
    return a


@needs_zxtune
@pytest.mark.parametrize("name,heard,counts", [
    ("bd.cop", [0, 1, 2, 3], [183, 228, 217, 59, 0, 0]),
    ("d.cop", [0, 1, 2, 3, 4], [251, 32, 20, 113, 32, 0]),
    ("duck1.cop", [1, 2, 3, 4, 5], [0, 240, 22, 20, 17, 182])])
def test_the_six_voices_add_up_to_the_render_sample_for_sample(tmp_path, tmp_data_dir, monkeypatch,
                                                                name, heard, counts):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))       # (no zxtune.conf: the play's own)
    monkeypatch.chdir(tmp_path)
    d, ref, stems, tl, secs = _prepared(tmp_path, _cop(name))
    assert d is not None and d.names == etracker.NAMES and sorted(stems) == heard
    assert "zxtune123" in d.engine[0][1] and d.engine[1] == ("Chip", "Philips SAA1099 (SAM Coupé)")
    assert d.note == ""
    mix = _samples(ref.wav)
    parts = [_samples(p) for p in stems.values()]
    assert all(len(p) == len(mix) for p in parts)            # (as long as the render)
    # every sample: the voices are zxtune's own, nothing of the mix left over
    total = [sum(x) for x in zip(*parts)]
    assert total == list(mix)
    assert total[2:] != list(mix[:-2])                        # (not by chance: one shifted differs)
    notes = tl["notes"]
    got = [len(x) for x in notes.ons]
    assert all(got[v] == 0 for v in range(6) if v not in heard), got
    assert got == counts
    assert tl["inst_labels"] == etracker.labels() and "fm" not in tl
    # a note is where its voice gets louder: the 10 ms after it louder than the 10 ms before
    ch = ex._wav_info(ref.wav)[1]
    louder = total_n = 0
    for v in heard:
        a = _samples(stems[v])
        for x in notes.ons[v]:
            f = x.frame
            if f < 441 or f + 441 > len(a) // ch:
                continue
            before = sum(abs(a[i * ch]) for i in range(f - 441, f))
            after = sum(abs(a[i * ch]) for i in range(f, f + 441))
            louder += after > before
            total_n += 1
    assert louder > 0.85 * total_n, (louder, total_n)          # (measured: 99 % … 100 %)
    print(f"{name}: {sorted(stems)} voices, notes {got}, prepare+stems {secs:.1f} s")
    asyncio.run(d.close())
    assert not (tmp_path / "work" / "zx").exists()


@needs_zxtune
def test_voices_that_dont_add_up_to_the_render_leave_the_module_to_its_mix(tmp_path, tmp_data_dir,
                                                                          monkeypatch):
    from soniqboom.api import deep_psx
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    seen = []

    def off(mix, diff, second):                      # (the measure, as a sum 20 dB off would give)
        seen.append(len(diff))
        return -20.0, -12.0
    monkeypatch.setattr(deep_psx, "_measure", off)
    d, _ref, stems, _tl, _secs = _prepared(tmp_path, _cop("bd.cop"))
    assert seen and seen[0] > 1000                   # (measured, on the whole render)
    assert d is None and stems == {}
    assert not (tmp_path / "work" / "zx").exists()   # (the voices rendered for it are gone)


@needs_zxtune
@pytest.mark.parametrize("name", ["bearmix.cop", "chrismas.cop", "craft.cop"])
def test_a_file_zxtune_doesnt_read_as_an_e_tracker_module_is_left_to_its_mix(tmp_path, name):
    exp = _Exp(tmp_path)
    src = tmp_path / "src.cop"
    shutil.copyfile(_cop(name), src)
    got = asyncio.run(deep_zx.prepare(exp, {"path": f"/m/{name}"}, None, src, 44100))
    assert got is None and not (tmp_path / "zx").exists()


def test_a_module_of_another_tune_than_the_first_is_left_to_its_mix(tmp_path):
    got = asyncio.run(deep_zx.prepare(_Exp(tmp_path, idx=1), {"path": "/m/a.cop"}, None,
                                      tmp_path / "a.cop", 44100))
    assert got is None and not (tmp_path / "zx").exists()


@needs_zxtune
def test_an_e_tracker_modules_logic_zip_has_its_voices_and_notes(app, monkeypatch):
    path = _cop("d.cop")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_zx",))
    assert export_deep.family_of(NS(path=str(path), format="E-Tracker (SAM Coupé)")) == "zx"
    tid = app.add(id="trkCOP000001", path=str(path), format="E-Tracker (SAM Coupé)", title="D",
                  artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    secs = time.monotonic() - t0
    base = "Test - D"
    assert (st["family"], st["layout"], st["projects"]) == ("zx", "notes", 2)
    assert st["audio_tracks"] == 5 and st["notes"] > 400
    wholes = _wholes(zf, folder, base, rate=44100)
    assert len(wholes) == 5
    names = zf.namelist()
    assert f"{folder}/{base}.mid" in names and f"{folder}/00 Full mix.flac" in names

    def mono(member: "str | bytes") -> "list[int]":
        pcm, rate, bits, ch = _wav_audio(member if isinstance(member, bytes) else zf.read(member))
        assert bits == 16
        a = array.array("h")
        a.frombytes(pcm[20 * rate * 4:26 * rate * 4])
        return list(a[::ch])
    parts = [mono(n) for n in names if n in wholes]
    mix = mono(_mix_wav(zf, folder))
    assert [sum(x) for x in zip(*parts)] == mix               # (sample for sample)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "Tracks engine: zxtune123" in about and "SAA1099" in about
    print(f"d.cop ZIP: {st['audio_tracks']} audio tracks, {st['notes']} notes, "
          f"{st['midi_tracks']} MIDI tracks, {st['instruments_loaded']} instruments, {secs:.1f} s")
