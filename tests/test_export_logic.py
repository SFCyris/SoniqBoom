"""A rendered tune as a Logic Pro project and as a MIDI file
(``api/export_daw.py`` on ``core/daw``): what the ZIP holds, that the
project's regions and the Sampler instruments rebuild every channel's stem
byte for byte, the MIDI file, the refusals and the server switch."""
from __future__ import annotations

import io
import os
import re
import shutil
import struct
import time
import zipfile
from fractions import Fraction
from pathlib import Path

import pytest

from soniqboom.api import export_audio as ex
from soniqboom.api import export_daw
from soniqboom.api import stream
from soniqboom.config import settings
from soniqboom.core import tracker_voices
from soniqboom.core.daw import exs, kit as kitmod, logic, midi, sidnotes, timeline
from soniqboom.vendor.logicx import ProjectData, session_model

from test_export_audio import MOD, ROOT, SID, XM, app  # noqa: F401 — app is a fixture

AHX = ROOT / "internal" / "testdata" / "tracker" / "agony end.ahx"

needs_openmpt = pytest.mark.skipif(
    not MOD.is_file() or not tracker_voices.is_available() or not stream._find_renderer(
        settings.openmpt123_path, "openmpt123") or not shutil.which("ffmpeg"),
    reason="libopenmpt / openmpt123 / ffmpeg or the test module not available")
needs_sidplayfp = pytest.mark.skipif(
    not SID.is_file() or not stream._find_renderer(settings.sidplayfp_path, "sidplayfp")
    or not shutil.which("ffmpeg"), reason="sidplayfp / ffmpeg not available")
# (a sidmix that writes a tune's notes — 1.5 and later: on PATH, or ``SIDMIX`` naming it)
SIDMIX = os.environ.get("SIDMIX") or shutil.which("sidmix") or ""
needs_sid_notes = pytest.mark.skipif(
    not SIDMIX or not export_daw._sidmix_notes(SIDMIX),
    reason="no sidmix that writes notes (sidmix 1.5: SIDMIX=<path>)")


# ── core/daw: the grid, the MIDI file, the Sampler instrument, the project ───

def _rows(spec):
    """Rows from ``(count, row length, speed, tempo)`` stretches."""
    out, at, n = [], 0, 0
    for count, length, speed, tempo in spec:
        for _ in range(count):
            out.append(timeline.Row(at, n // 64, n % 64, n // 64, speed, tempo, 4))
            at += length
            n += 1
    return out, at


def _cuts(g, rows):
    """Every row's cut, checked: on its own tick or one shortly before it
    (after the row before's own, at most 20 ms before the row), at that
    tick's sample by the project's tempo — a place that leaves no doubt:
    the same sample rounded down and to the nearest — later than the row
    before's.  None for a row with no such place."""
    out, last = [], (-1, -1)
    for i, r in enumerate(rows):
        cut = g.tick_at(r.frame)
        if cut is None:
            out.append(None)
            continue
        tick, at = cut
        seg = g._seg_of(tick)
        place = g._place(seg, tick)
        own = g.nominal_tick(r.frame)
        assert tick <= own and (not i or tick > g.nominal_tick(rows[i - 1].frame))
        assert tick == own or place >= r.frame - g.rate // timeline.BACK_PER_S
        assert at == place.numerator // place.denominator == g.sample_of(tick)
        assert at <= r.frame                                 # (never after the row's first sample)
        assert at == round(place) and g._sure(seg, place), (tick, float(place))
        part = place - at
        assert part < Fraction(1, 2) and (part == 0 or part >= Fraction(1, 10 ** 6))
        assert tick > last[0] and at > last[1]
        out.append((tick, at))
        last = (tick, at)
    return out


def _modern(n: int, row: Fraction, speed: int, tempo: float):
    """Rows as OpenMPT's own tempo modes make them: each at the whole sample
    of its exact time, so their lengths differ by a sample."""
    at = [int(k * row) for k in range(n + 1)]
    return [(1, at[k + 1] - at[k], speed, tempo) for k in range(n)]


def test_the_grid_puts_every_row_on_a_tick_and_follows_tempo_changes():
    rows, frames = _rows([(64, 4800, 5, 125.0), (32, 5760, 6, 125.0), (900, 2664, 3, 135.0)])
    g = timeline.make_grid(rows, frames, 48000)
    # the tempos a project keeps: to 1/10000 BPM.  The third stretch's own (135.135135…)
    # isn't one: its first row gets the tempo that puts the rows a quarter of a sample
    # past their ticks' samples, the rest the kept tempo below it and the one above in turn
    assert [g.bpm(s) for s in g.segments[:2]] == [150.0, 125.0]
    third = [g.bpm(s) for s in g.segments[2:]]
    assert abs(third[0] - 135.1351) < 0.02 and set(third[1:]) == {135.1351, 135.1352} and len(third) < 12
    # rows are sixteenth notes (240 ticks), a 32nd where that makes a usual tempo (speed 3)
    assert [s.row_ticks for s in g.segments[:3]] == [240, 240, 120]
    # every row is cut at its own first sample, on its own tick — a place that is the
    # same sample rounded down or to the nearest
    cuts = _cuts(g, rows)
    assert g.exact and not g.uncut and cuts == [(g.nominal_tick(r.frame), r.frame) for r in rows]
    assert cuts[:3] == [(0, 0), (240, 4800), (480, 9600)]
    assert cuts[64] == (64 * 240, 64 * 4800) and cuts[96] == (96 * 240, 64 * 4800 + 32 * 5760)
    assert cuts[97][0] == 96 * 240 + 120 and cuts[-1][0] == 96 * 240 + 899 * 120
    for (tick, at), r in zip(cuts[98:], rows[98:]):
        over = g._place(g._seg_of(tick), tick) - r.frame
        assert timeline.BAND[0] <= over <= timeline.BAND[1]
    # what one hears, and a MIDI file's tempos: the stretches' own, two changes
    assert g.tempo_changes() == 2 and g.stretch_bpms()[:2] == [150.0, 125.0]
    assert g.midi_tempos() == [(0, 400000), (64 * 240, 480000), (96 * 240, 444000)]
    assert g.end_tick == g.nominal_tick(frames)


def test_rows_at_speed_7_keep_their_samples_whichever_way_a_tick_is_rounded():
    """Speed 7 at tempo 125: 6720 samples a row, 107.142857… BPM — kept as
    107.1428 and 107.1429 in turn, every row's tick a fraction of a sample
    past the row's own sample."""
    rows, frames = _rows([(3000, 6720, 7, 125.0)])
    g = timeline.make_grid(rows, frames, 48000)
    bpms = [g.bpm(s) for s in g.segments]
    # (the first row's tempo puts the second a quarter of a sample past its tick's)
    assert abs(bpms[0] - 107.1428) < 0.01 and set(bpms[1:]) == {107.1428, 107.1429}
    assert 2 < len(g.segments) < 80
    assert g.exact and _cuts(g, rows) == [(240 * i, 6720 * i) for i in range(3000)]
    over = [g._place(g._seg_of(240 * i), 240 * i) - 6720 * i for i in range(1, 3000)]
    assert timeline.BAND[0] <= min(over) and max(over) <= timeline.BAND[1]
    assert g.tempo_changes() == 0
    assert g.midi_tempos() == [(0, 560000)]             # (a MIDI file gets the rows' own tempo)


def test_a_kept_tempo_whose_ticks_are_thirds_of_a_sample_is_moved_off_the_edge():
    """Speed 4 at tempo 150: 112.5 BPM is a tempo a project keeps, 80/3
    samples a tick — every row's tick ON its sample by sums of thirds, which
    a program's arithmetic may put just under it.  One row's tempo moves the
    rows a quarter of a sample past."""
    rows, frames = _rows([(500, 3200, 4, 150.0)])
    g = timeline.make_grid(rows, frames, 48000)
    assert g.exact and len(g.segments) == 2 and g.bpm(g.segments[1]) == 112.5
    assert abs(g.bpm(g.segments[0]) - 112.5) < 0.02 and g.segments[1].tick == g.segments[0].row_ticks
    assert _cuts(g, rows) == [(g.nominal_tick(r.frame), r.frame) for r in rows]
    assert g.stretch_bpms() == [112.5] and g.midi_tempos() == [(0, 533333)]
    # a tempo of whole samples a tick needs none of it
    rows, frames = _rows([(500, 4800, 6, 125.0)])
    g = timeline.make_grid(rows, frames, 48000)
    assert g.exact and [g.bpm(s) for s in g.segments] == [150.0]


def test_rows_of_uneven_lengths_are_cut_on_sure_ticks_and_the_rows_after_them_are_exact():
    # OpenMPT's own tempo mode at tempo 158, speed 6: rows of 4556 and 4557 samples.
    # One tempo; a row whose own tick isn't a sure place is cut on one shortly before
    spec = _modern(1200, Fraction(455696, 100), 6, 158.0)
    rows, frames = _rows(spec)
    g = timeline.make_grid(rows, frames, 48000)
    cuts = _cuts(g, rows)
    assert len(g.segments) == 1 and not g.exact and not g.uncut and None not in cuts
    early = [r.frame - at for (_t, at), r in zip(cuts, rows)]
    assert 0 <= min(early) and 100 < max(early) <= 48000 // timeline.BACK_PER_S
    assert sum(1 for (t, _a), r in zip(cuts, rows) if t == g.nominal_tick(r.frame)) > 400
    # … and whole-length rows after them are on their own samples from their first row on
    rows, frames = _rows(spec[:300] + [(800, 6720, 7, 125.0)])
    g = timeline.make_grid(rows, frames, 48000)
    cuts = _cuts(g, rows)
    assert cuts[300:] == [(g.nominal_tick(r.frame), r.frame) for r in rows[300:]]
    assert g.tempo_changes() == 1 and len(g.midi_tempos()) == 2


def test_a_cut_is_never_after_its_rows_first_sample():
    # speeds 5 and 7 in turn at tempo 131 (916 samples a tick): one tempo for the tune,
    # by which most rows' own ticks fall a sample or two AFTER the row — cut before it
    rows, frames = _rows([(1, 916 * (5, 7)[i % 2], (5, 7)[i % 2], 131.0) for i in range(2000)])
    g = timeline.make_grid(rows, frames, 48000)
    assert len(g.segments) == 1 and not g.exact and not g.uncut
    late = [g._place(g.segments[0], g.nominal_tick(r.frame)) - r.frame >= 1 for r in rows]
    assert sum(late) > 50
    cuts = _cuts(g, rows)                                # (asserts at <= the row's frame)
    assert all(t < g.nominal_tick(r.frame) for (t, _a), r, x in zip(cuts, rows, late) if x)
    assert max(r.frame - at for (_t, at), r in zip(cuts, rows)) < 200


def test_uneven_rows_with_no_sure_tick_in_reach_get_tempos_of_their_own_then_no_cut(monkeypatch):
    # rows of 6720 and 6721 samples: 28.002 samples a tick — no tick near a row
    # is far enough from a sample's edge.  The row before gets a tempo of its own …
    rows, frames = _rows([(1, 6720 + i % 2, 7, 125.0) for i in range(300)])
    g = timeline.make_grid(rows, frames, 48000)
    cuts = _cuts(g, rows)
    assert g.exact and not g.uncut and len(g.segments) > 250
    assert cuts == [(g.nominal_tick(r.frame), r.frame) for r in rows]
    assert g.tempo_changes() == 0 and len(g.midi_tempos()) == 1
    # … at most MAX_STEER times a tune: past that a row has no cut
    monkeypatch.setattr(timeline, "MAX_STEER", 40)
    g = timeline.make_grid(rows, frames, 48000)
    cuts = _cuts(g, rows)
    assert not g.exact and g.uncut == cuts.count(None) > 50 and cuts[:40].count(None) == 0


def test_a_delayed_row_stays_in_its_stretch_and_a_tempo_rows_own_length_is_a_stretch():
    # row 3 lasts three rows (a pattern delay); row 8 is the row a tempo command sits
    # in (its length is neither tempo's); then the new tempo's rows
    spec = [(3, 5760, 6, 125.0), (1, 3 * 5760, 6, 125.0), (4, 5760, 6, 125.0),
            (1, 5120, 6, 125.0), (8, 4800, 6, 150.0)]
    rows, frames = _rows(spec)
    g = timeline.make_grid(rows, frames, 48000)
    assert g.exact and len(g.segments) == 3
    assert [g.tick_at(r.frame)[0] for r in rows[:6]] == [0, 240, 480, 720, 1440, 1680]
    # (the odd row's own tempo, 140.625 BPM, is thirds of a sample a tick: it gets the
    # kept tempo beside it that puts the rows after it a quarter of a sample past)
    bpms = [g.bpm(s) for s in g.segments]
    assert bpms[0] == 125.0 and bpms[2] == 150.0 and 0 < abs(bpms[1] - 140.625) < 0.02
    assert g.stretch_bpms() == [125.0, 140.625, 150.0]
    assert _cuts(g, rows) == [(g.nominal_tick(r.frame), r.frame) for r in rows]
    # a tune that opens with a delayed row: its rows are the next row's length
    rows, frames = _rows([(1, 4 * 5760, 6, 125.0), (8, 5760, 6, 125.0)])
    g = timeline.make_grid(rows, frames, 48000)
    assert g.exact and len(g.segments) == 1 and g.bpm(g.segments[0]) == 125.0
    assert g.tick_at(rows[1].frame)[0] == 4 * 240
    # rows a sample longer and shorter in turn (OpenMPT's own tempo modes): one
    # tempo; every row's own tick is the right one, its cut a sure place by it
    rows, frames = _rows([(1, int((i + 1) * 4090.54) - int(i * 4090.54), 6, 123.0)
                          for i in range(120)])
    g = timeline.make_grid(rows, frames, 48000)
    assert len(g.segments) == 1 and not g.exact and not g.uncut
    assert [g.nominal_tick(r.frame) for r in rows] == [g.segments[0].row_ticks * i
                                                       for i in range(len(rows))]
    assert None not in _cuts(g, rows)


def test_a_tune_that_changes_speed_every_row_gets_one_tempo():
    rows, frames = _rows([(1, 4800, 5, 125.0), (1, 6720, 7, 125.0)] * 80)
    g = timeline.make_grid(rows, frames, 48000)
    assert len(g.segments) == 1 and g.bpm(g.segments[0]) == 150.0
    # (speeds 5 and 7 at tempo 125: both rows are whole ticks of the one tempo)
    assert g.exact and [g.tick_at(r.frame)[0] for r in rows[:4]] == [0, 240, 576, 816]
    assert all(a < b for a, b in zip([g.tick_at(r.frame)[0] for r in rows],
                                     [g.tick_at(r.frame)[0] for r in rows[1:]]))


def test_the_midi_file_reads_back_with_note_offs_before_note_ons():
    parts = [("Ch01 - 01 Lead", [(0, 60, 100, 240), (240, 62, 64, 240), (480, 60, 127, 100)]),
             ("Ch02 - 03 Bäss", [(0, 36, 1, 960)])]
    data = midi.build(title="T", tempos=[(0, 400000), (960, 480000)],
                      markers=[(0, "Order 00 - Pattern 02")], parts=parts, end_tick=3840)
    got = midi.read(data)
    assert got["ppq"] == 960 and got["tempos"] == [(0, 400000), (960, 480000)]
    assert got["markers"] == [(0, "Order 00 - Pattern 02")]
    assert got["parts"] == [(n, sorted(notes)) for n, notes in parts]
    # at tick 240 of part 1: the note-off of key 60, then the note-on of key 62
    trk = data.index(b"MTrk", data.index(b"MTrk") + 4)
    off, on = data.index(bytes([0x80, 60, 0]), trk), data.index(bytes([0x90, 62, 64]), trk)
    assert off < on
    assert midi.channel_of(9) == 10                  # (never the drum channel)


def test_a_sampler_instrument_reads_back():
    smp = exs.Sample("Ch01.wav", "", 44, 4800, 48000, 24, 2, 28900)
    zones = [exs.Zone("060-001", 60, 1, 1, 0, 0, 2400), exs.Zone("060-002", 60, 2, 2, 0, 2400, 2400),
             exs.Zone("062-001", 62, 1, 1, 0, 100, 50)]
    data = exs.build("Ch01 - 01 Lead", [smp], zones)
    got = exs.read(data)
    assert got == {"name": "Ch01 - 01 Lead", "zones": zones, "samples": [smp]}
    assert len(data) == (84 + 40) + 3 * (84 + 96) + (84 + 92) + (84 + 592) + (84 + 1108)
    assert data[:4] == bytes([1, 1, 0, 0]) and data[16:20] == b"JBOS"


def _pcm_wav(path: Path, frames: int, seed: int, bits: int = 24, rate: int = 48000) -> bytes:
    """A stereo PCM WAV of a deterministic pattern (no zeros); its audio bytes."""
    bps = bits // 8
    pcm = bytes(((i * 7 + seed) % 251) + 1 for i in range(frames * 2 * bps))
    fmt = struct.pack("<HHIIHH", 1, 2, rate, rate * 2 * bps, 2 * bps, bits)
    path.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE" + b"fmt "
                     + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm)
    return pcm


def _media(bundle: Path, name: str) -> "tuple[bytes, int]":
    """``(audio bytes, bytes per frame)`` of a project's audio file."""
    f = bundle / "Media" / "Audio Files" / name
    off, dlen, _rate, bits, ch, _end = logic._wav_layout(f)
    return f.read_bytes()[off:off + dlen], ch * bits // 8


def test_a_project_of_regions_cut_from_one_file_reads_back(tmp_path):
    a = _pcm_wav(tmp_path / "Ch01.wav", 9600, 1)
    b = _pcm_wav(tmp_path / "Ch02.wav", 9600, 2)
    files = [logic.AudioFile("Ch01.wav", tmp_path / "Ch01.wav", 9600, 48000, 24, 2),
             logic.AudioFile("Ch02.wav", tmp_path / "Ch02.wav", 9600, 48000, 24, 2)]
    audio = [logic.AudioTrack("Ch01", [logic.Region(0, 0, 0, 4800, "01 Lead"),
                                       logic.Region(0, 240, 4800, 2400, "02 Bass"),
                                       logic.Region(0, 360, 7200, 2400, "01 Lead")]),
             logic.AudioTrack("Ch02", [logic.Region(1, 0, 0, 9600, "Ch02")])]
    notes = [(0, 60, 1, 240), (240, 62, 1, 120), (360, 60, 2, 120)]
    out = tmp_path / "T.logicx"
    members = logic.build(out, rate=48000, files=files, audio=audio,
                          midi=[logic.MidiTrack("Ch01 - 01 Lead", notes)],
                          tempos=[(0, 150.0)], markers=[(0, "Order 00 - Pattern 02"), (240, "B")])
    names = [n for n, _p in members]
    # every region is a file of its own, the whole of it (what Logic takes): a part of a
    # file is cut out of it; a file that is one whole region stays as it is
    assert names == ["Alternatives/000/MetaData.plist", "Alternatives/000/ProjectData",
                     "Media/Audio Files/Ch01 0001.wav", "Media/Audio Files/Ch01 0002.wav",
                     "Media/Audio Files/Ch01 0003.wav", "Media/Audio Files/Ch02.wav",
                     "Resources/ProjectInformation.plist"]
    assert _media(out, "Ch01 0001.wav")[0] == a[:4800 * 6]
    assert _media(out, "Ch01 0002.wav")[0] == a[4800 * 6:7200 * 6]
    assert _media(out, "Ch01 0003.wav")[0] == a[7200 * 6:] and _media(out, "Ch02.wav")[0] == b
    for n in ("Ch01 0002.wav", "Ch02.wav"):
        blob = (out / "Media/Audio Files" / n).read_bytes()
        assert blob.count(b"LGWV") == 1 and struct.unpack_from("<I", blob, 4)[0] == len(blob) - 8
    pd = ProjectData.parse((out / "Alternatives/000/ProjectData").read_bytes())
    m = session_model(pd)
    assert m["initial_bpm"] == 150.0 and [t for _k, t in m["markers"]] == ["Order 00 - Pattern 02", "B"]
    got = sorted((r["file"], r["position_tick"], r["trim_in_samples"], r["length_samples"], r["name"],
                  r["region_k"]) for r in m["audio_regions"])
    assert got == [("Ch01 0001.wav", 0, 0, 4800, "01 Lead", 0), ("Ch01 0002.wav", 240, 0, 2400, "02 Bass", 0),
                   ("Ch01 0003.wav", 360, 0, 2400, "01 Lead", 0), ("Ch02.wav", 0, 0, 9600, "Ch02", 0)]
    # (a file's reference, its one region: as many of each as files)
    assert sum(r.tag == b"lFuA" for r in pd.records) == sum(r.tag == b"gRuA" for r in pd.records) == 4
    # the two channels are on two tracks, the MIDI notes on a third
    by_track = {}
    for r in m["audio_regions"]:
        by_track.setdefault(r["track"], set()).add(r["file"][:4])
    assert sorted(map(sorted, by_track.values())) == [["Ch01"], ["Ch02"]]
    midi_regions = [r for r in m["midi_regions"] if r["notes"]]
    assert [sorted(r["notes"]) for r in midi_regions] == [notes]
    assert midi_regions[0]["track"] not in by_track
    with pytest.raises(ValueError):
        logic.build(tmp_path / "U.logicx", rate=22050, files=[], audio=audio)
    with pytest.raises(logic.TooManyTracks):
        logic.build(tmp_path / "V.logicx", rate=48000, files=[],
                    audio=[logic.AudioTrack(f"T{i}") for i in range(logic.MAX_TRACKS + 1)])
    with pytest.raises(logic.TooManyTracks):             # (… and more regions than files it is given)
        logic.build(tmp_path / "W.logicx", rate=48000, files=files, audio=[logic.AudioTrack(
            "Ch01", [logic.Region(0, i, i, 1, "") for i in range(logic.MAX_REGIONS + 1)])])


def test_a_project_of_audio_tracks_alone_has_no_instrument_track(tmp_path):
    _pcm_wav(tmp_path / "01 Voice 1.wav", 4410, 3, bits=16, rate=44100)
    f = logic.AudioFile("01 Voice 1.wav", tmp_path / "01 Voice 1.wav", 4410, 44100, 16, 2)
    out = tmp_path / "S.logicx"
    logic.build(out, rate=44100, files=[f] * 1,
                audio=[logic.AudioTrack("Voice 1", [logic.Region(0, 0, 0, 4410, "Voice 1")]),
                       logic.AudioTrack("Voice 2"), logic.AudioTrack("Voice 3")])
    pd = ProjectData.parse((out / "Alternatives/000/ProjectData").read_bytes())
    m = session_model(pd)
    assert len(m["audio_regions"]) == 1 and not [r for r in m["midi_regions"] if r["notes"]]
    assert m["audio_regions"][0]["length_samples"] == 4410
    from soniqboom.vendor.logicx import inspect as lx_inspect, projectdata
    strips = [e["name"] for e in lx_inspect.environment(pd) if e["kind"] == 4]
    assert strips[-3:] == ["Voice 1", "Voice 2", "Voice 3"]
    assert projectdata._instrument_arrange_positions(pd) == {}       # (no instrument track)
    assert projectdata._audio_track_count(pd) == 3


# ── a kit: a channel's stem cut at its notes ────────────────────────────────

def test_a_chord_on_one_channel_keeps_every_note_in_the_midi_parts():
    # (a sequence's track plays a chord: three keys of one instrument at once)
    frames = 4 * 4800
    rows, _n = _rows([(4, 4800, 5, 125.0)])
    grid = timeline.make_grid(rows, frames, 48000)
    notes = timeline.Notes(1, [[timeline.Note(0, 61, 0, -1), timeline.Note(0, 65, 0, -1),
                                timeline.Note(0, 68, 0, -1), timeline.Note(4800, 61, 0, -1),
                                timeline.Note(4800, 61, 0, -1)]], [[]])
    k = kitmod.build(grid=grid, notes=notes, stems={}, channel_names=[""], inst_labels=["01 Pad"],
                     frames=frames)
    assert k.midi_parts == [("Ch01 - 01 Pad", [(0, 60, 100, 240), (0, 64, 100, 240),
                                               (0, 67, 100, 240), (240, 60, 100, 720)])]
    assert k.notes == 4                                  # (the same key twice at once: one note)


def test_a_channel_cut_at_its_notes_rebuilds_and_same_recordings_share_a_velocity(tmp_path):
    frames, fb = 4 * 4800, 6
    # rows 0 and 2 are the same audio; row 1 another; row 3 silence
    a = (bytes(range(1, 251)) * 116)[:4800 * fb]
    b = (bytes(range(250, 0, -1)) * 116)[:4800 * fb]
    pcm = a + b + a + bytes(4800 * fb)
    p = tmp_path / "Ch01.wav"
    p.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE" + b"fmt " + struct.pack(
        "<IHHIIHH", 16, 1, 2, 48000, 48000 * fb, fb, 24) + b"data" + struct.pack("<I", len(pcm)) + pcm)
    rows, _n = _rows([(4, 4800, 5, 125.0)])
    grid = timeline.make_grid(rows, frames, 48000)
    notes = timeline.Notes(1, [[timeline.Note(0, 61, 0, -1), timeline.Note(4800, 61, 0, 32),
                                timeline.Note(9600, 61, 0, 64), timeline.Note(14400, 63, 1, -1)]],
                           [[]])
    with open(p, "rb") as fh:
        k = kitmod.build(grid=grid, notes=notes, stems={0: (0, fh, 44, fb)}, channel_names=[""],
                         inst_labels=["01 Lead", "02 Bass"], frames=frames)
    assert [t.name for t in k.audio] == ["Ch01"] and k.regions == 3      # (the silent row: none)
    assert [(r.tick, r.start, r.frames, r.name) for r in k.audio[0].regions] == [
        (0, 0, 4800, "01 Lead"), (240, 4800, 4800, "01 Lead"), (480, 9600, 4800, "01 Lead")]
    (part,) = k.parts
    assert part.name == "Ch01 - 01 Lead"
    assert part.notes == [(0, 60, 1, 240), (240, 60, 2, 240), (480, 60, 1, 240)]
    assert part.zones == [kitmod.Zone(60, 1, 0, 4800), kitmod.Zone(60, 2, 4800, 4800)]
    # the MIDI file's notes: every note, with its volume and to the next note
    assert k.midi_parts == [("Ch01 - 01 Lead", [(0, 60, 100, 240), (240, 60, 64, 240),
                                                (480, 60, 127, 240)]),
                            ("Ch01 - 02 Bass", [(720, 62, 100, 240)])]
    with open(p, "rb") as fh:
        k2 = kitmod.build(grid=grid, notes=notes, stems={0: (0, fh, 44, fb)}, channel_names=["Lead"],
                          inst_labels=["01 Lead", "02 Bass"], frames=frames, per_instrument=True)
    assert [t.name for t in k2.audio] == ["Ch01 Lead - 01 Lead"]


