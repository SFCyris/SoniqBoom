# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Where a tune comes from and its scene background, for an export's text
file (``core/tune_provenance.py``): the public-collection source (an online
collection's own tune, the HVSC checksum, the Modland checksum, a twin), the
Demozoo card's rows and links with the Scene tab's gates, the KEPT CSDb record
only (no request, the setting obeyed), each part independent of the others,
and no local path, share or host of the owner's in any field.  No index is
downloaded: a tiny Demozoo export, Songlengths file and CSDb answer are built
here (``tests/data/csdb`` as in ``test_csdb.py``)."""
from __future__ import annotations

import asyncio
import gzip
import json
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from soniqboom.core import csdb as C
from soniqboom.core import demozoo, modland_catalog, online_aminet, online_hvsc, online_sceneorg
from soniqboom.core import source_twins
from soniqboom.core import tune_provenance as TP
from soniqboom.core.hvsc import get_hvsc

SID20901 = (Path(__file__).parent / "data" / "csdb" / "sid-20901-depth3.xml").read_bytes()
BEST_MD5 = "0123456789abcdef0123456789abcdef"
PRIVATE = "/Users/someone/Private Stuff/secret-folder"


def _dump(tmp_path: Path) -> Path:
    """Purple Motion (369): groups, a link, the music production "Starshine"
    (3rd at Assembly 1993, a Modland and a Pouët link); Moon (700): the SID
    "Best" with its DeepSID path and CSDb SID id."""
    rows = (
        "COPY public.demoscene_releaser (id, name, first_name, surname, is_group, notes, location) FROM stdin;\n"
        "369\tPurple Motion\tJonne\tValtonen\tf\t\\N\tFinland\n"
        "700\tMoon\tAnders\tElmén\tf\t\\N\tSweden\n"
        "10\tFuture Crew\t\\N\t\\N\tt\t\\N\t\\N\n11\ttAAt\t\\N\t\\N\tt\t\\N\t\\N\n\\.\n"
        "COPY public.demoscene_releaserexternallink (id, link_class, parameter, releaser_id, source) FROM stdin;\n"
        "1\tBandcampArtist\tpurplemotion\t369\t\\N\n\\.\n"
        "COPY public.demoscene_membership (id, member_id, group_id, is_current, data_source) FROM stdin;\n"
        "1\t369\t10\tt\t\\N\n2\t369\t11\tt\t\\N\n\\.\n"
        "COPY public.demoscene_nick (id, releaser_id, name, abbreviation, differentiator) FROM stdin;\n"
        "387\t369\tPurple Motion\t\t\n701\t700\tMoon\t\t\n\\.\n"
        "COPY public.demoscene_nickvariant (id, nick_id, name, search_title) FROM stdin;\n"
        "143381\t387\tPM\tpm\n\\.\n"
        "COPY public.parties_competition (id, party_id, name, shown_date_date, shown_date_precision, platform_id, production_type_id) FROM stdin;\n"
        "70\t80\tPC Music Multichannel\t\\N\t\\N\t\\N\t\\N\n\\.\n"
        "COPY public.parties_competitionplacing (id, competition_id, production_id, ranking, \"position\", score) FROM stdin;\n"
        "1\t70\t6720\t3\t3\t\\N\n\\.\n"
        "COPY public.parties_party (id, name, party_series_id, start_date_date) FROM stdin;\n"
        "80\tAssembly 1993\t\\N\t1993-07-30\n\\.\n"
        "COPY public.parties_party_releases (id, party_id, production_id) FROM stdin;\n\\.\n"
        "COPY public.platforms_platform (id, name) FROM stdin;\n4\tMS-Dos\n\\.\n"
        "COPY public.productions_production (id, title, release_date_date, release_date_precision, supertype) FROM stdin;\n"
        "6720\tStarshine\t1993-07-30\td\tmusic\n"
        "6721\tSatellite One\t1992-12-27\td\tmusic\n"
        "8000\tBest\t1990-01-01\td\tmusic\n\\.\n"
        "COPY public.productions_production_author_nicks (id, production_id, nick_id) FROM stdin;\n"
        "1\t6720\t387\n2\t6721\t387\n3\t8000\t701\n\\.\n"
        "COPY public.productions_production_platforms (id, production_id, platform_id) FROM stdin;\n"
        "1\t6720\t4\n\\.\n"
        "COPY public.productions_production_types (id, production_id, productiontype_id) FROM stdin;\n"
        "1\t6720\t50\n\\.\n"
        "COPY public.productions_productionlink (id, link_class, parameter, production_id, is_download_link, description) FROM stdin;\n"
        "1\tModlandFile\t/pub/modules/Screamtracker 3/Purple Motion/starshine.s3m\t6720\tt\t\n"
        "2\tPouetProduction\t63\t6720\tf\t\n"
        "3\tDeepSIDTrack\t/MUSICIANS/M/Moon/Best.sid\t8000\tf\t\n"
        "4\tCsdbMusic\t20901\t8000\tf\t\n\\.\n"
        "COPY public.productions_productiontype (id, name) FROM stdin;\n50\tTracked Music\n\\.\n"
    )
    p = tmp_path / "dump.sql.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(rows)
    return p


class _Store:
    def __init__(self, tracks=()):
        self.tracks = {t["id"]: t for t in tracks}
        self.writes = []

    def get_track(self, tid):
        return self.tracks.get(tid)

    def update_track_fields(self, tid, upd):           # (a write-back would land here)
        self.writes.append((tid, upd))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A Demozoo index, an HVSC Songlengths file naming ``Best.sid``, the CSDb
    setting (on), an empty store; every network client raises."""
    C._reset_for_tests()
    db = tmp_path / "scene" / "demozoo.sqlite"
    db.parent.mkdir()
    monkeypatch.setattr(demozoo, "_db_path", lambda: db)
    assert not demozoo.refresh_index(_dump(tmp_path)).get("error")
    docs = tmp_path / "C64Music" / "DOCUMENTS"
    docs.mkdir(parents=True)
    (docs / "Songlengths.md5").write_text(
        "[Database]\n; /MUSICIANS/M/Moon/Best.sid\n" + BEST_MD5 + "=3:00\n", "utf-8")
    h = get_hvsc()
    old_docs = h.docs_path
    h.configure(str(docs))
    assert h.lookup_durations_by_md5(BEST_MD5) == [180.0]   # (read, as a SID lookup has)
    st = SimpleNamespace(csdb=True, store=_Store(), asked=[])

    async def get_config(key, default=None):
        return st.csdb if key == C.SETTING else default
    from soniqboom.core import data
    monkeypatch.setattr(data, "get_config", get_config)
    monkeypatch.setattr("soniqboom.core.store.get_store", lambda: st.store)
    monkeypatch.setattr(C, "_offline", lambda: False)  # (the gate is ask=False, not offline mode)

    async def no_csdb(url, limit):
        st.asked.append(url)
        raise AssertionError(f"CSDb was asked: {url}")
    monkeypatch.setattr(C, "_get", no_csdb)

    def no_network(*a, **k):
        raise AssertionError("a network request")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    import socket

    import httpx
    monkeypatch.setattr(httpx.Client, "send", no_network)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    source_twins.reset_for_tests()
    yield st
    h.configure(old_docs)
    C._reset_for_tests()
    source_twins.reset_for_tests()


def _keep_csdb(sid_id: int, xml: bytes) -> None:
    d = C._dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"sid-{sid_id}.json").write_text(
        json.dumps({"v": C._VER, "at": int(time.time()), "sid": C.parse_sid(xml)}), "utf-8")


