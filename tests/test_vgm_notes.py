# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VGM / VGZ's notes read from its register writes (``core/daw/vgm``) and
its Logic Pro project through libgme (``api/export_gme_notes.vgm_timeline``,
``vgm_instruments``): the parser and readers on logs built here, libgme's
time base measured on its own renders, and real files — notes where the
voice's sound starts, keys the sound has, a ZIP with Notes + Instruments."""
from __future__ import annotations

import array
import functools
import gzip
import inspect
import shutil
import statistics
import struct
import textwrap
import time
from pathlib import Path

import pytest

from soniqboom.api import export_daw
from soniqboom.core.daw import midi, s98, vgm

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _each_project_has_its_instruments, _logic_zip, _text

GENESIS = ROOT / "internal" / "testdata" / "game" / "09.vgz"
BBC = (ROOT / "internal" / "format-samples" / "Video Game Music" / "BBC Micro" / "- unknown"
       / "Invaders" / "invaders - highscore.vgz")
DMF = ROOT / "internal" / "format-samples" / "Deflemask" / "DevEd" / "DuckTales2.dmf"
FURNACE = shutil.which("furnace-headless") or "/opt/homebrew/bin/furnace-headless"


def _gme():
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        pytest.skip("no libgme")
    return gme_voices


def _need(p: Path) -> Path:
    if not p.is_file():
        pytest.skip(f"no {p.name}")
    return p


def _render(data: bytes, voice: "int | None", frames: int, lead: int = 0) -> "list[int]":
    """libgme's render of ``data`` (one voice, or all), as the export's stems
    make it: no silence skipped but the lead-in, no fade.  Left + right."""
    gv = _gme()
    r = gv.VoiceRender(data, 0, (1 << 16) - 1 if voice is None else 1 << voice,
                       fade_at_ms=(0, 0), lead_in=lead)
    try:
        a = array.array("h")
        a.frombytes(r.read(frames))
    finally:
        r.close()
    return list(map(int.__add__, a[0::2], a[1::2]))


def _first_sound(a, start: int, end: int, thr: int = 40) -> "int | None":
    return next((i for i in range(max(0, start), min(len(a), end)) if abs(a[i]) > thr), None)


# ── the parser, on VGMs built here ──────────────────────────────────────────

def _fm_patch_writes(ch: int = 0) -> "list[bytes]":
    """An algorithm-7 patch (all four operators carriers, attack 31) on
    YM2612 channel ``ch`` (0-2, port 0)."""
    out = [bytes((0x52, 0xB0 + ch, 0x07)), bytes((0x52, 0xB4 + ch, 0xC0))]
    for o in (0, 4, 8, 12):
        out += [bytes((0x52, b + o + ch, v)) for b, v in
                ((0x30, 0x01), (0x40, 0x00), (0x50, 0x1F), (0x60, 0), (0x70, 0), (0x80, 0xFF))]
    return out


def _tune() -> bytes:
    """A little Mega Drive log: FM 1 plays A4 then C5, the PSG's tone 2 an
    A4 and noise, the DAC two samples (E0 seeks) — and FM 6 keyed while the
    DAC has it (no note)."""
    ev = [(0, x) for x in _fm_patch_writes(0)] + [(0, b"\x52\x2B\x00")]
    ev += [(0, bytes((0x52, 0xA4, 0x24))), (0, bytes((0x52, 0xA0, 0x3A))),     # (A4: block 4, 1082)
           (4410, b"\x52\x28\xF0"), (22050, b"\x52\x28\x00"),
           (22050, bytes((0x52, 0xA4, 0x25))), (22050, bytes((0x52, 0xA0, 0x07))),  # (C5: 1287)
           (26460, b"\x52\x28\xF0"), (44100, b"\x52\x28\x00")]
    # PSG tone 2 (channel index 1) at 440 Hz: period 3579545 / (32 · 440) ≈ 254
    ev += [(0, bytes((0x50, 0x9F | c << 5))) for c in range(4)]
    ev += [(8820, bytes((0x50, 0xA0 | (254 & 15)))), (8820, bytes((0x50, 254 >> 4))),
           (8820, b"\x50\xB0"), (30870, b"\x50\xBF"),
           (35280, b"\x50\xE4"), (35280, b"\x50\xF2"), (39690, b"\x50\xFF")]
    # the DAC: two samples, each played by 8n bytes after an E0 seek (80: no wait)
    ev += [(13230, b"\x52\x2B\x80" + b"\xE0" + struct.pack("<I", 0) + b"\x80" * 50),
           (17640, b"\xE0" + struct.pack("<I", 100) + b"\x80" * 50),
           (17700, bytes((0x52, 0x28, 0xF6))),                  # (FM 6 keyed: the DAC has it)
           (19845, b"\x52\x2B\x00")]
    return vgm.build([(0x0C, 3579545), (0x2C, 7670453)], ev, end=52920,
                     pcm=bytes(range(256)) * 2)


