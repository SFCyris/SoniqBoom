# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
radiodir.py — internet-radio directory layer.

Three station sources feed the Stations UI:

  * A curated **scene pack** (demoscene / chiptune / SID / game-music
    radios) with stream URLs taken from each station's official site.
  * The community **Radio Browser** directory (api.radio-browser.info,
    public-domain data, no API key) for the world-wide country browser.
  * Each account's **favorites** list (by default Nectarine).

Radio Browser etiquette implemented here: a descriptive User-Agent on
every request, results cached on disk so the public mirror isn't hammered
(countries 7 days, per-country station lists 24 h), and play-click
reporting via ``/json/url/{uuid}`` (see :func:`report_click`).

A station that fails every stream is treated as a temporary outage — it is
never blacklisted, so it stays listed and the listener can retry.

All state lives under ``<data_dir>/radio/``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from pathlib import Path

import httpx

from soniqboom.config import get_data_dir

log = logging.getLogger("soniqboom.radiodir")

USER_AGENT = "SoniqBoom/1.3 (self-hosted music server; internet-radio)"

# Mirror candidates, walked in order on failure.  The project asks clients
# to discover mirrors via DNS (all.api.radio-browser.info); as of 2026 the
# fleet is a single German host, so a static walk over the known names plus
# the catch-all alias covers both today and a future re-grown fleet.
_RB_HOSTS = (
    "de2.api.radio-browser.info",
    "de1.api.radio-browser.info",
    "all.api.radio-browser.info",
)

_COUNTRIES_TTL = 7 * 86400
_COUNTRY_STATIONS_TTL = 86400
_COUNTRY_STATIONS_CAP = 5000   # safety cap per country (US ≈ 8k raw entries)
# Name searches (``search_stations``): the directory's answer per (name, size)
# is kept in memory for this long, newest ``_SEARCH_CACHE_MAX`` names only.
_SEARCH_CACHE_TTL = 300.0
_SEARCH_CACHE_MAX = 64
_search_cache: "OrderedDict[tuple[str, int], tuple[float, list[dict]]]" = OrderedDict()

# ── Disk layout ───────────────────────────────────────────────────────────────

def _dir() -> Path:
    d = get_data_dir() / "radio"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(name: str):
    try:
        return json.loads((_dir() / name).read_text())
    except Exception:
        return None


def _write_json(name: str, data) -> None:
    tmp = _dir() / f"{name}.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(_dir() / name)


def _fresh(name: str, ttl: float) -> bool:
    p = _dir() / name
    try:
        return (time.time() - p.stat().st_mtime) < ttl
    except OSError:
        return False


# ── Curated scene pack ────────────────────────────────────────────────────────
# Stream URLs from each station's official site / tune-in playlists (probed
# June 2026).  Streams are listed best-quality-first; the frontend may
# reorder by codec support and steps down the list when playback can't
# keep up.  Favicons are deliberately omitted unless the station publishes
# one at a stable URL — the UI falls back to a glyph.

