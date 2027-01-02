# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The update notice and the one-click upgrade (core/update_check, core/updater,
core/update_watch, core/install_inputs, api/update).  Everything in temporary
folders: no network (httpx mock transports), pip replaced by an offline
command, git on throwaway repositories."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from soniqboom import __version__, config
from soniqboom.core import install_inputs, netpolicy, update_watch, updater
from soniqboom.core import update_check as uc

HOST = "https://gh.test"


# ── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _no_service_manager(monkeypatch):
    """The suite's own process may run under launchd or systemd (a CI job):
    the one-click tests assume a server started from a terminal."""
    monkeypatch.setattr(uc, "_supervisor_cache", [None])


@pytest.fixture
def state(tmp_path, monkeypatch):
    d = tmp_path / "update-state"
    d.mkdir()
    monkeypatch.setattr(uc, "state_dir", lambda: d)
    return d


@pytest.fixture
def conf(tmp_path, monkeypatch):
    p = tmp_path / "SoniqBoom.conf"
    p.write_text("{}")
    real_update, real_load = config.update_local_conf, config.load_local_conf
    monkeypatch.setattr(config, "update_local_conf", lambda fn: real_update(fn, path=p))
    monkeypatch.setattr(config, "load_local_conf", lambda path=None: real_load(p))
    return p


def _next(version: str) -> str:
    a, b, c = uc.parse_version(version)
    return f"{a}.{b}.{c + 1}"


NEW = _next(__version__)


