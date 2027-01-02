# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Data layer — thin async wrapper over the in-memory TrackStore.

Every function delegates to TrackStore synchronous methods and returns
immediately.  The async signatures let callers use ``await`` uniformly
without caring that the backing store is in-process.
"""
from __future__ import annotations

import bisect
import hashlib
import logging
import re

from soniqboom.core import access as _access
from soniqboom.core.store import get_store
from soniqboom.models.track import Track, TrackMeta

log = logging.getLogger(__name__)

UPSERT_BATCH = 1_000


# ── Index management ───────────────────────────────────────────────────────

# Serialize index rebuilds (the background integrity sweep + both /reindex
# endpoints) so two atomic shadow-swaps can't interleave — the call that
# snapshotted earlier would otherwise swap last and regress the live indexes to
# a stale snapshot.  Created lazily per running event loop (one in the server;
# tests may spin up several).
_rebuild_lock = None
_rebuild_lock_loop = None


def _rebuild_lock_for_loop():
    import asyncio
    global _rebuild_lock, _rebuild_lock_loop
    loop = asyncio.get_running_loop()
    if _rebuild_lock is None or _rebuild_lock_loop is not loop:
        _rebuild_lock = asyncio.Lock()
        _rebuild_lock_loop = loop
    return _rebuild_lock


async def rebuild_indexes() -> dict:
    """Rebuild all indexes atomically, yielding to the event loop every 500
    tracks so HTTP requests are not blocked during large libraries AND so a
    concurrent query never sees a half-built index.

    Builds the new indexes on a SHADOW ``TrackStore`` that owns a consistent
    snapshot of ``_tracks``; the live store keeps serving its old, COMPLETE
    indexes for the entire rebuild.  The 11 sorted indexes are built by a
    single O(N log N) ``sort()`` at the shadow's ``exit_batch_mode`` (~3 s for
    270K, not ~70 s of per-track ``bisect.insort``).  The final swap is one
    synchronous block (NO ``await`` between assignments), so a reader only ever
    observes the old-complete or the new-complete index — never empty.

    This replaces the previous clear-then-refill approach, which called
    ``store.clear_indexes()`` (emptying ``_tag_format`` etc.) and refilled
    across ~540 ``await`` yields: any filter query landing in that window
    returned 0 (e.g. ``GET /tracks?format=Ken's AdLib`` right after a reindex,
    while the Galaxy legend still showed the cached "41").

    Cost: peak memory roughly doubles the index footprint transiently (shadow
    + live held together until the swap + GC).

    The shadow is built from a snapshot across ~500 ``await`` yields, so a
    write landing meanwhile (an edit, an enrichment pass, a duration
    backfill — all move ``store.index_generation()``) would be missing from
    it.  Such a build is NOT swapped in: the live indexes, maintained
    incrementally, stay, and the result says ``skipped:
    "concurrent-mutation"``.  Likewise while a scan holds the batch
    (``skipped: "scan-active"``; the sorted lists are flagged for its exit
    rebuild).  A skipped result carries no drift (``index_ok`` True, empty
    ``mismatches``): a diff against an outdated shadow is not drift.  Callers
    retry (reindex) or re-check on their next tick (the integrity sweep).

    Otherwise returns the pre-heal drift report from ``store._diff_indexes``
    (``{index_ok, mismatches, indexes, ...}``) so reindex endpoints and the
    background integrity sweep can detect-and-report, not just blindly cure.
    """
    import asyncio
    from soniqboom.core.store import TrackStore, INDEX_ATTRS
    store = get_store()

    async with _rebuild_lock_for_loop():
        # A scan holding the batch would make the swap below refuse anyway —
        # don't spend a full shadow build (~7 s, doubled index memory) to find
        # that out.  Its exit rebuilds the sorted lists itself.
        if store._batch_depth != 0 or store._batch_mode:
            store._sorted_dirty = True
            return {"index_ok": True, "mismatches": [], "indexes": {},
                    "skipped": "scan-active", "track_count": len(store._tracks),
                    "mutation_seq": store._mutation_seq}
        shadow = TrackStore()
        shadow._tracks = dict(store._tracks)        # consistent snapshot for the build
        gen0 = store.index_generation()             # no await since the snapshot
        shadow.enter_batch_mode()
        shadow._mark_all_sorted_dirty()             # (built in full below: nothing to record)
        items = shadow.track_items_list()
        BATCH = 500
        # The cyclic GC is paused per slice: the build allocates millions of
        # small acyclic objects and otherwise trips full collections that
        # traverse the whole track heap (250-340 ms pauses).
        import gc
        for i in range(0, len(items), BATCH):
            was = gc.isenabled()
            gc.disable()
            try:
                shadow.index_tracks_batch(items[i : i + BATCH])
            finally:
                if was:
                    gc.enable()
            await asyncio.sleep(0)
        # One sort per sorted index on the (private) shadow, yielding between
        # them — the one-shot ``exit_batch_mode`` sorted all of them in a
        # single multi-second stall.  Same lists, same key functions.
        from soniqboom.core.store import SORTED_LISTS
        shadow._batch_depth = 0
        shadow._batch_mode = False
        for _name in SORTED_LISTS:
            _lst = shadow.build_sorted_list(_name)
            _lst.sort()
            setattr(shadow, _name, _lst)
            await asyncio.sleep(0)
        shadow._sorted_rebuilt(SORTED_LISTS)
        shadow._primary_order_memo.clear()
        shadow._rebuild_word_list()
        for _ in shadow._iter_build_sim_token_index():
            await asyncio.sleep(0)

        # Swap only when NO scan is active and nothing wrote meanwhile —
        # checked here with no await until the swap below.  A scan is "active"
        # if EITHER ``_batch_depth`` > 0 (mid-extract) OR ``_batch_mode`` is
        # True with depth 0 — a scan-exit that already decremented depth to 0
        # (scanner.py) but is PARKED on this very rebuild lock waiting to run
        # its own rebuild (it clears ``_batch_mode`` only in its post-rebuild
        # finally).  Its exit rebuilds the SORTED indexes (flagged dirty
        # below) but not the tag/word ones, so a mid-scan swap would strand
        # stale ``_tag_*`` / ``_word_index`` entries (verified on a 262k
        # library: a reindex hammered during concurrent scans left +16 orphan
        # artists / +4 words).  A write since the snapshot would be LOST by a
        # swap (the shadow never saw it) — the stale-swap drift the sweep
        # then "healed" by rebuilding again.
        scan_active = store._batch_depth != 0 or store._batch_mode
        if scan_active or store.index_generation() != gen0:
            if scan_active:
                store._sorted_dirty = True
            return {"index_ok": True, "mismatches": [], "indexes": {},
                    "skipped": "scan-active" if scan_active else "concurrent-mutation",
                    "track_count": len(store._tracks),
                    "mutation_seq": store._mutation_seq}

        # Diagnose BEFORE healing: diff the live (possibly drifted) indexes
        # against the freshly-built shadow.  This is the drift report the reindex
        # endpoints and the background integrity sweep surface.
        report = store._diff_indexes(shadow)
        _old = [getattr(store, attr) for attr in INDEX_ATTRS]
        for attr in INDEX_ATTRS:
            setattr(store, attr, getattr(shadow, attr))   # atomic swap (heal)
        # The inverted sample-token index (B) is derived/batch-built and so
        # deliberately NOT in INDEX_ATTRS (it would false-positive the drift
        # diff — the live copy legitimately lags mutations until a rebuild).
        # ``shadow.finish_rebuild()`` built a fresh one; swap it in here so a
        # heal refreshes it too, in the same block.
        store._sim_tok_postings = shadow._sim_tok_postings
        store._sim_tok_count = shadow._sim_tok_count
        store._word_list_dirty = shadow._word_list_dirty
        store._sorted_dirty = False
        store._batch_mode = False
        store._mutation_seq += 1   # invalidate seq-keyed memos (store agg cache,
                                   # subsonic _ALBUM_*_CACHE)
        store.browse_changed()     # and the browse memos (``_browse_seq``)
    # Free the replaced indexes one at a time (outside the lock, after the
    # swap): dropping them all at once was a ~0.3 s deallocation stall.
    for i in range(len(_old)):
        _old[i] = None
        await asyncio.sleep(0)
    return report


# ── Hash helpers ─────────────────────────────────────────────────────────────

def path_hash(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:16]


async def store_hash_lookup(value: str) -> str:
    return get_store().store_hash_lookup(value)


def _hash_values(values: list[str]) -> dict[str, str]:
    return {v: path_hash(v) for v in values}


async def store_hash_lookups_batch(values: list[str]) -> dict[str, str]:
    if not values:
        return {}
    # hashlib releases the GIL during SHA-256, so threading helps — only the
    # hashing: the store write (journaled) is made on the loop.
    import asyncio
    loop = asyncio.get_event_loop()
    pairs = await loop.run_in_executor(None, _hash_values, list(values))
    by_hash = [(h, v) for v, h in pairs.items()]
    for i in range(0, len(by_hash), 20_000):           # (a turn for the loop between slices)
        if i:
            await asyncio.sleep(0)
        get_store().put_hash_lookups(dict(by_hash[i:i + 20_000]))
    return pairs


async def resolve_hash(h: str) -> str | None:
    return get_store().resolve_hash(h)


async def list_hash_lookups() -> dict[str, str]:
    return get_store().list_hash_lookups()


# ── Waveform helpers ─────────────────────────────────────────────────────────

async def store_waveform(track_id: str, amplitudes: list[float]) -> None:
    get_store().store_waveform(track_id, amplitudes)


async def get_waveform(track_id: str) -> list[float] | None:
    return get_store().get_waveform(track_id)


async def waveform_exists_batch(track_ids: list[str]) -> dict[str, bool]:
    if not track_ids:
        return {}
    return get_store().waveform_exists_batch(track_ids)


async def store_waveforms_batch(mapping: dict[str, list[float]]) -> None:
    if not mapping:
        return
    get_store().store_waveforms_batch(mapping)


# ── Playlist helpers ─────────────────────────────────────────────────────────

async def create_playlist(
    name: str | None = None,
    *,
    playlist_id: str | None = None,
    track_ids: list[str] | None = None,
    owner_user_id: str | None = None,
    query: str | None = None,
    # Back-compat shim: older callers used positional ``playlist_id, name``.
    _legacy_first_positional: str | None = None,
    _legacy_second_positional: str | None = None,
) -> dict:
    """Create a playlist.  New callers should pass ``name=`` as the only
    positional arg and supply ``owner_user_id`` so the playlist is
    private to that user.  Legacy callers using ``create_playlist(id, name)``
    still work via the back-compat alias."""
    if playlist_id is None:
        import uuid
        playlist_id = str(uuid.uuid4())
    return get_store().create_playlist(
        playlist_id, name or "New playlist",
        track_ids=track_ids, owner_user_id=owner_user_id, query=query,
    )


async def get_playlist(playlist_id: str) -> dict | None:
    return get_store().get_playlist(playlist_id)


async def list_playlists(user_id: str) -> list[dict]:
    """``user_id``'s playlist list: own, then subscribed shared ones
    (``TrackStore.list_playlists_for_user``)."""
    return get_store().list_playlists_for_user(user_id)


async def update_playlist(playlist_id: str, updates: dict, *, keep_ids=None) -> dict | None:
    return get_store().update_playlist(playlist_id, updates, keep_ids=keep_ids)


async def delete_playlist(playlist_id: str) -> bool:
    return get_store().delete_playlist(playlist_id)


# ── Ratings (each user's own — core/user_data) ───────────────────────────────

async def set_rating(track_id: str, rating: int, *, uid: str) -> None:
    get_store().set_rating(track_id, rating, uid=uid)


async def get_rating(track_id: str, *, uid: str) -> int:
    return get_store().get_rating(track_id, uid=uid)


def _visible_keys(d: dict) -> dict:
    """``{track id: …}`` without the tracks the current account doesn't see
    (library access, core/access.py) — ``d`` itself for one that sees all."""
    acc = _access.current()
    if acc is None or not d:
        return d
    store = get_store()
    return {k: v for k, v in d.items() if acc.allows_id(k, store)}


async def get_ratings_batch(track_ids: list[str], *, uid: str | None) -> dict[str, int]:
    """User ``uid``'s ratings of ``track_ids`` (None: nobody signed in — none)."""
    if not track_ids or uid is None:
        return {}
    return _visible_keys(get_store().get_ratings_batch(track_ids, uid=uid))


