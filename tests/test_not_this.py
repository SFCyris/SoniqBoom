# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
""""Not this" (UX8 D12): ``POST /api/smart/not-this`` and
``SubsonicState.not_this`` / ``add_not_this`` — per account, kept in the
Subsonic state file (so in backups), survives a reload, at most 1,000
newest, older than 90 days ignored and dropped at the next save, moved by
``remap_track_ids``, named by ``referenced_track_ids``, gone with
``delete_user``; a hidden track is 404; the tune is lowered in the station
deal and in the seeded Instant Mix."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from test_library_access import lib  # noqa: F401 — lib is a fixture

from soniqboom.core import subsonic_state
from soniqboom.core.subsonic_state import NOT_THIS_DAYS, SubsonicState


def _run(coro):
    return asyncio.run(coro)


def test_the_state_keeps_reloads_caps_and_expires(tmp_path, monkeypatch):
    p = tmp_path / "subsonic_state.json"
    st = SubsonicState(p)
    assert st.not_this("u1") == {} and st.not_this(None) == {}
    assert _run(st.add_not_this("u1", "t1")) is True
    assert _run(st.add_not_this("u1", "")) is False
    assert _run(st.add_not_this("u1", "x" * 300)) is False
    assert set(st.not_this("u1")) == {"t1"} and st.not_this("u2") == {}
    st.reload()                                                     # (from the file)
    assert set(st.not_this("u1")) == {"t1"}
    assert "not_this" in json.loads(p.read_text())["users"]["u1"]
    # an old entry is ignored at once and dropped at the next save
    doc = st._ensure_loaded()
    doc["users"]["u1"]["not_this"]["old"] = time.time() - (NOT_THIS_DAYS + 1) * 86400
    doc["users"]["u1"]["not_this"]["bad"] = "nan"
    assert set(st.not_this("u1")) == {"t1"}
    _run(st.add_not_this("u1", "t2"))
    assert set(json.loads(p.read_text())["users"]["u1"]["not_this"]) == {"t1", "t2"}
    # the newest 1,000
    monkeypatch.setattr(subsonic_state, "_MAX_NOT_THIS", 5)
    t0 = time.time()
    clock = iter(range(1000))
    monkeypatch.setattr(subsonic_state.time, "time", lambda: t0 + next(clock))
    for i in range(8):
        _run(st.add_not_this("u1", f"n{i}"))
    assert set(st.not_this("u1")) == {f"n{i}" for i in range(3, 8)}
    _run(st.add_not_this("u1", "n3"))                               # (renewed: newest)
    _run(st.add_not_this("u1", "n9"))
    assert set(st.not_this("u1")) == {"n3", "n5", "n6", "n7", "n9"}


def test_remap_reference_and_delete(tmp_path):
    st = SubsonicState(tmp_path / "s.json")
    _run(st.add_not_this("u1", "old1"))
    _run(st.add_not_this("u1", "keep"))
    _run(st.add_not_this("u2", "old1~2"))
    assert {"old1", "keep"} <= st.referenced_track_ids()
    moved = _run(st.remap_track_ids({"old1": "new1"}))
    assert moved == 2
    assert set(st.not_this("u1")) == {"new1", "keep"} and set(st.not_this("u2")) == {"new1~2"}
    assert "old1" not in st.referenced_track_ids() and "new1" in st.referenced_track_ids()
    assert _run(st.remap_track_ids({"old1": "new1"})) == 0          # (again: nothing)
    _run(st.delete_user("u1"))
    assert st.not_this("u1") == {} and set(st.not_this("u2")) == {"new1~2"}
    st.reload()
    assert st.not_this("u1") == {} and set(st.not_this("u2")) == {"new1~2"}


@pytest.fixture
def state(tmp_path):
    st = subsonic_state.reset_state(tmp_path / "subsonic_state.json")
    yield st
    subsonic_state.reset_state()


def _not_this(lib, who, tid):
    return lib.as_(who).post("/api/smart/not-this", json={"track_id": tid})


def test_the_route_is_per_account_and_a_hidden_track_is_404(lib, state):
    seen, hidden = lib.ids["music"][0], lib.ids["other"][0]
    r = _not_this(lib, "res", seen)
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert set(state.not_this(lib.accts["res"].id)) == {seen}
    assert state.not_this(lib.accts["all"].id) == {}
    a = _not_this(lib, "res", hidden)
    b = _not_this(lib, "res", "00000000-0000-0000-0000-000000000000")
    assert a.status_code == b.status_code == 404 and a.text == b.text
    assert hidden not in state.not_this(lib.accts["res"].id)
    assert _not_this(lib, "adm", hidden).status_code == 200
    for bad in ({}, {"track_id": ""}, {"track_id": 5}):
        assert lib.as_("res").post("/api/smart/not-this", json=bad).status_code == 422
    lib.c.cookies.clear()
    assert lib.c.post("/api/smart/not-this", json={"track_id": seen}).status_code == 401
    # a tune stands for its file
    lib.store.update_track_fields(seen, {"subsongs": 3})
    _not_this(lib, "all", f"{seen}~1")
    assert set(state.not_this(lib.accts["all"].id)) == {seen}


def test_a_not_this_tune_is_left_out_of_the_deal_and_lowered_in_the_mix(lib, state):
    from soniqboom.core import radio
    radio.clear()
    uid = lib.accts["all"].id
    lib.store.record_play(lib.ids["box"][0], uid=uid)               # (not a new account)
    gone = lib.ids["music"][:4]
    for tid in gone:
        assert _not_this(lib, "all", tid).status_code == 200
    seen = 0
    for _ in range(30):
        r = lib.as_("all").get("/api/smart/station",
                               params={"kind": "library", "scope": "all", "limit": 19})
        ids = [t["id"] for t in r.json()["tracks"]]
        assert len(ids) == 19
        seen += bool(set(ids) & set(gone))
    assert seen == 0                    # (23 playable — the collection's 4 can't — less 4)
    # the station running out: the lowered tunes come last
    r = lib.as_("all").get("/api/smart/station",
                           params={"kind": "library", "scope": "all", "limit": 30})
    ids = [t["id"] for t in r.json()["tracks"]]
    assert len(ids) == 23 and set(ids[-4:]) == set(gone)
    # the seeded mix gets the account's marks (♥ and Not this) …
    from soniqboom.core import radio as core_radio
    seen_kw = {}
    real = core_radio.build_instant_mix

    def spy(*a, **kw):
        seen_kw.update(kw)
        return real(*a, **kw)
    import soniqboom.core.radio as mod
    mod.build_instant_mix = spy
    try:
        lib.as_("all").put(f"/api/me/stars/{lib.ids['box'][2]}", json={"on": True})
        r = lib.as_("all").get("/api/smart/radio", params={"seed": lib.ids["music"][5]})
        assert r.status_code == 200
    finally:
        mod.build_instant_mix = real
    assert set(seen_kw["not_this"]) == set(gone) and lib.ids["box"][2] in seen_kw["stars"]
    radio.clear()


def test_the_instant_mix_lowers_a_not_this_tune_and_lifts_a_heart():
    """… and scores them: −3 × the decay, + a 5-star rating's share."""
    import random
    from soniqboom.core.radio import build_instant_mix
    seed = {"id": "s", "artist": "Seed", "format": "FLAC", "genre": ["Pop"], "duration": 100}
    cands = [{"id": f"c{i}", "artist": f"A{i}", "format": "FLAC", "genre": ["Pop"],
              "duration": 100} for i in range(50)]

    def mean_rank(tid, **kw):
        out = []
        for k in range(100):
            ids = [t["id"] for t in build_instant_mix(seed, cands, limit=50,
                                                      rng=random.Random(k), **kw)]
            out.append(ids.index(tid))
        return sum(out) / len(out)
    plain = mean_rank("c7")
    low = mean_rank("c7", not_this={"c7": 1.0})
    half = mean_rank("c7", not_this={"c7": 0.2})
    high = mean_rank("c7", stars={"c7"})
    print(f"\nmean place of 50: plain {plain:.1f}, Not this {low:.1f} (decayed to 0.2: "
          f"{half:.1f}), ♥ {high:.1f}")
    assert low == 49 and high == 0 and 15 < plain < 35 and plain < half < low
