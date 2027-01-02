# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The web ♥ (UX8 D13): ``GET /api/me/stars`` and ``PUT /api/me/stars/{id}``
are the account's Subsonic song stars — a ♥ given in the browser is in
``getStarred2``, a Subsonic ``star`` is in the web list, both ways for
unstar — per account, only what the account sees, a tune starring its file,
and a ♥ weighing in the station deal.

On ``tests/test_library_access.py``'s ``lib`` library (accounts ``res``:
sees ``Music`` only, ``all``, ``adm``)."""
from __future__ import annotations

import pytest

from test_library_access import lib  # noqa: F401 — lib is a fixture


@pytest.fixture(autouse=True)
def _state(tmp_path):
    from soniqboom.core import subsonic_state
    subsonic_state.reset_state(tmp_path / "subsonic_state.json")
    yield
    subsonic_state.reset_state()


def _stars(lib, who):
    r = lib.as_(who).get("/api/me/stars")
    assert r.status_code == 200, (r.status_code, r.text[:200])
    return r.json()


def _put(lib, who, tid, on=True):
    return lib.as_(who).put(f"/api/me/stars/{tid}", json={"on": on})


def _sub_starred(lib, who):
    return [s["id"] for s in lib.rest(who, "getStarred2")["starred2"].get("song", [])]


def test_a_web_heart_is_a_subsonic_star_and_back(lib):
    a, b = lib.ids["music"][:2]
    assert _stars(lib, "all") == {"song": [], "changed_ms": 0}
    r = _put(lib, "all", a)
    assert r.status_code == 200 and r.json() == {"id": a, "on": True}
    got = _stars(lib, "all")
    assert got["song"] == [a] and got["changed_ms"] > 0
    assert _sub_starred(lib, "all") == [a]                        # web → Subsonic
    lib.rest("all", "star", id=b)
    assert set(_stars(lib, "all")["song"]) == {a, b}              # Subsonic → web
    assert _stars(lib, "all")["song"][0] == b                     # (newest first)
    lib.rest("all", "unstar", id=a)
    assert _stars(lib, "all")["song"] == [b]
    stamp = _stars(lib, "all")["changed_ms"]
    assert _put(lib, "all", b, on=False).json() == {"id": b, "on": False}
    got = _stars(lib, "all")
    assert got["song"] == [] and got["changed_ms"] > stamp
    assert _sub_starred(lib, "all") == []
    # each account its own
    _put(lib, "all", a)
    assert _stars(lib, "adm")["song"] == [] and _sub_starred(lib, "adm") == []
    # starring again keeps it once; un-starring what isn't starred is fine
    assert _put(lib, "all", a).status_code == 200 and _stars(lib, "all")["song"] == [a]
    assert _put(lib, "all", b, on=False).status_code == 200


def test_a_hidden_or_missing_track_is_404_and_never_listed(lib):
    hidden = lib.ids["other"][0]
    seen = lib.ids["music"][0]
    for tid in (hidden, "00000000-0000-0000-0000-000000000000"):
        r = _put(lib, "res", tid)
        assert r.status_code == 404, (tid, r.status_code)
    a = _put(lib, "res", hidden)
    b = _put(lib, "res", "00000000-0000-0000-0000-000000000000")
    assert (a.status_code, a.text) == (b.status_code, b.text)
    assert _put(lib, "adm", hidden).status_code == 200           # (the admin sees it)
    # a star the account holds on a track it no longer sees: not listed
    from soniqboom.core.subsonic_state import get_state
    lib.c.portal.call(get_state().star, lib.accts["res"].id, "song", [hidden, seen])
    assert _stars(lib, "res")["song"] == [seen]
    assert hidden not in _stars(lib, "res")["song"]
    assert hidden in _stars(lib, "adm")["song"]


def test_a_tune_stars_its_file(lib):
    tid = lib.ids["music"][3]
    lib.store.update_track_fields(tid, {"subsongs": 4})
    r = _put(lib, "all", f"{tid}~2")
    assert r.status_code == 200 and r.json() == {"id": tid, "on": True}
    assert _stars(lib, "all")["song"] == [tid]
    assert _put(lib, "all", f"{tid}~9").status_code == 404          # (no such tune)
    assert _put(lib, "all", f"{tid}~0", on=False).json() == {"id": tid, "on": False}
    assert _stars(lib, "all")["song"] == []


def test_signing_in_is_needed_and_the_body_is_checked(lib):
    lib.c.cookies.clear()
    assert lib.c.get("/api/me/stars").status_code == 401
    assert lib.c.put(f"/api/me/stars/{lib.ids['music'][0]}", json={"on": True}).status_code == 401
    assert lib.as_("all").put(f"/api/me/stars/{lib.ids['music'][0]}",
                              json={}).status_code == 422
    # only a JSON boolean (StrictBool): no lax "yes" / 1 / "true"
    tid = lib.ids['music'][0]
    for bad in ("yes", "true", 1, 0, None, "on"):
        r = lib.as_("all").put(f"/api/me/stars/{tid}", json={"on": bad})
        assert r.status_code == 422, (bad, r.status_code)
    assert tid not in lib.as_("all").get("/api/me/stars").json()["song"]
    assert lib.as_("all").put(f"/api/me/stars/{tid}", json={"on": True}).status_code == 200
    assert lib.as_("inn").get("/api/me/stars").status_code == 200     # (readonly: its own)


def test_a_heart_weighs_in_the_station_deal(lib):
    from soniqboom.core import radio
    radio.clear()
    fav = lib.ids["music"][5]
    _put(lib, "all", fav)
    lib.store.record_play(lib.ids["music"][0], uid=lib.accts["all"].id)   # (not a new account)
    first = 0
    for _ in range(80):
        r = lib.as_("all").get("/api/smart/station",
                               params={"kind": "library", "scope": "all", "limit": 5})
        assert r.status_code == 200, r.text[:200]
        first += fav in [t["id"] for t in r.json()["tracks"]]
    radio.clear()
    # (p ≈ 0.55 a deal — 44 of 80 expected; uniform: 15 of 80)
    print(f"\n♥ tune among the first 5 of 27 in {first}/80 deals (uniform: ~15/80)")
    assert first >= 28