async def get_all_ratings(*, uid: str | None) -> dict[str, int]:
    """All of user ``uid``'s ratings (None: nobody signed in — none)."""
    if uid is None:
        return {}
    return _visible_keys(get_store().get_all_ratings(uid=uid))


# ── Play stats ───────────────────────────────────────────────────────────────

async def record_play(track_id: str, *, uid: str) -> dict:
    return get_store().record_play(track_id, uid=uid)


async def get_play_stats(track_id: str, *, uid: str) -> dict:
    return get_store().get_play_stats(track_id, uid=uid)


async def get_play_stats_batch(track_ids: list[str], *, uid: str) -> dict[str, dict]:
    if not track_ids:
        return {}
    return _visible_keys(get_store().get_play_stats_batch(track_ids, uid=uid))


async def get_all_play_stats(*, uid: str) -> dict[str, dict]:
    return _visible_keys(get_store().get_all_play_stats(uid=uid))


# ── Track CRUD ───────────────────────────────────────────────────────────────

async def upsert_track(track: Track) -> None:
    get_store().upsert_track(track.model_dump())


def track_dicts(tracks: "list[Track | dict]") -> list[dict]:
    """``tracks`` as the dicts the store keeps (an empty / all-zero embedding
    left out); a dict is taken as it is."""
    dicts = [t if isinstance(t, dict) else t.model_dump() for t in tracks]
    for d in dicts:
        emb = d.get("embedding")
        if not emb or all(v == 0.0 for v in emb):
            d.pop("embedding", None)
    return dicts


async def upsert_tracks_batch(tracks: "list[Track | dict]") -> int:
    if not tracks:
        return 0
    return get_store().upsert_tracks_batch(track_dicts(tracks))


