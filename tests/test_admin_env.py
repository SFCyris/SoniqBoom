# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The first administrator from the environment (``core/admin_env``,
``SONIQBOOM_ADMIN_USER`` + ``_PASSWORD_FILE`` / ``_PASSWORD``): made only
while no administrator exists, never a password reset, the password never
in the log, and the setup code issued whenever the variables don't make
one."""
from __future__ import annotations

import logging
import threading

import pytest

from soniqboom.core import admin_env, setup_code
from soniqboom.core.users import UserStore

PW = "Env-admin-pass-1"


@pytest.fixture()
def store(tmp_data_dir, caplog):
    setup_code._reset_for_tests()
    caplog.set_level(logging.DEBUG)
    yield UserStore(tmp_data_dir)
    setup_code._reset_for_tests()


def _start(store, env):
    """What the lifespan does: the variables, then the setup code."""
    made = admin_env.ensure_from_env(store, env)
    issued = setup_code.at_start(store)
    return made, issued


def _log(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def test_cold_user_and_file_make_the_admin_and_no_code(store, tmp_path, caplog):
    f = tmp_path / "secret"
    f.write_text(PW + "\n")
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "umbrel",
                                  "SONIQBOOM_ADMIN_PASSWORD_FILE": str(f)})
    assert made == "umbrel" and issued is False and setup_code.active() is False
    u = store.get_by_username("umbrel")
    assert u.role == "admin" and u.enabled and store.has_any_admin()
    assert store.authenticate("umbrel", PW) is not None          # (the line break dropped)
    assert store.authenticate("umbrel", PW + "\n") is None
    assert PW not in _log(caplog)
    # (on disk: a later process sees the same admin)
    assert UserStore(store._data_dir).get_by_username("umbrel").role == "admin"


def test_cold_plain_password_and_it_leaves_the_environment(store, caplog):
    env = {"SONIQBOOM_ADMIN_USER": "owner", "SONIQBOOM_ADMIN_PASSWORD": PW}
    made, issued = _start(store, env)
    assert made == "owner" and issued is False
    assert "SONIQBOOM_ADMIN_PASSWORD" not in env and env["SONIQBOOM_ADMIN_USER"] == "owner"
    assert store.authenticate("owner", PW) is not None
    assert PW not in _log(caplog)


def test_warm_admin_exists_other_credentials_change_nothing(store, tmp_path, caplog):
    store.create_first_admin("owner", PW)
    f = tmp_path / "secret"
    f.write_text("Another-pass-22")
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "owner",
                                  "SONIQBOOM_ADMIN_PASSWORD_FILE": str(f)})
    assert made is None and issued is False
    assert store.authenticate("owner", PW) is not None            # (the old password)
    assert store.authenticate("owner", "Another-pass-22") is None
    made, _ = _start(store, {"SONIQBOOM_ADMIN_USER": "second",
                             "SONIQBOOM_ADMIN_PASSWORD": "Another-pass-22"})
    assert made is None and store.get_by_username("second") is None
    assert [u.username for u in store.list_users()] == ["owner"]
    infos = [r for r in caplog.records if "ignored: an administrator exists" in r.getMessage()]
    assert len(infos) == 2 and all(r.levelno == logging.INFO for r in infos)
    assert "Another-pass-22" not in _log(caplog)


def test_the_file_wins_over_the_plain_variable(store, tmp_path, caplog):
    f = tmp_path / "secret"
    f.write_text("From-the-file-1\r\n")
    made, _ = _start(store, {"SONIQBOOM_ADMIN_USER": "owner",
                             "SONIQBOOM_ADMIN_PASSWORD_FILE": str(f),
                             "SONIQBOOM_ADMIN_PASSWORD": "From-the-variable-1"})
    assert made == "owner"
    assert store.authenticate("owner", "From-the-file-1") is not None
    assert store.authenticate("owner", "From-the-variable-1") is None
    assert any("the password is read from the file" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)
    log = _log(caplog)
    assert "From-the-file-1" not in log and "From-the-variable-1" not in log


@pytest.mark.parametrize("env,reason", [
    ({"SONIQBOOM_ADMIN_USER": "owner"}, "neither"),
    ({"SONIQBOOM_ADMIN_PASSWORD": PW}, "is not set"),
    ({"SONIQBOOM_ADMIN_USER": "owner", "SONIQBOOM_ADMIN_PASSWORD_FILE": "/nonexistent/sb-secret"},
     "could not be read"),
    ({"SONIQBOOM_ADMIN_USER": "x", "SONIQBOOM_ADMIN_PASSWORD": PW}, "Username"),
    ({"SONIQBOOM_ADMIN_USER": "owner", "SONIQBOOM_ADMIN_PASSWORD": ""}, "neither"),
])
def test_a_missing_half_or_bad_value_makes_none_and_the_code_is_issued(store, caplog, env, reason):
    made, issued = _start(store, dict(env))
    assert made is None and not store.has_any()
    assert issued is True and setup_code.active()
    hit = [r for r in caplog.records if r.getMessage().startswith("SONIQBOOM_ADMIN_* not used")]
    assert len(hit) == 1 and reason in hit[0].getMessage(), _log(caplog)
    assert PW not in _log(caplog)
    assert any("First-run setup code:" in r.getMessage() for r in caplog.records)


def test_a_weak_password_makes_none_and_the_code_is_issued(store, caplog, monkeypatch):
    import soniqboom.config as config
    monkeypatch.setattr(config, "is_strong_passwords_required", lambda: True)
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "owner",
                                  "SONIQBOOM_ADMIN_PASSWORD": "weakpw"})
    assert made is None and issued is True and not store.has_any()
    assert "weakpw" not in _log(caplog)
    assert any("SONIQBOOM_ADMIN_* not used for 'owner'" in r.getMessage() for r in caplog.records)


def test_nothing_set_is_silent(store, caplog):
    assert admin_env.ensure_from_env(store, {}) is None
    assert "SONIQBOOM_ADMIN" not in _log(caplog)


def test_recovery_makes_none(store, caplog, monkeypatch):
    monkeypatch.setattr(type(store), "recovery_required", property(lambda self: True))
    assert admin_env.ensure_from_env(store, {"SONIQBOOM_ADMIN_USER": "owner",
                                             "SONIQBOOM_ADMIN_PASSWORD": PW}) is None
    assert any("could not be read" in r.getMessage() for r in caplog.records)
    assert not store.list_users()


def test_two_concurrent_starts_make_one_admin(tmp_data_dir, caplog):
    """Two processes (two stores on one data folder) at once: one admin —
    ``create_first_admin`` judges it under the users.json lock."""
    caplog.set_level(logging.INFO)
    a, b = UserStore(tmp_data_dir), UserStore(tmp_data_dir)
    out = {}
    barrier = threading.Barrier(2)

    def run(name, st, user):
        barrier.wait()
        out[name] = admin_env.ensure_from_env(st, {"SONIQBOOM_ADMIN_USER": user,
                                                   "SONIQBOOM_ADMIN_PASSWORD": PW})
    ts = [threading.Thread(target=run, args=("a", a, "alpha")),
          threading.Thread(target=run, args=("b", b, "bravo"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    made = [v for v in out.values() if v]
    assert len(made) == 1, out
    on_disk = UserStore(tmp_data_dir)
    assert [u.username for u in on_disk.list_users() if u.role == "admin"] == made
    assert PW not in _log(caplog)


def test_main_calls_it_before_the_setup_code():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "soniqboom" / "main.py").read_text(encoding="utf-8")
    i = src.index("admin_env.ensure_from_env(_users)")
    j = src.index("setup_code.at_start(_users")
    assert i < j


def test_accounts_without_an_enabled_admin_a_recovery_setup(store, caplog):
    """Accounts exist, none an enabled administrator: the variables make one
    (as the setup code would), logged as a recovery; a disabled admin with
    the same name is never changed (its name is taken: the code is issued)."""
    store.create("old-admin", PW, role="admin")
    store.create("listener", PW, role="readonly")
    store._users[store.get_by_username("old-admin").id].enabled = False
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "old-admin",
                                  "SONIQBOOM_ADMIN_PASSWORD": "Another-pass-33"})
    assert made is None and issued is True
    assert store.authenticate("old-admin", "Another-pass-33") is None
    assert "Another-pass-33" not in _log(caplog)
    setup_code._reset_for_tests()
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "new-admin",
                                  "SONIQBOOM_ADMIN_PASSWORD": "Another-pass-33"})
    assert made == "new-admin" and issued is False
    assert any("a recovery setup; 2 account(s) existed" in r.getMessage() for r in caplog.records)


def test_an_oversized_password_file_is_refused(store, tmp_path, caplog):
    f = tmp_path / "big"
    f.write_text("x" * 5000)
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "owner",
                                  "SONIQBOOM_ADMIN_PASSWORD_FILE": str(f)})
    assert made is None and issued is True and not store.has_any()
    assert "x" * 50 not in _log(caplog)


def test_a_password_put_in_the_file_variable_is_never_logged(store, caplog, capsys):
    """M1: ``SONIQBOOM_ADMIN_PASSWORD_FILE=<the password>`` (a common Docker
    slip) — the line names the variable, not its value."""
    secret = "Hunter2-SecretPw"
    made, issued = _start(store, {"SONIQBOOM_ADMIN_USER": "boss",
                                  "SONIQBOOM_ADMIN_PASSWORD_FILE": secret})
    assert made is None and issued is True and not store.has_any()
    hit = [r for r in caplog.records if r.getMessage().startswith("SONIQBOOM_ADMIN_* not used")]
    assert len(hit) == 1 and "SONIQBOOM_ADMIN_PASSWORD_FILE" in hit[0].getMessage()
    assert "could not be read" in hit[0].getMessage()
    assert secret not in _log(caplog)
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err


@pytest.mark.parametrize("pw,warned", [("abc", True), ("lowercaseonly12", True), (PW, False)])
def test_a_password_that_is_not_strong_is_made_with_a_warning(store, caplog, pw, warned):
    """L1: with "Require strong passwords" off a weak password still makes the
    account, with a warning that never holds the password."""
    made, _issued = _start(store, {"SONIQBOOM_ADMIN_USER": "owner",
                                   "SONIQBOOM_ADMIN_PASSWORD": pw})
    assert made == "owner"
    weak = [r for r in caplog.records if "is not strong" in r.getMessage()]
    assert bool(weak) is warned, _log(caplog)
    if weak:
        assert weak[0].levelno == logging.WARNING
    assert pw not in _log(caplog)
