# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-account library access (core/access.py): an admin sets which music
folders, shares and online collections an account sees; a track it can't see
answers exactly as one that doesn't exist, on every surface.

The library: two local scan roots, one nested in the other (``Music`` and
``Music/Box``), a third local root (``Other``, the "secret" one: every marker
word below names only its tracks) and a stubbed online collection
(``testcat``).  Accounts: ``res`` (an allowlist of ``Music`` alone — so it sees
the nested ``Box`` too), ``inn`` (``Music/Box`` and the collection), ``all``
(no allowlist), ``adm`` (an admin) — all through the real app (``main.app``
over ``TestClient``: the request gate, the routers, Subsonic ``/rest`` with an
API key and with token auth, public share links).

``tests/test_library_access_routes.py`` walks every route of the app.
"""
from __future__ import annotations

import copy
import hashlib
import struct
import uuid
import wave
from pathlib import Path

import pytest

from soniqboom.core import access

SECRET_WORD = "zebrafish"         # in the titles of Other's tracks only
SECRET_ARTIST = "Quokka Secret"
SECRET_ALBUM = "Hidden Harbour"
SECRET_GENRE = "Klezmercore"
SECRET_YEAR = 1963
SECRET_GAME = "Mystery Manor"
SECRET_CREW = "Shadowcrew"
SECRET_PARTY = "Hushparty"
CAT_WORD = "narwhal"              # in the collection's titles only
PW = "Password123!x"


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


def _row(p: str, root: str, i: int, **kw) -> dict:
    from soniqboom.models.track import Track
    d = p.split(":/")[0] if "://" in p and ":/" in p[8:] else p
    d = p.rsplit("/", 1)[0]
    row = Track(id=tid_of(p), path=p, title=f"Song {i:03d}", artist=f"Artist {i % 3}",
                album=f"Album {i % 2}", genre=["Pop"], year=1990 + i % 4,
                duration=10.0 + i, format="WAV", added_at=1000 + i, mtime=1.7e9,
                file_size=1000, dir_hash=ph(d), scan_root_hash=ph(root)).model_dump()
    row.pop("embedding", None)
    row.update(kw)
    return row


class Lib:
    pass


@pytest.fixture
def lib(tmp_path, tmp_data_dir, monkeypatch):
    import anyio.from_thread
    from fastapi.testclient import TestClient

    from soniqboom.api import fstree, library, smart, subsonic
    from soniqboom.core import availability, catalogue, catalogue_view, shuffle_order
    from soniqboom.core import store as store_mod
    from soniqboom.core import users
    from soniqboom.core.store import TrackStore

    music = tmp_path / "Music"
    box = music / "Box"
    other = tmp_path / "Other"
    cat = "ftp://cat.invalid/pub/mods"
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
    availability.reset_for_tests()
    shuffle_order.clear()
    access._instances.clear()
    catalogue.register_root(cat, key="testcat", label="TestCat",
                            subsonic_visible=lambda: True)

    rows: dict[str, list[dict]] = {"music": [], "box": [], "other": [], "cat": []}
    for i in range(10):
        p = music / f"a{i // 5}" / f"m{i}.wav"
        rows["music"].append(_row(str(p), str(music), i))
    for i in range(5):
        p = box / "b" / f"x{i}.wav"
        rows["box"].append(_row(str(p), str(box), 20 + i, title=f"Boxed {i:03d}"))
    for i in range(8):
        p = other / "c" / f"o{i}.wav"
        rows["other"].append(_row(str(p), str(other), 40 + i,
                                  title=f"{SECRET_WORD.title()} {i:03d}",
                                  artist=SECRET_ARTIST, album=SECRET_ALBUM,
                                  album_artist=SECRET_ARTIST, composer=SECRET_ARTIST,
                                  genre=[SECRET_GENRE], year=SECRET_YEAR, game=SECRET_GAME,
                                  scene_group=SECRET_CREW, scene_party=SECRET_PARTY,
                                  scene_compo="Music", scene_place=1))
    for i in range(4):
        p = f"{cat}:/x/{CAT_WORD}{i}.mod"
        rows["cat"].append(_row(p, cat, 60 + i, title=f"{CAT_WORD.title()} {i:03d}",
                                artist="Cat Artist", format="ProTracker"))
    for r in (str(music), str(box), str(other)):
        s.upsert_scan_dir(r)
    s.upsert_scan_dir(cat)
    for group in rows.values():
        for r in group:
            if "://" not in r["path"]:
                _wav(Path(r["path"]))
            s.upsert_track(copy.deepcopy(r))
            s.store_hash_lookup(r["path"].rsplit("/", 1)[0])

    us = users.UserStore(tmp_data_dir)
    monkeypatch.setattr(users, "_instance", us)
    accts = {}
    for name, role in (("res", "edit"), ("inn", "readonly"), ("all", "edit"), ("adm", "admin")):
        u = us.create(name, PW, role)
        accts[name] = u
    us.set_library_access(accts["res"].id, {"roots": [ph(str(music))]})
    us.set_library_access(accts["inn"].id, {"roots": [ph(str(box))],
                                            "collections": ["testcat"]})
    tokens = {n: us.issue_session(u.id)[0] for n, u in accts.items()}
    keys = {n: us.create_api_key(u.id, "test")[0] for n, u in accts.items()}

    import soniqboom.main as main
    with anyio.from_thread.start_blocking_portal() as portal:
        c = TestClient(main.app, base_url="http://testserver")
        c.portal = portal
        L = Lib()
        L.c, L.store, L.users, L.accts, L.tokens, L.keys = c, s, us, accts, tokens, keys
        L.music, L.box, L.other, L.cat = str(music), str(box), str(other), cat
        L.rows = rows
        L.ids = {k: [r["id"] for r in v] for k, v in rows.items()}

        class _As:
            """The client as one account: its session cookie on every request
            (``c`` is shared — each call sets the cookie again)."""

            def __init__(self, who):
                self.who = who

            def __getattr__(self, verb):
                fn = getattr(c, verb)

                def call(*a, **kw):
                    c.cookies.clear()
                    if self.who:
                        c.cookies.set("sb_session", tokens[self.who])
                    return fn(*a, **kw)
                return call
        L.as_ = _As

        def rest(who, method, **params):
            c.cookies.clear()
            q = {"apiKey": keys[who], "f": "json", "v": "1.16.1", "c": "test", **params}
            r = c.get(f"/rest/{method}", params=q)
            assert r.status_code == 200, (method, r.status_code, r.text[:300])
            return r.json()["subsonic-response"]
        L.rest = rest
        yield L
    catalogue.unregister_root(cat)
    availability.reset_for_tests()
    access._instances.clear()


def _ids(rows) -> set:
    return {r["id"] for r in rows}


def _body(resp) -> str:
    return resp.text


# ── The rule ────────────────────────────────────────────────────────────────

def test_the_stored_value_and_the_defaults(lib):
    from soniqboom.models.user import User
    assert access.normalize_spec(None) is None
    assert access.normalize_spec({"all": True}) is None
    assert access.normalize_spec({"roots": ["ABCDEF0123456789"], "collections": ["HVSC"]}) == \
        {"roots": ["abcdef0123456789"], "collections": ["hvsc"]}
    for bad in ("x", [], {"roots": "x"}, {"roots": ["../etc"]}, {"other": 1},
                {"collections": ["a b"]}, {"all": "yes"}):
        with pytest.raises(ValueError):
            access.normalize_spec(bad)
    # a broken stored value fails closed (nothing), a missing one is everything
    assert access.from_storage({"roots": 5}) == {"roots": [], "collections": []}
    u = User.from_storage({"id": "u", "username": "x", "password_hash": "h"})
    assert u.library_access is None and access.for_user(u) is None
    # admins always see everything; a new account sees everything
    adm = lib.accts["adm"]
    assert access.for_user(adm) is None
    new = lib.users.create("newbie", PW, "readonly")
    assert new.library_access is None and access.for_user(new) is None
    assert access.for_user(lib.users.get(lib.accts["res"].id)) is not None
    # round trip through users.json (a second store reads the same file)
    from soniqboom.core.users import UserStore
    again = UserStore(Path(lib.users._path).parent if hasattr(lib.users, "_path")
                      else Path(str(lib.users.data_dir)))
    got = again.get(lib.accts["inn"].id)
    assert got.library_access == {"roots": [ph(lib.box)], "collections": ["testcat"]}


def test_nested_roots_and_the_collection(lib):
    store = lib.store
    res = access.for_user(lib.users.get(lib.accts["res"].id))
    inn = access.for_user(lib.users.get(lib.accts["inn"].id))
    # granting the outer root shows the inner root's tracks too
    assert res.visible_ids(store) == set(lib.ids["music"]) | set(lib.ids["box"])
    # granting only the inner root shows just it (and the granted collection)
    assert inn.visible_ids(store) == set(lib.ids["box"]) | set(lib.ids["cat"])
    assert res.hidden_ids(store) == set(lib.ids["other"]) | set(lib.ids["cat"])
    assert res.allows_path(lib.box + "/b") and not inn.allows_path(lib.music + "/a0")
    assert res.allows_root(ph(lib.box)) and not inn.allows_root(ph(lib.music))
    # a track still tagged with the outer root but lying under the inner one
    # (before a scan handed it over) follows its path
    stray = _row(lib.box + "/b/stray.wav", lib.music, 99)
    store.upsert_track(stray)
    assert inn.allows_id(stray["id"], store) and stray["id"] in inn.visible_ids(store)


def test_a_root_added_later_is_not_granted(lib):
    store = lib.store
    res = access.for_user(lib.users.get(lib.accts["res"].id))
    before = res.token(store)
    late = str(Path(lib.other).parent / "Later")
    store.upsert_scan_dir(late)
    r = _row(late + "/l/new.wav", late, 7, title="Latecomer")
    store.upsert_track(r)
    assert not res.allows_id(r["id"], store)
    assert r["id"] in res.hidden_ids(store)
    got = lib.as_("res").get("/api/tracks", params={"limit": 1000}).json()
    assert r["id"] not in _ids(got)
    assert r["id"] in _ids(lib.as_("all").get("/api/tracks", params={"limit": 1000}).json())
    # (the visible set didn't change: the token stays)
    assert res.token(store) == before


# ── Lists, counts, pagination ───────────────────────────────────────────────

def test_lists_counts_and_pages_hold_only_what_the_account_sees(lib):
    vis = set(lib.ids["music"]) | set(lib.ids["box"])
    c = lib.as_("res")
    got = c.get("/api/tracks", params={"limit": 1000}).json()
    assert _ids(got) == vis
    # filtered before the page is cut: distinct pages, all of it, nothing else
    pages = [c.get("/api/tracks", params={"limit": 4, "offset": o}).json()
             for o in range(0, 20, 4)]
    flat = [t["id"] for p in pages for t in p]
    assert len(flat) == len(set(flat)) == len(vis) and set(flat) == vis
    assert [len(p) for p in pages] == [4, 4, 4, 3, 0]
    assert c.get("/api/tracks/count").json()["count"] == len(vis)
    counts = c.get("/api/library/counts").json()
    assert counts["tracks"] == len(vis)
    every = lib.as_("all").get("/api/tracks/count").json()["count"]
    assert every == sum(len(v) for v in lib.ids.values())
    assert lib.as_("adm").get("/api/library/counts").json()["tracks"] == every
    # the shuffled list too
    sh = lib.as_("res").get("/api/tracks/shuffled", params={"limit": 500, "seed": 7})
    assert sh.status_code == 200, sh.text
    sh = sh.json()
    rows = sh if isinstance(sh, list) else sh.get("tracks")
    got = {t["id"] for t in rows}
    assert got == vis, ({k: len(got & set(v)) for k, v in lib.ids.items()}, sh.get("total"))


@pytest.mark.parametrize("url,marker", [
    ("/api/library/artists", SECRET_ARTIST),
    ("/api/library/album-artists", SECRET_ARTIST),
    ("/api/library/albums", SECRET_ALBUM),
    ("/api/library/genres", SECRET_GENRE),
    ("/api/library/years", str(SECRET_YEAR)),
    ("/api/library/composers", "Cat Artist"),        # (the collection's tracker tunes)
    ("/api/smart/recently-added?limit=500", SECRET_WORD.title()),
    ("/api/smart/unplayed?limit=500", SECRET_WORD.title()),
    ("/api/library/dirs", "/Other"),
    ("/api/library/hashes", "/Other"),
    ("/api/ui-config", "/Other"),
    ("/api/ui-config", "ftp://cat.invalid"),
])
def test_aggregates_and_folder_lists_leave_out_what_the_account_cant_see(lib, url, marker):
    if url == "/api/ui-config":
        from soniqboom.config import settings
        lib_aliases = {lib.other: "Other alias", lib.music: "Music alias"}
        import pytest as _p
        mp = _p.MonkeyPatch()
        mp.setattr(settings, "folder_aliases", lib_aliases)
    else:
        mp = None
    try:
        adm = lib.as_("adm").get(url)
        assert adm.status_code == 200 and marker in adm.text, (url, adm.text[:300])
        res = lib.as_("res").get(url)
        assert res.status_code == 200 and marker not in res.text, (url, res.text[:500])
    finally:
        if mp is not None:
            mp.undo()


def test_a_hidden_folders_hash_is_not_found(lib):
    h = ph(lib.other + "/c")
    a = lib.as_("res").get(f"/api/library/hashes/{h}")
    b = lib.as_("res").get("/api/library/hashes/0123456789abcdef")
    assert a.status_code == b.status_code == 404
    assert a.json()["detail"].replace(h, "X") == b.json()["detail"].replace("0123456789abcdef", "X")
    assert lib.as_("adm").get(f"/api/library/hashes/{h}").status_code == 200
    assert lib.as_("res").get(f"/api/library/hashes/{ph(lib.box + '/b')}").status_code == 200


def test_search_near_match_and_saved_searches_do_not_reveal_hidden_words(lib):
    c = lib.as_("res")
    for q in (SECRET_WORD, SECRET_ARTIST, CAT_WORD):
        r = c.get("/api/search", params={"q": q})
        assert r.status_code == 200 and r.json() == [], (q, r.text[:200])
        page = c.get("/api/search/page", params={"q": q}).json()
        assert not page.get("tracks") and not page.get("corrected"), page
    # a typo of a word only hidden tracks hold is not "corrected" to it
    typo = SECRET_WORD[:-1] + "j"
    adm = lib.as_("adm").get("/api/search/page", params={"q": typo}).json()
    assert adm.get("corrected"), adm                          # (the admin's is)
    page = c.get("/api/search/page", params={"q": typo}).json()
    assert not page.get("corrected") and not page.get("tracks"), page
    assert SECRET_WORD not in str(page)
    # a smart playlist (saved search) evaluates for its reader
    r = lib.as_("res").post("/api/playlists", json={"name": "S", "query": SECRET_WORD})
    assert r.status_code in (200, 201), r.text
    pid = r.json()["id"]
    assert lib.as_("res").get(f"/api/playlists/{pid}").json()["tracks"] == []


def test_quick_search_and_filter(lib):
    c = lib.as_("res")
    r = c.get("/api/search/quick", params={"q": SECRET_WORD})
    assert r.status_code == 200 and SECRET_WORD.title() not in r.text
    r = lib.as_("adm").get("/api/search/quick", params={"q": SECRET_WORD})
    assert SECRET_WORD.title() in r.text
    r = c.get("/api/search/filter", params={"artist": SECRET_ARTIST})
    assert r.status_code in (200, 422) and SECRET_WORD.title() not in r.text


# ── One track: the same answer as for none ──────────────────────────────────

@pytest.mark.parametrize("sub", ["", "/extended", "/lyrics", "/chapters", "/waveform",
                                 "/rating", "/stats", "/vu", "/voices", "/patterns",
                                 "/package-members"])
def test_a_hidden_track_is_a_404_like_a_missing_one(lib, sub):
    hidden = lib.ids["other"][0]
    missing = "00000000-0000-0000-0000-000000000000"
    c = lib.as_("res")
    a = c.get(f"/api/tracks/{hidden}{sub}")
    b = c.get(f"/api/tracks/{missing}{sub}")
    assert a.status_code == 404 and (a.status_code, a.text) == (b.status_code, b.text), \
        (sub, a.status_code, a.text[:200], b.status_code, b.text[:200])
    # the admin gets past the gate (whatever the endpoint answers then)
    assert lib.as_("adm").get(f"/api/tracks/{hidden}{sub}").text != a.text or sub not in ("",)


def test_track_by_id_batch_and_art(lib):
    hidden, shown = lib.ids["other"][0], lib.ids["box"][0]
    c = lib.as_("res")
    assert c.get(f"/api/tracks/{shown}").status_code == 200
    assert lib.as_("inn").get(f"/api/tracks/{shown}").status_code == 200
    assert lib.as_("inn").get(f"/api/tracks/{lib.ids['music'][0]}").status_code == 404
    got = c.post("/api/tracks/meta/batch", json={"ids": [hidden, shown]})
    assert got.status_code == 200, got.text
    assert hidden not in got.text and shown in got.text
    for url in (f"/api/art/{hidden}", f"/api/art/{hidden}/sm.jpg"):
        a = c.get(url)
        b = c.get(url.replace(hidden, "00000000-0000-0000-0000-000000000000"))
        assert a.status_code == 404 and (a.status_code, a.text) == (b.status_code, b.text)
    st = c.post("/api/art/status", json={"ids": [hidden]})
    assert hidden not in st.text
    for url, body in (("/api/tracks/meta/ratings/batch", {"ids": [hidden]}),
                      ("/api/tracks/meta/playstats/batch", {"ids": [hidden]}),
                      ("/api/tracks/meta/availability", {"ids": [hidden]}),
                      ("/api/tracks/meta/waveforms", {"ids": [hidden]})):
        r = c.post(url, json=body)
        assert hidden not in r.text, (url, r.text[:200])


def test_streams_downloads_and_prewarm(lib):
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    missing = "00000000-0000-0000-0000-000000000000"
    c = lib.as_("res")
    assert c.get(f"/api/stream/{shown}").status_code in (200, 206)
    a, b = c.get(f"/api/stream/{hidden}"), c.get(f"/api/stream/{missing}")
    assert a.status_code == 404 and (a.status_code, a.text) == (b.status_code, b.text), \
        (a.status_code, a.text[:200], b.status_code, b.text[:200])
    a, b = c.head(f"/api/stream/{hidden}"), c.head(f"/api/stream/{missing}")
    assert a.status_code == b.status_code == 404
    for sub in ("/render-status", "/transcode-status", "/endless"):
        a, b = c.get(f"/api/stream/{hidden}{sub}"), c.get(f"/api/stream/{missing}{sub}")
        assert (a.status_code, a.text) == (b.status_code, b.text), (sub, a.text, b.text)
    a = c.post(f"/api/stream/{hidden}/prewarm")
    b = c.post(f"/api/stream/{missing}/prewarm")
    assert (a.status_code, a.text) == (b.status_code, b.text)
    # (the admin streams it)
    assert lib.as_("adm").get(f"/api/stream/{hidden}").status_code in (200, 206)
    # an export of a hidden track: as of a missing one
    a = c.post(f"/api/tracks/{hidden}/export")
    b = c.post(f"/api/tracks/{missing}/export")
    assert a.status_code == 404 and (a.status_code, a.text) == (b.status_code, b.text)


def test_folder_tree_and_by_dir(lib):
    c = lib.as_("res")
    r = c.get("/api/fstree/children", params={"path": lib.other})
    r2 = c.get("/api/fstree/children", params={"path": "/nonexistent/folder"})
    assert r.status_code == r2.status_code == 403
    assert c.get("/api/fstree/children", params={"path": lib.music}).status_code == 200
    r = c.get("/api/fstree/tracks", params={"path": lib.other + "/c"})
    assert r.status_code == 403
    r = c.get("/api/library/by-dir", params={"dir": lib.other + "/c"})
    assert SECRET_WORD.title() not in r.text
    # the inner root alone: its folder opens, the outer root's doesn't
    i = lib.as_("inn")
    assert i.get("/api/fstree/children", params={"path": lib.box}).status_code == 200
    assert i.get("/api/fstree/children", params={"path": lib.music}).status_code == 403
    assert i.get("/api/fstree/tracks", params={"path": lib.music + "/a0"}).status_code == 403


# ── Playlists, queue ─────────────────────────────────────────────────────────

def test_playlist_entries_hidden_from_a_reader_stay_for_the_owner(lib):
    every = lib.ids["music"][:2] + lib.ids["other"][:2]
    r = lib.as_("all").post("/api/playlists", json={"name": "Mixed", "track_ids": every})
    assert r.status_code in (200, 201), r.text
    pid = r.json()["id"]
    assert lib.as_("all").put(f"/api/playlists/{pid}", json={"shared": True}).status_code == 200
    mine = lib.as_("all").get(f"/api/playlists/{pid}").json()
    assert [t["id"] for t in mine["tracks"]] == every
    theirs = lib.as_("res").get(f"/api/playlists/{pid}").json()
    assert [t["id"] for t in theirs["tracks"]] == every[:2]
    assert theirs["track_ids"] == every[:2]
    assert not any(h in str(theirs) for h in lib.ids["other"])
    shared = lib.as_("res").get("/api/playlists/shared").json()
    row = next(p for p in (shared if isinstance(shared, list) else shared["playlists"])
               if p["id"] == pid)
    assert row["track_count"] == 2
    exp = lib.as_("res").get(f"/api/playlists/{pid}/export")
    assert SECRET_WORD.title() not in exp.text and "Other" not in exp.text
    # the owner loses access to two entries: an edit of the list keeps them
    lib.users.set_library_access(lib.accts["all"].id, {"roots": [ph(lib.music)]})
    shown = [t["id"] for t in lib.as_("all").get(f"/api/playlists/{pid}").json()["tracks"]]
    assert shown == every[:2]
    r = lib.as_("all").put(f"/api/playlists/{pid}", json={"track_ids": shown[::-1]})
    assert r.status_code == 200, r.text
    stored = [e if isinstance(e, str) else e["id"] for e in lib.store._playlists[pid]["track_ids"]]
    assert [t for t in stored if t in shown] == shown[::-1]
    assert sorted(stored) == sorted(every)          # (the two it doesn't see: kept)
    lib.users.set_library_access(lib.accts["all"].id, None)
    assert len(lib.as_("all").get(f"/api/playlists/{pid}").json()["tracks"]) == 4


def test_the_saved_play_queue_skips_hidden_songs(lib):
    from soniqboom.core.subsonic_state import get_state
    import anyio
    ids = [lib.ids["other"][0], lib.ids["music"][0], lib.ids["other"][1], lib.ids["music"][1]]
    st = get_state()

    async def save(cur):
        await st.save_play_queue(lib.accts["res"].id, ids, current_index=cur, position=1234,
                                 changed_by="test")
    lib.c.portal.call(save, 0)               # (the current song is hidden)
    q = lib.as_("res").get("/api/me/play-queue").json()
    assert q["ids"] == [ids[1], ids[3]]
    assert q["current"] == ids[1] and q["current_index"] == 0 and q["position"] == 0
    lib.c.portal.call(save, 3)               # (a visible one: its place and position kept)
    q = lib.as_("res").get("/api/me/play-queue").json()
    assert q["ids"] == [ids[1], ids[3]] and q["current_index"] == 1 and q["position"] == 1234
    sub = lib.rest("res", "getPlayQueue")["playQueue"]
    assert [e["id"] for e in sub.get("entry", [])] == [ids[1], ids[3]], sub
    assert SECRET_WORD.title() not in str(sub)
    # the owner of the queue sees all of it once the allowlist is lifted
    lib.users.set_library_access(lib.accts["res"].id, None)
    assert lib.as_("res").get("/api/me/play-queue").json()["ids"] == ids


# ── Live change, no re-login ─────────────────────────────────────────────────

def test_a_change_applies_to_the_next_request_of_every_sign_in(lib):
    every = sum(len(v) for v in lib.ids.values())
    uid = lib.accts["all"].id
    c = lib.as_("all")
    assert c.get("/api/tracks/count").json()["count"] == every
    assert len(lib.rest("all", "search3", query=SECRET_WORD)["searchResult3"].get("song", [])) == 8
    r = lib.as_("adm").put(f"/api/users/{uid}/library-access",
                           json={"library_access": {"roots": [ph(lib.box)]}})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["library_access"] == {"roots": [ph(lib.box)], "collections": []}
    c = lib.as_("all")                          # (the same session cookie)
    assert c.get("/api/tracks/count").json()["count"] == 5
    assert lib.rest("all", "search3", query=SECRET_WORD)["searchResult3"].get("song", []) == []
    r = lib.as_("adm").put(f"/api/users/{uid}/library-access", json={"library_access": None})
    assert r.status_code == 200
    assert lib.as_("all").get("/api/tracks/count").json()["count"] == every


def test_the_admin_endpoints(lib):
    adm = lib.as_("adm")
    src = adm.get("/api/users/library-sources").json()["sources"]
    kinds = {s["id"]: s["kind"] for s in src}
    assert kinds[ph(lib.music)] == "folder" and kinds["c:testcat"] == "collection"
    assert src[-1]["kind"] == "collection"
    for who in ("res", "all"):
        assert lib.as_(who).get("/api/users/library-sources").status_code == 403
        assert lib.as_(who).put(f"/api/users/{lib.accts['inn'].id}/library-access",
                                json={"library_access": None}).status_code == 403
    r = adm.put(f"/api/users/{lib.accts['adm'].id}/library-access",
                json={"library_access": {"roots": []}})
    assert r.status_code == 400
    r = adm.put(f"/api/users/{lib.accts['res'].id}/library-access",
                json={"library_access": {"roots": ["not-a-hash"]}})
    assert r.status_code == 400
    assert adm.put("/api/users/nope/library-access",
                   json={"library_access": None}).status_code == 404
    # CSRF: a cross-origin write is refused by the gate
    r = adm.put(f"/api/users/{lib.accts['res'].id}/library-access",
                json={"library_access": None}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    # an account sees its own allowlist (to explain an empty library), nothing more
    me = lib.as_("res").get("/api/auth/me").json()
    assert (me.get("user") or me).get("library_access") == {"roots": [ph(lib.music)],
                                                            "collections": []}


# ── Subsonic ────────────────────────────────────────────────────────────────

def _songs(resp, key="searchResult3"):
    return resp.get(key, {}).get("song", [])


def test_subsonic_folders_lists_and_lookups(lib):
    names = {f["name"] for f in lib.rest("res", "getMusicFolders")["musicFolders"]["musicFolder"]}
    assert names == {"Music", "Box"}
    names = {f["name"] for f in lib.rest("inn", "getMusicFolders")["musicFolders"]["musicFolder"]}
    assert names == {"Box", "TestCat"}
    assert "Other" in {f["name"] for f in
                       lib.rest("adm", "getMusicFolders")["musicFolders"]["musicFolder"]}
    assert _songs(lib.rest("res", "search3", query=SECRET_WORD)) == []
    assert _songs(lib.rest("res", "search3", query=CAT_WORD)) == []
    assert len(_songs(lib.rest("inn", "search3", query=CAT_WORD))) == 4
    adm_hit = _songs(lib.rest("adm", "search3", query=SECRET_WORD))[0]
    hidden = adm_hit["id"]
    missing = "00000000-0000-0000-0000-000000000000"
    for method, params in (("getSong", {"id": hidden}), ("getAlbum", {"id": adm_hit["albumId"]}),
                           ("getArtist", {"id": adm_hit["artistId"]}),
                           ("getMusicDirectory", {"id": adm_hit.get("parent") or hidden}),
                           ("getSimilarSongs", {"id": hidden})):
        got = lib.rest("res", method, **params)
        none = lib.rest("res", method, **{k: missing if k == "id" else v
                                         for k, v in params.items()})
        assert got == none or (got["status"] == none["status"] == "failed"
                               and got["error"]["code"] == none["error"]["code"]), \
            (method, got, none)
        assert SECRET_WORD.title() not in str(got)
        adm = lib.rest("adm", method, **params)
        assert adm["status"] == "ok" and adm != got, (method, adm)
    for method, params, key in (("getAlbumList2", {"type": "alphabeticalByName", "size": 500},
                                 "albumList2"),
                                ("getRandomSongs", {"size": 500}, "randomSongs"),
                                ("getArtists", {}, "artists"),
                                ("getIndexes", {}, "indexes"),
                                ("getGenres", {}, "genres"),
                                ("getSongsByGenre", {"genre": SECRET_GENRE}, "songsByGenre"),
                                ("getTopSongs", {"artist": SECRET_ARTIST}, "topSongs"),
                                ("getStarred2", {}, "starred2")):
        got = lib.rest("res", method, **params)
        assert got["status"] == "ok", (method, got)
        text = str(got)
        for marker in (SECRET_ARTIST, SECRET_ALBUM, SECRET_GENRE, SECRET_WORD.title(),
                       CAT_WORD.title()):
            assert marker not in text, (method, marker)
    a = lib.rest("res", "getLyricsBySongId", id=hidden)
    assert a == lib.rest("res", "getLyricsBySongId", id=missing)
    # star / scrobble a hidden song: as for a missing one
    a = lib.rest("res", "star", id=hidden)
    b = lib.rest("res", "star", id=missing)
    assert a["status"] == b["status"]
    assert _songs(lib.rest("res", "getStarred2"), "starred2") == []
    a = lib.rest("res", "scrobble", id=hidden)
    b = lib.rest("res", "scrobble", id=missing)
    assert (a["status"], a.get("error", {}).get("code")) == \
        (b["status"], b.get("error", {}).get("code"))


def test_subsonic_stream_download_and_cover(lib):
    hidden = lib.ids["other"][0]
    missing = "00000000-0000-0000-0000-000000000000"
    c = lib.c
    c.cookies.clear()
    base = {"apiKey": lib.keys["res"], "f": "json", "v": "1.16.1", "c": "t"}
    for method in ("stream", "download"):
        a = c.get(f"/rest/{method}", params={**base, "id": hidden})
        b = c.get(f"/rest/{method}", params={**base, "id": missing})
        assert (a.status_code, a.text) == (b.status_code, b.text), (method, a.text, b.text)
        ok = c.get(f"/rest/{method}", params={**base, "id": lib.ids["music"][0]})
        assert ok.status_code in (200, 206) and ok.headers["content-type"].startswith("audio"), \
            (method, ok.status_code, ok.text[:200])
    a = c.get("/rest/getCoverArt", params={**base, "id": hidden})
    b = c.get("/rest/getCoverArt", params={**base, "id": missing})
    assert (a.status_code, a.content) == (b.status_code, b.content)


def test_subsonic_token_auth_follows_the_allowlist(lib):
    lib.users.update(lib.accts["res"].id, subsonic_password="AppPw12345678",
                     subsonic_password_custom=True)
    salt = "s4lt"
    t = hashlib.md5(("AppPw12345678" + salt).encode()).hexdigest()
    lib.c.cookies.clear()
    r = lib.c.get("/rest/search3", params={"u": "res", "t": t, "s": salt, "f": "json",
                                           "v": "1.16.1", "c": "t", "query": SECRET_WORD})
    body = r.json()["subsonic-response"]
    assert body["status"] == "ok" and _songs(body) == []
    r = lib.c.get("/rest/search3", params={"u": "res", "t": t, "s": salt, "f": "json",
                                           "v": "1.16.1", "c": "t", "query": "Song"})
    assert len(_songs(r.json()["subsonic-response"])) == 10
    hidden = lib.ids["other"][0]
    r = lib.c.get("/rest/stream", params={"u": "res", "t": t, "s": salt, "f": "json",
                                          "v": "1.16.1", "c": "t", "id": hidden})
    assert "audio" not in r.headers.get("content-type", "")


def test_subsonic_user_folders_name_the_targets_own(lib):
    got = lib.rest("adm", "getUser", username="inn")["user"]
    adm_folders = {f["id"]: f["name"] for f in
                   lib.rest("adm", "getMusicFolders")["musicFolders"]["musicFolder"]}
    assert sorted(adm_folders[i] for i in got["folder"]) == ["Box", "TestCat"]


def test_subsonic_now_playing_of_others_is_skipped_not_dropped(lib):
    from soniqboom.api import subsonic
    hidden = lib.ids["other"][0]
    subsonic._note_now_playing(lib.accts["all"], hidden, "web", from_scrobble=True)
    try:
        got = lib.rest("res", "getNowPlaying")["nowPlaying"]
        assert got.get("entry", []) == []
        got = lib.rest("adm", "getNowPlaying")["nowPlaying"]["entry"]
        assert [e["id"] for e in got] == [hidden]
    finally:
        subsonic._NOW_PLAYING.clear()


# ── Public share links ──────────────────────────────────────────────────────

def test_shares_only_of_visible_tracks_and_dead_once_access_goes(lib, monkeypatch):
    from soniqboom.core import shares as shc
    monkeypatch.setattr(shc, "sharing_enabled", lambda: True)
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    c = lib.as_("res")
    a = c.post("/api/shares", json={"items": [{"id": hidden}]})
    b = c.post("/api/shares", json={"items": [{"id": "00000000-0000-0000-0000-000000000000"}]})
    assert a.status_code == 404 and (a.status_code, a.text) == (b.status_code, b.text)
    r = lib.as_("all").post("/api/shares", json={"items": [{"id": hidden}, {"id": shown}]})
    assert r.status_code in (200, 201), r.text
    url = r.json().get("url") or r.json()["share"]["url"]
    token = url.rstrip("/").rsplit("/", 1)[-1]
    lib.c.cookies.clear()
    assert lib.c.get(f"/s/{token}/stream/0").status_code in (200, 206)
    data = lib.c.get(f"/s/{token}/data").json()
    assert SECRET_WORD.title() in str(data)
    # the creator loses access to the first track: it stops serving
    lib.users.set_library_access(lib.accts["all"].id, {"roots": [ph(lib.music)]})
    lib.c.cookies.clear()
    r = lib.c.get(f"/s/{token}/stream/0")
    assert r.status_code in (404, 410), (r.status_code, r.text[:200])
    assert lib.c.get(f"/s/{token}/cover/0").status_code == 404
    assert lib.c.get(f"/s/{token}/download/0").status_code in (403, 404, 410)
    assert SECRET_WORD.title() not in lib.c.get(f"/s/{token}/data").text
    assert lib.c.get(f"/s/{token}/stream/1").status_code in (200, 206)


# ── Multi-room, WebSocket events ────────────────────────────────────────────

def test_multiroom_members_dont_get_a_hidden_track(lib):
    from soniqboom.api import multiroom as mr
    store = lib.store
    res = access.for_user(lib.users.get(lib.accts["res"].id))
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    room = type("R", (), {})()
    room.current_tid = hidden
    prep = {"type": "prepare", "trackId": hidden, "path": f"/api/stream/{hidden}",
            "track": {"id": hidden, "title": "Zebrafish 000"}}
    out = mr._member_view(room, prep, res)
    assert all(SECRET_WORD.title() not in str(f) for f in out)
    assert any(f.get("type") == "pause" for f in out)
    assert any(f.get("code") == mr.TRACK_NOT_AVAILABLE for f in out)
    assert mr._member_view(room, {"type": "play_at", "at": 1}, res) == []
    assert mr._member_view(room, prep, None) == [prep]
    room.current_tid = shown
    p2 = {"type": "prepare", "trackId": shown, "track": {"id": shown, "title": "Song 000"}}
    assert mr._member_view(room, p2, res) == [p2]
    assert mr._member_view(room, {"type": "play_at", "at": 1}, res) == [{"type": "play_at",
                                                                       "at": 1}]
    # a state frame of a hidden track is dropped; the snapshot a joiner gets too
    assert mr._member_view(room, {"type": "state", "trackId": hidden}, res) == []
    room.last_state = {"trackId": hidden, "title": "Zebrafish 000"}
    assert mr._state_for(room, res) is None and mr._state_for(room, None) is room.last_state
    # a tune id and a station pass by their file / always
    assert mr._track_visible(res, shown + "~3") and not mr._track_visible(res, hidden + "~3")
    assert mr._track_visible(res, "station:abc")


def test_library_events_name_only_what_the_account_sees(lib):
    from soniqboom.api import library
    store = lib.store
    res = access.for_user(lib.users.get(lib.accts["res"].id))
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    ev = library._event_for
    assert ev({"event": "track_updated", "id": hidden}, res, store) is None
    assert ev({"event": "track_updated", "id": shown}, res, store) is not None
    assert ev({"event": "art_ready", "track_id": hidden}, res, store) is None
    assert ev({"event": "catalogue_changed", "root": lib.cat}, res, store) is None
    assert ev({"event": "remote_new_tracks", "scan_root": lib.other}, res, store) is None
    assert ev({"event": "remote_new_tracks", "scan_root": lib.music}, res, store) is not None
    frame = {"event": "scan_progress", "current_file": lib.other + "/c/o1.wav",
             "last_dirs": [lib.other + "/c", lib.music + "/a0"], "current_dirs": [],
             "queued": [[lib.other], [lib.box]], "last_plan": {"scan_root": lib.other},
             "total": 9, "processed": 3}
    got = ev(frame, res, store)
    assert lib.other not in str(got) and got["last_dirs"] == [lib.music + "/a0"]
    # (no folder it sees named as scanned now: no counts)
    assert got["queued"] == [[lib.box]] and (got["total"], got["processed"]) == (0, 0)
    got = ev({**frame, "current_dirs": [lib.other + "/c"]}, res, store)
    assert (got["total"], got["processed"]) == (0, 0) and lib.other not in str(got)
    got = ev({**frame, "current_dirs": [lib.music]}, res, store)
    assert (got["total"], got["processed"]) == (9, 3)            # (its own folder's scan)
    assert ev({"event": "repair_progress", "file": "x"}, res, store) is None
    assert ev(frame, None, store) is frame

    sent: dict[str, list] = {"res": [], "adm": []}

    class FakeWS:
        def __init__(self, who):
            self.who = who
            self.cookies = {"sb_session": lib.tokens[who]}

        async def send_json(self, d):
            sent[self.who].append(d)

        async def close(self, code=1000):
            sent[self.who].append({"closed": code})

    a, b = FakeWS("res"), FakeWS("adm")
    library._ws_clients.update({a, b})
    library._ws_user_id.update({a: lib.accts["res"].id, b: lib.accts["adm"].id})
    try:
        lib.c.portal.call(library._broadcast, {"event": "track_updated", "id": hidden})
        lib.c.portal.call(library._broadcast, {"event": "track_updated", "id": shown})
        assert [d.get("id") for d in sent["res"]] == [shown]
        assert [d.get("id") for d in sent["adm"]] == [hidden, shown]
        # an admin's change closes the account's sockets (1012): the page reconnects
        n = lib.c.portal.call(library.reconnect_user, lib.accts["res"].id)
        assert n == 1 and sent["res"][-1] == {"closed": 1012}
    finally:
        library._ws_clients.difference_update({a, b})
        library._ws_user_id.pop(a, None)
        library._ws_user_id.pop(b, None)


def test_multiroom_rooms_and_state_hide_a_hidden_track(lib, monkeypatch):
    from soniqboom.api import multiroom as mr
    hidden = lib.ids["other"][0]
    room = mr.Room(room_id="r1", room_name="Kitchen")
    room.current_tid = hidden
    room.current_track = {"title": "Zebrafish 000", "artist": SECRET_ARTIST}
    room.last_state = {"trackId": hidden, "title": "Zebrafish 000", "position": 1.0}
    monkeypatch.setitem(mr._rooms, "r1", room)
    got = lib.as_("res").get("/api/multiroom/rooms").json()
    row = next(r for r in got if r["room_id"] == "r1")
    assert row["current_track"] is None and SECRET_WORD.title() not in str(got)
    assert lib.as_("adm").get("/api/multiroom/rooms").json()[0]["current_track"]["title"] \
        == "Zebrafish 000"
    st = lib.as_("res").get("/api/multiroom/state/r1").json()
    assert st["last_state"] is None and SECRET_WORD.title() not in str(st)
    assert lib.as_("adm").get("/api/multiroom/state/r1").json()["last_state"]["trackId"] == hidden


def test_exports_of_a_track_taken_away(lib, monkeypatch):
    from soniqboom.api import export_audio as ex
    monkeypatch.setattr(ex, "_EXPORTS", type(ex._EXPORTS)())
    hidden = lib.ids["other"][0]
    exp = ex._Export(lib.accts["all"].id, "audio", hidden, None, 0, None, 100)
    exp.state, exp.filename = "rendering", "Quokka Secret - Zebrafish 000.flac"
    ex._EXPORTS[exp.id] = exp
    try:
        got = lib.as_("all").get(f"/api/exports/{exp.id}")
        assert got.status_code == 200 and got.json()["state"] == "rendering", got.text
        lib.users.set_library_access(lib.accts["all"].id, {"roots": [ph(lib.music)]})
        for sub in ("", "/file"):
            a = lib.as_("all").get(f"/api/exports/{exp.id}{sub}")
            b = lib.as_("all").get(f"/api/exports/nosuchexport{sub}")
            assert a.status_code == 404 and a.text == b.text, (sub, a.text, b.text)
    finally:
        exp.close()


def test_a_zip_of_several_tunes_never_holds_or_names_a_hidden_one(lib, monkeypatch):
    """``POST /api/exports``: a tune the account can't see is dropped as if
    it weren't sent — not in the ZIP, not counted, not in About — and the
    job is gone (404) once a tune it names is taken away."""
    import io
    import shutil
    import time
    import zipfile
    from soniqboom.api import export_audio as ex
    from soniqboom.api import stream
    from soniqboom.config import settings
    mod = Path(__file__).resolve().parent.parent / "internal/testdata/tracker/actionplatform.mod"
    if not mod.is_file() or not stream._find_renderer(settings.openmpt123_path, "openmpt123") \
            or not shutil.which("ffmpeg"):
        pytest.skip("openmpt123 / ffmpeg or the test module not here")
    monkeypatch.setattr(ex, "_EXPORTS", type(ex._EXPORTS)())
    made = {}
    for key, root, sub in (("shown", lib.music, "a0"), ("hidden", lib.other, "c")):
        p = Path(root) / sub / f"{key}.mod"
        shutil.copy(mod, p)
        row = _row(str(p), root, 90 + len(made), format="ProTracker",
                   title=(f"{SECRET_WORD.title()} Tune" if key == "hidden" else "Open Tune"),
                   artist=SECRET_ARTIST if key == "hidden" else "Pub")
        lib.store.upsert_track(row)
        made[key] = row["id"]
    rows = [{"id": made["hidden"]}, {"id": made["shown"]}, {"id": lib.ids["other"][0]}]
    try:
        r = lib.as_("res").post("/api/exports", json={"tunes": rows, "width": 100})
        assert r.status_code == 202, r.text
        j = r.json()
        assert j["files_total"] == 1 and j["skipped"] == 0, j        # (nothing hidden counted)
        assert SECRET_WORD not in r.text.lower() and SECRET_ARTIST not in r.text
        end = time.monotonic() + 120
        while True:
            st = lib.as_("res").get(f"/api/exports/{j['id']}").json()
            if st["state"] not in ("queued", "rendering"):
                break
            assert time.monotonic() < end
            time.sleep(0.1)
        assert st["state"] == "done" and st["saved"] == 1 and st["skipped"] == 0, st
        f = lib.as_("res").get(f"/api/exports/{j['id']}/file")
        zf = zipfile.ZipFile(io.BytesIO(f.content))
        assert zf.namelist() == ["Pub - Album 0/About these files.txt",
                                 "Pub - Album 0/01 Pub - Open Tune.flac"]
        blob = b"".join(zf.read(n) for n in zf.namelist()).decode("utf-8", "replace")
        about = zf.read("Pub - Album 0/About these files.txt").decode("utf-8-sig")
        assert SECRET_WORD not in about.lower() and SECRET_ARTIST not in about
        assert "Left out" not in about and SECRET_ARTIST not in blob
        # only hidden tunes: answered as for tunes that aren't there
        a = lib.as_("res").post("/api/exports", json={"tunes": rows[:1]})
        b = lib.as_("res").post("/api/exports", json={"tunes": [{"id": MISSING_ID}]})
        assert a.status_code == b.status_code == 422 and a.text == b.text
        # the admin's answer differs: the hidden tune is a tune to it
        assert lib.as_("adm").post("/api/exports", json={"tunes": rows[:1]}).status_code == 202
        # a tune the job names taken away: the job is gone, as a missing one
        lib.users.set_library_access(lib.accts["res"].id, {"roots": [ph(lib.box)]})
        for sub in ("", "/file"):
            a = lib.as_("res").get(f"/api/exports/{j['id']}{sub}")
            b = lib.as_("res").get(f"/api/exports/nosuchexport{sub}")
            assert a.status_code == 404 and a.text == b.text, (sub, a.text)
    finally:
        for e in list(ex._EXPORTS.values()):
            if e.task is not None and not e.task.done():
                lib.c.portal.call(_cancel_task, e.task)
            e.close()


async def _cancel_task(t):
    import asyncio
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)


def test_cast_mints_only_for_a_visible_track(lib):
    from soniqboom.core import cast_tokens, data
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    res = access.for_user(lib.users.get(lib.accts["res"].id))

    async def lookup(tid):
        with access.bound(res):
            return await data.get_track(tid)
    # what cast play / queue resolve their track with (cast_session.play_track)
    assert lib.c.portal.call(lookup, hidden) is None
    assert lib.c.portal.call(lookup, shown) is not None
    lib.c.cookies.clear()

    def get(tid, uid):
        tok = cast_tokens.issue_token(track_id=tid, user_id=uid)
        return lib.c.get(f"/cast/{tok}/t.wav"), lib.c.head(f"/cast/{cast_tokens.issue_token(track_id=tid, user_id=uid)}/t.wav")
    ok, ok_h = get(shown, lib.accts["res"].id)
    assert ok.status_code in (200, 206) and ok_h.status_code in (200, 206), ok.text[:200]
    a, a_h = get(hidden, lib.accts["res"].id)
    b, b_h = get(MISSING_ID, lib.accts["res"].id)
    assert a.status_code == 410 and (a.status_code, a.text) == (b.status_code, b.text)
    assert a_h.status_code == b_h.status_code == 410
    # a link minted while the track was visible stops once access goes
    tok = cast_tokens.issue_token(track_id=hidden, user_id=lib.accts["all"].id)
    assert lib.c.head(f"/cast/{tok}/t.wav").status_code in (200, 206)
    lib.users.set_library_access(lib.accts["all"].id, {"roots": [ph(lib.music)]})
    assert lib.c.get(f"/cast/{tok}/t.wav").status_code == 410


MISSING_ID = "00000000-0000-0000-0000-000000000000"


def test_subsonic_playlists_and_bookmarks_hide_hidden_songs(lib):
    every = lib.ids["music"][:2] + lib.ids["other"][:2]
    r = lib.as_("res").post("/api/playlists", json={"name": "Mine", "track_ids": every})
    pid = r.json()["id"]
    pl = lib.rest("res", "getPlaylist", id=pid)["playlist"]
    assert [e["id"] for e in pl["entry"]] == every[:2] and pl["songCount"] == 2
    assert SECRET_WORD.title() not in str(pl)
    lists = lib.rest("res", "getPlaylists")["playlists"]["playlist"]
    assert next(p for p in lists if p["id"] == pid)["songCount"] == 2
    # removing the 2nd song it sees keeps the two it doesn't
    assert lib.rest("res", "updatePlaylist", playlistId=pid, songIndexToRemove=1)["status"] == "ok"
    stored = [e if isinstance(e, str) else e["id"]
              for e in lib.store._playlists[pid]["track_ids"]]
    assert stored == [every[0]] + every[2:]
    # replacing the songs (createPlaylist with the id) keeps them too
    assert lib.rest("res", "createPlaylist", playlistId=pid, songId=every[1])["status"] == "ok"
    stored = [e if isinstance(e, str) else e["id"]
              for e in lib.store._playlists[pid]["track_ids"]]
    assert set(stored) == {every[1], *every[2:]}
    # bookmarks made before the access went
    lib.users.set_library_access(lib.accts["res"].id, None)
    for tid in (lib.ids["other"][0], lib.ids["music"][0]):
        assert lib.rest("res", "createBookmark", id=tid, position=1000)["status"] == "ok"
    lib.users.set_library_access(lib.accts["res"].id, {"roots": [ph(lib.music)]})
    bm = lib.rest("res", "getBookmarks")["bookmarks"].get("bookmark", [])
    assert [b["entry"]["id"] for b in bm] == [lib.ids["music"][0]]


def test_subsonic_jukebox_lists_only_visible_songs(lib):
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    got = lib.rest("adm", "jukeboxControl", action="set", id=[hidden, shown])
    assert got["status"] == "ok", got
    pl = lib.rest("adm", "jukeboxControl", action="get")["jukeboxPlaylist"]
    assert [e["id"] for e in pl["entry"]] == [hidden, shown]
    pl = lib.rest("res", "jukeboxControl", action="get")["jukeboxPlaylist"]
    assert [e["id"] for e in pl.get("entry", [])] == [shown]
    assert SECRET_WORD.title() not in str(pl)
    lib.rest("adm", "jukeboxControl", action="clear")


def test_subsonic_scan_status_counts_what_the_account_sees(lib):
    every = sum(len(v) for v in lib.ids.values())
    assert lib.rest("adm", "getScanStatus")["scanStatus"]["count"] == every
    assert lib.rest("res", "getScanStatus")["scanStatus"]["count"] == 15
    assert lib.rest("inn", "getScanStatus")["scanStatus"]["count"] == 9


def test_hide_duplicates_lists_a_copy_whose_primary_is_hidden(lib):
    """With "Hide duplicates" on, a group's primary the account can't see is
    stood in for by the copy it can: listed, counted and found."""
    m0 = lib.rows["music"][0]
    p = f"{lib.other}/c/dupm.flac"
    lib.store.upsert_track(_row(p, lib.other, 90, title=m0["title"], artist=m0["artist"],
                                duration=m0["duration"], album=m0["album"], format="FLAC"))
    lib.as_("adm").get("/api/smart/duplicates")                 # (the re-group runs)
    gid = lib.store.get_track(m0["id"]).get("duplicate_group_id")
    assert gid
    r = lib.as_("adm").post(f"/api/smart/duplicates/{gid}/primary", params={"track_id": tid_of(p)})
    assert r.status_code == 200, r.text
    assert not lib.store.get_track(m0["id"]).get("is_duplicate_primary")
    lib.store.set_config("filter_duplicates", True)
    try:
        for who, n in (("res", 15), ("all", None)):
            ids = _ids(lib.as_(who).get("/api/tracks", params={"limit": 1000}).json())
            if who == "res":
                assert m0["id"] in ids and tid_of(p) not in ids
                assert len(ids) == n
                assert lib.as_(who).get("/api/tracks/count").json()["count"] == n
                found = lib.as_(who).get("/api/search", params={"q": m0["title"]}).json()
                assert m0["id"] in _ids(found)
            else:
                assert tid_of(p) in ids and m0["id"] not in ids   # (the FLAC is primary)
        # the row the account is shown names no group it can't see
        row = lib.as_("res").get(f"/api/tracks/{m0['id']}").json()
        assert row.get("duplicate_group_id") is None and row.get("is_duplicate_primary") is True
        lst = {r["id"]: r for r in lib.as_("res").get("/api/tracks", params={"limit": 1000}).json()}
        assert lst[m0["id"]].get("duplicate_group_id") is None
    finally:
        lib.store.set_config("filter_duplicates", False)


# ── Bypasses an independent review found (each fixed; these keep them shut) ──

def test_is_plain_and_under():
    for good in ("/m/Music/a/x.wav", "ftp://h/p/x.mod", "/m/a.zip::d/../x.mod",
                 "smb://srv/share/a b/x.flac"):
        assert access.is_plain(good), good
    for bad in ("/m/Music/../Other/x.wav", "/m/Music/./x.wav", "/m/Music//x.wav",
                "/m/Music/", "relative/x.wav", "ftp://h/p/../q/x.mod", "", None,
                "/m/Music/x\x00.wav", "/m/../m/Music/a.zip::x.mod"):
        assert not access.is_plain(bad), bad
    assert access.under("/m/Music", "/m/Music") and access.under("/m/Music/x", "/m/Music")
    assert access.under("/m/Music/x", "/m/Music/")
    assert not access.under("/m/MusicBox/x", "/m/Music")
    # (``root:/…`` is a share's or a collection's track path — not a local
    # folder named ``Music:`` beside the root ``Music``)
    assert not access.under("/m/Music:/x.wav", "/m/Music")
    assert access.under("ftp://h/p:/x.mod", "ftp://h/p")
    assert access.under("ftp://h/:/x.mod", "ftp://h/")


def test_an_on_demand_play_takes_in_only_a_plain_path(lib):
    """``<granted root>/../<other root>/x`` names a file of a root the account
    doesn't see: not played to it, and taken in for nobody (its row would be
    filed under the granted root)."""
    sneaky = lib.music + "/../Other/c/o0.wav"
    tid = tid_of(sneaky)
    for who in ("res", "adm"):
        r = lib.as_(who).get(f"/api/stream/{tid}", params={"path": sneaky})
        assert r.status_code == 404, (who, r.status_code, r.text[:200])
        assert lib.store.get_track(tid) is None
    miss = lib.as_("res").get(f"/api/stream/{MISSING_ID}")
    r = lib.as_("res").get(f"/api/stream/{tid}", params={"path": sneaky})
    assert (r.status_code, r.text) == (miss.status_code, miss.text)
    # a plain new path in a folder it sees plays and is taken in ...
    fresh = lib.music + "/a0/fresh.wav"
    _wav(Path(fresh))
    r = lib.as_("res").get(f"/api/stream/{tid_of(fresh)}", params={"path": fresh})
    assert r.status_code in (200, 206), r.text[:200]
    assert lib.store.get_track(tid_of(fresh)) is not None
    # ... one in a folder it doesn't see does not, for it (the admin: yes)
    other_new = lib.other + "/c/fresh2.wav"
    _wav(Path(other_new))
    r = lib.as_("res").get(f"/api/stream/{tid_of(other_new)}", params={"path": other_new})
    assert r.status_code == 404 and lib.store.get_track(tid_of(other_new)) is None
    r = lib.as_("adm").get(f"/api/stream/{tid_of(other_new)}", params={"path": other_new})
    assert r.status_code in (200, 206) and lib.store.get_track(tid_of(other_new)) is not None


def test_an_accounts_aggregates_dont_replace_the_whole_librarys(lib):
    from soniqboom.api import library
    assert SECRET_GENRE in lib.as_("all").get("/api/library/genres").text
    before = dict(library._AGG_CACHE)
    assert before
    assert SECRET_GENRE not in lib.as_("res").get("/api/library/genres").text
    # the whole library's entries stay as they were; the account's are its own
    assert all(library._AGG_CACHE.get(k) is v for k, v in before.items())
    mine = set(library._AGG_CACHE) - set(before)
    assert mine and all(k.endswith("|a" + access.for_user(
        lib.users.get(lib.accts["res"].id)).key_hash) for k in mine)
    assert SECRET_GENRE in lib.as_("all").get("/api/library/genres").text
    assert SECRET_GENRE not in lib.as_("res").get("/api/library/genres").text
    assert SECRET_GENRE not in lib.as_("inn").get("/api/library/genres").text


def test_an_accounts_subsonic_catalogue_doesnt_replace_the_whole_librarys(lib):
    from soniqboom.api import subsonic

    def albums(who):
        got = lib.rest(who, "getAlbumList2", type="alphabeticalByName", size=500)
        return {a["name"] for a in got["albumList2"].get("album", [])}
    assert SECRET_ALBUM in albums("adm")
    whole = subsonic._ALBUM_LIST_CACHE.get("cat")
    assert whole is not None
    assert SECRET_ALBUM not in albums("res") and SECRET_ALBUM not in albums("inn")
    assert subsonic._ALBUM_LIST_CACHE.get("cat") is whole
    assert sum(1 for c in subsonic._ACC_CATALOGUES.values() if c.get("cat") is not None) >= 2
    assert SECRET_ALBUM in albums("adm") and subsonic._ALBUM_LIST_CACHE.get("cat") is whole


def test_a_promoted_account_keeps_its_list_for_a_later_demotion(lib):
    """Owner decision 2026-12-02: a promotion keeps ``library_access`` (an
    admin sees everything whatever it holds); a demotion brings it back."""
    from soniqboom.api import library
    adm, uid = lib.as_("adm"), lib.accts["res"].id
    spec = lib.users.get(uid).library_access
    every = sum(len(v) for v in lib.ids.values())
    assert spec and lib.rest("res", "getScanStatus")["scanStatus"]["count"] == 15
    closed: dict[str, list] = {"res": [], "all": []}

    class FakeWS:
        def __init__(self, who):
            self.who = who
            self.cookies = {"sb_session": lib.tokens[who]}

        async def send_json(self, d):
            pass

        async def close(self, code=1000):
            closed[self.who].append(code)
    socks = {FakeWS("res"): uid, FakeWS("all"): lib.accts["all"].id}
    library._ws_clients.update(socks)
    library._ws_user_id.update(socks)
    try:
        r = adm.patch(f"/api/users/{uid}", json={"role": "admin"})
        assert r.status_code == 200 and r.json()["user"]["library_access"] == spec, r.text
        # (its open pages re-read the whole library at once)
        assert closed["res"] == [1012], closed
        r = adm.patch(f"/api/users/{lib.accts['all'].id}", json={"role": "admin"})
        assert r.status_code == 200 and closed["all"] == [], closed     # (no list: nothing moves)
        assert adm.patch(f"/api/users/{lib.accts['all'].id}",
                         json={"role": "edit"}).status_code == 200
    finally:
        library._ws_clients.difference_update(socks)
        for ws in socks:
            library._ws_user_id.pop(ws, None)
    u = lib.users.get(uid)
    assert u.library_access == spec and access.for_user(u) is None
    assert lib.rest("res", "getScanStatus")["scanStatus"]["count"] == every
    assert adm.patch(f"/api/users/{uid}", json={"role": "edit"}).status_code == 200
    u = lib.users.get(uid)
    assert u.library_access == spec and access.for_user(u) is not None
    assert lib.rest("res", "getScanStatus")["scanStatus"]["count"] == 15
    # an account that sees everything stays so through both
    aid = lib.accts["all"].id
    for role in ("admin", "edit"):
        assert adm.patch(f"/api/users/{aid}", json={"role": role}).status_code == 200
        assert lib.users.get(aid).library_access is None
    assert access.for_user(lib.users.get(aid)) is None
    assert lib.rest("all", "getScanStatus")["scanStatus"]["count"] == every
    # a role change that isn't a promotion keeps it
    iid = lib.accts["inn"].id
    assert adm.patch(f"/api/users/{iid}", json={"role": "edit"}).status_code == 200
    assert lib.users.get(iid).library_access == {"roots": [ph(lib.box)],
                                                 "collections": ["testcat"]}


def test_a_multiroom_member_that_cant_be_looked_up_sees_nothing(lib, monkeypatch):
    from soniqboom.api import multiroom as mr
    from soniqboom.core import users
    shown = lib.ids["music"][0]
    assert mr._member_access(None, {}) is None                   # (no accounts yet)
    assert mr._member_access(lib.accts["all"].id, {}) is None
    gone = mr._member_access("no-such-account", {})
    assert gone is not None and not gone.allows_id(shown, lib.store)

    def down(*a, **k):
        raise OSError("user store failing")
    monkeypatch.setattr(lib.users, "get", down)
    acc = mr._member_access(lib.accts["all"].id, {})
    assert acc is not None and not acc.allows_id(shown, lib.store)
    # (no user store in the process at all — nobody signs in: no filter)
    monkeypatch.setattr(users, "_instance", None)
    assert mr._member_access(lib.accts["all"].id, {}) is None


def test_a_cast_link_plays_nothing_while_the_user_store_fails(lib, monkeypatch):
    from soniqboom.core import cast_tokens, users
    shown = lib.ids["music"][0]
    lib.c.cookies.clear()
    tok = cast_tokens.issue_token(track_id=shown, user_id=lib.accts["all"].id)
    assert lib.c.head(f"/cast/{tok}/t.wav").status_code in (200, 206)

    def down():
        raise RuntimeError("user store down")
    monkeypatch.setattr(users, "get_user_store", down)
    tok = cast_tokens.issue_token(track_id=shown, user_id=lib.accts["all"].id)
    assert lib.c.head(f"/cast/{tok}/t.wav").status_code == 410


def test_duplicate_recompute_and_health_marks_name_only_what_the_account_sees(lib):
    m0, m1 = lib.rows["music"][0], lib.rows["music"][1]
    md5 = "ab" * 16
    hid = f"{lib.other}/c/dupm0.wav"            # m0's copy, in the folder ``res`` doesn't see
    vis = f"{lib.music}/a1/dupm1.wav"            # m1's copy, in one it does
    lib.store.upsert_track({**copy.deepcopy(m0), "file_md5": md5})
    lib.store.upsert_track(_row(hid, lib.other, 91, title=m0["title"], artist=m0["artist"],
                                album=m0["album"], duration=m0["duration"], file_md5=md5))
    lib.store.upsert_track(_row(vis, lib.music, 92, title=m1["title"], artist=m1["artist"],
                                album=m1["album"], duration=m1["duration"]))
    lib.as_("adm").get("/api/smart/duplicates")                 # (the re-group runs)
    assert lib.store.get_track(tid_of(hid)).get("duplicate_group_id")
    assert lib.store.get_track(tid_of(vis)).get("duplicate_group_id")
    r = lib.as_("res").post("/api/smart/duplicates/recompute").json()
    assert r == {"updated": None, "groups": 1}, r              # (only m1's pair)
    # (the re-group it ran is the whole library's: the hidden pair stays grouped)
    g0 = lib.store.get_track(m0["id"]).get("duplicate_group_id")
    assert g0 and lib.store.get_track(tid_of(hid)).get("duplicate_group_id") == g0
    r = lib.as_("adm").post("/api/smart/duplicates/recompute").json()
    assert r["groups"] == 2 and isinstance(r["updated"], int), r
    # a limited account's health mark reaches only the copies it sees
    # (tests/test_library_access_jobs.py: the registry, Hide, clearing)
    r = lib.as_("res").put(f"/api/tracks/{m0['id']}/health", json={"state": "glitched"})
    assert r.status_code == 200 and r.json()["ids"] == [m0["id"]], r.text
    assert lib.store.get_track(m0["id"]).get("health") == "glitched"
    assert lib.store.get_track(tid_of(hid)).get("health") is None
    r = lib.as_("adm").put(f"/api/tracks/{m0['id']}/health", json={"state": None})
    assert sorted(r.json()["ids"]) == sorted([m0["id"], tid_of(hid)])


def test_end_of_scan_frames_carry_each_accounts_own_generation(lib):
    """A page re-reads when a frame's ``lib_gen`` differs from the one its
    lists were served at: each account's frames carry its own (else a
    restricted page re-reads after every frame, or never)."""
    from soniqboom.api import library
    gen = {w: lib.as_(w).get("/api/tracks", params={"limit": 1}).headers.get("X-SB-Lib-Gen")
           for w in ("res", "adm")}
    assert gen["res"] and gen["adm"] and gen["res"] != gen["adm"]
    sent: dict[str, list] = {"res": [], "adm": []}

    class FakeWS:
        def __init__(self, who):
            self.who = who
            self.cookies = {"sb_session": lib.tokens[who]}

        async def send_json(self, d):
            sent[self.who].append(d)

        async def close(self, code=1000):
            sent[self.who].append({"closed": code})

    a, b = FakeWS("res"), FakeWS("adm")
    library._ws_clients.update({a, b})
    library._ws_user_id.update({a: lib.accts["res"].id, b: lib.accts["adm"].id})
    try:
        lib.c.portal.call(library._broadcast, {"event": "scan_progress", "running": False,
                                               "current_dirs": [], "total": 0})
        assert sent["res"][-1]["lib_gen"] == gen["res"]
        assert sent["adm"][-1]["lib_gen"] == gen["adm"]
        n = lib.c.portal.call(library.send_to_user, lib.accts["res"].id,
                              {"event": "scan_progress", "running": False,
                               "lib_gen": gen["adm"]})
        assert n == 1 and sent["res"][-1]["lib_gen"] == gen["res"]
    finally:
        library._ws_clients.difference_update({a, b})
        library._ws_user_id.pop(a, None)
        library._ws_user_id.pop(b, None)


# ── Channels (core/channel_stream.py) ───────────────────────────────────────

def test_channels_play_only_what_the_owner_sees(lib, monkeypatch):
    """A channel picks only tracks its owner sees — a restricted owner's
    channel never plays a hidden track, a channel of nothing visible doesn't
    start, and an access change applies at the next track."""
    from soniqboom.core import channel_stream as cs
    from soniqboom.core import channels as chc
    monkeypatch.setattr(chc, "channels_enabled", lambda: True)
    monkeypatch.setattr(chc, "_instance", None)
    monkeypatch.setattr(cs, "_shuffles", {})
    hidden, shown = lib.ids["other"], lib.ids["music"] + lib.ids["box"]
    users = lib.users
    res, al = lib.accts["res"], lib.accts["all"]
    mixed = hidden + shown
    for who in ("res", "all"):
        lib.store.create_playlist(f"pl-{who}", "Mixed", track_ids=mixed,
                                  owner_user_id=lib.accts[who].id)
    lib.store.create_playlist("pl-secret", "Secret", owner_user_id=res.id, query=SECRET_WORD)
    r = lib.as_("res").post("/api/channels", json={"playlist_id": "pl-res"})
    assert r.status_code == 200, r.text
    rec = chc.get_channel_store().get(r.json()["id"])

    async def picks(owner_id, rec, n):
        out = []
        sh = cs._shuffles.setdefault(rec["id"], cs._Shuffle())
        for _ in range(n):
            owner = users.get(owner_id)          # (read again per track, as the feeder)
            with access.bound(access.for_user(owner)):
                e = await sh.next(rec, owner)
            out.append(e and e[0])
        return out
    got = lib.c.portal.call(picks, res.id, rec, 3 * len(shown))
    assert set(got) == set(shown)                  # every visible one, no hidden one
    # a saved search that only matches hidden tracks: nothing to play
    r = lib.as_("res").post("/api/channels", json={"playlist_id": "pl-secret"})
    assert r.status_code == 200, r.text
    sec = chc.get_channel_store().get(r.json()["id"])

    async def start(rec):
        try:
            await cs.hub_for(rec)
        except cs.ChannelEmpty:
            return "empty"
        return "started"
    assert lib.c.portal.call(start, sec) == "empty"
    # an unrestricted owner hears the hidden tracks — until access is taken away
    r = lib.as_("all").post("/api/channels", json={"playlist_id": "pl-all"})
    arec = chc.get_channel_store().get(r.json()["id"])
    got = lib.c.portal.call(picks, al.id, arec, len(mixed))
    assert set(got) & set(hidden)
    users.set_library_access(al.id, {"roots": [ph(lib.music)]})
    got = lib.c.portal.call(picks, al.id, arec, 2 * len(mixed))
    assert got and not set(got) & set(hidden), got
