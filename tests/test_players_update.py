# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""core/players: a native install's players brought to the release's versions
by the server itself.  The builds here are small stand-in ``build.sh``
scripts in a source tree of the test's own; the spec table is compared with
install.sh, the Dockerfile and the real build.sh files."""
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

from soniqboom import config
from soniqboom.core import netpolicy
from soniqboom.core import players as P
from soniqboom.core import update_check as uc
from tests.test_update_mechanism import api, conf, state  # noqa: F401 — fixtures

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = (ROOT / "install.sh").read_text()
BY_KEY = {p.key: p for p in P.NATIVE}
SYSTEM_ALL = P.SYSTEM


# ── the table is install.sh's ───────────────────────────────────────────────

def test_every_native_player_is_known_and_its_pins_resolve():
    dirs = {p.parent.name for p in (ROOT / "soniqboom" / "native").glob("*/build.sh")}
    assert dirs - {"sidwasm"} == {p.dir for p in P.NATIVE}      # (sidwasm: shipped, for browsers)
    pin = {**P.pins(ROOT), "adplug": "2.4"}
    for p in P.NATIVE:
        assert P.wanted_stamp(p, ROOT, pin), p.key
        assert not [a for a in p.args if not pin.get(a)], p.key
        if p.setting:
            assert hasattr(config.settings, p.setting), p.key


def test_the_pins_a_build_reads_are_the_ones_passed_to_it():
    pin = P.pins(ROOT)
    for p in P.NATIVE:
        text = (ROOT / "soniqboom" / "native" / p.dir / "build.sh").read_text()
        read = {n for n in re.findall(r"\$\{([A-Z][A-Z0-9_]*):-", text) if n in pin}
        assert read == set(p.args), p.key
    for name in ("PSGPLAY_COMMIT",):                    # (build.sh's default is the pin, too)
        text = (ROOT / "soniqboom/native/psgplay/build.sh").read_text()
        assert f"${{{name}:-{pin[name]}}}" in text and f'{name}="{pin[name]}"' in INSTALL_SH


def test_the_stamps_are_what_install_sh_greps_for():
    """install.sh's own stamp of each player, run with its helpers, is a
    prefix of (or equal to) the one looked for here."""
    import subprocess
    pin = {**P.pins(ROOT), "adplug": "2.4"}
    helper = re.search(r"^ *_dockerfile_arg\(\) ?\{.*?\n *\}$|^ *_dockerfile_arg\(\) ?\{[^\n]*\}$",
                       INSTALL_SH, re.M | re.S).group(0)
    calls = re.findall(r'^_install_native "[^"]*" (\S+) "((?:[^"\\]|\\.|\$\((?:[^()]|\([^()]*\))*\))*)"',
                       INSTALL_SH, re.M)
    checked = 0
    for binary, expr in calls:
        if binary not in BY_KEY or "$_" in expr or not expr:
            continue
        r = subprocess.run(["bash", "-c", f'SCRIPT_DIR="{ROOT}"\n{helper}\nprintf %s "{expr}"'],
                           capture_output=True, text=True)
        got = r.stdout.strip()
        if r.returncode or not got or "()" in got or got.endswith(" "):
            continue
        assert got in P.wanted_stamp(BY_KEY[binary], ROOT, pin), (binary, got)
        checked += 1
    assert checked >= 3, calls


def test_the_minimums_are_install_shs():
    from tests.test_licensing import _brew_minimums, _resolve_install_sh
    mins = _brew_minimums(INSTALL_SH, _resolve_install_sh)
    pin = P.pins(ROOT)
    assert {s.formula: P.minimum(s, pin) for s in P.SYSTEM if s.formula in mins} == mins


def test_older():
    assert P.older("0.8.9", "0.8.10") and not P.older("0.8.10", "0.8.10")
    assert not P.older("2.4_1", "2.4") and P.older("2.3.9", "2.4") and not P.older("1.5", "1.5.0")


# ── a source tree with two small players ────────────────────────────────────

BUILD = """#!/bin/sh
set -eu
echo building with $TOY_PIN
{extra}
mkdir -p "$1"
printf '#!/bin/sh\\necho "{key} {v} (lib %s)"\\n' "$TOY_PIN" >"$1/{key}"
chmod 755 "$1/{key}"
"""


@pytest.fixture
def toy(tmp_path, monkeypatch, conf, state):            # noqa: F811
    """``(root, sysdir, write)``: a tree with players toya / toyb at 2.0, a
    folder of "installed" programs first on PATH, and a writer of those."""
    root, sysdir, data = tmp_path / "root", tmp_path / "sys", tmp_path / "data dir"
    for d in (root, sysdir, data):
        d.mkdir()
    (root / "Dockerfile").write_text("ARG TOY_PIN=abc\nARG GOATTRACKER_VERSION=2.77\n")
    (root / "install.sh").write_text("")
    specs = []

    def add(key, extra="", v="2.0", made=None):
        d = root / "soniqboom" / "native" / key
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{key}.c").write_text(f'#define TOY_VERSION "{v}"\n')
        (d / "build.sh").write_text(BUILD.format(key=key, v=made or v, extra=extra))
    for key in ("toya", "toyb"):
        add(key)
        specs.append(P.Native(key, f"{key} songs", key, f"{key}.c", "TOY_VERSION",
                              key + " {v} (lib {TOY_PIN})", ("TOY_PIN",)))
    monkeypatch.setattr(P, "NATIVE", tuple(specs))
    monkeypatch.setattr(P, "SYSTEM", ())
    monkeypatch.setattr(P, "folder", lambda: data / "players")
    monkeypatch.setattr(P, "applies", lambda: True)
    dropped = []
    monkeypatch.setattr(P, "_after_update", lambda since: _note(dropped, since))
    monkeypatch.setattr(P, "dropped", dropped, raising=False)
    monkeypatch.setattr(P, "_brew", lambda: None)
    monkeypatch.setattr(uc, "APP_ROOT", root)
    monkeypatch.setattr(netpolicy, "offline", lambda: False)
    monkeypatch.setattr(P, "_status", {})
    monkeypatch.setenv("PATH", os.pathsep.join([str(sysdir), "/usr/bin", "/bin"]))
    P.activate()
    cc = sysdir / "cc"                                  # (the stand-in builds compile nothing)
    cc.write_text("#!/bin/sh\n")
    cc.chmod(0o755)

    def write(key, text):
        f = sysdir / key
        f.write_text(f'#!/bin/sh\necho "{text}"\n')
        f.chmod(0o755)
        return f
    return root, sysdir, write, add


async def _note(seen, since):
    seen.append(since)


def _keys(rows):
    return [r["key"] for r in rows]


def _says(path):
    return P.version_text(str(path)).strip()


async def test_missing_and_outdated_are_built_and_the_installed_ones_left(toy):
    import shutil
    _, sysdir, write, _ = toy
    old = write("toyb", "toyb 1.0 (lib abc)")
    st = await P.run_check()
    assert st["state"] == "done" and _keys(st["updated"]) == ["toya", "toyb"], st
    assert [u["have"] for u in st["updated"]] == ["", "older"]
    for key in ("toya", "toyb"):
        assert shutil.which(key) == str(P.bin_dir() / key)
        assert _says(P.bin_dir() / key) == f"{key} 2.0 (lib abc)"
    assert _says(old) == "toyb 1.0 (lib abc)"           # (a rollback finds its own)
    # Warm: nothing to do.
    before = {f.name: f.stat().st_mtime_ns for f in P.bin_dir().iterdir()}
    st = await P.run_check()
    assert st["state"] == "done" and not (st["updated"] or st["failed"] or st["pending"])
    assert before == {f.name: f.stat().st_mtime_ns for f in P.bin_dir().iterdir()}


async def test_a_new_release_rebuilds_ours_and_install_shs_newer_one_wins(toy):
    import shutil
    _, sysdir, write, add = toy
    write("toyb", "toyb 2.0 (lib abc)")
    assert _keys((await P.run_check())["updated"]) == ["toya"]
    add("toya", v="2.1")
    assert _keys((await P.run_check())["updated"]) == ["toya"]
    assert _says(P.bin_dir() / "toya") == "toya 2.1 (lib abc)"
    # install.sh ran for the next release: its copy is used, ours goes.
    add("toya", v="2.2")
    new = write("toya", "toya 2.2 (lib abc)")
    st = await P.run_check()
    assert not st["updated"] and not (P.bin_dir() / "toya").exists()
    assert shutil.which("toya") == str(new) and "toya" not in P.load_state()["built"]


@pytest.mark.parametrize("extra, made, why", [
    ("echo 'fetch: checksum mismatch' >&2; exit 3", None, "checksum mismatch"),
    ("", "1.9", "doesn't state"),
    ("mkdir -p \"$1\"; echo junk >\"$1/toya\"; exit 0", None, "doesn't start"),
    ("exit 0", None, "made no program"),
])
async def test_a_failed_build_keeps_the_old_player_and_waits_a_day(toy, extra, made, why):
    import shutil
    _, sysdir, write, add = toy
    write("toyb", "toyb 2.0 (lib abc)")
    old = write("toya", "toya 1.0 (lib abc)")
    add("toya", extra=extra, made=made)
    st = await P.run_check()
    assert _keys(st["failed"]) == ["toya"] and why in st["failed"][0]["error"], st
    assert shutil.which("toya") == str(old) and P.needs_admin()
    assert not [f for f in P.bin_dir().glob("*")] if P.bin_dir().exists() else True
    # The next start doesn't build it again, but says why; "Try again" does.
    add("toya")
    st = await P.run_check()
    assert why in st["failed"][0]["error"] and not st["updated"]
    st = await P.run_check(force=True)
    assert _keys(st["updated"]) == ["toya"] and not st["failed"]
    assert P.load_state()["failed"] == {} and not P.needs_admin()


async def test_a_failure_is_tried_again_after_a_day_or_for_a_new_pin(toy):
    _, _, write, add = toy
    write("toyb", "toyb 2.0 (lib abc)")
    add("toya", extra="exit 1")
    await P.run_check()
    add("toya")
    s = P.load_state()
    s["failed"]["toya"]["at"] = int(time.time() - P.RETRY_AFTER_S - 5)
    P._save_state(s)
    assert _keys((await P.run_check())["updated"]) == ["toya"]
    add("toya", extra="exit 1", v="2.1")
    assert _keys((await P.run_check())["failed"]) == ["toya"]
    assert _says(P.bin_dir() / "toya") == "toya 2.0 (lib abc)"
    add("toya", v="2.2")
    assert _keys((await P.run_check())["updated"]) == ["toya"]


async def test_switched_off_it_only_reports_and_the_button_builds(toy, conf):    # noqa: F811
    conf.write_text('{"players_auto": false}')
    st = await P.run_check()
    assert st["auto"] is False and _keys(st["pending"]) == ["toya", "toyb"]
    assert not P.bin_dir().exists() and P.needs_admin()             # (the finish notice stays)
    st = await P.run_check(force=True)
    assert _keys(st["updated"]) == ["toya", "toyb"] and not st["pending"]


async def test_offline_builds_only_what_needs_no_download(toy, monkeypatch):
    import dataclasses
    a, b = P.NATIVE
    monkeypatch.setattr(P, "NATIVE", (a, dataclasses.replace(b, downloads=False)))
    monkeypatch.setattr(netpolicy, "offline", lambda: True)
    st = await P.run_check()
    assert _keys(st["updated"]) == ["toyb"]
    assert st["failed"][0]["error"] == "offline mode is on" and P.load_state()["failed"] == {}


async def test_missing_tools_are_named(toy, monkeypatch):
    import dataclasses
    a, b = P.NATIVE
    monkeypatch.setattr(P, "NATIVE", (dataclasses.replace(a, tools=("nosuchtool9",)), b))
    st = await P.run_check()
    assert "lacks nosuchtool9" in st["failed"][0]["error"] and _keys(st["updated"]) == ["toyb"]


async def test_a_setting_of_the_admins_own_is_left_alone(toy, monkeypatch):
    import dataclasses
    _, _, write, _ = toy
    mine = write("mine", "toya 0.1")
    a, b = P.NATIVE
    monkeypatch.setattr(P, "NATIVE", (dataclasses.replace(a, setting="psgplay_path"), b))
    monkeypatch.setattr(config.settings, "psgplay_path", str(mine))
    assert [p.key for p, *_ in P.look()["build"]] == ["toyb"]


def test_stop_ends_the_build_and_its_children(toy, tmp_path):
    """On uvloop, as the server (core/forksafe: a group of its own there)."""
    uvloop = pytest.importorskip("uvloop")
    uvloop.run(_stop_a_build(toy, tmp_path))


async def _stop_a_build(toy, tmp_path):
    root, _, _, add = toy
    mark = tmp_path / "pid"
    add("toya", extra=f"sleep 300 & echo $! >'{mark}'; wait")
    P.start()
    for _ in range(200):
        if mark.exists() and mark.read_text().strip():
            break
        await asyncio.sleep(0.05)
    pid = int(mark.read_text())
    assert P.busy() and P.start() is None               # (one at a time)
    await P.stop()
    assert not P.running() and P.status()["state"] == "stopped"
    assert not P.needs_admin()
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        import subprocess
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        assert stat.startswith("Z"), f"the build's child outlived it: {stat}"  # (a zombie: ended, no init to reap it)
    assert "toya" not in P.load_state()["failed"]
    add("toya")
    assert "toya" in _keys((await P.run_check())["updated"])      # (the lock is free)


async def test_the_button_starts_a_check_still_waiting_for_its_delay(toy):
    P.start(delay=600)
    assert P.running() and not P.busy() and P.status()["state"] == "waiting"
    t = P.start(force=True)
    await asyncio.wait_for(t, 30)
    assert _keys(P.status()["updated"]) == ["toya", "toyb"]


async def test_another_server_on_the_folder_leaves_it_alone(toy):
    from soniqboom.core.updater import _FileLock
    P.folder().mkdir(parents=True)
    lock = _FileLock(P.folder() / "run.lock")
    assert lock.acquire()
    try:
        assert (await P.run_check())["state"] == "waiting" and not P.bin_dir().exists()
    finally:
        lock.release()


async def test_gt2reloc_goes_by_the_version_written_down(toy, monkeypatch):
    root, _, write, add = toy
    monkeypatch.setattr(P, "NATIVE", (P.Native("gt2reloc", "GoatTracker", "gt2reloc",
                                               args=("GOATTRACKER_VERSION", "TOY_PIN")),))
    add("gt2reloc")
    write("gt2reloc", "usage")
    assert not (await P.run_check())["updated"]         # (2.77, as every install.sh built)
    (root / "Dockerfile").write_text("ARG TOY_PIN=abc\nARG GOATTRACKER_VERSION=2.78\n")
    assert _keys((await P.run_check())["updated"]) == ["gt2reloc"]
    assert not (await P.run_check())["updated"]         # (written down in state.json)
    P.folder().joinpath("gt2reloc.version").write_text("2.78\n")      # (install.sh built it)
    await P.run_check()
    assert not (P.bin_dir() / "gt2reloc").exists()


def test_path_is_put_first_once_and_only_on_a_native_install(toy, monkeypatch):
    P.activate()
    P.activate()
    dirs = os.environ["PATH"].split(os.pathsep)
    assert dirs[0] == str(P.bin_dir()) and dirs.count(str(P.bin_dir())) == 1
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(P, "applies", lambda: False)
    P.activate()
    assert os.environ["PATH"] == "/usr/bin" and P.status() == {"state": "none"}
    assert P.start() is None


@pytest.mark.parametrize("kind, yes", [("zip", True), ("git", True), ("app", False),
                                       ("docker", False), ("docker-prebuilt", False),
                                       ("docker-source", False)])
def test_only_native_installs(monkeypatch, kind, yes):
    monkeypatch.setattr(uc, "install_type", lambda: kind)
    assert P.applies() is yes


# ── Homebrew's and install.sh's own ─────────────────────────────────────────

@pytest.fixture
def one_system(toy, monkeypatch):
    monkeypatch.setattr(P, "NATIVE", ())
    monkeypatch.setattr(P, "SYSTEM", (P.System("toymidi", "MIDI", "toy-midi", "2.6.4"),))
    calls = []
    return calls, monkeypatch


async def test_macos_upgrades_an_old_formula_only(one_system):
    calls, mp = one_system
    have = {"toy-midi": "2.5.0"}
    mp.setattr(P, "MACOS", True)
    mp.setattr(P, "_brew_versions", lambda: dict(have))

    async def do(verb, formula):
        calls.append((verb, formula))
        have[formula] = "2.6.4_1"
    mp.setattr(P, "_brew_do", do)
    st = await P.run_check()
    assert calls == [("upgrade", "toy-midi")] and _keys(st["updated"]) == ["toymidi"]
    await P.run_check()
    assert len(calls) == 1
    have.clear()                                        # (not installed: named, not installed for them)
    st = await P.run_check()
    assert len(calls) == 1 and st["manual"] == [
        {"key": "toymidi", "label": "MIDI", "have": "", "want": "2.6.4"}] and P.needs_admin()


async def test_macos_says_when_homebrew_has_no_newer_one(one_system):
    calls, mp = one_system
    mp.setattr(P, "MACOS", True)
    mp.setattr(P, "_brew_versions", lambda: {"toy-midi": "2.5.0"})

    async def do(verb, formula):
        calls.append(verb)
    mp.setattr(P, "_brew_do", do)
    st = await P.run_check()
    assert st["failed"][0]["error"] == "Homebrew has no toy-midi 2.6.4 yet"
    await P.run_check()
    assert calls == ["upgrade"]                         # (not at every start)


async def test_linux_names_what_needs_install_sh(one_system, toy):
    calls, mp = one_system
    _, _, write, _ = toy
    mp.setattr(P, "MACOS", False)
    write("toymidi", "toymidi 2.6.3")
    st = await P.run_check()
    assert st["manual"] == [{"key": "toymidi", "label": "MIDI", "have": "2.6.3", "want": "2.6.4"}]
    assert P.needs_admin() and not st["updated"]
    write("toymidi", "toymidi 2.6.4")
    assert not (await P.run_check())["manual"] and not P.needs_admin()


def test_sidplayfp_goes_by_install_shs_rules(toy, monkeypatch):
    root, sysdir, write, _ = toy
    (root / "install.sh").write_text('LIBSID_VER="3.1.2"\nSIDCLI_VER="3.2.3"\n')
    monkeypatch.setattr(P, "MACOS", True)
    assert P._sid_manual(root)["have"] == ""
    f = write("sidplayfp", "sidplayfp 3.2.3\nUsing libsidplayfp 3.1.2")
    assert P._sid_manual(root) is None
    write("sidplayfp", "sidplayfp 3.2.2\nUsing libsidplayfp 3.1.2")
    assert P._sid_manual(root) == {"key": "sidplayfp", "label": "C64 SID", "have": "3.2.2", "want": "3.2.3"}
    f.rename(sysdir / "brewed")
    f.symlink_to(sysdir / "brewed")                     # (Homebrew's: kept)
    assert P._sid_manual(root) is None
    monkeypatch.setattr(P, "MACOS", False)              # (a distribution's)
    assert P._sid_manual(root) is None
    f.unlink()
    write("sidplayfp", "sidplayfp 2.0\nUsing libsidplayfp 2.9.1")
    assert P._sid_manual(root)["have"] == "2.0"


# ── the API ─────────────────────────────────────────────────────────────────

def test_api_status_button_and_switch(api, monkeypatch, conf):          # noqa: F811
    from soniqboom.api import update as U
    admin_c, user_c = api
    started = []
    monkeypatch.setattr(P, "applies", lambda: True)
    monkeypatch.setattr(P, "_status", {})
    monkeypatch.setattr(P, "busy", lambda: False)
    monkeypatch.setattr(P, "start", lambda **kw: started.append(kw) or object())
    got = admin_c.get("/api/admin/update").json()["players"]
    assert got["state"] == "waiting" and got["auto"] is True
    assert user_c.post("/api/admin/update/players").status_code == 403 and not started
    assert admin_c.post("/api/admin/update/players").status_code == 202
    assert started == [{"force": True}]
    assert admin_c.put("/api/admin/update/settings", json={"players": "no"}).status_code == 400
    r = admin_c.put("/api/admin/update/settings", json={"players": False})
    assert r.json()["players"]["auto"] is False
    assert json.loads(conf.read_text())["players_auto"] is False
    P._status["pending"] = [{"key": "toya", "label": "x", "have": ""}]
    admin_c.put("/api/admin/update/settings", json={"players": True})
    assert started[1:] == [{}]                          # (switched on: what it found is built)
    monkeypatch.setattr(P, "busy", lambda: True)
    assert admin_c.post("/api/admin/update/players").status_code == 409
    monkeypatch.setattr(P, "applies", lambda: False)
    assert admin_c.post("/api/admin/update/players").status_code == 409
    assert admin_c.get("/api/admin/update").json()["players"] == {"state": "none"}
    assert U._install_pending(None) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="the Command Line Tools")
def test_macos_without_the_command_line_tools(monkeypatch):
    real = P._run
    monkeypatch.setattr(P, "_run", lambda cmd, *a, **k: (2, "") if "xcode-select" in cmd[0] else real(cmd, *a, **k))
    assert P.missing_tools(BY_KEY["sawteethrender"]) == ["the Command Line Tools (xcode-select --install)"]


# ── after the independent review ────────────────────────────────────────────

PINS_FILE = ROOT / "tests" / "data_players_pins.json"


def _build_digests():
    """{player: (what --version states, a digest of everything its build
    reads: the pins, build.sh, sources and patches — no README)}."""
    import hashlib
    pin = {**P.pins(ROOT), "adplug": "2.4"}
    out = {}
    for p in P.NATIVE:
        h = hashlib.sha256()
        for a in p.args:
            h.update(f"{a}={pin[a]}\n".encode())
        d = ROOT / "soniqboom" / "native" / p.dir
        for f in sorted(d.rglob("*")):
            if f.is_file() and f.suffix != ".md" and "__pycache__" not in f.parts and f.name != ".DS_Store":
                h.update(f.relative_to(d).as_posix().encode() + b"\0" + f.read_bytes())
        out[p.key] = [P.wanted_stamp(p, ROOT, pin), h.hexdigest()[:16]]
    return out


def test_a_changed_build_changes_the_version_it_states():
    """An install rebuilds a player only when its ``--version`` differs from
    the pin.  A changed source, patch, build.sh or pin therefore needs a new
    version (the source's #define) — or, when the program it makes is the
    same (a download's checksum, a comment), only the new digest here:
    ``python tests/test_players_update.py`` writes the file."""
    known, now = json.loads(PINS_FILE.read_text()), _build_digests()
    same_version = [k for k in now if k in known and known[k][0] == now[k][0] and known[k][1] != now[k][1]]
    assert not same_version, f"changed, but states the same version: {same_version}"
    assert known == now, "record the new versions: python tests/test_players_update.py"


async def test_a_check_that_fails_says_so(toy, monkeypatch):
    monkeypatch.setattr(P, "look", lambda *a, **k: 1 / 0)
    st = await P.run_check()
    assert st["state"] == "error" and "division" in st["error"] and not P.needs_admin()
    monkeypatch.undo()


async def test_a_folder_that_cant_be_written_says_so(toy, tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(P, "folder", lambda: tmp_path / "file" / "players")
    st = await P.run_check()
    assert st["state"] == "error" and "can't be written" in st["error"]


async def test_the_old_players_conversions_are_dropped(toy):
    _, _, write, add = toy
    write("toyb", "toyb 1.0 (lib abc)")
    add("toyb", extra="exit 1")
    await P.run_check()                                 # (toya was missing: nothing of it is cached)
    assert P.dropped == [[]] and P.load_state()["since"]["toyb"]["at"] == P._STARTED
    s = P.load_state()
    s["since"]["toyb"]["at"] = 1000.0                   # (an earlier start found it)
    P._save_state(s)
    add("toyb")
    await P.run_check(force=True)
    assert P.dropped[-1] == [1000.0]
    await P.run_check()
    assert P.load_state()["since"] == {}


def test_drop_since(tmp_path, monkeypatch):
    from soniqboom.core import conversion_cache as cc
    gone = []
    monkeypatch.setattr(cc, "_meta", {"a": {"created_at": 10.0}, "b": {"created_at": 20.0}, "c": {}})
    monkeypatch.setattr(cc, "_purge_entry", lambda k, e=None: gone.append(k))
    assert cc.drop_since(15.0) == 1 and gone == ["b"]


def test_builds_dont_get_soniqbooms_settings(monkeypatch):
    monkeypatch.setenv("SONIQBOOM_ADMIN_PASSWORD", "x")
    assert not [k for k in {**P._build_env(), **P._adplug_env()} if k.startswith("SONIQBOOM_")]


async def test_a_brewed_player_that_doesnt_start_isnt_an_update(one_system, toy):
    calls, mp = one_system
    have = {"toy-midi": "2.5.0"}
    mp.setattr(P, "MACOS", True)
    mp.setattr(P, "_brew_versions", lambda: dict(have))
    broken = [False]
    mp.setattr(P, "_broken", lambda k, path: broken[0])

    async def do(verb, formula):
        have[formula] = "2.6.4"
        broken[0] = True
    mp.setattr(P, "_brew_do", do)
    st = await P.run_check()
    assert "doesn't start" in st["failed"][0]["error"] and not st["updated"]
    st = await P.run_check()                            # (the version alone isn't enough later on)
    assert "toymidi" in _keys(st["manual"])


def test_homebrew_without_an_answer_is_named(one_system):
    _, mp = one_system
    mp.setattr(P, "MACOS", True)
    mp.setattr(P, "_brew", lambda: "/x/bin/brew")
    mp.setattr(P, "_brew_versions", lambda: None)
    assert P.look()["manual"][0]["key"] == "Homebrew"


def test_linux_adplug_and_lhasa(one_system, toy):
    _, mp = one_system
    root, _, write, _ = toy
    mp.setattr(P, "MACOS", False)
    mp.setattr(P, "SYSTEM", tuple(s for s in SYSTEM_ALL if s.key in ("adplug", "lha")))
    (root / "Dockerfile").write_text("ARG ADPLUG_VERSION=2.4\nARG LHASA_VERSION=0.6.0\n")
    mp.setattr(P, "_tool_path", lambda: os.environ["PATH"])
    write("pkg-config", "2.3.3")
    write("lha", "Lhasa v0.5.0 command line LHA tool")
    got = {m["key"]: m["have"] for m in P.look()["manual"]}
    assert got == {"adplug": "2.3.3", "lha": "0.5.0"}
    write("pkg-config", "2.4")
    write("lha", "Lhasa v0.6.0 command line LHA tool")
    assert P.look()["manual"] == []


def test_a_missing_optional_tool_is_no_problem(one_system):
    _, mp = one_system
    for mac in (False, True):
        mp.setattr(P, "MACOS", mac)
        mp.setattr(P, "_brew_versions", lambda: {})
        mp.setattr(P, "SYSTEM", tuple(s for s in SYSTEM_ALL if s.optional))
        mp.setattr(P, "minimum", lambda s, pin: "9.0")
        assert P.look()["manual"] == []


def test_nothing_starts_during_an_upgrade(api, monkeypatch):            # noqa: F811
    from soniqboom.core import updater
    admin_c, _ = api
    monkeypatch.setattr(P, "applies", lambda: True)
    monkeypatch.setattr(updater, "is_running", lambda: True)
    assert P.start(force=True) is None
    assert admin_c.post("/api/admin/update/players").status_code == 409


def test_an_in_app_restart_stops_a_build():
    import inspect
    from soniqboom import main
    src = inspect.getsource(main.quiesce_for_exec)
    assert src.index("_players_q.stop()") < src.index("stop_playback_work()")


def test_old_build_folders_are_swept(toy, tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    old, new = tmp_path / "sbplayerOLD", tmp_path / "sbplayerNEW"
    for d in (old, new):
        d.mkdir()
    then = time.time() - P.BUILD_TIMEOUT_S - 60
    os.utime(old, (then, then))
    P.activate()
    assert not old.exists() and new.exists()


if __name__ == "__main__":
    PINS_FILE.write_text(json.dumps(_build_digests(), indent=1, sort_keys=True) + "\n")
