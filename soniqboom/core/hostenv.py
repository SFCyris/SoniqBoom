# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The host this server runs on, where that changes behaviour: Windows
through WSL 2.

Under WSL the server is an ordinary Linux process; what differs is around
it.  Windows drives (``C:\\`` → ``/mnt/c``) are 9P / virtiofs mounts that
deliver no change events for edits made in Windows, a folder can be typed
the Windows way, and under NAT networking the machine's own addresses are a
VM's that no other device can reach.

* :func:`is_wsl` — this is a WSL instance (cached).
* :func:`managed` — a server the Windows installer manages
  (``SONIQBOOM_WINDOWS_INSTALL=1``, set by its ``env.sh``).
* :func:`networking_mode` — ``wslinfo --networking-mode`` (cached).
* :func:`windows_mounts` / :func:`on_windows_drive` — mount points of
  Windows drives, from the mount table.
* :func:`to_linux_path` / :func:`typed_folder` — ``C:\\Music`` → ``/mnt/c/Music``.
* :func:`windows_music_dir` — the Windows user's Music folder
  (``SONIQBOOM_WINDOWS_MUSIC``) when it is there.

Everything answers "not WSL" / nothing on macOS and on other Linux hosts.
"""
from __future__ import annotations

import configparser
import logging
import os
import re
import sys

log = logging.getLogger(__name__)

# (module-level so tests can point them at fixtures)
_PLATFORM = sys.platform
_OSRELEASE = "/proc/sys/kernel/osrelease"
_MOUNTS = "/proc/self/mounts"
_WSL_CONF = "/etc/wsl.conf"
_DEFAULT_ROOT = "/mnt/"
# A container (Docker Desktop on Windows runs its containers on the WSL 2
# kernel): not a WSL instance for any of this.
_CONTAINER_MARKS = ("/.dockerenv", "/run/.containerenv")

# File-system types a Windows drive is mounted with (``drvfs`` is the type
# named in ``/etc/fstab``; the kernel's table shows ``9p`` or ``virtiofs``).
_WIN_FS = frozenset(("9p", "virtiofs", "drvfs"))

_is_wsl: "bool | None" = None
_release: str = ""                              # the kernel release, once read
_mode: "tuple[str | None] | None" = None       # (networking mode,) once asked


class NetworkPathError(ValueError):
    """A typed folder is a Windows network path (``\\\\server\\share``)."""


def _reset() -> None:
    """Forget the cached answers (tests)."""
    global _is_wsl, _mode, _release
    _is_wsl = None
    _mode = None
    _release = ""


def is_wsl() -> bool:
    """This server runs in a WSL instance: the kernel's release names
    Microsoft, or ``WSL_DISTRO_NAME`` / ``WSL_INTEROP`` is set.  Linux only,
    never in a container (Docker Desktop's containers run on the WSL 2
    kernel); cached."""
    global _is_wsl
    if _is_wsl is None:
        _is_wsl = _detect()
    return _is_wsl


def _detect() -> bool:
    global _release
    if not _PLATFORM.startswith("linux"):
        return False
    if any(os.path.exists(m) for m in _CONTAINER_MARKS):
        return False
    try:
        with open(_OSRELEASE, encoding="utf-8", errors="replace") as fh:
            _release = fh.read().strip().lower()
        if "microsoft" in _release:
            return True
    except OSError:
        pass
    return bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))


def _wsl1() -> bool:
    """WSL 1 (a kernel release like ``4.4.0-19041-Microsoft``): no VM — the
    Windows host's own network.  WSL 2's reads ``…-microsoft-standard-WSL2``."""
    return (is_wsl() and "microsoft" in _release
            and "microsoft-standard" not in _release and "wsl2" not in _release)


def managed() -> bool:
    """A server the Windows installer manages (its ``env.sh`` exports
    ``SONIQBOOM_WINDOWS_INSTALL=1``) — not someone's own install in WSL."""
    return is_wsl() and os.environ.get("SONIQBOOM_WINDOWS_INSTALL") == "1"


def networking_mode() -> "str | None":
    """WSL's networking mode (``nat``, ``mirrored``, …) as ``wslinfo
    --networking-mode`` prints it, asked once per process (2 s limit); None
    off WSL and when it can't be told (no ``wslinfo``: WSL before 2.0.4,
    which has NAT only)."""
    global _mode
    if not is_wsl():
        return None
    if _mode is None:
        _mode = (_ask_mode(),)
    return _mode[0]


def _ask_mode() -> "str | None":
    try:
        from soniqboom.core import forksafe
        r = forksafe.run(["wslinfo", "--networking-mode"], capture_output=True, timeout=2)
    except Exception:                                   # noqa: BLE001 — absent, hung, refused
        return None
    if r.returncode != 0:
        return None
    word = (r.stdout or b"").decode("utf-8", "replace").strip().lower()
    return word if re.fullmatch(r"[a-z0-9_-]{1,32}", word) else None


def lan_reachable() -> bool:
    """Other devices can reach this server at the machine's own addresses:
    always, except under WSL 2 in a networking mode other than mirrored (NAT:
    the addresses are the VM's)."""
    return not is_wsl() or _wsl1() or networking_mode() == "mirrored"


