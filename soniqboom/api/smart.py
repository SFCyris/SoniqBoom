# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Smart library views, duplicate management, and listening history.

Endpoints
─────────
Smart playlists (curated views based on play stats / ratings):
    GET /smart/most-played      Tracks sorted by play count (desc)
    GET /smart/recently-added   Tracks sorted by added_at (desc); ``scope=``
                                mine|online|all narrows it (absent: as before)
    GET /smart/unplayed         Tracks with zero plays
    GET /smart/top-rated        Tracks sorted by star rating (desc)
    GET /smart/history          Listening history (chronological log)

Radio (``core/radio.py``):
    GET  /smart/radio           The seeded Instant Mix
    GET  /smart/stations        The stations a scope holds (Library Radio,
                                Deep cuts, platforms, compo winners)
    GET  /smart/station         Deal a station's next tracks
    POST /smart/not-this        "Not this": lower a tune for 90 days

Duplicate management (format-variant deduplication):
    GET  /smart/duplicates                 All duplicate groups
    GET  /smart/duplicates/{group_id}      Tracks in one group
    POST /smart/duplicates/recompute       Force re-detection
    POST /smart/duplicates/{group_id}/primary   Set primary track
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from soniqboom.api.tracks import json_route, public_track
from soniqboom.api.users import current_user, listener_uid, require_edit

from soniqboom.core.data import (
    get_all_play_stats, get_all_ratings, get_track,
)
from soniqboom.core import availability
from soniqboom.core.search_sets import for_fields
from soniqboom.core import view_scope
from soniqboom.core.store import get_store

log = logging.getLogger(__name__)
router = APIRouter(tags=["smart"])

from soniqboom.core import access as _access  # noqa: E402

# The track-list views below register through ``tracks.json_route``: their
# result is encoded with orjson instead of ``jsonable_encoder`` + ``json.dumps``
# (~40 ms → a few ms for a 500-row view, on the event loop), the handlers still
# return plain lists.  Same JSON as before — except that one non-finite float
# (a truncated file's ``nan`` length) or undecodable filename byte no longer
# 500s the whole view (``tracks.json_bytes``).

# "Tracks on unavailable drives" (``core.availability``): the smart lists flag
# the tracks that can't play right now (``offline``) or, in Hide mode, leave
# them out — still ``limit`` rows when there are that many others.  The instant
# mix never deals them (Mark and Hide); the duplicates view always lists them
# (flagged): it is about files, not about playing.
#
# ``fields=list`` (most-played, recently-added, unplayed, top-rated): rows
# without the fields no list reads (``search_sets.LIST_DROP``).

# ══════════════════════════════════════════════════════════════════════════════
#  SMART PLAYLIST VIEWS
# ══════════════════════════════════════════════════════════════════════════════

# Ranked-list memos for /smart/most-played + /smart/top-rated.  The full sorted
# id list is reused across requests until a play / rating actually changes — keyed
# on the store's _play_seq / _rating_seq (which record_play / set_rating bump;
# they do NOT touch _mutation_seq) with the user whose plays / ratings are
# ranked.  Sized by the played/rated subset, not the library.
_MOST_PLAYED_MEMO: dict[str, object] = {"seq": None, "ranked": []}
_TOP_RATED_MEMO: dict[str, object] = {"seq": -1, "ranked": []}


@json_route(router, "/smart/most-played")
async def most_played(limit: int = Query(100, ge=1, le=500),
                      uid: str = Depends(listener_uid), fields: str | None = None):
    """Return the signed-in user's tracks sorted by play count (most →
    least)."""
    store = get_store()
    # (the account's library access too: its ranking leaves out what it
    # doesn't see — core/access.py)
    seq = (uid, store._play_seq, _access.token(store))
    all_stats = await get_all_play_stats(uid=uid)
    if not all_stats:
        return []
    if _MOST_PLAYED_MEMO["seq"] != seq:
        # Sort by count descending, then by last_played descending.
        _MOST_PLAYED_MEMO["ranked"] = sorted(
            all_stats.keys(),
            key=lambda tid: (-all_stats[tid].get("count", 0),
                             -all_stats[tid].get("last_played", 0)),
        )
        _MOST_PLAYED_MEMO["seq"] = seq
    ranked_ids = _first_shown(_MOST_PLAYED_MEMO["ranked"], limit)
    return for_fields(availability.mark_rows(await _enrich_tracks(ranked_ids, stats=all_stats)),
                      fields)


