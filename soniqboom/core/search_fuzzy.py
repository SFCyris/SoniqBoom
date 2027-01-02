# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Near matches of a search word: the fallback of a search that found nothing
(``api.search.search_page``).

The vocabulary is the store's own text index (``TrackStore._word_index`` keys —
the words a search matches); this module adds no second vocabulary, only a
symmetric-delete lookup table over it (SymSpell-style, one delete deep): every
word and each form of it with one character deleted → the words.  A word ``w``
is within one edit (insert, delete, substitute, swap two neighbours) of ``q``
exactly when the two share an entry of that table; two edits: when some ``q'``
one edit from ``q`` shares one with ``w`` (``q'`` drawn from the edits of
``q`` over ``a-z 0-9`` and ``q``'s own letters).  Candidates are then checked
with the real distance.

Allowed distance by the length of the word looked up (``max_distance``): none
under 4 characters, 1 for 4–7, 2 for 8 or more; words of digits only are
never looked up.

The table is built lazily, the first time a search needs it, off the event
loop (``ensure``); words that appear in the index later are added as they
appear (``TrackStore._word_appeared``), words that vanish are dropped at lookup
(every candidate is checked against the live index).  An index swap or clear
(``clear_indexes``, a heal, an atomic rebuild) replaces ``_word_index``, which
the table notices (``valid``) and is built again.
"""
from __future__ import annotations

import asyncio
import threading

from soniqboom.core.store import fold_token

# Indexed word lengths (shorter: never a correction; longer: a hash, a path).
MIN_WORD = 3
MAX_WORD = 32
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def max_distance(term: str) -> int:
    """The edit distance a correction of ``term`` may have (0: not corrected)."""
    n = len(term)
    if n < 4 or term.isdigit() or n > MAX_WORD:
        return 0
    return 1 if n <= 7 else 2


def _deletes(w: str):
    return [w[:i] + w[i + 1:] for i in range(len(w))]


def osa_distance(a: str, b: str, cap: int) -> int:
    """Optimal-string-alignment distance of ``a`` and ``b`` (a swap of two
    neighbours counts one), or ``cap + 1`` once it is known to exceed ``cap``."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > cap:
        return cap + 1
    prev2 = None
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ca = a[i - 1]
        best = cur[0]
        for j in range(1, lb + 1):
            cb = b[j - 1]
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if (prev2 is not None and i > 1 and j > 1 and ca == b[j - 2]
                    and a[i - 2] == cb):
                v = min(v, prev2[j - 2] + 1)
            cur[j] = v
            if v < best:
                best = v
        if best > cap:
            return cap + 1
        prev2, prev = prev, cur
    d = prev[lb]
    return d if d <= cap else cap + 1


class FuzzyIndex:
    """The delete table of one ``_word_index`` (``wi``)."""

    def __init__(self, wi: dict) -> None:
        self.wi = wi
        self.table: dict[str, object] = {}       # key → word | list of words
        self.ready = False
        self.pending: list[str] | None = []      # words that appeared while building
        self.build_s = 0.0

    def _put(self, key: str, w: str) -> None:
        t = self.table
        cur = t.get(key)
        if cur is None:
            t[key] = w
        elif cur.__class__ is str:
            if cur != w:
                t[key] = [cur, w]
        elif w not in cur:
            cur.append(w)

    def _add(self, w: str) -> None:
        if not (MIN_WORD <= len(w) <= MAX_WORD) or w.isdigit():
            return
        self._put(w, w)
        for d in _deletes(w):
            self._put(d, w)

    def build(self, words) -> None:
        """Fill the table from ``words`` (a snapshot of the index's keys; may
        run on a worker thread — it touches only this object)."""
        import time
        t0 = time.perf_counter()
        for w in words:
            self._add(w)
        self.build_s = time.perf_counter() - t0

    def add(self, w: str) -> None:
        """``w`` became an index word (the store's owner thread)."""
        if self.ready:
            self._add(w)
        elif self.pending is not None:
            self.pending.append(w)

    def finish(self) -> None:
        for w in self.pending or ():
            self._add(w)
        self.pending = None
        self.ready = True

    def _words_at(self, keys) -> set[str]:
        t = self.table
        out: set[str] = set()
        for k in keys:
            v = t.get(k)
            if v is None:
                continue
            if v.__class__ is str:
                out.add(v)
            else:
                out.update(v)
        return out

    def candidates(self, term: str, cap: int) -> list[tuple[str, int, int]]:
        """Index words within ``cap`` edits of ``term`` (not ``term`` itself)
        → ``[(word, distance, track count)]``, closest first, then the most
        tracks, then the word."""
        if cap <= 0:
            return []
        keys = {term, *_deletes(term)}
        if cap >= 2:
            letters = _ALPHABET + "".join(sorted(set(term) - set(_ALPHABET)))
            n = len(term)
            near: set[str] = set(_deletes(term))
            for i in range(n - 1):
                near.add(term[:i] + term[i + 1] + term[i] + term[i + 2:])
            for i in range(n + 1):
                head, tail = term[:i], term[i:]
                for c in letters:
                    near.add(head + c + tail)
                    if i < n:
                        near.add(head + c + term[i + 1:])
            near.discard(term)
            for q in near:
                keys.add(q)
                keys.update(_deletes(q))
        wi = self.wi
        out = []
        for w in self._words_at(keys):
            if w == term:
                continue
            ids = wi.get(w)
            if not ids:
                continue                        # (vanished since it was added)
            d = osa_distance(term, w, cap)
            if d <= cap:
                out.append((w, d, len(ids)))
        out.sort(key=lambda c: (c[1], -c[2], c[0]))
        return out


_build_lock = threading.Lock()


def valid(store) -> FuzzyIndex | None:
    """The store's table when it is built for its live ``_word_index``."""
    fz = getattr(store, "_fuzzy", None)
    if fz is not None and fz.ready and fz.wi is store._word_index:
        return fz
    return None


def _start(store) -> tuple[FuzzyIndex, list[str]]:
    fz = FuzzyIndex(store._word_index)
    store._fuzzy = fz                          # (``_word_appeared`` feeds ``pending`` from here on)
    return fz, list(store._word_index)


def _install(store, fz: FuzzyIndex) -> FuzzyIndex | None:
    fz.finish()
    if store._fuzzy is not fz or fz.wi is not store._word_index:
        return valid(store)                     # (replaced or cleared meanwhile)
    return fz


def ensure_sync(store) -> FuzzyIndex:
    """The table, built now on this thread when there is none (tests, scripts)."""
    fz = valid(store)
    if fz is not None:
        return fz
    fz, words = _start(store)
    fz.build(words)
    return _install(store, fz) or fz


async def ensure(store) -> FuzzyIndex | None:
    """The table, built on a worker thread when there is none (the snapshot of
    the vocabulary is taken here, on the loop, and the words that appear while
    it builds are added after).  A build already running is awaited."""
    fz = valid(store)
    if fz is not None:
        return fz
    cur = getattr(store, "_fuzzy", None)
    task = getattr(store, "_fuzzy_task", None)
    if cur is not None and not cur.ready and task is not None and not task.done() \
            and cur.wi is store._word_index and task.get_loop() is asyncio.get_running_loop():
        return await asyncio.shield(task)
    # (else — none, done, or left pending by another, closed event loop (an
    # in-process restart): a new build on this loop)
    fz, words = _start(store)

    async def run():
        try:
            await asyncio.to_thread(fz.build, words)
        except BaseException:
            if store._fuzzy is fz:
                store._fuzzy = None             # (the next search starts a build again)
            raise
        return _install(store, fz)
    store._fuzzy_task = asyncio.ensure_future(run())
    return await asyncio.shield(store._fuzzy_task)


def needs_correction(store, token: str, words: list[str]) -> bool:
    """Whether search word ``token`` (folded, lower case) finds nothing in the
    vocabulary (``words``: the sorted ``_word_index`` keys — a search word
    matches a word it starts) and may be corrected."""
    if not max_distance(token):
        return False
    import bisect
    i = bisect.bisect_left(words, token)
    return not (i < len(words) and words[i].startswith(token))


def fold(token: str) -> str:
    return fold_token(token.lower())
