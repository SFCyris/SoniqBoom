# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""``GET /api/home`` (api/home.py, core/home.py): every row's rule, the
scopes, the per-account parts, the memo and its keys, library access,
"Tracks on unavailable drives", the warming rule and the no-fetch rule.

The library (``home``): a local music folder (albums, album-less files in
folders, SID tunes, ProTracker modules), a network share (``ftp://`` — not
a collection) and two registered online collections under the keys
``hvsc`` (SID tunes, compo winners) and ``modland`` (modules) — every row
of the page can fill.  Accounts: ``adm`` (admin), ``lis`` (edit), ``ro``
(readonly), ``res`` (library access: the local folder only).  All through
the real app (``main.app`` over ``TestClient``)."""
from __future__ import annotations

import collections
import copy
import datetime
import hashlib
import struct
import time
import uuid
import wave
from pathlib import Path

import pytest

PW = "Password123!x"
HVSC = "https://hvsc.invalid/C64Music"
ML = "ftp://ftp.modland.invalid/pub/modules"
SHARE = "ftp://share.invalid/music"
NOW = int(time.time())
DAY = 86400
SECRET = "Quokkasecret"            # in the share's titles only (the restricted probe)


def ph(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def tid_of(p: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, p))


def _wav(p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(struct.pack("<h", 0) * 800)


def _dir_of(p: str) -> str:
    if "://" in p and ":/" in p[8:]:
        root, rel = p[: p.index(":/", 8)], p[p.index(":/", 8) + 2:]
        d = rel.rsplit("/", 1)[0] if "/" in rel else ""
        return "/" + d
    return p.rsplit("/", 1)[0]


def row(p: str, root: str, i: int, **kw) -> dict:
    from soniqboom.models.track import Track
    r = Track(id=tid_of(p), path=p, title=f"Song {i:03d}", artist=f"Artist {i % 3}",
              album="", genre=["Pop"], year=1990 + i % 4, duration=100.0 + i,
              format="WAV", added_at=NOW - 400 * DAY + i, mtime=1.7e9, file_size=1000,
              dir_hash=ph(_dir_of(p)), scan_root_hash=ph(root)).model_dump()
    r.pop("embedding", None)
    r.update(kw)
    return r


class _CountingSource:
    """A collection's file source that counts every call (its status probe
    ``is_offline`` aside: it reads nothing)."""

    def __init__(self, data: bytes):
        self.calls: list = []
        self.data = data

    def is_offline(self) -> bool:
        return False

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def call(*a, **kw):
            self.calls.append((name, a[:1]))
            if name in ("read_file", "read_partial", "read_at"):
                return self.data
            if name == "stat":
                from soniqboom.core.filesource import FileStat
                return FileStat(size=len(self.data), mtime=1.7e9)
            raise OSError(f"{name}: not here")
        return call


class Home:
    pass


def build_rows(tmp_path):
    music = str(tmp_path / "Music")
    rows: dict[str, list[dict]] = {"album": [], "loose": [], "sid": [], "mod": [],
                                   "share": [], "hvsc": [], "ml": []}
    # two albums (newest first: "Fresh", then "Older"), one with an album artist
    for i in range(6):
        rows["album"].append(row(f"{music}/Albums/Fresh/{i}.wav", music, i,
                                 album="Fresh", artist="Band A", album_artist="Band A",
                                 added_at=NOW - 2 * DAY + i))
    for i in range(4):
        rows["album"].append(row(f"{music}/Albums/Older/{i}.wav", music, 10 + i,
                                 album="Older", artist="Band B",
                                 added_at=NOW - 40 * DAY + i))
    # album-less files in two folders
    for i in range(3):
        rows["loose"].append(row(f"{music}/Loose/One/{i}.wav", music, 20 + i,
                                 added_at=NOW - 3 * DAY + i))
        rows["loose"].append(row(f"{music}/Loose/Two/{i}.wav", music, 30 + i,
                                 added_at=NOW - 5 * DAY + i))
    # own retro tunes: 30 SID, 30 ProTracker
    for i in range(30):
        rows["sid"].append(row(f"{music}/C64/Hubbard/t{i}.sid", music, 40 + i,
                               title=f"Own Sid {i}", artist="Rob Hubbard", format="SID",
                               genre=["SID"], duration=180.0))
        rows["mod"].append(row(f"{music}/Mods/m{i}.mod", music, 80 + i,
                               title=f"Own Mod {i}", artist="Lizardking", format="ProTracker",
                               genre=["Tracker"], duration=200.0))
    # a network share (FTP, not a collection)
    for i in range(5):
        rows["share"].append(row(f"{SHARE}:/s/{i}.mp3", SHARE, 120 + i,
                                 title=f"{SECRET} {i}", artist="Share Artist", format="MP3",
                                 added_at=NOW - 1 * DAY + i))
    # HVSC: 40 SID tunes, 10 of them compo winners at "Hushparty 1995"
    for i in range(40):
        kw = {}
        if i < 10:
            kw = dict(scene_party="Hushparty 1995", scene_compo="C64 Music", scene_place=1)
        rows["hvsc"].append(row(f"{HVSC}:/MUSICIANS/G/Galway_Martin/h{i}.sid", HVSC, 200 + i,
                                title=f"Cat Sid {i}", artist="Martin Galway", format="SID",
                                genre=["SID"], duration=0.0, mtime=0,
                                added_at=NOW - (2 * DAY if i < 7 else 200 * DAY) + i, **kw))
    rows["hvsc"].append(row(f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Monty_on_the_Run.sid", HVSC, 299,
                            title="Monty on the Run", artist="Hubbard Rob", format="SID",
                            genre=["SID"], duration=0.0, mtime=0, added_at=NOW - 300 * DAY))
    # Modland: 30 ProTracker modules
    for i in range(30):
        rows["ml"].append(row(f"{ML}:/Protracker/Jester/j{i}.mod", ML, 300 + i,
                              title=f"Cat Mod {i}", artist="Jester", format="ProTracker",
                              genre=["Tracker"], duration=0.0, mtime=0,
                              added_at=NOW - (3 * DAY if i < 4 else 100 * DAY) + i))
    return music, rows


@pytest.fixture
def home(tmp_path, tmp_data_dir, monkeypatch):
    import anyio.from_thread
    from fastapi.testclient import TestClient

    from soniqboom.api import fstree, home as home_api, library, smart, subsonic
    from soniqboom.core import access, availability, catalogue, catalogue_view, demozoo
    from soniqboom.core import shuffle_order, users, view_scope
    from soniqboom.core import store as store_mod
    from soniqboom.core.store import TrackStore

    s = TrackStore()
    s._aof_append = lambda *a, **k: None
    monkeypatch.setattr(store_mod, "_store", s)
    for name in ("_TRACKS_META_CACHE", "_SCAN_ROOT_FULL_CACHE", "_STORE_RECURSIVE_CACHE",
                 "_DEDUP_MEMO", "_DIRECT_MEMO", "_BYID_MEMO"):
        if hasattr(fstree, name):
            monkeypatch.setattr(fstree, name, {})
    monkeypatch.setattr(smart, "_MOST_PLAYED_MEMO", {"seq": -1, "ranked": []})
    monkeypatch.setattr(smart, "_TOP_RATED_MEMO", {"seq": -1, "ranked": []})
    monkeypatch.setattr(library, "_AGG_CACHE", {})
    monkeypatch.setattr(library, "_AGG_ETAGS", {})
    monkeypatch.setattr(subsonic, "_MUSIC_FOLDERS", {"sig": None, "rows": [], "by_id": {}})
    monkeypatch.setattr(catalogue_view, "_VIEWS", {})
    monkeypatch.setattr(view_scope, "_memo", {"key": None, "ids": {}})
    home_api.clear()
    availability.reset_for_tests()
    shuffle_order.clear()
    access._instances.clear()
    catalogue.register_root(HVSC, key="hvsc", label="HVSC")
    catalogue.register_root(ML, key="modland", label="Modland")
    # (a Demozoo calendar with one party held on 21 December)
    cal = [{"id": 1, "name": "Hushparty 1995", "series_id": None, "series": "Hushparty",
            "start": datetime.date(1995, 12, 21), "end": datetime.date(1995, 12, 23)},
           {"id": 2, "name": "Otherparty 1999", "series_id": None, "series": "",
            "start": datetime.date(1999, 6, 15), "end": None}]
    monkeypatch.setattr(demozoo, "party_calendar", lambda: cal)

    # (the remote roots reachable: a source registered for each — a root
    # without one counts as offline)
    from soniqboom.core import filesource
    for root in (SHARE, HVSC, ML):
        monkeypatch.setitem(filesource._active_sources, root, _CountingSource(b""))
    music, rows = build_rows(tmp_path)
    for r in (music, SHARE, HVSC, ML):
        s.upsert_scan_dir(r)
    for group in rows.values():
        for r in group:
            if "://" not in r["path"]:
                _wav(Path(r["path"]))
            s.upsert_track(copy.deepcopy(r))

    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    accts = {}
    for name, role in (("adm", "admin"), ("lis", "edit"), ("ro", "readonly"), ("res", "edit")):
        accts[name] = us.create(name, PW, role)
    us.set_library_access(accts["res"].id, {"roots": [ph(music)]})
    tokens = {n: us.issue_session(u.id)[0] for n, u in accts.items()}

    import soniqboom.main as main
    with anyio.from_thread.start_blocking_portal() as portal:
        c = TestClient(main.app, base_url="http://testserver")
        H = Home()
        H.c, H.store, H.users, H.accts, H.tokens, H.rows = c, s, us, accts, tokens, rows
        H.music, H.portal = music, portal
        H.ids = {k: [r["id"] for r in v] for k, v in rows.items()}
        H.monty = tid_of(f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Monty_on_the_Run.sid")

        def as_(who):
            class _As:
                def __getattr__(self, verb):
                    fn = getattr(c, verb)

                    def call(*a, **kw):
                        c.cookies.clear()
                        c.cookies.set("sb_session", tokens[who])
                        return fn(*a, **kw)
                    return call
            return _As()
        H.as_ = as_

        def get(who, **params):
            params.setdefault("date", "12-21")
            r = as_(who).get("/api/home", params=params)
            assert r.status_code == 200, (r.status_code, r.text[:400])
            return r.json()
        H.get = get

        def fr(who, status=200):
            r = as_(who).get("/api/home/first-run")
            assert r.status_code == status, (r.status_code, r.text[:400])
            return r.json()["families"] if status == 200 else None
        H.fr = fr

        def play(who, tid, n=1, at=None):
            uid = accts[who].id
            for _ in range(n):
                s.record_play(tid, at=at, uid=uid)
                s.push_history({"track_id": tid, "title": "", "artist": "",
                                "ts": int(at or time.time())}, uid=uid)
        H.play = play

        def count(who, q):
            r = as_(who).get("/api/tracks/count", params={"q": q} if q else {})
            assert r.status_code == 200, r.text
            return r.json()["visible"]
        H.count = count
        yield H
    availability.reset_for_tests()
    access._instances.clear()
    home_api.clear()


def rows_by_id(reply) -> dict:
    return {r["id"]: r for r in reply["rows"]}




def items(reply, rid) -> list:
    return rows_by_id(reply).get(rid, {}).get("items", [])


def track_ids(reply, rid) -> list:
    return [i["track"]["id"] for i in items(reply, rid) if i["k"] == "track"]


def start_tile(reply, tid):
    return next((i for i in items(reply, "start") if i["id"] == tid), None)


def tile(reply, tid):
    return next((i for i in items(reply, "rediscover") if i["id"] == tid), None)


# ── scope ───────────────────────────────────────────────────────────────────

def test_the_default_scope_is_my_music_and_a_saved_or_asked_scope_wins(home):
    assert home.get("lis")["scope"] == "mine"
    home.users.set_prefs(home.accts["lis"].id, {"home_scope": "online"})
    assert home.get("lis")["scope"] == "online"
    assert home.get("lis", scope="all")["scope"] == "all"          # (asked beats saved)
    assert home.get("adm")["scope"] == "mine"                      # (per account)


def test_an_account_without_own_music_gets_everything(home):
    home.users.set_library_access(home.accts["lis"].id,
                                  {"roots": [], "collections": ["hvsc", "modland"]})
    rep = home.get("lis")
    assert rep["scope"] == "all" and rep["scopes"]["mine"] == 0
    assert home.get("lis", scope="mine")["scope"] == "all"        # (no switch: one kind)
    # (music folders are added on this server — the account just doesn't see
    # them: no "Add your music"; core/home.music_notices)
    assert rep["notices"] == []
    assert "added_mine" not in rows_by_id(rep)
    assert home.get("adm")["notices"] == []


def test_scopes_equal_the_track_counts_of_the_same_queries(home):
    for who in ("adm", "res"):
        sc = home.get(who)["scopes"]
        assert sc == {"mine": home.count(who, "source:local,share"),
                      "online": home.count(who, "source:collection"),
                      "all": home.count(who, "")}, who
    assert home.get("res")["scopes"]["online"] == 0
    assert home.get("res")["scopes"]["mine"] < home.get("adm")["scopes"]["mine"]


@pytest.mark.parametrize("scope", ["mine", "online", "all"])
def test_every_query_the_page_plays_counts_exactly_its_total(home, scope):
    rep = home.get("adm", scope=scope)
    assert rep["scope"] == scope
    checked = 0
    for r in rep["rows"]:
        for it in r["items"]:
            q = it.get("q")
            if q is not None and "total" in it:
                assert home.count("adm", q) == it["total"], (r["id"], it)
                checked += 1
    assert checked >= 2, rep["rows"]
    mixes = [i for i in items(rep, "radio") if i["k"] == "mix"]
    assert mixes and all(m["total"] >= 25 for m in mixes)
    assert [m["total"] for m in mixes] == sorted((m["total"] for m in mixes), reverse=True)


def test_the_more_links_list_what_their_shelf_shows(home):
    rep = home.get("adm", scope="all")
    for rid in ("new_online", "added_mine"):
        row = rows_by_id(rep)[rid]
        more = row.get("more")
        if more is None:
            continue
        r = home.as_("adm").get("/api/tracks", params={"q": more["q"], "limit": 2000})
        listed = {t["id"] for t in r.json()}
        for it in row["items"]:
            tid = it["track"]["id"] if it["k"] == "track" else it["track_id"]
            assert tid in listed, (rid, it)


# ── row builders ────────────────────────────────────────────────────────────

def test_continue_lists_albums_composers_and_folders_of_the_history(home):
    ids = home.ids
    home.play("lis", ids["album"][0])                  # album "Fresh"
    home.play("lis", ids["album"][1])                  # (same album: once)
    home.play("lis", ids["loose"][0])                  # a folder
    home.play("lis", ids["hvsc"][3])                   # a scene tune: its composer
    rep = home.get("lis", scope="online")              # (not narrowed to the scope)
    cont = items(rep, "continue")
    assert [i["k"] for i in cont] == ["composer", "folder", "album"]
    assert cont[0]["name"] == "Martin Galway" and cont[0]["count"] >= 40
    assert cont[1]["path"] == f"{home.music}/Loose/One" and cont[1]["count"] == 3
    assert cont[2]["album"] == "Fresh" and cont[2]["count"] == 6
    assert cont[2]["album_artist"] == "Band A"
    assert rows_by_id(rep)["continue"]["more"] == {"view": "smart", "key": "history"}


def test_continue_caps_at_eight_distinct_cards(home):
    music = home.music
    for i in range(10):
        r = row(f"{music}/Many/f{i}/a.wav", music, 500 + i)
        home.store.upsert_track(r)
        home.play("lis", r["id"])
    cont = items(home.get("lis"), "continue")
    assert len(cont) == 8
    assert cont[0]["path"] == f"{music}/Many/f9"                # newest first


def test_radio_has_the_platform_mixes_then_the_favourite_and_scene_stations(home):
    rep = home.get("lis", scope="all")
    radio = items(rep, "radio")
    mixes = [i for i in radio if i["k"] == "mix"]
    assert {m["key"] for m in mixes} == {"chip:sid", "chip:paula"}
    sid = next(m for m in mixes if m["key"] == "chip:sid")
    assert sid["q"] == "chip:sid" and sid["total"] == 71
    assert set(sid["names"]) <= {"Rob Hubbard", "Martin Galway", "Hubbard Rob"}
    streams = [i["station"] for i in radio if i["k"] == "stream"]
    assert 1 <= len(streams) <= 6
    assert streams[0]["sid"] == "scene:nectarine" and streams[0]["favorite"] is True
    assert len({s["sid"] for s in streams}) == len(streams)
    mine = items(home.get("lis", scope="mine"), "radio")
    sidm = next(m for m in mine if m["k"] == "mix" and m["key"] == "chip:sid")
    assert sidm["q"] == "source:local,share chip:sid" and sidm["total"] == 30


def test_a_platform_with_fewer_than_25_tunes_has_no_station(home):
    for tid in home.ids["sid"][:10]:
        home.store.delete_track(tid)
    mixes = [i for i in items(home.get("lis", scope="mine"), "radio") if i["k"] == "mix"]
    assert [m["key"] for m in mixes] == ["chip:paula"]


def test_rediscover_tiles(home):
    uid = home.accts["lis"].id
    ids = home.ids
    # forgotten: a 5-star tune last played a year ago; a 4-star one played today is not
    home.play("lis", ids["sid"][0], at=NOW - 365 * DAY)
    home.store.set_rating(ids["sid"][0], 5, uid=uid)
    home.play("lis", ids["sid"][1])
    home.store.set_rating(ids["sid"][1], 4, uid=uid)
    # winners: play one of them
    home.play("lis", ids["hvsc"][0])
    rep = home.get("lis", scope="all")
    otd = tile(rep, "on_this_day")
    assert otd["names"] == ["Hushparty 1995"] and otd["date"] == "12-21"
    assert set(otd["play"]["ids"]) == set(ids["hvsc"][:10]) and otd["total"] == 10
    assert otd["open"] == {"view": "on-this-day", "date": "12-21"}
    win = tile(rep, "winners_unplayed")
    assert set(win["play"]["ids"]) == set(ids["hvsc"][1:10]) and win["total"] == 9
    fgt = tile(rep, "forgotten")
    assert fgt["play"]["ids"] == [ids["sid"][0]]
    mby = tile(rep, "more_by")
    assert mby["names"] and set(mby["play"]["ids"]).isdisjoint({ids["sid"][0], ids["sid"][1],
                                                                ids["hvsc"][0]})
    # scoped: My music has no party tunes, no winners
    mine = home.get("lis", scope="mine")
    assert tile(mine, "on_this_day") is None and tile(mine, "winners_unplayed") is None
    assert tile(mine, "forgotten") is not None
    # another day: no party
    other = home.get("lis", scope="all", date="03-03")
    assert tile(other, "on_this_day") is None and other["day"] == "03-03"
    # the order is the day's and the account's (same set)
    adm = tile(home.get("adm", scope="all"), "on_this_day")["play"]["ids"]
    nxt = tile(home.get("lis", scope="all", date="12-22"), "on_this_day")["play"]["ids"]
    assert set(adm) == set(nxt) == set(otd["play"]["ids"])
    assert adm != otd["play"]["ids"] and nxt != otd["play"]["ids"]
    assert tile(home.get("lis", scope="all"), "on_this_day") == otd          # (stable)


def test_rediscover_is_named_empty_for_a_new_account_on_a_day_without_parties(home):
    rep = home.get("ro", scope="mine")
    assert "rediscover" not in rows_by_id(rep)
    assert set(rep["empty"]) == {"continue", "rediscover", "most_played", "top_rated"}


def test_added_mine_groups_albums_and_album_less_files_by_folder(home):
    rep = home.get("lis", scope="mine")
    am = items(rep, "added_mine")
    keys = [(i["k"], i.get("album") or i.get("path")) for i in am]
    assert keys[:5] == [("folder", f"{SHARE}/s"), ("album", "Fresh"),
                        ("folder", f"{home.music}/Loose/One"),
                        ("folder", f"{home.music}/Loose/Two"), ("album", "Older")]
    fresh = am[1]
    assert fresh["count"] == 6 and fresh["album_artist"] == "Band A" and fresh["artist"] == ""
    older = next(i for i in am if i.get("album") == "Older")
    assert older["artist"] == "Band B" and older["album_artist"] == ""
    assert "added_mine" not in rows_by_id(home.get("lis", scope="online"))
    assert "new_online" not in rows_by_id(rep)
    # the link's window holds the oldest card: none past a year
    small = home.get("lis", scope="mine", n=6)
    assert len(items(small, "added_mine")) == 6
    assert "more" not in rows_by_id(small)["added_mine"]           # (a 400-day-old card)
    for tid in home.ids["sid"] + home.ids["mod"]:
        home.store.delete_track(tid)
    small = home.get("lis", scope="mine", n=6)
    assert len(items(small, "added_mine")) == 5                    # (the oldest: 40 days)
    assert rows_by_id(small)["added_mine"]["more"] == {
        "view": "search", "q": "source:local,share added:<90d"}


def test_new_online_lists_the_newest_collection_tunes_with_the_weeks_hint(home):
    rep = home.get("lis", scope="online")
    row_ = rows_by_id(rep)["new_online"]
    got = track_ids(rep, "new_online")
    newest = sorted(home.rows["hvsc"] + home.rows["ml"], key=lambda r: -r["added_at"])
    assert got == [r["id"] for r in newest[:12]]
    assert {i["badge"] for i in row_["items"]} <= {"hvsc", "modland"}
    assert row_["hint"] == {"collection": "HVSC", "count": 7, "days": 7}
    assert rep["added_week"] == 11                      # (7 HVSC + 4 Modland)
    small = home.get("lis", scope="online", n=6)
    assert rows_by_id(small)["new_online"]["more"] == {"view": "search",
                                                      "q": "source:collection added:<7d"}


def test_most_played_and_top_rated_follow_the_account_and_the_scope(home):
    uid = home.accts["lis"].id
    ids = home.ids
    home.play("lis", ids["album"][2], 3)
    home.play("lis", ids["hvsc"][5], 5)
    home.play("lis", ids["loose"][1], 1)
    home.store.set_rating(ids["mod"][0], 3, uid=uid)
    home.store.set_rating(ids["ml"][0], 5, uid=uid)
    rep = home.get("lis", scope="all")
    assert track_ids(rep, "most_played") == [ids["hvsc"][5], ids["album"][2], ids["loose"][1]]
    notes = [i["note"] for i in items(rep, "most_played")]
    assert notes == [{"plays": 5}, {"plays": 3}, {"plays": 1}]
    assert items(rep, "most_played")[0]["track"]["play_count"] == 5
    assert track_ids(rep, "top_rated") == [ids["ml"][0], ids["mod"][0]]
    assert items(rep, "top_rated")[0]["note"] == {"rating": 5}
    mine = home.get("lis", scope="mine")
    assert track_ids(mine, "most_played") == [ids["album"][2], ids["loose"][1]]
    assert track_ids(mine, "top_rated") == [ids["mod"][0]]
    for i in range(14):
        home.play("lis", ids["sid"][i])
    assert len(track_ids(home.get("lis", scope="all", n=6), "most_played")) == 6


def test_start_here_shows_until_twenty_plays_or_hide(home):
    rep = home.get("lis", scope="mine")
    st = {i["id"]: i for i in items(rep, "start")}
    assert set(st) == {"piano", "voices", "pattern", "scene_radio", "own"}
    own_sids = set(home.ids["sid"])
    assert {c["id"] for c in st["piano"]["candidates"]} <= own_sids
    assert {c["id"] for c in st["pattern"]["candidates"]} <= set(home.ids["mod"])
    assert st["piano"]["candidates"][0]["format"] == "SID"
    assert st["voices"]["candidates"][0]["id"] != st["piano"]["candidates"][0]["id"]
    assert st["own"] == {"k": "start", "id": "own", "q": "source:local,share", "total": 81}
    assert st["scene_radio"]["station"]["sid"] == "scene:nectarine"
    assert start_tile(home.get("lis", scope="all"), "winners")["total"] == 10
    home.users.set_prefs(home.accts["lis"].id, {"home_start_hidden": True})
    assert "start" not in rows_by_id(home.get("lis", scope="mine"))
    assert "start" in rows_by_id(home.get("adm", scope="mine"))
    home.play("adm", home.ids["album"][0], 20)
    rep = home.get("adm", scope="mine")
    assert rep["plays"] == 20 and "start" not in rows_by_id(rep)


def test_start_here_offers_a_named_classic_from_the_index_and_no_uncached_tune(home):
    rep = home.get("lis", scope="online")
    piano = start_tile(rep, "piano")
    assert [c["id"] for c in piano["candidates"]] == [home.monty]
    assert start_tile(rep, "pattern") is None              # (no classic module, none cached)
    assert start_tile(rep, "own") is None
    # a cached collection tune comes first
    from soniqboom.core import catalogue
    cached = home.ids["ml"][7]
    path = home.store.get_track(cached)["path"]
    orig = catalogue.is_cached
    try:
        catalogue.is_cached = lambda p: p == path or orig(p)
        from soniqboom.api import home as home_api
        home_api.clear()
        rep = home.get("lis", scope="online")
        assert [c["id"] for c in start_tile(rep, "pattern")["candidates"]] == [cached]
    finally:
        catalogue.is_cached = orig


def test_start_here_offers_one_named_classic_at_most(home):
    # (decision D15: one file request at the click, not three)
    cmd = row(f"{HVSC}:/MUSICIANS/H/Hubbard_Rob/Commando.sid", HVSC, 298, title="Commando",
              artist="Hubbard Rob", format="SID", genre=["SID"], duration=0.0, mtime=0,
              added_at=NOW - 300 * DAY)
    home.store.upsert_track(cmd)
    rep = home.get("lis", scope="online")
    assert [c["id"] for c in start_tile(rep, "piano")["candidates"]] == [home.monty]
    assert [c["id"] for c in start_tile(rep, "voices")["candidates"]] == [home.monty]


def test_an_empty_library_offers_add_your_music_to_an_admin(home):
    for group in home.rows.values():
        for r in group:
            home.store.delete_track(r["id"])
    # (music folders still added, every track gone — a scan under way, an
    # empty folder: no "Add your music"; the scan roots decide it)
    rep = home.get("adm")
    assert "add_music" not in {i["id"] for i in items(rep, "start")}
    assert rep["notices"] == []
    for root in (home.music, SHARE):
        home.store.delete_scan_dir(root)
    rep = home.get("adm")
    assert rep["scope"] == "all" and rep["scopes"] == {"mine": 0, "online": 0, "all": 0}
    assert {i["id"] for i in items(rep, "start")} == {"scene_radio", "add_music"}
    assert rep["notices"] == [{"id": "add_music", "admin": True}]
    assert [i["k"] for i in items(rep, "radio")] == ["stream"] * len(items(rep, "radio"))
    lis = home.get("lis")
    assert {i["id"] for i in items(lis, "start")} == {"scene_radio"}
    assert lis["notices"] == [{"id": "add_music", "admin": False}]


def test_a_date_it_cannot_read_is_today(home):
    import datetime
    today = datetime.date.today().strftime("%m-%d")
    for bad in ("13-40", "x", "02-30"):
        r = home.as_("lis").get("/api/home", params={"date": bad})
        assert r.status_code == 200 and r.json()["day"] == today, (bad, r.text[:200])
    assert home.as_("lis").get("/api/home", params={"date": "1" * 11}).status_code == 422


def test_n_bounds_the_shelves(home):
    rep = home.get("lis", scope="online", n=6)
    assert len(items(rep, "new_online")) == 6
    assert home.as_("lis").get("/api/home", params={"n": 5}).status_code == 422
    assert home.as_("lis").get("/api/home", params={"n": 25}).status_code == 422
    assert home.as_("lis").get("/api/home", params={"scope": "x"}).status_code == 422


def test_has_more_only_when_the_view_holds_more_than_n(home):
    """A shelf ``n`` cuts says ``has_more`` (the "See all" card) only when it
    had more than ``n`` — exactly ``n`` is the whole list (core/home.py
    ``N_ROWS``: each builder reads one past n, ``cut_to_n`` takes it off)."""
    ids = home.ids
    uid = home.accts["lis"].id
    # most played: exactly 6 played tunes → 6 cards, no more; a 7th → 6 cards + more
    six = ids["sid"][:6]
    for i, tid in enumerate(six):
        home.play("lis", tid, 10 - i)
    rep = home.get("lis", scope="all", n=6)
    mp = rows_by_id(rep)["most_played"]
    assert track_ids(rep, "most_played") == six and "has_more" not in mp
    home.play("lis", ids["sid"][6], 1)
    rep = home.get("lis", scope="all", n=6)                       # (a play: a new user part)
    mp = rows_by_id(rep)["most_played"]
    assert track_ids(rep, "most_played") == six and mp["has_more"] is True
    # n=7 holds all seven: no more again (another key in the caches)
    rep7 = home.get("lis", scope="all", n=7)
    assert len(track_ids(rep7, "most_played")) == 7 and "has_more" not in rows_by_id(rep7)["most_played"]
    # top rated: the same edge
    for tid in ids["mod"][:6]:
        home.store.set_rating(tid, 4, uid=uid)
    rep = home.get("lis", scope="all", n=6)
    assert len(track_ids(rep, "top_rated")) == 6 and "has_more" not in rows_by_id(rep)["top_rated"]
    home.store.set_rating(ids["ml"][0], 5, uid=uid)
    rep = home.get("lis", scope="all", n=6)
    assert len(track_ids(rep, "top_rated")) == 6 and rows_by_id(rep)["top_rated"]["has_more"] is True
    # the "added" shelves: more collection tunes and own groups than 6
    on = home.get("lis", scope="online", n=6)
    assert len(items(on, "new_online")) == 6 and rows_by_id(on)["new_online"]["has_more"] is True
    mine = home.get("lis", scope="mine", n=6)
    assert len(items(mine, "added_mine")) == 6 and rows_by_id(mine)["added_mine"]["has_more"] is True
    big = home.get("lis", scope="mine", n=24)                     # (fewer groups than 24)
    assert len(items(big, "added_mine")) < 24 and "has_more" not in rows_by_id(big)["added_mine"]
    # rows n doesn't cut never say it
    for r in rep["rows"]:
        if r["id"] not in ("most_played", "top_rated", "added_mine", "new_online"):
            assert "has_more" not in r, r["id"]


def test_track_cards_are_list_rows(home):
    rep = home.get("lis", scope="online")
    t = items(rep, "new_online")[0]["track"]
    from soniqboom.core.search_sets import LIST_DROP
    assert not (set(t) & LIST_DROP)
    assert {"id", "title", "artist", "format", "path", "duration"} <= set(t)


# ── per account, memo ──────────────────────────────────────────────────────

def test_two_accounts_get_their_own_rows_from_warm_and_cold_parts(home):
    ids = home.ids
    home.play("lis", ids["album"][0], 3)
    home.store.set_rating(ids["sid"][2], 5, uid=home.accts["lis"].id)
    home.play("ro", ids["loose"][0], 2)
    a1 = home.get("lis", scope="all")
    a2 = home.get("lis", scope="all")
    b1 = home.get("ro", scope="all")
    assert a1 == a2
    for rid in ("continue", "most_played"):
        assert items(a1, rid) != items(b1, rid), rid
    assert track_ids(b1, "top_rated") == [] and track_ids(a1, "top_rated") == [ids["sid"][2]]
    home.play("lis", ids["mod"][0], 9)
    a3 = home.get("lis", scope="all")
    assert track_ids(a3, "most_played")[0] == ids["mod"][0]
    assert home.get("ro", scope="all") == b1


def _etag(home, who, **params):
    params.setdefault("date", "12-21")
    r = home.as_(who).get("/api/home", params=params)
    assert r.status_code == 200
    return r.headers["ETag"], r.text


def _assert_moves(home, change, who="lis"):
    e1, b1 = _etag(home, who, scope="all")
    r = home.as_(who).get("/api/home", params={"scope": "all", "date": "12-21"},
                          headers={"If-None-Match": e1})
    assert r.status_code == 304 and r.headers["ETag"] == e1            # (warm, unchanged)
    assert r.headers["Cache-Control"] == "private, no-cache"
    change()
    e2, b2 = _etag(home, who, scope="all")
    assert e2 != e1 and b2 != b1


def test_an_unchanged_reload_is_a_304(home):
    e1, _b = _etag(home, "lis")
    r = home.as_("lis").get("/api/home", params={"date": "12-21"},
                            headers={"If-None-Match": f'W/{e1}, "x"'})
    assert r.status_code == 304 and not r.content


def test_a_rating_changes_the_reply(home):
    _assert_moves(home, lambda: home.store.set_rating(home.ids["album"][0], 4,
                                                      uid=home.accts["lis"].id))


def test_a_play_changes_the_reply(home):
    _assert_moves(home, lambda: home.play("lis", home.ids["album"][3]))


def test_a_scan_write_changes_the_reply(home):
    def scan():
        r = row(f"{home.music}/Albums/Newest/0.wav", home.music, 900, album="Newest",
                artist="Band C", added_at=NOW - 60)
        home.store.upsert_track(r)
    _assert_moves(home, scan)
    assert items(home.get("lis", scope="all"), "added_mine")[0]["album"] == "Newest"


def test_hide_duplicates_toggled_in_settings_changes_the_reply(home):
    ids = home.ids
    # a duplicate group: two local copies of one tune, the second not primary
    dup = row(f"{home.music}/Albums/Fresh/dup0.wav", home.music, 950, album="Fresh",
              artist="Band A", album_artist="Band A", added_at=NOW - 2 * DAY + 50,
              duplicate_group_id="g1", is_duplicate_primary=False)
    home.store.upsert_track(dup)
    home.store.update_track_fields(ids["album"][0], {"duplicate_group_id": "g1",
                                                     "is_duplicate_primary": True})
    before = home.get("adm", scope="all")["scopes"]["all"]

    def toggle():
        r = home.as_("adm").put("/api/admin/settings", json={"filter_duplicates": True})
        assert r.status_code == 200, r.text
    _assert_moves(home, toggle, who="adm")
    assert home.get("adm", scope="all")["scopes"]["all"] == before - 1


def test_a_favourite_station_changes_the_reply(home):
    def fav():
        from soniqboom.core import radiodir
        st = next(s for s in radiodir.SCENE_PACK if s["sid"] != "scene:nectarine")
        r = home.as_("lis").post("/api/stations/favorites", json=st)
        assert r.status_code == 200, r.text
    _assert_moves(home, fav)


def test_hiding_start_here_changes_the_reply(home):
    def hide():
        r = home.as_("lis").put("/api/me/prefs", json={"home_start_hidden": True})
        assert r.status_code == 200, r.text
    _assert_moves(home, hide)


def test_an_access_change_changes_the_reply(home):
    _assert_moves(home, lambda: home.users.set_library_access(
        home.accts["lis"].id, {"roots": [ph(home.music)], "collections": ["hvsc"]}))
    assert home.get("lis", scope="all")["scopes"]["online"] == 41


def test_an_enrichment_write_changes_the_reply(home):
    """Compo places, parties, chips are search-index fields: their writes
    move no browse clock (``_BROWSE_EXEMPT_FIELDS``), yet the winners and
    the party tunes read them."""
    rep = home.get("lis", scope="all")
    assert start_tile(rep, "winners")["total"] == 10
    seq = home.store._browse_seq
    for tid in home.ids["hvsc"][10:15]:
        home.store.update_track_fields(tid, {"scene_party": "Hushparty 1995",
                                             "scene_compo": "C64 Music", "scene_place": 1})
    assert home.store._browse_seq == seq              # (the case: no browse write)
    rep = home.get("lis", scope="all")
    assert start_tile(rep, "winners")["total"] == 15 == home.count("lis", "place:1")
    assert tile(rep, "on_this_day")["total"] == 15


def test_a_part_built_before_the_composer_index_is_rebuilt_when_it_lands(home, monkeypatch):
    """On a big library the first requests are served without the composer
    identities (``composer_index_async(cold=False)`` → None while the first
    build runs); the version of the index that lands then is in the key.
    (Here the index is stood in for: a test thread's build is not kept —
    ``store._memo_ok``.)"""
    from soniqboom.api import home as home_api
    from soniqboom.core import composers
    home.play("lis", home.ids["hvsc"][3])
    real_idx = home_api._composer_index

    async def none(store):
        return None
    monkeypatch.setattr(home_api, "_composer_index", none)
    monkeypatch.setattr(composers, "version_of", lambda store: 0)
    assert [i["k"] for i in items(home.get("lis"), "continue")] == ["folder"]
    monkeypatch.setattr(home_api, "_composer_index", real_idx)
    assert [i["k"] for i in items(home.get("lis"), "continue")] == ["folder"]   # (kept)
    monkeypatch.setattr(composers, "version_of", lambda store: 7)          # (it landed)
    assert [i["k"] for i in items(home.get("lis"), "continue")] == ["composer"]


def test_forgotten_favourites_leave_out_deleted_tracks(home):
    uid = home.accts["lis"].id
    a, b = home.ids["sid"][0], home.ids["hvsc"][4]
    for tid in (a, b):
        home.play("lis", tid, at=NOW - 365 * DAY)
        home.store.set_rating(tid, 5, uid=uid)
    home.store.delete_track(b)
    fgt = tile(home.get("lis", scope="all"), "forgotten")
    assert fgt["play"]["ids"] == [a] and fgt["total"] == 1


def test_a_heavy_listeners_part_is_built_in_steps(home, monkeypatch):
    """The account's part yields to the loop between its builders."""
    import asyncio
    from soniqboom.api import home as home_api
    from soniqboom.core import home as core_home
    names = [n for n, _f in core_home.user_steps(
        core_home.Ctx(home.store, "all", 12, 12, 21), "x", role="edit",
        prefs={}, lib={}, idx=None)]
    assert names == ["plays", "continue", "rediscover", "more_by", "radio", "start"]
    sleeps = []
    real = asyncio.sleep

    async def counted(d, *a, **k):
        sleeps.append(d)
        return await real(d, *a, **k)
    monkeypatch.setattr(home_api.asyncio, "sleep", counted)
    home_api.clear()
    home.get("lis")
    assert len(sleeps) >= 6 + 6                        # (library steps + user steps)