_SCOPE_RE = "^(mine|online|all)$"


@json_route(router, "/smart/recently-added")
async def recently_added(limit: int = Query(100, ge=1, le=500), fields: str | None = None,
                         scope: str | None = Query(None, pattern=_SCOPE_RE)):
    """Return the most recently added tracks (by added_at timestamp) —
    ``scope``: only *My music* / *Online collections* (``all`` and absent:
    every track, as before)."""
    store = get_store()
    excl = availability.hidden(store)
    if scope in (None, "all"):
        rows = store.recently_added(limit, exclude=excl)
    else:
        rows = _recent_in(store, view_scope.ids(store, scope) or frozenset(), limit, excl,
                          scope)
    return for_fields(availability.mark_rows(rows, store), fields)


_RECENT_ORDER: "dict[tuple, list]" = {}     # (store, browse seq, catalogue gen, scope) → ids


def _recent_in(store, ids, limit: int, excl, scope: str | None = None) -> list[dict]:
    """The ``limit`` newest of ``ids`` (``excl`` left out), newest first —
    the order of ``store.recently_added`` (``_sorted_added_at``: by the
    added value, then the id, both descending).  With ``scope``, the scope's
    whole order is kept per browse state (one walk of the index after a
    change; a request then reads its head); without, a small set is ranked
    directly and a large one walks the index."""
    import heapq
    from soniqboom.core import catalogue
    from soniqboom.core.store import _added_value
    order = store._sorted_added_at
    tracks = store._tracks
    if scope is not None:
        key = (store, store._browse_seq, catalogue.generation(), scope)
        ranked = _RECENT_ORDER.get(key)
        if ranked is None:
            ranked = [tid for _a, tid in reversed(order) if tid in ids]
            if len(_RECENT_ORDER) >= 4:
                _RECENT_ORDER.clear()
            _RECENT_ORDER[key] = ranked
        out: list[dict] = []
        for tid in ranked:
            if tid in tracks and not (excl and tid in excl):
                out.append(store._meta_dict(tid))
                if len(out) >= limit:
                    break
        return out
    if len(ids) * 8 < len(order):
        keyed = [(_added_value(t), tid) for tid in ids
                 if (t := tracks.get(tid)) is not None and not (excl and tid in excl)]
        return [store._meta_dict(tid) for _a, tid in heapq.nlargest(limit, keyed)]
    out = []
    for _a, tid in reversed(order):
        if tid in ids and tid in tracks and not (excl and tid in excl):
            out.append(store._meta_dict(tid))
            if len(out) >= limit:
                break
    return out


@json_route(router, "/smart/unplayed")
async def unplayed(limit: int = Query(100, ge=1, le=500),
                   uid: str = Depends(listener_uid), fields: str | None = None):
    """Return tracks the signed-in user has never played.

    ``store.list_unplayed`` walks ``_sorted_added_at`` in reverse and stops
    at ``limit`` matches rather than scanning every track in the library.
    """
    store = get_store()
    return for_fields(availability.mark_rows(
        store.list_unplayed(limit, exclude=availability.hidden(store), uid=uid), store), fields)


