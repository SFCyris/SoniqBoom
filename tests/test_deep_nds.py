# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Nintendo DS rip (2SF, NCSF) in a Logic Pro project: its sound library's
sequence, a track per voice — the rip rewritten so one voice alone sounds,
played by zxtune123 as the play is — the sequence's notes and the bank's own
instruments (``core/daw/sdat.py``, ``api/deep_nds.py`` — an ``export_deep``
family)."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
import time
import wave
import zlib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from soniqboom.api import deep_nds, export_daw, export_deep
from soniqboom.api import export_audio as ex
from soniqboom.core.daw import exs, midi, sdat

from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _kept_renders, _logic_zip, _mix_wav, _project, _rebuilds, _text, _wav_audio

PSF_DIR = ROOT / "internal" / "testdata" / "psf"
NCSF = PSF_DIR / "ncsf" / "SEQ_tit1.minincsf"
JGL = PSF_DIR / "2sf" / "000e - JGL_03.mini2sf"
ZX = shutil.which("zxtune123")
needs_zx = pytest.mark.skipif(not ZX or not shutil.which("ffmpeg"), reason="no zxtune123 / ffmpeg")


# ── synthetic rips ─────────────────────────────────────────────────────────

def _psf(version: int, program: bytes = b"", reserved: bytes = b"", tags: str = "") -> bytes:
    comp = zlib.compress(program) if program else b""
    return (b"PSF" + bytes([version]) + struct.pack("<3I", len(reserved), len(comp),
                                                    zlib.crc32(comp) if comp else 0)
            + reserved + comp + (b"[TAG]" + tags.encode() if tags else b""))


def _nitro(magic: bytes, body: bytes, blocks: int = 1) -> bytes:
    return magic + struct.pack("<HHIHH", 0xFEFF, 0x0100, 16 + len(body), 16, blocks) + body


def _sseq(data: bytes) -> bytes:
    return _nitro(b"SSEQ", b"DATA" + struct.pack("<II", 12 + len(data), 0x1C) + data)


def _sbnk(records: "list[tuple[int, bytes]]") -> bytes:
    head = 0x3C + 4 * len(records)
    tbl, body = b"", b""
    for kind, blob in records:
        tbl += struct.pack("<BHB", kind, head + len(body) if blob else 0, 0)
        body += blob
    data = bytes(32) + struct.pack("<I", len(records)) + tbl + body
    return _nitro(b"SBNK", b"DATA" + struct.pack("<I", 8 + len(data)) + data)


def _swav(kind: int, pcm: bytes, loop_words: "int | None" = None, rate: int = 16384) -> bytes:
    """An SWAV's info and data: ``pcm`` already in the kind's bytes (whole words)."""
    words = len(pcm) // 4
    lo = loop_words if loop_words is not None else 0
    timer = round(sdat.TIMER_HZ / rate)
    return struct.pack("<BBHHHI", kind, loop_words is not None, rate, timer, lo, words - lo) + pcm


def _swar(waves: "list[bytes]") -> bytes:
    head = 0x3C + 4 * len(waves)
    offs, body = [], b""
    for w in waves:
        offs.append(head + len(body))
        body += w
    data = bytes(32) + struct.pack(f"<I{len(waves)}I", len(waves), *offs) + body
    return _nitro(b"SWAR", b"DATA" + struct.pack("<I", 8 + len(data)) + data)