def automount_root() -> str:
    """Where WSL mounts the drive letters (``/etc/wsl.conf`` ``[automount]
    root``, default ``/mnt/``), with a trailing slash."""
    try:
        with open(_WSL_CONF, encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return _DEFAULT_ROOT
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cp.read_string(text)
        val = cp.get("automount", "root", fallback="")
    except configparser.Error:
        return _DEFAULT_ROOT
    val = re.split(r"\s[#;]", val, maxsplit=1)[0].strip().strip("\"'").strip()
    if not val.startswith("/") or "\x00" in val:
        return _DEFAULT_ROOT
    return val.rstrip("/") + "/"


def _unescape(field: str) -> str:
    """A mount-table field with its octal escapes (``\\040`` space,
    ``\\134`` backslash …) decoded."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def windows_mounts(table: "str | None" = None) -> "tuple[str, ...]":
    """Mount points of Windows drives, longest first; () off WSL.  ``table``:
    the mount table's text (default: ``/proc/self/mounts``).  A line counts
    when its type is 9p / virtiofs / drvfs and its options name ``drvfs``,
    or its source is a drive letter (``C:\\``), or it is mounted at the
    automount root plus one letter (``/mnt/c``) — WSL's own 9P mounts
    (``/usr/lib/wsl/drivers`` …) are none of these.  A network path mounted
    with drvfs (source or ``path=`` a ``\\\\server\\share``) is not a drive.
    Blocking."""
    if not is_wsl():
        return ()
    if table is None:
        try:
            with open(_MOUNTS, encoding="utf-8", errors="replace") as fh:
                table = fh.read()
        except OSError:
            return ()
    root = automount_root()
    out: set[str] = set()
    for line in table.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2].lower() not in _WIN_FS:
            continue
        src, mp = _unescape(parts[0]), _unescape(parts[1])
        opts = parts[3].lower() if len(parts) > 3 else ""
        if src.startswith("\\\\") or "path=\\\\" in _unescape(opts):
            continue                          # a UNC path: a network share
        letter_mount = (mp.startswith(root) and len(mp) == len(root) + 1
                        and mp[-1].isascii() and mp[-1].isalpha())
        if "drvfs" in opts or re.match(r"[A-Za-z]:", src) or letter_mount:
            out.add(mp.rstrip("/") or "/")
    return tuple(sorted(out, key=len, reverse=True))


def on_windows_drive(path: str, mounts: "tuple[str, ...] | None" = None) -> bool:
    """``path`` (absolute, resolved) lies on a Windows drive
    (:func:`windows_mounts`, read now unless given).  Blocking."""
    for m in (mounts if mounts is not None else windows_mounts()):
        if m != "/" and (path == m or path.startswith(m + "/")):
            return True
    return False


def to_linux_path(text: str) -> "str | None":
    """A folder typed the Windows way, as this instance names it:
    ``C:\\Music\\A`` or ``C:/Music/A`` → ``<automount root>c/Music/A``
    (surrounding quotes, as Explorer's "Copy as path" adds, are dropped).
    ``\\\\wsl.localhost\\<this instance>\\x`` (or ``\\\\wsl$\\…``) → ``/x``.
    Any other UNC path (``\\\\server\\share``) → None.  Everything else comes
    back unchanged (but for the quotes)."""
    s = (text or "").strip()
    quoted = len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'"
    if quoted:
        s = s[1:-1].strip()
    unquoted = s
    if s.startswith(("\\\\?\\", "//?/")):              # a long-path prefix
        s = s[4:]
        if s[:4].upper() in ("UNC\\", "UNC/"):
            return None
    m = re.fullmatch(r"([A-Za-z]):(?:[\\/](.*))?", s, re.S)
    if m:
        rest = [p for p in re.split(r"[\\/]+", m.group(2) or "") if p]
        tail = ("/" + "/".join(rest)) if rest else ""
        return automount_root() + m.group(1).lower() + tail
    if s.startswith("\\\\"):
        parts = [p for p in re.split(r"[\\/]+", s) if p]
        own = os.environ.get("WSL_DISTRO_NAME") or ""
        if (len(parts) >= 2 and parts[0].lower() in ("wsl.localhost", "wsl$")
                and own and parts[1].lower() == own.lower()):
            return "/" + "/".join(parts[2:])
        return None
    return unquoted if quoted else text


def typed_folder(raw: str) -> str:
    """What a folder typed into "Add folder" (or a scan request) names on
    this server: off WSL ``raw`` unchanged; under WSL through
    :func:`to_linux_path`.  Raises :class:`NetworkPathError` for a UNC
    path."""
    if not is_wsl():
        return raw
    out = to_linux_path(raw)
    if out is None:
        raise NetworkPathError(raw)
    return out


def windows_music_dir() -> "str | None":
    """The Windows user's Music folder as a Linux path
    (``SONIQBOOM_WINDOWS_MUSIC``, written by the installer) when it names a
    folder that is there; else None.  Blocking (a stat)."""
    p = (os.environ.get("SONIQBOOM_WINDOWS_MUSIC") or "").strip()
    if not p or not p.startswith("/"):
        return None
    try:
        return p if os.path.isdir(p) else None
    except (OSError, ValueError):
        return None
