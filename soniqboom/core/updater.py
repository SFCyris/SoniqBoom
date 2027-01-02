# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One-click upgrade of a native install (a release ZIP or a git clone) and
the Docker button (Watchtower).

**Release ZIP** (``run``, ``kind == "zip"``):

1. Download ``soniqboom-<version>.zip`` and its ``.sha256`` from the fixed
   GitHub release URL (``RELEASE_HOST``/``REPO``, HTTPS — every redirect hop
   too); never from an address a user gives.  A missing checksum asset, or
   a ZIP whose SHA-256 differs, ends the upgrade before anything changes.
2. Unpack it into ``<install>.staging`` beside the install folder (no
   absolute paths, ``..`` or links in the archive; the unpacked
   ``soniqboom/__init__.py`` must say the version).
3. Carry the local files over (``carry_over``): a copy of ``.venv``; the
   SoundFonts in ``soundfonts/`` and the plugins in ``plugins/`` (hard
   links where possible); the install folder's ``SoniqBoom.conf``; and every
   other top-level file or folder the release doesn't have (a ``music`` link,
   an old ``data`` folder).  A folder on another disk (a mount point inside
   the install folder) ends the upgrade before anything changes.  The data
   folder (``~/Library/Application Support/SoniqBoom``,
   ``~/.local/share/soniqboom``) is outside and untouched.
4. Update the packages in the staged copy of the venv (``pip install -r
   requirements.txt``) — the running server's own files and venv stay as
   they are while pip runs.
5. Swap: ``<install>`` becomes ``<install>.previous`` (one kept, with its own
   untouched ``.venv``), the staging folder becomes ``<install>``; the
   scripts pip wrote into the staged venv get the install's path; then
   ``pip install --no-deps -e .`` (as install.sh runs it).  A failure swaps
   back.

**git clone** (``kind == "git"``): refused on local changes to tracked files
or when the clone is neither on ``main`` / ``master`` nor on a release tag;
``git fetch`` of the release tag from the fixed GitHub URL; the release's
``requirements.txt`` installed into a copy of ``.venv`` (``.venv.next``);
then ``.venv`` becomes ``.venv.previous`` and ``.venv.next`` the ``.venv``,
``git checkout v<version>`` and ``pip install --no-deps -e .`` (a failure
checks the previous commit out again and puts the previous venv back).

So the running server sees the new files only for the seconds between the
swap and the restart.  A failure after the swap (the health watch couldn't be
started, …) also puts the previous version back.

