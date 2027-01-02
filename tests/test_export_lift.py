# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A quiet render's Logic Pro export raised to near full scale
(``export_daw.lift``, ``_lift_wav``, ``stream._gain_args``)."""
from __future__ import annotations

import array
import struct
from pathlib import Path

from soniqboom.api import export_audio as ex
from soniqboom.api import export_daw
from soniqboom.api import stream as _s


def _wav(path: Path, samples: "list[int]", *, channels: int = 2, rate: int = 44100) -> Path:
    a = array.array("h", samples)
    body = a.tobytes()
    head = (b"RIFF" + struct.pack("<I", 36 + len(body)) + b"WAVE" + b"fmt "
            + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
            + b"data" + struct.pack("<I", len(body)))
    path.write_bytes(head + body)
    return path


def _ref(path: Path, gain: float = 1.0):
    return ex._Ref(path, ex._wav_info(path), gain)


def test_a_quiet_render_is_raised_by_a_power_of_two_to_near_full_scale(tmp_path):
    # (FEND.MGS, kssrender: its full mix peaks at 1591 — −26.3 dBFS)
    ref = _ref(_wav(tmp_path / "q.wav", [0, 1591, -1200, 300] * 1000))
    g = export_daw.lift(ref)
    assert g == 16.0                                   # (×16: +24.1 dB, the peak at −2.2 dBFS)
    assert 1591 * g <= 32768 * export_daw._LIFT_TO < 1591 * g * 2


def test_a_loud_or_overloaded_render_and_a_silent_one_are_left_as_they_are(tmp_path):
    loud = _ref(_wav(tmp_path / "l.wav", [0, 20000, -18000] * 100))
    assert export_daw.lift(loud) == 1.0                 # (−4.3 dBFS: ×2 would clip)
    over = _ref(_wav(tmp_path / "o.wav", [0, 100] * 100), gain=0.8)
    assert export_daw.lift(over) == 1.0                 # (render_gain lowers that one)
    silent = _ref(_wav(tmp_path / "s.wav", [0] * 400))
    assert export_daw.lift(silent) == 1.0
    tiny = _ref(_wav(tmp_path / "t.wav", [0, 1, -1] * 100))
    assert export_daw.lift(tiny) == export_daw._LIFT_MAX   # (at most ×64)


def test_a_recorded_instruments_wav_is_raised_in_place_its_header_kept(tmp_path):
    p = _wav(tmp_path / "i.wav", [0, 100, -200, 300, -1000, 7], channels=1)
    before = p.read_bytes()
    export_daw._lift_wav(p, 16.0)
    after = p.read_bytes()
    assert len(after) == len(before) and after[:44] == before[:44]
    got = array.array("h")
    got.frombytes(after[44:])
    assert list(got) == [0, 1600, -3200, 4800, -16000, 112]       # (×16 exactly)
    # (one that would clip: raised only to just under full scale)
    q = _wav(tmp_path / "c.wav", [0, 4000, -8000], channels=1)
    export_daw._lift_wav(q, 16.0)
    got = array.array("h")
    got.frombytes(q.read_bytes()[44:])
    assert max(abs(x) for x in got) <= 32767 and abs(got[2]) > 30000


def test_the_gain_reaches_ffmpeg_above_one_too():
    assert _s._gain_args(["-c:a", "flac"], 1.0) == ["-c:a", "flac"]
    assert _s._gain_args(["-c:a", "flac"], 0.5) == ["-af", "volume=0.500000", "-c:a", "flac"]
    assert _s._gain_args(["-af", "pan=stereo"], 16.0) == ["-af", "volume=16.000000,pan=stereo"]


async def test_raised_instruments_skip_the_ones_cut_from_raised_tracks(tmp_path):
    a = _wav(tmp_path / "a.wav", [100, -100], channels=1)
    b = _wav(tmp_path / "b.wav", [100, -100], channels=1)
    made = [("Sampler Instruments/A.exs", tmp_path / "a.exs"),
            ("Sampler Instruments/Samples/A.wav", a),
            ("Sampler Instruments/Samples/B.wav", b), ("T.mid", tmp_path / "t.mid")]
    await export_daw._lift_instruments(made, 4.0, skip=[b])
    ga, gb = array.array("h"), array.array("h")
    ga.frombytes(a.read_bytes()[44:])
    gb.frombytes(b.read_bytes()[44:])
    assert list(ga) == [400, -400] and list(gb) == [100, -100]