def test_twenty_pages_opening_together_build_the_library_part_once(home, monkeypatch):
    import asyncio
    from soniqboom.api import home as home_api
    from soniqboom.core import home as core_home
    calls = []
    real = core_home.library_steps

    def counted(ctx):
        calls.append(ctx.scope)
        return real(ctx)
    monkeypatch.setattr(core_home, "library_steps", counted)
    home_api.clear()
    user = home.accts["adm"]

    async def many():
        return await asyncio.gather(*(home_api.build(user, "all", "12-21", 12)
                                      for _ in range(20)))
    out = asyncio.run(many())
    assert len(calls) == 1 and all(o == out[0] for o in out)


# ── library access, availability ───────────────────────────────────────────

def test_a_restricted_account_sees_nothing_it_cannot_see(home):
    home.play("res", home.ids["album"][0])
    home.play("adm", home.ids["share"][0])
    for scope in ("mine", "online", "all"):
        r = home.as_("res").get("/api/home", params={"scope": scope, "date": "12-21"})
        text = r.text
        for mk in (SECRET, "share.invalid", "hvsc.invalid", "modland.invalid", "Cat Sid",
                   "Cat Mod", "Martin Galway", *home.ids["hvsc"], *home.ids["ml"],
                   *home.ids["share"]):
            assert mk not in text, (scope, mk)
    adm = home.as_("adm").get("/api/home", params={"scope": "all", "date": "12-21"}).text
    assert SECRET in adm or "share.invalid" in adm


