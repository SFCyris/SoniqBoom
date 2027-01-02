# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Game Boy Advance GSF rips of MusicPlayer2000 songs in a Logic Pro project
(``core/daw/mp2k.py``, ``api/deep_gsf.py`` — an ``export_deep`` family): the
rip read and written back as one GSF, the song found, its tracks run as the
engine runs them, a voice alone (other tracks' volume 0, the PSG channels it
doesn't play switched off), the instruments made from the ROM, the MIDI file
in the engine's real tempo, and on the real rips the voices against the
play's render and the Logic ZIP."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
import zlib
from pathlib import Path

import pytest

from soniqboom.api import deep_gsf, export_audio as ex, export_deep
from soniqboom.core.daw import exs, mp2k, smf
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _each_project_has_its_instruments, _logic_zip, _project, _text

NIGHTS = (ROOT / "internal" / "format-samples" / "Gameboy Sound Format" / "- unknown"
          / "Nights Into Dreams" / "dreams dreams.gsf")
ZAPPER = ROOT / "internal" / "testdata" / "psf" / "gsf"
ZXTUNE = shutil.which("zxtune123")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")


def _need(p: Path) -> Path:
    if not p.exists():
        pytest.skip(f"no {p.name}")
    return p


# ── a synthetic rip ─────────────────────────────────────────────────────────────

def _gsf(entry: int, addr: int, body: bytes, tags: str = "") -> bytes:
    prog = zlib.compress(struct.pack("<III", entry, addr, len(body)) + body)
    return (b"PSF\x22" + struct.pack("<III", 0, len(prog), zlib.crc32(prog))
            + prog + (b"[TAG]" + tags.encode() if tags else b""))


EW = mp2k.EWRAM
VG, SMP, SONG, TRK = 0x1000, 0x2000, 0x3000, 0x3100


def _image(tracks: "list[bytes]", voices: "dict[int, bytes]", extra: "dict[int, bytes]" = None):
    """A multiboot image (EWRAM): a voicegroup at ``VG`` (``voices``:
    program → 12-byte entry), a sample at ``SMP``, the song at ``SONG`` and
    its tracks from ``TRK``."""
    d = bytearray(0x4000)
    for prog, e in voices.items():
        d[VG + 12 * prog:VG + 12 * prog + 12] = e
    d[SMP:SMP + 16] = struct.pack("<HHIII", 0, 0x4000, 13379 * 1024, 2, 6)
    d[SMP + 16:SMP + 22] = bytes([0, 64, 127, 0x80, 0xC0, 0xFF])
    at = TRK
    ptrs = []
    for t in tracks:
        d[at:at + len(t)] = t
        ptrs.append(EW + at)
        at += (len(t) + 3) & ~3
    d[SONG:SONG + 8] = bytes([len(tracks), 0, 0, 0]) + struct.pack("<I", EW + VG)
    for i, p in enumerate(ptrs):
        struct.pack_into("<I", d, SONG + 8 + 4 * i, p)
    for o, b in (extra or {}).items():
        d[o:o + len(b)] = b
    return mp2k.Image(d, EW, [("title", "t")], [])


def _ds(key: int = 60, typ: int = mp2k.DS) -> bytes:
    return bytes([typ, key, 0, 0]) + struct.pack("<I", EW + SMP) + bytes([255, 0, 255, 0])


def _sq(ch: int = mp2k.SQ1, duty: int = 2) -> bytes:
    return bytes([ch, 60, 0, 0]) + struct.pack("<I", duty) + bytes([0, 0, 15, 0])


T, V, VO = mp2k.TEMPO, mp2k.VOICE, mp2k.VOL
N24 = 0xCF + 24              # N24: a note held 24 ticks
W12 = 0x80 + 12


def _track(prog: int, vol: int, *body: int, tempo: bool = False) -> bytes:
    head = [T, 75] if tempo else []                  # (TEMPO 75: a tick a video frame)
    return bytes(head + [V, prog, VO, vol] + list(body) + [mp2k.FINE])


# ── the rip ─────────────────────────────────────────────────────────────────────

def test_a_minigsf_loads_over_its_library_and_is_written_back_as_one_gsf():
    lib = _gsf(0x08000000, 0x08000000, bytes(range(256)) * 4, "_lib=\ntitle=lib")
    lib2 = _gsf(0x08000000, 0x08000200, b"\xAA" * 4)
    mini = _gsf(0, 0x08000010, b"\x07\x00\x00\x00", "_lib=Lib.gsflib\n_lib2=two.gsflib\ntitle=Song\nlength=1:00")
    got = {}

    def read(name):
        got.setdefault("names", []).append(name)
        return {"Lib.gsflib": lib, "two.gsflib": lib2}[name]
    img = mp2k.load(mini, read)
    assert got["names"] == ["Lib.gsflib", "two.gsflib"] and img.libs == 2
    # (_lib first, then the file's own program, then _lib2 over both)
    assert img.data[0x10:0x14] == b"\x07\x00\x00\x00" and img.data[0x200:0x204] == b"\xAA" * 4
    assert img.data[0x14] == 0x14 and img.entry == 0x08000000 and img.base == mp2k.ROM
    assert img.own == [(0x08000010, b"\x07\x00\x00\x00")]
    one = mp2k.standalone(img)
    prog, text = mp2k.psf_parts(one)
    assert "_lib" not in text and "title=Song" in text and "length=1:00" in text
    assert struct.unpack_from("<III", prog) == (0x08000000, 0x08000000, len(img.data))
    assert prog[12:] == bytes(img.data)
    with pytest.raises(ValueError):
        mp2k.psf_parts(b"PSF\x01" + bytes(12))
    prog = zlib.compress(bytes(range(256)) * 64)
    cut = prog[:-30]
    with pytest.raises(ValueError):                      # (a cut-off program)
        mp2k.psf_parts(b"PSF\x22" + struct.pack("<III", 0, len(cut), zlib.crc32(cut)) + cut)
    deep = _gsf(0, 0x08000000, b"x", "_lib=self.gsflib")
    with pytest.raises(ValueError):
        mp2k.load(deep, lambda n: deep)                  # (a library naming itself: too deep)


def test_the_libraries_are_found_as_the_play_finds_them(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "A.GSFLIB").write_bytes(b"one")
    (tmp_path / "b.gsflib").write_bytes(b"two")
    read = deep_gsf._libs(tmp_path)
    assert read("sub\\a.gsflib") == b"one" and read("b.GSFLIB") == b"two"
    assert read("other/b.gsflib") == b"two"               # (a file of that name beside the rip)
    with pytest.raises(OSError):
        read("../b.gsflib.missing")


def test_the_song_is_picked_by_the_header_or_the_song_table_the_minigsf_names():
    trk = _track(0, 100, 60, 100, W12)
    img = _image([trk], {0: _ds()})
    s = mp2k.pick(img)                                   # (no library: the image's one song)
    assert s is not None and s.addr == EW + SONG and s.tracks == [EW + TRK] and s.voicegroup == EW + VG
    # a ROM with m4aSongNumStart: its song table; the minigsf writes a song number
    rom = bytearray(0x8000)
    rom[0x100:0x100 + len(mp2k.SELECT_SONG)] = mp2k.SELECT_SONG
    struct.pack_into("<I", rom, 0x100 + 40, 0x08000400)
    struct.pack_into("<II", rom, 0x400, 0x08005000, 0)        # song 0: none
    struct.pack_into("<II", rom, 0x408, 0x08006000, 0)        # song 1
    rom[0x6000:0x6008] = bytes([1, 0, 0, 0]) + struct.pack("<I", 0x08007000)
    struct.pack_into("<I", rom, 0x6008, 0x08006100)
    rom[0x6100:0x6100 + len(trk)] = trk
    rom[0x7000:0x700C] = bytes([0, 60, 0, 0]) + struct.pack("<I", 0x08007100) + bytes(4)
    rom[0x7100:0x7110] = struct.pack("<HHIII", 0, 0, 13379 * 1024, 0, 4)
    img = mp2k.Image(rom, 0x08000000, [], [(0x080000F0, b"\x01")], libs=1)
    assert mp2k.find_table(img) == 0x400
    # (the code 2-aligned: its literal 42 bytes on)
    odd = bytearray(rom)
    odd[0x100:0x100 + 44] = bytes(44)
    odd[0x202:0x202 + len(mp2k.SELECT_SONG)] = mp2k.SELECT_SONG
    struct.pack_into("<I", odd, 0x202 + 42, 0x08000400)
    assert mp2k.find_table(mp2k.Image(odd, 0x08000000, [], [])) == 0x400 and mp2k.songs(img, 0x400)[:2] == [0x08005000, 0x08006000]
    s = mp2k.pick(img)
    assert s is not None and s.addr == 0x08006000 and s.how == "song 1 of the song table"
    img.own = [(0x080000F0, struct.pack("<I", 0x08006000))]
    assert mp2k.pick(img).how == "the header the rip names"
    img.own = [(0x080000F0, b"\x09")]                     # (no song 9)
    assert mp2k.pick(img) is None


# ── the tracks, played ──────────────────────────────────────────────────────────

def test_the_tracks_run_as_the_engine_runs_them():
    # TEMPO 75 → 150 a frame: a tick a frame.  Notes: N24 key 60 vel 100; running status
    # (a key alone); a PATT into a pattern of one note; TIE … EOT; REPT twice
    pat = TRK + 0x80
    t0 = bytes([T, 75, V, 0, VO, 100, N24, 60, 100, W12, 62, W12,
                mp2k.PATT]) + struct.pack("<I", EW + pat) + bytes([
                mp2k.TIE, 64, 90, 0x80 + 6, mp2k.EOT, 64, W12,
                mp2k.KEYSH, 2, N24, 65, W12, mp2k.FINE])
    img = _image([t0], {0: _ds()}, {pat: bytes([0xCF + 6, 61, 80, 0x80 + 6, mp2k.PEND])})
    s = mp2k.pick(img)
    p = mp2k.play(img, s, 200)
    got = [(n.tick, n.frame, n.key, n.midi, n.velocity, n.length, n.tie) for n in p.notes]
    assert got == [(0, 0, 60, 60, 100, 24, False), (12, 12, 62, 62, 100, 24, False),
                   (24, 24, 61, 61, 80, 6, False), (30, 30, 64, 64, 90, 6, True),
                   (48, 48, 65, 67, 90, 24, False)]
    assert p.ended and not p.unsupported and p.tick_frames[:3] == [0, 1, 2]
    assert all(n.entry == VG and n.etype == mp2k.DS for n in p.notes)
    # the first tick at the engine's start tempo (150: frame 0, where TEMPO 60 is read); then
    # 120 a frame: four ticks in five frames
    img = _image([bytes([T, 60, V, 0, N24, 60, 100, 0x80 + 8, mp2k.FINE])], {0: _ds()})
    p = mp2k.play(img, mp2k.pick(img), 20)
    assert p.tick_frames[:8] == [0, 2, 3, 4, 5, 7, 8, 9]
    assert mp2k.frame_of_tick(p, 4) == 5.0
    # a GOTO loop runs on; MEMACC isn't followed
    img = _image([bytes([T, 75, V, 0, N24, 60, 100, W12, mp2k.GOTO]) + struct.pack("<I", EW + TRK + 4)],
                 {0: _ds()})
    p = mp2k.play(img, mp2k.pick(img), 100)
    assert len(p.notes) == 9 and not p.ended
    img = _image([bytes([T, 75, mp2k.MEMACC, 0, 0, 0, W12, mp2k.FINE])], {0: _ds()})
    assert mp2k.play(img, mp2k.pick(img), 100).unsupported == "MEMACC"
    # XCMD 0x0C waits its u16 ticks; XCMD 0x00 ends the track; XCMD 0x01 skips its 4 bytes
    img = _image([bytes([T, 75, V, 0, mp2k.XCMD, 0x0C, 10, 0, N24, 60, 100, mp2k.XCMD, 0x01, 1, 2, 3, 4,
                         N24, 61, 100, W12, mp2k.XCMD, 0x00, N24, 62, 100, W12, mp2k.FINE])], {0: _ds()})
    p = mp2k.play(img, mp2k.pick(img), 100)
    assert [(n.tick, n.key) for n in p.notes] == [(10, 60), (10, 61)] and p.ended
    # TIE … EOT ends the newest note held at the key (the engine's channel list), not every one
    img = _image([bytes([T, 75, V, 0, mp2k.TIE, 60, 100, 0x80 + 2, mp2k.TIE, 60, 100, 0x80 + 2,
                         mp2k.EOT, 60, 0x80 + 2, mp2k.EOT, 60, W12, mp2k.FINE])], {0: _ds()})
    p = mp2k.play(img, mp2k.pick(img), 100)
    assert [n.length for n in p.notes] == [6, 2]
    # a pattern called four deep: the engine ends the track
    p4 = TRK + 0x100
    calls = b"".join(bytes([mp2k.PATT]) + struct.pack("<I", EW + p4 + 5 * (i + 1)) for i in range(4))
    img = _image([bytes([T, 75, V, 0, mp2k.PATT]) + struct.pack("<I", EW + p4) + bytes([N24, 70, 100, W12,
                  mp2k.FINE])], {0: _ds()}, {p4: calls + bytes([N24, 60, 100, W12, mp2k.PEND])})
    p = mp2k.play(img, mp2k.pick(img), 100)
    assert p.notes == [] and p.ended


def test_tracks_sharing_a_psg_channel_are_one_voice_and_a_voice_alone_mutes_the_rest():
    tracks = [_track(0, 100, N24, 60, 100, W12, tempo=True),    # 0: a sample
              _track(1, 90, N24, 62, 100, W12),                   # 1: square 1
              _track(1, 80, W12, N24, 64, 100, W12),              # 2: square 1 too
              _track(2, 70, N24, 65, 100, W12),                   # 3: square 2
              _track(0, 60, W12)]                                 # 4: no note
    img = _image(tracks, {0: _ds(), 1: _sq(mp2k.SQ1), 2: _sq(mp2k.SQ2)})
    p = mp2k.play(img, mp2k.pick(img), 200)
    assert mp2k.voices(p) == [[0], [1, 2], [3]]
    assert mp2k.psg_channels(p, [1, 2]) == [1] and mp2k.ds_tracks(p) == {0}
    masks = [0x3800, 0x3801, 0x3802, 0x3803]
    for m in masks:
        img.data[m] = 0x77
    vol = {t: min(p.vols[t]) for t in range(4)}
    d = mp2k.mute(img, p, {1, 2}, masks)
    # the sample track at volume 0; the PSG tracks keep theirs; square 2, wave, noise off the outputs
    assert d[vol[0]] == 0 and d[vol[1]] == 90 and d[vol[2]] == 80 and d[vol[3]] == 70
    assert [d[m] for m in masks] == [0x77, 0, 0, 0]
    d = mp2k.mute(img, p, {0}, masks)
    assert d[vol[0]] == 100 and [d[m] for m in masks] == [0, 0, 0, 0]
    d = mp2k.mute(img, p, set(), masks)
    assert d[vol[0]] == 0 and [d[m] for m in masks] == [0, 0, 0, 0]
    assert mp2k.mute(img, p, {0}, None) is None           # (PSG to switch off, and no masks)
    # a VOL the kept track runs that a muted one runs too (a shared pattern): no voice alone
    p.vols[0] |= {vol[3]}
    p.vols[3] = {vol[3]}
    p.notes.append(mp2k.Note(3, 0, 0, 60, 0, 100, 0, 24, entry=VG, etype=mp2k.DS))
    assert mp2k.mute(img, p, {0}, masks) is None


def test_the_pan_masks_are_the_engines_psg_set_up():
    # movs r1,#0x11; strb r1,[r4,#n] … movs r0,#0x22; strb r0,[..] … 0x44 … 0x88
    code = bytes([0x11, 0x21, 0x21, 0x70, 0, 0, 0x22, 0x20, 0x20, 0x70, 0x44, 0x22, 0x22, 0x71,
                  0x88, 0x23, 0x23, 0x72])
    img = mp2k.Image(bytearray(64) + bytearray(code) + bytearray(64), EW, [], [])
    assert mp2k.pan_masks(img) == [64, 70, 74, 78]
    assert [img.data[o] for o in mp2k.pan_masks(img)] == [0x11, 0x22, 0x44, 0x88]
    bad = bytearray(img.data)
    bad[64 + 3] = 0x00                                    # (no strb after the movs)
    assert mp2k.pan_masks(mp2k.Image(bad, EW, [], [])) is None
    twice = mp2k.Image(bytearray(code) + bytearray(8) + bytearray(code), EW, [], [])
    assert mp2k.pan_masks(twice) is None                  # (not found exactly once)
    # (a spurious odd-offset 0x11 just before it doesn't hide the real one)
    lead = mp2k.Image(bytearray(61) + bytearray([0x11, 0x21, 0]) + bytearray(code) + bytearray(64), EW,
                      [], [])
    assert mp2k.pan_masks(lead) == [64, 70, 74, 78]


# ── the instruments ─────────────────────────────────────────────────────────────

def test_a_keysplit_and_a_drum_kit_are_zones_with_their_samples_roots():
    sub = 0x1800
    table = 0x1C00
    voices = {0: _ds(), 1: bytes([mp2k.KEYSPLIT, 60, 0, 0]) + struct.pack("<II", EW + sub, EW + table),
              2: bytes([mp2k.DRUMS, 60, 0, 0]) + struct.pack("<I", EW + sub) + bytes(4)}
    img = _image([_track(0, 100, W12, tempo=True)], voices)
    img.data[sub:sub + 12] = _ds(60)
    img.data[sub + 12:sub + 24] = _sq()
    img.data[sub + 12 * 36:sub + 12 * 37] = _ds(72)                       # (a drum a key up)
    img.data[sub + 12 * 38:sub + 12 * 39] = _ds(50, mp2k.DS | mp2k.FIXED)
    img.data[sub + 12 * 40:sub + 12 * 41] = bytes([mp2k.SQ1, 72, 0, 0]) + bytes(8)   # (a PSG drum)
    img.data[table:table + 128] = bytes([0] * 64 + [1] * 64)
    ks = mp2k.instrument(img, EW + VG, 1)
    assert [(z.lo, z.hi, z.root, z.psg is not None) for z in ks] == [(0, 63, 60, False), (64, 127, 60, True)]
    kit = {z.lo: z for z in mp2k.instrument(img, EW + VG, 2)}
    # (a drum sounds its entry's key: key 36 plays the sample a 12th up → root 24; the PSG drum
    # at key 40 sounds key 72 → root 28; a fixed one plays at its own rate → root its key)
    assert kit[36].root == 36 - 12 and kit[38].root == 38 and kit[38].fixed
    assert kit[40].psg is not None and kit[40].root == 40 - 12
    plain, = mp2k.instrument(img, EW + VG, 0)
    s = plain.sample
    assert (plain.lo, plain.hi, plain.root) == (0, 127, 60) and s.rate == 13379 and s.loop == 2
    assert mp2k.pcm16(s) == struct.pack("<6h", 0, 64 * 256, 127 * 256, -128 * 256, -64 * 256, -256)


def _zone_bytes(blob: bytes) -> "list[bytes]":
    out, i = [], 0
    while i + 84 <= len(blob):
        size = struct.unpack_from("<I", blob, i + 4)[0]
        if blob[i + 3] & 0x7F == 1:
            out.append(blob[i + 84:i + 84 + size])
        i += 84 + size
    return out


def test_an_instrument_is_the_roms_samples_bit_for_bit_with_their_loops_and_pitch():
    sub = 0x1800
    voices = {2: bytes([mp2k.DRUMS, 60, 0, 0]) + struct.pack("<I", EW + sub) + bytes(4), 0: _ds()}
    img = _image([_track(0, 100, W12, tempo=True)], voices)
    smp2 = 0x2400                                        # a second sample, 8000 Hz, no loop
    img.data[smp2:smp2 + 16] = struct.pack("<HHIII", 0, 0, 8000 * 1024, 0, 4)
    img.data[smp2 + 16:smp2 + 20] = bytes([1, 2, 3, 4])
    img.data[sub + 12 * 36:sub + 12 * 37] = _ds(60)
    img.data[sub + 12 * 40:sub + 12 * 41] = bytes([mp2k.DS, 64, 0, 0]) + struct.pack("<I", EW + smp2) + bytes(4)
    blob, wav, n = deep_gsf.instrument_files(img, EW + VG, 2, "Kit", {36, 40})
    got = exs.read(blob)
    smp, = got["samples"]
    assert n == 2 and got["name"] == "Kit" and smp.rate == 13379 and smp.name == "Kit.wav"
    assert smp.frames == 10 and wav[44:] == struct.pack("<10h", *(
        [0, 64 * 256, 127 * 256, -128 * 256, -64 * 256, -256] + [256, 512, 768, 1024]))
    z36, z40 = got["zones"]
    assert (z36.key, z36.start, z36.frames, z36.one_shot) == (36, 0, 6, False)
    # the 8000 Hz drum on a 13379 Hz file, played at its entry's key (64, 4 up): root
    # 40 − 4 + 12·log2(13379 / 8000) = 44.904… → 45, 9.6 cents sharp
    want = 40 - 4 + 12 * math.log2(13379 / 8000)
    c36, c40 = _zone_bytes(blob)
    fine = struct.unpack("b", c40[2:3])[0]
    assert z40.key == round(want) == 45 and fine == round((45 - want) * 100) == 10
    assert (z40.start, z40.frames) == (6, 4)
    # the looped sample: loop from its frame 2 to its end, loop on; the other none
    assert struct.unpack_from("<II", c36, 20) == (2, 6) and c36[33] & 1
    assert not c40[33] & 1


def test_the_psg_voices_are_made():
    img = _image([_track(0, 100, W12, tempo=True)], {0: _ds()})
    sq = mp2k.psg_wave(img, mp2k.Voice(mp2k.SQ1, 60, 0, 0, 1, 0, 0, 15, 0))
    a = array.array("h")
    a.frombytes(sq.pcm)
    assert sq.rate == 64 * 440 and sq.root == 69 and len(a) % 64 == 0
    assert sum(1 for x in a[:64] if x > 0) == 16                       # (25 % duty)
    img.data[0x3E00:0x3E10] = bytes([0x0F] + [0] * 15)
    wv = mp2k.psg_wave(img, mp2k.Voice(mp2k.WAVE, 60, 0, 0, EW + 0x3E00, 0, 0, 15, 0))
    a = array.array("h")
    a.frombytes(wv.pcm)
    assert wv.root == 81 and a[0] == a[1] < 0 and a[2] == a[3] > 0     # (high nibble first, ×2)
    nz = mp2k.psg_wave(img, mp2k.Voice(mp2k.NOISE, 60, 0, 0, 1, 0, 0, 15, 0))
    a = array.array("h")
    a.frombytes(nz.pcm)
    assert len(set(a[i:i + 127].tobytes() == a[127 + i:254 + i].tobytes() for i in range(0, 1000, 127))) == 1


def test_the_midi_file_starts_in_the_engines_own_tempo():
    img = _image([bytes([V, 0, mp2k.BENDR, 12, N24, 60, 100, W12, T, 60, N24, 62, 100, W12, mp2k.FINE])],
                 {0: _ds()})
    s = mp2k.pick(img)
    p = mp2k.play(img, s, 100)
    _div, trks = smf.read(smf.write(mp2k.PPQ, deep_gsf.midi_tracks(img, p, s)))
    tempos = [(e[0], int.from_bytes(e[3], "big")) for e in trks[0] if e[1] == 0xFF and e[2] == 0x51]
    # (150 a frame until TEMPO 60 at tick 12: 120 a frame)
    assert tempos == [(0, round(60e6 / (150 * mp2k.VBLANK_HZ / 60))),
                      (12, round(60e6 / (120 * mp2k.VBLANK_HZ / 60)))]
    assert [(0, 0xB0, bytes([101, 0])), (0, 0xB0, bytes([100, 0])), (0, 0xB0, bytes([6, 12]))] == [
        e for e in trks[1] if e[1] == 0xB0 and e[2][0] in (101, 100, 6)]


def test_the_midi_file_is_in_the_engines_real_tempo():
    tracks = [_track(0, 100, mp2k.PAN, 40, N24, 60, 100, W12, tempo=True)]
    img = _image(tracks, {0: _ds()})
    s = mp2k.pick(img)
    p = mp2k.play(img, s, 100)
    div, trks = smf.read(smf.write(mp2k.PPQ, deep_gsf.midi_tracks(img, p, s)))
    assert div == 24 and len(trks) == 2
    tempo = next(e for e in trks[0] if e[1] == 0xFF and e[2] == 0x51)
    us = int.from_bytes(tempo[3], "big")
    # TEMPO 75 is 150 BPM of 60 frames a second; the GBA's 59.73 make it 149.32
    assert us == round(60e6 / (150 * mp2k.VBLANK_HZ / 60)) and 401_800 < us < 401_900
    evs = trks[1]
    assert (0, 0xC0, b"\x00") in evs and (0, 0xB0, bytes([7, 100])) in evs and (0, 0xB0, bytes([10, 40])) in evs
    assert (0, 0x90, bytes([60, 100])) in evs and (24, 0x80, bytes([60, 0])) in evs


def test_the_measure_of_the_voices_against_the_mix():
    mix = array.array("h", [((i * 37) % 2001) - 1000 for i in range(44100 * 4)])
    base = array.array("h", [0] * len(mix))
    base[10] = 500
    a = array.array("h", [x // 2 for x in mix])
    b = array.array("h", [x - y for x, y in zip(mix, a)])
    b[10] -= 500
    db, worst = deep_gsf._measure(mix, base, [a, b], 2)
    assert db == -200.0 and worst == -200.0                 # (exactly the mix minus the base)
    c = array.array("h", [x + (3 if i % 2 else -3) for i, x in enumerate(b)])
    db, worst = deep_gsf._measure(mix, base, [a, c], 2)
    assert -46 < db < -44 and -46 < worst < -44
    st = array.array("h", [0] * 100 + [5, 0, 7])
    assert deep_gsf._onset(st) == 100 and deep_gsf._onset(array.array("h", [0] * 9)) is None
    assert deep_gsf._last(st) == 102 and deep_gsf._last(array.array("h", [0] * 9)) is None
    deep_gsf._minus(st, array.array("h", [0] * 100 + [5, 0, -32768]))
    assert list(st[100:]) == [0, 0, 32767]


def test_the_note_says_how_close_the_voices_add_up():
    t = deep_gsf.note_text(True, -28.84, -20.2, True, 0.27)
    assert "share one of the Game Boy's PSG channels" in t and "29 dB below it" in t
    assert "worst second 20 dB below" in t and "reverb" in t and "(its first 0.27 s)" in t
    t = deep_gsf.note_text(False, -200.0, -200.0, False, 0.0)
    assert t.endswith("Added together the tracks are the full mix.") and "PSG" not in t


def test_claims():
    assert deep_gsf.claims({}, ".gsf") and deep_gsf.claims({}, ".minigsf")
    assert not deep_gsf.claims({}, ".gsflib") and not deep_gsf.claims({}, ".psf")


# ── the real rips ───────────────────────────────────────────────────────────────

class _Exp:
    def __init__(self, work: Path, files: "list[Path]", idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, [(f"Source/{f.name}", f) for f in files]


def _pcm(p: Path) -> array.array:
    d = p.read_bytes()
    a = array.array("h")
    a.frombytes(d[44:])
    return a


def _prepared(tmp_path: Path, path: Path, *, kit: bool = False):
    from soniqboom.api import stream as _s
    work = tmp_path / "work"
    (work / "in").mkdir(parents=True)
    files = []
    for f in path.parent.iterdir():
        if f == path or f.suffix.lower() == ".gsflib":
            shutil.copyfile(f, work / "in" / f.name)
            files.append(work / "in" / f.name)
    src = work / "in" / path.name

    async def go():
        wav = Path(await _s._render_psf(src))
        ref = ex._Ref(wav, ex._wav_info(wav), 1.0)
        d = await deep_gsf.prepare(_Exp(work, files), {"path": str(path)}, ref, src, 44100)
        stems, mk = {}, None
        if d is not None:
            for v in range(len(d.names)):
                out = work / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems[v] = out
            mk = await d.midi_kit(44100) if kit else None
            await d.close()
        return d, ref, stems, mk
    return asyncio.run(go())


def _played_like_the_render(blob: bytes, wav: bytes, notes, stem: array.array) -> "list[float]":
    """For up to 8 notes of a MIDI track: the correlation of its zone's audio, played as the
    Sampler plays it, with the voice's render (left channel) at the note, the best of a lag
    of −1.4 … +4.5 ms."""
    ins = exs.read(blob)
    smp = ins["samples"][0]
    zb = _zone_bytes(blob)
    pcm = array.array("h")
    pcm.frombytes(wav[44:])
    out = []
    for tick, key, _vel, _ln in notes:
        f = tick * 44100 // 1920
        if f < 100 or 2 * (f + 2000) > len(stem):
            continue
        hit = [(z, c) for z, c in zip(ins["zones"], zb)
               if (z.key if z.lo is None else z.lo) <= key <= (z.key if z.hi is None else z.hi)]
        if not hit:
            continue
        z, c = hit[0]
        rate = smp.rate * 2 ** ((key - z.key) / 12) * 2 ** (struct.unpack("b", c[2:3])[0] / 1200)
        n = int(min(1500, (z.frames - 2) * 44100 / rate))
        if n < 200:
            continue
        y = []
        for t in range(n):
            x = t * rate / 44100
            i = int(x)
            y.append(pcm[z.start + i] + (pcm[z.start + i + 1] - pcm[z.start + i]) * (x - i))
        yy = sum(a * a for a in y)
        best = 0.0
        for lag in range(-60, 200, 2):
            a = stem[2 * (f + lag):2 * (f + lag + n):2]
            aa = sum(q * q for q in a)
            if aa and yy:
                best = max(best, sum(map(lambda p, q: p * q, a, y)) / math.sqrt(aa * yy))
        out.append(best)
        if len(out) >= 8:
            break
    return out


@needs_zxtune
def test_nights_voices_add_up_to_the_plays_render_and_sound_at_their_notes(tmp_path):
    d, ref, stems, kit = _prepared(tmp_path, _need(NIGHTS), kit=True)
    try:
        assert d is not None and d.unit == "voice"
        assert d.names == ["Track 01", "Tracks 02, 13 (Wave)", "Tracks 03, 07 (Square 2)",
                           "Tracks 04, 05, 06, 11, 12 (Square 1)", "Track 08", "Track 09", "Track 10",
                           "Track 14 (Noise)"]
        assert sorted(stems) == list(range(8))
        mix = _pcm(ref.wav)
        pcms = [_pcm(p) for p in stems.values()]
        assert all(len(a) == len(mix) for a in pcms)          # (the render's length, from its start)
        # the start-up click (frames 8276-11868) is in the mix and in no voice
        assert max(abs(x) for x in mix[2 * 8276:2 * 11869]) > 10000
        assert all(not any(a[:2 * 30000]) for a in pcms)
        db, worst = deep_gsf._measure(mix, array.array("h", mix[:2 * 30000]) + array.array(
            "h", bytes(2 * (len(mix) - 2 * 30000))), pcms, 2)
        assert db < -27 and worst < -18, (db, worst)          # (measured: −28.8 dB, worst −20.8)
        assert "29 dB below it" in d.note and "(its first 0.27 s)" in d.note, d.note
        # zxtune's start-up and the engine's lag: a sample 4.3 frames after its note's frame,
        # a PSG note a frame sooner
        assert 0.065 < d.lag[0] < 0.08 and 0.045 < d.lag[1] < 0.06 and d.lag[0] - d.lag[1] > 0.01
        # a voice sounds where its notes are: from silence, within 2 ms of the note's time — but
        # for notes whose sound starts later (measured: a sample whose first 84 bytes are 0, a
        # square of attack 1), and the median 6 samples or less off
        offs = []
        for v, g in enumerate(d.groups):
            a = pcms[v]
            for n in d.play.notes:
                if n.track not in g or n.etype < 0 or not n.velocity:
                    continue
                f = round(d._seconds(n.frame, mp2k.is_psg(n.etype)) * 44100)
                if f < 2205 or f + 4410 > len(a) // 2 or any(a[2 * (f - 2205):2 * (f - 90)]):
                    continue
                after = next((i for i in range(f - 90, f + 4410) if a[2 * i] or a[2 * i + 1]), None)
                offs.append(4410 if after is None else after - f)
        offs.sort()
        near = sum(abs(x) <= 90 for x in offs)
        assert len(offs) >= 500 and near >= 0.9 * len(offs), (len(offs), near)
        assert abs(offs[len(offs) // 2]) <= 6, offs[len(offs) // 2]
        # the MIDI kit: a track per song track and program, an instrument each, the MIDI file
        # (2776 notes in the 172 s the song is run, 2747 start before the render's end)
        assert len(kit["tracks"]) == 14 and kit["notes"] == 2747 and kit["instruments"] == 14
        assert kit["tracks"][0][0] == "Track 01 Drum kit 127"
        assert sum(len(n) for _x, n in kit["tracks"]) == 2747 and kit["own"] and kit["tempo"]
        assert set(kit["cuts"]) == set(range(8)) and all(kit["cuts"].values())
        names = {n for n, _p in kit["extra"]}
        assert "T.mid" in names and all(f"Sampler Instruments/{n}.exs" in names
                                        for n, _x in kit["tracks"])
        div, trks = smf.read(next(p for n, p in kit["extra"] if n == "T.mid").read_bytes())
        assert div == 24 and len(trks) == 15
        assert sum(1 for t in trks[1:] for e in t if e[1] & 0xF0 == 0x90) == 2747
        # the instruments against the render: a note's zone played as the Sampler plays it (its
        # root key, fine tune, the file's rate) is the voice's sound there — measured: samples
        # 0.985-0.992, the made PSG voices 0.97 (median of 8 notes)
        extra = dict(kit["extra"])
        for name, want in (("Track 01 Drum kit 127", 0.95), ("Track 08 Sample 20", 0.95),
                           ("Track 02 Wave 81", 0.9), ("Track 06 Square 1 85", 0.9)):
            notes = dict(kit["tracks"])[name]
            v = next(i for i, g in enumerate(d.groups) if int(name.split()[1]) - 1 in g)
            cs = _played_like_the_render(extra[f"Sampler Instruments/{name}.exs"].read_bytes(),
                                         extra[f"Sampler Instruments/Samples/{name}.wav"].read_bytes(),
                                         notes, pcms[v])
            assert len(cs) >= 5 and sorted(cs)[len(cs) // 2] >= want, (name, cs)
    finally:
        ref.wav.unlink(missing_ok=True)


@needs_zxtune
def test_a_rip_without_a_fade_tag_renders_to_its_length_and_its_voices_line_up(tmp_path):
    # (Nights with "length=0:30" and no fade: zxtune plays it to its length, and writes a tag
    # chunk after the audio)
    img = mp2k.load(_need(NIGHTS).read_bytes(), None)
    folder = tmp_path / "rip"
    folder.mkdir()
    short = folder / "short.gsf"
    short.write_bytes(mp2k.standalone(img, tags=[("length", "0:30"), ("title", "short")]))
    d, ref, stems, _k = _prepared(tmp_path, short)
    try:
        assert d is not None and len(stems) >= 5
        raw = ref.wav.read_bytes()
        assert b"LIST" in raw[-200:]                               # (the tag chunk after the audio)
        assert "(its first 0.27 s)" in d.note and "dB below it" in d.note, d.note
        _h, mix, _t = deep_gsf._read_pcm(ref.wav)
        assert len(mix) == 2 * ref.frames and 29 * 44100 < ref.frames < 31 * 44100
        for p in stems.values():
            _h, a, tail = deep_gsf._read_pcm(p)
            assert len(a) == len(mix) and tail == raw[44 + 4 * ref.frames:]
    finally:
        ref.wav.unlink(missing_ok=True)


@needs_zxtune
def test_a_track_left_unmuted_is_no_voice_lost_but_no_voices(tmp_path, monkeypatch):
    # (were track 8 never muted — a voice type this doesn't read — it would sound in the rip
    # with every voice muted, and be taken out of every voice and the measure alike)
    real = mp2k.ds_tracks
    monkeypatch.setattr(mp2k, "ds_tracks", lambda p: real(p) - {7})
    d, ref, stems, _k = _prepared(tmp_path, _need(NIGHTS))
    ref.wav.unlink(missing_ok=True)
    assert d is None and not stems


@needs_zxtune
def test_a_rip_rewritten_as_one_gsf_renders_as_the_play_does(tmp_path):
    import subprocess
    lib = deep_gsf._libs(_need(ZAPPER))
    for name in ("01 Main Menu.minigsf", "16 Level Failed.minigsf"):
        img = mp2k.load((ZAPPER / name).read_bytes(), lib)
        assert img.libs == 1 and mp2k.pick(img) is None      # (Zapper: GBAMOD, not MP2K)
        one = tmp_path / f"{name}.gsf"
        one.write_bytes(mp2k.standalone(img))
        outs = []
        for f in (ZAPPER / name, one):
            o = tmp_path / f"{f.name}.wav"
            subprocess.run([ZXTUNE, "--silent", "--wav", f"filename={o}", str(f)], check=True,
                           capture_output=True, timeout=300)
            outs.append(o.read_bytes())
        assert len(outs[0]) > 100_000 and outs[0] == outs[1]


@needs_zxtune
def test_a_rip_of_another_engine_has_no_voices(tmp_path):
    d, ref, stems, _k = _prepared(tmp_path, _need(ZAPPER / "16 Level Failed.minigsf"))
    ref.wav.unlink(missing_ok=True)
    assert d is None and not stems


@needs_zxtune
def test_a_gsf_songs_logic_zip_has_its_voices_notes_and_instruments(app, monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_gsf",))
    path = _need(NIGHTS)
    tid = app.add(id="trkGSF00001", path=str(path), format="GSF", title="dreams dreams", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - dreams dreams"
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == ("gsf", "notes", 8, 14)
    assert (st["projects"], st["notes_project"], st["instruments_loaded"]) == (2, True, 14)
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n or f"/{base}.logicx/" in n]
    regs = [r for r in _project(zf, folder, base, "Instruments")["midi_regions"] if r["notes"]]
    assert len(regs) == 14 and sum(len(r["notes"]) for r in regs) == st["notes"] == 2747
    (_pdir, samplers), = _each_project_has_its_instruments(zf, folder, base)
    assert len(samplers) == 14 and sum(n.endswith(".exs") for n in names) == 14
    assert f"{folder}/{base}.mid" in names
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "MusicPlayer2000" in about and "29 dB below it" in about
    assert "the ROM's own samples" in about and "recorded key by key" not in about
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "recordings" not in readme
    # (the PSG voices' instruments are made, not the chip's: said everywhere;
    # a Sampler instrument plays at one level whatever the velocity)
    assert "as the GBA makes them" not in about
    assert "PSG voices' (square waves, wave and noise) made from their settings" in about
    assert "(its PSG voices' are made from their settings)" in readme
    assert "one level whatever the velocity" in readme and "notes and velocities" not in readme
    print(f"gsf: {st['projects']} projects, {st['audio_tracks']} audio tracks, {st['midi_tracks']} MIDI "
          f"tracks, {st['instruments_loaded']} instruments, {st['notes']} notes, ZIP {st['size']:,} bytes")
