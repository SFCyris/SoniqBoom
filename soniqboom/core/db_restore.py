# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Put the library database back as it was before a failed upgrade converted it.

The one case (``core/update_watch``): a one-click upgrade whose new version
raised the database format (``persistence.DB_VERSION``), began converting the
library at its start — which first backs the files up to
``<data>/backups/db-v<old>-<YYYYmmdd-HHMMSS>/`` (``persistence.
backup_before_upgrade``: each file with its size and SHA-256 in
``manifest.json``) — and never passed its health check.  The previous version
can't read a converted database, so the health watch restores that backup
before it puts the previous version back.  A version that passed its health
check is never touched by this.

``restore`` (the server is stopped; the library's ``library.lock`` is held so
no merge runs):

1. **Check the backup** as the backup code does: ``manifest.json`` readable,
   every file it names there, with its size and SHA-256.  Anything else: the
   restore is refused and nothing changes.
2. **Prepare** — nothing in the data folder changes yet:
     * the backup's files copied to ``backups/.db-restore-<stamp>/``, each
       fsync'd and checked against the manifest's SHA-256;
     * the files that are replaced or removed (the converted ones) linked —
       copied and checked where links fail — into
       ``backups/.failed-db-v<new>-failed-<stamp>.incomplete/``.
   A crash here leaves the converted files as they were; the leftovers are
   removed by the next ``finish``.
3. **Commit**: the journal ``backups/.db-restore.json`` (what replaces what)
   written and fsync'd.  From here on the restore is finished, never undone.
4. Each backup file ``os.replace``d over the data folder's file (atomic: a
   file is always either whole converted or whole restored), then the files
   the backup doesn't hold that a conversion leaves behind removed —
   ``library.aof`` (when the backup has none), ``library.json.bak``,
   ``library.json.prev`` (they may hold the converted database) and set-aside
   ``library.aof.late-exec-*`` files.  Every restored file is checked against
   the manifest again.
5. The set-aside folder renamed to ``backups/db-v<new>-failed-<stamp>/``
   (with a ``SET-ASIDE.txt``; never deleted), the staging folder, the
   conversion's record (``.last-conversion.json``, when it names this
   backup) and the journal removed.

``finish`` completes a restore a crash interrupted after step 3 from the
journal (steps 4–5 again: each is idempotent).  The health watch runs it
before restoring, and the server runs it at every start before it opens the
library (``persistence.init_persistence``), so a half-restored database is
never loaded: it either finishes, or the start is refused.

Standard library only: the health watch runs it from a copy in
``<data>/update/`` next to its own (``python -I -S``).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

BACKUPS_DIRNAME = "backups"                     # = persistence.BACKUPS_DIRNAME
JOURNAL_NAME = ".db-restore.json"
# Written by ``persistence._convert`` right after its backup, before it
# changes a library file: which backup this conversion uses, from which
# format to which, when (``record_conversion``).  The health watch restores
# only on this record (``find_backup``), never by guessing from file times.
CONVERSION_NAME = ".last-conversion.json"
STAGING_PREFIX = ".db-restore-"
SET_ASIDE_TMP_PREFIX = ".failed-"               # (not ".db-v…": the backup code
                                                #  removes ".db-v*.incomplete" folders)
# What a conversion may leave in the data folder that the backup doesn't hold
# (removed after being set aside — the backup's README says the same).
_LEFTOVERS = ("library.aof", "library.json.bak", "library.json.prev")

# Tests: called with each step's name (``step:<name>``) — raising there is a
# crash at that point.
_STEP_HOOK = None


class RestoreError(Exception):
    """The restore can't be made; nothing in the data folder changed."""


class RestoreIncomplete(Exception):
    """The restore was committed but not completed: ``finish`` completes it
    (the next start of the server runs it)."""


def _step(name: str) -> None:
    if _STEP_HOOK is not None:
        _STEP_HOOK(name)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_file(path: Path) -> None:
    with open(path, "rb") as f:
        os.fsync(f.fileno())


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


