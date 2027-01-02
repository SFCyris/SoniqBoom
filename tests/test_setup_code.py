# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
""""Create the first administrator" in the browser with the one-time setup
code (``core/setup_code``, ``POST /api/auth/setup``).  In-process only: the
whole app through ``TestClient`` (the session gate and its allowlist are part
of what is tested), the lifespan not run — the store is put in place as the
lifespan would, and the code issued by ``setup_code.at_start``."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import os
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from soniqboom.core import setup_code
from soniqboom.core import users as users_mod
from soniqboom.core.users import FirstAdminExists, UserStore

_PW = "Longenough-1"
_CODE_RE = re.compile(r"First-run setup code: ([A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4})")


@pytest.fixture()
def fresh(tmp_data_dir, monkeypatch, caplog):
    """A first run: an empty data dir, the server's store, a code issued at
    start (read back from the log, as the owner would)."""
    from soniqboom.api import users as api_users
    setup_code._reset_for_tests()
    monkeypatch.setattr(api_users, "_setup_gate", {"loop": None, "lock": None})
    # (the global slow-down off, except where a test measures it)
    monkeypatch.setattr(setup_code, "WRONG_CODE_DELAY_SEC", 0.0)
    store = UserStore(tmp_data_dir)
    monkeypatch.setattr(users_mod, "_instance", store)
    caplog.set_level(logging.INFO)
    assert setup_code.at_start(store) is True
    yield _Env(tmp_data_dir, store, caplog)
    setup_code._reset_for_tests()


class _Env:
    def __init__(self, data_dir, store, caplog):
        self.data_dir, self.store, self.caplog = data_dir, store, caplog
        from soniqboom.main import app
        self.app = app

    def records(self):
        """The log records of the fixture's setup and of the test so far."""
        return self.caplog.get_records("setup") + self.caplog.records

    def code(self) -> str:
        """The newest code in the log."""
        hits = [m for r in self.records() for m in _CODE_RE.findall(r.getMessage())]
        assert hits, "no setup code was logged"
        return hits[-1]

    def client(self, peer="192.168.1.50"):
        return TestClient(self.app, client=(peer, 50123))

    def setup(self, code, username="owner", password=_PW, peer="192.168.1.50", **extra):
        return self.client(peer).post("/api/auth/setup", json={
            "code": code, "username": username, "password": password, **extra})

    def admins_on_disk(self):
        doc = json.loads((self.data_dir / "users.json").read_text())
        return [u["username"] for u in doc["users"] if u.get("role") == "admin"]


def _wrong(code: str) -> str:
    """A well-formed code that is not ``code``."""
    first = "A" if code[0] != "A" else "B"
    return first + code[1:]


# ── the code ─────────────────────────────────────────────────────────────────

def test_the_code_is_logged_at_warning_with_60_bits_and_only_without_an_admin(fresh):
    rec = [r for r in fresh.records() if "First-run setup code" in r.getMessage()]
    assert len(rec) == 1 and rec[0].levelno == logging.WARNING
    code = fresh.code()
    assert len(code.replace("-", "")) == 12                        # 12 × 5 bits
    # Two starts make two different codes.
    setup_code.issue()
    assert fresh.code() != code
    # An admin exists: no code at start.
    fresh.store.create("boss", _PW, role="admin")
    assert setup_code.at_start(fresh.store) is False
    assert not setup_code.active()