def _t(**kw):
    d = dict(id="t1", path=f"{PRIVATE}/tune.mod", title="", artist="", format="ProTracker",
             year=None, genre=[], instruments=None, sid_md5=None, scene_path=None,
             scene_group=None, scene_party=None, scene_compo=None, scene_place=None,
             scene_compo_entries=None, scene_use=None, game="")
    d.update(kw)
    return d


def run(track, tid="t1"):
    return asyncio.run(TP.tune_provenance(track, tid))


def _rows(res):
    return dict(res["rows"])


# ── Source ───────────────────────────────────────────────────────────────────

def test_a_modland_matched_local_module_names_its_modland_file(env):
    res = run(_t(scene_path="Protracker/4-Mat/ode to protracker.mod"))
    assert res["source"] == {
        "collection": "Modland", "path": "/Protracker/4-Mat/ode to protracker.mod",
        "url": "https://ftp.modland.com/pub/modules/Protracker/4-Mat/ode%20to%20protracker.mod"}


@pytest.mark.parametrize("path,want", [
    (modland_catalog.ROOT + ":/Protracker/4-Mat/x.mod",
     ("Modland", "/Protracker/4-Mat/x.mod", "https://ftp.modland.com/pub/modules/Protracker/4-Mat/x.mod")),
    (online_hvsc.BASE + ":/MUSICIANS/H/Hubbard_Rob/Commando.sid",
     ("HVSC", "/MUSICIANS/H/Hubbard_Rob/Commando.sid",
      "https://6581.nl/C64Music/MUSICIANS/H/Hubbard_Rob/Commando.sid")),
    (online_aminet.BASE + ":/techn/AXL-Dreams.lha::Dreams/axl dreams.mod",
     ("Aminet", "/mods/techn/AXL-Dreams.lha › Dreams/axl dreams.mod",
      "https://aminet.net/mods/techn/AXL-Dreams.lha")),
    (online_sceneorg.BASE + ":/groups/fc/Second Reality #1.zip",
     ("scene.org", "/music/groups/fc/Second Reality #1.zip",
      "https://archive.scene.org/pub/music/groups/fc/Second%20Reality%20%231.zip")),
])
def test_an_online_collections_tune_names_the_file_the_collection_fetches(env, path, want):
    res = run(_t(path=path, format="SID" if path.endswith(".sid") else "ProTracker"))
    s = res["source"]
    assert (s["collection"], s["path"], s["url"]) == want