def test_offline_tracks_are_marked_or_hidden_as_the_lists_do(home):
    from soniqboom.core import availability
    home.store.set_scan_dir_status(ML, "unavailable")
    availability.reset_for_tests()
    rep = home.get("lis", scope="online")
    ml = [i for i in items(rep, "new_online") if i["badge"] == "modland"]
    assert ml and all(i["track"].get("offline") for i in ml)
    home.store.set_config(availability.MODE_KEY, "hide")
    availability.reset_for_tests()
    rep = home.get("lis", scope="online")
    assert all(i["badge"] != "modland" for i in items(rep, "new_online"))
    assert rep["scopes"]["online"] == home.count("lis", "source:collection") == 41


# ── warming ────────────────────────────────────────────────────────────────

def test_while_the_search_indexes_build_the_rows_that_read_them_wait(home, monkeypatch):
    from soniqboom.api import home as home_api
    store = home.store
    calls = []
    monkeypatch.setattr(store, "_sx_ensure", lambda *a, **k: calls.append("ensure"))
    monkeypatch.setattr(store, "_sx_add_slice", lambda *a, **k: calls.append("slice"))
    todo = list(store._tracks)
    store._sx_todo, store._sx_pos = todo, 0
    home.play("lis", home.ids["hvsc"][0])
    home_api.clear()
    t0 = time.perf_counter()
    rep = home.get("lis", scope="all")
    assert time.perf_counter() - t0 < 2.0
    assert rep["warming"] is True
    assert not [i for i in items(rep, "radio") if i["k"] == "mix"]
    assert "rediscover" not in rows_by_id(rep) and "rediscover" not in rep["empty"]
    st = {i["id"] for i in items(rep, "start")}
    assert st.isdisjoint({"piano", "voices", "pattern", "winners"}) and "scene_radio" in st
    for rid in ("continue", "added_mine", "new_online", "most_played"):
        assert rid in rows_by_id(rep), rid
    assert calls == [] and store._sx_todo is todo and store._sx_pos == 0
    assert not home_api._LIB and not home_api._USER and not home_api._BASE
    store._sx_todo = None
    rep = home.get("lis", scope="all")
    assert rep["warming"] is False and "rediscover" in rows_by_id(rep)
    assert [i for i in items(rep, "radio") if i["k"] == "mix"]
    assert {"piano", "winners"} <= {i["id"] for i in items(rep, "start")}
    assert home_api._LIB and home_api._USER