async def get_track(track_id: str) -> Track | None:
    """The track, or None — also for a track the request's account can't
    see (``core/access.py``): every endpoint that resolves its track here
    answers for it exactly as for one that doesn't exist."""
    d = get_store().get_track(track_id)
    if not d:
        return None
    acc = _access.current()
    if acc is not None and not acc.allows_track(d):
        return None
    try:
        return Track(**d)
    except Exception:
        return None


async def get_tracks_batch(track_ids: list[str]) -> list[Track | None]:
    if not track_ids:
        return []
    store = get_store()
    results: list[Track | None] = []
    acc = _access.current()
    for d in store.get_tracks_batch(track_ids):
        if d and acc is not None and not acc.allows_track(d, store):
            d = None                        # (not this account's: as if missing)
        if d:
            try:
                results.append(Track(**d))
            except Exception:
                results.append(None)
        else:
            results.append(None)
    return results


async def delete_track(track_id: str) -> bool:
    return get_store().delete_track(track_id)


async def track_count() -> int:
    return get_store().track_count()


async def scan_all_tracks_meta() -> list[TrackMeta]:
    store = get_store()
    metas: list[TrackMeta] = []
    for d in store.all_tracks():
        try:
            metas.append(TrackMeta(**{
                k: v for k, v in d.items()
                if k in TrackMeta.model_fields and k != "embedding"
            }))
        except Exception:
            continue
    return metas


async def get_track_ids_for_scan_root(root_path: str) -> set[str]:
    h = path_hash(root_path)
    return get_store().get_track_ids_for_scan_root(h)


async def delete_track_ids(track_ids: list[str]) -> int:
    """Remove tracks from the store AND their cached art from disk.

    The art cache has no time-based eviction, so without cleaning it here the
    thumbnails orphan forever whenever a track is removed (scanner orphan
    sweep, folder removal, junk purge, etc.).
    """
    if not track_ids:
        return 0
    deleted = get_store().delete_track_ids(track_ids)
    await _drop_art(track_ids, deleted)
    return deleted


async def _drop_art(track_ids: list[str], deleted: int) -> None:
    """Delete the cached art of removed tracks (``track_ids``; nothing when
    ``deleted`` is 0)."""
    if deleted:
        # Fire-and-forget: freeing bytes isn't on the critical path.
        try:
            from soniqboom.core.art_cache import delete_art_batch
            _touched, freed = await delete_art_batch(track_ids)
            if freed:
                import logging
                logging.getLogger(__name__).info(
                    "Reclaimed %d bytes of art cache for %d deleted track(s)",
                    freed, deleted,
                )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Art-cache cleanup failed: %s", exc)


# ── Search ───────────────────────────────────────────────────────────────────

async def ft_search(
    query: str,
    limit: int = 50,
    offset: int = 0,
    sort_by: str | None = None,
    sort_order: str | None = None,
    uid: str | None = None,
) -> list[TrackMeta]:
    """Search using the in-memory inverted index.

    Accepts tag-filter syntax like ``@artist_tag:{value}`` which is
    translated to tag-index lookups on the TrackStore.

    ``sort_by`` / ``sort_order`` are forwarded to
    :py:meth:`TrackStore.filter_tracks` to select which pre-computed sorted
    index drives the paginated walk.  Default (None): newest first — for a
    search box ``artist:`` filter without free text, its album-artist
    matches first (``TrackStore.album_artist_first``).  ``uid``: whose plays the query's
    ``plays`` / ``played`` read (``with_uid``).
    """
    store = get_store()
    parsed = with_uid(_parse_tag_query(query), uid)
    await search_indexes_for(parsed)
    hide_dups = bool(store.get_config("filter_duplicates", False))
    dicts = store.filter_tracks(**parsed, limit=limit, offset=offset,
                                filter_duplicates=hide_dups,
                                sort_by=sort_by, sort_order=sort_order,
                                # (only what the account sees — core/access.py)
                                exclude=_access.hidden(store))
    metas: list[TrackMeta] = []
    for d in dicts:
        try:
            metas.append(TrackMeta(**{
                k: v for k, v in d.items()
                if k in TrackMeta.model_fields and k != "embedding"
            }))
        except Exception:
            continue
    return metas


async def ft_search_dicts(
    query: str,
    limit: int = 50,
    offset: int = 0,
    sort_by: str | None = None,
    sort_order: str | None = None,
    exclude: "frozenset[str] | set[str] | None" = None,
    untagged: str | None = None,
    swap=None,
    uid: str | None = None,
) -> list[dict]:
    """Like :func:`ft_search`, but returns the store's plain dicts directly —
    no ``TrackMeta`` round-trip.

    ``store.filter_tracks`` already produces ``_meta_dict`` output (the exact
    ``TrackMeta`` field set minus ``embedding``), so the hot list endpoints
    (``GET /api/tracks``, ``GET /api/search``) serialize these with orjson and
    skip the per-row ``TrackMeta(**...)`` construction + Pydantic re-encode
    (~12 ms/page saved on a 2000-track page).  Values are JSON-native
    (str/int/float/bool/None/list) so orjson serializes without a default
    hook.  Callers that need validated models still use ``ft_search``.

    ``exclude``: ids no page may contain — the web lists pass the tracks
    "Tracks on unavailable drives: Hide" leaves out (``core.availability``);
    pagination counts only the rest.  ``swap``: with duplicates hidden, the
    groups listed by another member while their primary can't play
    (``core.availability.primary_swap``).

    ``untagged``: only tracks whose tag of that name is blank (the
    "[No Artist]"-style drill-down — ``TrackStore.filter_tracks``).
    ``uid``: whose plays the query's ``plays`` / ``played`` read.
    """
    store = get_store()
    parsed = with_uid(_parse_tag_query(query), uid)
    await search_indexes_for(parsed)
    hide_dups = bool(store.get_config("filter_duplicates", False))
    return store.filter_tracks(**parsed, limit=limit, offset=offset,
                               filter_duplicates=hide_dups,
                               sort_by=sort_by, sort_order=sort_order,
                               exclude=exclude or None, untagged=untagged,
                               swap=swap)


# A tag value runs to the first UNESCAPED "}": search._esc_tag backslash-escapes
# "{", "}", "\" and the other specials, so ``\}`` / ``\\`` are part of the value
# (``[^}]*`` stopped at the escaped brace — ``a{b}`` parsed as "a{b\" plus a
# stray free-text "}").  An unescaped "{" (never in _esc_tag output) also ends
# the scan: without that, every ``@x:{`` of an unterminated query scanned to the
# end of the string — quadratic (9 s for 60 KB of ``@a:{\}``; now ~3 ms).
# A ``-`` right before the ``@`` at the start of a term (``-@format:{MP3}``)
# makes it an exclusion; an escaped ``\-`` (free text) never does.
_TAG_RE = re.compile(r'(?:(?<!\S)(-))?@(\w+):\{((?:\\.|[^\\{}])*)\}', re.DOTALL)
# Numeric ranges: ``@year:[lo hi]``, ``@track:[lo hi]``, ``@disc:[lo hi]``,
# ``@length:[lo hi]`` (whole seconds), ``@rating:[lo hi]``, ``@plays:[lo hi]``,
# ``@bitdepth:[lo hi]``, ``@samplerate:[lo hi]`` (Hz), ``@bitrate:[lo hi]`` (kbps),
# ``@bpm:[lo hi]``, ``@tunes:[lo hi]``, ``@channels:[lo hi]``, ``@place:[lo hi]``.
_RANGE_FIELDS = ("year|track|disc|length|rating|plays|bitdepth|samplerate|bitrate"
                 "|bpm|tunes|channels|place")