def test_a_sid_byte_identical_to_an_hvsc_file_names_hvsc(env):
    res = run(_t(path=f"{PRIVATE}/b.sid", format="SID", sid_md5=BEST_MD5))
    assert res["source"] == {"collection": "HVSC", "path": "/MUSICIANS/M/Moon/Best.sid",
                             "url": "https://6581.nl/C64Music/MUSICIANS/M/Moon/Best.sid"}
    # (another checksum: no HVSC file — no source)
    assert run(_t(path=f"{PRIVATE}/b.sid", format="SID", sid_md5="f" * 32))["source"] is None


def test_hvsc_documents_on_a_share_not_read_yet_are_left_alone(env, monkeypatch):
    h = get_hvsc()
    h.configure("ftp://nas.example.lan/C64Music/DOCUMENTS")
    reads = []
    monkeypatch.setattr(h, "_read_doc", lambda *a: reads.append(a))
    res = run(_t(path=f"{PRIVATE}/b.sid", format="SID", sid_md5=BEST_MD5))
    assert reads == [] and res["source"] is None


def test_an_online_collection_twin_names_its_collection(env, monkeypatch):
    tw = {"id": "tw1", "path": online_aminet.BASE + ":/chip/song.lha::song.mod"}
    env.store.tracks["tw1"] = tw
    monkeypatch.setattr(source_twins, "twins_of", lambda tid: ["tw1"] if tid == "own" else [])
    res = run(_t(id="own"), tid="own")
    assert res["source"]["collection"] == "Aminet"
    assert res["source"]["url"] == "https://aminet.net/mods/chip/song.lha"


def test_a_private_file_or_share_has_no_source(env):
    res = run(_t(title="My Own Tune", artist="Nobody Known Here"))
    assert res == {"source": None, "rows": [], "links": []}
    res = run(_t(path="smb://nas.example.lan/music:/Private/x.mod"))
    assert res["source"] is None
    res = run(_t(path="/m/x.lha::x.mod"))
    assert res["source"] is None


# ── Scene rows (Demozoo) ─────────────────────────────────────────────────────

def test_a_composer_and_release_from_the_demozoo_index(env):
    res = run(_t(artist="Purple Motion", title="Starshine - PM", format="ScreamTracker 3",
                 game="Death Rally"))
    assert res["rows"] == [
        ("Composer", "Purple Motion (Jonne Valtonen), Finland"),
        ("Groups", "Future Crew, tAAt"),
        ("Release", "Starshine (1993), Tracked Music, MS-Dos"),
        ("Party", "3rd in PC Music Multichannel at Assembly 1993"),
        ("Game", "Death Rally")]
    labels = [lk[0] for lk in res["links"]]
    assert labels[:2] == ["Demozoo (composer)", "Demozoo (release)"]
    assert res["links"][0][1] == "https://demozoo.org/sceners/369/"
    assert res["links"][1][1] == "https://demozoo.org/productions/6720/"
    assert {"Pou\u00ebt (release)", "Modland (release)", "Bandcamp (composer)"} <= set(labels)


