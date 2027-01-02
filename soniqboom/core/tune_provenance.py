# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Where a tune comes from and its scene background, for the text file of an
export (``About these files.txt`` of the Logic Pro ZIP): ``tune_provenance``.

Read from LOCAL data only — the library record, the online-collection paths,
the HVSC Songlengths checksums, the Demozoo index and the CSDb answers
already kept in the art cache.  Never a network request (CSDb is read with
``ask=False``; HVSC documents of the owner's own folder that no SID lookup
has read yet are left alone — ``_hvsc_docs_ready``), never a write (a
title-first Demozoo match's ``_writeback`` is dropped), never raises: each
part is best-effort and independent.

* ``source`` — only a PUBLIC collection the tune is in, or is byte-identical
  to a file of: its own place in an online collection (Modland, HVSC, Aminet,
  scene.org — the URL each fetches the file from), the HVSC path Songlengths
  lists for a SID's checksum (never its place in a local HVSC folder: a file
  there need not be HVSC's), the Modland checksum match (``scene_path``) or an
  online-collection tune that is the file's twin (``source_twins``).  Never a
  local path, a share or a host of the owner's own.
* ``rows`` / ``links`` — what Track Info's Scene tab shows, with its gates:
  the Demozoo card (``demozoo.scene_card`` name-first, else
  ``scene_card_by_title``; a card that is not ``found`` gives no composer or
  release), the record's own scene fields, and for a SID the kept CSDb record
  when it is confidently the same tune and the ``csdb_lookup`` setting is on.
"""
from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from urllib.parse import quote, urlsplit

log = logging.getLogger(__name__)

_PART_TIMEOUT_S = 10.0          # a part that takes longer is left out
_ROW_CAP = 160                  # characters of one row's value
_LIST_CAP = 5                   # items of a listed row (groups, "Used in", …)
_LINK_CAP = 10
_EXTRA_LINKS = 3                # a composer's / a release's own links, each


# ── Text ─────────────────────────────────────────────────────────────────────

def _g(track, name):
    if isinstance(track, dict):
        return track.get(name)
    return getattr(track, name, None)


def _clean(value, cap: int = _ROW_CAP) -> str:
    """One line of plain text: control and format characters out, white
    space collapsed, at most ``cap`` characters."""
    if value is None:
        return ""
    s = "".join(" " if unicodedata.category(ch)[0] in ("C", "Z") else ch
                for ch in str(value))
    s = " ".join(s.split())
    if len(s) > cap:
        s = s[:cap - 1].rstrip() + "…"
    return s


def _listed(items, cap: int = _LIST_CAP) -> str:
    seen, out = set(), []
    for it in items:
        s = _clean(it, 80)
        if s and s.casefold() not in seen:
            seen.add(s.casefold())
            out.append(s)
    more = len(out) - cap
    text = ", ".join(out[:cap])
    return f"{text} and {more} more" if more > 0 else text


def _ordinal(n: int) -> str:
    v = abs(n) % 100
    suf = "th" if 11 <= v <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(v % 10, "th")
    return f"{n}{suf}"


def _web_url(url) -> str | None:
    """``url`` when it is a plain http(s) address (no credentials), spaces and
    other characters a text file's link can't hold percent-encoded (Demozoo's
    Modland links name the file as it is: "…/Screamtracker 3/…")."""
    s = str(url or "").strip()
    if not s or any(ch.isspace() and ch != " " for ch in s):
        return None
    s = quote(s, safe=":/?#[]@!$&'()*+,;=%~")
    try:
        u = urlsplit(s)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or "@" in u.netloc:
        return None
    return s


# ── Source ───────────────────────────────────────────────────────────────────

def _collections() -> list[tuple]:
    """``(key, label, root, url base, path prefix)`` of each public
    collection: ``root`` is the collection's track-path root (``<root>:/<rel>``),
    ``url base`` + quoted ``rel`` the address the collection fetches the file
    from, ``path prefix`` + ``rel`` the file's path as the collection names it."""
    from soniqboom.core import modland_catalog, online_aminet, online_hvsc, online_sceneorg
    modland_http = modland_catalog.SITE_URL.rstrip("/") + modland_catalog.REMOTE_PATH
    return [
        ("hvsc", "HVSC", online_hvsc.BASE, online_hvsc.BASE, ""),
        ("modland", "Modland", modland_catalog.ROOT, modland_http, ""),
        ("aminet", "Aminet", online_aminet.BASE, online_aminet.BASE, "/mods"),
        ("sceneorg", "scene.org", online_sceneorg.BASE, online_sceneorg.BASE, "/music"),
    ]


def _entry(label: str, prefix: str, base: str, rel: str, member: str = "") -> dict | None:
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel or ".." in rel.split("/"):
        return None
    url = _web_url(base.rstrip("/") + "/" + quote(rel, safe="/"))
    if url is None:
        return None
    path = f"{prefix}/{rel}"
    member = _clean(member.replace("\\", "/").strip("/"), 120) if member else ""
    if member:
        path += " › " + member          # (a tune inside the collection's archive)
    return {"collection": label, "path": _clean(path, 300), "url": url}


def _collection_source(path) -> tuple[str, dict] | None:
    """``(key, source)`` of a track path in one of the public collections."""
    s = str(path or "")
    for key, label, root, base, prefix in _collections():
        pre = root + ":/"
        if s.startswith(pre):
            rel, _sep, member = s[len(pre):].partition("::")
            e = _entry(label, prefix, base, rel, member)
            return (key, e) if e else None
    return None


def _hvsc_docs_ready() -> bool:
    """Whether the HVSC documents (Songlengths) can be asked without reading
    a share: already read into memory, or SoniqBoom's own downloaded copy in
    its data folder (the online HVSC's).  A HVSC folder of the owner's own —
    a share, a mounted volume — that no SID lookup has read yet is left
    alone."""
    import os

    from soniqboom.config import get_data_dir
    from soniqboom.core.hvsc import _is_remote, get_hvsc
    h = get_hvsc()
    docs = h.docs_path
    if not docs:
        return False
    if getattr(h, "_loaded", False):
        return True
    if _is_remote(docs):
        return False
    # (strings only: no filesystem call on a folder that may be a mounted share)
    data = os.path.normpath(str(get_data_dir()))
    return os.path.normpath(docs).startswith(data.rstrip(os.sep) + os.sep)


def _hvsc_path(track) -> tuple[bool, str | None]:
    """``(known, "/MUSICIANS/…" | None)`` — a SID's HVSC path: its place in
    the online HVSC or in Modland's HVSC folder, else the one Songlengths
    lists for its whole-file checksum (byte-identical: never a guess from
    the folder it is in).  ``known`` False: the documents can't be asked
    now (``_hvsc_docs_ready``)."""
    from soniqboom.core import csdb, modland_catalog, online_hvsc
    path = str(_g(track, "path") or "")
    for root in (online_hvsc.BASE + ":/", modland_catalog.ROOT + ":/HVSC/"):
        if path.startswith(root):
            rel = path[len(root):].split("::", 1)[0].strip("/")
            return True, ("/" + rel) if rel else None
    if not csdb.is_sid(track) or not _hvsc_docs_ready():
        return False, None
    from soniqboom.core.hvsc import get_hvsc
    md5 = str(_g(track, "sid_md5") or "")
    p = get_hvsc().path_for_md5(md5) if md5 else None
    return True, ("/" + p.lstrip("/")) if p else None


def _hvsc_source(track) -> dict | None:
    from soniqboom.core import csdb, online_hvsc
    if not csdb.is_sid(track):
        return None
    _known, p = _hvsc_path(track)
    return _entry("HVSC", "", online_hvsc.BASE, p) if p else None


def _modland_source(track) -> dict | None:
    from soniqboom.core import modland_catalog
    sp = _g(track, "scene_path")
    if not isinstance(sp, str) or not sp.strip():
        return None
    base = modland_catalog.SITE_URL.rstrip("/") + modland_catalog.REMOTE_PATH
    return _entry("Modland", "", base, sp)


_TWIN_ORDER = {"hvsc": 0, "modland": 1, "aminet": 2, "sceneorg": 3}


def _twin_source(track_id: str) -> dict | None:
    """The source of an online-collection tune that is this file's twin."""
    from soniqboom.core import source_twins
    ids = source_twins.twins_of(track_id) if track_id else []
    if not ids:
        return None
    from soniqboom.core.store import get_store
    store = get_store()
    found = []
    for tid in ids[:20]:
        t = store.get_track(tid) or {}
        hit = _collection_source(t.get("path"))
        if hit:
            found.append(hit)
    found.sort(key=lambda kv: _TWIN_ORDER.get(kv[0], 9))
    return found[0][1] if found else None


def source_of(track, track_id: str) -> dict | None:
    """The public collection the tune is in (or a byte-identical copy of a
    file of), or None.  Sync; local data only."""
    def own():
        hit = _collection_source(_g(track, "path"))
        return hit[1] if hit else None

    for part in (own, lambda: _hvsc_source(track), lambda: _modland_source(track),
                 lambda: _twin_source(track_id)):
        try:
            src = part()
        except Exception:                               # noqa: BLE001
            log.debug("provenance: a source lookup failed", exc_info=True)
            src = None
        if src:
            return src
    return None


# ── Scene (Demozoo) ──────────────────────────────────────────────────────────

def _scene_tune(track) -> bool:
    """Track Info's Scene tab is offered for it: retro music, not MIDI."""
    from soniqboom.core.retro import chip_family, is_retro_format
    fmt = str(_g(track, "format") or "")
    if chip_family(fmt) == "midi":
        return False
    if is_retro_format(fmt):
        return True
    genre = _g(track, "genre") or []
    return isinstance(genre, (list, tuple)) and "Amiga" in genre and "Module" in genre


async def _demozoo_card(track) -> dict | None:
    """The Scene tab's Demozoo card (``found`` only), resolved as
    ``GET /api/artist/scene`` does — but nothing is written back."""
    if not _scene_tune(track):
        return None
    from soniqboom.core import demozoo
    from soniqboom.core.artistinfo import _is_placeholder_artist
    artist = str(_g(track, "artist") or "").strip()
    title = str(_g(track, "title") or "").strip()
    if artist and not _is_placeholder_artist(artist):
        card = await demozoo.scene_card(artist, track_title=title or None)
    elif title:
        narrow, credits = demozoo.author_hints_from_track(
            title=title, path=_g(track, "path"), instruments=_g(track, "instruments"))
        card = await demozoo.scene_card_by_title(
            title, year=_g(track, "year"), author_hints=tuple(narrow), credit_hints=credits)
        if isinstance(card, dict):
            card.pop("_writeback", None)            # (never persisted from here)
    else:
        return None
    return card if isinstance(card, dict) and card.get("found") and card.get("artist") else None


def _placing_text(rank, competition, party, year) -> str:
    from soniqboom.core.demozoo import _place
    n = _place(None, rank)
    where = " at ".join(x for x in (_clean(competition, 60), _clean(party, 60)) if x)
    if year and party and str(year) not in str(party):
        where += f" ({year})"
    if not where:
        return ""
    return f"{_ordinal(n)} in {where}" if n else where


def _record_party(track) -> str:
    party = _clean(_g(track, "scene_party"), 60)
    if not party:
        return ""
    compo = _clean(_g(track, "scene_compo"), 60)
    place, entries = _g(track, "scene_place"), _g(track, "scene_compo_entries")
    if compo and isinstance(place, int) and place > 0:
        of = f" of {entries}" if isinstance(entries, int) and entries >= place else ""
        return f"{_ordinal(place)}{of} in {compo} at {party}"
    return f"{compo} at {party}" if compo else party


def _record_part(track) -> dict:
    """``{label: value}`` of the library record's own scene fields (the
    Demozoo apply's): groups, party, how the tune was used."""
    rows: dict = {}
    g = _g(track, "scene_group")
    if isinstance(g, str) and g.strip():
        rows["Groups"] = _listed(g.split(" • "))
    p = _record_party(track)
    if p:
        rows["Party"] = p
    use = _g(track, "scene_use")
    if isinstance(use, (list, tuple)) and use:
        rows["_use_kinds"] = [str(u) for u in use]   # ("Demo", "Game" …: when no title is known)
    return rows


def _extra_links(items, whose: str, skip=frozenset()) -> list:
    """The first ``_EXTRA_LINKS`` web links of a composer's / a release's own
    (``demozoo_links``: ``{label, url}``), labelled by site and whose."""
    out = []
    for lk in items or []:
        u = _web_url((lk or {}).get("url"))
        if u and u not in skip and not u.startswith("https://csdb.dk/") and len(out) < _EXTRA_LINKS:
            out.append((f"{_clean(lk.get('label'), 30) or 'Link'} ({whose})", u))
    return out


def _demozoo_part(card: dict | None, track, skip=frozenset()) -> tuple[dict, list]:
    """``({label: value}, [(label, url)])`` of the Demozoo card."""
    rows: dict = {}
    links: list[tuple[str, str]] = []
    a = (card or {}).get("artist") or {}
    rel = (card or {}).get("release") or None
    if a:
        name, real = _clean(a.get("name"), 60), _clean(a.get("real_name"), 60)
        who = name or real
        if who and who.casefold() == _clean(_g(track, "title"), 60).casefold() and not real:
            who = ""                # (a title-first card with no handle: the title, no name)
        if who and real and real.casefold() != who.casefold():
            who += f" ({real})"
        loc = _clean(a.get("location"), 60)
        if who:
            rows["Composer"] = f"{who}, {loc}" if loc else who
        if a.get("groups"):
            rows["Groups"] = _listed(a["groups"])
        links.append(("Demozoo (composer)", a.get("url")))
    if rel:
        title = _clean(rel.get("title"), 80)
        bits = [f"{title} ({rel['year']})" if title and rel.get("year") else title]
        bits.append(_clean(rel.get("type"), 40))
        plats = [_clean(p, 40) for p in (rel.get("platforms") or [])[:3]]
        bits.append(" / ".join(p for p in plats if p))
        text = ", ".join(b for b in bits if b)
        if text:
            rows["Release"] = text
        placed = [_placing_text(p.get("rank"), p.get("competition"), p.get("party"),
                                p.get("year")) for p in (rel.get("placings") or [])[:3]]
        placed = [p for p in placed if p]
        if not placed:
            placed = ["Released at " + _clean(p.get("name"), 60)
                      + (f" ({p['year']})" if p.get("year") and str(p["year"]) not in
                         str(p.get("name")) else "")
                      for p in (rel.get("parties") or [])[:2] if p and p.get("name")]
        if placed:
            rows["Party"] = "; ".join(placed)
        feat = [f"{_clean(f.get('title'), 60)} ({f['year']})" if f.get("year")
                else _clean(f.get("title"), 60)
                for f in (rel.get("featured_in") or []) if f and f.get("title")]
        if feat:
            rows["Used in"] = feat               # (a list: CSDb's releases may join it)
        links.append(("Demozoo (release)", rel.get("url")))
    extra = (_extra_links((rel or {}).get("links"), "release", skip)
             + _extra_links(a.get("links"), "composer", skip))
    return rows, links + extra


# ── CSDb (kept answers only) ─────────────────────────────────────────────────

async def _csdb_sid(track, card: dict | None) -> dict | None:
    """The kept CSDb record of a SID, when the lookup setting is on and the
    record is confidently this tune (``csdb.confident``: the same HVSC path,
    or for a tune HVSC doesn't hold the same title and composer) — never a
    request.  Without the HVSC documents to ask, no record (Track Info
    would compare HVSC paths)."""
    from soniqboom.core import csdb
    if not csdb.is_sid(track) or not await csdb.enabled():
        return None
    known, p = await asyncio.to_thread(_hvsc_path, track)
    if not known:
        return None
    hint = _csdb_hint(card)
    sid_id = await asyncio.to_thread(csdb.known_id, p)
    if sid_id is None and isinstance(hint, int) and 0 < hint < 10_000_000:
        sid_id = hint
    if sid_id is None:
        return None
    rec = await csdb.sid_record(sid_id, ask=False)
    sid = (rec or {}).get("sid")
    if not csdb.confident(sid, track, p):
        return None
    return csdb._public(sid)


def _csdb_hint(card: dict | None) -> int | None:
    """The CSDb SID id the matched Demozoo production links (as the Scene
    tab's ``csdbHint``)."""
    for lk in (((card or {}).get("release") or {}).get("links") or []):
        m = re.fullmatch(r"https?://csdb\.dk/sid/\?id=(\d{1,7})", str((lk or {}).get("url") or ""))
        if m:
            return int(m.group(1))
    return None


def _csdb_part(pub: dict | None) -> tuple[dict, list, list]:
    """``({label: value}, [(label, url)], [release names])`` of a CSDb record."""
    if not pub:
        return {}, [], []
    rows = {}
    if pub.get("author"):
        rows["Composer"] = _clean(pub["author"], 80)
    if pub.get("released"):
        rows["Release"] = _clean(pub["released"], 80)
    rels = [r for r in (pub.get("releases") or []) if r and r.get("name")]
    used = [f"{_clean(r['name'], 60)} ({r['year']})" if r.get("year") else _clean(r["name"], 60)
            for r in rels]
    links = [("CSDb", pub.get("url"))]
    if rels:
        top = max(rels, key=lambda r: (r.get("rating") or 0, -rels.index(r)))
        links.append(("CSDb (top release)", top.get("url")))
    return rows, links, used


# ── The whole ────────────────────────────────────────────────────────────────

_ROW_ORDER = ("Composer", "Groups", "Release", "Party", "Used in", "Game")


async def _part(coro, what: str):
    try:
        return await asyncio.wait_for(coro, _PART_TIMEOUT_S)
    except Exception:                                   # noqa: BLE001 — best-effort
        log.debug("provenance: %s failed", what, exc_info=True)
        return None


async def tune_provenance(track, track_id: str) -> dict:
    """What is known of where a tune comes from and its scene background,
    from LOCAL data only (the library record, the downloaded indexes and
    caches: Modland MD5 index, HVSC song lengths / STIL, the online-collection
    catalogues, the Demozoo index, cached CSDb answers).  NEVER a network
    request; never raises (every part best-effort); returns quickly.

    ``{"source": {"collection", "path", "url"} | None, "rows": [(label,
    value)], "links": [(label, url)]}`` — ``source`` only for a PUBLIC
    collection; ``rows`` short single-line plain text (lists capped at
    ``_LIST_CAP``) in the order Composer, Groups, Release, Party, Used in,
    Game; ``links`` http(s) only, de-duplicated, at most ``_LINK_CAP``, the
    Demozoo and CSDb pages first."""
    out: dict = {"source": None, "rows": [], "links": []}
    if track is None:
        return out
    try:
        src, card = await asyncio.gather(
            _part(asyncio.to_thread(source_of, track, track_id), "source"),
            _part(_demozoo_card(track), "Demozoo card"))
        out["source"] = src if isinstance(src, dict) else None
        src_url = (out["source"] or {}).get("url")
        card = card if isinstance(card, dict) else None

        def safe(fn, empty, what):
            try:
                return fn()
            except Exception:                           # noqa: BLE001
                log.debug("provenance: %s failed", what, exc_info=True)
                return empty
        rec_rows = safe(lambda: _record_part(track), {}, "record rows")
        dz_rows, dz_links = safe(lambda: _demozoo_part(card, track, {src_url}), ({}, []),
                                 "scene rows")
        pub = await _part(_csdb_sid(track, card), "CSDb")
        cs_rows, cs_links, cs_used = safe(
            lambda: _csdb_part(pub if isinstance(pub, dict) else None), ({}, [], []), "CSDb rows")

        # (Demozoo's card wins — it names the handle and the release —, then
        # CSDb's record, then the library record's own fields)
        rows = {**rec_rows, **cs_rows, **dz_rows}
        used = list(dz_rows.get("Used in") or []) + cs_used
        kinds = rows.pop("_use_kinds", None) or []
        rows.pop("Used in", None)
        if used or kinds:
            rows["Used in"] = _listed(used or kinds)
        game = _clean(_g(track, "game"), 80)
        if game:
            rows["Game"] = game
        out["rows"] = [(k, _clean(rows[k])) for k in _ROW_ORDER if _clean(rows.get(k))]

        links, seen = [], {src_url} if src_url else set()
        first = [lk for lk in dz_links if lk[0].startswith("Demozoo")]
        rest = [lk for lk in dz_links if not lk[0].startswith("Demozoo")]
        for label, url in first + cs_links + rest:
            u = _web_url(url)
            if u and u not in seen:
                seen.add(u)
                links.append((_clean(label, 40) or "Link", u))
        out["links"] = links[:_LINK_CAP]
    except Exception:                                   # noqa: BLE001 — never fails the export
        log.debug("provenance failed for %s", track_id, exc_info=True)
    return out
