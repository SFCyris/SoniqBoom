# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""core/view_scope.py: *My music*, *Online collections*, *Everything* — the
two first are disjoint and make up the third, each is what its query
resolves to, and its count is the lists' own (``/api/tracks/count``)."""
from __future__ import annotations

import pytest

from test_home_api import HVSC, ML, SHARE, home, ph, row, NOW  # noqa: F401 — home: a fixture


def test_queries():
    from soniqboom.core import view_scope as vs
    assert [vs.query(s) for s in vs.SCOPES] == ["source:local,share", "source:collection", ""]
    assert vs.with_scope("chip:sid", "mine") == "source:local,share chip:sid"
    assert vs.with_scope("chip:sid", "all") == "chip:sid"
    # (a query that names its own source is left as it is — view_scope.js withScope)
    assert vs.with_scope("source:collection chip:sid", "mine") == "source:collection chip:sid"
    assert vs.with_scope("chip:sid -source:share", "online") == "chip:sid -source:share"
    assert vs.with_scope("  ", "online") == "source:collection"
    assert vs.with_scope("resource:x", "mine") == "source:local,share resource:x"
    assert vs.normalize("online") == "online" and vs.normalize("x") is None
    assert vs.normalize(None) is None


def test_mine_and_online_are_disjoint_and_make_up_everything(home):
    from soniqboom.core import view_scope as vs
    mine, online = vs.ids(home.store, "mine"), vs.ids(home.store, "online")
    assert vs.ids(home.store, "all") is None
    assert not (mine & online)
    assert mine | online == set(home.store._tracks)
    assert set(home.ids["share"]) <= mine and set(home.ids["hvsc"]) <= online


def test_each_scope_is_what_its_query_finds(home):
    from soniqboom.core import view_scope as vs
    for scope in ("mine", "online"):
        r = home.as_("adm").get("/api/tracks", params={"q": vs.query(scope), "limit": 5000})
        assert {t["id"] for t in r.json()} == set(vs.ids(home.store, scope)), scope


@pytest.mark.parametrize("dedup", [False, True])
@pytest.mark.parametrize("who", ["adm", "res"])
def test_counts_are_the_lists_counts(home, who, dedup):
    from soniqboom.api import home as home_api
    from soniqboom.core import access, view_scope as vs
    dup = row(f"{home.music}/Albums/Fresh/dup.wav", home.music, 777, album="Fresh",
              artist="Band A", duplicate_group_id="g", is_duplicate_primary=False)
    home.store.upsert_track(dup)
    home.store.update_track_fields(home.ids["album"][0], {"duplicate_group_id": "g",
                                                          "is_duplicate_primary": True})
    home.store.set_config("filter_duplicates", dedup)
    home_api.clear()
    with access.bound(access.for_user(home.accts[who])):
        got = vs.counts(home.store)
    assert got == {"mine": home.count(who, "source:local,share"),
                   "online": home.count(who, "source:collection"),
                   "all": home.count(who, "")}
    assert got["mine"] + got["online"] == got["all"]


def test_the_ids_are_kept_until_the_library_or_the_registry_changes(home):
    from soniqboom.core import catalogue, view_scope as vs
    a = vs.ids(home.store, "online")
    assert vs.ids(home.store, "online") is a
    home.store.upsert_track(row(f"{ML}:/Protracker/X/new.mod", ML, 990, format="ProTracker"))
    b = vs.ids(home.store, "online")
    assert b is not a and len(b) == len(a) + 1
    catalogue.unregister_root(ML)
    try:
        c = vs.ids(home.store, "online")
        assert len(c) == len(a) + 1 - 31 and c.isdisjoint(home.ids["ml"])
        assert set(home.ids["ml"]) <= vs.ids(home.store, "mine")     # (an FTP share now)
    finally:
        catalogue.register_root(ML, key="modland", label="Modland")


def test_every_collection_the_server_registers_is_in_a_scope():
    """A collection under a key ``source:collection`` doesn't know would be
    in neither *My music* nor *Online collections*."""
    from soniqboom.core import modland_catalog
    from soniqboom.core.online_aminet import AminetOnline
    from soniqboom.core.online_hvsc import HVSCOnline
    from soniqboom.core.online_sceneorg import SceneOrgOnline
    from soniqboom.core.search_values import COLLECTION_SOURCES, SOURCES
    keys = {modland_catalog.KEY, AminetOnline.key, HVSCOnline.key, SceneOrgOnline.key}
    assert keys <= COLLECTION_SOURCES
    assert all(SOURCES.get(k) == k for k in keys)
    # (and no other module registers a catalogue root)
    import pathlib
    import re
    core = pathlib.Path(__file__).resolve().parent.parent / "soniqboom"
    who = {p.relative_to(core).as_posix() for p in core.rglob("*.py")
           if re.search(r"catalogue\.register_root\(", p.read_text(encoding="utf-8"))}
    assert who == {"core/modland_catalog.py", "core/online_catalog.py"}, who