def test_a_card_not_found_gives_no_composer_but_the_records_own_scene_fields(env):
    res = run(_t(artist="Nobody Known Here", title="Some Tune",
                 scene_group="Razor 1911 • Fairlight", scene_party="Revision 2019",
                 scene_compo="Oldskool Music", scene_place=2, scene_compo_entries=9,
                 scene_use=["Demo"]))
    assert res["rows"] == [("Groups", "Razor 1911, Fairlight"),
                           ("Party", "2nd of 9 in Oldskool Music at Revision 2019"),
                           ("Used in", "Demo")]
    assert res["links"] == []


def test_no_scene_card_for_a_midi_file_or_modern_audio(env):
    for fmt in ("MIDI", "MP3"):
        res = run(_t(artist="Purple Motion", title="Starshine - PM", format=fmt))
        assert not any(k == "Composer" for k, _ in res["rows"]), fmt


def test_a_title_first_match_writes_nothing_back(env, monkeypatch):
    async def card(title, **kw):
        return {"found": True, "artist": {"name": "Purple Motion", "real_name": "", "groups": [],
                                          "url": "https://demozoo.org/sceners/369/"},
                "release": None, "discography": [],
                "_writeback": {"composer": "Purple Motion", "scene_group": "Future Crew"}}
    monkeypatch.setattr(demozoo, "scene_card_by_title", card)
    res = run(_t(artist="<?>", title="Starshine - PM"))
    assert ("Composer", "Purple Motion") in res["rows"]
    assert env.store.writes == []
    assert "_writeback" not in json.dumps(res)


# ── CSDb (kept answers only) ─────────────────────────────────────────────────

def _best(**kw):
    return _t(**{"path": f"{PRIVATE}/b.sid", "format": "SID", "title": "Best", "artist": "Moon",
                 "sid_md5": BEST_MD5, **kw})


def test_a_sid_with_an_hvsc_path_and_a_kept_csdb_record(env):
    _keep_csdb(20901, SID20901)
    res = run(_best())
    rows = _rows(res)
    assert rows["Composer"] == "Moon (Anders Elmén), Sweden"           # (Demozoo's)
    assert rows["Release"] == "1990 Flash Inc."                            # (CSDb's)
    assert rows["Used in"].startswith("Mist II (1990), ")
    assert len(rows["Used in"].split(", ")) <= 5
    links = dict((lbl, u) for lbl, u in res["links"])
    assert links["CSDb"] == "https://csdb.dk/sid/?id=20901"
    assert links["CSDb (top release)"] == "https://csdb.dk/release/?id=11589"   # rated 8.5
    assert [lk[0] for lk in res["links"]][:2] == ["Demozoo (composer)", "CSDb"]
    assert env.asked == []


def test_a_sid_without_a_kept_csdb_record_makes_no_request(env):
    res = run(_best())                       # (the id is known — 20901 — but nothing is kept)
    assert env.asked == []
    assert not any(u.startswith("https://csdb.dk") for _l, u in res["links"])
    assert "Used in" not in _rows(res)
    # (the same lookup with ask=True would have gone to CSDb: the gate is real)
    with pytest.raises(AssertionError):
        asyncio.run(C._fetch(20901))
    assert env.asked


def test_the_csdb_setting_off_leaves_csdb_out(env):
    _keep_csdb(20901, SID20901)
    env.csdb = False
    res = run(_best())
    assert not any("csdb.dk" in u for _l, u in res["links"])
    assert "Release" not in _rows(res) and "Used in" not in _rows(res)


@pytest.mark.parametrize("kept", [True, False])
def test_offline_mode_changes_nothing(env, monkeypatch, kept):
    from soniqboom.core import netpolicy
    monkeypatch.setattr(C, "_offline", netpolicy.offline)      # (the real one, this time)
    if kept:
        _keep_csdb(20901, SID20901)
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "0")
    online = run(_best())
    monkeypatch.setenv("SONIQBOOM_OFFLINE", "1")
    assert run(_best()) == online and online["links"]
    assert env.asked == []