def test_a_note_with_no_sure_place_has_no_cut_and_stays_in_the_region_before(tmp_path, monkeypatch):
    # rows of 6720 and 6721 samples, and only 10 of them given a tempo of their own:
    # most of the later rows have no tick at a sure place
    monkeypatch.setattr(timeline, "MAX_STEER", 10)
    rows, frames = _rows([(1, 6720 + i % 2, 7, 125.0) for i in range(60)])
    grid = timeline.make_grid(rows, frames, 48000)
    cuts = [grid.tick_at(r.frame) for r in rows]
    none = [i for i, c in enumerate(cuts) if c is None]
    assert 10 < len(none) < 50 and none[0] > 10
    fb = 6
    pcm = b"".join(bytes([1 + i % 250, 2, 3, 4, 5, 6]) * (rows[i + 1].frame - rows[i].frame if i + 1 < len(rows)
                                                          else frames - rows[i].frame)
                   for i in range(len(rows)))
    p = tmp_path / "c.wav"
    p.write_bytes(b"\0" * 44 + pcm)
    # channel 1 plays a note every row; channel 2 only on rows that have no cut; channel 3's
    # first note is on such a row, its second (another instrument) on one that has a cut
    yes = next(i for i in range(none[0] + 1, 60) if cuts[i] is not None)
    notes = timeline.Notes(3, [[timeline.Note(r.frame, 61, 0, -1) for r in rows],
                               [timeline.Note(rows[i].frame, 64, 1, -1) for i in none[:5]],
                               [timeline.Note(rows[none[0]].frame, 64, 1, -1),
                                timeline.Note(rows[yes].frame, 66, 0, -1)]], [[], [], []])
    with open(p, "rb") as fh, open(p, "rb") as fh2, open(p, "rb") as fh3:
        k = kitmod.build(grid=grid, notes=notes,
                         stems={0: (0, fh, 44, fb), 1: (1, fh2, 44, fb), 2: (2, fh3, 44, fb)},
                         channel_names=["", "", ""], inst_labels=["01 A", "02 B"], frames=frames)
    assert k.uncut == len(none) + 5 + 1 and k.notes == 60 + 5 + 2
    one, two, three = k.audio
    # (channel 3: what sounds before its first cut goes with its FIRST note's instrument)
    assert [(r.tick, r.start, r.name) for r in three.regions] == [
        (0, 0, "02 B"), (cuts[yes][0], cuts[yes][1], "01 A")]
    # channel 1: a region per cut, each as long as to the next cut — the file, sample for sample
    assert len(one.regions) == 60 - len(none)
    buf = bytearray(len(pcm))
    for r in one.regions:
        at = grid.sample_of(r.tick)
        assert at == r.start
        buf[at * fb:(at + r.frames) * fb] = pcm[r.start * fb:(r.start + r.frames) * fb]
    assert bytes(buf) == pcm
    # … its Sampler notes are the cut ones; the MIDI file has every note
    assert sum(len(q.notes) for q in k.parts if q.channel == 0) == 60 - len(none)
    assert [len(n) for _name, n in k.midi_parts] == [60, 5, 1, 1]
    # a channel that sounds but has no note at all: its render as one region
    with open(p, "rb") as fh:
        k0 = kitmod.build(grid=grid, notes=timeline.Notes(1, [[]], [[]]), stems={0: (0, fh, 44, fb)},
                          channel_names=[""], inst_labels=[], frames=frames, labels=["OPL 8 SD HH"])
    assert [(t.name, [(r.tick, r.start, r.frames) for r in t.regions]) for t in k0.audio] == [
        ("OPL 8 SD HH", [(0, 0, frames)])] and not k0.parts and not k0.midi_parts
    # channel 2 has no cut at all: one region, the whole file, from the start
    assert [(r.tick, r.start, r.frames, r.name) for r in two.regions] == [(0, 0, frames, "02 B")]


def test_a_key_with_more_recordings_than_velocities_goes_on_in_a_second_part(tmp_path):
    n, fb = 130, 6
    pcm = b"".join(bytes([i + 1]) * (48 * fb) for i in range(n))
    p = tmp_path / "c.wav"
    p.write_bytes(b"\0" * 44 + pcm)
    rows, frames = _rows([(n, 48, 5, 125.0)])
    grid = timeline.make_grid(rows, frames, 48000)
    notes = timeline.Notes(1, [[timeline.Note(r.frame, 61, 0, -1) for r in rows]], [[]])
    with open(p, "rb") as fh:
        k = kitmod.build(grid=grid, notes=notes, stems={0: (0, fh, 44, fb)}, channel_names=[""],
                         inst_labels=["01 X"], frames=frames)
    assert [(p.name, len(p.zones), len(p.notes)) for p in k.parts] == [
        ("Ch01 - 01 X", 127, 127), ("Ch01 - 01 X (part 2)", 3, 3)]
    assert sorted(z.velocity for z in k.parts[0].zones) == list(range(1, 128))


def test_a_zip_of_deflated_and_stored_members_reads_back():
    import zlib
    a, b = bytes(range(256)) * 4000, b"stored as it is"
    for force64 in (False, True):
        z = zlib.compressobj(1, zlib.DEFLATED, -15)
        packed = z.compress(a) + z.flush()
        files = [("d/a.wav", len(packed), zlib.crc32(a), len(a)), ("d/b.txt", len(b), zlib.crc32(b))]
        heads, tail = ex._zip_plan(files, force64=force64, when=1.7e9)
        blob = heads[0] + packed + heads[1] + b + tail
        zf = zipfile.ZipFile(io.BytesIO(blob))
        assert zf.testzip() is None and zf.read("d/a.wav") == a and zf.read("d/b.txt") == b
        ia, ib = zf.infolist()
        assert (ia.compress_type, ia.file_size, ia.compress_size) == (
            zipfile.ZIP_DEFLATED, len(a), len(packed))
        assert ib.compress_type == zipfile.ZIP_STORED


def test_deflating_a_file_gives_its_stream_crc_and_size(tmp_path):
    import zlib
    data = bytes(range(200)) * 30000
    (tmp_path / "x.wav").write_bytes(data)
    size, crc, n = ex._deflated(tmp_path / "x.wav", tmp_path / "x.z")
    packed = (tmp_path / "x.z").read_bytes()
    assert (size, crc, n) == (len(packed), zlib.crc32(data), len(data)) and size < n // 10
    assert zlib.decompress(packed, -15) == data


# ── the export job ──────────────────────────────────────────────────────────

def _play(app, tid: str) -> None:
    c = app.c
    assert c.get(f"/api/stream/{tid}").status_code == 200
    for _ in range(100):
        if c.get(f"/api/tracks/{tid}/voices").json().get("mute"):
            return
        time.sleep(0.2)
    raise AssertionError("the voices never came")


def _logic_zip(app, tid: str, **params) -> "tuple[zipfile.ZipFile, dict, str]":
    c = app.c
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "logic", **params})
    assert r.status_code == 202, r.text
    assert r.json()["kind"] == "logic" and r.json()["filename"].endswith(" - LogicPro.zip")
    st = app.wait(r.json()["id"], limit=600)
    assert st["state"] == "done" and st["progress"] == 1.0, st
    r = c.get(f"/api/exports/{st['id']}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert int(r.headers["content-length"]) == len(r.content) == st["size"]
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.testzip() is None
    folder = st["filename"][:-4]
    assert all(n.startswith(folder + "/") for n in zf.namelist())
    # the audio is deflated (it packs well), every other member stored
    assert all((i.compress_type == zipfile.ZIP_DEFLATED) == i.filename.endswith(".wav")
               for i in zf.infolist())
    return zf, st, folder


def _text(zf, member: str, *, width: bool = True) -> str:
    """A text file of the ZIP: UTF-8 with a BOM, CRLF lines, none wider than
    76 columns but a single word (``width=False``: that one not checked — a
    test that checks it last, apart)."""
    raw = zf.read(member)
    assert raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"\r\n") and b"\n" not in raw.replace(
        b"\r\n", b"")
    text = raw[3:].decode("utf-8")
    if width:
        assert all(len(ln) <= 76 or " " not in ln.strip() for ln in text.split("\r\n")), text
    return text


MIX = export_daw.MIX_NAME                       # ("00 Full mix.flac": beside a project of tracks)


def _flac_info(blob: bytes) -> "tuple[int, int, int, int]":
    """``(rate, bits, channels, frames)`` of a FLAC file's STREAMINFO."""
    assert blob[:4] == b"fLaC" and blob[4] & 0x7F == 0
    si = blob[8:8 + 34]
    v = int.from_bytes(si[10:18], "big")
    rate, ch, bits, frames = v >> 44, ((v >> 41) & 7) + 1, ((v >> 36) & 31) + 1, v & ((1 << 36) - 1)
    return rate, bits, ch, frames


def _mix_wav(zf, folder: str) -> bytes:
    """The ZIP's "00 Full mix.flac" — the render as Save audio gives it
    (its own rate and depth, gain applied, tagged), stored — decoded to a
    plain PCM WAV (ffmpeg; skipped without it)."""
    import subprocess
    import tempfile
    info = zf.getinfo(f"{folder}/{MIX}")
    assert info.compress_type == zipfile.ZIP_STORED
    blob = zf.read(info.filename)
    rate, bits, ch, frames = _flac_info(blob)
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg to decode the full mix's FLAC")
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d) / "m.flac", Path(d) / "m.wav"
        src.write_bytes(blob)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-map_metadata", "-1",
                        "-fflags", "+bitexact", "-c:a", f"pcm_s{bits}le", str(dst)], check=True)
        wav = dst.read_bytes()
    pcm, r2, b2, c2 = _wav_audio(wav)
    assert (r2, b2, c2) == (rate, bits, ch) and len(pcm) == frames * ch * bits // 8
    return wav


