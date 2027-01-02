# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``fields=list`` on the web track lists (review batch R1, P1).

``/api/tracks`` (plain and ``playable=1``), ``/api/fstree/tracks-with-meta``
(every reply shape), the ``/api/smart/*`` track lists and ``/tracks/meta/batch``
(``"fields": "list"`` in the body) leave out ``search_sets.LIST_DROP`` when
asked to — copies, so the cached listings and the stored rows stay whole —
and change nothing when not asked.  Plus the bytes of a 2,000-row chunk of
tracker / SID rows, and the stored-queue drop list of player.js (P5) staying
inside LIST_DROP.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from soniqboom.core import search_sets
from soniqboom.models.track import Track

from test_api_list_encoding import _client, _new_app, lib  # noqa: F401  (fixture)

DROP = search_sets.LIST_DROP


def _rich(i: int, d: str, root: str) -> dict:
    """A tracker row (instruments, patterns) or a SID row (STIL, MD5s, scene
    fields) as the scanner and the enrichments leave them."""
    from soniqboom.core.data import path_hash
    common = dict(id=f"r{i:05d}", title=f"Tune {i}", artist="Composer", album="Album",
                  genre=["Chip"], duration=180.0, added_at=1000 + i, mtime=1.7e9,
                  file_size=40_000, dir_hash=path_hash(d), scan_root_hash=path_hash(root),
                  file_md5="0123456789abcdef0123456789abcdef")
    if i % 2:
        row = Track(path=f"{d}/tune{i}.sid", format="SID", subsongs=3,
                    sid_md5="fedcba9876543210fedcba9876543210",
                    stil=("TITLE: Some Tune (Intro)\nARTIST: Somebody\n"
                          "COMMENT: Taken from the game of the same name; the second "
                          "tune is the high-score music. " * 3),
                    songdb_fields=["artist"], scene_use=["Game"], **common).model_dump()
    else:
        row = Track(path=f"{d}/tune{i}.mod", format="ProTracker", channels=4, patterns=42,
                    instruments=[f"sample {n:02d} - st-01:bassdrum" for n in range(31)],
                    **common).model_dump()
    row.pop("embedding")
    return row


@pytest.fixture
def rich(lib):  # noqa: F811
    rows = [_rich(i, lib.dir, lib.root) for i in range(60)]
    lib.add(rows)
    return lib


def _check(full: list, slim: list):
    assert full and len(full) == len(slim)
    assert any(DROP & set(r) for r in full), "the full rows hold nothing to drop"
    for f, s in zip(full, slim):
        assert set(s) == set(f) - DROP, (f.get("id"), set(s) ^ (set(f) - DROP))
        assert all(s[k] == f[k] for k in s), f.get("id")


def _rows(j):
    return j["tracks"] if isinstance(j, dict) else j


ROUTES = [
    "/api/tracks?limit=50",
    "/api/tracks?limit=20&offset=7&sort=title",
    "/api/tracks?limit=50&playable=1",
    "/api/fstree/tracks-with-meta?path={dir}&filter_duplicates=false",
    "/api/fstree/tracks-with-meta?path={dir}&limit=10&offset=3&filter_duplicates=false",
    "/api/fstree/tracks-with-meta?path={root}&recursive=true&limit=50&filter_duplicates=false",
    "/api/fstree/tracks-with-meta?path={dir}&limit=20&shuffle_seed=7&filter_duplicates=false",
    "/api/fstree/tracks-with-meta?path={dir}&limit=20&playable=1&filter_duplicates=false",
    "/api/smart/most-played?limit=500",
    "/api/smart/recently-added?limit=500",
    "/api/smart/unplayed?limit=500",
    "/api/smart/top-rated?limit=500",
]


@pytest.mark.parametrize("url", ROUTES)
async def test_fields_list_leaves_out_list_drop_and_only_that(rich, url):
    u = url.format(dir=rich.dir, root=rich.root)
    async with _client(_new_app()) as c:
        full = await c.get(u)
        slim = await c.get(u + "&fields=list")
        again = await c.get(u)                     # (a cached listing was not cut)
    assert full.status_code == slim.status_code == 200
    _check(_rows(full.json()), _rows(slim.json()))
    assert again.json() == full.json()
    if isinstance(full.json(), dict):              # the page's other keys stay
        assert set(full.json()) == set(slim.json())


async def test_meta_batch_fields_list(rich):
    ids = [f"r{i:05d}" for i in range(0, 60, 3)] + ["nope"]
    async with _client(_new_app()) as c:
        full = (await c.post("/api/tracks/meta/batch", json={"ids": ids})).json()
        slim = (await c.post("/api/tracks/meta/batch", json={"ids": ids, "fields": "list"})).json()
        other = (await c.post("/api/tracks/meta/batch", json={"ids": ids, "fields": "x"})).json()
    _check(full, slim)
    assert other == full
    stored = rich.store.get_track("r00001")
    assert stored["stil"] and stored["sid_md5"], "the stored row lost a field"


def test_for_fields_never_touches_its_input():
    rows = [{"id": "a", "stil": "s", "title": "t"}]
    page = {"total": 1, "tracks": rows}
    assert search_sets.for_fields(page, None) is page
    out = search_sets.for_fields(page, "list")
    assert out == {"total": 1, "tracks": [{"id": "a", "title": "t"}]}
    assert rows == [{"id": "a", "stil": "s", "title": "t"}]
    assert search_sets.for_fields({"ended": True}, "list") == {"ended": True}


def test_player_queue_row_drop_is_inside_list_drop():
    """The stored queue's rows (player.js ``Q_ROW_DROP``) leave out only fields
    no list, queue or player code reads — a subset of the server's list."""
    src = (Path(__file__).resolve().parents[1] / "soniqboom/frontend/js/player.js").read_text()
    m = re.search(r"const Q_ROW_DROP = \[([^\]]*)\]", src)
    assert m
    keys = set(re.findall(r"'([a-z_]+)'", m.group(1)))
    assert keys and keys <= DROP | {"embedding"}, keys - DROP


async def test_bytes_and_time_of_a_2000_row_chunk(lib, capsys):  # noqa: F811
    """A 2,000-row All Tracks chunk of tracker / SID rows: ``fields=list`` is
    much smaller (about 65 % of the bytes) and not markedly slower to serve —
    the row copies cost about what the smaller encode saves (best of 3; a
    generous time bound so it holds under a parallel suite)."""
    lib.add([_rich(i, lib.dir, lib.root) for i in range(2000)])
    u = "/api/tracks?limit=2000"
    async with _client(_new_app()) as c:
        best = {}
        size = {}
        for name, url in (("full", u), ("list", u + "&fields=list")):
            for _ in range(3):
                t0 = time.perf_counter()
                r = await c.get(url)
                dt = time.perf_counter() - t0
                best[name] = min(best.get(name, dt), dt)
            size[name] = len(r.content)
    with capsys.disabled():
        print(f"\n  2000-row chunk: full {size['full']:,} B {best['full']*1e3:.1f} ms · "
              f"fields=list {size['list']:,} B {best['list']*1e3:.1f} ms "
              f"({size['list'] / size['full']:.0%})")
    assert size["list"] < 0.75 * size["full"]
    assert best["list"] < 1.5 * best["full"] + 0.01