# ── Independence, text, privacy ──────────────────────────────────────────────

def test_a_failing_part_leaves_the_others(env, monkeypatch):
    _keep_csdb(20901, SID20901)
    real_card = demozoo.scene_card

    async def broken(*a, **k):
        raise RuntimeError("index unreadable")
    monkeypatch.setattr(demozoo, "scene_card", broken)
    res = run(_best())
    assert res["source"]["collection"] == "HVSC"                       # source still there
    assert _rows(res)["Composer"] == "Anders Elmén (Moon)"         # (CSDb's author)
    assert any(lbl == "CSDb" for lbl, _u in res["links"])

    def broken_source(*a, **k):
        raise RuntimeError("catalogue broken")
    monkeypatch.setattr(demozoo, "scene_card", real_card)
    monkeypatch.setattr(TP, "_collection_source", broken_source)
    monkeypatch.setattr(TP, "_csdb_part", lambda pub: (_ for _ in ()).throw(RuntimeError("x")))
    res = run(_t(scene_path="Protracker/X/y.mod", artist="Purple Motion",
                 title="Starshine - PM", format="ScreamTracker 3"))
    assert res["source"]["collection"] == "Modland"                    # (the checksum still)
    assert _rows(res)["Composer"] == "Purple Motion (Jonne Valtonen), Finland"
    assert run(None) == {"source": None, "rows": [], "links": []}


def test_rows_are_one_short_line_and_links_web_only(env, monkeypatch):
    async def card(name, track_title=None):
        return {"found": True, "artist": {
            "name": "Bad\nName\x00​", "real_name": "", "location": "x" * 500,
            "groups": [f"G{i}" for i in range(12)], "url": "javascript:alert(1)",
            "links": [{"label": "ftp", "url": "ftp://example.org/x"},
                      {"label": "creds", "url": "https://user:pw@example.org/"},
                      {"label": "ok", "url": "https://example.org/a"},
                      {"label": "dup", "url": "https://example.org/a"}]},
            "release": None, "discography": []}
    monkeypatch.setattr(demozoo, "scene_card", card)
    res = run(_t(artist="Bad Name", title="X Y"))
    for _k, v in res["rows"]:
        assert "\n" not in v and "\x00" not in v and "​" not in v and len(v) <= TP._ROW_CAP
    rows = _rows(res)
    assert rows["Groups"] == "G0, G1, G2, G3, G4 and 7 more"
    assert res["links"] == [("ok (composer)", "https://example.org/a")]


def test_no_local_path_share_or_host_leaks(env, monkeypatch):
    _keep_csdb(20901, SID20901)
    tracks = [
        _best(path=f"{PRIVATE}/Best.sid"),
        _t(path=f"{PRIVATE}/tune.mod", artist="Purple Motion", title="Starshine - PM",
           scene_path="Screamtracker 3/Purple Motion/starshine.s3m", format="ScreamTracker 3"),
        _t(path="smb://nas.example.lan/music:/Private/secret-folder/a.mod",
           artist="Purple Motion", title="Starshine - PM", format="ScreamTracker 3",
           scene_path="Screamtracker 3/Purple Motion/starshine.s3m"),
        _t(path="ftp://owner:pw@10.1.2.3/mods:/secret-folder/b.mod", artist="Nobody",
           title="Satellite One"),
    ]
    for t in tracks:
        blob = json.dumps(run(t))
        for bad in ("/Users/", "secret-folder", "Private", "nas.example.lan", "10.1.2.3",
                    "owner", ":pw@", "smb://", "ftp://"):
            assert bad not in blob, (bad, blob)


# ── HVSC documents, CSDb hint, link order ────────────────────────────────────

def test_a_sid_in_the_hvsc_folder_but_not_an_hvsc_file_has_no_source(env, tmp_path):
    own = tmp_path / "C64Music" / "_MyRips" / "x.sid"
    res = run(_t(path=str(own), format="SID", sid_md5="e" * 32))
    assert res["source"] is None
    res = run(_t(path=str(own), format="SID", sid_md5=None))
    assert res["source"] is None


