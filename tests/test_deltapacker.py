# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Delta Packer modules (``core.deltapacker``): the packed Delta Music 2.0
song is rebuilt to step its sequencer (``dm2_length``) to the true song end;
uade's Tronic player plays the module, with its own (early) end ignored and
the render stopped there (``uade_formats.player_args``, the scan's duration).

Synthetic modules for the converter and the routing; the two real modules in
``internal/testdata/nostalgicplayer/deltapacker`` (MANIFEST.md) and uade123
where present."""
from __future__ import annotations

import math
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from soniqboom.core import deltapacker, dm2_length, uade_formats as uf

DATA = Path(__file__).resolve().parents[1] / "internal" / "testdata" / "nostalgicplayer" / "deltapacker"
REAL = {"crystal.dp": 208.0, "locomotion.dp": 226.24}
ROW = 6 / 50                   # (dm2_length: a row at the start speed 5 is six ticks)


def _dp(positions=1, *, blocks=1, restart=0, waveform=b"\x7f\x80", sample=b"\x01\x02\x03\x04",
        track_block=0, cut=0) -> bytes:
    """A Delta Packer module: ``positions`` positions per voice (each block
    ``track_block``), ``blocks`` empty blocks, one arpeggio table, one
    instrument, one waveform, 8 sample offsets and ``sample`` as sample data."""
    tracks = b"".join(struct.pack(">HH", restart, 2 * positions) for _ in range(4))
    tracks += b"".join(bytes([track_block, 0]) * positions for _ in range(4))
    out = tracks
    out += struct.pack(">H", 16) + bytes(16)                    # arpeggios
    out += struct.pack(">H", 2) + struct.pack(">H", 0)          # one instrument offset
    out += bytes(88)                                            # the instrument
    out += struct.pack(">H", 2) + struct.pack(">H", 0)          # one waveform offset
    out += struct.pack(">H", len(waveform)) + waveform          # the waveform data
    out += struct.pack(">I", 64 * blocks) + bytes(64 * blocks)  # the blocks
    out += bytes(8 * 4) + sample                                # sample offsets, data
    return out[:len(out) - cut] if cut else out


# ── the converter ────────────────────────────────────────────────────────────

def test_a_packed_module_becomes_the_delta_music_2_module_it_came_from():
    raw = _dp(3, waveform=b"\x11\x22")
    assert deltapacker.identify(raw)
    dm2 = deltapacker.to_dm2(raw)
    assert dm2[0xBC6:0xBCA] == b".FNL" and dm2[0xBBB] == 5      # mark, start speed
    assert dm2[:0xBBB] == bytes(0xBBB)                          # no player code
    assert dm2_length.is_dm2(dm2)
    # Every voice plays its 3 positions once: the song's end.
    assert dm2_length.song_seconds_of(dm2) == round(3 * 16 * ROW, 2)
    # The sample data ends the module.
    assert dm2.endswith(bytes(8 * 4) + b"\x01\x02\x03\x04")
    # A waveform is the 256 bytes from its place in the packed module (the
    # packer's player plays them from there) — zeros only past the file's end.
    at = raw.index(b"\x11\x22")
    want = raw[at:at + 256]
    want += bytes(256 - len(want))
    w = dm2.index(struct.pack(">I", 256) + b"\x11\x22") + 4
    assert dm2[w:w + 256] == want
    assert len(raw) - at < 256 and want.endswith(bytes(1))     # (this one runs past the end)


@pytest.mark.parametrize("bad", [
    b"",                                                    # too short
    bytes(64),                                              # empty track lists
    _dp(2, restart=3),                                      # odd restart
    _dp(2, restart=4),                                      # restart past the list
    _dp(1, track_block=5),                                  # a position names no block
    _dp(1, cut=33),                                         # the sample offsets cut off
])
def test_what_is_no_delta_packer_module(bad):
    assert not deltapacker.identify(bad)
    with pytest.raises(ValueError):
        deltapacker.to_dm2(bad)


def test_a_delta_music_2_module_is_no_delta_packer_module():
    head = bytearray(0xBCA)
    head[0xBBB] = 5
    head[0xBC6:0xBCA] = b".FNL"
    assert not deltapacker.identify(bytes(head) + bytes(4096))


# ── the length, by name ──────────────────────────────────────────────────────

@pytest.fixture
def tronic_conf(tmp_path, monkeypatch):
    """A uade conf with the Tronic and Delta Music 2.0 players, nothing remembered."""
    conf = tmp_path / "uade" / "eagleplayer.conf"
    (conf.parent / "players").mkdir(parents=True)
    conf.write_text("DeltaMusic2.0\tprefixes=dlm2,dm2\nTronic\tprefixes=dp,trc,tro,tronic\n")
    monkeypatch.setattr(uf, "conf_path", lambda: conf)
    monkeypatch.setattr(uf, "_map_memo", {"at": 0.0, "map": None})
    monkeypatch.setattr(uf, "_ARGS_CACHE", {})
    monkeypatch.setattr(dm2_length, "_CACHE", {})
    return conf


def test_a_delta_packer_module_named_for_the_tronic_player_has_its_length(tmp_path, tronic_conf):
    want = round(2 * 16 * ROW, 2)
    for name in ("song.dp", "dp.song", "song.tro"):
        f = tmp_path / name
        f.write_bytes(_dp(2))
        assert dm2_length.song_seconds(f) == want, name
        assert dm2_length.song_seconds(f, tune=1) is None
        assert uf.player_args(f, "/bin/uade123") == ["-n"], name    # the player's end ignored
    # A Tronic module that is no Delta Packer module: uade decides.
    other = tmp_path / "other.dp"
    other.write_bytes(bytes(4096))
    assert dm2_length.song_seconds(other) is None
    assert uf.player_args(other, "/bin/uade123") == []
    # Delta Packer content under another player's name is never looked at.
    mod = tmp_path / "song.mod"
    mod.write_bytes(_dp(2))
    assert dm2_length.song_seconds(mod) is None


# ── the real modules ─────────────────────────────────────────────────────────

def _real(name: str) -> Path:
    p = DATA / name
    if not p.is_file():
        pytest.skip(f"{p} is not here (internal test data)")
    return p


@pytest.mark.parametrize("name", sorted(REAL))
def test_the_real_modules_are_measured_to_their_song_end(name):
    raw = _real(name).read_bytes()
    assert deltapacker.identify(raw)
    assert dm2_length.song_seconds_of(deltapacker.to_dm2(raw)) == REAL[name]


UADE = shutil.which("uade123")


def _pcm(wav: Path) -> "list[int]":
    b = wav.read_bytes()
    i = b.find(b"data")
    n = struct.unpack("<I", b[i + 4:i + 8])[0]
    d = struct.unpack(f"<{n // 2}h", b[i + 8:i + 8 + n - (n % 2)])
    return [d[k] + d[k + 1] for k in range(0, len(d) - 1, 2)]          # mono


def _corr(x, y) -> float:
    num = sum(a * b for a, b in zip(x, y))
    den = math.sqrt(sum(a * a for a in x) * sum(b * b for b in y)) or 1.0
    return num / den


@pytest.mark.skipif(UADE is None, reason="uade123 is not installed")
def test_the_tronic_player_plays_on_past_its_own_end_and_the_song_starts_over_there(tmp_path):
    """The Tronic player says the song ended ~1.5 s early; with its end
    ignored (as SoniqBoom renders it) the song starts over exactly at the
    length the sequencer found."""
    src = _real("locomotion.dp")
    f = tmp_path / src.name
    f.write_bytes(src.read_bytes())
    L = REAL[src.name]
    out = tmp_path / "out.wav"
    r = subprocess.run([UADE, "-n", "-e", "wav", "-f", str(out), "-t", str(int(L) + 8), "--one", f.name],
                       cwd=tmp_path, capture_output=True, timeout=240,
                       env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin:/opt/homebrew/bin"})
    assert r.returncode == 0, r.stderr[-400:]
    m = _pcm(out)
    sr = 44100
    assert len(m) / sr > L + 4
    ref = m[int(0.5 * sr):int(4.5 * sr)]
    at_end = max(_corr(ref, m[int((L + 0.5) * sr) + lag:int((L + 0.5) * sr) + lag + len(ref)])
                 for lag in range(-2205, 2206, 147))
    mid = max(_corr(ref, m[int((L / 2) * sr) + lag:int((L / 2) * sr) + lag + len(ref)])
              for lag in range(-2205, 2206, 147))
    assert at_end > 0.9 and mid < 0.5, (at_end, mid)


@pytest.mark.skipif(UADE is None, reason="uade123 is not installed")
def test_the_scan_names_it_and_gives_its_length(tmp_path):
    from soniqboom.core import metadata as md
    src = _real("crystal.dp")
    f = tmp_path / src.name
    f.write_bytes(src.read_bytes())
    m = md.extract(f, "t1")
    g = (lambda k: m.get(k) if isinstance(m, dict) else getattr(m, k, None))
    assert g("format") == "Delta Packer"
    assert g("duration") == REAL["crystal.dp"]
    assert "Amiga" in (g("genre") or [])


def test_every_tronic_module_is_named_delta_packer_even_without_a_length(tronic_conf):
    """EaglePlayer's "Tronic" format is the Delta Packer format: an archive
    member (no length at scan: learned at its first play) is named so too,
    so the library keeps one format group."""
    from soniqboom.core import metadata as md
    d = md._extract_uade(Path("/x/pack.zip::song.dp"), "t1", {"playername": "TronicTracker(?)"})
    assert d["format"] == "Delta Packer"
    assert not d.get("duration")
    other = md._extract_uade(Path("/x/pack.zip::song.dm2"), "t2", {"playername": "DeltaMusic 2.0"})
    assert other["format"] == "DeltaMusic 2.0"
