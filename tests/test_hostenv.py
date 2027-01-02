# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``core/hostenv``: WSL detection, Windows-drive mounts and Windows paths.

No WSL here: the kernel-release file, the mount table and ``/etc/wsl.conf``
are fixtures (the module reads them through ``_OSRELEASE`` / ``_MOUNTS`` /
``_WSL_CONF``), ``wslinfo`` is a fake ``forksafe.run``.  The mount lines
follow WSL 2's ``/proc/self/mounts`` as documented and reported — the exact
text on a given Windows build is unverified (the rule is tolerant: type, then
options, source or mount point)."""
from __future__ import annotations

import types

import pytest

from soniqboom.core import forksafe, hostenv

# WSL 2's own mounts beside two drives, a drive at a custom place (an fstab
# drvfs line), a virtiofs drive, a 9P mount that is not a drive, and a share.
WSL_TABLE = "\n".join([
    "none /usr/lib/wsl/lib overlay rw,relatime,lowerdir=/gpu_lib_packaged 0 0",
    "/dev/sdc / ext4 rw,relatime,discard,errors=remount-ro,data=ordered 0 0",
    "drivers /usr/lib/wsl/drivers 9p ro,nosuid,nodev,noatime,dirsync,aname=drivers;"
    "fmask=222;dmask=222,mmap,access=client,msize=65536,trans=fd,rfd=8,wfd=8 0 0",
    "none /mnt/wsl tmpfs rw,relatime 0 0",
    "none /mnt/wslg tmpfs rw,relatime 0 0",
    r"C:\134 /mnt/c 9p rw,noatime,dirsync,aname=drvfs;path=C:\;uid=1000;gid=1000;"
    "symlinkroot=/mnt/,mmap,access=client,msize=65536,trans=fd,rfd=5,wfd=5 0 0",
    r"D:\134 /mnt/d 9p rw,noatime,dirsync,aname=drvfs;path=D:\;uid=1000;gid=1000 0 0",
    r"E: /media/usb\040stick 9p rw,noatime,aname=drvfs;path=E:;uid=1000 0 0",
    "drvfsa /mnt/f virtiofs rw,noatime,dirsync 0 0",
    "data /srv/data 9p rw,trans=virtio 0 0",
    "//nas/music /media/nas cifs rw,relatime,vers=3.1.1 0 0",
])


@pytest.fixture()
def wsl(tmp_path, monkeypatch):
    """This process looks like a WSL 2 instance: returns a setter for the
    mount table and ``/etc/wsl.conf``."""
    rel = tmp_path / "osrelease"
    rel.write_text("5.15.167.4-microsoft-standard-WSL2\n")
    mounts = tmp_path / "mounts"
    mounts.write_text(WSL_TABLE)
    conf = tmp_path / "wsl.conf"
    monkeypatch.setattr(hostenv, "_PLATFORM", "linux")
    monkeypatch.setattr(hostenv, "_OSRELEASE", str(rel))
    monkeypatch.setattr(hostenv, "_MOUNTS", str(mounts))
    monkeypatch.setattr(hostenv, "_WSL_CONF", str(conf))
    monkeypatch.setattr(hostenv, "_CONTAINER_MARKS", (str(tmp_path / "no-dockerenv"),))
    for k in ("WSL_DISTRO_NAME", "WSL_INTEROP", "SONIQBOOM_WINDOWS_INSTALL",
              "SONIQBOOM_WINDOWS_MUSIC"):
        monkeypatch.delenv(k, raising=False)
    hostenv._reset()

    def put(table=None, wsl_conf=None):
        if table is not None:
            mounts.write_text(table)
        if wsl_conf is not None:
            conf.write_text(wsl_conf)
    yield put
    hostenv._reset()


@pytest.fixture()
def plain_linux(tmp_path, monkeypatch):
    rel = tmp_path / "osrelease"
    rel.write_text("6.12.48+deb13-amd64\n")
    mounts = tmp_path / "mounts"
    mounts.write_text(WSL_TABLE)                   # (even this table: not WSL → nothing)
    monkeypatch.setattr(hostenv, "_PLATFORM", "linux")
    monkeypatch.setattr(hostenv, "_OSRELEASE", str(rel))
    monkeypatch.setattr(hostenv, "_MOUNTS", str(mounts))
    monkeypatch.setattr(hostenv, "_CONTAINER_MARKS", (str(tmp_path / "no-dockerenv"),))
    for k in ("WSL_DISTRO_NAME", "WSL_INTEROP"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    hostenv._reset()
    yield
    hostenv._reset()


# ── is_wsl / managed ─────────────────────────────────────────────────────────

def test_is_wsl_from_the_kernel_release_any_case(wsl, tmp_path, monkeypatch):
    assert hostenv.is_wsl() is True
    (tmp_path / "osrelease").write_text("4.4.0-19041-Microsoft\n")      # WSL 1's spelling
    hostenv._reset()
    assert hostenv.is_wsl() is True


def test_is_wsl_from_the_environment(plain_linux, monkeypatch):
    assert hostenv.is_wsl() is False
    monkeypatch.setenv("WSL_DISTRO_NAME", "SoniqBoom")
    hostenv._reset()
    assert hostenv.is_wsl() is True
    monkeypatch.delenv("WSL_DISTRO_NAME")
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")
    hostenv._reset()
    assert hostenv.is_wsl() is True


def test_never_wsl_in_a_container(wsl, tmp_path, monkeypatch):
    """Docker Desktop on Windows runs its containers on the WSL 2 kernel:
    the image's server is no WSL install."""
    mark = tmp_path / ".dockerenv"
    mark.write_text("")
    monkeypatch.setattr(hostenv, "_CONTAINER_MARKS", ("/nonexistent/.containerenv", str(mark)))
    monkeypatch.setenv("WSL_DISTRO_NAME", "docker-desktop")
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    hostenv._reset()
    assert hostenv.is_wsl() is False and hostenv.managed() is False
    assert hostenv.windows_mounts() == () and hostenv.lan_reachable() is True


