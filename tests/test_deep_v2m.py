# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Farbrausch V2 songs in a Logic Pro project (``core/daw/v2m.py``,
``api/deep_v2m.py`` — an ``export_deep`` family): the file read and written
back byte for byte, a channel alone as the song with the other channels'
velocities 0, the player's times, the MIDI file in the song's own tempo, the
sampling files, and on the real songs the channels' stems, notes and
instruments."""
from __future__ import annotations

import array
import asyncio
import shutil
import struct
from pathlib import Path

import pytest

from soniqboom.api import deep_v2m, export_audio as ex, export_daw, export_deep
from soniqboom.core.daw import exs, patches, smf, v2m
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import (_check_cut, _each_project_has_its_instruments, _kept_renders, _logic_zip,
                               _project, _text)

V2M = ROOT / "internal" / "testdata" / "zxtune" / "v2m"
ZXTUNE = shutil.which("zxtune123")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")

# (file, channels with notes, notes, MIDI tracks: one per channel and program)
REAL = [("agony remix", 14, 5598, 14), ("female", 7, 2837, 12),
        ("fr-011 picknick in the meadows", 10, 3734, 10), ("the scene is dead", 10, 4580, 11)]


def _real(name: str) -> Path:
    p = V2M / f"{name}.v2m"
    if not p.is_file():
        pytest.skip(f"no {p.name} in internal/testdata/zxtune/v2m")
    return p


# ── core/daw/v2m on bytes ────────────────────────────────────────────────────

def _head(timediv: int, maxtime: int, tempos) -> bytes:
    n = len(tempos)
    cols, last = [bytearray(n) for _ in range(3)], 0
    for i, (t, *_r) in enumerate(tempos):
        d, last = t - last, t
        cols[0][i], cols[1][i], cols[2][i] = d & 0xFF, d >> 8 & 0xFF, d >> 16
    return (struct.pack("<3I", timediv, maxtime, n) + b"".join(bytes(c) for c in cols)
            + b"".join(struct.pack("<I", u) for _t, u, *_r in tempos)
            + bytes(r[2] for r in tempos) + bytes(r[3] for r in tempos) + bytes(r[4] for r in tempos))


GLOBALS, PATCHES, SPEECH = b"G" * 22, struct.pack("<2I", 8, 12) + b"P0P0P1P1", b"S" * 9


def _song(chans: dict, *, timediv=96, maxtime=4000, tempos=((0, 400000, 4, 4, 8),)) -> bytes:
    """A V2M: ``chans`` {channel: (notes, programs, bends, controls)}."""
    blocks = [v2m._block(*chans[ch]) if ch in chans else b"\0\0\0\0" for ch in range(16)]
    return (_head(timediv, maxtime, list(tempos)) + b"".join(blocks)
            + struct.pack("<I", len(GLOBALS)) + GLOBALS + struct.pack("<I", len(PATCHES)) + PATCHES
            + struct.pack("<I", len(SPEECH)) + SPEECH)


CH0 = ([(10, 60, 100), (40, 60, 0), (40, 64, 90), (300, 64, 0), (300, 250, 7)],
       [(0, 3), (40, 5)], [(5, 0, 64), (50, 10, 70)], [(0, 7, 100), (0, 1, 20), (60, 7, 80)])
CH3 = ([(20, 48, 127), (90, 48, 0)], [(0, 9)], [], [])


def test_a_v2m_is_read_as_its_events_and_written_back_byte_for_byte():
    raw = _song({0: CH0, 3: CH3})
    s = v2m.parse(raw)
    assert v2m.write(s) == raw and v2m.write(s, keep=set(range(16))) == raw
    assert (s.timediv, s.maxtime, s.tempos, s.speech) == (96, 4000, [(0, 400000, 4, 4, 8)], True)
    c = s.channels[0]
    assert c.notes == CH0[0] and c.programs == CH0[1] and c.bends == CH0[2]
    assert c.controls == sorted(CH0[3], key=lambda e: e[:2])    # (in time; at a tick, controllers 1 … 7 as the player sends them)
    assert s.channels[3].notes == CH3[0] and [ch for ch, x in enumerate(s.channels) if x.plays()] == [0, 3]
    assert s.tail.endswith(SPEECH) and s.tail.startswith(struct.pack("<I", 22) + GLOBALS)
    for bad in (b"", raw[:12], raw[:60], struct.pack("<3I", 0, 5, 1) + bytes(40)):
        with pytest.raises(ValueError):
            v2m.parse(bad)


def test_a_channel_alone_is_the_same_file_with_the_other_channels_velocities_0():
    raw = _song({0: CH0, 3: CH3})
    s = v2m.parse(raw)
    alone = v2m.write(s, keep={3})
    assert len(alone) == len(raw)
    diff = [i for i in range(len(raw)) if raw[i] != alone[i]]
    # (channel 0's velocity column alone: its block starts right after the header's 22 bytes)
    n = len(CH0[0])
    vel_col = range(22 + 4 + 4 * n, 22 + 4 + 5 * n)
    assert diff and all(i in vel_col for i in diff)
    a = v2m.parse(alone)
    assert [(t, k) for t, k, _v in a.channels[0].notes] == [(t, k) for t, k, _v in CH0[0]]
    assert not a.channels[0].plays() and a.channels[0].programs == CH0[1]
    assert a.channels[3] == s.channels[3] and a.tail == s.tail


def test_the_players_times_round_down_at_every_event_of_any_channel():
    # 96 ticks a beat at 400000 µs: 183.75 samples a tick at 44.1 kHz
    alone = v2m.parse(_song({0: ([(4, 60, 100), (8, 60, 0)], [], [], [])}))
    assert v2m.frames(alone, [4, 8]) == [735, 1470]
    busy = v2m.parse(_song({0: ([(4, 60, 100), (8, 60, 0)], [], [], []),
                            5: ([(1, 1, 0), (2, 1, 0), (3, 1, 0)], [], [], [])}))
    # (a step at ticks 1, 2, 3: 183 each, the 0.75 dropped every time)
    assert v2m.frames(busy, [1, 2, 3, 4, 8]) == [183, 366, 549, 732, 1467]
    # a tempo change applies from its tick on; ticks between events add up exactly
    t2 = v2m.parse(_song({0: ([(4, 60, 100), (12, 60, 0)], [], [], [])},
                         tempos=((0, 400000, 4, 4, 8), (8, 200000, 4, 4, 8))))
    assert v2m.frames(t2, [4, 8, 12, 10]) == [735, 1470, 1470 + 367, 1470 + 183]
    assert v2m.frames(alone, [4], 48000) == [4 * 400000 * 480 // 960000]


def test_the_midi_file_keeps_the_songs_ticks_tempo_and_every_event():
    s = v2m.parse(_song({0: CH0, 3: CH3}, tempos=((0, 400000, 4, 4, 8), (100, 500000, 3, 4, 8))))
    div, tracks = smf.read(v2m.midi_file(s))
    assert div == 96 and len(tracks) == 3                 # (the tempo map, then a track per channel that plays)
    meta = tracks[0]
    assert [(e[0], e[3][:2]) for e in meta if e[2] == 0x58] == [(0, bytes([4, 2])), (100, bytes([3, 2]))]
    # a tempo a beat: each beat where the render plays it (1 µs), the song's tempo between
    beats = list(range(0, 5 * 96, 96))
    assert [_mid_us(div, meta, [b])[0] for b in beats] == [round(f * 1e6 / 44100)
                                                           for f in v2m.frames(s, beats)]
    tempos = [int.from_bytes(e[3], "big") for e in meta if e[2] == 0x51]
    assert abs(tempos[0] - 400000) < 100 and abs(tempos[-1] - 500000) < 100
    ch0 = [e for e in tracks[1] if e[1] != 0xFF]
    assert [(t, d[0], d[1]) for t, st, d in ch0 if st == 0x90] == [(10, 60, 100), (40, 64, 90), (300, 122, 7)]
    assert [(t, d[0]) for t, st, d in ch0 if st == 0x80] == [(40, 60), (300, 64)]
    assert [(t, d[0]) for t, st, d in ch0 if st == 0xC0] == [(0, 3), (40, 5)]
    assert [(t, d[0], d[1]) for t, st, d in ch0 if st == 0xE0] == [(5, 0, 64), (50, 10, 70)]
    assert sorted((t, d[0], d[1]) for t, st, d in ch0 if st == 0xB0) == [(0, 1, 20), (0, 7, 100), (60, 7, 80)]
    # at one tick: the program change before the note — it plays the new program
    at40 = [st for t, st, d in ch0 if t == 40]
    assert at40.index(0xC0) < at40.index(0x90)
    assert any(e[1] == 0xFF and e[2] == 0x03 and e[3] == b"Channel 04" for e in tracks[2])


def _mid_us(div: int, meta: "list[tuple]", ticks: "list[int]") -> "list[int]":
    """Each of ``ticks`` in µs by a MIDI file's tempo map (as a DAW works it out)."""
    tempo = sorted((e[0], int.from_bytes(e[3], "big")) for e in meta if e[1] == 0xFF and e[2] == 0x51)
    out = []
    for t in ticks:
        us, pos, cur = 0.0, 0, 500000
        for tt, q in tempo:
            if tt > t:
                break
            us += (tt - pos) * cur / div
            pos, cur = tt, q
        out.append(round(us + (t - pos) * cur / div))
    return out