SCENE_PACK: list[dict] = [
    {
        "sid": "scene:scenesat",
        "name": "SceneSat Radio",
        "homepage": "https://scenesat.com/",
        "tags": "demoscene, amiga, c64",
        "streams": [
            {"url": "http://oscar.scenesat.com:8000/scenesatmax", "codec": "MP3", "bitrate": 320},
            {"url": "http://oscar.scenesat.com:8000/scenesathi", "codec": "AAC+", "bitrate": 128},
            {"url": "http://oscar.scenesat.com:8000/scenesat", "codec": "MP3", "bitrate": 128},
            {"url": "http://oscar.scenesat.com:8000/scenesatmed", "codec": "AAC+", "bitrate": 48},
        ],
    },
    {
        "sid": "scene:nectarine",
        "name": "Nectarine Demoscene Radio",
        "homepage": "https://scenestream.net/",
        "tags": "demoscene, tracker, chiptune",
        "streams": [
            {"url": "http://nectarine.from-de.com/necta192", "codec": "MP3", "bitrate": 192},
            {"url": "http://necta.burn.net:8000/nectarine", "codec": "MP3", "bitrate": 192},
            {"url": "https://scenestream.io/necta128.ogg", "codec": "OGG", "bitrate": 128},
            {"url": "https://scenestream.io/necta64.mp3", "codec": "MP3", "bitrate": 64},
        ],
    },
    {
        "sid": "scene:slayradio",
        "name": "SLAY Radio",
        "homepage": "https://www.slayradio.org/",
        "tags": "c64, sid remixes",
        "streams": [
            {"url": "http://relay4.slayradio.org:8000/", "codec": "MP3", "bitrate": 128},
            {"url": "http://relay1.slayradio.org:8000/", "codec": "MP3", "bitrate": 128},
        ],
    },
    {
        "sid": "scene:kohina",
        "name": "Kohina",
        "homepage": "https://www.kohina.com/",
        "tags": "chiptune, oldschool game music",
        "streams": [
            {"url": "https://player.kohina.com/icecast/stream.aac", "codec": "AAC", "bitrate": 0},
            {"url": "https://kohina.duckdns.org/icecast/stream.ogg", "codec": "OGG", "bitrate": 0},
            {"url": "http://kohina.duckdns.org:8000/stream.ogg", "codec": "OGG", "bitrate": 0},
        ],
    },
    {
        "sid": "scene:paralax",
        "name": "Radio PARALAX",
        "homepage": "https://www.radio-paralax.de/",
        "tags": "game music, demoscene, chiptune remixes",
        "streams": [
            {"url": "https://ssl.radio-paralax.de:8443/;", "codec": "MP3", "bitrate": 192},
            {"url": "http://radio-paralax.de:8000/;", "codec": "MP3", "bitrate": 192},
        ],
    },
    {
        "sid": "scene:cvgm",
        "name": "CVGM.net",
        "homepage": "https://www.cvgm.net/",
        "tags": "video game music, demoscene, requests",
        "streams": [
            {"url": "https://slacker.cvgm.net/cvgm192", "codec": "MP3", "bitrate": 192},
            {"url": "http://stream.cvgm.net:8080/;", "codec": "MP3", "bitrate": 192},
        ],
    },
    {
        "sid": "scene:rainwave-chiptune",
        "name": "Rainwave Chiptunes",
        "homepage": "https://rainwave.cc/chiptune/",
        "tags": "chiptune, game music",
        "streams": [{"url": "https://relay.rainwave.cc/chiptune.mp3", "codec": "MP3", "bitrate": 0}],
    },
    {
        "sid": "scene:rainwave-game",
        "name": "Rainwave Game Music",
        "homepage": "https://rainwave.cc/game/",
        "tags": "game music",
        "streams": [{"url": "https://relay.rainwave.cc/game.mp3", "codec": "MP3", "bitrate": 0}],
    },
    {
        "sid": "scene:rainwave-ocremix",
        "name": "OverClocked ReMix Radio",
        "homepage": "https://rainwave.cc/ocremix/",
        "tags": "game music remixes",
        "streams": [{"url": "https://relay.rainwave.cc/ocremix.mp3", "codec": "MP3", "bitrate": 0}],
    },
    {
        "sid": "scene:keygenfm",
        "name": "Keygen-FM",
        "homepage": "https://keygen.fm/",
        "tags": "keygen music, chiptune",
        "streams": [{"url": "http://stream.keygen-fm.ru:8042/live.ogg", "codec": "OGG", "bitrate": 0}],
    },
    {
        "sid": "scene:cgm-uk",
        "name": "CGM UK DemoScene",
        "homepage": "http://www.lmp.d2g.com/",
        "tags": "demoscene",
        "streams": [
            {"url": "http://www.lmp.d2g.com:8040/;", "codec": "MP3", "bitrate": 256},
            {"url": "http://www.lmp.d2g.com:8020/;", "codec": "AAC+", "bitrate": 64},
        ],
    },
]

# ── Continent mapping (ISO-3166-1 alpha-2 → continent) ───────────────────────

