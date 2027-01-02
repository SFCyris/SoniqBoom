# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A KLM song (Wacky Wheels) in a Logic Pro project: its channels, notes and
instruments from its own register writes (``core/daw/klm.py``,
``api/deep_klm.py`` — an ``export_deep`` family)."""
from __future__ import annotations

import shutil
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import export_daw, export_deep
from soniqboom.core.daw import exs, klm, midi

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _logic_zip, _project, _rebuilds, _text, _wav_audio, _smp, _kept_renders, _mix_wav

KLM = ROOT / "internal" / "testdata" / "gamemidi" / "klm" / "Wacky Wheels"
needs_tools = pytest.mark.skipif(
    not shutil.which("oplvoices") or not shutil.which("midirender") or not shutil.which("ffmpeg")
    or not export_daw._oplvoices_notes(shutil.which("oplvoices")),
    reason="no midirender / oplvoices 1.2 / ffmpeg")


def _song(*commands: bytes, rate: int = 100, instruments: int = 2) -> bytes:
    ins = b"".join(bytes([0x10 + i] * 11) for i in range(instruments))
    return rate.to_bytes(2, "little") + b"\x01" + (5 + len(ins)).to_bytes(2, "little") + ins + b"".join(commands)


def test_a_klm_songs_commands_are_the_register_writes_its_player_makes():
    s = klm.read(_song(b"\x30\x01", b"\x20\x7f", b"\x10\x44\x0a", b"\xfd\x32", b"\x00",
                       b"\x47", b"\xfe\x10\x01", b"\x07", b"\xff", b"\x10\x00\x00"))
    assert (s.rate, s.ticks, s.channels) == (100, 50 + 0x110, [0, 7]) and s.seconds == 3.22
    # rhythm mode and the drums' frequencies first, as the player sets them
    assert s.writes[:7] == [(0, 0xBD, 0x20), (0, 0xA6, 0x57), (0, 0xB6, 0x0A), (0, 0xA7, 0x03),
                            (0, 0xB7, 0x0A), (0, 0xA8, 0x57), (0, 0xB8, 0x09)]
    rest = s.writes[7:]
    # instrument 1 on channel 0: modulator (operator 0), carrier (operator 3), feedback
    assert rest[:11] == [(0, 0x40, 0x11), (0, 0x60, 0x11), (0, 0x80, 0x11), (0, 0x20, 0x11),
                         (0, 0xE0, 0x11), (0, 0x43, 0x11), (0, 0x63, 0x11), (0, 0x83, 0x11),
                         (0, 0x23, 0x11), (0, 0xE3, 0x11), (0, 0xC0, 0x11 | 0x30)]
    # full volume: the carrier's level bits cleared, its scaling bits kept
    assert rest[11] == (0, 0x43, 0x00)
    assert rest[12:14] == [(0, 0xA0, 0x44), (0, 0xB0, 0x0A | 0x20)]       # (frequency, key on)
    assert rest[14] == (50, 0xB0, 0x0A)                                    # (key off after the wait)
    # the snare drum is a bit of the rhythm register (on, then off 0x110 ticks later)
    assert rest[15:] == [(50, 0xBD, 0x28), (50 + 0x110, 0xBD, 0x20)]


@pytest.mark.parametrize("data,why", [
    (b"\x64\x00\x01", "too short"), (b"\x00\x00\x01\x05\x00\xff", "not a KLM song"),
    (_song(b"\x1b\x00\x00"), "channel out of range"), (_song(b"\x30\x09"), "instrument out of range"),
    (_song(b"\x10\x44"), "ends inside a command"), (_song(b"\xf0"), "unknown command")])
def test_a_file_that_is_no_klm_song_is_refused(data, why):
    with pytest.raises(ValueError, match=why):
        klm.read(data)


def test_the_register_file_keeps_the_songs_time_to_the_millisecond():
    # 280 interrupts a second (Wacky Wheels'): a tick is 3.57 ms, and the error never adds up
    s = klm.read(_song(b"\x30\x00", *([b"\x10\x44\x0a", b"\xfd\x01", b"\x00", b"\xfd\x01"] * 700),
                       b"\xff", rate=280))
    dro = klm.capture(s, 250)
    assert dro[:8] == b"DBRAWOPL" and dro[20] == 2                         # (version 2, an OPL3)
    total = int.from_bytes(dro[16:20], "little")
    assert total == 5000 + 250 and s.ticks == 1400
    n, short = dro[25], dro[23]
    data = dro[26 + n:]
    assert sum(1 for i in range(0, len(data), 2) if data[i] == short) == total
    assert klm.capture(s)[16:20] == (5000).to_bytes(4, "little")
    assert not export_deep.Deep().names and "deep_klm" in export_deep._FAMILIES
    assert export_deep.family_of(NS(path="/m/04 - Turbo.klm", format="KLM")) == "klm"
    assert export_deep.family_of(NS(path="/m/x.xmi", format="XMIDI")) is None


@needs_tools
@pytest.mark.parametrize("name,channels,seconds", [("01 - Apogee", 8, 9.15), ("04 - Turbo", 9, 164.8)])
def test_a_real_klm_songs_logic_zip_has_its_channels_notes_and_instruments(app, monkeypatch, tmp_path, name,
                                                                          channels, seconds):
    path = KLM / f"{name}.klm"
    if not path.is_file():
        pytest.skip(f"no {path.name} in internal/testdata/gamemidi")
    song = klm.read(path.read_bytes())
    assert (len(song.channels), round(song.seconds, 2)) == (channels, seconds)
    tid = app.add(id="trkKLM00001", path=str(path), format="KLM", title=name, artist="Test")
    app.as_("ro1")
    # (the instruments are the OPL's recordings key by key: the channels whole are not in the
    # ZIP — the renders the export made, kept here)
    kept = _kept_renders(monkeypatch, tmp_path)
    zf, st, folder = _logic_zip(app, tid)                # (no play first: the song's own file is read)
    base = f"Test - {name}"
    assert (st["family"], st["layout"], st["projects"]) == ("klm", "notes", 2)
    assert st["notes_project"] is True  # (no Stems project)
    assert st["audio_tracks"] == channels and st["skipped"] == 0
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n]
    # every channel's render is rebuilt by its note regions
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100, whole=kept)
    assert len({r["track"] for r in m["audio_regions"]}) == channels
    assert len(regions) == channels and sum(regions.values()) > 100
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert len(regs) == st["midi_tracks"] >= channels
    assert sum(len(r["notes"]) for r in regs) == st["notes"] > 100
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    insts = [n for n in names if n.endswith(".exs")]
    assert len(insts) >= 5
    for n in insts:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        assert ins["zones"] and _smp(zf, folder, smp.name) in names
    assert f"{folder}/00 Full mix.flac" in names and f"{folder}/Source/{path.name}" in names
    if seconds < 30:
        # the channels together are as loud as the mix that plays (midirender's is a fixed
        # step under oplvoices': measured and set), over the song's own length
        import array
        import math

        def mono(member) -> "array.array":
            pcm, rate, bits, ch = _wav_audio(member.read_bytes() if hasattr(member, "read_bytes")
                                             else member if isinstance(member, bytes) else zf.read(member))
            assert (rate, bits, ch) == (44100, 16, 2)
            a = array.array("h")
            a.frombytes(pcm[:int(seconds * rate) * 4])
            return a
        mix = mono(_mix_wav(zf, folder))
        parts = [mono(kept[n]) for n in sorted(regions)]
        assert len(parts) == channels
        total = [sum(v) for v in zip(*parts)]
        rms = lambda xs: math.sqrt(sum(x * x for x in xs) / len(xs))        # noqa: E731
        db = 20 * math.log10(rms(total) / rms(mix))
        assert abs(db) < 0.5, db
        print(f"KLM {name}: channels sum vs mix {db:+.2f} dB; notes {st['notes']}, "
              f"MIDI tracks {st['midi_tracks']}, instruments {len(insts)}")
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert f"{channels} audio tracks, one per channel" in about
    assert "Tracks engine: oplvoices" in about and "the song's OPL register writes" in about
    assert "They agree to within a few milliseconds." in about
    assert "can't be told apart" not in about and "no separate voices" not in about