def test_a_vgm_is_read_through_its_loop_and_gzipped():
    raw = _tune()
    v = vgm.read(gzip.compress(raw))
    assert [c.label for c in v.chips] == ["SN76489", "YM2612"] and v.chips[1].kind == s98.OPN2
    assert v.total == 52920 and v.pcm == bytes(range(256)) * 2 and v.blocks == [0]
    ws = list(vgm.writes(v))
    assert ws[-1].sample == 44100 and all(a.sample <= b.sample for a, b in zip(ws, ws[1:]))
    starts = [(w.sample, w.val) for w in ws if w.chip == vgm.DAC]
    assert starts == [(13230, 0), (17640, 100)]
    assert sum(1 for w in vgm.writes(v, dac_bytes=True) if w.reg == 0x2A) == 100
    # a value byte's offset is where the file has it
    w = next(w for w in ws if w.chip == "YM2612" and w.reg == 0x28)
    assert v.raw[w.at] == w.val == 0xF0 and v.raw[w.at - 1] == 0x28
    # a loop: played again from the loop point until asked
    looped = bytearray(raw)
    first = raw.index(b"\x52\x28\xF0")
    struct.pack_into("<I", looped, 0x1C, first - 0x1C)
    struct.pack_into("<I", looped, 0x20, 52920 - 4410)
    v2 = vgm.read(bytes(looped))
    on = [w.sample for w in vgm.writes(v2, until=150000) if w.chip == "YM2612" and w.reg == 0x28
          and w.val == 0xF0]
    # (the loop point is the first key-on: the next pass starts with it, at the end)
    assert on[:5] == [4410, 26460, 52920, 52920 + 22050, 52920 + 48510] and len(on) == 7
    # a loop that adds no time (writes alone after the last wait) is played once more, not forever
    flat = vgm.build([(0x2C, 7670453)], [(0, b"\x52\x28\xF0"), (100, b"\x52\x28\x00")], end=100)
    flat = bytearray(flat)
    struct.pack_into("<I", flat, 0x1C, flat.rindex(b"\x52\x28\x00") - 0x1C)
    ws = list(vgm.writes(vgm.read(bytes(flat)), until=10 ** 6))
    assert [(w.sample, w.val) for w in ws] == [(0, 0xF0), (100, 0), (100, 0)]
    # the SN76489's noise is the header's (1.10+), the Sega PSG's where it gives none
    assert vgm.read(raw).noise == (0x0009, 16)
    bbc = vgm.build([(0x0C, 4000000)], [], end=10, noise=(0x0003, 15))
    assert vgm.read(bbc).noise == (0x0003, 15) and bbc[0x28:0x2B] == b"\x03\x00\x0f"
    # … and a recording of periodic noise is pitched for the tune's shift register
    take = [(60, 127, 0.1, 0.2)]
    p16 = vgm.psg_sampling(4000000, "Periodic noise", 0, take, 0.1)
    p15 = vgm.psg_sampling(4000000, "Periodic noise", 0, take, 0.1, noise=(0x0003, 15))
    want = lambda w: round(4000000 / (32 * 440.0 * 2 ** ((60 - 69) / 12) * w))   # noqa: E731
    for song, w in ((p16, 16), (p15, 15)):
        i = song.index(bytes((0x50, 0x80 | 2 << 5 | want(w) & 15)), 0x100)
        assert song[i + 3] == want(w) >> 4 & 0x3F, w
    assert want(15) != want(16)
    with pytest.raises(ValueError):
        vgm.read(b"Vgx " + bytes(60))


