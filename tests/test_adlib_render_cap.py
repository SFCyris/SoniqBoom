"""GitHub #52: an AdLib tune whose player never reports its end (Debian AdPlug
2.3.3's Westwood ADL player loops Dune II forever) is stopped at
``stream._ADLIB_MAX_S`` with a fade, instead of rendering at ~50x real time
until the timeout.  A stand-in ``adplay`` (a Python script taking adplay's
arguments) plays a tone forever, or for ``FAKE_ADPLAY_SECONDS``."""
from __future__ import annotations

import os
import shutil
import struct
import sys
import time
from pathlib import Path

import pytest

from soniqboom.api import stream

FAKE = r'''import os, struct, sys
a = sys.argv[1:]
dev = a[a.index("-d") + 1]
rate = int(a[a.index("-f") + 1])
secs = float(os.environ.get("FAKE_ADPLAY_SECONDS", "0"))   # 0: forever
fd = os.open(dev, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600) if dev != "/dev/fd/3" else 3
def w(b):
    while b:
        b = b[os.write(fd, b):]
# A header as adplay writes it into a pipe: sizes not known yet.
w(b"RIFF" + struct.pack("<I", 0) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, rate,
  rate * 4, 4, 16) + b"data" + struct.pack("<I", 0))
period = max(2, rate // 440)
frame = struct.pack("<hh", 12000, 12000) * (period // 2) + struct.pack("<hh", -12000, -12000) * (period - period // 2)
second = frame * (rate // period)
done = 0.0
while not secs or done < secs - 0.01:
    w(second)
    done += (rate // period) * period / rate
'''


def _fake_adplay(tmp_path: Path) -> str:
    # (a shell wrapper: the interpreter's path may hold spaces, which a
    # ``#!`` line can't)
    (tmp_path / "fake_adplay.py").write_text(FAKE)
    p = tmp_path / "adplay"
    p.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{tmp_path / "fake_adplay.py"}" "$@"\n')
    p.chmod(0o755)
    return str(p)


def _wav_seconds_and_tail_peak(p: Path) -> "tuple[float, int]":
    data = p.read_bytes()
    i = data.index(b"data") + 8
    pcm = data[i:]
    n = len(pcm) // 4
    tail = struct.unpack(f"<{min(n, 64) * 2}h", pcm[-min(n, 64) * 4:])
    return n / 44100, max(abs(v) for v in tail)


def _no_fake_left(tmp_path: Path) -> bool:
    """No process still runs the stand-in (its path is on its command line)."""
    import subprocess
    out = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
    return str(tmp_path / "fake_adplay.py") not in out


@pytest.fixture(params=["piped", "adplay-alone"])
def mode(request, monkeypatch):
    if request.param == "piped":
        if not shutil.which("ffmpeg"):
            pytest.skip("ffmpeg not installed")
        monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: False)
    else:
        # The macOS app's path: adplay writes the 44.1 kHz WAV itself.
        monkeypatch.setattr("soniqboom.core.merger._is_bundled", lambda: True)
    return request.param


@pytest.mark.asyncio
async def test_an_endless_adlib_tune_stops_at_the_cap_faded(monkeypatch, tmp_path, mode):
    monkeypatch.setattr(stream, "_rtmp", lambda: str(tmp_path))
    monkeypatch.setattr(stream, "_ADLIB_MAX_S", 3.0)
    monkeypatch.setattr(stream, "_ADLIB_CAP_FADE_S", 1.0)
    monkeypatch.delenv("FAKE_ADPLAY_SECONDS", raising=False)
    tune = tmp_path / "endless.adl"
    tune.write_bytes(b"\0" * 64)
    t0 = time.monotonic()
    out = await stream._render_adlib_one(_fake_adplay(tmp_path), tune, 0)
    took = time.monotonic() - t0
    try:
        secs, tail_peak = _wav_seconds_and_tail_peak(out)
        assert abs(secs - 3.0) < 0.01, secs          # cut at the cap, not at the timeout
        assert tail_peak < 200, tail_peak            # faded out (the tone is ±12000)
        assert took < 60, took
        assert _no_fake_left(tmp_path)               # the renderer was stopped
    finally:
        out.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_a_tune_that_ends_by_itself_is_not_cut_or_faded(monkeypatch, tmp_path, mode):
    monkeypatch.setattr(stream, "_rtmp", lambda: str(tmp_path))
    monkeypatch.setattr(stream, "_ADLIB_MAX_S", 30.0)
    monkeypatch.setenv("FAKE_ADPLAY_SECONDS", "2")
    tune = tmp_path / "short.adl"
    tune.write_bytes(b"\0" * 64)
    out = await stream._render_adlib_one(_fake_adplay(tmp_path), tune, 0)
    try:
        secs, tail_peak = _wav_seconds_and_tail_peak(out)
        assert 1.9 < secs < 2.1, secs
        assert tail_peak > 5000, tail_peak            # no fade on a tune that ended
    finally:
        out.unlink(missing_ok=True)