class _LibraryLock:
    """``<data>/library.lock`` (``persistence._library_flock``): no merge of a
    SoniqBoom process writes the library while the files are swapped."""

    def __init__(self, data_dir: Path, wait_s: float = 120.0) -> None:
        self.path, self.wait_s, self.fd = data_dir / "library.lock", wait_s, None

    def __enter__(self):
        try:
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            self.fd = None                  # (as persistence: no lock file, no lock)
            return self
        end = time.monotonic() + self.wait_s
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > end:
                    os.close(self.fd)
                    self.fd = None
                    raise RestoreError("another SoniqBoom process holds the library "
                                       "(library.lock) — it was not restored")
                time.sleep(0.25)
            except OSError:
                # (a file system without flock — some network shares, ENOLCK:
                # persistence._library_flock goes on without the lock too)
                os.close(self.fd)
                self.fd = None
                return self

    def __exit__(self, *exc) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


# ── The backup ──────────────────────────────────────────────────────────────

def backup_files(folder: Path) -> dict:
    """The backup's ``{rel: {"size", "sha256"}}`` — checked as the backup code
    checks it (``persistence.backup_before_upgrade``): ``manifest.json``
    readable, each file there with that size and SHA-256.  RestoreError
    otherwise."""
    try:
        m = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RestoreError(f"the backup {folder} has no readable manifest.json ({exc})")
    files = m.get("files") if isinstance(m, dict) else None
    if not isinstance(files, dict) or not files:
        raise RestoreError(f"the backup {folder} lists no files")
    for rel, f in files.items():
        p = folder / rel
        if (not isinstance(rel, str) or rel.startswith("/") or ".." in Path(rel).parts
                or not isinstance(f, dict)):
            raise RestoreError(f"the backup {folder} names an unsafe file ({rel!r})")
        if not p.is_file() or p.stat().st_size != f.get("size"):
            raise RestoreError(f"the backup's {rel} is missing or not its recorded size")
        if _sha256(p) != f.get("sha256"):
            raise RestoreError(f"the backup's {rel} differs from its recorded SHA-256")
    return files


def record_conversion(data_dir: Path, backup: Path, db_from: int, db_to: int) -> None:
    """``persistence._convert``, after its backup and before it changes any
    library file: note that this conversion (``db_from`` → ``db_to``) uses
    ``backup`` (written whole and fsync'd: ``backups/.last-conversion.json``).
    OSError when it can't be written."""
    root = Path(data_dir) / BACKUPS_DIRNAME
    _write_json(root / CONVERSION_NAME, {"backup": Path(backup).name, "db_from": int(db_from),
                                         "db_to": int(db_to), "time": time.time()})


def _snapshot_version(data_dir: Path) -> "int | None":
    """``library.json``'s ``db_version`` (1 when it has none) — None when
    there is no readable snapshot."""
    try:
        with open(Path(data_dir) / "library.json", "rb") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    v = state.get("db_version", 1)
    return v if isinstance(v, int) else None


def find_backup(data_dir: Path, db_from: int, db_to: int, since: float) -> "Path | None":
    """The backup to restore after a failed upgrade from database format
    ``db_from`` to ``db_to`` that began at ``since`` (``time.time()`` of the
    same machine) — only when **this** upgrade's new version converted the
    library:

      * ``backups/.last-conversion.json`` (``record_conversion``) was written
        since the upgrade began, for ``db_from`` → ``db_to``;
      * the backup it names is a complete ``backups/db-v<db_from>-*`` folder
        (its ``manifest.json`` says ``db_version`` ``db_from``);
      * the snapshot ``library.json`` is newer than ``db_from`` (the converted
        one was written) — or unreadable (the previous version can't read it
        either; the restore sets it aside).

    None otherwise: the conversion never began, or began but changed nothing
    (the previous version reads the files as they are)."""
    data_dir = Path(data_dir)
    root = data_dir / BACKUPS_DIRNAME
    try:
        rec = json.loads((root / CONVERSION_NAME).read_text(encoding="utf-8"))
        name = rec["backup"]
        if (not isinstance(name, str) or "/" in name or name in ("", ".", "..")
                or not name.startswith(f"db-v{db_from}-") or "-failed-" in name
                or rec.get("db_from") != db_from or rec.get("db_to") != db_to
                or float(rec.get("time")) < since - 1):
            return None
        folder = root / name
        m = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if m.get("db_version") != db_from or not isinstance(m.get("files"), dict):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    v = _snapshot_version(data_dir)
    if v is not None and v <= db_from:
        return None
    return folder


