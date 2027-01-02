# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The upgrade's health check and rollback — a small process of its own.

``core.updater`` swaps in the new release and restarts the server through
the usual restart (``admin._do_restart`` → ``os.execv``).  Right before, it
starts this script (standard library only, run from a copy in
``<data>/update/``, so neither install tree is needed to run it) on the
upgrade's record ``<data>/update/pending.json``.  It is started through a
throwaway parent (``--detach``) so it is no child of the server: the exec'd
image ends the children it inherits.

It waits for ``GET /api/health`` on the server's port to answer ``status:
ok`` as the new version, up to ``deadline_s`` (default 300 s, as long as
``run.sh`` waits for a start; four times that when the release converts the
library database).  "As the new version": the answer names it — or, when the
answer shows no version (a server listening on one LAN address shows it only
to 127.0.0.1), the start mark ``booted.json`` the server writes at its start
(``update_check.note_boot``) names it and is newer than the upgrade.  Then it
writes ``result.json`` (``status: ok``) and ends.

Otherwise — the deadline passed, or the server process ended and nothing
answers — it rolls back: it stops the new server if it still runs (SIGTERM,
then SIGKILL), puts the previous version back (a ZIP install: the folder
``<install>.previous`` back in place, the failed one kept as
``<install>.failed``; a git clone: the previous commit or branch checked out
again and ``.venv.previous`` back as ``.venv``), starts the server again
with the command line it had (its working folder and environment; output
to the log the server wrote to), records the new process id in the pid file
``run.sh`` keeps, waits for it to answer, and writes ``result.json``
(``status: rolled_back`` with the reason).

When the new version converted the library database (it raised the format,
recorded the conversion and its backup ``<data>/backups/db-v<old>-…`` in
``backups/.last-conversion.json`` after the upgrade began, and wrote the
converted ``library.json`` — ``db_restore.find_backup``) and never passed
the health check, the previous version can't read the converted database:
once the new server has stopped (its process ended and the port is free —
otherwise nothing is changed and ``status: failed`` says why), the watch
restores that backup (``core/db_restore``: checked against its manifest, copied,
swapped in file by file under a journal, the converted files set aside as
``backups/db-v<new>-failed-<stamp>/``, never deleted) and then rolls the code
back as above; ``result.json`` names both folders (``database``).  When the
backup can't be restored, nothing is rolled back: the new version stays and
``result.json`` says ``status: failed`` with the reason and the backup.  A
version that passed its health check is never rolled back.  A rollback that
fails says ``status: failed`` with the error.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

try:                                    # (imported from the package: the server, tests)
    from soniqboom.core import db_restore
except ImportError:                     # (the copy in <data>/update/, run with -I -S)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import db_restore                   # noqa: E402


def _log(msg: str) -> None:
    print(f"[soniqboom-update-watch] {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}",
          flush=True)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def health(url: str, timeout: float = 3.0) -> "dict | None":
    """The health answer (a dict), or None when nothing answers ok."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:   # noqa: S310 (loopback)
            if resp.status != 200:
                return None
            data = json.loads(resp.read(65536).decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:                                   # noqa: BLE001
        return None


def booted_as(boot: "tuple[str, float] | None", version: str) -> bool:
    """Does the start mark ``boot = (path, since)`` say ``version`` started
    after ``since``?"""
    if not boot:
        return False
    try:
        mark = json.loads(Path(boot[0]).read_text(encoding="utf-8"))
        return mark.get("version") == version and float(mark.get("time") or 0) >= boot[1]
    except Exception:                                   # noqa: BLE001
        return False


def healthy_as(answer: "dict | None", version: str,
               boot: "tuple[str, float] | None" = None) -> bool:
    """Does the health answer say this version runs and is ok?  An answer
    without a version (a server bound to one LAN address shows it only to
    127.0.0.1) counts when the start mark names ``version`` (``booted_as``)."""
    if not answer or answer.get("status") != "ok":
        return False
    got = answer.get("version")
    if got is None:
        return booted_as(boot, version)
    return got == version


def alive(pid: int) -> bool:
    """Is process ``pid`` running (a zombie is not)?"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except Exception:                                   # noqa: BLE001
        return True
    return bool(out) and not out.startswith("Z")


