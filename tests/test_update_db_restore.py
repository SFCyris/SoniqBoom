# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The upgrade's follow-up (2026-12-02): the library database put back after a
failed upgrade that began converting it (core/db_restore via core/update_watch,
completed at a start by persistence), and no one-click upgrade under a service
manager (update_check.detect_supervisor: systemd, launchd).  Throwaway data
folders only; the backups are made by the real ``persistence.backup_before_upgrade``."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom import __version__
from soniqboom.core import db_restore, persistence, update_watch, updater
from soniqboom.core import update_check as uc

ROOT = Path(__file__).resolve().parent.parent


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _tree(root: Path, version: str) -> Path:
    (root / "soniqboom").mkdir(parents=True)
    (root / "soniqboom" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    return root


OLD_SNAPSHOT = {"db_version": 2, "tracks": {"t1": {"title": "Before"}}, "playlists": {}}
NEW_SNAPSHOT = {"db_version": 3, "tracks": {"t1": {"title": "Converted"}}, "playlists": {},
                "per_account": True}


@pytest.fixture
def db(tmp_path):
    """A data folder holding a V2 library, its pre-conversion backup (made by
    the backup code), then converted "to V3" by the failed version."""
    data = tmp_path / "data"
    (data / "radio").mkdir(parents=True)
    (data / "library.json").write_bytes(json.dumps(OLD_SNAPSHOT).encode())
    (data / "library.aof").write_bytes(b'{"op":"play","id":"t1"}\n')
    (data / "radio" / "favorites.json").write_text('{"favs": [1]}')
    (data / "subsonic_state.json").write_text('{"stars": ["t1"]}')
    before = {r: _sha(data / r) for r in ("library.json", "library.aof",
                                          "radio/favorites.json", "subsonic_state.json")}
    started = time.time() - 2
    backup = persistence.backup_before_upgrade(data, 2)
    db_restore.record_conversion(data, backup, 2, 3)                 # (as _convert does)
    # the conversion: a new snapshot (the old one rotated to .bak), the AOF
    # dropped, then the failed version's own writes
    os.replace(data / "library.json", data / "library.json.bak")
    (data / "library.json").write_bytes(json.dumps(NEW_SNAPSHOT).encode())
    (data / "library.aof").unlink()
    (data / "library.aof").write_bytes(b'{"op":"v3-record"}\n')
    (data / "subsonic_state.json").write_text('{"stars": ["t1"], "v": 3}')
    return SimpleNamespace(data=data, backup=backup, before=before, started=started,
                           converted=_sha(data / "library.json"))


def _pending(tmp_path, db, **kw):
    tmp_path.mkdir(parents=True, exist_ok=True)
    inst = _tree(tmp_path / "SoniqBoom", "1.0.1")
    _tree(tmp_path / "SoniqBoom.previous", "1.0.0")
    p = {"kind": "zip", "from": "1.0.0", "to": "1.0.1", "install": str(inst),
         "previous": str(tmp_path / "SoniqBoom.previous"), "failed": str(inst) + ".failed",
         "pid": None, "argv": [sys.executable, "-c", "pass"], "cwd": str(tmp_path),
         "health_url": "http://127.0.0.1:9/api/health", "deadline_s": 0.3, "poll_s": 0.05,
         "rollback_deadline_s": 0.5, "result": str(tmp_path / "result.json"),
         "pidfile": None, "db_from": 2, "db_to": 3, "data_dir": str(db.data),
         "backups_dir": str(db.data / "backups"), "started": db.started, **kw}
    path = tmp_path / "pending.json"
    path.write_text(json.dumps(p))
    return inst, path


@pytest.fixture
def quiet_watch(monkeypatch):
    """The watch with the new version never answering; after the relaunch the
    previous one does."""
    relaunched = []
    monkeypatch.setattr(update_watch, "health", lambda url, timeout=3.0:
                        {"status": "ok", "version": "1.0.0"} if relaunched else None)
    monkeypatch.setattr(update_watch, "relaunch", lambda p: relaunched.append(p) or 4242)
    monkeypatch.setattr(update_watch, "_port_free", lambda url: True)
    monkeypatch.setattr(update_watch.time, "sleep", lambda s: None)
    return relaunched


def _failed_folders(data: Path) -> list:
    return sorted(p for p in (data / "backups").iterdir() if "-failed-" in p.name)


# ── 1. converted and never healthy → the database is put back ─────────────────

def test_converted_and_unhealthy_restores_the_database(tmp_path, db, quiet_watch):
    inst, pend = _pending(tmp_path, db)
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and res["back"] is True, res
    assert updater.tree_version(inst) == "1.0.0"                     # code rolled back too
    for rel, sha in db.before.items():                               # every file as before
        assert _sha(db.data / rel) == sha, rel
    assert not (db.data / "library.json.bak").exists()               # (held the V2 copy: set aside)
    state = persistence.load_snapshot(db.data)                       # the previous version reads it
    assert persistence.state_db_version(state) == 2 and state["tracks"]["t1"]["title"] == "Before"
    [aside] = _failed_folders(db.data)
    assert aside.name.startswith("db-v3-failed-")
    assert _sha(aside / "library.json") == db.converted                # converted files kept
    assert (aside / "library.aof").read_bytes() == b'{"op":"v3-record"}\n'
    assert (aside / "library.json.bak").is_file() and (aside / "SET-ASIDE.txt").is_file()
    assert res["database"]["restored_from"] == str(db.backup)
    assert res["database"]["set_aside"] == str(aside)
    assert db.backup.is_dir() and (db.backup / "manifest.json").is_file()   # backup kept
    left = [p.name for p in (db.data / "backups").iterdir() if p.name.startswith(".")]
    assert left == []                                                # no staging / journal


def test_a_damaged_backup_is_not_restored_and_nothing_is_rolled_back(tmp_path, db, quiet_watch):
    (db.backup / "library.json").write_bytes(b"{}")                  # not its recorded SHA-256
    inst, pend = _pending(tmp_path, db)
    res = update_watch.watch(pend)
    assert res["status"] == "failed" and "couldn't be put back" in res["error"]
    assert str(db.backup) in res["error"]
    assert _sha(db.data / "library.json") == db.converted            # untouched
    assert updater.tree_version(inst) == "1.0.1" and quiet_watch == []
    assert _failed_folders(db.data) == []


@pytest.fixture
def fresh_store():
    from soniqboom.core import store as store_mod
    old = store_mod._store
    store_mod._store = None
    yield
    store_mod._store = old
    persistence.release_library()


def test_a_real_conversion_is_recorded_and_put_back(tmp_path, quiet_watch, fresh_store):
    """The real start-up conversion (V1 → V2, persistence._convert) records
    its backup; the watch puts that back byte for byte."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "library.json").write_text(json.dumps(
        {"tracks": {"t1": {"id": "t1", "path": "/m/t1.mp3", "title": "t1"}},
         "play_stats": {"t1": {"count": 3, "last_played": 100}}}))
    with open(data / "library.aof", "w") as f:
        f.write(json.dumps({"op": "record_play", "ts": 200, "id": "t1"}) + "\n")
    before = _files(data)
    started = time.time() - 1
    persistence.init_persistence(data)                               # converts (DB_VERSION 2)
    rec = json.loads((data / "backups" / db_restore.CONVERSION_NAME).read_text())
    assert rec["db_from"] == 1 and rec["db_to"] == persistence.DB_VERSION
    assert rec["backup"].startswith("db-v1-") and rec["time"] >= started
    assert json.loads((data / "library.json").read_text())["db_version"] == persistence.DB_VERSION
    assert _files(data) != before
    inst, pend = _pending(tmp_path, SimpleNamespace(data=data, started=started),
                          db_from=1, db_to=persistence.DB_VERSION)
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and res["database"]["restored_from"].endswith(rec["backup"])
    assert _files(data) == before                                    # the V1 files, byte for byte
    [aside] = _failed_folders(data)
    assert json.loads((aside / "library.json").read_text())["db_version"] == persistence.DB_VERSION


# ── 2. healthy → never touched ───────────────────────────────────────────────

def test_a_healthy_new_version_keeps_its_converted_database(tmp_path, db, monkeypatch):
    monkeypatch.setattr(update_watch, "health",
                        lambda url, timeout=3.0: {"status": "ok", "version": "1.0.1"})
    inst, pend = _pending(tmp_path, db)
    res = update_watch.watch(pend)
    assert res["status"] == "ok" and "database" not in res
    assert _sha(db.data / "library.json") == db.converted
    assert (db.data / "library.json.bak").exists() and _failed_folders(db.data) == []
    assert updater.tree_version(inst) == "1.0.1"


# ── 3. not converted → the rollback as before, the database untouched ────────

def _files(data: Path) -> dict:
    return {p.relative_to(data).as_posix(): _sha(p) for p in data.rglob("*")
            if p.is_file() and "backups" not in p.parts and p.name != "library.lock"}


def test_an_earlier_conversions_backup_is_never_restored(tmp_path, quiet_watch):
    """QA's case: an earlier failed upgrade left its backup and record; the
    library has changed since (the old server wrote it after this upgrade
    began); this upgrade's version failed before converting — the current
    library stays."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "library.json").write_text(json.dumps({**OLD_SNAPSHOT, "note": "weeks ago"}))
    earlier = persistence.backup_before_upgrade(data, 2)
    db_restore.record_conversion(data, earlier, 2, 3)
    rec = data / "backups" / db_restore.CONVERSION_NAME
    j = json.loads(rec.read_text())
    j["time"] -= 3600 * 24 * 21
    rec.write_text(json.dumps(j))
    started = time.time() - 5
    (data / "library.json").write_text(json.dumps({**OLD_SNAPSHOT, "note": "today"}))
    before = _files(data)
    inst, pend = _pending(tmp_path, SimpleNamespace(data=data, started=started))
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and "database" not in res
    assert updater.tree_version(inst) == "1.0.0"
    assert _files(data) == before
    assert json.loads((data / "library.json").read_text())["note"] == "today"
    assert _failed_folders(data) == []


def test_a_conversion_recorded_but_never_written_leaves_the_database_alone(tmp_path, db,
                                                                         quiet_watch):
    # the new version backed up and recorded, then failed before its write:
    # library.json is still V2 (the previous version reads it)
    (db.data / "library.json").write_bytes(json.dumps(OLD_SNAPSHOT).encode())
    before = _files(db.data)
    inst, pend = _pending(tmp_path, db)
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and "database" not in res
    assert _files(db.data) == before and _failed_folders(db.data) == []


def test_no_conversion_record_leaves_the_database_alone(tmp_path, db, quiet_watch):
    (db.data / "backups" / db_restore.CONVERSION_NAME).unlink()
    before = _files(db.data)
    inst, pend = _pending(tmp_path, db)
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and "database" not in res
    assert updater.tree_version(inst) == "1.0.0"
    assert _files(db.data) == before and _failed_folders(db.data) == []


def test_the_database_is_left_alone_while_the_new_server_still_runs(tmp_path, db, quiet_watch,
                                                                     monkeypatch):
    # a clock that moves a second per look: the watch's 60 s wait for the
    # port ends at once instead of spinning
    clock = [0.0]

    def tick():
        clock[0] += 1.0
        return clock[0]
    monkeypatch.setattr(update_watch, "time", SimpleNamespace(
        time=time.time, strftime=time.strftime, sleep=lambda s: None, monotonic=tick))
    monkeypatch.setattr(update_watch, "_stop", lambda pid: None)     # (not stopped)
    monkeypatch.setattr(update_watch, "alive", lambda pid: True)
    inst, pend = _pending(tmp_path, db, pid=os.getpid())
    res = update_watch.watch(pend)
    assert res["status"] == "failed" and "still runs" in res["error"]
    assert str(db.backup) in res["error"]
    assert _sha(db.data / "library.json") == db.converted            # untouched
    assert updater.tree_version(inst) == "1.0.1" and quiet_watch == []
    # …and while something still answers on the port
    monkeypatch.setattr(update_watch, "alive", lambda pid: False)
    monkeypatch.setattr(update_watch, "_port_free", lambda url: False)
    inst2, pend2 = _pending(tmp_path / "b", db)
    res = update_watch.watch(pend2)
    assert res["status"] == "failed" and "still answers" in res["error"]
    assert _sha(db.data / "library.json") == db.converted


def test_a_release_keeping_the_format_never_looks_at_the_database(tmp_path, db, quiet_watch):
    inst, pend = _pending(tmp_path, db, db_to=2)
    res = update_watch.watch(pend)
    assert res["status"] == "rolled_back" and "database" not in res
    assert _sha(db.data / "library.json") == db.converted


# ── 4. a crash at any step leaves a readable database ─────────────────────────

def _steps(tmp_path, db) -> list:
    """The restore's steps, from a dry run on a copy."""
    import shutil
    copy = tmp_path / "copy"
    shutil.copytree(db.data, copy)
    seen = []
    db_restore._STEP_HOOK = seen.append
    try:
        backup = copy / "backups" / db.backup.name
        db_restore.restore(copy, backup, db_to=3)
    finally:
        db_restore._STEP_HOOK = None
    return seen


_CRASH = """
import os, sys
from pathlib import Path
from soniqboom.core import db_restore
target = sys.argv[3]
db_restore._STEP_HOOK = lambda name: os._exit(9) if name == target else None
db_restore.restore(Path(sys.argv[1]), Path(sys.argv[2]), db_to=3)
os._exit(0)
"""


def test_a_crash_at_any_step_leaves_a_readable_database(tmp_path, db):
    import shutil
    steps = _steps(tmp_path, db)
    assert "commit" in steps and any(s.startswith("replace:") for s in steps)
    pristine = tmp_path / "pristine"
    shutil.copytree(db.data, pristine)
    for step in steps:
        shutil.rmtree(db.data)
        shutil.copytree(pristine, db.data)
        r = subprocess.run([sys.executable, "-c", _CRASH, str(db.data),
                            str(db.data / "backups" / db.backup.name), step],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        assert r.returncode == 9, (step, r.stderr)                   # it died at that step
        # right after the crash every file is whole (each one swapped atomically)
        for name in ("library.json", "library.json.bak"):
            if (db.data / name).exists():
                json.loads((db.data / name).read_text())
        committed = steps.index(step) > steps.index("commit")
        # the next start completes it before it reads the library
        persistence._finish_db_restore(db.data)
        state = persistence.load_snapshot(db.data)
        if committed:
            for rel, sha in db.before.items():
                assert _sha(db.data / rel) == sha, (step, rel)
            assert persistence.state_db_version(state) == 2, step
            assert len(_failed_folders(db.data)) == 1, step
        else:                                                        # never begun: as it was
            assert _sha(db.data / "library.json") == db.converted, step
            assert persistence.state_db_version(state) == 3, step
            assert _failed_folders(db.data) == [], step
        hidden = [p.name for p in (db.data / "backups").iterdir() if p.name.startswith(".")]
        # no staging / set-aside / journal left; the conversion's record only
        # while the conversion stands
        assert hidden == ([] if committed else [db_restore.CONVERSION_NAME]), (step, hidden)


def test_the_start_completes_a_restore_a_crash_cut_short(tmp_path, db, fresh_store):
    """persistence.init_persistence itself (not only its helper) completes the
    journal before it reads the library — else the V3 snapshot left behind
    would refuse the start as a newer database."""
    r = subprocess.run([sys.executable, "-c", _CRASH, str(db.data), str(db.backup),
                        "replace:library.json"], cwd=ROOT, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 9, r.stderr
    assert (db.data / "backups" / db_restore.JOURNAL_NAME).is_file()
    assert _sha(db.data / "library.json") == db.converted            # not swapped yet
    persistence.init_persistence(db.data)
    assert not (db.data / "backups" / db_restore.JOURNAL_NAME).exists()
    # The V2 library is back (this version, whose database is V3 itself,
    # then converts it again: a fresh backup first).
    snap = json.loads((db.data / "library.json").read_text())
    assert snap["tracks"]["t1"]["title"] == "Before" and "per_account" not in snap
    assert snap["db_version"] == persistence.DB_VERSION == 3
    assert len(_failed_folders(db.data)) == 1


def test_a_restore_that_cant_complete_refuses_the_start(tmp_path, db):
    db_restore._STEP_HOOK = lambda n: (_ for _ in ()).throw(OSError("disk gone")) \
        if n.startswith("replace:library.json") else None
    try:
        with pytest.raises(db_restore.RestoreIncomplete):
            db_restore.restore(db.data, db.backup, db_to=3)
    finally:
        db_restore._STEP_HOOK = None
    assert (db.data / "backups" / db_restore.JOURNAL_NAME).is_file()
    # its staged copy lost too: the start is refused rather than load a mix
    for p in (db.data / "backups").iterdir():
        if p.name.startswith(db_restore.STAGING_PREFIX):
            (p / "library.json").unlink()
    with pytest.raises(persistence.DatabaseVersionError, match="interrupted"):
        persistence._finish_db_restore(db.data)


def test_the_watch_runs_the_restore_from_its_copy(tmp_path, db):
    """As the updater copies them: update_watch.py and db_restore.py in the
    data folder, run with -I -S (no soniqboom package) — the import works."""
    import shutil
    d = tmp_path / "update"
    d.mkdir()
    for name in ("update_watch.py", "db_restore.py"):
        shutil.copy2(ROOT / "soniqboom" / "core" / name, d / name)
    r = subprocess.run([sys.executable, "-I", "-S", "-c",
                        f"import runpy; m = runpy.run_path({str(d / 'update_watch.py')!r}); "
                        "print(m['db_restore'].__file__)"],
                       capture_output=True, text=True, timeout=30, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(d / "db_restore.py")


# ── launchd / systemd: no one-click upgrade ───────────────────────────────────

def _ran(rc, out=""):
    return SimpleNamespace(returncode=rc, stdout=out)


LAUNCHCTL = "gui/501/com.example.soniqboom = {\n\tactive count = 1\n\tstate = running\n\n" \
            "\tprogram = /bin/bash\n\tpid = 4242\n\tkeepalive = 1\n}\n"


def test_detect_systemd_and_launchd_from_stubbed_facts():
    det = uc.detect_supervisor
    assert det(env={"INVOCATION_ID": "x"}, platform="linux") == {"kind": "systemd"}
    assert det(env={}, platform="linux") is None
    # Terminal, run.sh from Terminal, an app opened from the Finder: no service
    for label in ("", "0", "application.com.apple.Terminal.123.456"):
        assert det(env={"XPC_SERVICE_NAME": label}, platform="darwin",
                   run=lambda t: pytest.fail("launchctl asked"), uid=501) is None, label
    # a LaunchAgent whose job runs this server (its pid above us)
    asked = []
    got = det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="darwin", uid=501,
              run=lambda t: asked.append(t) or _ran(0, LAUNCHCTL), ancestors=lambda: {4242, 77})
    assert got == {"kind": "launchd", "label": "com.example.soniqboom", "domain": "gui/501",
                   "plist": None}
    assert asked == ["gui/501/com.example.soniqboom"]
    # a LaunchDaemon (system domain)
    got = det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="darwin", uid=0,
              run=lambda t: _ran(0, LAUNCHCTL) if t.startswith("system/") else _ran(113),
              ancestors=lambda: {4242})
    assert got["domain"] == "system"
    # the label merely inherited (the job's pid isn't above us, its program
    # isn't SoniqBoom), or no such job
    assert det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="darwin", uid=501,
               run=lambda t: _ran(0, LAUNCHCTL), ancestors=lambda: {1, 99},
               root=Path("/opt/sb")) is None
    assert det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="darwin", uid=501,
               run=lambda t: _ran(113), ancestors=lambda: {4242}) is None
    # launchctl can't be run: the label counts (refusing is the safe side)
    def boom(t):
        raise OSError("no launchctl")
    assert det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="darwin",
               uid=501, run=boom)["kind"] == "launchd"
    # not macOS: the label means nothing
    assert det(env={"XPC_SERVICE_NAME": "com.example.soniqboom"}, platform="linux") is None


