# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The rows of the Home page (``GET /api/home`` — ``api/home.py`` serves,
caches and assembles them).

Two parts, each built on the event loop from the in-RAM store in bounded
steps:

* **the library part** (``library_steps`` / ``build_library``) — what every account with the
  same library view (scope, "Hide duplicates", the availability settings'
  Hide, library access) is shown alike: the scope counts, the platform
  shuffle stations ("C64 Radio" …), the "On this day" party tunes, the two
  "added" shelves, the Start-here candidates and the compo-winners set;
* **the user part** (``build_user``) — the account's own: Continue (from its
  listening history), its favourite stations, Rediscover's per-account
  tiles, Most played, Top rated, the Start-here row's inclusion and tiles,
  the radio row's own stations (Library Radio, Deep cuts — ``core/radio``
  ``station_list``).

The first start's step-3 tunes (``first_run_reply`` — ``GET
/api/home/first-run``) are no part of the Home reply: asked for only while
an administrator's first-start steps are open, never kept.

Whether "Add your music" is offered is decided in ``reply`` from the scan
roots (``own_folders``), not from the visible count: a library whose every
music folder is offline while "Tracks on unavailable drives: Hide" is on
says so instead (notice ``folders_offline``).

``reply`` puts both into the reply (``GET /api/home``'s documented shape:
``rows_of`` orders the rows, ``materialize`` makes their track rows).  The parts hold ids and descriptors; the track rows are made from the
store for each reply, so a row never carries stale fields.