# A range's inside holds no "[" (two bounds: numbers, ``(``, ``±inf``), so the
# scan stops at one: else every ``@year:[`` of an unterminated query scanned
# to the end of the string — quadratic (about 2 s for 10,000 ``@year:[``).
_RANGE_RE = re.compile(r'(?:(?<!\S)(-))?@(' + _RANGE_FIELDS + r'):\[([^\[\]]+)\]')
_UNESCAPE_RE = re.compile(r'\\(.)', re.DOTALL)
# Several values of one operator (``format:flac,alac``): a group of terms
# joined by ``|`` in parentheses — ``(@format:{FLAC} | @format:{ALAC})``.
# (Its range stops at a "[" too, as ``_RANGE_RE`` does: an unclosed group of
# ``@year:[`` terms was quadratic as well.)
_TERM = r'@\w+:(?:\{(?:\\.|[^\\{}])*\}|\[[^\[\]]+\])'
_GROUP_RE = re.compile(r'\(\s*(' + _TERM + r'(?:\s*\|\s*' + _TERM + r')+)\s*\)', re.DOTALL)

# Tag-query field → ``TrackStore.filter_tracks`` kwarg.
_FIELD_MAP = {
    "artist_tag": "artist",
    "album_artist_tag": "album_artist",
    "artist_match": "artist_match",          # search box artist: → a word start in the name
    "album_artist_match": "album_artist_match",
    "album_tag": "album",                    # an album's page: the exact album
    "album_match": "album_match",            # search box album: → a word start in the name
    "game_tag": "game",          # search box game: → game (SID/Atari: title) prefix
    "genre": "genre",
    "format": "format_",
    "dir_hash": "dir_hash",
    "scan_root_hash": "scan_root_hash",
    "added": "added",                        # time specs (core/search_values)
    "played": "played",
    "text": "query",                         # (only as an exclusion: ``-@text:{word}``)
    # the search box's other operators (``store.SEARCH_PREDICATES``)
    "genre_match": "genre_match",            # search box genre: → a word start
    "folder": "folder",
    "path": "path_match",
    "group": "group_match",
    "party": "party",
    "status": "status",
    "composer": "composer_match",
    "title": "title_match",
    "lossless": "lossless",
    "source": "source",
    "phrase": "phrase",                      # a quoted run of the free text (a tuple)
    "chip": "chip",
    "dup": "dup",
    "has": "has",
    "compo": "compo_match",                  # search box compo: → a word start
}

# Predicates that read one user's ratings or plays: the query needs that
# user's id (``with_uid``).
_UID_PREDICATES = ("plays_min", "plays_max", "played", "rating_min", "rating_max")


def _range_bounds(field: str, inner: str) -> dict:
    """``@field:[lo hi]``'s inside as ``{field_min, field_max}`` (inclusive
    ints; a missing / open / unreadable bound is left out).  ``(`` / ``)``
    mark exclusive bounds (RediSearch syntax) — every range field holds
    integers (years, numbers, whole seconds, stars, plays), so they are
    bumped by ±1 to inclusive ones (the code before stripped the bracket but
    kept the value inclusive, so ``>2020`` quietly matched 2020 itself)."""
    out: dict = {}
    parts = inner.split()
    if len(parts) != 2:
        return out
    lo, hi = parts
    if lo not in ("-inf", "("):
        try:
            out[f"{field}_min"] = int(lo[1:]) + 1 if lo.startswith("(") else int(lo)
        except ValueError:
            pass
    if hi not in ("+inf", ")"):
        try:
            # an exclusive upper bound is ``(N`` (RediSearch, as
            # ``api.search`` emits ``year:<N``) or a legacy ``N)``
            if hi.startswith("("):
                out[f"{field}_max"] = int(hi[1:]) - 1
            elif hi.endswith(")"):
                out[f"{field}_max"] = int(hi[:-1]) - 1
            else:
                out[f"{field}_max"] = int(hi)
        except ValueError:
            pass
    return out


def needs_uid(preds: dict) -> bool:
    """Do the ``filter_tracks`` predicates ``preds`` read a user's ratings or
    plays (``rating_*``, ``plays_*`` / ``played``, an exclusion's or a
    several-values group's too)?"""
    if any(preds.get(k) is not None for k in _UID_PREDICATES):
        return True
    if any(k in _UID_PREDICATES for item in preds.get("negate") or () for k, _v in item):
        return True
    return any(k in _UID_PREDICATES for group in preds.get("anyof") or ()
               for item in group for k, _v in item)


def and_predicates(preds: dict, more: dict) -> dict:
    """``preds`` with the predicates ``more`` (None values skipped) added so
    that a track must match both: a predicate ``preds`` gives with another
    value becomes a one-entry ``anyof`` group (as ``_parse_tag_query`` reads
    the same operator twice); ``negate`` and ``anyof`` entries are joined."""
    out = dict(preds)
    negate = list(out.get("negate") or ())
    groups = list(out.get("anyof") or ())
    for k, v in more.items():
        if v is None:
            continue
        if k == "negate":
            negate.extend(v)
        elif k == "anyof":
            groups.extend(v)
        elif out.get(k) is not None and out[k] != v:
            groups.append((((k, v),),))
        else:
            out[k] = v
    if negate:
        out["negate"] = tuple(dict.fromkeys(negate))
    if groups:
        out["anyof"] = tuple(dict.fromkeys(groups))
    return out


def with_uid(preds: dict, uid: str | None) -> dict:
    """``preds`` with ``uid`` — whose ratings and plays they read — added (key ``uid``)
    when they read any (``needs_uid``) and ``uid`` is not None; so every
    cache key built from the predicates (result sets, shuffle orders, walks)
    holds the user only where the results depend on the user."""
    if uid is not None and needs_uid(preds):
        preds["uid"] = uid
    return preds


async def search_indexes_for(preds: dict) -> None:
    """Wait for the search indexes a start is still building when ``preds``
    read one (``TrackStore.needs_search_indexes``), and for the composer
    identities when they read those (``composers.needs_index``) — the loop
    serves the other requests meanwhile."""
    store = get_store()
    if store.needs_search_indexes(preds):
        await store.search_indexes_ready()
    from soniqboom.core import composers
    if composers.needs_index(preds):
        # (``composer:`` / a composer's tracks: the identities as they are now,
        # built off the loop when a write made them stale)
        await store.composer_index_async()