def test_a_vgms_notes_are_its_key_ons_its_psgs_sounds_and_its_dac_samples():
    v = vgm.read(_tune())
    names = ["FM 1", "FM 2", "FM 3", "FM 4", "FM 5", "FM 6", "PCM", "PSG"]
    vc = vgm.gme_channels(v, names)
    assert [len(c) for c in vc] == [1, 1, 1, 1, 1, 1, 1, 4]
    pats: dict = {}
    notes, labels, samples = vgm.notes(v, vc, rate=44100, frames=52920, patches=pats)
    fm1 = notes.ons[0]
    assert [(n.frame, n.note - 1) for n in fm1] == [(4410, 69), (26460, 72)]
    assert labels[fm1[0].inst] == "Patch 01" and fm1[0].vol == 127 and fm1[0].inst in pats
    assert notes.offs[0] == [22050, 44100]
    assert notes.ons[5] == []                                  # (FM 6 while the DAC had it)
    pcm = notes.ons[6]
    assert [(n.frame, labels[n.inst]) for n in pcm] == [(13230, "PCM sample 01"),
                                                         (17640, "PCM sample 02")]
    assert sorted(samples.values()) == [0, 100] and notes.offs[6] == [19845]
    psg = notes.ons[7]
    assert [(n.frame, labels[n.inst], n.note - 1) for n in psg] == [
        (8820, "Tone 2", 69), (35280, "Noise", psg[1].note - 1)]
    assert notes.offs[7] == [30870, 39690]
    # a 48 kHz project and a render that starts 4410 samples in: frames move with it
    later, _l, _s = vgm.notes(v, vc, rate=48000, frames=48000, lead=4410)
    assert [n.frame for n in later.ons[0]] == [0, round(22050 * 48000 / 44100)]
    # the SN76489-only voices: a voice a channel
    sn = vgm.read(vgm.build([(0x0C, 4000000)], [(0, b"\x50\x9F")], end=10))
    assert [len(c) for c in vgm.gme_channels(sn, ["Square 1", "Square 2", "Square 3", "Noise"])] == [1] * 4
    assert vgm.gme_channels(sn, ["DSP 1"]) is None


def test_a_vgm_of_the_older_versions_has_its_fm_clocks_in_the_ym2413s_field():
    raw = bytearray(vgm.build([(0x10, 7670453)], [(0, b"\x52\x28\xF0")], end=10))
    struct.pack_into("<I", raw, 0x08, 0x101)
    struct.pack_into("<I", raw, 0x34, 0)
    old = bytes(raw[:0x40]) + bytes(raw[0x100:])            # (1.01: the data at 0x40)
    v = vgm.read(old)
    assert v.data == 0x40 and {c.name for c in v.chips} == {"YM2413", "YM2612", "YM2151"}


# ── libgme's time base ───────────────────────────────────────────────────────

@pytest.mark.parametrize("chips", [[(0x2C, 7670453)], [(0x2C, 7600489), (0x0C, 3546893)],
                                   [(0x0C, 3579545)], [(0x0C, 4000000)]],
                         ids=["YM2612", "YM2612 + PSG (PAL)", "PSG 3.58 MHz", "PSG 4 MHz"])
