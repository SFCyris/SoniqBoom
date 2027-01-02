# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Now-playing cover lookup for internet-radio stations.

Radio relays push the ICY ``StreamTitle`` (usually ``"Artist - Title"``).  We
try to find a cover for it, in order:

  0. **The user's own library** — exact, private, no external call; only a
     track whose cover is really there counts (``_local_cover``).
  1. **Discogs** — only when a token is configured (anonymous search 401s).
  2. **MusicBrainz + the Cover Art Archive** — free, no token; the workhorse.

It is **confidence-gated** (the artist, and ideally the title, must match) so a
wrong cover never replaces the station logo — when nothing confident is found
the caller keeps showing the station image.  What the external sources said
(hit *and* miss) is cached to disk so a repeated song is free and we stay well
under the MusicBrainz 1 req/s limit; the library is asked every time.

This reuses ``artistinfo``'s MusicBrainz infrastructure (the shared rate gate,
User-Agent, and JSON fetch) so radio lookups and artist-bio lookups share one
global MB rate budget.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

from soniqboom.config import get_data_dir
# Reuse the artistinfo MusicBrainz scaffolding (shared rate gate + UA + fetch).
from soniqboom.core.artistinfo import _get_json, _lucene, _UA, _Unreachable

log = logging.getLogger(__name__)

_VER = 1
_TTL = 30 * 86400          # positive cache: 30 days
_NEG_TTL = 1 * 86400       # negative cache: 1 day (radio metadata is messy)
_MB = "https://musicbrainz.org/ws/2"
_CAA = "https://coverartarchive.org/release"

_mem: dict[str, dict] = {}
_locks: dict[str, asyncio.Lock] = {}
_LATER_S = 600.0           # a source was busy or down: asked again after this
_later: dict[str, float] = {}      # key → monotonic time it may be asked again


# ── StreamTitle parsing ─────────────────────────────────────────────────────

# Trailing station tags / qualifiers that pollute the artist/title match.
_TRAIL_JUNK = re.compile(r"\s*[\[(](?:[^\])]*?\b(?:radio|live|fm|stream|station|on air|"
                         r"now playing)\b[^\])]*?)[\])]\s*$", re.I)


def parse_stream_title(raw: str) -> tuple[str | None, str | None]:
    """Best-effort split of an ICY ``StreamTitle`` into (artist, title).

    Stations almost universally send ``Artist - Title``.  We split on the first
    ``" - "``, strip surrounding whitespace, and drop an obvious trailing
    ``[Station]`` / ``(Radio Edit)``-style tag.  Returns (None, None) when there
    is no usable artist/title (e.g. a bare title, an ad, or the station name) —
    the caller then just keeps the station logo."""
    if not raw:
        return None, None
    s = _TRAIL_JUNK.sub("", raw.strip())
    # Normalise a few dash variants to a plain hyphen separator.
    parts = re.split(r"\s[-–—]\s", s, maxsplit=1)
    if len(parts) != 2:
        return None, None
    artist, title = parts[0].strip(), parts[1].strip()
    if not artist or not title or len(artist) > 200 or len(title) > 200:
        return None, None
    return artist, title


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").casefold())


def _key(artist: str, title: str) -> str:
    return f"{_norm(artist)}|{_norm(title)}"


