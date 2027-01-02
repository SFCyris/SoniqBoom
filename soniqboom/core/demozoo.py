# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Demozoo scene-group enrichment.

Demozoo (demozoo.org) is the demoscene's canonical who-made-what database.  Its
nightly SQL dump lets us map a retro track's composer (the Modland-derived
``artist``) to the scene GROUP(s) that composer belonged to — a similarity axis
the retro scorer uses (same collective ≈ similar), and a nice track-info detail.

We join on the composer NAME, not file hashes: Demozoo is a curated metadata DB,
not a file index, so most of a random rip library would never hash-match.  The
author name is matched (real name AND the parenthetical scene handle, e.g.
"Thomas Mogensen (DRAX)") against Demozoo's nick + nick-variant spellings.  A
name that resolves to MORE than one scener is skipped — refuse over guess.

Mirrors ``scene_metadata.py`` (Modland): download an index once → build
``<data_dir>/scene/demozoo.sqlite`` → join the store on demand → apply on the
event-loop thread.  Measured on a 262K-track library: ~36% of unique authors
match a scener, ~28% resolve to groups, and coverage by TRACK is far higher
because prolific scene composers (DRAX, 4-Mat, Goto80 …) all match.
"""
from __future__ import annotations

import collections
import gzip
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

DUMP_URL = "https://data.demozoo.org/demozoo-export.sql.gz"
_TABLES = {
    "public.demoscene_releaser", "public.demoscene_nick",
    "public.demoscene_nickvariant", "public.demoscene_membership",
}
# Productions tables — used to disambiguate a SHARED handle by matching the
# actual track we're looking at against each candidate scener's productions
# (certain evidence, not a prolificness guess: production count rewards prolific
# CODERS who share a handle and is biased away from obscure musicians whose
# module rips were never catalogued).  A shared handle resolves ONLY when the
# current track's title matches ONE candidate's production; otherwise it refuses.
_PROD_AUTHOR = "public.productions_production_author_nicks"   # M2M production↔nick
_PROD_TABLE = "public.productions_production"                 # production→title
_PROD_SOUNDTRACK = "public.productions_soundtracklink"        # demo↔the music it uses
_PROD_TYPES = "public.productions_production_types"           # M2M production↔type
_PROD_TYPE = "public.productions_productiontype"              # type id→name ("Game" …)
_PROD_PACK = "public.productions_packmember"                  # pack (music disk …)↔member
_PARTY = "public.parties_party"                               # party id→name ("Revision 2019")
_COMPETITION = "public.parties_competition"                   # competition→party
_PLACING = "public.parties_competitionplacing"                # production↔competition
_USE_TABLES = (_PROD_PACK, _PARTY, _COMPETITION, _PLACING)
# The SCENE tab's details (``_details_from_dump``), read from the export since
# Demozoo's API asks for a key: a scener's external links, the platforms,
# release parties and external links of MUSIC productions.
_REL_LINK = "public.demoscene_releaserexternallink"           # scener↔(link type, parameter)
_PARTY_RELEASES = "public.parties_party_releases"             # party↔production released there
_PLATFORM = "public.platforms_platform"                       # platform id→name ("Amiga OCS/ECS")
_PROD_PLATFORMS = "public.productions_production_platforms"   # M2M production↔platform
_PROD_LINK = "public.productions_productionlink"              # production↔(link type, parameter)
_PARTY_SERIES = "public.parties_partyseries"                  # party series id→name ("Revision")
_DETAIL_TABLES = (_REL_LINK, _PARTY_RELEASES, _PLATFORM, _PROD_PLATFORMS, _PROD_LINK,
                  _PARTY_SERIES)
# The columns of the SCENE tab's own export tables and the profile columns it
# reads (a missing one is logged; the production / party columns shared with
# the enrichment are read as before).
_DETAIL_COLUMNS = {
    "public.demoscene_releaser": ("notes", "location"),
    _REL_LINK: ("releaser_id", "link_class", "parameter"),
    _PARTY_RELEASES: ("party_id", "production_id"),
    _PLATFORM: ("id", "name"),
    _PROD_PLATFORMS: ("production_id", "platform_id"),
    _PROD_LINK: ("production_id", "link_class", "parameter", "is_download_link"),
    _PARTY: ("start_date_date", "end_date_date", "party_series_id"),
    _PARTY_SERIES: ("id", "name"),
}
# The index's layout (sqlite ``user_version``): an index of an older layout
# lacks the SCENE tab's details and is built again once (``needs_rebuild``).
# 3: the musicians' names for the composer identities (``scener_name``, real
# names in ``scener_detail``) and the parties' dates and series
# (``party_date`` — "On this day", upcoming parties).
INDEX_SCHEMA = 3
# The live API's disk cache of earlier versions (glob patterns in the index's
# folder): removed with a new index.
OLD_CACHE_FILES = ("scener_*.json", "prod_*.json")
# The automatic rebuild of an older index (``rebuild_if_outdated``) is tried
# once per layout: this file (beside the index) names the layout tried.
REBUILD_MARK = "demozoo.rebuild-tried"


def use_kind(type_name: object) -> str | None:
    """The derived-genre category of a Demozoo production type
    (core/genre_derive.py): "Game", "Demo" (demos, intros of every size,
    invitations, trackmos), "Cracktro" (cracktros, BBStros), "Music Disk"
    (music disks, music packs), "Diskmag" (disk / text mags); None for the
    rest (music, graphics, tools …)."""
    n = (type_name or "").strip().casefold() if isinstance(type_name, str) else ""
    if not n:
        return None
    if n == "game":
        return "Game"
    if "cracktro" in n or n == "bbstro":
        return "Cracktro"
    if "music disk" in n or "musicdisk" in n or "music pack" in n:
        return "Music Disk"
    if "diskmag" in n or "textmag" in n:
        return "Diskmag"
    if "demo" in n or "intro" in n or n in ("trackmo", "invitation"):
        return "Demo"
    return None

_STOP = frozenset(
    "a an and at by de el for from in la le of on or the to with".split())


def _title_toks(s: object) -> frozenset:
    """Distinctive tokens of a module / production title for cross-matching —
    drops stop-words and <2-char tokens so short/common titles can't false-match."""
    if not isinstance(s, str):
        return frozenset()
    return frozenset(
        t for t in re.sub(r"[^a-z0-9]+", " ", s.lower()).split()
        if len(t) >= 2 and t not in _STOP)


def _toks_match(track: frozenset, prod: frozenset) -> bool:
    """True when a track title and a production title share enough DISTINCTIVE
    tokens to be the same work — tolerant of abbreviations/suffixes (e.g.
    "War in the Middle Earth -Rm" vs "War In The Middle Earth-Remix"): at least
    2 shared tokens AND a majority of the SHORTER title's tokens, so a ripper's
    extra tags on the track side ("… Part Two Final Mix") don't drop a real
    match below the bar."""
    if len(track) < 2 or len(prod) < 2:
        return False
    shared = len(track & prod)
    return shared >= 2 and shared >= (min(len(track), len(prod)) + 1) // 2


def _destylize(s: object) -> str:
    """Undo common scene title stylizations before matching a production title:
    "][" (and "]|[") is how modules write the Roman "II", so "Unreal ][" matches
    Demozoo's "Unreal II".  Applied only to the loose production-title match, not
    the confidence-critical identity resolvers."""
    if not isinstance(s, str):
        return ""
    return s.replace("]|[", " ii ").replace("][", " ii ")


def _year_toks(s: object) -> frozenset:
    """Title tokens for the YEAR gate — like ``_title_toks`` but keeps single
    DIGITS.  ``_title_toks`` drops <2-char tokens, so "Last Ninja 2" collapses
    into "Last Ninja" and a sequel's release date would bleed onto the
    original.  The year overwrite demands exact-title identity (see
    ``_production_year``), so the sequel number must survive tokenisation."""
    if not isinstance(s, str):
        return frozenset()
    return frozenset(
        t for t in re.sub(r"[^a-z0-9]+", " ", s.lower()).split()
        if (len(t) >= 2 or t.isdigit()) and t not in _STOP)
_status: dict = {
    "refreshing": False, "applying": False, "error": None,
    "built_at": None, "names": 0, "last_apply": None,
}

# Index-derived lookups, memoised across applies: the post-scan runner joins
# the whole library after every scan, and the title search (LIKE scans) cost
# ~27 s of a ~35 s join on a 263K library although its answers only change
# with the index.  Both memos are dropped as soon as the index file's
# signature (size + mtime) changes.  ``_title_memo`` is also read by the
# artist panel's worker threads — plain dict get/set, whole-dict swap on reset.
_memo_lock = threading.Lock()
_memo_sig: tuple | None = None
_title_memo: dict = {}      # (title tokens, hints, credits) → card | None
_handle_memo: dict = {}     # artist string → [scener hits, ambig rows | None]
_MEMO_CAP = 50_000
_MISS = object()
# The handle memo's rows are tuples/frozensets the cyclic GC tracks (~280K
# objects after a full join of a 263K library), which took every full
# collection from ~0.1 to ~55 ms.  Once the memo has grown by this many
# entries since the last freeze, the apply freezes the heap (one collection),
# so later full collections skip it; values are acyclic, so a reset or a
# clear-at-cap still frees them by refcount.
_MEMO_FREEZE_GROWTH = 5_000
_memo_frozen: tuple[int, int] = (0, 0)   # (id of the handle memo, its size) at the last freeze


def _memos() -> tuple[dict, dict]:
    """``(_title_memo, _handle_memo)`` for the current index file (its path,
    size and mtime)."""
    global _memo_sig, _title_memo, _handle_memo
    p = _db_path()
    try:
        st = p.stat()
        sig = (str(p), st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    with _memo_lock:
        if sig != _memo_sig:
            _memo_sig, _title_memo, _handle_memo = sig, {}, {}
        return _title_memo, _handle_memo


def _freeze_grown_memo() -> bool:
    """Freeze the heap when the handle memo grew by ``_MEMO_FREEZE_GROWTH``
    entries since the last freeze (a new memo — index changed — or one
    cleared at its cap counts from zero).  Runs on the loop after an apply;
    True when it froze."""
    global _memo_frozen
    memo = _memos()[1]
    mid, base = _memo_frozen
    if mid != id(memo) or len(memo) < base:
        base = 0
    if len(memo) - base < _MEMO_FREEZE_GROWTH:
        return False
    _memo_frozen = (id(memo), len(memo))
    from soniqboom.core.store import freeze_long_lived_heap
    freeze_long_lived_heap("the Demozoo apply memo")
    return True


def _memo_put(memo: dict, key, value) -> None:
    global _memo_frozen
    if len(memo) >= _MEMO_CAP:
        memo.clear()                                    # bounded; refills lazily
        if _memo_frozen[0] == id(memo):
            _memo_frozen = (id(memo), 0)                # its growth counts from zero
    memo[key] = value


def _db_path() -> Path:
    from soniqboom.config import get_data_dir
    d = get_data_dir() / "scene"
    d.mkdir(parents=True, exist_ok=True)
    return d / "demozoo.sqlite"


def has_index() -> bool:
    """Cheap check for a built local index — no sqlite open (used by the
    post-scan auto-apply to skip work when nothing has been downloaded yet)."""
    try:
        return _db_path().stat().st_size > 0        # (an empty file is no index)
    except Exception:                                   # noqa: BLE001
        return False


def last_apply_at() -> int:
    """Unix time of the last successful apply, or 0 — for debouncing the
    post-scan auto-apply so back-to-back scans don't re-churn the whole library."""
    la = _status.get("last_apply") or {}
    return int(la.get("at") or 0)


def auto_apply_enabled() -> bool:
    """Whether a completed library scan re-runs the Demozoo apply automatically.
    Default ON; the Reset button turns it OFF (so a reset holds across scans) and
    Apply turns it back ON.  Persisted in prefs so it survives a restart."""
    from soniqboom.config import load_prefs
    try:
        return bool(load_prefs().get("demozoo_auto_apply", True))
    except Exception:                                   # noqa: BLE001
        return True


def set_auto_apply(enabled: bool) -> None:
    """Persist the post-scan auto-apply preference (see ``auto_apply_enabled``)."""
    from soniqboom.config import load_prefs, save_prefs
    try:
        prefs = load_prefs()
        prefs["demozoo_auto_apply"] = bool(enabled)
        save_prefs(prefs)
    except Exception:                                   # noqa: BLE001
        log.warning("could not persist demozoo_auto_apply", exc_info=True)


def status() -> dict:
    db = _db_path()
    exists = db.exists()
    names = _status["names"]
    if exists and not names:
        # ``_status["names"]`` is per-PROCESS (only set by a ``refresh_index``
        # run in THIS process).  After a restart the on-disk index still holds
        # its entries, so read the real count rather than reporting "0" — the
        # Settings › Metadata tab shows this, and 0 would look like "not built".
        try:
            con = sqlite3.connect(db)
            try:
                names = con.execute("SELECT COUNT(*) FROM scener").fetchone()[0]
            finally:
                con.close()
        except Exception:                                   # noqa: BLE001
            names = _status["names"]
    return {**_status, "names": names, "exists": exists,
            "games": _game_rows(db) if exists else None,
            "uses": _use_rows(db) if exists else None,
            "compos": _compo_rows(db) if exists else None,
            "productions": _prod_rows(db) if exists else None,
            "needs_rebuild": bool(exists and index_schema() < INDEX_SCHEMA),
            "auto_apply": auto_apply_enabled(),
            "size": db.stat().st_size if exists else 0}


def _game_rows(db: Path) -> int | None:
    """Game-soundtrack rows of the index; None for an index built before
    they were (refreshing it adds them)."""
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            if not _has_table(con, "music_game"):
                return None
            return con.execute("SELECT COUNT(*) FROM music_game").fetchone()[0]
        finally:
            con.close()
    except Exception:                                       # noqa: BLE001
        return None


def _use_rows(db: Path) -> int | None:
    """Music productions with a known use (a same-year demo, cracktro, game,
    music disk, diskmag, or a party competition); None for an index built
    before they were (refreshing it adds them)."""
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            if not _has_table(con, "music_use"):
                return None
            return con.execute("SELECT COUNT(*) FROM music_use "
                               "WHERE kinds != '' OR party != ''").fetchone()[0]
        finally:
            con.close()
    except Exception:                                       # noqa: BLE001
        return None


def _compo_rows(db: Path) -> int | None:
    """Music productions with a known party competition; None for an index
    built before the competitions were kept (refreshing it adds them)."""
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            if not (_has_table(con, "music_use") and _has_column(con, "music_use", "compo")):
                return None
            # (one row per composer: a tune of two composers counts once)
            return con.execute("SELECT COUNT(*) FROM (SELECT DISTINCT ptoks, party, compo, place "
                               "FROM music_use WHERE compo != '')").fetchone()[0]
        finally:
            con.close()
    except Exception:                                       # noqa: BLE001
        return None


def _prod_rows(db: Path) -> int | None:
    """Music productions with their details (the SCENE tab's discographies,
    release details and links); None for an index built before they were."""
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            if not _has_table(con, "music_prod"):
                return None
            return con.execute("SELECT COUNT(*) FROM music_prod").fetchone()[0]
        finally:
            con.close()
    except Exception:                                       # noqa: BLE001
        return None


_rebuild_started = False
_REBUILD_SCAN_WAIT_S = 600.0


def rebuild_if_outdated() -> bool:
    """At startup (on the event loop): an index of an older layout
    (``needs_rebuild`` — the SCENE tab's details missing) is built again from
    the export on a daemon thread (a shutdown never waits for the download;
    the new index replaces the old file only once it is complete).  Tried
    ONCE per layout after a finished download (``REBUILD_MARK``: a build the
    system stopped — out of memory — isn't tried again at every start;
    Settings → Metadata still offers it; a failed download is tried again at
    the next start), not while offline, and not during a full scan (asked
    again in 10 min).  True when started."""
    global _rebuild_started
    if _rebuild_started or _status["refreshing"] or not needs_rebuild():
        return False
    from soniqboom.core import netpolicy
    if netpolicy.blocked(DUMP_URL):
        return False
    mark = _db_path().with_name(REBUILD_MARK)
    try:
        if int(mark.read_text().strip() or 0) >= INDEX_SCHEMA:
            return False
    except (OSError, ValueError):
        pass
    try:
        from soniqboom.core.scanner import full_scan_active
        if full_scan_active():
            import asyncio
            asyncio.get_running_loop().call_later(_REBUILD_SCAN_WAIT_S, rebuild_if_outdated)
            return False
    except RuntimeError:                                # (no loop: tests)
        pass
    _rebuild_started = True
    log.info("Demozoo index: an older layout — building it again for the Scene tab's details")
    # The mark is written once the download is in (``mark_rebuild``): a failed
    # download (no network yet, Demozoo down) is tried again at the next start.
    threading.Thread(target=refresh_index, kwargs={"mark_rebuild": True},
                     name="demozoo-rebuild", daemon=True).start()
    return True


def _has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in con.execute(f"PRAGMA table_info({table})"))


