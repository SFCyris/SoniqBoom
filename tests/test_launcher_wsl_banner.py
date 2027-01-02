# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The start banners under WSL 2 (Windows): in NAT networking the machine's
own addresses are the VM's, which no other device reaches, so both banners
say "this PC only" instead of listing them (and the ``.local`` name), and the
services' URLs use localhost.  In mirrored mode — and on every other host —
the banners are exactly as before.

``run.sh`` runs for real (macOS: the stock bash 3.2) in the throw-away box
of ``tests/test_launcher_ports.py`` against its fake server.  WSL is faked:
the copy's ``_OSRELEASE`` names a fixture file, ``wslinfo`` is a PATH
shim, and so is ``uname`` (Linux).  The Python banner (``main._banner_network_lines`` /
``_validate_and_print_banner``) runs in-process with ``hostenv`` patched."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_launcher_ports import Box, REPO, _FAKE_SERVER, _free_port

pytestmark = [
    pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash"),
    # (run.sh leaves its WSL notes out in a container)
    pytest.mark.skipif(Path("/.dockerenv").exists() or Path("/run/.containerenv").exists(),
                       reason="inside a container"),
]

# The fake server, with the three services on (the banner's Services lines).
_FAKE_WITH_SERVICES = _FAKE_SERVER.replace(
    '{"version": "test", "services": []}',
    '{"version": "test", "services": [{"name": "subsonic", "label": "Subsonic API", '
    '"enabled": True}, {"name": "cast", "label": "Cast", "enabled": False}]}')
assert _FAKE_WITH_SERVICES != _FAKE_SERVER


class WslBox(Box):
    """A box whose run.sh reads its kernel release from ``osrelease`` and
    finds ``wslinfo`` (printing ``mode``, or absent) on PATH."""

    def __init__(self, root: Path, conf_port: int, *, osrelease: "str | None",
                 mode: "str | None", script: "str | None" = None, linux: bool = True):
        super().__init__(root, conf_port)
        (self.scripts / "soniqboom_fake.py").write_text(_FAKE_WITH_SERVICES)
        rel = root / "osrelease"
        if osrelease is not None:
            rel.write_text(osrelease)
        run = self.scripts / "run.sh"
        text = script if script is not None else run.read_text()
        text = text.replace("PORT=8080", f"PORT={self.guard_port}")
        if "_OSRELEASE=/proc/sys/kernel/osrelease" in text:
            text = text.replace("_OSRELEASE=/proc/sys/kernel/osrelease", f"_OSRELEASE={rel}")
        run.write_text(text)
        shims = root / "shims"
        if linux:
            (shims / "uname").write_text('#!/bin/sh\necho Linux\n')
            (shims / "uname").chmod(0o755)
        if mode is not None:
            (shims / "wslinfo").write_text(
                f'#!/bin/sh\n[ "$1" = "--networking-mode" ] && echo "{mode}" && exit 0\nexit 1\n')
            (shims / "wslinfo").chmod(0o755)
        for k in ("WSL_DISTRO_NAME", "WSL_INTEROP"):
            self.env.pop(k, None)


@pytest.fixture()
def wbox(tmp_path):
    boxes: list = []

    def make(**kw) -> WslBox:
        b = WslBox(tmp_path / f"box{len(boxes)}", _free_port(), **kw)
        boxes.append(b)
        return b
    yield make
    for b in boxes:
        try:
            b.run("shutdown.sh")
        except Exception:                                   # noqa: BLE001
            pass
        b.cleanup()


def _banner(r: subprocess.CompletedProcess) -> str:
    assert r.returncode == 0, r.stdout + r.stderr
    return re.sub(r"\x1b\[[0-9;]*m", "", r.stdout)


def test_wsl_nat_says_this_pc_only_and_services_use_localhost(wbox):
    b = wbox(osrelease="5.15.167.4-microsoft-standard-WSL2\n", mode="nat")
    out = _banner(b.run("run.sh"))
    port = b.launches()[0][1]
    assert "  Network:   this PC only (WSL NAT networking)\n" in out
    assert "Hostname:" not in out
    assert not re.search(r"Network: +✓", out), out
    assert f"Subsonic API             http://localhost:{port}/rest/ping.view" in out
    assert f"  Local:     http://localhost:{port}" in out


def test_wsl_without_wslinfo_counts_as_nat_and_the_environment_is_enough(wbox):
    """WSL before 2.0.4 has no ``wslinfo`` (and NAT only); the kernel file
    unreadable but ``WSL_DISTRO_NAME`` set is WSL too."""
    b = wbox(osrelease=None, mode=None)
    out = _banner(b.run("run.sh", WSL_DISTRO_NAME="SoniqBoom"))
    assert "this PC only (WSL NAT networking)" in out and "Hostname:" not in out


def test_wsl_1_lists_the_addresses_as_before(wbox):
    """WSL 1 shares the Windows host's network (and has no wslinfo)."""
    b = wbox(osrelease="4.4.0-19041-Microsoft\n", mode=None)
    out = _banner(b.run("run.sh"))
    assert "this PC only" not in out and "  Hostname:  ✓  http://" in out


def test_wsl_signs_count_only_on_linux(wbox):
    """macOS (uname Darwin) with WSL's environment variable and a kernel
    file that would say WSL: not WSL."""
    b = wbox(osrelease="5.15.167.4-microsoft-standard-WSL2\n", mode="nat", linux=False)
    out = _banner(b.run("run.sh", WSL_DISTRO_NAME="x", WSL_INTEROP="y"))
    if sys.platform == "darwin":
        assert "this PC only" not in out and "  Hostname:  ✓  http://" in out