def _mix_audio(zf, folder: str) -> "tuple[bytes, int, int, int]":
    """``(PCM, rate, bits, channels)`` of the ZIP's full mix (``_mix_wav``)."""
    return _wav_audio(_mix_wav(zf, folder))


def _wav_audio(blob: bytes) -> "tuple[bytes, int, int, int]":
    """``(audio, rate, bits, channels)`` of a PCM WAV's bytes."""
    i = blob.index(b"fmt ")
    tag, ch, rate, _br, _ba, bits = struct.unpack_from("<HHIIHH", blob, i + 8)
    j = blob.index(b"data")
    n = struct.unpack_from("<I", blob, j + 4)[0]
    return blob[j + 8:j + 8 + n], rate, bits, ch


def _idir(zf, folder: str) -> str:
    """Where the ZIP has the Sampler instruments: inside the project that has
    them loaded ("… - Instruments.logicx/Media/Sampler Instruments/"), else
    its own "Sampler Instruments/" folder."""
    mark = ".logicx/Media/Sampler Instruments/"
    for n in zf.namelist():
        if mark in n:
            return n[:n.index(mark) + len(mark)]
    return f"{folder}/Sampler Instruments/"


def _smp(zf, folder: str, name: str) -> str:
    """An instrument's audio file: beside the instruments in the project that
    has them loaded, else under Samples/."""
    d = _idir(zf, folder)
    return d + name if ".logicx/" in d else f"{d}Samples/{name}"


def _pdir(zf, folder: str, base: str, kind: str = "Notes") -> str:
    """The project's folder in the ZIP: "… - Notes.logicx" (or "… - Stems.logicx")
    where the ZIP has the two, else its one project's."""
    two = f"{folder}/{base} - {kind}.logicx"
    return two if any(n.startswith(two + "/") for n in zf.namelist()) else f"{folder}/{base}.logicx"


def _project(zf, folder: str, base: str, kind: str = "Notes"):
    return session_model(ProjectData.parse(
        zf.read(f"{_pdir(zf, folder, base, kind)}/Alternatives/000/ProjectData")))


def _sampler_names(zf, pdir: str) -> "list[str]":
    """The instrument each Sampler of the project at ``pdir`` (its folder in
    the ZIP) names."""
    from soniqboom.core.daw import sampler_seed
    pd = ProjectData.parse(zf.read(f"{pdir}/Alternatives/000/ProjectData"))
    o = sampler_seed.SAMPLER_NAME_OFFS[0]
    names = [r.raw[o:o + sampler_seed.SAMPLER_NAME_FIELD].split(b"\0")[0].decode()
             for r in pd.records
             if r.tag == b"UCuA" and logic._u32(r.raw, logic.REC_HEADER + 4) & 0xFFFF == 1]
    return [n for n in names if n.endswith(".exs")]       # (not the base's own metronome preset)


def _inst_projects(zf, folder: str, base: str) -> "list[str]":
    """The Instruments projects' folders in the ZIP, in order: "… -
    Instruments.logicx", "… - Instruments 2.logicx", …"""
    found = {n[len(folder) + 1:].split("/", 1)[0] for n in zf.namelist()
             if n.startswith(f"{folder}/{base} - Instruments")}
    out = [f"{folder}/{base} - Instruments.logicx"]
    while f"{base} - Instruments {len(out) + 1}.logicx" in found:
        out.append(f"{folder}/{base} - Instruments {len(out) + 1}.logicx")
    assert {p[len(folder) + 1:] for p in out} == found, found
    return out


def _each_project_has_its_instruments(zf, folder: str, base: str) -> "list[tuple[str, list[str]]]":
    """Every Instruments project's Samplers name an instrument in THAT
    project's Media/Sampler Instruments/, and every one of them reads back
    with its sample beside it: [(project folder, its Samplers' names)]."""
    out = []
    for pdir in _inst_projects(zf, folder, base):
        d = f"{pdir}/Media/Sampler Instruments/"
        have = {n[len(d):] for n in zf.namelist() if n.startswith(d)}
        names = _sampler_names(zf, pdir)
        assert names and set(names) <= have, (pdir, set(names) - have)
        for n in names:
            (smp,) = exs.read(zf.read(d + n))["samples"]
            assert smp.folder == "" and smp.name in have, (pdir, n, smp.name)
            assert smp.size == zf.getinfo(d + smp.name).file_size
        out.append((pdir, names))
    return out


def _sample_of(zf, folder: str, base: str, m: dict, rate: int = 48000):
    """``tick → sample`` as a DAW works it out from the project's OWN tempo
    map (each tempo as stored: 1/10000 BPM), the place of a tick summed
    exactly over the tempo changes.  Asserts that the place leaves no doubt:
    rounded down and rounded to the nearest are the same sample."""
    points = m["tempo_map"] or [(0, m["initial_bpm"])]
    segs, at = [], Fraction(0)
    for i, (tick, bpm) in enumerate(points):
        if i:
            at += (tick - points[i - 1][0]) * segs[-1][2]
        segs.append((tick, at, Fraction(60 * rate * 10000, 960 * round(bpm * 10000))))

    def sample_of(tick: int) -> int:
        t0, s0, spt = [x for x in segs if x[0] <= tick][-1]
        place = s0 + (tick - t0) * spt
        down = place.numerator // place.denominator
        assert down == round(place) and (place - down) < Fraction(4999, 10000) + Fraction(1, 10 ** 9), (
            tick, float(place))
        return down
    return sample_of


def _voices(zf, folder: str, base: str, m: dict, rate: int = 48000
            ) -> "dict[str, tuple[bytes, int, int, int, int]]":
    """Every channel's / voice's render rebuilt from the Notes project's
    regions — each the whole of its own file — placed at their ticks:
    {its file's name ("Ch01.wav"): (PCM up to its last region's end, rate,
    bits, channels, regions)}.  Fails where two regions overlap or a region
    isn't the whole of its file."""
    sample_of = _sample_of(zf, folder, base, m, rate)
    by_chan: dict = {}
    for r in m["audio_regions"]:
        mt = re.fullmatch(r"(.+) \d{4}\.wav", r["file"])
        by_chan.setdefault(f"{mt.group(1)}.wav" if mt else r["file"], []).append(r)
    pdir = _pdir(zf, folder, base)
    files = {n.rsplit("/", 1)[1] for n in zf.namelist() if n.startswith(pdir + "/Media/Audio Files/")}
    assert files == {r["file"] for r in m["audio_regions"]} and len(files) == len(m["audio_regions"])
    out = {}
    for name, regs in by_chan.items():
        fmt, buf = None, bytearray()
        for r in regs:
            shot, r2, b2, c2 = _wav_audio(zf.read(f"{pdir}/Media/Audio Files/{r['file']}"))
            assert fmt in (None, (r2, b2, c2))
            fmt = (r2, b2, c2)
            fb = c2 * b2 // 8
            n = r["length_samples"]
            assert r["trim_in_samples"] == 0 and r["region_k"] == 0 and n * fb == len(shot)
            s0 = sample_of(r["position_tick"])
            if len(buf) < (s0 + n) * fb:
                buf += bytes((s0 + n) * fb - len(buf))
            assert buf[s0 * fb:(s0 + n) * fb] == bytes(n * fb), "two regions overlap"
            buf[s0 * fb:(s0 + n) * fb] = shot
        out[name] = (bytes(buf), *fmt, len(regs))
    return out


def _kept_renders(monkeypatch, tmp_path: Path) -> "dict[str, Path]":
    """A copy of every voice's / part's whole render as the export makes it
    (each goes through ``export_daw._audio_file``), by its file's name — for
    the renders the ZIP has no whole copy of (an AdLib tune's channels, a
    MIDI song's parts)."""
    kept: "dict[str, Path]" = {}
    real = export_daw._audio_file
    (tmp_path / "kept").mkdir(exist_ok=True)

    def spy(p: Path):
        dst = tmp_path / "kept" / p.name
        shutil.copyfile(p, dst)
        kept[p.name] = dst
        return real(p)
    monkeypatch.setattr(export_daw, "_audio_file", spy)
    return kept


def _rebuilds(zf, folder: str, base: str, m: dict, rate: int = 48000,
              whole: "dict[str, Path] | None" = None) -> "dict[str, int]":
    """Every channel's render rebuilt from the Notes project's regions
    (``_voices``), byte for byte the Sampler instruments' file of it — the
    channel's whole render, in the Instruments project — or, with ``whole``
    (``_kept_renders``), the render the export made: {channel file:
    regions}.  Fails where one doesn't rebuild or has no such file."""
    out = {}
    for name, (buf, r2, b2, c2, n) in _voices(zf, folder, base, m, rate).items():
        pcm, rate_, bits, ch = _wav_audio(whole[name].read_bytes() if whole is not None
                                          else zf.read(_smp(zf, folder, name)))
        assert (rate_, bits, ch) == (r2, b2, c2), name
        assert len(buf) <= len(pcm) and buf + bytes(len(pcm) - len(buf)) == pcm, name
        out[name] = n
    return out


def _wholes(zf, folder: str, base: str, rate: int) -> "list[str]":
    """The ZIP members of every voice's / channel's whole render — rebuilt
    by its regions in the Notes project (``_rebuilds``, which fails where
    one isn't) and the Sampler instruments' file in the Instruments project
    — one per audio track; no "… - Stems.logicx" in the ZIP."""
    assert not [n for n in zf.namelist() if " - Stems.logicx" in n]
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=rate)
    assert len(regions) == len({r["track"] for r in m["audio_regions"]})
    return [_smp(zf, folder, n) for n in sorted(regions)]


def _kept_kits(monkeypatch) -> list:
    """Every MIDI kit a game MIDI song's / Standard MIDI file's export makes
    (``export_daw._gm_kit``'s answer: its parts' notes at 1920 ticks a
    second, ``cuts``), in order."""
    kits: list = []
    real = export_daw._gm_kit

    async def spy(*a, **kw):
        kits.append(await real(*a, **kw))
        return kits[-1]
    monkeypatch.setattr(export_daw, "_gm_kit", spy)
    return kits


