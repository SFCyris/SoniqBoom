# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""PlayStation rips in a Logic Pro project (``core/daw/psx.py``,
``api/deep_psx.py`` — an ``export_deep`` family): the PSF container and the
PSF2 file system read and written back, Sony's SEQ / SQ sequences read, a
channel alone as the rip with the other channels' samples silenced (or their
volume 0), the sequence played out (tempo, loops), the VAB / HD banks and
their SPU-ADPCM samples as Sampler instruments, the driver's clock found from
the sound, and on the real rips the channels' stems — that add up to the
play's own render — their notes, MIDI file and instruments."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import struct
import zlib
from pathlib import Path

import pytest

from soniqboom.api import deep_psx, export_audio as ex, export_daw, export_deep
from soniqboom.core.daw import exs, psx, smf
from test_export_audio import ROOT, app  # noqa: F401 — app is a fixture
from test_export_logic import _each_project_has_its_instruments, _logic_zip, _project, _text

TD = ROOT / "internal" / "testdata"
FS = ROOT / "internal" / "format-samples"
GEOSEQ = TD / "psf" / "psf" / "GEOSEQ_000C.psf"
KISS = TD / "game" / "12 - kiss in the dark.minipsf"
XTREME = FS / "Playstation Sound Format" / "- unknown" / "2Xtreme" / "2xtreme-01.psf"
AC = FS / "Playstation 2 Sound Format" / "- unknown" / "Armored Core - Ninebreaker" / "00.psf2"
BGMJ2 = TD / "psf" / "psf2" / "bgmj2.psf2"
ZXTUNE = shutil.which("zxtune123")
needs_zxtune = pytest.mark.skipif(not ZXTUNE, reason="no zxtune123")


def _need(p: Path) -> Path:
    if not p.is_file():
        pytest.skip(f"no {p.name}")
    return p


# ── synthetic rips ───────────────────────────────────────────────────────────

TEMPO = 500_000

# channel 0: program 0, volume 100, a note; channel 1: program 1, no volume before its note
SEQ_EVENTS = bytes.fromhex(
    "00 C0 00"            # ch 0 program 0
    "00 B0 07 64"         # ch 0 volume 100
    "00 C1 01"            # ch 1 program 1
    "00 90 3C 64"         # ch 0 note 60 on
    "00 91 40 50"         # ch 1 note 64 on (no volume before it)
    "81 70 90 3C 00"      # 240 ticks on: ch 0 note 60 off (velocity 0)
    "00 91 40 00"         # ch 1 note 64 off
    "00 FF 51 03 D0 90"   # tempo 250 000 µs
    "81 70 FF 2F")        # 240 ticks on: end


def _seq(events: bytes = SEQ_EVENTS, res: int = 480, tempo: int = TEMPO) -> bytes:
    return b"pQES" + struct.pack(">IH", 1, res) + tempo.to_bytes(3, "big") + b"\x04\x02" + events


def _block(head: int, flags: int, nib: int) -> bytes:
    return bytes([head, flags]) + bytes([nib]) * 14


def _sample(nib: int, loop: bool = False) -> bytes:
    """Three blocks: one of zeros, one of data (a loop's start), the end."""
    return bytes(16) + _block(0x00, 0x04 if loop else 0, nib) + _block(0x00, 0x03 if loop else 0x01, nib)


def _vab(vags: "tuple[int, int]" = (1, 2), shift: int = 0, samples=(0x11, 0x22)) -> bytes:
    """A VAB: two programs of one tone each (sample ``vags[p]``), two samples."""
    ps, vs = 2, len(samples)
    head = bytearray(0x20)
    head[:4] = b"pBAV"
    struct.pack_into("<HHHB", head, 0x12, ps, ps, vs, 127)
    prog = bytearray(0x800)
    for p in range(ps):
        prog[16 * p], prog[16 * p + 1] = 1, 127
    tones = bytearray(ps * 0x200)
    for p in range(ps):
        q = p * 0x200
        tones[q:q + 8] = bytes([0, 0, 127, 64, 60, shift, 0, 127])
        struct.pack_into("<h", tones, q + 22, vags[p])
    body = b"".join(_sample(n, loop=(i == 0)) for i, n in enumerate(samples))
    sizes = [0] + [len(_sample(0)) >> 3] * vs + [0] * (255 - vs)
    return bytes(head + prog + tones + struct.pack("<256H", *sizes)) + body


ADDR = 0x80010000
VAB_AT = 0x100


def _exe(text: bytes, addr: int = ADDR) -> bytes:
    h = bytearray(0x800)
    h[:8] = b"PS-X EXE"
    struct.pack_into("<I", h, 0x18, addr)
    return bytes(h) + text


def _psf(program: bytes, tag: str = "", version: int = psx.PSF1, reserved: bytes = b"") -> bytes:
    z = zlib.compress(program) if program else b""
    return (b"PSF" + bytes([version]) + struct.pack("<III", len(reserved), len(z), zlib.crc32(z))
            + reserved + z + (b"[TAG]" + tag.encode() if tag else b""))