def test_parts_are_channel_and_program_in_the_players_order_with_the_usual_controllers():
    s = v2m.parse(_song({0: CH0, 3: CH3}))
    found = patches.parts(960, v2m.midi_tracks(s, v2m.ticks_1920(s)), seconds_per_tick=1 / 1920,
                          general=False)
    # (the key-64 note on the program change's tick plays program 5)
    assert [(p.channel, p.program, len(p.notes)) for p in found] == [(0, 3, 1), (0, 5, 2), (3, 9, 1)]
    # the notes at the render's samples, 1920 ticks a second: tick 10 is sample 1836 (two steps of 5 ticks)
    first = found[0].notes[0]
    assert v2m.frames(s, [10]) == [1836] and first[:3] == (round(v2m.frames(s, [10])[0] * 1920 / 44100), 60, 100)
    # (program 5's notes: one at volume 100 and the bend 0/64, one after they went to 80 and
    # 10/70 — a tie: the first)
    assert v2m.usual_state(s, 0) == {3: ((20, None, None, None, None, None, 100), (0, 64)),
                                     5: ((20, None, None, None, None, None, 100), (0, 64))}
    assert v2m.usual_state(s, 3) == {9: ((None,) * 7, None)}


def test_a_sampling_file_plays_the_takes_on_the_ticks_it_is_cut_at():
    s = v2m.parse(_song({0: CH0, 3: CH3}))
    takes = v2m.align([(60, 100, 0.25, 0.3), (64, 90, 1.35, 4.0001), (67, 50, 6.15, 0.15)], patches.TAIL)
    # (on the ticks — 700 a second — and a second further apart than the ring-out)
    assert takes == [(60, 100, 0.25, 0.3), (64, 90, 2.35, 4.0), (67, 50, 8.15, 0.15)]
    blob = v2m.sampling_file(s, 3, 9, ((20, None, None, None, None, None, 100), (0, 64)), takes, 0.8)
    f = v2m.parse(blob)
    assert (f.timediv, f.tempos[0][:2], f.tail) == (448, (0, 640000), s.tail)
    assert f.maxtime == round((8.15 + 0.15 + 0.8) * 700)
    c = f.channels[3]
    assert c.notes == [(175, 60, 100), (385, 60, 0), (1645, 64, 90), (4445, 64, 0), (5705, 67, 50),
                       (5810, 67, 0)]
    assert c.programs == [(70, 9)] and c.bends == [(70, 0, 64)]
    # (a channel of several programs sets its others first: the file uses the song's programs)
    f0 = v2m.parse(v2m.sampling_file(s, 0, 5, ((None,) * 7, None), takes, 0.8))
    assert f0.channels[0].programs == [(1, 3), (70, 5)]
    assert sorted(c.controls) == [(70, 1, 20), (70, 7, 100)]
    # the song's other channels are there, silenced (zxtune123 reads the programs the file uses)
    assert f.channels[0].programs == CH0[1] and not f.channels[0].plays()
    # 63 samples a tick: a take's sample is its start × 44100, whatever else is in the file
    assert v2m.frames(f, [175, 1645, 5705]) == [11025, 103635, 359415]