RUNSH_JOB = ("system/org.example.music = {\n\tpath = /Library/LaunchDaemons/org.example.music.plist\n"
             "\ttype = LaunchDaemon\n\tstate = running\n\n\tprogram = /bin/bash\n"
             "\targuments = {\n\t\t/bin/bash\n\t\t/opt/sb/run.sh\n\t}\n\n"
             "\tworking directory = /opt/sb\n\tpid = 555\n}\n")
OTHER_JOB = ("gui/501/com.example.other = {\n\tpath = /x.plist\n\tprogram = /usr/bin/other\n"
             "\targuments = {\n\t\t/usr/bin/other\n\t}\n\tpid = 556\n}\n")


def test_detect_a_launchd_job_that_runs_run_sh():
    """run.sh starts the server in the background and ends: the server's
    parent is launchd (pid 1), the job's pid is gone or a new run.sh — the
    job's program / arguments name run.sh, so it counts."""
    det = uc.detect_supervisor
    env = {"XPC_SERVICE_NAME": "org.example.music"}
    got = det(env=env, platform="darwin", uid=0, ancestors=lambda: {os.getpid(), 1},
              run=lambda t: _ran(0, RUNSH_JOB) if t.startswith("system/") else _ran(113),
              root=Path("/opt/sb"))
    assert got == {"kind": "launchd", "label": "org.example.music", "domain": "system",
                   "plist": "/Library/LaunchDaemons/org.example.music.plist"}
    # the job's pid is gone and the job is some other program: not ours
    assert det(env={"XPC_SERVICE_NAME": "com.example.other"}, platform="darwin", uid=501,
               ancestors=lambda: {os.getpid(), 1}, run=lambda t: _ran(0, OTHER_JOB),
               root=Path("/opt/sb")) is None
    # the install folder named (no run.sh, no "soniqboom" in the job)
    job = OTHER_JOB.replace("/usr/bin/other\n\t}", "/usr/bin/other\n\t\t/srv/music/main.py\n\t}")
    assert det(env={"XPC_SERVICE_NAME": "com.example.other"}, platform="darwin", uid=501,
               ancestors=lambda: {1}, run=lambda t: _ran(0, job),
               root=Path("/srv/music"))["kind"] == "launchd"