def _make_tree(root: Path, version: str, *, extra: "dict | None" = None) -> Path:
    """A minimal SoniqBoom source tree."""
    (root / "soniqboom" / "native" / "x").mkdir(parents=True)
    (root / "soniqboom" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (root / "soniqboom" / "native" / "x" / "build.sh").write_text("echo build\n")
    (root / "install.sh").write_text("brew install ffmpeg\n")
    (root / "Dockerfile").write_text("ARG FOO_VERSION=1\n")
    (root / "requirements.txt").write_text("")
    (root / "SoniqBoom.conf").write_text('{"shipped": true}\n')
    (root / "plugins").mkdir()
    (root / "plugins" / "README.md").write_text("release readme\n")
    for rel, text in (extra or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def _zip_of(tree: Path, version: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for p in sorted(tree.rglob("*")):
            arc = f"soniqboom-{version}/{p.relative_to(tree).as_posix()}"
            if p.is_dir():
                zf.writestr(arc + "/", "")
            else:
                info = zipfile.ZipInfo(arc)
                info.external_attr = (0o100755 if p.suffix == ".sh" else 0o100644) << 16
                zf.writestr(info, p.read_bytes())
    return buf.getvalue()


@pytest.fixture
def release_host(monkeypatch):
    """A fake GitHub release host: ``files[path] = bytes``; records requests."""
    files: dict[str, bytes] = {}
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = files.get(req.url.path)
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client",
                        lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(updater, "RELEASE_HOST", HOST)
    monkeypatch.setattr(netpolicy, "blocked", lambda target=None: False)
    return files, seen


def _publish(files: dict, version: str, data: bytes, sha: "str | None" = "ok") -> None:
    base = f"/{uc.REPO}/releases/download/v{version}/soniqboom-{version}.zip"
    files[base] = data
    if sha == "ok":
        files[base + ".sha256"] = f"{hashlib.sha256(data).hexdigest()}  soniqboom-{version}.zip\n".encode()
    elif sha:
        files[base + ".sha256"] = sha.encode()


# ── versions, scheduling, the check ─────────────────────────────────────────

def test_version_compare():
    assert uc.parse_version("v2.3.10") == (2, 3, 10)
    assert uc.parse_version("2.3.4-rc1") is None and uc.parse_version(None) is None
    assert uc.is_newer("2.3.10", "2.3.9") and uc.is_newer("v3.0.0", "2.99.99")
    assert not uc.is_newer("2.3.4", "2.3.4") and not uc.is_newer("2.3.3", "2.3.4")
    assert not uc.is_newer("garbage", "2.3.4")


def test_check_is_due_once_a_day_only_when_on_and_online():
    now = 1_000_000.0
    assert uc.due({}, now, enabled=True, offline=False)
    assert not uc.due({"last_check": now - 3600}, now, enabled=True, offline=False)
    assert uc.due({"last_check": now - uc.CHECK_INTERVAL_S}, now, enabled=True, offline=False)
    assert not uc.due({}, now, enabled=False, offline=False)
    assert not uc.due({}, now, enabled=True, offline=True)
    assert uc.due({"last_check": now + 7200}, now, enabled=True, offline=False)   # clock set back


def _api(monkeypatch, payload, status=200):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(status, json=payload)
    monkeypatch.setattr(netpolicy, "blocked", lambda target=None: False)
    return httpx.MockTransport(handler), seen


@pytest.mark.asyncio
async def test_check_records_the_latest_release(state, monkeypatch):
    tr, seen = _api(monkeypatch, {"tag_name": f"v{NEW}", "draft": False, "prerelease": False,
                                  "html_url": f"https://github.com/SFCyris/SoniqBoom/releases/tag/v{NEW}",
                                  "published_at": "2026-12-01T00:00:00Z",
                                  "assets": [{"name": f"soniqboom-{NEW}.zip"}]})
    st = await uc.check_now(transport=tr)
    assert len(seen) == 1 and str(seen[0].url) == uc.API_LATEST
    assert seen[0].headers["user-agent"] == f"SoniqBoom/{__version__}"
    assert st["latest"]["version"] == NEW and st["last_error"] is None
    assert uc.available(uc.load_state())["version"] == NEW          # (saved)
    # an older / equal release is not "available"
    tr2, _ = _api(monkeypatch, {"tag_name": f"v{__version__}"})
    assert uc.available(await uc.check_now(transport=tr2)) is None


@pytest.mark.asyncio
async def test_check_refuses_pre_releases_and_keeps_the_error(state, monkeypatch):
    tr, _ = _api(monkeypatch, {"tag_name": f"v{NEW}", "prerelease": True})
    st = await uc.check_now(transport=tr)
    assert st.get("latest") is None and "no version tag" in st["last_error"]


@pytest.mark.asyncio
async def test_offline_mode_sends_nothing(state, monkeypatch):
    seen = []
    tr = httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(200, json={}))
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "1")
    st = await uc.check_now(transport=tr)
    assert seen == [] and "Offline" in st["last_error"]


def test_check_setting_defaults_on(conf):
    assert uc.check_enabled() is True
    uc.set_check_enabled(False)
    assert uc.check_enabled() is False and json.loads(conf.read_text())["update_check"] is False


# ── install type and steps ──────────────────────────────────────────────────

def test_install_type(tmp_path, monkeypatch):
    monkeypatch.delenv("SONIQBOOM_INSTALL_TYPE", raising=False)
    monkeypatch.setattr(uc, "_in_container", lambda: False)
    from soniqboom.api import admin
    monkeypatch.setattr(admin, "_detect_app_bundle", lambda: None)
    assert uc.install_type(tmp_path) == "zip"
    (tmp_path / ".git").mkdir()
    assert uc.install_type(tmp_path) == "git"
    monkeypatch.setattr(admin, "_detect_app_bundle", lambda: Path("/Applications/SoniqBoom.app"))
    assert uc.install_type(tmp_path) == "app"
    monkeypatch.setattr(uc, "_in_container", lambda: True)
    assert uc.install_type(tmp_path) == "docker"
    monkeypatch.setenv("SONIQBOOM_INSTALL_TYPE", "docker-prebuilt")
    assert uc.install_type(tmp_path) == "docker-prebuilt"


def test_update_steps_follow_deploy_md(tmp_path):
    zip_steps = uc.update_steps("zip", "9.9.9", tmp_path)[0]["commands"]
    assert "soniqboom-latest.zip" in zip_steps and "bash install.sh" in zip_steps
    pre = "\n".join(s["commands"] for s in uc.update_steps("docker-prebuilt", "9.9.9"))
    assert "docker compose pull\ndocker compose up -d" in pre
    src = "\n".join(s["commands"] for s in uc.update_steps("docker-source", "9.9.9"))
    assert "docker compose up -d --build" in src and "docker compose pull" not in src
    assert "releases/tag/v9.9.9" in uc.update_steps("app", "9.9.9")[0]["commands"]
    assert uc.one_click_kind("zip") == "native" and uc.one_click_kind("docker-prebuilt") == "watchtower"
    assert uc.one_click_kind("docker-source") is None and uc.one_click_kind("docker") is None
    assert uc.one_click_kind("app") is None


# ── download + checksum ─────────────────────────────────────────────────────

def test_checksum_missing_is_refused(tmp_path, release_host):
    files, _ = release_host
    _publish(files, NEW, b"zipdata", sha=None)
    with pytest.raises(updater.UpdateError, match="no checksum file"):
        updater.fetch_verified_zip(NEW, tmp_path / "dl")
    assert not (tmp_path / "dl" / f"soniqboom-{NEW}.zip").exists()


def test_checksum_mismatch_is_refused_and_the_download_removed(tmp_path, release_host):
    files, _ = release_host
    _publish(files, NEW, b"zipdata", sha=("0" * 64) + f"  soniqboom-{NEW}.zip\n")
    with pytest.raises(updater.UpdateError, match="doesn't match"):
        updater.fetch_verified_zip(NEW, tmp_path / "dl")
    assert not (tmp_path / "dl" / f"soniqboom-{NEW}.zip").exists()


def test_checksum_match_downloads_from_the_fixed_release_url(tmp_path, release_host):
    files, seen = release_host
    _publish(files, NEW, b"zipdata")
    p = updater.fetch_verified_zip(NEW, tmp_path / "dl")
    assert p.read_bytes() == b"zipdata"
    assert {str(r.url) for r in seen} == {
        f"{HOST}/SFCyris/SoniqBoom/releases/download/v{NEW}/soniqboom-{NEW}.zip.sha256",
        f"{HOST}/SFCyris/SoniqBoom/releases/download/v{NEW}/soniqboom-{NEW}.zip"}
    assert all(r.headers["user-agent"].startswith("SoniqBoom/") for r in seen)


def test_offline_mode_refuses_the_download(monkeypatch):
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "1")
    monkeypatch.setattr(updater, "ALLOW_LOOPBACK_HTTP", True)       # (the tests' fake host)
    assert not updater._allowed_url("https://github.com/SFCyris/SoniqBoom/releases/x.zip")
    assert updater._allowed_url("http://127.0.0.1:8123/x")       # (loopback stays allowed)
    with pytest.raises(updater.UpdateError, match="refused"):
        updater.fetch_text("https://github.com/SFCyris/SoniqBoom/releases/x.sha256")


def test_parse_sha256_and_plain_http_refused(monkeypatch):
    monkeypatch.setattr(netpolicy, "blocked", lambda target=None: False)
    h = "a" * 64
    assert updater.parse_sha256(f"{h}  soniqboom-1.zip\n", "soniqboom-1.zip") == h
    assert updater.parse_sha256(f"{h}\n", "soniqboom-1.zip") == h
    with pytest.raises(updater.UpdateError):
        updater.parse_sha256(f"{h}  other.zip", "soniqboom-1.zip")
    with pytest.raises(updater.UpdateError):
        updater.parse_sha256("not a hash", "x")
    assert not updater._allowed_url("http://github.com/x")
    assert updater._allowed_url("https://github.com/x")
    assert not updater._allowed_url("http://127.0.0.1:8123/x")    # (plain http: never in production)
    monkeypatch.setattr(updater, "ALLOW_LOOPBACK_HTTP", True)
    assert updater._allowed_url("http://127.0.0.1:8123/x") and not updater._allowed_url("http://10.0.0.5/x")


# ── unpack, carry-over, swap ────────────────────────────────────────────────