def _place(position, ranking) -> int | None:
    """A placing's place as a number: the first number of Demozoo's
    ``ranking`` — the place shown in the results ("1", "=2" for a tie,
    "3-4"); an empty or number-less ranking (unranked, "DQ") is no place.
    ``position`` (the results' sort order, not a place) only stands in for a
    ranking column the dump lacks."""
    v = ranking if ranking is not None else position
    if v is None or v == r"\N":
        return None
    m = re.search(r"\d+", str(v))
    if m:
        n = int(m.group())
        if 0 < n < 10000:
            return n
    return None


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _game_name(title: str) -> str:
    """A Demozoo game production's title for display: trailing tags and a
    version cut ("Atomic Robokid (Preview)" → "Atomic Robokid", "Mr. Boomer
    V1.00" → "Mr. Boomer")."""
    from soniqboom.core.game_titles import display_title
    from soniqboom.core.game_titles_dat import VERSION_RE
    t, prev = display_title(title), None
    while prev != t:
        prev, t = t, VERSION_RE.sub("", t).strip()
    return t or display_title(title)


def _demozoo_game(rows: list[tuple[frozenset, str]], ytoks: frozenset,
                  title: str | None) -> str | None:
    """``game_by_demozoo`` of a track whose composer's game-soundtrack rows are
    ``rows`` (``(music title's _year_toks, game title)``): the game of the
    music production with EXACTLY the track's title (``ytoks``, as the year
    backfill) — one game only — and only when the tune is named after it
    (its title is the game's, or starts with it: "Rick Dangerous", "High
    Technique (tune 3)").  A scene tune that a later game reused names no
    game: measured on a real library, the links agree with the song database
    on 41 % of shared tracks; under this gate 11 of the 12 tracks both name
    are the same game (3 of them with the song database's version suffix,
    "Mole Mayhem V1.1"), one differs ("sliding-skill-game": "Sliding Skill" /
    "Asteroids (Vertical)").  None otherwise."""
    if not ytoks:
        return None
    from soniqboom.core.game_titles import title_key
    cands: dict[str, str] = {}
    for ptoks, game in rows:
        if ptoks == ytoks:
            name = _game_name(game)
            k = title_key(name)
            if k:
                cands.setdefault(k, name)
    if len(cands) != 1:
        return None
    key, name = next(iter(cands.items()))
    tk = title_key(title or "")
    return name if tk == key or tk.startswith(key + " ") else None


def _demozoo_use(rows: list[tuple], ytoks: frozenset
                 ) -> tuple[list[str] | None, str | None, tuple | None]:
    """``(scene_use, scene_party, compo)`` of a track whose composer's music
    productions are ``rows`` (``(title _year_toks, kinds csv, party[,
    (compo, place, entries)])``, table ``music_use``): from the productions
    with EXACTLY the track's title tokens — the kinds all of them share, the
    party all of them name, the competition entry (``(name, place,
    entries)``) all of them name.  ``(None, None, None)`` when no production
    has that title."""
    if not ytoks:
        return None, None, None
    hits = [r[1:] for r in rows if r[0] == ytoks]
    if not hits:
        return None, None, None
    kinds = set((hits[0][0] or "").split(",")) - {""}
    for h in hits[1:]:
        kinds &= set((h[0] or "").split(",")) - {""}
    parties = {h[1] or "" for h in hits}
    party = parties.pop() if len(parties) == 1 else ""
    compos = {h[2] if len(h) > 2 else None for h in hits}
    compo = compos.pop() if len(compos) == 1 and party else None
    if compo is not None and not compo[0]:
        compo = None
    return (sorted(kinds) or None), (party or None), compo


def _norm(s: object) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split()) if isinstance(s, str) else ""


_COPY_ESC = re.compile(r"\\(?:([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|(.))", re.S)
_COPY_CHR = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _unesc(v: str) -> str | None:
    """A COPY text field: ``\\N`` is NULL; backslash escapes are read left to
    right in one pass (``\\\\t`` is a backslash and a "t", not a tab)."""
    if v == r"\N":
        return None
    if "\\" not in v:
        return v

    def _one(m: "re.Match") -> str:
        if m.group(1):
            return chr(int(m.group(1), 8))
        if m.group(2):
            return chr(int(m.group(2), 16))
        c = m.group(3)
        return _COPY_CHR.get(c, c)
    return _COPY_ESC.sub(_one, v)