# ── no fetch ───────────────────────────────────────────────────────────────

def test_drawing_home_and_its_covers_fetches_no_collection_file(home, monkeypatch):
    from soniqboom.core import catalogue, filesource
    srcs = {}
    for root in (HVSC, ML):
        srcs[root] = _CountingSource(b"M.K." * 600)
        monkeypatch.setitem(filesource._active_sources, root, srcs[root])
    monkeypatch.setattr(catalogue, "_new_fetches", collections.deque())
    home.play("lis", home.ids["hvsc"][2])
    home.store.set_rating(home.ids["ml"][1], 5, uid=home.accts["lis"].id)
    cards = set()
    for scope in ("mine", "online", "all"):
        rep = home.get("lis", scope=scope)
        for r in rep["rows"]:
            for it in r["items"]:
                if it["k"] == "track":
                    cards.add(it["track"]["id"])
                for c in it.get("candidates") or ():
                    cards.add(c["id"])
                if it.get("track_id"):
                    cards.add(it["track_id"])
    cat = {t for t in cards if catalogue.is_catalogue_path(home.store.get_track(t)["path"])}
    assert len(cat) >= 10
    arts = collections.Counter()
    for t in cat:
        r = home.as_("lis").get(f"/api/art/{t}/sm.jpg")
        assert r.status_code in (200, 404), (r.status_code, r.text[:200])
        arts[r.status_code] += 1
    assert all(not s.calls for s in srcs.values()), {k: s.calls[:3] for k, s in srcs.items()}
    assert not catalogue._new_fetches
    # control: a play of one of them asks the collection for its file
    tid = next(t for t in sorted(cat) if home.store.get_track(t)["path"].startswith(ML))
    home.as_("lis").get(f"/api/stream/{tid}", headers={"Range": "bytes=0-99"})
    assert catalogue._new_fetches and srcs[ML].calls, (list(catalogue._new_fetches),
                                                       srcs[ML].calls)
    print(f"\nno-fetch: {len(cat)} catalogue cards, covers {dict(arts)}; the play: "
          f"{len(catalogue._new_fetches)} new fetch(es), source calls "
          f"{[c[0] for c in srcs[ML].calls][:4]}")


