# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Best match: the relevance order of a search (``core/search_sets``).

A search's free text (the ``query`` predicate — what is left of the search box
after the field operators: ``artist:Ghost love`` ranks by "love", the
``artist:`` part only filters) is split into terms the way the search matches
it (``store._tokenize_text`` + ``fold_token``: lower-cased, accents folded).
Every listed track is given one score from the fields the text search reads,
each with a weight:

    title 8 · artist 4 · album artist 4 · album 2 ·
    composer, scene group, game and its other names 1

A term matches a word of a field EXACTLY (the whole word) or as a PREFIX (the
word starts with it — how the search finds a track).  The score compares, in
this order (the first difference decides):

1. exact title — the title's words are the query's words ("Ghost" for
   ``ghost``, "Ghost Love Score" for ``ghost love score``);
2. whole words — the largest weight of a field holding EVERY term as a
   whole word (an artist "Ghost" for ``ghost`` ranks above a title
   "Ghostbusters", which holds it only as a prefix);
3. phrase — the largest weight of a field holding the query's words next to
   each other, in order, the last one exact or a prefix (queries of two or
   more words);
4. one field — the largest weight of a field holding EVERY term (0 when the
   terms are only found spread over several fields), then how many terms
   that field holds as whole words;
5. exact field — the largest weight of a field whose words are the query's
   words (an artist "Ghost" for ``ghost``);
6. evidence — the sum, over every field and term, of the field's weight,
   doubled for a whole-word match.

Ties go newest first and then by id (descending) — the search's newest-first
order, which is also what a search without free text lists (a pure filter
such as ``format:SID year:>2020`` is not ranked).  The order is complete and
deterministic: no two tracks compare equal.

A scoped search (``SCOPES``: the phone's TITLE / ARTIST / ALBUM / GENRE /
GAME keys, ``GET /api/search/page?rank_by=<operator>``) has no free text —
its words are an operator's values (``title:"space"``).  It is ranked by those
values (``scope_terms``) with the same comparisons, judged on the fields that
operator matches only (``Ranker(terms, scope)``: title for ``title``, artist
and album artist for ``artist``, …) and with words cut as the operator cuts
them; the other fields add nothing, and a value a track holds twice counts
once.  Without ``rank_by`` an operator only filters, as above.