def _sdat(seqs: "list[bytes]", bank: bytes, war: bytes, names: "list[str] | None" = None) -> bytes:
    """An SDAT: its sequences (bank 0), one bank (wave archive 0) and one wave archive."""
    files = list(seqs) + [bank, war]
    nseq = len(seqs)
    # INFO: 8 record offsets, then the records: SEQ, BANK, WAVEARC
    rec_seq = struct.pack("<I", nseq) + b"".join(struct.pack("<I", 0) for _ in range(nseq))
    info = bytearray(b"INFO" + bytes(4) + bytes(32) + bytes(24))
    at_seq = len(info)
    info += rec_seq
    ents = []
    for i in range(nseq):
        ents.append(len(info))
        info += struct.pack("<HHHBBBBH", i, 0, 0, 127, 64, 64, 0, 0)
    for i, o in enumerate(ents):
        struct.pack_into("<I", info, at_seq + 4 + 4 * i, o)
    at_bank = len(info)
    info += struct.pack("<II", 1, at_bank + 8) + struct.pack("<HH4H", nseq, 0, 0, 0xFFFF, 0xFFFF, 0xFFFF)
    at_war = len(info)
    info += struct.pack("<II", 1, at_war + 8) + struct.pack("<HH", nseq + 1, 0)
    struct.pack_into("<I", info, 8, at_seq)
    struct.pack_into("<I", info, 8 + 4 * 2, at_bank)
    struct.pack_into("<I", info, 8 + 4 * 3, at_war)
    struct.pack_into("<I", info, 4, len(info))
    symb = b""
    if names:
        strs = b"".join(n.encode() + b"\0" for n in names)
        hdr = 8 + 32 + 4 + 4 * len(names)
        offs, p = [], hdr
        for n in names:
            offs.append(p)
            p += len(n) + 1
        symb = bytearray(b"SYMB" + bytes(4) + struct.pack("<I", 40) + bytes(28)
                         + struct.pack(f"<I{len(names)}I", len(names), *offs) + strs)
        struct.pack_into("<I", symb, 4, len(symb))
        symb = bytes(symb) + bytes(-len(symb) % 4)
    fat_size = 12 + 16 * len(files)
    head = 0x40
    symb_off = head if symb else 0
    info_off = head + len(symb)
    fat_off = info_off + len(info)
    file_off = fat_off + fat_size
    body, fat = b"", b"FAT " + struct.pack("<II", fat_size, len(files))
    at = file_off + 16
    for f in files:
        fat += struct.pack("<II", at + len(body), len(f)) + bytes(8)
        body += f + bytes(-len(f) % 4)
    fileblk = b"FILE" + struct.pack("<II", 16 + len(body), len(files)) + bytes(4) + body
    total = file_off + len(fileblk)
    hdr = bytearray(b"SDAT" + struct.pack("<HHIHH", 0xFEFF, 0x0100, total, head, 4))
    hdr += struct.pack("<8I", symb_off, len(symb), info_off, len(info), fat_off, fat_size,
                       file_off, len(fileblk))
    hdr += bytes(head - len(hdr))
    return bytes(hdr) + symb + bytes(info) + fat + fileblk


def _note_def(wave: int, root: int, kind: int = 1) -> bytes:
    return struct.pack("<HHBBBBBB", wave, 0, root, 127, 127, 127, 127, 64)


def _var(n: int) -> bytes:
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(out))


# A sequence of three tracks: track 0 opens 1 and 2, sets 120 BPM and plays
# a note; tracks 1 and 2 both call one subroutine (a note they share); track
# 2 also plays a note of its own after a loop.
def _three_tracks() -> "tuple[bytes, dict]":
    sub = bytes([62, 90]) + _var(24) + b"\xfd"            # note 62, velocity 90, 24 ticks; return
    t0 = (b"\xfe\x07\x00"                                  # tracks 0-2
          + b"\x93" + b"SUB1" + b"\x93" + b"SUB2"          # (track, offset: patched below)
          + b"\xe1\x78\x00"                                # tempo 120
          + b"\x81\x00" + bytes([60, 100]) + _var(48) + b"\xff")
    t1 = b"\x81\x01" + b"\x95" + b"CAL" + b"\xff"
    t2 = (b"\x81\x01" + b"\x95" + b"CAL" + b"\xd4\x02" + b"\x80" + _var(12) + b"\xfc"
          + bytes([64, 70]) + _var(12) + b"\xff")
    data = bytearray(t0 + t1 + t2 + sub)
    o1, o2, osub = len(t0), len(t0) + len(t1), len(t0) + len(t1) + len(t2)
    data[data.find(b"SUB1"):data.find(b"SUB1") + 4] = bytes([1]) + o1.to_bytes(3, "little")[:3]
    data[data.find(b"SUB2"):data.find(b"SUB2") + 4] = bytes([2]) + o2.to_bytes(3, "little")[:3]
    while b"CAL" in data:
        i = data.find(b"CAL")
        data[i:i + 3] = osub.to_bytes(3, "little")
    # (velocity bytes, by their place in the data: track 0's, the shared one, track 2's own)
    marks = {"t0": len(t0) - 1 - len(_var(48)) - 1, "sub": osub + 1,
             "t2": o2 + len(t2) - 1 - len(_var(12)) - 1}
    return bytes(data), marks