def test_the_library_part_keys_on_the_skip_marks_and_the_remote_cache(home, tmp_path, monkeypatch):
    """``Ctx.playable`` reads the skip rules (setting and marks) and Start
    here reads ``catalogue.is_cached``: a change of either is a new key."""
    from soniqboom.api import home as home_api
    from soniqboom.core import remote_cache, skip_rules
    monkeypatch.setattr(remote_cache, "_cache", None)
    k1 = home_api._view_key(home.store)
    assert home_api._view_key(home.store) == k1                    # (stable)
    assert home_api._remote_cache_gen() is None                    # (not created by the look)
    monkeypatch.setattr(skip_rules, "_gen", skip_rules._gen + 1)   # (a mark)
    k2 = home_api._view_key(home.store)
    assert k2 != k1
    c = remote_cache.init_cache(tmp_path / "rc", 16)
    k3 = home_api._view_key(home.store)
    assert k3 != k2
    c._touch("share-x")                                            # (an entry added)
    assert home_api._view_key(home.store) != k3
    k4 = home_api._view_key(home.store)
    monkeypatch.setattr(skip_rules, "short_secs", lambda store=None: 30)
    assert home_api._view_key(home.store) != k4                    # (Skip short tunes on)


# ── UX8 P8: the radio row's own stations, "Add your music", the first start ──