def test_is_wsl_is_cached(wsl, tmp_path):
    assert hostenv.is_wsl() is True
    (tmp_path / "osrelease").write_text("6.1.0-plain\n")
    assert hostenv.is_wsl() is True                 # (read once per process)


def test_never_wsl_off_linux(monkeypatch):
    """macOS: no file is read and the environment does not count."""
    monkeypatch.setattr(hostenv, "_PLATFORM", "darwin")
    monkeypatch.setenv("WSL_DISTRO_NAME", "x")
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    monkeypatch.setattr(hostenv, "_OSRELEASE", "/nonexistent/osrelease")
    hostenv._reset()
    try:
        assert hostenv.is_wsl() is False
        assert hostenv.managed() is False
        assert hostenv.windows_mounts() == ()
        assert hostenv.networking_mode() is None
        assert hostenv.lan_reachable() is True
        assert hostenv.typed_folder(r"C:\Music") == r"C:\Music"
    finally:
        hostenv._reset()


def test_this_mac_is_not_wsl():
    """The real host of this test run (macOS / plain Linux CI)."""
    hostenv._reset()
    try:
        import os, sys
        if sys.platform == "darwin" or not os.path.exists("/proc/sys/kernel/osrelease") or \
                "microsoft" not in open("/proc/sys/kernel/osrelease").read().lower():
            if not (os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP")):
                assert hostenv.is_wsl() is False
    finally:
        hostenv._reset()


def test_managed_needs_wsl_and_the_installers_variable(wsl, monkeypatch):
    assert hostenv.managed() is False
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "1")
    assert hostenv.managed() is True
    monkeypatch.setenv("SONIQBOOM_WINDOWS_INSTALL", "yes")
    assert hostenv.managed() is False


def test_managed_is_false_on_plain_linux_even_with_the_variable(plain_linux):
    assert hostenv.is_wsl() is False and hostenv.managed() is False


# ── networking_mode ──────────────────────────────────────────────────────────

def test_networking_mode_asks_wslinfo_once(wsl, monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw.get("timeout")))
        return types.SimpleNamespace(returncode=0, stdout=b"mirrored\n")
    monkeypatch.setattr(forksafe, "run", run)
    assert hostenv.networking_mode() == "mirrored"
    assert hostenv.networking_mode() == "mirrored"
    assert calls == [(["wslinfo", "--networking-mode"], 2)]
    assert hostenv.lan_reachable() is True


@pytest.mark.parametrize("behave, mode, lan", [
    (lambda c, **k: types.SimpleNamespace(returncode=0, stdout=b"nat\n"), "nat", False),
    (lambda c, **k: types.SimpleNamespace(returncode=0, stdout=b"VirtioProxy"), "virtioproxy", False),
    (lambda c, **k: types.SimpleNamespace(returncode=1, stdout=b""), None, False),
    (lambda c, **k: types.SimpleNamespace(returncode=0, stdout=b"Error: bogus output here!"), None, False),
])
def test_networking_mode_other_answers(wsl, monkeypatch, behave, mode, lan):
    monkeypatch.setattr(forksafe, "run", behave)
    assert hostenv.networking_mode() == mode
    assert hostenv.lan_reachable() is lan