@json_route(router, "/smart/top-rated")
async def top_rated(limit: int = Query(100, ge=1, le=500),
                    uid: str = Depends(listener_uid), fields: str | None = None):
    """Return the signed-in user's rated tracks sorted by their own star
    rating (highest first)."""
    store = get_store()
    # (library access: its own ranking)
    seq = (uid, store._rating_seq, _access.token(store))
    all_ratings = await get_all_ratings(uid=uid)
    if not all_ratings:
        return []
    if _TOP_RATED_MEMO["seq"] != seq:
        # Only include tracks with rating >= 1, highest first.
        _TOP_RATED_MEMO["ranked"] = sorted(
            (tid for tid, r in all_ratings.items() if r >= 1),
            key=lambda tid: -all_ratings[tid],
        )
        _TOP_RATED_MEMO["seq"] = seq
    rated_ids = _first_shown(_TOP_RATED_MEMO["ranked"], limit)
    return for_fields(availability.mark_rows(await _enrich_tracks(rated_ids, ratings=all_ratings)),
                      fields)


def _first_shown(ranked: list[str], limit: int) -> list[str]:
    """The first ``limit`` ids of ``ranked`` a list shows: all of them, or in
    "Tracks on unavailable drives: Hide" mode the first ``limit`` that can
    play right now."""
    hide = availability.hidden()
    if not hide:
        return ranked[:limit]
    out: list[str] = []
    for tid in ranked:
        if tid not in hide:
            out.append(tid)
            if len(out) >= limit:
                break
    return out


# ══════════════════════════════════════════════════════════════════════════════
#  INSTANT MIX  (heuristic "song radio")
# ══════════════════════════════════════════════════════════════════════════════

def _as_dict(t) -> dict | None:
    if t is None:
        return None
    if hasattr(t, "model_dump"):
        return t.model_dump()
    return dict(t)


@json_route(router, "/smart/radio")
async def instant_mix(
    seed: str = Query(..., description="Seed track id to build the mix around"),
    limit: int = Query(60, ge=5, le=200),
    uid: str = Depends(listener_uid),
):
    """Build an endless, varied queue around a seed track.

    Returns the seed first, followed by up to ``limit`` tracks chosen by genre /
    artist / era / tempo / rating / format affinity, artist-diversified (the
    listener's ♥ and "Not this" weigh in). Pure in-memory; scoring runs off
    the event loop.
    """
    return await _seed_mix(seed, limit, uid)


async def _seed_mix(seed: str, limit: int, uid: str, keep=None, queued=()) -> list[dict]:
    """``/smart/radio``'s rows: the seed, then its mix.  ``keep(id)``: a
    filter of the candidates (a station's scope / search / queued ids).
    No other copy of the seed's song, the last play's or a ``queued`` one's
    is dealt, and one copy of each song (``radio.one_per_song``)."""
    seed_track = await get_track(seed)
    seed_dict = _as_dict(seed_track)
    if seed_dict is None:
        raise HTTPException(404, "Seed track not found")

    # Score over the store's raw in-RAM dicts directly. Converting all ~170K
    # tracks to TrackMeta and back (``_all_tracks_meta``) cost ~6.7 s/request;
    # the radio only reads a handful of fields, so we read the live dicts and
    # copy just the selected ~60 on the way out (never mutating the store).
    store = get_store()
    ratings = await get_all_ratings(uid=uid)
    recent_ids = _recent_ids(store, uid)
    stars, not_this = _listener_marks(uid)

    from soniqboom.core.radio import build_instant_mix, songs_of
    avoid = songs_of(store, [seed_dict.get("id"), *recent_ids[:1], *queued])
    candidates = store.similar_candidates(seed_dict)   # on-loop: atomic vs scanner, cheap
    # Never deal a track that can't play right now (Mark / Hide): an endless mix
    # would stumble from one "source offline" error to the next.  The seed is the
    # listener's pick — it stays (flagged when offline).
    skip = availability.unplayable(store)
    if skip:
        candidates = [c for c in candidates if c.get("id") not in skip]
    if keep is not None:
        candidates = [c for c in candidates if keep(c.get("id"))]
    # Precompute the retro sample-lineage Jaccard on the loop (cheap inverted-
    # index walk) so the off-thread scorer skips re-tokenising every candidate.
    sample_jaccard = store.retro_sample_jaccard(seed_dict, candidates)
    mix = await asyncio.to_thread(
        build_instant_mix,
        seed_dict,
        candidates,
        ratings=ratings or {},
        recent_ids=recent_ids,
        limit=limit,
        sample_jaccard=sample_jaccard,
        stars=stars,
        not_this=not_this,
        avoid_songs=avoid,
    )
    return availability.mark_rows([_clean(seed_dict), *(_clean(t) for t in mix)], store)