def test_libgme_plays_a_vgms_sample_where_gme_speed_says(chips):
    """A note 30 s in lands where ``gme_speed`` puts it (libgme 0.6.5 / 0.6.6
    runs a VGM 0.05 % slow with a YM2612, a PSG-only one by its clock's rounding):
    within 1 ms — where ``speed`` 1 would be 11 … 20 ms out."""
    _gme()
    fm = any(o == 0x2C for o, _c in chips)
    starts = [8820, 30 * 44100]
    ev = ([(0, x) for x in _fm_patch_writes(0)] + [(0, b"\x52\x2B\x00"), (0, b"\x52\xA4\x22"),
                                                    (0, b"\x52\xA0\x69")] if fm else
          [(0, bytes((0x50, 0x9F | c << 5))) for c in range(4)] + [(0, b"\x50\x8E"), (0, b"\x50\x0F")])
    for t in starts:
        ev += ([(t, b"\x52\x28\xF0"), (t + 2000, b"\x52\x28\x00")] if fm else
               [(t, b"\x50\x90"), (t + 2000, b"\x50\x9F")])
    data = vgm.build(chips, ev, end=starts[-1] + 9000)
    speed = vgm.gme_speed(vgm.read(data))
    a = _render(data, None, starts[-1] + 6000)
    for t in starts:
        got = _first_sound(a, t - 2000, t + 4000, thr=200)
        assert got is not None and abs(got - t * speed) <= 44, (t, got, t * speed)
    assert abs(starts[-1] * speed - starts[-1]) > 400          # (the time base matters)


def test_an_instrument_recorded_by_libgme_sounds_its_key_at_its_take():
    """``fm_sampling`` / ``psg_sampling``: each take starts at its second of
    libgme's render (within 1 ms) and sounds its key."""
    _gme()
    from soniqboom.core.daw import audionotes
    v = vgm.read(_tune())
    pats: dict = {}
    notes, _labels, _s = vgm.notes(v, vgm.gme_channels(v, ["FM 1", "FM 2", "FM 3", "FM 4", "FM 5",
                                                             "FM 6", "PCM", "PSG"]),
                                   rate=44100, frames=52920, patches=pats)
    p = pats[notes.ons[0][0].inst]
    chips = [(0x0C, 3579545), (0x2C, 7670453)]
    speed = vgm.gme_speed(v)
    takes = [(57, 127, 0.25, 1.0), (69, 127, 12.0, 1.0), (81, 127, 30.0, 1.0)]
    for song in (vgm.fm_sampling(p, takes, 0.8, chips=chips, speed=speed),
                 vgm.psg_sampling(3579545, "Tone", 1, takes, 0.8, chips=chips, speed=speed)):
        a = _render(song, None, 31 * 44100 + 40000)
        for key, _v, start, hold in takes:
            at = round(start * 44100)
            got = _first_sound(a, at - 2000, at + 4000)
            assert got is not None and abs(got - at) <= 44, (key, got, at)
            r = audionotes.Reader(44100)
            r.feed([float(x) for x in a[at:at + int(0.5 * 44100)]])
            heard, _offs = r.notes()
            assert heard and heard[0].note - 1 == key, (key, [n.note - 1 for n in heard])


# ── real files: notes where libgme's voices sound ───────────────────────────

def _onsets(path: Path, secs: float) -> "dict[str, list[float]]":
    """Per voice: ms from each register note read from silence to the
    voice's first sound in libgme's render (−1 … +60 ms; None: none)."""
    gv = _gme()
    data = path.read_bytes()
    v = vgm.read(data)
    names = gv.voice_names(data)
    lead = gv.lead_in_frames(data)
    frames = int(secs * 44100)
    notes, _labels, _s = vgm.notes(v, vgm.gme_channels(v, names), rate=44100, frames=frames,
                                   lead=lead, speed=vgm.gme_speed(v), streams=False)
    out: "dict[str, list[float]]" = {}
    for x, name in enumerate(names):
        if not notes.ons[x]:
            continue
        a = _render(data, x, frames, lead)
        got = []
        for n in notes.ons[x]:
            # (quiet from 10 ms to 1 ms before it: a note from silence)
            pre = a[max(0, n.frame - 441):max(0, n.frame - 44)]
            if not pre or max(map(abs, pre)) > 40:
                continue
            j = _first_sound(a, n.frame - 44, n.frame + 2646)
            got.append(None if j is None else (j - n.frame) / 44.1)
        out[name] = got
    return out


