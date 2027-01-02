# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Game names from folders: part folders around release indexes (M3) and
the release-archive vote beside a part folder (M2) — KNOWN-ISSUES "Game
naming (folder / part-folder rules)"."""
from __future__ import annotations

import pytest

from soniqboom.core.store import TrackStore


@pytest.fixture
def store(monkeypatch):
    s = TrackStore()
    monkeypatch.setattr("soniqboom.core.store.get_store", lambda: s)
    return s


def _env(store, monkeypatch):
    from soniqboom.core import folder_album as fa
    from soniqboom.core import scene_metadata as sm

    async def _no_refresh(ids):
        return None
    monkeypatch.setattr(fa, "refresh_album_caches", _no_refresh)
    monkeypatch.setattr(sm, "modland_name_keys", lambda: (frozenset(), frozenset()))
    store.set_config(fa.CONFIG_KEY, True)
    store.upsert_scan_dir("/music")
    return fa


def _mod(tid, path, artist):
    return {"id": tid, "path": path, "artist": artist, "album": "", "album_source": None,
            "format": "ProTracker", "title": tid, "genre": [], "file_md5": tid.ljust(32, "0")}


async def _names(store, monkeypatch, rows):
    fa = _env(store, monkeypatch)
    store.upsert_tracks_batch(rows)
    await fa.apply_folder_albums(force=True)
    return {t["id"]: (t["album"], t.get("game_by_folder")) for t in store.all_tracks()}


# (layout, expected name) — each layout under its own top folder.
M3_LAYOUTS = [
    # a game's own soundtrack folder holds its parts
    ("Zorblax/Soundtrack/Ingame", None),
    ("Zorblax/OST/Title", None),
    ("Zorblax/Game/Game Over", None),
    ("Zorblax/Soundtrack/Level 1", None),
    # a generic folder between the index and the part is not skipped
    ("Games/Unknown/Ingame", None),
    ("Games/Misc/Game Over", None),
    ("Games/Various/Title", None),
    ("Games/Unsorted/Boss", None),
    # a plural part name is a category, never a game
    ("Games/Loaders", None),
    ("Games/Jingles", None),
    ("Games/Bosses", None),
    ("Games/G/Menus", None),
    # games named like a part, in a plural index (through an A–Z bucket)
    ("Games/Game Over", "Game Over"),
    ("Games/G/Game Over", "Game Over"),
    ("Soundtracks/Boss", "Boss"),
    ("Games.zip::Game Over", "Game Over"),
]

# Platform folders are looked past like A–Z buckets — never an index alone.
PLATFORM_LAYOUTS = [
    ("Games/Amiga/Game Over", "Game Over"),
    ("Games/C64/G/Ingame", "Ingame"),
    ("Soundtracks/Mega Drive/Game Over", "Game Over"),
    ("Games/G/Amiga/Boss", "Boss"),
    ("Amiga/Game Over", None),                  # a platform, no index above
    ("Amiga/G/Ingame", None),
    ("Games/Protracker/Game Over", None),       # a format folder is no platform
    ("Zorblax/Amiga/Ingame", None),
]


@pytest.mark.parametrize("layout,want", M3_LAYOUTS, ids=[x[0] for x in M3_LAYOUTS])
async def test_part_folders_around_release_indexes(store, monkeypatch, layout, want):
    got = await _names(store, monkeypatch,
                       [_mod("t1", f"/music/Set/{layout}/tune.mod", "Someone")])
    assert got["t1"] == (want or "", want)


@pytest.mark.parametrize("layout,want", PLATFORM_LAYOUTS, ids=[x[0] for x in PLATFORM_LAYOUTS])
async def test_part_folders_past_platform_folders(store, monkeypatch, layout, want):
    got = await _names(store, monkeypatch,
                       [_mod("t1", f"/music/Set/{layout}/tune.mod", "Someone")])
    assert got["t1"] == (want or "", want)