def _check_cut(zf, folder: str, base: str, whole: "dict[str, Path]", starts: "dict[str, list[int]]",
               *, thinned: bool = False, parts: "list[str] | None" = None) -> "dict[str, list[int]]":
    """The cut layout's Notes project ("… - Notes.logicx"): each audio track
    — a part / channel, its files "<name> 0001.wav" … — is regions that
    start at sure samples (a whole number of the grid's samples a tick),
    follow one another with no gap and no overlap from the start and end at
    the render's end: their audio, one after the other, is the part's
    render (``whole``, ``_kept_renders``) byte for byte.  ``starts``: {the
    render's file name: its notes' starts in 1/1920 s} — every region but
    the first starts at most one tick before a note, and (not ``thinned``)
    every note within the render has a region that starts at most one tick
    before it.  The MIDI regions' notes (of every Instruments project and
    the Notes project's own) land where a track's regions start (±1 tick) —
    with ``parts`` (the MIDI tracks' names, in order) a project's MIDI
    track k on the audio track named ``parts[k]`` (none: a part the synth
    plays nothing of — its notes alone).
    Answers {file name: its regions' start ticks}."""
    m = _project(zf, folder, base)
    assert m["initial_bpm"] in (110.25, 120.0) and len(m["tempo_map"]) <= 1
    pdir = _pdir(zf, folder, base)
    assert pdir.endswith(" - Notes.logicx")
    by_part: dict = {}
    for r in m["audio_regions"]:
        mt = re.fullmatch(r"(.+) \d{4}\.wav", r["file"])
        by_part.setdefault(f"{mt.group(1)}.wav" if mt else r["file"], []).append(r)
    assert sorted(by_part) == sorted(whole), (sorted(by_part), sorted(whole))
    ticks_of: dict = {}
    frames_of: dict = {}
    spt = None
    for name, regs in by_part.items():
        pcm, rate, bits, ch = _wav_audio(whole[name].read_bytes())
        fb, frames = ch * bits // 8, len(pcm) // (ch * bits // 8)
        bpm = m["initial_bpm"]
        spt_f = Fraction(60 * rate) / (960 * Fraction(str(bpm)))
        assert spt_f.denominator == 1, spt_f                 # (a tick is whole samples: 25)
        spt = int(spt_f)
        regs.sort(key=lambda r: r["position_tick"])
        at, joined = 0, bytearray()
        for r in regs:
            shot, r2, b2, c2 = _wav_audio(zf.read(f"{pdir}/Media/Audio Files/{r['file']}"))
            assert (r2, b2, c2) == (rate, bits, ch)
            n = r["length_samples"]
            assert n > 0 and n * fb == len(shot), r          # (no empty region)
            assert r["trim_in_samples"] == 0 and r["region_k"] == 0
            assert r["position_tick"] * spt == at, (name, r["position_tick"], at)   # (no gap, no overlap)
            joined += shot
            at += n
        assert at == frames and bytes(joined) == pcm, name   # (the part's render, exactly once)
        ticks = [r["position_tick"] for r in regs]
        assert ticks[0] == 0 and len(set(ticks)) == len(ticks)
        notes = sorted({t * rate // 1920 for t in starts[name]})
        for a in ticks[1:]:                                  # (a region starts ≤ 1 tick before a note)
            assert any(a * spt <= s < (a + 1) * spt for s in notes), (name, a)
        if not thinned:
            for s in notes:
                if s < frames:
                    assert s // spt in set(ticks), (name, s)
        ticks_of[name], frames_of[name] = ticks, frames
    if thinned:
        return ticks_of
    # the MIDI tracks' notes land where the audio regions start (±1 tick: the notes are
    # rounded onto the grid, the regions brought down to the tick before)
    sets = {n: set(ts) for n, ts in ticks_of.items()}
    checked = 0
    for p in [pdir] + _inst_projects(zf, folder, base):
        mm = session_model(ProjectData.parse(zf.read(f"{p}/Alternatives/000/ProjectData")))
        regs = sorted((r for r in mm["midi_regions"] if r["notes"]), key=lambda r: r["track"])
        for k, reg in enumerate(regs):
            abs_ticks = [reg["position_tick"] + t for t, *_r in reg["notes"]]
            # (a part's MIDI track is the part's own audio track where they are named alike:
            # a game MIDI song's / a MIDI file's parts, in the kit's order)
            own = f"{parts[k]}.wav" if parts is not None else None
            if own is not None and own not in sets:
                # (a part the synth plays nothing of: its notes, no audio track to land on)
                assert own not in whole, own
                continue
            cands = [own] if own is not None else list(sets)
            hit = []
            for n in cands:
                inside = [T for T in abs_ticks if (T + 1) * spt < frames_of[n]]
                if inside and all(T in sets[n] or T - 1 in sets[n] for T in inside):
                    hit.append(n)
            assert hit, (p, reg["track"], own, abs_ticks[:5])
            checked += 1
    assert checked > 0
    return ticks_of


@needs_openmpt
def test_a_modules_logic_zip_its_regions_notes_and_instruments(app, monkeypatch):
    async def prov(track, track_id):
        return {"source": {"collection": "Modland", "path": "Protracker/Test/actionplatform.mod",
                           "url": "https://ftp.modland.com/pub/modules/Protracker/Test/x.mod"},
                "rows": [("Composer", "Test (Tess Ter), Finland"), ("Release", "Action (1992), Game")],
                "links": [("Demozoo (composer)", "https://demozoo.org/sceners/1/"),
                          ("bad", "javascript:alert(1)")]}
    monkeypatch.setattr(export_daw, "_provenance", prov)
    app.as_("ro1")
    # (a tune that hasn't played is rendered by the job all the same: tests/test_export_unplayed.py)
    _play(app, "trkMOD00001")
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    base = "Test - Action Platform"
    assert folder == f"{base} - LogicPro"
    assert (st["family"], st["layout"], st["audio_tracks"], st["skipped"]) == ("tracker", "notes", 4, 0)
    assert st["midi_tracks"] == 16 and st["source"] is True and st["source_files"] == 1
    names = zf.namelist()
    assert names[:2] == [f"{folder}/About these files.txt", f"{folder}/README.txt"]
    assert names[-1] == f"{folder}/Source/{MOD.name}" and zf.read(names[-1]) == MOD.read_bytes()
    proj = f"{folder}/{base} - Notes.logicx/"
    # two projects: every note as a region of its own, and the MIDI tracks with their
    # instruments — no project of the channels whole (the Voices tab's stems download has them)
    assert st["projects"] == 2 and st["notes_project"] is True
    assert st["instruments_loaded"] == st["midi_tracks"] == st["project_midi_tracks"] == 16
    assert not [n for n in names if " - Stems.logicx" in n]
    assert {n[len(folder) + 1:].split("/", 1)[0] for n in names if ".logicx/" in n} == {
        f"{base} - Notes.logicx", f"{base} - Instruments.logicx"}
    # (the audio files' deflate streams are in ONE file on the server — a download reads
    # one open file, not thousands — a file the ZIP holds twice held once in it)
    exp = ex._EXPORTS[st["id"]]
    packs = {f[1] for f in exp.files if f[0] in exp.spans}
    assert len(packs) == 1 and len(exp.spans) > 2000 and next(iter(packs)).name == "audio.pack"
    assert next(iter(packs)).stat().st_size == sum(
        size for at, size in {(exp.spans[f[0]], f[2]) for f in exp.files if f[0] in exp.spans})
    # the Instruments project: the MIDI tracks alone, on the Notes project's tempo map, with
    # every instrument and each channel's whole render (the file the Sampler instruments play)
    inst_dir = f"{folder}/{base} - Instruments.logicx/Media/Sampler Instruments/"
    assert _idir(zf, folder) == inst_dir
    assert sorted(n[len(inst_dir):] for n in names if n.startswith(inst_dir) and n.endswith(".wav")) == [
        f"Ch0{i}.wav" for i in (1, 2, 3, 4)]
    assert not [n for n in names if n.startswith(f"{folder}/Sampler Instruments/")]
    mi0 = _project(zf, folder, base, "Instruments")
    assert mi0["tempo_map"] == _project(zf, folder, base)["tempo_map"] and len(mi0["markers"]) >= 16
    media = [n for n in names if n.startswith(proj + "Media/")]
    assert all(re.fullmatch(r"Ch0[1-4] \d{4}\.wav", n.rsplit("/", 1)[1]) for n in media)
    assert media[0] == f"{proj}Media/Audio Files/Ch01 0001.wav"
    assert f"{folder}/{base}.mid" in names and f"{folder}/00 Full mix.flac" in names
    # (a channel's audio packs well: the download is well under the files' size)
    assert st["size"] < 0.8 * sum(i.file_size for i in zf.infolist())

    # the project: every channel's file is rebuilt by its regions, one channel a track
    m = _project(zf, folder, base)
    assert m["initial_bpm"] == 150.0 and len(m["markers"]) >= 16
    regions = _rebuilds(zf, folder, base, m)
    assert sorted(regions) == ["Ch01.wav", "Ch02.wav", "Ch03.wav", "Ch04.wav"]
    assert len({r["track"] for r in m["audio_regions"]}) == 4 and len(media) == sum(regions.values())
    assert all(n > 400 for n in regions.values()), regions

    # the channels add up to the full mix (24-bit files of a float render)
    mix, rate, bits, ch = _mix_audio(zf, folder)
    assert (rate, bits, ch) == (48000, 24, 2)            # (the render's own rate and depth)
    chans = [_wav_audio(zf.read(_smp(zf, folder, f"Ch0{i}.wav")))[0]
             for i in (1, 2, 3, 4)]
    assert all(len(x) == len(mix) for x in chans)

    def s24(b, i):
        return int.from_bytes(b[i:i + 3], "little", signed=True)
    worst = max(abs(sum(s24(x, i) for x in chans) - s24(mix, i))
                for i in range(0, min(len(mix), 6 * 96000), 3))
    assert worst <= 64, worst              # (of 2^23: below -102 dBFS — libopenmpt's own rounding)

    # the MIDI tracks' notes and the Sampler instruments rebuild the same files
    midi_regions = [r for r in m["midi_regions"] if r["notes"]]
    insts = sorted(n for n in names if n.endswith(".exs"))
    assert len(midi_regions) == len(insts) == 16
    assert insts[0] == _idir(zf, folder) + "Ch01 - 03 Sample 03.exs"
    sample_of = _sample_of(zf, folder, base, m)
    by_track = sorted(midi_regions, key=lambda r: r["track"])       # (track order: the parts')
    rebuilt: dict = {}
    for n, reg in zip(insts, by_track):
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        assert smp.folder == ""
        blob = zf.read(_smp(zf, folder, smp.name))   # (the channel's render)
        # (the PCM file the export made: its data offset is the file's own)
        assert smp.data_start == blob.index(b"data") + 8
        pcm = _wav_audio(blob)[0]
        assert smp.size == len(blob) and smp.frames * 6 == len(pcm)
        assert all(z.vel_lo == z.vel_hi and 1 <= z.vel_lo <= 127 for z in ins["zones"])
        zones = {(z.key, z.vel_lo): z for z in ins["zones"]}
        assert len(zones) == len(ins["zones"])                    # (a key and velocity: one zone)
        buf = rebuilt.setdefault(smp.name, bytearray(len(pcm)))
        for tick, key, vel, _ln in reg["notes"]:                 # (a note plays its zone, whole)
            z = zones[(key, vel)]
            at = sample_of(reg["position_tick"] + tick)
            buf[at * 6:(at + z.frames) * 6] = pcm[z.start * 6:(z.start + z.frames) * 6]
    for name, buf in rebuilt.items():
        assert bytes(buf) == _wav_audio(zf.read(_smp(zf, folder, name)))[0], name
    assert sorted(rebuilt) == sorted(regions)
    k_notes = sum(len(reg["notes"]) for reg in midi_regions)
    assert k_notes == sum(regions.values())                         # (a note a region)

    # the MIDI file: real velocities, the same ticks
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert mf["ppq"] == 960 and mf["tempos"] == [(0, 400000)]
    assert len(mf["parts"]) == 16 and sum(len(n) for _nm, n in mf["parts"]) == st["notes"] >= k_notes
    assert {v for _nm, notes in mf["parts"] for _t, _k, v, _l in notes} <= set(range(1, 128))
    assert mf["markers"][0] == (0, "Order 00 - Pattern 02")

    # the texts: short, with the source, the scene rows and only http(s) links
    about = _text(zf, f"{folder}/About these files.txt")
    flat = " ".join(about.split())
    assert re.search(r"Source: +Modland, Protracker/Test/actionplatform.mod", about)
    assert "https://ftp.modland.com/pub/modules/Protracker/Test/x.mod" in about
    assert "4 audio tracks, one per channel" in flat and "16 MIDI tracks" in flat
    assert re.search(r"Tempo: +150 BPM; a row is a sixteenth note", about)
    assert re.search(r"Audio: +48,000 Hz, 24-bit, stereo, 1:36\.100", about)
    assert re.search(r"Composer: +Test \(Tess Ter\), Finland", about)
    assert "Demozoo (composer): https://demozoo.org/sceners/1/" in about and "javascript" not in about
    assert len(about.split("\r\n")) < 62
    readme = _text(zf, f"{folder}/README.txt")
    # every text file ends with where it comes from
    last = "Generated by SoniqBoom · https://github.com/SFCyris/SoniqBoom\r\n"
    assert about.endswith("\r\n\r\n" + last) and readme.endswith("\r\n\r\n" + last)
    flat_readme = " ".join(readme.split())
    assert (f"Open “{base} - Notes.logicx” in Logic Pro (12 or later): every note is a region of its "
            "own — move, copy, cut or mute them as you like — and the notes are there as MIDI tracks."
            ) in flat_readme and "Import Mapping" in flat_readme
    assert "either project" not in flat_readme and "Stems.logicx" not in flat_readme
    # (the channels whole: the Voices tab's download, not this ZIP)
    assert ("For every channel as one whole file, use “Channel stems (ZIP)” on the tune's Voices tab."
            in flat_readme)
    assert "Stems.logicx" not in about and "\r\nSampler Instruments/\r\n" not in about
    assert (f"{base} - Notes.logicx A Logic Pro project (Logic Pro 12 or later). 4 audio tracks, one "
            "per channel: every note is a region with an audio file of its own, cut from the "
            "channel's own render. 16 MIDI tracks, one per channel and instrument, with the notes. "
            f"They are silent here: “{base} - Instruments.logicx” has them with their instruments "
            "loaded.") in flat
    assert (f"{base} - Instruments.logicx/Media/Sampler Instruments/ 16 Logic Sampler instruments, one "
            "per MIDI track: each note plays its own recording from the channel's render (their audio "
            "is beside them).") in flat
    # … and a third with the MIDI tracks alone, their instruments loaded
    assert (f"“{base} - Instruments.logicx” has the MIDI tracks alone, each with its own instrument "
            "loaded in a Sampler") in flat_readme
    assert "Show Package Contents, Media › Sampler Instruments" in flat_readme
    mi = _project(zf, folder, base, "Instruments")
    assert not mi["audio_regions"]
    assert (sorted(sorted(r["notes"]) for r in mi["midi_regions"] if r["notes"])
            == sorted(sorted(r["notes"]) for r in _project(zf, folder, base)["midi_regions"] if r["notes"]))
    assert f"{base} - Instruments.logicx The MIDI tracks alone, each with a Sampler and its own instrument loaded" in flat
    assert len(readme.split("\r\n")) < 32

    # per channel and instrument: the same regions on 16 tracks
    zf2, st2, _f = _logic_zip(app, "trkMOD00001", tracks="instrument")
    m2 = _project(zf2, folder, base)
    assert st2["audio_tracks"] == 16 and len({r["track"] for r in m2["audio_regions"]}) == 16
    key = lambda r: (r["file"][:4], r["position_tick"], r["length_samples"])  # noqa: E731
    assert sorted(map(key, m2["audio_regions"])) == sorted(map(key, m["audio_regions"]))
    _rebuilds(zf2, folder, base, m2)
    assert "one per channel and instrument" in " ".join(
        _text(zf2, f"{folder}/About these files.txt").split())


@needs_openmpt
def test_a_modules_midi_file_alone_and_who_gets_one(app):
    c = app.as_("ro1")
    r = c.post("/api/tracks/trkSID00001/export", params={"kind": "midi"})
    assert r.status_code == 422 and r.json()["detail"] == "A MIDI file is made for tracker modules and game MIDI songs (XMIDI, HMI, HMP, GMF, DMX MUS) only."
    # (not played: the job renders the module and reads its channels — the same file)
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "midi"})
    assert r.status_code == 202 and r.json()["filename"] == "Test - Action Platform.mid", r.text
    st0 = app.wait(r.json()["id"], limit=300)
    assert st0["state"] == "done" and st0["midi_tracks"] == 16, st0
    unplayed = c.get(f"/api/exports/{st0['id']}/file").content
    _play(app, "trkMOD00001")
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "midi"})
    assert r.status_code == 202 and r.json()["filename"] == "Test - Action Platform.mid", r.text
    st = app.wait(r.json()["id"], limit=300)
    assert st["state"] == "done" and st["midi_tracks"] == 16 and st["notes"] > 2000, st
    assert st0["notes"] == st["notes"]
    assert c.get(f"/api/exports/{st['id']}/file").content == unplayed
    r = c.get(f"/api/exports/{st['id']}/file")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/midi"
    assert int(r.headers["content-length"]) == len(r.content) == st["size"]
    mf = midi.read(r.content)
    assert sum(len(n) for _nm, n in mf["parts"]) == st["notes"]
    assert [nm for nm, _n in mf["parts"]][:2] == ["Ch01 - 03 Sample 03", "Ch01 - 04 Sample 04"]
    # every note of a part ends by the next one's start (a channel plays one note at a time)
    for _nm, notes in mf["parts"]:
        assert all(t + ln <= notes[i + 1][0] or notes[i + 1][0] == t
                   for i, (t, _k, _v, ln) in enumerate(notes[:-1]))


@needs_openmpt
def test_the_server_switch_turns_both_exports_off(app):
    from soniqboom.api import admin
    c = app.as_("ro1")
    assert c.get("/api/exports/options").json()["logic"] is True
    app.c.portal.call(admin.update_settings, {"daw_exports": False}, "x")
    assert app.c.portal.call(admin.get_settings, "x")["daw_exports"] is False
    assert c.get("/api/exports/options").json()["logic"] is False
    for kind in ("logic", "midi"):
        r = c.post("/api/tracks/trkMOD00001/export", params={"kind": kind})
        assert r.status_code == 403 and "turned off" in r.json()["detail"], r.text
    assert c.post("/api/tracks/trkMOD00001/export").status_code == 202      # (Save audio: as ever)
    app.c.portal.call(admin.update_settings, {"daw_exports": "true"}, "x")
    assert c.get("/api/exports/options").json()["logic"] is True
    assert c.post("/api/tracks/trkMOD00001/export?kind=logic&tracks=rows").status_code == 422


def _sid_trace(lines, rate=44100, clock="pal", frames=441000):
    return "\n".join([f"notes {rate} 1 {clock}"] + [" ".join(map(str, x)) for x in lines]
                     + [f"end {frames}", ""])


def test_a_sids_notes_are_its_gates_and_the_pitches_it_stays_at():
    A4 = round(440 * 16777216 / sidnotes.CLOCK["pal"])            # (the frequency register of A4)
    up = lambda n: round(A4 * 2 ** (n / 12))                      # noqa: E731
    text = _sid_trace([
        (0, 0, 0, 65280),                    # (the player's first writes: no gate)
        (1000, 0, 0x41, A4),                 # voice 1: gate on, pulse, A4
        (9000, 0, 0x41, up(0.3)),            # (vibrato: the same note)
        (20000, 0, 0x41, up(2)),             # … moves to B4 and stays: a note, the gate still open
        (30000, 0, 0x41, up(5)),             # an arpeggio: three pitches 20 ms each — no notes
        (30882, 0, 0x41, up(9)),
        (31764, 0, 0x41, up(2)),
        (50000, 0, 0x40, up(2)),             # gate off
        (60000, 0, 0x81, 0),                 # gate on with noise, the pitch written 2 ms later
        (60088, 0, 0x81, up(-12)),
        (70000, 0, 0x80, up(-12)),
        (1000, 1, 0x21, up(12)),             # voice 2: a sawtooth note that never ends
        (500000, 1, 0x20, up(12)),           # (past the tune's end: not read)
    ])
    rate, chips, clock, events, frames = sidnotes.parse(text)
    assert (rate, chips, clock, frames, len(events)) == (44100, 1, "pal", 441000, 13)
    n = sidnotes.notes(events, rate=rate, clock=clock, voices=3, frames=frames)
    P, N, S = sidnotes.WAVES.index("Pulse"), sidnotes.WAVES.index("Noise"), sidnotes.WAVES.index("Sawtooth")
    assert [(x.frame, x.note - 1, x.inst) for x in n.ons[0]] == [
        (1000, 69, P), (20000, 71, P), (60000, 57, N)]
    assert n.offs[0] == [50000, 70000]
    assert [(x.frame, x.note - 1, x.inst) for x in n.ons[1]] == [(1000, 81, S)] and not n.offs[1]
    assert n.ons[2] == [] and all(x.vol == -1 for x in n.ons[0])
    # an NTSC tune's pitches are its clock's; a render resampled for the project: its frames
    assert round(sidnotes.pitch(A4, "ntsc") - sidnotes.pitch(A4, "pal"), 2) == 0.65
    n48 = sidnotes.notes(events, rate=rate, clock=clock, voices=3, frames=frames,
                         scale=Fraction(48000, 44100))
    assert [x.frame for x in n48.ons[0]] == [1088, 21768, 65306]
    for bad in ("", "notes 44100 1 pal\n1 0 65 100\n", "notes 44100 1 pal\n1 0 65\nend 5\n"):
        with pytest.raises(ValueError):
            sidnotes.parse(bad)
    # a wide vibrato (a semitone each way, 6 a second, a value every 20 ms) and a slide
    # of an octave are ONE note each: the pitch gets there in small steps
    import math
    vib = [(1000, 0, 0x41, A4)] + [(1000 + 882 * i, 0, 0x41, up(math.sin(2 * math.pi * 6 * i / 50)))
                                   for i in range(1, 150)]
    slide = [(200000, 1, 0x21, A4)] + [(200000 + 882 * i, 1, 0x21, up(12 * i / 100)) for i in range(1, 101)]
    n = sidnotes.notes(vib + slide, rate=44100, clock="pal", voices=3, frames=441000)
    assert [len(x) for x in n.ons] == [1, 1, 0]
    # a long, busy tune's notes are read in a moment (each look ahead is a few events)
    busy = [(100 + 220 * i, i % 3, 0x41 if i % 7 else 0x40, up(i % 24)) for i in range(300_000)]
    t0 = time.monotonic()
    n = sidnotes.notes(busy, rate=44100, clock="pal", voices=3, frames=10 ** 9)
    assert time.monotonic() - t0 < 5.0 and sum(map(len, n.ons)) > 10_000


def test_a_sids_grid_has_whole_samples_a_tick_and_cuts_a_note_just_before_it():
    for rate, bpm, spt in ((44100, 110.25, 25), (48000, 120.0, 25)):
        g = sidnotes.grid(rate, rate * 60)
        (seg,) = g.segments
        assert (g.bpm(seg), seg.spt) == (bpm, spt)
        for frame in (0, 1, 24, 25, 26, 66210, 82385, 2645999):
            tick, at = g.tick_at(frame)
            assert at == tick * spt and 0 <= frame - at < spt


@needs_sidplayfp
@needs_sid_notes
def test_a_sids_logic_zip_has_a_project_of_its_notes_too(app, monkeypatch):
    from soniqboom.api import voices
    monkeypatch.setattr(voices, "_sidmix_binary", lambda: SIDMIX)
    app.as_("ro1")
    _play(app, "trkSID00001")
    zf, st, folder = _logic_zip(app, "trkSID00001")
    base = folder[:-len(" - LogicPro")]
    assert (st["family"], st["layout"], st["projects"], st["audio_tracks"]) == ("sid", "notes", 2, 3)
    assert st["notes_project"] is True
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n]
    # the notes: every voice's render rebuilt by its regions, at the project's 110.25 BPM —
    # the voices whole are the Sampler instruments' files, in the Instruments project
    m = _project(zf, folder, base)
    assert m["initial_bpm"] == 110.25 and len(m["tempo_map"]) <= 1
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert sorted(regions) == ["01 Voice 1.wav", "02 Voice 2.wav", "03 Voice 3.wav"]
    assert _idir(zf, folder) == f"{folder}/{base} - Instruments.logicx/Media/Sampler Instruments/"
    mix, _r, mbits, mch = _mix_audio(zf, folder)
    for v in sorted(regions):                   # (each the whole tune long: the full mix's length)
        pcm, _r2, bits, ch = _wav_audio(zf.read(_smp(zf, folder, v)))
        assert len(pcm) // (ch * bits // 8) == len(mix) // (mch * mbits // 8)
    assert all(n > 20 for n in regions.values()), regions
    assert all(r["position_tick"] * 25 <= 60 * 44100 for r in m["audio_regions"])
    # MIDI tracks per voice and waveform, an instrument and a MIDI file with their notes
    midi_regions = [r for r in m["midi_regions"] if r["notes"]]
    insts = sorted(n for n in names if n.endswith(".exs"))
    assert len(midi_regions) == len(insts) == st["midi_tracks"] >= 3
    assert insts[0].startswith(_idir(zf, folder) + "Voice 1 - ")
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert mf["tempos"] == [(0, round(60_000_000 / 110.25))] and not mf["markers"]
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] >= sum(regions.values()) - 3
    # (what a voice sounds before its first note is a region, not a note: the
    # project's MIDI tracks hold the MIDI file's notes, none at the tune's start)
    assert sum(len(r["notes"]) for r in midi_regions) == st["notes"]
    assert min(r["position_tick"] + t for r in midi_regions for t, *_ in r["notes"]) > 0
    keys = {k for _p, n in mf["parts"] for _t, k, _v, _l in n}
    assert len(keys) > 5 and all(24 <= k <= 108 for k in keys)       # (real pitches)
    about = _text(zf, f"{folder}/About these files.txt")
    flat = " ".join(about.split())
    assert "Stems.logicx" not in about and f"{base} - Notes.logicx" in about
    assert "the voice's own render as one region" not in flat
    assert "3 audio tracks, one per voice: every note is a region with an audio file of its own" in flat
    assert re.search(r"Tempo: +110\.25 BPM — the projects' own grid", about)
    assert "don't add up to it exactly" in flat and len(about.split("\r\n")) < 60
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert f"Open “{base} - Notes.logicx” in Logic Pro" in readme and "as one region" not in readme
    assert "Instruments.logicx” has the MIDI tracks alone, each with its own instrument loaded" in readme
    # (a SID has a voice mixer: its voices whole are the Voices tab's stems download)
    assert "For every voice as one whole file, use “Download all stems (ZIP)” on the tune's Voices tab." in readme
    # per voice and waveform: as many audio tracks as MIDI tracks
    zf2, st2, _f = _logic_zip(app, "trkSID00001", tracks="instrument")
    assert st2["audio_tracks"] == st2["midi_tracks"] == st["midi_tracks"]
    _rebuilds(zf2, folder, base, _project(zf2, folder, base), rate=44100)