def _rip(vab: bytes = b"") -> bytes:
    text = bytearray(_seq())
    text += bytes(VAB_AT - len(text))
    text += vab or _vab()
    return _psf(_exe(bytes(text)))


def test_a_psf_is_read_and_written_back_and_its_libraries_load_around_it():
    prog = _exe(b"\x01\x02\x03" * 100)
    raw = _psf(prog, "title=x\n_lib=a.psflib\n_lib2=b.psflib\n_lib3=c.psflib\n_lib5=skipped")
    p = psx.read_psf(raw)
    assert (p.version, p.program, p.tags()["title"]) == (1, prog, "x")
    assert psx.libs(p.tags()) == (["a.psflib"], ["b.psflib", "c.psflib"])    # (_lib5 past a gap: not one)
    assert psx.read_psf(psx.write_psf(p)).program == prog and psx.write_psf(p).endswith(p.tag)
    assert psx.read_psf(psx.write_psf(p, prog + b"\x09")).program == prog + b"\x09"
    bad = bytearray(raw)
    bad[16 + 3] ^= 0xFF                                   # (a byte of the program: its CRC fails)
    for b in (bytes(bad), raw[:20], b"XSF\x01" + raw[4:]):
        with pytest.raises(psx.Bad):
            psx.read_psf(b)
    assert psx.exe_text(prog) == (ADDR & psx.RAM_MASK, b"\x01\x02\x03" * 100)
    # load order: _lib (its own _lib before it), the rip, _lib2, _lib3
    files = {"a.psflib": _psf(_exe(b"A"), "_lib=z.psflib"), "z.psflib": _psf(_exe(b"Z")),
             "b.psflib": _psf(_exe(b"B")), "c.psflib": _psf(_exe(b"C"))}
    order = psx.load_order(raw, files.get)
    assert [n for n, _p in order] == ["z.psflib", "a.psflib", "", "b.psflib", "c.psflib"]
    with pytest.raises(psx.Bad):
        psx.load_order(raw, {}.get)                       # (a library missing)


def test_a_psf2s_file_system_is_read_and_written_back():
    files = {"psf2.ini": b"libsd.irx\r\nsq.irx -r=5 -s=SONG.SQ -h=x.hd -b=x.bd -n=2\n",
             "DIR/SUB/deep.bin": bytes(range(256)) * 700,   # (several blocks)
             "empty": b"", "x.bd": b"\x07" * 5}
    raw = psx.vfs_write(files, block=0x4000)
    assert psx.vfs_read(raw) == files
    assert psx.find_file(files, "dir\\sub/DEEP.BIN") == "DIR/SUB/deep.bin" and psx.find_file(files, "no") is None
    assert psx.psf2_ini(files) == [("libsd.irx", {}),
                                   ("sq.irx", {"r": "5", "s": "SONG.SQ", "h": "x.hd", "b": "x.bd", "n": "2"})]
    with pytest.raises(psx.Bad):
        psx.vfs_read(struct.pack("<I", 99))


def test_a_seq_is_read_as_its_events_with_running_status_and_tempo():
    blob = b"junk" + _seq()
    assert psx.find_seqs(blob) == [4]
    (s,) = psx.seq_at(blob, 4)
    assert (s.kind, s.resolution, s.tempo, s.start) == ("seq", 480, TEMPO, 4 + 15)
    got = [(e.tick, e.status, e.data) for e in s.events]
    assert got == [(0, 0xC0, b"\0"), (0, 0xB0, b"\x07\x64"), (0, 0xC1, b"\x01"), (0, 0x90, b"\x3c\x64"),
                   (0, 0x91, b"\x40\x50"), (240, 0x90, b"\x3c\0"), (240, 0x91, b"\x40\0"),
                   (240, 0xFF, b"\x51\x03\xd0\x90"), (480, 0xFF, b"\x2f")]
    assert s.channels() == [0, 1] and s.end == len(blob)
    assert all(blob[e.pos:e.pos + len(e.data)] == e.data for e in s.events if e.pos >= 0)
    # running status: the same events, the status byte left out where it repeats
    run = _seq(bytes.fromhex("00 90 3C 64 60 3E 64 60 3C 00 00 3E 00 00 FF 2F"))
    (r,) = psx.seq_at(run, 0)
    assert [(e.tick, e.status, e.data) for e in r.events][:4] == [
        (0, 0x90, b"\x3c\x64"), (0x60, 0x90, b"\x3e\x64"), (0xC0, 0x90, b"\x3c\0"), (0xC0, 0x90, b"\x3e\0")]
    for bad in (_seq(b"\x00\x90\x3c"), _seq(b"\x00\xf0\x01\x00\xff\x2f"), b"pQES" + struct.pack(">I", 7) + bytes(9)):
        with pytest.raises(psx.Bad):
            psx.seq_at(bad, 0)