def _clean(t: dict) -> dict:
    d = dict(t)              # copy — candidates are live store references
    d.pop("embedding", None)
    return d


def _recent_ids(store, uid: str) -> list[str]:
    """The listener's last ``radio.RECENT_N`` plays (ids)."""
    from soniqboom.core.radio import RECENT_N
    try:
        history = store.get_history(RECENT_N, uid=uid) or []
    except Exception:
        history = []
    return [h.get("track_id") for h in history if isinstance(h, dict) and h.get("track_id")]


def _listener_marks(uid: str) -> tuple:
    """(♥ song ids — the account's Subsonic stars —, "Not this" id → decay)."""
    from soniqboom.core.radio import not_this_decay
    from soniqboom.core.subsonic_state import get_state
    if not uid:
        return {}, {}
    st = get_state()
    return st.starred(uid, "song"), not_this_decay(st.not_this(uid))


# ══════════════════════════════════════════════════════════════════════════════
#  STATIONS  (seedless / composite radios — core/radio.py)
# ══════════════════════════════════════════════════════════════════════════════
#
# GET /smart/stations[?scope=]  → {"stations": [{kind, key, label, total,
#     names}], "scope"} — ``scope`` absent: the account's ``view_scope``
#     pref, else ``all``.
# GET /smart/station?kind=library|deep|platform|winners|seed[&key=][&seed=]
#     [&q=][&scope=][&limit=30][&exclude=id,id…] → {kind, key, label,
#     tracks: [rows as /smart/radio]}.  ``q``: a search the station is
#     narrowed to (AND-ed with the scope; one that parses to no predicate:
#     422).  ``exclude``: the ids already queued (≤ 500).
# POST /smart/not-this {"track_id"} → {"ok": true}: lowers the tune in the
#     account's stations and mixes for 90 days (404: a track it can't see).
#
# No route here reads a file: the deal is index data, the rows the store's.

_EXCLUDE_MAX = 500
_Q_MAX = 500


def _scope_of(asked: str | None, user) -> str:
    if view_scope.normalize(asked):
        return asked
    saved = (getattr(user, "prefs", None) or {}).get("view_scope") if user else None
    return view_scope.normalize(saved) or "all"


@json_route(router, "/smart/stations")
async def list_stations(scope: str | None = Query(None, pattern=_SCOPE_RE),
                        uid: str = Depends(listener_uid), user=Depends(current_user)):
    """The stations ``scope`` holds for the account (``radio.station_list``)."""
    from soniqboom.core.radio import station_list
    sc = _scope_of(scope, user)
    store = get_store()
    await store.composer_index_async(cold=False)      # (Deep cuts: one musician, one composer)
    return {"stations": station_list(store, uid, sc), "scope": sc}


async def _q_ids(store, q: str, uid: str):
    """The ids of the search ``q`` (a set), or a 422 when it parses to no
    positive predicate — never a whole-library deal."""
    from soniqboom.api.search import search_predicates
    from soniqboom.core.data import search_indexes_for
    preds = search_predicates(q, uid or None)
    refuse = HTTPException(422, "The search names nothing to narrow the station to.")
    if not any(v not in (None, "", [], ()) for k, v in preds.items()
               if k not in ("negate", "uid")):
        raise refuse                    # (nothing, or only exclusions: "-word")
    await search_indexes_for(preds)
    ids = store._candidate_ids(**preds)
    if ids is None:                     # (resolves to no predicate after all: "&", '""')
        raise refuse
    return ids if isinstance(ids, (set, frozenset)) else set(ids)