# ── the real songs ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,chans,notes,parts", REAL, ids=[r[0] for r in REAL])
def test_a_real_song_reads_and_writes_back_and_its_parts(name, chans, notes, parts):
    raw = _real(name).read_bytes()
    s = v2m.parse(raw)
    assert v2m.write(s) == raw
    assert len(v2m.write(s, keep={0})) == len(raw)
    playing = [ch for ch, c in enumerate(s.channels) if c.plays()]
    assert len(playing) == chans
    assert sum(1 for c in s.channels for _t, _k, v in c.notes if v) == notes
    found = patches.parts(960, v2m.midi_tracks(s, v2m.ticks_1920(s)), seconds_per_tick=1 / 1920,
                          general=False)
    assert len(found) == parts and sum(len(p.notes) for p in found) == notes
    div, tracks = smf.read(v2m.midi_file(s))
    assert div == s.timediv and len(tracks) == chans + 1
    # the MIDI file's notes are on the song's ticks and, by its tempo map, where the render plays
    # them (the player runs ahead of the song's own tempo: by 1.3 s at the end of "the scene is dead")
    ons = sorted({t for c in s.channels for t, _k, v in c.notes if v})[::7]
    got = _mid_us(div, tracks[0], ons)
    want = [f * 1e6 / 44100 for f in v2m.frames(s, ons)]
    assert max(abs(a - b) for a, b in zip(got, want)) < 1000