def test_a_sep_is_read_as_its_sequences_whatever_its_first_number():
    body = bytes.fromhex("00 90 3C 64 60 3C 00 00 FF 2F")

    def one(ident: int, tempo: int) -> bytes:
        return (struct.pack(">HH", ident, 96) + tempo.to_bytes(3, "big") + b"\x04\x02"
                + struct.pack(">I", len(body)) + body)
    for first in (0, 1):
        sep = b"pQES\0\0" + one(first, TEMPO) + one(first + 1, 2 * TEMPO)
        got = psx.seq_at(sep, 0)
        assert [(q.ident, q.resolution, q.tempo, len(q.events)) for q in got] == [
            (first, 96, TEMPO, 3), (first + 1, 96, 2 * TEMPO, 3)], first
    assert psx.seq_at(_seq(), 0)[0].ident == 0                     # (a SEQ of version 1 stays one)


def _sq(events: bytes, res: int = 480) -> bytes:
    """An SQ: Vers, Sequ (naming its Midi chunk) and Midi with one block."""
    vers = b"IECSsreV" + struct.pack("<II", 0x10, 0)          # (its "size" field: the Sequ chunk's offset)
    sequ = bytearray(b"IECSuqeS" + struct.pack("<I", 0x20) + bytes(0x14))
    struct.pack_into("<I", sequ, 0x14, 0x30)
    midi = b"IECSidiM" + struct.pack("<III", 0x20 + 6 + len(events), 0, 0x20) + bytes(12)
    blk = struct.pack("<IH", 6, res)
    return vers + bytes(sequ) + midi + blk + events


def test_an_sq_is_read_as_its_packed_midi():
    # (a data byte with bit 7 set: the next event has no delta; a note-off: its key alone)
    ev = bytes.fromhex("00 C0 05 00 B0 07 7F 00 90 3C E4 40 40 60 80 3C 00 FF 51 03 07 A1 20 00 FF 2F 00")
    blob = _sq(ev)
    (s,) = psx.sq_read(blob)
    assert (s.kind, s.resolution, s.tempo) == ("sq", 480, TEMPO)
    assert [(e.tick, e.status, e.data) for e in s.events] == [
        (0, 0xC0, b"\x05"), (0, 0xB0, b"\x07\x7f"), (0, 0x90, b"\x3c\x64"), (0, 0x90, b"\x40\x40"),
        (0x60, 0x80, b"\x3c\0"), (0x60, 0xFF, b"\x51\x07\xa1\x20"), (0x60, 0xFF, b"\x2f")]
    with pytest.raises(psx.Bad):
        psx.sq_read(b"IECSsreV" + bytes(8))


def test_a_channel_is_muted_by_the_sequence_each_byte_where_it_was():
    blob = _seq()
    (s,) = psx.seq_at(blob, 0)
    out = psx.mute(blob, s, {0})
    assert len(out) == len(blob)
    (m,) = psx.seq_at(out, 0)
    got = [(e.tick, e.status, e.data) for e in m.events]
    # channel 0 as it was; channel 1's note (no volume before it) became its volume 0
    assert got[:4] == [(e.tick, e.status, e.data) for e in s.events][:4]
    assert got[4] == (0, 0xB1, b"\x07\0") and got[6] == (240, 0x91, b"\x40\0")
    # with a volume controller before its notes: velocity 1 and volume 0 (the notes still keyed on)
    blob2 = _seq(bytes.fromhex("00 B1 07 64 00 91 40 50 60 91 40 00 00 FF 2F"))
    (s2,) = psx.seq_at(blob2, 0)
    (m2,) = psx.seq_at(psx.mute(blob2, s2, set()), 0)
    assert [(e.status, e.data) for e in m2.events][:3] == [(0xB1, b"\x07\0"), (0x91, b"\x40\x01"), (0x91, b"\x40\0")]
    assert psx.mute(blob2, s2, {1}) == blob2
    # an SQ: a data byte's bit 7 (its next event has no delta) kept
    sq = _sq(bytes.fromhex("00 B0 07 7F 00 90 3C E4 40 40 60 80 3C 00 FF 2F 00"))
    (q,) = psx.sq_read(sq)
    (mq,) = psx.sq_read(psx.mute(sq, q, set()))
    assert [(e.tick, e.status, e.data) for e in mq.events][:4] == [
        (0, 0xB0, b"\x07\0"), (0, 0x90, b"\x3c\x01"), (0, 0x90, b"\x40\x01"), (0x60, 0x80, b"\x3c\0")]


def test_spu_adpcm_decodes_with_its_loop_and_silenced_keeps_its_shape():
    blocks = _block(0x00, 0x04, 0x21) + _block(0x1C, 0x03, 0x00)    # (shift 12 filter 1: decays)
    s, ls, le = psx.adpcm(blocks)
    assert len(s) == 56 and (ls, le) == (0, 56)
    assert s[:4] == [1 << 12, 2 << 12, 1 << 12, 2 << 12]           # (nibbles 1, 2: low one first)
    assert s[28] == (s[27] * 60 + 32) >> 6                          # (filter 1: 60/64 of the last)
    assert psx.adpcm(_block(0, 0, 0x77) + _block(0, 0x01, 0x77) + _block(0, 0, 0x77))[0] == [7 << 12] * 56
    # (two loop starts: the SPU loops back to the last one before the end)
    two = _block(0, 0x04, 0x11) + _block(0, 0x04, 0x11) + _block(0, 0x03, 0x11)
    assert psx.adpcm(two)[1:] == (28, 84)
    q = psx.silenced(blocks)
    assert [q[i:i + 2] for i in (0, 16)] == [blocks[0:2], blocks[16:18]] and len(q) == len(blocks)
    assert psx.adpcm(q) == ([0] * 56, 0, 56)


