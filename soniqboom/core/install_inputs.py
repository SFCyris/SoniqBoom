# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What ``bash install.sh`` installs outside the Python packages, as one digest.

A release whose digest differs from the one ``install.sh`` last ran with needs
``bash install.sh`` again: new system packages (brew / apt / dnf / pacman /
zypper), or a native renderer to rebuild (``_install_native`` and the other
builds, with their version pins, download URLs and the sources under
``soniqboom/native``).  The one-click upgrade (``core/updater``) can't run
those (they need ``sudo``), so it ends with "run bash install.sh" instead.

The digest covers all of ``install.sh`` (comment-only and blank lines left
out, runs of white space made one): any change to it counts — a package
list continued over several lines, a ``*_VER`` / ``*_SHA`` / ``*_REV`` pin,
a tarball URL.  A change that installs nothing new also asks for
``install.sh`` (harmless: it is safe to run again); a change that does is
never missed.  Plus the Dockerfile's ``ARG`` pins and every source file under
``soniqboom/native``.

* ``install.sh`` writes the digest of the tree it installed to
  ``.venv/soniqboom-install-inputs`` when it finishes.
* The release workflow publishes the digest of the tagged tree as the release
  asset ``soniqboom-<version>.install-inputs`` (read before an upgrade, to say
  in its confirmation that ``install.sh`` must follow).
* The updater compares the staged release's own digest with the stamp (no
  stamp: with the digest of the installed tree).

The same tree gives the same digest as a release ZIP and as a git checkout
(build outputs and caches are left out; CRLF line ends count as LF).
Standard library only: install.sh and the release workflow run it as a plain
script (``python3 soniqboom/core/install_inputs.py <tree>``).
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

STAMP_NAME = "soniqboom-install-inputs"      # in the install's .venv

_INSTALL_SH_RE = re.compile(r"^\s*(?!#)\S")        # every line but comments and blanks
_DOCKER_ARG_RE = re.compile(r"^\s*ARG\s+[A-Za-z0-9_]+=")
_SKIP_DIRS = {"__pycache__", ".git"}
_SKIP_SUFFIXES = (".o", ".pyc", ".pyo", ".a", ".so", ".dylib")
_SKIP_NAMES = {".DS_Store", "hvl2wav"}         # (hvl2wav: a gitignored build output)


def _lines(path: Path, pattern: "re.Pattern[str]") -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [" ".join(ln.split()) for ln in text.splitlines() if pattern.search(ln)]


def digest(tree: "str | os.PathLike[str]") -> str:
    """The install-inputs digest of a SoniqBoom source tree (hex SHA-256)."""
    root = Path(tree)
    h = hashlib.sha256()
    for name, pat in (("install.sh", _INSTALL_SH_RE), ("Dockerfile", _DOCKER_ARG_RE)):
        h.update(f"== {name}\n".encode())
        for ln in _lines(root / name, pat):
            h.update(ln.encode("utf-8") + b"\n")
    native = root / "soniqboom" / "native"
    files: list[Path] = []
    if native.is_dir():
        for dirpath, dirnames, filenames in os.walk(native):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fn in filenames:
                if fn in _SKIP_NAMES or fn.endswith(_SKIP_SUFFIXES):
                    continue
                files.append(Path(dirpath) / fn)
    for f in sorted(files, key=lambda p: p.relative_to(native).as_posix()):
        try:
            data = f.read_bytes()
        except OSError:
            continue
        # (text files the same with CRLF or LF line ends)
        data = data.replace(b"\r\n", b"\n")
        h.update(f"== native/{f.relative_to(native).as_posix()}\n".encode())
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def read_stamp(venv: "str | os.PathLike[str]") -> "str | None":
    """The digest ``install.sh`` last wrote into ``venv`` (None: none)."""
    try:
        val = (Path(venv) / STAMP_NAME).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return val if re.fullmatch(r"[0-9a-f]{64}", val) else None


if __name__ == "__main__":                              # pragma: no cover
    print(digest(sys.argv[1] if len(sys.argv) > 1 else "."))