def _rip(**kw) -> "tuple[dict[str, bytes], int]":
    """A 2SF set: a library whose program is an image with the SDAT at 0x100,
    and a mini2SF setting the 16-bit sequence number at 0x40.  ({name: bytes},
    the SDAT's place)."""
    data, _m = _three_tracks()
    pcm16 = struct.pack("<16h", *([12000, -12000] * 8))
    pcm8 = bytes([0x40, 0xC0] * 8)
    war = _swar([_swav(1, pcm16, loop_words=2, rate=32728), _swav(0, pcm8, rate=16384)])
    bank = _sbnk([(1, _note_def(0, 60)), (1, _note_def(1, 72))])
    sd = _sdat([_sseq(b"\xff"), _sseq(data)], bank, war, names=["SEQ_EMPTY", "SEQ_TUNE"])
    image = bytes(0x100) + sd
    lib = _psf(0x24, struct.pack("<II", 0, len(image)) + image)
    mini = _psf(0x24, struct.pack("<II", 0x40, 2) + struct.pack("<H", kw.get("seq", 1)),
                tags="_lib=Game.2sflib\nlength=0:05\nfade=1\n")
    return {"Game.2sflib": lib, "01 Tune.mini2sf": mini}, 0x100


def _read(files: "dict[str, bytes]"):
    return lambda name: files.get(name)


def test_a_2sf_set_is_its_library_with_the_minis_bytes_laid_over_it():
    files, base = _rip(seq=1)
    img = sdat.load("01 Tune.mini2sf", _read(files))
    assert img.version == sdat.V2SF and img.hint == 1 and img.tags["length"] == "0:05"
    assert [p.file for p in img.pieces] == ["Game.2sflib", "01 Tune.mini2sf"]
    assert img.data[0x40:0x42] == b"\x01\x00" and img.data[base:base + 4] == b"SDAT"
    (sd,) = sdat.find_sdats(img.data)
    assert sd.base == base and sorted(sd.seqs) == [0, 1] and sd.seqs[1].name == "SEQ_TUNE"
    assert sd.banks[0].wars == (0, 0xFFFF, 0xFFFF, 0xFFFF) and list(sd.wars) == [0]
    # a byte of the image is changed in the file that put it there; every other byte stays
    at = base + 0x30
    new = sdat.patch_files(img, {at: img.data[at] ^ 0xFF, 0x41: 7})
    assert sorted(new) == ["01 Tune.mini2sf", "Game.2sflib"]
    lib = sdat.read_psf(new["Game.2sflib"])
    assert lib.program[8 + at] == img.data[at] ^ 0xFF
    assert sum(a != b for a, b in zip(lib.program, sdat.read_psf(files["Game.2sflib"]).program)) == 1
    mini = sdat.read_psf(new["01 Tune.mini2sf"])
    assert mini.program[8:] == b"\x01\x07" and mini.tags == sdat.read_psf(files["01 Tune.mini2sf"]).tags
    assert new["01 Tune.mini2sf"].endswith(b"fade=1\n")       # (the tag block as it was)


def test_an_ncsf_names_its_sequence_in_its_reserved_area_and_a_missing_library_is_refused():
    files, _b = _rip()
    sd = sdat.find_sdats(sdat.load("01 Tune.mini2sf", _read(files)).data)[0]
    img2 = bytes(sdat.load("01 Tune.mini2sf", _read(files)).data[sd.base:])
    nc = {"x.ncsflib": _psf(0x25, img2), "a.minincsf": _psf(0x25, reserved=struct.pack("<I", 1),
                                                           tags="_lib=x.ncsflib\n")}
    img = sdat.load("a.minincsf", _read(nc))
    assert img.version == sdat.VNCSF and img.hint == 1 and sdat.find_sdats(img.data)[0].base == 0
    with pytest.raises(ValueError, match="missing"):
        sdat.load("a.minincsf", _read({"a.minincsf": nc["a.minincsf"]}))
    with pytest.raises(ValueError, match="2SF / NCSF"):
        sdat.load("a.minincsf", _read({**nc, "x.ncsflib": _psf(0x01, b"x")}))
    bad = bytearray(nc["x.ncsflib"])
    bad[20] ^= 0xFF
    with pytest.raises(ValueError, match="CRC"):
        sdat.read_psf(bytes(bad))


def test_tracks_that_share_notes_are_one_voice_and_a_voice_alone_keeps_its_velocities():
    files, base = _rip()
    img = sdat.load("01 Tune.mini2sf", _read(files))
    sd = sdat.find_sdats(img.data)[0]
    seq = sdat.read_seq(img.data, sd.seqs[1])
    _data, marks = _three_tracks()
    at = {k: seq.data + v for k, v in marks.items()}
    assert sorted(seq.tracks) == [0, 1, 2]
    per = sdat.track_notes(img.data, seq)
    assert per[0] == {at["t0"]} and per[1] == {at["sub"]} and per[2] == {at["sub"], at["t2"]}
    vs = sdat.voices(img.data, seq)
    assert [t for t, _u in vs] == [(0,), (1, 2)] and sdat.voice_name((1, 2)) == "Track 02+03"
    assert img.data[at["t0"]] == 100 and img.data[at["sub"]] == 90 and img.data[at["t2"]] == 70
    ch = sdat.mute(vs[1][1])
    assert ch == {at["sub"]: 0, at["t2"]: 0}