def test_a_vab_reads_its_programs_tones_and_samples_also_apart_from_its_header():
    v = _vab(shift=64)
    b = psx.vab(v)
    assert sorted(b.programs) == [0, 1] and len(b.samples) == 3
    (t,) = b.programs[0]
    assert (t.lo, t.hi, t.root, t.cents, t.sample, t.pan) == (0, 127, 60, 50.0, 1, 64)
    assert t.volume == pytest.approx(1.0)
    n = len(_sample(0))                                        # (the samples follow the sizes)
    assert b.starts[1:] == [len(v) - 2 * n, len(v) - n]
    assert b.samples[1][0] == _sample(0x11, loop=True)
    # header and samples apart (a VH and its VB elsewhere in RAM)
    head = v[:len(v) - 2 * len(_sample(0))]
    ram = head + bytes(0x40) + v[len(head):]
    assert psx.vab_body(ram, 0) == len(head) + 0x40
    assert psx.vab(ram, 0).starts[2] == len(head) + 0x40 + len(_sample(0))
    assert psx.find_vabs(b"xx" + v) == [2]


def test_a_channel_alone_silences_the_other_channels_samples_and_leaves_the_sequence():
    raw = _rip()
    rip = psx.open_rip(raw, {}.get)
    assert (rip.version, rip.seq.channels(), rip.holder) == (1, [0, 1], 0)
    bank = psx.rip_bank(rip)
    assert psx.channel_samples(rip.seq, bank) == {0: {1}, 1: {2}}
    assert psx.by_samples(rip, bank, {0}) == ({1}, {2})
    ((part, new),) = psx.muted_part(rip, {0}, 1, bank)
    assert part == 0
    prog = psx.read_psf(new).program
    old = psx.read_psf(raw).program
    assert prog[:0x800 + VAB_AT] == old[:0x800 + VAB_AT]              # (the sequence as it was)
    at = bank.starts[2] - (ADDR & psx.RAM_MASK) + 0x800
    n = len(_sample(0))
    assert prog[at:at + n] == psx.silenced(old[at:at + n]) != old[at:at + n]
    assert prog[:at] == old[:at] and prog[at + n:] == old[at + n:]
    # every channel muted: both samples, the sequence still as it was
    ((_p, none),) = psx.muted_part(rip, set(), 1, bank)
    p2 = psx.read_psf(none).program
    assert p2[:0x800 + VAB_AT] == old[:0x800 + VAB_AT] and p2 != old
    # no bank (or a channel kept that sounds a sample of the muted one): by the sequence
    ((_p, seq_only),) = psx.muted_part(rip, {0}, 1, None)
    p3 = psx.read_psf(seq_only).program
    assert p3[0x800 + VAB_AT:] == old[0x800 + VAB_AT:] and p3[:0x800 + VAB_AT] != old[:0x800 + VAB_AT]
    shared = psx.open_rip(_rip(_vab(vags=(1, 1))), {}.get)
    sb = psx.rip_bank(shared)
    assert psx.by_samples(shared, sb, {0}) == (set(), set())
    ((_p, s2),) = psx.muted_part(shared, {0}, 1, sb)
    (ms,) = psx.seq_at(psx.read_psf(s2).program[0x800:], 0)
    assert (ms.events[4].status, ms.events[4].data) == (0xB1, b"\x07\0")
    assert psx.muted_part(rip, {0, 1}, 1, bank) == []                 # (all kept: the rip itself)
    assert psx.leaks(shared, {0}, sb) == set() and psx.leaks(rip, {0}, None) == set()
    # a channel muted by the sequence with no volume before its note, that note in running status:
    # it can't be silenced (velocity 1 at the driver's own volume) — the rip has no channels alone
    run = bytes.fromhex("00 C1 01 00 91 3E 10 00 40 50 81 70 90 3C 00 00 FF 2F")
    lr = psx.open_rip(_psf(_exe(_seq(bytes.fromhex("00 C0 00 00 B0 07 64 00 90 3C 64") + run)
                                + bytes(VAB_AT - len(_seq()) + 6) + _vab(vags=(1, 1)))), {}.get)
    assert psx.leaks(lr, {0}, psx.rip_bank(lr)) == {1}
    with pytest.raises(psx.Bad):
        psx.muted_part(lr, {0}, 1, psx.rip_bank(lr))
    # two samples whose bytes overlap (a PS2 bank's VAG infos may point into one another): not silenced
    import types
    ov = psx.Bank(bank.programs, bank.samples, [0, 0, 16])
    assert psx.by_samples(types.SimpleNamespace(seq=rip.seq), ov, {0}) == (set(), set())
    assert psx.by_samples(types.SimpleNamespace(seq=rip.seq), ov, set()) == ({0, 1}, {1, 2})


