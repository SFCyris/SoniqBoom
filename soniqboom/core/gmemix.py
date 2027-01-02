# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""gmemix: a libgme chiptune with some of its voices muted, from any point of
the tune, at once — the voice mixer's Mute / Solo mixes of a console tune
(``api/voices.py``), as ``soniqboom/native/sidmix`` makes a SID tune's.

A libgme render can't start part-way into a tune: a mix that mutes a voice
two minutes into a VGM rendered those two minutes first (about 7 s).  This
helper plays the tune once on the reference timeline with every voice heard
(``gme_voices.VoiceRender``: the very code the mixer's renders run), writing
nothing, and keeps a **checkpoint** every ``--every`` seconds: a forked copy
of itself, waiting on a pipe.  A **branch** — the tune from a checkpoint with
voices muted — is a fork of that checkpoint: it switches the voices off there
(``VoiceRender.set_audible``: libgme mutes at the output stage, the chip runs
on as before, so what follows is the render muted from the start; at most
the one 4096-frame block in hand when it switches, ~93 ms, is still the
checkpoint's) and renders on to the end.

It runs as its own process (``python -m soniqboom.core.gmemix``), never
inside the server: the server never forks.  It imports only ``gme_voices``
(with ``gme_render`` and ``openmpt_vu``: libgme / libopenmpt through ctypes)
and the standard library.  A fork that fails (a pids limit) skips that
checkpoint, or answers that branch with an error — the run goes on; on Linux
each checkpoint asks to be the first the out-of-memory killer takes.

    python -m soniqboom.core.gmemix --data FILE --subsong N --frames N
        --lead N --fade START_MS,LEN_MS [--every S] [--nice N] [--rm-data]

``--data``: the bytes libgme plays (``api/voices.gme_inputs``: a GYM
inflated); ``--rm-data`` removes that file once read.  ``--frames``: the
reference render's length (the end of the run and of every branch);
``--lead``: ``gme_voices.lead_in_frames``; ``--fade``: ``gme_voices.fade_ms``.

The protocol is sidmix's (``soniqboom/native/sidmix/README.md``): commands on
standard input, ``branch <id> <mask> <frame> <path>`` (bit v of ``mask`` =
voice v heard; the PCM, 16-bit little-endian stereo at 44.1 kHz from the
checkpoint's frame, goes to ``path``; the branch stops when ``path`` is
removed); events on standard output: ``ready 44100 2 <voices> <every>``,
``snap <frame>``, ``end <frame>``, ``branch <id> <frame> <pid>``,
``done <id> <frame>``, ``error <id> <message>``.  End of input ends the run
and the checkpoints; branches go on to their end.  Exit status 0 at the end
of input, 1 when the tune can't be played, 2 on usage.
"""
from __future__ import annotations

import argparse
import gc
import os
import select
import signal
import sys

RATE = 44100
CHANNELS = 2
_FRAME_BYTES = 4


def _say(line: str) -> None:
    """One event line: one write (well under PIPE_BUF), so the lines of the
    run, its checkpoints and its branches never interleave."""
    data = (line + "\n").encode("utf-8", "replace")
    try:
        os.write(1, data)
    except OSError:
        pass


def _oom_first() -> None:
    """Linux: be the first process the out-of-memory killer picks (a
    checkpoint is a spare copy; the server is not)."""
    try:
        with open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> "bool | OSError":
    """True once all of ``data`` is written; the error when a write failed."""
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
        except InterruptedError:
            continue
        except OSError as exc:
            return exc
        view = view[n:]
    return True


def _lines(fd: int, pending: bytearray, timeout: "float | None") -> "list[str] | None":
    """The whole lines that have come in on ``fd`` (waiting up to ``timeout``
    seconds, None: until some come); None at the end of its input."""
    out: list[str] = []
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
        except InterruptedError:
            continue
        if not ready:
            return out
        try:
            chunk = os.read(fd, 4096)
        except InterruptedError:
            continue
        if not chunk:
            return None if not out else out
        pending += chunk
        while b"\n" in pending:
            i = pending.index(b"\n")
            line = bytes(pending[:i]).decode("utf-8", "replace").strip()
            del pending[:i + 1]
            if line:
                out.append(line)
        if out:
            return out
        timeout = 0 if timeout is not None else None


class _Run:
    def __init__(self, render, total: int, every: int, rate: int = RATE):
        self.render = render
        self.rate = int(rate)                           # (frames per checkpoint second)
        self.pace = None                                # (a branch's pacing: fn(path, frame))
        self.total = int(total)
        self.every = max(1, int(every))
        self.frame = 0
        self.snaps: "list[tuple[int, int]]" = []       # (frame, the pipe to its process)
        self.pending = bytearray()

    # ── a branch: the checkpoint with voices muted, rendered to the end ──────
    def _branch(self, bid: str, mask: int, path: str, frame: int) -> None:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        except OSError as exc:
            _say(f"error {bid} cannot write {path}: {exc.strerror}")
            os._exit(1)
        self.render.set_audible(mask)
        while frame < self.total:
            if self.pace is not None:
                self.pace(path, frame)
            k = min(self.rate, self.total - frame)
            wrote = _write_all(fd, self.render.read(k))
            if wrote is not True:
                try:
                    if os.fstat(fd).st_nlink == 0:
                        os._exit(0)                     # (removed while it wrote: nobody wants it)
                except OSError:
                    os._exit(0)
                _say(f"error {bid} cannot write {path}: {wrote.strerror or wrote}")
                os._exit(1)
            frame += k
            try:
                if os.fstat(fd).st_nlink == 0:
                    os._exit(0)                         # (its file removed: nobody wants it)
            except OSError:
                os._exit(0)
        try:
            os.close(fd)
        except OSError as exc:
            _say(f"error {bid} cannot write {path}: {exc.strerror or exc}")
            os._exit(1)
        _say(f"done {bid} {frame}")
        os._exit(0)

    # ── a checkpoint: waits for branches of itself ───────────────────────────
    def _checkpoint(self, fd: int, frame: int) -> None:
        pending = bytearray()
        while True:
            lines = _lines(fd, pending, None)
            if lines is None:
                os._exit(0)
            for line in lines:
                parts = line.split(" ", 3)
                if len(parts) != 4 or parts[0] != "go":
                    continue
                bid, mask, path = parts[1], parts[2], parts[3]
                try:
                    m = int(mask)
                except ValueError:
                    continue
                try:
                    pid = os.fork()
                except OSError as exc:
                    _say(f"error {bid} fork: {exc.strerror}")
                    continue
                if pid == 0:
                    os.close(fd)
                    self._branch(bid, m, path, frame)
                _say(f"branch {bid} {frame} {pid}")

    def _take_checkpoint(self) -> None:
        try:
            r, w = os.pipe()
        except OSError as exc:
            _say(f"error - pipe: {exc.strerror}")
            return
        try:
            pid = os.fork()
        except OSError as exc:
            os.close(r)
            os.close(w)
            _say(f"error - fork: {exc.strerror}")
            return                              # (the run goes on without it)
        if pid == 0:
            # (a forked Python child does not keep SIGCHLD ignored — measured on
            # macOS: its branches stayed zombies — so the checkpoint sets it again)
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            _oom_first()
            os.close(w)
            for _f, snap_fd in self.snaps:
                os.close(snap_fd)                       # (the other checkpoints see the end of input)
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.close(null)
            self._checkpoint(r, self.frame)
        os.close(r)
        self.snaps.append((self.frame, w))
        _say(f"snap {self.frame}")

    # ── commands from the server ─────────────────────────────────────────────
    def _command(self, line: str) -> None:
        parts = line.split(" ", 4)
        if len(parts) != 5 or parts[0] != "branch":
            _say("error - bad command")
            return
        bid, mask, frame, path = parts[1], parts[2], parts[3], parts[4]
        try:
            m, at = int(mask), int(frame)
        except ValueError:
            _say("error - bad command")
            return
        go = f"go {bid} {m} {path}\n".encode("utf-8", "replace")
        # The last checkpoint at or before the frame; one whose process is gone
        # (its pipe refuses the write) is dropped and the one before it tried.
        while True:
            best = None
            for i, (f, _fd) in enumerate(self.snaps):
                if f <= at:
                    best = i
            if best is None:
                _say(f"error {bid} no checkpoint")
                return
            if _write_all(self.snaps[best][1], go) is True:
                return
            os.close(self.snaps[best][1])
            del self.snaps[best]

    def commands(self, timeout: "float | None") -> bool:
        """The commands in on standard input; False at its end."""
        lines = _lines(0, self.pending, timeout)
        if lines is None:
            return False
        for line in lines:
            self._command(line)
        return True

    def play(self) -> None:
        sec = 0
        open_ = True
        while open_ and self.frame < self.total:
            if sec % self.every == 0:
                self._take_checkpoint()
            open_ = self.commands(0)
            if not open_:
                break
            k = min(self.rate, self.total - self.frame)
            self.render.advance(k)
            self.frame += k
            sec += 1
        if open_:
            _say(f"end {self.frame}")
            while self.commands(None):
                pass
        for _f, fd in self.snaps:
            os.close(fd)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(prog="gmemix", add_help=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--subsong", type=int, default=0)
    ap.add_argument("--frames", type=int, required=True)
    ap.add_argument("--lead", type=int, default=0)
    ap.add_argument("--fade", default="0,0")
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--nice", type=int, default=0)
    ap.add_argument("--rm-data", action="store_true")
    try:
        a = ap.parse_args(argv)
        fade = tuple(int(x) for x in a.fade.split(","))
        if len(fade) != 2 or a.frames <= 0 or a.lead < 0 or a.every < 1 or not 0 <= a.nice <= 19:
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
        _say(f"error - cannot read the tune: {exc.strerror}")
        return 1
    finally:
        if a.rm_data:
            try:
                os.unlink(a.data)
            except OSError:
                pass
    from soniqboom.core import gme_voices
    if not gme_voices.is_available():
        _say("error - libgme is not available")
        return 1
    try:
        render = gme_voices.VoiceRender(data, a.subsong, (1 << 32) - 1,
                                        fade_at_ms=fade, lead_in=a.lead)
    except ValueError as exc:
        _say(f"error - {exc}")
        return 1
    # (checkpoints share the run's memory until it writes: no collector
    # passes touching every object)
    gc.collect()
    gc.freeze()
    gc.disable()
    _say(f"ready {RATE} {CHANNELS} {render.voices} {a.every}")
    _Run(render, a.frames, a.every).play()
    return 0


if __name__ == "__main__":
    sys.exit(main())
