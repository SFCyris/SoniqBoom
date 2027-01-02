# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The order of the web browse lists (``api/library.py``): names that begin
with a letter first, the rest ("#": digits, punctuation, symbols) after
them — and the Albums / Artists / Composers sorts.

* ``name_key(s)`` — ``(bucket, folded, casefolded, s)``: bucket 0 when the
  first character (leading blanks skipped) is a letter of any script
  (``unicodedata`` category L…), else 1; then the name with its accents
  folded away ("Ångström" sorts under A, "Łódź" under L) and case-folded; no
  article is stripped.  Letters of other scripts (日本) sort after Z, by code
  point.  The A–Z rails' initials: ``view_scope.js`` ``listInitial``.
* ``web_order(rows, field)`` — ``rows`` in that order, the catch-all rows
  (``label``: "[No Artist]" …) last as they came.  A new list, memoised by
  the identity of ``rows``: the same object while the caller's rows are,
  so the lists' ETags hold.
* ``album_fields(store, rows, inv, scope)`` — the Albums rows' ``added`` (the
  newest ``added_at`` of the album's shown tracks) and ``year`` (its
  representative's).
* ``album_sorted`` / ``name_sorted`` — the ``sort=`` orders.

Only the web lists use this: the store's aggregates (and with them the
Subsonic and DLNA lists) keep their ``.lower()`` order.  Years are not
re-ordered (newest first, as before)."""
from __future__ import annotations

import hashlib
import unicodedata
from collections import OrderedDict
from operator import itemgetter

ALBUM_SORTS = ("az", "added", "played", "plays", "year", "random")
NAME_SORTS = ("az", "tunes", "played")
# (the sorts that read the account's plays: never behind the shared ETag)
PER_ACCOUNT = frozenset(("played", "plays"))

_MEMO_MAX = 256
_order_memo: "OrderedDict" = OrderedDict()      # (id(rows), field) → (rows, out)


# Latin letters NFKD leaves whole (no combining mark to strip), folded by hand
# so they sort beside their base letter ("Łódź" under L, "Øresund" under O).
_LATIN_EXTRA = str.maketrans({"ł": "l", "ø": "o", "æ": "ae", "œ": "oe", "đ": "d",
                              "ð": "d", "þ": "th", "ı": "i", "ħ": "h", "ŧ": "t"})


def _fold(cf: str) -> str:
    if cf.isascii():
        return cf
    return "".join(c for c in unicodedata.normalize("NFKD", cf.translate(_LATIN_EXTRA))
                   if not unicodedata.combining(c))


def name_key(s) -> tuple:
    """The letters-first sort key of a list name (see the module doc)."""
    if not isinstance(s, str):
        s = "" if s is None else str(s)
    t = s.lstrip()
    first = t[:1]
    if first.isascii():                         # ("" too: the "#" bucket)
        bucket = 0 if first.isalpha() else 1
    else:
        bucket = 0 if unicodedata.category(first)[0] == "L" else 1
    cf = t.casefold()
    return (bucket, _fold(cf), cf, s)


def _remember(key, rows, out):
    _order_memo[key] = (rows, out)
    _order_memo.move_to_end(key)
    while len(_order_memo) > _MEMO_MAX:
        _order_memo.popitem(last=False)
    return out


def _recall(key, rows):
    hit = _order_memo.get(key)
    if hit is not None and hit[0] is rows:
        _order_memo.move_to_end(key)
        return hit[1]
    return None


def _split(rows: list) -> tuple[list, list]:
    named, labels = [], []
    for r in rows:
        (labels if r.get("label") else named).append(r)
    return named, labels


def web_order(rows: list, field: str) -> list:
    """``rows`` (dicts naming ``field``) letters first, the label rows last."""
    key = ("az", id(rows), field)
    hit = _recall(key, rows)
    if hit is not None:
        return hit
    named, labels = _split(rows)
    named.sort(key=lambda r: name_key(r.get(field)))
    return _remember(key, rows, named + labels)


def _seed_key(seed: int):
    from soniqboom.core.shuffle_order import normalize_seed
    prefix = normalize_seed(seed).to_bytes(8, "big")
    sha1 = hashlib.sha1

    def k(name) -> bytes:
        return sha1(prefix + str(name).encode("utf-8", "surrogatepass"),
                    usedforsecurity=False).digest()
    return k


# ── Albums ────────────────────────────────────────────────────────────────

# Per browse state: each album's newest ``added_at`` over all its tracks,
# filled as lists ask ({album key: added}).
_added_memo: dict = {"key": None, "store": None, "max": {}}
_ADDED = itemgetter("added_at")


def _max_added(tracks: dict, ids) -> int:
    """The newest ``added_at`` of ``ids`` (as ``_sorted_added_at`` keys it:
    none → 0)."""
    if not ids:
        return 0
    try:                                        # (C only: the usual int values)
        v = max(map(_ADDED, map(tracks.__getitem__, ids)))
        if type(v) is int:
            return v
    except (KeyError, TypeError):               # (a missing / None / odd value)
        pass
    from soniqboom.core.store import _added_value
    return max((_added_value(tracks[t]) for t in ids if t in tracks), default=0)


def _album_max(store) -> dict:
    """``{album key: _max_added over every track of the album}``, filled by
    ``album_fields`` as lists ask — one per browse state."""
    memo = _added_memo
    if memo["key"] != store._browse_seq or memo["store"] is not store:
        memo["key"], memo["store"], memo["max"] = store._browse_seq, store, {}
    return memo["max"]


def _year(t: dict):
    y = t.get("year")
    if type(y) is int and 0 < y < 10000:        # (the usual case, without the parse)
        return y
    from soniqboom.core.store import _agg_year
    return _agg_year(t)


def album_fields(store, rows: list, inv, scope) -> list:
    """Give each album row (``aggregate_albums``' — ``album``, ``track_id``)
    ``added`` (newest ``added_at`` of the album's tracks the list shows: not
    in ``inv``, and in ``scope`` — the artist's / album artist's ids — when
    given; 0 for none) and ``year`` (the representative's, as the Years list
    counts it; None for none).  The rows are changed in place (the caller's
    own copies); returned."""
    tracks = store._tracks
    tag_album = store._tag_album
    amax = _album_max(store)
    for r in rows:
        if r.get("label"):
            continue
        k = (r.get("album") or "").lower()
        tids = tag_album.get(k)
        if not tids:
            added = 0
        elif scope is not None or (inv and not inv.isdisjoint(tids)):
            members = tids if scope is None else tids & scope
            added = _max_added(tracks, members.difference(inv) if inv else members)
        else:
            added = amax.get(k)
            if added is None:
                added = amax[k] = _max_added(tracks, tids)
        r["added"] = added
        t = tracks.get(r.get("track_id"))
        r["year"] = _year(t) if t else None
    return rows


# The per-account sorts: one slot per (account, list, sort), valid while the
# rows are the same object and the store's play counter has not moved.
_plays_memo: "OrderedDict" = OrderedDict()


def _plays_recall(key, rows, seq):
    hit = _plays_memo.get(key)
    if hit is not None and hit[0] is rows and hit[1] == seq:
        _plays_memo.move_to_end(key)
        return hit[2]
    return None


def _plays_remember(key, rows, seq, out):
    _plays_memo[key] = (rows, seq, out)
    _plays_memo.move_to_end(key)
    while len(_plays_memo) > _MEMO_MAX:
        _plays_memo.popitem(last=False)
    return out


def _album_plays(store, uid, inv, scope) -> dict:
    """``{album key: (plays, last played)}`` of account ``uid``'s plays of
    the tracks the list shows."""
    out: dict = {}
    if uid is None:
        return out
    tracks = store._tracks
    for tid, st in store.play_stats_view(uid).items():
        if not isinstance(st, dict) or (inv and tid in inv) or (scope is not None
                                                                 and tid not in scope):
            continue
        t = tracks.get(tid)
        if t is None:
            continue
        k = (t.get("album") or "").strip().lower()
        if not k:
            continue
        n, last = out.get(k, (0, 0))
        out[k] = (n + _int(st.get("count")), max(last, _int(st.get("last_played"))))
    return out


def _int(v) -> int:
    """A play stat as an int (0 for none or anything else)."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)) and v == v:
        return int(v)
    return 0


def album_sorted(store, rows: list, sort: str, *, uid=None, seed: int = 0,
                 inv=None, scope=None) -> list:
    """``rows`` (with ``album_fields``) in ``sort`` order — the label row
    last; ties in letters-first order.  Memoised by the identity of ``rows``
    (one slot per sort; ``random`` per seed too; ``played`` / ``plays`` per
    account and while the store's play counter holds).

    * ``added``: newest first; ``year``: newest first, no year last;
    * ``played``: the last played first, ``plays``: the most played first —
      the albums without a play of the account after them, newest first;
    * ``random``: a permutation fixed by ``seed``."""
    if sort not in ALBUM_SORTS or sort == "az":
        return web_order(rows, "album")
    per = sort in PER_ACCOUNT
    memo_key = (sort, id(rows), seed if sort == "random" else uid if per else None)
    seq = getattr(store, "_play_seq", 0)
    hit = _plays_recall(memo_key, rows, seq) if per else _recall(memo_key, rows)
    if hit is not None:
        return hit
    named, labels = _split(web_order(rows, "album"))    # (the A–Z order: the ties')
    if sort == "added":
        named.sort(key=lambda r: -(r.get("added") or 0))
    elif sort == "year":
        named.sort(key=lambda r: (r.get("year") is None, -(r.get("year") or 0)))
    elif sort == "random":
        k = _seed_key(seed)
        named.sort(key=lambda r: k((r.get("album") or "").casefold()))
    else:
        plays = _album_plays(store, uid, inv, scope)
        none = (0, 0)
        named.sort(key=lambda r: -(r.get("added") or 0))
        if sort == "plays":             # (most played, then the last played)
            named.sort(key=lambda r: tuple(-x for x in plays.get(
                (r.get("album") or "").lower(), none)))
        else:                           # (the last played, then the most played)
            named.sort(key=lambda r: tuple(-x for x in reversed(plays.get(
                (r.get("album") or "").lower(), none))))
        return _plays_remember(memo_key, rows, seq, named + labels)
    return _remember(memo_key, rows, named + labels)


# ── Artists, album artists, composers ─────────────────────────────────────

def _name_plays(store, uid, inv, field: str, rows: list) -> dict:
    """``{id(row): plays}`` of account ``uid`` per row of an Artists (``field``
    ``artist``; a folded scene musician's row — ``composer`` — counts his
    page's tracks), Album Artists (``album_artist``) or Composers
    (``composer``) list — only tracks the list shows (not in ``inv``)."""
    if uid is None:
        return {}
    from soniqboom.core.store import _name_counts
    view = store.play_stats_view(uid)
    if not view:
        return {}
    tracks = store._tracks
    played = {tid: _int(st.get("count")) for tid, st in view.items()
              if isinstance(st, dict) and not (inv and tid in inv) and tid in tracks}
    pkeys = played.keys()
    by_key: dict = {}
    if field in ("artist", "album_artist"):
        for tid, n in played.items():
            for k in _name_counts(tracks[tid].get(field)):
                by_key[k] = by_key.get(k, 0) + n
    comp = None
    out: dict = {}
    for r in rows:
        if r.get("label"):
            continue
        cname = r.get("composer") if field != "album_artist" else None
        if cname:
            if comp is None:
                comp = {name: ids for name, ids in store._facet_sets("composer").values()}
            ids = comp.get(cname)
            if ids:
                # (the set operation iterates the smaller side, in C)
                out[id(r)] = sum(played[t] for t in (pkeys & ids))
        else:
            out[id(r)] = by_key.get((r.get(field) or "").strip().lower(), 0)
    return out


def name_sorted(store, rows: list, field: str, sort: str, *, uid=None, inv=None) -> list:
    """An Artists / Album Artists / Composers list in ``sort`` order: ``az``
    (letters first), ``tunes`` (most tracks first) or ``played`` (the
    account's most played first; the rest after them) — ties letters first,
    the label row last.  Memoised as ``album_sorted``."""
    if sort not in NAME_SORTS or sort == "az":
        return web_order(rows, field)
    seq = getattr(store, "_play_seq", 0)
    if sort == "tunes":
        key = ("tunes", id(rows), field)
        hit = _recall(key, rows)
    else:
        key = ("played", id(rows), field, uid)
        hit = _plays_recall(key, rows, seq)
    if hit is not None:
        return hit
    named, labels = _split(web_order(rows, field))      # (the A–Z order: the ties')
    if sort == "tunes":
        named.sort(key=lambda r: -(r.get("count") or 0))
        return _remember(key, rows, named + labels)
    plays = _name_plays(store, uid, inv, field, named)
    named.sort(key=lambda r: -plays.get(id(r), 0))
    return _plays_remember(key, rows, seq, named + labels)