_CONTINENTS: dict[str, str] = {}
for _cont, _codes in {
    "Africa": (
        "DZ AO BJ BW BF BI CM CV CF TD KM CG CD CI DJ EG GQ ER SZ ET GA GM GH"
        " GN GW KE LS LR LY MG MW ML MR MU MA MZ NA NE NG RW ST SN SC SL SO ZA"
        " SS SD TZ TG TN UG EH ZM ZW YT RE SH"
    ),
    "Asia": (
        "AF AM AZ BH BD BT BN KH CN CY GE IN ID IR IQ IL JP JO KZ KW KG LA LB"
        " MY MV MN MM NP KP OM PK PS PH QA SA SG KR LK SY TW TJ TH TL TR TM AE"
        " UZ VN YE HK MO"
    ),
    "Europe": (
        "AL AD AT BY BE BA BG HR CZ DK EE FI FR DE GR HU IS IE IT LV LI LT LU"
        " MT MD MC ME NL MK NO PL PT RO RU SM RS SK SI ES SE CH UA GB VA XK FO"
        " GI GG IM JE AX SJ"
    ),
    "North America": (
        "AG BS BB BZ CA CR CU DM DO SV GD GT HT HN JM MX NI PA KN LC VC TT US"
        " PR GL BM AW CW SX BQ KY TC VG VI MQ GP MF BL PM AI MS"
    ),
    "South America": "AR BO BR CL CO EC GY PY PE SR UY VE FK GF",
    "Oceania": (
        "AU FJ KI MH FM NR NZ PW PG WS SB TO TV VU NC PF GU MP AS CK NU TK WF"
        " PN NF"
    ),
}.items():
    for _c in _codes.split():
        _CONTINENTS[_c] = _cont


def continent_of(code: str) -> str:
    return _CONTINENTS.get((code or "").upper(), "Other")


# ── Radio Browser client ──────────────────────────────────────────────────────

async def _rb_get(path: str, params: dict | None = None):
    """GET from the first Radio Browser mirror that answers."""
    from soniqboom.core import netpolicy
    last_exc: Exception | None = None
    for host in _RB_HOSTS:
        if netpolicy.blocked(f"https://{host}"):
            last_exc = netpolicy.Offline(f"offline mode: not contacting {host}")
            continue
        try:
            async with httpx.AsyncClient(
                timeout=20.0, headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
            ) as client:
                r = await client.get(f"https://{host}{path}", params=params)
                r.raise_for_status()
                return r.json()
        except Exception as exc:           # noqa: BLE001 — walk the mirrors
            last_exc = exc
            continue
    raise RuntimeError(f"all Radio Browser mirrors failed for {path}: {last_exc}")


async def get_countries(force: bool = False) -> list[dict]:
    """Country list with station counts, grouped client-side by continent."""
    if not force and _fresh("countries.json", _COUNTRIES_TTL):
        cached = _read_json("countries.json")
        if cached:
            return cached
    try:
        raw = await _rb_get("/json/countries")
    except Exception:
        stale = _read_json("countries.json")
        if stale and not force:
            return stale                    # unreachable: the last list we had
        raise
    out = [
        {
            "code": c.get("iso_3166_1", ""),
            "name": c.get("name", ""),
            "count": c.get("stationcount", 0),
            "continent": continent_of(c.get("iso_3166_1", "")),
        }
        for c in raw
        if c.get("iso_3166_1") and c.get("stationcount", 0) > 0
    ]
    _write_json("countries.json", out)
    return out


# Multi-quality grouping: RB lists "Station (MP3)" / "Station (AAC+ mobile)"
# as separate entries.  Strip quality decorations from the name to find the
# group key, so the UI shows one row per station with a quality ladder
# inside.  Two passes: drop any (...)/[...] segment that mentions a codec
# or bitrate (whatever else it says — "mobile", "hi", …), then drop bare
# codec/bitrate tokens left in the open.
_CODEC_TOKEN = re.compile(
    r"(?i)\b(mp3|aac\+?|aacp|ogg|vorbis|opus|flac|hls|\d{2,3}\s?(?:k|kbps|kbit))\b")
_PAREN_SEG = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_BARE_DECOR = re.compile(
    r"(?i)[\- ]*\b(mp3|aac\+?|aacp|ogg|vorbis|opus|flac|hls|\d{2,3}\s?(?:k|kbps|kbit))\b")


