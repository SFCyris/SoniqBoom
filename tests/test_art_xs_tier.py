# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``xs`` cover tier (UX6 R12): a 64 px list-row thumbnail, 64 px on its
SHORTER side (rows draw it with ``object-fit: cover``), made from the cached
``sm`` (else ``full``) when first asked for and cached.

* every size list in the server knows ``xs`` — a list that misses it serves
  the full picture for ``xs`` or leaves a stale ``xs`` behind a new cover;
* ``/api/art/{id}/xs.jpg`` cold (made from ``sm`` / from ``full``) and warm
  (cached), different tracks; its ETag goes with its source: a 304 before and
  after it is made, a new tag after a new cover;
* a replaced cover (``delete_thumbs_batch``, ``delete_art_batch``, a new
  ``sm`` / ``full`` written) and "Clear image cache" drop it;
* online / game box / generated covers at ``xs`` are not the full picture;
* Subsonic ``getCoverArt`` buckets are unchanged (``xs`` is not one).
"""
from __future__ import annotations

import ast
import asyncio
import io
import os
import re
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from soniqboom.api import art as A
from soniqboom.core import art_cache, gen_cover as G

from test_online_cover import BLUE, colour, settle, w  # noqa: F401  (``w`` is a fixture)
from test_online_cover_wiring import get, lib  # noqa: F401  (``lib`` is a fixture)
from test_retro_covers import gen, igdb, retro, rl, settle_igdb  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "soniqboom"


def _jpeg(size=(400, 400), color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _dims(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "JPEG"
        return im.size


# ── Every size list knows xs ─────────────────────────────────────────────────

# Literals naming both "sm" and "lg" but not "xs", each with why that is right.
# A NEW such literal fails the test: add "xs" to it, or add it here with a reason.
_NO_XS_ON_PURPOSE = {
    ("api/art.py", "_SIZE_MAP"): "resize_cover (longest side) map; Subsonic/DLNA buckets read it; xs is make_xs",
    ("api/art.py", "_generate_and_cache_thumbs"): "writes sm + lg; the sm write drops xs (art_cache._write_art_sync)",
    ("core/art_cache.py", "THUMB_PX"): "the longest-side px of sm / lg; xs is make_xs",
    ("api/subsonic.py", "_cover_bucket"): "Subsonic buckets unchanged (UX6 O11)",
    ("api/shares.py", "share_cover"): "share pages ask sm / lg only",
    ("core/online_cover.py", "_SIZES"): "stored renditions; xs is answered with sm (image())",
    ("core/online_cover.py", "image"): "xs mapped to sm on the line itself",
    ("core/igdb_cover.py", "_SIZES"): "stored renditions; xs is answered with sm (image())",
    ("core/igdb_cover.py", "image"): "xs mapped to sm on the line itself",
}


def _size_literals():
    """(file, enclosing def / assigned name, line) of every tuple / list / set /
    dict literal in the server naming both "sm" and "lg" without "xs"."""
    out = []
    for f in sorted(PKG.rglob("*.py")):
        rel = f.relative_to(PKG).as_posix()
        if rel.startswith(("vendor/", "frontend/")):
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        owner = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                owner[child] = node
        for node in ast.walk(tree):
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                elts = node.elts
            elif isinstance(node, ast.Dict):
                elts = [k for k in node.keys if k is not None]
            else:
                continue
            strs = {e.value for e in elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
            # (a tuple of tuples: ``(("sm", 200), ("lg", 550))``)
            for e in elts:
                if isinstance(e, ast.Tuple) and e.elts and isinstance(e.elts[0], ast.Constant):
                    if isinstance(e.elts[0].value, str):
                        strs.add(e.elts[0].value)
            if not {"sm", "lg"} <= strs or "xs" in strs:
                continue
            # the enclosing def, else the assigned name
            name, p = None, node
            while p in owner:
                p = owner[p]
                if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = p.name
                    break
                if isinstance(p, ast.Assign) and name is None:
                    t = p.targets[0]
                    name = getattr(t, "id", None) or getattr(t, "attr", None)
            out.append((rel, name, node.lineno))
    return out


def test_every_server_size_list_knows_xs():
    seen = _size_literals()
    unknown = [(f, n, ln) for f, n, ln in seen if (f, n) not in _NO_XS_ON_PURPOSE]
    assert unknown == [], f"size lists without xs (add it, or list why not): {unknown}"
    # the lists that must carry it
    assert "xs" in art_cache.ART_SIZES and "xs" in art_cache._ART_SIZES
    assert "xs" in art_cache.THUMB_SIZES
    assert "xs" in A.ART_SIZES and re.fullmatch(A._SIZE_PATTERN, "xs")
    assert G._SIZES["xs"][0] == 64
    # (the allowance list names only literals that exist)
    names = {(f, n) for f, n, _ in seen}
    assert set(_NO_XS_ON_PURPOSE) <= names | {("api/subsonic.py", "_cover_bucket")}


def test_subsonic_buckets_are_unchanged():
    from soniqboom.api.subsonic import _cover_bucket
    assert [_cover_bucket(s) for s in (None, 0, 32, 64, 200, 201, 550, 551)] == \
        ["full", "full", "sm", "sm", "sm", "lg", "lg", "full"]


def test_xs_shorter_side_is_64_and_smaller_covers_keep_their_size():
    assert _dims(art_cache.make_xs(_jpeg((400, 400)))) == (64, 64)
    assert _dims(art_cache.make_xs(_jpeg((200, 100)))) == (128, 64)      # (not 64 x 32)
    assert _dims(art_cache.make_xs(_jpeg((90, 300)))) == (64, 213)
    assert _dims(art_cache.make_xs(_jpeg((50, 40)))) == (50, 40)
    png = io.BytesIO()
    Image.new("RGBA", (300, 300), (0, 0, 255, 128)).save(png, "PNG")
    assert _dims(art_cache.make_xs(png.getvalue())) == (64, 64)           # (a JPEG, from RGBA)
    assert _dims(art_cache.make_xs(_jpeg((1024, 100)))) == (256, 64)     # (a strip: its middle)
    assert art_cache.make_xs(b"not a picture") == b""                    # (never cached as xs)
    whole = _jpeg((400, 400))
    assert art_cache.make_xs(whole[: len(whole) // 2]) == b""             # (a truncated read)
    import random
    rnd = random.Random(7)
    pic = Image.new("RGB", (1000, 1000))
    pic.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                 for _ in range(1000 * 1000)])
    buf = io.BytesIO()
    pic.resize((40, 40)).resize((1000, 1000), Image.BICUBIC).save(buf, "JPEG", quality=90)
    sm = art_cache.make_thumb(buf.getvalue(), "sm")
    assert len(art_cache.make_xs(sm)) < len(sm) * 0.5            # (a picture: about a fifth)


# ── /api/art/{id}/xs.jpg over a real art cache ───────────────────────────────

@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(art_cache, "get_art_cache_dir", lambda: tmp_path)
    resolved = []

    async def resolve(tid, **_kw):          # what the real one gives: the cached full
        resolved.append(tid)
        data = await art_cache.get_art(tid, "full")
        return (data, "image/jpeg") if data else (None, None)

    async def get_track(tid):
        return None
    monkeypatch.setattr(A, "_resolve_full_art", resolve)
    monkeypatch.setattr(A, "get_track", get_track)
    app = FastAPI()
    app.include_router(A.router, prefix="/api")
    return app, resolved, tmp_path


async def _drain():
    for _ in range(20):
        if not A._bg_tasks:
            return
        await asyncio.gather(*list(A._bg_tasks), return_exceptions=True)


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_xs_cold_from_sm_then_warm_on_another_track(cache):
    app, resolved, root = cache
    # A: only sm cached (a list row's first xs ask) — made from sm, no full read
    art_cache._write_art_sync("a1", art_cache.make_thumb(_jpeg((800, 600)), "sm"), "sm")
    # B: xs made earlier (warm)
    art_cache._write_art_sync("b2", art_cache.make_thumb(_jpeg((600, 600), (0, 0, 255)), "sm"), "sm")
    async with _client(app) as c:
        await c.get("/api/art/b2/xs.jpg?fallback=none")
        await _drain()
        assert art_cache.art_exists("b2", "xs")
        stored_b = art_cache._art_path("b2", "xs")
        before = stored_b.stat().st_mtime_ns

        cold = await c.get("/api/art/a1/xs.jpg?fallback=none")
        assert cold.status_code == 200 and cold.headers["content-type"] == "image/jpeg"
        assert _dims(cold.content) == (85, 64)                     # (sm 200x150 → shorter side 64)
        assert resolved == []                                      # (from sm, not the full cover)
        await _drain()
        assert art_cache.art_exists("a1", "xs")

        warm = await c.get("/api/art/b2/xs.jpg?fallback=none")
        assert warm.status_code == 200 and _dims(warm.content) == (64, 64)
        assert warm.content == art_cache._art_path("b2", "xs").read_bytes()
        assert colour_of(warm.content)[2] > 200                    # (B's blue, not A's red)
        await _drain()
        assert stored_b.stat().st_mtime_ns == before               # (served, not made again)
        assert resolved == []
        # same tag cold and warm: making xs is not a new picture
        again = await c.get("/api/art/a1/xs.jpg?fallback=none")
        assert again.headers["etag"] == cold.headers["etag"]
        r304 = await c.get("/api/art/a1/xs.jpg?fallback=none",
                           headers={"If-None-Match": cold.headers["etag"]})
        assert r304.status_code == 304 and r304.content == b""
        # the tag differs per size: xs and sm are separate pictures for the browser
        sm = await c.get("/api/art/a1/sm.jpg?fallback=none")
        assert sm.headers["etag"] != cold.headers["etag"]
        assert len(cold.content) < len(sm.content)


def colour_of(data: bytes) -> tuple:
    with Image.open(io.BytesIO(data)) as im:
        return im.convert("RGB").getpixel((im.width // 2, im.height // 2))


async def test_xs_cold_from_the_full_cover_when_no_sm(cache):
    app, resolved, _root = cache
    art_cache._write_art_sync("c3", _jpeg((1000, 500)), "full")
    async with _client(app) as c:
        r = await c.get("/api/art/c3/xs.jpg?fallback=none")
        assert r.status_code == 200 and _dims(r.content) == (128, 64)
        assert resolved == ["c3"]
        await _drain()
        assert art_cache.art_exists("c3", "xs") and not art_cache.art_exists("c3", "sm")
        # ``?size=xs`` is the same answer
        q = await c.get("/api/art/c3?size=xs&fallback=none")
        assert q.status_code == 200 and q.content == r.content


async def test_a_new_cover_drops_xs_and_changes_its_tag(cache):
    app, _resolved, _root = cache
    art_cache._write_art_sync("d4", art_cache.make_thumb(_jpeg((400, 400), (255, 0, 0)), "sm"), "sm")
    async with _client(app) as c:
        old = await c.get("/api/art/d4/xs.jpg?fallback=none")
        await _drain()
        assert art_cache.art_exists("d4", "xs")
        # a new sm (a scan / a fresh extraction writes it): xs goes, made again
        sm_path = art_cache._art_path("d4", "sm")
        art_cache._write_art_sync("d4", art_cache.make_thumb(_jpeg((400, 400), (0, 0, 255)), "sm"), "sm")
        os.utime(sm_path, (sm_path.stat().st_atime, sm_path.stat().st_mtime + 5))
        assert not art_cache.art_exists("d4", "xs")
        new = await c.get("/api/art/d4/xs.jpg?fallback=none",
                          headers={"If-None-Match": old.headers["etag"]})
        assert new.status_code == 200 and new.headers["etag"] != old.headers["etag"]
        assert colour_of(new.content)[2] > 200 and colour_of(old.content)[0] > 200


async def test_replaced_and_deleted_covers_take_xs_along(cache):
    for tid in ("e5", "f6"):
        for size in ("full", "sm", "lg"):
            art_cache._write_art_sync(tid, b"x", size)
        art_cache._write_art_sync(tid, b"x", "xs")
    await art_cache.delete_thumbs_batch(["e5"])
    assert not art_cache.art_exists("e5", "xs") and art_cache.art_exists("e5", "full")
    await art_cache.delete_art_batch(["f6"])
    assert not any(art_cache.art_exists("f6", s) for s in art_cache.ART_SIZES)


async def test_a_new_full_cover_drops_xs(cache):
    art_cache._write_art_sync("g7", b"x", "xs")
    await art_cache.store_art("g7", b"new", "full")
    assert not art_cache.art_exists("g7", "xs")
    art_cache._write_art_sync("g7", b"x", "xs")
    await art_cache.store_art("g7", b"new", "lg")                 # (lg is not xs's source)
    assert art_cache.art_exists("g7", "xs")


def test_clear_image_cache_removes_xs(cache, monkeypatch):
    from soniqboom.api import admin
    from soniqboom.config import settings
    _app, _r, root = cache
    monkeypatch.setattr(settings, "art_cache_dir", str(root))
    art_cache._write_art_sync("h8", b"x", "sm")
    art_cache._write_art_sync("h8", b"x", "xs")                  # (after sm: a sm write drops xs)
    assert art_cache.art_exists("h8", "xs")
    count, errors = admin._purge_art_dir()
    assert errors == [] and count >= 2
    assert not art_cache.art_exists("h8", "xs") and not art_cache.art_exists("h8", "sm")


def test_an_xs_of_a_picture_replaced_while_it_was_made_is_not_kept(cache):
    """The request read the old sm; a new sm landed (dropping xs) before the
    xs of the old one was written: that xs goes again."""
    art_cache._write_art_sync("i9", art_cache.make_thumb(_jpeg((300, 300), (255, 0, 0)), "sm"), "sm")
    before = {s: art_cache.stamp("i9", s) for s in art_cache.XS_SOURCES}
    old_xs = art_cache.make_xs(art_cache._art_path("i9", "sm").read_bytes())
    p = art_cache._art_path("i9", "sm")
    art_cache._write_art_sync("i9", art_cache.make_thumb(_jpeg((300, 300), (0, 0, 255)), "sm"), "sm")
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 1_000_000))
    art_cache.store_xs_sync("i9", old_xs, before)
    assert not art_cache.art_exists("i9", "xs")
    # unchanged sources: kept
    now = {s: art_cache.stamp("i9", s) for s in art_cache.XS_SOURCES}
    art_cache.store_xs_sync("i9", art_cache.make_xs(p.read_bytes()), now)
    assert art_cache.art_exists("i9", "xs")
    art_cache.store_xs_sync("j0", b"", {"sm": None, "full": None})
    assert not art_cache.art_exists("j0", "xs")


async def test_the_request_stamps_its_source_before_reading_it(cache, monkeypatch):
    """A new sm written while the request reads the old one: the xs made from
    the old one is served once but not kept."""
    app, _resolved, _root = cache
    art_cache._write_art_sync("k1", art_cache.make_thumb(_jpeg((300, 300), (255, 0, 0)), "sm"), "sm")
    real_get = art_cache.get_art

    async def get_then_replace(tid, size):
        data = await real_get(tid, size)
        if size == "sm" and data:
            p = art_cache._art_path(tid, "sm")
            art_cache._write_art_sync(tid, art_cache.make_thumb(_jpeg((300, 300), (0, 0, 255)), "sm"), "sm")
            os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 1_000_000))
        return data
    monkeypatch.setattr(A.art_cache, "get_art", get_then_replace)
    async with _client(app) as c:
        r = await c.get("/api/art/k1/xs.jpg?fallback=none")
        assert r.status_code == 200 and colour_of(r.content)[0] > 200      # (the old picture, once)
        await _drain()
    assert not art_cache.art_exists("k1", "xs")


async def test_an_unreadable_source_is_served_but_not_kept(cache):
    app, _resolved, _root = cache
    art_cache._write_art_sync("k2", b"\xff\xd8 not a whole picture", "sm")
    async with _client(app) as c:
        r = await c.get("/api/art/k2/xs.jpg?fallback=none")
        await _drain()
    assert r.status_code == 200 and r.content == b"\xff\xd8 not a whole picture"
    assert r.headers["cache-control"] == "public, max-age=60, must-revalidate"
    assert not art_cache.art_exists("k2", "xs")


# ── Stand-ins at xs: never the full picture ──────────────────────────────────

async def test_an_online_cover_at_xs_is_the_sm_one(lib):
    lib.add("t1", album="Jazz")
    assert (await get("t1", size="xs")).status_code == 204
    await settle()
    r = await get("t1", size="xs")
    assert r.status_code == 200 and r.headers["X-SoniqBoom-Art"] == "online"
    assert _dims(r.body) == (200, 200) and colour(r.body) == BLUE


async def test_a_generated_cover_at_xs_is_64(rl):
    rl.tracks["r1"] = retro("r1", game="Commando")
    r = await get("r1", size="xs", fallback="none")
    assert r.status_code == 200 and r.headers["X-SoniqBoom-Art"] == "generated"
    assert _dims(r.body) == (64, 64)
    assert (await get("r1", r.headers["ETag"], size="xs")).status_code == 304
    sm = await get("r1", size="sm", fallback="none")
    assert sm.headers["ETag"] != r.headers["ETag"]


async def test_a_box_cover_at_xs_is_the_sm_one(igdb):
    igdb.tracks["r1"] = retro("r1", format="TFMX Pro", game="Turrican II")
    assert (await A.art_intent("r1")) == {"queued": True}
    await settle_igdb()
    r = await get("r1", size="xs")
    assert r.headers["X-SoniqBoom-Art"] == "boxart" and _dims(r.body) == (200, 200)