def test_a_rip_with_no_sequence_or_two_that_play_is_not_read():
    with pytest.raises(psx.Bad):
        psx.open_rip(_psf(_exe(bytes(64))), {}.get)
    two = _psf(_exe(_seq() + bytes(16) + _seq()))
    with pytest.raises(psx.Bad):
        psx.open_rip(two, {}.get)
    # a library's sequence the rip loads over is not what plays
    lib = _psf(_exe(_seq()))
    over = _psf(_exe(bytes(len(_seq()))), "_lib=l.psflib")
    with pytest.raises(psx.Bad):
        psx.open_rip(over, {"l.psflib": lib}.get)


def test_the_sequence_plays_out_its_tempo_and_loops():
    # a loop (NRPN 20, count 3 in data entry) round one note, then a note after it
    ev = bytes.fromhex("00 B0 63 14 00 B0 06 03"
                       "00 90 3C 64 83 60 90 3C 00"     # 480 ticks: a quarter note
                       "00 B0 63 1E"                    # loop end
                       "00 90 40 64 83 60 90 40 00 00 FF 2F")
    (s,) = psx.seq_at(_seq(ev), 0)
    flat = psx.flatten(s, 2.9)
    ons = [(round(t, 6), d[0]) for t, st, d, _u in flat if st == 0x90 and d[1]]
    assert ons[:4] == [(0.0, 60), (0.5, 60), (1.0, 60), (1.5, 64)]
    assert ons[4:] == [(2.0, 60), (2.5, 60)]                         # (then the sequence again)
    ticks = [u for _t, st, d, u in flat if st == 0x90 and d[1]]
    assert ticks == [0, 480, 960, 1440, 1920, 2400]
    # a tempo change: the ticks after it at its rate
    (s2,) = psx.seq_at(_seq(), 0)
    f2 = psx.flatten(s2, 0.7)
    # (240 ticks at 500 ms a quarter, the tempo 250 ms, 240 ticks on: the end; again, at 250 ms)
    assert [round(t, 6) for t, st, _d, _u in f2 if st == 0xFF] == [0.25, 0.5]
    assert [round(t, 6) for t, st, d, _u in f2 if st == 0x91 and d[1]] == [0.0, 0.375, 0.625]
    # MIDI tracks at the driver's clock and a MIDI file in the sequence's own ticks
    tr = psx.midi_tracks(flat, 1.002, 0.05)
    assert [len(t) for t in tr] == [len([e for e in flat if e[1] != 0xFF])]
    on = [e for e in tr[0] if e[1] == 0x90]
    assert on[:2] == [(96, 0x90, b"\x3c\x64"), (round((0.5 * 1.002 + 0.05) * 1920), 0x90, b"\x3c\x64")]
    assert [e[1] for e in tr[0]].count(0x80) == 5                     # (velocity 0: a note-off)
    div, tracks = smf.read(psx.midi_file(s, flat, 1.002, 0.05))
    assert div == 480 and len(tracks) == 2
    lead = round(0.05 * 1e6 * 480 / (TEMPO * 1.002))
    notes = [e for e in tracks[1] if e[1] == 0x90 and e[2][1]]
    assert [e[0] for e in notes] == [lead + u for u in ticks]


def test_the_drivers_clock_is_found_from_where_the_notes_sound():
    notes = [0.25 * i for i in range(80)]
    voices = []
    for k in range(2):
        on = [0.0] * 25_000
        for t in notes[k::2]:
            on[int(round((t * 1.003 + 0.047) / psx.HOP))] = 30.0
        voices.append((on, notes[k::2]))
    sc, ld, conf = psx.fit_clock(voices)
    assert abs(sc - 1.003) < 0.0002 and abs(ld - 0.047) < 0.002 and conf > 3, (sc, ld, conf)
    flat = [[0.0] * 25_000 for _ in range(2)]
    assert psx.fit_clock([(flat[k], notes[k::2]) for k in range(2)])[2] <= 1.0
    # a level block is 1 ms of the render, block 10 000 is at 10 s (not 44 frames: 0.23 % slow)
    click = array.array("h", [0] * (441_000 + 50))
    click[441_000] = 5000
    lv0 = psx.levels(click, 1, 44100)
    assert [k for k, x in enumerate(lv0) if x > 0] == [10_000]
    # levels and onsets
    pcm = array.array("h", [0] * 441 + [1000] * 441 + [0] * 441)
    lv = psx.levels(pcm, 1, 44100)
    assert len(lv) == 30 and lv[0] == 0.0 and lv[12] == pytest.approx(20 * math.log10(1001))
    assert psx.onsets(lv)[10] > 50 and psx.onsets(lv)[12] == 0.0