def _parse_dump(path: Path, details: "dict | None" = None):
    """Stream the pg_dump gzip → ``(unique, ambig, prod_years)``.

    ``details`` (a dict, filled when given): the SCENE tab's rows —
    ``_details_from_dump``.

    ``unique``: ``{normalised_name: (releaser_id, real_name, groups_csv)}`` for
    names that resolve to EXACTLY ONE scener — the confidence gate.  A scener
    with NO group membership is still kept (``groups_csv`` is ""): a solo
    demoscene musician's identity + Demozoo id/url is valuable even without a
    collective.

    ``ambig``: ``[(name, releaser_id, real_name, groups_csv, prod_title_toks)]``
    — for names SHARED by several sceners, one row per candidate × production
    (space-joined normalised title tokens), so a lookup can match the track it's
    looking at against a candidate's actual production and pick the right
    namesake with certainty (never a popularity guess).

    ``prod_years``: ``[(releaser_id, year_toks, year|None)]`` for EVERY
    non-group scener's MUSIC productions — the evidence for the retro
    release-year backfill (a track's Demozoo year replaces the rip/tag year,
    which for scene music is routinely the rip date, not the composition
    date).  Tokens come from ``_year_toks`` (digits kept, so sequels stay
    distinct) and UNDATED productions are included with ``year None`` — they
    act as vetoes in ``_production_year``, never as evidence.
    """
    rows: dict[str, list[dict]] = collections.defaultdict(list)
    prod_nicks: dict[str, list[str]] = {}       # production_id → [nick_id]
    prod_title: dict[str, str | None] = {}      # production_id → title
    prod_super: dict[str, str | None] = {}      # production_id → supertype
    prod_yr: dict[str, int] = {}                # production_id → release year
    soundtrack_of: dict[str, list[str]] = {}    # music_prod_id → [demo_prod_id]
    prod_types: dict[str, set[str]] = {}        # production_id → {productiontype_id}
    type_name: dict[str, str] = {}              # productiontype_id → name
    packs_of: dict[str, list[str]] = {}         # member production_id → [pack production_id]
    party_name: dict[str, str] = {}             # party id → name
    comp_party: dict[str, str] = {}             # competition id → party id
    comp_name: dict[str, str] = {}              # competition id → name ("Oldskool Music")
    placed_in: dict[str, list[str]] = {}        # production_id → [competition id]
    place_of: dict[tuple, int | None] = {}      # (production_id, competition id) → place
    comp_entries: dict[str, int] = {}           # competition id → number of placings
    # The SCENE tab's details (only when ``details`` is wanted).  The export
    # lists its tables by name, so a production's supertype is known before its
    # platforms and links stream past: those keep MUSIC productions only.
    want_details = details is not None
    rel_links: list[tuple[str, str, str]] = []      # (releaser id, link type, parameter)
    party_rel: dict[str, list[str]] = {}            # production id → [party id] released at
    party_year: dict[str, int | None] = {}          # party id → start year
    comp_ranking: dict[tuple, str] = {}             # (production, competition) → "1" / "=2"
    plat_name: dict[str, str] = {}                  # platform id → name
    prod_plats: dict[str, list[str]] = {}           # music production id → [platform id]
    prod_links: list[tuple[str, str, str, bool]] = []   # (music production, type, parameter, download)
    prod_date: dict[str, tuple[str, str]] = {}      # production id → (release date, precision)
    party_info: dict[str, tuple] = {}               # party id → (start date, end date, series id)
    seen_tables: set[str] = set()
    seen_cols: dict[str, set[str]] = {}
    cur: str | None = None
    cols: list[str] | None = None
    idx: dict[str, int] = {}
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if cur is None:
                if line.startswith("COPY "):
                    m = re.match(r"COPY (public\.\w+) \(([^)]*)\) FROM stdin;", line)
                    if m and (m.group(1) in _TABLES
                              or m.group(1) in (_PROD_AUTHOR, _PROD_TABLE,
                                                _PROD_SOUNDTRACK, _PROD_TYPES,
                                                _PROD_TYPE, *_USE_TABLES)
                              or (want_details and m.group(1) in _DETAIL_TABLES)):
                        cur = m.group(1)
                        seen_tables.add(cur)
                        cols = [c.strip().strip('"') for c in m.group(2).split(",")]
                        seen_cols[cur] = set(cols)
                        idx = {c: i for i, c in enumerate(cols)}
                continue
            if line.startswith("\\."):
                cur = cols = None
                idx = {}
                continue
            parts = line.rstrip("\n").split("\t")
            if not cols or len(parts) != len(cols):
                continue
            if cur == _PROD_AUTHOR:
                # M2M authorship (millions of rows) — keep only production→nick
                # links, never full row dicts.
                pi, ni = idx.get("production_id"), idx.get("nick_id")
                if pi is not None and ni is not None:
                    prod_nicks.setdefault(parts[pi], []).append(parts[ni])
            elif cur == _PROD_TYPES:
                pi, ti = idx.get("production_id"), idx.get("productiontype_id")
                if pi is not None and ti is not None:
                    prod_types.setdefault(parts[pi], set()).add(parts[ti])
            elif cur == _PROD_TYPE:
                ii, ni = idx.get("id"), idx.get("name")
                if ii is not None and ni is not None:
                    type_name[parts[ii]] = _unesc(parts[ni]) or ""
            elif cur == _PROD_PACK:
                pi, mi = idx.get("pack_id"), idx.get("member_id")
                if pi is not None and mi is not None:
                    packs_of.setdefault(parts[mi], []).append(parts[pi])
            elif cur == _PARTY:
                ii, ni = idx.get("id"), idx.get("name")
                if ii is not None and ni is not None:
                    party_name[parts[ii]] = _unesc(parts[ni]) or ""
                    si = idx.get("start_date_date")
                    if si is not None:
                        party_year[parts[ii]] = _year_of(_unesc(parts[si]))
                    if want_details:
                        ei, ri = idx.get("end_date_date"), idx.get("party_series_id")

                        def _day(ci, pc):
                            # (a date known to the month or the year only is
                            # no day: "On this day" needs the day)
                            if ci is None:
                                return ""
                            p = idx.get(pc)
                            if p is not None and (_unesc(parts[p]) or "d") != "d":
                                return ""
                            return _unesc(parts[ci]) or ""
                        party_info[parts[ii]] = (
                            _day(si, "start_date_precision"), _day(ei, "end_date_precision"),
                            _unesc(parts[ri]) if ri is not None else None)
            elif cur == _COMPETITION:
                ii, pi = idx.get("id"), idx.get("party_id")
                if ii is not None and pi is not None:
                    comp_party[parts[ii]] = parts[pi]
                    ni = idx.get("name")
                    if ni is not None:
                        comp_name[parts[ii]] = (_unesc(parts[ni]) or "").strip()
            elif cur == _PLACING:
                pi, ci = idx.get("production_id"), idx.get("competition_id")
                if pi is not None and ci is not None:
                    placed_in.setdefault(parts[pi], []).append(parts[ci])
                    comp_entries[parts[ci]] = comp_entries.get(parts[ci], 0) + 1
                    place_of[(parts[pi], parts[ci])] = _place(
                        parts[idx["position"]] if "position" in idx else None,
                        parts[idx["ranking"]] if "ranking" in idx else None)
                    if want_details and "ranking" in idx:
                        comp_ranking[(parts[pi], parts[ci])] = (_unesc(parts[idx["ranking"]]) or "").strip()
            elif cur == _REL_LINK:
                ri, ki, vi = idx.get("releaser_id"), idx.get("link_class"), idx.get("parameter")
                if ri is not None and ki is not None and vi is not None:
                    k, v = _unesc(parts[ki]), _unesc(parts[vi])
                    if k and v:
                        rel_links.append((parts[ri], k, v))
            elif cur == _PARTY_RELEASES:
                ai, pi = idx.get("party_id"), idx.get("production_id")
                if ai is not None and pi is not None:
                    party_rel.setdefault(parts[pi], []).append(parts[ai])
            elif cur == _PLATFORM:
                ii, ni = idx.get("id"), idx.get("name")
                if ii is not None and ni is not None:
                    plat_name[parts[ii]] = _unesc(parts[ni]) or ""
            elif cur == _PROD_PLATFORMS:
                pi, li = idx.get("production_id"), idx.get("platform_id")
                if pi is not None and li is not None and prod_super.get(parts[pi], "music") == "music":
                    prod_plats.setdefault(parts[pi], []).append(parts[li])
            elif cur == _PROD_LINK:
                pi, ki, vi = idx.get("production_id"), idx.get("link_class"), idx.get("parameter")
                if pi is not None and ki is not None and vi is not None \
                        and prod_super.get(parts[pi], "music") == "music":
                    k, v = _unesc(parts[ki]), _unesc(parts[vi])
                    di = idx.get("is_download_link")
                    if k and v:
                        prod_links.append((parts[pi], k, v,
                                           di is not None and parts[di] in ("t", "true")))
            elif cur == _PROD_SOUNDTRACK:
                # ``production_id`` = the DEMO/intro; ``soundtrack_id`` = the
                # MUSIC it uses.  Invert to music→[demos] for the "featured in"
                # lookup (a track knows nothing about the demos that used it).
                di, mi = idx.get("production_id"), idx.get("soundtrack_id")
                if di is not None and mi is not None:
                    soundtrack_of.setdefault(parts[mi], []).append(parts[di])
            elif cur == _PROD_TABLE:
                ii, ti, si = idx.get("id"), idx.get("title"), idx.get("supertype")
                if ii is not None and ti is not None:
                    prod_title[parts[ii]] = _unesc(parts[ti])
                    # supertype ("music"/"production"/"graphics") gates the
                    # shared-handle title match to MUSIC below — a music track
                    # must not resolve a namesake via a co-authored demo/intro.
                    if si is not None:
                        prod_super[parts[ii]] = _unesc(parts[si])
                    # Release date → year, for the retro year backfill.  The
                    # dump column is ``release_date_date``; accept a plain
                    # ``release_date`` too in case the export schema shifts.
                    di = idx.get("release_date_date")
                    if di is None:
                        di = idx.get("release_date")
                    if di is not None:
                        y = _year_of(_unesc(parts[di]))
                        if y:
                            prod_yr[parts[ii]] = y
                        if want_details and (si is None or prod_super.get(parts[ii]) == "music"):
                            pr = idx.get("release_date_precision")
                            prod_date[parts[ii]] = (_unesc(parts[di]) or "",
                                                    (_unesc(parts[pr]) or "") if pr is not None else "")
            else:
                rows[cur].append({c: _unesc(v) for c, v in zip(cols, parts)})

    rel = {r["id"]: r for r in rows["public.demoscene_releaser"]}
    nick_rel = {n["id"]: n["releaser_id"] for n in rows["public.demoscene_nick"]}

    def _isgroup(r: dict) -> bool:
        return (r or {}).get("is_group") in ("t", "true", True, "1")

    # Productions each releaser authored, as title token-sets — the evidence for
    # matching the current track against a shared handle's candidates.  Dedupe by
    # releaser per production so a re-credit under a second same-releaser nick
    # doesn't add a duplicate.
    rel_prod_toks: dict[str, list[frozenset]] = collections.defaultdict(list)
    # (releaser_id, year_toks_str, year|None).  UNDATED productions are kept
    # (year None) as VETO rows: the year gate must refuse when a same-title
    # sibling exists whose date Demozoo doesn't know — otherwise a dated remix/
    # re-release silently supplies its year for the undated original (QA C1,
    # observed live).  Group releasers are skipped: the year lookup only ever
    # queries by the resolved PERSON's id, so group-credited rows are dead
    # weight.
    prod_years: list[tuple[str, str, int | None]] = []
    for pid, nicks in prod_nicks.items():
        # Only MUSIC productions are evidence for a music track's authorship —
        # a coder namesake's co-authored demo title must not resolve the handle.
        # Guarded on the column being present so an older/variant dump without a
        # supertype column degrades to the previous all-supertypes behaviour
        # rather than dropping every production.
        if prod_super and prod_super.get(pid, "music") != "music":
            continue
        toks = _title_toks(prod_title.get(pid))
        ytoks = _year_toks(prod_title.get(pid))
        if not toks and not ytoks:
            continue
        yr = prod_yr.get(pid)
        ytoks_str = " ".join(sorted(ytoks)) if ytoks else None
        seen: set[str] = set()
        for n in nicks:
            rid = nick_rel.get(n)
            if rid and rid not in seen:
                seen.add(rid)
                if toks:
                    rel_prod_toks[rid].append(toks)
                if ytoks_str is not None and not _isgroup(rel.get(rid, {})):
                    prod_years.append((rid, ytoks_str, yr))
    if rows["public.demoscene_nick"] and not prod_nicks:
        log.warning("Demozoo dump: no production-authorship rows parsed — "
                    "shared-handle title disambiguation will be unavailable "
                    "(productions table columns may have changed)")

    rel_names: dict[str, set[str]] = collections.defaultdict(set)
    for n in rows["public.demoscene_nick"]:
        rid = n.get("releaser_id")          # guard: a NULL releaser_id would
        if not rid:                          # inject a phantom None candidate and
            continue                         # wrongly mark a unique handle shared
        for nm in (n.get("name"), n.get("abbreviation")):
            k = _norm(nm)
            if len(k) >= 2:
                rel_names[rid].add(k)
    for v in rows["public.demoscene_nickvariant"]:
        rid = nick_rel.get(v["nick_id"])
        if rid:
            k = _norm(v.get("name"))
            if len(k) >= 2:
                rel_names[rid].add(k)
    for rid, r in rel.items():
        k = _norm(r.get("name"))
        if len(k) >= 2:
            rel_names[rid].add(k)

    name_sceners: dict[str, set[str]] = collections.defaultdict(set)
    for rid, names in rel_names.items():
        if not _isgroup(rel.get(rid, {})):
            for k in names:
                name_sceners[k].add(rid)

    scener_groups: dict[str, set[str]] = collections.defaultdict(set)
    for m in rows["public.demoscene_membership"]:
        g = rel.get(m["group_id"])
        if g and _isgroup(g):
            scener_groups[m["member_id"]].add(g.get("name"))

    def _meta(rid: str) -> tuple[str, str]:
        r = rel.get(rid, {})
        # Prefer the RECORDED real name (first_name + surname); else fall back to
        # the scener's canonical, properly-cased Demozoo handle (NOT the lower-
        # cased index key) — e.g. releaser.name="Purple Motion".
        real = " ".join(p for p in (r.get("first_name"), r.get("surname")) if p).strip()
        groups = sorted(g for g in scener_groups.get(rid, ()) if g)
        return real or (r.get("name") or ""), " • ".join(groups[:4])

    # Unique names resolve outright.  A SHARED handle emits one row per candidate
    # × production (title-token string) so a lookup can match the actual track
    # and pick the RIGHT namesake — certain evidence, never a popularity guess.
    unique: dict[str, tuple[int, str, str]] = {}
    ambig: list[tuple[str, int, str, str, str]] = []
    for name, sceners in name_sceners.items():
        if len(sceners) == 1:
            rid = next(iter(sceners))
            try:
                rid_int = int(rid)
            except (TypeError, ValueError):
                continue
            real, groups = _meta(rid)
            unique[name] = (rid_int, real or name, groups)
        else:
            for rid in sceners:
                try:
                    rid_int = int(rid)
                except (TypeError, ValueError):
                    continue
                real, groups = _meta(rid)
                for toks in rel_prod_toks.get(rid, ()):
                    ambig.append(
                        (name, rid_int, real or name, groups, " ".join(sorted(toks))))

    # "Featured in" evidence: for each MUSIC production, the demos/intros that
    # used it as their soundtrack — resolved to the demo's title + year for the
    # SCENE tab's release block.  Keyed by the music production's Demozoo id (the
    # same id the discography match yields in scene_card).
    prod_soundtrack: list[tuple[int, str, int | None]] = []   # (music_id, demo_title, demo_year)
    for music_id, demo_ids in soundtrack_of.items():
        try:
            m_int = int(music_id)
        except (TypeError, ValueError):
            continue
        seen: set[str] = set()
        for demo_id in demo_ids:
            if demo_id in seen:
                continue
            seen.add(demo_id)
            title = prod_title.get(demo_id)
            if title:
                prod_soundtrack.append((m_int, title, prod_yr.get(demo_id)))

    # Game names: a MUSIC production that is the soundtrack of a production of
    # type "Game" → (composer's releaser id, the music title's ``_year_toks``,
    # the game's title) — the evidence for ``game_by_demozoo``
    # (``_demozoo_game``: exact title identity, and only for a tune named
    # after the game; a scene tune a later game reused names no game).
    game_types = {tid for tid, name in type_name.items() if name == "Game"}
    games = {pid for pid, tids in prod_types.items() if tids & game_types}
    music_games: list[tuple[str, str, str]] = []
    for music_id, demo_ids in soundtrack_of.items():
        if prod_super and prod_super.get(music_id, "music") != "music":
            continue
        titles = sorted({prod_title[d] for d in demo_ids if d in games and prod_title.get(d)})
        ytoks = _year_toks(prod_title.get(music_id))
        if not titles or not ytoks:
            continue
        ytoks_str = " ".join(sorted(ytoks))
        rids = {nick_rel.get(n) for n in prod_nicks.get(music_id, ())} - {None}
        for rid in sorted(rids):
            if not _isgroup(rel.get(rid, {})):
                music_games.extend((rid, ytoks_str, g) for g in titles)

    # How each MUSIC production was used (the derived genres' Demozoo
    # evidence, ``collect_updates`` → ``scene_use`` / ``scene_party``): the
    # kinds (``use_kind``) of the productions released the SAME year that use
    # it as their soundtrack or hold it in their pack — made for them; a
    # famous game tune a later cracktro reused is no cracktro tune — and the
    # party whose competition it entered (one party only).  One row per
    # composer × music production, kinds "" when none, so a lookup can tell
    # one production from several of the same title.
    kind_of: dict[str, str] = {}
    for pid, tids in prod_types.items():
        ks = sorted({k for k in (use_kind(type_name.get(t)) for t in tids) if k})
        if ks:
            kind_of[pid] = ",".join(ks)
    music_uses: list[tuple[str, str, str, str, str, int | None, int | None]] = []
    for music_id, nicks in prod_nicks.items():
        if prod_super and prod_super.get(music_id, "music") != "music":
            continue
        ytoks = _year_toks(prod_title.get(music_id))
        if not ytoks:
            continue
        yr = prod_yr.get(music_id)
        kinds: set[str] = set()
        if yr is not None:
            for user in (*soundtrack_of.get(music_id, ()), *packs_of.get(music_id, ())):
                if prod_yr.get(user) == yr and user in kind_of:
                    kinds.update(kind_of[user].split(","))
        comps = placed_in.get(music_id, ())
        parties = {party_name.get(comp_party.get(c, ""), "") for c in comps} - {""}
        party = next(iter(parties)) if len(parties) == 1 else ""
        # The competition it entered — when it entered ONE (at that party) —
        # with its place and the competition's number of entries.
        compo, place, entries = "", None, None
        if party and len(set(comps)) == 1:
            c = comps[0]
            compo = comp_name.get(c, "")
            if compo:
                place, entries = place_of.get((music_id, c)), comp_entries.get(c)
        ytoks_str = " ".join(sorted(ytoks))
        rids = {nick_rel.get(n) for n in nicks} - {None}
        for rid in sorted(rids):
            if not _isgroup(rel.get(rid, {})):
                music_uses.append((rid, ytoks_str, ",".join(sorted(kinds)), party,
                                   compo, place, entries))
    if want_details:
        missing = [t for t in _DETAIL_TABLES if t not in seen_tables]
        if missing:
            log.warning("Demozoo dump: no %s — the Scene tab's details will lack them "
                        "(the export's tables may have been renamed)", ", ".join(missing))
        gone = [f"{t}.{c}" for t, want in _DETAIL_COLUMNS.items() if t in seen_cols
                for c in want if c not in seen_cols[t]]
        if gone:
            log.warning("Demozoo dump: no column %s — the Scene tab's details will lack "
                        "it (the export's columns may have been renamed)", ", ".join(gone))
        details.update(_details_from_dump(
            rel=rel, nick_rel=nick_rel, nicks=rows["public.demoscene_nick"],
            nick_variants=rows["public.demoscene_nickvariant"],
            memberships=rows["public.demoscene_membership"], rel_links=rel_links,
            prod_nicks=prod_nicks, prod_title=prod_title, prod_super=prod_super,
            prod_date=prod_date, prod_types=prod_types, type_name=type_name,
            prod_plats=prod_plats, plat_name=plat_name, party_rel=party_rel,
            party_name=party_name, party_year=party_year, placed_in=placed_in,
            comp_party=comp_party, comp_name=comp_name, place_of=place_of,
            comp_ranking=comp_ranking, prod_links=prod_links, party_info=party_info,
            series=rows.get(_PARTY_SERIES) or []))
    return unique, ambig, prod_years, prod_soundtrack, music_games, music_uses


def _details_from_dump(*, rel, nick_rel, nicks, nick_variants, memberships, rel_links,
                       prod_nicks, prod_title, prod_super, prod_date, prod_types,
                       type_name, prod_plats, plat_name, party_rel, party_name,
                       party_year, placed_in, comp_party, comp_name, place_of,
                       comp_ranking, prod_links, party_info=None, series=()) -> dict:
    """The SCENE tab's rows, keyed by Demozoo id (``refresh_index`` writes
    them; ``scener_details`` / ``scener_productions`` / ``production_detail``
    read them):

    * ``sceners``: ``[(releaser_id, name, aliases_json, groups_json,
      variants_json, notes, location, real_name)]`` for every person — the
      nicks, the groups (current ones first), the nicks' abbreviations and
      other spellings ("PM"), the profile's notes (as plain text,
      ``_plain_notes``: converted once here), location ("Finland") and real
      name (first name + surname, "" when not recorded);
    * ``names``: ``[(key, releaser_id, kind)]`` — every name of every
      releaser by its ``composers.index_keys``, ``kind`` "nick" (a nick or the
      releaser's name), "real" (a person's real name), "variant" (a nick's
      abbreviation or other spelling) or "group" (any name of a group): the
      composer identities' Demozoo evidence (``identity_rows``);
    * ``party_cal``: ``[(party_id, name, series_id, series, start, end)]``
      — every party's dates (``YYYY-MM-DD`` as the export has them) and series;
    * ``scener_links``: ``[(releaser_id, link type, parameter)]``;
    * ``prods``: ``[(id, title, release date, year, types, platforms_json)]``
      (``types``: the type names, comma-separated)
      for every MUSIC production with an author;
    * ``authors``: ``[(releaser_id, production_id)]`` — the people and groups
      credited;
    * ``parties``: ``[(production_id, party_id, name, year)]`` released at;
    * ``placings``: ``[(production_id, ranking, competition, party_id,
      party, year)]``;
    * ``links``: ``[(production_id, link type, parameter, download)]``.
    """
    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    def _isgroup(r) -> bool:
        return (r or {}).get("is_group") in ("t", "true", True, "1")

    aliases: dict[str, list[str]] = collections.defaultdict(list)
    variants: dict[str, list[str]] = collections.defaultdict(list)
    for n in nicks:
        rid, nm = n.get("releaser_id"), (n.get("name") or "").strip()
        if rid and nm and nm not in aliases[rid]:
            aliases[rid].append(nm)
        ab = (n.get("abbreviation") or "").strip()
        if rid and ab and ab not in variants[rid]:
            variants[rid].append(ab)
    for v in nick_variants:                     # ("PM" for "Purple Motion")
        rid, nm = nick_rel.get(v.get("nick_id")), (v.get("name") or "").strip()
        if rid and nm and nm not in aliases[rid] and nm not in variants[rid]:
            variants[rid].append(nm)
    groups: dict[str, tuple[list, list]] = collections.defaultdict(lambda: ([], []))
    for m in memberships:
        g = rel.get(m.get("group_id"))
        if not (g and _isgroup(g) and g.get("name")):
            continue
        cur = (m.get("is_current") or "t") in ("t", "true", True, "1")
        groups[m.get("member_id")][0 if cur else 1].append(g["name"])
    def _real(r) -> str:
        return " ".join(p.strip() for p in (r.get("first_name"), r.get("surname"))
                        if isinstance(p, str) and p.strip())

    sceners = []
    for rid, r in rel.items():
        i = _int(rid)
        if i is None or _isgroup(r):
            continue
        now, before = groups.get(rid, ([], []))
        gs = sorted(set(now), key=str.casefold)
        gs += sorted(set(before) - set(gs), key=str.casefold)
        sceners.append((i, r.get("name") or "", json.dumps(aliases.get(rid, [])),
                        json.dumps(gs), json.dumps(variants.get(rid, [])),
                        _plain_notes(r.get("notes")), (r.get("location") or "").strip(),
                        _real(r)))
    from soniqboom.core.composers import index_keys
    name_rows: set = set()

    def _name(rid, nm, kind) -> None:
        i = _int(rid)
        if i is None or not isinstance(nm, str) or not nm.strip():
            return
        k = "group" if _isgroup(rel.get(rid)) else kind
        for key in index_keys(nm):
            name_rows.add((key, i, k))
    for rid, r in rel.items():
        _name(rid, r.get("name"), "nick")
        if not _isgroup(r):
            _name(rid, _real(r), "real")
    for n in nicks:
        _name(n.get("releaser_id"), n.get("name"), "nick")
        _name(n.get("releaser_id"), n.get("abbreviation"), "variant")
    for v in nick_variants:
        _name(nick_rel.get(v.get("nick_id")), v.get("name"), "variant")
    series_name = {s.get("id"): (s.get("name") or "").strip() for s in series}
    party_cal = []
    for pid, (start, end, sid) in (party_info or {}).items():
        i = _int(pid)
        if i is None:
            continue
        party_cal.append((i, party_name.get(pid, ""), _int(sid), series_name.get(sid, ""),
                          start or "", end or ""))
    scener_links = [(i, k, v) for rid, k, v in rel_links if (i := _int(rid)) is not None]

    prods, authors, keep = [], [], set()
    for pid, ns in prod_nicks.items():
        if prod_super and prod_super.get(pid, "music") != "music":
            continue
        i = _int(pid)
        if i is None:
            continue
        rids = sorted({nick_rel.get(n) for n in ns} - {None})
        if not rids:
            continue
        keep.add(pid)
        date, _prec = prod_date.get(pid, ("", ""))
        tnames = sorted({type_name.get(t, "") for t in prod_types.get(pid, ())} - {""})
        plats = sorted({plat_name.get(x, "") for x in prod_plats.get(pid, ())} - {""})
        prods.append((i, prod_title.get(pid) or "", date, _year_of(date),
                      ", ".join(tnames), json.dumps(plats)))
        authors.extend((r, i) for r in (_int(x) for x in rids) if r is not None)
    parties = []
    for pid in keep:
        for a in dict.fromkeys(party_rel.get(pid, ())):
            parties.append((int(pid), _int(a), party_name.get(a, ""), party_year.get(a)))
    placings = []
    for pid in keep:
        for c in dict.fromkeys(placed_in.get(pid, ())):
            rank = comp_ranking.get((pid, c)) or ""
            if not rank and place_of.get((pid, c)):
                rank = str(place_of[(pid, c)])
            a = comp_party.get(c, "")
            placings.append((int(pid), rank, comp_name.get(c, ""), _int(a),
                             party_name.get(a, ""), party_year.get(a)))
    links = [(int(pid), k, v, 1 if dl else 0) for pid, k, v, dl in prod_links if pid in keep]
    return {"sceners": sceners, "scener_links": scener_links, "prods": prods,
            "authors": authors, "parties": parties, "placings": placings, "links": links,
            "names": sorted(name_rows), "party_cal": party_cal}


