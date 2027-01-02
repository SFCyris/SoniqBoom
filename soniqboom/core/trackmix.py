# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""trackmix: a tracker module with some of its channels muted, from any point
of the tune, at once — the voice mixer's Mute / Solo mixes of a tracker tune
(``api/voices.py``), as ``core/gmemix`` makes a libgme tune's.

The run plays the module once with every channel heard —
``tracker_voices.TrackerRender``, libopenmpt as openmpt123 renders the
reference (same ctls, subsong, repeat count, 50 ms reads, the capture's fade)
— and keeps a checkpoint every ``--every`` seconds (gmemix's: a forked copy
waiting on a pipe).  A branch mutes the channels left out (libopenmpt's own
channel mute) at its checkpoint and renders on to the end.

The run checks itself: each second it renders is compared with the cached
reference render (``--ref``, its WAV: 32-bit float stereo at ``--rate``).  A
difference above ``TOLERANCE`` (half a 16-bit step: never the same settings)
ends the run with ``error - differs from the reference at frame <n> (by <d>)``
— the server then offers no mix of that render (``api/voices.py``).  The
reference is opened for each second's comparison (no descriptor kept by the
run, its checkpoints or branches).  A branch renders no further than the
frame in ``<path>.want`` when the server writes one (``pace``): a mix kept
but not heard stops growing.

    python -m soniqboom.core.trackmix --data FILE --frames N --ref WAV
        [--subsong N] [--repeat N] [--ctl K=V ...] [--fade START,LEN]
        [--rate 48000] [--every S] [--nice N] [--rm-data]

The protocol is gmemix's (``soniqboom/native/sidmix/README.md``): ``branch
<id> <mask> <frame> <path>`` (bit c of ``mask`` = channel c heard; the PCM —
32-bit float little-endian stereo at ``--rate`` — from the checkpoint's frame
goes to ``path``); events ``ready <rate> 2 <channels> <every> f32``, ``snap``,
``end``, ``branch``, ``done``, ``error``.  Exit status 0 at the end of input,
1 when the module can't be played, 2 on usage, 3 when the run differs from
the reference.
"""
from __future__ import annotations

import argparse
import array
import gc
import os
import signal
import struct
import sys
import time

from soniqboom.core import gmemix

# The largest difference from the reference counted as the same render: half
# a 16-bit step.  (libopenmpt read in other blocks than openmpt123's differs by
# up to ~4.6e-6 — measured; another setting by far more.)
TOLERANCE = 2.0 ** -16


def ref_layout(path: str) -> "tuple[int, int, int, int] | None":
    """``(data offset, frames, rate, channels)`` of a 32-bit float WAV, or
    None for anything else."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536)
            size = os.fstat(fh.fileno()).st_size
    except OSError:
        return None
    if len(head) < 44 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, tag, ch, rate, bits = 12, 0, 0, 0, 0
    while pos + 8 <= len(head):
        cid, n = head[pos:pos + 4], struct.unpack_from("<I", head, pos + 4)[0]
        if cid == b"fmt " and pos + 24 <= len(head):
            tag, ch, rate = struct.unpack_from("<HHI", head, pos + 8)
            bits = struct.unpack_from("<H", head, pos + 22)[0]
            if tag == 0xFFFE and pos + 34 <= len(head):          # (WAVE_FORMAT_EXTENSIBLE)
                tag = struct.unpack_from("<H", head, pos + 32)[0]
        if cid == b"data":
            if tag != 3 or bits != 32 or not ch:
                return None
            off = pos + 8
            if 0 < n < 0xFFFFFFFF:
                size = min(size, off + n)
            return off, (size - off) // (4 * ch), rate, ch
        pos += 8 + n + (n & 1)
    return None


def max_diff(a: bytes, b: bytes) -> float:
    """The largest difference of two float32 sample runs."""
    x, y = array.array("f"), array.array("f")
    x.frombytes(a)
    y.frombytes(b)
    return max((abs(p - q) for p, q in zip(x, y)), default=0.0)


