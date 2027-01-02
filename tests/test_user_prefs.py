# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The account's page preferences (``User.prefs``, ``UserStore.set_prefs``,
``GET/PUT /api/me/prefs``): a whitelist of keys and values, per account, any
role, kept on the account's record (so it goes with the account and with a
backup of users.json), merged key by key."""
from __future__ import annotations

import json
import threading

import pytest

from test_home_api import PW, home  # noqa: F401 — home: a fixture

DEFAULTS = {"home_scope": None, "home_start_hidden": False,
            "view_scope": None, "autoplay": True,
            "voices_open_self": True, "voices_opened": False,
            "genre_names_web": False, "first_run_done": False,
            "phone_card_hidden": False}


def test_defaults_then_a_partial_change(home):
    r = home.as_("lis").get("/api/me/prefs")
    assert r.status_code == 200 and r.json() == DEFAULTS
    r = home.as_("lis").put("/api/me/prefs", json={"home_scope": "online"})
    assert r.status_code == 200 and r.json() == {**DEFAULTS, "home_scope": "online"}
    r = home.as_("lis").put("/api/me/prefs", json={"home_start_hidden": True})
    assert r.json() == {**DEFAULTS, "home_scope": "online", "home_start_hidden": True}
    r = home.as_("lis").put("/api/me/prefs", json={"autoplay": False, "view_scope": "mine"})
    assert r.json() == {**DEFAULTS, "home_scope": "online", "home_start_hidden": True,
                        "autoplay": False, "view_scope": "mine"}
    r = home.as_("lis").put("/api/me/prefs", json={"autoplay": None, "view_scope": None})
    r = home.as_("lis").put("/api/me/prefs", json={"home_scope": None})          # (a reset)
    assert r.json() == {**DEFAULTS, "home_start_hidden": True}
    assert home.as_("lis").get("/api/me/prefs").json() == r.json()


@pytest.mark.parametrize("body", [
    {"home_scope": "everything"}, {"home_scope": 1}, {"home_start_hidden": 1},
    {"home_start_hidden": "true"}, {"view_scope": "everything"}, {"autoplay": 1},
    {"home_scope": ["mine"]}, {"no_such_pref": True},
    [], "mine",
])
def test_unknown_keys_and_values_are_refused(home, body):
    r = home.as_("lis").put("/api/me/prefs", json=body)
    assert r.status_code == 422, (body, r.status_code, r.text)
    assert home.as_("lis").get("/api/me/prefs").json() == DEFAULTS


def test_one_bad_key_changes_nothing(home):
    r = home.as_("lis").put("/api/me/prefs", json={"home_scope": "all", "nope": 1})
    assert r.status_code == 422
    assert home.as_("lis").get("/api/me/prefs").json() == DEFAULTS


def test_per_account_and_readonly_may_set_them(home):
    assert home.as_("ro").put("/api/me/prefs", json={"home_scope": "all"}).status_code == 200
    assert home.as_("ro").get("/api/me/prefs").json()["home_scope"] == "all"
    assert home.as_("lis").get("/api/me/prefs").json() == DEFAULTS
    c = home.c
    c.cookies.clear()
    assert c.get("/api/me/prefs").status_code == 401
    assert c.put("/api/me/prefs", json={"home_scope": "all"}).status_code == 401


def test_not_in_the_public_account_record(home):
    home.users.set_prefs(home.accts["lis"].id, {"home_scope": "mine"})
    me = home.as_("lis").get("/api/auth/me").json()["user"]
    assert "prefs" not in me
    users = home.as_("adm").get("/api/users").json()
    assert all("prefs" not in u for u in (users if isinstance(users, list) else users["users"]))


def test_kept_on_the_record_across_a_reload(home, tmp_data_dir):
    from soniqboom.core.users import UserStore
    home.users.set_prefs(home.accts["lis"].id, {"home_scope": "online",
                                                "home_start_hidden": True})
    doc = json.loads((tmp_data_dir / "users.json").read_text())
    rec = next(u for u in doc["users"] if u["username"] == "lis")
    assert rec["prefs"] == {"home_scope": "online", "home_start_hidden": True}
    other = UserStore(tmp_data_dir)
    assert other.get_by_username("lis").prefs == rec["prefs"]
    assert other.get_by_username("adm").prefs is None


def test_gone_with_the_account(home, tmp_data_dir):
    us = home.users
    u = us.create("tmpuser", PW, "edit")
    us.set_prefs(u.id, {"home_scope": "all"})
    us.delete(u.id)
    with pytest.raises(KeyError):
        us.set_prefs(u.id, {"home_scope": "all"})
    again = us.create("tmpuser", PW, "edit")
    assert again.prefs is None
    doc = (tmp_data_dir / "users.json").read_text()
    assert doc.count('"home_scope": "all"') == 0


def test_concurrent_changes_of_different_keys_keep_both(home):
    us = home.users
    uid = home.accts["lis"].id
    go = threading.Barrier(8)

    def put(patch):
        go.wait()
        for _ in range(20):
            us.set_prefs(uid, patch)
    ts = [threading.Thread(target=put, args=({"home_scope": "online"},)) for _ in range(4)]
    ts += [threading.Thread(target=put, args=({"home_start_hidden": True},)) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert us.get(uid).prefs == {"home_scope": "online", "home_start_hidden": True}
    from soniqboom.core.users import UserStore
    assert UserStore(us._data_dir).get(uid).prefs == {"home_scope": "online",
                                                       "home_start_hidden": True}


def test_concurrent_requests_keep_both(home):
    import concurrent.futures as cf
    from fastapi.testclient import TestClient

    import soniqboom.main as main
    tok = home.tokens["lis"]

    def put(body):
        c = TestClient(main.app, base_url="http://testserver")
        c.cookies.set("sb_session", tok)
        return c.put("/api/me/prefs", json=body).status_code
    with cf.ThreadPoolExecutor(4) as ex:
        codes = list(ex.map(put, [{"home_scope": "all"}, {"home_start_hidden": True}] * 4))
    assert codes == [200] * 8
    assert home.as_("lis").get("/api/me/prefs").json() == {**DEFAULTS, "home_scope": "all",
                                                           "home_start_hidden": True}


def test_a_record_of_the_previous_version_loads(tmp_data_dir):
    from soniqboom.core.users import UserStore
    us = UserStore(tmp_data_dir)
    u = us.create("old", PW, "admin")
    p = tmp_data_dir / "users.json"
    doc = json.loads(p.read_text())
    for rec in doc["users"]:
        rec.pop("prefs", None)
    p.write_text(json.dumps(doc))
    again = UserStore(tmp_data_dir)
    assert again.get(u.id).prefs is None
    assert again.set_prefs(u.id, {"home_scope": "mine"}) == {**DEFAULTS, "home_scope": "mine"}


def test_unknown_stored_values_are_dropped_on_load():
    from soniqboom.models.user import User
    rec = {"id": "x", "username": "x", "password_hash": "h", "role": "edit",
           "created_at": 0, "prefs": {"home_scope": "bogus", "home_start_hidden": True,
                                      "later_key": 3}}
    assert User.from_storage(rec).prefs == {"home_start_hidden": True}
    rec["prefs"] = "nonsense"
    assert User.from_storage(rec).prefs is None
    rec["prefs"] = {"home_start_hidden": False}              # (a default: not kept)
    assert User.from_storage(rec).prefs is None


def test_an_oversized_prefs_body_is_refused(home):
    from soniqboom import main
    assert main._body_limit("/api/me/prefs") == main._BODY_MAX_PREFS == 4096
    pad = " " * main._BODY_MAX_PREFS
    big = ('{"home_scope": "all"' + pad + "}").encode()
    r = home.as_("lis").put("/api/me/prefs", content=big,
                            headers={"content-type": "application/json"})
    assert r.status_code == 413
    # (chunked, no Content-Length: refused while read)
    def chunks():
        yield b'{"home_scope": "all"'
        for _ in range(4):
            yield b" " * 2048
        yield b"}"
    r = home.as_("lis").put("/api/me/prefs", content=chunks(),
                            headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert home.as_("lis").get("/api/me/prefs").json() == DEFAULTS
    # (a normal body still goes through)
    assert home.as_("lis").put("/api/me/prefs", json={"home_scope": "all"}).status_code == 200


# ── the UX8 batch's keys (W0: models/user.py PREFS) ──────────────────────────

_BATCH_BOOLS = ("autoplay", "voices_open_self", "voices_opened", "genre_names_web",
                "first_run_done", "phone_card_hidden")


def test_the_batch_keys_have_their_defaults():
    from soniqboom.models.user import PREFS, PREFS_DEFAULTS, prefs_view
    assert set(_BATCH_BOOLS) | {"view_scope"} <= set(PREFS)
    view = prefs_view(None)
    assert view["view_scope"] is None and view["autoplay"] is True
    assert view["voices_open_self"] is True and view["voices_opened"] is False
    assert view["genre_names_web"] is False and view["first_run_done"] is False
    assert view["phone_card_hidden"] is False
    assert view == PREFS_DEFAULTS == DEFAULTS


@pytest.mark.parametrize("key", _BATCH_BOOLS)
def test_each_batch_bool_takes_a_bool_and_none(home, key):
    for val in (not DEFAULTS[key], DEFAULTS[key], None):
        r = home.as_("lis").put("/api/me/prefs", json={key: val})
        assert r.status_code == 200, (key, val, r.text)
        want = DEFAULTS[key] if val is None else val
        assert r.json()[key] is want
    # (a reset, or the default itself: nothing kept on the record)
    assert home.users.get_by_username("lis").prefs is None


@pytest.mark.parametrize("key", _BATCH_BOOLS)
@pytest.mark.parametrize("bad", [1, 0, "true", "yes", [True], {"on": True}])
def test_each_batch_bool_refuses_other_values(home, key, bad):
    r = home.as_("lis").put("/api/me/prefs", json={key: bad})
    assert r.status_code == 422, (key, bad, r.status_code)
    assert home.as_("lis").get("/api/me/prefs").json() == DEFAULTS


@pytest.mark.parametrize("val", ["mine", "online", "all"])
def test_view_scope_takes_its_three_values(home, val):
    r = home.as_("ro").put("/api/me/prefs", json={"view_scope": val})
    assert r.status_code == 200 and r.json()["view_scope"] == val
    assert home.as_("lis").get("/api/me/prefs").json()["view_scope"] is None   # (per account)


@pytest.mark.parametrize("bad", ["Mine", "", "everything", True, 1, ["mine"]])
def test_view_scope_refuses_other_values(home, bad):
    assert home.as_("lis").put("/api/me/prefs", json={"view_scope": bad}).status_code == 422


def test_a_stored_record_with_batch_values_round_trips(tmp_data_dir):
    from soniqboom.core.users import UserStore
    us = UserStore(tmp_data_dir)
    u = us.create("someone", PW, "edit")
    us.set_prefs(u.id, {"autoplay": False, "view_scope": "online", "first_run_done": True,
                        "phone_card_hidden": True})
    again = UserStore(tmp_data_dir).get_by_username("someone")
    assert again.prefs == {"autoplay": False, "view_scope": "online", "first_run_done": True,
                           "phone_card_hidden": True}