def test_unpack_refuses_unsafe_archives(tmp_path):
    def mk(entries):
        p = tmp_path / f"z{len(list(tmp_path.iterdir()))}.zip"
        with zipfile.ZipFile(p, "w") as zf:
            for name, data, mode in entries:
                info = zipfile.ZipInfo(name)
                info.external_attr = mode << 16
                zf.writestr(info, data)
        return p
    init = ("soniqboom-1.0.0/soniqboom/__init__.py", '__version__ = "1.0.0"\n', 0o100644)
    with pytest.raises(updater.UpdateError, match="unsafe"):
        updater.unpack(mk([init, ("soniqboom-1.0.0/../evil", "x", 0o100644)]), tmp_path / "s", "1.0.0")
    with pytest.raises(updater.UpdateError, match="link"):
        updater.unpack(mk([init, ("soniqboom-1.0.0/l", "/etc/passwd", 0o120777)]), tmp_path / "s", "1.0.0")
    with pytest.raises(updater.UpdateError, match="holds version 1.0.0"):
        updater.unpack(mk([init]), tmp_path / "s", "1.0.1")
    updater.unpack(mk([init, ("soniqboom-1.0.0/run.sh", "#!/bin/sh\n", 0o100755)]), tmp_path / "s", "1.0.0")
    assert os.access(tmp_path / "s" / "run.sh", os.X_OK)


def _install(tmp_path, version=__version__) -> Path:
    inst = _make_tree(tmp_path / "SoniqBoom", version)
    venv = inst / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    (inst / ".venv" / "lib.txt").write_text("old packages\n")
    (inst / "soundfonts").mkdir()
    (inst / "soundfonts" / "Mine.sf2").write_bytes(b"sf2")
    (inst / "plugins" / "myplugin.py").write_text("# mine\n")
    (inst / "SoniqBoom.conf").write_text('{"local": true}\n')
    (inst / "music").symlink_to(tmp_path)
    (inst / "soniqboom.egg-info").mkdir()
    return inst


def test_carry_over_keeps_local_files(tmp_path):
    inst = _install(tmp_path)
    staging = _make_tree(tmp_path / "staging", NEW)
    carried = updater.carry_over(inst, staging)
    assert (staging / ".venv" / "lib.txt").read_text() == "old packages\n"
    assert (staging / ".venv" / "bin" / "python").is_symlink()
    assert os.stat(staging / "soundfonts" / "Mine.sf2").st_ino == os.stat(inst / "soundfonts" / "Mine.sf2").st_ino
    assert (staging / "plugins" / "myplugin.py").exists()
    assert (staging / "plugins" / "README.md").read_text() == "release readme\n"   # release's own
    assert json.loads((staging / "SoniqBoom.conf").read_text()) == {"local": True}
    assert (staging / "music").is_symlink()
    assert not (staging / "soniqboom.egg-info").exists()
    assert set(carried) >= {".venv", "soundfonts/", "plugins/", "SoniqBoom.conf", "music"}


def test_carry_over_needs_a_venv(tmp_path):
    inst = _make_tree(tmp_path / "SoniqBoom", __version__)
    with pytest.raises(updater.UpdateError, match="install.sh"):
        updater.carry_over(inst, _make_tree(tmp_path / "staging", NEW))


def test_swap_and_unswap(tmp_path):
    inst = _make_tree(tmp_path / "SoniqBoom", "1.0.0")
    staging = _make_tree(tmp_path / "SoniqBoom.staging", "1.0.1")
    prev = updater.swap(inst, staging)
    assert updater.tree_version(inst) == "1.0.1" and updater.tree_version(prev) == "1.0.0"
    assert not staging.exists()
    updater.unswap(inst, prev)
    assert updater.tree_version(inst) == "1.0.0"
    assert updater.tree_version(tmp_path / "SoniqBoom.failed") == "1.0.1"


PIP_CALLS: list = []


def _zip_run(tmp_path, monkeypatch, release_host, pip_exit=0, fail_phase="requirements",
             start_watch=None):
    files, _ = release_host
    inst = _install(tmp_path)
    _publish(files, NEW, _zip_of(_make_tree(tmp_path / "rel", NEW), NEW))
    PIP_CALLS.clear()

    def pip(py, tree, phase):
        PIP_CALLS.append((str(py), str(tree), phase, updater.tree_version(inst)))
        code = pip_exit if phase == fail_phase else 0
        return [[sys.executable, "-c", f"import sys; sys.exit({code})"]]
    monkeypatch.setattr(updater, "PIP_COMMANDS", pip)
    starts = []
    monkeypatch.setattr(updater, "_start_watch", start_watch or (lambda p: starts.append(p)))
    monkeypatch.setattr(updater, "check_own_venv", lambda install: None)
    restarts = []
    res = updater.run(NEW, kind="zip", install=inst, restart=lambda lp: restarts.append(lp))
    return inst, res, starts, restarts


def test_zip_upgrade_stages_swaps_and_restarts(tmp_path, monkeypatch, state, release_host):
    inst, res, starts, restarts = _zip_run(tmp_path, monkeypatch, release_host)
    assert res.get("error") is None, res
    assert updater.tree_version(inst) == NEW
    assert updater.tree_version(Path(str(inst) + ".previous")) == __version__
    assert (inst / "soundfonts" / "Mine.sf2").exists() and (inst / ".venv").is_dir()
    assert not Path(str(inst) + ".staging").exists()
    assert restarts == [None] and len(starts) == 1
    p = starts[0]
    assert (p["from"], p["to"], p["kind"], p["pid"]) == (__version__, NEW, "zip", os.getpid())
    assert p["previous"] == str(inst) + ".previous"
    assert p["needs_install"] is False          # (the same install inputs)
    # pip -r ran in the staged venv while the old version was still in place;
    # only the editable install ran after the swap
    staging = str(inst) + ".staging"
    assert [c[2] for c in PIP_CALLS] == ["requirements", "editable"]
    assert PIP_CALLS[0][0] == f"{staging}/.venv/bin/python" and PIP_CALLS[0][3] == __version__
    assert PIP_CALLS[1][0] == f"{inst}/.venv/bin/python" and PIP_CALLS[1][3] == NEW
    assert p["deadline_s"] == updater.HEALTH_DEADLINE_S and p["booted"].endswith("booted.json")