def _radios(rep):
    return [i for i in items(rep, "radio") if i["k"] == "radio"]


def test_the_radio_row_leads_with_library_radio_then_deep_cuts(home):
    """Library Radio first, then Deep cuts (once the account's composers hold
    25 unplayed tunes), then the platform mixes and the streams — each
    station in the row's scope, its total the station list's."""
    from soniqboom.core import radio
    rep = home.get("lis", scope="all")
    kinds = [i["k"] for i in items(rep, "radio")]
    assert kinds[0] == "radio" and kinds.count("radio") == 1, kinds      # (no plays: no Deep cuts)
    lib = _radios(rep)[0]
    assert (lib["kind"], lib["key"], lib["label"], lib["scope"]) == ("library", "library", "Library Radio", "all")
    assert lib["total"] == rep["scopes"]["all"] and 1 <= len(lib["names"]) <= 3
    # Deep cuts: two own Rob Hubbard tunes played → his 28 unplayed others
    for tid in home.ids["sid"][:2]:
        home.play("lis", tid, n=3)
    rep = home.get("lis", scope="mine")
    radios = _radios(rep)
    assert [r["kind"] for r in radios] == ["library", "deep"]
    assert [i["k"] for i in items(rep, "radio")][:2] == ["radio", "radio"]
    assert items(rep, "radio")[2]["k"] == "mix"                           # (then the platforms)
    deep = radios[1]
    assert deep["label"] == "Deep cuts" and deep["scope"] == "mine" and deep["total"] == 28
    assert deep["names"][0] == "Rob Hubbard"
    assert radios[0]["total"] == rep["scopes"]["mine"]
    # the same numbers as the stations list the page plays them from
    with_list = {e["kind"]: e["total"] for e in home.as_("lis").get(
        "/api/smart/stations", params={"scope": "mine"}).json()["stations"]}
    assert with_list["library"] == radios[0]["total"] and with_list["deep"] == 28
    # online: the collections' tunes only
    on = _radios(home.get("lis", scope="online"))
    assert on and on[0]["kind"] == "library" and on[0]["scope"] == "online"
    assert on[0]["total"] == home.count("lis", "source:collection")
    radio.clear()


