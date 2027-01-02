# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The exact drill-downs of ``GET /api/tracks`` / ``/api/tracks/count``
(``tests/test_tracks_exact_filters.py``) for an account with restricted
library access (``core/access.py``): the list and its count hold only what
the account sees, and a hidden artist / genre / year / composer answers like
one that doesn't exist.  (The ``lib`` fixture of
``tests/test_library_access.py``: ``res`` sees Music and Music/Box only.)"""
from __future__ import annotations

from test_library_access import (  # noqa: F401 — lib is a fixture
    SECRET_ARTIST, SECRET_GENRE, SECRET_YEAR, lib,
)


def _ids(rows) -> list[str]:
    return [r["id"] for r in rows]


def test_a_restricted_accounts_drill_downs_and_counts(lib):
    vis = set(lib.ids["music"]) | set(lib.ids["box"])          # (all of them Pop)
    res, every, adm = lib.as_("res"), lib.as_("all"), lib.as_("adm")
    got = _ids(res.get("/api/tracks", params={"genre": "Pop", "limit": 1000,
                                              "sort": "title"}).json())
    assert set(got) == vis and len(got) == len(vis)
    assert res.get("/api/tracks/count", params={"genre": "Pop"}).json() == {
        "count": len(vis), "visible": len(vis)}
    # the windows: distinct, all of it, nothing else
    flat = []
    for off in range(0, 24, 4):
        flat += _ids(res.get("/api/tracks", params={"genre": "Pop", "limit": 4, "offset": off,
                                                    "sort": "year", "order": "desc"}).json())
    assert len(flat) == len(set(flat)) == len(vis) and set(flat) == vis
    # the whole-library account sees the collection's Pop tracks too
    pop_all = vis | set(lib.ids["cat"])
    assert set(_ids(every.get("/api/tracks", params={"genre": "Pop", "limit": 1000}).json())
               ) == pop_all
    assert every.get("/api/tracks/count", params={"genre": "Pop"}).json()["visible"] == len(pop_all)
    # a hidden name: nothing, like a missing one — for the admin, its tracks
    for params in ({"artist": SECRET_ARTIST}, {"album_artist": SECRET_ARTIST},
                   {"genre": SECRET_GENRE},
                   {"year_min": SECRET_YEAR, "year_max": SECRET_YEAR}):
        assert res.get("/api/tracks", params={**params, "limit": 1000}).json() == [], params
        assert res.get("/api/tracks/count", params=params).json() == {"count": 0,
                                                                       "visible": 0}, params
        mine = adm.get("/api/tracks", params={**params, "limit": 1000}).json()
        assert set(_ids(mine)) == set(lib.ids["other"]), params
        assert adm.get("/api/tracks/count", params=params).json()["visible"] == len(lib.ids["other"])