def plan(data_dir: Path, backup: Path) -> "dict | None":
    """What ``restore`` would do: ``{"files", "replace", "remove"}`` — None
    when the data folder already holds the backup's files (the conversion
    began but wrote nothing).  RestoreError when the backup isn't whole."""
    files = backup_files(backup)
    replace = sorted(files)
    late = sorted(p.name for p in data_dir.glob("library.aof.late-exec-*") if p.is_file())
    remove = [r for r in (*_LEFTOVERS, *late) if r not in files and (data_dir / r).is_file()]
    differs = any(not (data_dir / r).is_file()
                  or (data_dir / r).stat().st_size != files[r]["size"]
                  or _sha256(data_dir / r) != files[r]["sha256"] for r in replace)
    aof = data_dir / "library.aof"
    if "library.aof" not in files and aof.is_file() and aof.stat().st_size > 0:
        differs = True
    if not differs:
        return None
    return {"files": files, "replace": replace, "remove": remove}


# ── The restore ─────────────────────────────────────────────────────────────

_SET_ASIDE_README = """\
SoniqBoom: library database set aside
=====================================

SoniqBoom {to} converted the library database to format V{db_to} at its
start, then didn't pass the upgrade's health check, so the upgrade was rolled
back to {from_}.  {from_} can't read a V{db_to} database, so the files from
before the conversion were put back from:

  {backup}

These are the files as they were when they were set aside ({when}): {files}.
SoniqBoom never deletes this folder; remove it when you no longer need it.
"""


def restore(data_dir: Path, backup: Path, *, db_to: int, plan_: "dict | None" = None,
            lock: bool = True, info: "dict | None" = None) -> "dict | None":
    """Restore ``backup`` into ``data_dir`` (the server stopped).  Returns
    ``{"restored_from", "set_aside", "files"}``, or None when there was
    nothing to restore.  RestoreError: nothing changed (refused, or failed
    before the commit); RestoreIncomplete: committed — ``finish`` completes
    it."""
    data_dir, backup = Path(data_dir), Path(backup)
    root = data_dir / BACKUPS_DIRNAME
    with (_LibraryLock(data_dir) if lock else _NoLock()):
        finish(data_dir, lock=False)            # (a restore a crash cut short, first)
        pl = plan_ if plan_ is not None else plan(data_dir, backup)
        if pl is None:
            return None
        files = pl["files"]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        final = root / f"db-v{db_to}-failed-{stamp}"
        n = 1
        while final.exists():
            final = root / f"db-v{db_to}-failed-{stamp}-{n}"
            n += 1
        staged = root / f"{STAGING_PREFIX}{final.name}"
        aside = root / f"{SET_ASIDE_TMP_PREFIX}{final.name}.incomplete"
        # ── prepare (the data folder is not changed) ──
        try:
            for d in (staged, aside):
                shutil.rmtree(d, ignore_errors=True)
                d.mkdir(parents=True)
            for rel in pl["replace"]:
                _step(f"stage:{rel}")
                dst = staged / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(backup / rel, dst)
                _fsync_file(dst)
                if _sha256(dst) != files[rel]["sha256"]:
                    raise RestoreError(f"the copy of the backup's {rel} differs from it")
            kept = []
            for rel in (*pl["replace"], *pl["remove"]):
                src = data_dir / rel
                if not src.is_file():
                    continue
                _step(f"set-aside:{rel}")
                dst = aside / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(src, dst)
                except OSError:
                    want = _sha256(src)
                    shutil.copyfile(src, dst)
                    _fsync_file(dst)
                    if _sha256(dst) != want:
                        raise RestoreError(f"the copy of the converted {rel} differs from it")
                kept.append(rel)
            for d in {staged, aside} | {(staged / r).parent for r in pl["replace"]} \
                    | {(aside / r).parent for r in kept}:
                _fsync_dir(d)
            _step("commit")
            journal = {"backup": str(backup), "staged": staged.name, "aside": aside.name,
                       "final": final.name, "files": files, "replace": pl["replace"],
                       "remove": pl["remove"], "kept": kept, "db_to": db_to,
                       "info": info or {}, "started": time.time()}
            _write_json(root / JOURNAL_NAME, journal)
        except BaseException as exc:
            shutil.rmtree(staged, ignore_errors=True)
            shutil.rmtree(aside, ignore_errors=True)
            if isinstance(exc, RestoreError):
                raise
            if isinstance(exc, Exception):
                raise RestoreError(f"the restore couldn't be prepared: {exc}") from exc
            raise
        # ── committed: complete it ──
        try:
            return _complete(data_dir, journal)
        except Exception as exc:
            raise RestoreIncomplete(f"the restore was begun but not completed ({exc}); "
                                    "the next start of SoniqBoom completes it") from exc