def test_wsl_mirrored_lists_the_addresses_as_before(wbox):
    b = wbox(osrelease="6.6.36.6-Microsoft-standard-WSL2\n", mode="Mirrored")
    out = _banner(b.run("run.sh"))
    assert "this PC only" not in out
    assert "  Hostname:  ✓  http://" in out


def _normalized(out: str) -> str:
    out = re.sub(r"pid \d+", "pid N", out)
    return re.sub(r"kill \d+", "kill N", out)


def _without_wsl(text: str) -> str:
    """run.sh with its WSL code taken out: the detection block and the
    ``if [ "$WSL_NAT" = 1 ] … else … fi`` around the address lines.  (When
    this test was written the result was byte-identical to the run.sh before
    the WSL change.)"""
    a = text.index("\n# Windows (WSL 2):")
    b = text.index("\nfi\n", a)                       # (the block's own, unindented fi)
    text = text[:a] + text[b + 4:]
    s = text.index('if [ "$WSL_NAT" = 1 ]; then\n')
    e = text.index("else\n", s) + len("else\n")
    f = text.index("\nfi\n", e)
    body = "".join(ln[2:] if ln.startswith("  ") else ln for ln in text[e:f + 1].splitlines(True))
    return text[:s] + body + text[f + 4:]


@pytest.mark.parametrize("osrelease, mode, linux", [
    ("6.12.48+deb13-amd64\n", "nat", True),    # plain Linux (a wslinfo on PATH is ignored)
    (None, None, False),                       # this host as it is (macOS: no /proc at all)
])
def test_off_wsl_run_sh_prints_exactly_what_it_prints_without_the_wsl_code(wbox, osrelease, mode,
                                                                          linux):
    """run.sh's banner off WSL and that of run.sh without its WSL code, in
    the same box, byte for byte (pids aside)."""
    plain = _without_wsl((REPO / "run.sh").read_text())
    assert "WSL" not in plain and "_OSRELEASE" not in plain
    new = wbox(osrelease=osrelease, mode=mode, linux=linux)
    new_out = _normalized(_banner(new.run("run.sh")))
    port = new.launches()[0][1]
    new.run("shutdown.sh")
    old = wbox(osrelease=osrelease, mode=mode, script=plain, linux=linux)
    old.set_conf_port(int(port))
    old.home, old.data = new.home, new.data
    old.env.update(HOME=str(new.home), SONIQBOOM_DATA_DIR=str(new.data))
    old_out = _normalized(_banner(old.run("run.sh")))
    assert new_out == old_out
    assert "this PC only" not in new_out and "  Hostname:  ✓  http://" in new_out


def test_run_sh_parses_under_bash_3_2():
    bash = "/bin/bash" if sys.platform == "darwin" and os.path.exists("/bin/bash") else "bash"
    r = subprocess.run([bash, "-n", str(REPO / "run.sh")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ── main.py's banner ─────────────────────────────────────────────────────────

def test_banner_network_lines_as_before_and_in_nat():
    from soniqboom import main
    lines = main._banner_network_lines(8471, [("192.168.1.5", True), ("10.0.0.2", False)],
                                       "studio.local")
    assert lines == ["  Network:   ✓  http://192.168.1.5:8471",
                     "             ?  http://10.0.0.2:8471",
                     "  Hostname:  ✓  http://studio.local:8471"]
    assert main._banner_network_lines(8471, [], "studio.local") == \
        ["  Hostname:  ✓  http://studio.local:8471"]
    assert main._banner_network_lines(8471, [("192.168.1.5", True)], "x.local", lan=False) == \
        ["  Network:   this PC only (WSL NAT networking)"]


@pytest.mark.parametrize("lan", [True, False])
def test_validate_and_print_banner(monkeypatch, capsys, lan):
    from soniqboom import main
    from soniqboom.core import hostenv
    monkeypatch.setattr(hostenv, "lan_reachable", lambda: lan)
    asked = []
    monkeypatch.setattr(main, "_get_local_ips", lambda: asked.append(1) or ["127.0.0.1"])
    monkeypatch.setattr(main.socket, "gethostname", lambda: "studio")
    monkeypatch.setattr(main, "_data_on_windows_drive", lambda d: False)
    main._validate_and_print_banner("0.0.0.0", 8471)
    out = capsys.readouterr().out
    if lan:
        assert "  Network:   ✓  http://127.0.0.1:8471\n" in out
        assert "  Hostname:  ✓  http://studio.local:8471\n" in out
        assert "this PC only" not in out and asked == [1]
        assert re.search(r"http://127\.0\.0\.1:8471/(rest/ping\.view|multiroom)|\(disabled\)", out)
    else:
        assert "  Network:   this PC only (WSL NAT networking)\n" in out
        assert "Hostname:" not in out and "127.0.0.1" not in out and asked == []
    assert "Warning:" not in out


def test_the_data_folder_on_a_windows_drive_is_warned_about(monkeypatch, capsys, tmp_path):
    from soniqboom import main
    from soniqboom.core import hostenv
    data = tmp_path / "mnt" / "c" / "sb"
    data.mkdir(parents=True)
    monkeypatch.setattr(hostenv, "is_wsl", lambda: True)
    monkeypatch.setattr(hostenv, "on_windows_drive",
                        lambda p, mounts=None: p.startswith(str((tmp_path / "mnt" / "c").resolve())))
    assert main._data_on_windows_drive(data) is True
    assert main._data_on_windows_drive(tmp_path) is False
    monkeypatch.setattr(hostenv, "is_wsl", lambda: False)
    monkeypatch.setattr(hostenv, "on_windows_drive", lambda *a, **k: pytest.fail("read off WSL"))
    assert main._data_on_windows_drive(data) is False
