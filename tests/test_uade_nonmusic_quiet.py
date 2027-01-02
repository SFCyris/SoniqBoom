# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Files that only LOOK like Amiga modules by name are skipped quietly, not
logged and counted as scan errors.

Seen on a share: ``…/Sun - iTunes LP (v1.0).itlp/controllers/custom.js``
(the ``custom.`` prefix is uade's CustomPlay token) and
``…/MAKEMKV/discattd.dat`` (``.dat`` is a PaulRobotham suffix).  The text
check said "not an Amiga module (text or empty content)" and uade's ``-g``
said "module check failed" — both verdicts that the file is no module at
all — but both raised a plain ``ValueError``, which the scan logs as ERROR
"Metadata error …" and counts.  They are ``NotPlayableHere`` now (text, and
uade's "module check failed"): skipped
like a file nothing here plays (logged at debug, no error count), and still
remembered so an automatic scan leaves them alone (``_RemoteGiveUps``).
A probe that ran out of time stays ``ProbeTimedOut``; any other uade
rejection (e.g. a module whose companion file sits beside it) and an empty
file (a remote front window that came back empty is fetched whole) stay a
plain ``ValueError`` — as does "module check failed" when the staged copy
uade reads could not be made (an I/O error: a packed module read as it is
says the same, ``_stage_error``)."""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from _ftp_server import FtpServer  # noqa: E402

from soniqboom.core import metadata as md  # noqa: E402
from soniqboom.core import scanner  # noqa: E402
from soniqboom.core import uade_formats as uf  # noqa: E402

# (the names classify by uade's player list)
pytestmark = pytest.mark.skipif(not uf.player_map(), reason="uade not installed")

_JS = b"/* iTunes LP controller */\nvar controller = { init: function () { return 1; } };\n" * 4
_BIN = bytes(range(256)) * 8          # binary head: past the text check, on to uade -g


@pytest.fixture
def probe(monkeypatch):
    """Stub ``uade123 -g``: returns ``box["info"]``; counts calls."""
    box = {"info": {"_ok": False}, "calls": 0}

    def _get_info(path, *a, **k):
        box["calls"] += 1
        return dict(box["info"])
    monkeypatch.setattr(md, "uade_get_info", _get_info)
    return box


def test_text_under_a_uade_prefix_is_not_playable_here(tmp_path, probe):
    f = tmp_path / "custom.js"
    f.write_bytes(_JS)
    with pytest.raises(md.NotPlayableHere, match="text content"):
        md.extract(f, "t1")
    assert probe["calls"] == 0                     # (no uade boot for text)


def test_empty_file_under_a_uade_suffix_stays_an_error(tmp_path, probe):
    f = tmp_path / "discattd.dat"
    f.write_bytes(b"")
    with pytest.raises(ValueError, match="empty content") as e:
        md.extract(f, "t1")
    assert not isinstance(e.value, md.NotPlayableHere)
    assert probe["calls"] == 0


def test_module_check_failed_is_not_playable_here(tmp_path, probe):
    f = tmp_path / "discattd.dat"
    f.write_bytes(_BIN)
    probe["info"] = {"_ok": False, "_module_check_failed": True}
    with pytest.raises(md.NotPlayableHere) as e:
        md.extract(f, "t1")
    assert md.UADE_CHECK_REFUSAL in str(e.value)
    assert probe["calls"] == 1
    # a front window that earned it gets the bigger fetch (as libopenmpt's)
    assert scanner._window_refusal(f"NotPlayableHere: {e.value}")


def test_other_uade_rejections_stay_errors(tmp_path, probe):
    # a module whose companion sits beside it, refused without the
    # "module check failed" verdict: a real error, as before
    f = tmp_path / "x.dat"
    f.write_bytes(_BIN)
    (tmp_path / "x.ins").write_bytes(_BIN)
    probe["info"] = {"_ok": False, "_module_check_failed": False}
    with pytest.raises(ValueError, match="uade123 rejected") as e:
        md.extract(f, "t1")
    assert not isinstance(e.value, md.NotPlayableHere)
    assert not scanner._window_refusal(f"ValueError: {e.value}")


def test_a_probe_timeout_stays_probe_timed_out(tmp_path, probe):
    f = tmp_path / "x.dat"
    f.write_bytes(_BIN)
    (tmp_path / "x.ins").write_bytes(_BIN)
    probe["info"] = {"_ok": False, "_timed_out": True, "_error": "timed out"}
    with pytest.raises(md.ProbeTimedOut):
        md.extract(f, "t1")


# ── a share scan: no ERROR, no error count, remembered as a give-up ───────
@pytest.fixture
def share(tmp_path, monkeypatch, tmp_data_dir):
    from soniqboom.core import filesource, remote_dirstate
    from soniqboom.core import store as store_mod
    from soniqboom.core.filesource import FTPFileSource, register_source, remove_source
    from soniqboom.core.store import TrackStore
    monkeypatch.setattr(store_mod, "_store", TrackStore())
    monkeypatch.setattr(scanner, "_scan_count", 0)
    monkeypatch.setattr(scanner, "_progress", scanner.ScanProgress())

    async def _none():
        return None
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", _none)
    monkeypatch.setattr(scanner, "_spawn_scene_autoapply", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "_schedule_folder_album_pass", lambda *a, **k: None)
    with remote_dirstate._states_lock:
        remote_dirstate._states.clear()
    lib = tmp_path / "lib"
    ctl = lib / "Sun - iTunes LP (v1.0).itlp" / "controllers"
    ctl.mkdir(parents=True)
    (ctl / "custom.js").write_bytes(_JS)
    srv = FtpServer(tmp_path).start()
    root = f"ftp://127.0.0.1/{lib.name}"
    src = FTPFileSource("127.0.0.1", port=srv.port, remote_path=f"/{lib.name}")
    register_source(root, src)
    try:
        yield root, src, store_mod._store
    finally:
        remove_source(root)
        with filesource._FTP_POOLS_LOCK:
            pools = [filesource._FTP_POOLS.pop(k) for k in list(filesource._FTP_POOLS)
                     if k[1] == srv.port]
        for p in pools:
            p.close_all()
        srv.stop()


async def test_share_scan_skips_text_named_like_a_module_quietly(share, caplog):
    root, src, store = share
    with caplog.at_level(logging.DEBUG, logger="soniqboom.core.scanner"):
        plan = await scanner.start_remote_scan("", root, src)
        loop = asyncio.get_running_loop()
        await asyncio.wait_for(asyncio.gather(
            *[t for t in scanner._art_prefetch_tasks if t.get_loop() is loop]), 30)
    assert plan["extract"] == 1                    # (read once, as before)
    assert scanner._progress.errors == 0
    errors = [r for r in caplog.records
              if r.levelno >= logging.ERROR and "custom.js" in r.getMessage()]
    assert errors == []
    assert any("Skipped" in r.getMessage() and "custom.js" in r.getMessage()
               for r in caplog.records)
    assert not store._tracks
    # remembered: an automatic scan (a freshness poll) leaves it alone
    from soniqboom.core.data import path_hash
    recs = store.get_config(scanner._REMOTE_GIVEUP_KEY + path_hash(root)) or {}
    (rel, rec), = recs.items()
    assert rel.endswith("/controllers/custom.js") and rec[2] == "error"
    gu = scanner._RemoteGiveUps(store, path_hash(root), auto=True)
    assert gu.held(rel, rec[1], rec[0]) is True


# ── D14: a staging I/O error is no "not a module" verdict ────────────────
def test_module_check_failed_after_a_staging_error_stays_an_error(tmp_path, probe):
    # The copy uade reads couldn't be made (a full disk): uade then read the
    # file as it is — a packed module says "module check failed" too.  A
    # counted, logged error, not a quiet skip.
    f = tmp_path / "discattd.dat"
    f.write_bytes(_BIN)
    probe["info"] = {"_ok": False, "_module_check_failed": True,
                     "_stage_error": "OSError: [Errno 28] No space left on device"}
    with pytest.raises(ValueError, match="staged copy could not be made") as e:
        md.extract(f, "t1")
    assert not isinstance(e.value, md.NotPlayableHere)
    assert "No space left" in str(e.value)


def test_real_uade_probe_reports_a_staging_error(tmp_path, monkeypatch):
    from soniqboom.core import xpk
    if not md._find_uade123():
        pytest.skip("uade123 not installed")
    f = tmp_path / "discattd.dat"
    f.write_bytes(_BIN)
    info = md.uade_get_info(f)                       # (control: uade's own verdict)
    assert info.get("_module_check_failed") and "_stage_error" not in info
    with pytest.raises(md.NotPlayableHere):
        md.extract(f, "t1")

    def _full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(xpk, "stage_for_uade", _full)
    info = md.uade_get_info(f)
    assert info.get("_module_check_failed")
    assert info["_stage_error"] == "OSError: [Errno 28] No space left on device"
    with pytest.raises(ValueError, match="No space left") as e:
        md.extract(f, "t1")
    assert not isinstance(e.value, md.NotPlayableHere)




def test_remote_extract_counts_a_staging_error(monkeypatch):
    # What a share scan's worker returns for it (``_extract_one_remote``, run
    # here in-process): an error the scan counts and logs — not the
    # "not playable here" a quiet skip is made of (uade's own verdict, the
    # control).
    from soniqboom.core import xpk
    if not md._find_uade123():
        pytest.skip("uade123 not installed")
    _p, res, _s, _l = scanner._extract_one_remote(_BIN, "/MAKEMKV/discattd.dat", "t1")
    assert scanner._not_playable_here(res), res

    def _full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(xpk, "stage_for_uade", _full)
    _p, res, _s, _l = scanner._extract_one_remote(_BIN, "/MAKEMKV/discattd.dat", "t1")
    assert isinstance(res, str) and not scanner._not_playable_here(res), res
    assert "No space left" in res