def _group_key(name: str) -> str:
    base = _PAREN_SEG.sub(
        lambda m: "" if _CODEC_TOKEN.search(m.group(0)) else m.group(0),
        name or "")
    base = _BARE_DECOR.sub(" ", base)
    base = re.sub(r"\s+", " ", base).strip(" -–—_.").lower()
    return base or (name or "").lower()


def _http_url(url) -> str:
    """Radio Browser data is third-party: keep a homepage only when it is an
    http(s) URL (a ``javascript:`` one would be handed to every client)."""
    from urllib.parse import urlsplit
    url = (url or "").strip()[:2048] if isinstance(url, str) else ""
    try:
        return url if urlsplit(url).scheme.lower() in ("http", "https") else ""
    except ValueError:
        return ""


def _trim_station(s: dict) -> dict:
    return {
        "uuid": s.get("stationuuid"),
        "name": (s.get("name") or "").strip(),
        "url": s.get("url_resolved") or s.get("url") or "",
        "codec": (s.get("codec") or "").upper(),
        "bitrate": s.get("bitrate") or 0,
        # Radio Browser marks HLS streams (hls=1).  The relay needs to know:
        # an HLS ``.m3u8`` playlist can't be handed to <audio> directly, it
        # must be transcoded server-side (see stations._hls_producer).
        "hls": 1 if s.get("hls") else 0,
        "favicon": s.get("favicon") or "",
        "homepage": _http_url(s.get("homepage")),
        "country": s.get("countrycode") or "",
        "tags": s.get("tags") or "",
        "votes": s.get("votes") or 0,
        "clicks": s.get("clickcount") or 0,
    }