def _complete(data_dir: Path, j: dict) -> dict:
    """Steps 4–5 from the journal ``j`` — each one idempotent."""
    root = data_dir / BACKUPS_DIRNAME
    # (names inside the backups folder: a data folder moved or mounted
    # elsewhere before the next start still completes)
    staged, aside, final = (root / Path(j[k]).name for k in ("staged", "aside", "final"))
    files = j["files"]
    for rel in j["replace"]:
        src = staged / rel
        if src.is_file():
            _step(f"replace:{rel}")
            (data_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, data_dir / rel)
            _fsync_dir((data_dir / rel).parent)
    for rel in j["remove"]:
        p = data_dir / rel
        if p.is_file():
            _step(f"remove:{rel}")
            p.unlink()
    _fsync_dir(data_dir)
    for rel in j["replace"]:
        p = data_dir / rel
        if not p.is_file() or _sha256(p) != files[rel]["sha256"]:
            raise RestoreError(f"the restored {rel} differs from the backup")
    _step("finish")
    if aside.is_dir():
        info = j.get("info") or {}
        (aside / "SET-ASIDE.txt").write_text(_SET_ASIDE_README.format(
            to=info.get("to", "the new version"), from_=info.get("from", "the previous version"),
            db_to=j.get("db_to"), backup=j["backup"],
            when=time.strftime("%Y-%m-%d %H:%M:%S"),
            files=", ".join(j.get("kept") or []) or "(none)"), encoding="utf-8")
        _fsync_dir(aside)
        os.rename(aside, final)
    shutil.rmtree(staged, ignore_errors=True)
    try:                                    # (the conversion it recorded is undone)
        rec = json.loads((root / CONVERSION_NAME).read_text(encoding="utf-8"))
        if isinstance(rec, dict) and rec.get("backup") == Path(j["backup"]).name:
            (root / CONVERSION_NAME).unlink()
    except (OSError, ValueError):
        pass
    (root / JOURNAL_NAME).unlink(missing_ok=True)
    _fsync_dir(root)
    return {"restored_from": j["backup"], "set_aside": str(final),
            "files": list(j["replace"]) + [f"(removed) {r}" for r in j["remove"]]}


def finish(data_dir: Path, *, lock: bool = True) -> "dict | None":
    """Complete a restore a crash interrupted after its commit (the journal),
    or clear what a restore cut short before it (its staging and set-aside
    folders; the data folder wasn't changed).  Returns what ``restore``
    returns when one was completed, else None.  RestoreError when the
    journal's restore can't be completed (the start must not load the
    library)."""
    data_dir = Path(data_dir)
    root = data_dir / BACKUPS_DIRNAME
    if not root.is_dir():
        return None
    with (_LibraryLock(data_dir) if lock else _NoLock()):
        jp = root / JOURNAL_NAME
        (root / (JOURNAL_NAME + ".tmp")).unlink(missing_ok=True)   # (a write cut short)
        if jp.is_file():
            try:
                j = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RestoreError(f"the restore journal {jp} can't be read ({exc})")
            return _complete(data_dir, j)
        for name in os.listdir(root):
            if name.startswith(STAGING_PREFIX) or (name.startswith(SET_ASIDE_TMP_PREFIX)
                                                   and name.endswith(".incomplete")):
                shutil.rmtree(root / name, ignore_errors=True)
        return None