def _slug(artist: str, title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", f"{artist}-{title}".strip().lower()).strip("-")
    return s[:120] or "_"


# ── Disk cache (mirrors artistinfo's pattern) ───────────────────────────────

def _cache_dir() -> Path:
    d = get_data_dir() / "cache" / "nowplaying"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_cache(key: str) -> dict | None:
    rec = _mem.get(key)
    if rec is None:
        p = _cache_dir() / f"{key.replace('|', '__')}.json"
        try:
            rec = json.loads(p.read_text())
            _mem[key] = rec
        except Exception:
            return None
    if not rec or rec.get("v") != _VER:
        return None
    age = time.time() - rec.get("fetched_at", 0)
    ttl = _TTL if rec.get("found") else _NEG_TTL
    if age > ttl:
        return None
    return rec


def forget_misses() -> int:
    """Drop the remembered misses (songs no source had a cover for), so they
    are looked up again — after a Discogs token is saved.  Covers already
    found are kept.  Returns how many were dropped.  Blocking (a folder of
    small files)."""
    _later.clear()
    for k in [k for k, rec in _mem.items() if not (rec or {}).get("found")]:
        _mem.pop(k, None)
    dropped = 0
    try:
        files = list(_cache_dir().glob("*.json"))
    except OSError:
        return 0
    for p in files:
        try:
            if not json.loads(p.read_text()).get("found"):
                p.unlink()
                dropped += 1
        except (OSError, ValueError, AttributeError):
            continue
    return dropped


def _write_cache(key: str, rec: dict) -> None:
    rec["v"] = _VER
    rec["fetched_at"] = time.time()
    if len(_mem) > 8192:                # bound the process-lifetime mem cache
        _mem.clear()
    _mem[key] = rec
    try:
        (_cache_dir() / f"{key.replace('|', '__')}.json").write_text(json.dumps(rec))
    except Exception as exc:
        log.debug("nowplaying cache write failed for %s: %s", key, exc)


def _cover_path(slug: str) -> Path:
    return _cache_dir() / f"{slug}.img"


def _prune_covers(cap: int = 3000) -> None:
    """Keep the on-disk cover set bounded — radio runs forever, so delete the
    oldest ``.img`` files once we exceed ``cap`` (they re-fetch on demand)."""
    try:
        imgs = sorted(_cache_dir().glob("*.img"), key=lambda p: p.stat().st_mtime)
        for p in imgs[:-cap] if len(imgs) > cap else []:
            p.unlink(missing_ok=True)
    except Exception:
        pass


# ── Image fetch (CAA / Discogs return image bytes, not JSON) ─────────────────

async def _fetch_image(url: str) -> bytes | None:
    """GET an image URL → bytes, or None (there is none, or no usable one).
    Follows redirects (CAA → archive.org).  ``_Unreachable`` when the host
    could not answer (network, 429, 5xx)."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": _UA}) as cx:
            r = await cx.get(url, follow_redirects=True)
        if r.status_code == 429 or r.status_code >= 500:
            raise _Unreachable(f"status {r.status_code}")
        if r.status_code != 200:
            return None
        ctype = r.headers.get("content-type", "")
        if not ctype.startswith("image/"):
            return None
        data = r.content
        # Sanity bounds: a real cover is a few KB to a few MB.
        if not data or len(data) < 256 or len(data) > 12 * 1024 * 1024:
            return None
        return data
    except Exception as exc:
        log.debug("nowplaying image fetch failed %s: %s", url, exc)
        raise _Unreachable(str(exc)) from exc


# ── Source: local library ───────────────────────────────────────────────────

# How many matching tracks are asked for their cover before the library step
# gives up (the same song is often there more than once: album, compilation).
_LOCAL_TRIES = 4


def _local_matches(artist: str, title: str) -> list[str]:
    """Track ids from the user's library whose artist AND title match
    (normalised) — those already known to hold a cover first.  A SID is only
    among them when it holds one.  Exact, instant, private."""
    try:
        from soniqboom.core.store import get_store
        store = get_store()
        na, nt = _norm(artist), _norm(title)
        known: list[str] = []
        maybe: list[str] = []
        # Full-text search is in-memory + fast; cap the candidate set.
        for row in store.search(f"{artist} {title}", limit=25):
            if _norm(row.get("artist", "")) != na or _norm(row.get("title", "")) != nt:
                continue
            tid = row.get("id")
            if not tid:
                continue
            if row.get("cover_art"):
                known.append(tid)
            elif row.get("sid_md5") is None:
                maybe.append(tid)             # its folder may hold the cover
        return known + maybe
    except Exception:
        return []


async def _local_cover(artist: str, title: str) -> str | None:
    """The first matching library track whose cover is really there (the
    ``lg`` thumbnail the client will ask for), or None: a match without a
    cover is no cover — the art route would answer its grey placeholder."""
    tids = _local_matches(artist, title)[:_LOCAL_TRIES]
    if not tids:
        return None
    from soniqboom.api.art import cover_thumb
    for tid in tids:
        try:
            if await cover_thumb(tid, "lg"):
                return tid
        except Exception:
            continue
    return None


# ── Source: MusicBrainz + Cover Art Archive ─────────────────────────────────

# Release-group secondary types that mean "not the canonical album cover".
_BAD_SECONDARY = {"compilation", "remix", "live", "dj-mix", "mixtape/street",
                  "interview", "soundtrack"}


async def _musicbrainz_cover(artist: str, title: str) -> dict | None:
    """Find the *canonical* release for (artist, title) via MusicBrainz and pull
    its front cover from the Cover Art Archive.  Returns
    ``{cover_bytes, album, year, label, source}``, or None: no such cover.
    ``_Unreachable`` when MusicBrainz or the image host could not say.

    Confidence + quality gating (so we don't show a bootleg trance-remix
    compilation cover for "Pink Floyd – Money"):
      * the recording's artist credit AND title must match;
      * the release must NOT be a bootleg/promo/pseudo-release;
      * the release-group must NOT be a compilation / remix / live / dj-mix;
      * prefer Album > Single > EP, Official status, and the EARLIEST date (the
        original release).  If nothing canonical survives, return None and let
        the caller keep the station logo."""
    na, nt = _norm(artist), _norm(title)
    q = quote(f'recording:"{_lucene(title)}" AND artist:"{_lucene(artist)}"', safe="")
    d = await _get_json(f"{_MB}/recording/?query={q}&fmt=json&limit=15", mb=True)
    if not d:
        return None

    scored: list[tuple[int, str, dict]] = []   # (score, date_sort, release)
    for rec in d.get("recordings", []):
        if not any(_norm((c.get("artist") or {}).get("name", "")) == na
                   for c in rec.get("artist-credit", [])):
            continue
        if _norm(rec.get("title", "")) != nt:
            continue
        for rel in rec.get("releases", []):
            if not rel.get("id"):
                continue
            status = (rel.get("status") or "").lower()
            if status and status != "official":
                continue                       # drop bootleg / promo / pseudo
            rg = rel.get("release-group") or {}
            secondary = {s.lower() for s in (rg.get("secondary-types") or [])}
            if secondary & _BAD_SECONDARY:
                continue                       # drop comp / remix / live / dj-mix
            primary = (rg.get("primary-type") or "").lower()
            score = {"album": 5, "single": 2, "ep": 1}.get(primary, 0)
            if status == "official":
                score += 3
            scored.append((score, rel.get("date") or "9999", rel))

    if not scored:
        return None
    scored.sort(key=lambda t: (-t[0], t[1]))   # best score, then earliest date
    trouble = None
    for _score, date, rel in scored[:6]:
        try:
            data = await _fetch_image(f"{_CAA}/{rel['id']}/front-500")
        except _Unreachable as exc:
            trouble = exc
            continue
        if data:
            year = date[:4] if re.match(r"^\d{4}", date) else None
            return {
                "cover_bytes": data,
                "album": rel.get("title") or "",
                "year": year,
                "label": "",            # not in the search response; left blank
                "source": "MusicBrainz",
            }
    if trouble is not None:
        raise trouble
    return None


# ── Source: Discogs (hook — only when a token is configured) ─────────────────

DISCOGS_IDENTITY_URL = "https://api.discogs.com/oauth/identity"
_DISCOGS_TOKEN_RE = re.compile(r"[A-Za-z0-9]{8,128}")


def _discogs_headers(token: str) -> dict:
    """The request headers of a Discogs API call made with the personal
    access token ``token`` (sent in the Authorization header, never in the
    URL)."""
    return {"User-Agent": _UA, "Authorization": f"Discogs token={token}"}


def discogs_token_ok(token: str) -> bool:
    """Is ``token`` shaped like a Discogs personal access token (8–128
    letters and digits)?  Pure."""
    return bool(_DISCOGS_TOKEN_RE.fullmatch(token or ""))


async def discogs_identity(token: str) -> dict:
    """Check the personal access token ``token`` with Discogs
    (``GET /oauth/identity``): ``{"ok": True, "username": …}`` when Discogs
    accepts it, else ``{"ok": False, "error": …}`` — the token refused, Discogs
    not reached, or offline mode (``netpolicy``: nothing is sent)."""
    import httpx
    from soniqboom.core import netpolicy
    if not discogs_token_ok(token):
        return {"ok": False, "error": "That isn't a Discogs personal access token "
                                      "(8–128 letters and digits)."}
    if netpolicy.blocked(DISCOGS_IDENTITY_URL):
        return {"ok": False, "error": "Offline mode is on: Discogs isn't contacted."}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers=_discogs_headers(token)) as cx:
            r = await cx.get(DISCOGS_IDENTITY_URL)
    except Exception as exc:                                    # noqa: BLE001
        log.debug("discogs identity check failed: %s", type(exc).__name__)
        return {"ok": False, "error": "Couldn't reach Discogs."}
    if r.status_code == 200:
        try:
            j = r.json()
        except ValueError:
            j = None
        name = j.get("username") if isinstance(j, dict) else None
        if not isinstance(name, str) or not name.strip():
            return {"ok": False, "error": "Discogs answered, but not with an account — "
                                          "try again later."}
        return {"ok": True, "username": name.strip()[:100]}
    if r.status_code in (401, 403):
        return {"ok": False, "error": "Discogs refused this token."}
    if r.status_code == 429:
        return {"ok": False, "error": "Discogs is limiting requests — try again in a minute."}
    return {"ok": False, "error": f"Discogs answered HTTP {r.status_code}."}

async def _discogs_cover(artist: str, title: str, token: str) -> dict | None:
    """Discogs release search → cover image.  Requires a personal access token
    (anonymous search 401s).  Confidence-gated on the artist.  Returns the same
    shape as :func:`_musicbrainz_cover`, or None; ``_Unreachable`` when Discogs
    or its image host could not say."""
    if not discogs_token_ok(token):
        return None
    import httpx
    na = _norm(artist)
    q = quote(f"{artist} {title}")
    url = f"https://api.discogs.com/database/search?q={q}&type=release&per_page=8"
    try:
        async with httpx.AsyncClient(timeout=12.0, headers=_discogs_headers(token)) as cx:
            r = await cx.get(url)
        if r.status_code == 429 or r.status_code >= 500:
            raise _Unreachable(f"status {r.status_code}")
        if r.status_code != 200:
            return None
        results = r.json().get("results", [])
    except Exception as exc:
        log.debug("discogs search failed: %s", type(exc).__name__)
        raise _Unreachable(type(exc).__name__) from None
    for res in results:
        # Discogs result titles are "Artist - Release"; require the artist part.
        rtitle = res.get("title") or ""
        left = _norm(rtitle.split(" - ", 1)[0]) if " - " in rtitle else ""
        if na and na not in left and left not in na:
            continue
        img = res.get("cover_image") or res.get("thumb")
        if not img or "spacer.gif" in img:
            continue
        data = await _fetch_image(img)
        if data:
            year = str(res.get("year")) if res.get("year") else None
            label = ", ".join(res.get("label", [])[:1]) if res.get("label") else ""
            return {"cover_bytes": data, "album": rtitle, "year": year,
                    "label": label, "source": "Discogs"}
    return None


# ── Public entry point ──────────────────────────────────────────────────────

async def lookup(artist: str, title: str) -> dict | None:
    """Resolve a cover + metadata for a now-playing (artist, title).

    Returns ``{cover_url, album, year, label, source}`` or None.  ``cover_url``
    points at a locally-served image (``/api/art/<track_id>/lg.jpg`` for a
    library track whose cover is there, ``/api/stations/nowplaying-art/<slug>``
    for a fetched external cover) so the browser never hotlinks the third party
    (no CORS, no IP leak).  The library is asked first and every time; what the
    external sources said is remembered (``_fetched``)."""
    if not artist or not title:
        return None
    key = _key(artist, title)
    if not key.strip("|"):
        return None

    # 0. The user's own library — exact, private, and asked every time: the
    # library changes (a track or its cover added or removed), so a hit is
    # never remembered.
    tid = await _local_cover(artist, title)
    if tid:
        return {"cover_url": f"/api/art/{tid}/lg.jpg", "album": "", "year": None,
                "label": "", "source": "library"}

    cached = _fetched(key)
    if cached is not None:
        return cached.get("result")

    if len(_locks) > 4096:               # bound the per-key coalescing locks
        _locks.clear()                   # orphaned in-flight locks self-release
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _fetched(key)            # double-check after acquiring
        if cached is not None:
            return cached.get("result")
        if time.monotonic() < _later.get(key, 0.0):
            return None                  # a source was busy a moment ago
        from soniqboom.core import netpolicy
        try:
            result = await _resolve(artist, title)
        except _Unreachable as exc:
            # No answer is no "nothing": not remembered as a miss, only left
            # alone for a few minutes.
            log.debug("nowplaying cover: a source could not be asked: %s", exc)
            if not netpolicy.blocked():
                if len(_later) > 4096:
                    _later.clear()
                _later[key] = time.monotonic() + _LATER_S
            return None
        if result is None and netpolicy.blocked():
            return None                  # offline: not looked up, nothing remembered
        _write_cache(key, {"found": result is not None, "result": result})
        return result


def _fetched(key: str) -> dict | None:
    """The remembered answer of the external sources for ``key``, or None.  A
    library hit remembered by an earlier version is none: the library is asked
    every time (``lookup``)."""
    rec = _read_cache(key)
    if rec is not None and ((rec.get("result") or {}).get("source") == "library"):
        return None
    return rec


async def _resolve(artist: str, title: str) -> dict | None:
    """What the external sources say; ``_Unreachable`` when none had a cover
    and one of them could not be asked (busy, down)."""
    # 1. Discogs (only if a token is configured), then 2. MusicBrainz/CAA —
    # never in offline mode (``netpolicy``).
    from soniqboom.core import netpolicy
    if netpolicy.blocked():
        return None
    from soniqboom.config import settings
    token = (getattr(settings, "discogs_token", "") or "").strip()
    found = trouble = None
    if token:
        try:
            found = await _discogs_cover(artist, title, token)
        except _Unreachable as exc:
            trouble = exc
        except Exception:
            found = None
    if not found:
        try:
            found = await _musicbrainz_cover(artist, title)
        except _Unreachable as exc:
            trouble = exc
        except Exception:
            found = None
    if not found:
        if trouble is not None:
            raise trouble
        return None

    # Persist the fetched cover bytes and hand back a local URL.
    slug = _slug(artist, title)
    try:
        _cover_path(slug).write_bytes(found["cover_bytes"])
        _prune_covers()
    except Exception as exc:
        log.debug("nowplaying cover write failed for %s: %s", slug, exc)
        return None
    return {
        "cover_url": f"/api/stations/nowplaying-art/{slug}",
        "album": found.get("album") or "",
        "year": found.get("year"),
        "label": found.get("label") or "",
        "source": found.get("source") or "",
    }


def read_cover(slug: str) -> bytes | None:
    """Serve a previously-fetched now-playing cover by slug (for the endpoint)."""
    if not re.fullmatch(r"[a-z0-9-]{1,120}", slug or ""):
        return None
    p = _cover_path(slug)
    try:
        return p.read_bytes() if p.is_file() else None
    except OSError:
        return None