def _write_details(con: sqlite3.Connection, d: dict) -> None:
    """The SCENE tab's tables (``_details_from_dump``), written anew."""
    spec = (
        ("scener_detail", "releaser_id INTEGER PRIMARY KEY, name TEXT, aliases TEXT, "
                          "groups TEXT, variants TEXT, notes TEXT, location TEXT, "
                          "real_name TEXT",
         "sceners", None),
        ("scener_name", "key TEXT, releaser_id INTEGER, kind TEXT", "names", "key"),
        ("party_date", "id INTEGER PRIMARY KEY, name TEXT, series_id INTEGER, series TEXT, "
                       "start_date TEXT, end_date TEXT", "party_cal", None),
        ("scener_link", "releaser_id INTEGER, cls TEXT, param TEXT",
         "scener_links", "releaser_id"),
        ("music_prod", "id INTEGER PRIMARY KEY, title TEXT, date TEXT, year INTEGER, "
                       "type TEXT, platforms TEXT", "prods", None),
        ("prod_author", "releaser_id INTEGER, prod_id INTEGER", "authors", "releaser_id"),
        ("prod_party", "prod_id INTEGER, party_id INTEGER, name TEXT, year INTEGER",
         "parties", "prod_id"),
        ("prod_placing", "prod_id INTEGER, ranking TEXT, competition TEXT, party_id INTEGER, "
                         "party TEXT, year INTEGER", "placings", "prod_id"),
        ("prod_link", "prod_id INTEGER, cls TEXT, param TEXT, download INTEGER",
         "links", "prod_id"),
    )
    for table, cols, key, ix in spec:
        con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute(f"CREATE TABLE {table} ({cols})")
        rows = d.get(key) or []
        if rows:
            # (a row of an earlier layout lacks the columns added since: NULL)
            n = cols.count(",") + 1
            rows = [r if len(r) >= n else (*r, *([None] * (n - len(r)))) for r in rows]
            marks = ",".join("?" * n)
            con.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({marks})", rows)
        if ix:
            con.execute(f"CREATE INDEX ix_{table} ON {table}({ix})")


def refresh_index(dump_path: Path | None = None, *, mark_rebuild: bool = False) -> dict:
    """Download the Demozoo dump (~200 MB) and (re)build the local sqlite index.

    Blocking (download + parse) — callers ``run_in_executor`` it.  ``dump_path``
    lets tests pass an already-downloaded dump instead of fetching.  The index
    is built in a file of its own and replaces the old one when complete
    (readers keep the old one until then; a damaged file is replaced too).
    ``mark_rebuild`` (the automatic rebuild): write ``REBUILD_MARK`` once the
    download is in.
    """
    if not _refresh_lock.acquire(blocking=False):
        return status()                                 # (one build at a time)
    try:
        return _refresh_index(dump_path, mark_rebuild)
    finally:
        _refresh_lock.release()


_refresh_lock = threading.Lock()


def _refresh_index(dump_path: Path | None, mark_rebuild: bool = False) -> dict:
    from soniqboom.core import netpolicy
    if dump_path is None and netpolicy.blocked(DUMP_URL):
        return {**status(), "error": "Offline mode is on — the Demozoo index can't be downloaded"}
    _status.update(refreshing=True, error=None)
    tmp: Path | None = None
    db = _db_path()
    build = db.with_name(db.name + ".building")
    try:
        if dump_path is None:
            tmp = _db_path().with_suffix(".download.gz")
            # Stream with a socket timeout so a STALLED connection fails fast
            # instead of hanging this executor thread forever — a hung thread
            # blocks the server's shutdown ("waiting for background tasks") and
            # leaves it unresponsive.  ``urlretrieve`` has no timeout knob.
            req = urllib.request.Request(
                DUMP_URL, headers={"User-Agent": "SoniqBoom (+demozoo index)"})
            with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as out:  # noqa: S310 — fixed HTTPS host
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    out.write(chunk)
            src = tmp
        else:
            src = dump_path
        if mark_rebuild:
            try:
                db.with_name(REBUILD_MARK).write_text(str(INDEX_SCHEMA))
            except OSError:
                log.debug("could not write %s", REBUILD_MARK, exc_info=True)
        details: dict = {}
        unique, ambig, prod_years, prod_soundtrack, music_games, music_uses = \
            _parse_dump(src, details)
        for leftover in (build, build.with_name(build.name + "-journal")):
            leftover.unlink(missing_ok=True)            # (a build that was stopped)
        con = sqlite3.connect(build)
        try:
            # ``scener`` keeps the Demozoo releaser id (→ /sceners/{id}/ link) +
            # real name for UNIQUE names; ``ambig_prod`` holds shared-handle
            # candidates + their production title-tokens for track-title
            # disambiguation; ``prod_year`` holds every scener's dated MUSIC
            # productions for the release-year backfill.  Drop the legacy
            # group-only table.
            con.execute("DROP TABLE IF EXISTS name_group")
            con.execute("CREATE TABLE IF NOT EXISTS scener "
                        "(name TEXT PRIMARY KEY, releaser_id INTEGER, "
                        " real_name TEXT, groups TEXT)")
            con.execute("DELETE FROM scener")
            con.executemany("INSERT OR REPLACE INTO scener VALUES (?,?,?,?)",
                            [(k, v[0], v[1], v[2]) for k, v in unique.items()])
            con.execute("DROP TABLE IF EXISTS ambig_prod")
            con.execute("CREATE TABLE ambig_prod "
                        "(name TEXT, releaser_id INTEGER, real_name TEXT, "
                        " groups TEXT, ptoks TEXT)")
            con.execute("CREATE INDEX ix_ambig_name ON ambig_prod(name)")
            con.executemany("INSERT INTO ambig_prod VALUES (?,?,?,?,?)", ambig)
            con.execute("DROP TABLE IF EXISTS prod_year")
            con.execute("CREATE TABLE prod_year "
                        "(releaser_id INTEGER, ptoks TEXT, year INTEGER)")
            con.execute("CREATE INDEX ix_prod_year_rid ON prod_year(releaser_id)")
            _py_rows = []
            for rid, ptoks, yr in prod_years:
                try:
                    # yr None is a deliberate VETO row (undated production).
                    _py_rows.append((int(rid), ptoks,
                                     int(yr) if yr is not None else None))
                except (TypeError, ValueError):
                    continue
            con.executemany("INSERT INTO prod_year VALUES (?,?,?)", _py_rows)
            con.execute("DROP TABLE IF EXISTS prod_soundtrack")
            con.execute("CREATE TABLE prod_soundtrack "
                        "(music_id INTEGER, demo_title TEXT, demo_year INTEGER)")
            con.execute("CREATE INDEX ix_prod_soundtrack ON prod_soundtrack(music_id)")
            _st_rows = []
            for mid, dtitle, dyear in prod_soundtrack:
                try:
                    _st_rows.append((int(mid), dtitle,
                                     int(dyear) if dyear is not None else None))
                except (TypeError, ValueError):
                    continue
            con.executemany("INSERT INTO prod_soundtrack VALUES (?,?,?)", _st_rows)
            con.execute("DROP TABLE IF EXISTS music_game")
            con.execute("CREATE TABLE music_game "
                        "(releaser_id INTEGER, ptoks TEXT, game TEXT)")
            con.execute("CREATE INDEX ix_music_game_rid ON music_game(releaser_id)")
            _mg_rows = []
            for rid, ptoks, game in music_games:
                try:
                    _mg_rows.append((int(rid), ptoks, game))
                except (TypeError, ValueError):
                    continue
            con.executemany("INSERT INTO music_game VALUES (?,?,?)", _mg_rows)
            con.execute("DROP TABLE IF EXISTS music_use")
            con.execute("CREATE TABLE music_use "
                        "(releaser_id INTEGER, ptoks TEXT, kinds TEXT, party TEXT, "
                        " compo TEXT, place INTEGER, entries INTEGER)")
            con.execute("CREATE INDEX ix_music_use_rid ON music_use(releaser_id)")
            _mu_rows = []
            for rid, ptoks, kinds, party, compo, place, entries in music_uses:
                try:
                    _mu_rows.append((int(rid), ptoks, kinds, party, compo, place, entries))
                except (TypeError, ValueError):
                    continue
            con.executemany("INSERT INTO music_use VALUES (?,?,?,?,?,?,?)", _mu_rows)
            _write_details(con, details)
            con.execute(f"PRAGMA user_version = {INDEX_SCHEMA}")
            con.commit()
        finally:
            con.close()
        os.replace(build, db)                           # (open readers keep the old file)
        _status.update(built_at=int(time.time()), names=len(unique))
        for pattern in OLD_CACHE_FILES:                 # (the live API's cache)
            for f in db.parent.glob(pattern):
                try:
                    f.unlink()
                except OSError:
                    pass
        log.info("Demozoo index built: %d unique names + %d shared-handle "
                 "production rows + %d dated music productions + %d soundtrack links "
                 "+ %d game soundtracks + %d music uses + %d music productions "
                 "(%d links) + %d scener links",
                 len(unique), len(ambig), len(prod_years), len(prod_soundtrack),
                 len(music_games), sum(1 for r in music_uses if r[2] or r[3]),
                 len(details.get("prods", ())), len(details.get("links", ())),
                 len(details.get("scener_links", ())))
    except Exception as exc:                            # noqa: BLE001
        _status["error"] = f"refresh failed: {exc}"
        log.warning("Demozoo refresh failed: %s", exc)
    finally:
        _status["refreshing"] = False
        for f in (tmp, build, build.with_name(build.name + "-journal")):
            if f is not None:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
    return status()


def _name_variants(a: str) -> set[str]:
    """Normalised match candidates from an author string: the whole name, the
    parenthetical scene handle, and the name with the parenthetical removed."""
    out = {_norm(a)}
    m = re.search(r"\(([^)]+)\)", a)
    if m:
        out.add(_norm(m.group(1)))
    out.add(_norm(re.sub(r"\([^)]*\)", "", a)))
    return {v for v in out if len(v) >= 2}


def _production_year(prod_rows: list[tuple[frozenset, int | None]],
                     ttoks: frozenset) -> int | None:
    """Demozoo canonical release YEAR for the track whose ``_year_toks`` are
    *ttoks*, from one scener's music productions (dated AND undated).

    The gate for overwriting a library field is deliberately much stricter
    than the fuzzy ``_toks_match`` used for identity disambiguation:

    * **exact title identity** — the production's token set must EQUAL the
      track's.  Fuzzy subset/permutation matching let "Title Remix" supply its
      year for "Title" whenever the original was undated (QA C1, observed
      live: the non-remix "War in the Middle Earth" was stamped with the 1994
      Remix date).  Order is still ignored (sets), so "Plastic World" ↔
      "World of plastic" keeps matching; sequels stay distinct because
      ``_year_toks`` keeps digit tokens.
    * **undated veto** — a same-title production whose date Demozoo doesn't
      know means we cannot know which printing this track is: refuse.
    * **single-year consensus** — several same-title dated productions must
      agree; two printings a year apart ⇒ refuse.

    A wrong year is far worse than a missing one — refuse over guess.
    """
    if not ttoks:
        return None
    years: set[int] = set()
    for ptoks, year in prod_rows:
        if ptoks == ttoks:
            if year is None:
                return None                     # undated same-title sibling
            years.add(int(year))
            if len(years) > 1:
                return None
    return years.pop() if len(years) == 1 else None