**Index data only.**  Nothing here opens, streams, expands or probes a
track's file — no ``catalogue.permit_play``, no stream, no
``catalogue_read_for_info``, no package ``expand``: an online-collection
tune's card is built from the collection's index alone (covers go through
``/api/art/{id}/sm.jpg``, which draws one for a catalogue tune).
``catalogue.is_cached`` (an in-memory look at the remote cache's index) is
the one catalogue call, for the Start-here candidates.

**Warming.**  While the search indexes a start defers are still being built
(``store._sx_todo``) every builder that reads one is skipped — the station
mixes (``_tag_chip``), Rediscover (``_tag_place``, the party sets, the
composer identities), the Start-here candidates and its winners tile — so a
request never calls ``_sx_ensure`` (which would finish the build on the loop
at once).  ``Ctx.warming`` says so; the caller memoises nothing then."""
from __future__ import annotations

import bisect
import datetime
import functools
import heapq
import itertools
import operator
import random
import time
from collections import Counter

from soniqboom.core import availability, catalogue, view_scope

# Items per shelf (``n``).
N_DEFAULT = 12
N_MIN, N_MAX = 6, 24
CONTINUE_MAX = 8                 # Continue's cards
HISTORY_SCAN = 200               # history entries Continue reads
START_PLAYS = 20                 # Start here is shown below this many plays
MIX_MIN = 25                     # a station mix needs this many tunes
MIX_MAX = 6
STREAMS_MAX = 6
ADDED_EXAMINE = 20_000           # rows an "added" shelf groups at most
TAIL_WALK = 20_000               # newest entries looked through before ranking a set
FORGOTTEN_DAYS = 180
TILE_IDS_MAX = 200               # ids a Rediscover tile plays
MORE_BY_SCAN = 2_000             # most played tunes *More by* scores composers over
CANDIDATES = 3                   # Start-here candidates per tile
CANDIDATE_SCAN = 256             # tracks looked at per candidate tier
CACHED_PROBES = 64               # ``catalogue.is_cached`` looks per tile
WINDOWS = (7, 30, 90, 365)       # the "added" links' windows (days)
DAY = 86400

# The platform shuffle stations: ``(key, chip keys)``; ``key`` is the
# ``chip:`` text of the station's query (without the scope) and what the
# client names it by ("C64 Radio" …).
MIX_GROUPS: tuple = (
    ("chip:sid", ("sid",)),
    ("chip:paula", ("paula",)),
    ("chip:spc700,2a03,gameboy,huc6280,ym2612",
     ("spc700", "2a03", "gameboy", "huc6280", "ym2612")),
    ("chip:ym2149", ("ym2149",)),
    ("chip:ay", ("ay",)),
    ("chip:opl", ("opl",)),
    ("chip:pokey", ("pokey",)),
)

# Start-here formats (``_tag_format`` keys, lower case).
SID_FORMATS = ("sid", "psid", "rsid")
MODULE_FORMATS = ("protracker", "fasttracker 2", "screamtracker 3", "impulse tracker",
                  "multitracker")
# Named classics a Start-here tile may offer from a collection's index when no
# own or cached tune is there (decision D15): (artist spellings, title or
# file stem spellings).
CLASSICS = {
    "sid": ((("rob hubbard", "hubbard rob", "hubbard_rob"),
             ("monty on the run", "monty_on_the_run")),
            (("rob hubbard", "hubbard rob", "hubbard_rob"), ("commando",)),
            (("martin galway", "galway martin", "galway_martin"), ("wizball",)),
            (("ben daglish", "daglish ben", "daglish_ben"),
             ("the last ninja", "last ninja", "last_ninja"))),
    "module": ((("captain",), ("space debris", "space_debris")),
               (("jester",), ("stardust memories", "stardust_memories")),
               (("purple motion",), ("second reality", "second_reality")),
               (("lizardking", "lizard king"), ("doskpop",))),
}

# The first start's tune families (step 2's chips → step 3's tune):
# ``(family, chip keys, _tag_format keys, CLASSICS kind or None)``.
FIRST_RUN_FAMILIES: tuple = (
    ("c64", ("sid",), (), "sid"),
    ("amiga", ("paula",), (), "module"),
    ("consoles", ("spc700", "2a03", "gameboy", "huc6280", "ym2612", "sn76489"), (), None),
    ("pc", ("opl",), ("screamtracker 3", "impulse tracker", "fasttracker 2"), "module"),
)
FIRST_RUN_TUNES = 3              # candidates per family (the client keeps the first it can show)

# Rows in display order; the ones listening or rating can fill (``empty``).
ROW_ORDER = ("continue", "start", "radio", "rediscover", "added_mine", "new_online",
             "most_played", "top_rated")
FILLABLE = ("continue", "rediscover", "most_played", "top_rated")
# The shelves ``n`` caps: each builder reads one card past ``n`` and ``reply``
# cuts it off again, so the row can say ``"has_more": true`` (a "See all"
# card) only when its view really holds more than the shelf shows.
N_ROWS = ("added_mine", "new_online", "most_played", "top_rated")


def clamp_n(n) -> int:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return N_DEFAULT
    return max(N_MIN, min(N_MAX, n))


def folder_of(path) -> str:
    """The folder a track lives in, as the folder views address it: a local
    path's parent; a share / collection track (``<root>:/<rel>``) as
    ``<root>/<rel dir>`` (the root itself for a file at its top); an archive
    member's archive's folder (the ``::`` tail is taken off first)."""
    from soniqboom.core import filesource
    s = filesource.member_container(path)
    if filesource.is_remote_path(s):
        start = s.find("://")
        i = s.find(":/", start + 3 if start >= 0 else 0)
        if i >= 0:
            root, rel = s[:i], s[i + 2:].strip("/")
            d = rel.rsplit("/", 1)[0] if "/" in rel else ""
            return f"{root}/{d}" if d else root
    return s.rsplit("/", 1)[0] if "/" in s else s


def _added(t) -> float:
    a = t.get("added_at") if t else None
    return a if isinstance(a, (int, float)) and a == a and a > 0 else 0


class Ctx:
    """What every builder of one request reads: the store, the scope and its
    ids (``S``), the ids the lists leave out (``inv``), the day."""

    def __init__(self, store, scope: str, n: int, month: int, day: int,
                 now: float | None = None) -> None:
        self.store = store
        self.tracks = store._tracks
        self.scope = scope
        self.n = n
        self.month, self.day = month, day
        self.now = time.time() if now is None else now
        self.warming = store._sx_todo is not None
        self.memo: dict = {}                 # (what one request's builders share)

    # (read on first use: a reply served from the memos needs none of them)
    @functools.cached_property
    def dedup(self) -> bool:
        return view_scope.dedup_on(self.store)

    @functools.cached_property
    def inv(self):
        return view_scope.invisible(self.store)

    @functools.cached_property
    def S(self):
        return view_scope.ids(self.store, self.scope)

    @functools.cached_property
    def _unplayable(self):
        return availability.unplayable(self.store)

    @property
    def day_key(self) -> str:
        return f"{self.month:02d}-{self.day:02d}"

    def shown(self, ids, scoped: bool = True) -> set:
        """``ids`` (a set) in the scope (``scoped``) less what the lists leave
        out — a new set."""
        if not ids:
            return set()
        out = ids & self.S if scoped and self.S is not None else set(ids)
        if self.inv and out:
            out -= self.inv
        return out

    def shown_view(self, ids) -> set:
        """``ids`` less what the lists leave out, unscoped — ``ids`` itself
        when nothing is left out: read only."""
        if not ids:
            return set()
        return ids - self.inv if self.inv else ids

    def playable(self, tid: str) -> bool:
        return not (self._unplayable and tid in self._unplayable)


# ══════════════════════════════════════════════════════════════════════════
#  LIBRARY PART
# ══════════════════════════════════════════════════════════════════════════

def scopes(store, inv) -> dict[str, int]:
    return view_scope.counts(store, inv, inv_given=True)


_SECOND = operator.itemgetter(1)


def _week(ctx: Ctx) -> tuple[set, bool, int]:
    """The tracks added in the last 7 days, all scopes, as
    ``(ids, complement, n)``: the window's side of ``_sorted_added_at`` when
    it is the smaller one, else the older side (``complement``: the week is
    every track but those — a first index load makes most of the library
    this week's); ``n`` how many tracks the week holds.  Built once per
    request, read in C (no pass in Python over the list)."""
    hit = ctx.memo.get("week")
    if hit is None:
        lst = ctx.store._sorted_added_at
        i = bisect.bisect_left(lst, (ctx.now - 7 * DAY,))
        if len(lst) - i <= i:
            hit = (set(map(_SECOND, lst[i:])), False, len(lst) - i)
        else:
            hit = (set(map(_SECOND, lst[:i])), True, len(lst) - i)
        ctx.memo["week"] = hit
    return hit


def _n_week(ctx: Ctx, T) -> int:
    """How many of the set ``T`` (None: every track) were added this week."""
    side, comp, n = _week(ctx)
    if T is None:
        return n
    k = len(side & T)
    return len(T) - k if comp else k


def n_week_shown(ctx: Ctx, T) -> int:
    """How many of ``T`` (None: every track) were added this week and are
    shown by the lists (``ctx.inv`` left out)."""
    n = _n_week(ctx, T)
    if n and ctx.inv:
        n -= _n_week(ctx, ctx.inv if T is None else (ctx.inv & T))
    return n


def added_week(ctx: Ctx) -> int:
    """Tracks of the scope added in the last 7 days that the lists show."""
    return n_week_shown(ctx, ctx.S)


def mixes(ctx: Ctx) -> list[dict]:
    """The platform shuffle stations: ``mix`` items of every group with at
    least ``MIX_MIN`` tunes the scope's lists show, largest first."""
    store = ctx.store
    out = []
    for key, chips in MIX_GROUPS:
        ids: set = set()
        for c in chips:
            s = store._tag_chip.get(c)
            if s:
                ids |= s
        vis = ctx.shown(ids)
        if len(vis) < MIX_MIN:
            continue
        out.append({"k": "mix", "key": key, "q": view_scope.with_scope(key, ctx.scope),
                    "total": len(vis), "names": _top_names(ctx, vis)})
    out.sort(key=lambda m: -m["total"])
    return out[:MIX_MAX]


def _top_names(ctx: Ctx, ids, k: int = 3, sample: int = 2000) -> list[str]:
    """The ``k`` composers holding most of ``ids`` — counted over at most
    ``sample`` of them (a bound: a station of 60,000 tunes costs the same)."""
    from soniqboom.core.composers import is_placeholder
    tracks = ctx.tracks
    cnt: Counter = Counter()
    spell: dict = {}
    for tid in itertools.islice(ids, sample):
        t = tracks.get(tid)
        if not t:
            continue
        name = (t.get("composer") or t.get("artist") or "").strip()
        if not name or is_placeholder(name):
            continue
        key = name.casefold()
        cnt[key] += 1
        spell.setdefault(key, name)
    return [spell[key] for key, _n in cnt.most_common(k)]


_PARTIES_MEMO: dict = {"key": None, "rows": [], "cal": None}


def on_this_day(ctx: Ctx) -> dict | None:
    """The tunes of the parties held on this month and day in past years
    (the Demozoo index's dates) that the scope's lists show:
    ``{"ids", "names", "date"}`` — ordered per account later."""
    from soniqboom.core import demozoo, scene_discovery as sd
    from soniqboom.core.store import _facet_key
    cal = demozoo.party_calendar()
    if not cal:
        return None
    today = datetime.date.fromtimestamp(ctx.now)
    key = (id(cal), ctx.month, ctx.day, today.year)
    if _PARTIES_MEMO["key"] != key:
        _PARTIES_MEMO.update(key=key, cal=cal,       # (``cal`` kept: its id stays its own)
                             rows=sd.parties_on(cal, ctx.month, ctx.day, today))
    sets = ctx.store._facet_sets("party")
    ids: set = set()
    names: list[str] = []
    for p in _PARTIES_MEMO["rows"]:
        hit = sets.get(_facet_key(p["name"]))
        if not hit:
            continue
        mine = ctx.shown(hit[1])
        if mine:
            ids |= mine
            if hit[0] not in names:
                names.append(hit[0])
    if not ids:
        return None
    return {"ids": frozenset(ids), "names": names[:3], "date": ctx.day_key}


def _newest(ctx: Ctx, vis: set, cap: int):
    """``vis`` (a set) newest first (``added_at``, then id), at most ``cap``
    of them.  From the tail of ``_sorted_added_at`` (a walk in C) when
    ``vis`` is most of the library — the walk passes at most the rest of the
    library —, else from the last ``TAIL_WALK`` entries when those hold
    enough of ``vis`` (its tracks were added lately), else ranked from
    ``vis`` itself (a cost of ``len(vis)``)."""
    lst = ctx.store._sorted_added_at
    if not vis:
        return []
    if len(vis) * 2 >= len(lst):
        return list(itertools.islice(filter(vis.__contains__, map(_SECOND, reversed(lst))), cap))
    got = list(itertools.islice(filter(vis.__contains__, map(
        _SECOND, itertools.islice(reversed(lst), TAIL_WALK))), cap))
    if len(got) >= cap or len(got) >= len(vis):
        return got
    tracks = ctx.tracks
    # (the cutoff from the values alone — read in C —, then the pairs above
    # it: ~3× faster than ranking (added, id) pairs of every track; a value
    # that isn't a positive number takes the plain way)
    ids = list(vis)
    try:
        vals = list(map(dict.get, map(tracks.__getitem__, ids),
                             itertools.repeat("added_at", len(ids))))
        top = heapq.nlargest(cap, vals)
        cut = top[-1] if top else 0
        if not (isinstance(cut, (int, float)) and cut > 0):
            raise TypeError
    except (TypeError, KeyError):
        rows = [(_added(tracks.get(tid)), tid) for tid in vis]
        return [tid for _a, tid in heapq.nlargest(cap, rows)]
    sel = [(v, tid) for v, tid in zip(vals, ids) if v >= cut]
    sel.sort(reverse=True)
    return [tid for _v, tid in sel[:cap]]


def _album_key(t) -> tuple | None:
    album = (t.get("album") or "").strip()
    if not album:
        return None
    by = (t.get("album_artist") or "").strip() or (t.get("artist") or "").strip()
    return ("a", album.casefold(), by.casefold())


def album_item(ctx: Ctx, t: dict, tid: str, scoped: bool) -> dict:
    album = (t.get("album") or "").strip()
    aa = (t.get("album_artist") or "").strip()
    artist = "" if aa else (t.get("artist") or "").strip()
    store = ctx.store
    tids = store._tag_album.get(album.lower()) or set()
    by = store._tag_album_artist.get(aa.lower()) if aa else (
        store._tag_artist.get(artist.lower()) if artist else None)
    members = (tids & by) if by else tids
    return {"k": "album", "album": album, "album_artist": aa, "artist": artist,
            "count": len(ctx.shown(members, scoped)), "track_id": tid,
            "format": t.get("format") or ""}


def folder_item(ctx: Ctx, t: dict, tid: str, scoped: bool) -> dict:
    store = ctx.store
    path = folder_of(t.get("path") or "")
    name = path.rstrip("/").rsplit("/", 1)[-1] or path
    dh, rh = t.get("dir_hash"), t.get("scan_root_hash")
    tids = store._tag_dir_hash.get(dh) if dh else None
    if tids and rh:
        root = store._tag_scan_root_hash.get(rh)
        tids = (tids & root) if root else tids
    count = len(ctx.shown(tids, scoped)) if tids else 1
    return {"k": "folder", "path": path, "name": name, "count": max(1, count),
            "track_id": tid}


def _window_more(ctx: Ctx, oldest: float, source_q: str) -> dict | None:
    """The search link of an "added" shelf: the smallest of ``WINDOWS`` that
    holds the shelf's oldest card (None: older than the last window)."""
    age = ctx.now - oldest
    for w in WINDOWS:
        if age <= w * DAY:
            return {"view": "search", "q": f"{source_q} added:<{w}d"}
    return None


_OWN_NEWEST: dict = {"key": None, "keep": None, "lists": {}}


def added_mine(ctx: Ctx) -> dict | None:
    """Recently added to your folders: the newest albums / folders of the
    account's own music (scopes ``mine`` and ``all`` only) — None where the
    row can't apply."""
    if ctx.scope == "online":
        return None
    own = view_scope.ids(ctx.store, "mine")
    vis = ctx.shown_view(own)
    if not vis:
        return None
    tracks = ctx.tracks
    # (the ranking is the same for *My music* and *Everything* and any n:
    # kept for the set it ranks — ``own`` and ``inv`` are memoised sets)
    nkey = (id(ctx.store), ctx.store._browse_seq, id(own), id(ctx.inv))
    if _OWN_NEWEST["key"] != nkey:
        _OWN_NEWEST.update(key=nkey, keep=(own, ctx.inv), lists={})
    lists = _OWN_NEWEST["lists"]

    def newest(cap):
        hit = lists.get(cap)
        if hit is None:
            hit = lists[cap] = _newest(ctx, vis, cap)
        return hit
    groups: dict = {}
    items: list[dict] = []
    oldest = None
    for cap in (min(len(vis), 500), min(len(vis), ADDED_EXAMINE)):
        groups.clear()
        items = []
        oldest = None
        for tid in newest(cap):
            t = tracks.get(tid)
            if not t:
                continue
            key = _album_key(t) or ("f", folder_of(t.get("path") or ""))
            if key in groups:
                continue
            groups[key] = tid
            items.append(album_item(ctx, t, tid, False) if key[0] == "a"
                         else folder_item(ctx, t, tid, False))
            if len(items) <= ctx.n:          # (the probe card past n: not in the link)
                a = _added(t)
                oldest = a if oldest is None else min(oldest, a)
            if len(items) > ctx.n:
                break
        if len(items) > ctx.n or cap >= len(vis):
            break
    if not items:
        return None
    return {"items": items, "more": _window_more(ctx, oldest or 0, "source:local,share")}


def new_online(ctx: Ctx) -> dict | None:
    """New in the online collections: the newest collection tunes the lists
    show (scopes ``online`` and ``all``), and the collection with the most
    additions in the last 7 days (``hint``).  None where it can't apply."""
    if ctx.scope == "mine":
        return None
    coll = view_scope.ids(ctx.store, "online")
    vis = ctx.shown_view(coll)
    if not vis:
        return None
    tids = _newest(ctx, vis, ctx.n + 1)      # (one past n: N_ROWS)
    tracks = ctx.tracks
    items = []
    oldest = None
    for tid in tids:
        t = tracks.get(tid)
        if not t:
            continue
        root = catalogue.root_of(t.get("path"))
        items.append({"k": "track", "tid": tid,
                      "badge": catalogue.key_of(root) if root else None, "note": None})
        if len(items) <= ctx.n:
            a = _added(t)
            oldest = a if oldest is None else min(oldest, a)
    if not items:
        return None
    out = {"items": items, "more": _window_more(ctx, oldest or 0, "source:collection")}
    hint = _week_hint(ctx)
    if hint:
        out["hint"] = hint
    return out


def _week_hint(ctx: Ctx) -> dict | None:
    """The collection with the most additions of the last 7 days the lists
    show: ``{"collection": label, "count", "days": 7}`` (None: none)."""
    from soniqboom.core.data import path_hash
    best = None
    by_root = ctx.store._tag_scan_root_hash
    for r in catalogue.roots():
        ids = by_root.get(path_hash(r["root"]))
        n = n_week_shown(ctx, ids) if ids else 0
        if n and (best is None or n > best[0]):
            best = (n, r["label"])
    if best is None:
        return None
    return {"collection": best[1], "count": best[0], "days": 7}


def _format_sets(store, keys) -> list:
    """The ``_tag_format`` sets of ``keys`` (live index sets: read only)."""
    return [x for x in (store._tag_format.get(k) for k in keys) if x]


def _fmt_sid_keys(store) -> list:
    return [k for k in store._tag_format
            if isinstance(k, str) and k.split("/")[0].strip() in SID_FORMATS]


def _usable(ctx: Ctx, t: dict, tid: str, module: bool) -> bool:
    if not ctx.playable(tid):
        return False
    d = t.get("duration")
    if isinstance(d, (int, float)) and 0 < d < 30:
        return False                                  # (a jingle)
    if module:
        g = t.get("genre") if isinstance(t.get("genre"), list) else []
        if "Amiga" in g and "Module" in g:
            return False                              # (uade's: no voices, no pattern)
    return True


def _pick(ctx: Ctx, ids, module: bool, k: int, test=None) -> list[str]:
    tracks = ctx.tracks
    got = []
    for tid in itertools.islice(ids, CANDIDATE_SCAN):
        t = tracks.get(tid)
        if t and _usable(ctx, t, tid, module) and (test is None or test(t)):
            got.append(tid)
    return sorted(got)[:k]


def _classics(ctx: Ctx, ok, kind: str, k: int) -> list[str]:
    """Up to ``k`` named classics (``CLASSICS[kind]``) whose ids pass ``ok``."""
    store = ctx.store
    out = []
    for artists, titles in CLASSICS[kind]:
        cand: set = set()
        for a in artists:
            s = store._tag_artist.get(a)
            if s:
                cand |= s
        for tid in sorted(t for t in cand if ok(t)):
            t = ctx.tracks.get(tid)
            if not t or not _usable(ctx, t, tid, kind == "module"):
                continue
            title = (t.get("title") or "").strip().casefold()
            stem = (t.get("path") or "").rsplit("/", 1)[-1].rsplit(".", 1)[0].casefold()
            if title in titles or stem in titles:
                out.append(tid)
                break
        if len(out) >= k:
            break
    return out


def _candidates(ctx: Ctx, fmt_sets: list, kind: str, k: int = CANDIDATES) -> list[str]:
    """Start-here candidates of one kind (``fmt_sets``: its formats' index
    sets): own files first, then collection tunes already in the cache, then
    one named classic of the collections' index (``CLASSICS``) — each tier
    as the scope allows.  No set as big as a collection is built: the
    collection tiers look at the index sets lazily."""
    module = kind == "module"
    out: list[str] = []
    store = ctx.store
    inv = ctx.inv
    if ctx.scope != "online":
        mine = view_scope.ids(store, "mine")
        own: set = set()
        for fs in fmt_sets:
            own |= fs & mine
        if inv and own:
            own -= inv
        out += _pick(ctx, own, module, k)
    if len(out) < k and ctx.scope != "mine":
        online = view_scope.ids(store, "online")

        def ok(tid) -> bool:
            return tid in online and not (inv and tid in inv)
        coll = (tid for fs in fmt_sets for tid in fs if ok(tid))
        probes = itertools.islice(sorted(itertools.islice(coll, CANDIDATE_SCAN * 4)),
                                  CACHED_PROBES)
        cached = [tid for tid in probes
                  if catalogue.is_cached(ctx.tracks.get(tid, {}).get("path"))]
        out += [t for t in _pick(ctx, cached, module, k - len(out)) if t not in out]
        if len(out) < k:
            # (decision D15: one named classic at most — its play is a file
            # request at the click; no "any collection tune" tier)
            def ok_kind(tid) -> bool:
                return ok(tid) and any(tid in fs for fs in fmt_sets)
            out += [t for t in _classics(ctx, ok_kind, kind, 1) if t not in out]
    return out[:k]


def start_candidates(ctx: Ctx) -> dict:
    """``{"piano": [ids], "voices": [ids], "pattern": [ids]}`` — the
    tunes the Start-here tiles may play (the client keeps the first its own
    rule offers the tab for)."""
    store = ctx.store
    sids = _format_sets(store, _fmt_sid_keys(store))
    mods = _format_sets(store, MODULE_FORMATS)
    # (each tier takes a sorted prefix: Piano's list is the first
    # ``CANDIDATES`` of this one; Voices starts at another SID tune than
    # Piano's first where there is one)
    voices = _candidates(ctx, sids, "sid", CANDIDATES + 1)
    piano = voices[:CANDIDATES]
    if len(voices) > 1:
        voices = voices[1:] + voices[:1]
    return {"piano": piano, "voices": voices[:CANDIDATES], "pattern": _candidates(ctx, mods, "module")}


# A family's formats whose tunes open on Piano / Voices (the rest of the
# family's chip, e.g. a GoatTracker song or a uade module, on Info only).
FIRST_RUN_LEAD = {
    "c64": lambda store: _fmt_sid_keys(store),
    "amiga": lambda store: MODULE_FORMATS,
}


def first_run_tunes(ctx: Ctx) -> dict[str, dict]:
    """Step 3's tunes of the first start: per family (``FIRST_RUN_FAMILIES``)
    the first own tunes the scan added (oldest ``added_at`` first; the
    family's tunes that open on a tab of their own before the rest —
    ``FIRST_RUN_LEAD``: a C64 SID file has Piano, a GoatTracker song of the
    same chip none) that the lists show and auto-play may play, else one named classic of the
    collections' index of that family (``CLASSICS``, Start here's last tier:
    its play is one file request at the click) — ``{family: {"own": bool,
    "ids": [ids]}}``, a family with none left out.  Own files whatever the
    scope (finding them is the step's point); index data only."""
    store = ctx.store
    tracks = ctx.tracks
    mine = view_scope.ids(store, "mine") or frozenset()
    online = view_scope.ids(store, "online") or frozenset()
    inv = ctx.inv
    out: dict[str, dict] = {}
    for fam, chips, fmts, kind in FIRST_RUN_FAMILIES:
        sets = [x for x in (store._tag_chip.get(c) for c in chips) if x]
        sets += _format_sets(store, fmts)
        if not sets:
            continue
        own: set = set()
        for x in sets:
            own |= x & mine                 # (C: iterates the smaller set)
        if inv and own:
            own -= inv
        module = kind == "module"
        got: list[str] = []
        lead: set = set()
        if own and fam in FIRST_RUN_LEAD:
            for x in _format_sets(store, FIRST_RUN_LEAD[fam](store)):
                lead |= x & own
        for part in ((lead, own - lead) if lead else (own,)):
            if not part or len(got) >= FIRST_RUN_TUNES:
                continue
            # (a few: ranked from the set; many: the oldest end of the
            # library's ``(added_at, id)`` list, walked in C)
            ordered = (sorted(part, key=lambda tid: (_added(tracks.get(tid)), tid))
                       if len(part) <= CANDIDATE_SCAN
                       else filter(part.__contains__, map(_SECOND, store._sorted_added_at)))
            for tid in ordered:
                t = tracks.get(tid)
                if t and _usable(ctx, t, tid, module):
                    got.append(tid)
                    if len(got) >= FIRST_RUN_TUNES:
                        break
        if got:
            out[fam] = {"own": True, "ids": got}
        elif kind and online:
            def ok(tid, sets=sets) -> bool:
                return (tid in online and any(tid in x for x in sets)
                        and not (inv and tid in inv))
            got = _classics(ctx, ok, kind, 1)
            if got:
                out[fam] = {"own": False, "ids": got}
    return out


def own_folders(store) -> list[str]:
    """The music folders and shares of the server's own that are added: the
    scan roots that are no online collection and not being removed (a
    stored-state look: no file system is touched).  ui-config ``first_run``
    reads the scan roots too but still counts a folder being removed."""
    from soniqboom.core import removals
    try:
        gone = removals.registry(store)
    except Exception:                                   # noqa: BLE001 — none known
        gone = {}
    out = []
    for path in list(getattr(store, "_scan_dirs", None) or {}):
        if isinstance(path, str) and path and not catalogue.key_of(path) and path not in gone:
            out.append(path)
    return out


def folders_offline(store, folders: list[str]) -> bool:
    """Every one of ``folders`` (``own_folders``) can't be read right now and
    "Tracks on unavailable drives" is Hide — their tunes are hidden, not
    gone (``availability``'s stored state only)."""
    if not folders or availability.mode(store) != "hide":
        return False
    dead = set(availability.snapshot(store).paths.values())     # (the offline roots' paths)
    return bool(dead) and all(p in dead for p in folders)


def winners(ctx: Ctx) -> frozenset:
    """The compo winners (``place:1``) the scope's lists show."""
    return frozenset(ctx.shown(ctx.store._tag_place.get(1)))


def build_library(ctx: Ctx) -> dict:
    """The library part, synchronously (the caller yields between parts via
    ``library_steps``)."""
    out: dict = {}
    for _name, step in library_steps(ctx):
        step(out)
    return out


def library_steps(ctx: Ctx):
    """``(name, fn(out))`` steps building the library part into ``out`` —
    one bounded step each (the caller yields to the loop between them)."""
    def s_counts(out):
        # (the caller's counts of this library view when it has them)
        out["scopes"] = ctx.memo.get("scopes") or scopes(ctx.store, ctx.inv)
        out["added_week"] = added_week(ctx)

    def s_mixes(out):
        out["mixes"] = None if ctx.warming else mixes(ctx)

    def s_rediscover(out):
        out["on_this_day"] = None if ctx.warming else on_this_day(ctx)
        out["winners"] = None if ctx.warming else winners(ctx)

    def s_added(out):
        out["added_mine"] = added_mine(ctx)

    def s_online(out):
        out["new_online"] = new_online(ctx)

    def s_start(out):
        out["start"] = None if ctx.warming else start_candidates(ctx)

    return (("counts", s_counts), ("mixes", s_mixes), ("rediscover", s_rediscover),
            ("added_mine", s_added), ("new_online", s_online), ("start", s_start))


# ══════════════════════════════════════════════════════════════════════════
#  USER PART
# ══════════════════════════════════════════════════════════════════════════

def _seeded(ids, seed: str, cap: int = TILE_IDS_MAX) -> list[str]:
    """``ids`` in an order of the seed (the day and the account: the row
    changes daily), at most ``cap`` of them."""
    lst = sorted(ids)
    rnd = random.Random(seed)
    if len(lst) > cap:
        return rnd.sample(lst, cap)
    rnd.shuffle(lst)
    return lst


def total_plays(store, uid: str) -> int:
    return sum(int(st.get("count") or 0) for st in store.play_stats_view(uid).values()
               if isinstance(st, dict))


def continue_items(ctx: Ctx, uid: str, idx) -> list[dict]:
    """Continue: the albums, composers and folders of the account's
    listening history, newest first, distinct, at most ``CONTINUE_MAX`` —
    not narrowed to the scope (it is what was played), without the tracks
    the account doesn't see."""
    from soniqboom.core import access
    from soniqboom.core.composers import is_scene_track
    store = ctx.store
    acc = access.current()
    tracks = ctx.tracks
    seen: set = set()
    out: list[dict] = []
    for h in store.get_history(HISTORY_SCAN, uid=uid) or []:
        tid = h.get("track_id") if isinstance(h, dict) else None
        t = tracks.get(tid) if tid else None
        if not t or (acc is not None and not acc.allows_id(tid, store)):
            continue
        key = _album_key(t)
        ident = None
        if key is None and idx is not None and is_scene_track(t):
            credit = (t.get("composer") or t.get("artist") or "").strip()
            ident = idx.find(credit) if credit else None
            if ident is not None:
                key = ("c", ident.key)
        if key is None:
            key = ("f", folder_of(t.get("path") or ""))
        if key in seen:
            continue
        seen.add(key)
        if key[0] == "a":
            out.append(album_item(ctx, t, tid, False))
        elif key[0] == "c":
            out.append({"k": "composer", "name": ident.name,
                        "count": len(ctx.shown(ident.ids, scoped=False)), "track_id": tid})
        else:
            out.append(folder_item(ctx, t, tid, False))
        if len(out) >= CONTINUE_MAX:
            break
    return out


def streams(uid: str) -> tuple[list[dict], dict | None]:
    """``(stream items, the Start-here station)``: the account's favourite
    stations, then the scene pack, at most ``STREAMS_MAX``."""
    from soniqboom.core import radiodir
    favs = radiodir.get_favorites(uid)
    fav_ids = {f.get("sid") for f in favs}
    seen: set = set()
    out = []
    for s in [*favs, *radiodir.SCENE_PACK]:
        sid = s.get("sid")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append({"k": "stream", "station": {**s, "favorite": sid in fav_ids}})
        if len(out) >= STREAMS_MAX:
            break
    first = out[0]["station"] if out else None
    return out, first


# The radio row's own stations (``core/radio`` ``station_list``), first.
HOME_STATIONS = ("library", "deep")


def stations(ctx: Ctx, uid: str) -> list[dict]:
    """The radio row's own stations for ``uid`` in the row's scope: Library
    Radio, then Deep cuts (each where ``station_list`` lists it — from
    ``radio.STATION_MIN`` tunes), as ``{"k": "radio", "kind", "key",
    "label", "total", "names", "scope"}`` — played through the page's radio
    session (``/api/smart/station?kind=…&scope=…``)."""
    from soniqboom.core import radio
    try:
        listed = radio.station_list(ctx.store, uid, ctx.scope)
    except Exception:                                   # noqa: BLE001 — a row without them
        import logging
        logging.getLogger(__name__).debug("Home stations unavailable", exc_info=True)
        return []
    by = {e["kind"]: e for e in listed if e.get("kind") in HOME_STATIONS}
    return [{"k": "radio", "kind": k, "key": by[k]["key"], "label": by[k]["label"],
             "total": by[k]["total"], "names": list(by[k].get("names") or []),
             "scope": ctx.scope}
            for k in HOME_STATIONS if k in by]


def ranked_played(store, uid: str) -> list[str]:
    stats = store.play_stats_view(uid)
    return sorted(stats, key=lambda tid: (-(stats[tid].get("count") or 0),
                                          -(stats[tid].get("last_played") or 0), tid))


def ranked_rated(store, uid: str) -> list[str]:
    ratings = store.ratings_view(uid)
    return sorted((tid for tid, r in ratings.items() if isinstance(r, int) and r >= 1),
                  key=lambda tid: (-ratings[tid], tid))


def _first_shown(ctx: Ctx, ranked, k: int) -> list[str]:
    S, inv, tracks = ctx.S, ctx.inv, ctx.tracks
    out = []
    for tid in ranked:
        if tid in tracks and (S is None or tid in S) and not (inv and tid in inv):
            out.append(tid)
            if len(out) >= k:
                break
    return out


def most_played(ctx: Ctx, uid: str, ranked=None) -> list[dict]:
    stats = ctx.store.play_stats_view(uid)
    if ranked is None:
        ranked = ranked_played(ctx.store, uid)
    return [{"k": "track", "tid": tid, "badge": _badge(ctx, tid),
             "note": {"plays": int(stats[tid].get("count") or 0)}}
            for tid in _first_shown(ctx, ranked, ctx.n + 1)]


def top_rated(ctx: Ctx, uid: str) -> list[dict]:
    ratings = ctx.store.ratings_view(uid)
    return [{"k": "track", "tid": tid, "badge": _badge(ctx, tid),
             "note": {"rating": ratings[tid]}}
            for tid in _first_shown(ctx, ranked_rated(ctx.store, uid), ctx.n + 1)]


def _badge(ctx: Ctx, tid: str):
    t = ctx.tracks.get(tid)
    root = catalogue.root_of(t.get("path")) if t else None
    return catalogue.key_of(root) if root else None


def _tile(tid: str, ids, seed: str, **kw) -> dict:
    return {"k": "tile", "id": tid, "total": len(ids),
            "play": {"ids": _seeded(ids, seed)}, "names": kw.get("names", []),
            "date": kw.get("date"), "open": kw.get("open")}


def rediscover(ctx: Ctx, uid: str, lib: dict) -> list[dict]:
    """Rediscover's tiles but the last: On this day, compo winners not
    played yet, forgotten favourites (*More by* — ``_more_by`` — is its own
    step)."""
    store = ctx.store
    seed = f"{ctx.day_key}:{uid}"
    stats = store.play_stats_view(uid)
    out = []
    otd = lib.get("on_this_day")
    if otd:
        out.append(_tile("on_this_day", otd["ids"], seed + ":otd", names=otd["names"],
                         date=otd["date"],
                         open=({"view": "on-this-day", "date": otd["date"]}
                               if ctx.scope == "all" else None)))
    win = lib.get("winners")
    if win:
        ids = win.difference(stats) if stats else win
        if ids:
            out.append(_tile("winners_unplayed", ids, seed + ":win"))
    ratings = store.ratings_view(uid)
    cutoff = ctx.now - FORGOTTEN_DAYS * DAY
    fav = {tid for tid, r in ratings.items() if isinstance(r, int) and r >= 4}
    fav |= {tid for tid, st in stats.items() if (st.get("count") or 0) >= 5}
    # (a rating, a play stat outlives its track: only the library's tracks)
    tracks = ctx.tracks
    fav = {tid for tid in fav if tid in tracks
           and not ((stats.get(tid) or {}).get("last_played") or 0) >= cutoff}
    fav = ctx.shown(fav)
    if fav:
        out.append(_tile("forgotten", fav, seed + ":fgt"))
    return out


def _more_by(ctx: Ctx, stats: dict, idx, ranked=None):
    """``(unplayed tunes of the 3 most-played composers, their names)`` —
    the composers scored over the account's ``MORE_BY_SCAN`` most played
    tunes (``ranked``: ``ranked_played``; a bound for an account with tens
    of thousands of played tunes)."""
    if idx is None or not stats:
        return None
    from soniqboom.core.composers import is_scene_track
    tracks = ctx.tracks
    memo: dict = {}
    score: Counter = Counter()
    by_key: dict = {}
    if ranked is None:
        ranked = sorted(stats, key=lambda tid: -(stats[tid].get("count") or 0))
    for tid in itertools.islice(ranked, MORE_BY_SCAN):
        st = stats.get(tid)
        if not st:
            continue
        t = tracks.get(tid)
        if not t or not is_scene_track(t):
            continue
        credit = (t.get("composer") or t.get("artist") or "").strip()
        if not credit:
            continue
        ident = memo.get(credit, False)
        if ident is False:
            ident = memo[credit] = idx.find(credit)
        if ident is None:
            continue
        score[ident.key] += int(st.get("count") or 0)
        by_key[ident.key] = ident
    top = [by_key[k] for k, n in score.most_common(3) if n > 0]
    ids: set = set()
    names = []
    for ident in top:
        mine = ctx.shown(ident.ids).difference(stats)
        if mine:
            ids |= mine
            names.append(ident.name)
    return (ids, names) if ids else None


def build_user(ctx: Ctx, uid: str, *, role: str, prefs: dict, lib: dict, idx) -> dict:
    """The user part, synchronously (``user_steps``, without yielding)."""
    out: dict = {}
    for _name, step in user_steps(ctx, uid, role=role, prefs=prefs, lib=lib, idx=idx):
        step(out)
    return out


def user_steps(ctx: Ctx, uid: str, *, role: str, prefs: dict, lib: dict, idx):
    """``(name, fn(out))`` steps building the user part into ``out`` — the
    caller yields to the loop between them (an account with tens of
    thousands of played tunes: each pass over its plays is its own step)."""
    store = ctx.store

    def s_plays(out):
        out["plays"] = total_plays(store, uid)
        out["_ranked"] = ranked_played(store, uid)
        out["most_played"] = most_played(ctx, uid, out["_ranked"])

    def s_continue(out):
        out["continue"] = continue_items(ctx, uid, idx)
        out["streams"], out["_first"] = streams(uid)
        out["top_rated"] = top_rated(ctx, uid)

    def s_rediscover(out):
        out["rediscover"] = None if ctx.warming else rediscover(ctx, uid, lib)

    def s_more_by(out):
        if ctx.warming:
            return
        more = _more_by(ctx, store.play_stats_view(uid), idx, out.get("_ranked"))
        if more:
            ids, names = more
            out["rediscover"].append(_tile("more_by", ids, f"{ctx.day_key}:{uid}:mby",
                                           names=names))

    def s_radio(out):
        out["stations"] = stations(ctx, uid)

    def s_start(out):
        out.pop("_ranked", None)
        first = out.pop("_first", None)
        plays = out["plays"]
        mine = (lib.get("scopes") or {}).get("mine", 0)
        tiles = []
        if plays < START_PLAYS and not prefs.get("home_start_hidden"):
            cand = lib.get("start")
            if cand:
                for kind in ("piano", "voices", "pattern"):
                    if cand.get(kind):
                        tiles.append({"k": "start", "id": kind,
                                      "candidates": [{"tid": t} for t in cand[kind]]})
            if first is not None:
                tiles.append({"k": "start", "id": "scene_radio", "station": first})
            win = lib.get("winners")
            if win:
                tiles.append({"k": "start", "id": "winners",
                              "q": view_scope.with_scope("place:1", ctx.scope),
                              "total": len(win)})
            if mine > 0 and ctx.scope != "online":
                tiles.append({"k": "start", "id": "own", "q": view_scope.query("mine"),
                              "total": mine})
            elif mine == 0 and role == "admin":
                tiles.append({"k": "start", "id": "add_music"})
        out["start"] = tiles
        out["admin"] = role == "admin"
        # (the desktop's "SoniqBoom on your phone" card, until Hide — D29)
        out["phone_card"] = not prefs.get("phone_card_hidden")
        # (``reply`` keeps "Add your music" only while no music folder is added)
        out["notices"] = [{"id": "add_music", "admin": role == "admin"}] if mine == 0 else []

    return (("plays", s_plays), ("continue", s_continue), ("rediscover", s_rediscover),
            ("more_by", s_more_by), ("radio", s_radio), ("start", s_start))


# ══════════════════════════════════════════════════════════════════════════
#  THE REPLY
# ══════════════════════════════════════════════════════════════════════════

def rows_of(ctx: Ctx, lib: dict, user: dict) -> list[dict]:
    """The rows in display order — with track descriptors (``{"k": "track",
    "tid"}``) still to be made list rows (``materialize``)."""
    rows: dict[str, dict] = {}
    if user.get("continue"):
        rows["continue"] = {"id": "continue", "items": user["continue"],
                            "more": {"view": "smart", "key": "history"}}
    if user.get("start"):
        rows["start"] = {"id": "start", "items": user["start"]}
    radio = [*user.get("stations", []), *(lib.get("mixes") or []), *user.get("streams", [])]
    if radio:
        rows["radio"] = {"id": "radio", "items": radio,
                         "more": {"view": "stations", "tab": "scene"}}
    if user.get("rediscover"):
        rows["rediscover"] = {"id": "rediscover", "items": user["rediscover"]}
    am = lib.get("added_mine")
    if am:
        row = {"id": "added_mine", "items": am["items"]}
        if am.get("more"):
            row["more"] = am["more"]
        rows["added_mine"] = row
    no = lib.get("new_online")
    if no:
        row = {"id": "new_online", "items": no["items"]}
        if no.get("hint"):
            row["hint"] = no["hint"]
        if no.get("more"):
            row["more"] = no["more"]
        rows["new_online"] = row
    if user.get("most_played"):
        rows["most_played"] = {"id": "most_played", "items": user["most_played"],
                               "more": {"view": "smart", "key": "most-played"}}
    if user.get("top_rated"):
        rows["top_rated"] = {"id": "top_rated", "items": user["top_rated"],
                             "more": {"view": "smart", "key": "top-rated"}}
    return [rows[r] for r in ROW_ORDER if r in rows]


def track_rows(store, tids, uid: str) -> dict[str, dict]:
    """``{id: list row}`` for ``tids`` — as the lists send them
    (``tracks.public_track`` + the offline flags + ``fields=list``), with
    the account's play count and rating; ids gone meanwhile are left out."""
    from soniqboom.api.tracks import public_track
    from soniqboom.core.search_sets import for_fields
    from soniqboom.core import access
    acc = access.current()
    stats = store.play_stats_view(uid)
    ratings = store.ratings_view(uid)
    rows = []
    for tid in dict.fromkeys(tids):
        if acc is not None and not acc.allows_id(tid, store):
            continue
        r = public_track(store._tracks.get(tid))
        if r is None:
            continue
        d = dict(r)
        st = stats.get(tid)
        if st:
            d["play_count"] = int(st.get("count") or 0)
            d["last_played"] = st.get("last_played")
        if tid in ratings:
            d["rating"] = ratings[tid]
        rows.append(d)
    rows = for_fields(availability.mark_rows(rows, store), "list")
    return {r["id"]: r for r in rows if isinstance(r, dict) and r.get("id")}


def materialize(rows: list[dict], store, uid: str) -> list[dict]:
    """``rows`` with every track descriptor made a list row (a card whose
    track is gone is dropped; a row left with no card too)."""
    want = []
    for row in rows:
        for it in row["items"]:
            if it.get("k") == "track":
                want.append(it["tid"])
            elif it.get("k") == "start" and it.get("candidates"):
                want += [c["tid"] for c in it["candidates"]]
    made = track_rows(store, want, uid) if want else {}
    out = []
    for row in rows:
        items = []
        for it in row["items"]:
            k = it.get("k")
            if k == "track":
                r = made.get(it["tid"])
                if r is None:
                    continue
                items.append({"k": "track", "track": r, "badge": it.get("badge"),
                              "note": it.get("note")})
            elif k == "start" and "candidates" in it:
                cands = [made[c["tid"]] for c in it["candidates"] if c["tid"] in made]
                if not cands:
                    continue
                items.append({**it, "candidates": cands})
            else:
                items.append(it)
        if items:
            out.append({**row, "items": items})
    return out


def cut_to_n(rows: list[dict], n: int) -> list[dict]:
    """``rows`` with each of ``N_ROWS`` cut to ``n`` cards; one that had more
    says ``"has_more": true`` (after ``materialize``: a card whose track is
    gone does not count)."""
    out = []
    for row in rows:
        if row["id"] in N_ROWS and len(row["items"]) > n:
            row = {**row, "items": row["items"][:n], "has_more": True}
        out.append(row)
    return out


def music_notices(ctx: Ctx, lib: dict, user: dict, rows: list[dict]) -> tuple[list, list]:
    """``(rows, notices)`` with "Add your music" decided from the scan roots
    (``own_folders``): the Start-here tile and the notice go while a music
    folder is added — the visible count is 0 too while every folder is
    offline and "Tracks on unavailable drives" hides their tunes; that case
    gets the ``folders_offline`` notice instead (KNOWN-ISSUES "Home: Add
    your music shows for an admin when the NAS is offline…").  Read for
    each reply: the scan roots are in no part's key."""
    notices = list(user.get("notices", []))
    mine = (lib.get("scopes") or {}).get("mine", 0)
    if mine:
        return rows, notices
    folders = own_folders(ctx.store)
    if not folders:
        return rows, notices
    notices = [n for n in notices if n.get("id") != "add_music"]
    if folders_offline(ctx.store, folders):
        notices.append({"id": "folders_offline", "admin": bool(user.get("admin"))})
    out = []
    for r in rows:
        if r["id"] == "start":
            items = [i for i in r["items"] if not (i.get("k") == "start" and i.get("id") == "add_music")]
            if not items:
                continue
            r = {**r, "items": items}
        out.append(r)
    return out, notices


def first_run_rows(store, tunes: dict | None, uid: str) -> dict | None:
    """``{family: {"own", "tracks": [list rows]}}`` of ``first_run_tunes``
    (gone ones left out; a family left with none too)."""
    if not tunes:
        return None
    made = track_rows(store, [t for e in tunes.values() for t in e["ids"]], uid)
    out = {}
    for fam, e in tunes.items():
        rows = [made[t] for t in e["ids"] if t in made]
        if rows:
            out[fam] = {"own": e["own"], "tracks": rows}
    return out or None


def reply(ctx: Ctx, lib: dict, user: dict, uid: str) -> dict:
    """The ``GET /api/home`` reply (``v`` 1)."""
    rows = cut_to_n(materialize(rows_of(ctx, lib, user), ctx.store, uid), ctx.n)
    rows, notices = music_notices(ctx, lib, user, rows)
    present = {r["id"] for r in rows}
    empty = [r for r in FILLABLE if r not in present
             and not (r == "rediscover" and ctx.warming)]
    out = {
        "v": 1,
        "scope": ctx.scope,
        "scopes": lib.get("scopes") or {},
        "day": ctx.day_key,
        "added_week": lib.get("added_week", 0),
        "plays": user.get("plays", 0),
        "warming": bool(ctx.warming),
        "rows": rows,
        "empty": empty,
        "notices": notices,
        "phone_card": bool(user.get("phone_card", False)),
    }
    return out


def first_run_reply(ctx: Ctx, uid: str) -> dict:
    """The ``GET /api/home/first-run`` reply: ``{"families": {family:
    {"own", "tracks": [list rows]}}, "warming"}`` — step 3's tunes
    (``first_run_tunes``; none while the search indexes a start defers are
    being built: the page asks again)."""
    if ctx.warming:
        return {"families": {}, "warming": True}
    return {"families": first_run_rows(ctx.store, first_run_tunes(ctx), uid) or {},
            "warming": False}