def test_the_line_carries_the_setup_link_on_the_same_line(fresh):
    """``issue(base_url=…)``: the link that fills the code in, on the line
    ``grep "First-run setup code"`` shows (README / DEPLOY), and the code
    still right after "setup code: " (run.sh's banner reads it there)."""
    shown = setup_code.issue(base_url="http://localhost:8190")
    msg = [r.getMessage() for r in fresh.records() if "First-run setup code" in r.getMessage()][-1]
    assert f"First-run setup code: {shown} —" in msg
    assert f"http://localhost:8190/#setup={shown}" in msg and "\n" not in msg
    assert "from another device" not in msg and "Do not share this code" in msg
    assert re.findall(r"setup code: ([A-Z2-7-]*)", msg) == [shown]        # (run.sh)
    # With a Public address: both links; the same address twice: once.
    shown = setup_code.issue(base_url="http://localhost:8190",
                             public_url="https://music.example.org")
    msg = [r.getMessage() for r in fresh.records() if "First-run setup code" in r.getMessage()][-1]
    assert f"open http://localhost:8190/#setup={shown}" in msg
    assert f"from another device: https://music.example.org/#setup={shown}" in msg
    shown = setup_code.issue(base_url="http://localhost:8190", public_url="http://localhost:8190/")
    msg = [r.getMessage() for r in fresh.records() if "First-run setup code" in r.getMessage()][-1]
    assert msg.count("#setup=") == 1
    assert setup_code.setup_url("ABCD-EFGH-IJKL", "https://x.example/sb/") == \
        "https://x.example/sb/#setup=ABCD-EFGH-IJKL"
    # The link's code is the one the endpoint takes.
    assert fresh.setup(shown).status_code == 200


def test_at_start_passes_the_links_and_main_names_localhost_and_the_public_address(tmp_data_dir, caplog):
    setup_code._reset_for_tests()
    caplog.set_level(logging.INFO)
    st = UserStore(tmp_data_dir)
    assert setup_code.at_start(st, base_url="http://localhost:9999",
                               public_url="https://pub.example") is True
    msg = [r.getMessage() for r in caplog.records if "First-run setup code" in r.getMessage()][-1]
    code = _CODE_RE.findall(msg)[-1]
    assert f"http://localhost:9999/#setup={code}" in msg
    assert f"https://pub.example/#setup={code}" in msg
    # (a host port mapped to another one — Docker — is named; the Public link
    # stays as it is)
    assert ("(it fills the code in; where another host port maps to it, as with Docker, "
            f"use that port; from another device: https://pub.example/#setup={code})") in msg
    setup_code._reset_for_tests()
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "soniqboom" / "main.py").read_text(encoding="utf-8")
    assert ('setup_code.at_start(_users, base_url=f"http://localhost:{settings.port}",\n'
            '                        public_url=_public_address() or None)') in src


def test_the_log_viewer_masks_the_code_in_the_setup_link_too(fresh):
    code = fresh.code()
    log_dir = fresh.data_dir / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "soniqboom.log").write_text(
        f"2026-12-21 10:00:00 WARNING soniqboom.core.setup_code — First-run setup code: {code} "
        f"— to create the first administrator, open http://localhost:8080/#setup={code} "
        f"(it fills the code in; from another device: https://m.example/#setup={code}) or\n")
    c = fresh.client()
    assert c.post("/api/auth/setup", json={"code": code, "username": "owner",
                                           "password": _PW}).status_code == 200
    r = c.get("/api/admin/logs")
    assert r.status_code == 200
    assert code not in r.text and code.replace("-", "") not in r.text
    assert "#setup=****-****-****" in r.text and "setup code: ****-****-****" in r.text


def test_no_code_in_recovery(tmp_data_dir, monkeypatch):
    setup_code._reset_for_tests()
    st = UserStore(tmp_data_dir)
    st.create("admin1", _PW, role="admin")
    (tmp_data_dir / "users.json").write_bytes(b"{")
    (tmp_data_dir / "users.json.bak").write_bytes(b"\x00")
    server = UserStore(tmp_data_dir)
    assert server.recovery_required
    assert setup_code.at_start(server) is False and not setup_code.active()