class _Exp:
    def __init__(self, work: Path, idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, []


def _pcm(p: Path) -> "tuple[array.array, int]":
    d = p.read_bytes()
    i = d.index(b"data")
    n = struct.unpack_from("<I", d, i + 4)[0]
    a = array.array("h")
    a.frombytes(d[i + 8:i + 8 + n])
    return a, len(a) // 2


def _prepared(tmp_path: Path, path: Path, *, idx: int = 0, kit: bool = False):
    """The play's own render of ``path`` (the reference), the family
    prepared against it, every channel's stem and (``kit``) the MIDI kit."""
    from soniqboom.api import stream as _s
    work = tmp_path / "work"
    work.mkdir()
    src = work / "src.v2m"
    shutil.copyfile(path, src)

    async def go():
        wav = Path(await _s._render_psf(src))
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        d = await deep_v2m.prepare(_Exp(work, idx), {"path": str(path)}, ref, src, 44100)
        stems, mk = {}, None
        if d is not None:
            for v in range(len(d.names)):
                out = work / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems[v] = out
            mk = await d.midi_kit(44100) if kit else None
        return d, ref, stems, mk
    return asyncio.run(go())


@needs_zxtune
def test_a_real_songs_channels_are_as_loud_as_the_mix_and_sound_at_their_notes(tmp_path):
    path = _real("female")
    d, ref, stems, _k = _prepared(tmp_path, path)
    s = v2m.parse(path.read_bytes())
    assert d.names == [f"Channel {i:02d}" for i in range(1, 8)] and d.unit == "channel"
    assert sorted(stems) == list(range(7))                  # (every channel sounds)
    mix, n = _pcm(ref.wav)
    pcms = [_pcm(p) for p in stems.values()]
    assert all(f == n for _a, f in pcms)                    # (the render's length, from its start)
    # the channels together are as loud as the mix (the synth's compressor is on the sum)
    step = 7
    e_mix = sum(x * x for x in mix[::step])
    tot = [0] * len(mix[::step])
    for a, _f in pcms:
        for i, x in enumerate(a[::step]):
            tot[i] += x
    e_sum = sum(x * x for x in tot)
    assert 0.8 < e_sum / e_mix < 1.25, e_sum / e_mix
    # a channel sounds where its notes are: from silence, within 10 ms after the player's sample of
    # the note (and not where the tempo map alone, with the remainder carried, puts it: 4.8-20 ms early)
    checked = 0
    for v, ch in enumerate(d.chans):
        a, _f = pcms[v]
        ons = [t for t, _k, vel in s.channels[ch].notes if vel]
        for f in v2m.frames(s, ons):
            pre = max(abs(a[2 * i]) for i in range(max(0, f - 4410), f))
            if pre > 2:
                continue
            after = next((i for i in range(f, f + 4410) if abs(a[2 * i]) > 30), None)
            assert after is not None and after - f <= 441, (ch, f, after)
            checked += 1
    assert checked >= 30, checked
    ref.wav.unlink(missing_ok=True)


def _zx_render(tmp_path: Path, blob: bytes) -> "array.array":
    import subprocess
    src, out = tmp_path / "t.v2m", tmp_path / "t.wav"
    src.write_bytes(blob)
    out.unlink(missing_ok=True)
    subprocess.run([ZXTUNE, "--silent", "--wav", f"filename={out}", str(src)], capture_output=True,
                   timeout=120, check=True)
    return _pcm(out)[0]


@needs_zxtune
def test_a_program_change_or_controller_on_a_notes_tick_is_in_effect_for_it(tmp_path):
    s = v2m.parse(_real("female").read_bytes())
    base = [v2m._silenced(b) for b in s.blocks]

    def song(programs, controls=()):
        b = list(base)
        b[0] = v2m._block([(2000, 60, 110), (2200, 60, 0)], programs, [], list(controls))
        return _zx_render(tmp_path, s.head + b"".join(b) + s.tail)

    a, b = song([(1000, 0)]), song([(1000, 5)])
    assert a != b
    assert song([(1000, 0), (2000, 5)]) == b                     # (the new program plays the note)
    loud = song([(1000, 0)], [(1000, 7, 127)])
    quiet = song([(1000, 0)], [(1000, 7, 20)])
    assert loud != quiet
    assert song([(1000, 0)], [(1000, 7, 127), (2000, 7, 20)]) == quiet   # (at the new volume)


@needs_zxtune
def test_a_real_songs_midi_kit_has_its_notes_instruments_and_midi_file(tmp_path):
    path = _real("fr-011 picknick in the meadows")
    d, ref, stems, kit = _prepared(tmp_path, path, kit=True)
    assert len(stems) == 10
    names = [n for n, _notes in kit["tracks"]]
    assert len(names) == 10 and names[0] == "Ch01 - Program 001" and kit["notes"] == 3734
    # (a V2M's channel 10 is a channel like any other: no drum kit)
    assert any(n.startswith("Ch10 - Program") for n in names) and not any("Drums" in n for n in names)
    assert sum(len(n) for _n, n in kit["tracks"]) == 3734
    assert (kit["own"], kit["general"], kit["synth"], kit["dropped"]) == (True, False, "V2 synthesizer", 0)
    members = dict(kit["extra"])
    insts = sorted(m for m in members if m.endswith(".exs"))
    # an instrument for every part — program 001 too, which this older V2M's patches play only in
    # a file that uses the song's programs (the sampling file keeps the other channels, silenced)
    assert [m.split("/")[-1][:-4] for m in insts] == names and kit["instruments"] == 10
    for m in insts:
        ins = exs.read(members[m].read_bytes())
        (smp,) = ins["samples"]
        wav = members[f"Sampler Instruments/Samples/{smp.name}"]
        a, frames = _pcm(wav)
        assert ins["zones"] and smp.frames == frames
        for z in ins["zones"]:
            assert z.one_shot is False and z.start + z.frames <= frames
            assert max(abs(x) for x in a[2 * z.start:2 * (z.start + z.frames)]) > 300, (m, z)
    div, tracks = smf.read(members["T.mid"].read_bytes())
    assert div == 480 and len(tracks) == 11
    ref.wav.unlink(missing_ok=True)
    asyncio.run(d.close())
    # (the ZIP is streamed from the files after the family is closed: they stay; no V2M is left)
    assert all(p.is_file() for p in members.values())
    assert not list((tmp_path / "work" / "v2m").glob("*.v2m"))


@needs_zxtune
def test_a_tune_other_than_the_first_and_a_file_that_isnt_one_get_no_tracks(tmp_path):
    path = _real("female")
    d, ref, _st, _k = _prepared(tmp_path, path, idx=1)
    ref.wav.unlink(missing_ok=True)
    assert d is None
    bad = tmp_path / "bad.v2m"
    bad.write_bytes(b"\0" * 64)

    async def go():
        return await deep_v2m.prepare(_Exp(tmp_path), {}, None, bad, 44100)
    assert asyncio.run(go()) is None
    assert deep_v2m.claims(None, ".v2m") and not deep_v2m.claims(None, ".s98")


@needs_zxtune
@pytest.mark.skipif(not hasattr(export_daw, "DEEP_WIRED"), reason="lead wiring")
def test_a_v2m_songs_logic_zip_has_its_channels_notes_and_instruments(app, monkeypatch, tmp_path):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_v2m",))
    path = _real("female")
    tid = app.add(id="trkV2M00001", path=str(path), format="V2M", title="female", artist="Test")
    app.as_("ro1")
    kept = _kept_renders(monkeypatch, tmp_path)
    kits: list = []
    real_kit = deep_v2m.V2MDeep.midi_kit

    async def spy(self, rate):
        kits.append((await real_kit(self, rate), list(self.chans)))
        return kits[-1][0]
    monkeypatch.setattr(deep_v2m.V2MDeep, "midi_kit", spy)
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - female"
    # every channel's audio cut at its notes ("… - Notes.logicx"), then the MIDI tracks with
    # their instruments ("… - Instruments.logicx")
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == ("v2m", "notes", 7, 12)
    assert (st["projects"], st["notes_project"], st["instruments_loaded"]) == (2, True, 12)
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n or f"/{base}.logicx/" in n]
    (kit, chans), = kits
    # (a channel's cuts: its notes' starts — every one a note of a MIDI track of the song)
    all_starts = {t for _n, notes in kit["tracks"] for t, *_r in notes}
    assert all(set(c) <= all_starts for c in kit["cuts"].values()) and any(kit["cuts"].values())
    whole = {n: q for n, q in kept.items() if n[:2].isdigit()}
    assert len(whole) == 7
    # (a voice's notes: those of the MIDI tracks of its channel — "ChNN - …" — independent of
    # the cut list the export made; and that list is exactly their starts)
    def chan_starts(v: int) -> "list[int]":
        pre = f"Ch{chans[v] + 1:02d} - "
        assert any(n.startswith(pre) for n, _x in kit["tracks"]), (pre, [n for n, _x in kit["tracks"]])
        return sorted({t for n, notes in kit["tracks"] if n.startswith(pre) for t, *_r in notes})
    starts = {n: chan_starts(int(n.split(" ", 1)[0]) - 1) for n in whole}
    assert all(kit["cuts"][int(n.split(" ", 1)[0]) - 1] == starts[n] for n in whole)
    ticks = _check_cut(zf, folder, base, whole, starts)
    assert sum(len(t) for t in ticks.values()) > 2000
    regs = [r for r in _project(zf, folder, base)["midi_regions"] if r["notes"]]
    assert len(regs) == 12 and sum(len(r["notes"]) for r in regs) == st["notes"] == 2837
    (pdir, samplers), = _each_project_has_its_instruments(zf, folder, base)
    assert len(samplers) == 12
    assert sum(n.endswith(".exs") for n in names) == 12
    assert f"{folder}/Test - female.mid" in names
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "V2 synthesizer" in about