def test_a_program_is_a_sampler_instrument_of_its_own_samples():
    b = psx.vab(_vab(shift=64))
    exs_b, wav, facts = psx.instrument(b, 0, "Prog 0")
    assert facts == {"zones": 1, "loops": 1, "rate": 44100, "frames": 84}
    r = exs.read(exs_b)
    (z,) = r["zones"]
    assert (z.key, z.lo, z.hi, z.one_shot) == (60, 0, 127, False)
    (smp,) = r["samples"]
    assert (smp.name, smp.rate, smp.frames, smp.channels) == ("Prog 0.wav", 44100, 84, 1)
    c = psx.ZONE_AT + 84
    assert exs_b[c + 2] == 50 and exs_b[c + 3] == 0 and exs_b[c + 4] == 0     # (+50 cents: the shift)
    assert struct.unpack_from("<II", exs_b, c + 20) == (28, 84) and exs_b[c + 33] & 1
    assert wav[:4] == b"RIFF" and struct.unpack_from("<I", wav, 24)[0] == 44100
    assert psx.instrument(b, 5, "none") is None
    # a sample at a lower rate (a PS2 bank's): the root key down by the difference
    b.samples[1] = (b.samples[1][0], 22050)
    b.samples[2] = (b.samples[2][0], 44100)
    b.programs[0].append(psx.Tone(0, 127, 60, 0.0, 2, 1.0, 64))
    e2, _w, f2 = psx.instrument(b, 0, "two")
    keys = [z.key for z in exs.read(e2)["zones"]]
    assert f2["rate"] == 44100 and keys == [72, 60]   # (half the rate in a WAV at 44.1 kHz: the root an octave up)


# ── the real rips ────────────────────────────────────────────────────────────

class _Exp:
    def __init__(self, work: Path, sources, idx: int = 0):
        self.id, self.idx, self.wire, self.base = "t", idx, None, "T"
        self.work, self.sources = work, sources


def _pcm(p: Path) -> "array.array":
    d = p.read_bytes()
    i = d.index(b"data")
    n = struct.unpack_from("<I", d, i + 4)[0]
    a = array.array("h")
    a.frombytes(d[i + 8:i + 8 + n])
    return a


def _prepared(tmp_path: Path, path: Path, *, kit: bool = False, idx: int = 0):
    """The play's own render of ``path`` (the reference), the family
    prepared against it (the rip and its libraries as the export's
    sources), every channel's stem and (``kit``) the MIDI kit."""
    from soniqboom.api import stream as _s
    work = tmp_path / "work"
    work.mkdir()
    sources = []
    for f in sorted(path.parent.iterdir()):
        if f == path or f.suffix.lower() in (".psflib", ".psf2lib"):
            dst = work / f"in_{f.name}"
            shutil.copyfile(f, dst)
            sources.append((f"Source/{f.name}", dst))
    src = next(d for n, d in sources if n == f"Source/{path.name}")

    async def go():
        wav = Path(await _s._render_psf(path))
        ref_wav = tmp_path / "ref.wav"
        shutil.copyfile(wav, ref_wav)
        ref = ex._Ref(ref_wav, ex._wav_info(ref_wav), 1.0)
        d = await deep_psx.prepare(_Exp(work, sources, idx), {"path": str(path)}, ref, src, 44100)
        stems, mk = {}, None
        if d is not None:
            for v in range(len(d.names)):
                out = tmp_path / f"stem{v}.wav"
                if await d.stem(v, out, lambda f: None):
                    stems[v] = out
            mk = await d.midi_kit(44100) if kit else None
        return d, ref, stems, mk
    return asyncio.run(go())


def _residual_db(ref: Path, stems: "list[Path]", step: int = 7) -> "tuple[float, float]":
    """``(dB, DC)``: the stems' sum against the mix — the difference's energy
    (its constant part, the emulator's rounding, taken out) to the mix's —
    and that constant part in LSB; on every ``step``-th sample."""
    mix = _pcm(ref)[::step]
    tot = array.array("d", [-x for x in mix])
    for p in stems:
        a = _pcm(p)[::step]
        assert len(a) == len(mix)
        for i, x in enumerate(a):
            tot[i] += x
    dc = sum(tot) / len(tot)
    e = sum((x - dc) ** 2 for x in tot)
    m = sum(x * x for x in mix)
    return (10 * math.log10(e / m) if e else -999.0), dc


# (rip, channels, the stems' sum against the mix at most (dB), its bank's kind)
REAL = [(GEOSEQ, ["Ch03", "Ch04", "Ch07", "Ch11", "Ch12", "Ch15"], -55, "SEQ"),
        (KISS, [f"Ch{i:02d}" for i in range(1, 12)], -60, "SEQ"),
        (XTREME, ["Ch01", "Ch02", "Ch03", "Ch04"], -60, "SEQ"),
        (AC, [f"Ch{i:02d}" for i in range(1, 11)], -45, "SQ"),
        (BGMJ2, ["Ch01"], -90, "SQ")]


