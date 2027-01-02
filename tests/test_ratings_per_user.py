# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-user track ratings (GitHub #53, database V3).

Every account rates tracks for itself — the web lists, the phone, Subsonic
``setRating`` / ``userRating`` — and the average of everyone's rating is
derived (``averageRating``, Track Info), never edited.  Top Rated, the
``rating:`` search, the mixes and the Subsonic ``highest`` album list read the
signed-in user's own ratings.  Converting a V2 database (one shared rating per
track) gives every account — and every bucket a restored backup keeps aside —
a copy of the shared ratings, after a backup.
"""
from __future__ import annotations

import asyncio
import copy
import json
import types
from pathlib import Path

import pytest

from soniqboom.core import merger, persistence
from soniqboom.core.persistence import DB_VERSION, DatabaseVersionError
from soniqboom.core.store import TrackStore
from soniqboom.core.user_data import (NO_USER, OWNER_CONFIG_KEY, PENDING_CONFIG_KEY,
                                      RATING_COPY_KEY, average, claim_pending, claim_unowned)

ANN, BOB, RO = "uid-ann", "uid-bob", "uid-ro"


@pytest.fixture()
def fresh_store():
    from soniqboom.core import store as store_mod
    old = store_mod._store
    store_mod._store = None
    yield
    store_mod._store = old
    persistence.release_library()


def _lib_store(n: int = 4) -> TrackStore:
    st = TrackStore()
    st._aof_append = lambda *a, **k: None
    for i in range(n):
        st.upsert_track({"id": f"t{i}", "path": f"/m/t{i}.mp3", "title": f"t{i}",
                         "added_at": i})
    return st


def _users(d: Path, *recs) -> None:
    users = [{"id": uid, "username": name, "password_hash": "x", "role": role,
              "created_at": created, "enabled": True}
             for uid, name, role, created in recs]
    (d / "users.json").write_text(json.dumps({"users": users}))


def _backups(d: Path) -> list[Path]:
    root = d / "backups"
    return sorted(p for p in root.iterdir() if not p.name.startswith(".")) if root.exists() else []


# ── the model ────────────────────────────────────────────────────────────────

def test_each_user_has_their_own_rating_and_the_average_is_everyones(monkeypatch):
    monkeypatch.setattr("soniqboom.core.user_data.AVERAGE_MIN_RATERS", 1)   # the averaging (threshold: test_ratings_per_user)
    st = _lib_store()
    aof: list = []
    st._aof_append = lambda op, **kw: aof.append((op, kw))
    st.set_rating("t0", 5, uid=ANN)
    st.set_rating("t0", 2, uid=BOB)
    st.set_rating("t1", 4, uid=BOB)
    assert (st.get_rating("t0", uid=ANN), st.get_rating("t0", uid=BOB)) == (5, 2)
    assert st.get_rating("t1", uid=ANN) == 0 and st.get_rating("t0", uid=RO) == 0
    assert st.get_all_ratings(uid=ANN) == {"t0": 5}
    assert st.get_ratings_batch(["t0", "t1", "t2"], uid=BOB) == {"t0": 2, "t1": 4}
    assert st.average_rating("t0") == (3.5, 2) and st.average_rating("t1") == (4.0, 1)
    assert st.average_rating("t2") is None
    assert st.rated_track_ids() == {"t0", "t1"}
    assert aof[0] == ("set_rating", {"id": "t0", "rating": 5, "uid": ANN})
    st.set_rating("t0", 0, uid=ANN)                         # 0 removes; an empty map goes
    assert ANN not in st._ratings and st.average_rating("t0") == (2.0, 1)
    with pytest.raises(TypeError):
        st.set_rating("t0", 3)                              # (no user: refused)
    # one decimal: 5, 4, 4 → 4.3
    r = {"a": {"x": 5}, "b": {"x": 4}, "c": {"x": 4}, "d": {"y": 1}}
    assert average(r, "x") == (4.3, 3) and average(r, "z") is None
    # a bucket kept aside for an account to come doesn't count
    assert average({**r, "import:old": {"x": 1}}, "x") == (4.3, 3)


def test_a_rating_of_a_deleted_account_is_not_stored_and_deletion_drops_them(monkeypatch):
    monkeypatch.setattr("soniqboom.core.user_data.AVERAGE_MIN_RATERS", 1)   # the averaging (threshold: test_ratings_per_user)
    st = _lib_store()
    aof: list = []
    st._aof_append = lambda op, **kw: aof.append((op, kw))
    st.set_rating("t0", 4, uid=ANN)
    st.set_rating("t0", 2, uid=BOB)
    seq = st._rating_seq
    assert st.delete_user_data(ANN) == {"play_stats": 0, "history": 0, "ratings": 1}
    assert st._rating_seq > seq
    assert st.average_rating("t0") == (2.0, 1)
    st.set_rating("t1", 5, uid=ANN)                         # (in flight after the delete)
    assert ANN not in st._ratings and aof[-1] == ("delete_user_data", {"uid": ANN})


def test_moving_a_users_data_keeps_the_targets_own_ratings():
    st = _lib_store()
    st.set_rating("t0", 1, uid=NO_USER)
    st.set_rating("t1", 3, uid=NO_USER)
    st.set_rating("t0", 5, uid=ANN)
    assert st.move_user_data(NO_USER, ANN)
    assert st.get_all_ratings(uid=ANN) == {"t0": 5, "t1": 3}      # ann's own t0 stays
    assert NO_USER not in st._ratings
    assert not st.move_user_data(NO_USER, ANN)                     # nothing left


def test_a_remap_moves_each_users_rating():
    st = _lib_store()
    st.set_rating("t0", 4, uid=ANN)
    st.set_rating("t0", 1, uid=BOB)
    st.set_rating("t3", 2, uid=BOB)
    counts = st.remap_track_ids({"t0": "n0"})
    assert counts["ratings"] == 2
    assert st.get_all_ratings(uid=ANN) == {"n0": 4}
    assert st.get_all_ratings(uid=BOB) == {"n0": 1, "t3": 2}
    st.remap_track_ids({"t3": "n0"}, keep_both=True)               # bob has both: kept
    assert st.get_all_ratings(uid=BOB) == {"n0": 1, "t3": 2}


# ── the journal: replay, merge, rollback ─────────────────────────────────────

def _ops(st: TrackStore) -> None:
    st.set_rating("t0", 5, uid=ANN)
    st.set_rating("t0", 2, uid=BOB)
    st.set_rating("t1", 3, uid=NO_USER)
    st.set_rating("t2", 4, uid=BOB)
    st.set_rating("t2", 0, uid=BOB)
    st.remap_track_ids({"t0": "n0"})
    st.set_config(OWNER_CONFIG_KEY, ANN)
    st.move_user_data(NO_USER, ANN)
    st.set_rating("t3", 1, uid="uid-carol")
    st.delete_user_data("uid-carol")


def test_replay_and_merge_give_the_live_stores_ratings():
    st = _lib_store()
    aof: list = []
    st._aof_append = lambda op, **kw: aof.append({"op": op, "ts": 1, **kw})
    _ops(st)
    state = {"db_version": DB_VERSION, "tracks": {}}
    for rec in aof:
        assert persistence._apply_entry_transactional(state, rec)
    live = json.loads(json.dumps(st.to_snapshot()))
    assert state["ratings"] == live["ratings"] == {ANN: {"n0": 5, "t1": 3}, BOB: {"n0": 2}}
    assert all(isinstance(r.get("uid"), str) for r in aof if r["op"] == "set_rating")


@pytest.mark.parametrize("entry", [
    {"op": "set_rating", "id": "a", "rating": 5, "uid": "u1"},
    {"op": "set_rating", "id": "a", "rating": 0, "uid": "u2"},       # (empties u2's map)
    {"op": "set_rating", "id": "z", "rating": 2, "uid": "u9"},       # (a new user)
    {"op": "set_rating", "id": "z", "rating": 2},                    # (uidless: the copies)
    {"op": "remap_track_ids", "mapping": {"a": "b"}},
    {"op": "remap_track_ids", "mapping": {"a": "b"}, "keep_both": True},
    {"op": "move_user_data", "src": "u2", "dst": "u1"},
    {"op": "delete_user_data", "uid": "u1"},
], ids=lambda e: f"{e['op']}-{e.get('uid', e.get('src', ''))}-{e.get('rating', '')}")
def test_every_rating_op_rolls_back_exactly(entry):
    base = {"db_version": DB_VERSION, "tracks": {},
            "ratings": {"u1": {"a": 3, "b": 4}, "u2": {"a": 1}},
            "play_stats": {}, "history": {}, "playlists": {}, "waveforms": {},
            "config": {RATING_COPY_KEY: ["u1", "u2"]}}
    state = copy.deepcopy(base)
    undo = persistence._entry_undo(state, entry)
    assert undo is not None
    merger._apply_entry(state, entry)
    assert state != base
    persistence._entry_restore(state, undo)
    assert state == base


def test_a_uidless_rating_record_reaches_every_copy_else_the_legacy_owner():
    state = {"config": {RATING_COPY_KEY: ["u1", "u2"]}}
    merger._apply_entry(state, {"op": "set_rating", "id": "a", "rating": 4})
    assert state["ratings"] == {"u1": {"a": 4}, "u2": {"a": 4}}
    state = {"config": {OWNER_CONFIG_KEY: "u1"}}
    merger._apply_entry(state, {"op": "set_rating", "id": "a", "rating": 4})
    assert state["ratings"] == {"u1": {"a": 4}}
    state = {}
    merger._apply_entry(state, {"op": "set_rating", "id": "a", "rating": 4})
    assert state["ratings"] == {"": {"a": 4}}


def test_a_v2_journal_record_asks_for_a_conversion(tmp_path):
    (tmp_path / "library.aof").write_text(
        json.dumps({"op": "set_rating", "ts": 1, "id": "a", "rating": 3}) + "\n")
    assert persistence._needs_upgrade(tmp_path, {"db_version": DB_VERSION}) == 2
    (tmp_path / "library.aof").write_text(
        json.dumps({"op": "set_rating", "ts": 1, "id": "a", "rating": 3, "uid": "u"}) + "\n")
    assert persistence._needs_upgrade(tmp_path, {"db_version": DB_VERSION}) is None
    with open(tmp_path / "library.aof", "a") as f:                 # (a V1 record wins)
        f.write(json.dumps({"op": "set_rating", "ts": 2, "id": "b", "rating": 1}) + "\n")
        f.write(json.dumps({"op": "record_play", "ts": 2, "id": "b"}) + "\n")
    assert persistence._needs_upgrade(tmp_path, {"db_version": DB_VERSION}) == 1
    # A V3-stamped file an older version wrote shared ratings into.
    (tmp_path / "library.aof").write_text("")
    assert persistence._needs_upgrade(
        tmp_path, {"db_version": DB_VERSION, "ratings": {"u": {"a": 1}, "b": 4}}) == 2


# ── V2 → V3 at a start ───────────────────────────────────────────────────────

def _v2(d: Path) -> None:
    """A V2 data directory: shared ratings in the snapshot and the AOF."""
    state = {
        "db_version": 2,
        "tracks": {t: {"id": t, "path": f"/m/{t}.mp3", "title": t} for t in ("t1", "t2", "t3")},
        "ratings": {"t1": 4, "t2": 5},
        "play_stats": {ANN: {"t1": {"count": 2, "last_played": 50}}},
        "history": {ANN: [{"track_id": "t1", "ts": 50}]},
        "config": {OWNER_CONFIG_KEY: ANN,
                   PENDING_CONFIG_KEY: {"import:old-carol": "carol"}},
    }
    (d / "library.json").write_text(json.dumps(state))
    with open(d / "library.aof", "w") as f:
        for r in ({"op": "set_rating", "ts": 60, "id": "t3", "rating": 2},
                  {"op": "set_rating", "ts": 61, "id": "t2", "rating": 0},
                  {"op": "record_play", "ts": 62, "id": "t3", "uid": BOB}):
            f.write(json.dumps(r) + "\n")


def test_a_v2_database_is_backed_up_and_every_account_gets_the_shared_ratings(
        tmp_path, fresh_store):
    from soniqboom.core.store import get_store
    _v2(tmp_path)
    _users(tmp_path, (ANN, "ann", "admin", 1.0), (BOB, "bob", "edit", 2.0),
           (RO, "ro", "readonly", 3.0))
    before = {n: (tmp_path / n).read_bytes() for n in ("library.json", "library.aof")}
    persistence.init_persistence(tmp_path)

    (bk,) = _backups(tmp_path)
    assert bk.name.startswith("db-v2-")
    for n, raw in before.items():
        assert (bk / n).read_bytes() == raw, n
    assert "V2" in (bk / "README.txt").read_text()

    snap = json.loads((tmp_path / "library.json").read_text())
    assert snap["db_version"] == DB_VERSION == 3
    # snapshot + the journal's shared changes (t3 rated, t2 cleared), for
    # every account and the bucket kept aside for carol
    want = {"t1": 4, "t3": 2}
    assert snap["ratings"] == {ANN: want, BOB: want, RO: want, "import:old-carol": want}
    assert RATING_COPY_KEY not in snap["config"]
    assert snap["play_stats"][BOB] == {"t3": {"count": 1, "last_played": 62}}
    assert (tmp_path / "library.aof").read_bytes() == b""
    st = get_store()
    # (the average: the three accounts — not carol's kept-aside copy)
    assert st.get_rating("t1", uid=RO) == 4 and st.average_rating("t1") == (4.0, 3)
    # Then they diverge.
    st._aof_append = lambda *a, **k: None
    st.set_rating("t1", 1, uid=RO)
    assert (st.get_rating("t1", uid=ANN), st.get_rating("t1", uid=RO)) == (4, 1)
    # A second start converts nothing more (no second backup).
    persistence.release_library()
    persistence.init_persistence(tmp_path)
    assert len(_backups(tmp_path)) == 1


def test_without_accounts_the_shared_ratings_wait_for_the_first_account(tmp_path, fresh_store):
    from soniqboom.core.store import get_store
    _v2(tmp_path)
    persistence.init_persistence(tmp_path)
    snap = json.loads((tmp_path / "library.json").read_text())
    # (the recorded owner names no account on disk — none can be read — so
    # the owner keeps them; with no owner at all, the no-user bucket)
    assert set(snap["ratings"]) == {ANN, "import:old-carol"}
    st = get_store()
    st._aof_append = lambda *a, **k: None
    st.set_config(OWNER_CONFIG_KEY, None)
    st._config.pop(OWNER_CONFIG_KEY, None)
    st.move_user_data(ANN, NO_USER)                               # (as with no owner)
    users = [types.SimpleNamespace(id="uid-first", username="first", role="admin",
                                   created_at=1.0, enabled=True)]
    assert claim_unowned(st, types.SimpleNamespace(list_users=lambda: users))
    assert st.get_all_ratings(uid="uid-first") == {"t1": 4, "t3": 2}
    assert NO_USER not in st._ratings


def test_unreadable_accounts_refuse_the_conversion(tmp_path, fresh_store, monkeypatch):
    from soniqboom.core.users import UserStore
    _v2(tmp_path)
    _users(tmp_path, (ANN, "ann", "admin", 1.0), (BOB, "bob", "edit", 2.0))
    before = (tmp_path / "library.json").read_bytes()
    real = UserStore._read_users_file
    monkeypatch.setattr(UserStore, "_read_users_file", staticmethod(
        lambda p: ("error", None, OSError(5, "EIO")) if p.name.startswith("users.json")
        else real(p)))
    with pytest.raises(DatabaseVersionError, match="accounts"):
        persistence.init_persistence(tmp_path)
    assert (tmp_path / "library.json").read_bytes() == before      # (only the backup made)
    persistence.release_library()
    monkeypatch.setattr(UserStore, "_read_users_file", staticmethod(real))
    persistence.init_persistence(tmp_path)                          # readable again: converts
    snap = json.loads((tmp_path / "library.json").read_text())
    assert snap["ratings"][BOB] == {"t1": 4, "t3": 2}
    assert len(_backups(tmp_path)) == 1                             # (the backup reused)


def test_a_bucket_the_journal_handed_over_gets_no_copy_again():
    """A V2 journal that hands a kept-aside bucket to its account, then holds
    a shared rating: the rating goes to the account, the bucket stays gone."""
    state = {"db_version": 2, "tracks": {}, "ratings": {"a": 5},
             "config": {PENDING_CONFIG_KEY: {"import:x": "bob"}}}
    recipients = persistence._rating_recipients(state, None, ANN)
    assert recipients == [ANN, "import:x"]
    persistence._upgrade_v2_to_v3(state, ANN, recipients)
    with persistence._rating_copies(state, recipients + [BOB]):
        for rec in ({"op": "move_user_data", "src": "import:x", "dst": BOB, "ts": 1},
                    {"op": "delete_config", "key": PENDING_CONFIG_KEY, "ts": 1},
                    {"op": "set_rating", "id": "b", "rating": 3, "ts": 2}):
            assert persistence._apply_entry_transactional(state, rec)
    assert state["ratings"] == {ANN: {"a": 5, "b": 3}, BOB: {"a": 5, "b": 3}}
    assert RATING_COPY_KEY not in state["config"]


def test_a_newer_database_is_refused(tmp_path, fresh_store):
    (tmp_path / "library.json").write_text(json.dumps(
        {"db_version": DB_VERSION + 1, "tracks": {"t": {"id": "t", "path": "/m/t"}}}))
    with pytest.raises(DatabaseVersionError):
        persistence.init_persistence(tmp_path)
    assert not _backups(tmp_path)


def test_the_export_reader_converts_in_memory_only(tmp_path):
    _v2(tmp_path)
    _users(tmp_path, (ANN, "ann", "admin", 1.0), (BOB, "bob", "edit", 2.0))
    before = (tmp_path / "library.json").read_bytes()
    state = persistence.read_library_state(tmp_path)
    assert state["ratings"][BOB] == {"t1": 4, "t3": 2}
    assert RATING_COPY_KEY not in state["config"]
    assert (tmp_path / "library.json").read_bytes() == before and not _backups(tmp_path)


# ── .sbz backups ─────────────────────────────────────────────────────────────

def test_a_v2_backup_gives_every_account_here_and_every_kept_aside_user_a_copy():
    payload = {"version": 2, "db_version": 2,
               "users_map": {"s-ann": "ann", "s-zed": "zed"},
               "data": {"db_version": 2, "tracks": {},
                        "ratings": {"a": 5, "b": 1},
                        "play_stats": {"s-zed": {"a": {"count": 1, "last_played": 1}}},
                        "history": {}, "config": {}}}
    data = persistence.import_backup_state(payload, accounts={"ann": "t-ann"},
                                           legacy_owner="t-ann",
                                           account_ids=["t-ann", "t-self"])
    assert data["db_version"] == DB_VERSION
    want = {"a": 5, "b": 1}
    assert data["ratings"] == {"t-ann": want, "t-self": want, "import:s-zed": want}
    assert data["config"][PENDING_CONFIG_KEY] == {"import:s-zed": "zed"}


def test_a_v1_backup_gives_every_account_here_a_copy():
    payload = {"version": 2, "data": {"tracks": {}, "ratings": {"a": 3},
                                      "play_stats": {"a": {"count": 1, "last_played": 1}}}}
    data = persistence.import_backup_state(copy.deepcopy(payload),
                                           accounts={"ann": "t-ann", "bob": "t-bob"},
                                           legacy_owner="t-ann")
    assert data["ratings"] == {"t-ann": {"a": 3}, "t-bob": {"a": 3}}
    assert data["play_stats"] == {"t-ann": {"a": {"count": 1, "last_played": 1}}}
    data = persistence.import_backup_state(copy.deepcopy(payload), accounts={},
                                           legacy_owner="")
    assert data["ratings"] == {"": {"a": 3}}                      # (no account yet)


def test_a_v2_backup_restored_before_any_account_keeps_a_copy_for_the_first():
    payload = {"version": 2, "db_version": 2, "users_map": {"s-zed": "zed"},
               "data": {"db_version": 2, "tracks": {}, "ratings": {"a": 2},
                        "play_stats": {"s-zed": {"a": {"count": 1, "last_played": 1}}},
                        "history": {}, "config": {}}}
    data = persistence.import_backup_state(payload, accounts={}, legacy_owner="",
                                           account_ids=[])
    assert data["ratings"] == {"": {"a": 2}, "import:s-zed": {"a": 2}}


def test_a_v3_backup_maps_ratings_by_user_name(fresh_store):
    from soniqboom.core.store import get_store
    payload = {"version": 2, "db_version": DB_VERSION,
               "users_map": {"s-ann": "Ann", "s-bob": "bob", "s-ann2": "ann"},
               "data": {"db_version": DB_VERSION, "tracks": {},
                        "ratings": {"s-ann": {"a": 5}, "s-ann2": {"a": 1, "b": 2},
                                    "s-bob": {"a": 3}, "": {"c": 4}},
                        "play_stats": {}, "history": {}, "config": {}}}
    data = persistence.import_backup_state(payload, accounts={"ann": "t-ann"},
                                           legacy_owner="t-ann")
    assert data["ratings"] == {"t-ann": {"a": 5, "b": 2},         # (the first one's a)
                               "import:s-bob": {"a": 3}, "": {"c": 4}}
    persistence.populate_store(data)
    st = get_store()
    st._aof_append = lambda *a, **k: None
    users = [types.SimpleNamespace(id="t-ann", username="ann", role="admin", created_at=1.0,
                                   enabled=True),
             types.SimpleNamespace(id="t-bob", username="bob", role="readonly", created_at=2.0,
                                   enabled=True)]
    assert claim_pending(st, types.SimpleNamespace(list_users=lambda: users))
    assert st.get_all_ratings(uid="t-bob") == {"a": 3}


# ── web API + Subsonic, two users ────────────────────────────────────────────

@pytest.fixture()
def apps(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from soniqboom.api import search, smart, subsonic, tracks
    from soniqboom.api import users as users_api
    from soniqboom.core import data as data_mod
    from soniqboom.core import store as store_mod
    from soniqboom.core import subsonic_state
    from soniqboom.core import users as core_users
    st = _lib_store(6)
    for mod in (store_mod, data_mod, smart, subsonic):
        monkeypatch.setattr(mod, "get_store", lambda: st)
    monkeypatch.setattr(store_mod, "_store", st)
    who = {"tok-ann": types.SimpleNamespace(id=ANN, username="ann", role="admin", enabled=True),
           "tok-bob": types.SimpleNamespace(id=BOB, username="bob", role="edit", enabled=True),
           "tok-ro": types.SimpleNamespace(id=RO, username="ro", role="readonly", enabled=True)}
    fake = types.SimpleNamespace(lookup_session=lambda tok: who.get(tok),
                                 has_any=lambda: True)
    monkeypatch.setattr(users_api, "get_user_store", lambda: fake)
    monkeypatch.setattr(core_users, "get_user_store", lambda: fake)
    subsonic_state.reset_state(tmp_path / "subsonic_state.json")
    by_name = {u.username: u for u in who.values()}
    monkeypatch.setattr(subsonic, "_require_user",
                        lambda request, *a, **k: by_name[request.query_params["u"]])
    monkeypatch.setattr(subsonic, "_require_user_no_cookie",
                        lambda request, *a, **k: by_name[request.query_params["u"]])
    web = FastAPI()
    for mod in (tracks, smart, search):
        web.include_router(mod.router, prefix="/api")
    sub = FastAPI()
    sub.include_router(subsonic.router)
    ns = types.SimpleNamespace(store=st, web=TestClient(web), sub=TestClient(sub))

    def rest(user, method, **params):
        r = ns.sub.get(f"/rest/{method}", params={"u": user, "f": "json", **params})
        assert r.status_code == 200, r.text
        return r.json()["subsonic-response"]
    ns.rest = rest
    ns.as_ = lambda name: {"sb_session": f"tok-{name}"}
    yield ns
    subsonic_state.reset_state()


def test_two_users_rate_one_track_differently_on_the_web_and_in_subsonic(monkeypatch, apps):
    monkeypatch.setattr("soniqboom.core.user_data.AVERAGE_MIN_RATERS", 1)   # the averaging (threshold: test_ratings_per_user)
    w, rest = apps.web, apps.rest
    r = w.put("/api/tracks/t1/rating", json={"rating": 5}, cookies=apps.as_("ann"))
    assert r.status_code == 200 and r.json() == {"id": "t1", "rating": 5, "average": 5.0,
                                                 "ratings": 1}
    assert rest("bob", "setRating.view", id="t1", rating=2)["status"] == "ok"
    # each sees their own; the average is both
    assert w.get("/api/tracks/t1/rating", cookies=apps.as_("ann")).json() == {
        "id": "t1", "rating": 5, "average": 3.5, "ratings": 2}
    assert w.get("/api/tracks/t1/rating", cookies=apps.as_("bob")).json()["rating"] == 2
    song_ann = rest("ann", "getSong.view", id="t1")["song"]
    song_bob = rest("bob", "getSong.view", id="t1")["song"]
    assert (song_ann["userRating"], song_bob["userRating"]) == (5, 2)
    assert song_ann["averageRating"] == song_bob["averageRating"] == 3.5
    # the list's ratings batch: own only
    assert w.post("/api/tracks/meta/ratings/batch", json={"ids": ["t1", "t2"]},
                  cookies=apps.as_("bob")).json() == {"t1": 2}
    assert w.get("/api/tracks/meta/ratings", cookies=apps.as_("ro")).json() == {}
    # nobody signed in (accounts exist): no own rating, no write
    assert w.get("/api/tracks/meta/ratings").json() == {}
    assert w.put("/api/tracks/t1/rating", json={"rating": 3}).status_code == 401
    assert w.get("/api/tracks/t1/rating").json()["rating"] == 0


def test_a_readonly_account_rates_its_own_tracks_albums_and_artists(apps):
    w, rest = apps.web, apps.rest
    assert w.put("/api/tracks/t2/rating", json={"rating": 4},
                 cookies=apps.as_("ro")).status_code == 200
    assert apps.store.get_rating("t2", uid=RO) == 4 and apps.store.get_rating("t2", uid=ANN) == 0
    assert rest("ro", "setRating.view", id="t3", rating=3)["status"] == "ok"
    assert apps.store.get_rating("t3", uid=RO) == 3
    assert w.put("/api/tracks/t2/rating", json={"rating": 6},
                 cookies=apps.as_("ro")).status_code == 400
    assert w.put("/api/tracks/t2/rating", json={"rating": True},
                 cookies=apps.as_("ro")).status_code == 400


def test_top_rated_and_rating_search_are_each_users_own_with_no_cache_leak(apps):
    st, w = apps.store, apps.web
    st.set_rating("t0", 5, uid=ANN)
    st.set_rating("t1", 3, uid=ANN)
    st.set_rating("t4", 5, uid=BOB)
    ann = [r["id"] for r in w.get("/api/smart/top-rated", cookies=apps.as_("ann")).json()]
    bob = [r["id"] for r in w.get("/api/smart/top-rated", cookies=apps.as_("bob")).json()]
    ann2 = [r["id"] for r in w.get("/api/smart/top-rated", cookies=apps.as_("ann")).json()]
    assert ann == ann2 == ["t0", "t1"] and bob == ["t4"]
    assert w.get("/api/smart/top-rated", cookies=apps.as_("ro")).json() == []
    rows = w.get("/api/smart/top-rated", cookies=apps.as_("ann")).json()
    assert [r["rating"] for r in rows] == [5, 3]
    q = {"q": "rating:5", "limit": 50}
    a = w.get("/api/search/page", params=q, cookies=apps.as_("ann")).json()
    b = w.get("/api/search/page", params=q, cookies=apps.as_("bob")).json()
    assert {t["id"] for t in a["tracks"]} == {"t0"} and {t["id"] for t in b["tracks"]} == {"t4"}
    # a change to bob's ratings shows at once, ann's stays
    st.set_rating("t5", 5, uid=BOB)
    b = w.get("/api/search/page", params=q, cookies=apps.as_("bob")).json()
    a = w.get("/api/search/page", params=q, cookies=apps.as_("ann")).json()
    assert {t["id"] for t in b["tracks"]} == {"t4", "t5"} and {t["id"] for t in a["tracks"]} == {"t0"}
    assert [r["id"] for r in w.get("/api/smart/top-rated",
                                   cookies=apps.as_("bob")).json()] == ["t4", "t5"]


def test_the_subsonic_highest_list_and_top_songs_read_the_callers_ratings(monkeypatch, apps):
    monkeypatch.setattr("soniqboom.core.user_data.AVERAGE_MIN_RATERS", 1)   # the averaging (threshold: test_ratings_per_user)
    st, rest = apps.store, apps.rest
    st.set_rating("t0", 5, uid=ANN)
    st.set_rating("t3", 1, uid=ANN)
    st.set_rating("t3", 5, uid=BOB)
    st.set_rating("t0", 1, uid=BOB)
    ann = rest("ann", "getRandomSongs.view", size=10)["randomSongs"]["song"]
    mine = {s["id"]: s.get("userRating") for s in ann}
    assert mine["t0"] == 5 and mine["t3"] == 1 and "t1" in mine and mine["t1"] is None
    bobs = {s["id"]: (s.get("userRating"), s.get("averageRating"))
            for s in rest("bob", "getRandomSongs.view", size=10)["randomSongs"]["song"]}
    assert bobs["t0"] == (1, 3.0) and bobs["t3"] == (5, 3.0) and bobs["t1"] == (None, None)


def test_the_average_shows_only_once_three_accounts_rated():
    """With two raters the average and one's own rating would give away the
    other's: no average until three accounts rated the track
    (``user_data.AVERAGE_MIN_RATERS``) — the web reply and Subsonic's
    ``averageRating`` both come from ``store.average_rating``."""
    from soniqboom.core import user_data
    assert user_data.AVERAGE_MIN_RATERS == 3
    st = _lib_store()
    st._aof_append = lambda op, **kw: None
    st.set_rating("t0", 2, uid=ANN)
    st.set_rating("t0", 4, uid=BOB)
    assert st.average_rating("t0") is None
    assert st.average_rating("t0", min_raters=1) == (3.0, 2)
    st.set_rating("t0", 5, uid=RO)
    assert st.average_rating("t0") == (3.7, 3)


def test_a_shared_rating_left_in_a_v3_backup_is_copied_not_dropped():
    """A V3 file can hold a flat ``{track: stars}`` entry an older build wrote
    beside the per-user maps: a restore copies it to every account (each
    account's own rating of that track wins), it isn't lost."""
    payload = {"version": 2, "db_version": DB_VERSION, "users_map": {"s-ann": "ann"},
               "data": {"db_version": DB_VERSION, "tracks": {},
                        "ratings": {"s-ann": {"a": 5}, "a": 2, "z": 4},
                        "play_stats": {}, "history": {}, "config": {}}}
    data = persistence.import_backup_state(payload, accounts={"ann": "t-ann", "bob": "t-bob"},
                                           legacy_owner="t-ann")
    assert data["ratings"] == {"t-ann": {"a": 5, "z": 4}, "t-bob": {"a": 2, "z": 4}}
