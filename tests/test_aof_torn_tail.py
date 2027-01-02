# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A partial last record in library.aof (a stop cut short in the middle of a
write, a full disk) never takes the next record with it: the start cuts it
off into the quarantine (``persistence.mend_aof_tail``), and a write that
fails part-way removes its own bytes (``AOFWriter._undo_partial_write``)."""
from __future__ import annotations

import errno
import json
import os
import threading
import time
from pathlib import Path

import pytest

from soniqboom.core import aof as aof_mod
from soniqboom.core import merger, persistence

TORN = b'{"op": "record_play", "ts": 7, "id": "t1", "u'


def _lib(d: Path) -> None:
    state = {"db_version": persistence.DB_VERSION,
             "tracks": {t: {"id": t, "path": f"/m/{t}.mp3", "title": t} for t in ("t1", "t2")}}
    (d / "library.json").write_text(json.dumps(state))


def _rec(tid: str, ts: int) -> bytes:
    return (json.dumps({"op": "record_play", "ts": ts, "id": tid, "uid": ""}) + "\n").encode()


def _count(state: dict, tid: str) -> int:
    return ((state.get("play_stats", {}).get("") or {}).get(tid) or {}).get("count", 0)


def _boot(d: Path) -> dict:
    state = persistence.load_snapshot(d)
    persistence.replay_aof(state, d)
    return state


@pytest.fixture()
def store():
    from soniqboom.core import store as store_mod
    old = store_mod._store
    store_mod._store = None
    yield
    store_mod._store = old


def _run(d: Path, *plays: str) -> None:
    """One server run: start, play ``plays``, stop (the journal flushed)."""
    from soniqboom.core.aof import AOFWriter
    from soniqboom.core.store import get_store
    persistence.init_persistence(d)
    st = get_store()
    w = AOFWriter(d / "library.aof")
    st._aof_append = w.append
    for tid in plays:
        st.record_play(tid, uid="")
    w.stop()
    st._aof_append = None


# ── The start cuts a partial last record off ────────────────────────────────

@pytest.mark.parametrize("then", ["next start", "merge"])
def test_the_first_record_after_a_torn_tail_survives(tmp_path, store, then):
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + TORN)               # the last stop cut short in a write
    ino = aof.stat().st_ino
    _run(tmp_path, "t2")                                # this run's first record
    data = aof.read_bytes()
    if then == "merge":
        merger._do_merge(tmp_path)
        assert aof.stat().st_size == 0
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)
    assert data.startswith(_rec("t1", 5)) and TORN not in data
    assert data.count(b"\n") == 2
    if then == "next start":
        assert aof.stat().st_ino == ino                 # cut in place, not rewritten
    q = [json.loads(line) for line in (tmp_path / "library.aof.quarantine").read_text().splitlines()]
    assert len(q) == 1 and q[0]["raw"] == TORN.decode() and "partial" in q[0]["reason"]


def test_the_cut_is_logged_once_and_counted(tmp_path, store, caplog):
    _lib(tmp_path)
    (tmp_path / "library.aof").write_bytes(_rec("t1", 5) + TORN)
    with caplog.at_level("WARNING", logger="soniqboom.core.persistence"):
        persistence.init_persistence(tmp_path)
    warned = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warned) == 1, [r.getMessage() for r in warned]
    assert "partial record" in warned[0].getMessage()
    assert persistence.aof_quarantine_count() == 1


def test_a_torn_tail_with_no_whole_line_before_it_is_cut_to_empty(tmp_path, store):
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(b"\0" * 300)                        # a power cut's zero-filled block
    _run(tmp_path, "t2")
    assert _count(_boot(tmp_path), "t2") == 1
    lines = aof.read_bytes().splitlines()
    assert len(lines) == 1 and b"\0" not in lines[0]


def test_a_torn_tail_the_snapshot_already_holds_is_not_cut(tmp_path, store):
    """A merge read the torn AOF, saved the snapshot with its mark and died
    before dropping the bytes: cut, the AOF would no longer match the mark
    and every record in it would be applied a second time."""
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + TORN)
    state = {"db_version": persistence.DB_VERSION,
             "tracks": {t: {"id": t, "path": f"/m/{t}.mp3", "title": t} for t in ("t1", "t2")},
             persistence.AOF_MARK: persistence.aof_mark(aof.read_bytes())}
    persistence.replay_aof(state, tmp_path, b"\n".join(aof.read_bytes().split(b"\n")[:1]),
                           quarantine=False)                # (the merge applied the play)
    (tmp_path / "library.json").write_text(json.dumps(state))
    assert _count(_boot(tmp_path), "t1") == 1
    _run(tmp_path, "t2")
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)
    assert merger._do_merge(tmp_path) == 1
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)


def test_a_partial_record_the_late_records_left_is_mended_too(tmp_path, store, monkeypatch):
    """Adding a restart's set-aside records failed part-way: the start mends
    after that, so this run's first record is not appended to it."""
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5))
    monkeypatch.setattr(persistence, "adopt_exec_late_records",
                        lambda d, held=None: aof.write_bytes(aof.read_bytes() + TORN) and 0)
    _run(tmp_path, "t2")
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)