@pytest.mark.parametrize("sup", [{"kind": "systemd"},
                                 {"kind": "launchd", "label": "com.example.sb", "domain": "gui/501"}])
def test_a_service_managed_server_is_refused(monkeypatch, tmp_path, sup):
    monkeypatch.setattr(uc, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(uc, "supervisor", lambda: sup)
    a, b, c = uc.parse_version(__version__)
    with pytest.raises(updater.UpdateError, match=f"{sup['kind']} service"):
        updater.check_can_start(f"{a}.{b}.{c + 1}", "zip")


def test_a_terminal_started_server_still_upgrades(monkeypatch, tmp_path):
    monkeypatch.setattr(uc, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(uc, "supervisor", lambda: None)
    a, b, c = uc.parse_version(__version__)
    updater.check_can_start(f"{a}.{b}.{c + 1}", "zip")               # (no refusal)


def test_launchd_steps_unload_install_and_load_the_job(tmp_path, monkeypatch):
    sup = {"kind": "launchd", "label": "com.example.sb", "domain": "gui/501",
           "plist": "/Users/me/Library/LaunchAgents/com.example.sb.plist"}
    steps = uc.update_steps("zip", "9.9.9", tmp_path, supervisor=sup)
    allcmds = "\n".join(st["commands"] for st in steps)
    # unload the job, then stop a server its run.sh left running (bootout
    # doesn't stop an abandoned process group; the new run.sh would find it
    # alive and start nothing) — in the old folder, before the install
    assert steps[0]["commands"].splitlines() == ["launchctl bootout gui/501/com.example.sb",
                                                 f"cd {tmp_path}", "bash shutdown.sh"]
    assert "bash install.sh" in steps[1]["commands"] and "soniqboom-9.9.9" in steps[1]["commands"]
    assert steps[-1]["commands"] == ("launchctl bootstrap gui/501 "
                                     "/Users/me/Library/LaunchAgents/com.example.sb.plist")
    assert str(tmp_path) in steps[-1]["title"]                       # (point the plist there)
    # nothing launchd would fight: no run.sh / restart.sh, shutdown.sh only after bootout
    for word in ("run.sh", "restart.sh", "kickstart"):
        assert word not in allcmds.replace("shutdown.sh", ""), word
    assert allcmds.count("shutdown.sh") == 1
    # a LaunchDaemon needs sudo; a git clone keeps its folder
    monkeypatch.setattr(uc, "_git_on_branch", lambda root: True)
    d = uc.update_steps("git", "9.9.9", tmp_path, supervisor={**sup, "domain": "system"})
    assert d[0]["commands"].splitlines() == ["sudo launchctl bootout system/com.example.sb",
                                             f"cd {tmp_path}", "sudo bash shutdown.sh"]
    assert "git pull" in d[1]["commands"] and "restart.sh" not in d[1]["commands"]
    assert d[-1]["commands"].startswith("sudo launchctl bootstrap system ")
    # no service: the usual steps
    assert uc.update_steps("zip", "9.9.9", tmp_path)[-1]["commands"].endswith("bash run.sh")


@pytest.fixture
def admin_client(tmp_data_dir, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from soniqboom import config, main
    from soniqboom.core import users as users_mod
    from soniqboom.core.users import UserStore
    conf = tmp_path / "SoniqBoom.conf"
    conf.write_text("{}")
    real_load = config.load_local_conf
    monkeypatch.setattr(config, "load_local_conf", lambda path=None: real_load(conf))
    st_dir = tmp_path / "update-state"
    st_dir.mkdir()
    monkeypatch.setattr(uc, "state_dir", lambda: st_dir)
    monkeypatch.setattr(uc, "install_type", lambda root=None: "zip")
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    adm = st.create("admin", "Old-pass-123!", "admin")
    c = TestClient(main.app, base_url="http://127.0.0.1:8471")
    c.cookies.set("sb_session", st.issue_session(adm.id)[0])
    a, b, cc = uc.parse_version(__version__)
    uc.save_state({"latest": {"version": f"{a}.{b}.{cc + 1}"}})
    return c, f"{a}.{b}.{cc + 1}"


def test_api_shows_steps_not_the_button_under_launchd(admin_client, monkeypatch):
    from soniqboom.core import netpolicy
    c, new = admin_client
    monkeypatch.setattr(netpolicy, "blocked", lambda target=None: False)
    monkeypatch.setattr(uc, "supervisor",
                        lambda: {"kind": "launchd", "label": "com.example.sb", "domain": "gui/501"})
    j = c.get("/api/admin/update").json()
    assert j["one_click"] is None and j["supervisor"]["kind"] == "launchd"
    assert j["steps"][0]["commands"].splitlines()[0] == "launchctl bootout gui/501/com.example.sb"
    assert j["steps"][0]["commands"].splitlines()[-1] == "bash shutdown.sh"
    r = c.post("/api/admin/update/upgrade", json={"version": new})
    assert r.status_code == 409 and "launchd service" in r.json()["detail"]
    monkeypatch.setattr(uc, "supervisor", lambda: None)
    j = c.get("/api/admin/update").json()
    assert j["one_click"] == "native" and j["supervisor"] is None