Both then: compare what ``install.sh`` installs outside Python
(``core.install_inputs``) with what it last installed — when it differs the
result says so (``needs_install``: the new version looks at its players after
the start and updates what it can — ``core/players``) — record the upgrade in
``<data>/update/pending.json`` (the server's command line and working folder
as the install folder's path, so a restart lands in the new version's folder
and a rollback in the previous one's), start the health watch
(``core/update_watch.py``: health check, rollback when unhealthy) and
restart through the usual restart (``admin._do_restart`` →
``main.begin_exec_restart`` → ``os.execv``).

Refused when a service manager runs the server (``update_check.supervisor``:
systemd, or a launchd LaunchAgent / LaunchDaemon): its own restart policy
and process tracking would fight the health watch — such a server shows the
update steps.  One upgrade at a time (a lock in this process and a ``flock`` on
``<data>/update/run.lock``); each step is logged and sent to the open admin
pages over the library WebSocket (``update_progress``).

**Docker** (``trigger_watchtower``): with a Watchtower URL and API token set
(Settings › About), the button asks Watchtower's HTTP API
(``POST /v1/update?image=ghcr.io/sfcyris/soniqboom&async=true``, Bearer
token) to pull the new image and recreate the SoniqBoom container.
SoniqBoom never gets the Docker socket.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from soniqboom import __version__
from soniqboom.core import install_inputs
from soniqboom.core import update_check as uc

log = logging.getLogger(__name__)

# The ONLY origin of releases.  Tests replace these module globals (the
# functions read them at call time); no setting or environment variable does.
RELEASE_HOST = "https://github.com"
REPO = uc.REPO
GIT_URL = f"https://github.com/{REPO}.git"

HEALTH_DEADLINE_S = 300.0              # as long as run.sh waits for a start
MAX_ZIP_BYTES = 1024 * 1024 * 1024     # a release ZIP is ~55 MB
PIP_TIMEOUT_S = 1800.0
GIT_TIMEOUT_S = 600.0
# Tests replace this with an offline command list: ``f(python, tree, phase) →
# [argv, …]``, ``phase`` "requirements" or "editable" (None: pip from PyPI,
# as install.sh runs it).
PIP_COMMANDS = None
# Plain http:// to 127.0.0.1 — only for the tests' fake release host; off in
# production (no setting or environment variable turns it on).
ALLOW_LOOPBACK_HTTP = False

_KEEP_IN_RELEASE = {"SoniqBoom.conf"}               # the install's copy wins
_MERGE_DIRS = ("soundfonts", "plugins")             # user files merged into the release's
_NEVER_CARRY = {".venv", "__pycache__", "build", "dist", ".git", ".DS_Store"}


class UpdateError(Exception):
    """An upgrade step failed; the message is shown to the admin."""


# ── Progress (in memory) and the one-at-a-time lock ─────────────────────────

_lock = threading.Lock()
_progress: dict = {"running": False}
_loop: "asyncio.AbstractEventLoop | None" = None


def progress() -> dict:
    return dict(_progress)


def _emit(step: str, message: str, **extra) -> None:
    _progress.update({"step": step, "message": message, **extra})
    log.info("upgrade: %s", message)
    loop = _loop
    if loop is None:
        return
    frame = {"event": "update_progress", **_progress}
    try:
        from soniqboom.api.library import broadcast_admins
        asyncio.run_coroutine_threadsafe(broadcast_admins(frame), loop)
    except Exception:                                   # noqa: BLE001
        log.debug("upgrade: progress broadcast failed", exc_info=True)


def is_running() -> bool:
    return bool(_progress.get("running"))


# ── Download and checksum ───────────────────────────────────────────────────

def release_urls(version: str) -> dict:
    base = f"{RELEASE_HOST}/{REPO}/releases/download/v{version}"
    name = f"soniqboom-{version}.zip"
    return {"zip": f"{base}/{name}", "sha256": f"{base}/{name}.sha256",
            "inputs": f"{base}/soniqboom-{version}.install-inputs", "name": name}


def _allowed_url(url: str) -> bool:
    """HTTPS — or, for the tests' release host only (``ALLOW_LOOPBACK_HTTP``),
    plain HTTP on loopback — and not an internet host while offline mode is
    on."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return False
    from soniqboom.core import netpolicy
    if netpolicy.blocked(str(url)):
        return False
    if parts.scheme == "https":
        return True
    return (ALLOW_LOOPBACK_HTTP and parts.scheme == "http"
            and parts.hostname in ("127.0.0.1", "localhost", "::1"))


def _client(timeout: float = 60.0):
    import httpx

    def _hop(resp):                                    # every redirect hop: HTTPS
        if not _allowed_url(str(resp.url)):
            raise UpdateError(f"refused a download over {resp.url.scheme}: {resp.url}")
        loc = resp.headers.get("location")
        if resp.is_redirect and loc and not _allowed_url(str(resp.url.join(loc))):
            raise UpdateError(f"refused a redirect to {loc}")
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=20.0), follow_redirects=True,
                        headers={"User-Agent": uc.user_agent()},
                        event_hooks={"response": [_hop]})


def fetch_text(url: str, *, limit: int = 65536) -> "str | None":
    """A small text asset; None when it doesn't exist (404)."""
    if not _allowed_url(url):
        raise UpdateError(f"refused {url}")
    with _client(30.0) as c:
        r = c.get(url)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise UpdateError(f"{url} answered HTTP {r.status_code}")
    return r.content[:limit].decode("utf-8", "replace")


def download(url: str, dest: Path, *, max_bytes: int = MAX_ZIP_BYTES) -> str:
    """Download ``url`` to ``dest``; returns its SHA-256 (hex)."""
    if not _allowed_url(url):
        raise UpdateError(f"refused {url}")
    h = hashlib.sha256()
    got = 0
    with _client() as c, c.stream("GET", url) as r:
        if r.status_code != 200:
            raise UpdateError(f"the release download answered HTTP {r.status_code}")
        total = int(r.headers.get("content-length") or 0)
        with open(dest, "wb") as f:
            last = 0.0
            for chunk in r.iter_bytes(1 << 16):
                got += len(chunk)
                if got > max_bytes:
                    raise UpdateError("the release download is larger than any release")
                h.update(chunk)
                f.write(chunk)
                if total and time.monotonic() - last > 0.5:
                    last = time.monotonic()
                    _emit("download", f"Downloading {dest.name} ({got * 100 // total} %)",
                          pct=got * 100 // total)
    return h.hexdigest()


def parse_sha256(text: str, name: str) -> str:
    """The checksum in a ``.sha256`` asset (``<hex>  <name>`` as sha256sum
    writes it, or the hex alone)."""
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        hexd = parts[0].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", hexd):
            break
        if len(parts) > 1 and parts[-1].lstrip("*") != name:
            raise UpdateError(f"the checksum file names {parts[-1]}, not {name}")
        return hexd
    raise UpdateError("the release's checksum file holds no SHA-256")


def fetch_verified_zip(version: str, dest_dir: Path) -> Path:
    """Download the release ZIP and check it against its ``.sha256`` asset —
    refused when the asset is missing or the checksum differs."""
    urls = release_urls(version)
    _emit("download", "Fetching the release checksum", pct=0)
    sha_text = fetch_text(urls["sha256"])
    if sha_text is None:
        raise UpdateError(f"The release has no checksum file ({urls['name']}.sha256): "
                          "not installed.")
    expected = parse_sha256(sha_text, urls["name"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / urls["name"]
    actual = download(urls["zip"], dest)
    if actual != expected:
        dest.unlink(missing_ok=True)
        raise UpdateError(f"The download's SHA-256 ({actual[:12]}…) doesn't match the "
                          f"release's checksum ({expected[:12]}…): not installed.")
    _emit("download", f"Downloaded {urls['name']} — checksum verified", pct=100)
    return dest


# ── Unpack, carry over, swap ────────────────────────────────────────────────

_VERSION_LINE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)


def tree_version(root: Path) -> "str | None":
    try:
        m = _VERSION_LINE.search((root / "soniqboom" / "__init__.py").read_text("utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None


def unpack(zip_path: Path, staging: Path, version: str) -> None:
    """Unpack the release into ``staging`` (its one top folder stripped)."""
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    with zipfile.ZipFile(zip_path) as zf:
        members = zf.infolist()
        tops = {m.filename.split("/", 1)[0] for m in members}
        if len(tops) != 1:
            raise UpdateError("the release ZIP doesn't hold one top folder")
        for m in members:
            rel = m.filename.split("/", 1)[1] if "/" in m.filename else ""
            if not rel:
                continue
            mode = (m.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise UpdateError(f"the release ZIP holds a link ({m.filename})")
            parts = Path(rel).parts
            if rel.startswith("/") or ".." in parts or "\\" in rel:
                raise UpdateError(f"the release ZIP holds an unsafe path ({m.filename})")
            target = staging / rel
            if m.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 16)
            if mode & 0o111:
                target.chmod(0o755)
    got = tree_version(staging)
    if got != version:
        raise UpdateError(f"the release ZIP holds version {got}, not {version}")


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError:
        shutil.copy2(src, dst, follow_symlinks=False)


def _merge_missing(src: Path, dst: Path) -> int:
    """Hard-link (or copy) every file of ``src`` that ``dst`` lacks."""
    n = 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        rel = Path(dirpath).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for fn in filenames:
            s, d = Path(dirpath) / fn, dst / rel / fn
            if d.exists() or d.is_symlink():
                continue
            if s.is_symlink():
                os.symlink(os.readlink(s), d)
            else:
                _link_or_copy(str(s), str(d))
            n += 1
    return n


def carry_over(install: Path, staging: Path) -> list[str]:
    """Bring the install folder's local files into the staged release;
    returns what was carried."""
    carried: list[str] = []
    venv = install / ".venv"
    if not (venv / "bin" / "python").exists():
        raise UpdateError(f"{venv} isn't there — "
                          + ("open Start menu › SoniqBoom › Finish update (Repair) first"
                             if uc._windows_managed() else "run bash install.sh once first"))
    dev = install.stat().st_dev
    for entry in install.iterdir():
        try:
            if (not entry.is_symlink() and entry.is_dir()
                    and entry.name not in _NEVER_CARRY and entry.stat().st_dev != dev):
                raise UpdateError(f"{entry} is on another disk (a mount point in the "
                                  "SoniqBoom folder): update by hand.")
        except OSError:
            continue
    _emit("stage", "Copying the Python environment (.venv)")
    shutil.copytree(venv, staging / ".venv", symlinks=True)
    carried.append(".venv")
    for name in _MERGE_DIRS:
        if (install / name).is_dir():
            if _merge_missing(install / name, staging / name):
                carried.append(f"{name}/")
    for name in _KEEP_IN_RELEASE:
        if (install / name).is_file():
            shutil.copy2(install / name, staging / name)
            carried.append(name)
    for entry in sorted(install.iterdir()):
        name = entry.name
        if (name in _NEVER_CARRY or name in _MERGE_DIRS or name in _KEEP_IN_RELEASE
                or name.endswith(".egg-info") or (staging / name).exists()
                or (staging / name).is_symlink()):
            continue
        if entry.is_symlink():
            os.symlink(os.readlink(entry), staging / name)
        elif entry.is_dir():
            shutil.copytree(entry, staging / name, symlinks=True, copy_function=_link_or_copy)
        else:
            _link_or_copy(str(entry), str(staging / name))
        carried.append(name)
    return carried


def sibling(install: Path, suffix: str) -> Path:
    return install.with_name(install.name + suffix)


def swap(install: Path, staging: Path) -> Path:
    """The staged release in place of the install; returns ``.previous``."""
    previous = sibling(install, ".previous")
    if previous.exists():
        shutil.rmtree(previous)
    os.rename(install, previous)
    try:
        os.rename(staging, install)
    except OSError:
        os.rename(previous, install)
        raise
    return previous


def unswap(install: Path, previous: Path) -> None:
    """Put ``.previous`` back (a failed step after the swap)."""
    failed = sibling(install, ".failed")
    if failed.exists():
        shutil.rmtree(failed, ignore_errors=True)
    if install.exists():
        os.rename(install, failed)
    os.rename(previous, install)


# ── Subprocesses (pip, git) ─────────────────────────────────────────────────

def _run(argv: list[str], timeout: float, what: str, *, stdout_only: bool = False) -> str:
    from soniqboom.core import forksafe
    env = {**os.environ, "PYTHONWARNINGS": "ignore:Editable installation",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        r = forksafe.run(argv, capture_output=True, timeout=timeout, env=env)
    except Exception as exc:                            # noqa: BLE001
        raise UpdateError(f"{what} couldn't run: {exc}") from exc
    out = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
    if r.returncode != 0:
        tail = " ".join(out.strip().splitlines()[-3:])[-400:]
        raise UpdateError(f"{what} failed (exit {r.returncode}): {tail}")
    if stdout_only:
        return (r.stdout or b"").decode("utf-8", "replace")
    return out


def pip_commands(python: Path, tree: Path, phase: str,
                 requirements: "Path | None" = None) -> list[list[str]]:
    """``phase`` "requirements": the release's packages into the venv of
    ``python``; "editable": SoniqBoom itself, from ``tree`` (as install.sh)."""
    if PIP_COMMANDS is not None:
        return PIP_COMMANDS(python, tree, phase)
    if phase == "requirements":
        req = requirements or tree / "requirements.txt"
        return [[str(python), "-m", "pip", "install", "-q", "-r", str(req)]]
    target = f"{tree}[macos]" if sys.platform == "darwin" else str(tree)
    return [[str(python), "-m", "pip", "install", "-q", "--no-deps", "-e", target]]


def install_requirements(venv: Path, tree: Path, requirements: "Path | None" = None) -> None:
    """The release's packages into ``venv`` (a copy the server doesn't run from)."""
    _emit("packages", "Updating the Python packages")
    for argv in pip_commands(venv / "bin" / "python", tree, "requirements", requirements):
        _run(argv, PIP_TIMEOUT_S, "pip")


def install_editable(install: Path) -> None:
    _emit("packages", "Installing SoniqBoom into its environment")
    for argv in pip_commands(install / ".venv" / "bin" / "python", install, "editable"):
        _run(argv, PIP_TIMEOUT_S, "pip")


def fix_scripts(bindir: Path, old: str, new: str) -> int:
    """The scripts pip wrote while the venv sat at ``old`` (their ``#!`` line,
    or the ``exec`` line pip writes for a path with spaces) get ``new``."""
    a, b = old.encode(), new.encode()
    n = 0
    try:
        entries = list(bindir.iterdir())
    except OSError:
        return 0
    for f in entries:
        try:
            if f.is_symlink() or not f.is_file():
                continue
            with open(f, "rb") as fh:
                head = fh.read(2048)
            if not head.startswith(b"#!") or a not in head:
                continue
            lines = f.read_bytes().splitlines(keepends=True)
            f.write_bytes(b"".join([ln.replace(a, b) for ln in lines[:3]] + lines[3:]))
            n += 1
        except OSError:
            continue
    return n


def _git(install: Path, *args: str, timeout: float = 60.0) -> str:
    return _run(["git", "-C", str(install), *args], timeout, f"git {args[0]}").strip()


def git_preflight(install: Path) -> str:
    """Refuse a clone with local changes or off the release line; returns
    what to check out again on a rollback (the branch, else the commit)."""
    dirty = _git(install, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise UpdateError("The SoniqBoom folder has local changes (git status): commit or "
                          "undo them, or update by hand.")
    try:
        branch = _git(install, "symbolic-ref", "-q", "--short", "HEAD")
    except UpdateError:
        branch = ""
    if branch:
        if branch not in ("main", "master"):
            raise UpdateError(f"The clone is on the branch {branch!r}, not a release: "
                              "update by hand.")
        return branch
    try:
        tag = _git(install, "describe", "--exact-match", "--tags", "HEAD")
    except UpdateError:
        tag = ""
    if uc.parse_version(tag) is None or not tag.startswith("v"):
        raise UpdateError("The clone is on a commit that is no release tag: update by hand.")
    return _git(install, "rev-parse", "HEAD")


# ── Install inputs (install.sh needed?) ─────────────────────────────────────

def needs_install(new_tree: Path, venv: Path, old_tree: "Path | None") -> bool:
    """Does the new release need ``bash install.sh`` (what it installs outside
    Python differs from what install.sh last installed)?"""
    have = install_inputs.read_stamp(venv)
    if have is None and old_tree is not None:
        have = install_inputs.digest(old_tree)
    return have is None or have != install_inputs.digest(new_tree)


def release_needs_install(version: str, install: "Path | None" = None) -> "bool | None":
    """Before an upgrade: the release's ``.install-inputs`` asset against this
    install's stamp — None when the release has none (or it can't be read)."""
    install = install or uc.APP_ROOT
    try:
        text = fetch_text(release_urls(version)["inputs"], limit=256)
    except Exception:                                   # noqa: BLE001
        return None
    if not text or not re.fullmatch(r"[0-9a-f]{64}", text.strip()):
        return None
    have = install_inputs.read_stamp(install / ".venv") or install_inputs.digest(install)
    return have != text.strip()


# ── The run ─────────────────────────────────────────────────────────────────

class _FileLock:
    def __init__(self, path: Path) -> None:
        self.path, self.fd = path, None

    def acquire(self) -> bool:
        import fcntl
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            os.close(self.fd)
            self.fd = None
            return False

    def release(self) -> None:
        if self.fd is not None:
            import fcntl
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def pending_path() -> Path:
    return uc.state_dir() / "pending.json"


def result_path() -> Path:
    return uc.state_dir() / "result.json"


def last_result() -> "dict | None":
    try:
        data = json.loads(result_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _health_url() -> str:
    from soniqboom.config import settings
    host = (settings.host or "").strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{int(settings.port)}/api/health"


def _copy_watch_script() -> Path:
    """The running version's watch script and the database restore it runs
    (``db_restore.py``, imported from beside it), copied into the data folder
    before anything changes (the swap replaces the install's copies)."""
    script = uc.state_dir() / "update_watch.py"
    shutil.copy2(Path(__file__).with_name("db_restore.py"), uc.state_dir() / "db_restore.py")
    shutil.copy2(Path(__file__).with_name("update_watch.py"), script)
    return script


def check_own_venv(install: Path) -> None:
    """The server must run from the install's own ``.venv`` (as run.sh starts
    it): the upgrade replaces that one."""
    venv = install / ".venv"
    try:
        same = Path(sys.prefix).resolve() == venv.resolve()
    except OSError:
        same = False
    if not same:
        raise UpdateError(f"This server doesn't run from {venv} — update it by hand.")


def _start_watch(pending: dict) -> None:
    """Start the copied watch script on the pending record, detached."""
    from soniqboom.core import forksafe
    script = uc.state_dir() / "update_watch.py"
    from soniqboom.config import _atomic_write_text
    _atomic_write_text(pending_path(), json.dumps(pending, indent=2))
    r = forksafe.run([sys.executable, "-I", "-S", "-B", str(script), "--detach", str(pending_path())],
                     timeout=30)
    if r.returncode != 0:
        raise UpdateError("the health watch couldn't be started")


def check_can_start(version: str, kind: str) -> None:
    """The reasons an upgrade can't start now (UpdateError)."""
    if kind not in ("zip", "git"):
        raise UpdateError("This install can't be upgraded from the web page — "
                          "use the update steps shown.")
    if uc.parse_version(version) is None:
        raise UpdateError("No such version.")
    if not uc.is_newer(version):
        raise UpdateError(f"SoniqBoom {version} isn't newer than {__version__}.")
    sup = uc.supervisor()
    if sup:
        raise UpdateError(f"This server runs as a {sup['kind']} service — update it with "
                          "the steps shown.")
    if is_running():
        raise UpdateError("An upgrade is already running.")
    if pending_path().exists():
        try:
            rec = json.loads(pending_path().read_text(encoding="utf-8"))
            started = float(rec.get("started") or 0)
            window = float(rec.get("deadline_s") or HEALTH_DEADLINE_S) \
                + float(rec.get("rollback_deadline_s") or HEALTH_DEADLINE_S) + 180
        except (OSError, ValueError, TypeError, AttributeError):
            try:
                started = pending_path().stat().st_mtime
            except OSError:
                started = 0
            window = HEALTH_DEADLINE_S * 2 + 180
        if time.time() - started < window:
            raise UpdateError("The last upgrade is still being checked — try again in a "
                              "few minutes.")


def run(version: str, *, kind: "str | None" = None, install: "Path | None" = None,
        loop=None, restart=None) -> dict:
    """The whole upgrade, blocking (a worker thread).  ``restart(loop)``: the
    server's restart (``admin._do_restart``), called last; it doesn't return
    on success.  Returns the progress record (a failure: ``error``)."""
    global _loop
    install = (install or uc.APP_ROOT).resolve()
    kind = kind or uc.install_type(install)
    if not _lock.acquire(blocking=False):
        raise UpdateError("An upgrade is already running.")
    flock = _FileLock(uc.state_dir() / "run.lock")
    try:
        if not flock.acquire():
            raise UpdateError("An upgrade is already running.")
        check_can_start(version, kind)
        check_own_venv(install)
        _copy_watch_script()
        _preload_restart_path()
        try:
            cwd = os.getcwd()
        except OSError:                                 # (removed under it)
            cwd = str(install)
        _loop = loop
        _progress.clear()
        _progress.update({"running": True, "version": version, "from": __version__,
                          "kind": kind, "started": time.time(), "error": None})
        _emit("start", f"Upgrading SoniqBoom {__version__} → {version} ({kind} install)")
        log.warning("upgrade: SoniqBoom %s → %s (%s install in %s)",
                    __version__, version, kind, install)
        pending = None
        started = time.time()
        try:
            pending = (_run_zip if kind == "zip" else _run_git)(version, install)
            # (from here on the new version is in place: any failure puts the
            # previous one back — _undo)
            db_from, db_to = _db_versions(install)
            pending.update({
                "from": __version__, "to": version, "kind": kind,
                "install": str(install), "pid": os.getpid(),
                "argv": [sys.executable, *sys.argv], "cwd": cwd,
                "health_url": _health_url(),
                "deadline_s": HEALTH_DEADLINE_S * (4 if db_to > db_from else 1),
                "rollback_deadline_s": HEALTH_DEADLINE_S,
                "db_from": db_from, "db_to": db_to, "backups_dir": _backups_dir(),
                "data_dir": _data_dir(),
                "booted": str(uc.state_dir() / uc.BOOTED_NAME),
                "result": str(result_path()), "started": started,
                "pidfile": str(_pidfile()),
            })
            result_path().unlink(missing_ok=True)
            (uc.state_dir() / uc.BOOTED_NAME).unlink(missing_ok=True)
            _start_watch(pending)
            from soniqboom.core import players
            note = ("" if not pending.get("needs_install") else
                    " — it updates its players after the start" if players.auto_enabled() else
                    " — then open Start menu › SoniqBoom › Finish update (Repair)"
                    if uc._windows_managed() else
                    " — then run bash install.sh in the SoniqBoom folder")
            _emit("restart", f"Restarting into SoniqBoom {version}{note}",
                  needs_install=bool(pending.get("needs_install")))
            log.warning("upgrade: %s in place, restarting", version)
        except BaseException as exc:
            if pending is not None:
                _undo(pending, install)
            if isinstance(exc, UpdateError):
                log.warning("upgrade to %s failed: %s", version, exc)
                _emit("failed", str(exc), error=str(exc), running=False)
            elif isinstance(exc, Exception):
                log.exception("upgrade failed")
                _emit("failed", f"The upgrade failed: {exc}", error=str(exc), running=False)
            else:
                raise
            return progress()
        try:
            # The restart keeps the working folder; the path names the new
            # version's folder now (the old one is <install>.previous).
            os.chdir(cwd if os.path.isdir(cwd) else install)
        except OSError:
            pass
        if restart is not None:
            restart(loop)               # (the exec: doesn't return when it restarts)
        _progress["running"] = False
        return progress()
    finally:
        flock.release()
        _lock.release()


def _pidfile() -> Path:
    from soniqboom.config import get_data_dir
    return get_data_dir() / "soniqboom.pid"


def _data_dir() -> str:
    from soniqboom.config import get_data_dir
    return str(get_data_dir())


def _backups_dir() -> str:
    from soniqboom.config import get_data_dir
    from soniqboom.core.persistence import BACKUPS_DIRNAME
    return str(get_data_dir() / BACKUPS_DIRNAME)


_DB_VERSION_LINE = re.compile(r"^DB_VERSION\s*=\s*(\d+)", re.MULTILINE)


def _db_versions(new_tree: Path) -> "tuple[int, int]":
    """The library database format this server writes and the one the new
    tree writes (a higher one: its first start converts the database)."""
    from soniqboom.core.persistence import DB_VERSION
    try:
        m = _DB_VERSION_LINE.search(
            (new_tree / "soniqboom" / "core" / "persistence.py").read_text("utf-8"))
        new = int(m.group(1)) if m else DB_VERSION
    except OSError:
        new = DB_VERSION
    return DB_VERSION, new


def _preload_restart_path() -> None:
    """Import what the restart imports late, from this version's files —
    before they are replaced."""
    import importlib
    for name in ("soniqboom.core.procinfo", "soniqboom.core.persistence",
                 "soniqboom.core.forksafe", "soniqboom.config"):
        try:
            importlib.import_module(name)
        except Exception:                               # noqa: BLE001
            log.debug("upgrade: preloading %s failed", name, exc_info=True)


def _undo(pending: dict, install: Path) -> None:
    """A failure after the new version was put in place: the previous one back."""
    _emit("rollback", "Putting the previous version back")
    try:
        if pending.get("previous"):
            unswap(install, Path(pending["previous"]))
        elif pending.get("git_prev_ref"):
            _git(install, "checkout", "--quiet", pending["git_prev_ref"])
            _restore_venv(install, Path(pending["venv_previous"]))
        pending_path().unlink(missing_ok=True)
    except Exception:                                   # noqa: BLE001
        log.exception("upgrade: putting the previous version back failed")


def _restore_venv(install: Path, venv_prev: Path) -> None:
    venv = install / ".venv"
    if not venv_prev.is_dir():
        return
    failed = install / ".venv.failed"
    shutil.rmtree(failed, ignore_errors=True)
    if venv.exists():
        os.rename(venv, failed)
    os.rename(venv_prev, venv)


def _run_zip(version: str, install: Path) -> dict:
    parent = install.parent
    if not os.access(parent, os.W_OK) or not os.access(install, os.W_OK):
        raise UpdateError(f"{parent} isn't writable by the server")
    dl_dir = uc.state_dir() / "download"
    shutil.rmtree(dl_dir, ignore_errors=True)
    zip_path = fetch_verified_zip(version, dl_dir)
    staging = sibling(install, ".staging")
    try:
        _emit("stage", "Unpacking the release")
        unpack(zip_path, staging, version)
        carried = carry_over(install, staging)
        _emit("stage", "Kept: " + ", ".join(carried))
        install_requirements(staging / ".venv", staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)
    _emit("swap", f"Swapping in the new version (the old one stays as {install.name}.previous)")
    previous = swap(install, staging)
    try:
        fix_scripts(install / ".venv" / "bin", f"{staging}/.venv/", f"{install}/.venv/")
        install_editable(install)
    except BaseException:
        _emit("rollback", "Putting the previous version back")
        unswap(install, previous)
        raise
    return {"previous": str(previous), "failed": str(sibling(install, ".failed")),
            "needs_install": needs_install(install, install / ".venv", previous)}


def _run_git(version: str, install: Path) -> dict:
    prev_ref = git_preflight(install)
    old_digest = install_inputs.digest(install)
    tag = f"v{version}"
    _emit("download", f"Fetching {tag} from GitHub")
    _git(install, "fetch", "--quiet", "--no-tags", GIT_URL,
         f"+refs/tags/{tag}:refs/tags/{tag}", timeout=GIT_TIMEOUT_S)
    venv = install / ".venv"
    venv_next, venv_prev = install / ".venv.next", install / ".venv.previous"
    if not (venv / "bin" / "python").exists():
        raise UpdateError(f"{venv} isn't there — run bash install.sh once first")
    init = _run(["git", "-C", str(install), "show", f"{tag}:soniqboom/__init__.py"], 60,
                "git show", stdout_only=True)
    m = _VERSION_LINE.search(init)
    if not m or m.group(1) != version:
        raise UpdateError(f"the tag {tag} holds version {m.group(1) if m else '?'}")
    req = uc.state_dir() / f"requirements-{version}.txt"
    req.write_text(_run(["git", "-C", str(install), "show", f"{tag}:requirements.txt"], 60,
                        "git show", stdout_only=True), encoding="utf-8")
    _emit("stage", "Copying the Python environment (.venv → .venv.next)")
    shutil.rmtree(venv_next, ignore_errors=True)
    try:
        shutil.copytree(venv, venv_next, symlinks=True)
        install_requirements(venv_next, install, requirements=req)
        fix_scripts(venv_next / "bin", f"{venv_next}/", f"{venv}/")
    except BaseException:
        shutil.rmtree(venv_next, ignore_errors=True)
        raise
    finally:
        req.unlink(missing_ok=True)
    _emit("swap", f"Checking out {tag} (the previous environment stays as .venv.previous)")
    shutil.rmtree(venv_prev, ignore_errors=True)
    os.rename(venv, venv_prev)
    os.rename(venv_next, venv)
    try:
        _git(install, "checkout", "--quiet", tag)
        if tree_version(install) != version:
            raise UpdateError(f"the tag {tag} holds version {tree_version(install)}")
        install_editable(install)
    except BaseException:
        _emit("rollback", "Putting the previous version back")
        try:
            _git(install, "checkout", "--quiet", prev_ref)
        finally:
            _restore_venv(install, venv_prev)
        raise
    stamp = install_inputs.read_stamp(venv_prev) or old_digest
    return {"git_prev_ref": prev_ref, "venv_previous": str(venv_prev),
            "git": shutil.which("git") or "git",
            "needs_install": stamp != install_inputs.digest(install)}


# ── Watchtower (Docker) ─────────────────────────────────────────────────────

def watchtower_settings() -> dict:
    """``{"url", "token"}`` from SoniqBoom.conf (the token saved encrypted)."""
    from soniqboom.config import load_local_conf
    conf = load_local_conf()
    url = str(conf.get("watchtower_url") or "").strip()
    token = ""
    enc = conf.get("watchtower_token_enc")
    if enc:
        try:
            from soniqboom.core.credentials import decrypt
            token = decrypt(str(enc)) or ""
        except Exception:                               # noqa: BLE001
            log.warning("the saved Watchtower token couldn't be read")
    return {"url": url, "token": token}


def valid_watchtower_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and bool(parts.hostname)
            and not parts.username and not parts.password and not parts.query
            and not parts.fragment)


async def trigger_watchtower(url: str, token: str, *, transport=None) -> dict:
    """Ask Watchtower to update the SoniqBoom container (its image only)."""
    import httpx
    if not valid_watchtower_url(url) or not token:
        raise UpdateError("Set the Watchtower URL and API token first.")
    endpoint = url.rstrip("/") + "/v1/update"
    try:
        async with httpx.AsyncClient(timeout=15.0, transport=transport,
                                     follow_redirects=False) as client:
            r = await client.post(endpoint, params={"image": uc.IMAGE, "async": "true"},
                                  headers={"Authorization": f"Bearer {token}",
                                           "User-Agent": uc.user_agent()})
    except httpx.HTTPError as exc:
        raise UpdateError(f"Watchtower can't be reached at {url}: {exc}") from exc
    if r.status_code in (200, 202):
        return {"ok": True, "status": r.status_code}
    if r.status_code == 401:
        raise UpdateError("Watchtower refused the API token.")
    if r.status_code == 429:
        raise UpdateError("Watchtower is busy with another update — try again shortly.")
    raise UpdateError(f"Watchtower answered HTTP {r.status_code}.")