def pace(path: str, frame: int) -> None:
    """A branch waits while it is past what the server wants rendered: the
    frame in ``<path>.want`` (rewritten as the mix is read — a held mix
    nobody reads stops growing); none: no limit.  Ends the branch when its
    file is removed meanwhile."""
    while True:
        try:
            with open(path + ".want", "rb") as fh:
                want = int(fh.read().strip() or b"0")
        except (OSError, ValueError):
            return
        if frame < want:
            return
        if not os.path.exists(path):
            os._exit(0)
        time.sleep(0.05)


class _Checked:
    """A ``TrackerRender`` whose run (``advance``) is compared with the
    reference render as it goes; branches (``read``) are not.  The reference
    is opened for each second (no descriptor held by the run, its checkpoints
    and branches: an evicted reference frees its disk)."""

    def __init__(self, render, ref_path: str, ref_off: int):
        self.render, self.path, self.off = render, ref_path, ref_off
        self.voices = render.voices
        self.worst = 0.0

    def set_audible(self, mask: int) -> None:
        self.render.set_audible(mask)

    def read(self, frames: int) -> bytes:
        return self.render.read(frames)

    def advance(self, frames: int) -> None:
        first = self.render.frame
        got = self.render.read(frames)
        try:
            fd = os.open(self.path, os.O_RDONLY)
            try:
                want = os.pread(fd, len(got), self.off + first * 8)
            finally:
                os.close(fd)
        except OSError as exc:
            gmemix._say(f"error - cannot read the reference: {exc.strerror}")
            os._exit(1)
        if got == want:
            return
        if len(want) < len(got):
            want += bytes(len(got) - len(want))
        d = max_diff(got, want)
        self.worst = max(self.worst, d)
        if d > TOLERANCE:
            x, y = array.array("f"), array.array("f")
            x.frombytes(got)
            y.frombytes(want)
            at = next((i for i, (p, q) in enumerate(zip(x, y)) if abs(p - q) > TOLERANCE), 0)
            gmemix._say(f"error - differs from the reference at frame {first + at // 2} (by {d:.3g})")
            os._exit(3)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="trackmix", add_help=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--frames", type=int, required=True)
    ap.add_argument("--ref", required=True)
    ap.add_argument("--subsong", type=int, default=None)
    ap.add_argument("--repeat", type=int, default=0)
    ap.add_argument("--ctl", action="append", default=[])
    ap.add_argument("--fade", default="0,0")
    ap.add_argument("--rate", type=int, default=48000)
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--nice", type=int, default=0)
    ap.add_argument("--rm-data", action="store_true")
    try:
        a = ap.parse_args(argv)
        fade = tuple(int(x) for x in a.fade.split(","))
        ctls = [tuple(c.split("=", 1)) for c in a.ctl]
        if (len(fade) != 2 or a.frames <= 0 or a.every < 1 or not 0 <= a.nice <= 19
                or a.rate <= 0 or any(len(c) != 2 for c in ctls)):
            raise ValueError
    except (SystemExit, ValueError):
        return 2
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)     # (checkpoints and branches reap themselves)
    if a.nice:
        try:
            os.nice(a.nice)
        except OSError:
            pass
    try:
        with open(a.data, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        gmemix._say(f"error - cannot read the tune: {exc.strerror}")
        return 1
    finally:
        if a.rm_data:
            try:
                os.unlink(a.data)
            except OSError:
                pass
    lay = ref_layout(a.ref)
    if lay is None or lay[2] != a.rate or lay[3] != 2:
        gmemix._say("error - the reference is not a float stereo render at that rate")
        return 1
    from soniqboom.core import tracker_voices
    try:
        render = tracker_voices.TrackerRender(
            data, subsong=a.subsong, repeat=a.repeat, ctls=ctls, frames=a.frames,
            fade=fade, rate=a.rate)
    except ValueError as exc:
        gmemix._say(f"error - {exc}")
        return 1
    # (checkpoints share the run's memory until it writes: no collector
    # passes touching every object)
    gc.collect()
    gc.freeze()
    gc.disable()
    gmemix._say(f"ready {a.rate} 2 {render.voices} {a.every} f32")
    run = gmemix._Run(_Checked(render, a.ref, lay[0]), min(a.frames, lay[1]), a.every, rate=a.rate)
    run.pace = pace
    run.play()
    return 0


if __name__ == "__main__":
    sys.exit(main())