def _exclude_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [i for i in (x.strip() for x in raw.split(",")) if i][:_EXCLUDE_MAX]


@json_route(router, "/smart/station")
async def deal_station(
    kind: str = Query(..., pattern="^(library|deep|platform|winners|seed)$"),
    key: str = Query("", max_length=200),
    seed: str | None = Query(None, max_length=300),
    q: str | None = Query(None, max_length=_Q_MAX),
    scope: str | None = Query(None, pattern=_SCOPE_RE),
    limit: int = Query(30, ge=1, le=100),
    exclude: str | None = Query(None, max_length=_EXCLUDE_MAX * 80),
    uid: str = Depends(listener_uid),
    user=Depends(current_user),
):
    """Deal a station's next ``limit`` tracks (``radio.station_pool`` +
    ``radio.build_station``; ``kind=seed``: the Instant Mix of ``seed``)."""
    from soniqboom.core import radio
    store = get_store()
    sc = _scope_of(scope, user)
    q_ids = await _q_ids(store, q, uid) if q is not None else None
    excl = _exclude_ids(exclude)
    if kind == "deep":
        await store.composer_index_async(cold=False)
    vkey = radio.view_key(store)
    pop = radio.population(store, sc, vkey)
    if kind == "seed":
        if not seed:
            raise HTTPException(422, "A seed station needs ``seed``.")
        ex = set(excl)

        def keep(tid):
            return tid in pop and tid not in ex and (q_ids is None or tid in q_ids)
        rows = await _seed_mix(seed, limit, uid, keep, excl)
        label = (rows[0].get("title") if rows else "") or ""      # (the seed: first)
        rows = [r for r in rows if r.get("id") not in ex]
        return {"kind": "seed", "key": seed, "label": label, "tracks": rows[:limit + 1]}
    if kind == "platform":
        label = radio.platform_label(key)
    elif kind == "winners":
        key, label = radio.WINNERS_KEY, radio.LABELS["winners"]
    else:
        key, label = kind, radio.LABELS[kind]
    ratings = store.ratings_view(uid)
    plays = store.play_stats_view(uid)
    got = radio.station_pool(store, uid, kind, key=key, scope=sc, q_ids=q_ids,
                             exclude=excl, new_account=not ratings and not plays, vkey=vkey)
    if got is None:
        raise HTTPException(404, "No such station.")
    rows, own, prefer = got
    stars, not_this = _listener_marks(uid)
    recent = _recent_ids(store, uid)
    dealt = await asyncio.to_thread(
        radio.build_station, kind, candidates=rows, ratings=ratings, play_stats=plays,
        stars=stars, not_this=not_this, recent_ids=recent, own_ids=own,
        scope=sc, limit=limit, prefer=prefer,
        avoid_songs=radio.songs_of(store, [*recent[:1], *excl]))
    return {"kind": kind, "key": key, "label": label,
            "tracks": availability.mark_rows([_clean(t) for t in dealt], store)}


@router.post("/smart/not-this")
async def not_this(body: dict = Body(...), uid: str = Depends(listener_uid)):
    """"Not this": the account's stations and mixes lower ``track_id`` for
    90 days (D12).  A tune id stands for its file (as a ♥ does).  Before
    any account exists (``uid`` ""), nothing is kept — the Subsonic state
    has no such user (its ♥ neither)."""
    tid = body.get("track_id") if isinstance(body, dict) else None
    if not isinstance(tid, str) or not tid.strip() or len(tid) > 300:
        raise HTTPException(422, "track_id is required.")
    store = get_store()
    base = _file_of(store, tid.strip())
    if base is None:
        raise HTTPException(404, "Track not found")
    if uid:
        from soniqboom.core.subsonic_state import get_state
        await get_state().add_not_this(uid, base)
    return {"ok": True}