def _parse_tag_query(query: str) -> dict:
    """Translate tag-filter query syntax to TrackStore.filter_tracks kwargs.

    Handles:
      @artist_tag:{value}        -> artist="value"
      @album_artist_tag:{value}  -> album_artist="value"
      @artist_match:{value}      -> artist_match="value"   (search box artist:)
      @album_artist_match:{value} -> album_artist_match="value"
      @album_tag:{value}         -> album="value"
      @album_match:{value}       -> album_match="value"    (search box album:)
      @game_tag:{value}          -> game="value"
      @genre:{value}             -> genre="value"
      @format:{value}            -> format_="value"
      @dir_hash:{value}          -> dir_hash="value"
      @scan_root_hash:{value}    -> scan_root_hash="value"
      @added:{spec}              -> added="spec"           (core/search_values)
      @played:{spec}             -> played="spec"
      @genre_match:{value}       -> genre_match="value"    (search box genre:)
      @folder:{v} @path:{v}      -> folder="v", path_match="v"
      @group:{v} @party:{v}      -> group_match="v", party="v"
      @status:{v} @source:{v}    -> status="v", source="v"
      @composer:{v} @title:{v}   -> composer_match="v", title_match="v"
      @lossless:{yes|no}         -> lossless="yes"
      @phrase:{words}            -> phrase=("words", …)    (every quoted run)
      @chip:{v} @has:{v} @dup:{v} -> chip="v", has="v", dup="yes"
      @year:[min max]            -> year_min=min, year_max=max
      @track:[min max]           -> track_min=min, track_max=max
      @disc:[min max]            -> disc_min=min, disc_max=max
      @length:[min max]          -> length_min=min, length_max=max (seconds)
      @rating:[min max]          -> rating_min=min, rating_max=max
      @plays:[min max]           -> plays_min=min, plays_max=max
      @bitdepth:[min max]        -> bitdepth_min=min, bitdepth_max=max
      @samplerate:[min max]      -> samplerate_min=…, samplerate_max=… (Hz)
      @bitrate:[min max]         -> bitrate_min=min, bitrate_max=max (kbps)
      @bpm:[min max] @tunes:[…] @channels:[…] -> bpm_min/max, tunes_*, channels_*
      @place:[min max] @compo:{v}  -> place_min/max, compo_match="v"
      (@a:{x} | @a:{y} | …)      -> anyof: several values (see below)
      -<any term above>          -> an exclusion (see below)
      -@text:{word}              -> an excluded free-text word
      *                          -> all tracks
      plain text                 -> query="text"

    Exclusions (a term with a ``-`` right before its ``@``, at the start of
    a term) become ``negate``: a tuple with one entry per excluded term,
    each its predicates as a tuple of ``(kwarg, value)`` pairs — e.g.
    ``-@format:{MP3} -@text:{live}`` → ``negate=((("format_", "MP3"),),
    (("query", "live"),))``.  The store leaves out every track any entry
    matches.

    A term whose predicate was already given with another value — the same
    operator twice (``folder:music folder:live``, ``year:1990 year:2000``)
    — must match too: it becomes a one-entry ``anyof`` group (a range adds
    to an earlier one when their bounds differ in kind: ``year:>1990
    year:<2000`` is one range).

    A group of terms in parentheses joined by ``|`` — several values of one
    search-box operator — becomes one ``anyof`` group, a tuple of entries
    shaped like ``negate``'s: ``(@format:{FLAC} | @format:{ALAC})`` →
    ``anyof=(((("format_", "FLAC"),), (("format_", "ALAC"),)),)``.  A track
    matches a group when it matches any of its entries; every group must
    match.

    Tag values arrive backslash-escaped (``search._esc_tag``): each ends at its
    first unescaped ``}`` and every ``\\x`` reads back as ``x``, for all fields.
    """
    if not query or query.strip() == "*":
        return {}

    kwargs: dict = {}
    negate: list[tuple] = []
    anyof: list[tuple] = []
    spans: list[tuple[int, int]] = []           # (the terms, cut out of the free text)

    for match in _GROUP_RE.finditer(query):
        inner = match.group(1)
        entries: list[tuple] = []
        for m in _TAG_RE.finditer(inner):
            kwarg_name = _FIELD_MAP.get(m.group(2))
            if kwarg_name and kwarg_name != "query":
                entries.append(((kwarg_name, _UNESCAPE_RE.sub(r'\1', m.group(3))),))
        for m in _RANGE_RE.finditer(inner):
            bounds = _range_bounds(m.group(2), m.group(3))
            if bounds:
                entries.append(tuple(sorted(bounds.items())))
        if entries:
            anyof.append(tuple(dict.fromkeys(entries)))
        spans.append(match.span())
    group_starts = [a for a, _b in spans]                # (in order: finditer)
    group_ends = [b for _a, b in spans]

    def _grouped(m) -> bool:
        i = bisect.bisect_right(group_starts, m.start()) - 1
        return i >= 0 and m.start() < group_ends[i]

    def _add(items: dict) -> None:
        # The same operator again: both must match — a value differing
        # from one already given becomes a one-entry group.
        if any(k in kwargs and kwargs[k] != v for k, v in items.items()):
            anyof.append((tuple(sorted(items.items())),))
        else:
            kwargs.update(items)

    for match in _TAG_RE.finditer(query):
        if _grouped(match):
            continue
        neg, field, value = match.group(1), match.group(2), match.group(3)
        value = _UNESCAPE_RE.sub(r'\1', value)
        kwarg_name = _FIELD_MAP.get(field)
        if kwarg_name == "phrase":
            # (every quoted run is its own phrase: a tuple of them)
            if neg:
                negate.append((("phrase", (value,)),))
            else:
                kwargs["phrase"] = tuple(dict.fromkeys((*kwargs.get("phrase", ()), value)))
        elif kwarg_name and neg:
            negate.append(((kwarg_name, value),))
        elif kwarg_name and kwarg_name != "query":
            _add({kwarg_name: value})
        spans.append(match.span())

    for match in _RANGE_RE.finditer(query):
        if _grouped(match):
            continue
        bounds = _range_bounds(match.group(2), match.group(3))
        if match.group(1):
            if bounds:
                negate.append(tuple(sorted(bounds.items())))
        elif bounds:
            _add(bounds)
        spans.append(match.span())

    pieces, at = [], 0
    for start, end in sorted(spans):
        if start >= at:
            pieces.append(query[at:start])
            at = end
    pieces.append(query[at:])
    remaining = "".join(pieces)
    text = _UNESCAPE_RE.sub(r'\1', remaining.strip())
    if text and text != "*":
        kwargs["query"] = text
    if negate:
        kwargs["negate"] = tuple(dict.fromkeys(negate))
    if anyof:
        kwargs["anyof"] = tuple(dict.fromkeys(anyof))

    return kwargs


async def tracks_by_dir(dir_path: str, limit: int = 1000) -> list[TrackMeta]:
    h = path_hash(dir_path)
    store = get_store()
    dicts = store.filter_tracks(dir_hash=h, limit=limit)
    return [
        TrackMeta(**{k: v for k, v in d.items() if k in TrackMeta.model_fields and k != "embedding"})
        for d in dicts
    ]


async def tracks_by_scan_root(root_path: str, limit: int = 5000) -> list[TrackMeta]:
    h = path_hash(root_path)
    store = get_store()
    dicts = store.filter_tracks(scan_root_hash=h, limit=limit)
    return [
        TrackMeta(**{k: v for k, v in d.items() if k in TrackMeta.model_fields and k != "embedding"})
        for d in dicts
    ]


# ── Scan directory CRUD ──────────────────────────────────────────────────────