@needs_sidplayfp
def test_a_sid_without_a_sidmix_that_writes_notes_has_its_notes_read_from_the_sound(app, monkeypatch):
    # (no sidmix that writes a tune's notes: they are read from each voice's render, as a
    # console chiptune's — the Notes and the Instruments project all the same)
    monkeypatch.setattr(export_daw, "_sidmix_notes", lambda binary: False)
    app.as_("ro1")
    _play(app, "trkSID00001")
    zf, st, folder = _logic_zip(app, "trkSID00001")
    base = folder[:-len(" - LogicPro")]
    assert (st["family"], st["layout"], st["projects"], st["notes_project"]) == ("sid", "notes", 2, True)
    assert st["midi_tracks"] >= 1 and st["instruments_loaded"] >= 1
    names = zf.namelist()
    assert f"{folder}/00 Full mix.flac" in names and names[-1].startswith(f"{folder}/Source/")
    assert not [n for n in names if " - Stems.logicx" in n]
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)
    assert len(regions) == st["audio_tracks"] == 3 - st["skipped"] >= 1
    mix, rate, bits, ch = _mix_audio(zf, folder)
    assert (rate, bits) == (44100, 16) and ch in (1, 2)      # (the mix as Save audio: a mono render stays mono)
    for v in regions:                                         # (each voice the whole tune long, in stereo:
        pcm, r2, b2, c2 = _wav_audio(zf.read(_smp(zf, folder, v)))   # a mono render, two equal channels)
        assert (r2, b2, c2) == (44100, 16, 2) and len(pcm) // 4 == len(mix) // (2 * ch)
        assert pcm[0:2] == pcm[2:4] and pcm[4000:4002] == pcm[4002:4004]
    _each_project_has_its_instruments(zf, folder, base)
    about = _text(zf, f"{folder}/About these files.txt")
    flat = " ".join(about.split())
    assert "one per voice" in flat and "a mono render, written as two equal channels" in flat
    assert "don't add up to it exactly" in flat
    assert "The notes are read from the sound: each voice's starts, pitches and levels are measured" in flat
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert f"Open “{base} - Notes.logicx” in Logic Pro" in readme


def test_a_tune_without_voices_is_a_project_of_its_full_mix(app, monkeypatch):
    if not AHX.is_file() or not shutil.which("ffmpeg"):
        pytest.skip("the test tune / ffmpeg is not available")
    # (a tune no family reads — ``export_deep``: here, by none being asked)
    from soniqboom.api import export_deep
    monkeypatch.setattr(export_deep, "_FAMILIES", ())
    tid = app.add(id="trkAHX000001", path=str(AHX), format="AHX", title="Agony End", artist="Test")
    c = app.as_("ro1")
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "logic"})     # (no play needed)
    if r.status_code == 202 and app.wait(r.json()["id"], limit=300)["state"] == "error":
        pytest.skip("the AHX renderer is not available here")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Agony End"
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == (None, "mix", 1, 0)
    names = zf.namelist()
    assert f"{folder}/{MIX}" not in names and not any(n.endswith(".flac") for n in names)   # (the project's one file is the mix)
    assert names[-1] == f"{folder}/Source/{AHX.name}" and zf.read(names[-1]) == AHX.read_bytes()
    m = _project(zf, folder, base)
    (reg,) = m["audio_regions"]
    assert reg["file"] == "Full mix.wav" and reg["position_tick"] == 0 and reg["trim_in_samples"] == 0
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "one audio track" in about and "no separate voices" in about


@needs_openmpt
def test_a_cancel_mid_export_stops_it_and_removes_its_files(app):
    c = app.as_("ro1")
    _play(app, "trkMOD00001")
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "logic"})
    eid = r.json()["id"]
    work = ex._EXPORTS[eid].work
    end = time.monotonic() + 60
    while c.get(f"/api/exports/{eid}").json()["phase"] != "files":      # (the stems are being made)
        assert time.monotonic() < end
        time.sleep(0.02)
    assert c.delete(f"/api/exports/{eid}").json() == {"ok": True}
    assert not work.exists() and eid not in ex._EXPORTS
    assert c.get(f"/api/exports/{eid}").status_code == 404
    # … and the next one is whole
    zf, st, _folder = _logic_zip(app, "trkMOD00001")
    assert st["audio_tracks"] == 4


@needs_openmpt
def test_more_tracks_than_a_project_holds_keeps_the_audio_and_drops_the_midi_tracks(app, monkeypatch):
    c = app.as_("ro1")
    _play(app, "trkMOD00001")
    monkeypatch.setattr(logic, "MAX_TRACKS", 10)        # (16 per channel and instrument; 4 + 16)
    zf, st, folder = _logic_zip(app, "trkMOD00001", tracks="instrument")
    base = "Test - Action Platform"
    # the Notes project: its 4 channels (16 per channel and instrument don't fit), no MIDI
    # track; the MIDI tracks in Instruments projects of 9 (10 tracks, the base's own audio one)
    assert (st["audio_tracks"], st["layout"], st["notes_project"]) == (4, "notes", True)
    assert (st["midi_tracks"], st["instruments_loaded"], st["projects"]) == (16, 16, 3)
    assert st["project_midi_tracks"] == 0              # (the Notes project's own: none)
    names = zf.namelist()
    assert sum(n.endswith(".exs") for n in names) == 16          # (the instruments and the
    assert f"{folder}/{base}.mid" in names                       # MIDI file are still made)
    assert not [n for n in names if " - Stems.logicx" in n or n.startswith(f"{folder}/Sampler Instruments/")]
    about = " ".join(_text(zf, f"{folder}/About these files.txt", width=False).split())
    assert "one per channel:" in about and ("No MIDI tracks here — with them it would have more "
                                            "tracks than a project holds: they are in the Instruments "
                                            "projects.") in about
    # (9 to a project: MAX_TRACKS 10 less the base's own audio track)
    assert re.search(rf"{re.escape(base)} - Instruments\.logicx … {re.escape(base)} - Instruments 2\.logicx "
                     r"The MIDI tracks alone, 9 to a project, each with a Sampler and its own instrument "
                     r"loaded: they play the tune from its notes\.", about)
    m = _project(zf, folder, base)
    assert not [r for r in m["midi_regions"] if r["notes"]] and len({r["track"] for r in m["audio_regions"]}) == 4
    per = _each_project_has_its_instruments(zf, folder, base)
    assert [len(n) for _p, n in per] == [9, 7] and sum(len(n) for _p, n in per) == st["instruments_loaded"]
    regs = [[r for r in session_model(ProjectData.parse(zf.read(f"{p}/Alternatives/000/ProjectData")))[
        "midi_regions"] if r["notes"]] for p, _n in per]
    assert [len(r) for r in regs] == [9, 7]
    assert sum(len(r["notes"]) for x in regs for r in x) == st["notes"]
    readme = _text(zf, f"{folder}/README.txt")
    flat = " ".join(readme.split())
    assert "the notes as MIDI tracks" not in flat and "There are no MIDI tracks" not in flat
    assert (f"“{base} - Instruments.logicx” to “{base} - Instruments 2.logicx” have the MIDI tracks "
            "alone, each with its own instrument loaded in a Sampler: open them to play and change the "
            "notes.") in flat
    assert len(readme.split("\r\n")) < 32
    # (every line within 76 columns but a file name's: the projects named on two lines)
    _text(zf, f"{folder}/About these files.txt")


@needs_openmpt
def test_a_tune_of_more_regions_than_a_project_is_given_has_its_regions_joined(app, monkeypatch):
    """More regions at its notes than a project is given: still "… -
    Notes.logicx", neighbouring regions of a channel joined until it is
    within the limit — the same audio, every joined region from its first
    note's region start to its last one's end — and the MIDI tracks and the
    Instruments project as ever."""
    app.as_("ro1")
    _play(app, "trkMOD00001")
    base = "Test - Action Platform"
    zf0, st0, folder = _logic_zip(app, "trkMOD00001")            # (as it is: 2766 regions)
    m0 = _project(zf0, folder, base)
    full = _rebuilds(zf0, folder, base, m0)
    assert sum(full.values()) == 2766
    monkeypatch.setattr(logic, "MAX_REGIONS", 500)
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    assert (st["layout"], st["projects"], st["audio_tracks"], st["midi_tracks"]) == ("notes", 2, 4, 16)
    assert st["notes_project"] is True and st["instruments_loaded"] == 16
    names = zf.namelist()
    assert not any(f"/{base}.logicx/" in n or " - Stems.logicx/" in n for n in names)
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m)                   # (every channel's render, still)
    assert 250 < sum(regions.values()) <= 500 and len(m["audio_regions"]) == sum(regions.values())
    # each joined region starts where one of the unjoined does
    sample_of0, sample_of = _sample_of(zf0, folder, base, m0), _sample_of(zf, folder, base, m)
    start = lambda mm, so: {(re.sub(r" \d{4}\.wav$", "", r["file"]), so(r["position_tick"]))  # noqa: E731
                            for r in mm["audio_regions"]}
    assert start(m, sample_of) <= start(m0, sample_of0)
    # the MIDI tracks and the Instruments project: the same notes as unjoined
    def notes_of(z, kind):
        return sorted(sorted((r["position_tick"] + t, k, v) for t, k, v, _l in r["notes"])
                      for r in _project(z, folder, base, kind)["midi_regions"] if r["notes"])
    assert notes_of(zf, "Notes") == notes_of(zf0, "Notes") == notes_of(zf, "Instruments")
    assert len(notes_of(zf, "Notes")) == 16
    assert sum(n.endswith(".exs") for n in names) == 16 and f"{folder}/{base}.mid" in names
    _each_project_has_its_instruments(zf, folder, base)
    flat = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert ("4 audio tracks, one per channel: the audio cut at the notes, each region an audio file of "
            "its own, cut from the channel's own render. (Cut at every note the tune would be 2,766 "
            "regions, more than a project is given: a region here runs over several notes.)") in flat
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert f"Open “{base} - Notes.logicx” in Logic Pro (12 or later): the audio is cut at the notes" in readme
    assert "either project" not in readme


@needs_sidplayfp
@needs_sid_notes
def test_a_sid_whose_stems_start_at_another_moment_than_the_notes_is_its_voices_alone(app, monkeypatch):
    # a sidplayfp without ``--delay`` renders each stem after a random power-on delay:
    # the notes sidmix reads (always from delay 0) would not be where the stems' are
    from soniqboom.api import voices
    monkeypatch.setattr(voices, "_sidmix_binary", lambda: SIDMIX)
    monkeypatch.setattr(stream, "sid_delay_ok", lambda binary: False)
    app.as_("ro1")
    _play(app, "trkSID00001")
    zf, st, folder = _logic_zip(app, "trkSID00001")
    # (… so its notes are read from the voices' own sound: where the stems are)
    assert (st["layout"], st["projects"], st["notes_project"]) == ("notes", 2, True)
    assert st["midi_tracks"] >= 1
    assert "The notes are read from the sound" in " ".join(_text(zf, f"{folder}/About these files.txt").split())


# ── an AdLib tune: its notes and instruments from the chip's registers ───────

def _opl_voice(writes, frame, ch, *, tl=0x10, fnum=0x244, block=4, mod=(0x01, 0x12, 0xF0, 0x77, 0x00),
               car=(0x01, 0x00, 0xF4, 0x77, 0x00), fb=0x0E):
    """Register writes that set channel ``ch``'s two operators and start a note."""
    op = (0x00, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x10, 0x11, 0x12)[ch]
    for r, m, c in zip((0x20, 0x40, 0x60, 0x80, 0xE0), mod, car):
        writes += [(frame, r + op, m), (frame, r + op + 3, (c | tl) if r == 0x40 else c)]
    writes += [(frame, 0xC0 + ch, fb), (frame, 0xA0 + ch, fnum & 0xFF),
               (frame, 0xB0 + ch, 0x20 | (block << 2) | (fnum >> 8))]


def test_an_adlib_tunes_notes_and_instruments_are_read_from_its_registers():
    from soniqboom.core.daw import oplnotes
    w: list = [(0, 0x01, 0x20)]
    _opl_voice(w, 1000, 0)                               # channel 1: a note at full level …
    w.append((30000, 0xB0, (4 << 2) | 2))                # … ended
    _opl_voice(w, 40000, 1, tl=0x20, fnum=0x2AE)         # channel 2: the same instrument, softer, higher
    _opl_voice(w, 50000, 0, mod=(0x21, 0x1A, 0xF0, 0x77, 0x01))    # channel 1: another instrument
    w += [(60000, 0xBD, 0x20), (60000, 0x51, 0x08), (60000, 0xBD, 0x21),   # rhythm mode: a hi-hat
          (70000, 0xB6, 0x20 | (4 << 2) | 2)]            # (channel 7's own key-on: not a note there)
    text = "opl 49716\n" + "".join(f"{f} {r:x} {v:x}\n" for f, r, v in w) + "end 99432\n"
    rate, writes, frames = oplnotes.parse(text)
    assert (rate, frames, len(writes)) == (49716, 99432, len(w))
    song = oplnotes.read(writes, rate=rate, frames=frames)
    assert [p.kind for p in song.patches] == ["", "", "Hi-hat"]
    assert oplnotes.labels(song) == ["Patch 01", "Patch 02", "Hi-hat"]
    ons = song.notes.ons
    # (register 0x244 in block 4: 440 Hz — A4; a note's level is its carrier's: velocity)
    assert [(n.frame, n.note - 1, n.inst, n.vol) for n in ons[0]] == [(1000, 69, 0, 95), (50000, 69, 1, 95)]
    assert [(n.frame, n.note - 1, n.inst, n.vol) for n in ons[1]] == [(40000, 72, 0, 62)]
    assert [(n.frame, n.note - 1, n.inst) for n in ons[7]] == [(60000, 42, 2)] and not ons[6]
    assert song.notes.offs[0] == [30000]
    assert abs(song.held[(0, 69, 95)] - 29000 / 49716) < 1e-9
    # a render resampled to 44.1 kHz: the notes at its frames, put a little ahead
    s44 = oplnotes.read(writes, rate=rate, frames=frames, scale=Fraction(44100, 49716), early=48)
    assert s44.notes.ons[1][0].frame == 40000 * 44100 // 49716 - 48
    # the instrument alone, as a register file the player renders: each key at each level
    part = oplnotes.part(song, 0, "Patch 01")
    assert part.layers == {69: [95], 72: [62]} and not part.drums
    assert [(k, v, t) for k, v, t, _h in part.takes] == [(69, 95, 0.25), (72, 62, round(0.25 + 0.583 + 0.8, 3))]
    dro = oplnotes.sampling(song, 0, part)
    assert dro[:8] == b"DBRAWOPL" and struct.unpack_from("<HH", dro, 8) == (2, 0)
    pairs, ms, _hw, _fmt, _comp, short, _long, nmap = struct.unpack_from("<IIBBBBBB", dro, 12)
    cmap, data = dro[26:26 + nmap], dro[26 + nmap:]
    assert len(data) == pairs * 2 and short == nmap
    # (every delay is one millisecond: the player keeps time only with delays of one length)
    delays = [i for i in range(0, len(data), 2) if data[i] == short]
    assert all(data[i + 1] == 0 for i in delays) and len(delays) == ms
    regs = [(cmap[data[i]], data[i + 1]) for i in range(0, len(data), 2) if data[i] < nmap]
    assert (0x43, 0x10) in regs and (0x43, 0x20) in regs        # (the two levels)
    assert (0xB0, 0x20 | (4 << 2) | 2) in regs and (0xA0, 0xAE) in regs
    hh = oplnotes.part(song, 2, "Hi-hat")
    assert hh.drums and (0xBD, 0x21) in [
        (cmap2[d[i]], d[i + 1]) for cmap2, d in [(lambda x: (x[26:26 + x[25]], x[26 + x[25]:]))(
            oplnotes.sampling(song, 2, hh))] for i in range(0, len(d), 2) if d[i] < len(cmap2)]
    for bad in ("", "opl 49716\n1 b0 20\n", "opl 49716\n1 b0\nend 2\n"):
        with pytest.raises(ValueError):
            oplnotes.parse(bad)