def _file_of(store, tid: str) -> str | None:
    """The file id a (tune) id stands for, when the account sees it."""
    from soniqboom.api.subsonic import _split_id
    base = _split_id(store, tid)[0]
    if store.get_track(base) is None or not _access.allows_id(base, store):
        return None
    return base


# ══════════════════════════════════════════════════════════════════════════════
#  LISTENING HISTORY
# ══════════════════════════════════════════════════════════════════════════════

async def push_history(track_id: str, title: str = "", artist: str = "",
                       at: int | None = None, *, uid: str) -> None:
    """Append a play event to user ``uid``'s listening history (``""``: no
    account).

    Called from the mark_played() endpoint in tracks.py and from Subsonic
    scrobbles.  ``at`` (epoch seconds) is when the play happened — an offline
    client's back-dated submission — clamped to ``[0, now]``.
    """
    now = int(time.time())
    ts = now
    if at is not None:
        try:
            ts = max(0, min(int(at), now))
        except (TypeError, ValueError):
            ts = now
    get_store().push_history({
        "track_id": track_id,
        "title": title,
        "artist": artist,
        "ts": ts,
    }, uid=uid)


@json_route(router, "/smart/history")
async def listening_history(limit: int = Query(50, ge=1, le=200),
                            uid: str = Depends(listener_uid)):
    """Return the signed-in user's recent listening history (newest first) —
    without the plays of tracks the account no longer sees (library access,
    core/access.py)."""
    store = get_store()
    acc = _access.current()
    if acc is None:
        return store.get_history(limit, uid=uid)
    rows = store.get_history(1 << 30, uid=uid) or []
    return [h for h in rows if isinstance(h, dict)
            and acc.allows_id(h.get("track_id"), store)][:limit]


# ══════════════════════════════════════════════════════════════════════════════
#  DUPLICATE MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════

# Duplicate-group views are served from the store's maintained ``_tag_dup_group``
# index ({group_id -> member track_ids}) plus the PERSISTED per-track annotation
# fields (``duplicate_group_id`` / ``is_duplicate_primary`` / ``format_score``).
# That index is reconstructed from the AOF on boot, and the scanner keeps the
# groups current: every duplicate-relevant write is recorded
# (``TrackStore._dup_dirty``) and re-grouped by ``scanner._regroup_duplicates_now``
# — incrementally (just the groups it can have touched), or one full pass for a
# big change — the one grouping path (``duplicates.group_key_for``: catalogue
# tunes only with the library file they are).  A view runs that re-group first
# when changes are pending, and reads the index as it is otherwise.


_VIEW_REGROUP_MAX = 2_000                   # pending changes a view re-groups itself
_view_regroup: "asyncio.Task | None" = None # single-flight: the views' re-group


async def _ensure_dup_fresh() -> None:
    """Re-group the pending duplicate-relevant changes before a Duplicates
    view reads the groups — nothing pending: nothing to do.  While there are
    groups to show, a big change (more than ``_VIEW_REGROUP_MAX`` tracks, or
    one for the full pass) is left to the background runner and the groups
    are served as they are (eventually consistent); a scan re-groups at its
    own end; a re-group already running (``_dup_lock``) is not waited for.
    The re-group is one task the views share, shielded: a request that goes
    away does not cancel it."""
    global _view_regroup
    store = get_store()
    if not store._dup_dirty and not store._dup_dirty_overflow:
        return
    from soniqboom.core import scanner
    if store.duplicate_group_count() and (store._dup_dirty_overflow
                                          or len(store._dup_dirty) > _VIEW_REGROUP_MAX):
        scanner._ensure_dup_runner()
        return
    if scanner._scan_task is not None and not scanner._scan_task.done():
        return
    task = _view_regroup
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = _view_regroup = asyncio.create_task(scanner._regroup_duplicates_now(),
                                                   name="dup-regroup-view")
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        raise
    except Exception:                                   # noqa: BLE001 — serve the index
        log.warning("duplicate re-group before a Duplicates view failed", exc_info=True)