async def upsert_scan_dir(path: str, track_count_val: int | None = None,
                         network_share_id: str | None = None,
                         status: str = "ok") -> dict:
    store = get_store()
    store.store_hash_lookup(path)
    return store.upsert_scan_dir(path, track_count_val,
                                 network_share_id=network_share_id,
                                 status=status)


async def list_scan_dirs() -> list[dict]:
    """The music folders and shares — not those being removed
    (``core/removals``: listed nowhere)."""
    from soniqboom.core import removals
    store = get_store()
    gone = removals.registry(store)
    dirs = store.list_scan_dirs()
    return [d for d in dirs if d.get("path") not in gone] if gone else dirs


async def delete_scan_dir(path: str) -> bool:
    """Drop ``path`` from the scan list.  Its tracks that another registered
    root (not being removed) still covers — nested roots — are handed over to
    that root (``hand_over_covered``, in a task of its own: this returns at
    once, so a caller's teardown after it runs before the folder can be added
    again); the others keep their tag, as before.  The hand-over stops if the
    folder is listed again."""
    store = get_store()
    gone = store.delete_scan_dir(path)
    from soniqboom.core.filesource import is_remote_path
    if path.startswith("/") and not is_remote_path(path):
        from soniqboom.core import removals

        async def _hand_over() -> None:
            try:
                await hand_over_covered(store, path,
                                        keep_going=lambda: path not in store._scan_dirs)
            except Exception:                           # noqa: BLE001 — the dir is dropped
                log.exception("Handing %s's covered tracks over failed", path)
        removals.spawn_side(_hand_over(), f"hand-over[{path}]")
    return gone


# Tracks classified (and re-tagged) per step of ``hand_over_covered``; a slice
# of the loop is ``modland_catalog._SLICE_S``, as for a purge.
_HAND_OVER_STEP = 200


async def hand_over_covered(store, root_path: str, exclude=(), *,
                            moved: "dict[str, str] | None" = None,
                            keep_going=None, only=None,
                            owning: bool = False) -> "dict[str, str]":
    """Re-tag the tracks of LOCAL scan root ``root_path`` that another
    registered local root still covers with that root (the innermost one
    holding the track's file), so a root leaving the library takes only the
    tracks nothing else covers.  Nested roots (``/M`` and ``/M/Box/CD2`` both
    registered) both cover the inner folder; each of its tracks carries one
    tag — the innermost root's (a scan's owner rule), or another's that an
    older scan or a removal gave it.  It is also how a scan hands a root's
    tracks in a deeper root's folder over to that root
    (``scanner._release_to_inner_roots``).  Roots in ``exclude`` cover
    nothing, nor do roots no longer listed or past their undo window
    (``removals.purging``: their purge would delete what they took) — read
    again after every yield.  With ``owning`` (a scan's hand-over: the owner
    rule) no root being removed takes anything either; a removal's own
    hand-over gives to a root still in its undo window, which keeps it if
    undone.

    Works in slices of the loop, like a purge; a track whose tag changed
    meanwhile (deleted, or tagged again by a scan) is left alone.  Stops early
    once ``keep_going()`` turns false.  Returns ``{track id: the
    scan_root_hash it was given}`` — ``moved``, filled as it goes, when
    given.  ``only`` (track ids): just those of the root's tracks (the ones
    under a scan's changed paths or a clicked folder).  A network share or
    online collection hands nothing over: its track paths carry its own root,
    which no other root covers."""
    import asyncio
    import time
    from soniqboom.core.filesource import is_remote_path
    from soniqboom.core.modland_catalog import _SLICE_S
    moves: dict[str, str] = {} if moved is None else moved
    if not root_path or not root_path.startswith("/") or is_remote_path(root_path):
        return moves
    skip = {p.rstrip("/") for p in exclude} | {root_path.rstrip("/")}
    own = root_path.rstrip("/") + "/"

    def _covering() -> "tuple[list[tuple[str, str]], list[tuple[str, str]]]":
        """The roots that can take a track now, innermost first — listed and
        not being removed — and those of them above or below this root (a
        track of this root lies under it, where only those can hold it; a
        track stored elsewhere is checked against every root)."""
        try:
            from soniqboom.core import removals
            gone = {p.rstrip("/") for p in removals.purging()}
            if owning:
                gone |= {p.rstrip("/") for p in removals.registry(store)}
        except Exception:                               # noqa: BLE001 — a stand-in store
            gone = set()
        roots: list[tuple[str, str]] = []
        for sd in store.list_scan_dirs():
            p = sd.get("path") or ""
            q = p.rstrip("/")
            if not p.startswith("/") or is_remote_path(p) or q in skip or q in gone:
                continue
            roots.append((q + "/", sd.get("path_hash") or path_hash(p)))
        roots.sort(key=lambda r: len(r[0]), reverse=True)
        return roots, [r for r in roots if own.startswith(r[0]) or r[0].startswith(own)]
    roots, near = _covering()
    if not roots:
        return moves
    h = path_hash(root_path)
    ids = list(store.get_track_ids_for_scan_root(h) if only is None else only)
    n0, i = len(moves), 0
    while i < len(ids) and (keep_going is None or keep_going()):
        t0 = time.perf_counter()
        while i < len(ids):
            batch: list[tuple[str, dict]] = []
            tracks = store._tracks              # (each step: a backup import replaces it)
            for tid in ids[i:i + _HAND_OVER_STEP]:
                t = tracks.get(tid)
                if t is None or t.get("scan_root_hash") != h:
                    continue
                tp = t.get("path") or ""
                for prefix, to in (near if tp.startswith(own) else roots):
                    if tp.startswith(prefix):
                        batch.append((tid, {"scan_root_hash": to}))
                        break
            i += _HAND_OVER_STEP
            if batch:
                store.update_track_fields_batch(batch)
                for tid, upd in batch:
                    moves[tid] = upd["scan_root_hash"]
            if time.perf_counter() - t0 >= _SLICE_S:
                break
        await asyncio.sleep(0)
        roots, near = _covering()               # (a removal begun meanwhile takes nothing)
        if not roots:
            break
    if len(moves) > n0:
        _browse_roots_changed(store, {h, *moves.values()})
        log.info("%s: %d track(s) handed over to the root(s) still covering them",
                 root_path, len(moves) - n0)
    return moves


def _browse_roots_changed(store, hashes) -> None:
    """Tracks moved between these roots: drop the roots' folder-browse caches
    (a same-count swap would otherwise pass their size check), have the
    Subsonic catalogue rebuilt (its music folders are the roots; the
    ``scan_root_hash`` field alone doesn't move its sequence) and tell the
    DLNA controllers (a container per root).  A scan that only handed tracks
    over reports no change, so its post-scan passes don't tell them."""
    try:
        store._catalog_seq += 1
    except Exception:                                   # noqa: BLE001 — a stand-in store
        pass
    try:
        from soniqboom.api import fstree
        for h in hashes:
            fstree.invalidate_scan_root(h)
    except Exception:                                   # noqa: BLE001 — cosmetic
        log.debug("browse cache drop after a hand-over failed", exc_info=True)
    try:
        from soniqboom.api.dlna_upnp import notify_library_changed
        notify_library_changed()
    except Exception:                                   # noqa: BLE001 — cosmetic
        log.debug("DLNA notify after a hand-over failed", exc_info=True)


