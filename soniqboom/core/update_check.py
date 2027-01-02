# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The update check: is a newer SoniqBoom release on GitHub?

Once a day (``run_scheduler``, started with the server) the server asks
GitHub's API for the latest release (``GET /repos/SFCyris/SoniqBoom/releases/
latest``, ``User-Agent: SoniqBoom/<version>``) and compares its tag with
``soniqboom.__version__``.  On by default; ``"update_check": false`` in
SoniqBoom.conf (Settings › About › *Check for updates daily*) turns it
off, and offline mode (``core.netpolicy``) skips it.  Nothing is sent but the
request itself.

What it found is kept in ``<data>/update/state.json``: the latest release
(version, release-notes link, publish date, asset names), when it last
asked, the last error, and the version an admin chose to skip.  Only admins
see it (``api/update``).  ``update_steps`` gives the update commands for the
way this server is installed (``install_type``), worded as DEPLOY.md / the
README word them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

from soniqboom import __version__

log = logging.getLogger(__name__)

REPO = "SFCyris/SoniqBoom"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
_RELEASE_PAGE_RE = re.compile(r"https://github\.com/SFCyris/SoniqBoom/releases/tag/v\d+\.\d+\.\d+")
IMAGE = "ghcr.io/sfcyris/soniqboom"

CHECK_INTERVAL_S = 24 * 3600          # once a day
FIRST_CHECK_DELAY_S = 90.0            # after a start, out of the start's way
SCHEDULER_TICK_S = 3600.0             # how often the scheduler looks whether one is due

# The install folder (holds pyproject.toml, install.sh, the .venv of a native install).
APP_ROOT = Path(__file__).resolve().parent.parent.parent

INSTALL_TYPES = ("zip", "git", "app", "docker-prebuilt", "docker-source", "docker")

_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


# ── Versions ────────────────────────────────────────────────────────────────

def parse_version(s: "str | None") -> "tuple[int, int, int] | None":
    """``"2.3.4"`` / ``"v2.3.4"`` → ``(2, 3, 4)``; anything else (a pre-release
    suffix included) → None."""
    if not isinstance(s, str):
        return None
    m = _VERSION_RE.fullmatch(s.strip())
    return tuple(int(x) for x in m.groups()) if m else None        # type: ignore[return-value]


def is_newer(candidate: "str | None", current: str = __version__) -> bool:
    """Is ``candidate`` a later release than ``current``?"""
    a, b = parse_version(candidate), parse_version(current)
    return a is not None and b is not None and a > b


# ── Settings ────────────────────────────────────────────────────────────────

def check_enabled() -> bool:
    """``update_check`` in SoniqBoom.conf — on unless set off."""
    from soniqboom.config import _conf_flag
    return _conf_flag("update_check", True)


def set_check_enabled(enabled: bool) -> None:
    from soniqboom.config import update_local_conf

    def _set(conf: dict) -> None:
        conf["update_check"] = bool(enabled)
    update_local_conf(_set)


# ── Install type ────────────────────────────────────────────────────────────

def _in_container() -> bool:
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def install_type(root: "Path | None" = None) -> str:
    """How this server is installed: ``docker-prebuilt`` (the release image —
    its Dockerfile build sets ``SONIQBOOM_INSTALL_TYPE``), ``docker-source``
    (an image built from the Dockerfile), ``docker`` (a container that says
    neither), ``app`` (the macOS ``.app`` bundle), ``git`` (a clone) or
    ``zip`` (a release ZIP with ``install.sh``)."""
    env = (os.environ.get("SONIQBOOM_INSTALL_TYPE") or "").strip().lower()
    if env in ("docker-prebuilt", "docker-source", "docker"):
        return env
    if _in_container():
        return "docker"
    try:
        from soniqboom.api.admin import _detect_app_bundle
        if _detect_app_bundle() is not None:
            return "app"
    except Exception:                                   # noqa: BLE001
        pass
    root = root or APP_ROOT
    if (root / ".git").exists():
        return "git"
    return "zip"


# ── A service manager running the server (no one-click upgrade then) ───────

_supervisor_cache: "list" = []