def collect_updates(tracks: list[dict] | None = None,
                    matched_ids: set | None = None) -> tuple[int, list[tuple[str, dict]]]:
    """Join every retro track's ``artist`` against the index; return
    ``(matched, batch)`` WITHOUT touching the store (run in an executor).
    ``tracks``: the snapshot to join (default: every stored track);
    ``matched_ids`` (optional) collects the ids of the matched tracks.

    Stamps three things per resolved track:
      * ``scene_group`` — the composer's collective(s), as before;
      * ``year`` — the Demozoo canonical release year, under the strict
        ``_production_year`` gate (exact title identity, undated-sibling veto,
        single-year consensus).  Scene rips routinely carry the RIP year (or
        none) in the tag, so the canonical year replaces it; the original is
        preserved once in ``year_file`` and the overwrite is marked
        ``year_source: "demozoo"`` (idempotent across re-applies);
      * ``game_by_demozoo`` — the game the tune was made for (``_demozoo_game``;
        withdrawn when it no longer derives, or the composer no longer
        resolves).

    Wrong stamps get an EXIT: a track carrying ``year_source == "demozoo"``
    whose year the current gate no longer endorses (gate tightened, index
    changed, or the composer no longer resolves) is REVERTED to its preserved
    ``year_file``.  A hand-edited year (``year_source == "user"``) is never
    touched.

    Resolution covers both UNIQUE handles (``scener`` table — collected across
    ALL name variants and REFUSED when variants disagree, mirroring
    ``lookup_scener``) and SHARED handles (disambiguated by this track's title
    against ``ambig_prod``; no title match ⇒ skip).
    """
    db = _db_path()
    if not db.exists():
        raise RuntimeError("no Demozoo index — refresh it first")
    from soniqboom.core.store import get_store
    from soniqboom.core.retro import is_retro_format
    con = sqlite3.connect(db)
    store = get_store()
    matched = 0
    batch: list[tuple[str, dict]] = []
    # Prolific composers appear thousands of times — cache their production
    # rows (parsed once per releaser) instead of re-querying per track.
    prod_cache: dict[int, list[tuple[frozenset, int | None]]] = {}
    game_cache: dict[int, list[tuple[frozenset, str]]] = {}
    use_cache: dict[int, list[tuple[frozenset, str, str]]] = {}

    def _drop_use(t: dict, upd: dict) -> None:
        """Withdraw the Demozoo use / party (only a resolved composer names one)."""
        if t.get("scene_use"):
            upd["scene_use"] = None
        if t.get("scene_party"):
            upd["scene_party"] = None
        for f in ("scene_compo", "scene_place", "scene_compo_entries"):
            if t.get(f) is not None:
                upd[f] = None
    # Handle lookups depend only on the artist string and the index: memoised
    # across applies (``_memos``), so a re-join after a scan re-queries only
    # artists it has not seen.
    handle_memo = _memos()[1]

    def _revert(t: dict) -> dict:
        """Withdraw a stale demozoo stamp: restore the preserved original
        (which may be None — the track simply had no year)."""
        return {"year": t.get("year_file"), "year_source": None, "year_file": None}

    try:
        if not _has_scener_table(con):
            raise RuntimeError(
                "Demozoo index is in the legacy format — refresh it to rebuild")
        has_ambig = _has_ambig_table(con)
        has_years = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prod_year'"
        ).fetchone() is not None
        has_games = _has_table(con, "music_game")
        has_uses = _has_table(con, "music_use")
        has_compos = has_uses and _has_column(con, "music_use", "compo")
        for t in (store.all_tracks() if tracks is None else tracks):
            if not is_retro_format(t.get("format")):
                continue
            stamped = t.get("year_source") == "demozoo"
            a = (t.get("artist") or "").strip()
            if not a:
                # No artist tag — TITLE-first: resolve the composer from the song
                # title, but ONLY when the module carries an author hint (an
                # in-module "by X" credit or a multi-word archive dir) — that both
                # bounds the cost (the LIKE scans are skipped for the vast
                # unresolvable majority) and keeps precision high (a hint-
                # corroborated resolution, ``_display`` set).  Stamp the author
                # into ``composer`` (leaving ``artist`` blank so the SCENE tab
                # stays title-first) + the crew into ``scene_group``; both index
                # for search.  Only fills EMPTY fields.
                upd: dict = {}
                if stamped:
                    upd.update(_revert(t))
                if t.get("game_by_demozoo"):
                    upd["game_by_demozoo"] = None       # only a resolved composer names one
                _drop_use(t, upd)
                group = (t.get("scene_group") or "").strip()
                if (group and not (t.get("composer") or "").strip()
                        and "scene_group" not in (t.get("user_edited") or [])):
                    # A group is only ever resolved from the artist (or,
                    # below, together with a composer): with neither, it is
                    # left over from an artist that was cleared — withdraw it.
                    upd["scene_group"] = None
                    group = ""
                if not (t.get("composer") or "").strip():
                    narrow, credits = author_hints_from_track(
                        title=t.get("title"), path=t.get("path"),
                        instruments=t.get("instruments"))
                    if credits:                              # only a music CREDIT may write
                        tb = _lookup_by_title(con, t.get("title") or "",
                                              tuple(narrow), credits)
                        if tb and tb.get("_persist"):        # credit-corroborated only
                            matched += 1
                            if matched_ids is not None:
                                matched_ids.add(t["id"])
                            upd["composer"] = tb["_persist"]
                            crew = " • ".join(tb.get("groups") or [])
                            if crew and not group:
                                upd["scene_group"] = crew   # fill-only
                if upd:
                    batch.append((t["id"], upd))
                continue
            ttoks = _title_toks(t.get("title"))
            rid = None
            groups = None
            hm = handle_memo.get(a)
            if hm is None:
                # 1) Unique handle — collect across ALL variants and refuse
                #    when they point at DIFFERENT sceners (same gate as
                #    lookup_scener; taking the first hit was order-
                #    nondeterministic, QA M1).
                hits: dict[int, str] = {}
                for v in _name_variants(a):
                    row = con.execute(
                        "SELECT releaser_id, groups FROM scener WHERE name = ?", (v,)
                    ).fetchone()
                    if row and row[0] is not None:
                        hits[int(row[0])] = row[1]
                hm = [hits, None]                   # ambig rows: fetched on demand
                _memo_put(handle_memo, a, hm)
            hits = hm[0]
            if len(hits) == 1:
                rid, groups = next(iter(hits.items()))
            # 2) Shared handle — this track's title must pick ONE candidate.
            elif not hits and has_ambig and len(ttoks) >= 2:
                if hm[1] is None:
                    hm[1] = tuple(
                        (int(arid), agroups, frozenset((ptoks or "").split()))
                        for v in _name_variants(a)
                        for arid, agroups, ptoks in con.execute(
                            "SELECT releaser_id, groups, ptoks FROM ambig_prod "
                            "WHERE name = ?", (v,))
                        if arid is not None)
                winners: dict[int, str] = {}
                for arid, agroups, pset in hm[1]:
                    if _toks_match(ttoks, pset):
                        winners[arid] = agroups
                if len(winners) == 1:
                    rid, groups = next(iter(winners.items()))
            if rid is None:
                # Unresolvable (or variant-ambiguous) — withdraw any stamp we
                # can no longer stand behind.
                upd = _revert(t) if stamped else {}
                if t.get("game_by_demozoo"):
                    upd["game_by_demozoo"] = None
                _drop_use(t, upd)
                if upd:
                    batch.append((t["id"], upd))
                continue
            matched += 1
            if matched_ids is not None:
                matched_ids.add(t["id"])
            updates: dict = {}
            # Group-less sceners are indexed now — only stamp a scene_group
            # when there IS one.
            if groups and t.get("scene_group") != groups:
                updates["scene_group"] = groups
            # A user's hand-edited year (tag editor stamps year_source="user")
            # outranks the canonical Demozoo date — never clobber a deliberate
            # correction.
            if has_years and t.get("year_source") != "user":
                ytoks = _year_toks(t.get("title"))
                y = None
                if ytoks:
                    rows = prod_cache.get(rid)
                    if rows is None:
                        rows = [(frozenset((p or "").split()), yy) for p, yy in
                                con.execute("SELECT ptoks, year FROM prod_year "
                                            "WHERE releaser_id = ?", (rid,))]
                        prod_cache[rid] = rows
                    y = _production_year(rows, ttoks=ytoks)
                if y and t.get("year") != y:
                    updates["year"] = y
                    updates["year_source"] = "demozoo"
                    # Preserve the tag/rip year ONCE — a re-apply after an index
                    # update must not clobber the true original with our own
                    # earlier overwrite.  A song-database year was not in the
                    # file either (it only fills a missing one): keep year_file.
                    if (not stamped and t.get("year") is not None
                            and t.get("year_source") != "songdb"):
                        updates["year_file"] = t.get("year")
                elif y is None and stamped:
                    # The tightened gate no longer endorses this stamp — revert.
                    updates.update(_revert(t))
            # The game this tune was made for (``_demozoo_game``).
            game = None
            if has_games:
                gtoks = _year_toks(t.get("title"))
                if gtoks:
                    grows = game_cache.get(rid)
                    if grows is None:
                        grows = [(frozenset((p or "").split()), g) for p, g in
                                 con.execute("SELECT ptoks, game FROM music_game "
                                             "WHERE releaser_id = ?", (rid,))]
                        game_cache[rid] = grows
                    game = _demozoo_game(grows, gtoks, t.get("title"))
            if (t.get("game_by_demozoo") or None) != game:
                updates["game_by_demozoo"] = game
            # How the tune was used (``_demozoo_use``) — an index built before
            # the ``music_use`` table leaves the fields as they are.
            if has_uses:
                use = party = compo = None
                utoks = _year_toks(t.get("title"))
                if utoks:
                    urows = use_cache.get(rid)
                    if urows is None:
                        if has_compos:
                            urows = [(frozenset((p or "").split()), k or "", pa or "",
                                      (c or "", pl, en))
                                     for p, k, pa, c, pl, en in con.execute(
                                         "SELECT ptoks, kinds, party, compo, place, entries "
                                         "FROM music_use WHERE releaser_id = ?", (rid,))]
                        else:
                            urows = [(frozenset((p or "").split()), k or "", pa or "")
                                     for p, k, pa in con.execute(
                                         "SELECT ptoks, kinds, party FROM music_use "
                                         "WHERE releaser_id = ?", (rid,))]
                        use_cache[rid] = urows
                    use, party, compo = _demozoo_use(urows, utoks)
                if (t.get("scene_use") or None) != use:
                    updates["scene_use"] = use
                if (t.get("scene_party") or None) != party:
                    updates["scene_party"] = party
                # (an index built before the competitions were kept leaves them)
                if has_compos:
                    name, place, entries = compo or (None, None, None)
                    for f, v in (("scene_compo", name or None), ("scene_place", place),
                                 ("scene_compo_entries", entries if name else None)):
                        if t.get(f) != v:
                            updates[f] = v
            if updates:
                batch.append((t["id"], updates))
    finally:
        con.close()
    return matched, batch


def _has_scener_table(con: sqlite3.Connection) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scener'"
    ).fetchone()
    return row is not None


# ── Artist-panel lookup (Demozoo-first identity for retro/scene music) ────────

def _scener_card(rid: object, real_name: object, groups: object) -> dict:
    return {
        "releaser_id": int(rid),
        "real_name": real_name or "",
        "groups": [g for g in (groups or "").split(" • ") if g],
        "url": f"https://demozoo.org/sceners/{int(rid)}/",
    }


def _has_ambig_table(con: sqlite3.Connection) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ambig_prod'"
    ).fetchone() is not None


def lookup_scener(name: str, track_title: str | None = None) -> dict | None:
    """Offline Demozoo identity for a (retro) artist string, or ``None``.

    A UNIQUE handle resolves outright (and refuses if different name-variants of
    the artist string point at DIFFERENT sceners).  A SHARED handle resolves
    ONLY on evidence: ``track_title`` must match ONE candidate scener's actual
    Demozoo production — so "Skaven" on the module "War in the Middle Earth -Rm"
    resolves to Peter Hajba #356 (who released "War In The Middle Earth-Remix"),
    not a namesake.  No track match ⇒ refuse (refuse over guess).  Reads the
    local sqlite only — fast, offline, never raises.
    Returns ``{releaser_id, real_name, groups[], url}``.
    """
    db = _db_path()
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(db)
        try:
            if not _has_scener_table(con):
                return None                     # legacy index — needs a refresh
            variants = _name_variants(name)
            # 1) Unique names.
            hits: dict[int, tuple] = {}
            for v in variants:
                row = con.execute(
                    "SELECT releaser_id, real_name, groups FROM scener WHERE name = ?",
                    (v,),
                ).fetchone()
                if row and row[0] is not None:
                    hits[int(row[0])] = row
            if len(hits) == 1:
                rid, row = next(iter(hits.items()))
                return _scener_card(rid, row[1], row[2])
            if len(hits) > 1:
                # Variants disagree (only possible when the artist carries a
                # parenthetical).  A parenthetical group/handle that collides
                # with an UNRELATED scener must not veto the authoritative
                # pre-paren name — "Mark Cooksey (Dr K)" is the person "mark
                # cooksey"; "dr k" is a homonym of a different scener.  Prefer
                # the paren-stripped primary when it alone resolves to one
                # scener; otherwise the disagreement is genuine → refuse.
                primary = _norm(re.sub(r"\([^)]*\)", "", name))
                if len(primary) >= 2:
                    row = con.execute(
                        "SELECT releaser_id, real_name, groups FROM scener "
                        "WHERE name = ?", (primary,)).fetchone()
                    if row and row[0] is not None:
                        return _scener_card(int(row[0]), row[1], row[2])
                return None
            # 2) Shared handle.  A name lands in ``ambig_prod`` when >1 Demozoo
            #    releaser carries it — but only the ones who RELEASED something
            #    appear here, so a "shared" handle often has a single real
            #    candidate (the productionless namesakes can't be a music
            #    track's author).  Gather the candidates:
            if not _has_ambig_table(con):
                return None
            cands: dict[int, tuple] = {}        # rid → (real, groups)
            prods: dict[int, list[frozenset]] = {}
            for v in variants:
                for rid, real, groups, ptoks in con.execute(
                    "SELECT releaser_id, real_name, groups, ptoks "
                    "FROM ambig_prod WHERE name = ?", (v,),
                ):
                    if rid is None:
                        continue
                    rid = int(rid)
                    cands[rid] = (real, groups)
                    prods.setdefault(rid, []).append(
                        frozenset((ptoks or "").split()))
            if not cands:
                return None
            if len(cands) == 1:                 # sole producer of that handle → them
                rid, (real, groups) = next(iter(cands.items()))
                return _scener_card(rid, real, groups)
            # Genuinely >1 candidate — the track title must pick ONE production.
            ttoks = _title_toks(track_title)
            if len(ttoks) < 2:
                return None
            winners = {rid: cands[rid] for rid, plist in prods.items()
                       if any(_toks_match(ttoks, pt) for pt in plist)}
            if len(winners) != 1:              # 0 = no evidence, >1 = still ambiguous
                return None
            rid, (real, groups) = next(iter(winners.items()))
            return _scener_card(rid, real, groups)
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _detail_con() -> "sqlite3.Connection | None":
    """A read-only connection to an index holding the SCENE tab's details
    (``INDEX_SCHEMA``), or None."""
    db = _db_path()
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    except Exception:                                   # noqa: BLE001
        return None
    try:
        if _has_table(con, "music_prod"):
            return con
    except Exception:                                   # noqa: BLE001
        pass
    con.close()
    return None


def index_schema() -> int:
    """The layout of the index on disk (sqlite ``user_version``; 0: none or
    built before the layout was numbered)."""
    db = _db_path()
    if not db.exists():
        return 0
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            return int(con.execute("PRAGMA user_version").fetchone()[0])
        finally:
            con.close()
    except Exception:                                   # noqa: BLE001
        return 0


def needs_rebuild() -> bool:
    """An index is there, of an older layout than this version writes: its
    SCENE tab details are missing until it is built again."""
    return has_index() and index_schema() < INDEX_SCHEMA