@needs_zxtune
@pytest.mark.parametrize("path,names,floor,kind", REAL, ids=["GEOSEQ", "Kiss", "2Xtreme", "AC", "bgmj2"])
def test_a_real_rips_channels_add_up_to_the_plays_render(tmp_path, path, names, floor, kind):
    d, ref, stems, _k = _prepared(tmp_path, _need(path))
    assert d is not None and d.names == names and d.unit == "channel"
    assert d.by_samples                                    # (every channel silent by its samples)
    assert sorted(stems) == list(range(len(names)))        # (every channel sounds)
    db, dc = _residual_db(ref.wav, [stems[v] for v in sorted(stems)])
    assert db < floor and abs(dc) < 30, (db, dc)
    assert f"{kind} sequence" in d.engine[1][1] and "samples silenced" in d.engine[0][1]
    assert d.note.startswith("The channels, each the rip played with the others silent, add up to the full mix")
    assert ("sample for sample" in d.note) == (len(names) == 1)
    asyncio.run(d.close())


@needs_zxtune
@pytest.mark.parametrize("path,floor", [(GEOSEQ, -55), (AC, -45)], ids=["PSF", "PSF2"])
def test_a_real_rips_channels_muted_by_the_sequence_add_up_too(tmp_path, monkeypatch, path, floor):
    """The fallback (a kept channel sounding a muted one's samples): every
    other channel at volume 0, its notes still keyed on — a PSF2's channel
    with no volume before its first note by its programs' volume in the HD."""
    seen = []
    real = psx.mute

    def spy(blob, seq, keep, *a, **k):
        seen.append(set(keep))
        return real(blob, seq, keep, *a, **k)
    monkeypatch.setattr(psx, "by_samples", lambda rip, bank, keep: (set(), set()))
    monkeypatch.setattr(psx, "mute", spy)
    d, ref, stems, _k = _prepared(tmp_path, _need(path))
    assert d is not None and sorted(stems) == list(range(len(d.names)))
    assert [{c} for c in d.chans] == seen[1:]          # (after the all-muted gate's: by the sequence)
    db, dc = _residual_db(ref.wav, [stems[v] for v in sorted(stems)])
    assert db < floor and abs(dc) < 30, (db, dc)
    asyncio.run(d.close())


@needs_zxtune
@pytest.mark.parametrize("path,tracks,notes,from_silence", [(GEOSEQ, 6, 58, 0), (AC, 10, 1822, 20)],
                         ids=["PSF", "PSF2"])
def test_a_real_rips_midi_kit_has_its_notes_where_they_sound_and_its_own_instruments(
        tmp_path, path, tracks, notes, from_silence):
    d, ref, stems, mk = _prepared(tmp_path, _need(path), kit=True)
    assert mk is not None and len(mk["tracks"]) == tracks and mk["notes"] == notes
    assert mk["instruments"] == tracks and mk["missing"] == [] and mk["real"] and not mk["general"]
    assert "keeps the sequence's tempo" in d.note, d.note              # (these two drivers: its own clock)
    names = [n for n, _x in mk["tracks"]]
    assert all(n.startswith("Ch") and " - Program " in n for n in names)
    exs_files = [f for n, f in mk["extra"] if n.endswith(".exs")]
    assert len(exs_files) == tracks
    for f in exs_files:
        r = exs.read(f.read_bytes())
        assert r["zones"] and r["samples"][0].frames > 0
    mid = next(f for n, f in mk["extra"] if n.endswith(".mid"))
    div, mtracks = smf.read(mid.read_bytes())
    assert div == d.rip.seq.resolution and len(mtracks) == tracks + 1
    # the channels' sound rises where the kit's notes are, not 25 ms off them; and each note that
    # starts from silence sounds within 15 ms of where the kit puts it
    checked = missed = 0
    at = off = 0.0
    for v, c in enumerate(d.chans):
        a = _pcm(stems[v])
        ts = sorted({t for n, x in mk["tracks"] if n.startswith(f"Ch{c + 1:02d} ") for t, *_r in x})
        on = psx.onsets(psx.levels(a, 2, 44100))
        for t in ts:
            k = round(t / 1920 / psx.HOP)
            if k + 30 < len(on):
                at += max(on[max(0, k - 2):k + 3])
                off += max(on[k + 23:k + 28])
        for t in ts:
            f = round(t / 1920 * 44100)
            pre = max((abs(a[2 * i]) for i in range(max(0, f - 2205), f)), default=0)
            if pre > 2 or f + 4410 > len(a) // 2:
                continue
            got = next((i for i in range(max(0, f - 662), f + 662) if abs(a[2 * i]) > 30), None)
            checked += 1
            missed += got is None
    assert at > 3 * off, (at, off)
    assert checked >= from_silence and missed <= checked // 10, (checked, missed)
    asyncio.run(d.close())


def test_a_library_is_read_beside_the_rip_and_not_outside_its_folder(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "Lib.PSFLIB").write_bytes(b"in")
    (tmp_path.parent / "out.psflib").write_bytes(b"out")
    files: dict = {}
    read = deep_psx._reader(tmp_path / "sub", files)
    assert read("lib.psflib") == b"in" and files == {"lib.psflib": tmp_path / "sub" / "Lib.PSFLIB"}
    assert read("../out.psflib") is None and read("/etc/passwd") is None and read("c:x") is None