def test_a_mega_drive_vgms_notes_are_where_its_voices_sound():
    """09.vgz (YM2612 + DAC drums), 80 s — through its loop: of the notes
    read from silence 90 % have their sound within −1 … +8 ms (FM's attack:
    a few ms), the medians within 4 ms — measured 2026-12-06 (180 s): FM
    medians +1.6 … +3.2 ms, PCM +0.2 ms."""
    got = _onsets(_need(GENESIS), 80)
    assert set(got) == {"FM 1", "FM 2", "FM 3", "FM 4", "FM 5", "FM 6", "PCM"}
    for name, got_ms in got.items():
        ms = [m for m in got_ms if m is not None]
        # (a note whose sound never passes −58 dBFS: one of FM 6's, 41.3 s in)
        assert ms and len(ms) >= 0.95 * len(got_ms), (name, got_ms)
        assert abs(statistics.median(ms)) <= 4.0, (name, statistics.median(ms))
        inside = [m for m in ms if -1.0 <= m <= 8.0]
        assert len(inside) >= 0.9 * len(ms), (name, sorted(ms))


def test_a_bbc_micro_vgms_notes_are_its_squares_own():
    """An SN76489-only VGM (4 MHz, a lead-in libgme skips): the three
    squares' notes are at the pitch each voice sounds, where it sounds."""
    from soniqboom.core.daw import audionotes
    gv = _gme()
    data = _need(BBC).read_bytes()
    v = vgm.read(data)
    names = gv.voice_names(data)
    lead = gv.lead_in_frames(data)
    assert lead == 32768 and names == ["Square 1", "Square 2", "Square 3", "Noise"]
    frames = 5 * 44100
    notes, labels, _s = vgm.notes(v, vgm.gme_channels(v, names), rate=44100, frames=frames,
                                  lead=lead, speed=vgm.gme_speed(v))
    assert [len(o) for o in notes.ons] == [16, 16, 16, 0] and set(labels) == {"Tone"}
    for x in range(3):
        a = _render(data, x, frames, lead)
        r = audionotes.Reader(44100)
        r.feed([float(s) for s in a])
        heard, _offs = r.notes(frames=frames)
        pairs = [(n, min(heard, key=lambda h: abs(h.frame - n.frame))) for n in notes.ons[x]]
        close = [(n, h) for n, h in pairs if abs(h.frame - n.frame) <= 0.01 * 44100]
        assert len(close) >= 15, (x, [(n.frame, h.frame) for n, h in pairs])
        assert all(h.note == n.note for n, h in close), [(n.note, h.note) for n, h in close]


def _furnace_vgm(tmp: Path, direct: bool) -> Path:
    if not Path(FURNACE).is_file() or not DMF.is_file():
        pytest.skip("no furnace-headless / DMF")
    import subprocess
    out = tmp / ("dt2-direct.vgm" if direct else "dt2.vgm")
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "PATH": "/usr/bin:/bin"}
    subprocess.run([FURNACE, "-loglevel", "error", "-loops", "0", *(["-direct"] if direct else []),
                    "-vgmout", str(out), str(DMF)], env=env, capture_output=True, timeout=120,
                   check=False)
    if not out.is_file():
        pytest.skip("furnace wrote no VGM")
    return out


def test_a_furnace_vgms_fm_notes_are_its_own_and_its_dac_stream_is_no_note(tmp_path):
    """DuckTales 2 (DefleMask) written as a VGM by Furnace: FM 1-3 at the
    pitch they sound (FM 3's bass patch an octave under its frequency, as the
    S98 reader keys an FM note: the instrument recorded at that key sounds
    so too); its DAC samples are DAC streams, which libgme 0.6.5 / 0.6.6
    doesn't play — no PCM note."""
    gv = _gme()
    path = _furnace_vgm(tmp_path, direct=False)
    data = path.read_bytes()
    v = vgm.read(data)
    names = gv.voice_names(data)
    frames = 30 * 44100
    notes, labels, _s = vgm.notes(v, vgm.gme_channels(v, names), rate=44100, frames=frames,
                                  speed=vgm.gme_speed(v), streams=False)
    assert [bool(o) for o in notes.ons] == [True, True, True, False, False, False, False, False]
    with_streams, _l, _s = vgm.notes(v, vgm.gme_channels(v, names), rate=44100, frames=frames,
                                     speed=vgm.gme_speed(v))
    assert with_streams.ons[6]                                     # (libvgm would play them)
    ms = _onsets(path, 30)
    assert ms["FM 1"] and abs(statistics.median(ms["FM 1"])) <= 2.0 and None not in ms["FM 1"]


