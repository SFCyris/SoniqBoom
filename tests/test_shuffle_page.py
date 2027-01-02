# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A cold shuffle of a big list answers its first page before the whole order
is sorted (``shuffle_order.page``) — and deals EXACTLY the order it dealt
before: a seed saved by a listener (``shufNext`` + seed) must continue where it
left off on a server that never saw it, whichever path computes the order.

``_old_order`` is the order as ``seeded_order`` defined it before ``page``
existed (sorted by ``SHA1(seed ‖ id)``), frozen here on purpose."""
from __future__ import annotations

import hashlib
import json
import threading
import time

import pytest

from soniqboom.api import tracks as tracks_api
from soniqboom.core import shuffle_order
from soniqboom.core.store import TrackStore


def _old_order(ids, seed):
    prefix = shuffle_order.normalize_seed(seed).to_bytes(8, "big")
    return sorted(ids, key=lambda t: hashlib.sha1(
        prefix + t.encode("utf-8", "surrogatepass")).digest())


def _ids(n: int) -> list[str]:
    return [f"t{i:06d}" for i in range(n)] + ["\udcff-lone-surrogate", "Öörni ♫ ünïcode"]


@pytest.fixture(autouse=True)
def _fresh():
    shuffle_order.clear()
    yield
    _settle()
    shuffle_order.clear()


def _settle(timeout: float = 10.0) -> None:
    """Wait for background order sorts to finish (no key in flight)."""
    deadline = time.monotonic() + timeout
    while shuffle_order._inflight and time.monotonic() < deadline:
        time.sleep(0.005)


SEEDS = (0, 1, 77, 2**40 + 3, 2**63 - 1, -5)
SIZES = (10_000, 12_345, 30_000)
WINDOWS = ((0, 50), (50, 50), (0, 1), (1, 1), (950, 50), (999, 1), (0, 500), (500, 500))


def test_cold_pages_are_slices_of_the_old_order_for_every_seed_size_and_offset():
    for n in SIZES:
        ids = _ids(n)
        for seed in SEEDS:
            ref = _old_order(ids, seed)
            for offset, limit in WINDOWS:
                key = ("p", n, seed, offset, limit)
                total, got = shuffle_order.page(key, lambda: ids, seed, offset, limit)
                assert total == len(ids)
                assert got == ref[offset:offset + limit], (n, seed, offset, limit)
            _settle()
            # the order cached behind the first page is the old order, whole
            assert shuffle_order.peek(("p", n, seed, 0, 50)) == ref


def test_warm_pages_and_deep_offsets_are_slices_of_the_old_order():
    ids = _ids(20_000)
    ref = _old_order(ids, 9)
    assert shuffle_order.page("w", lambda: ids, 9, 0, 50) == (len(ids), ref[:50])
    _settle()
    for offset in (50, 999, 1_000, 5_000, 19_990, len(ids), len(ids) + 7):
        assert shuffle_order.page("w", lambda: ids, 9, offset, 50) == (len(ids), ref[offset:offset + 50])
    # a cold deep offset (a resume on a server that never saw the seed)
    total, got = shuffle_order.page("deep", lambda: ids, 9, 5_000, 50)
    assert (total, got) == (len(ids), ref[5_000:5_050])
    assert shuffle_order.peek("deep") == ref


def test_too_low_a_threshold_is_raised_and_the_page_stays_exact(monkeypatch):
    monkeypatch.setattr(shuffle_order, "_HEAD_SLACK", 0)     # the first threshold finds ~nothing
    ids = _ids(12_000)
    for seed in (3, 4):
        ref = _old_order(ids, seed)
        assert shuffle_order.page(("t", seed), lambda: ids, seed, 0, 50)[1] == ref[:50]
        assert shuffle_order.page(("u", seed), lambda: ids, seed, 900, 100)[1] == ref[900:1000]


def test_the_first_page_does_not_wait_for_the_rest_and_a_second_request_waits_for_it(monkeypatch):
    ids = _ids(15_000)
    ref = _old_order(ids, 5)
    release = threading.Event()
    started = threading.Event()
    real = shuffle_order._bucketed_from_digests

    def blocked(i, d):
        started.set()
        assert release.wait(10)
        return real(i, d)

    monkeypatch.setattr(shuffle_order, "_bucketed_from_digests", blocked)
    t0 = time.monotonic()
    assert shuffle_order.page("b", lambda: ids, 5, 0, 50) == (len(ids), ref[:50])
    assert started.wait(5) and not release.is_set()          # returned while the rest is held
    assert shuffle_order.peek("b") is None and "b" in shuffle_order._inflight
    got: list = []
    factory_calls: list = []
    second = threading.Thread(target=lambda: got.append(shuffle_order.page(
        "b", lambda: factory_calls.append(1) or ids, 5, 5_000, 50)))
    second.start()
    time.sleep(0.2)
    assert second.is_alive() and not got, "a second request did not wait for the order in flight"
    release.set()
    second.join(10)
    assert got == [(len(ids), ref[5_000:5_050])]
    assert factory_calls == [], "the waiting request sorted the order again"
    assert time.monotonic() - t0 < 10


def test_a_failed_background_sort_releases_the_key_uncached(monkeypatch, caplog):
    ids = _ids(12_000)
    ref = _old_order(ids, 8)
    calls = []

    def boom(i, d):
        calls.append(1)
        raise MemoryError("no room")

    monkeypatch.setattr(shuffle_order, "_bucketed_from_digests", boom)
    assert shuffle_order.page("f", lambda: ids, 8, 0, 50)[1] == ref[:50]
    _settle()
    assert calls == [1]
    assert shuffle_order.peek("f") is None and "f" not in shuffle_order._inflight
    monkeypatch.undo()
    # the next request computes it again, and gets the same order
    assert shuffle_order.page("f", lambda: ids, 8, 50, 50)[1] == ref[50:100]
    assert shuffle_order.page("f", lambda: ids, 8, 0, 50)[1] == ref[:50]


def test_small_sets_and_deep_pages_sort_the_whole_order_in_the_call(monkeypatch):
    threads = []
    real_thread = threading.Thread

    def spy(*a, **kw):
        threads.append(kw.get("name"))
        return real_thread(*a, **kw)

    monkeypatch.setattr(shuffle_order.threading, "Thread", spy)
    small = _ids(500)
    assert shuffle_order.page("s", lambda: small, 1, 0, 50)[1] == _old_order(small, 1)[:50]
    big = _ids(12_000)
    assert shuffle_order.page("d", lambda: big, 1, 1_000, 50)[1] == _old_order(big, 1)[1_000:1_050]
    assert threads == []
    assert shuffle_order.peek("s") is not None and shuffle_order.peek("d") is not None


# ── the endpoint ─────────────────────────────────────────────────────────────

def _store(n: int) -> TrackStore:
    store = TrackStore()
    for i in range(n):
        store.upsert_track({"id": f"t{i:06d}", "title": f"T{i}", "artist": f"A{i % 40}",
                            "album": "", "album_artist": "", "genre": [], "format": "MP3",
                            "year": 2000, "added_at": 1_700_000_000 + i, "duration": 100.0})
    return store


async def _get(seed, offset, limit=50) -> dict:
    resp = await tracks_api.shuffled_tracks(
        seed=seed, offset=offset, limit=limit, q=None, artist=None, album_artist=None,
        album=None, genre=None, scene_group=None, format=None, year_min=None,
        year_max=None, untagged=None)
    return json.loads(resp.body)


async def test_endpoint_cold_pages_and_a_resume_deal_the_old_order(monkeypatch):
    store = _store(12_000)
    monkeypatch.setattr("soniqboom.core.store.get_store", lambda: store)
    ids = list(store._tracks)
    for seed in (11, 2**50 + 1):
        ref = _old_order(ids, seed)
        shuffle_order.clear()
        first = await _get(seed, 0)                          # cold: the fast first page
        assert first["total"] == len(ids)
        assert [t["id"] for t in first["tracks"]] == ref[:50]
        _settle()
        dealt = [t["id"] for t in first["tracks"]]
        offset = 50
        while offset < len(ids):                              # the rest of the session
            body = await _get(seed, offset, 500)
            dealt += [t["id"] for t in body["tracks"]]
            offset += 500
        assert dealt == ref
        for offset in (950, 5_000, 11_990):                   # a resume on a cold server
            shuffle_order.clear()
            body = await _get(seed, offset)
            assert body["total"] == len(ids)
            assert [t["id"] for t in body["tracks"]] == ref[offset:offset + 50]
            _settle()