_SCAN_DIR_RESOLVE_S = 5.0


async def scan_dir_key(raw: str) -> str:
    """The scan-dir list's spelling of ``raw`` (a folder being removed or
    renamed): the list holds resolved paths already, so a listed path — as
    spelled, or once made absolute — is found without touching the disk (a
    realpath on a stalled mount blocks).  Otherwise it is resolved off the
    loop, waiting at most ``_SCAN_DIR_RESOLVE_S``; remote URLs pass through."""
    import asyncio
    import os
    from pathlib import Path
    from soniqboom.core.filesource import is_remote_path
    if is_remote_path(raw):
        return raw
    listed = {sd.get("path") for sd in get_store().list_scan_dirs()}
    norm = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
    for p in (raw, norm):
        if p in listed:
            return p
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(lambda: str(Path(norm).resolve())), _SCAN_DIR_RESOLVE_S)
    except (asyncio.TimeoutError, OSError, RuntimeError):
        return norm


async def set_scan_dir_status(path: str, status: str) -> bool:
    return get_store().set_scan_dir_status(path, status)


# ── Scan-dir availability probe ──────────────────────────────────────────────
# A registered root can go temporarily unreachable — an SMB/FTP share drops, or
# a locally-mounted drive (presented at /Volumes/… or /mnt/…) is ejected or
# stalls.  We must NEVER treat that as "the files were deleted" (the scanner's
# stale-cleanup already refuses to prune a zero-listing / errored root); instead
# we flag the root ``unavailable`` so the UI can show it greyed rather than
# silently serving an empty or half-missing folder.
import asyncio as _asyncio
import time as _time
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor

_AVAIL_PROBE_TIMEOUT = 4.0        # seconds — a mount stalled past this is "unavailable"
_AVAIL_CACHE_TTL = 10.0           # re-probe at most this often (UI polls /dirs)
_avail_last_probe = 0.0
_avail_lock = _asyncio.Lock()
# Dedicated, bounded pool for the (potentially stalling) is_dir() probes.  A hung
# mount leaves its worker blocked until the OS returns, so we isolate these from
# the shared default executor that the AOF writer, snapshot writer, art cache,
# and streaming run on — a wedged mount can't starve persistence/playback.
_probe_executor = _ThreadPoolExecutor(max_workers=8, thread_name_prefix="availprobe")
# A LOCAL root's probe runs on a thread of its own (a daemon: a probe stuck on
# a hung mount never holds up a shutdown), one per root at a time — the next
# check of a root whose probe still runs waits on that one instead of starting
# another.  So any number of hung mounts hold one thread each and never delay
# another root's probe.  A root is unavailable once its probe has been stuck
# for ``_AVAIL_STALLED_S`` (two probe timeouts — one slow answer is not
# enough).  (``_probe_executor`` stays for callers that bound other work.)
_AVAIL_STALLED_S = 2 * _AVAIL_PROBE_TIMEOUT
_AVAIL_QUEUE_WAIT = 2.0
_local_probes: dict = {}


class _LocalProbe:
    """One run of ``_local_root_state`` on its own daemon thread; ``t0`` is
    when it actually started."""

    def __init__(self, loop, path: str):
        import threading as _threading
        self.loop = loop
        self.started = _asyncio.Event()
        self.t0 = 0.0
        self.fut = loop.create_future()

        def _begin():
            self.t0 = _time.monotonic()
            self.started.set()

        def _done(result=None, exc=None):
            if self.fut.done():
                return
            if exc is not None:
                self.fut.set_exception(exc)
            else:
                self.fut.set_result(result)

        def _run():
            try:
                loop.call_soon_threadsafe(_begin)
                res = _local_root_state(path)
            except BaseException as exc:                # noqa: BLE001
                try:
                    loop.call_soon_threadsafe(_done, None, exc)
                except RuntimeError:                    # (its loop is gone)
                    pass
                return
            try:
                loop.call_soon_threadsafe(_done, res, None)
            except RuntimeError:
                pass

        _threading.Thread(target=_run, name="availprobe", daemon=True).start()


def _local_root_state(path: str) -> str:
    """``"ok"`` (a directory with something in it), ``"empty"`` (a directory
    with nothing in it — what an unplugged drive's mount point, or a
    container's bind mount of one, leaves behind) or ``"missing"``."""
    import os as _os
    try:
        with _os.scandir(path) as it:
            return "ok" if next(it, None) is not None else "empty"
    except NotADirectoryError:
        return "missing"
    except OSError:
        return "missing"


async def _probe_local_root(path: str) -> "bool | None":
    """Is local root ``path`` there?  True / False, or None when this check
    can't tell yet (its probe is slow but not yet ``_AVAIL_STALLED_S`` stuck,
    or the pool is busy).  An EMPTY root counts as gone while the library has
    tracks under it."""
    loop = _asyncio.get_running_loop()
    ent = _local_probes.get(path)
    if ent is None or ent.fut.done() or ent.loop is not loop:
        ent = _LocalProbe(loop, path)
        _local_probes[path] = ent
    if not ent.started.is_set():
        try:
            await _asyncio.wait_for(ent.started.wait(), timeout=_AVAIL_QUEUE_WAIT)
        except _asyncio.TimeoutError:
            return None
    state = None
    age = _time.monotonic() - ent.t0
    if age < _AVAIL_PROBE_TIMEOUT:
        try:
            state = await _asyncio.wait_for(_asyncio.shield(ent.fut),
                                            timeout=_AVAIL_PROBE_TIMEOUT - age)
        except _asyncio.TimeoutError:
            state = None
        except Exception:
            state = "missing"
    elif ent.fut.done():
        try:
            state = ent.fut.result()
        except Exception:
            state = "missing"
    if state is None:                                   # still running
        return False if _time.monotonic() - ent.t0 >= _AVAIL_STALLED_S else None
    if state == "empty":
        try:
            return not get_store().get_track_ids_for_scan_root(path_hash(path))
        except Exception:
            return True
    return state == "ok"

def _is_remote_root(path: str) -> bool:
    # The shared scheme set (SMB / FTP / WebDAV http(s)://): without WebDAV, a
    # connected DAV share would fall into the LOCAL branch and
    # Path("http://…").is_dir() would always be False → falsely "unavailable".
    from soniqboom.core.filesource import is_remote_path
    return is_remote_path(path)


async def _probe_scan_dir(sd: dict) -> "tuple[str, bool | None]":
    """Return ``(path, reachable)`` for one scan dir, bounded so a hung mount
    can never block the caller; ``reachable`` is None when a local root's
    check can't tell yet (``_probe_local_root``) — leave its status as is."""
    path = sd.get("path", "")
    if not path:
        return path, False
    if _is_remote_root(path):
        # Remote: reachable iff its FileSource is currently registered.  Sources
        # are registered under the scan-root URL (which IS ``path``), never the
        # ``network_share_id`` slug — keying by the slug would report every
        # connected share as unavailable.  A hard disconnect removes the source;
        # transient blips keep it (it auto-reconnects) so we don't flap on loss.
        try:
            from soniqboom.core.filesource import get_source
            return path, get_source(path) is not None
        except Exception:
            log.warning("Availability probe failed for remote root %s", path, exc_info=True)
            return path, False
    # Local (including a network drive mounted into the local namespace): a
    # stalled mount can block, so the probe runs on the dedicated pool, bounded.
    try:
        return path, await _probe_local_root(path)
    except Exception:
        log.warning("Availability probe failed for local root %s", path, exc_info=True)
        return path, None