def _group_stations(trimmed: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    order: list[str] = []
    for s in trimmed:
        if not s["url"] or not s["uuid"]:
            continue
        key = _group_key(s["name"])
        g = groups.get(key)
        if g is None:
            g = {
                "sid": f"rb:{s['uuid']}",
                "name": s["name"],
                "homepage": s["homepage"],
                "favicon": s["favicon"],
                "country": s["country"],
                "tags": s["tags"],
                "votes": s["votes"],
                "clicks": s["clicks"],
                "streams": [],
            }
            groups[key] = g
            order.append(key)
        g["votes"] = max(g["votes"], s["votes"])
        g["clicks"] = max(g["clicks"], s["clicks"])
        if not g["favicon"] and s["favicon"]:
            g["favicon"] = s["favicon"]
        if not g["homepage"] and s["homepage"]:
            g["homepage"] = s["homepage"]
        g["streams"].append(
            {"url": s["url"], "codec": s["codec"], "bitrate": s["bitrate"],
             "uuid": s["uuid"], "hls": s.get("hls", 0)}
        )
    out = []
    for key in order:
        g = groups[key]
        g["streams"].sort(key=lambda x: x["bitrate"], reverse=True)
        out.append(g)
    return out


async def get_country_stations(code: str, force: bool = False) -> list[dict]:
    """All station groups for a country, sorted by votes (desc)."""
    code = (code or "").upper()
    fname = f"country_{code}.json"
    if not force and _fresh(fname, _COUNTRY_STATIONS_TTL):
        cached = _read_json(fname)
        if cached is not None:
            return cached
    raw = await _rb_get(
        f"/json/stations/bycountrycodeexact/{code}",
        params={
            "hidebroken": "true",
            "order": "votes",
            "reverse": "true",
            "limit": str(_COUNTRY_STATIONS_CAP),
        },
    )
    groups = _group_stations([_trim_station(s) for s in raw])
    groups.sort(key=lambda g: (g["votes"], g["clicks"]), reverse=True)
    _write_json(fname, groups)
    return groups


async def _directory_search(name: str, fetch: int) -> list[dict]:
    """Radio Browser's grouped matches for ``name``, best voted first — from
    ``_search_cache`` while fresh.  A failed lookup is not kept."""
    key = (name, fetch)
    hit = _search_cache.get(key)
    if hit is not None and time.monotonic() - hit[0] < _SEARCH_CACHE_TTL:
        _search_cache.move_to_end(key)
        return [dict(g) for g in hit[1]]
    raw = await _rb_get("/json/stations/search", params={
        "name": name, "hidebroken": "true", "order": "votes",
        "reverse": "true", "limit": str(fetch),
    })
    rb = _group_stations([_trim_station(s) for s in raw])
    rb.sort(key=lambda g: (g["votes"], g["clicks"]), reverse=True)
    _search_cache[key] = (time.monotonic(), rb)
    _search_cache.move_to_end(key)
    while len(_search_cache) > _SEARCH_CACHE_MAX:
        _search_cache.popitem(last=False)
    return [dict(g) for g in rb]


async def search_stations(q: str, limit: int = 30, uid: str | None = None) -> list[dict]:
    """Search stations by name across the scene pack, favorites, and the
    Radio Browser directory.  Local (curated + favorite) matches rank first,
    then directory matches by votes.  Favourites: every user's directory
    stations, but ``custom:`` ones (a user's own URL) only from user
    ``uid``'s list when given."""
    q = (q or "").strip()
    if not q:
        return []
    ql = q.lower()
    out: list[dict] = []
    seen: set[str] = set()
    favs = all_favorites()
    if uid is not None:
        own = {f.get("sid") for f in get_favorites(uid)}
        favs = [f for f in favs if not str(f.get("sid", "")).startswith("custom:")
                or f.get("sid") in own]
    for st in SCENE_PACK + favs:
        sid = st.get("sid")
        if not sid or sid in seen:
            continue
        hay = f"{st.get('name', '')} {st.get('tags', '')}".lower()
        if ql in hay:
            out.append(st)
            seen.add(sid)
    try:
        rb = await _directory_search(q, min(limit * 4, 400))
        for g in rb:
            if g["sid"] in seen:
                continue
            out.append(g)
            seen.add(g["sid"])
            if len(out) >= limit:
                break
    except Exception as exc:                # noqa: BLE001 — directory optional
        log.debug("Station name search via Radio Browser failed: %s", exc)
    return out[:limit]


# Radio Browser station uuids are canonical UUIDs.  We validate against this
# before EVER interpolating a uuid into an outbound RB URL path, because station
# uuids ultimately come from the community-editable directory: a crafted value
# like ``../../url/<victim>`` would otherwise let httpx's path normalisation turn
# a ``byuuid`` lookup into a ``/json/url/<victim>`` (== a click report), or reach
# any other same-host GET endpoint.  Reject anything that isn't a plain UUID.
_RB_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


async def report_click(uuid: str) -> None:
    """Fire-and-forget play-click report (Radio Browser etiquette)."""
    if not uuid or not _RB_UUID_RE.match(uuid):
        return                              # never path-traverse the RB API
    try:
        await _rb_get(f"/json/url/{uuid}")
    except Exception:                       # noqa: BLE001 — best-effort only
        pass


# ── Favorites (per user) ─────────────────────────────────────────────────────
# Each account has its own list: ``radio/favorites/<key>.json`` holding
# ``{"uid": <account id>, "favorites": [station, …]}`` (the key is the id when
# it is a plain file name, else a digest of it — the kept-aside ``import:…``
# buckets, the no-user list ``""``).  A user without a file has the default
# list, Nectarine (``_default_favorites``) — written on its first change.
# Station RESOLUTION (``resolve_station``, ``search_stations``, Subsonic
# ``radioStream``, the relay, multi-room) reads the union of all lists
# (``all_favorites``): a ``custom:`` station one user added still resolves
# wherever it is referenced.  The shared ``radio/favorites.json`` of a version
# before per-user lists goes to the legacy owner (``migrate_shared_favorites``).

_FAVS_FILE = "favorites.json"                   # (the shared list before per-user lists)
_FAVS_DIR = "favorites"
_SAFE_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def _favs_path(uid: str) -> Path:
    import hashlib
    key = uid if _SAFE_KEY.match(uid or "") else "x-" + hashlib.sha1(
        (uid or "").encode("utf-8")).hexdigest()
    d = _dir() / _FAVS_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}.json"


def _default_favorites() -> list[dict]:
    nectarine = _scene_by_sid("scene:nectarine")
    return [dict(nectarine)] if nectarine else []