# ── the Logic Pro project of a VGM ───────────────────────────────────────────

_ANCHOR_A = ("        elif fam == \"adlib\":\n"
             "            tl = await _opl_timeline(exp, ref, rate, files[0].frames)\n")
_PATCH_A = ("        elif fam == \"gme\":\n"
            "            # (a VGM's notes read from its register writes: ``export_gme_notes``)\n"
            "            from soniqboom.api import export_gme_notes\n"
            "            tl = await _deep_part(exp, \"VGM notes\", export_gme_notes.vgm_timeline(\n"
            "                exp, ref, rate, files, index))\n")
_ANCHOR_B = ("    elif k is not None and tl and tl.get(\"fm\") and deep is not None:\n"
             "        # (a family that records its tune's own instruments, as the AdLib\n"
             "        # path does: ``Deep.instruments``)\n"
             "        opl_made = await _deep_part(exp, f\"{deep.key} instruments\", "
             "deep.instruments(tl, k, stopped))\n")
_PATCH_B = ("    elif k is not None and tl and tl.get(\"fm\") and (deep is not None or tl.get(\"record\")):\n"
            "        # (a family that records its tune's own instruments, as the AdLib\n"
            "        # path does: ``Deep.instruments`` — or the timeline's own ``record``: a VGM's)\n"
            "        rec = tl[\"record\"] if tl.get(\"record\") else deep.instruments\n"
            "        opl_made = await _deep_part(exp, f\"{fam} instruments\", rec(tl, k, stopped))\n")


