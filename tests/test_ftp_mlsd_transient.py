# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A passing MLSD error (a busy NAS answering "425 PASV: Address already in
use") no longer sends a folder of an MLSD share to LIST at once.

Before: any MLSD exception listed that folder with LIST in the same call.
LIST dates are coarse (minutes; midnight once a file is older than about six
months), so every older file in it looked changed against its stored MLSD
time: re-read, and its cached copy, renders and waveform dropped.

Now (``FTPFileSource._list_entries``):
  * a passing error (``_mlsd_transient``: 4xx, a dropped connection) is tried
    once more before LIST;
  * every entry a LIST listing gives carries ``DirEntry.coarse`` and its
    precision (``mtime_res``: the minute, or the day for an older file) —
    whatever this process knows of the share's MLSD, so a restart changes
    nothing; the scanner compares it with the stored time at that
    precision (tests/test_remote_scan_coarse_drift.py);
  * ``mdtm()`` tells a precise date; a 4xx reply to it keeps the
    connection.
The 500/502 latch itself is unchanged (tests/test_ftp_mlsd_latch.py).
"""
from __future__ import annotations

import ftplib
import logging
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from _ftp_server import FtpServer  # noqa: E402

from soniqboom.core import filesource as F  # noqa: E402
from soniqboom.core.filesource import DirEntry, FTPFileSource  # noqa: E402


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(F, "_MLSD_RETRY_PAUSE_S", 0.0, raising=False)


def _src():
    # Construction is connection-free (the pool is lazy) — safe with a bogus host.
    return FTPFileSource("nonexistent.invalid", "u", "p", 21, "/")


def _wire(src, mlsd_errors):
    """Shadow the two listing methods: MLSD raises the queued errors in turn,
    then answers; LIST always answers.  Returns the call log."""
    calls: list[str] = []
    queue = list(mlsd_errors)

    def _mlsd(ap, lane="scan"):
        calls.append("MLSD")
        if queue:
            raise queue.pop(0)
        return [DirEntry(name="m.mod", path=ap + "/m.mod", is_dir=False,
                         size=10, mtime=1_600_000_037.0)]

    def _list(ap, lane="scan"):
        calls.append("LIST")
        return [DirEntry(name="m.mod", path=ap + "/m.mod", is_dir=False,
                         size=10, mtime=1_599_955_200.0)]
    src._list_via_mlsd = _mlsd
    src._list_via_list = _list
    return calls


@pytest.mark.parametrize("exc,want", [
    (ftplib.error_temp("425 PASV: Address already in use"), True),
    (ftplib.error_temp("421 Timeout"), True),
    (ftplib.error_reply("226 stray reply"), True),
    (ConnectionResetError(54, "Connection reset by peer"), True),
    (BrokenPipeError(32, "Broken pipe"), True),
    (EOFError(), True),
    (TimeoutError("FTP pool acquire timed out"), False),
    (ftplib.error_perm("500 OOPS"), False),
    (ftplib.error_perm("502 not implemented"), False),
    (ftplib.error_perm("550 No such file"), False),
    (ftplib.error_perm("530 Not logged in"), False),
    (ValueError("weird"), False),
])
def test_transient_predicate(exc, want):
    assert F._mlsd_transient(exc) is want


def test_425_retries_mlsd_before_list():
    src = _src()
    calls = _wire(src, [ftplib.error_temp("425 PASV: Address already in use")])
    out = src._list_entries("/Music")
    assert calls == ["MLSD", "MLSD"]               # retried, LIST never asked
    assert src.mlsd_retries == 1
    assert [(e.path, e.mtime, e.coarse) for e in out] == [("/Music/m.mod", 1_600_000_037.0, False)]
    assert src._use_mlsd is True and src._mlsd_fail_streak == 0


def test_two_425_fall_to_list_and_mark_entries_coarse(caplog):
    src = _src()
    calls = _wire(src, [ftplib.error_temp("425 PASV: Address already in use")] * 2)
    with caplog.at_level(logging.INFO, logger="soniqboom.core.filesource"):
        out = src._list_entries("/Music")
    assert calls == ["MLSD", "MLSD", "LIST"]
    assert [e.coarse for e in out] == [True]
    assert src._use_mlsd is True                   # a 425 never latches
    text = caplog.text
    assert "this folder was listed with LIST" in text
    assert "not supported" not in text             # (the old, wrong wording)


def test_list_after_an_mlsd_success_is_coarse_even_for_a_one_off_500():
    # A vsftpd "500 OOPS" on a share whose MLSD worked: the LIST dates are
    # coarse against its stored MLSD times.
    src = _src()
    calls = _wire(src, [])
    assert [e.coarse for e in src._list_entries("/A")] == [False]
    _wire(src, [ftplib.error_perm("500 OOPS: priv_sock_get_result")])
    out = src._list_entries("/B")
    assert [e.coarse for e in out] == [True]
    assert calls == ["MLSD"]


def test_mlsd_less_source_lists_coarse_before_and_after_the_latch():
    # 500/502 from the start: LIST entries are coarse all the same (the
    # scanner compares them with stored LIST dates at their precision).
    src = _src()
    calls = _wire(src, [ftplib.error_perm("502 Command not implemented")] * 3)
    first = src._list_entries("/A")             # streak 1
    second = src._list_entries("/B")            # streak 2 → latched
    assert src._use_mlsd is False
    third = src._list_entries("/C")             # latched: LIST only
    assert [e.coarse for e in first + second + third] == [True, True, True]
    assert calls == ["MLSD", "LIST", "MLSD", "LIST", "LIST"]   # 5xx: no retry
    assert src.mlsd_retries == 0


def test_latched_after_mlsd_worked_lists_coarse():
    # A share whose MLSD worked, later latched by two 500s in a row: its
    # stored times are MLSD ones, so the latched LIST entries are coarse.
    src = _src()
    _wire(src, [])
    src._list_entries("/A")
    _wire(src, [ftplib.error_perm("500 OOPS")] * 2)
    src._list_entries("/B")
    src._list_entries("/C")
    assert src._use_mlsd is False
    calls = _wire(src, [])
    out = src._list_entries("/D")
    assert calls == ["LIST"]
    assert [e.coarse for e in out] == [True]


@pytest.mark.parametrize("exc", [
    TimeoutError("FTP pool acquire timed out after 30.0s"),
    ftplib.error_perm("550 Permission denied"),
    ftplib.error_perm("504 MLSD only in ASCII mode"),
    ftplib.error_perm("501 Syntax error in parameters"),
])
def test_timeout_and_5xx_are_not_retried(exc):
    src = _src()
    calls = _wire(src, [exc])
    out = src._list_entries("/Music")
    assert calls == ["MLSD", "LIST"]
    assert src.mlsd_retries == 0
    assert [e.coarse for e in out] == [True]       # (a LIST date, whatever the cause)


def test_a_server_refusing_mlsd_with_504_every_time_never_latches():
    src = _src()
    _wire(src, [ftplib.error_perm("504 MLSD only in ASCII mode")] * 5)
    outs = [src._list_entries(f"/D{i}") for i in range(5)]
    assert src._use_mlsd is True
    assert [e.coarse for out in outs for e in out] == [True] * 5


def test_a_retried_error_still_breaks_a_run_of_500s():
    # 500, then a reset whose retry answers 500: not two 500s in a row (the
    # reset came between) — no latch, as before the retry.
    src = _src()
    _wire(src, [ftplib.error_perm("500 OOPS")])
    src._list_entries("/A")
    assert src._mlsd_fail_streak == 1
    _wire(src, [ConnectionResetError(54, "reset"), ftplib.error_perm("500 OOPS")])
    src._list_entries("/B")
    assert src._mlsd_fail_streak == 1 and src._use_mlsd is True


def test_retry_pauses_first(monkeypatch):
    slept = []
    monkeypatch.setattr(F, "_MLSD_RETRY_PAUSE_S", 0.3)
    monkeypatch.setattr(F.time, "sleep", lambda s: slept.append(s))
    src = _src()
    _wire(src, [ftplib.error_temp("425 PASV: Address already in use")])
    src._list_entries("/Music")
    assert slept == [0.3]


def test_unicode_retry_path_also_retries_a_425():
    src = _src()
    calls = _wire(src, [UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
                        ftplib.error_temp("425 PASV: Address already in use")])
    out = src._list_entries("/Music")
    assert src._encoding == "latin-1"
    assert calls == ["MLSD", "MLSD", "MLSD"]
    assert [e.coarse for e in out] == [False]


def test_other_sources_entries_are_not_coarse():
    assert DirEntry(name="a", path="/a").coarse is False


# ── against the suite's FTP server (real ftplib, real pool) ───────────────
def _stop(srv: FtpServer) -> None:
    with F._FTP_POOLS_LOCK:
        pools = [F._FTP_POOLS.pop(k) for k in list(F._FTP_POOLS) if k[1] == srv.port]
    for p in pools:
        p.close_all()
    srv.stop()


def test_real_server_one_425_is_retried_on_another_connection(tmp_path):
    lib = tmp_path / "lib"
    (lib / "A").mkdir(parents=True)
    (lib / "A" / "x.mod").write_bytes(b"\0" * 100)
    srv = FtpServer(tmp_path, list_aged=True).start()
    try:
        src = FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
        srv.mlsd_fail = 1
        out = src._list_entries("/A")
        assert [(e.name, e.size, e.coarse) for e in out] == [("x.mod", 100, False)]
        assert srv.commands["MLSD"] == 2 and srv.commands["LIST"] == 0
        assert src.mlsd_retries == 1
    finally:
        _stop(srv)


def _utc(stamp: str) -> float:
    import calendar
    return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%d %H:%M:%S")))


# The file's date (UTC), at fixed instants: the LIST date of an aged file is
# its UTC day, whatever the clock says now.  (Once compared with
# ``pytest.approx``, whose 1e-6 relative tolerance is ~29 min at these
# timestamps: a date in the first half hour of its UTC day "equalled" its
# midnight, so the test failed from 00:00 to ~00:29 UTC every night.)
@pytest.mark.parametrize("stamp", [
    "2025-11-07 23:59:37",          # just before midnight UTC
    "2025-11-08 00:00:37",          # just after
    "2025-11-08 00:16:37",          # (the night the old check failed: 00:16 UTC)
    "2025-11-08 12:30:37",
    "2025-10-31 23:59:37",          # a month's last minute …
    "2025-11-01 00:00:37",          # … and the next month's first
    "2025-12-31 23:59:37",          # a year's last minute
    "2024-02-29 00:05:37",          # a leap day
    "now-400d",                     # 400 days before the real clock
])
def test_real_server_two_425_list_with_coarse_midnight_dates(tmp_path, stamp):
    import os
    lib = tmp_path / "lib"
    (lib / "A").mkdir(parents=True)
    f = lib / "A" / "x.mod"
    f.write_bytes(b"\0" * 100)
    old = time.time() - 400 * 86400 if stamp == "now-400d" else _utc(stamp)
    old -= old % 60 - 37                       # :37 seconds — never minute-aligned
    os.utime(f, (old, old))
    srv = FtpServer(tmp_path, list_aged=True).start()
    try:
        src = FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
        assert src._list_entries("/A")[0].mtime == old                  # MLSD: seconds
        srv.mlsd_fail = 2
        out = src._list_entries("/A")
        assert srv.commands["LIST"] == 1
        (e,) = out
        assert e.coarse is True
        assert e.mtime == old - old % 86400 and e.mtime != old          # its UTC day's midnight
        assert e.mtime_res == 86400.0
    finally:
        _stop(srv)


def test_mdtm_gives_the_precise_date(tmp_path):
    import os
    lib = tmp_path / "lib"
    lib.mkdir()
    f = lib / "x.mod"
    f.write_bytes(b"\0" * 10)
    t = 1_600_000_037
    os.utime(f, (t, t))
    srv = FtpServer(tmp_path).start()
    try:
        src = FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
        assert src.mdtm("/x.mod") == float(t)
        assert src.mdtm("/missing.mod") == 0.0            # 550: unknown, no raise
    finally:
        _stop(srv)


@pytest.mark.parametrize("line,res", [
    ("-rw-r--r-- 1 u g 100 Mar 04 13:37 a.mod", 60.0),       # recent: the minute
    ("-rw-r--r-- 1 u g 100 Mar 04  2019 a.mod", 86400.0),    # older: the day
    ("03-04-19  01:37PM  100 a.mod", 60.0),                  # Windows/IIS
    ("-rw-r--r-- 1 u g 100 Foo 04  2019 a.mod", 0.0),        # unparseable: no date
])
def test_list_lines_are_coarse_with_their_precision(line, res):
    e = FTPFileSource._parse_list_line(line, "/d")
    assert e.coarse is True and e.mtime_res == res
    assert (e.mtime > 0) is (res > 0)
    (r,) = _src()._rooted([e])                    # (kept when made root-relative)
    assert (r.coarse, r.mtime_res) == (True, res)


def test_mdtm_4xx_keeps_the_connection_and_two_5xx_turn_it_off(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "x.mod").write_bytes(b"\0" * 10)
    srv = FtpServer(tmp_path, mdtm_reply="450 busy").start()
    try:
        src = FTPFileSource("127.0.0.1", port=srv.port, remote_path="/lib")
        assert src.mdtm("/x.mod") == 0.0                   # best effort: no raise
        with pytest.raises(ftplib.error_temp):
            src.mdtm("/x.mod", strict=True)
        assert srv.logins == 1                             # one connection, kept
        srv.mdtm_reply = "421 closing"
        with pytest.raises(ftplib.error_temp):
            src.mdtm("/x.mod", strict=True)
        assert src.mdtm("/x.mod") == 0.0
        assert srv.logins >= 2                             # (the 421 one was dropped)
        assert src.mdtm_unsupported is False
        srv.mdtm_reply = "550 not a plain file"
        assert src.mdtm("/x.mod", strict=True) == 0.0      # (can't tell: no raise)
        assert src.mdtm_unsupported is False
        srv.mdtm_reply = "500 OOPS: one-off"
        assert src.mdtm("/x.mod", strict=True) == 0.0
        assert src.mdtm_unsupported is False               # (one 500 is no verdict)
        srv.mdtm_reply = None
        assert src.mdtm("/x.mod") > 0                      # (a success ends the run)
        srv.mdtm_reply = "502 MDTM not implemented"
        assert src.mdtm("/x.mod", strict=True) == 0.0
        assert src.mdtm_unsupported is False
        assert src.mdtm("/x.mod", strict=True) == 0.0      # twice in a row
        assert src.mdtm_unsupported is True
        src._mdtm_unsupported_at -= F._MLSD_REPROBE_S + 1  # … for a while only
        assert src.mdtm_unsupported is False
    finally:
        _stop(srv)
