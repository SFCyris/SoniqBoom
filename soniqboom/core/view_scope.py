# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The library scopes a view can be narrowed to: *My music* (``mine`` —
the account's music folders and network shares), *Online collections*
(``online`` — the registered online collections: HVSC, Aminet, scene.org,
Modland) and *Everything* (``all``).

Home's scope switch uses them (``core/home.py``); a later library-wide view
switch reuses the same pieces.

* ``query(scope)`` — the search-box text of a scope: ``source:local,share``,
  ``source:collection`` or ``""``.  The positive forms on purpose: the
  negation ``-source:collection`` counts the same set ~7× slower.
* ``ids(store, scope)`` — the ids of the scope's tracks (None for ``all``),
  exactly what ``query(scope)`` resolves to (``store._source_ids``),
  memoised per browse state and catalogue registry.  A shared set: never
  to be changed by a caller.
* ``invisible(store)`` — the ids every web list leaves out for the bound
  account (hidden duplicates, the availability settings' Hide, library
  access) — as ``/api/tracks/count``'s ``visible`` counts.
* ``counts(store)`` — ``{scope: visible count}`` for the bound account:
  each equals ``/api/tracks/count?q=<query(scope)>``'s ``visible``.
* ``exclude_for(store, scope, hidden)`` — the ``exclude`` set a scoped web
  list (``/api/library/…?scope=``) hands the store's aggregates: ``hidden``
  plus the other scope's ids (``hidden`` itself for ``all``).  The same
  object while nothing changes, and ``suffix_of`` names it, so the
  aggregates' one-entry-per-key memos keep each scope's rows apart
  (``store._scope_sfx``).

``mine`` ∪ ``online`` = ``all`` and the two are disjoint as long as every
registered collection's key is in ``search_values.COLLECTION_SOURCES`` (a
track of an unknown collection key would be in neither — the server's own
collections are, test-guarded).

Read only on the event loop (the store's memos are kept by its owner
thread)."""
from __future__ import annotations

import re
from collections import OrderedDict

from soniqboom.core import catalogue as _catalogue

SCOPES: tuple[str, ...] = ("mine", "online", "all")

_QUERY = {"mine": "source:local,share", "online": "source:collection", "all": ""}
_SOURCES = {"mine": ("local", "share"), "online": ("collection",)}     # (the query's words)

# (store id, browse seq, catalogue generation) → {scope: frozenset}
_memo: dict = {"key": None, "ids": {}}


def normalize(scope) -> str | None:
    """``scope`` if it names one of ``SCOPES``, else None."""
    return scope if isinstance(scope, str) and scope in SCOPES else None


def query(scope: str) -> str:
    """The search-box text of ``scope`` (``""`` for ``all``)."""
    return _QUERY.get(scope, "")


_SOURCE_TERM = re.compile(r"(^|\s)-?source:")


def with_scope(q: str, scope: str) -> str:
    """``q`` narrowed to ``scope`` (the scope's predicate first) — left as
    it is when it already names a ``source:`` (or ``-source:``) itself, as
    ``view_scope.js`` ``withScope`` does."""
    sq = query(scope)
    q = (q or "").strip()
    if not sq or _SOURCE_TERM.search(q):
        return q
    return f"{sq} {q}".strip()


def ids(store, scope: str):
    """The ids of ``scope``'s tracks (``query(scope)``'s set), or None for
    ``all``.  Memoised per ``store._browse_seq`` and catalogue registry —
    never to be changed by the caller.

    The same classification as ``store._source_ids`` (each scan root by one
    member's path — ``store._path_source`` —, tracks without a scan root one
    by one), built for both scopes at once: one pass over the roots, and the
    loose tracks looked for only when the roots don't hold every track."""
    if scope not in _SOURCES:
        return None
    key = (id(store), store._browse_seq, _catalogue.generation())
    if _memo["key"] != key:
        _memo["key"], _memo["ids"] = key, _build(store)
    return _memo["ids"][scope]


# (scope, account key) → (memo key, the ``hidden`` it was made from, the
# exclude set, the store, its memo-key suffix) — least recently used first
_x_memo: "OrderedDict" = OrderedDict()
_X_MEMO_MAX = 32