async def test_a_part_named_archive_past_a_platform_folder(store, monkeypatch):
    """``Games/C64/Ingame.lha`` and ``Games/G/Game Over.lha`` of composer
    folders are a game's release archive; ``Set/Amiga/Ingame.lha`` (no index
    above the platform) names nothing."""
    rows = []
    for tag, base in (("idx", "/music/Set/Games/C64/Ingame.lha::"),
                      ("bkt", "/music/Set/Games/G/Game Over.lha::"),
                      ("bare", "/music/Set/Amiga/Ingame.lha::")):
        rows += [_mod(f"{tag}{i}", base + who + "/x.mod", who)
                 for i, who in enumerate(("Rob Hubbart", "Ben Dagliss", "Tim Follin"))]
    got = await _names(store, monkeypatch, rows)
    for i in range(3):
        assert got[f"idx{i}"] == ("Ingame", "Ingame")
        assert got[f"bkt{i}"] == ("Game Over", "Game Over")      # KNOWN-ISSUES minor (a)
        assert got[f"bare{i}"] == ("", None)


def test_the_part_rule_itself():
    from soniqboom.core import folder_album as fa
    assert not fa._part_album_refused("Game Over", ["G", "Games"])
    assert not fa._part_album_refused("Game Over", ["0-9", "Games"])
    assert not fa._part_album_refused("Ingame", ["Game_Rips"])
    assert fa._part_album_refused("Ingame", ["Soundtrack", "Zorblax"])
    assert fa._part_album_refused("Ingame", ["OST", "Games"])
    assert fa._part_album_refused("Ingame", ["Unknown", "Games"])
    assert fa._part_album_refused("Loaders", ["Games"])
    assert fa._part_album_refused("Hi-Scores", ["Games"])
    assert not fa._part_album_refused("Zone 66", ["Unknown"])      # no part name


async def test_a_part_folder_does_not_hand_a_compilations_games_its_name(store, monkeypatch):
    """M2: ``Arcade Hits.zip::{Game Over, Rainbow Isles, composers}`` — the
    part folder casts no vote, and one two-composer game folder is no list of
    categories, so the game keeps its name; a compo pack of two category
    folders and an archive of composer folders still name their tracks."""
    rows = [
        _mod("go", "/music/Packs/Arcade Hits.zip::Game Over/go.mod", "Snatcho"),
        _mod("ri1", "/music/Packs/Arcade Hits.zip::Rainbow Isles/a.mod", "Tim Follin"),
        _mod("ri2", "/music/Packs/Arcade Hits.zip::Rainbow Isles/b.mod", "Jeroen Tel"),
        _mod("c1", "/music/Packs/Arcade Hits.zip::Rob Hubbart/x.mod", "Rob Hubbart"),
        _mod("c2", "/music/Packs/Arcade Hits.zip::Ben Dagliss/y.mod", "Ben Dagliss"),
        # controls: two several-artist categories; composer folders only
        _mod("k1", "/music/Packs/bcompo9.zip::weird/a.xm", "Funky Fish"),
        _mod("k2", "/music/Packs/bcompo9.zip::weird/b.xm", "Vibe"),
        _mod("k3", "/music/Packs/bcompo9.zip::happy/c.xm", "Funky Fish"),
        _mod("k4", "/music/Packs/bcompo9.zip::happy/d.xm", "Dodging Liquid"),
        _mod("k5", "/music/Packs/bcompo9.zip::Xeron/x.mod", "Xeron"),
        _mod("k6", "/music/Packs/bcompo9.zip::Cerror/r.mod", "Cerror"),
        _mod("p1", "/music/Packs/Party Pack.zip::Moby/m.mod", "Moby"),
        _mod("p2", "/music/Packs/Party Pack.zip::Jester/j.mod", "Jester"),
    ]
    got = await _names(store, monkeypatch, rows)
    assert got["go"] == ("", None)
    assert got["ri1"] == got["ri2"] == ("Rainbow Isles", "Rainbow Isles")
    assert got["c1"] == got["c2"] == ("", None)
    for k in ("k1", "k2", "k3", "k4", "k5", "k6"):
        assert got[k] == ("bcompo9", "bcompo9")
    assert got["p1"] == got["p2"] == ("Party Pack", "Party Pack")
    assert store._candidate_ids(game="arcade hits") == set()