def _read_favs(uid: str) -> list[dict] | None:
    """User ``uid``'s stored list, or None without a file."""
    try:
        doc = json.loads(_favs_path(uid).read_text())
    except FileNotFoundError:
        return None
    except Exception:
        log.warning("Stations: the favourites of %r could not be read", uid, exc_info=True)
        return None
    favs = doc.get("favorites") if isinstance(doc, dict) else doc
    return [f for f in favs if isinstance(f, dict)] if isinstance(favs, list) else []


def _write_favs(uid: str, favs: list[dict]) -> None:
    p = _favs_path(uid)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"uid": uid, "favorites": favs}, ensure_ascii=False))
    tmp.replace(p)


def get_favorites(uid: str) -> list[dict]:
    """User ``uid``'s favourite stations (``""``: no account) — the default
    list when they never changed it."""
    favs = _read_favs(uid)
    return _default_favorites() if favs is None else favs


def add_favorite(station: dict, *, uid: str) -> list[dict]:
    favs = get_favorites(uid)
    if not any(f.get("sid") == station.get("sid") for f in favs):
        favs.append(station)
        _write_favs(uid, favs)
    return favs


def remove_favorite(sid: str, *, uid: str) -> list[dict]:
    favs = [f for f in get_favorites(uid) if f.get("sid") != sid]
    _write_favs(uid, favs)
    return favs


def update_favorite(sid: str, station: dict, *, uid: str) -> list[dict] | None:
    """Replace user ``uid``'s favourite ``sid`` with ``station`` IN PLACE — it
    keeps its position in every list — with one atomic write.  ``None`` (and
    no write) when ``sid`` isn't one of theirs."""
    favs = get_favorites(uid)
    for i, f in enumerate(favs):
        if isinstance(f, dict) and f.get("sid") == sid:
            favs[i] = station
            _write_favs(uid, favs)
            return favs
    return None


def is_favorite(sid: str, *, uid: str) -> bool:
    return any(f.get("sid") == sid for f in get_favorites(uid))


def favorites_by_user() -> dict[str, list[dict]]:
    """Every stored list, ``{account id (or kept-aside key, ""): stations}``
    — for the backup (``.sbz``)."""
    out: dict[str, list[dict]] = {}
    d = _dir() / _FAVS_DIR                              # (read only: no file written)
    for p in sorted(d.glob("*.json")) if d.is_dir() else ():
        try:
            doc = json.loads(p.read_text())
        except Exception:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("uid"), str) \
                and isinstance(doc.get("favorites"), list):
            out[doc["uid"]] = [f for f in doc["favorites"] if isinstance(f, dict)]
    return out


def unmigrated_shared_favorites() -> list[dict] | None:
    """The shared ``radio/favorites.json`` of a version before per-user
    lists while no start migrated it yet (read only), else None."""
    p = _dir() / _FAVS_FILE
    try:
        doc = json.loads(p.read_text())
    except Exception:
        return None
    return [f for f in doc if isinstance(f, dict)] if isinstance(doc, list) else None


def all_favorites() -> list[dict]:
    """The union of every user's favourites (one per sid; the default list
    too) — what station resolution reads.  For a ``custom:`` station the copy
    in its creator's list wins (``creator``: the account that made it — its
    URL is theirs to change; another user's copy of it may be stale or
    edited), else the first copy."""
    by_user = favorites_by_user()
    out, seen = [], set()
    for uid, favs in by_user.items():
        for f in favs:
            sid = f.get("sid")
            if sid and sid not in seen and f.get("creator") == uid:
                seen.add(sid)
                out.append(f)
    for favs in (*by_user.values(), _default_favorites()):
        for f in favs:
            sid = f.get("sid")
            if sid and sid not in seen:
                seen.add(sid)
                out.append(f)
    return out


def set_favorites(uid: str, favs: list[dict]) -> None:
    """Replace user ``uid``'s whole list (a backup restored)."""
    _write_favs(uid, [f for f in favs if isinstance(f, dict)])