def exclude_for(store, scope: str, hidden):
    """What a list of ``scope`` leaves out: ``hidden`` (the account's
    ``availability.hidden`` — offline, unplayable, outside its library
    access) and the tracks of the other scope — ``mine`` leaves out the
    online collections, ``online`` the own music; ``hidden`` itself for
    ``all`` (or an unknown scope).

    Memoised per scope and library access (``core/access.py``: an account
    that doesn't see everything has its own ``hidden`` and its own entry, so
    accounts don't replace each other's sets) on the store (by identity), its
    browse state, the catalogue registry and the identity of ``hidden``
    (both kept referenced, so no id is reused): the same object until one of
    them changes, which the store's identity-keyed aggregate memos need.
    Never to be changed by a caller."""
    if scope not in _SOURCES:
        return hidden
    from soniqboom.core import access
    other = ids(store, "online" if scope == "mine" else "mine")
    acc = access.current()
    akey = "" if acc is None else acc.key_hash
    slot = (scope, akey)
    key = (store._browse_seq, _catalogue.generation())
    m = _x_memo.get(slot)
    if m is not None and m[0] == key and m[1] is hidden and m[3] is store:
        _x_memo.move_to_end(slot)
        return m[2]
    if not other:
        out = hidden                    # (nothing of the other kind: the plain list)
    elif not hidden:
        out = other
    else:
        out = other.union(hidden)       # (a frozenset: ``other``'s type)
    sfx = "" if out is hidden else f":scope={scope}" + (f"|a{akey}" if akey else "")
    _x_memo[slot] = (key, hidden, out, store, sfx)
    _x_memo.move_to_end(slot)
    while len(_x_memo) > _X_MEMO_MAX:
        _x_memo.popitem(last=False)
    return out


def suffix_of(exclude) -> str:
    """``":scope=<scope>"`` (``|a<access key>`` for an account that doesn't
    see everything) when ``exclude`` is a set ``exclude_for`` made (by
    identity), else ``""`` — the store's aggregate memo key suffix
    (``store._scope_sfx``)."""
    for m in _x_memo.values():
        if m[2] is exclude:
            return m[4]
    return ""


def _kind(src: str) -> str:
    from soniqboom.core import search_values
    return "online" if src in search_values.COLLECTION_SOURCES else (
        "mine" if src == "local" or src in search_values.SHARE_SOURCES else "")


def _build(store) -> dict:
    from soniqboom.core.store import _path_source
    tracks = store._tracks
    parts: dict[str, list] = {"mine": [], "online": []}
    held = 0
    for tids in list(store._tag_scan_root_hash.values()):
        if not tids:
            continue
        held += len(tids)
        t = tracks.get(next(iter(tids)))
        kind = _kind(_path_source(t.get("path") if t else ""))
        if kind:
            parts[kind].append(tids)
    if held != len(tracks):
        rooted: set = set().union(*store._tag_scan_root_hash.values())
        loose: dict[str, set] = {"mine": set(), "online": set()}
        for tid in tracks.keys() - rooted:
            kind = _kind(_path_source(tracks[tid].get("path")))
            if kind:
                loose[kind].add(tid)
        for kind, extra in loose.items():
            if extra:
                parts[kind].append(extra)
    out = {}
    for kind, sets in parts.items():
        if not sets:
            out[kind] = frozenset()
        elif len(sets) == 1:
            out[kind] = frozenset(sets[0])
        else:
            out[kind] = frozenset().union(*sets)
    return out


def dedup_on(store) -> bool:
    """Whether the web lists hide duplicate copies ("Hide duplicates")."""
    return bool(store.get_config("filter_duplicates", False))


def invisible(store):
    """The ids the web lists leave out for the bound account (None: none) —
    ``store._invisible`` with the lists' own inputs.  Never to be changed."""
    from soniqboom.core import availability
    dedup = dedup_on(store)
    hidden = availability.hidden(store)
    swap = availability.primary_swap(store, dedup=dedup)
    return store._invisible(dedup, hidden, swap)


def visible_count(tids, inv) -> int:
    """How many of ``tids`` (a set) a list shows that leaves out ``inv``."""
    if not tids:
        return 0
    if not inv:
        return len(tids)
    return len(tids) - len(tids & inv)          # (C: iterates the smaller set)


def counts(store, inv=None, *, inv_given: bool = False) -> dict[str, int]:
    """``{scope: visible count}`` for the bound account — each the
    ``visible`` of ``/api/tracks/count?q=<query(scope)>``.  ``inv``: the
    caller's ``invisible(store)`` (``inv_given``), else computed here."""
    from soniqboom.core import availability
    if not inv_given:
        inv = invisible(store)
    dedup = dedup_on(store)
    out = {s: visible_count(ids(store, s), inv) for s in ("mine", "online")}
    out["all"] = store.visible_track_count(
        primary_only=dedup, exclude=availability.hidden(store),
        swap=availability.primary_swap(store, dedup=dedup))
    return out