def test_zip_upgrade_records_the_install_path_as_working_folder(tmp_path, monkeypatch, state,
                                                                 release_host):
    files, _ = release_host
    inst = _install(tmp_path)
    _publish(files, NEW, _zip_of(_make_tree(tmp_path / "rel", NEW), NEW))
    monkeypatch.setattr(updater, "PIP_COMMANDS", lambda py, tree, ph: [[sys.executable, "-c", "pass"]])
    starts = []
    monkeypatch.setattr(updater, "_start_watch", lambda p: starts.append(p))
    monkeypatch.setattr(updater, "check_own_venv", lambda install: None)
    monkeypatch.chdir(inst)            # (bash run.sh from inside the install folder)
    res = updater.run(NEW, kind="zip", install=inst, restart=lambda lp: None)
    assert res.get("error") is None, res
    assert os.path.realpath(starts[0]["cwd"]) == os.path.realpath(inst)
    # the restart lands in the new version's folder, not in <install>.previous
    assert os.path.realpath(os.getcwd()) == os.path.realpath(inst)
    assert updater.tree_version(Path(os.getcwd())) == NEW


def test_failure_after_the_swap_puts_the_previous_version_back(tmp_path, monkeypatch, state,
                                                               release_host):
    def boom(p):
        (state / "pending.json").write_text(json.dumps(p))
        raise updater.UpdateError("the health watch couldn't be started")
    inst, res, starts, restarts = _zip_run(tmp_path, monkeypatch, release_host, start_watch=boom)
    assert "health watch" in res["error"] and res["running"] is False
    assert updater.tree_version(inst) == __version__
    assert (inst / ".venv" / "lib.txt").exists() and restarts == []
    assert not (state / "pending.json").exists()


def test_scripts_pip_wrote_in_the_staged_venv_get_the_install_path(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "tool").write_text("#!/x/inst.staging/.venv/bin/python\nimport x\nimport y\n# /x/inst.staging/.venv/ kept (past the head)\n")
    (b / "spaced").write_text("#!/bin/sh\n" + "'" * 3 + "exec' \"/x/inst.staging/.venv/bin/python\" \"$0\" \"$@\"\n' " + "'" * 3 + "\n")
    (b / "other").write_text("#!/x/inst/.venv/bin/python\n")
    n = updater.fix_scripts(b, "/x/inst.staging/.venv/", "/x/inst/.venv/")
    assert n == 2
    assert (b / "tool").read_text() == "#!/x/inst/.venv/bin/python\nimport x\nimport y\n# /x/inst.staging/.venv/ kept (past the head)\n"
    assert '"/x/inst/.venv/bin/python"' in (b / "spaced").read_text()
    assert (b / "other").read_text() == "#!/x/inst/.venv/bin/python\n"


def test_zip_upgrade_pip_failure_swaps_back(tmp_path, monkeypatch, state, release_host):
    inst, res, starts, restarts = _zip_run(tmp_path, monkeypatch, release_host, pip_exit=3)
    assert "pip failed" in res["error"] and res["running"] is False
    assert updater.tree_version(inst) == __version__
    assert (inst / ".venv" / "lib.txt").exists()
    assert not Path(str(inst) + ".previous").exists()       # (never swapped)
    assert not Path(str(inst) + ".staging").exists()
    assert restarts == [] and starts == []
    # the editable install (after the swap) failing: swapped back
    shutil.rmtree(inst)
    shutil.rmtree(tmp_path / "rel")
    inst, res, starts, restarts = _zip_run(tmp_path, monkeypatch, release_host, pip_exit=3,
                                           fail_phase="editable")
    assert "pip failed" in res["error"]
    assert updater.tree_version(inst) == __version__
    assert updater.tree_version(Path(str(inst) + ".failed")) == NEW
    assert restarts == [] and starts == []


def test_cross_device_folder_in_the_install_is_refused(tmp_path, monkeypatch):
    inst = _install(tmp_path)
    (inst / "bigmount").mkdir()
    real_stat = Path.stat

    def fake_stat(self, *a, **kw):
        st = real_stat(self, *a, **kw)
        if self.name == "bigmount":
            vals = list(st)
            vals[2] = st.st_dev + 1
            return os.stat_result(vals)
        return st
    monkeypatch.setattr(Path, "stat", fake_stat)
    staging = _make_tree(tmp_path / "staging", NEW)
    with pytest.raises(updater.UpdateError, match="another disk"):
        updater.carry_over(inst, staging)
    assert not (staging / ".venv").exists()                  # (refused before copying)


def test_refused_under_systemd(state, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "abc")
    monkeypatch.setattr(uc, "_supervisor_cache", [])         # (looked up once per process)
    with pytest.raises(updater.UpdateError, match="systemd"):
        updater.check_can_start(NEW, "zip")


def test_needs_install_when_native_inputs_change(tmp_path):
    old = _make_tree(tmp_path / "old", "1.0.0")
    new = _make_tree(tmp_path / "new", "1.0.1")
    venv = tmp_path / "venv"
    venv.mkdir()
    assert not updater.needs_install(new, venv, old)                 # no stamp: the old tree
    (new / "soniqboom" / "native" / "x" / "build.sh").write_text("echo build v2\n")
    assert updater.needs_install(new, venv, old)
    (venv / install_inputs.STAMP_NAME).write_text(install_inputs.digest(new) + "\n")
    assert not updater.needs_install(new, venv, old)                 # install.sh already ran for it
    (new / "install.sh").write_text("brew install ffmpeg\nbrew install newthing\n")
    assert updater.needs_install(new, venv, old)
    # comments, blank lines, white space and build outputs don't count
    d = install_inputs.digest(new)
    (new / "install.sh").write_text("brew install ffmpeg\n  # a comment\n\nbrew   install newthing\n")
    (new / "soniqboom" / "native" / "x" / "x.o").write_bytes(b"obj")
    assert install_inputs.digest(new) == d