@pytest.mark.parametrize("raw,length,vel_at,extra", [
    (bytes([0x40, 0x64, 0x81, 0x00]), 4, 1, ()),                         # note, 2-byte length
    (bytes([0xA0, 0x40, 0x64, 0x10, 0x00, 0x20, 0x00]), 7, 2, (16, 32)),  # random length
    (bytes([0xA1, 0x40, 0x64, 0x05]), 4, 2, (5,)),                       # length from variable 5
    (bytes([0xA2, 0x40, 0x64, 0x05]), 4, 2, ()),                         # if: the note as it is
    (bytes([0xA0, 0xC1, 0x10, 0x00, 0x7F, 0x00]), 6, -1, (16, 127)),     # random volume
    (bytes([0xB0, 0x03, 0xFF, 0xFF]), 4, -1, ()),                        # variable 3 = -1
    (bytes([0xE1, 0x96, 0x00]), 3, -1, ()),                              # tempo 150
])
def test_each_commands_length_is_read_with_its_prefix(raw, length, vel_at, extra):
    c = sdat.decode(raw + b"\xff", 0, len(raw) + 1)
    assert c.end == length and c.vel_at == vel_at and c.extra == extra
    assert c.cond == (raw[0] == 0xA2)
    with pytest.raises(sdat.BadSeq):
        sdat.decode(b"\x9a\x00", 0, 2)


def test_the_sequence_plays_at_its_tempo_on_the_drivers_frames():
    files, _b = _rip()
    img = sdat.load("01 Tune.mini2sf", _read(files))
    sd = sdat.find_sdats(img.data)[0]
    seq = sdat.read_seq(img.data, sd.seqs[1])
    pl = sdat.play(img.data, seq, max_frames=2000)
    assert pl.ended and not pl.random and pl.programs == {0, 1}
    got = sorted((round(e.frame * sdat.FRAME_S, 3), e.track, e.key, e.vel) for e in pl.notes)
    first = got[0][0]
    # 48 ticks a quarter note at 120 BPM: a tick is 1/96 s, on the 5.2 ms frames
    rel = [(round(t - first, 2), tr, k, v) for t, tr, k, v in got]
    assert rel == [(0.0, 0, 60, 100), (0.0, 1, 62, 90), (0.0, 2, 62, 90),
                   # (track 2: its call (24 ticks), a loop of 2 × 12 ticks, then its own note)
                   (0.5, 2, 64, 70)]
    ends = {(e.track, e.key): round((e.end - e.frame) * sdat.FRAME_S, 2) for e in pl.notes}
    assert ends[(0, 60)] == 0.5 and ends[(1, 62)] == 0.25


def test_a_bank_programs_samples_are_read_with_their_loops_and_root_keys():
    files, _b = _rip()
    img = sdat.load("01 Tune.mini2sf", _read(files))
    sd = sdat.find_sdats(img.data)[0]
    bank = sd.banks[0]
    progs = sdat.read_bank(img.data, bank)
    assert sorted(progs) == [0, 1] and progs[0].zones[0][2].root == 60
    w0 = sdat.wave_for(img.data, sd, bank, progs[0].zones[0][2])
    assert w0.pcm[:4] == [12000, -12000, 12000, -12000] and w0.loop == 4 and len(w0.pcm) == 16
    assert w0.rate == sdat.TIMER_HZ / round(sdat.TIMER_HZ / 32728)     # (the timer's rate)
    w1 = sdat.wave_for(img.data, sd, bank, progs[1].zones[0][2])
    assert w1.pcm[:2] == [0x40 << 8, -(0x40 << 8)] and w1.loop is None
    assert round(w1.rate) == 16380                          # (16,756,991 / 1023)
    rate, pcm, zones = sdat.instrument(img.data, sd, bank, progs[0])
    assert rate == round(w0.rate) and pcm[:16] == w0.pcm and zones[0].loop == 4
    assert zones[0].root == pytest.approx(60 + 12 * math.log2(rate / w0.rate)) and abs(zones[0].root - 60) < 0.001
    name = "000 Sample"
    blob = sdat.exs_bytes(name, f"{name}.wav", rate, len(pcm), 44 + 2 * len(pcm), zones)
    ins = exs.read(blob)
    (z,) = ins["zones"]
    assert (z.key, z.lo, z.hi, z.start, z.frames, z.one_shot) == (60, 0, 127, 0, 16, False)
    c = 84 + 40 + 84
    assert struct.unpack_from("<II", blob, c + 20) == (4, 16) and blob[c + 33] & 1
    wav = sdat.wav_bytes(rate, pcm)
    assert wav[:4] == b"RIFF" and struct.unpack_from("<I", wav, 24)[0] == 32728
    assert len(wav) == 44 + 2 * len(pcm)