def test_an_adlib_tunes_drums_together_additive_voices_and_notes_without_a_new_key():
    from soniqboom.core.daw import oplnotes
    # a snare and a hi-hat share channel 8 and are struck together: both are notes
    w: list = [(0, 0xBD, 0xE0)]                          # (rhythm mode, deep tremolo and vibrato)
    for beat in range(4):
        f = 1000 + beat * 20000
        w += [(f, 0xBD, 0xE0), (f, 0xBD, 0xE0 | 0x08 | 0x01), (f + 3000, 0xBD, 0xE0)]
    song = oplnotes.read(w, rate=49716, frames=100000)
    kinds = [song.patches[n.inst].kind for n in song.notes.ons[7]]
    assert kinds.count("Snare drum") == 4 and kinds.count("Hi-hat") == 4
    grid = sidnotes.grid(49716, 100000)
    k = kitmod.build(grid=grid, notes=timeline.Notes(1, [song.notes.ons[7]], [[]]), stems={},
                     channel_names=[""], inst_labels=oplnotes.labels(song), frames=100000,
                     labels=["OPL 8"], vol_max=127)
    assert sorted((n, len(notes)) for n, notes in k.midi_parts) == [("OPL 8 - Hi-hat", 4),
                                                                   ("OPL 8 - Snare drum", 4)]
    # … and their instrument keeps the chip's depth bits whatever the toms are tuned to
    (snare,) = [i for i, p in enumerate(song.patches) if p.kind == "Snare drum"]
    assert (0xBD, 0xC0) in song.patches[snare].regs
    dro = oplnotes.sampling(song, snare, oplnotes.part(song, snare, "Snare drum"))
    cmap, data = dro[26:26 + dro[25]], dro[26 + dro[25]:]
    bd = [data[i + 1] for i in range(0, len(data), 2) if data[i] < len(cmap) and cmap[data[i]] == 0xBD]
    assert bd[0] == 0xE0 and 0xE8 in bd                  # (depth and rhythm mode kept, the snare struck)
    w2 = list(w) + [(90000, 0xA7, 0x55), (90000, 0xBD, 0xE0 | 0x08)]
    song2 = oplnotes.read(w2, rate=49716, frames=100000)
    assert [p.kind for p in song2.patches].count("Snare drum") == 1    # (retuned: the same drum)

    # an additive voice (both operators heard) at three volumes: ONE instrument, three velocities
    w = []
    for i, tl in enumerate((0x00, 0x10, 0x20)):
        _opl_voice(w, 1000 + i * 20000, 0, tl=tl, mod=(0x01, tl, 0xF0, 0x77, 0x00), fb=0x01)
        w.append((15000 + i * 20000, 0xB0, (4 << 2) | 2))
    song = oplnotes.read(w, rate=49716, frames=80000)
    assert len(song.patches) == 1 and [n.vol for n in song.notes.ons[0]] == [127, 95, 62]
    assert song.level[(0, 69, 62)] == (0x20, 0x20)       # (both levels, to record it with)

    # a melody played without lifting the key: a pitch it moves to and stays at is a note
    w = []
    _opl_voice(w, 1000, 0)                                # A4
    w += [(20000, 0xA0, 0x8A), (20000, 0xB0, 0x20 | (4 << 2) | 2),     # → B4, held
          (60000, 0xA0, 0x8E),                            # (a vibrato's worth: the same key)
          (70000, 0xA0, 0xAE), (70500, 0xA0, 0x8A),       # (a pitch passed in 10 ms: no note)
          (90000, 0xB0, (4 << 2) | 2)]
    song = oplnotes.read(w, rate=49716, frames=99000)
    assert [(n.frame, n.note - 1) for n in song.notes.ons[0]] == [(1000, 69), (20000, 71)]
    assert abs(song.held[(0, 69, 95)] - 19000 / 49716) < 1e-9 and song.notes.offs[0] == [90000]

    # a tune that switches OPL3 mode on: its instruments are recorded in it (waveforms 4-7)
    w = [(0, 0x105, 0x01)]
    _opl_voice(w, 1000, 0, car=(0x01, 0x00, 0xF4, 0x77, 0x05))
    song = oplnotes.read(w, rate=49716, frames=30000)
    dro = oplnotes.sampling(song, 0, oplnotes.part(song, 0, "Patch 01"))
    cmap, data = dro[26:26 + dro[25]], dro[26 + dro[25]:]
    assert song.opl3 and dro[20] == 2                    # (the capture's hardware: an OPL3)
    assert (cmap.index(0x05) | 0x80, 0x01) in [(data[i], data[i + 1]) for i in range(0, 20, 2)]
    assert (cmap.index(0xC0), 0x01 | 0x0E | 0x30) not in [] and any(
        cmap[data[i]] == 0xC0 and data[i + 1] & 0x30 == 0x30 for i in range(0, len(data), 2)
        if data[i] < len(cmap))


A2M = ROOT / "internal" / "testdata" / "adlib" / "ALLOYRUN.A2M"
needs_opl_notes = pytest.mark.skipif(
    not A2M.is_file() or not shutil.which("oplvoices") or not shutil.which("adplay")
    or not export_daw._oplvoices_notes(shutil.which("oplvoices")) or not shutil.which("ffmpeg"),
    reason="no oplvoices that writes a tune's registers (oplvoices 1.2) / adplay")


@needs_opl_notes
def test_an_adlib_tunes_logic_zip_has_its_notes_and_playable_instruments(app, monkeypatch, tmp_path):
    tid = app.add(id="trkA2M00001", path=str(A2M), format="AdLib Tracker 2", title="Alloy Run",
                  artist="Test")
    app.as_("ro1")
    _play(app, tid)
    kept = _kept_renders(monkeypatch, tmp_path)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Alloy Run"
    assert (st["family"], st["layout"], st["projects"], st["audio_tracks"]) == ("adlib", "notes", 2, 9)
    assert st["notes_project"] is True and 1 <= st["instruments_loaded"] <= st["midi_tracks"]
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n or n.startswith(f"{folder}/Sampler Instruments/")]
    # every channel's render is rebuilt by its note regions, on the projects' own grid (the
    # channels whole are not in the ZIP: the instruments are recordings key by key — the
    # renders the export made, kept here)
    m = _project(zf, folder, base)
    assert m["initial_bpm"] == 110.25
    regions = _rebuilds(zf, folder, base, m, rate=44100, whole=kept)
    _each_project_has_its_instruments(zf, folder, base)
    assert len(regions) == 9 and sum(regions.values()) > 2500
    # MIDI tracks per channel and instrument, with the notes' own levels as velocities
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert len(regs) == st["midi_tracks"] > 9
    vels = {v for r in regs for _t, _k, v, _l in r["notes"]}
    assert len(vels) > 3 and sum(len(r["notes"]) for r in regs) == st["notes"]
    # … each one a velocity an instrument has a recording for: the notes' own levels
    layer_vels: set = set()
    for n in (x for x in names if x.endswith(".exs")):
        zs = exs.read(zf.read(n))["zones"]
        layer_vels |= {v for z in zs for v in range(z.vel_lo, z.vel_hi + 1)}
    assert vels <= layer_vels
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"]
    # the tune's instruments, each recorded alone: a note starts where its zone does
    insts = sorted(n for n in names if n.endswith(".exs"))
    assert len(insts) > 5 and insts[0].endswith("/Sampler Instruments/Patch 01.exs")
    for n in insts[:4]:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        wav = zf.read(_smp(zf, folder, smp.name))
        pcm, rate, bits, ch = _wav_audio(wav)
        assert (rate, bits, ch) == (49716, 16, 2) and smp.rate == 49716      # (the chip's own rate)
        z = ins["zones"][0]
        assert not z.one_shot and z.start == round(0.25 * 49716)
        mono = [int.from_bytes(pcm[i:i + 2], "little", signed=True)
                for i in range((z.start - 400) * 4, (z.start + 4000) * 4, 4)]
        assert max(map(abs, mono[:380])) < 8                 # (silence before it …)
        first = next(i for i, x in enumerate(mono) if abs(x) > 8) - 400
        assert 0 <= first < 3000, first                      # (… the note from its start)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "the tune's own instruments (a MIDI track's name ends with its instrument's)" in about
    assert "a note's velocity is its level" in about
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "Instruments.logicx” has the MIDI tracks alone, each with its own instrument loaded" in readme
    assert "leave the velocities" not in readme
    assert f"Open “{base} - Notes.logicx” in Logic Pro" in readme
    # (an AdLib tune has a voice mixer: its channels whole are the Voices tab's stems download)
    assert "For every channel as one whole file, use “Download all stems (ZIP)” on the tune's Voices tab." in readme


# ── a game MIDI song as a General MIDI file (midirender -s midi) ─────────────

def _dmx_mus(path: Path) -> Path:
    """A DMX MUS song: channel 0 plays C4 E4 G4 (program 0 … 2 set before each),
    the percussion channel a bass drum; 70 ticks (half a second) a note."""
    score = bytearray()

    def ev(kind: int, ch: int, *data: int, wait: int = 0) -> None:
        score.append((0x80 if wait else 0) | (kind << 4) | ch)
        score.extend(data)
        if wait:
            out, n = [wait & 0x7F], wait >> 7
            while n:
                out.insert(0, 0x80 | (n & 0x7F))
                n >>= 7
            score.extend(out)
    for i, key in enumerate((60, 64, 67)):
        ev(4, 0, 0, i)                                   # controller 0: the instrument
        if i == 0:
            ev(1, 15, 0x80 | 36, 100)                    # percussion: bass drum
        ev(1, 0, 0x80 | key, 90 + i, wait=70)            # play the note, with its volume
        ev(0, 0, key)                                    # release it
        if i == 0:
            ev(0, 15, 36)
    ev(6, 0)                                             # the score's end
    head = b"MUS\x1a" + struct.pack("<HHHHHH", len(score), 16 + 2 * 4, 1, 0, 4, 0)
    path.write_bytes(head + struct.pack("<HHHH", 0, 1, 2, 135 + 36 - 35) + bytes(score))
    return path


needs_midirender_smf = pytest.mark.skipif(
    not stream.midirender_smf_ok() or not shutil.which("ffmpeg"),
    reason="no midirender that writes MIDI files (midirender 1.1)")


def _smf(blob: bytes):
    """``(format, division, [track events])`` of a Standard MIDI File — an
    event ``(tick, status, data bytes)``, a meta event ``(tick, 0xFF, type, bytes)``."""
    assert blob[:4] == b"MThd" and struct.unpack(">I", blob[4:8])[0] == 6
    fmt, ntrk, div = struct.unpack(">HHH", blob[8:14])
    at, tracks = 14, []
    for _ in range(ntrk):
        assert blob[at:at + 4] == b"MTrk"
        n = struct.unpack(">I", blob[at + 4:at + 8])[0]
        d, i, tick, status, evs = blob[at + 8:at + 8 + n], 0, 0, 0, []
        at += 8 + n

        def var():
            nonlocal i
            v = 0
            while True:
                b = d[i]
                i += 1
                v = (v << 7) | (b & 0x7F)
                if not b & 0x80:
                    return v
        while i < len(d):
            tick += var()
            if d[i] == 0xFF:
                kind = d[i + 1]
                i += 2
                ln = var()
                evs.append((tick, 0xFF, kind, bytes(d[i:i + ln])))
                i += ln
            elif d[i] in (0xF0, 0xF7):
                i += 1
                ln = var()
                evs.append((tick, 0xF0, bytes(d[i:i + ln])))
                i += ln
            else:
                if d[i] & 0x80:
                    status = d[i]
                    i += 1
                k = 1 if status >> 4 in (0xC, 0xD) else 2
                evs.append((tick, status, bytes(d[i:i + k])))
                i += k
        tracks.append(evs)
    assert at == len(blob)
    return fmt, div, tracks


@needs_midirender_smf
def test_a_game_midi_song_is_saved_as_a_general_midi_file(app, tmp_path):
    mus = _dmx_mus(tmp_path / "e1m1.mus")
    tid = app.add(id="trkMUS00001", path=str(mus), format="DMX MUS", title="At Doom's Gate",
                  artist="Test")
    c = app.as_("ro1")
    assert c.get("/api/exports/options").json()["gm"] is True
    assert c.get(f"/api/stream/{tid}").status_code == 200
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "midi"})
    assert r.status_code == 202, r.text
    assert r.json()["filename"] == "Test - At Doom's Gate.mid"
    st = app.wait(r.json()["id"])
    assert st["state"] == "done" and st["midi_tracks"] == 2, st
    r = c.get(f"/api/exports/{st['id']}/file")
    assert r.status_code == 200 and r.headers["content-type"].startswith("audio/midi")
    fmt, div, tracks = _smf(r.content)
    assert (fmt, div, len(tracks)) == (1, 960, 3)
    # the first track: 120 BPM — a tick is 1/1920 s, the file keeps the song's times
    assert (0, 0xFF, 0x51, bytes([0x07, 0xA1, 0x20])) in tracks[0] and tracks[0][-1][2] == 0x2F
    # channel 1: the three notes half a second apart (MUS ticks are 1/140 s), each
    # after its program change; the percussion on channel 10
    ch1 = [e for e in tracks[1] if e[1] != 0xFF]
    ons = [(t, e[0]) for t, s, e in ch1 if s == 0x90 and e[1]]
    assert [k for _t, k in ons] == [60, 64, 67]
    # (… as the sequencer plays a MUS tick: 1/140 s, give or take its own rounding)
    assert all(abs(t / 1920 - want) < 0.02 for (t, _k), want in zip(ons, (0.0, 0.5, 1.0)))
    assert [e[0] for _t, s, e in ch1 if s == 0xC0] == [0, 1, 2]
    offs = [t for t, s, e in ch1 if s == 0x80 or (s == 0x90 and not e[1])]
    assert len(offs) == 3 and all(a < b for a, b in zip([t for t, _k in ons], offs))
    assert tracks[1][0][:3] == (0, 0xFF, 0x03) and tracks[1][0][3] == b"Channel 1"
    drums = [e for e in tracks[2] if e[1] != 0xFF]
    assert tracks[2][0][3] == b"Channel 10 (drums)" and (0, 0x99, bytes([36, 100])) in drums


def test_a_songs_parts_are_its_channels_and_programs_with_a_plan_to_record_them():
    from soniqboom.core.daw import patches, smf
    ch0 = [(0, 0xB0, bytes([7, 90])), (0, 0xC0, bytes([33])),
           (0, 0x90, bytes([40, 100])), (960, 0x80, bytes([40, 0])),        # 0.5 s
           (960, 0x90, bytes([40, 60])), (1440, 0x90, bytes([40, 0])),      # (a note-on of velocity 0 ends it)
           (1920, 0x90, bytes([43, 100])), (1920, 0x90, bytes([47, 100])),  # a chord, held 6 s
           (13440, 0x80, bytes([43, 0])), (13440, 0x80, bytes([47, 0])),
           (13440, 0xC0, bytes([0])), (13440, 0x90, bytes([60, 80])), (13500, 0x80, bytes([60, 0]))]
    drums = [(0, 0x99, bytes([36, 127])), (10, 0x89, bytes([36, 0])), (960, 0x99, bytes([38, 90]))]
    division, tracks = smf.read(smf.write(960, [[(0, 0xFF, 0x51, b"\x07\xa1\x20")], ch0, drums]))
    assert division == 960 and tracks[1] == ch0
    parts = patches.parts(division, tracks, seconds_per_tick=1 / 1920)
    assert [p.name for p in parts] == ["Ch01 - 001 Acoustic Grand Piano",
                                       "Ch01 - 034 Electric Bass (finger)", "Ch10 - Drums"]
    bass = parts[1]
    assert (bass.volume, bass.expression, bass.pan, bass.drums) == (90, 127, 64, False)
    assert bass.notes == [(0, 40, 100, 960), (960, 40, 60, 480), (1920, 43, 100, 11520),
                          (1920, 47, 100, 11520)]
    assert bass.layers == {40: [60, 100], 43: [100], 47: [100]}
    # each key at each velocity, held as long as the song holds it (4 s at most), one after the other
    assert [(k, v, round(h, 2)) for k, v, _t, h in bass.takes] == [
        (40, 60, 0.25), (40, 100, 0.5), (43, 100, 4.0), (47, 100, 4.0)]
    assert [round(t, 2) for _k, _v, t, _h in bass.takes] == [0.25, 1.3, 2.6, 7.4]
    assert parts[2].notes[1] == (960, 38, 90, 12541)      # (a drum the song never ends: to its end)
    # the file that plays them: the part's program, its usual volume, then the notes
    _div, (sampling,) = smf.read(patches.sampling_file(bass, [b"\x7e\x7f\x09\x01\xf7"]))
    assert sampling[1] == (0, 0xF0, b"\x7e\x7f\x09\x01\xf7")
    assert (192, 0xC0, bytes([33])) in sampling and (192, 0xB0, bytes([7, 90])) in sampling
    ons = [(t, e[0], e[1]) for t, st, e in [x for x in sampling if x[1] == 0x90]]
    assert ons == [(480, 40, 60), (2496, 40, 100), (4992, 43, 100), (14208, 47, 100)]
    # the zones: around each key, around each velocity; a silent take has none
    rate, fb = 1000, 4
    pcm = bytearray(12000 * fb)
    for _k, _v, t, h in bass.takes[:3]:
        pcm[int(t * rate) * fb:int((t + h) * rate) * fb] = b"\x01" * (int(h * rate) * fb)
    zs = patches.zones(bass, io.BytesIO(bytes(pcm)), 0, fb, 12000, rate)
    assert [(z.key, z.lo, z.hi, z.vel_lo, z.vel_hi, z.start, z.frames) for z in zs] == [
        (40, 34, 41, 1, 80, 250, 250), (40, 34, 41, 81, 127, 1300, 500), (43, 42, 45, 1, 127, 2600, 4000)]
    kick = patches.zones(parts[2], io.BytesIO(b"\x01" * 40000), 0, fb, 10000, rate)
    assert [(z.key, z.lo, z.hi) for z in kick] == [(36, 36, 36), (38, 38, 38)]
    # a part with more velocities than it is recorded at keeps the loudest among them
    many = [(i * 100, 0x90, bytes([60, 10 + i * 10])) for i in range(10)] + [
        (i * 100 + 50, 0x80, bytes([60, 0])) for i in range(10)]
    (p,) = patches.parts(960, [sorted(many)], seconds_per_tick=1 / 1920)
    assert p.layers == {60: [30, 70, 100]} and len(p.notes) == 10