@pytest.mark.parametrize("before,after", [
    ('SIDCLI_VER="3.2.3"\n', 'SIDCLI_VER="3.2.4"\n'),                         # a pin
    ("apt-get install -y \\\n    libfoo \\\n    libbar\n",
     "apt-get install -y \\\n    libfoo \\\n    libbar libnew\n"),              # a continued list
    ('ZXTUNE_REV="r1"\n', 'ZXTUNE_REV="r2"\n'),
    ("curl -fsSL https://x/uade-3.0.1.tar.bz2\n", "curl -fsSL https://x/uade-3.0.2.tar.bz2\n"),
])
def test_any_install_sh_change_asks_for_install_sh(tmp_path, before, after):
    t = _make_tree(tmp_path / "t", "1.0.0")
    (t / "install.sh").write_text(before)
    d = install_inputs.digest(t)
    (t / "install.sh").write_text(after)
    assert install_inputs.digest(t) != d


# ── git installs ────────────────────────────────────────────────────────────

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    r = _make_tree(tmp_path / "clone", "1.0.0")
    _git(r, "init", "-q", "-b", "main")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "1.0.0")
    _git(r, "tag", "v1.0.0")
    return r


def test_git_dirty_tree_refused(repo):
    (repo / "install.sh").write_text("changed\n")
    with pytest.raises(updater.UpdateError, match="local changes"):
        updater.git_preflight(repo)
    _git(repo, "checkout", "--", "install.sh")
    (repo / "untracked.txt").write_text("x")                   # untracked files are fine
    assert updater.git_preflight(repo) == "main"


def test_git_non_release_branch_refused(repo):
    _git(repo, "checkout", "-q", "-b", "my-feature")
    with pytest.raises(updater.UpdateError, match="my-feature"):
        updater.git_preflight(repo)
    _git(repo, "checkout", "-q", "v1.0.0")                       # detached at a release tag
    assert len(updater.git_preflight(repo)) == 40
    (repo / "x").write_text("x")
    _git(repo, "add", "x")
    _git(repo, "commit", "-q", "-m", "not a release")
    with pytest.raises(updater.UpdateError, match="no release tag"):
        updater.git_preflight(repo)


def test_git_upgrade_checks_out_the_tag_and_rolls_back_on_pip_failure(tmp_path, repo, monkeypatch, state):
    origin = tmp_path / "origin"
    shutil.copytree(repo, origin)
    (origin / "soniqboom" / "__init__.py").write_text(f'__version__ = "{NEW}"\n')
    _git(origin, "commit", "-q", "-am", NEW)
    _git(origin, "tag", f"v{NEW}")
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text(".venv*\n")
    monkeypatch.setattr(updater, "GIT_URL", str(origin))
    monkeypatch.setattr(updater, "check_own_venv", lambda install: None)
    monkeypatch.setattr(updater, "_start_watch", lambda p: None)
    (repo / ".venv" / "mark.txt").write_text("old venv\n")
    calls = []

    def pip_failing(phase):
        def f(py, tree, ph):
            calls.append((str(py), ph, updater.tree_version(repo)))
            return [[sys.executable, "-c", "raise SystemExit(4)" if ph == phase else "pass"]]
        return f
    # pip -r fails (in .venv.next, before anything changed): nothing changes
    monkeypatch.setattr(updater, "PIP_COMMANDS", pip_failing("requirements"))
    res = updater.run(NEW, kind="git", install=repo, restart=lambda lp: None)
    assert "pip failed" in res["error"]
    assert calls[0][0] == str(repo / ".venv.next" / "bin" / "python") and calls[0][2] == "1.0.0"
    assert updater.tree_version(repo) == "1.0.0" and _git(repo, "symbolic-ref", "--short", "HEAD").strip() == "main"
    assert (repo / ".venv" / "mark.txt").exists()
    assert not (repo / ".venv.next").exists() and not (repo / ".venv.previous").exists()
    # the editable install fails after the checkout: the previous commit and .venv come back
    monkeypatch.setattr(updater, "PIP_COMMANDS", pip_failing("editable"))
    res = updater.run(NEW, kind="git", install=repo, restart=lambda lp: None)
    assert "pip failed" in res["error"]
    assert updater.tree_version(repo) == "1.0.0" and _git(repo, "symbolic-ref", "--short", "HEAD").strip() == "main"
    assert (repo / ".venv" / "mark.txt").exists() and not (repo / ".venv.previous").exists()
    # pip works: the tag is checked out, the previous .venv kept as .venv.previous
    monkeypatch.setattr(updater, "PIP_COMMANDS", lambda py, tree, ph: [[sys.executable, "-c", "pass"]])
    seen = []
    monkeypatch.setattr(updater, "_start_watch", lambda p: seen.append(p))
    res = updater.run(NEW, kind="git", install=repo, restart=lambda lp: None)
    assert res.get("error") is None, res
    assert updater.tree_version(repo) == NEW
    assert (repo / ".venv.previous" / "mark.txt").exists() and (repo / ".venv" / "mark.txt").exists()
    assert not (repo / ".venv.next").exists()
    assert seen[0]["git_prev_ref"] == "main"
    # the watch's rollback of a git install: the branch and the venv back
    update_watch.restore(seen[0])
    assert updater.tree_version(repo) == "1.0.0" and _git(repo, "symbolic-ref", "--short", "HEAD").strip() == "main"
    assert not (repo / ".venv.previous").exists() and (repo / ".venv.failed").is_dir()


# ── one at a time ───────────────────────────────────────────────────────────

