# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Instant Mix — heuristic "song radio".

Builds an endless, varied queue from a seed track using genre / artist / era /
tempo / rating / format affinity, with artist-diversity guards so the mix never
stalls on one artist.  Pure in-memory over the RAM store, so it returns in tens
of milliseconds even on six-figure libraries (the caller runs it off the event
loop via ``asyncio.to_thread``).

Design notes
────────────
* No hard affinity filter.  Metadata-sparse formats (SID, tracker, chiptune
  rarely carry genre/year/bpm) would otherwise score zero and yield an empty
  mix — fatal for the formats SoniqBoom exists to serve.  Instead, *format*
  affinity keeps a SID radio playing SIDs while a FLAC radio leans on genre, and
  we always have enough candidates to fill ``limit``.
* A little jitter makes repeated mixes from the same seed feel fresh without
  destroying relevance.
* The semantic ("sounds-like") version is a separate, heavier path; this one
  needs no model and ships today.

Stations (UX8 item 3, below ``build_instant_mix``): seedless radios —
*Library Radio* (the whole scope), *Deep cuts* (unplayed tunes of the
account's most-played composers), one per platform (``core/home.MIX_GROUPS``)
and the compo winners (``place:1``).  ``station_list`` lists the ones the
scope holds; ``station_pool`` picks a station's candidates (a bounded
sample) and ``build_station`` deals them by the listener's weights (rating,
plays, ♥, recent plays, "Not this"), own music first in *Everything*.
"""
from __future__ import annotations

import bisect
import itertools
import math
import random
import time
import types
from collections import Counter, OrderedDict
from typing import Iterable

from soniqboom.core import view_scope
from soniqboom.core.retro import chip_family, instrument_tokens, is_retro_format

# Scoring weights — genre dominates, artist is secondary, the rest nudge.
_W_GENRE = 6.0
_W_ARTIST = 2.4
_W_ALBUMART = 1.4
_W_FORMAT = 1.6            # keeps chiptune/tracker radios in-family
_W_YEAR = 1.2
_W_BPM = 1.0
_W_RATING = 1.5
_W_QUALITY = 0.4

# Retro (chip/tracker) weights — genre/year/bpm are useless for this music;
# perceived similarity is composer + sound-chip + replayer + sample-set lineage
# (see core/retro.py and the archive taxonomies: Modland=format→author,
# Demozoo/AMP=composer+group+platform).
_W_R_COMPOSER = 3.4       # same artist == same scene composer (~81% coverage)
_W_R_CHIPFAM  = 3.0       # same sound-chip family (SID ≠ Paula ≠ 2A03 ≠ SPC …)
_W_R_FORMAT   = 1.6       # exact same replayer/format (atop chip family)
_W_R_SAMPLES  = 4.0       # instrument/sample-name Jaccard (lineage), scaled 0..1
_W_R_SIDMODEL = 0.6       # 6581 vs 8580 (SID only)
_W_R_CHANNELS = 0.5       # channel-count proximity
_W_R_GROUP    = 1.8       # shared scene group (Demozoo enrichment; dormant until applied)
_R_CHANNEL_SPAN = 16.0
_JITTER = 0.7             # variety between successive mixes from one seed
_RECENT_PENALTY = 4.0    # strongly avoid tracks we just played

_YEAR_SPAN = 15.0        # years before era affinity decays to zero
_BPM_SPAN = 40.0         # bpm delta before tempo affinity decays to zero
_MAX_PER_ARTIST = 4      # whole-mix variety cap
_W_NOT_THIS = 3.0        # a fresh "Not this" (decays to 0 over NOT_THIS_DAYS)


def _genres(t: dict) -> set[str]:
    g = t.get("genre") or []
    if isinstance(g, str):
        g = [g]
    return {x.strip().lower() for x in g if isinstance(x, str) and x.strip()}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b) if inter else 0.0


def _norm(s) -> str:
    return s.strip().lower() if isinstance(s, str) else ""


# ── One copy per song ───────────────────────────────────────────────────────
#
# A song is a duplicate group (``duplicate_group_id``: the store's grouping
# behind the Duplicates smart list and "Hide duplicates" —
# ``core/duplicates.group_key_for``); a track of no group is a song of its
# own.  A mix or station never deals the song of its seed or of the last
# play again (another file of it), and deals one copy of a song: its primary
# if among the candidates, else the best of them
# (``duplicates.primary_sort_key``).


def song_of(t: dict | None) -> str | None:
    """The song (duplicate group id) of a track dict, or None (a song of
    its own)."""
    return (t.get("duplicate_group_id") or None) if t else None


def songs_of(store, ids) -> set[str]:
    """The songs of the tracks ``ids`` (those in a duplicate group)."""
    tracks = store._tracks
    out: set = set()
    for i in ids or ():
        g = song_of(tracks.get(i))
        if g:
            out.add(g)
    return out


def _copy_key(t: dict) -> tuple:
    from soniqboom.core.duplicates import primary_sort_key
    return (0 if t.get("is_duplicate_primary") else 1, primary_sort_key(t))


def one_per_song(rows: list[dict], avoid: Iterable[str] = ()) -> list[dict]:
    """``rows`` without those of a song in ``avoid`` and with one copy of
    each song: its primary, else the best copy present
    (``duplicates.primary_sort_key``) — at its first row's place.  Rows of
    no group pass unchanged; the order is kept."""
    avoid = set(avoid or ())
    best: dict = {}
    for t in rows:
        g = song_of(t)
        if not g or g in avoid:
            continue
        k = _copy_key(t)
        b = best.get(g)
        if b is None or k < b[0]:
            best[g] = (k, t)
    if not best and not avoid:
        return rows
    out, placed = [], set()
    for t in rows:
        g = song_of(t)
        if not g:
            out.append(t)
        elif g not in avoid and g not in placed:
            placed.add(g)
            out.append(best[g][1])
    return out


def build_instant_mix(
    seed: dict,
    candidates: list[dict],
    *,
    ratings: dict[str, int] | None = None,
    recent_ids: Iterable[str] = (),
    limit: int = 60,
    rng: random.Random | None = None,
    sample_jaccard: dict[str, float] | None = None,
    stars=None,
    not_this: dict[str, float] | None = None,
    avoid_songs: Iterable[str] = (),
) -> list[dict]:
    """Return up to ``limit`` track dicts that pair well with ``seed``.

    ``candidates`` is every track in the library as dicts (the seed may be
    among them; it is skipped).  ``ratings`` maps track-id → 0–5 stars.
    ``recent_ids`` are recently-played ids to de-prioritise (avoids repeats).
    ``stars`` (the listener's ♥ — anything with ``in``) score like a 5-star
    rating (D13); ``not_this`` maps a "Not this" id → its weight 0–1
    (``not_this_decay``), scored ``-_W_NOT_THIS`` × that.
    No candidate of the seed's song or of a song in ``avoid_songs`` (the
    last play's, the queued ones') is dealt, and one copy of each song
    (``one_per_song``).
    The result is ordered best-fit first, then artist-diversified.
    """
    ratings = ratings or {}
    stars = stars or ()
    not_this = not_this or {}
    rng = rng or random.Random()
    recent = set(recent_ids)

    sid = seed.get("id")
    avoid = set(avoid_songs or ())
    if song_of(seed):
        avoid.add(song_of(seed))
    candidates = one_per_song(candidates, avoid)
    s_art = _norm(seed.get("artist"))
    s_fmt = _norm(seed.get("format"))

    # Retro seeds (chip/tracker/synth) score on composer + sound-chip + sample
    # lineage; modern seeds keep the genre/era model.  Detect once, precompute.
    seed_retro = is_retro_format(seed.get("format"))
    if seed_retro:
        s_chipfam = chip_family(seed.get("format"))
        s_insts = instrument_tokens(seed.get("instruments"))
        s_sidmodel = seed.get("sid_model")
        s_channels = seed.get("channels")
        s_groups = {g for g in (seed.get("scene_group") or "").split(" • ") if g}
    else:
        s_gen = _genres(seed)
        s_aart = _norm(seed.get("album_artist"))
        s_year = seed.get("year")
        s_bpm = seed.get("bpm")

    scored: list[tuple[float, dict]] = []
    for t in candidates:
        tid = t.get("id")
        if not tid or tid == sid:
            continue
        # Zero-length MODERN files are broken stubs — drop them.  But retro
        # chip/tracker formats (AHX/UADE/HVL/…) legitimately store duration 0
        # until they're render-probed, so keep them for a retro seed's mix.
        if not seed_retro and not t.get("duration"):
            continue

        score = 0.0
        if seed_retro:
            # ── Retro: composer + chip family + exact replayer + sample lineage ──
            if s_art and _norm(t.get("artist")) == s_art:
                score += _W_R_COMPOSER
            if s_chipfam and chip_family(t.get("format")) == s_chipfam:
                score += _W_R_CHIPFAM
            if s_fmt and _norm(t.get("format")) == s_fmt:
                score += _W_R_FORMAT
            if s_insts:
                if sample_jaccard is not None:
                    # Precomputed via the store's inverted instrument-token index
                    # (store.retro_sample_jaccard) — equals the on-the-fly value
                    # on a fresh index, ~40 ms → <1 ms (may lag a re-scanned
                    # track's sample sub-signal until the index rebuilds).
                    j = sample_jaccard.get(tid)
                    if j:
                        score += _W_R_SAMPLES * j
                else:
                    # No index supplied (unit tests / direct callers): exact
                    # on-the-fly Jaccard — always current, just slower.
                    ti = instrument_tokens(t.get("instruments"))
                    inter = len(s_insts & ti) if ti else 0
                    if inter:
                        score += _W_R_SAMPLES * (inter / len(s_insts | ti))
            if s_sidmodel and t.get("sid_model") == s_sidmodel:
                score += _W_R_SIDMODEL
            if s_groups:                   # shared scene group (same collective)
                tg = t.get("scene_group")
                if tg and s_groups & {g for g in tg.split(" • ") if g}:
                    score += _W_R_GROUP
            tc = t.get("channels")
            if s_channels and tc:
                score += _W_R_CHANNELS * max(0.0, 1.0 - abs(tc - s_channels) / _R_CHANNEL_SPAN)
        else:
            # ── Modern: genre + artist + era ──
            if s_gen:                      # skip per-candidate set build for sparse seeds
                score += _W_GENRE * _jaccard(s_gen, _genres(t))
            art = _norm(t.get("artist"))
            aart = _norm(t.get("album_artist"))
            if s_art and art == s_art:
                score += _W_ARTIST
            if s_aart and aart == s_aart and aart != s_art:
                score += _W_ALBUMART
            if s_fmt and _norm(t.get("format")) == s_fmt:
                score += _W_FORMAT
            ty = t.get("year")
            if s_year and ty:
                score += _W_YEAR * max(0.0, 1.0 - abs(ty - s_year) / _YEAR_SPAN)
            tb = t.get("bpm")
            if s_bpm and tb:
                score += _W_BPM * max(0.0, 1.0 - abs(tb - s_bpm) / _BPM_SPAN)

        # ── common: rating, quality, recency, jitter ──
        r = ratings.get(tid, 0)
        if r:
            score += _W_RATING * (r / 5.0)
        if tid in stars:
            score += _W_RATING                 # (♥ = a 5-star rating's share)
        nt = not_this.get(tid)
        if nt:
            score -= _W_NOT_THIS * nt
        score += _W_QUALITY * ((t.get("format_score") or 0) / 100.0)
        if tid in recent:
            score -= _RECENT_PENALTY
        score += _JITTER * rng.random()

        scored.append((score, t))

    scored.sort(key=lambda x: -x[0])

    # Greedy pick with diversity: cap per-artist, never the same artist twice in
    # a row.  Adjacency-skipped tracks go to an overflow list that tops up the
    # tail if the primary pass comes up short.
    out: list[dict] = []
    per_artist: dict[str, int] = {}
    overflow: list[dict] = []
    last_art: str | None = None
    for _score, t in scored:
        if len(out) >= limit:
            break
        art = _norm(t.get("artist"))
        if art and per_artist.get(art, 0) >= _MAX_PER_ARTIST:
            continue
        if art and art == last_art:
            overflow.append(t)
            continue
        out.append(t)
        per_artist[art] = per_artist.get(art, 0) + 1
        last_art = art

    for t in overflow:
        if len(out) >= limit:
            break
        art = _norm(t.get("artist"))
        if art and per_artist.get(art, 0) >= _MAX_PER_ARTIST:
            continue
        out.append(t)
        per_artist[art] = per_artist.get(art, 0) + 1

    return out


# ══════════════════════════════════════════════════════════════════════════
#  STATIONS — seedless and composite radios (UX8 item 3)
# ══════════════════════════════════════════════════════════════════════════
#
# Weight of a candidate (``_weight``):
#   1 + _W_RATING·(rating−3)⁺ + _W_PLAYS·log1p(plays) + _W_STAR·♥
#     − _RECENT_PENALTY·recent − _W_NOT_THIS·not_this(decayed),  floor _W_FLOOR.
# A tune among the last ``RECENT_N`` plays, one with a "Not this" from the
# last ``NOT_THIS_HOLD`` of its decay (its first 60 days, whatever its rating
# or ♥), or one whose weight is at the floor goes to the last tier: dealt
# only when every other candidate (own and online) is dealt.  Order within a
# tier: weighted sampling without replacement (Efraimidis–Spirakis keys
# ``log(u) / w``).
#
# The station's candidates are a bounded sample of its set
# (``SAMPLE_MAX``): its cost does not grow with the library.

STATION_MIN = 25            # a station is listed from this many tunes (D15)
SAMPLE_MAX = 5_000          # candidates a deal weighs
OWN_SAMPLE = 3_750          # … of them own music in "all" (the rest online)
OWN_OF_FOUR = 3             # own picks of every four in "all" (D11)
DEEP_COMPOSERS = 20         # Deep cuts: the account's most-played composers
NEW_COMPOSERS = 10          # a new account: the most-held composers
NEW_WINNERS = 200           # … and at most this many compo winners first
RECENT_N = 40               # last plays sent to the last tier
NAMES_N = 3
WINNERS_KEY = "place:1"
_W_STAR = 2 * _W_RATING     # ♥ weighs like a 5-star rating (D13)
_W_PLAYS = 0.5
_W_FLOOR = 0.05
NOT_THIS_HOLD = 1 / 3       # a "Not this" decayed less than this far: last tier
KINDS = ("library", "deep", "platform", "winners", "seed")
LABELS = {"library": "Library Radio", "deep": "Deep cuts", "winners": "Compo winners"}
_CONSOLE = frozenset(("spc700", "2a03", "gameboy", "huc6280", "ym2612", "sn76489"))


def platform_label(key: str) -> str:
    """A platform station's name ("chip:sid" → "C64 Radio") — the rule of
    ``home_model.js`` ``mixTitle``."""
    chips = [c.strip().lower() for c in str(key or "").removeprefix("chip:").split(",")
             if c.strip()]
    one = chips[0] if len(chips) == 1 else None
    names = {"sid": "C64 Radio", "paula": "Amiga Radio", "ym2149": "Atari ST Radio",
             "ay": "ZX Spectrum Radio", "pokey": "Atari 8-bit Radio"}
    if one in names:
        return names[one]
    if chips and all(c in _CONSOLE for c in chips):
        return "Console Radio"
    if one in ("opl", "opl2", "opl3", "adlib"):
        return "AdLib Radio"
    return "Radio"


def not_this_decay(entries: dict[str, float] | None, now: float | None = None) -> dict:
    """``{id: when}`` (``SubsonicState.not_this``) → ``{id: 1 … 0}``: 1 just
    now, falling linearly to 0 at ``NOT_THIS_DAYS``."""
    from soniqboom.core.subsonic_state import NOT_THIS_DAYS
    if not entries:
        return {}
    now = time.time() if now is None else now
    span = NOT_THIS_DAYS * 86400.0
    out = {}
    for tid, ts in entries.items():
        try:
            d = 1.0 - (now - float(ts)) / span
        except (TypeError, ValueError):
            continue
        if d > 0:
            out[tid] = min(1.0, d)
    return out


def _weight(tid, ratings, play_stats, stars, not_this, recent) -> tuple[float, bool]:
    """(weight, last tier?) of one candidate."""
    w = 1.0
    r = ratings.get(tid) or 0
    if r > 3:
        w += _W_RATING * (r - 3)
    st = play_stats.get(tid)
    if st:
        n = st.get("count") if isinstance(st, dict) else 0
        if isinstance(n, (int, float)) and n > 0:
            w += _W_PLAYS * math.log1p(n)
    if tid in stars:
        w += _W_STAR
    rec = tid in recent
    if rec:
        w -= _RECENT_PENALTY
    nt = not_this.get(tid)
    if nt:
        w -= _W_NOT_THIS * nt
        rec = rec or nt >= NOT_THIS_HOLD
    if w <= _W_FLOOR:
        return _W_FLOOR, True
    return w, rec


class _Queue:
    """One side of a deal (own / online): its entries ``(sort key, tier,
    track, artist)`` best first, and those set aside once their artist
    reached ``_MAX_PER_ARTIST`` (never varied again — kept in order for a
    relaxed pick)."""

    __slots__ = ("main", "capped")

    def __init__(self, entries: list) -> None:
        self.main = entries
        self.capped: list = []

    def take(self, per_artist: dict, last_art, last_tier: int, strict: bool,
             allow_last: bool) -> dict | None:
        """The best entry this pass allows (removed), else None.  ``strict``:
        one that keeps the deal varied (artist below the cap, not the one
        just dealt); otherwise the best entry left.  ``allow_last``: the
        last tier too."""
        main = self.main
        if strict:
            i = 0
            while i < len(main):
                e = main[i]
                if e[1] >= last_tier and not allow_last:
                    return None
                art = e[3]
                if art and per_artist.get(art, 0) >= _MAX_PER_ARTIST:
                    bisect.insort(self.capped, main.pop(i), key=_order)
                    continue
                if art and art == last_art:
                    i += 1
                    continue
                return main.pop(i)[2]
            return None
        heads = [q for q in (main, self.capped) if q]
        if not heads:
            return None
        q = min(heads, key=lambda q: _order(q[0]))
        if q[0][1] >= last_tier and not allow_last:
            return None
        return q.pop(0)[2]


def _order(e) -> tuple:
    return (e[1], e[0])


# The passes of one pick, in order: varied and not the last tier; any but
# the last tier; then the last tier (varied, then any).  Each pass tries the
# slot's own queue first, then the other — so variety and the last tier come
# before the 3-of-4 own rule.
_PASSES = ((True, False), (False, False), (True, True), (False, True))


def build_station(kind: str, *, candidates: list[dict], ratings=None, play_stats=None,
                  stars=None, not_this=None, recent_ids: Iterable[str] = (),
                  own_ids=None, scope: str = "all", limit: int = 30,
                  rng: random.Random | None = None, prefer=(),
                  avoid_songs: Iterable[str] = ()) -> list[dict]:
    """Deal up to ``limit`` of ``candidates`` (track dicts) for a station.

    ``ratings`` id → 0–5, ``play_stats`` id → ``{"count"}``, ``stars`` ids
    (♥), ``not_this`` id → decay 0–1 (``not_this_decay``), ``recent_ids``
    the last plays.  ``own_ids`` (``in``-testable) marks own music: in
    scope ``all`` a ``library`` station deals ``OWN_OF_FOUR`` own tunes of
    every four while own candidates remain that keep the deal varied and
    are not of the last tier (D11).  ``prefer``: id sets dealt before the
    rest, in order (a new account's compo winners, then its most-held
    composers).  ``_MAX_PER_ARTIST`` and "never the same artist twice in a
    row" hold while any candidate outside the last tier keeps them
    (``_PASSES``); the last tier (recent plays, a fresh "Not this") comes
    after every other candidate.  No candidate of a song in
    ``avoid_songs`` (the last play's, the queued ones') is dealt, and one
    copy of each song (``one_per_song``)."""
    candidates = one_per_song(candidates, avoid_songs)
    ratings = ratings or {}
    play_stats = play_stats or {}
    stars = stars or ()
    not_this = not_this or {}
    rng = rng or random.Random()
    recent = set(recent_ids)
    prefer = [p for p in prefer if p]
    normal, last = len(prefer), len(prefer) + 1
    own_first = scope == "all" and kind == "library" and bool(own_ids)
    sides: tuple[list, list] = ([], [])
    seen: set = set()
    rand = rng.random
    for t in candidates:
        tid = t.get("id")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        w, is_last = _weight(tid, ratings, play_stats, stars, not_this, recent)
        if is_last:
            tier = last
        else:
            tier = next((i for i, p in enumerate(prefer) if tid in p), normal)
        u = rand() or 1e-300
        entry = (-(math.log(u) / w), tier, t, _norm(t.get("artist")))   # (smaller: better)
        sides[1 if own_first and tid not in own_ids else 0].append(entry)
    queues = []
    for side in sides:
        side.sort(key=_order)
        queues.append(_Queue(side))
    out: list[dict] = []
    per_artist: dict[str, int] = {}
    last_art = None
    while len(out) < limit:
        if own_first and len(out) % 4 >= OWN_OF_FOUR:
            order = (queues[1], queues[0])
        else:
            order = (queues[0], queues[1])
        t = None
        for strict, allow_last in _PASSES:
            for q in order:
                t = q.take(per_artist, last_art, last, strict, allow_last)
                if t is not None:
                    break
            if t is not None:
                break
        if t is None:
            break
        out.append(t)
        art = _norm(t.get("artist"))
        if art:
            per_artist[art] = per_artist.get(art, 0) + 1
        last_art = art
    return out


# ── The candidate sets (memoised per library view) ──────────────────────────

_POP: "OrderedDict[tuple, _Pop]" = OrderedDict()      # (view key, scope) → _Pop
_SETS: "OrderedDict[tuple, _Pop]" = OrderedDict()     # (view key, scope, kind, key) → _Pop
_LIST: "OrderedDict[tuple, dict]" = OrderedDict()     # (view key, scope) → listed stations
_DEEP: "OrderedDict[tuple, tuple]" = OrderedDict()    # (uid, plays, view key, scope) → pool
_POP_MAX, _SETS_MAX, _LIST_MAX, _DEEP_MAX = 6, 48, 12, 64


def clear() -> None:
    """Forget every memo (tests)."""
    for m in (_POP, _SETS, _LIST, _DEEP):
        m.clear()


def _lru_get(memo: OrderedDict, key):
    hit = memo.get(key)
    if hit is not None:
        memo.move_to_end(key)
    return hit


def _lru_put(memo: OrderedDict, key, value, cap: int):
    memo[key] = value
    memo.move_to_end(key)
    while len(memo) > cap:
        memo.popitem(last=False)
    return value


class _Pop:
    """A station's tunes the account's lists show and auto-play may deal, as
    own (``own``) and online-collection (``online``) parts — sets (read
    only: they may be ``view_scope``'s own), and tuples of them to sample
    from (made on first use)."""

    __slots__ = ("own", "online", "_own_t", "_online_t")

    def __init__(self, own, online) -> None:
        self.own, self.online = own, online
        self._own_t = self._online_t = None

    @property
    def own_t(self) -> tuple:
        if self._own_t is None:
            self._own_t = tuple(self.own)
        return self._own_t

    @property
    def online_t(self) -> tuple:
        if self._online_t is None:
            self._online_t = tuple(self.online)
        return self._online_t

    def __len__(self) -> int:
        return len(self.own) + len(self.online)

    def __contains__(self, tid) -> bool:
        return tid in self.own or tid in self.online

    def narrowed(self, ids) -> "_Pop":
        """The part of this population in ``ids`` (a set)."""
        if not ids:
            return _Pop(frozenset(), frozenset())
        return _Pop(ids & self.own, ids & self.online)

    def ids(self):
        return itertools.chain(self.own, self.online)


def view_key(store) -> tuple:
    """What a population depends on besides the scope: the browse state, the
    search indexes, "Hide duplicates", the availability Hide / swap / skip
    state, the account's library access, the catalogue registry."""
    from soniqboom.core import access, availability, catalogue, skip_rules
    acc = access.current()
    # (the store itself, not its id: a memo entry keeps it alive, so a later
    # store at the same address can't meet an old entry)
    return (store, store._browse_seq, getattr(store, "_search_seq", 0),
            view_scope.dedup_on(store), availability.hide_token(store),
            availability.swap_token(store), None if acc is None else acc.token(store),
            availability.token(store), skip_rules.marks_gen(), catalogue.generation())


def population(store, scope: str, vkey: tuple | None = None) -> _Pop:
    """The scope's tunes a station may deal: what the account's lists show
    (``view_scope.invisible`` left out) that auto-play may play
    (``availability.unplayable`` left out).  In ``all`` every track not of
    an online collection counts as own.  Memoised per ``view_key``."""
    from soniqboom.core import availability
    vkey = vkey or view_key(store)
    hit = _lru_get(_POP, (vkey, scope))
    if hit is not None:
        return hit
    inv = view_scope.invisible(store)
    unpl = availability.unplayable(store)
    bad = (inv | unpl) if (inv and unpl) else (inv or unpl or ())
    online = view_scope.ids(store, "online") or frozenset()
    none: frozenset = frozenset()
    if scope == "online":
        pop = _Pop(none, online - bad if bad else online)
    else:
        own = view_scope.ids(store, "mine") or none
        if scope == "all" and len(own) + len(online) != len(store._tracks):
            own = store._tracks.keys() - online     # (a track of neither kind: own)
        pop = _Pop(own - bad if bad else own,
                   none if scope == "mine" else (online - bad if bad else online))
    return _lru_put(_POP, (vkey, scope), pop, _POP_MAX)


def _ns(store):
    return types.SimpleNamespace(tracks=store._tracks)


NAMES_SAMPLE = 800          # tunes a station's names are counted over


def top_names(store, ids, k: int = NAMES_N) -> list[str]:
    """The ``k`` composers holding most of ``ids`` (counted over at most
    ``NAMES_SAMPLE`` of them — ``core/home._top_names``)."""
    from soniqboom.core import home
    return home._top_names(_ns(store), ids, k, NAMES_SAMPLE)


def _chip_ids(store, key: str) -> set | None:
    """The tunes of a platform station's chips (None: not a station key)."""
    from soniqboom.core import home
    chips = dict(home.MIX_GROUPS).get(key)
    if chips is None:
        return None
    ids: set = set()
    for c in chips:
        s = store._tag_chip.get(c)
        if s:
            ids |= s
    return ids


def kind_set(store, scope: str, kind: str, key: str = "", vkey=None) -> _Pop | None:
    """A ``library`` / ``platform`` / ``winners`` station's tunes (``deep``
    is the account's: ``deep_pool``) — None for an unknown platform key.
    Memoised per ``view_key``; read while the search indexes are being built
    (``store._sx_todo``) a platform / winners set is not kept."""
    vkey = vkey or view_key(store)
    pop = population(store, scope, vkey)
    if kind == "library":
        return pop
    mkey = (vkey, scope, kind, key)
    hit = _lru_get(_SETS, mkey)
    if hit is not None:
        return hit
    if kind == "platform":
        ids = _chip_ids(store, key)
        if ids is None:
            return None
    elif kind == "winners":
        ids = store._tag_place.get(1) or set()
    else:
        return None
    out = pop.narrowed(ids)
    if store._sx_todo is None:
        _lru_put(_SETS, mkey, out, _SETS_MAX)
    return out


def deep_pool(store, uid: str, scope: str, vkey=None) -> tuple[_Pop, list[str]]:
    """Deep cuts for ``uid``: the scope's unplayed tunes of the account's
    ``DEEP_COMPOSERS`` most-played composers (by plays of the tracks it
    sees; a tune's composer, else its artist), and those composers' names,
    most played first.  One musician's spellings ("Rob Hubbard", HVSC's
    "Hubbard Rob") are one composer when the identities are built
    (``store.composer_index_built``), else each tag is its own.  Memoised per
    account, play clock and identities."""
    from soniqboom.core.composers import is_placeholder
    vkey = vkey or view_key(store)
    people = store.composer_index_built()
    mkey = (uid, store._play_seq, vkey, scope, people.version if people is not None else 0)
    hit = _lru_get(_DEEP, mkey)
    if hit is not None:
        return hit
    from soniqboom.core import access
    stats = store.play_stats_view(uid) if uid is not None else {}
    tracks = store._tracks
    acc = access.current()
    hidden = acc.hidden_ids(store) if acc is not None else None
    cnt: Counter = Counter()
    spell: dict = {}
    who: dict = {}                      # tag → the musician of that name (None: not one we know)
    persons: dict = {}                  # composer → the musician
    tags: dict = {}                     # composer → the tags played
    for tid, st in list(stats.items()):
        t = tracks.get(tid)
        if not t or not isinstance(st, dict) or (hidden and tid in hidden):
            continue                    # (a hidden track's plays name nobody — core/access.py)
        name = (t.get("composer") or t.get("artist") or "").strip()
        if not name or is_placeholder(name):
            continue
        tag = name.lower()
        if tag not in who:
            who[tag] = people.find(name) if people is not None else None
        # (a band can have a musician's name: only a track of theirs counts)
        person = who[tag] if who[tag] is not None and tid in who[tag].ids else None
        k = tag if person is None else ("person", person.key)
        cnt[k] += int(st.get("count") or 0) or 1
        spell.setdefault(k, name if person is None else person.name)
        if person is None:
            tags.setdefault(k, set()).add(tag)
        else:
            persons[k] = person
    top = [k for k, _n in cnt.most_common(DEEP_COMPOSERS)]
    ids: set = set()
    comp = store._tag_composer if store._sx_todo is None else {}
    for k in top:
        if k in persons:
            ids |= persons[k].ids
        for tag in tags.get(k, ()):
            for idx in (store._tag_artist, comp):
                s = idx.get(tag)
                if s:
                    ids |= s
    if stats and ids:
        ids = {i for i in ids if i not in stats and i in tracks}
        # (another file of a played song is no deep cut either)
        played = songs_of(store, stats)
        if played:
            ids = {i for i in ids if song_of(tracks.get(i)) not in played}
    out = (population(store, scope, vkey).narrowed(ids), [spell[k] for k in top])
    return _lru_put(_DEEP, mkey, out, _DEEP_MAX)


def _entry(kind: str, key: str, label: str, part: _Pop, names=None) -> dict:
    return {"kind": kind, "key": key, "label": label, "total": len(part),
            "names": names if names is not None else []}


def _listed(store, scope: str, vkey) -> dict:
    """The account-free part of ``station_list``: Library Radio, the
    platform stations, the compo winners."""
    from soniqboom.core import home
    out: dict = {"library": None, "platform": [], "winners": None}
    pop = population(store, scope, vkey)
    if len(pop) >= STATION_MIN:
        out["library"] = _entry("library", "library", LABELS["library"], pop,
                                top_names(store, pop.ids()))
    if store._sx_todo is not None:                  # (chips / places not built yet)
        return out
    plats = []
    for key, _chips in home.MIX_GROUPS:
        part = kind_set(store, scope, "platform", key, vkey)
        if part is not None and len(part) >= home.MIX_MIN:
            plats.append(_entry("platform", key, platform_label(key), part,
                                top_names(store, part.ids())))
    plats.sort(key=lambda e: -e["total"])
    out["platform"] = plats[:home.MIX_MAX]
    win = kind_set(store, scope, "winners", WINNERS_KEY, vkey)
    if win is not None and len(win) >= STATION_MIN:
        out["winners"] = _entry("winners", WINNERS_KEY, LABELS["winners"], win,
                                top_names(store, win.ids()))
    return out


def station_list(store, uid: str | None, scope: str) -> list[dict]:
    """The stations ``scope`` holds for the bound account (``/api/smart/
    stations``' items): ``[{kind, key, label, total, names}]`` — Library
    Radio (≥ ``STATION_MIN`` tunes), Deep cuts (``uid``'s, ≥
    ``STATION_MIN``), a platform station per ``home.MIX_GROUPS`` group
    (≥ ``home.MIX_MIN``, the ``home.MIX_MAX`` largest), the compo winners
    (≥ ``STATION_MIN``).  The account-free part is memoised per
    ``view_key`` and scope (not while the search indexes are being built),
    Deep cuts per account and play clock.  On the event loop."""
    scope = view_scope.normalize(scope) or "all"
    vkey = view_key(store)
    lkey = (vkey, scope)
    base = _lru_get(_LIST, lkey)
    if base is None:
        base = _listed(store, scope, vkey)
        if store._sx_todo is None:
            _lru_put(_LIST, lkey, base, _LIST_MAX)
    out = []
    if base["library"]:
        out.append(base["library"])
    if uid is not None:
        part, names = deep_pool(store, uid, scope, vkey)
        if len(part) >= STATION_MIN:
            out.append(_entry("deep", "deep", LABELS["deep"], part, names[:NAMES_N]))
    out.extend(base["platform"])
    if base["winners"]:
        out.append(base["winners"])
    return [{**e, "names": list(e["names"])} for e in out]


def _sample(seq, k: int, rng: random.Random) -> list:
    return list(seq) if len(seq) <= k else rng.sample(seq, k)


def _sample2(a, b, k: int, rng: random.Random) -> list:
    """``k`` drawn uniformly from the sequences ``a`` and ``b`` together
    (without joining them: a draw of positions)."""
    na = len(a)
    if na + len(b) <= k:
        return [*a, *b]
    return [a[i] if i < na else b[i - na] for i in rng.sample(range(na + len(b)), k)]


def station_pool(store, uid: str | None, kind: str, *, key: str = "", scope: str = "all",
                 q_ids=None, exclude=(), rng: random.Random | None = None,
                 new_account: bool = False, vkey=None):
    """A station's candidates: ``(track dicts, own ids, prefer)`` for
    ``build_station`` — at most ``SAMPLE_MAX`` of the station's tunes,
    drawn uniformly (in ``all``, a ``library`` station's sample is
    ``OWN_SAMPLE`` own + the rest online), ``q_ids`` (a set: a search the
    station is narrowed to) and ``exclude`` (ids already queued) left out.
    ``new_account`` (no plays, no ratings): the compo winners first, then
    the most-held composers of the sample (``prefer``).  None for an
    unknown station."""
    rng = rng or random.Random()
    vkey = vkey or view_key(store)
    if kind == "deep":
        part = deep_pool(store, uid, scope, vkey)[0]
    else:
        part = kind_set(store, scope, kind, key, vkey)
        if part is None:
            return None
    if q_ids is not None:
        part = part.narrowed(q_ids)
    excl = set(exclude or ())
    extra = len(excl)

    def kept(got: list, k: int) -> list:
        return [i for i in got if i not in excl][:k] if excl else got
    if scope == "all" and kind == "library":
        # (own music its share of the sample — the online part's unused
        # share to it and back)
        n_own = min(len(part.own), SAMPLE_MAX - min(len(part.online), SAMPLE_MAX - OWN_SAMPLE))
        ids = (kept(_sample(part.own_t, n_own + extra, rng), n_own)
               + kept(_sample(part.online_t, SAMPLE_MAX - n_own + extra, rng),
                      SAMPLE_MAX - n_own))
    else:
        ids = kept(_sample2(part.own_t, part.online_t, SAMPLE_MAX + extra, rng), SAMPLE_MAX)
    prefer: list = []
    if new_account and kind in ("library", "platform"):
        win = kind_set(store, scope, "winners", WINNERS_KEY, vkey)
        if win is not None:
            win = part.narrowed(win.own | win.online)      # (the station's, ``q`` too)
        wins = [i for i in _sample(tuple(win.ids()), NEW_WINNERS, rng)
                if i not in excl] if win else []
        if wins:
            have = set(ids)
            ids.extend(i for i in wins if i not in have)
            prefer.append(set(wins))
    tracks = store._tracks
    rows = [t for t in (tracks.get(i) for i in ids) if t]
    if new_account and kind in ("library", "platform"):
        from soniqboom.core.composers import is_placeholder
        cnt: Counter = Counter()
        for t in rows:
            n = (t.get("composer") or t.get("artist") or "").strip()
            if n and not is_placeholder(n):
                cnt[n.lower()] += 1
        held = {k for k, _n in cnt.most_common(NEW_COMPOSERS)}
        if held:
            prefer.append({t["id"] for t in rows if (t.get("composer") or t.get("artist")
                                                       or "").strip().lower() in held})
    return rows, part.own, prefer