Cost: a dict lookup per field per track once a field value was seen in this
ranking (``Ranker`` memoises each distinct value: artists, albums and
repeated titles are analysed once) and a few substring tests to skip the
fields no term is in.  ``core/search_sets`` scores a set ``RANK_SLICE``
tracks at a time with a turn for the event loop between slices, sorts each
slice and merges them as far as a page needs.
"""
from __future__ import annotations

from soniqboom.core.store import (_SPLIT_RE, _WORD_CUT_RE, _added_value, _game_key,
                                  _game_title_hit, _tokenize_text, fold_token)

W_TITLE = 8
W_ARTIST = 4
W_ALBUM = 2
W_OTHER = 1

# (field, weight) — the fields the text search tokenises (``_tokenize_track``)
# but ``game_aliases``, a list scored per name below.
FIELDS = (("title", W_TITLE), ("artist", W_ARTIST), ("album_artist", W_ARTIST),
          ("album", W_ALBUM), ("composer", W_OTHER), ("scene_group", W_OTHER),
          ("game", W_OTHER))

# (field, weight) of the list fields scored per name: ``game_aliases``.
LISTS = (("game_aliases", W_OTHER),)

# The scopes a search without free text can be ranked by (``rank_by``):
# operator → (the predicate that holds its values — ``api.search.
# search_predicates`` —, the string fields and the list fields its predicate
# matches, with their weights).  ``genre:`` matches a track's genres
# (``store.track_genres``: derived, then its own); ``game:`` the game and its
# other names — and the title of a tune the predicate matches by its title
# (``store._game_title_hit``: ``_GAME_TITLE_FIELDS`` for that track).
SCOPES = {
    "title": ("title_match", (("title", W_TITLE),), ()),
    "artist": ("artist_match", (("artist", W_ARTIST), ("album_artist", W_ARTIST)), ()),
    "album": ("album_match", (("album", W_ALBUM),), ()),
    "genre": ("genre_match", (), (("genre_derived", W_OTHER), ("genre", W_OTHER))),
    "game": ("game", (("game", W_ALBUM),), (("game_aliases", W_ALBUM),)),
}
_GAME_TITLE_FIELDS = (("game", W_ALBUM), ("title", W_ALBUM))

_MISSING = object()


def query_terms(text: str | None) -> list[str]:
    """The terms of a search's free text, as the search matches them
    (``TrackStore._resolve_query``): lower-cased words, accents folded."""
    return [fold_token(t) for t in _tokenize_text(text or "")]


def _scope_words(v: str) -> list[str]:
    """The words of an operator's value or of a field value as the operators
    match them (``store._field_word_hits`` / ``_word_hits``): lower case,
    accents folded, cut at every character that is no letter or digit
    ("Rock’n’Roll" → rock, n, roll)."""
    return [w for w in _WORD_CUT_RE.split(_game_key(v)) if w]


def _game_words(v: str) -> list[str]:
    """``_scope_words`` without a leading "the" (the ``game:`` operator finds
    a game with and without its article)."""
    w = _scope_words(v)
    return w[1:] if len(w) > 1 and w[0] == "the" else w


def scope_terms(preds: dict, scope: str | None) -> list[str]:
    """The terms a search is ranked by for the scope ``scope`` (a ``SCOPES``
    key): the values of its predicate in ``preds`` — the operator's first
    value and every further one that must match too (an ``anyof`` group of
    one entry of that predicate: ``title:"lost" title:"space"``; a group of
    alternatives, ``title:a,b``, ranks nothing) — as the operator reads their
    words (``_scope_words``).  ``[]`` for no such scope, a search with free
    text (its free text ranks it) or no value of that operator."""
    spec = SCOPES.get(scope) if scope else None
    if spec is None or preds.get("query") or preds.get("phrase"):
        return []
    pred = spec[0]
    values = []
    if preds.get(pred) is not None:
        values.append(preds[pred])
    for group in preds.get("anyof") or ():
        if len(group) == 1 and len(group[0]) == 1 and group[0][0][0] == pred:
            values.append(group[0][0][1])
    split = _game_words if scope == "game" else _scope_words
    terms: list[str] = []
    for v in values:
        terms += split(str(v))
    return terms


def _words(v: str) -> list[str]:
    """The words of a field value as the search index holds them, folded."""
    low = v.lower()
    if low.isascii():
        return [w for w in _SPLIT_RE.split(low) if w]
    return [fold_token(w) for w in _tokenize_text(v)]


class Ranker:
    """Scores tracks for the terms ``terms`` (``query_terms``): ``key(t)`` is
    the score, ``sort_key(tid, t)`` the full, unique key of the order (larger
    first).  ``scope`` (a ``SCOPES`` key; ``terms`` from ``scope_terms``):
    only that operator's fields are scored, cut into words as the operator
    cuts them, and a value a track holds twice (an album artist equal to the
    artist, a genre both derived and its own) counts once; None (or an
    unknown key): every field the text search reads (``FIELDS``, ``LISTS``)."""

    __slots__ = ("terms", "uterms", "multi", "fields", "lists", "split", "title_game",
                 "dedup", "_memo")

    def __init__(self, terms: list[str], scope: str | None = None) -> None:
        self.terms = list(terms)
        self.uterms = tuple(dict.fromkeys(terms))
        self.multi = len(self.terms) >= 2
        spec = SCOPES.get(scope) if scope else None
        self.fields = spec[1] if spec else FIELDS
        self.lists = spec[2] if spec else LISTS
        self.split = (_words if spec is None else
                      _game_words if scope == "game" else _scope_words)
        self.title_game = scope == "game"
        self.dedup = spec is not None
        self._memo: dict = {}

    # ── one field value ──────────────────────────────────────────────────
    def _field(self, v: str):
        """``(matches, phrase, full, sum(matches))`` for field value ``v`` (a
        non-empty string) — ``matches``: per distinct term 2 (a whole word),
        1 (a word's prefix) or 0; ``phrase``: the terms next to each other
        (``_phrase``, two or more terms); ``full``: its words are the terms —
        or None when no term is in it.  Kept in ``_memo`` per value."""
        r = None
        low = v.lower()
        if not low.isascii() or any(q in low for q in self.uterms):
            words = self.split(v)
            m = []
            hit = False
            for q in self.uterms:
                best = 0
                for w in words:
                    if w == q:
                        best = 2
                        break
                    if best == 0 and w.startswith(q):
                        best = 1
                m.append(best)
                if best:
                    hit = True
            if hit:
                terms = self.terms
                r = (tuple(m), self.multi and _phrase(words, terms), words == terms, sum(m))
        self._memo[v] = r
        return r

    # ── one track ────────────────────────────────────────────────────────
    def key(self, t: dict) -> int:
        """The score of track ``t`` (larger = better), the comparisons of the
        module docstring packed into one integer."""
        title_full = whole_w = phrase_w = cover_w = cover_ex = full_w = total = 0
        memo = self._memo
        get = t.get
        fields = self.fields
        seen = None
        if self.dedup:                          # (a scope)
            seen = set()
            if self.title_game and _game_title_hit(t):
                fields = _GAME_TITLE_FIELDS
        for name, w in fields:
            v = get(name)
            if not v or v.__class__ is not str:
                continue
            r = memo.get(v, _MISSING)
            if r is _MISSING:
                r = self._field(v)
            if r is None:
                continue
            if seen is not None:
                k = v.strip().lower()
                if k in seen:
                    continue
                seen.add(k)
            m, ph, full, s = r
            if full:
                if w == W_TITLE and name == "title":
                    title_full = 1
                if w > full_w:
                    full_w = w
            if ph and w > phrase_w:
                phrase_w = w
            if 0 not in m:
                ex = m.count(2)
                if w > cover_w or (w == cover_w and ex > cover_ex):
                    cover_w, cover_ex = w, ex
                if ex == len(m) and w > whole_w:
                    whole_w = w
            total += w * s
        for lname, w in self.lists:
            names = get(lname)
            if not names or not isinstance(names, (list, tuple)):
                continue
            for v in names:
                if not v or v.__class__ is not str:
                    continue
                r = memo.get(v, _MISSING)
                if r is _MISSING:
                    r = self._field(v)
                if r is None:
                    continue
                if seen is not None:
                    k = v.strip().lower()
                    if k in seen:
                        continue
                    seen.add(k)
                m, ph, full, s = r
                if full and w > full_w:
                    full_w = w
                if ph and w > phrase_w:
                    phrase_w = w
                if 0 not in m:
                    ex = m.count(2)
                    if w > cover_w or (w == cover_w and ex > cover_ex):
                        cover_w, cover_ex = w, ex
                    if ex == len(m) and w > whole_w:
                        whole_w = w
                total += w * s
        if cover_ex > 15:
            cover_ex = 15
        if total > 0xFFFFFF:
            total = 0xFFFFFF
        return ((title_full << 44) | (whole_w << 40) | (phrase_w << 36) | (cover_w << 32)
                | (cover_ex << 28) | (full_w << 24) | total)

    def sort_key(self, tid: str, t: dict) -> tuple:
        """``(score, added, id)`` — the order is these keys, largest first."""
        return (self.key(t), _added_value(t), tid)


def _phrase(words: list[str], terms: list[str]) -> bool:
    """The terms next to each other in ``words``, in order — every one a whole
    word but the last, which may be a prefix."""
    k = len(terms)
    last = k - 1
    for i in range(len(words) - last):
        if all(words[i + j] == terms[j] for j in range(last)) and words[i + last].startswith(terms[last]):
            return True
    return False


def rank(store, ids, terms: list[str], scope: str | None = None) -> list[str]:
    """``ids`` in Best match order for ``terms`` (``scope``: as ``Ranker``'s;
    in one go — tests, small sets; ``core/search_sets`` scores large sets a
    slice at a time)."""
    r = Ranker(terms, scope)
    tracks = store._tracks
    rows = [r.sort_key(tid, tracks[tid]) for tid in ids if tid in tracks]
    rows.sort(reverse=True)
    return [row[2] for row in rows]


# ── Prominence: the tie-break of a set's first rows, per account ─────────────
#
# Best match above is lexical and the same for everyone (``core/search_sets``
# keeps one ranked order per search, shared by every account).  The first
# ``HEAD`` rows of that order are then re-sorted per request
# (``prominent_head``) — only among rows the lexical order ties:
#
# * a run of rows with the same score (``Ranker.key``) is one tie;
# * the exact-title tier is one tie as a whole: its rows share every
#   comparison but the evidence sum (6.), which no longer outranks
#   prominence there — the "small lift among exact titles";
#
# and within a tie by ``prominence``, in this order (the first difference
# decides; the lexical order, ties newest first, decides the rest):
#
# 1. derivative or package rows last — a title, a file name or the file's
#    folder with remix / rmx / cover / arranged / arr. / medley / tribute, or
#    an online collection's unopened package (``catalogue.is_package_format``);
#    not when the query itself asks for one of those words;
# 2. the account's rating (3–5 stars above an unrated row, 1–2 below it),
#    then its plays;
# 3. an own file (*My music*: ``view_scope.ids(store, "mine")``) before a
#    collection copy;
# 4. original signals, counted (``original_signals``): the HVSC composer's
#    folder (``MUSICIANS/…``) named by the query (a name word of three letters
#    or more, no article or preposition); a game (or another name of it)
#    whose words are all in the query (not in the ``game:`` scope, where every
#    row has its game); an HVSC composer's tune with either of those; a file
#    of several tunes; a compo win (``scene_place`` 1).

HEAD = 200

_DERIVATIVE_WORDS = frozenset(("remix", "remixes", "remixed", "rmx", "cover", "covers",
                               "arranged", "arr", "medley", "tribute"))


def _path_tail_words(p: str | None) -> list[str]:
    """The words of a path's file name and its folder (not the folders above:
    an artist's or a library's own folder names say nothing of one file)."""
    if not p:
        return []
    parts = str(p).replace("\\", "/").rsplit("/", 2)[-2:]
    return _scope_words(" ".join(parts))


# Words of a composer folder's name that never make it "named by the query".
_NOT_NAME_WORDS = frozenset(("the", "and", "for", "with", "von", "van", "der", "den", "die",
                             "das", "del", "les", "los", "las"))


def _name_words(v: str) -> set:
    return {w for w in _scope_words(v) if len(w) >= 3 and w not in _NOT_NAME_WORDS}


def is_derivative(t: dict, q_words=frozenset()) -> bool:
    """Is track ``t`` a derivative (a remix, a cover, an arrangement …: a word
    of ``_DERIVATIVE_WORDS`` in its title or file name) or an unopened
    package?  ``q_words``: the query's words — a derivative word the query
    holds itself marks nothing (``monty remix`` asks for remixes)."""
    from soniqboom.core.catalogue import is_package_format
    if is_package_format(t.get("format")):
        return True
    if not q_words.isdisjoint(_DERIVATIVE_WORDS):
        return False
    title = t.get("title")
    if isinstance(title, str) and not _DERIVATIVE_WORDS.isdisjoint(_scope_words(title)):
        return True
    return not _DERIVATIVE_WORDS.isdisjoint(_path_tail_words(t.get("path")))


def _game_words_of(t: dict):
    for v in (t.get("game"), *(t.get("game_aliases") or ())):
        if isinstance(v, str) and v.strip():
            w = _game_words(v)
            if w:
                yield v, w


def original_signals(t: dict, q_words, *, games: bool = True) -> tuple[int, bool, bool, bool]:
    """``(count, composer, game, original)`` — how many original signals
    track ``t`` has for a query of the words ``q_words`` (a set:
    ``_scope_words``); whether its HVSC folder's composer and its game are
    among them; ``original``: an HVSC composer's own tune of what the query
    names (its composer or its game) — the one case the head calls an
    original.
    ``games=False`` (a search ranked by the ``game:`` scope, where every row
    is matched by its game): the game is no signal."""
    from soniqboom.core.composers import hvsc_folder
    n = 0
    composer = game = False
    folder = hvsc_folder(t.get("path"))
    if folder and not q_words.isdisjoint(_name_words(folder)):
        n += 1
        composer = True
    for _v, w in (_game_words_of(t) if games else ()):
        if q_words.issuperset(w):
            n += 1
            game = True
            break
    original = bool(folder) and (composer or game)
    if original:
        n += 1                          # (the composer's own tune of it)
    try:
        if int(t.get("subsongs") or 0) > 1:
            n += 1
    except (TypeError, ValueError):
        pass
    if t.get("scene_place") in (1, "1"):
        n += 1
    return n, composer, game, original


class HeadRow:
    """One row of a prominent head: its id, score, prominence and why."""
    __slots__ = ("tid", "key", "prom", "deriv", "orig", "composer", "game", "own", "pos",
                 "rating", "plays", "original")

    def __init__(self, tid, key, prom, deriv, orig, composer, game, own, pos, rating, plays,
                 original):
        self.tid, self.key, self.prom, self.deriv = tid, key, prom, deriv
        self.orig, self.composer, self.game, self.own, self.pos = orig, composer, game, own, pos
        self.rating, self.plays, self.original = rating, plays, original


_TITLE_FULL = 1 << 44
_TIER_SHIFT = 24        # (the score without the evidence sum: ``Ranker.key``'s low bits)


def tier(key: int) -> int:
    """The lexical tier of a score: every comparison but the evidence sum."""
    return key >> _TIER_SHIFT


def _tie_of(key: int) -> int:
    # (the exact-title tier is one tie; elsewhere, an equal score)
    return -1 - tier(key) if key >= 0 and key & _TITLE_FULL else key


def query_words(terms) -> frozenset:
    """The query's words as ``_scope_words`` cuts them (``terms``: a set's
    ``terms``)."""
    return frozenset(_scope_words(" ".join(terms or ())))


def prominent_head(store, ids: list[str], terms: list[str], scope: str | None,
                   uid: str | None) -> list[HeadRow]:
    """``ids`` (the first rows of a set's Best match order, at most
    ``HEAD``) re-sorted by prominence among lexical ties, for account
    ``uid`` (see the section comment).  Each row with what decided it."""
    from soniqboom.core import view_scope
    r = Ranker(terms, scope)
    tracks = store._tracks
    ratings = store.ratings_view(uid or "")
    plays = store.play_stats_view(uid or "")
    mine = view_scope.ids(store, "mine") or frozenset()
    qw = query_words(terms)
    rows: list[HeadRow] = []
    for pos, tid in enumerate(ids):
        t = tracks.get(tid)
        if t is None:
            rows.append(HeadRow(tid, -1, (1, 0, 0, 1, 0), True, 0, False, False, False, pos,
                                0, 0, False))
            continue
        k = r.key(t)
        deriv = is_derivative(t, qw)
        orig, comp, game, first = original_signals(t, qw, games=scope != "game")
        try:
            rating = int(ratings.get(tid) or 0)
        except (TypeError, ValueError):
            rating = 0
        # (unrated sits between 2 and 3 stars: a disliked tune goes down)
        stars = rating if rating > 0 else 2.5
        st = plays.get(tid)
        try:
            n = int((st or {}).get("count") or 0) if isinstance(st, dict) else 0
        except (TypeError, ValueError):
            n = 0
        own = tid in mine
        rows.append(HeadRow(tid, k, (1 if deriv else 0, -stars, -n, 0 if own else 1, -orig),
                            deriv, orig, comp, game, own, pos, rating, n, first))
    out: list[HeadRow] = []
    i = 0
    while i < len(rows):
        tie = _tie_of(rows[i].key)
        j = i + 1
        while j < len(rows) and _tie_of(rows[j].key) == tie:
            j += 1
        run = rows[i:j]
        if len(run) > 1:
            run.sort(key=lambda h: (h.prom, h.pos))
        out += run
        i = j
    return out


def _same_words(a, b) -> bool:
    return bool(a) and a == b


def top_result(store, head: list[HeadRow], terms: list[str], rset_ids=None) -> dict | None:
    """The Top result of a search whose prominent head is ``head`` — only on
    a confident match, else None:

    * ``{"kind": "track", "id", "title", "artist", "platform", "year",
      "why": [...]}`` (``platform``: ``composers.platform_of``, "" for its
      catch-all "Other formats") when the query's words are the head's title or its
      game's (case, accents and punctuation aside; a game without its
      leading "the"), the head is strictly ahead of row 2 — on the lexical
      tier (``tier``) or on prominence —, is no derivative or package, and
      has something tied to the query or the account to stand on: its HVSC
      composer or its game named by the query, an own file, the account's
      rating of 3 stars or more, or its plays (a tune that merely shares the
      query's words — "hubbard" by another composer, one more SID titled
      "Last Ninja" — is no Top result; several tunes alone don't make one).
      ``why``: ``"original"`` (an HVSC composer's own tune of what the query
      names), ``"composer"`` (its HVSC composer is named by the query),
      ``"own"`` (an own file);
    * else ``{"kind": "game", "name", "count"}`` when a game among the head's
      rows has the query's words as its name (``count``: the set's tracks of
      that game — ``rset_ids``);
    * else None."""
    if not head or not terms:
        return None
    tracks = store._tracks
    qs = _scope_words(" ".join(terms))
    qg = qs[1:] if len(qs) > 1 and qs[0] == "the" else qs
    h = head[0]
    t = tracks.get(h.tid)
    if t is not None and not h.deriv:
        title = t.get("title") if isinstance(t.get("title"), str) else ""
        named = _same_words(_scope_words(title), qs) or any(
            _same_words(w, qg) for _v, w in _game_words_of(t))
        ahead = len(head) < 2 or tier(h.key) > tier(head[1].key) or h.prom < head[1].prom
        backed = h.composer or h.game or h.own or h.rating >= 3 or h.plays > 0
        if named and ahead and backed:
            from soniqboom.core.composers import OTHER_PLATFORM, platform_of
            plat = platform_of(t.get("format"))
            if plat == OTHER_PLATFORM:
                plat = ""               # (the catch-all names no platform: left out)
            why = [w for w, on in (("original", h.original), ("composer", h.composer),
                                   ("own", h.own)) if on]
            year = t.get("year")
            try:
                year = int(year) if year not in (None, "") else None
            except (TypeError, ValueError):
                year = None
            return {"kind": "track", "id": h.tid, "title": title,
                    "artist": t.get("artist") or "", "platform": plat,
                    "year": year, "why": why}
    if not qg:
        return None
    from soniqboom.core.store import _game_key
    games: dict = {}
    for row in head:
        t = tracks.get(row.tid)
        if t is None:
            continue
        for v, w in _game_words_of(t):
            if _same_words(w, qg):
                name = " ".join(v.split())
                games[name] = games.get(name, 0) + 1
    if not games:
        return None
    name = max(games, key=lambda g: (games[g], g))
    tids = store._tag_game.get(_game_key(name)) or set()
    count = len(tids & rset_ids) if rset_ids is not None else len(tids)
    return {"kind": "game", "name": name, "count": count}