def supervisor() -> "dict | None":
    """The service manager that runs this server and would restart it on its
    own — ``{"kind": "systemd"}`` or ``{"kind": "launchd", "label", "domain"}``
    — else None (started from a terminal, ``run.sh``, the Mac app).  The
    one-click upgrade is refused under one: its restart policy (``Restart=``,
    ``KeepAlive``) and process tracking would fight the upgrade's health watch
    and relaunch; such a server shows the update steps.  Looked up once per
    process (``detect_supervisor``)."""
    if not _supervisor_cache:
        try:
            _supervisor_cache.append(detect_supervisor())
        except Exception:                               # noqa: BLE001
            log.debug("update: the service manager couldn't be determined", exc_info=True)
            _supervisor_cache.append(None)
    return _supervisor_cache[0]


def _launchctl_print(target: str):
    from soniqboom.core import forksafe
    return forksafe.run(["/bin/launchctl", "print", target], capture_output=True, text=True,
                        timeout=10)


def _ancestors() -> "set[int]":
    """This process and the processes above it."""
    me = os.getpid()
    out = {me, os.getppid()}
    try:
        from soniqboom.core import procinfo
        table = procinfo.process_table()
    except Exception:                                   # noqa: BLE001
        return out
    pid = me
    for _ in range(64):
        row = table.get(pid)
        if not row or row[0] in (0, pid):
            break
        pid = row[0]
        out.add(pid)
    return out


_LAUNCHD_PID_RE = re.compile(r"^\tpid = (\d+)\s*$", re.MULTILINE)
_LAUNCHD_PLIST_RE = re.compile(r"^\tpath = (.+?)\s*$", re.MULTILINE)
_LAUNCHD_RUNS_RE = re.compile(
    r"^\t(?:program|working directory) = (.+?)\s*$|^\targuments = \{\n(.*?)^\t\}",
    re.MULTILINE | re.DOTALL)


def _job_runs_soniqboom(out: str, root: Path) -> bool:
    """Does the job ``launchctl print`` shows start SoniqBoom — its program,
    arguments or working folder name this install folder, a ``run.sh`` or
    ``soniqboom``?"""
    text = "\n".join(a or b for a, b in _LAUNCHD_RUNS_RE.findall(out or ""))
    low = text.lower()
    return (str(root) in text or "run.sh" in low or "soniqboom" in low)


def detect_supervisor(*, env=None, platform: "str | None" = None, uid: "int | None" = None,
                      run=None, ancestors=None, root: "Path | None" = None) -> "dict | None":
    """``supervisor`` without the cache; the arguments stand in for the
    process's facts in tests.

    * **systemd**: ``INVOCATION_ID`` in the environment — systemd sets it for
      every process of a unit it starts.
    * **launchd** (macOS): launchd puts the label of the job it starts into
      that job's environment as ``XPC_SERVICE_NAME``, inherited by what the
      job runs (``run.sh`` → the server).  A shell in Terminal has ``0``
      there, an app opened from the Finder or Dock (and what its terminal
      runs) ``application.<bundle id>.…`` — neither is a service.  Any other
      label is checked with launchd itself: ``launchctl print
      <domain>/<label>`` (``gui/<uid>`` and ``user/<uid>`` for a LaunchAgent,
      ``system`` for a LaunchDaemon) must find the job, and either the job's
      ``pid`` is this process or one above it (the job runs the server, or a
      script that waits for it), or the job starts SoniqBoom — its program,
      arguments or working folder name this install folder, a ``run.sh`` or
      ``soniqboom`` (``run.sh`` starts the server in the background and ends,
      so the server's parent is then launchd itself, and a KeepAlive job
      starts ``run.sh`` again).  A label merely inherited from some other
      job doesn't count.  When ``launchctl`` can't be run at all, the label
      alone counts (refusing is the safe side: the steps still work).
      KeepAlive itself isn't read: any job counts — one without it may still
      be started again from its plist (``RunAtLoad`` at the next login or
      boot), which the upgrade can't point at the new folder."""
    env = os.environ if env is None else env
    platform = platform or sys.platform
    if env.get("INVOCATION_ID"):
        return {"kind": "systemd"}
    if platform != "darwin":
        return None
    label = (env.get("XPC_SERVICE_NAME") or "").strip()
    if label in ("", "0") or label.startswith("application."):
        return None
    uid = os.getuid() if uid is None else uid
    run = run or _launchctl_print
    ancestors = ancestors or _ancestors
    for domain in (f"gui/{uid}", f"user/{uid}", "system"):
        try:
            r = run(f"{domain}/{label}")
        except Exception:                               # noqa: BLE001
            return {"kind": "launchd", "label": label, "domain": None}
        if r.returncode != 0:
            continue
        out = r.stdout or ""
        m = _LAUNCHD_PID_RE.search(out)
        if (m and int(m.group(1)) in ancestors()) or _job_runs_soniqboom(out, root or APP_ROOT):
            pl = _LAUNCHD_PLIST_RE.search(out)
            return {"kind": "launchd", "label": label, "domain": domain,
                    "plist": pl.group(1) if pl else None}
        return None
    return None