def test_a_drum_kit_and_a_key_split_each_play_their_samples_over_their_keys():
    # two samples at different rates in one instrument: the second's root moves by the pitch
    # it takes at the file's rate, the fraction a fine tune
    pcm = struct.pack("<8h", *range(8))
    war = _swar([_swav(1, pcm, rate=32000), _swav(1, pcm, rate=32000), _swav(1, pcm, rate=22050)])
    kit = bytes([36, 38]) + b"".join(struct.pack("<H", 1) + _note_def(w, 60) for w in (0, 1, 2))
    split = bytes([59, 127, 0, 0, 0, 0, 0, 0]) + b"".join(
        struct.pack("<H", 1) + _note_def(w, r) for w, r in ((0, 48), (2, 72)))
    sd_bytes = _sdat([_sseq(b"\xff")], _sbnk([(16, kit), (17, split)]), war)
    sd = sdat.read_sdat(sd_bytes, 0)
    progs = sdat.read_bank(sd_bytes, sd.banks[0])
    assert [(lo, hi) for lo, hi, _n in progs[0].zones] == [(36, 36), (37, 37), (38, 38)]
    assert [(lo, hi, n.root) for lo, hi, n in progs[1].zones] == [(0, 59, 48), (60, 127, 72)]
    rate, pcm2, zones = sdat.instrument(sd_bytes, sd, sd.banks[0], progs[0])
    assert rate == round(sdat.TIMER_HZ / round(sdat.TIMER_HZ / 32000)) and len(pcm2) == 3 * (8 + 16)
    assert [z.start for z in zones] == [0, 24, 48]          # (each sample once, 16 frames apart)
    assert zones[0].root == pytest.approx(60 + 12 * math.log2(rate / (sdat.TIMER_HZ / round(sdat.TIMER_HZ / 32000))))
    assert zones[2].root == pytest.approx(60 + 12 * math.log2(rate / (sdat.TIMER_HZ / round(sdat.TIMER_HZ / 22050))))
    assert 66.3 < zones[2].root < 66.6                     # (22,069 Hz at 31,979: 6.4 semitones up)
    blob = sdat.exs_bytes("kit", "kit.wav", rate, len(pcm2), 44 + 2 * len(pcm2), zones)
    got = exs.read(blob)["zones"]
    assert [(z.lo or z.key, z.hi or z.key) for z in got] == [(36, 36), (37, 37), (38, 38)]
    c = 84 + 40 + 2 * (84 + 96) + 84
    fine = struct.unpack_from("<b", blob, c + 2)[0]
    assert got[2].key == round(zones[2].root) and fine == round((round(zones[2].root) - zones[2].root) * 100)
    assert all(z.one_shot for z in got)                    # (no loop: plays to its end)


def test_the_ds_adpcm_follows_gbateks_rules():
    # nibble 7 from a 0 predictor at index 0: step 7 → diff 7/8+7/4+7/2+7 = 0+1+3+7 = 11
    assert sdat.adpcm(bytes([0x07]), 0, 0)[:1] == [11]
    # nibble 8 (sign, magnitude 0) from 100 at index 0: -(7>>3) = -0
    assert sdat.adpcm(bytes([0x88]), 100, 0) == [100, 100]
    # nibble 0xF at index 20 (step 50): -(6+12+25+50) = -93; then nibble 0 at index 28 (step 107)
    assert sdat.adpcm(bytes([0x0F]), 0, 20) == [-93, -93 + (107 >> 3)]
    assert sdat.adpcm(bytes([0x77] * 200), 30000, 88)[-1] == 0x7FFF     # (clamped)