def test_networking_mode_without_wslinfo_or_hung(wsl, monkeypatch):
    import subprocess

    def missing(cmd, **kw):
        raise FileNotFoundError("wslinfo")
    monkeypatch.setattr(forksafe, "run", missing)
    assert hostenv.networking_mode() is None
    hostenv._reset()

    def hung(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(forksafe, "run", hung)
    assert hostenv.networking_mode() is None
    assert hostenv.lan_reachable() is False         # (NAT is the only mode before 2.0.4)


def test_wsl_1_shares_the_host_network(wsl, tmp_path, monkeypatch):
    (tmp_path / "osrelease").write_text("4.4.0-19041-Microsoft\n")
    hostenv._reset()
    monkeypatch.setattr(forksafe, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert hostenv.is_wsl() is True
    assert hostenv.lan_reachable() is True
    (tmp_path / "osrelease").write_text("5.10.16.3-microsoft-standard-WSL2\n")
    hostenv._reset()
    assert hostenv.lan_reachable() is False


def test_networking_mode_not_asked_off_wsl(plain_linux, monkeypatch):
    monkeypatch.setattr(forksafe, "run", lambda *a, **k: pytest.fail("wslinfo asked"))
    assert hostenv.networking_mode() is None
    assert hostenv.lan_reachable() is True


# ── windows_mounts / on_windows_drive ────────────────────────────────────────

def test_windows_mounts_from_the_table(wsl):
    got = hostenv.windows_mounts()
    assert set(got) == {"/mnt/c", "/mnt/d", "/media/usb stick", "/mnt/f"}
    assert list(got) == sorted(got, key=len, reverse=True)
    # WSL's own 9P mounts, a 9P mount that isn't a drive, a share: not drives.
    for p in ("/usr/lib/wsl/drivers", "/srv/data", "/media/nas", "/mnt/wsl"):
        assert p not in got


def test_windows_mounts_takes_the_table_as_text(wsl):
    assert hostenv.windows_mounts("C:\\134 /mnt/c 9p rw,aname=drvfs;path=C:\\ 0 0\n") == ("/mnt/c",)
    assert hostenv.windows_mounts("") == ()
    assert hostenv.windows_mounts("garbage\n\n a b\n") == ()


def test_windows_mounts_with_a_custom_automount_root(wsl):
    wsl(table="X /win/e 9p rw,noatime 0 0\nY /mnt/c 9p rw,noatime 0 0\n",
        wsl_conf="[boot]\nsystemd=true\n[automount]\nroot = \"/win/\"  # mine\n")
    assert hostenv.automount_root() == "/win/"
    # /mnt/c without drvfs options and without a drive-letter source is not
    # at the automount root any more.
    assert hostenv.windows_mounts() == ("/win/e",)


def test_a_network_path_mounted_with_drvfs_is_not_a_drive(wsl):
    table = "\n".join([
        r"\134\134nas\134music /mnt/z 9p rw,noatime,aname=drvfs;path=\\nas\music;uid=1000 0 0",
        r"Z: /mnt/y 9p rw,noatime,aname=drvfs;path=\134\134nas\134x 0 0",
        r"C:\134 /mnt/c 9p rw,noatime,aname=drvfs;path=C:\;uid=1000 0 0",
    ])
    assert hostenv.windows_mounts(table) == ("/mnt/c",)


def test_automount_root_with_a_bom(wsl):
    wsl(wsl_conf="\ufeff[automount]\nroot = /win/\n")
    assert hostenv.automount_root() == "/win/"


def test_automount_root_default_and_bad_values(wsl):
    assert hostenv.automount_root() == "/mnt/"                       # no wsl.conf
    wsl(wsl_conf="[automount]\nroot=/mnt\n")
    assert hostenv.automount_root() == "/mnt/"
    wsl(wsl_conf="[automount]\nroot=relative/\n")
    assert hostenv.automount_root() == "/mnt/"
    wsl(wsl_conf="not an ini file at all [[[\n")
    assert hostenv.automount_root() == "/mnt/"
    wsl(wsl_conf="[automount]\nenabled=true\noptions=\"metadata\"\n")
    assert hostenv.automount_root() == "/mnt/"


def test_windows_mounts_off_wsl_read_nothing(plain_linux):
    assert hostenv.windows_mounts() == ()
    assert hostenv.windows_mounts(WSL_TABLE) == ()
    assert hostenv.on_windows_drive("/mnt/c/Music") is False


def test_on_windows_drive(wsl):
    assert hostenv.on_windows_drive("/mnt/c") is True
    assert hostenv.on_windows_drive("/mnt/c/Users/Ana/Music") is True
    assert hostenv.on_windows_drive("/media/usb stick/a") is True
    assert hostenv.on_windows_drive("/mnt/cc/Music") is False          # a prefix, not a folder
    assert hostenv.on_windows_drive("/home/soniqboom/Music") is False
    assert hostenv.on_windows_drive("/mnt/wsl/x") is False
    assert hostenv.on_windows_drive("/x/y", mounts=("/x",)) is True
    assert hostenv.on_windows_drive("/x/y", mounts=("/",)) is False     # (never everything)


# ── to_linux_path / typed_folder ─────────────────────────────────────────────

@pytest.mark.parametrize("typed, linux", [
    (r"C:\Music\A", "/mnt/c/Music/A"),
    ("C:/Music/A", "/mnt/c/Music/A"),
    (r"c:\Users\Ana\Music\\", "/mnt/c/Users/Ana/Music"),
    (r"D:\\Chip tunes\\\SID", "/mnt/d/Chip tunes/SID"),
    ("C:", "/mnt/c"),
    ("C:\\", "/mnt/c"),
    (r'"C:\Users\Ana\Music"', "/mnt/c/Users/Ana/Music"),     # Explorer's "Copy as path"
    (r"  'E:\Mods'  ", "/mnt/e/Mods"),
    (r"\\?\C:\Very\Long", "/mnt/c/Very/Long"),
    (r"C:\Music\..\Other", "/mnt/c/Music/../Other"),           # (resolved by the caller)
    (r"C:\Müsik\Ä", "/mnt/c/Müsik/Ä"),
    # not a Windows path: unchanged, byte for byte
    ("/home/soniqboom/Music", "/home/soniqboom/Music"),
    ("~/Music", "~/Music"),
    ("Music", "Music"),
    ("C:Music", "C:Music"),                                    # drive-relative: not translated
    ("smb://nas/music", "smb://nas/music"),
    ('"/home/soniqboom/Music"', "/home/soniqboom/Music"),     # (quotes dropped)
    ("  /home/x  ", "  /home/x  "),                            # (callers strip)
])
def test_to_linux_path(wsl, typed, linux):
    assert hostenv.to_linux_path(typed) == linux


@pytest.mark.parametrize("unc", [
    r"\\nas\music", r"\\nas\music\Chip", r"\\?\UNC\nas\music", "\\\\192.168.1.5\\share",
    r"\\wsl.localhost\Ubuntu\home\me",                           # another instance
    r"\\wsl$\Ubuntu\home\me",
])
def test_unc_paths_are_none(wsl, unc):
    assert hostenv.to_linux_path(unc) is None
    with pytest.raises(hostenv.NetworkPathError):
        hostenv.typed_folder(unc)


def test_this_instances_own_unc_path(wsl, monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", "SoniqBoom")
    assert hostenv.to_linux_path(r"\\wsl.localhost\SoniqBoom\home\soniqboom\Music") == \
        "/home/soniqboom/Music"
    assert hostenv.to_linux_path(r"\\wsl$\soniqboom\home\soniqboom") == "/home/soniqboom"
    assert hostenv.to_linux_path(r"\\wsl.localhost\SoniqBoom") == "/"


def test_to_linux_path_follows_the_automount_root(wsl):
    wsl(wsl_conf="[automount]\nroot = /windir/\n")
    assert hostenv.to_linux_path(r"C:\Music") == "/windir/c/Music"


def test_typed_folder_is_identity_off_wsl(plain_linux):
    for raw in (r"C:\Music", r"\\nas\music", "/home/x", '"quoted"'):
        assert hostenv.typed_folder(raw) == raw


# ── windows_music_dir ────────────────────────────────────────────────────────

def test_windows_music_dir(wsl, tmp_path, monkeypatch):
    assert hostenv.windows_music_dir() is None
    music = tmp_path / "Music"
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", str(music))
    assert hostenv.windows_music_dir() is None                    # not there (yet)
    music.mkdir()
    assert hostenv.windows_music_dir() == str(music)
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", "relative/Music")
    assert hostenv.windows_music_dir() is None
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv("SONIQBOOM_WINDOWS_MUSIC", str(tmp_path / "file"))
    assert hostenv.windows_music_dir() is None