@pytest.mark.parametrize("content", [None, b"", b"__whole__"])
def test_an_aof_that_ends_cleanly_is_not_touched(tmp_path, store, content):
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    if content is not None:
        aof.write_bytes(_rec("t1", 5) + _rec("t2", 6) if content == b"__whole__" else content)
        os.utime(aof, ns=(1_000_000_000, 1_000_000_000))
        before = aof.stat()
    assert persistence.mend_aof_tail(tmp_path) == 0
    persistence.init_persistence(tmp_path)
    if content is None:
        assert not aof.exists()
    else:
        after = aof.stat()
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == \
               (before.st_ino, before.st_size, before.st_mtime_ns)
    assert not (tmp_path / "library.aof.quarantine").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a read-only file for writing")
def test_a_clean_read_only_aof_is_only_read(tmp_path):
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5))
    aof.chmod(0o444)
    try:
        assert persistence.mend_aof_tail(tmp_path) == 0      # no open for writing
    finally:
        aof.chmod(0o644)


def test_a_whole_last_record_without_its_line_end_is_kept(tmp_path, store):
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + _rec("t1", 6)[:-1])  # only the "\n" missing
    _run(tmp_path, "t2")
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (2, 1)
    assert not (tmp_path / "library.aof.quarantine").exists()


def test_without_a_quarantine_the_tail_is_ended_not_cut(tmp_path, store, monkeypatch):
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + TORN)
    (tmp_path / "library.aof.quarantine").mkdir()         # can't be opened for writing
    assert persistence.mend_aof_tail(tmp_path) == 0
    assert aof.read_bytes() == _rec("t1", 5) + TORN + b"\n"


def test_the_start_waits_for_a_merge_before_it_mends(tmp_path, store, monkeypatch):
    """A merge holds the library's locks from its read of the AOF to its drop:
    a cut while it is under way would shift what the drop removes.  The start
    waits for it (``init_persistence`` takes the same locks), and the first
    record of the run survives either way."""
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + TORN)
    in_merge, go_on = threading.Event(), threading.Event()
    real_write = persistence.write_library_file

    def slow_write(*a, **k):
        in_merge.set()
        assert go_on.wait(10)
        return real_write(*a, **k)

    monkeypatch.setattr(persistence, "write_library_file", slow_write)
    merged: list = []
    m = threading.Thread(target=lambda: merged.append(merger._do_merge(tmp_path)))
    m.start()
    assert in_merge.wait(10)                             # the merge read the torn AOF
    started = threading.Thread(target=persistence.init_persistence, args=(tmp_path,))
    started.start()
    time.sleep(0.3)
    assert started.is_alive()                            # waits for the merge …
    assert aof.read_bytes() == _rec("t1", 5) + TORN      # … and cut nothing meanwhile
    go_on.set()
    m.join(10)
    started.join(10)
    assert merged == [1] and not started.is_alive()
    from soniqboom.core.aof import AOFWriter
    from soniqboom.core.store import get_store
    w = AOFWriter(aof)
    get_store()._aof_append = w.append
    get_store().record_play("t2", uid="")
    w.stop()
    get_store()._aof_append = None
    assert merger._do_merge(tmp_path) == 1
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)