def test_tracks_told_apart_by_their_samples_share_a_voice_where_they_share_one():
    files, _b = _rip()
    img = sdat.load("01 Tune.mini2sf", _read(files))
    sd = sdat.find_sdats(img.data)[0]
    seq = sdat.read_seq(img.data, sd.seqs[1])
    pl = sdat.play(img.data, seq, max_frames=2000)
    progs = sdat.read_bank(img.data, sd.banks[0])
    groups, bad = sdat.sample_voices(img.data, seq, pl, sd.banks[0], progs)
    assert not bad and [t for t, _u in groups] == [(0,), (1, 2)]
    assert groups[0][1] == {(0, 0)} and groups[1][1] == {(0, 1)}
    ch = sdat.zero(img.data, sd, groups[1][1])
    assert ch and all(v == 0 for v in ch.values()) and len(ch) == 16
    # (the sample's header is kept: format, loop, rate, length)
    w = sd.wars[0][0] + struct.unpack_from("<I", img.data, sd.wars[0][0] + 0x3C + 4)[0]
    assert all(w + 12 <= k < w + 12 + 16 for k in ch)
    # a PSG program has no sample to silence
    psg = {0: sdat.Program(sdat.PSG, ((0, 127, sdat.Note(sdat.PSG, 3, 0, 69, 0, 0, 0, 0, 64)),)),
           1: progs[1]}
    _g, bad = sdat.sample_voices(img.data, seq, pl, sd.banks[0], psg)
    assert bad == [0]
    # a key outside every zone of its program: the DS plays nothing, the tune isn't refused
    nd0 = progs[0].zones[0][2]
    gap = {0: sdat.Program(sdat.PCM, ((0, 10, nd0),)), 1: progs[1]}
    groups, bad = sdat.sample_voices(img.data, seq, pl, sd.banks[0], gap)
    assert not bad and [t for t, _u in groups] == [(1, 2)]
    # a sample the wave archive hasn't: refused, no bytes past it zeroed
    with pytest.raises(ValueError):
        sdat.zero(img.data, sd, {(0, 99)})


@pytest.mark.parametrize("cmd,moved", [
    (bytes([0xA0, 0xE1, 0x40, 0x00, 0xC0, 0x00]), 1),          # a random tempo
    (bytes([0xA0, 0x81, 0x00, 0x00, 0x01, 0x00]), 1),          # a random program
    (bytes([0xA0, 0xC1, 0x10, 0x00, 0x7F, 0x00]), 0),          # a random volume: no note moves
    (bytes([0xB0, 0x03, 0x78, 0x00, 0xA1, 0xE1, 0x03]), 0),    # the tempo from a variable (120)
])
def test_a_random_value_that_moves_or_changes_a_note_is_counted(cmd, moved):
    body = cmd + bytes([0x3C, 0x64, 0x30, 0xFF])               # then a note of 48 ticks, the end
    d = b"\0" * 4 + body
    seq = sdat.Seq(sdat.SeqInfo(1, 0, len(d), 0, 127, "x"), 4, len(d), {0: 4})
    pl = sdat.play(d, seq, max_frames=2000)
    assert pl.ended and len(pl.notes) == 1 and pl.random == moved


def test_a_call_with_the_stack_full_is_skipped():
    # three nested calls fill the stack; the fourth is skipped, so its note isn't played
    body = bytes([0x95, 4, 0, 0, 0x95, 8, 0, 0, 0x95, 12, 0, 0, 0x95, 17, 0, 0, 0xFF,
                  0x3C, 0x64, 0x30, 0xFD])
    seq = sdat.Seq(sdat.SeqInfo(1, 0, len(body), 0, 127, "x"), 0, len(body), {0: 0})
    pl = sdat.play(body, seq, max_frames=2000)
    assert pl.ended and pl.notes == []


def test_a_psg_wave_is_440_hz_at_its_root_key():
    w = sdat.psg_wave(sdat.PSG, 3)
    cycle = round(w.rate / 440)
    assert w.rate == 35200 and w.loop == 0 and len(w.pcm) % cycle == 0
    assert sum(1 for s in w.pcm[:cycle] if s > 0) == cycle // 2     # (duty 3: 4/8 high)


def test_the_notes_are_placed_where_the_sound_rises():
    env = [0.0] * 3000
    notes = [0.1, 0.4, 0.9, 1.3, 2.0]
    for t in notes:
        k = round((t + 0.305) * 1000)
        for i in range(k, k + 60):
            env[i] = 1000.0
    t0, score = sdat.onset_offset(env, notes, 0.2, 0.4)
    assert abs(t0 - 0.305) < 0.0005 and score > 0.9