def wait_healthy(url: str, version: str, deadline_s: float, pid: "int | None",
                 *, poll_s: float = 1.0, dead_grace_s: float = 15.0,
                 boot: "tuple[str, float] | None" = None) -> "tuple[bool, str]":
    """Wait for ``version`` to answer healthy.  ``(True, "")``, or ``(False,
    why)`` once the deadline passed or ``pid`` ended and nothing answered for
    ``dead_grace_s`` (a supervisor may start it again)."""
    end = time.monotonic() + deadline_s
    dead_since = None
    while time.monotonic() < end:
        ans = health(url)
        if healthy_as(ans, version, boot):
            return True, ""
        if pid is not None and not alive(pid):
            dead_since = dead_since or time.monotonic()
            if time.monotonic() - dead_since >= dead_grace_s:
                return False, f"the server process of SoniqBoom {version} ended at its start"
        else:
            dead_since = None
        time.sleep(poll_s)
    ans = health(url)
    if ans and ans.get("status") == "ok":
        return False, (f"the server answered as version {ans.get('version')}, "
                       f"not {version}")
    return False, f"SoniqBoom {version} didn't answer its health check within {int(deadline_s)} s"


def _cmdline(pid: int) -> str:
    try:
        return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except Exception:                                   # noqa: BLE001
        return ""