def test_status_offers_setup_but_never_carries_the_code(fresh):
    code = fresh.code()
    c = fresh.client()
    r = c.get("/api/auth/status")
    doc = r.json()
    assert doc["browser_setup"] is True and doc["has_any_admin"] is False
    assert doc["install_kind"] in ("git", "zip", "app", "docker", "docker-prebuilt", "docker-source")
    for v in (code, code.replace("-", "")):
        assert v not in r.text
    assert "code" not in json.dumps(doc).lower().replace("session_cookie", "")


# ── the endpoint ─────────────────────────────────────────────────────────────

def test_a_wrong_code_is_refused_and_makes_no_account(fresh):
    r = fresh.setup(_wrong(fresh.code()))
    assert r.status_code == 403
    assert "setup code" in r.json()["detail"].lower()
    assert fresh.store.count() == 0 and not (fresh.data_dir / "users.json").exists()


def test_the_right_code_makes_one_admin_signs_them_in_and_is_spent(fresh):
    code = fresh.code()
    c = fresh.client()
    r = c.post("/api/auth/setup", json={"code": code.lower().replace("-", " "),
                                        "username": "owner", "password": _PW,
                                        "display_name": "The Owner"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["role"] == "admin"
    assert code not in r.text and code.replace("-", "") not in r.text
    assert "sb_session" in r.cookies or "sb_session" in c.cookies
    me = c.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["user"]["username"] == "owner"
    assert fresh.admins_on_disk() == ["owner"]
    assert not setup_code.active()
    # Replayed (same code, another name): an admin exists — refused.
    again = fresh.setup(code, username="intruder")
    assert again.status_code == 409
    assert fresh.admins_on_disk() == ["owner"]
    assert fresh.client().get("/api/auth/status").json()["browser_setup"] is False


def test_invalid_fields_are_judged_before_the_code_and_spend_nothing(fresh):
    code = fresh.code()
    for bad in ({"username": "x"}, {"password": ""}, {"username": "has space"}):
        r = fresh.setup(code, **{"username": "owner", "password": _PW, **bad})
        assert r.status_code == 400, (bad, r.text)
    # No guess was counted and the code still works.
    assert setup_code.retry_after("192.168.1.50") == 0
    assert fresh.setup(code).status_code == 200


def test_an_admin_made_on_the_server_meanwhile_closes_setup(fresh):
    """``soniqboom-setadm`` wrote an admin to users.json; the server has not
    re-read it yet: the right code still makes no second admin."""
    code = fresh.code()
    UserStore(fresh.data_dir).create("cliadmin", _PW, role="admin")     # (another process)
    assert not fresh.store.has_any_admin()                              # not reloaded
    r = fresh.setup(code)
    assert r.status_code == 409, r.text
    assert fresh.admins_on_disk() == ["cliadmin"]
    assert not setup_code.active()
    # The server's store took the CLI's admin in (merged under the flock).
    assert fresh.store.has_any_admin()


def test_a_dropped_code_never_comes_back_when_that_admin_is_disabled(fresh):
    code = fresh.code()
    adm = UserStore(fresh.data_dir).create("cliadmin", _PW, role="admin")
    fresh.store.reload()                                  # (setadm's knock)
    assert fresh.client().get("/api/auth/status").json()["browser_setup"] is False
    # The admin is disabled on disk (the store itself refuses to disable the
    # last admin; a hand-edited or restored users.json can still do it).
    doc = json.loads((fresh.data_dir / "users.json").read_text())
    for u in doc["users"]:
        if u["id"] == adm.id:
            u["enabled"] = False
    (fresh.data_dir / "users.json").write_text(json.dumps(doc))
    fresh.store.reload()
    assert fresh.store.count() == 1 and not fresh.store.has_any_admin()
    r = fresh.setup(code, username="late")
    assert r.status_code == 409
    assert "late" not in [u.username for u in fresh.store.list_users()]


def test_setup_works_through_the_gate_when_only_non_admin_accounts_exist(fresh):
    """Accounts but no enabled admin: the session gate refuses anonymous /api
    calls — /auth/setup is on its allowlist."""
    fresh.store.create("listener", _PW, role="readonly")
    c = fresh.client()
    assert c.get("/api/admin/stats").status_code == 401         # the gate is closed
    r = c.post("/api/auth/setup", json={"code": fresh.code(), "username": "owner",
                                        "password": _PW})
    assert r.status_code == 200, r.text


def test_recovery_refuses_setup(fresh):
    code = fresh.code()
    st = UserStore(fresh.data_dir)
    st.create("admin1", _PW, role="admin")
    (fresh.data_dir / "users.json").write_bytes(b"{")
    (fresh.data_dir / "users.json.bak").write_bytes(b"\x00")
    rec = UserStore(fresh.data_dir)
    assert rec.recovery_required
    users_mod._instance = rec                       # (monkeypatched by the fixture)
    before = sorted(p.name for p in fresh.data_dir.iterdir())
    r = fresh.setup(code)
    assert r.status_code == 403
    assert sorted(p.name for p in fresh.data_dir.iterdir()) == before    # nothing written
    assert rec.count() == 0 and rec.recovery_required
    assert fresh.client().get("/api/auth/status").json()["browser_setup"] is False


# ── guessing ─────────────────────────────────────────────────────────────────

def test_fifty_wrong_codes_then_429_even_for_the_right_one_other_clients_unaffected(fresh):
    code = fresh.code()
    for _ in range(50):
        assert fresh.setup(_wrong(code), peer="10.0.0.7").status_code == 403
    r = fresh.setup(code, peer="10.0.0.7")
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 60
    assert fresh.store.count() == 0
    # Another address still can, with the same code.
    assert fresh.setup(code, peer="10.0.0.8").status_code == 200


def test_an_ipv6_client_counts_by_its_48(fresh):
    """(Security review N1, optional part.)  50 wrong codes from 50 /64s of
    one /48: the next from that /48 waits; another /48 doesn't."""
    code = fresh.code()
    for i in range(50):
        assert fresh.setup(_wrong(code), peer=f"2a01:4f8:1:{i + 1:x}::1").status_code == 403
    assert fresh.setup(code, peer="2a01:4f8:1:ffff::1").status_code == 429
    assert fresh.setup(code, peer="2a01:4f8:2::1").status_code == 200


def test_wrong_codes_from_many_addresses_never_replace_the_code(fresh):
    """(Security review M1.)  20 wrong codes from 4 IPv4 addresses and 400
    from one IPv6 /48 (400 /64s) used to force new codes, voiding the one
    the owner read from the log."""
    owner_code = fresh.code()
    for i in range(4):
        for _ in range(5):
            assert fresh.setup(_wrong(owner_code), peer=f"203.0.113.{i + 1}").status_code == 403
    for i in range(400):
        fresh.setup(_wrong(owner_code), peer=f"2a01:4f8:1:{i:x}::1")
    logged = {m for r in fresh.records() for m in _CODE_RE.findall(r.getMessage())}
    assert logged == {owner_code}                     # one code, ever
    assert fresh.setup(owner_code, peer="192.168.1.50").status_code == 200


def test_the_owner_behind_a_shared_address_is_not_locked_out_by_a_few_wrong_codes(fresh):
    """(Security review M2.)  Behind a proxy that isn't trusted every visitor
    has the proxy's address: 5 wrong codes from it used to lock the owner out
    for 15 minutes."""
    code = fresh.code()
    for _ in range(5):
        assert fresh.setup(_wrong(code), peer="172.17.0.1").status_code == 403
    r = fresh.setup(code, peer="172.17.0.1")
    assert r.status_code == 200, r.text


def test_the_wrong_code_delay_is_waited_outside_the_lock(fresh, monkeypatch):
    """Each wrong code is answered after WRONG_CODE_DELAY_SEC — the guesser
    waits, nobody else: 4 at once take one delay, not four, and the owner's
    right code sent meanwhile is answered before them."""
    monkeypatch.setattr(setup_code, "WRONG_CODE_DELAY_SEC", 0.4)
    code = fresh.code()

    async def run():
        done = {}

        async def one(name, cd, peer):
            transport = httpx.ASGITransport(app=fresh.app, client=(peer, 4000))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                r = await c.post("/api/auth/setup", json={
                    "code": cd, "username": "owner", "password": _PW})
                done[name] = (r.status_code, time.monotonic() - t0)
        t0 = time.monotonic()
        wrong = [asyncio.create_task(one(f"w{i}", _wrong(code), f"10.5.0.{i}")) for i in range(1, 5)]
        await asyncio.sleep(0.05)
        await one("owner", code, "198.51.100.7")
        await asyncio.gather(*wrong)
        return done
    done = asyncio.run(run())
    assert done["owner"][0] == 200 and done["owner"][1] < 0.35, done
    wrong = [v for k, v in done.items() if k != "owner"]
    assert all(s == 403 and 0.4 <= t < 0.75 for s, t in wrong), done


def test_the_owner_gets_in_during_a_sustained_wrong_code_flood(fresh, monkeypatch):
    """(Security review N1.)  30 connections keep sending wrong codes (each
    from another address, the real 0.5 s delay); the owner's right code is
    answered 200 at once — it used to get 503 every time behind the queue."""
    monkeypatch.setattr(setup_code, "WRONG_CODE_DELAY_SEC", 0.5)
    code = fresh.code()

    async def run():
        n = 0
        stop = time.monotonic() + 3.0

        async def one(cd, peer):
            transport = httpx.ASGITransport(app=fresh.app, client=(peer, 1))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                return (await c.post("/api/auth/setup", json={
                    "code": cd, "username": "owner", "password": _PW})).status_code

        async def attacker():
            nonlocal n
            while time.monotonic() < stop:
                n += 1
                await one(_wrong(code), f"10.{n // 250 % 250}.{n % 250}.9")
        atk = [asyncio.create_task(attacker()) for _ in range(30)]
        await asyncio.sleep(1.0)                       # the flood is going
        t0 = time.monotonic()
        status = await one(code, "198.51.100.7")
        took = time.monotonic() - t0
        await asyncio.gather(*atk)
        return status, took, n
    status, took, n = asyncio.run(run())
    assert n >= 60, n
    assert status == 200 and took < 1.0, (status, took)


def test_a_burst_of_wrong_codes_at_once_is_counted_one_by_one(fresh, monkeypatch):
    """Sent concurrently from one client: the lock makes the 51st and later
    see the count — no burst slips past the limit.  (The bound on waiting
    requests lifted: that one is tested on its own.)"""
    code = fresh.code()

    async def burst():
        transport = httpx.ASGITransport(app=fresh.app, client=("10.9.9.9", 4000))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await asyncio.gather(*(c.post("/api/auth/setup", json={
                "code": _wrong(code), "username": "owner", "password": _PW})
                for _ in range(56)))
    codes = sorted(r.status_code for r in asyncio.run(burst()))
    assert codes.count(403) == 50 and codes.count(429) == 6, codes


def test_wrong_codes_do_not_flood_the_log(fresh):
    code = fresh.code()
    for i in range(30):
        fresh.setup(_wrong(code), peer=f"10.7.0.{i + 1}")
    wrong = [r for r in fresh.records() if "Wrong first-run setup code" in r.getMessage()]
    # first per client (30) — one line each; not more than that
    assert 0 < len(wrong) <= 30


# ── age, recovery setup, a users.json that can't be saved ───────────────────

def test_the_code_expires_after_24_hours(fresh, monkeypatch):
    """(Security review L1, N4.)"""
    code = fresh.code()
    msg = [r.getMessage() for r in fresh.records() if "First-run setup code" in r.getMessage()][-1]
    assert "Do not share this code" in msg and "24 hours" in msg
    # Wall clock (security review N4): the monotonic clock stands still while
    # the machine sleeps — here it doesn't move at all, the wall clock does.
    frozen, real = time.monotonic(), time.time
    monkeypatch.setattr(setup_code.time, "monotonic", lambda: frozen)
    monkeypatch.setattr(setup_code.time, "time", lambda: real() + 24 * 3600 + 5)
    assert fresh.client().get("/api/auth/status").json()["browser_setup"] is False
    r = fresh.setup(code)
    assert r.status_code == 409 and "expired" in r.json()["detail"]
    assert fresh.store.count() == 0


def test_setup_with_accounts_but_no_enabled_admin_is_logged_as_a_recovery(tmp_data_dir, monkeypatch, caplog):
    """(Security review L2.)  The code is issued, the right code makes an
    admin, and the log says it was a recovery setup."""
    from soniqboom.api import users as api_users
    setup_code._reset_for_tests()
    monkeypatch.setattr(api_users, "_setup_gate", {"loop": None, "lock": None})
    store = UserStore(tmp_data_dir)
    store.create("adm", _PW, role="admin")
    store.create("ro", _PW, role="readonly")
    store._users[store.get_by_username("adm").id].enabled = False
    monkeypatch.setattr(users_mod, "_instance", store)
    caplog.set_level(logging.INFO)
    assert setup_code.at_start(store) is True
    msgs = [r.getMessage() for r in caplog.records]
    issued = [m for m in msgs if "First-run setup code" in m][-1]
    assert issued.startswith("No user account is an enabled administrator.")
    code = _CODE_RE.findall(issued)[-1]
    from soniqboom.main import app
    st = TestClient(app).get("/api/auth/status").json()
    assert st["has_any_user"] is True and st["browser_setup"] is True
    r = TestClient(app, client=("192.168.1.50", 5555)).post(
        "/api/auth/setup", json={"code": code, "username": "newboss", "password": _PW})
    assert r.status_code == 200 and r.json()["user"]["role"] == "admin"
    assert any("a recovery setup" in r.getMessage() for r in caplog.records)
    setup_code._reset_for_tests()


def test_a_users_json_that_cant_be_saved_is_503_and_keeps_the_code(fresh, monkeypatch):
    """(Security review L5.)"""
    from soniqboom.core.users import UsersFileUnreadable
    code = fresh.code()

    def boom(*a, **k):
        raise UsersFileUnreadable("users.json changed on disk and can't be read")
    monkeypatch.setattr(fresh.store, "create_first_admin", boom)
    r = fresh.setup(code)
    assert r.status_code == 503 and "users.json" in r.json()["detail"]
    assert setup_code.active()


# ── who can read the log ─────────────────────────────────────────────────────

def test_issuing_the_code_makes_the_log_and_a_new_data_dir_owner_only(tmp_path, monkeypatch):
    """(Security review M3.)  umask 022 left the log 0644 in a 0755 folder
    while it held the code.  Never adds a permission."""
    data = tmp_path / "data"
    log_dir = data / "log"
    log_dir.mkdir(parents=True)
    os.chmod(data, 0o755)
    os.chmod(log_dir, 0o755)
    live = log_dir / "soniqboom.log"
    live.write_text("")
    os.chmod(live, 0o644)
    old = log_dir / "soniqboom.log.1"
    old.write_text("")
    os.chmod(old, 0o400)                                   # tighter already: kept
    other = log_dir / "notes.txt"
    other.write_text("")
    os.chmod(other, 0o644)                                 # not a log file: untouched
    h = logging.FileHandler(str(live))
    root = logging.getLogger()
    root.addHandler(h)
    setup_code._reset_for_tests()
    try:
        setup_code.issue(data_dir=data)
    finally:
        root.removeHandler(h)
        h.close()
        setup_code._reset_for_tests()
    mode = lambda p: os.stat(p).st_mode & 0o777
    assert mode(live) == 0o600 and mode(log_dir) == 0o700
    assert mode(old) == 0o400 and mode(other) == 0o644
    assert mode(data) == 0o700                              # a first run: no users.json


def test_a_log_sent_to_dev_null_leaves_dev_alone(monkeypatch):
    """As root the device and /dev lost their permissions for everyone else."""
    touched = []
    monkeypatch.setattr(setup_code, "_owner_only", lambda p: touched.append(str(p)))
    h = logging.FileHandler(os.devnull)
    root = logging.getLogger()
    root.addHandler(h)
    try:
        setup_code._restrict_log_files()
    finally:
        root.removeHandler(h)
        h.close()
    assert not [p for p in touched if p == "/dev" or p.startswith("/dev/")]


def test_an_existing_data_dir_with_accounts_keeps_its_permissions(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "users.json").write_text("{}")
    os.chmod(data, 0o750)
    setup_code._reset_for_tests()
    try:
        setup_code.issue(data_dir=data)
    finally:
        setup_code._reset_for_tests()
    assert os.stat(data).st_mode & 0o777 == 0o750


# ── races ────────────────────────────────────────────────────────────────────

def test_two_right_requests_at_once_make_exactly_one_admin(fresh):
    code = fresh.code()

    async def pair():
        transport = httpx.ASGITransport(app=fresh.app, client=("10.3.0.1", 4000))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await asyncio.gather(*(c.post("/api/auth/setup", json={
                "code": code, "username": name, "password": _PW})
                for name in ("first", "second")))
    got = sorted(r.status_code for r in asyncio.run(pair()))
    assert got == [200, 409]
    assert len(fresh.admins_on_disk()) == 1


def test_two_stores_racing_create_first_admin_make_one(tmp_data_dir):
    """Two processes (two stores on one data dir): the users.json flock and
    the merge decide — one admin, the other refused."""
    a, b = UserStore(tmp_data_dir), UserStore(tmp_data_dir)
    out, gate = {}, threading.Barrier(2)

    def run(st, name):
        gate.wait()
        try:
            st.create_first_admin(name, _PW)
            out[name] = "ok"
        except FirstAdminExists:
            out[name] = "refused"
    ts = [threading.Thread(target=run, args=(a, "alpha")),
          threading.Thread(target=run, args=(b, "beta"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out.values()) == ["ok", "refused"]
    doc = json.loads((tmp_data_dir / "users.json").read_text())
    assert [u["role"] for u in doc["users"]] == ["admin"]


# ── where the code may appear ────────────────────────────────────────────────

def test_the_log_viewer_is_closed_before_the_first_admin_and_masks_the_code(fresh, monkeypatch):
    code = fresh.code()
    log_dir = fresh.data_dir / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "soniqboom.log").write_text(
        f"2026-12-11 10:00:00 WARNING soniqboom.core.setup_code — First-run setup code: {code} — open\n")
    anon = fresh.client()
    r = anon.get("/api/admin/logs")
    assert r.status_code == 401                       # (before: open to anyone, pre-admin)
    assert code not in r.text
    # Once the admin exists, the admin's viewer shows the line with the code masked.
    c = fresh.client()
    assert c.post("/api/auth/setup", json={"code": code, "username": "owner",
                                           "password": _PW}).status_code == 200
    r = c.get("/api/admin/logs")
    assert r.status_code == 200
    assert code not in r.text and "First-run setup code: ****-****-****" in r.text


def test_no_answer_carries_the_code(fresh):
    code = fresh.code()
    c = fresh.client()
    texts = [c.get("/api/auth/status").text,
             fresh.setup(_wrong(code)).text,
             fresh.setup(code, username="x").text,
             c.post("/api/auth/register", json={"username": "abc", "password": _PW}).text,
             c.post("/api/auth/login", json={"username": "abc", "password": _PW}).text]
    for t in texts:
        assert code not in t and code.replace("-", "") not in t