def test_the_family_claims_ds_rips_only(monkeypatch):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_nds",))
    assert export_deep.family_of(NS(path="/m/x/01 a.mini2sf", format="2SF")) == "nds"
    assert export_deep.family_of(NS(path="/m/x/a.minincsf", format="NCSF")) == "nds"
    assert export_deep.family_of(NS(path="/m/x/a.2sf", format="2SF")) == "nds"
    assert export_deep.family_of(NS(path="/m/x/a.minigsf", format="GSF")) is None
    assert export_deep.family_of(NS(path="/m/x/a.minipsf", format="PSF")) is None


# ── real rips ──────────────────────────────────────────────────────────────

def _play_render(path: Path, out: Path) -> "ex._Ref":
    from soniqboom.api import stream
    wav = asyncio.run(stream._render_psf(path))
    shutil.move(str(wav), out)
    return ex._Ref(out, ex._wav_info(out), 1.0)


def _pcm(path: Path) -> "array.array":
    with wave.open(str(path)) as w:
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return a


def _sources(tmp_path: Path, rip: Path) -> "list[tuple[str, Path]]":
    """The rip and its library as the export copies them (``Source/<name>``)."""
    d = tmp_path / "Source"
    d.mkdir()
    out = []
    for i, q in enumerate(sorted(rip.parent.iterdir())):
        if q == rip or q.suffix.lower().endswith("lib"):
            dst = d / f"{i:03d}"
            shutil.copyfile(q, dst)
            out.append((f"Source/{q.name}", dst))
    return out


async def _family(tmp_path: Path, rip: Path, ref):
    sources = _sources(tmp_path, rip)
    src = next(p for n, p in sources if n == f"Source/{rip.name}")
    exp = NS(id="t", work=tmp_path, idx=0, wire=0, sources=sources, base="Test")
    return await deep_nds.prepare(exp, NS(path=str(rip)), ref, src, 44100)


@needs_zx
@pytest.mark.parametrize("rip,kind,voices,notes,exact", [
    (NCSF, "NCSF", ["Track 01", "Track 02", "Track 03", "Track 04"], 941, 0),
    (JGL, "2SF", ["Track 01+02", "Track 03"], 35, 1)])
def test_a_real_rips_voices_add_up_to_the_render_that_plays(tmp_path, rip, kind, voices, notes, exact):
    if not rip.is_file():
        pytest.skip(f"no {rip.name} in internal/testdata/psf")
    ref = _play_render(rip, tmp_path / "ref.wav")
    full = _pcm(tmp_path / "ref.wav")

    async def go():
        t0 = time.monotonic()
        d = await _family(tmp_path, rip, ref)
        assert d is not None and d.names == voices and d.key == "nds"
        assert d.engine[0][0] == "Tracks engine" and "zxtune123" in d.engine[0][1]
        parts = []
        for v in range(len(d.names)):
            out = tmp_path / f"v{v}.wav"
            assert await d.stem(v, out, lambda f: None)
            parts.append(_pcm(out))
        took = time.monotonic() - t0
        tl = await d.timeline(44100, ref.frames)
        made = await d.instruments(tl, None, lambda: False)
        await d.close()
        return d, parts, tl, made, took
    d, parts, tl, made, took = asyncio.run(go())
    assert all(len(a) == len(full) for a in parts)
    # sample for sample, but where the mix (or a voice) is past 16 bits — and the fade's rounding
    off = clipped = 0
    for i in range(len(full)):
        s = sum(a[i] for a in parts)
        if abs(full[i]) >= 32767 or any(abs(a[i]) >= 32767 for a in parts):
            clipped += 1
        elif abs(s - full[i]) > exact:
            off += 1
    assert off == 0, off
    n = [len(x) for x in tl["notes"].ons]
    assert sum(n) == notes and all(n) and tl["vol_max"] == 127 and tl["free"]
    assert all(all(a.frame <= b.frame for a, b in zip(x, x[1:])) for x in tl["notes"].ons)
    assert tl["fm"] and tl["own_samples"] and not tl.get("opl_missing")
    used = {n.inst for x in tl["notes"].ons for n in x}
    assert len(made) == 2 * len(used)
    files = dict(made)
    for i in used:
        name = tl["inst_labels"][i]
        ins = exs.read(files[f"Sampler Instruments/{name}.exs"].read_bytes())
        (smp,) = ins["samples"]
        assert smp.name == f"{name}.wav" and files[f"Sampler Instruments/Samples/{name}.wav"].stat().st_size == smp.size
        assert ins["zones"] and all(z.frames > 0 for z in ins["zones"])
    print(f"{kind} {rip.name}: {len(d.names)} voices ({', '.join(d.names)}), sum vs render: "
          f"{off} frames off, {clipped} at 16 bits; notes {dict(zip(d.names, n))}; "
          f"instruments {len(used)}; voices made in {took:.1f} s")