def test_a_station_plays_what_its_plate_promises(home):
    """The plate's station (kind + scope) deals only tunes of its scope."""
    rep = home.get("lis", scope="mine")
    lib = _radios(rep)[0]
    r = home.as_("lis").get("/api/smart/station", params={"kind": lib["kind"], "scope": lib["scope"],
                                                            "limit": 30})
    assert r.status_code == 200, r.text
    own = set(home.ids["album"] + home.ids["loose"] + home.ids["sid"] + home.ids["mod"]
              + home.ids["share"])
    got = [t["id"] for t in r.json()["tracks"]]
    assert len(got) == 30 and set(got) <= own


def test_offline_music_folders_hidden_get_no_add_your_music(home):
    """Every own folder offline + "Tracks on unavailable drives: Hide": the
    visible own count is 0, but folders are added — no "Add your music"
    tile or notice; the ``folders_offline`` notice says why instead.  In
    Mark mode the tunes show (greyed): no notice at all."""
    from soniqboom.core import availability
    for root in (home.music, SHARE):
        home.store.set_scan_dir_status(root, "unavailable")
    availability.reset_for_tests()
    rep = home.get("adm", scope="all")                 # (mark: shown, marked)
    assert rep["scopes"]["mine"] > 0 and rep["notices"] == []
    home.store.set_config(availability.MODE_KEY, "hide")
    availability.reset_for_tests()
    for who, admin in (("adm", True), ("lis", False)):
        rep = home.get(who)
        assert rep["scopes"]["mine"] == 0, who
        assert "add_music" not in {i["id"] for i in items(rep, "start")}, who
        assert rep["notices"] == [{"id": "folders_offline", "admin": admin}], (who, rep["notices"])
    # one folder back: its tunes show, no notice
    home.store.set_scan_dir_status(home.music, "ok")
    availability.reset_for_tests()
    rep = home.get("adm")
    assert rep["scopes"]["mine"] > 0 and rep["notices"] == []
    # control: no own folder added at all → the tile and the notice again
    for group in home.rows.values():
        for r in group:
            home.store.delete_track(r["id"])
    for root in (home.music, SHARE):
        home.store.delete_scan_dir(root)
    availability.reset_for_tests()
    rep = home.get("adm")
    assert "add_music" in {i["id"] for i in items(rep, "start")}
    assert rep["notices"] == [{"id": "add_music", "admin": True}]