@needs_midirender_smf
def test_a_game_midi_songs_logic_zip_has_its_notes_and_its_instruments(app, tmp_path, monkeypatch):
    mus = _dmx_mus(tmp_path / "e1m1.mus")
    tid = app.add(id="trkMUS00003", path=str(mus), format="DMX MUS", title="At Doom's Gate",
                  artist="Test")
    app.as_("ro1")
    kept = _kept_renders(monkeypatch, tmp_path)
    kits = _kept_kits(monkeypatch)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - At Doom's Gate"
    # every part alone as an audio track (the song with that part's notes, on the same synth),
    # cut at its notes: "… - Notes.logicx", then the MIDI tracks with their instruments
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == (None, "notes", 4, 4)
    assert st["unit"] == "part" and st["skipped"] == 0 and st["notes_project"] is True
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n or f"/{base}.logicx/" in n]
    m = _project(zf, folder, base)
    assert m["initial_bpm"] == 110.25                          # (the grid a project keeps to the sample)
    part_names = ["Ch01 - 001 Acoustic Grand Piano", "Ch01 - 002 Bright Acoustic Piano",
                  "Ch01 - 003 Electric Grand Piano", "Ch10 - Drums"]
    (kit,) = kits
    whole = {f"{n}.wav": kept[f"{n}.wav"] for n in part_names}
    starts = {f"{n}.wav": [t for t, *_r in notes] for n, notes in kit["tracks"]}
    ticks = _check_cut(zf, folder, base, whole, starts, parts=[n for n, _x in kit["tracks"]])
    # (the parts' first notes start at the song's start: one region each, from tick 0 —
    # the three piano notes half a second (2205 ticks of 25 samples ≈ 0.5 s) apart, no empty region)
    assert [len(ticks[f"{n}.wav"]) for n in part_names] == [1, 2, 2, 1], ticks
    assert ticks[f"{part_names[1]}.wav"][1] == round(0.5 * 44100 / 25) or abs(
        ticks[f"{part_names[1]}.wav"][1] * 25 / 44100 - 0.5) < 0.02
    mix_pcm, rate, bits, ch = _mix_audio(zf, folder)
    first_sound = []
    for n in part_names:
        pcm, r2, b2, c2 = _wav_audio(whole[f"{n}.wav"].read_bytes())
        assert (r2, b2, c2, len(pcm)) == (rate, bits, ch, len(mix_pcm))   # (as long as the mix)
        first = next(i for i in range(0, len(pcm), 4)
                     if abs(int.from_bytes(pcm[i:i + 2], "little", signed=True)) > 200) // 4
        first_sound.append(first / rate)
    # … each sounding where its own note is: the song's four notes are half a second apart
    # (to the instruments' attacks: each crosses the level a little differently)
    starts_s = first_sound
    assert all(abs(b - a - 0.5) < 0.06 for a, b in zip(starts_s, starts_s[1:3])), starts_s
    assert starts_s[3] < 0.06                                    # (the drum is on the first beat)
    regs = sorted((r for r in m["midi_regions"] if r["notes"]), key=lambda r: r["track"])
    notes = [sorted((r["position_tick"] + t, k, v, ln) for t, k, v, ln in r["notes"]) for r in regs]
    # a MIDI track per channel and program — the song sets a program before each note — and the drums
    assert [[(k, v) for _t, k, v, _l in n] for n in notes] == [[(60, 90)], [(64, 91)], [(67, 92)], [(36, 100)]]
    # (on the project's grid: 25 samples a tick at 44.1 kHz — from the kit's 1920 a second)
    assert abs(notes[1][0][0] * 25 / 44100 - 0.5) < 0.02 and abs(notes[0][0][3] * 25 / 44100 - 0.5) < 0.02
    assert [[(round(t * 44100 / (1920 * 25)), k) for t, k, _v, _l in nn] for _n, nn in kit["tracks"]] == [
        [(t, k) for t, k, _v, _l in n] for n in notes]
    insts = sorted(n for n in names if n.endswith(".exs"))
    assert [n.rsplit("/", 1)[1] for n in insts] == [
        "Ch01 - 001 Acoustic Grand Piano.exs", "Ch01 - 002 Bright Acoustic Piano.exs",
        "Ch01 - 003 Electric Grand Piano.exs", "Ch10 - Drums.exs"]
    for n in insts:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        (z,) = ins["zones"]
        wav = zf.read(_smp(zf, folder, smp.name))
        pcm, rate, bits, ch = _wav_audio(wav)
        assert (rate, bits, ch) == (44100, 16, 2) and smp.size == len(wav) and smp.frames * 4 == len(pcm)
        # (an instrument sounds while its key is held; a drum plays to its end)
        assert z.one_shot == ("Drums" in n) and (z.vel_lo, z.vel_hi) == (1, 127)
        # the recording starts a quarter of a second into the file and is the synth's sound
        assert z.start == round(0.25 * 44100) and 4000 < z.frames <= round((0.5 + 0.8) * 44100) + 2
        take = pcm[z.start * 4:(z.start + z.frames) * 4]
        assert max(abs(int.from_bytes(take[i:i + 2], "little", signed=True))
                   for i in range(0, min(len(take), 40000), 2)) > 500
        if "Drums" in n:
            assert (z.key, z.lo, z.hi) == (36, None, None)                # (a drum: its own key)
        else:
            assert (z.lo, z.hi) == (z.key - 6, z.key + 6)                 # (tuned over the keys around it)
    fmt, div, tracks = _smf(zf.read(f"{folder}/{base}.mid"))
    assert (fmt, div, len(tracks)) == (1, 960, 3)
    about = _text(zf, f"{folder}/About these files.txt")
    flat = " ".join(about.split())
    assert (f"{base} - Notes.logicx A Logic Pro project (Logic Pro 12 or later). 4 audio tracks, one per "
            "part: that part alone, cut at its notes — a region runs from one note's start to the next. "
            "4 MIDI tracks, one per MIDI channel and instrument, with the song's notes. They are silent "
            f"here: “{base} - Instruments.logicx” has them with their instruments loaded.") in flat
    assert "Stems.logicx" not in about and "\r\nSampler Instruments/\r\n" not in about
    assert (f"{base} - Instruments.logicx/Media/Sampler Instruments/ 4 Logic Sampler instruments") in flat
    assert "Each part's track is that part played alone by the same synth." in flat
    assert f"{folder}/00 Full mix.flac" in names
    assert "4 Logic Sampler instruments, one per MIDI track: the song's own instruments as the OPL3 FM chip plays them" in flat
    assert "The song as a MIDI file: a track per MIDI channel, 4 notes" in flat
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert (f"Open “{base} - Notes.logicx” in Logic Pro (12 or later): a region begins at each note — "
            "move, copy, cut or mute them as you like — and the notes are there as MIDI tracks.") in readme
    assert "from start to end" not in readme and "Voices tab" not in readme
    assert ("“Test - At Doom's Gate - Instruments.logicx” has the MIDI tracks alone, each with its own "
            "instrument loaded in a Sampler") in readme
    assert st["projects"] == 2 and st["instruments_loaded"] == 4
    assert "volume moves and pitch bends are in “Test - At Doom's Gate.mid” only" in readme
    # the full mix the parts are compared with is listed (a FLAC: the render as Save audio gives it)
    # (a quiet render's mix is raised with its tracks — ``export_daw.lift`` — and says so)
    raised = ", raised as the tracks are" if "raised by" in flat else ""
    assert f"00 Full mix.flac The whole tune as SoniqBoom plays it{raised} (FLAC), to compare with." in flat
    # the Instruments project comes before its instruments' folder and the MIDI file
    order = [flat.index(x) for x in (f"{base} - Instruments.logicx The MIDI tracks alone",
                                     f"{base} - Instruments.logicx/Media/Sampler Instruments/",
                                     f"{base}.mid The song as a MIDI file")]
    assert order == sorted(order), order
    # the project's tempo is its own grid, said so (the MIDI file keeps the song's timing)
    assert re.search(r"Tempo: +110\.25 BPM — the projects' own grid, not the song's tempo; the MIDI file "
                     r"has the song's own timing", flat), flat
    # (the parts' whole renders, copied into the project, are not left behind)
    exp = ex._EXPORTS[st["id"]]
    assert not list((exp.work / "gm").glob("Ch*.wav")) if (exp.work / "gm").is_dir() else True
    assert st["project_midi_tracks"] == st["midi_tracks"] == 4


@needs_midirender_smf
def test_an_instrument_that_cant_be_recorded_leaves_its_notes_and_the_other_instruments(app, tmp_path, monkeypatch):
    from soniqboom.core.daw import patches
    real = patches.sampling_file

    def broken(p, sysex=()):
        if p.program == 1:
            raise RuntimeError("no recording of this one")
        return real(p, sysex)
    monkeypatch.setattr(patches, "sampling_file", broken)
    tid = app.add(id="trkMUS00004", path=str(_dmx_mus(tmp_path / "e1m1.mus")), format="DMX MUS",
                  title="At Doom's Gate", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    assert st["midi_tracks"] == 4                         # (every part's notes)
    insts = sorted(n.rsplit("/", 1)[1] for n in zf.namelist() if n.endswith(".exs"))
    assert insts == ["Ch01 - 001 Acoustic Grand Piano.exs", "Ch01 - 003 Electric Grand Piano.exs",
                     "Ch10 - Drums.exs"]
    flat = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "3 Logic Sampler instruments, named after their MIDI tracks" in flat


# ── real game MIDI songs (internal/testdata/gamemidi: skipped when absent) ───

GAMEMIDI = ROOT / "internal" / "testdata" / "gamemidi"
# (file, the format its header names, its notes, the MIDI channels that play)
REAL_SONGS = [
    ("xmidi/Ultima Underworld/uw06.xmi", "XMIDI", 550, 8),
    ("mus/Raptor/mainmenu.mus", "DMX MUS", 750, 4),
    ("hmp/Sensible Golf/golf.hmp", "HMP MIDI", 1847, 8),
    ("gmf/Simon the Sorcerer/MOD0.gmf", "GMF MIDI", 1130, 6),
    ("gmf/Simon the Sorcerer/as-ripped/MOD0.MUS", "GMF MIDI", 1130, 6),   # (the name the game gives it)
    ("hmi/Witchaven/Track13.HMI", "HMP MIDI", 1020, 6),     # (an HMP song named .HMI)
    ("hmi/Abuse/ABUSE00.HMI", "HMI MIDI", 750, 9),          # (notes with their lengths: midirender 1.2)
]


def _midirender_version() -> "tuple[int, int]":
    import subprocess
    binary = stream._find_renderer(settings.midirender_path, "midirender")
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, TypeError, subprocess.SubprocessError):
        return (0, 0)
    m = re.match(r"midirender (\d+)\.(\d+)", out)
    return (int(m[1]), int(m[2])) if m else (0, 0)


def _real_song(rel: str, fmt: str) -> Path:
    path = GAMEMIDI / rel
    if not path.is_file():
        pytest.skip(f"no {rel} in internal/testdata/gamemidi")
    if fmt == "HMI MIDI" and _midirender_version() < (1, 2):
        pytest.skip("an HMI song's notes need midirender 1.2")
    return path


@needs_midirender_smf
@pytest.mark.parametrize("rel,fmt,notes,channels", REAL_SONGS, ids=[r[0].rsplit("/", 1)[1] for r in REAL_SONGS])
def test_a_real_game_midi_song_is_scanned_and_saved_as_a_midi_file(app, rel, fmt, notes, channels):
    from soniqboom.core import metadata
    path = _real_song(rel, fmt)
    meta = metadata.extract(path, "trkREAL0001")
    assert meta.format == fmt and meta.duration > 5, (meta.format, meta.duration)
    tid = app.add(id="trkREAL0001", path=str(path), format=fmt, title=path.stem, artist="Test")
    c = app.as_("ro1")
    assert c.get(f"/api/stream/{tid}").status_code == 200
    r = c.post(f"/api/tracks/{tid}/export", params={"kind": "midi"})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"])
    assert st["state"] == "done", st
    fmt_, div, tracks = _smf(c.get(f"/api/exports/{st['id']}/file").content)
    assert (fmt_, div) == (1, 960) and st["midi_tracks"] == len(tracks) - 1
    ons = offs = playing = 0
    for t in tracks[1:]:
        before = ons
        for _tick, status, data in (e for e in t if e[1] != 0xFF):
            if status & 0xF0 == 0x90 and data[1]:
                ons += 1
            elif status & 0xF0 in (0x80, 0x90):
                offs += 1
        playing += ons > before
    assert (ons, offs) == (notes, notes)                 # (every note, and every note ended)
    assert playing == channels
    if _midirender_version() >= (1, 2):                  # (1.2: no track for a channel without a note)
        assert len(tracks) == 1 + channels
    # the song's length in the file is the length the scan found (a tick: 1/1920 s)
    end = max(e[0] for t in tracks for e in t) / 1920
    assert abs(end - meta.duration) < 2.5, (end, meta.duration)


@needs_midirender_smf
@pytest.mark.parametrize("rel,fmt,notes,silent", [
    # (the song's "Ch09 - Program 123" part: 0.05 s notes of a sound that swells in slowly — the
    # synth plays nothing of them, so the part has its notes and no instrument)
    (REAL_SONGS[0][0], "XMIDI", 550, ["Ch09 - Program 123"]),
    (REAL_SONGS[6][0], "HMI MIDI", 750, []),
    (REAL_SONGS[4][0], "GMF MIDI", 1130, []),
], ids=["uw06.xmi", "ABUSE00.HMI", "MOD0.MUS"])
def test_a_real_game_midi_songs_logic_zip_has_its_notes_and_instruments(app, rel, fmt, notes, silent):
    path = _real_song(rel, fmt)
    tid = app.add(id="trkREAL0002", path=str(path), format=fmt, title=path.stem, artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    m = _project(zf, folder, f"Test - {path.stem}")
    regs = [r for r in m["midi_regions"] if r["notes"]]
    assert st["midi_tracks"] == len(regs) >= 4
    assert sum(len(r["notes"]) for r in regs) == notes   # (every note of the song, on its part's track)
    insts = [n for n in zf.namelist() if n.endswith(".exs")]
    # an instrument for every MIDI track but those the synth plays nothing of
    assert len(insts) == len(regs) - len(silent)
    assert not any(n.rsplit("/", 1)[1][:-4] in silent for n in insts)
    # an HMI song's programs are General MIDI's and named so; an XMIDI song's are often its
    # game's own (Ultima Underworld plays this melody on program 128, General MIDI's "Gunshot")
    names = {n.rsplit("/", 1)[1][:-4] for n in insts}
    flat = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    if fmt in ("XMIDI", "GMF MIDI"):
        assert all(re.match(r"Ch\d\d - (Program \d{3}|Drums)", n) for n in names), names
        assert fmt != "XMIDI" or "Ch04 - Program 128" in names
        assert "Its program numbers are the song's own: they need not be General MIDI's instruments." in flat
    else:
        assert all(re.match(r"Ch\d\d - (\d{3} [A-Z]|Drums)", n) for n in names), names
        assert "program numbers are the song's own" not in flat
    for n in insts:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        assert ins["zones"] and _smp(zf, folder, smp.name) in zf.namelist()
    _fmt, _div, tracks = _smf(zf.read(f"{folder}/Test - {path.stem}.mid"))
    assert sum(1 for t in tracks for e in t if e[1] & 0xF0 == 0x90 and e[1] != 0xFF and e[2][1]) == notes


@needs_midirender_smf
def test_a_gmf_song_named_mus_plays_with_the_bank_gmf_songs_play_with():
    # (its .mus name alone would choose DMX MUS's bank: stream._midirender_song_args)
    import asyncio
    import subprocess
    mus = _real_song("gmf/Simon the Sorcerer/as-ripped/MOD0.MUS", "GMF MIDI")
    gmf = _real_song("gmf/Simon the Sorcerer/MOD0.gmf", "GMF MIDI")

    async def both():
        return (await stream._render_midirender(mus, "opl3"),
                await stream._render_midirender(gmf, "opl3"))
    a, b = asyncio.run(both())
    wrong = a.with_name(a.stem + ".dmx.wav")
    try:
        played = a.read_bytes()
        assert len(played) > 1_000_000 and played == b.read_bytes()
        binary = stream._find_renderer(settings.midirender_path, "midirender")
        subprocess.run([binary, *stream._midirender_args(".mus", "opl3"), str(mus), str(wrong)],
                       check=True, capture_output=True, timeout=300)
        assert wrong.read_bytes() != played
    finally:
        for f in (a, b, wrong):
            f.unlink(missing_ok=True)


def test_a_midi_file_is_refused_for_a_tune_that_is_neither_a_module_nor_a_game_midi_song(app, monkeypatch, tmp_path):
    c = app.as_("ro1")
    r = c.post("/api/tracks/trkSID00001/export", params={"kind": "midi"})
    assert r.status_code == 422 and "game MIDI songs" in r.json()["detail"]
    # a game MIDI song on a server whose midirender writes no MIDI files: refused, not offered
    monkeypatch.setattr(stream, "midirender_smf_ok", lambda: False)
    tid = app.add(id="trkMUS00002", path=str(_dmx_mus(tmp_path / "x.mus")), format="DMX MUS",
                  title="X", artist="Y")
    assert c.post(f"/api/tracks/{tid}/export", params={"kind": "midi"}).status_code == 422
    assert c.get("/api/exports/options").json()["gm"] is False
    assert ex.gm_format(type("T", (), {"format": "XMIDI"})()) and not ex.gm_format(
        type("T", (), {"format": "KLM"})())


@needs_openmpt
def test_a_tune_whose_voices_cant_be_mixed_gets_the_project_of_its_mix(app, monkeypatch):
    from soniqboom.api import voices

    async def no_mix(track, track_id, subsong, warm=False, **kw):
        return {"family": "tracker", "voices": ["Channel 1"], "mute": False, "pending": False}
    c = app.as_("ro1")
    _play(app, "trkMOD00001")
    monkeypatch.setattr(voices, "voices_info", no_mix)
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == (None, "mix", 1, 0)
    assert zf.namelist()[-1] == f"{folder}/Source/{MOD.name}"
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "midi"})
    assert r.status_code == 422                                   # (no notes without its voices)

    async def pending(track, track_id, subsong, warm=False, **kw):
        return {"family": "tracker", "voices": [], "mute": False, "pending": True}
    monkeypatch.setattr(voices, "voices_info", pending)
    # (voices still being read: the job waits for them — at most ``_PRIME_WAIT_S`` — then makes
    # the project of the full mix; a stems kind fails, saying why)
    monkeypatch.setattr(ex, "_PRIME_WAIT_S", 2.0)
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "stems"})
    assert r.status_code == 202, r.text
    st = app.wait(r.json()["id"], limit=120)
    assert st["state"] == "error" and "still being read" in st["error"], st
    # (its Source/ is copied while the tune's file is held — ``_source_hook`` — so the project
    # of the full mix is made also when the voices turn out not to be mixable)
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == (None, "mix", 1, 0)
    assert time.monotonic() - t0 >= 2.0


def test_a_project_holds_64_midi_tracks_at_most(tmp_path):
    _pcm_wav(tmp_path / "a.wav", 480, 5)
    f = logic.AudioFile("a.wav", tmp_path / "a.wav", 480, 48000, 24, 2)
    audio = [logic.AudioTrack("Ch01", [logic.Region(0, 0, 0, 480, "x")])]

    def midi_tracks(n):
        return [logic.MidiTrack(f"Ch01 - {i:02d}", [(0, 60, 1, 240)]) for i in range(n)]
    logic.build(tmp_path / "ok.logicx", rate=48000, files=[f], audio=audio,
                midi=midi_tracks(logic.MAX_MIDI_TRACKS))               # (the writer takes these)
    m = session_model(ProjectData.parse(
        (tmp_path / "ok.logicx/Alternatives/000/ProjectData").read_bytes()))
    assert len([r for r in m["midi_regions"] if r["notes"]]) == logic.MAX_MIDI_TRACKS == 64
    with pytest.raises(logic.TooManyTracks):
        logic.build(tmp_path / "no.logicx", rate=48000, files=[f], audio=audio,
                    midi=midi_tracks(logic.MAX_MIDI_TRACKS + 1))
    assert not (tmp_path / "no.logicx").exists()                       # (refused before a file is made)


