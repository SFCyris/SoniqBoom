# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Library access (core/access.py) and work that outlives a request — or
decides for every account.

The account's access is a context variable bound by the request gate; a task,
thread, timer or done-callback the request starts inherits it.  A
library-wide job (``@access.library_wide`` / ``access.unrestricted()``) must
see the whole library however it was started, and no shared cache or mark
may hold one account's filtered view.  Writes that decide what every account
sees (a duplicate group's primary, the full duplicate pass) are refused to an
account that doesn't see every track they touch.  The library and accounts
are ``tests/test_library_access.py``'s (``res`` sees ``Music`` only)."""
from __future__ import annotations

import asyncio
import time

import pytest

import test_library_access as tla
from test_library_access import lib, tid_of  # noqa: F401 — lib is a fixture
from soniqboom.core import access

MISSING = "00000000-0000-0000-0000-0000000000aa"


def _acc(L, who):
    return access.for_user(L.users.get(L.accts[who].id))


# ── availability_changed: the timer and task a request arms ─────────────────

def test_an_availability_change_a_restricted_request_causes_is_the_whole_librarys(
        lib, monkeypatch):
    """``res`` reports a track broken with "Tracks that can't be played: Hide"
    on: the store's can't-play hook arms ``notify_changed``'s timer in that
    request.  The frame every socket is sent from, and ``_last_sent`` (what
    the next change is compared with), hold the whole library's token."""
    from soniqboom.api import library
    from soniqboom.core import availability
    portal = lib.c.portal

    async def _loop():
        return asyncio.get_running_loop()

    async def _install():
        availability.install(lib.store)

    async def _uninstall():
        availability.uninstall()

    sent: list[dict] = []

    async def record(data):
        sent.append(data)
    monkeypatch.setattr(library, "_broadcast", record)
    monkeypatch.setattr(availability, "_NOTIFY_DELAY_S", 0.05)
    lib.store.set_config(availability.UNPLAY_KEY, "hide")
    assert portal.call(_loop) is not None
    portal.call(_install)
    try:
        m0 = lib.ids["music"][0]
        r = lib.as_("res").put(f"/api/tracks/{m0}/health", json={"state": "broken"})
        assert r.status_code == 200, r.text
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not any(
                d.get("event") == "availability_changed" for d in sent):
            time.sleep(0.02)
        frames = [d for d in sent if d.get("event") == "availability_changed"]
        assert frames, sent
        whole = availability.token(lib.store)
        with access.bound(_acc(lib, "res")):
            mine = availability.token(lib.store)
        assert mine != whole                    # (what the bug would have sent)
        assert frames[-1]["token"] == whole, (frames[-1], whole)
        assert availability._last_sent == whole
    finally:
        portal.call(_uninstall)
        lib.store._on_cant_play_changed = None
        lib.store._on_scan_dirs_changed = None
        availability.reset_for_tests()


# ── the "For tunes shown in lists" reader: one worker for every listener ─────

def test_the_list_read_worker_a_restricted_request_started_reads_what_others_queue(
        lib, monkeypatch):
    from soniqboom.api import stream
    from soniqboom.core import catalogue, filesource, modland_catalog
    vis = f"{lib.music}/sc/a.sc68"
    hid = f"{lib.other}/sc/b.sc68"
    for i, p in enumerate((vis, hid)):
        root = lib.music if p == vis else lib.other
        lib.store.upsert_track(tla._row(p, root, 300 + i, mtime=0, subsongs=1, format="SC68"))
    vis, hid = tid_of(vis), tid_of(hid)
    monkeypatch.setattr(modland_catalog, "tune_details", lambda: "lists")
    monkeypatch.setattr(modland_catalog, "ROOT", "/cat-root")
    monkeypatch.setattr(catalogue, "is_catalogue_path", lambda p: True)
    monkeypatch.setattr(catalogue, "root_of", lambda p: "/cat-root")
    monkeypatch.setattr(catalogue, "_norm_root", lambda r: r)
    monkeypatch.setattr(catalogue, "permit_list", lambda p: True)
    monkeypatch.setattr(filesource, "get_source", lambda r: object())
    monkeypatch.setattr(stream, "_catalogue_unmerged", lambda t: True)

    async def no_merge(tid, timeout):
        return None
    monkeypatch.setattr(modland_catalog, "await_merge", no_merge)
    monkeypatch.setattr(stream, "_list_read_task", None)
    stream._list_read_queue.clear()

    async def scenario():
        gate = asyncio.Event()
        seen: list[str] = []

        async def fake_resolve(tid, track, lane=None):
            seen.append(tid)
            if len(seen) == 1:
                await gate.wait()
            return None, None, None, None
        monkeypatch.setattr(stream, "_resolve_play_source", fake_resolve)
        with access.bound(_acc(lib, "res")):            # (``res``'s request)
            ids = access.filter_ids([vis, hid])
            assert stream.catalogue_read_for_list(ids, "res") == 1
        task = stream._list_read_task
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert seen == [vis]
        # another listener, who sees everything, scrolls on: its rows replace
        # the queue and the running worker takes them
        assert stream.catalogue_read_for_list([hid], "adm") == 1
        assert stream._list_read_task is task
        gate.set()
        await asyncio.wait_for(task, 5)
        return seen

    try:
        assert asyncio.run(scenario()) == [vis, hid]
    finally:
        stream._list_read_queue.clear()


def test_a_folder_cover_job_a_restricted_request_started_asks_for_every_waiter(
        lib, monkeypatch):
    """A share folder's cover job (core/folder_covers) is started by whichever
    request runs the pump — or by the end of another job — and its waiters
    are every account's rows: with no image in the folder, the online lookup
    is asked for each of them, also for one the starting account can't see."""
    from soniqboom.api import art
    from soniqboom.core import folder_covers, online_cover
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    asked: list[str] = []
    monkeypatch.setattr(folder_covers, "_fetch", lambda source, job: ("none", None, None))

    async def state(track):
        return online_cover.NOTHING
    monkeypatch.setattr(online_cover, "state", state)
    monkeypatch.setattr(art, "_ask_online", lambda online, tid, track, *a: asked.append(tid) or True)
    monkeypatch.setattr(art, "announce_folder_changes", lambda: asyncio.sleep(0))

    async def scenario():
        job = folder_covers._Job("k-test", lib.other, "/c", None, 0)
        job.waiters.update({shown, hidden})
        folder_covers._running[job.key] = job
        with access.bound(_acc(lib, "res")):            # (``res``'s request pumps it)
            t = asyncio.get_running_loop().create_task(folder_covers._run(job, object()))
        await asyncio.wait_for(t, 5)
        await asyncio.sleep(0)
    try:
        asyncio.run(scenario())
    finally:
        folder_covers._reset_for_tests()
    assert sorted(asked) == sorted([shown, hidden]), asked


# ── "not in the library → mark / remove" decisions ───────────────────────────

def test_a_cover_miss_is_marked_only_for_a_track_the_whole_library_lacks(lib):
    from soniqboom.api import art
    hidden = lib.ids["other"][0]

    async def scenario():
        with access.bound(_acc(lib, "res")):
            return (await art._resolve_full_art(hidden),
                    await art._resolve_full_art(MISSING))
    a, b = asyncio.run(scenario())
    assert a == b == (None, None)                       # (the same answer)
    assert hidden not in lib.store._art_absent
    assert not art._absent_sentinel_path(hidden).exists()
    assert MISSING in lib.store._art_absent             # (a real miss still is)
    assert art._absent_sentinel_path(MISSING).exists()


def test_the_zip_extract_reaper_keeps_the_extracts_of_hidden_tracks(lib):
    from soniqboom.api import stream
    d = stream._zip_extract_dir()
    hidden, shown = lib.ids["other"][0], lib.ids["music"][0]
    for tid in (hidden, shown, MISSING):
        (d / f"{tid}.wav").write_bytes(b"RIFF")
    with access.bound(_acc(lib, "res")):                # (asyncio.run copies it)
        n = asyncio.run(stream.reap_orphan_zip_extracts())
    assert n == 1
    assert (d / f"{hidden}.wav").exists() and (d / f"{shown}.wav").exists()
    assert not (d / f"{MISSING}.wav").exists()


# ── duplicates: the re-group a view starts, the primary, the full pass ──────

def _group_of_three(L):
    """``m0`` with a copy beside it (``Music``, ``res`` sees both) and one in
    ``Other`` (hidden from ``res``); ``m1`` with a copy beside it (a group
    ``res`` sees whole).  Returns (group 1, group 2, the copies' ids)."""
    m0, m1 = L.rows["music"][0], L.rows["music"][1]
    v0, h0, v1 = (f"{L.music}/a1/dupv0.wav", f"{L.other}/c/duph0.wav",
                  f"{L.music}/a1/dupv1.wav")
    for i, (p, root, src) in enumerate(((v0, L.music, m0), (h0, L.other, m0),
                                        (v1, L.music, m1))):
        L.store.upsert_track(tla._row(p, root, 400 + i, title=src["title"],
                                      artist=src["artist"], album=src["album"],
                                      duration=src["duration"]))
    L.as_("adm").get("/api/smart/duplicates")                 # (the re-group runs)
    g1 = L.store.get_track(m0["id"]).get("duplicate_group_id")
    g2 = L.store.get_track(m1["id"]).get("duplicate_group_id")
    assert g1 and g2 and g1 != g2
    assert set(L.store._tag_dup_group[g1]) == {m0["id"], tid_of(v0), tid_of(h0)}
    assert set(L.store._tag_dup_group[g2]) == {m1["id"], tid_of(v1)}
    return g1, g2, (tid_of(v0), tid_of(h0), tid_of(v1))


def test_the_regroup_a_restricted_view_starts_sees_the_whole_library(lib, monkeypatch):
    from soniqboom.core import scanner
    _group_of_three(lib)
    seen: list = []
    for name in ("_run_duplicate_detection_incremental", "_run_duplicate_detection_async"):
        real = getattr(scanner, name)

        def spy(*a, _real=real, **kw):
            seen.append(access.current())
            return _real(*a, **kw)
        monkeypatch.setattr(scanner, name, spy)
    m2 = lib.rows["music"][2]
    lib.store.upsert_track(tla._row(f"{lib.music}/a1/dupv2.wav", lib.music, 410,
                                    title=m2["title"], artist=m2["artist"],
                                    album=m2["album"], duration=m2["duration"]))
    assert lib.store._dup_dirty or lib.store._dup_dirty_overflow
    r = lib.as_("res").get("/api/smart/duplicates")             # (starts the re-group)
    assert r.status_code == 200
    assert seen and all(a is None for a in seen), seen
    assert lib.store.get_track(m2["id"]).get("duplicate_group_id")


def test_a_primary_is_chosen_only_by_an_account_that_sees_the_whole_group(lib):
    g1, g2, (v0, h0, v1) = _group_of_three(lib)
    res = lib.as_("res")
    r = res.post(f"/api/smart/duplicates/{g1}/primary", params={"track_id": v0})
    gone = res.post("/api/smart/duplicates/no-such-group/primary", params={"track_id": v0})
    assert r.status_code == gone.status_code == 404
    assert r.json() == gone.json(), (r.text, gone.text)
    assert not lib.store.get_track(v0).get("is_duplicate_primary")
    # a group it sees whole: allowed
    r = res.post(f"/api/smart/duplicates/{g2}/primary", params={"track_id": v1})
    assert r.status_code == 200 and lib.store.get_track(v1).get("is_duplicate_primary")
    # the admin chooses for the first
    r = lib.as_("adm").post(f"/api/smart/duplicates/{g1}/primary", params={"track_id": v0})
    assert r.status_code == 200 and lib.store.get_track(v0).get("is_duplicate_primary")


def test_the_full_duplicate_pass_runs_only_for_an_account_that_sees_every_group(lib):
    g1, _g2, (v0, h0, _v1) = _group_of_three(lib)
    s = lib.store
    adm = lib.as_("adm")

    def choose():
        """The admin makes a visible copy that isn't the derived primary the
        group's primary; returns it."""
        derived = [t for t in s._tag_dup_group[g1] if s.get_track(t).get("is_duplicate_primary")]
        assert len(derived) == 1, derived
        pick = next(t for t in (lib.rows["music"][0]["id"], v0) if t != derived[0])
        r = adm.post(f"/api/smart/duplicates/{g1}/primary", params={"track_id": pick})
        assert r.status_code == 200 and s.get_track(pick).get("is_duplicate_primary")
        return pick

    pick = choose()
    r = lib.as_("res").post("/api/smart/duplicates/recompute")
    assert r.status_code == 200 and r.json()["updated"] is None, r.text
    assert s.get_track(pick).get("is_duplicate_primary")       # (the admin's choice stands)
    # the full pass does reset it — for an admin …
    r = adm.post("/api/smart/duplicates/recompute")
    assert r.status_code == 200 and isinstance(r.json()["updated"], int)
    assert not s.get_track(pick).get("is_duplicate_primary")
    # … and for ``res`` once it sees every member of every group
    s.delete_track(h0)
    adm.get("/api/smart/duplicates")
    assert set(s._tag_dup_group[g1]) == {lib.rows["music"][0]["id"], v0}
    pick = choose()
    r = lib.as_("res").post("/api/smart/duplicates/recompute")
    assert r.status_code == 200 and r.json()["updated"] is None, r.text
    assert not s.get_track(pick).get("is_duplicate_primary")


# ── promotion to admin keeps the list (owner decision 2026-12-02) ───────────

def test_a_sign_on_that_makes_an_account_admin_keeps_its_list_and_widens_its_pages(
        lib, monkeypatch):
    """The admin group of a proxy / OIDC sign-on promotes an account
    (``api/sso._sync_role``): its list is kept, unused, and its open pages
    reconnect to re-read the whole library — as a promotion in Users does."""
    from soniqboom.api import library
    from soniqboom.api import sso as sso_api
    from soniqboom.core import sso
    uid = lib.accts["res"].id
    spec = lib.users.get(uid).library_access
    told: list[str] = []

    async def reconnect(user_id):
        told.append(user_id)
        return 1
    monkeypatch.setattr(library, "reconnect_user", reconnect)
    ident = sso.Identity(method="proxy", username="res", groups=["admins"])
    user = asyncio.run(sso_api._sync_role(lib.users.get(uid), ident, "admins", "readonly"))
    assert user.role == "admin" and user.library_access == spec
    assert access.for_user(user) is None and told == [uid]
    # an account with no list: nothing to re-read
    aid = lib.accts["all"].id
    ident = sso.Identity(method="proxy", username="all", groups=["admins"])
    user = asyncio.run(sso_api._sync_role(lib.users.get(aid), ident, "admins", "readonly"))
    assert user.role == "admin" and told == [uid]


# ── health marks: a limited account's mark reaches only the copies it sees ──

MD5 = "cd" * 16


def _same_file(L, monkeypatch):
    """``m0`` with two identical copies (one checksum): ``v0`` beside it in
    ``Music`` (``res`` sees both) and ``h0`` in ``Other`` (hidden from
    ``res``), grouped as duplicates; "Tracks that can't be played: Hide" on,
    the skipped set rebuilt in the caller.  Returns the three ids."""
    from soniqboom.core import availability, skip_rules
    import copy
    monkeypatch.setattr(skip_rules, "_BACKGROUND", False)
    skip_rules.reset_for_tests()
    m0 = L.rows["music"][0]
    L.store.upsert_track({**copy.deepcopy(m0), "file_md5": MD5})
    v0, h0 = f"{L.music}/a1/samev0.wav", f"{L.other}/c/sameh0.wav"
    for i, (p, root) in enumerate(((v0, L.music), (h0, L.other))):
        L.store.upsert_track(tla._row(p, root, 420 + i, title=m0["title"], artist=m0["artist"],
                                      album=m0["album"], duration=m0["duration"],
                                      file_md5=MD5))
    L.as_("adm").get("/api/smart/duplicates")                 # (the re-group runs)
    g = L.store.get_track(m0["id"]).get("duplicate_group_id")
    assert g and set(L.store._tag_dup_group[g]) == {m0["id"], tid_of(v0), tid_of(h0)}
    L.store.set_config(availability.UNPLAY_KEY, "hide")
    return m0["id"], tid_of(v0), tid_of(h0)


def _health(L, *ids):
    return [L.store.get_track(i).get("health") for i in ids]


def _listed(L, who) -> set:
    return {r["id"] for r in L.as_(who).get("/api/tracks", params={"limit": 1000}).json()}


def _reg(L) -> dict:
    from soniqboom.core import skip_rules
    return dict(L.store.get_config(skip_rules.REG_KEY) or {})


def _new_copy(L, name, i):
    """A copy of the same file added later in ``Other`` (``store._restore_mark``
    gives it the mark the registry keeps for the checksum)."""
    m0 = L.rows["music"][0]
    p = f"{L.other}/c/{name}.wav"
    L.store.upsert_track(tla._row(p, L.other, i, title=m0["title"], artist=m0["artist"],
                                  album=m0["album"], duration=m0["duration"], file_md5=MD5))
    return tid_of(p)


def test_a_limited_accounts_mark_reaches_only_the_copies_it_sees(lib, monkeypatch):
    """``res`` reports ``m0`` broken: ``m0`` and ``v0`` (both in its view)
    are marked; ``h0`` (hidden from it) stays unmarked and — with Hide on —
    stays listed for ``all``.  The registry keeps the mark by those two ids,
    not by the checksum, so a copy added later in ``Other`` isn't marked
    either, while ``m0`` taken out and added back keeps its mark."""
    from soniqboom.core import skip_rules
    m0, v0, h0 = _same_file(lib, monkeypatch)
    try:
        r = lib.as_("res").put(f"/api/tracks/{m0}/health", json={"state": "broken"})
        assert r.status_code == 200, r.text
        assert sorted(r.json()["ids"]) == sorted([m0, v0])
        assert _health(lib, m0, v0, h0) == ["broken", "broken", None]
        listed = _listed(lib, "all")
        assert h0 in listed and m0 not in listed and v0 not in listed   # (Hide is on)
        reg = _reg(lib)
        assert set(reg) == {f"id:{m0}", f"id:{v0}"}, reg
        later = _new_copy(lib, "samelater", 430)
        assert lib.store.get_track(later).get("health") is None
        assert later in _listed(lib, "all")
        row = dict(lib.store.get_track(m0))
        lib.store.delete_track(m0)
        lib.store.upsert_track({k: v for k, v in row.items()
                                if k not in skip_rules.HEALTH_FIELDS})
        assert lib.store.get_track(m0).get("health") == "broken"     # (by its id)
    finally:
        skip_rules.reset_for_tests()


def test_an_unrestricted_accounts_mark_reaches_every_copy(lib, monkeypatch):
    """``all`` (no list) reports ``m0`` broken: every copy, ``h0`` too, by
    checksum and by id — a copy added later is marked; its clear reaches
    every copy and empties the registry."""
    from soniqboom.core import skip_rules
    m0, v0, h0 = _same_file(lib, monkeypatch)
    try:
        r = lib.as_("all").put(f"/api/tracks/{m0}/health", json={"state": "broken"})
        assert r.status_code == 200 and sorted(r.json()["ids"]) == sorted([m0, v0, h0]), r.text
        assert _health(lib, m0, v0, h0) == ["broken"] * 3
        assert not {m0, v0, h0} & _listed(lib, "all")
        assert set(_reg(lib)) == {f"md5:{MD5}", f"id:{m0}", f"id:{v0}", f"id:{h0}"}
        later = _new_copy(lib, "samelater", 431)
        assert lib.store.get_track(later).get("health") == "broken"
        r = lib.as_("all").put(f"/api/tracks/{m0}/health", json={"state": None})
        assert r.status_code == 200, r.text
        assert _health(lib, m0, v0, h0) == [None] * 3
        assert not set(_reg(lib)) & {f"md5:{MD5}", f"id:{m0}", f"id:{v0}", f"id:{h0}"}
    finally:
        skip_rules.reset_for_tests()


def test_a_limited_accounts_clear_reaches_only_the_copies_it_sees(lib, monkeypatch):
    """The admin reports ``m0`` broken (every copy); ``res`` clears it: ``m0``
    and ``v0`` are cleared, ``h0`` keeps its mark — still hidden from ``all``
    under Hide — and so do its registry entries (its id, and the checksum
    while a copy ``res`` doesn't see carries the mark).  Once no such copy
    does, ``res``'s clear drops the checksum entry too."""
    from soniqboom.core import skip_rules
    m0, v0, h0 = _same_file(lib, monkeypatch)
    try:
        r = lib.as_("adm").put(f"/api/tracks/{m0}/health", json={"state": "broken"})
        assert r.status_code == 200 and _health(lib, m0, v0, h0) == ["broken"] * 3
        r = lib.as_("res").put(f"/api/tracks/{m0}/health", json={"state": None})
        assert r.status_code == 200, r.text
        assert sorted(r.json()["ids"]) == sorted([m0, v0])
        assert _health(lib, m0, v0, h0) == [None, None, "broken"]
        listed = _listed(lib, "all")
        assert h0 not in listed and m0 in listed and v0 in listed
        assert set(_reg(lib)) == {f"md5:{MD5}", f"id:{h0}"}, _reg(lib)
        # the hidden copy's mark gone (as the admin would clear it there):
        # ``res``'s next clear finds no copy it doesn't see marked
        lib.store.update_track_fields(h0, {f: None for f in skip_rules.HEALTH_FIELDS})
        r = lib.as_("res").put(f"/api/tracks/{m0}/health", json={"state": None})
        assert r.status_code == 200, r.text
        assert set(_reg(lib)) == {f"id:{h0}"}, _reg(lib)
        later = _new_copy(lib, "samelater", 432)
        assert lib.store.get_track(later).get("health") is None
    finally:
        skip_rules.reset_for_tests()