def _stop(pid: int) -> None:
    if not alive(pid):
        return
    if "soniqboom" not in _cmdline(pid).lower():
        _log(f"pid {pid} is no SoniqBoom server any more — not stopped")
        return
    _log(f"stopping the unhealthy server (pid {pid})")
    for sig, wait in ((signal.SIGTERM, 30.0), (signal.SIGKILL, 10.0)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if not alive(pid):
                return
            time.sleep(0.25)


def _port_free(url: str) -> bool:
    import socket
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    try:
        with socket.create_connection((parts.hostname, parts.port or 80), timeout=1.0):
            return False
    except OSError:
        return True


def restore(p: dict) -> None:
    """Put the previous version back in place."""
    install = Path(p["install"])
    if p["kind"] == "zip":
        previous, failed = Path(p["previous"]), Path(p["failed"])
        if not previous.is_dir():
            raise RuntimeError(f"{previous} is missing — nothing to roll back to")
        if failed.exists():
            shutil.rmtree(failed, ignore_errors=True)
        if install.exists():
            os.rename(install, failed)
        os.rename(previous, install)
    else:
        git = p.get("git") or "git"
        subprocess.run([git, "-C", str(install), "checkout", "--quiet", p["git_prev_ref"]],
                       check=True, capture_output=True, timeout=120)
        venv_prev = Path(p["venv_previous"])
        venv = install / ".venv"
        if venv_prev.is_dir():
            failed = install / ".venv.failed"
            if failed.exists():
                shutil.rmtree(failed, ignore_errors=True)
            if venv.exists():
                os.rename(venv, failed)
            os.rename(venv_prev, venv)


def relaunch(p: dict) -> int:
    """Start the server again with its own command line, in its working
    folder (the install folder when that one is gone); returns the pid."""
    env = dict(os.environ)
    env.pop("SONIQBOOM_EXEC_LEFTOVERS", None)
    cwd = p.get("cwd")
    if not cwd or not os.path.isdir(cwd):
        cwd = p["install"]
    proc = subprocess.Popen(p["argv"], cwd=cwd, env=env,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    pidfile = p.get("pidfile")
    if pidfile:
        try:
            if Path(pidfile).read_text().strip() == str(p.get("pid")):
                Path(pidfile).write_text(f"{proc.pid}\n")
        except OSError:
            pass
    return proc.pid


def db_conversion(p: dict) -> "Path | None":
    """The backup of the library database the new version made (or reused)
    when it converted it during this upgrade — None when the release keeps
    the format or the database wasn't converted (``db_restore.find_backup``)."""
    try:
        if int(p.get("db_to") or 0) <= int(p.get("db_from") or 0):
            return None
    except (TypeError, ValueError):
        return None
    data_dir = p.get("data_dir") or (os.path.dirname(p["backups_dir"])
                                     if p.get("backups_dir") else None)
    if not data_dir:
        return None
    return db_restore.find_backup(Path(data_dir), int(p["db_from"]), int(p["db_to"]),
                                  float(p.get("started") or 0))


def _data_dir(p: dict) -> Path:
    return Path(p.get("data_dir") or os.path.dirname(p["backups_dir"]))


def watch(pending_path: Path) -> dict:
    p = json.loads(pending_path.read_text(encoding="utf-8"))
    result_path = Path(p["result"])
    url = p["health_url"]
    boot_new = (p["booted"], float(p.get("started") or 0)) if p.get("booted") else None
    _log(f"waiting for SoniqBoom {p['to']} to answer at {url}")
    ok, why = wait_healthy(url, p["to"], float(p.get("deadline_s", 300)), p.get("pid"),
                           poll_s=float(p.get("poll_s", 1.0)), boot=boot_new)
    base = {"from": p["from"], "to": p["to"], "kind": p["kind"],
            "needs_install": bool(p.get("needs_install")), "finished": time.time()}
    if ok:
        _log(f"SoniqBoom {p['to']} is up")
        res = {**base, "status": "ok", "version": p["to"]}
        _write_json(result_path, res)
        pending_path.unlink(missing_ok=True)
        return res
    _log(f"rolling back to {p['from']}: {why}")
    db_done = None
    try:
        if p.get("pid"):
            _stop(int(p["pid"]))
        end = time.monotonic() + 60
        while not _port_free(url) and time.monotonic() < end:
            time.sleep(0.5)
        backup = db_conversion(p)
        if backup is not None:
            # The files are only swapped while nothing of the new version runs:
            # its process could still append to library.aof or write a snapshot
            # over the restored one (library.lock only keeps merges out).
            running = None
            if p.get("pid") and alive(int(p["pid"])):
                running = f"its process {p['pid']} still runs"
            elif not _port_free(url):
                running = f"something still answers on {url}"
            if running:
                res = {**base, "status": "failed", "reason": why,
                       "error": (f"SoniqBoom {p['to']} converted the library database, which "
                                 f"{p['from']} can't read, and couldn't be stopped ({running}), "
                                 f"so nothing was rolled back or put back; the database from "
                                 f"before is in {backup} — see its README.txt")}
                _log(res["error"])
                _write_json(result_path, res)
                pending_path.unlink(missing_ok=True)
                return res
            _log(f"SoniqBoom {p['to']} converted the library database: putting back {backup}")
            try:
                db_done = db_restore.restore(_data_dir(p), backup, db_to=int(p["db_to"]),
                                             info={"from": p["from"], "to": p["to"]})
            except db_restore.RestoreIncomplete as exc:
                db_done = {"restored_from": str(backup), "incomplete": str(exc)}
            except Exception as exc:                    # noqa: BLE001 (RestoreError too)
                res = {**base, "status": "failed", "reason": why,
                       "error": (f"SoniqBoom {p['to']} converted the library database, "
                                 f"which {p['from']} can't read, and it couldn't be put back "
                                 f"({exc}), so the upgrade wasn't rolled back; the database "
                                 f"from before is in {backup} — see its README.txt")}
                _log(res["error"])
                _write_json(result_path, res)
                pending_path.unlink(missing_ok=True)
                return res
            if db_done:
                _log(f"library database put back from {db_done['restored_from']}; the "
                     f"converted files: {db_done.get('set_aside', '(completed at the start)')}")
        restore(p)
    except Exception as exc:                            # noqa: BLE001
        res = {**base, "status": "failed", "reason": why,
               "error": f"the rollback failed: {exc}",
               **({"database": db_done} if db_done else {})}
        _log(res["error"])
        _write_json(result_path, res)
        pending_path.unlink(missing_ok=True)
        return res
    # A supervisor (launchd) may already have started it again.
    rolled_at = time.time()
    time.sleep(2.0)
    if not health(url):
        try:
            pid = relaunch(p)
        except Exception as exc:                        # noqa: BLE001
            res = {**base, "status": "rolled_back", "version": p["from"], "reason": why,
                   "back": False, **({"database": db_done} if db_done else {}),
                   "error": f"version {p['from']} is back in place but couldn't be started: "
                            f"{exc} — start it as usual (bash run.sh)"}
            _log(res["error"])
            _write_json(result_path, res)
            pending_path.unlink(missing_ok=True)
            return res
        _log(f"started SoniqBoom {p['from']} again (pid {pid})")
    boot_old = (p["booted"], rolled_at) if p.get("booted") else None
    back, why2 = wait_healthy(url, p["from"],
                              float(p.get("rollback_deadline_s") or p.get("deadline_s", 300)), None,
                              poll_s=float(p.get("poll_s", 1.0)), boot=boot_old)
    res = {**base, "status": "rolled_back", "version": p["from"], "reason": why,
           "back": back}
    if db_done:
        res["database"] = db_done
    if not back:
        res["error"] = f"version {p['from']} didn't come back either: {why2}"
        _log(res["error"])
    _write_json(result_path, res)
    pending_path.unlink(missing_ok=True)
    return res


def main(argv: "list[str]") -> int:
    if len(argv) == 2 and argv[0] == "--detach":
        # The throwaway parent: start the watcher in a session of its own and
        # end at once, so the watcher is no child of the server.
        subprocess.Popen([sys.executable, "-I", "-S", "-B", os.path.abspath(__file__), argv[1]],
                         stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        return 0
    if len(argv) != 1:
        print("usage: update_watch.py [--detach] <pending.json>", file=sys.stderr)
        return 2
    try:
        watch(Path(argv[0]))
    except Exception as exc:                            # noqa: BLE001
        _log(f"the update watch failed: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