def test_the_start_waits_for_a_merge_in_another_process(tmp_path, store):
    """The merger process (and the bundled app's merge child) hold the
    cross-process lock (``library.lock``) from read to drop: the start waits
    for it before it touches the AOF."""
    import subprocess
    import sys
    import textwrap
    _lib(tmp_path)
    aof = tmp_path / "library.aof"
    aof.write_bytes(_rec("t1", 5) + TORN)
    code = textwrap.dedent(f"""
        import time
        from pathlib import Path
        from soniqboom.core.persistence import _library_flock
        with _library_flock(Path({str(tmp_path)!r})):
            print("held", flush=True)
            time.sleep(0.8)
            print(Path({str(aof)!r}).read_bytes().hex(), flush=True)
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                            cwd=str(Path(__file__).resolve().parents[1]))
    try:
        assert proc.stdout.readline().strip() == "held"
        t0 = time.monotonic()
        persistence.init_persistence(tmp_path)
        assert time.monotonic() - t0 >= 0.3
        seen = bytes.fromhex(proc.stdout.readline().strip())
        assert seen == _rec("t1", 5) + TORN              # untouched while the lock was held
        assert aof.read_bytes() == _rec("t1", 5)         # mended after
    finally:
        proc.wait(5)


# ── A write that fails part-way (ENOSPC) ────────────────────────────────────

def _failing_write(monkeypatch, fd_of, cut_at: int):
    """``os.write`` on the AOF's descriptor: the first call places ``cut_at``
    bytes and returns; the next one fails with ENOSPC; then the disk has room."""
    real = os.write
    calls = {"n": 0}

    def fake(fd, data):
        if fd != fd_of():
            return real(fd, data)
        calls["n"] += 1
        if calls["n"] == 1:
            return real(fd, bytes(data[:cut_at]))
        if calls["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(aof_mod.os, "write", fake)


@pytest.mark.parametrize("cut_in", ["first record", "second record"])
def test_a_write_that_fails_part_way_leaves_no_partial_record(tmp_path, monkeypatch, cut_in):
    _lib(tmp_path)
    path = tmp_path / "library.aof"
    path.write_bytes(_rec("t1", 1))
    w = aof_mod.AOFWriter(path)
    w.append("record_play", id="t1", ts=2, uid="")
    w.append("record_play", id="t2", ts=3, uid="")
    first = len(w._buffer[0].encode())
    _failing_write(monkeypatch, lambda: w._fd, first // 2 if cut_in == "first record" else first + 5)
    w._ensure_fd()
    w.flush_sync()                                       # fails part-way: records kept
    assert w.buffer_depth == 2
    assert path.read_bytes() == _rec("t1", 1)            # its bytes removed again
    w.flush_sync()                                       # room again
    w.stop()
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (2, 1)
    assert not (tmp_path / "library.aof.quarantine").exists()


def test_whole_records_a_failed_write_left_are_not_written_twice(tmp_path, monkeypatch):
    _lib(tmp_path)
    path = tmp_path / "library.aof"
    w = aof_mod.AOFWriter(path)
    w.append("record_play", id="t1", ts=2, uid="")
    w.append("record_play", id="t2", ts=3, uid="")
    first = len(w._buffer[0].encode())
    _failing_write(monkeypatch, lambda: w._fd, first + 5)    # record 1 whole + 5 bytes
    monkeypatch.setattr(aof_mod.os, "ftruncate",
                        lambda fd, n: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    w._ensure_fd()
    w.flush_sync()
    assert w.buffer_depth == 1                                # record 1 is in the AOF
    w.flush_sync()
    w.stop()
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 1)
    assert persistence.aof_quarantine_count() == 1            # the 5 bytes


def test_a_partial_write_that_cant_be_removed_is_followed_by_a_line_end(tmp_path, monkeypatch):
    _lib(tmp_path)
    path = tmp_path / "library.aof"
    w = aof_mod.AOFWriter(path)
    w.append("record_play", id="t1", ts=2, uid="")
    w.append("record_play", id="t2", ts=3, uid="")
    _failing_write(monkeypatch, lambda: w._fd, 10)
    monkeypatch.setattr(aof_mod.os, "ftruncate",
                        lambda fd, n: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    w._ensure_fd()
    w.flush_sync()
    assert w._fresh_line and len(path.read_bytes()) == 10
    w.flush_sync()
    assert not w._fresh_line
    w.append("record_play", id="t2", ts=4, uid="")
    w.stop()
    lines = path.read_bytes().split(b"\n")
    assert len(lines[0]) == 10 and json.loads(lines[1])["ts"] == 2   # a line of its own
    state = _boot(tmp_path)
    assert (_count(state, "t1"), _count(state, "t2")) == (1, 2)
    assert persistence.aof_quarantine_count() == 1        # only the partial record