def _sees_every(tids, store) -> bool:
    """Does the request's account see every one of ``tids``?  (True for an
    account that sees the whole library.)"""
    acc = _access.current()
    return acc is None or all(acc.allows_id(t, store) for t in tids)


def _sees_every_group(store) -> bool:
    """Does the request's account see every member of every duplicate group?"""
    acc = _access.current()
    if acc is None:
        return True
    hidden = acc.hidden_ids(store)
    if not hidden:
        return True
    return not any(t in hidden for tids in list(store._tag_dup_group.values())
                   if len(tids) >= 2 for t in tids)


def _public_meta(store, tid: str) -> dict | None:
    """TrackMeta-shaped dict (every public field present + defaults coerced, incl.
    the persisted dup annotations) for a track id — ``tracks.public_track``: the
    old ``TrackMeta(**d).model_dump()`` contract even for tracks persisted before
    a newer field was added, ``embedding`` never included, a row the model
    rejects → None.  May be the store's own dict: read-only."""
    return public_track(store.get_track(tid))


def _shape_group(store, gid: str, tids: list[str]) -> dict | None:
    """Assemble one response group from member ids — primary first, then by
    format quality.  Returns ``None`` for groups that no longer have ≥2 members
    (e.g. after a delete dropped one)."""
    members = [m for m in (_public_meta(store, tid) for tid in _access.filter_ids(tids, store))
               if m]
    if len(members) < 2:
        return None
    members = availability.mark_rows(members, store)
    members.sort(key=lambda t: (not t.get("is_duplicate_primary", False),
                                -(t.get("format_score") or 0)))
    return {
        "group_id": gid,
        "primary_id": members[0]["id"],
        "count": len(members),
        "tracks": members,
    }


@json_route(router, "/smart/duplicates")
async def list_duplicate_groups(limit: int = Query(100, ge=1, le=500)):
    """Return duplicate groups (largest first) with their member tracks.

    Response: ``[{group_id, primary_id, count, tracks: [TrackMeta + dup fields]}]``.
    Served from the maintained ``_tag_dup_group`` index, after the pending
    changes are re-grouped when they are few (``_ensure_dup_fresh``).
    """
    store = get_store()
    await _ensure_dup_fresh()
    groups = store._tag_dup_group
    # The group ids ranked by size (largest first), memoised per browse state
    # (a regroup writes ``duplicate_group_id``, which moves ``_browse_seq``).
    ranked = store._agg_cache_get("dup_groups_by_size")
    if ranked is None:
        ranked = [gid for gid, tids in groups.items() if len(tids) >= 2]
        ranked.sort(key=lambda gid: -len(groups[gid]))
        ranked = store._agg_cache_set("dup_groups_by_size", ranked)
    result = []
    # (an account that doesn't see the whole library: the first ``limit``
    # groups with two members it sees — core/access.py)
    for gid in (ranked if _access.current() is not None else ranked[:limit]):
        tids = groups.get(gid)
        g = _shape_group(store, gid, list(tids)) if tids else None
        if g:
            result.append(g)
            if len(result) >= limit:
                break
    return result


@json_route(router, "/smart/duplicates/{group_id}")
async def get_duplicate_group(group_id: str):
    """Return all tracks in a specific duplicate group."""
    store = get_store()
    await _ensure_dup_fresh()
    tids = store._tag_dup_group.get(group_id)
    g = _shape_group(store, group_id, list(tids)) if tids else None
    if not g:
        raise HTTPException(404, "Duplicate group not found")
    return g["tracks"]