@needs_openmpt
def test_more_midi_parts_than_a_project_holds_come_as_instruments_and_their_notes(app, monkeypatch):
    """Past a project's 64 MIDI tracks (here: 6) the Notes project has no
    MIDI tracks and the MIDI tracks come in several Instruments projects —
    each with the instruments its tracks load, and their audio — whose notes
    and instruments rebuild every channel; the union of their notes is the
    tune's."""
    app.as_("ro1")
    _play(app, "trkMOD00001")
    base = "Test - Action Platform"
    zf1, st1, folder = _logic_zip(app, "trkMOD00001")           # (as it is: 16 MIDI tracks)
    (one,) = _inst_projects(zf1, folder, base)
    all_notes = sorted((r["position_tick"] + t, k, v) for r in session_model(ProjectData.parse(
        zf1.read(f"{one}/Alternatives/000/ProjectData")))["midi_regions"] for t, k, v, _l in r["notes"])
    monkeypatch.setattr(logic, "MAX_MIDI_TRACKS", 6)
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    assert (st["audio_tracks"], st["midi_tracks"], st["notes"] > 2000) == (4, 16, True)
    assert (st["projects"], st["instruments_loaded"], st["notes_project"]) == (4, 16, True)
    assert st["project_midi_tracks"] == 0
    names = zf.namelist()
    assert sum(n.endswith(".exs") for n in names) == 16
    assert not [n for n in names if n.startswith(f"{folder}/Sampler Instruments/") or " - Stems.logicx" in n]
    assert not [r for r in _project(zf, folder, base)["midi_regions"] if r["notes"]]
    per = _each_project_has_its_instruments(zf, folder, base)
    assert [p[len(folder) + 1:] for p, _n in per] == [
        f"{base} - Instruments.logicx", f"{base} - Instruments 2.logicx", f"{base} - Instruments 3.logicx"]
    assert [len(n) for _p, n in per] == [6, 6, 4] and sum(len(n) for _p, n in per) == st["instruments_loaded"]
    assert len({n for _p, ns in per for n in ns}) == 16                  # (each instrument once)
    # every channel rebuilt by the three projects' notes, each on its project's own Sampler
    rebuilt: dict = {}
    union = []
    for pdir, insts in per:
        m = session_model(ProjectData.parse(zf.read(f"{pdir}/Alternatives/000/ProjectData")))
        sample_of = _sample_of(zf, folder, base, m)
        regs = sorted((r for r in m["midi_regions"] if r["notes"]), key=lambda r: r["track"])
        assert len(regs) == len(insts)
        d = f"{pdir}/Media/Sampler Instruments/"
        for inst, reg in zip(insts, regs):               # (a Sampler a track, in the tracks' order)
            ins = exs.read(zf.read(d + inst))
            (smp,) = ins["samples"]
            pcm = _wav_audio(zf.read(d + smp.name))[0]
            zones = {(z.key, z.vel_lo): z for z in ins["zones"]}
            buf = rebuilt.setdefault(smp.name, bytearray(len(pcm)))
            for tick, key, vel, _ln in reg["notes"]:
                z = zones[(key, vel)]
                at = sample_of(reg["position_tick"] + tick)
                buf[at * 6:(at + z.frames) * 6] = pcm[z.start * 6:(z.start + z.frames) * 6]
                union.append((reg["position_tick"] + tick, key, vel))
    assert sorted(rebuilt) == [f"Ch0{i}.wav" for i in (1, 2, 3, 4)]
    for name, buf in rebuilt.items():
        for pdir, _n in per:                             # (each project's copy of it: the same)
            m_ = f"{pdir}/Media/Sampler Instruments/{name}"
            if m_ in zf.namelist():
                assert bytes(buf) == _wav_audio(zf.read(m_))[0], name
    # each Instruments project holds the voices' renders ITS instruments play — and only those
    for pdir, insts in per:
        d = f"{pdir}/Media/Sampler Instruments/"
        used = {exs.read(zf.read(d + i))["samples"][0].name for i in insts}
        held = {n[len(d):] for n in zf.namelist() if n.startswith(d) and n.endswith(".wav")}
        assert held == used, (pdir, held, used)
    assert any(len(_wholes_of) < 4 for _wholes_of in (
        {exs.read(zf.read(f"{p}/Media/Sampler Instruments/{i}"))["samples"][0].name for i in ins}
        for p, ins in per))                              # (not every project needs every channel)
    assert sorted(union) == all_notes
    raw = _text(zf, f"{folder}/About these files.txt", width=False)
    about = " ".join(raw.split())
    assert ("No MIDI tracks here — with them it would have more tracks than a project holds: they "
            "are in the Instruments projects.") in about
    assert (f"{base} - Instruments.logicx … {base} - Instruments 3.logicx The MIDI tracks alone, 6 to a "
            "project, each with a Sampler and its own instrument loaded: they play the tune from its "
            "notes.") in about
    assert ("Media/Sampler Instruments/ in each Instruments project 16 Logic Sampler instruments, one "
            "per MIDI track") in about
    assert export_daw.SAMPLER_NOTES not in about and "\r\nSampler Instruments/\r\n" not in raw
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert (f"“{base} - Instruments.logicx” to “{base} - Instruments 3.logicx” have the MIDI tracks "
            "alone, each with its own instrument loaded in a Sampler: open them") in readme
    assert "File › Import › MIDI File…" not in readme and export_daw.SAMPLER_NOTES not in readme
    # (every line within 76 columns but a file name's: the projects named on two lines)
    _text(zf, f"{folder}/About these files.txt")


@needs_openmpt
def test_an_it_module_of_an_odd_tempo_and_silent_channels(app):
    """villebiisi.it: speed 3 at tempo 135 (a row is 2664 samples: 135.135…
    BPM with a 32nd-note row), 28 channels of which 14 play, instruments, a
    render lowered by its gain."""
    from test_export_audio import IT_INSTRUMENTS
    if not IT_INSTRUMENTS.is_file():
        pytest.skip("the test module is not available")
    tid = app.add(id="trkIT0000001", path=str(IT_INSTRUMENTS), format="Impulse Tracker",
                  title="villebiisi", artist="Test")
    app.as_("ro1")
    _play(app, tid)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - villebiisi"
    assert (st["audio_tracks"], st["skipped"], st["layout"]) == (14, 14, "notes")
    m = _project(zf, folder, base)
    assert abs(m["initial_bpm"] - 135.1351) < 0.02       # (the first row's own: see the grid's tests)
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert mf["tempos"] == [(0, 444000)]                  # (exactly 2664 samples a 32nd note)
    regions = _rebuilds(zf, folder, base, m)
    assert len(regions) == 14 and sum(regions.values()) > 1000
    # the project keeps 135.1351 and 135.1352 BPM in turn, so every row's tick stays
    # on the row's own sample: a region starts on a multiple of 120 ticks
    assert {round(b, 4) for _t, b in m["tempo_map"][1:]} == {135.1351, 135.1352}
    assert all(r["position_tick"] % 120 == 0 for r in m["audio_regions"])
    about = _text(zf, f"{folder}/About these files.txt")
    flat = " ".join(about.split())
    assert re.search(r"Tempo: +135\.14 BPM; a row is a 32nd note", about)
    assert "Left out — silent all through this tune: channels 15–28." in flat
    assert "lowered by" in flat and "(the render peaks above full scale)" in flat
    assert "Tracks engine:" in about


@needs_openmpt
def test_a_cancel_while_the_project_is_built_leaves_nothing_behind(app):
    c = app.as_("ro1")
    _play(app, "trkMOD00001")
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "logic"})
    eid = r.json()["id"]
    exp = ex._EXPORTS[eid]
    work = exp.work
    end = time.monotonic() + 120
    while not exp.parts or exp.parts[-1] < 0.4:                           # (the stems are in: the project is next)
        assert time.monotonic() < end and exp.running, exp.error
        time.sleep(0.005)
    assert c.delete(f"/api/exports/{eid}").json() == {"ok": True}
    assert not work.exists()
    time.sleep(3.0)                                      # (… and no worker thread writes it again)
    assert not work.exists() and exp.state == "cancelled"


@needs_openmpt
def test_a_module_whose_render_cant_be_had_in_the_job_gets_the_project_of_its_mix(app, monkeypatch):
    async def differs(exp, ref):
        raise ex._Fail("This module's render differs from the one that plays — no stems.")
    c = app.as_("ro1")
    _play(app, "trkMOD00001")
    monkeypatch.setattr(ex, "_tracker_prepare", differs)
    zf, st, folder = _logic_zip(app, "trkMOD00001")
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == (None, "mix", 1, 0)
    names = zf.namelist()
    assert names[-1] == f"{folder}/Source/{MOD.name}" and not any(n.endswith(".mid") for n in names)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "Its voices can't be told apart on this server." in about
    # the MIDI file has no fallback: it says why
    r = c.post("/api/tracks/trkMOD00001/export", params={"kind": "midi"})
    st = app.wait(r.json()["id"])
    assert st["state"] == "error" and "differs" in st["error"]


def test_a_console_chiptunes_logic_zip_is_a_track_per_voice_with_notes_read_from_the_sound(app):
    from soniqboom.core import gme_voices
    from test_export_audio import NSF
    if not gme_voices.is_available() or not NSF.is_file() or not shutil.which("ffmpeg"):
        pytest.skip("libgme / ffmpeg or the test tune is not available")
    tid = app.add(id="trkNSF000001", path=str(NSF), format="NSF", title="Axel F", artist="Test")
    app.as_("ro1")
    _play(app, tid)
    zf, st, folder = _logic_zip(app, tid)
    # (libgme hands out no note data: the notes are read from each voice's own render —
    # ``core/daw/audionotes``, tests/test_audionotes.py)
    assert st["family"] == "gme" and st["layout"] == "notes" and st["audio_tracks"] >= 4
    assert st["projects"] == 2 and st["notes"] > 50 and st["notes_project"] is True
    assert not [n for n in zf.namelist() if " - Stems.logicx" in n]
    # every voice's render rebuilt by its regions — the Sampler instruments' file of it
    m = _project(zf, folder, "Test - Axel F")
    regions = _rebuilds(zf, folder, "Test - Axel F", m, rate=44100)
    assert len(regions) == st["audio_tracks"] and sum(regions.values()) > st["audio_tracks"]
    _each_project_has_its_instruments(zf, folder, "Test - Axel F")
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "For every voice as one whole file, use “Download all stems (ZIP)” on the tune's Voices tab." in readme
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "one per voice" in about and "44,100 Hz, 16-bit, stereo" in about
    assert "one per voice and sound" in about
    assert "The notes are read from the sound: each voice's starts, pitches and levels are measured" in about
    assert f"{folder}/Source/{NSF.name}" in zf.namelist()


def test_the_left_out_line_is_short():
    from types import SimpleNamespace as NS
    e = NS(family="tracker", names=[f"Channel {i + 1}" for i in range(28)],
           silent=[2, 14, 15, 16, 20])
    assert export_daw._left_out(e) == "channels 3, 15–17, 21"
    e = NS(family="gme", names=["Square 1", "Square 2", "Triangle", "Noise", "DMC"], silent=[4])
    assert export_daw._left_out(e) == "DMC"
    e = NS(family="sid", names=["Voice 1", "Voice 2", "Voice 3"], silent=[1])
    assert export_daw._left_out(e) == "voice 2"


@needs_openmpt
def test_a_module_that_changes_speed_and_tempo_keeps_every_region_on_its_place(app):
    """premiere - elev.1.mod: ten stretches of rows (speeds 5, 4, 8 … at tempo
    125): a tempo change each, every region still where it was cut — by the
    tempo map as the project keeps it."""
    mod = ROOT / "internal/testdata/nostalgicplayer/chiptracker/premiere - elev.1.mod"
    if not mod.is_file():
        pytest.skip("the test module is not available")
    tid = app.add(id="trkMOD000002", path=str(mod), format="ProTracker", title="premiere",
                  artist="Test")
    app.as_("ro1")
    _play(app, tid)
    zf, st, folder = _logic_zip(app, tid)
    m = _project(zf, folder, "Test - premiere")
    assert len(m["tempo_map"]) == 10 and [b for _t, b in m["tempo_map"][:3]] == [150.0, 187.5, 93.75]
    assert [t for t, _b in m["tempo_map"]] == sorted({t for t, _b in m["tempo_map"]})
    regions = _rebuilds(zf, folder, "Test - premiere", m)
    assert len(regions) == st["audio_tracks"] == 4 and sum(regions.values()) > 400
    mf = midi.read(zf.read(f"{folder}/Test - premiere.mid"))
    assert [t for t, _u in mf["tempos"]] == [t for t, _b in m["tempo_map"]]
    assert mf["tempos"][:3] == [(0, 400000), (mf["tempos"][1][0], 320000), (mf["tempos"][2][0], 640000)]
    about = _text(zf, f"{folder}/About these files.txt")
    assert re.search(r"Tempo: +150 BPM at the start, 9 tempo changes", about)


@needs_opl_notes
def test_an_adlib_tune_without_its_registers_has_its_notes_read_from_the_sound(app, monkeypatch):
    # (an oplvoices that writes no registers: the notes are read from each channel's render,
    # as a console chiptune's — still the Notes and the Instruments project)
    monkeypatch.setattr(export_daw, "_oplvoices_notes", lambda binary: False)
    tid = app.add(id="trkA2MSND001", path=str(A2M), format="AdLib Tracker 2", title="Alloy Run",
                  artist="Test")
    app.as_("ro1")
    _play(app, tid)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - Alloy Run"
    assert (st["family"], st["layout"], st["projects"], st["notes_project"]) == ("adlib", "notes", 2, True)
    assert st["audio_tracks"] == 9 and st["midi_tracks"] >= 9 and st["instruments_loaded"] >= 1
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100)    # (the instruments play the channels' renders)
    assert len(regions) == 9 and sum(regions.values()) > 100
    _each_project_has_its_instruments(zf, folder, base)
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "The notes are read from the sound: each voice's starts, pitches and levels are measured" in about
    assert "Stems.logicx" not in about


@needs_midirender_smf
def test_a_cut_midi_song_of_more_regions_than_a_project_is_given_has_them_joined(app, monkeypatch, tmp_path):
    """The cut layout past ``logic.MAX_REGIONS``: still "… - Notes.logicx",
    a part's neighbouring regions joined — the same audio, contiguous, each
    joined region starting where an unjoined one did."""
    path = _real_song(REAL_SONGS[0][0], "XMIDI")                 # (uw06.xmi: 424 regions cut)
    tid = app.add(id="trkREAL0003", path=str(path), format="XMIDI", title=path.stem, artist="Test")
    app.as_("ro1")
    base = f"Test - {path.stem}"
    kept = _kept_renders(monkeypatch, tmp_path)
    kits = _kept_kits(monkeypatch)
    zf0, st0, folder = _logic_zip(app, tid)
    whole = {n: q for n, q in kept.items() if n != "Full mix.wav"}
    starts = {f"{n}.wav": [t for t, *_r in notes] for n, notes in kits[0]["tracks"]}
    whole = {n: whole[n] for n in starts if n in whole}
    full = _check_cut(zf0, folder, base, whole, starts, parts=[n for n, _x in kits[0]["tracks"]])
    total = sum(len(t) for t in full.values())
    assert total > 200, total
    monkeypatch.setattr(logic, "MAX_REGIONS", total // 3)
    zf, st, folder = _logic_zip(app, tid)
    assert (st["layout"], st["projects"], st["notes_project"]) == ("notes", 2, True)
    assert (st["audio_tracks"], st["midi_tracks"], st["notes"]) == (st0["audio_tracks"], st0["midi_tracks"],
                                                                    st0["notes"])
    thin = _check_cut(zf, folder, base, whole, starts, thinned=True)
    assert sum(len(t) for t in thin.values()) <= total // 3
    assert all(set(thin[n]) <= set(full[n]) for n in thin)      # (joined: starts it had)
    def notes_of(z, kind):
        return sorted(sorted((r["position_tick"] + t, k, v) for t, k, v, _l in r["notes"])
                      for r in _project(z, folder, base, kind)["midi_regions"] if r["notes"])
    assert notes_of(zf, "Instruments") == notes_of(zf0, "Instruments")
    flat = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert (f"(Cut at every note the tune would be {total:,} regions, more than a project is given: a "
            "region here runs over several notes.)") in flat
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert f"Open “{base} - Notes.logicx” in Logic Pro (12 or later): the audio is cut at the notes" in readme
    assert "a region begins at each note" not in readme


@needs_midirender_smf
def test_parts_named_alike_past_a_samplers_limit_keep_their_names_within_it(app, tmp_path, monkeypatch):
    """Four parts whose names agree past ``export_daw._INST_NAME`` characters:
    told apart (" 2", " 3" …) without passing the limit — every one still
    loaded in its Sampler."""
    from soniqboom.core.daw import patches
    real = patches.parts
    long = "Ch01 - " + "Very Long Instrument Name " * 4             # (well past 57 characters)

    def alike(*a, **kw):
        found = real(*a, **kw)
        for p in found:
            p.name = long
        return found
    monkeypatch.setattr(patches, "parts", alike)
    tid = app.add(id="trkMUS00005", path=str(_dmx_mus(tmp_path / "e1m1.mus")), format="DMX MUS",
                  title="At Doom's Gate", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - At Doom's Gate"
    insts = sorted(n.rsplit("/", 1)[1][:-4] for n in zf.namelist() if n.endswith(".exs"))
    assert len(insts) == len(set(insts)) == 4, insts
    assert all(len(n.encode()) <= export_daw._INST_NAME for n in insts), [len(n) for n in insts]
    assert sum(n.endswith((" 2", " 3", " 4")) for n in insts) == 3
    assert st["instruments_loaded"] == 4                          # (every name fits its Sampler)
    (pdir, names), = _each_project_has_its_instruments(zf, folder, base)
    assert sorted(x[:-4] for x in names) == insts