def patched_make_logic(monkeypatch) -> None:
    """``export_daw._make_logic`` with the VGM's register notes wired in —
    the lead's patch (``notes/lx6-vgm.md``), applied here until it lands."""
    src = textwrap.dedent(inspect.getsource(export_daw._make_logic))
    if "vgm_timeline" in src:
        return
    if _ANCHOR_A not in src or _ANCHOR_B not in src:
        pytest.skip("export_daw._make_logic changed: the patch's anchors are gone")
    src = src.replace(_ANCHOR_A, _ANCHOR_A + _PATCH_A).replace(_ANCHOR_B, _PATCH_B)
    ns = dict(vars(export_daw))
    exec(compile(src, export_daw.__file__, "exec"), ns)      # noqa: S102 — our own source
    monkeypatch.setattr(export_daw, "_make_logic", ns["_make_logic"])


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
def test_a_mega_drive_vgms_logic_zip_has_its_register_notes_and_libgmes_instruments(app, monkeypatch):
    """09.vgz end to end: Notes + Instruments projects, a MIDI track per
    voice × instrument holding the register notes (FM patches, PCM
    samples), every instrument recorded and loaded, the MIDI file of the
    same notes, and About naming libgme's chips as their player."""
    _gme()
    path = _need(GENESIS)
    patched_make_logic(monkeypatch)
    from soniqboom.api import export_gme_notes
    seen: dict = {}
    real = export_gme_notes.vgm_timeline

    real_inst = export_gme_notes.vgm_instruments

    async def spy(exp, ref, rate, files, index):
        t0 = time.monotonic()
        tl = seen["tl"] = await real(exp, ref, rate, files, index)
        seen["read_s"] = time.monotonic() - t0
        seen["pcm"] = {v: files[i].path.read_bytes() for v, i in index.items()}
        tl["record"] = functools.partial(spy_inst, exp)
        return tl

    async def spy_inst(exp, tl, k, stopped):
        t0 = time.monotonic()
        out = await real_inst(exp, tl, k, stopped)
        seen["inst_s"] = time.monotonic() - t0
        return out
    monkeypatch.setattr(export_gme_notes, "vgm_timeline", spy)
    t_start = time.monotonic()
    tid = app.add(id="trkVGMNOTE1", path=str(path), format="VGM", title="09", artist="Test")
    app.as_("ro1")
    # (not played first: the export renders the tune and reads its voices — a
    # Mega Drive VGM's per-voice pass outlasts ``_play``'s wait)
    zf, st, folder = _logic_zip(app, tid)
    base = folder[:-len(" - LogicPro")]
    tl = seen["tl"]
    assert tl is not None and tl["fm"] == "libgme's SN76489 and YM2612" and not tl.get("sound_voices")
    assert (st["family"], st["layout"]) == ("gme", "notes"), st
    projects = sorted({n[len(folder) + 1:].split("/", 1)[0] for n in zf.namelist() if ".logicx/" in n})
    assert projects == [f"{base} - Instruments.logicx", f"{base} - Notes.logicx"], projects
    notes = tl["notes"]
    labels = tl["inst_labels"]
    used = {labels[n.inst] for ons in notes.ons for n in ons}
    assert {lab for lab in used if lab.startswith("PCM sample")} and len(used) >= 8, used
    # every instrument the notes use was made and loaded (none missing)
    assert not tl.get("opl_missing"), tl.get("opl_missing")
    per = _each_project_has_its_instruments(zf, folder, base)
    assert st["instruments_loaded"] == st["midi_tracks"] == sum(len(n) for _p, n in per)
    exs_names = {n.rsplit("/", 1)[1][:-4] for n in zf.namelist() if n.endswith(".exs")}
    assert exs_names == used, (exs_names ^ used)
    # the MIDI file: the register notes, a track per voice × instrument
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] >= 0.95 * sum(map(len, notes.ons))
    assert any(p.startswith("FM 1 - Patch") for p, _n in mf["parts"]), [p for p, _n in mf["parts"]]
    # a note is where its voice sounds in the stem the project holds
    rate = 44100 if st.get("rate") in (None, 44100) else st["rate"]
    for x in range(6):
        pcm = seen["pcm"].get(x)
        if pcm is None:
            continue
        off = pcm.index(b"data") + 8
        vals = array.array("h")
        vals.frombytes(pcm[off:off + (len(pcm) - off) // 4 * 4])
        left = vals[0::2]
        checked = 0
        for n in notes.ons[x][:80]:
            pre = left[max(0, n.frame - int(0.010 * rate)):max(0, n.frame - 10)]
            if pre and max(map(abs, pre)) == 0:
                j = _first_sound(left, n.frame - 10, n.frame + int(0.010 * rate), thr=0)
                assert j is not None, (x, n)
                checked += 1
        assert checked or not notes.ons[x]
    about = " ".join(_text(zf, f"{folder}/About these files.txt", width=False).split())
    assert "libgme's SN76489 and YM2612" in about and f"{base} - Notes.logicx" in about
    print(f"VGM 09: {projects}; {st['audio_tracks']} audio tracks, {st['midi_tracks']} MIDI tracks, "
          f"{st['notes']} notes, {st['instruments_loaded']} instruments loaded; notes read in "
          f"{seen['read_s']:.1f} s, instruments recorded in {seen.get('inst_s', 0):.1f} s, export "
          f"{time.monotonic() - t_start:.0f} s, ZIP {st['size'] / 2**20:.1f} MB")


class _Exp:
    """What ``vgm_timeline`` / ``vgm_instruments`` read of an export."""

    def __init__(self, path: Path, work: Path, names: "list[str]") -> None:
        self.id, self.track_id, self.idx, self.wire = "test", "trkVGMFAKE", 0, None
        self.src = {"src": path}
        self.work = work
        self.names = names


def _stems(data: bytes, names: "list[str]", frames: int, folder: Path):
    """libgme's voices as the export's PCM files (44.1 kHz): ``(files,
    index)`` — the silent voices left out."""
    from soniqboom.api import export_gme_notes
    from soniqboom.core.daw import logic
    gv = _gme()
    files, index = [], {}
    for x, _n in enumerate(names):
        r = gv.VoiceRender(data, 0, 1 << x, fade_at_ms=(0, 0), lead_in=gv.lead_in_frames(data))
        pcm = r.read(frames)
        r.close()
        if not pcm.strip(b"\0"):
            continue
        p = folder / f"v{x}.wav"
        p.write_bytes(export_gme_notes._wav_head(frames, 44100, 2) + pcm)
        index[x] = len(files)
        files.append(logic.AudioFile(p.name, p, frames, 44100, 16, 2))
    return files, index


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
async def test_a_voice_whose_writes_give_no_note_has_its_notes_read_from_its_sound(tmp_path):
    """DuckTales 2 written by Furnace in its "direct" mode: the DAC fed byte
    by byte, no sample start marked — the PCM voice's notes are read from
    its sound ("PCM tone" / "PCM noise", cut from its render), the FM voices'
    from their writes; every instrument the notes use is made: the FM
    patches recorded by libgme, the PCM's cut from its voice."""
    from soniqboom.api import export_gme_notes
    from soniqboom.core.daw import exs
    gv = _gme()
    path = _furnace_vgm(tmp_path, direct=True)
    data = path.read_bytes()
    names = gv.voice_names(data)
    work = tmp_path / "work"
    work.mkdir()
    frames = 20 * 44100
    files, index = _stems(data, names, frames, work)
    assert sorted(index) == [0, 1, 2, 6]                      # (FM 1-3, PCM)
    exp = _Exp(path, work, names)
    tl = await export_gme_notes.vgm_timeline(exp, None, 44100, files, index)
    assert tl is not None and tl["sound_voices"] == ["PCM"] and tl["fm"] == "libgme's SN76489 and YM2612"
    labels, notes = tl["inst_labels"], tl["notes"]
    assert {labels[n.inst] for n in notes.ons[6]} <= {"PCM tone", "PCM noise"} and len(notes.ons[6]) >= 20
    assert all(labels[n.inst].startswith("Patch") for x in (0, 1, 2) for n in notes.ons[x])
    assert all(1 <= n.vol <= 127 for ons in notes.ons for n in ons)
    t0 = time.monotonic()
    made = await export_gme_notes.vgm_instruments(exp, tl, None, lambda: False)
    took = time.monotonic() - t0
    used = sorted({labels[n.inst] for ons in notes.ons for n in ons})
    assert not tl["opl_missing"] and sorted(n.rsplit("/", 1)[1][:-4] for n, _p in made
                                            if n.endswith(".exs")) == used
    for name, p in made:
        if name.endswith(".exs"):
            got = exs.read(p.read_bytes())
            assert got["zones"], name
        else:
            assert p.stat().st_size > 44 + 44100 // 10 and p.read_bytes()[44:].strip(b"\0"), name
    print(f"DuckTales 2 (direct): {len(used)} instruments in {took:.1f} s: {used}")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
async def test_a_vgm_whose_instruments_dont_fit_the_recording_time_keeps_them_cut_from_its_voices(
        tmp_path, monkeypatch):
    """Where recording every instrument the notes use would outlast the
    export's recording time, the timeline has no ``fm`` and no ``record``:
    the MIDI tracks' instruments are cut from the voices' own stems (no
    instrument left silent).  With the time, the same tune records them."""
    from soniqboom.api import export_daw, export_gme_notes
    gv = _gme()
    path = _furnace_vgm(tmp_path, direct=True)
    data = path.read_bytes()
    names = gv.voice_names(data)
    work = tmp_path / "work"
    work.mkdir()
    files, index = _stems(data, names, 20 * 44100, work)
    exp = _Exp(path, work, names)
    tl = await export_gme_notes.vgm_timeline(exp, None, 44100, files, index)
    assert tl is not None and tl.get("fm") and tl.get("record")
    need = sum(length for _p, length in tl["vgm"]["plans"].values())
    assert need > 1.0
    monkeypatch.setattr(export_daw, "_GM_SAMPLING_S", need - 0.5)
    tl = await export_gme_notes.vgm_timeline(exp, None, 44100, files, index)
    assert tl is not None and any(tl["notes"].ons)
    assert "fm" not in tl and "record" not in tl and "vgm" not in tl