@router.post("/smart/duplicates/recompute")
async def recompute_duplicates(_user=Depends(require_edit)):
    """Re-group the whole library now (the scanner's full pass) and persist
    the annotations that changed.  The full pass derives every group's
    primary again (a chosen one included): an account that doesn't see every
    member of every group gets the re-group of the pending changes only (what
    a Duplicates view runs), with the same answer (core/access.py)."""
    from soniqboom.core.scanner import regroup_duplicates_full
    if _access.current() is not None and not _sees_every_group(get_store()):
        try:
            await _ensure_dup_fresh()
        except Exception:                               # noqa: BLE001
            log.warning("duplicate re-group failed", exc_info=True)
        store = get_store()
        groups = sum(1 for tids in list(store._tag_dup_group.values())
                     if len(tids) >= 2 and len(_access.filter_ids(list(tids), store)) >= 2)
        return {"updated": None, "groups": groups}
    try:
        changed = await regroup_duplicates_full()
    except Exception:                                   # noqa: BLE001 — retried by the runner
        log.warning("duplicate-group recompute failed", exc_info=True)
        changed = 0
    # Count only real groups (≥2 members) — a delete can decay a group to a lone
    # member that still carries a stale group_id until the next re-group.
    store = get_store()
    groups = sum(1 for tids in store._tag_dup_group.values() if len(tids) >= 2)
    log.info("Duplicate recompute: %d annotation change(s), %d groups", changed, groups)
    if _access.current() is not None:
        # (an account that doesn't see the whole library: the groups it is
        # shown — two members it sees —, and no count of the others' changes)
        groups = sum(1 for tids in list(store._tag_dup_group.values())
                     if len(tids) >= 2 and len(_access.filter_ids(list(tids), store)) >= 2)
        return {"updated": None, "groups": groups}
    return {"updated": changed, "groups": groups}


@router.post("/smart/duplicates/{group_id}/primary")
async def set_group_primary(group_id: str, track_id: str, _user=Depends(require_edit)):
    """Override which track is the primary in a duplicate group.

    Reads the group's members straight from the maintained index (no full
    recompute) and flips ``is_duplicate_primary`` on them in one batched write.
    The override stands until the group is re-grouped (a change to a
    member's grouping fields — ``store._DUP_FIELDS`` —, its twins, or a full
    pass) and the primary is derived by format quality again.
    """
    store = get_store()
    tids = list(store._tag_dup_group.get(group_id) or ())
    if not _sees_every(tids, store):
        # The primary is the whole library's (every account's lists and
        # "Hide duplicates" follow it): an account that doesn't see every
        # member may not choose it — answered as for a group that doesn't
        # exist (owner decision 2026-12-02, core/access.py).
        tids = []
    if not tids:
        raise HTTPException(404, "Group not found")
    if track_id not in tids or not _access.allows_id(track_id, store):
        raise HTTPException(400, "Track is not in this duplicate group")
    # (an annotation-only write: no re-group follows it — ``_DUP_FIELDS``)
    store.update_track_fields_batch(
        [(tid, {"is_duplicate_primary": tid == track_id}) for tid in tids]
    )
    return {"group_id": group_id, "primary_id": track_id}


# ── Helper utilities ─────────────────────────────────────────────────────────

async def _enrich_tracks(
    track_ids: list[str],
    stats: dict | None = None,
    ratings: dict | None = None,
) -> list[dict]:
    """Fetch full TrackMeta for a list of IDs and optionally merge stats/ratings.

    Rows are shaped by ``tracks.public_track`` — the ``TrackMeta`` field set and
    values a ``Track(**d).model_dump()`` gave, without building a model per row;
    a track that's gone, or whose stored row ``TrackMeta`` rejects, is skipped
    as before (``Track`` also rejected a malformed embedding; such a row now
    lists).  Copied before the stats land on it — the shaped row may be the
    store's own dict."""
    track_ids = _access.filter_ids(track_ids)       # (library access, core/access.py)
    rows = get_store().get_tracks_batch(track_ids)
    result = []
    for tid, row in zip(track_ids, rows):
        t = public_track(row)
        if t is None:
            continue
        d = dict(t)
        if stats and tid in stats:
            d["play_count"] = stats[tid].get("count", 0)
            d["last_played"] = stats[tid].get("last_played")
        if ratings and tid in ratings:
            d["rating"] = ratings[tid]
        result.append(d)
    return result