# (a link target may hold one level of parentheses: …/wiki/Foo_(musician))
_MD_TARGET = r"\((?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?\)"
_MD_IMAGE = re.compile(r"!\[[^\]]*\]" + _MD_TARGET)
# (link words may hold one level of brackets: "[[pouet.net thread]](…)")
_MD_LINK = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]" + _MD_TARGET)
# footnotes ("…for Gate.[^1]" … "[^1]: Bruno's Music Box II by Gate"): kept as [1]
_MD_FOOT_DEF = re.compile(r"(?m)^[ \t]{0,3}\[\^([^\]\s]+)\]:[ \t]*")
_MD_FOOT = re.compile(r"\[\^([^\]\s]+)\]")
_MD_REF_LINK = re.compile(r"\[([^\]]+)\]\[[^\]]*\]")
_MD_REF_DEF = re.compile(r"(?m)^[ \t]{0,3}\[[^\]]+\]:[ \t]*\S+.*$")
_MD_AUTOLINK = re.compile(r"<((?:https?|mailto):[^>\s]+)>", re.I)
_MD_BR = re.compile(r"<br\s*/?>", re.I)
_MD_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?/?>")
_MD_ESC = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>|~])")
# (emphasis may run over a line break, never over a paragraph)
_MD_STRONG = re.compile(r"(\*\*|__)(?=\S)((?:(?!\n\n).)+?)(?<=\S)\1", re.S)
_MD_EM = re.compile(r"(?<![\w*])([*_])(?=[^\s*_])((?:(?!\n\n).)+?)(?<=[^\s*_])\1(?![\w*])", re.S)
_MD_CODE = re.compile(r"`([^`]*)`")
_MD_ESCAPED = ""                      # (an escaped character, until the end)


_NOTES_CAP = 10_000                             # (the longest profile: ~7,000 characters)