def test_hvsc_documents_not_read_yet_are_read_only_from_the_data_folder(env, monkeypatch,
                                                                        tmp_path):
    from soniqboom import config
    h = get_hvsc()
    reads = []
    real = h._read_doc
    monkeypatch.setattr(h, "_read_doc", lambda *a: reads.append(a[0]) or real(*a))
    docs = str(tmp_path / "C64Music" / "DOCUMENTS")
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path / "data")
    h.configure(docs)                                   # (an own HVSC folder, not read yet)
    _keep_csdb(20901, SID20901)
    res = run(_best())
    assert reads == [] and res["source"] is None
    assert not any("csdb.dk" in u for _l, u in res["links"])          # (no path: no CSDb)
    real_card = demozoo.scene_card

    async def hinted(name, track_title=None):           # (even with the release's CSDb id)
        return {"found": True, "artist": {"name": "Moon", "real_name": "", "groups": [],
                                          "url": "https://demozoo.org/sceners/700/"},
                "release": {"title": "Best", "url": "https://demozoo.org/productions/8000/",
                            "links": [{"label": "CSDb", "url": "https://csdb.dk/sid/?id=20901"}]}}
    monkeypatch.setattr(demozoo, "scene_card", hinted)
    assert not any("csdb.dk" in u for _l, u in run(_best())["links"])
    monkeypatch.setattr(demozoo, "scene_card", real_card)
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)     # (SoniqBoom's own copy)
    h.configure(docs)
    res = run(_best())
    assert reads and res["source"]["collection"] == "HVSC"
    assert any(u == "https://csdb.dk/sid/?id=20901" for _l, u in res["links"])


def test_the_csdb_id_the_demozoo_release_links_is_used_when_hvsc_names_none(env, monkeypatch):
    _keep_csdb(20901, SID20901)

    async def card(name, track_title=None):
        return {"found": True, "artist": {"name": "Moon", "real_name": "", "groups": [],
                                          "url": "https://demozoo.org/sceners/700/"},
                "release": {"id": 8000, "title": "Best", "url": "https://demozoo.org/productions/8000/",
                            "links": [{"label": "CSDb", "url": "https://csdb.dk/sid/?id=20901"}]},
                "discography": []}
    monkeypatch.setattr(demozoo, "scene_card", card)
    res = run(_best(sid_md5=None))              # (no checksum: HVSC names no path)
    links = [u for _l, u in res["links"]]
    assert links.count("https://csdb.dk/sid/?id=20901") == 1
    assert _rows(res)["Used in"].startswith("Mist II (1990)")
    env.csdb = False                                # (setting off: not even Demozoo's CSDb link)
    assert not any("csdb.dk" in u for _l, u in run(_best(sid_md5=None))["links"])


def test_links_are_capped_ordered_and_skip_the_source_file(env, monkeypatch):
    res = run(_t(artist="Purple Motion", title="Starshine - PM", format="ScreamTracker 3",
                 scene_path="Screamtracker 3/Purple Motion/starshine.s3m"))
    src = res["source"]["url"]
    assert src == "https://ftp.modland.com/pub/modules/Screamtracker%203/Purple%20Motion/starshine.s3m"
    assert src not in [u for _l, u in res["links"]]                     # (Demozoo's Modland link)
    assert [lbl for lbl, _u in res["links"]] == [
        "Demozoo (composer)", "Demozoo (release)", "Pou\u00ebt (release)", "Bandcamp (composer)"]

    async def card(name, track_title=None):
        many = [{"label": f"S{i}", "url": f"https://example.org/{i}"} for i in range(20)]
        return {"found": True, "artist": {"name": "X Y", "real_name": "", "groups": [],
                                          "url": "https://demozoo.org/sceners/1/", "links": many},
                "release": {"title": "T", "url": "https://demozoo.org/productions/2/",
                            "links": many[::-1]}, "discography": []}
    monkeypatch.setattr(demozoo, "scene_card", card)
    res = run(_t(artist="X Y", title="T U"))
    assert 2 < len(res["links"]) <= TP._LINK_CAP
    assert len({u for _l, u in res["links"]}) == len(res["links"])
    assert res["links"][0][0] == "Demozoo (composer)"