def move_favorites(src: str, dst: str) -> bool:
    """User ``src``'s stored list goes to ``dst``, merged after ``dst``'s own
    (one entry per sid; ``dst`` without a list of its own gets ``src``'s as
    it is, not added to the default one), and ``src``'s file is removed —
    the plays' moves
    (``user_data.claim_unowned`` / ``claim_pending``).  True when ``src`` had
    a list."""
    if src == dst:
        return False
    favs = _read_favs(src)
    if favs is None:
        return False
    mine = _read_favs(dst)                  # (none: ``src``'s list replaces the default)
    merged = list(mine or [])
    have = {f.get("sid") for f in merged}
    merged += [f for f in favs if f.get("sid") not in have]
    _write_favs(dst, merged)
    try:
        _favs_path(src).unlink()
    except FileNotFoundError:
        pass
    return True


def delete_favorites(uid: str) -> bool:
    """Remove user ``uid``'s list (a deleted account).  True when it had one."""
    try:
        _favs_path(uid).unlink()
        return True
    except FileNotFoundError:
        return False


def migrate_shared_favorites(owner: str) -> bool:
    """The shared ``radio/favorites.json`` (before per-user lists) becomes
    ``owner``'s list (the legacy owner — ``""`` without accounts: moved to
    the first account with the plays), added to a list ``owner`` already
    has; the old file is kept as ``favorites.json.migrated``.  True when a
    shared file was there."""
    old = _dir() / _FAVS_FILE
    if not old.is_file():
        return False
    shared = _read_json(_FAVS_FILE)
    shared = [f for f in shared if isinstance(f, dict)] if isinstance(shared, list) else []
    # (its custom stations are the owner's to change — ``all_favorites``)
    shared = [{**f, "creator": owner} if str(f.get("sid", "")).startswith("custom:")
              and owner and not f.get("creator") else f for f in shared]
    mine = _read_favs(owner)
    if mine is None:
        merged = shared
    else:
        have = {f.get("sid") for f in mine}
        merged = mine + [f for f in shared if f.get("sid") not in have]
    _write_favs(owner, merged)
    old.replace(old.with_name(_FAVS_FILE + ".migrated"))
    log.info("Stations: the shared favourites (%d) are now the list of %s",
             len(shared), owner or "the no-user bucket")
    return True


# ── Resolution + startup ─────────────────────────────────────────────────────

def _scene_by_sid(sid: str) -> dict | None:
    return next((s for s in SCENE_PACK if s["sid"] == sid), None)


async def resolve_station(sid: str) -> dict | None:
    """Find a station object by sid in scene pack, every user's favorites
    (``all_favorites``), country caches, or (for rb: sids) a live Radio
    Browser lookup as the last resort."""
    st = _scene_by_sid(sid)
    if st:
        return st
    for f in all_favorites():
        if f.get("sid") == sid:
            return f
    for p in _dir().glob("country_*.json"):
        try:
            for g in json.loads(p.read_text()):
                if g.get("sid") == sid:
                    return g
        except Exception:
            continue
    if sid.startswith("rb:"):
        uuid = sid[3:]
        if not _RB_UUID_RE.match(uuid):
            return None                     # not a real uuid → refuse (anti-traversal)
        try:
            raw = await _rb_get(f"/json/stations/byuuid/{uuid}")
            if raw:
                return _group_stations([_trim_station(raw[0])])[0]
        except Exception:                   # noqa: BLE001
            return None
    return None


async def ensure_ready(*, fetch: bool = False) -> None:
    """Startup hook: the shared favourites of a version before per-user lists
    become the legacy owner's (``migrate_shared_favorites``; every user
    without a list has the default one, Nectarine).  The Radio Browser
    country metadata is fetched when the world browser first asks for it
    (``get_countries``); ``fetch`` fetches (or refreshes) it now."""
    try:
        from soniqboom.core.store import get_store
        migrate_shared_favorites(get_store().user_data_owner())
    except Exception:                       # noqa: BLE001
        log.warning("Stations: the shared favourites could not be migrated", exc_info=True)
    if not fetch:
        return
    try:
        countries = await get_countries()
        log.info("Stations: Radio Browser metadata ready (%d countries)", len(countries))
    except Exception as exc:                # noqa: BLE001
        cached = _read_json("countries.json")
        if cached:
            log.warning("Stations: Radio Browser unreachable, serving cached metadata (%d countries): %s",
                        len(cached), exc)
        else:
            log.warning("Stations: Radio Browser unreachable and no cache yet — world browser empty until next retry: %s", exc)