def _plain_notes(md: object) -> str:
    """A Demozoo profile's notes (Markdown) as plain text: a link keeps its
    words, a footnote is kept as ``[1]`` (its text as a ``[1] …`` line),
    images, tags and reference definitions go, emphasis and code marks
    go (a lone ``*`` — "5*" — stays), list bullets, headings and quote marks
    go, a backslash-escaped character stays as written, paragraphs stay."""
    if not isinstance(md, str) or not md.strip():
        return ""
    t = md[:_NOTES_CAP].replace("\r\n", "\n").replace(_MD_ESCAPED, "")
    t = _MD_ESC.sub(lambda m: _MD_ESCAPED + format(ord(m.group(1)), "x") + ";", t)
    t = _MD_FOOT_DEF.sub(r"[\1] ", t)
    t = _MD_FOOT.sub(r"[\1]", t)
    t = _MD_IMAGE.sub("", t)
    t = _MD_LINK.sub(r"\1", t)
    t = _MD_REF_DEF.sub("", t)
    t = _MD_REF_LINK.sub(r"\1", t)
    t = _MD_AUTOLINK.sub(r"\1", t)
    t = _MD_BR.sub("\n", t)
    t = _MD_TAG.sub("", t)
    t = _MD_CODE.sub(r"\1", t)
    t = _MD_STRONG.sub(r"\2", t)
    t = _MD_EM.sub(r"\2", t)
    t = re.sub(r"(?m)^[ \t]*(?:>[ \t]?)+", "", t)
    t = re.sub(r"(?m)^[ \t]*(?:[-*+]|#+)[ \t]+", "", t)
    t = re.sub(_MD_ESCAPED + r"([0-9a-f]+);", lambda m: chr(int(m.group(1), 16)), t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"(?m)^ | $", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _links_of(rows) -> list[dict]:
    """``[(link type, parameter[, download])]`` as links, in Demozoo's order
    (external before downloads; the plain web address first, then by type),
    without the types Demozoo no longer shows and without repeats."""
    from soniqboom.core.demozoo_links import ARCHIVED, link, sort_key
    rows = sorted((r for r in rows if r[0] not in ARCHIVED),
                  key=lambda r: (r[2] if len(r) > 2 else 0, sort_key(r[0])))
    out, seen = [], set()
    for r in rows:
        lk = link(r[0], r[1])
        if lk and lk["url"] not in seen:
            seen.add(lk["url"])
            out.append(lk)
    return out


def scener_details(releaser_id: object) -> dict | None:
    """A scener's details from the index — ``{name, aliases, groups, variants,
    notes, location, links, demozoo_url}`` (``variants``: abbreviations and
    other spellings of the nicks; ``notes``: the profile's notes as plain text;
    ``links``: ``[{url, label, class}]``, ``demozoo_links``);
    None when the index has no details (an older layout) or no such scener."""
    try:
        rid = int(releaser_id)
    except (TypeError, ValueError):
        return None
    con = _detail_con()
    if con is None:
        return None
    try:
        real = ", real_name" if _has_column(con, "scener_detail", "real_name") else ", ''"
        row = con.execute("SELECT name, aliases, groups, variants, notes, location" + real +
                          " FROM scener_detail "
                          "WHERE releaser_id = ?", (rid,)).fetchone()
        if row is None:
            return None
        links = _links_of(con.execute("SELECT cls, param FROM scener_link "
                                      "WHERE releaser_id = ? ORDER BY rowid", (rid,)))
        return {"name": row[0], "aliases": json.loads(row[1] or "[]"),
                "groups": json.loads(row[2] or "[]"),
                "variants": json.loads(row[3] or "[]"),
                "notes": row[4] or "", "location": row[5] or "", "links": links,
                "real_name": row[6] or "",
                "demozoo_url": f"https://demozoo.org/sceners/{rid}/"}
    except Exception:                                   # noqa: BLE001 — the offline card stays
        log.debug("Demozoo scener %s details failed", rid, exc_info=True)
        return None
    finally:
        con.close()


def identity_rows(keys) -> dict:
    """``{key: [(releaser_id, kind)]}`` of the names (``scener_name``, keys
    as ``composers.index_keys`` makes them) — the composer identities'
    Demozoo evidence; {} for an index without the table (an older layout,
    none) — the identities then join no spellings by Demozoo."""
    con = _detail_con()
    if con is None:
        return {}
    out: dict = {}
    try:
        if not _has_table(con, "scener_name"):
            return {}
        ks = list(dict.fromkeys(k for k in keys if k))
        for i in range(0, len(ks), 500):
            part = ks[i:i + 500]
            marks = ",".join("?" * len(part))
            for key, rid, kind in con.execute(
                    f"SELECT key, releaser_id, kind FROM scener_name WHERE key IN ({marks})",
                    part):
                if rid is not None:
                    out.setdefault(key, []).append((int(rid), kind))
        return out
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo identity rows failed", exc_info=True)
        return {}
    finally:
        con.close()


def identity_details(releaser_ids) -> dict:
    """``{releaser_id: {name, real_name, aliases, variants, groups}}`` of the
    people (``scener_detail``) — the composer identities' names; {} without
    the details."""
    con = _detail_con()
    if con is None:
        return {}
    out: dict = {}
    try:
        if not _has_table(con, "scener_detail"):
            return {}
        real = ", real_name" if _has_column(con, "scener_detail", "real_name") else ", ''"
        rids = sorted({int(r) for r in releaser_ids if r is not None})
        for i in range(0, len(rids), 500):
            part = rids[i:i + 500]
            marks = ",".join("?" * len(part))
            for rid, name, aliases, variants, groups, rn in con.execute(
                    "SELECT releaser_id, name, aliases, variants, groups" + real +
                    f" FROM scener_detail WHERE releaser_id IN ({marks})", part):
                out[int(rid)] = {"name": name or "", "real_name": rn or "",
                                 "aliases": json.loads(aliases or "[]"),
                                 "variants": json.loads(variants or "[]"),
                                 "groups": json.loads(groups or "[]")}
        return out
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo identity details failed", exc_info=True)
        return {}
    finally:
        con.close()


def scener_placings(releaser_id: object) -> list[dict] | None:
    """Every competition placing of a person's music productions —
    ``[{title, rank, place, competition, party, year, url, party_url}]``,
    newest first, best place first within a party; None without the
    details."""
    try:
        rid = int(releaser_id)
    except (TypeError, ValueError):
        return None
    con = _detail_con()
    if con is None:
        return None
    try:
        rows = con.execute(
            "SELECT p.id, p.title, pl.ranking, pl.competition, pl.party_id, pl.party, pl.year "
            "FROM prod_author a JOIN music_prod p ON p.id = a.prod_id "
            "JOIN prod_placing pl ON pl.prod_id = p.id WHERE a.releaser_id = ?",
            (rid,)).fetchall()
        out = []
        for pid, title, rank, comp, party_id, party, year in rows:
            out.append({"title": title or "", "rank": rank or "",
                        "place": _place(None, rank), "competition": comp or "",
                        "party": party or "", "year": year,
                        "url": f"https://demozoo.org/productions/{pid}/",
                        "party_url": f"https://demozoo.org/parties/{party_id}/" if party_id else ""})
        out.sort(key=lambda r: (-(r["year"] or 0), r["party"].casefold(),
                                r["place"] if r["place"] is not None else 1 << 20,
                                r["title"].casefold()))
        return out
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo placings of %s failed", rid, exc_info=True)
        return None
    finally:
        con.close()


_cal_memo: tuple | None = None


def party_calendar() -> list[dict] | None:
    """Every party with its dates and series — ``[{id, name, series_id,
    series, start, end}]`` (``start`` / ``end``: ``datetime.date`` or None) —
    from the index (memoised per index file); None for an index without the
    dates (an older layout: Settings offers the refresh)."""
    global _cal_memo
    sig = _index_sig()
    if sig is None:
        return None
    if _cal_memo is not None and _cal_memo[0] == sig:
        return _cal_memo[1]
    con = _detail_con()
    if con is None:
        return None
    try:
        if not _has_table(con, "party_date"):
            return None
        out = []
        for pid, name, sid, series, start, end in con.execute(
                "SELECT id, name, series_id, series, start_date, end_date FROM party_date"):
            out.append({"id": pid, "name": name or "", "series_id": sid,
                        "series": series or "", "start": _date_of(start),
                        "end": _date_of(end)})
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo party calendar failed", exc_info=True)
        return None
    finally:
        con.close()
    _cal_memo = (sig, out)
    return out


def _date_of(v: object):
    """``"2019-04-19"`` → that ``date``; anything else (a year alone, a
    month) → None."""
    import datetime
    if not isinstance(v, str):
        return None
    m = re.match(r"^\s*(\d{4})-(\d{2})-(\d{2})", v)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


async def fetch_scener_details(releaser_id: int) -> dict | None:
    """``scener_details`` off the event loop (the name the SCENE tab and the
    artist card call it by — it was a live API call until Demozoo's API asked
    for a key; the export carries the same)."""
    import asyncio
    return await asyncio.to_thread(scener_details, releaser_id)


# ── SCENE-tab enrichment (discography + release details) ──────────────────────
# The retro-track SCENE tab surfaces a composer's Demozoo discography and — when
# the current track matches ONE of their productions — that production's release
# details.  Read from the index (``_details_from_dump``: the export's MUSIC
# productions with their platforms, release parties, placings and links) — no
# request to Demozoo's API, which asks for a key since November 2026.
def _year_of(release_date: object) -> int | None:
    """First plausible 4-digit year in a Demozoo date ("1997-08-05", "2017", or
    ``None``) → ``int``, else ``None`` (dates are free-form / partial upstream)."""
    if not isinstance(release_date, str):
        return None
    m = re.search(r"\b(\d{4})\b", release_date)
    if m:
        y = int(m.group(1))
        if 1975 <= y <= 2100:
            return y
    return None


def scener_productions(releaser_id: object) -> list[dict] | None:
    """A scener's MUSIC productions from the index ``[{id, title, year, type,
    platforms, url}]`` — all of them (the release match needs every one; the
    panel shows the first few), newest first (undated last); None when the
    index has no details (an older layout)."""
    try:
        rid = int(releaser_id)
    except (TypeError, ValueError):
        return None
    con = _detail_con()
    if con is None:
        return None
    try:
        rows = con.execute(
            "SELECT p.id, p.title, p.year, p.type, p.platforms, p.date FROM prod_author a "
            "JOIN music_prod p ON p.id = a.prod_id WHERE a.releaser_id = ? "
            "ORDER BY (p.date IS NULL OR p.date = ''), p.date DESC, p.id DESC",
            (rid,)).fetchall()
        return [{"id": pid, "title": title or "", "year": year, "type": typ or "",
                 "platforms": json.loads(plats or "[]"),
                 "url": f"https://demozoo.org/productions/{pid}/"}
                for pid, title, year, typ, plats, _date in rows]
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo productions of %s failed", rid, exc_info=True)
        return None
    finally:
        con.close()


async def fetch_scener_productions(releaser_id: int) -> list[dict] | None:
    """``scener_productions`` off the event loop."""
    import asyncio
    return await asyncio.to_thread(scener_productions, releaser_id)


def production_detail(production_id: object) -> dict | None:
    """ONE music production's release details from the index — year, type,
    platforms, release parties, competition placings, external and download
    links (``demozoo_links``); None when unknown or the index has no details."""
    try:
        pid = int(production_id)
    except (TypeError, ValueError):
        return None
    con = _detail_con()
    if con is None:
        return None
    try:
        row = con.execute("SELECT title, year, type, platforms FROM music_prod WHERE id = ?",
                          (pid,)).fetchone()
        if row is None:
            return None
        parties = [{"name": n, "year": y,
                    "url": f"https://demozoo.org/parties/{a}/" if a else ""}
                   for a, n, y in con.execute(
                       "SELECT party_id, name, year FROM prod_party WHERE prod_id = ? "
                       "ORDER BY year, name", (pid,)) if n]
        placings = [{"rank": rank or "", "competition": comp or "", "party": party or "",
                     "year": y, "url": f"https://demozoo.org/parties/{a}/" if a else ""}
                    for rank, comp, a, party, y in con.execute(
                        "SELECT ranking, competition, party_id, party, year FROM prod_placing "
                        "WHERE prod_id = ? ORDER BY year, party", (pid,))]
        links = _links_of(con.execute("SELECT cls, param, download FROM prod_link "
                                      "WHERE prod_id = ? ORDER BY rowid", (pid,)))
        return {"id": pid, "title": row[0] or "", "year": row[1], "type": row[2] or "",
                "platforms": json.loads(row[3] or "[]"), "parties": parties,
                "placings": placings, "links": links,
                "url": f"https://demozoo.org/productions/{pid}/"}
    except Exception:                                   # noqa: BLE001
        log.debug("Demozoo production %s detail failed", pid, exc_info=True)
        return None
    finally:
        con.close()


async def fetch_production_detail(production_id: int) -> dict | None:
    """``production_detail`` off the event loop."""
    import asyncio
    return await asyncio.to_thread(production_detail, production_id)


def _production_soundtracks(music_id: object, limit: int = 6) -> list[dict]:
    """Demos/intros that used a MUSIC production as their soundtrack, newest
    first → ``[{title, year}]``.  Offline + best-effort: empty on any error or a
    pre-soundtrack index (no ``prod_soundtrack`` table) — never raises."""
    try:
        mid = int(music_id)
    except (TypeError, ValueError):
        return []
    db = _db_path()
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(db)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='prod_soundtrack'"
            ).fetchone():
                return []
            rows = con.execute(
                "SELECT demo_title, demo_year FROM prod_soundtrack WHERE music_id = ?",
                (mid,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for title, year in sorted(rows, key=lambda r: (r[1] or 0), reverse=True):
        t = (title or "").strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append({"title": t, "year": year})
        if len(out) >= limit:
            break
    return out


# A "by X" credit in a module's sample/instrument text names the COMPOSER only
# when it is a bare "By X" signature or is qualified by a MUSIC word ("music by
# X", "composed by X", "tune by X").  A wrong composer write is permanent, so
# the word before "by" is gated by POSITION (the sample list is one credit
# fragment per slot):
#   • same slot  → WHITELIST — only a music word or nothing; a blacklist is
#     unwinnable there (defeated by any omitted word "gr by X", and by any
#     punctuation that detaches the prefix "graphics: by X").
#   • previous slot (a bare "By X" here, its role word one slot up) → a targeted
#     ROLE blacklist; a whitelist would wrongly kill 800+ real "By <scener>"
#     signatures that trail unrelated sample text (measured on the library).
_MUSIC_BY_WORDS = frozenset(
    "music musik musics muzik muzak composed compose composition composer "
    "tune tunes song songs melody melodies score scored soundtrack theme "
    "tracked mus msc".split())              # "tracked" = sequenced in a tracker
_ROLE_BY_WORDS = frozenset(
    "gfx graphics graphix graphic grafix grafik grafics gr grfx gpx graphx gph "
    "pixels pixel logo logos font fonts design designed ripped rip ripper ripping "
    "cracked crack code coded coding program programmed programming prog "
    "greets greetings greetz loader art artwork picture pics image images "
    "converted conversion convert ported swap swapped trained trainer sfx fx "
    "sound sounds sample samples sampled voice voices vocals words lyrics text "
    "ascii ansi vga menu docs chars charset copper wizard prowizard".split())
# name AFTER "by": starts alnum; "/" and "|" are hard stops (clause separators,
# so a later "music by Y" after "ripped by X / …" is still reachable); "-" is
# kept so hyphenated handles ("4-mat") survive.
_BY_RE = re.compile(r"\bby\b\s+([A-Za-z0-9][A-Za-z0-9 .'&-]{1,39})", re.I)
# the last alphabetic word BEFORE a "by", skipping any trailing punctuation.
_PRED_RE = re.compile(r"([A-Za-z]+)[^A-Za-z]*$")
_WORD_RE = re.compile(r"[A-Za-z]+")


def _slot_role_veto(text: str) -> bool:
    """Does a PREVIOUS sample slot veto a bare "By X" in the next slot?  Yes when
    the slot credits a non-music ROLE ("cracked together", "converted in 0.30
    min", "samples & jingles") and does NOT also name a music role — the WHOLE
    slot is scanned, not just its last word, because the role verb is often
    non-terminal.  A slot that pairs a role with a music word ("composed &
    sampled") is not a veto: the credit is (also) musical."""
    toks = {w.lower() for w in _WORD_RE.findall(text or "")}
    return bool(toks & _ROLE_BY_WORDS) and not (toks & _MUSIC_BY_WORDS)


def _music_credits(instruments: "list | None") -> list[str]:
    """Composer handles from a module's sample/instrument text.  The sample list
    is one credit fragment per slot, so two positions get two gates:
      • predecessor IN the same slot → strict WHITELIST: "music/composed/tune/…
        by X" or a bare "By X"; every other word (known-bad OR unknown) refused,
        so an omitted role word or a punctuation-detached prefix ("graphics: by
        X") cannot leak a wrong composer.
      • bare "By X" whose role word is in the PREVIOUS slot → the whole previous
        slot is scanned for a KNOWN role word (with no co-occurring music word);
        a whitelist is wrong here (800+ real library signatures follow unrelated
        text, measured), but a last-word-only check missed non-terminal roles
        ("cracked together" / "by X").  Only the IMMEDIATELY preceding slot is
        inspected — a role word ≥2 slots up (or a source named far above a bare
        re-statement, e.g. a converted cover) is a known, rare residual.
    A wrong composer write is permanent, so this errs toward missing a credit.
    Original case kept."""
    ins_list = list(instruments or [])
    out: list[str] = []
    for i, ins in enumerate(ins_list[:6]):
        s = ins if isinstance(ins, str) else ""
        for m in _BY_RE.finditer(s):
            pm = _PRED_RE.search(s[:m.start()])
            if pm is not None:
                if pm.group(1).lower() not in _MUSIC_BY_WORDS:
                    continue                # non-music / unrecognised qualifier
            elif i > 0:                     # bare here — scan the previous slot
                prev = ins_list[i - 1]
                if _slot_role_veto(prev if isinstance(prev, str) else ""):
                    continue                # "gfx"/"ripped"/… by X across slots
            # Trim the group / collaborator / year tail so "By Purple Motion of
            # the Future Crew", "By Purple Motion -93" and "… '97" all →
            # "Purple Motion", while a numeric handle ("Catch 22", "Area 51") and
            # a hyphen handle ("4-mat") are kept — only a plausible YEAR (a
            # space-dash tail, a 'NN apostrophe-year, or 19xx/20xx) is stripped.
            h = re.sub(r"\s+(?:of|from|feat\.?|ft\.?|and)\b.*$"
                       r"|\s*[/&|].*$|\s+-.*$|\s+['’]\d{2}$"
                       r"|\s+(?:19|20)\d{2}$", "",
                       m.group(1), flags=re.I).strip(" .-'")
            if len(h) >= 2:
                out.append(h)
    return out


def author_hints_from_track(*, title: str | None = None, path: str | None = None,
                            instruments: "list | None" = None,
                            ) -> "tuple[list[str], dict[str, str]]":
    """Return ``(narrow, credits)`` for a scene module with NO artist tag.

    ``credits`` is ``{normalised: original-case}`` for AUTHORSHIP handles only —
    an in-module music "by X" credit (see ``_music_credits``).  These are the ONLY
    hints allowed to PERSIST an author (a wrong composer write is permanent), and
    the original case is kept for the stored value.

    ``narrow`` is the normalised list used ONLY to NARROW a title search for
    DISPLAY (never to write): the credits PLUS weak signals — the archive's parent
    directory and the title's trailing handle, kept only when multi-word (a bare
    single word there resolves to a random namesake)."""
    credits: dict[str, str] = {}
    for c in _music_credits(instruments):
        n = _norm(c)
        if len(n) >= 2 and n not in credits:
            credits[n] = c
    weak: list[str] = []
    m = re.search(r"\s[-–—]\s*([A-Za-z0-9 .'&]{2,40})$", title or "")
    if m:
        weak.append(m.group(1))
    parts = [x for x in re.split(r"[/\\]", (path or "").split("::", 1)[0]) if x]
    if len(parts) >= 2:
        weak.append(re.sub(r"[_\-]+", " ", parts[-2]))
    narrow = list(credits)
    for h in weak:                                          # dir/suffix — multi-word only
        n = _norm(h)
        if len(n.split()) >= 2 and n not in credits and n not in narrow:
            narrow.append(n)
    return narrow, credits


def _title_seed_ok(toks: frozenset) -> bool:
    """A token set distinctive enough to search on: ≥2 tokens, or one ≥5 chars."""
    return len(toks) >= 2 or any(len(t) >= 5 for t in toks)


def lookup_by_title(title: str, *, year: int | None = None,
                    author_hints: tuple = (),
                    credit_hints: "dict | None" = None) -> dict | None:
    """Title-FIRST offline Demozoo identity: the scener who released a production
    whose title matches THIS track's.  A wrong attribution is worse than none, so
    the confidence gate is strict:
      • the title needs a distinctive seed (≥2 tokens, or one ≥5 chars);
      • a candidate production's title must be a token-SUBSET of the track title
        and itself distinctive;
      • a UNIQUE candidate resolves ONLY when its production title is MULTI-word
        (a bare single common word — "Access", "Agenda" — is coincidence, not
        authorship) OR an author hint agrees; a SHARED title resolves ONLY when
        the hints point to exactly one candidate; credited-author evidence that
        points at a DIFFERENT scener refuses.
    Refuses (``None``) otherwise.  Reads the local sqlite only; never raises.
    Returns ``{releaser_id, real_name, groups[], url, _display}`` or ``None``.
    ``year`` is accepted for API stability but intentionally NOT used to break
    ties — scene rip tags carry the RIP year, not the composition year, so it
    would select a namesake.

    Memoised per index file (``_memos``): the answer depends only on the
    title's tokens and the hints."""
    return _lookup_by_title(None, title, tuple(author_hints), credit_hints)


def _copy_card(card: dict | None) -> dict | None:
    return None if card is None else {**card, "groups": list(card.get("groups") or [])}


def _lookup_by_title(con: "sqlite3.Connection | None", title: str,
                     author_hints: tuple, credit_hints: "dict | None") -> dict | None:
    """``lookup_by_title`` on an open connection (``collect_updates`` shares
    its own; None opens one).  Returns a copy of the memoised card."""
    ttoks = _title_toks(title)
    if not _title_seed_ok(ttoks):
        return None
    # Search EVERY distinctive token (not just the longest) so a ripper's extra
    # suffix ("Access [Longmix]") can't hide the real title token.  Bounded.
    seeds = sorted((t for t in ttoks if len(t) >= 5), key=len, reverse=True)[:4]
    if not seeds:
        return None
    memo = _memos()[0]
    key = (ttoks, author_hints, tuple(sorted((credit_hints or {}).items())))
    cached = memo.get(key, _MISS)
    if cached is not _MISS:
        return _copy_card(cached)
    own = con is None
    if own:
        db = _db_path()
        if not db.exists():
            return None
    try:
        if own:
            con = sqlite3.connect(db)
        try:
            card = _resolve_title(con, ttoks, seeds, author_hints, credit_hints)
        finally:
            if own:
                con.close()
    except sqlite3.Error:
        return None                                     # never memoised
    _memo_put(memo, key, card)
    return _copy_card(card)


def _resolve_title(con: sqlite3.Connection, ttoks: frozenset, seeds: list,
                   author_hints: tuple, credit_hints: "dict | None") -> dict | None:
    """The uncached title-first resolution (see ``lookup_by_title``)."""
    if not _has_scener_table(con) or not _has_ambig_table(con):
        return None
    cand: dict[int, dict] = {}

    def _consider(rid: object, ptoks: object,
                  real: object = None, groups: object = None) -> None:
        pt = frozenset((ptoks or "").split())
        if rid is None or not pt or not (pt <= ttoks) or not _title_seed_ok(pt):
            return
        d = cand.setdefault(int(rid), {})
        if len(pt) >= 2:
            d["multi"] = True                       # multi-word title = corroborated
        if real is not None:
            d["real_name"], d["groups"] = real, groups

    for seed in seeds:
        like = f"%{seed}%"
        for _n, rid, real, groups, ptoks in con.execute(
                "SELECT name, releaser_id, real_name, groups, ptoks "
                "FROM ambig_prod WHERE ptoks LIKE ?", (like,)):
            _consider(rid, ptoks, real, groups)
        for rid, ptoks, _yr in con.execute(
                "SELECT releaser_id, ptoks, year FROM prod_year WHERE ptoks LIKE ?", (like,)):
            _consider(rid, ptoks)
    if not cand:
        return None
    for rid, d in cand.items():                     # fill any missing name
        if "real_name" not in d:
            r = (con.execute("SELECT real_name, groups FROM scener "
                             "WHERE releaser_id = ? LIMIT 1", (rid,)).fetchone()
                 or con.execute("SELECT real_name, groups FROM ambig_prod "
                                "WHERE releaser_id = ? LIMIT 1", (rid,)).fetchone())
            if r:
                d["real_name"], d["groups"] = r[0], r[1]
    # _H = every releaser the author hints point to; inter = candidates one
    # points to.
    _H: set[int] = set()
    inter: dict[int, str] = {}
    for h in author_hints:
        for v in _name_variants(h):
            rr = con.execute("SELECT releaser_id FROM scener WHERE name = ?", (v,)).fetchone()
            if rr and rr[0] is not None:
                _H.add(int(rr[0]))
                if int(rr[0]) in cand:
                    inter.setdefault(int(rr[0]), h)
            for (arid,) in con.execute("SELECT releaser_id FROM ambig_prod WHERE name = ?", (v,)):
                if arid is not None:
                    _H.add(int(arid))
                    if int(arid) in cand:
                        inter.setdefault(int(arid), h)
    # A MULTI-word production title (≥2 shared tokens) is distinctive
    # enough to resolve on its own; single-token subset matches ("Motion"
    # for a "Global Motion" track) are pollution and never resolve alone.
    strong = [rid for rid, d in cand.items() if d.get("multi")]
    winner: int | None = None
    disp: str | None = None
    if len(inter) == 1:                             # title + credited author AGREE
        winner = next(iter(inter))
        disp = inter[winner]
    elif len(strong) == 1:                          # exactly ONE multi-word match
        only = strong[0]
        if _H and only not in _H:                   # credit points elsewhere → refuse
            return None
        winner = only
    if winner is None:                              # bare single word (needs a hint)
        return None                                 # or a shared title → refuse
    d = cand[winner]
    card = _scener_card(winner, d.get("real_name"), d.get("groups"))
    if disp:
        card["_display"] = disp.title()
        # PERSIST-eligible ONLY when the corroborating hint is a music
        # CREDIT (not a weak dir/suffix, not the no-hint strong path) —
        # a wrong composer write is permanent.  Original case preserved.
        cred = (credit_hints or {}).get(disp)
        if cred:
            card["_persist"] = cred
    return card


_NAMED_RE = (re.compile(r"^(?P<rest>.+?)\s+(?:-|–|—|by)\s+(?P<who>[^-–—]+)$", re.I),
             re.compile(r"^(?P<who>[^-–—]+?)\s+(?:-|–|—)\s+(?P<rest>.+)$"))


def _title_naming(title: object, names) -> frozenset | None:
    """The tokens of ``title`` without the composer it names — "Starshine -
    PM" → {"starshine"} when "PM" is one of ``names`` — set off by " - " / " by "
    (after the title) or " - " (before it); None when it names none of them."""
    if not isinstance(title, str):
        return None
    own = {_norm(n) for n in names if isinstance(n, str) and _norm(n)}
    for rx in _NAMED_RE:
        m = rx.match(title.strip())
        if m and _norm(m.group("who")) in own:
            rest = _year_toks(_destylize(m.group("rest")))
            if rest:
                return rest
    return None


async def _scene_card_from_base(base: dict, name: str,
                                track_title: str | None) -> dict:
    """The SCENE tab's details for an ALREADY-resolved Demozoo identity, from
    the index — the scener's aliases, groups and links, their music
    discography plus, when the current track matches exactly ONE of their
    productions by title, that production's release details (year overwrite,
    type, platform, party, placing, links).  An index without the details (an
    older layout) degrades to identity-only.  Never raises.  ``base`` is the
    identity (``{releaser_id, real_name, groups, url}``); ``name`` is the
    display handle.  Returns ``{found, artist, discography, release}``.
    """
    import asyncio
    try:
        rid = base["releaser_id"]
        details, prods = await asyncio.gather(
            fetch_scener_details(rid),
            fetch_scener_productions(rid),
        )
        groups = base.get("groups") or []
        aliases: list[str] = []
        links: list[dict] = []
        if details:
            groups = details.get("groups") or groups
            aliases = [a for a in (details.get("aliases") or []) if a]
            links = details.get("links") or []
        artist = {
            "name": name,
            "real_name": base.get("real_name") or "",
            "groups": groups,
            "aliases": aliases,
            "links": links,
            "location": (details or {}).get("location") or "",
            "url": base["url"],
        }
        prods = prods or []
        # Release block — the ONE production whose title matches this track
        # (refuse >1: two matches ⇒ ambiguous, no year overwrite).
        release = None
        ttoks = _title_toks(_destylize(track_title))     # "][" → "ii" so a module's
        winners: list = []                               # "Unreal ][" matches "Unreal II"
        if len(ttoks) >= 2 and prods:
            winners = [p for p in prods
                       if _toks_match(ttoks, _title_toks(p.get("title")))]
        if not winners and prods:
            # A title that names its composer after " - " / " by " (or before
            # " - "): "Starshine - PM", "Mosaic by Purple Motion".  The rest
            # must be EXACTLY one production's title, digits kept ("Starshine
            # 2 - PM" is no "Starshine").
            rest = _title_naming(track_title, (name, base.get("real_name"),
                                               *(details or {}).get("aliases", ()),
                                               *(details or {}).get("variants", ())))
            if rest:
                exact = [p for p in prods if _year_toks(p.get("title")) == rest]
                if len(exact) == 1:
                    winners = exact
        if len(winners) == 1:
            w = winners[0]
            detail = await fetch_production_detail(w.get("id")) if w.get("id") else None
            if detail:
                # Backfill year/type/platform/title from the discography row
                # when the detail response omits them — a thin production
                # detail (null release_date, no types) must never suppress
                # the year overwrite when the list row carried the year.
                release = dict(detail)
                release["year"] = detail.get("year") or w.get("year")
                release["type"] = detail.get("type") or w.get("type") or ""
                release["platforms"] = detail.get("platforms") or w.get("platforms") or []
                release["title"] = detail.get("title") or w.get("title") or ""
            else:
                release = {
                    "id": w.get("id"), "title": w.get("title"),
                    "year": w.get("year"), "type": w.get("type"),
                    "platforms": w.get("platforms") or [], "parties": [],
                    "placings": [], "links": [], "url": w.get("url") or "",
                }
            # "Featured in": demos/intros that used this track as their
            # soundtrack — the reverse link, from the index (empty on a
            # pre-soundtrack index).
            if release is not None and w.get("id"):
                release["featured_in"] = _production_soundtracks(w.get("id"))
        # Discography — newest-first music, minus the current release (shown in
        # its own block), capped for the panel.
        rel_id = release.get("id") if release else None
        disco = [{"title": p.get("title"), "year": p.get("year"),
                  "type": p.get("type"), "url": p.get("url")}
                 for p in prods if p.get("id") != rel_id and p.get("title")][:15]
        return {"found": True, "artist": artist,
                "discography": disco, "release": release}
    except Exception:                       # noqa: BLE001 — never break the panel
        log.debug("Demozoo scene-card enrichment failed for %r", name, exc_info=True)
        return {"found": False}


async def scene_card(name: str, track_title: str | None = None) -> dict:
    """Full demoscene enrichment for a retro track's SCENE tab, resolving the
    composer NAME-first (Demozoo-first identity, same confidence gate as
    ``artist_card`` — including shared-handle disambiguation by ``track_title``).
    Returns ``{found, artist, discography, release}`` (``found: False`` when the
    composer doesn't resolve to a scener — the panel then shows baseline context).
    """
    import asyncio
    try:                                    # sqlite off the event loop; degrade on error
        base = await asyncio.to_thread(lookup_scener, name, track_title)
    except Exception:                       # noqa: BLE001
        base = None
    if base is None:
        return {"found": False}
    return await _scene_card_from_base(base, name, track_title)


async def scene_card_by_title(track_title: str | None, *, year: int | None = None,
                              author_hints: tuple = (),
                              credit_hints: "dict | None" = None) -> dict:
    """Title-FIRST demoscene enrichment for a retro track with NO artist tag:
    resolve the composer from the SONG TITLE, narrowed by author hints (in-module
    credit / archive dir / title handle) or the release year when several sceners
    share the title.  Refuses over guessing (see ``lookup_by_title``).  Same
    ``{found, artist, discography, release}`` shape as ``scene_card``.
    """
    import asyncio
    try:                                    # LIKE scans + sqlite off the event loop
        base = await asyncio.to_thread(
            lookup_by_title, track_title or "", year=year,
            author_hints=tuple(author_hints), credit_hints=credit_hints)
    except Exception:                       # noqa: BLE001
        base = None
    if base is None:
        return {"found": False}
    # The card's ``name`` is the scene HANDLE (``a.name`` → the “handle” sub-line);
    # prefer the resolved handle (``_display``) over the real name so a title-first
    # card labels it like a name-first one ("Purple Motion", not "Jonne Valtonen").
    disp = base.get("_display") or base.get("real_name") or (track_title or "")
    card = await _scene_card_from_base(base, disp, track_title)
    # Persist author+crew ONLY when a music CREDIT corroborated (``_persist``) —
    # never on a bare directory/title hint.  The frontend ignores ``_writeback``.
    if card.get("found") and base.get("_persist"):
        card["_writeback"] = {"composer": base["_persist"],
                              "scene_group": " • ".join(base.get("groups") or [])}
    return card


async def artist_card(name: str, track_title: str | None = None) -> dict | None:
    """Demozoo-first artist card for a (retro) artist, or ``None`` to fall back
    to the MusicBrainz path.

    ``track_title`` is the module we're viewing — it disambiguates a SHARED
    handle by matching the track against the candidate sceners' Demozoo
    productions.  Combines the identity (groups, ``/sceners/{id}/`` link) with
    the scener's details from the index (external links, notes, location).
    Shaped for the
    existing ``/artist/info`` renderer (``{name, found, bio, image, url,
    source}``) plus ``groups``/``links`` extras the panel renders as chips.
    """
    base = lookup_scener(name, track_title)
    if base is None:
        return None
    details = await fetch_scener_details(base["releaser_id"])
    groups = base["groups"]
    links: list[dict] = []
    notes = location = ""
    if details:
        groups = details.get("groups") or groups
        links = details.get("links") or []
        notes, location = details.get("notes") or "", details.get("location") or ""
    real = base.get("real_name") or ""
    bits: list[str] = []
    if real and _norm(real) != _norm(name):
        bits.append(real)
    if location:
        bits.append(location)
    if groups:
        bits.append("Member of " + ", ".join(groups[:5]))
    bio = " — ".join(bits) if bits else f"Demoscene musician “{name}”."
    return {
        "name": name,
        "found": True,
        "title": name,
        # The profile's own notes when Demozoo has them (``local_bio``: the
        # panel shows them as the bio, read from the index; a Wikipedia article
        # the profile links gives only its photo — artistinfo); else who they
        # are, from the identity.
        "bio": notes or bio,
        "local_bio": bool(notes),
        "location": location,
        "image": None,
        "url": base["url"],
        "source": "Demozoo",
        "groups": groups,
        "links": links,
    }


# The last apply's position in the store's enrichment change log and the index
# signature (``enrich_delta.record``, as ``scene_metadata._last_auto_sig``): the
# next apply joins only the tracks written since, all of them when the index
# changed (None: all).  Per process: a restart always joins once.
_last_apply_sig: tuple | None = None
# The ids of the tracks the last apply resolved (a delta apply updates its own
# tracks), so the status counts the whole library — as a full apply would: a
# composer the title-first match stamped (``_stamped_ids``, the last apply's)
# counts in the apply that stamps it only (with a composer, the track is no
# title-first candidate any more).
_matched_ids: set[str] = set()
_stamped_ids: set[str] = set()
# Up to this many track writes go straight into the sorted indexes (no batch
# mode and its rebuild of every list they re-key on exit).
_SMALL_WRITE = 200


def _index_sig() -> tuple | None:
    try:
        st = _db_path().stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


async def apply_to_library(*, force: bool = False) -> dict:
    """Async apply: sqlite JOIN in an executor, store WRITE on the loop thread
    (mirrors ``scene_metadata.apply_to_library``).

    Without ``force`` (the post-scan runner calls it after every scan) only
    the tracks written since the last apply are joined (``enrich_delta``; the
    join is per track), and ``skipped: "unchanged"`` is returned without a
    join when there are none; every track is joined when the index changed.
    ``force`` (the Admin Apply button) always joins every track."""
    import asyncio
    from soniqboom.core import enrich_delta
    from soniqboom.core.store import get_store
    global _last_apply_sig, _matched_ids, _stamped_ids
    if _status["applying"]:
        return {**(await asyncio.to_thread(status)), "error": "apply already running"}
    store = get_store()
    inputs = (_index_sig(),)
    changed = enrich_delta.changes(store, _last_apply_sig, inputs, force=force)
    if changed is not None and not changed:
        return {**(await asyncio.to_thread(status)), "skipped": "unchanged", "matched": 0, "updated": 0}
    _status.update(applying=True, error=None)
    try:
        loop = asyncio.get_running_loop()
        snap = store.enrich_cursor()                    # taken with the snapshot
        tracks = (store.all_tracks() if changed is None
                  else enrich_delta.tracks_of(store, changed))
        found: set[str] = set()
        matched, batch = await loop.run_in_executor(
            None, lambda: collect_updates(tracks, matched_ids=found))
        tracks = None
        updated = own_bumps = 0
        if batch:
            # Batch mode defers the per-item sorted-index maintenance to ONE
            # O(n log n) rebuild on exit — without it a ~20K-item batch spent
            # ~19 s of loop-thread time on incremental bisect.insort against
            # 262K-entry lists, stalling every request mid-apply (QA M3).  A
            # small one (a scan's delta) is cheaper written in place than a
            # rebuild of each list it re-keys.
            big = len(batch) > _SMALL_WRITE
            if big:
                store.enter_batch_mode()
            try:
                s0 = store._enrich_seq
                updated = store.update_track_fields_batch(batch)
                own_bumps = store._enrich_seq - s0
            finally:
                if big:
                    store.exit_batch_mode()
        # Past our own write when nothing else wrote meanwhile; else the next
        # call re-joins what was written since the snapshot.
        _last_apply_sig = enrich_delta.record(store, snap, own_bumps, inputs)
        if changed is None:
            _matched_ids = found
        else:
            _matched_ids -= changed | _stamped_ids
            _matched_ids |= found
        _stamped_ids = {tid for tid, upd in batch if upd.get("composer")}
        matched = len(_matched_ids)
        if updated:
            # year / composer / scene_group are shown in the folder listings.
            from soniqboom.core.folder_album import refresh_album_caches
            await refresh_album_caches([tid for tid, _upd in batch])
        batch = None
        _freeze_grown_memo()
        _status["last_apply"] = {
            "matched": matched, "updated": updated, "at": int(time.time()),
        }
        return {**(await asyncio.to_thread(status)), "matched": matched, "updated": updated}
    except Exception as exc:                            # noqa: BLE001
        _status["error"] = str(exc)
        return {**(await asyncio.to_thread(status)), "error": str(exc)}
    finally:
        _status["applying"] = False


def reset_enrichment() -> tuple[int, list[tuple[str, dict]]]:
    """Build the batch that WITHDRAWS the Demozoo scene enrichment — the exact
    inverse of ``collect_updates``.  (Scoped to the Demozoo layer: the separate
    Modland artist/``scene_path`` fill is NOT touched.)

    A field is cleared only when it can ONLY have come from an apply pass, and
    a user's own hand-edit (recorded in ``user_edited``) is always preserved:

      * ``year`` stamped ``year_source == "demozoo"`` → reverted to the
        preserved ``year_file`` (a USER year, ``year_source == "user"``, is left
        untouched);
      * ``scene_group`` → cleared — it is a SoniqBoom-only field, never read
        from a file tag, so any value is enrichment;
      * ``composer`` on a NO-ARTIST retro module → cleared — module formats
        (ProTracker, ScreamTracker, …) carry no composer tag, so such a value
        is always the title-first enrichment.  (A composer on an artist-tagged
        or non-retro track may be a real file/user tag and is left alone.)
      * ``game_by_demozoo`` → cleared (the game follows, ``store.game_follow``);
      * ``scene_use`` / ``scene_party`` → cleared (the derived genres follow).

    Reads the store snapshot only; the caller writes the batch on the loop
    thread (see ``reset_to_file_state``).  Idempotent — a clean library yields
    an empty batch."""
    from soniqboom.core.retro import is_retro_format
    from soniqboom.core.store import get_store
    store = get_store()
    batch: list[tuple[str, dict]] = []
    for t in store.all_tracks():
        ue = t.get("user_edited") or []
        upd: dict = {}
        if t.get("year_source") == "demozoo":
            upd.update(year=t.get("year_file"), year_source=None, year_file=None)
        if (t.get("scene_group") or "").strip() and "scene_group" not in ue:
            upd["scene_group"] = None
        if t.get("game_by_demozoo"):
            upd["game_by_demozoo"] = None
        if t.get("scene_use"):
            upd["scene_use"] = None
        if t.get("scene_party"):
            upd["scene_party"] = None
        for f in ("scene_compo", "scene_place", "scene_compo_entries"):
            if t.get(f) is not None:
                upd[f] = None
        if ((t.get("composer") or "").strip()
                and not (t.get("artist") or "").strip()
                and is_retro_format(t.get("format"))
                and "composer" not in ue):
            upd["composer"] = None
        if upd:
            batch.append((t["id"], upd))
    return len(batch), batch


async def reset_to_file_state() -> dict:
    """Async apply of ``reset_enrichment`` — collect off-loop, store WRITE on the
    loop thread (mirrors ``apply_to_library``).  Shares the ``applying`` lock so
    a reset and an apply can't run at once.

    A Reset must LAND even if a post-scan auto-apply is mid-write, so it waits
    (bounded) for the shared lock to clear rather than silently no-op.  The
    caller sets the toggle OFF first, so no NEW auto-apply can start and the
    coalescing runner breaks on the same flag — this only waits out an apply
    that was already in flight, then supersedes it."""
    import asyncio
    from soniqboom.core.store import get_store
    for _ in range(600):                                # ~60 s ceiling
        if not _status["applying"]:
            break                                       # no await before the
        await asyncio.sleep(0.1)                         # claim below → atomic
    if _status["applying"]:
        return {**(await asyncio.to_thread(status)), "error": "apply already running"}
    _status.update(applying=True, error=None)
    try:
        loop = asyncio.get_running_loop()
        count, batch = await loop.run_in_executor(None, reset_enrichment)
        cleared = 0
        if batch:
            store = get_store()
            store.enter_batch_mode()
            try:
                cleared = store.update_track_fields_batch(batch)
            finally:
                store.exit_batch_mode()
            if cleared:
                from soniqboom.core.folder_album import refresh_album_caches
                await refresh_album_caches([tid for tid, _upd in batch])
        _status["last_reset"] = {"cleared": cleared, "at": int(time.time())}
        return {**(await asyncio.to_thread(status)), "cleared": cleared}
    except Exception as exc:                            # noqa: BLE001
        _status["error"] = str(exc)
        return {**(await asyncio.to_thread(status)), "error": str(exc)}
    finally:
        _status["applying"] = False