def _git_on_branch(root: Path) -> bool:
    """Is the clone on a branch (not a checked-out tag)?"""
    try:
        from soniqboom.core import forksafe
        r = forksafe.run(["git", "-C", str(root), "symbolic-ref", "-q", "HEAD"],
                         capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:                                   # noqa: BLE001
        return True


# ── State file ──────────────────────────────────────────────────────────────

def state_dir() -> Path:
    from soniqboom.config import get_data_dir
    d = get_data_dir() / "update"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_state() -> dict:
    try:
        data = json.loads((state_dir() / "state.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    from soniqboom.config import _atomic_write_text
    _atomic_write_text(state_dir() / "state.json", json.dumps(state, indent=2))


_state_lock = threading.Lock()


def update_state(**fields) -> dict:
    """Set ``fields`` in state.json (read, changed and written under one lock:
    a check finishing while an admin skips a version keeps both)."""
    with _state_lock:
        state = load_state()
        state.update(fields)
        save_state(state)
        return state


def skip_version(version: str) -> dict:
    """An admin's "Skip this version": no toast and no badge for it (a later
    release brings both back)."""
    return update_state(skipped=version)


# ── The upgrade's start mark (read by core/update_watch) ────────────────────

BOOTED_NAME = "booted.json"


def note_boot() -> None:
    """Called once at the server's start: while an upgrade is being checked
    (``pending.json``), write ``booted.json`` — which version started, when,
    as which process.  The health watch takes it as the proof that the server
    answering is the one that started after the upgrade (its health answer
    shows no version to a caller that isn't on 127.0.0.1 when the server
    listens on one LAN address)."""
    try:
        d = state_dir()
        if not (d / "pending.json").exists():
            return
        from soniqboom.config import _atomic_write_text
        _atomic_write_text(d / BOOTED_NAME, json.dumps(
            {"version": __version__, "pid": os.getpid(), "time": time.time()}))
    except Exception:                                   # noqa: BLE001
        log.debug("update: the start mark couldn't be written", exc_info=True)


# ── The check ───────────────────────────────────────────────────────────────

def user_agent() -> str:
    return f"SoniqBoom/{__version__}"


def _release_from(payload: dict) -> "dict | None":
    """The fields kept of GitHub's release JSON — None when it isn't a
    published final release with a version tag."""
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag = payload.get("tag_name")
    ver = parse_version(tag)
    if ver is None:
        return None
    version = ".".join(str(x) for x in ver)
    url = payload.get("html_url")
    if not (isinstance(url, str) and _RELEASE_PAGE_RE.fullmatch(url)):
        url = f"{RELEASES_PAGE}/tag/v{version}"
    assets = [a.get("name") for a in payload.get("assets") or []
              if isinstance(a, dict) and isinstance(a.get("name"), str)]
    published = payload.get("published_at")
    return {"version": version, "tag": f"v{version}", "url": url,
            "published_at": published if isinstance(published, str) else None,
            "assets": assets[:200]}


async def check_now(*, api_url: "str | None" = None, transport=None) -> dict:
    """Ask GitHub for the latest release now; returns the saved state.  While
    offline nothing is asked (``state["offline"]``)."""
    from soniqboom.core import netpolicy
    url = api_url or API_LATEST
    if netpolicy.blocked(url):
        state = load_state()
        state["last_error"] = "Offline mode is on: SoniqBoom doesn't look for updates."
        return state
    import httpx
    found: dict = {"last_check": time.time()}
    try:
        async with httpx.AsyncClient(timeout=15.0, transport=transport, follow_redirects=False,
                                     headers={"User-Agent": user_agent(),
                                              "Accept": "application/vnd.github+json"}) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            raise ValueError(f"GitHub answered HTTP {resp.status_code}")
        rel = _release_from(resp.json())
        if rel is None:
            raise ValueError("GitHub's latest release has no version tag")
        found["latest"] = rel
        found["last_error"] = None
    except Exception as exc:                            # noqa: BLE001
        log.info("update check: %s", exc)
        found["last_error"] = f"The update check failed: {exc}"
    return await asyncio.to_thread(lambda: update_state(**found))


def due(state: dict, now: float, *, enabled: bool, offline: bool) -> bool:
    """Is a scheduled check due (on, online, a day since the last one)?"""
    if not enabled or offline:
        return False
    try:
        last = float(state.get("last_check") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return now - last >= CHECK_INTERVAL_S or last > now + 3600   # (a clock set back)


def available(state: dict) -> "dict | None":
    """The latest release when it is newer than this server."""
    rel = state.get("latest")
    if isinstance(rel, dict) and is_newer(rel.get("version")):
        return rel
    return None


async def run_scheduler() -> None:
    """Started with the server: one check a day while it is on and online;
    a newly found release is announced to the open admin pages."""
    from soniqboom.core import netpolicy
    await asyncio.sleep(FIRST_CHECK_DELAY_S)
    while True:
        try:
            state = load_state()
            if due(state, time.time(), enabled=check_enabled(),
                   offline=netpolicy.blocked(API_LATEST)):
                before = (available(state) or {}).get("version")
                state = await check_now()
                rel = available(state)
                if rel and rel["version"] != before:
                    log.info("SoniqBoom %s is available (this server runs %s)",
                             rel["version"], __version__)
                    from soniqboom.api.library import broadcast_admins
                    await broadcast_admins({"event": "update_available",
                                            "version": rel["version"]})
        except asyncio.CancelledError:
            raise
        except Exception:                               # noqa: BLE001
            log.debug("update check failed", exc_info=True)
        await asyncio.sleep(SCHEDULER_TICK_S)


# ── Update steps per install type (DEPLOY.md / README wording) ──────────────

def update_steps(kind: str, version: "str | None", root: "Path | None" = None, *,
                 supervisor: "dict | None" = None) -> list[dict]:
    """``[{"title", "commands"}]``: the commands that update this install by
    hand.  ``version`` is the release to update to; ``supervisor`` (from
    ``supervisor()``): a launchd service gets steps of its own
    (``_launchd_steps``)."""
    if supervisor and supervisor.get("kind") == "launchd" and kind in ("zip", "git"):
        return _launchd_steps(kind, version, root or APP_ROOT, supervisor)
    return _update_steps(kind, version, root or APP_ROOT)


def _launchd_steps(kind: str, version: "str | None", root: Path, sup: dict) -> list[dict]:
    """A server launchd runs: the job is unloaded first (``shutdown.sh``
    alone would be undone at once by KeepAlive), then ``shutdown.sh`` in this
    folder stops a server the job's ``run.sh`` started and left behind
    (``AbandonProcessGroup``: ``bootout`` doesn't stop it, and the new
    ``run.sh`` would find it running and start nothing; harmless when it's
    gone), the release installed without ``run.sh`` / ``restart.sh``, and
    the job loaded again from its plist — after pointing the plist at the
    new folder (a ZIP release is a new folder).  A LaunchDaemon (``system``)
    needs ``sudo``."""
    label, domain = sup.get("label") or "<label>", sup.get("domain")
    sudo = "sudo " if domain == "system" else ""
    dom = domain or "gui/$(id -u)"
    target = f"{dom}/{label}" if domain else f"gui/$(id -u)/{_shell_quote(label)}"
    target_q = _shell_quote(target) if domain else target
    plist = sup.get("plist")
    plist_q = _shell_quote(plist) if plist else "<the job's .plist>"
    dom_q = _shell_quote(dom) if domain else dom
    q = _shell_quote(str(root))
    ver = version or "<version>"
    steps = [{"title": f"This server runs as the launchd service {label}: unload it with "
                       "launchd (shutdown.sh alone would be started again), then stop a "
                       "server it left running",
              "commands": "\n".join([f"{sudo}launchctl bootout {target_q}",
                                     f"cd {q}",
                                     f"{sudo}bash shutdown.sh"])}]
    if kind == "zip":
        steps.append({"title": "Install the new release next to this one (your library, users "
                               "and settings are kept: they are in the data folder)",
                      "commands": "\n".join([
                          f"cd {q}",
                          "cd ..",
                          "curl -LO https://github.com/SFCyris/SoniqBoom/releases/latest/download/"
                          "soniqboom-latest.zip",
                          "unzip soniqboom-latest.zip",
                          f"cd soniqboom-{ver}" if version else "cd soniqboom-*/",
                          "bash install.sh"])})
        steps.append({"title": f"In the job's plist ({plist or 'its .plist'}), change the "
                               f"paths of {root} to the new folder, then load the job again",
                      "commands": f"{sudo}launchctl bootstrap {dom_q} {plist_q}"})
    else:
        cmds = [f"cd {q}"]
        if _git_on_branch(root):
            cmds.append("git pull")
        else:
            cmds += ["git fetch --tags", f"git checkout v{ver}"]
        cmds.append("bash install.sh")
        steps.append({"title": "In the SoniqBoom folder", "commands": "\n".join(cmds)})
        steps.append({"title": "Load the job again",
                      "commands": f"{sudo}launchctl bootstrap {dom_q} {plist_q}"})
    return steps


# A server the Windows installer manages (``hostenv.managed``): its ZIP
# install is updated by hand with the installer's own script — a release
# unpacked next to this one would leave the fixed path its task starts.
WINDOWS_REINSTALL = ('powershell -NoProfile -ExecutionPolicy Bypass -File '
                     '"$env:LOCALAPPDATA\\SoniqBoom\\soniqboom.ps1" repair -Reinstall')


def _update_steps(kind: str, version: "str | None", root: Path) -> list[dict]:
    ver = version or "<version>"
    q = _shell_quote(str(root))
    if kind == "zip" and _windows_managed():
        # (by hand: downloads the release.  After "Upgrade now" the release is
        #  already in place and Start menu › Finish update (Repair) finishes it
        #  -- update_notice.js says so; this step is not needed then.)
        return [{"title": "In Windows PowerShell: download the latest release and install it "
                          "in place (your library, users and settings are kept: they are in "
                          "the data folder). Not needed after Upgrade now: then Start menu › "
                          "SoniqBoom › Finish update (Repair) finishes the update",
                 "commands": WINDOWS_REINSTALL}]
    if kind == "zip":
        return [{"title": "Install the new release next to this one, then start it from there "
                          "(your library, users and settings are kept: they are in the data folder)",
                 "commands": "\n".join([
                     f"cd {q}",
                     "bash shutdown.sh",
                     "cd ..",
                     "curl -LO https://github.com/SFCyris/SoniqBoom/releases/latest/download/"
                     "soniqboom-latest.zip",
                     "unzip soniqboom-latest.zip",
                     f"cd soniqboom-{ver}" if version else "cd soniqboom-*/",
                     "bash install.sh",
                     "bash run.sh"])}]
    if kind == "git":
        cmds = [f"cd {q}"]
        if _git_on_branch(root):
            cmds.append("git pull")
        else:
            cmds += ["git fetch --tags", f"git checkout v{ver}"]
        cmds += ["bash install.sh", "bash restart.sh"]
        return [{"title": "In the SoniqBoom folder", "commands": "\n".join(cmds)}]
    if kind == "app":
        return [{"title": "Download the new version from its release page and replace the app",
                 "commands": f"{RELEASES_PAGE}/tag/v{ver}"}]
    prebuilt = [
        {"title": "Prebuilt image (the image: line in docker-compose.yml)",
         "commands": "docker compose pull\ndocker compose up -d"},
        {"title": "Plain docker run — then run the same docker run command as before",
         "commands": f"docker pull {IMAGE}:latest\ndocker stop soniqboom\ndocker rm soniqboom"},
    ]
    source = [
        {"title": "Built from source (the default docker-compose.yml), in the SoniqBoom folder",
         "commands": "git pull\ndocker compose up -d --build"},
        {"title": "HTTPS setup, with the -p and -f you start it with",
         "commands": "git pull\n"
                     "docker compose -p soniqboom -f deploy/docker-compose.https.yml up -d --build"},
    ]
    if kind == "docker-prebuilt":
        return prebuilt
    if kind == "docker-source":
        return source
    return prebuilt + source


def _windows_managed() -> bool:
    try:
        from soniqboom.core import hostenv
        return hostenv.managed()
    except Exception:                                   # noqa: BLE001
        return False


def _shell_quote(s: str) -> str:
    import shlex
    return shlex.quote(s)


def one_click_kind(kind: str) -> "str | None":
    """Which upgrade button this install has: ``native`` (ZIP / git: the
    updater), ``watchtower`` (a container of the prebuilt image — an image
    built from source isn't on the registry for Watchtower to pull) or None."""
    if kind in ("zip", "git"):
        return "native"
    if kind == "docker-prebuilt":
        return "watchtower"
    return None

