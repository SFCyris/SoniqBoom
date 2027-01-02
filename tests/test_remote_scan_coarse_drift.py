# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A share scan does not re-read unchanged files of a folder that a busy NAS
made it list with LIST (MLSD answered "425 PASV: Address already in use",
or 500 for a while after a restart), and still notices a same-size re-tag
in a folder whose MLSD always fails.

LIST dates are coarse — minutes, and only the day (midnight) once a file is
older than about six months — so against the stored MLSD time (seconds) every
older file looked changed: it was downloaded and read again, and its cached
copy, renders, VU data and waveform were dropped
(``scanner._purge_made_from``), its stored time overwritten with the LIST
midnight.  The next MLSD poll then saw the same difference the other way.

Now every LIST entry carries ``DirEntry.coarse`` and its precision
(``mtime_res``) and is compared with the stored time at that precision
(``scanner._listed_time_same``), whatever the process knows of the share's
MLSD — after a restart too.  A same-size entry whose LIST date lies outside
its stored precise time is asked ``MDTM`` (bounded, ``scanner._ask_mdtm``):
a re-tag is read again and stored with the MDTM date, an unchanged file is
left alone.  A share without MLSD (whose stored times ARE LIST dates)
compares dates as before.

Runs a real scan (``scanner.start_remote_scan``) against the suite's FTP
server (tests/_ftp_server.py: ``mlsd_fail`` / ``mlsd_fail_path`` /
``list_aged`` / ``mlsd_refuse_path`` / ``mdtm_reply``)."""
from __future__ import annotations

import asyncio
import logging
import os
import struct
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from _ftp_server import FtpServer  # noqa: E402

from soniqboom.core import remote_dirstate, scanner  # noqa: E402

# about 400 days old (LIST shows only the day), at :37 seconds — never on a
# minute, so the minute tolerance can't absorb the LIST date either
OLD = time.time() - 400 * 86400
OLD = OLD - (OLD % 60) + 37


def _mod(title: bytes, fill: int = 0) -> bytes:
    """A minimal 4-channel ProTracker module (as tests/test_remote_fast_walk.py)."""
    samples = b"square".ljust(22, b"\0") + struct.pack(">HBBHH", 512, 0, 64, 0, 512)
    samples += (b"\0" * 22 + struct.pack(">HBBHH", 0, 0, 0, 0, 1)) * 30
    pat = bytearray(1024)
    pat[0:4] = bytes([0x01, 0xAC, 0x10, fill & 0xFF])
    return (title[:20].ljust(20, b"\0") + samples + bytes([1, 127]) + bytes(128)
            + b"M.K." + bytes(pat) + bytes(([100] * 16 + [156] * 16) * 32))


FILES = {"A/x1.mod": b"X one", "A/x2.mod": b"X two", "B/y1.mod": b"Y one"}


def _age(root: Path, t: float = OLD) -> None:
    for p in sorted(root.rglob("*"), key=lambda q: -len(q.parts)):
        os.utime(p, (t, t))
    os.utime(root, (t, t))


@pytest.fixture
def share(tmp_path, monkeypatch, tmp_data_dir, request):
    from soniqboom.core import filesource
    from soniqboom.core import store as store_mod
    from soniqboom.core.filesource import FTPFileSource, register_source, remove_source
    from soniqboom.core.store import TrackStore
    monkeypatch.setattr(store_mod, "_store", TrackStore())
    monkeypatch.setattr(scanner, "_scan_count", 0)
    monkeypatch.setattr(scanner, "_progress", scanner.ScanProgress())
    monkeypatch.setattr(filesource, "_MLSD_RETRY_PAUSE_S", 0.0, raising=False)

    async def _none():
        return None
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", _none)
    monkeypatch.setattr(scanner, "_spawn_scene_autoapply", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "_schedule_folder_album_pass", lambda *a, **k: None)
    with remote_dirstate._states_lock:
        remote_dirstate._states.clear()

    # What a detected change drops: spied, not run.
    purged: list[str] = []
    forgot: list[str] = []
    real_purge = scanner._purge_made_from

    async def _spy_purge(ids):
        purged.extend(ids)
        await real_purge(ids)
    monkeypatch.setattr(scanner, "_purge_made_from", _spy_purge)
    from soniqboom.core import remote_cache
    real_forget = remote_cache.RemoteCache.forget

    def _spy_forget(self, share_id, remote_paths, why="changed or removed at its source"):
        forgot.extend(remote_paths)
        return real_forget(self, share_id, remote_paths, why)
    monkeypatch.setattr(remote_cache.RemoteCache, "forget", _spy_forget)

    lib = tmp_path / "lib"
    for rel, title in FILES.items():
        p = lib / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_mod(title))
    _age(lib)
    mlsd = getattr(request, "param", True)
    srv = FtpServer(tmp_path, list_aged=True, mlsd=mlsd).start()
    root = f"ftp://127.0.0.1/{lib.name}"
    src = FTPFileSource("127.0.0.1", port=srv.port, remote_path=f"/{lib.name}")
    register_source(root, src)
    try:
        yield {"srv": srv, "src": src, "root": root, "lib": lib,
               "store": store_mod._store, "purged": purged, "forgot": forgot}
    finally:
        remove_source(root)
        with filesource._FTP_POOLS_LOCK:
            pools = [filesource._FTP_POOLS.pop(k) for k in list(filesource._FTP_POOLS)
                     if k[1] == srv.port]
        for p in pools:
            p.close_all()
        srv.stop()


async def _scan(sh, *, fast: bool = False) -> dict:
    cap = (time.time() - 15 * 60) if fast else None
    plan = await scanner.start_remote_scan("", sh["root"], sh["src"], dir_mtime_cap=cap)
    loop = asyncio.get_running_loop()
    await asyncio.wait_for(asyncio.gather(
        *[t for t in scanner._art_prefetch_tasks if t.get_loop() is loop]), 30)
    return plan


def _rows(store) -> dict[str, dict]:
    return {t["path"].rsplit(":", 1)[-1]: dict(t) for t in store._tracks.values()}


@pytest.mark.asyncio
async def test_coarse_listing_neither_reextracts_nor_purges(share, caplog):
    srv, store = share["srv"], share["store"]
    plan1 = await _scan(share)
    assert plan1["new"] == 3
    before = _rows(store)
    assert {r: round(t["mtime"]) for r, t in before.items()} == {
        "/" + rel: round(OLD) for rel in FILES}           # MLSD: seconds
    share["purged"].clear()
    share["forgot"].clear()

    srv.mlsd_fail = 10 ** 6                    # every MLSD (and its retry): 425
    list0, mdtm0 = srv.commands["LIST"], srv.commands["MDTM"]
    with caplog.at_level(logging.INFO):
        plan2 = await _scan(share)
    assert srv.commands["LIST"] - list0 >= 3   # root, A and B listed with LIST
    assert "this folder was listed with LIST" in caplog.text
    # (the stored seconds lie within the listed day: no MDTM needed)
    assert srv.commands["MDTM"] == mdtm0
    assert plan2["extract"] == 0, plan2
    assert plan2["mtime_refresh"] == 0
    assert share["purged"] == [] and share["forgot"] == []
    after = _rows(store)
    assert {r: t["mtime"] for r, t in after.items()} == {r: t["mtime"] for r, t in before.items()}
    assert {r: t["id"] for r, t in after.items()} == {r: t["id"] for r, t in before.items()}


@pytest.mark.asyncio
async def test_coarse_entry_with_another_size_is_still_a_change(share):
    srv, store, lib = share["srv"], share["store"], share["lib"]
    await _scan(share)
    share["purged"].clear()
    y1 = lib / "B" / "y1.mod"
    y1.write_bytes(_mod(b"Y one, longer") + b"\0" * 64)   # another size
    t_y1 = OLD + 3600                                     # (a time LIST can't show)
    os.utime(y1, (t_y1, t_y1))
    z1 = lib / "B" / "z1.mod"                             # new while B is on LIST
    z1.write_bytes(_mod(b"Z one"))
    os.utime(z1, (OLD, OLD))
    os.utime(lib / "B", (OLD, OLD))
    srv.mlsd_fail = 10 ** 6
    plan = await _scan(share)
    assert plan["extract"] == 2 and plan["new"] == 1, plan
    rows = _rows(store)
    assert share["purged"] == [rows["/B/y1.mod"]["id"]]
    assert rows["/B/y1.mod"]["file_size"] == y1.stat().st_size
    # stored with the precise date (MDTM), not the LIST midnight ...
    assert rows["/B/y1.mod"]["mtime"] == int(t_y1)
    assert rows["/B/z1.mod"]["mtime"] == int(OLD)
    # ... so the next MLSD poll sees no change: no second read, no purge
    srv.mlsd_fail = 0
    share["purged"].clear()
    plan2 = await _scan(share)
    assert plan2["extract"] == 0, plan2
    assert share["purged"] == []


@pytest.mark.asyncio
async def test_a_same_size_rewrite_in_a_list_folder_is_confirmed_by_mdtm(share, monkeypatch):
    # Only folder A falls to LIST; a same-size rewrite in it (its LIST date
    # moved past the stored time) is asked MDTM and read at once, stored
    # with the MDTM date — and the next poll neither reads it again nor
    # lists A again (its folder state is kept).
    monkeypatch.setattr(remote_dirstate, "_ROTATE_MIN", 0)
    monkeypatch.setattr(remote_dirstate, "_ROTATE_SQRT", 0.0)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    await _scan(share)
    x1 = lib / "A" / "x1.mod"
    x1.write_bytes(_mod(b"X one", fill=7))        # same size, new content
    new_t = time.time() - 3 * 86400
    os.utime(x1, (new_t, new_t))
    os.utime(lib / "A", (OLD, OLD))               # (a rewrite in place: folder date stays)
    srv.mlsd_fail, srv.mlsd_fail_path = 2, "/lib/A"
    mdtm0 = srv.commands["MDTM"]
    plan2 = await _scan(share)
    assert srv.mlsd_fail == 0                     # A's MLSD and its retry both failed
    assert srv.commands["MDTM"] - mdtm0 == 1      # x1 only (x2 is within its day)
    assert plan2["extract"] == 1, plan2
    assert _rows(store)["/A/x1.mod"]["mtime"] == int(new_t)      # (MDTM: whole seconds)

    n0 = len(srv.listed)
    plan3 = await _scan(share, fast=True)
    assert "/lib/A" not in srv.listed[n0:], srv.listed[n0:]
    assert plan3["extract"] == 0, plan3


@pytest.mark.parametrize("aged", [True, False])
@pytest.mark.asyncio
async def test_after_a_restart_list_dates_keep_the_stored_mlsd_times(share, aged):
    # QA-FINAL MEDIUM 5: a new process (MLSD never worked in it) whose MLSD
    # answers 500 (twice: latched, every folder on LIST).  The LIST dates —
    # the day, or the minute for a recent file — are compared at that
    # precision: nothing is read again or dropped, the stored MLSD seconds
    # stay, and MLSD's return changes nothing either.
    srv, store, lib = share["srv"], share["store"], share["lib"]
    if not aged:                                  # recent files: "Mon DD HH:MM"
        t = time.time() - 3 * 86400
        _age(lib, t - (t % 60) + 37)
        srv.list_aged = False
    await _scan(share)
    before = {r: t["mtime"] for r, t in _rows(store).items()}
    assert all(int(m) % 60 == 37 for m in before.values()), before
    _restart(share)
    srv.mlsd = False                              # 500 MLSD not understood
    share["purged"].clear()
    plan = await _scan(share)
    assert share["src"]._use_mlsd is False        # (latched)
    assert plan["extract"] == 0 and plan["mtime_refresh"] == 0, plan
    assert share["purged"] == [] and share["forgot"] == []
    assert {r: t["mtime"] for r, t in _rows(store).items()} == before
    _restart(share)
    srv.mlsd = True
    plan2 = await _scan(share)
    assert plan2["extract"] == 0, plan2
    assert share["purged"] == []


def _restart(sh):
    """A new FTPFileSource for the share — what a process restart gives."""
    from soniqboom.core.filesource import FTPFileSource, register_source
    src = FTPFileSource("127.0.0.1", port=sh["srv"].port, remote_path=f"/{sh['lib'].name}")
    register_source(sh["root"], src)
    sh["src"] = src
    return src


@pytest.mark.asyncio
async def test_a_folder_whose_mlsd_always_fails_still_sees_a_same_size_retag(share, monkeypatch):
    # QA-FINAL MEDIUM 6: MLSD of A always answers 550 (B's works).  A
    # same-size re-tag in A is read once (2.4.0: [1, 0, 0]; before this fix
    # [0, 0, 0]) and A is not listed again by every poll.
    monkeypatch.setattr(remote_dirstate, "_ROTATE_MIN", 0)
    monkeypatch.setattr(remote_dirstate, "_ROTATE_SQRT", 0.0)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    srv.mlsd_refuse_path = "/lib/A"
    await _scan(share)
    assert {round(t["mtime"]) for t in _rows(store).values()} == {round(OLD)}   # (MDTM for A's)
    x1 = lib / "A" / "x1.mod"
    x1.write_bytes(_mod(b"X one", fill=7))        # same size, new content
    new_t = time.time() - 3 * 86400
    os.utime(x1, (new_t, new_t))
    os.utime(lib / "A", (OLD, OLD))
    extracts, a_listed = [], []
    for i in range(3):
        n0 = len(srv.listed)
        plan = await _scan(share, fast=(i > 0))
        extracts.append(plan["extract"])
        a_listed.append(srv.listed[n0:].count("/lib/A"))
    assert extracts == [1, 0, 0]
    assert a_listed[1:] == [0, 0], a_listed
    assert _rows(store)["/A/x1.mod"]["mtime"] == int(new_t)


@pytest.mark.asyncio
async def test_without_mdtm_a_moved_list_date_is_a_change_as_before(share):
    # A server that answers MDTM "502 not implemented": the LIST date
    # decides (2.4.0's rule) and MDTM is asked once, not per file.
    srv, store, lib = share["srv"], share["store"], share["lib"]
    srv.mlsd_refuse_path = "/lib/A"
    srv.mdtm_reply = "502 MDTM not implemented"
    await _scan(share)                            # (A's new files: two 502s)
    assert srv.commands["MDTM"] == 2
    assert share["src"].mdtm_unsupported is True
    for name in ("x1.mod", "x2.mod"):
        t = time.time() - 3 * 86400
        os.utime(lib / "A" / name, (t, t))
    plan = await _scan(share)
    assert plan["extract"] == 2, plan
    assert srv.commands["MDTM"] == 2              # (not asked again for a while)


@pytest.mark.asyncio
async def test_mdtm_failing_leaves_the_files_and_lists_their_folder_again(share, monkeypatch):
    # MDTM answers 450 (busy) every time: after _MDTM_FAIL_BAIL failures in
    # a row nothing more is asked, nothing is read or written, and the
    # folders of the files not settled are listed again by the next poll.
    monkeypatch.setattr(remote_dirstate, "_ROTATE_MIN", 0)
    monkeypatch.setattr(remote_dirstate, "_ROTATE_SQRT", 0.0)
    monkeypatch.setattr(scanner, "_MDTM_FAIL_BAIL", 2)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    await _scan(share)
    before = {r: t["mtime"] for r, t in _rows(store).items()}
    t = time.time() - 3 * 86400
    for rel in FILES:
        os.utime(lib / rel, (t, t))               # a LIST date past every stored time
    for d in ("A", "B"):
        os.utime(lib / d, (OLD, OLD))
    srv.mlsd = False
    srv.mdtm_reply = "450 busy"
    mdtm0 = srv.commands["MDTM"]
    plan = await _scan(share)
    assert srv.commands["MDTM"] - mdtm0 == 2      # bailed out after two
    assert plan["extract"] == 0, plan
    assert {r: t["mtime"] for r, t in _rows(store).items()} == before
    n0 = len(srv.listed)
    await _scan(share, fast=True)
    assert {"/lib/A", "/lib/B"} <= set(srv.listed[n0:]), srv.listed[n0:]


@pytest.mark.parametrize("first_scan", [False, True])
@pytest.mark.asyncio
async def test_an_archive_found_by_list_is_stored_with_its_mdtm_date(share, monkeypatch,
                                                                    first_scan):
    # An archive new in a folder listed with LIST (in a later scan, or in
    # the share's very first one): its members carry the archive's MDTM
    # date, so the next MLSD poll neither downloads it again nor reads its
    # members.
    import zipfile
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "scan_remote_zips", True, raising=False)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    if not first_scan:
        await _scan(share)
    z = lib / "B" / "pack.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("z1.mod", _mod(b"Z one"))
    os.utime(z, (OLD, OLD))
    os.utime(lib / "B", (OLD + 120, OLD + 120))
    srv.mlsd_fail, srv.mlsd_fail_path = 2, "/lib/B"
    plan = await _scan(share)
    assert plan["extract"] == (4 if first_scan else 1), plan
    (member,) = [t for t in store._tracks.values() if "::" in t["path"]]
    assert round(member["mtime"]) == round(OLD)             # (not the LIST midnight)
    retr0 = len(srv.retrs)
    plan2 = await _scan(share)
    assert plan2["extract"] == 0, plan2
    assert not [p for p, _o in srv.retrs[retr0:] if p.endswith("pack.zip")]


@pytest.mark.parametrize("share", [False], indirect=True)
@pytest.mark.asyncio
async def test_share_without_mlsd_compares_list_dates_as_before(share):
    # MLSD answers 500 from the start: the stored dates ARE LIST dates, a
    # same-size file whose LIST date moved is read again (as before).
    srv, store, lib = share["srv"], share["store"], share["lib"]
    await _scan(share)
    assert srv.commands["MLSD"] >= 1 and srv.commands["LIST"] >= 3
    assert {round(t["mtime"]) % 86400 for t in _rows(store).values()} == {0}   # midnights
    plan_same = await _scan(share)
    assert plan_same["extract"] == 0
    x2 = lib / "A" / "x2.mod"
    t2 = OLD - 5 * 86400
    os.utime(x2, (t2, t2))
    plan = await _scan(share)
    assert plan["extract"] == 1, plan
    assert share["purged"] == [_rows(store)["/A/x2.mod"]["id"]]


@pytest.mark.asyncio
async def test_a_one_off_425_is_retried_and_lists_nothing_with_list(share):
    srv = share["srv"]
    await _scan(share)
    srv.mlsd_fail = 1                          # the busy NAS, once
    list0, mlsd0 = srv.commands["LIST"], srv.commands["MLSD"]
    plan = await _scan(share)
    assert srv.mlsd_fail == 0
    assert srv.commands["LIST"] == list0       # no folder fell to LIST
    assert srv.commands["MLSD"] - mlsd0 == 4   # root, A, B + the one retry
    assert share["src"].mlsd_retries == 1
    assert plan["extract"] == 0, plan


@pytest.mark.parametrize("coarse,res,mtime,want", [
    (False, 0.0, 1_600_000_037.0, 1_600_000_037.0),
    (True, 0.0, 1_599_955_200.0, None),            # a LIST midnight (read as a day)
    (True, 86400.0, 1_599_955_200.0, None),
    (True, 60.0, 1_600_000_020.0, 1_600_000_020.0),   # a LIST minute: compared by the minute
])
def test_folder_cover_job_takes_no_coarse_date(tmp_data_dir, coarse, res, mtime, want):
    # A LIST date with only the day is no replacement of a folder image: the
    # job records None (the recorded date stays), not the LIST midnight.  A
    # LIST minute is kept (``folder_art_index._same_time`` compares it by
    # the minute).
    from soniqboom.core import folder_art_index as fai
    from soniqboom.core import folder_covers as fc
    from soniqboom.core.filesource import DirEntry
    name = fai.folder_image_names()[0]

    class _Src:
        def list_dir(self, d):
            return [DirEntry(name=name, path=f"{d}/{name}", size=3,
                             mtime=mtime, coarse=coarse, mtime_res=res)]

        def read_file(self, p, lane="stream"):
            return b"img"
    job = fc._Job("k", f"ftp://h/s-{coarse}-{res}", "/Album", "dh", fai.generation())
    kind, data, got = fc._fetch(_Src(), job)
    assert (kind, data, got) == ("image", b"img", name)
    assert job.mtime == want


@pytest.mark.parametrize("stored,listed,res,same", [
    (OLD, OLD - (OLD % 86400), 86400.0, True),      # MLSD seconds within the listed day
    (OLD, OLD - (OLD % 86400) - 2 * 86400, 86400.0, False),   # two days before
    (OLD, OLD - (OLD % 60), 60.0, True),            # within the listed minute
    (OLD, OLD - (OLD % 60) + 60, 60.0, False),      # a minute later: a re-tag
    (OLD - (OLD % 60) + 120, OLD - (OLD % 86400), 86400.0, True),  # LIST minute → its day
    (OLD, OLD - (OLD % 86400), 0.0, False),         # an exact date: no span
    (0.0, OLD, 60.0, False),                        # nothing stored
    # a LIST in the server's local time: whole hours off the UTC seconds
    (OLD, OLD - (OLD % 60) + 3600, 60.0, True),
    (OLD, OLD - (OLD % 60) - 5 * 3600, 60.0, True),
    (OLD, OLD - (OLD % 60) + 15 * 3600, 60.0, False),   # (more than 14 h)
    (OLD, OLD - (OLD % 60) + 1800, 60.0, False),        # (not whole hours)
    (OLD - (OLD % 60), OLD - (OLD % 60) + 3600, 60.0, False),  # stored LIST minute: same zone
    # an exact (MLSD) date against a stored LIST day
    (OLD - (OLD % 86400), OLD, 0.0, True),
    (OLD - (OLD % 86400), OLD + 3 * 86400, 0.0, False),
])
def test_listed_time_same(stored, listed, res, same):
    assert scanner._listed_time_same(stored, listed, res) is same


def test_ask_mdtm_stops_bails_out_and_is_bounded(monkeypatch):
    import ftplib
    from soniqboom.core.filesource import DirEntry
    ents = [DirEntry(name=f"{i}.mod", path=f"/{i}.mod") for i in range(10)]

    class _Src:
        mdtm_unsupported = False

        def __init__(self, replies):
            self.replies, self.asked = list(replies), []

        def mdtm(self, p, strict=False):
            self.asked.append(p)
            r = self.replies.pop(0) if self.replies else 1_600_000_037.0
            if isinstance(r, Exception):
                raise r
            if r == "502":
                self.mdtm_unsupported = True
                return 0.0
            return r

    busy = ftplib.error_temp("450 busy")
    s = _Src([busy, 5.0, busy, busy, busy])         # (a success resets the run)
    out = scanner._ask_mdtm(s, ents)
    assert len(s.asked) == 5 and out == {"/1.mod": 5.0}

    s = _Src(["502"])                               # no MDTM: the rest can't tell
    out = scanner._ask_mdtm(s, ents)
    assert len(s.asked) == 1 and out == {e.path: 0.0 for e in ents}

    class _Stop:
        requested = True
    s = _Src([])
    assert scanner._ask_mdtm(s, ents, _Stop()) == {} and s.asked == []

    monkeypatch.setattr(scanner, "_MDTM_MAX", 4)
    s = _Src([])
    assert len(scanner._ask_mdtm(s, ents)) == 4

    monkeypatch.setattr(scanner, "_MDTM_BUDGET_S", -1.0)
    s = _Src([])
    assert scanner._ask_mdtm(s, ents) == {} and s.asked == []


@pytest.mark.parametrize("share", [False], indirect=True)
@pytest.mark.asyncio
async def test_share_without_mlsd_file_ageing_past_six_months_is_no_change(share):
    # LIST shows "Mon DD HH:MM" while a file is recent and "Mon DD  YYYY"
    # once older: the stored minute lies within the listed day — not read
    # again (2.4.0 read every file once as it aged).  No MDTM asked.
    srv, store, lib = share["srv"], share["store"], share["lib"]
    t = time.time() - 30 * 86400
    _age(lib, t - (t % 60) + 37)
    srv.list_aged = False
    await _scan(share)
    before = {r: t["mtime"] for r, t in _rows(store).items()}
    assert {round(m) % 60 for m in before.values()} == {0}      # LIST minutes
    srv.list_aged = True
    plan = await _scan(share)
    assert plan["extract"] == 0, plan
    assert srv.commands["MDTM"] == 0
    assert {r: t["mtime"] for r, t in _rows(store).items()} == before


@pytest.mark.parametrize("aged", [True, False])
@pytest.mark.asyncio
async def test_a_list_in_local_time_settles_without_mdtm(share, monkeypatch, aged):
    # QA review: a server whose LIST prints its local time (UTC+2 here)
    # while MLSD/MDTM say UTC.  A folder whose MLSD always fails is not
    # read again, asks no MDTM and is not listed again by every poll — even
    # when MDTM answers a one-off "500 OOPS".
    monkeypatch.setattr(remote_dirstate, "_ROTATE_MIN", 0)
    monkeypatch.setattr(remote_dirstate, "_ROTATE_SQRT", 0.0)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    if not aged:
        t = time.time() - 3 * 86400
        _age(lib, t - (t % 60) + 37)
        srv.list_aged = False
    await _scan(share)                            # (all MLSD: precise times)
    before = {r: t["mtime"] for r, t in _rows(store).items()}
    srv.list_offset = 2 * 3600
    srv.mlsd_refuse_path = "/lib/A"
    srv.mdtm_reply = "500 OOPS: child died"
    mdtm0 = srv.commands["MDTM"]
    extracts, a_listed = [], []
    for i in range(3):
        n0 = len(srv.listed)
        plan = await _scan(share, fast=(i > 0))
        extracts.append(plan["extract"])
        a_listed.append(srv.listed[n0:].count("/lib/A"))
    assert extracts == [0, 0, 0]
    assert a_listed[1:] == [0, 0], a_listed
    assert srv.commands["MDTM"] == mdtm0
    assert share["purged"] == []
    assert {r: t["mtime"] for r, t in _rows(store).items()} == before


@pytest.mark.asyncio
async def test_a_list_day_stored_without_mdtm_is_no_change_to_mlsd(share):
    # A file new in a folder listed with LIST on a server without MDTM is
    # stored with its LIST day (midnight); MLSD's return (its seconds within
    # that day) reads it no second time.
    srv, store, lib = share["srv"], share["store"], share["lib"]
    await _scan(share)
    z1 = lib / "B" / "z1.mod"
    z1.write_bytes(_mod(b"Z one"))
    os.utime(z1, (OLD, OLD))
    os.utime(lib / "B", (OLD + 120, OLD + 120))
    srv.mlsd_fail, srv.mlsd_fail_path = 2, "/lib/B"
    srv.mdtm_reply = "502 MDTM not implemented"
    plan = await _scan(share)
    assert plan["new"] == 1, plan
    assert round(_rows(store)["/B/z1.mod"]["mtime"]) % 86400 == 0     # (the LIST day)
    srv.mdtm_reply = None
    share["purged"].clear()
    plan2 = await _scan(share)
    assert plan2["extract"] == 0, plan2
    assert share["purged"] == []


@pytest.mark.parametrize("offset_h", [0, 2])
@pytest.mark.asyncio
async def test_after_a_restart_an_archive_and_local_time_lists_change_nothing(share, monkeypatch,
                                                                             offset_h):
    # UX6 defect 3 (KNOWN-ISSUES "FTP coarse listings — after a restart"):
    # a new process whose MLSD answers 500 before any success (latched: every
    # folder on LIST), with an archive in the share and the LIST printed in
    # UTC or in the server's local time (UTC+2): the stored MLSD times decide
    # (``_stored_times_precise`` reads them from the store, not from this
    # process's MLSD) — nothing is downloaded or read again, nothing dropped,
    # no MDTM asked, no stored time rewritten.
    import zipfile
    from soniqboom.config import settings
    monkeypatch.setattr(settings, "scan_remote_zips", True, raising=False)
    srv, store, lib = share["srv"], share["store"], share["lib"]
    srv.list_aged = False                         # recent: "Mon DD HH:MM"
    t = time.time() - 3 * 86400
    t = t - (t % 60) + 37
    z = lib / "B" / "pack.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("z1.mod", _mod(b"Z one"))
    _age(lib, t)
    await _scan(share)                            # (MLSD: precise times)
    before = {r: m["mtime"] for r, m in _rows(store).items()}
    assert len(before) == 4 and all(int(m) % 60 == 37 for m in before.values()), before
    _restart(share)
    srv.mlsd = False                              # "500 MLSD not understood", from the start
    srv.list_offset = offset_h * 3600
    share["purged"].clear()
    retr0, mdtm0 = len(srv.retrs), srv.commands["MDTM"]
    for i in range(2):
        plan = await _scan(share, fast=(i > 0))
        assert plan["extract"] == 0 and plan["mtime_refresh"] == 0, plan
    assert share["src"]._use_mlsd is False        # (latched)
    assert not [p for p, _o in srv.retrs[retr0:] if p.endswith("pack.zip")]
    assert srv.commands["MDTM"] == mdtm0
    assert share["purged"] == [] and share["forgot"] == []
    assert {r: m["mtime"] for r, m in _rows(store).items()} == before