async def refresh_scan_dir_availability(force: bool = False) -> list[dict]:
    """Probe every registered scan dir's reachability and update its ``status``
    to 'ok'/'unavailable' (only writing on an actual change).  Cached for a few
    seconds so rapid UI polls don't re-stat a slow mount every time.  Returns
    the fresh scan-dir list.

    A NETWORK root is only ever marked unavailable here (no connected
    source); marking it reachable again belongs to whoever watches the share
    itself — its connect, the share health monitor, a catalogue's own offline
    hold — since a registered source says nothing about whether the share
    answers (a share the monitor found down kept its source and was flipped
    back to 'ok' by every folder-tree refresh)."""
    global _avail_last_probe
    store = get_store()
    now = _time.monotonic()
    if not force and (now - _avail_last_probe) < _AVAIL_CACHE_TTL:
        return store.list_scan_dirs()
    async with _avail_lock:
        # Re-check under the lock — another request may have just probed.
        now = _time.monotonic()
        if not force and (now - _avail_last_probe) < _AVAIL_CACHE_TTL:
            return store.list_scan_dirs()
        dirs = store.list_scan_dirs()
        results = await _asyncio.gather(*[_probe_scan_dir(sd) for sd in dirs])
        reachable = dict(results)
        for sd in dirs:
            p = sd.get("path", "")
            if p in reachable and reachable[p] is None:
                continue                    # (can't tell yet: as is)
            want = "ok" if reachable.get(p) else "unavailable"
            if want == "ok" and _is_remote_root(p):
                continue                    # (see the docstring)
            if store.set_scan_dir_status(p, want):
                log.info("Scan dir %s is now %s", p, want)
        _avail_last_probe = _time.monotonic()
        return store.list_scan_dirs()


async def refresh_local_root_availability() -> int:
    """Re-probe the LOCAL scan roots only (an ejected drive or a dropped
    mount has no event of its own — ``core.availability`` calls this every
    30 s).  Bounded like ``refresh_scan_dir_availability``; returns how many
    roots changed status."""
    store = get_store()
    dirs = [sd for sd in store.list_scan_dirs()
            if sd.get("path") and not _is_remote_root(sd["path"])]
    if not dirs:
        return 0
    results = await _asyncio.gather(*[_probe_scan_dir(sd) for sd in dirs])
    roots = {sd["path"] for sd in dirs}
    for gone in [p for p, ent in _local_probes.items() if p not in roots and ent.fut.done()]:
        _local_probes.pop(gone, None)       # (a root removed since)
    changed = 0
    for p, ok in results:
        if ok is None:
            continue                        # (can't tell yet: as is)
        want = "ok" if ok else "unavailable"
        if store.set_scan_dir_status(p, want):
            changed += 1
            log.info("Scan dir %s is now %s", p, want)
    return changed


async def delete_tracks_by_scan_root(root_path: str, stop=None, moved=None) -> int:
    """Delete every track of a scan root that no other registered root (not
    being removed) covers, plus its cached art.  The tracks another root
    covers (nested roots) are handed over to it first (``hand_over_covered``;
    if that fails, nothing is deleted; ``moved`` collects what was handed
    over), and again whenever a root comes or goes, or a removal ends or is
    undone, during the purge; a track is deleted only while it is still
    tagged with this root in the library as it is now (a scan meanwhile may
    have tagged it with a root added since; a backup import replaces the
    library).  Deletes in slices (a root of tens of thousands of tracks would
    otherwise hold the loop for seconds), with the sorted lists rebuilt when
    the batch section ends.  Stops — handing over too — when the root is added
    again meanwhile — ``stop()`` says so (default: the root is listed again):
    its new scan keeps what is left."""
    import asyncio
    import time
    from soniqboom.core import removals, scanner
    from soniqboom.core.modland_catalog import _DELETE_STEP, _SLICE_S
    h = path_hash(root_path)
    store = get_store()
    if stop is None:
        stop = lambda: root_path in store._scan_dirs            # noqa: E731

    def _roots_now() -> tuple:
        return frozenset(store._scan_dirs), frozenset(removals.registry(store))

    async def _hand_over() -> None:
        # (a root still in its undo window takes what it covers — undone, it
        #  keeps it; a removal begun after this one's wait for its neighbours
        #  must not lose those tracks — a root past its window takes nothing)
        await hand_over_covered(store, root_path, moved=moved, keep_going=lambda: not stop())
    listed = _roots_now()                       # (before the hand-over: a root added
    await _hand_over()                          #  while it runs is caught below)
    ids = list(store.get_track_ids_for_scan_root(h))
    if not ids:
        return 0
    if not stop():
        # (the rows with user data are kept aside: the same files added again
        #  under another address of the share take it over —
        #  ``scanner._rerooted_moves``)
        try:
            scanner.remember_removed_root(store, root_path, ids)
        except Exception:                       # noqa: BLE001 — never stops the purge
            log.warning("The removed tracks' user data could not be remembered for %s",
                        root_path, exc_info=True)
    gone: list[str] = []                        # (the ids deleted: their art goes too)
    deleted, i = 0, 0
    store.enter_batch_mode()
    try:
        while i < len(ids) and not stop():
            if _roots_now() != listed:
                listed = _roots_now()           # (a root came or went, or a removal ended)
                await _hand_over()
                continue
            t0 = time.perf_counter()
            while True:                         # (at least one step a slice)
                tracks = store._tracks          # (each step: a backup import replaces it)
                part = [tid for tid in ids[i:i + _DELETE_STEP]
                        if (tracks.get(tid) or {}).get("scan_root_hash") == h]
                i += _DELETE_STEP
                if part:
                    deleted += store.delete_track_ids(part)
                    gone.extend(part)
                if i >= len(ids) or time.perf_counter() - t0 >= _SLICE_S:
                    break
            await asyncio.sleep(0)
    finally:
        await asyncio.shield(scanner._async_exit_batch_mode(store))
        await _drop_art(gone, deleted)
    return deleted


# ── Config helpers ───────────────────────────────────────────────────────────

async def set_config(key: str, value) -> None:
    get_store().set_config(key, value)


async def get_config(key: str, default=None):
    return get_store().get_config(key, default)


async def folder_dedup_enabled() -> bool:
    """Effective value of Settings → "Hide duplicates when browsing folders".

    Default ON.  A stored ``dedup_folders`` only counts once ``dedup_folders_set``
    marks it as saved by a version in which the checkbox works: before that the
    web UI forced dedup on for every plain folder and the settings form re-posted
    an unchecked box on each save, so a stored ``False`` reflects no one's choice —
    honouring it would make duplicates appear in folders after an upgrade.
    """
    store = get_store()
    if not store.get_config("dedup_folders_set", False):
        return True
    return bool(store.get_config("dedup_folders", True))