def test_a_folder_being_removed_is_no_music_folder(home, monkeypatch):
    from soniqboom.core import home as core_home, removals
    assert sorted(core_home.own_folders(home.store)) == sorted([home.music, SHARE])
    monkeypatch.setattr(removals, "registry", lambda store=None: {home.music: {}, SHARE: {}})
    assert core_home.own_folders(home.store) == []


def test_the_first_starts_tunes_are_the_first_scanned_own_files_else_a_classic(home):
    """An administrator gets step 3's tunes per family (GET
    /api/home/first-run): the own tunes the scan added first (oldest first),
    else the family's named classic from the collections' index; none for a
    family with neither.  Not for other accounts; the Home reply carries
    none; "Set up again" after "Done" still gets them."""
    assert "first_run" not in home.get("adm")
    fr = home.fr("adm")
    sid = [t["id"] for t in fr["c64"]["tracks"]]
    by_added = sorted(home.rows["sid"], key=lambda r: (r["added_at"], r["id"]))
    assert sid == [r["id"] for r in by_added[:3]] and fr["c64"]["own"] is True
    assert all(t["format"] == "SID" for t in fr["c64"]["tracks"])
    assert [t["id"] for t in fr["amiga"]["tracks"]] == [r["id"] for r in
                                                        sorted(home.rows["mod"], key=lambda r: (r["added_at"], r["id"]))[:3]]
    assert "consoles" not in fr and "pc" not in fr
    home.fr("lis", status=403)                                                 # (not an admin)
    # no own SID tunes left → the C64 classic of the index (Monty on the Run)
    for tid in home.ids["sid"]:
        home.store.delete_track(tid)
    fr = home.fr("adm")
    assert [t["id"] for t in fr["c64"]["tracks"]] == [home.monty] and fr["c64"]["own"] is False
    home.users.set_prefs(home.accts["adm"].id, {"first_run_done": True})
    assert home.fr("adm")["c64"]["tracks"][0]["id"] == home.monty


def test_the_first_starts_tunes_fetch_no_collection_file(home, monkeypatch):
    from soniqboom.core import catalogue, filesource
    srcs = {r: _CountingSource(b"M.K." * 600) for r in (HVSC, ML)}
    for root, src in srcs.items():
        monkeypatch.setitem(filesource._active_sources, root, src)
    monkeypatch.setattr(catalogue, "_new_fetches", collections.deque())
    for tid in home.ids["sid"]:
        home.store.delete_track(tid)
    assert home.fr("adm")["c64"]["tracks"][0]["id"] == home.monty
    for scope in ("mine", "online", "all"):
        assert _radios(home.get("adm", scope=scope))
    assert all(not s.calls for s in srcs.values()), {k: s.calls[:3] for k, s in srcs.items()}
    assert not catalogue._new_fetches


def test_the_first_starts_c64_tune_is_a_sid_file_before_an_older_goattracker_song(home):
    # (a GoatTracker song plays on the SID chip too but has no Piano tab)
    music = str(home.music)
    gt = [row(f"{music}/C64/GT/g{i}.sng", music, 290 + i, title=f"Goat {i}",
              format="GoatTracker", genre=["Chiptune", "C64"], added_at=NOW - 900 * DAY + i)
          for i in range(4)]
    for r in gt:
        home.store.upsert_track(r)
    assert all(r["id"] in home.store._tag_chip.get("sid", ()) for r in gt), "the fixture's songs are SID-chip songs"
    fr = home.fr("adm")["c64"]
    by_added = sorted(home.rows["sid"], key=lambda r: (r["added_at"], r["id"]))
    assert [t["id"] for t in fr["tracks"]] == [r["id"] for r in by_added[:3]]
    # no SID file left: the GoatTracker songs, oldest first
    for tid in home.ids["sid"]:
        home.store.delete_track(tid)
    fr = home.fr("adm")["c64"]
    assert fr["own"] is True and [t["id"] for t in fr["tracks"]] == [r["id"] for r in gt[:3]]


def test_the_first_starts_amiga_tune_is_a_tracker_module_before_an_older_uade_format(home):
    # (a TFMX song plays on Paula too but opens on Info only — no Voices)
    music = str(home.music)
    tf = [row(f"{music}/Amiga/TFMX/mdat.t{i}", music, 280 + i, title=f"Tfmx {i}",
              format="TFMX", genre=["Amiga"], added_at=NOW - 900 * DAY + i)
          for i in range(3)]
    for r in tf:
        home.store.upsert_track(r)
    assert all(r["id"] in home.store._tag_chip.get("paula", ()) for r in tf), "the fixture's songs are Paula songs"
    mods = sorted(home.rows["mod"], key=lambda r: (r["added_at"], r["id"]))
    assert [t["id"] for t in home.fr("adm")["amiga"]["tracks"]] == [r["id"] for r in mods[:3]]