def test_a_psf2s_channel_alone_changes_its_bd_alone(tmp_path):
    files: dict = {}
    raw = _need(AC).read_bytes()
    rip = psx.open_rip(raw, deep_psx._reader(AC.parent, files))
    bank = psx.rip_bank(rip)
    assert sorted(bank.programs) == list(range(10)) and len(bank.samples) == 25
    keep = {rip.seq.channels()[0]}
    ((part, new),) = psx.muted_part(rip, keep, 1, bank)
    got = psx.vfs_read(psx.read_psf(new).reserved)
    old = rip.parts[part].files
    assert sorted(got) == sorted(old)
    changed = [k for k in got if got[k] != old[k]]
    assert changed == [rip.bd[1]]                          # (the SQ and HD as they were)
    kept = psx.channel_samples(rip.seq, bank)[min(keep)]
    for i in kept:
        a = bank.starts[i]
        assert got[rip.bd[1]][a:a + len(bank.samples[i][0])] == bank.samples[i][0]


def test_the_channels_sum_is_measured_against_the_mix_without_its_constant_part():
    mix = array.array("d", [1000.0 * math.sin(i / 3) for i in range(6000)])
    diff = array.array("d", [-20.0 + 10.0 * math.sin(i / 3) for i in range(6000)])     # (DC -20, 1 %)
    db, worst = deep_psx._measure(mix, diff, 1000)
    assert db == pytest.approx(-40.0, abs=0.1) and worst == pytest.approx(-40.0, abs=0.2)
    loud = array.array("d", diff)
    for i in range(3000, 4000):
        loud[i] += 700 * math.sin(i / 3)                                                # (one bad second)
    db2, worst2 = deep_psx._measure(mix, loud, 1000)
    assert worst2 > -5 and db2 < worst2
    # (a second where the mix is silent isn't judged)
    quiet = array.array("d", mix)
    quiet[0:1000] = array.array("d", [0.0] * 1000)
    assert deep_psx._measure(quiet, array.array("d", [0.0] * 1000 + [1.0] * 5000), 1000)[1] < -50


@needs_zxtune
def test_channels_that_dont_add_up_to_the_mix_are_no_tracks(tmp_path, monkeypatch):
    monkeypatch.setattr(deep_psx, "_SUM_MAX_DB", -200.0)
    d, _ref, _st, _k = _prepared(tmp_path, _need(GEOSEQ))
    assert d is None and not (tmp_path / "work" / deep_psx.KEY).exists()


@needs_zxtune
def test_a_tune_other_than_the_first_and_a_file_that_isnt_a_rip_get_no_tracks(tmp_path):
    d, ref, _st, _k = _prepared(tmp_path, _need(GEOSEQ), idx=1)
    assert d is None
    bad = tmp_path / "bad.psf"
    bad.write_bytes(b"PSF\x01" + bytes(12))

    async def go():
        return await deep_psx.prepare(_Exp(tmp_path, [("Source/bad.psf", bad)]), {}, ref, bad, 44100)
    assert asyncio.run(go()) is None
    assert deep_psx.claims(None, ".minipsf") and deep_psx.claims(None, ".psf2")
    assert not deep_psx.claims(None, ".psflib") and not deep_psx.claims(None, ".usf")


@needs_zxtune
@pytest.mark.skipif(not hasattr(export_daw, "DEEP_WIRED"), reason="lead wiring")
def test_a_psf_rips_logic_zip_has_its_channels_notes_and_instruments(app, monkeypatch, tmp_path):
    monkeypatch.setattr(export_deep, "_FAMILIES", ("deep_psx",))
    path = _need(GEOSEQ)
    tid = app.add(id="trkPSX000001", path=str(path), format="PSF", title="GEOSEQ", artist="Test")
    app.as_("ro1")
    zf, st, folder = _logic_zip(app, tid)
    base = "Test - GEOSEQ"
    assert (st["family"], st["layout"], st["audio_tracks"], st["midi_tracks"]) == ("psx", "notes", 6, 6)
    assert (st["projects"], st["notes_project"], st["instruments_loaded"]) == (2, True, 6)
    names = zf.namelist()
    assert not [n for n in names if " - Stems.logicx" in n or f"/{base}.logicx/" in n]
    regs = [r for r in _project(zf, folder, base, "Instruments")["midi_regions"] if r["notes"]]
    assert len(regs) == 6 and sum(len(r["notes"]) for r in regs) == st["notes"] == 58
    (pdir, samplers), = _each_project_has_its_instruments(zf, folder, base)
    assert len(samplers) == 6 and sum(n.endswith(".exs") for n in names) == 6
    assert f"{folder}/{base}.mid" in names or any(n.endswith(".mid") for n in names)
    about = " ".join(_text(zf, f"{folder}/About these files.txt", width=False).split())
    assert "PlayStation" in about and "samples silenced" in about
    assert "the rip's own sound bank" in about and "recorded key by key" not in about
    readme = " ".join(_text(zf, f"{folder}/README.txt", width=False).split())
    assert "recordings" not in readme
    assert "one level whatever the velocity" in readme and "notes and velocities" not in readme