def test_one_run_at_a_time(tmp_path, state):
    assert updater._lock.acquire(blocking=False)
    try:
        with pytest.raises(updater.UpdateError, match="already running"):
            updater.run(NEW, kind="zip", install=tmp_path)
    finally:
        updater._lock.release()
    other = updater._FileLock(state / "run.lock")          # another process's lock
    other_fd = os.open(state / "run.lock", os.O_RDWR | os.O_CREAT)
    import fcntl
    fcntl.flock(other_fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(updater.UpdateError, match="already running"):
            updater.run(NEW, kind="zip", install=tmp_path)
    finally:
        os.close(other_fd)
    del other


def test_refused_when_the_server_runs_from_another_venv(tmp_path, state):
    inst = _install(tmp_path)              # (its .venv isn't this test's interpreter)
    with pytest.raises(updater.UpdateError, match="doesn't run from"):
        updater.check_own_venv(inst)
    with pytest.raises(updater.UpdateError, match="doesn't run from"):
        updater.run(NEW, kind="zip", install=inst)
    assert updater.tree_version(inst) == __version__ and not updater.is_running()


def test_refused_while_the_last_upgrade_is_being_checked(state):
    (state / "pending.json").write_text(json.dumps({"started": time.time() - 30, "deadline_s": 300}))
    with pytest.raises(updater.UpdateError, match="still being checked"):
        updater.check_can_start(NEW, "zip")
    with pytest.raises(updater.UpdateError, match="can't be upgraded"):
        updater.check_can_start(NEW, "docker")
    with pytest.raises(updater.UpdateError, match="isn't newer"):
        updater.check_can_start(__version__, "zip")
    # a record older than its own watch window (watch + rollback) no longer blocks
    (state / "pending.json").write_text(json.dumps({"started": time.time() - 1000, "deadline_s": 300,
                                                    "rollback_deadline_s": 300}))
    updater.check_can_start(NEW, "zip")
    # a release converting the database gets a longer window
    (state / "pending.json").write_text(json.dumps({"started": time.time() - 1000, "deadline_s": 1200,
                                                    "rollback_deadline_s": 300}))
    with pytest.raises(updater.UpdateError, match="still being checked"):
        updater.check_can_start(NEW, "zip")


# ── the health watch: success and rollback ──────────────────────────────────

def _pending(tmp_path, inst, **kw):
    prev = Path(str(inst) + ".previous")
    p = {"kind": "zip", "from": "1.0.0", "to": "1.0.1", "install": str(inst),
         "previous": str(prev), "failed": str(inst) + ".failed", "pid": None,
         "argv": [sys.executable, "-c", "pass"], "cwd": str(tmp_path),
         "health_url": "http://127.0.0.1:9/api/health", "deadline_s": 1, "poll_s": 0.05,
         "result": str(tmp_path / "result.json"), "pidfile": None, **kw}
    path = tmp_path / "pending.json"
    path.write_text(json.dumps(p))
    return path


def test_watch_success_keeps_the_new_version(tmp_path, monkeypatch):
    inst = _make_tree(tmp_path / "SoniqBoom", "1.0.1")
    _make_tree(tmp_path / "SoniqBoom.previous", "1.0.0")
    monkeypatch.setattr(update_watch, "health", lambda url, timeout=3.0: {"status": "ok", "version": "1.0.1"})
    res = update_watch.watch(_pending(tmp_path, inst))
    assert res["status"] == "ok" and updater.tree_version(inst) == "1.0.1"
    assert json.loads((tmp_path / "result.json").read_text())["status"] == "ok"
    assert not (tmp_path / "pending.json").exists()


def test_watch_rolls_back_an_unhealthy_release(tmp_path, monkeypatch):
    inst = _make_tree(tmp_path / "SoniqBoom", "1.0.1")
    _make_tree(tmp_path / "SoniqBoom.previous", "1.0.0")
    answers = {"n": 0}
    relaunched = []

    def health(url, timeout=3.0):
        # the new version never answers; after the relaunch the old one does
        return {"status": "ok", "version": "1.0.0"} if relaunched else None
    monkeypatch.setattr(update_watch, "health", health)
    monkeypatch.setattr(update_watch, "relaunch", lambda p: relaunched.append(p) or 4242)
    monkeypatch.setattr(update_watch.time, "sleep", lambda s: None)
    res = update_watch.watch(_pending(tmp_path, inst))
    assert res["status"] == "rolled_back" and res["back"] is True, res
    assert "didn't answer" in res["reason"]
    assert updater.tree_version(inst) == "1.0.0"
    assert updater.tree_version(tmp_path / "SoniqBoom.failed") == "1.0.1"
    assert len(relaunched) == 1 and answers["n"] == 0


def test_watch_rolls_back_at_once_when_the_process_ended(tmp_path, monkeypatch):
    inst = _make_tree(tmp_path / "SoniqBoom", "1.0.1")
    _make_tree(tmp_path / "SoniqBoom.previous", "1.0.0")
    monkeypatch.setattr(update_watch, "health", lambda url, timeout=3.0: None)
    t0 = time.monotonic()
    ok, why = update_watch.wait_healthy("http://127.0.0.1:9/", "1.0.1", 60, 999_999_999,
                                        poll_s=0.01, dead_grace_s=0.05)
    assert not ok and "ended" in why and time.monotonic() - t0 < 5
    # the whole watch: a pid that ended → rolled back well before the deadline
    relaunched = []
    monkeypatch.setattr(update_watch, "relaunch", lambda p: relaunched.append(p) or 4242)
    monkeypatch.setattr(update_watch, "_port_free", lambda url: True)
    real_wait = update_watch.wait_healthy
    monkeypatch.setattr(update_watch, "wait_healthy",
                        lambda *a, **kw: real_wait(*a, **{**kw, "dead_grace_s": 0.05}))
    monkeypatch.setattr(update_watch.time, "sleep", lambda s: None)
    t0 = time.monotonic()
    res = update_watch.watch(_pending(tmp_path, inst, pid=999_999_999, deadline_s=60,
                                      rollback_deadline_s=0.2))
    assert res["status"] == "rolled_back" and "ended" in res["reason"]
    assert updater.tree_version(inst) == "1.0.0" and len(relaunched) == 1
    assert time.monotonic() - t0 < 30


def test_watch_wrong_version_is_unhealthy(tmp_path):
    assert not update_watch.healthy_as({"status": "ok", "version": "1.0.0"}, "1.0.1")
    assert update_watch.healthy_as({"status": "ok", "version": "1.0.1"}, "1.0.1")
    assert not update_watch.healthy_as(None, "1.0.1")
    # no version in the answer (a LAN-bound server): only the start mark counts
    anon = {"status": "ok", "version": None}
    mark = tmp_path / "booted.json"
    assert not update_watch.healthy_as(anon, "1.0.1")
    assert not update_watch.healthy_as(anon, "1.0.1", (str(mark), 100.0))          # no mark yet
    mark.write_text(json.dumps({"version": "1.0.0", "time": 200.0}))
    assert not update_watch.healthy_as(anon, "1.0.1", (str(mark), 100.0))          # the old one
    mark.write_text(json.dumps({"version": "1.0.1", "time": 50.0}))
    assert not update_watch.healthy_as(anon, "1.0.1", (str(mark), 100.0))          # stale
    mark.write_text(json.dumps({"version": "1.0.1", "time": 200.0}))
    assert update_watch.healthy_as(anon, "1.0.1", (str(mark), 100.0))


def test_note_boot_writes_the_mark_only_while_an_upgrade_is_checked(state):
    uc.note_boot()
    assert not (state / uc.BOOTED_NAME).exists()
    (state / "pending.json").write_text("{}")
    uc.note_boot()
    m = json.loads((state / uc.BOOTED_NAME).read_text())
    assert m["version"] == __version__ and m["pid"] == os.getpid() and m["time"] > time.time() - 60


def test_watch_relaunches_in_the_install_when_the_working_folder_is_gone(tmp_path):
    inst = _make_tree(tmp_path / "SoniqBoom", "1.0.0")
    out = tmp_path / "cwd.txt"
    p = {"install": str(inst), "cwd": str(tmp_path / "SoniqBoom.previous"), "pid": None,
         "argv": [sys.executable, "-c", f"import os; open({str(out)!r}, 'w').write(os.getcwd())"]}
    pid = update_watch.relaunch(p)
    for _ in range(200):
        if out.exists() and out.read_text():
            break
        time.sleep(0.05)
    assert pid > 0 and os.path.realpath(out.read_text()) == os.path.realpath(inst)


def test_watch_stop_leaves_a_reused_pid_alone():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        update_watch._stop(proc.pid)              # (no SoniqBoom in its command line)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


# ── Watchtower ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_watchtower_call_shape():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(202 if req.headers.get("authorization") == "Bearer s3cret-token" else 401)
    tr = httpx.MockTransport(handler)
    res = await updater.trigger_watchtower("http://watchtower:8080/", "s3cret-token", transport=tr)
    assert res == {"ok": True, "status": 202}
    r = seen[0]
    assert r.method == "POST" and r.url.path == "/v1/update" and r.url.host == "watchtower"
    assert dict(r.url.params) == {"image": "ghcr.io/sfcyris/soniqboom", "async": "true"}
    with pytest.raises(updater.UpdateError, match="refused the API token"):
        await updater.trigger_watchtower("http://watchtower:8080", "wrong", transport=tr)
    with pytest.raises(updater.UpdateError, match="Set the Watchtower URL"):
        await updater.trigger_watchtower("ftp://x", "t", transport=tr)


# ── API: admin only, CSRF, settings ─────────────────────────────────────────

SELF = "http://127.0.0.1:8471"


@pytest.fixture
def api(tmp_data_dir, monkeypatch, conf, state):
    from soniqboom import main
    from soniqboom.core import users as users_mod
    from soniqboom.core.users import UserStore
    st = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", st)
    adm = st.create("admin", "Old-pass-123!", "admin")
    usr = st.create("listener", "Old-pass-123!", "readonly")

    def client(user):
        c = TestClient(main.app, base_url=SELF)
        c.cookies.set("sb_session", st.issue_session(user.id)[0])
        return c
    return client(adm), client(usr)


def test_api_is_admin_only(api):
    admin_c, user_c = api
    assert user_c.get("/api/admin/update").status_code == 403
    assert user_c.post("/api/admin/update/skip", json={"version": NEW}).status_code == 403
    r = admin_c.get("/api/admin/update")
    assert r.status_code == 200 and r.json()["version"] == __version__
    assert r.json()["check_enabled"] is True


def test_api_refuses_a_foreign_origin(api):
    admin_c, _ = api
    r = admin_c.post("/api/admin/update/skip", json={"version": NEW},
                     headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    r = admin_c.post("/api/admin/update/upgrade", json={"version": NEW},
                     headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    r = admin_c.post("/api/admin/update/skip", json={"version": NEW}, headers={"origin": SELF})
    assert r.status_code == 200 and r.json()["skipped"] == NEW


def test_api_settings_keep_the_token_encrypted(api, conf):
    admin_c, _ = api
    r = admin_c.put("/api/admin/update/settings",
                    json={"check": False, "watchtower_url": "http://watchtower:8080",
                          "watchtower_token": "tok-abcdef123456"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["check_enabled"] is False and j["watchtower"] == {
        "url": "http://watchtower:8080", "token_set": True, "ends_with": "3456"}
    assert "tok-abcdef123456" not in r.text and "tok-abcdef123456" not in conf.read_text()
    assert admin_c.put("/api/admin/update/settings", json={"watchtower_url": "file:///x"}).status_code == 400


def test_api_upgrade_needs_a_known_newer_release(api, monkeypatch):
    admin_c, _ = api
    monkeypatch.setattr(netpolicy, "offline", lambda: False)
    r = admin_c.post("/api/admin/update/upgrade", json={"version": NEW})
    assert r.status_code == 409 and "check for updates" in r.json()["detail"]
    uc.save_state({"latest": {"version": NEW}})
    r = admin_c.post("/api/admin/update/upgrade", json={"version": "99.0.0"})
    assert r.status_code == 409


def test_api_watchtower_only_in_docker(api, monkeypatch):
    admin_c, _ = api
    for kind in ("zip", "docker-source", "docker"):
        monkeypatch.setattr(uc, "install_type", lambda root=None, k=kind: k)
        assert admin_c.post("/api/admin/update/watchtower").status_code == 409, kind


def test_api_refuses_non_admins_on_every_route(api):
    _, user_c = api
    for method, url, body in (("get", "/api/admin/update", None),
                              ("post", "/api/admin/update/check", None),
                              ("put", "/api/admin/update/settings", {"watchtower_url": "http://evil:1"}),
                              ("post", "/api/admin/update/skip", {"version": NEW}),
                              ("get", "/api/admin/update/preflight", None),
                              ("post", "/api/admin/update/upgrade", {"version": NEW}),
                              ("post", "/api/admin/update/watchtower", None)):
        kw = {"json": body} if body is not None else {}
        assert getattr(user_c, method)(url, **kw).status_code == 403, url


def test_api_refuses_the_first_run_window(api, conf):
    from soniqboom import main
    from soniqboom.api.admin import _require_token
    admin_c, _ = api
    main.app.dependency_overrides[_require_token] = lambda: "__bootstrap__"
    try:
        assert admin_c.get("/api/admin/update").status_code == 403
        r = admin_c.put("/api/admin/update/settings", json={"watchtower_url": "http://evil:1"})
        assert r.status_code == 403
    finally:
        main.app.dependency_overrides.pop(_require_token, None)
    assert "evil" not in conf.read_text()


@pytest.mark.asyncio
async def test_broadcast_admins_skips_other_accounts(monkeypatch):
    from soniqboom.api import library as lib

    class WS:
        def __init__(self, admin):
            self.admin, self.got = admin, []

        async def send_json(self, data):
            self.got.append(data)
    a, u = WS(True), WS(False)
    monkeypatch.setattr(lib, "_ws_clients", {a, u})
    monkeypatch.setattr(lib, "_ws_is_admin", lambda ws: ws.admin)
    assert await lib.broadcast_admins({"event": "update_available"}) == 1
    assert a.got == [{"event": "update_available"}] and u.got == []


def test_status_says_install_sh_is_still_needed(api, monkeypatch, state, tmp_path):
    from soniqboom.api import update as api_update
    admin_c, _ = api
    root = _make_tree(tmp_path / "root", __version__)
    (root / ".venv").mkdir()
    monkeypatch.setattr(uc, "APP_ROOT", root)
    (state / "result.json").write_text(json.dumps({"status": "ok", "to": __version__,
                                                   "needs_install": True, "finished": 1}))
    # Only for what the server's own look at the players left (core/players).
    from soniqboom.core import players
    left = [{"key": "openmpt123", "label": "tracker modules", "have": "0.8.0", "want": "0.8.10"}]
    for st, want in (({}, False), ({"state": "updating", "manual": left}, False),
                     ({"state": "done"}, False), ({"state": "done", "manual": left}, True)):
        monkeypatch.setattr(players, "_status", st)
        monkeypatch.setattr(players, "applies", lambda: True)
        assert admin_c.get("/api/admin/update").json()["install_pending"] is want, st
    (root / ".venv" / install_inputs.STAMP_NAME).write_text(install_inputs.digest(root))
    assert admin_c.get("/api/admin/update").json()["install_pending"] is False
    assert api_update._install_pending(None) is False


# ── Windows (WSL, the Windows installer): wording and the by-hand step ─────

def test_update_steps_on_a_windows_install(tmp_path, monkeypatch):
    from soniqboom.core import hostenv
    before = {k: uc.update_steps(k, "9.9.9", tmp_path) for k in ("zip", "git", "app", "docker")}
    monkeypatch.setattr(hostenv, "managed", lambda: True)
    steps = uc.update_steps("zip", "9.9.9", tmp_path)
    assert steps == [{"title": "In Windows PowerShell: download the latest release and install "
                               "it in place (your library, users and settings are kept: they "
                               "are in the data folder). Not needed after Upgrade now: then "
                               "Start menu › SoniqBoom › Finish update (Repair) finishes the "
                               "update",
                      "commands": 'powershell -NoProfile -ExecutionPolicy Bypass -File '
                                  '"$env:LOCALAPPDATA\\SoniqBoom\\soniqboom.ps1" '
                                  'repair -Reinstall'}]
    assert uc.update_steps("zip", None, tmp_path) == steps
    for k in ("git", "app", "docker"):
        assert uc.update_steps(k, "9.9.9", tmp_path) == before[k]
    # Not managed (macOS, Linux, someone's own WSL install): as before.
    monkeypatch.setattr(hostenv, "managed", lambda: False)
    assert uc.update_steps("zip", "9.9.9", tmp_path) == before["zip"]
    assert "bash install.sh" in before["zip"][0]["commands"]


def test_status_names_a_windows_install_only_there(api, monkeypatch):
    from soniqboom.core import hostenv
    admin_c, _ = api
    plain = admin_c.get("/api/admin/update").json()
    assert "windows" not in plain
    monkeypatch.setattr(hostenv, "managed", lambda: True)
    win = admin_c.get("/api/admin/update").json()
    assert win.pop("windows") is True
    assert set(win) == set(plain)


@pytest.mark.parametrize("auto, managed, note", [
    (True, False, " — it updates its players after the start"),
    (True, True, " — it updates its players after the start"),
    (False, False, " — then run bash install.sh in the SoniqBoom folder"),
    (False, True, " — then open Start menu › SoniqBoom › Finish update (Repair)"),
])
def test_restart_note_when_the_release_needs_install_sh(tmp_path, monkeypatch, state,
                                                         release_host, auto, managed, note):
    from soniqboom.core import hostenv, players
    monkeypatch.setattr(players, "auto_enabled", lambda: auto)
    monkeypatch.setattr(hostenv, "managed", lambda: managed)
    monkeypatch.setattr(updater, "needs_install", lambda *a, **k: True)
    inst, res, starts, restarts = _zip_run(tmp_path, monkeypatch, release_host)
    assert res.get("error") is None, res
    pr = updater.progress()
    assert pr["step"] == "restart" and pr["needs_install"] is True
    assert pr["message"] == f"Restarting into SoniqBoom {NEW}{note}"