@needs_zx
def test_a_rip_whose_named_sequence_doesnt_play_has_the_one_that_does_found_by_halves(tmp_path,
                                                                                     monkeypatch):
    if not JGL.is_file():
        pytest.skip(f"no {JGL.name} in internal/testdata/psf")
    ref = _play_render(JGL, tmp_path / "ref.wav")
    real_load, real_silent = sdat.load, deep_nds._silent
    calls = []

    def load(main, read):
        img = real_load(main, read)
        assert img.hint == 14
        img.hint = 16                                   # (another jingle of the set)
        return img

    async def spy(d, changes, name):
        calls.append(len(changes))
        return await real_silent(d, changes, name)
    monkeypatch.setattr(sdat, "load", load)
    monkeypatch.setattr(deep_nds, "_silent", spy)
    d = asyncio.run(_family(tmp_path, JGL, ref))
    assert d is not None and d.seq.info.id == 14 and d.seq.info.name == "JGL_03"
    # the named one (not silent), all the others at once (silent), halves down to one, the
    # samples: more renders than the two a rip that names its own takes
    assert len(calls) >= 5, calls
    asyncio.run(d.close())


@needs_zx
def test_a_real_ncsfs_logic_zip_has_its_voices_notes_and_the_banks_instruments(app, monkeypatch, tmp_path):
    if not NCSF.is_file():
        pytest.skip(f"no {NCSF.name} in internal/testdata/psf")
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_nds",))
    kept = _kept_renders(monkeypatch, tmp_path)
    tid = app.add(id="trkNCSF0001", path=str(NCSF), format="NCSF", title="Title", artist="Test")
    app.as_("ro1")
    t0 = time.monotonic()
    zf, st, folder = _logic_zip(app, tid)
    took = time.monotonic() - t0
    base = "Test - Title"
    assert (st["family"], st["layout"], st["projects"]) == ("nds", "notes", 2)
    assert st["notes_project"] is True and st["audio_tracks"] == 4 and st["skipped"] == 0
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n]
    m = _project(zf, folder, base)
    regions = _rebuilds(zf, folder, base, m, rate=44100, whole=kept)
    assert len(regions) == 4 and sum(regions.values()) > 400
    mf = midi.read(zf.read(f"{folder}/{base}.mid"))
    assert sum(len(n) for _p, n in mf["parts"]) == st["notes"] >= 900
    insts = [n for n in names if n.endswith(".exs")]
    assert len(insts) == 10 and st["instruments_loaded"] == st["midi_tracks"] >= 10
    for n in insts:
        ins = exs.read(zf.read(n))
        (smp,) = ins["samples"]
        assert n.rsplit("/", 1)[0] + "/" + smp.name in names and ins["zones"]
    # the voices (as the export made them) add up to the mix that plays
    mix = array.array("h")
    mix.frombytes(_wav_audio(_mix_wav(zf, folder))[0])
    parts = []
    for n in sorted(regions):
        a = array.array("h")
        a.frombytes(_wav_audio(kept[n].read_bytes())[0])
        parts.append(a)
    off = sum(1 for i in range(len(mix)) if abs(mix[i]) < 32767
              and abs(sum(a[i] for a in parts) - mix[i]) > 1)
    assert all(len(a) == len(mix) for a in parts) and off == 0, off
    about = " ".join(_text(zf, f"{folder}/About these files.txt").split())
    assert "4 audio tracks, one per voice" in about and "Tracks engine: zxtune123" in about
    assert "the other tracks' notes silenced" in about and "SEQ_tit1" in about
    # (the bank's own samples: no "recorded key by key"; README says so too)
    assert "from the game's own sound bank" in about and "recorded key by key" not in about
    readme = " ".join(_text(zf, f"{folder}/README.txt").split())
    assert "The instruments are the tune's own samples" in readme and "recordings" not in readme
    assert "one level whatever the velocity" in readme and "notes and velocities" not in readme
    print(f"NCSF Logic ZIP: 4 voices sum vs mix: {off} frames off; notes {st['notes']}, "
          f"MIDI tracks {st['midi_tracks']}, instruments {len(insts)}; made in {took:.1f} s")
