# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A file a probe runs out of time on (``uade123 -g`` on a tune it never
finishes: 20 s, GitHub #49) isn't read again on every scan.  It failed, so
it isn't in the library, and the unchanged-file check skips only indexed
files: each rescan spent its 20 s again.  The scan remembers it with what
it gives up on (``scanner._GiveUps``, kind "timeout"): an automatic scan
(the watcher's, a light one) leaves it out until it changed or a growing
wait passed; a Re-Index (a manual scan) tries it again, after the rest of
the root.  A file that fails otherwise is read again as before."""
from __future__ import annotations

import asyncio
import concurrent.futures
import math
import os
import struct
import subprocess
import time
import wave
from pathlib import Path

import pytest

from soniqboom.core import metadata, scanner


def _wav(path: Path, freq: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / 8000)))
                               for i in range(8000)))


@pytest.fixture
def library(tmp_path, monkeypatch, tmp_data_dir):
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore
    monkeypatch.setattr(store_mod, "_store", TrackStore())
    monkeypatch.setattr(scanner, "_scan_count", 0)
    monkeypatch.setattr(scanner, "_progress", scanner.ScanProgress())

    async def no_dups(*a, **kw):
        return None
    monkeypatch.setattr(scanner, "_run_duplicate_detection_async", no_dups)
    monkeypatch.setattr(scanner, "_process_pool", lambda n: concurrent.futures.ThreadPoolExecutor(2))
    root = tmp_path / "lib"
    root.mkdir()
    for i, f in enumerate((330, 440, 550, 660)):
        _wav(root / f"t{i}.wav", f)
    return root.resolve(), store_mod._store


@pytest.fixture
def probes(monkeypatch):
    """Every file the scan reads, by name; the names in ``slow`` time out
    (``metadata.ProbeTimedOut``), those in ``bad`` fail otherwise."""
    st = {"read": [], "slow": set(), "bad": set()}
    real = scanner.extract

    def extract(path, *a, **k):
        name = Path(path).name
        st["read"].append(name)
        if name in st["slow"]:
            raise metadata.ProbeTimedOut(f"uade123 didn't finish reading {name} in 20 s")
        if name in st["bad"]:
            raise ValueError(f"uade123 rejected {name}")
        return real(path, *a, **k)
    monkeypatch.setattr(scanner, "extract", extract)
    return st


def _records(store, root) -> dict:
    from soniqboom.core.data import path_hash
    return store.get_config(scanner._GIVEUP_KEY + path_hash(str(root))) or {}


async def _scan(root, **kw):
    scanner._progress = scanner.ScanProgress()
    return await asyncio.wait_for(scanner._run_scan([str(root)], **kw), 60)


def _indexed(store) -> set:
    return {Path(t["path"]).name for t in store._tracks.values()}


async def test_a_file_whose_probe_timed_out_is_left_out_of_automatic_scans(library, probes):
    root, store = library
    probes["slow"].add("t2.wav")
    await _scan(root)
    assert "t2.wav" in probes["read"] and _indexed(store) == {"t0.wav", "t1.wav", "t3.wav"}
    assert scanner._progress.errors == 1
    rec = _records(store, root)
    assert list(rec) == [str(root / "t2.wav")] and rec[str(root / "t2.wav")][2:4] == ["timeout", 1]
    # A light scan (the watcher's full fallback, a start's) and a watcher
    # scan of the file itself: not read, not an error.
    for kw in ({"light": True}, {"scope": {str(root): frozenset({str(root / "t2.wav")})}}):
        probes["read"].clear()
        await _scan(root, **kw)
        assert "t2.wav" not in probes["read"], kw
        assert scanner._progress.errors == 0
    assert _records(store, root)[str(root / "t2.wav")][3] == 1


async def test_without_the_record_every_scan_read_it_again(library, probes, monkeypatch):
    """The other side: what a rescan did before (no record kept)."""
    root, store = library
    probes["slow"].add("t2.wav")
    monkeypatch.setattr(scanner, "_probe_timed_out", lambda result: False)
    await _scan(root)
    probes["read"].clear()
    await _scan(root, light=True)
    assert probes["read"] == ["t2.wav"]


async def test_a_re_index_tries_it_again_after_the_rest(library, probes, monkeypatch):
    root, store = library
    monkeypatch.setattr(scanner, "_process_pool", lambda n: concurrent.futures.ThreadPoolExecutor(1))
    probes["slow"].add("t2.wav")
    await _scan(root)
    _wav(root / "t9.wav", 880)                                  # new music meanwhile
    probes["read"].clear()
    await _scan(root)                                           # manual: no wait
    assert probes["read"] == ["t9.wav", "t2.wav"]               # the new file first
    assert _records(store, root)[str(root / "t2.wav")][2:4] == ["timeout", 2]   # a longer wait next
    probes["slow"].clear()                                      # (it reads now: a newer uade)
    await _scan(root)
    assert "t2.wav" in _indexed(store) and not _records(store, root)


async def test_a_changed_file_or_an_ended_wait_is_read_at_once(library, probes):
    from soniqboom.core.data import path_hash
    root, store = library
    probes["slow"].update({"t1.wav", "t2.wav"})
    await _scan(root)
    probes["slow"].clear()
    _wav(root / "t1.wav", 999)                                  # rewritten
    os.utime(root / "t1.wav", (time.time() + 5, time.time() + 5))
    key = scanner._GIVEUP_KEY + path_hash(str(root))
    rec = store.get_config(key)
    rec[str(root / "t2.wav")][4] -= scanner._GIVEUP_BASE_S + 1  # its wait is over
    store.set_config(key, rec)
    probes["read"].clear()
    await _scan(root, light=True)
    assert sorted(probes["read"]) == ["t1.wav", "t2.wav"]
    assert {"t1.wav", "t2.wav"} <= _indexed(store) and not _records(store, root)


async def test_a_file_that_fails_otherwise_is_read_again_as_before(library, probes):
    root, store = library
    probes["bad"].add("t2.wav")
    await _scan(root)
    assert not _records(store, root)
    probes["read"].clear()
    await _scan(root, light=True)
    assert probes["read"] == ["t2.wav"]


async def test_a_re_index_tries_a_few_at_most_the_rest_wait(library, probes, monkeypatch):
    root, store = library
    monkeypatch.setattr(scanner, "_GIVEUP_RETRY_TIMEOUTS", 1)
    probes["slow"].update({"t1.wav", "t2.wav"})
    await _scan(root)
    probes["read"].clear()
    await _scan(root)
    assert len(probes["read"]) == 1 and probes["read"][0] in ("t1.wav", "t2.wav")


@pytest.mark.parametrize("result, timed_out", [
    ("ProbeTimedOut: uade123 didn't finish reading x.okta in 20 s", True),
    ("TimeoutExpired: Command '['ffprobe', 'x']' timed out after 30 seconds", False),
    ("ValueError: uade123 rejected x.okta", False),
    ("TimeoutError: [Errno 60] Operation timed out", False),    # (the share's, not the file's)
    ("RuntimeError: ffprobe timed out", False),
    (None, False),
])
def test_what_counts_as_a_probe_that_ran_out_of_time(result, timed_out):
    assert scanner._probe_timed_out(result) is timed_out


def test_uade_s_probe_says_when_it_ran_out_of_time(monkeypatch, tmp_path):
    f = tmp_path / "x.okta"
    f.write_bytes(b"OKTASONG" + bytes(range(256)) * 4)
    from soniqboom.core import uade_formats, xpk
    monkeypatch.setattr(xpk, "stage_for_uade", lambda *a: None)
    monkeypatch.setattr(uade_formats, "player_args", lambda *a: [], raising=False)

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(metadata.forksafe, "run", slow)
    monkeypatch.setattr(metadata, "_find_uade123", lambda: "/usr/bin/true")
    info = metadata.uade_get_info(f)
    assert info["_ok"] is False and info["_timed_out"] is True

    def refused(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "module check failed")
    monkeypatch.setattr(metadata.forksafe, "run", refused)
    assert not metadata.uade_get_info(f).get("_timed_out")


def _timed_out_probe(monkeypatch) -> list:
    seen = []

    def timed_out(path):
        seen.append(Path(path).name)
        return {"_ok": False, "_error": "timed out after 20 seconds", "_timed_out": True}
    monkeypatch.setattr(metadata, "uade_get_info", timed_out)
    return seen


def test_a_lone_module_whose_probe_timed_out_is_still_indexed_by_its_name(monkeypatch, tmp_path):
    """The issue's file (a lone Oktalyzer tune uade never finishes
    reading) is indexed from its name, without a length, as it was — not
    left out of the library."""
    f = tmp_path / "freestyle.okta"
    f.write_bytes(b"OKTASONGCMOD" + bytes(range(256)) * 160)
    seen = _timed_out_probe(monkeypatch)
    meta = metadata.extract(f, "id-1")
    assert seen == ["freestyle.okta"] and "Oktalyzer" in (meta.format or "")


def test_a_module_with_its_companion_beside_it_raises_probe_timed_out(monkeypatch, tmp_path):
    """Not indexed otherwise (its companion is there: no lenient path) —
    the error the scan remembers."""
    (tmp_path / "mdat.tune1").write_bytes(b"TFMX-SONG " + bytes(range(256)) * 8)
    (tmp_path / "smpl.tune1").write_bytes(bytes(range(256)) * 8)
    seen = _timed_out_probe(monkeypatch)
    with pytest.raises(metadata.ProbeTimedOut, match="mdat.tune1"):
        metadata.extract(tmp_path / "mdat.tune1", "id-2")
    assert seen == ["mdat.tune1"]
    monkeypatch.setattr(metadata, "uade_get_info", lambda p: {"_ok": False, "_error": "score died"})
    with pytest.raises(ValueError) as exc:                      # (refused otherwise: not a time-out)
        metadata.extract(tmp_path / "mdat.tune1", "id-2")
    assert not isinstance(exc.value, metadata.ProbeTimedOut)


async def test_a_time_out_while_the_source_does_not_answer_is_not_recorded(library, probes, monkeypatch):
    root, store = library
    probes["slow"].add("t2.wav")
    monkeypatch.setattr(scanner, "_source_answers", lambda *a, **k: False)
    await _scan(root)
    assert not _records(store, root)
    probes["read"].clear()
    await _scan(root, light=True)
    assert probes["read"] == ["t2.wav"]                         # read again


async def test_changed_files_are_tried_whatever_the_cap(library, probes, monkeypatch):
    root, store = library
    monkeypatch.setattr(scanner, "_GIVEUP_RETRY_TIMEOUTS", 1)
    probes["slow"].update({"t1.wav", "t2.wav"})
    await _scan(root)
    for n in ("t1.wav", "t2.wav"):
        _wav(root / n, 999)
        os.utime(root / n, (time.time() + 5, time.time() + 5))
    probes["read"].clear()
    await _scan(root, light=True)
    assert sorted(probes["read"]) == ["t1.wav", "t2.wav"]
