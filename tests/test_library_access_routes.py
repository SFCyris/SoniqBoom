# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every route of the app, classified for per-account library access
(core/access.py) — the guard against a new endpoint that forgets it.

``ROUTES`` (the HTTP, WebSocket and mount routes outside Subsonic) and
``SUBSONIC`` (``/rest/<method>`` and ``/rest/<method>.view``) name every route
``main.app`` serves, each as one of

* ``LIB`` — serves library data: a probe runs it for the restricted account
  ``res`` (sees ``Music`` and ``Music/Box`` only) —
  ``same``: a hidden track / folder / name answers exactly as a missing one
  (and, unless ``admin=False``, the admin's answer differs);
  ``absent``: no marker of a hidden track is in the answer (and, unless
  ``admin=False``, the admin's answer has one);
  ``covered``: a named test of ``tests/test_library_access.py`` covers it;
* ``NONE`` — no library data (account settings, stations, shells, …);
* ``ADMIN`` — admin only: a non-admin account is refused (checked below);
* ``DLNA`` — the DLNA Media Server: the whole library, signed in or not
  (owner decision: per-account access doesn't apply to DLNA).

A route the tables don't name fails ``test_every_route_is_classified``.
"""
from __future__ import annotations

import inspect
import re

import pytest

import test_library_access as tla
from test_library_access import (  # noqa: F401 — lib is a fixture
    CAT_WORD, SECRET_ALBUM, SECRET_ARTIST, SECRET_GENRE, SECRET_WORD, lib, ph,
)

MISSING = "00000000-0000-0000-0000-000000000000"


@pytest.fixture(autouse=True)
def _sharing_on(monkeypatch):
    """Public share links on (Settings › Services — read from the conf file at
    every request): the share probes need it, whatever the conf says."""
    from soniqboom.core import shares as shc
    monkeypatch.setattr(shc, "sharing_enabled", lambda: True)
LIB, NONE, ADMIN, DLNA = "library", "no-library-data", "admin-only", "dlna-whole-library"


class P:
    def __init__(self, kind, method="GET", url="", admin=True, setup=None, hidden=None,
                 missing=None, test=None, **kw):
        self.kind, self.method, self.url, self.admin = kind, method, url, admin
        self.setup, self.hidden, self.missing, self.test, self.kw = setup, hidden, missing, test, kw


def same(method, url, **kw):
    return (LIB, P("same", method, url, **kw))


def absent(method, url, **kw):
    return (LIB, P("absent", method, url, **kw))


def covered(test):
    return (LIB, P("covered", test=test))


# ── setups (run before a probe) ─────────────────────────────────────────────

def _offline_other(L):
    L.store.set_scan_dir_status(L.other, "unavailable")


def _rate_and_play_hidden(L):
    for tid in L.ids["other"][:2]:
        L.store.set_rating(tid, 5, uid=L.accts["res"].id)       # (ratings: each account's own)
        L.store.set_rating(tid, 5, uid=L.accts["adm"].id)
        L.store.record_play(tid, uid=L.accts["res"].id)
        L.store.record_play(tid, uid=L.accts["adm"].id)


def _hidden_dups(L):
    """Two duplicate groups: a hidden copy beside a visible track, and two
    hidden copies (a group the restricted account doesn't list at all)."""
    m0, o1 = L.rows["music"][0], L.rows["other"][1]
    for i, (src, name) in enumerate(((m0, "dupm"), (o1, "dupo"))):
        r = tla._row(f"{L.other}/c/{name}.wav", L.other, 90 + i, title=src["title"],
                     artist=src["artist"], duration=src["duration"], album=src["album"])
        L.store.upsert_track(r)
    L.as_("adm").get("/api/smart/duplicates")              # (the re-group runs)
    hid = set(L.ids["other"]) | {tla.tid_of(f"{L.other}/c/dupo.wav")}
    groups = {g: set(t) for g, t in L.store._tag_dup_group.items() if len(t) >= 2}
    L.hidden_group = next(g for g, t in groups.items() if t <= hid)


def _shared_playlist(L):
    every = L.ids["music"][:2] + L.ids["other"][:2]
    r = L.as_("all").post("/api/playlists", json={"name": "Mixed", "track_ids": every})
    pid = r.json()["id"]
    L.as_("all").put(f"/api/playlists/{pid}", json={"shared": True})
    L.pid = pid
    r = L.as_("res").post("/api/playlists", json={"name": "Own", "track_ids": []})
    L.own = r.json()["id"]


def _history(L):
    for tid in L.ids["other"][:2] + L.ids["music"][:1]:
        L.store.record_play(tid, uid=L.accts["res"].id)
        try:
            L.store.push_history(tid, uid=L.accts["res"].id)
        except Exception:                                   # noqa: BLE001
            pass


def _station_rows(L):
    """Enough tunes for Library Radio (25) on both sides: 15 more in Music
    (the restricted account's 15 + 15 = 30), 5 more of Other's (the admin's
    Quokka Secret, the most-held composer)."""
    from pathlib import Path
    for i in range(15):
        r = tla._row(f"{L.music}/a9/st{i}.wav", L.music, 100 + i)
        tla._wav(Path(r["path"]))
        L.store.upsert_track(r)
    for i in range(5):
        r = tla._row(f"{L.other}/c/st{i}.wav", L.other, 120 + i,
                     title=f"{SECRET_WORD.title()} x{i}", artist=SECRET_ARTIST,
                     composer=SECRET_ARTIST, album=SECRET_ALBUM)
        tla._wav(Path(r["path"]))
        L.store.upsert_track(r)


def _station_rows_played(L):
    """``_station_rows`` and plays: of hidden tracks (Quokka Secret's) and of
    one visible tune of each of Artist 0–2, so the restricted account's Deep
    cuts (27 unplayed) is listed — and must name no hidden composer."""
    _station_rows(L)
    _rate_and_play_hidden(L)
    for tid in L.ids["music"][:3]:
        L.store.record_play(tid, uid=L.accts["res"].id)


def _star_hidden(L):
    """♥ on a hidden and a visible track, for the restricted account and the
    admin (the state layer: the route refuses a hidden one)."""
    from soniqboom.core.subsonic_state import get_state
    ids = [L.ids["other"][0], L.ids["music"][0]]
    for who in ("res", "adm"):
        L.c.portal.call(get_state().star, L.accts[who].id, "song", ids)


# ── The table: every non-Subsonic route ─────────────────────────────────────

T = "{tid}"
ROUTES: dict[str, tuple] = {
    # documentation / shells / static
    "GET,HEAD /api/openapi.json": (NONE, None),
    "GET,HEAD /api/docs": (NONE, None),
    "GET,HEAD /docs/oauth2-redirect": (NONE, None),
    "MOUNT /assets": (NONE, None),
    "MOUNT /manual": (NONE, None),
    "GET /assets/sw.js": (NONE, None),
    "GET /sw.js": (NONE, None),
    "GET /m/{rest:path}": (NONE, None),
    "GET /m": (NONE, None),
    "GET /multiroom/{rest:path}": (NONE, None),
    "GET /multiroom": (NONE, None),
    "GET /": (NONE, None),
    "GET /{full_path:path}": (NONE, None),
    "GET /api/plugins": (NONE, None),
    "GET /server/xml.server.php": (NONE, None),
    "GET /api/health": (NONE, None),
    "GET /api/admin/metrics": (ADMIN, None),
    "GET /api/ui-config": absent("GET", "/api/ui-config", admin=False),
    # tracks
    "PUT /api/tracks/{track_id}/tags": same("PUT", f"/api/tracks/{T}/tags", json={}),
    "PUT /api/tracks/{track_id}/year": same("PUT", f"/api/tracks/{T}/year", json={}),
    "PUT /api/tracks/{track_id}/meta": same("PUT", f"/api/tracks/{T}/meta", json={}),
    "GET /api/tracks": absent("GET", "/api/tracks", params={"limit": 1000}),
    "GET /api/tracks/count": covered("test_lists_counts_and_pages_hold_only_what_the_account_sees"),
    "GET /api/tracks/shuffled": absent("GET", "/api/tracks/shuffled",
                                       params={"seed": 3, "limit": 500}),
    "GET /api/tracks/meta/ratings": absent("GET", "/api/tracks/meta/ratings",
                                           setup=_rate_and_play_hidden),
    "POST /api/tracks/meta/ratings/batch": same("POST", "/api/tracks/meta/ratings/batch",
                                                json={"ids": [T]}, setup=_rate_and_play_hidden),
    "GET /api/tracks/meta/playstats": absent("GET", "/api/tracks/meta/playstats",
                                             setup=_rate_and_play_hidden),
    "POST /api/tracks/meta/playstats/batch": same("POST", "/api/tracks/meta/playstats/batch",
                                                  json={"ids": [T]},
                                                  setup=_rate_and_play_hidden),
    "POST /api/tracks/meta/batch": same("POST", "/api/tracks/meta/batch", json={"ids": [T]}),
    "POST /api/tracks/meta/waveforms": same("POST", "/api/tracks/meta/waveforms",
                                            json={"ids": [T]}, admin=False),
    "POST /api/tracks/meta/availability": same("POST", "/api/tracks/meta/availability",
                                               json={"ids": [T]}, admin=False),
    "PUT /api/tracks/{track_id}/health": same("PUT", f"/api/tracks/{T}/health", json={}),
    "GET /api/tracks/{track_id}": same("GET", f"/api/tracks/{T}"),
    "DELETE /api/tracks/{track_id}": same("DELETE", f"/api/tracks/{T}", admin=False),
    "POST /api/tracks/catalogue-reads": same("POST", "/api/tracks/catalogue-reads",
                                             json={"ids": [T]}, admin=False),
    "GET /api/tracks/{track_id}/package-members": same("GET", f"/api/tracks/{T}/package-members"),
    "GET /api/tracks/{track_id}/extended": same("GET", f"/api/tracks/{T}/extended"),
    "GET /api/tracks/{track_id}/patterns": same("GET", f"/api/tracks/{T}/patterns"),
    "GET /api/tracks/{track_id}/vu": same("GET", f"/api/tracks/{T}/vu"),
    "GET /api/tracks/{track_id}/sid": same("GET", f"/api/tracks/{T}/sid"),
    "POST /api/tracks/{track_id}/vu": same("POST", f"/api/tracks/{T}/vu", admin=False),
    "POST /api/tracks/{track_id}/sid-audio": same("POST", f"/api/tracks/{T}/sid-audio",
                                                  admin=False),
    "GET /api/tracks/{track_id}/chapters": same("GET", f"/api/tracks/{T}/chapters"),
    "GET /api/tracks/{track_id}/lyrics": same("GET", f"/api/tracks/{T}/lyrics"),
    "GET /api/tracks/{track_id}/tags": same("GET", f"/api/tracks/{T}/tags"),
    "GET /api/tracks/{track_id}/waveform": same("GET", f"/api/tracks/{T}/waveform"),
    "PUT /api/tracks/{track_id}/rating": same("PUT", f"/api/tracks/{T}/rating",
                                              json={"rating": 3}, admin=False),
    "GET /api/tracks/{track_id}/rating": same("GET", f"/api/tracks/{T}/rating"),
    "POST /api/tracks/{track_id}/played": same("POST", f"/api/tracks/{T}/played", admin=False),
    "GET /api/tracks/{track_id}/stats": same("GET", f"/api/tracks/{T}/stats"),
    "GET /api/tracks/{track_id}/voices": same("GET", f"/api/tracks/{T}/voices"),
    "GET /api/tracks/{track_id}/voices/pcm": same("GET", f"/api/tracks/{T}/voices/pcm",
                                                  params={"voice": 0}),
    "POST /api/tracks/{track_id}/export": same("POST", f"/api/tracks/{T}/export", admin=False),
    "GET /api/exports/{export_id}": covered("test_exports_of_a_track_taken_away"),
    "GET /api/exports/{export_id}/file": covered("test_exports_of_a_track_taken_away"),
    "DELETE /api/exports/{export_id}": (NONE, None),
    "GET /api/exports/options": (NONE, None),
    "POST /api/exports": same("POST", "/api/exports", json={"tunes": [{"id": T}]}),
    # playlists
    "GET /api/playlists": absent("GET", "/api/playlists", admin=False, setup=_shared_playlist),
    "POST /api/playlists": same("POST", "/api/playlists",
                                json={"name": "p", "track_ids": [T]}, admin=False,
                                strip=("id", "created_at", "updated_at")),
    "POST /api/playlists/import": same("POST", "/api/playlists/import", admin=False,
                                       json={"name": "imp", "content": f"#EXTM3U\n{T}\n"},
                                       hidden_value=lambda L: L.rows["other"][0]["path"],
                                       strip=("id", "created_at", "updated_at")),
    "GET /api/playlists/shared": absent("GET", "/api/playlists/shared", admin=False,
                                        setup=_shared_playlist),
    "PUT /api/playlists/{playlist_id}/subscription": (NONE, None),
    "GET /api/playlists/{playlist_id}": absent("GET", "/api/playlists/{pid}",
                                               setup=_shared_playlist),
    "GET /api/playlists/{playlist_id}/export": absent("GET", "/api/playlists/{pid}/export",
                                                      setup=_shared_playlist),
    "PUT /api/playlists/{playlist_id}": same("PUT", "/api/playlists/{fresh}",
                                             json={"track_ids": [T]}, admin=False,
                                             strip=("updated_at", "created_at")),
    "DELETE /api/playlists/{playlist_id}": (NONE, None),
    "POST /api/playlists/{playlist_id}/tracks": same("POST", "/api/playlists/{fresh}/tracks",
                                                     json={"track_ids": [T]}, admin=False,
                                                     strip=("updated_at", "created_at")),
    "DELETE /api/playlists/{playlist_id}/tracks": (NONE, None),
    # art
    "POST /api/art/status": same("POST", "/api/art/status", json={"ids": [T]}, admin=False),
    "GET /api/art/{track_id}/{size}.jpg": same("GET", f"/api/art/{T}/sm.jpg"),
    "GET /api/art/{track_id}": same("GET", f"/api/art/{T}"),
    "POST /api/art/{track_id}/intent": same("POST", f"/api/art/{T}/intent", admin=False),
    # search
    "GET /api/search": absent("GET", "/api/search", params={"q": SECRET_WORD}),
    "GET /api/search/quick": absent("GET", "/api/search/quick", params={"q": SECRET_WORD}),
    "GET /api/search/page": same("GET", "/api/search/page",
                                 params={"q": SECRET_WORD[:-1] + "x"},
                                 hidden_value=lambda L: SECRET_WORD[:-1] + "x",
                                 missing_value="qqqqqqqqx", strip=("rs",)),
    # (the artist "Quokka Secret": Other's only — its albums:
    # test_search_names_leaves_out_an_album_the_account_cannot_see)
    "GET /api/search/names": absent("GET", "/api/search/names", params={"q": "quokka"}),
    "GET /api/search/filter": absent("GET", "/api/search/filter",
                                     params={"artist": SECRET_ARTIST}),
    "GET /api/search/similar/{track_id}": same("GET", f"/api/search/similar/{T}"),
    "GET /api/search/query/semantic": (NONE, None),        # (501: no vector index)
    # streams
    "GET /api/stream/{track_id}/render-status": same("GET", f"/api/stream/{T}/render-status"),
    "GET /api/stream/{track_id}/transcode-status": same("GET",
                                                        f"/api/stream/{T}/transcode-status"),
    "POST /api/stream/{track_id}/prewarm": same("POST", f"/api/stream/{T}/prewarm"),
    "POST /api/stream/prewarm/retain": (NONE, None),        # (cancels the caller's own)
    "POST /api/stream/page-gone": (NONE, None),
    "POST /api/stream/probe-durations": same("POST", "/api/stream/probe-durations",
                                             json={"ids": [T]}, admin=False),
    "GET /api/stream/{track_id}/endless": same("GET", f"/api/stream/{T}/endless"),
    "GET /api/stream/{track_id}": same("GET", f"/api/stream/{T}"),
    "HEAD /api/stream/{track_id}": same("HEAD", f"/api/stream/{T}"),
    # library
    "GET /api/library/by-dir": absent("GET", "/api/library/by-dir",
                                      params_fn=lambda L: {"path": L.other + "/c"}),
    "GET /api/library/hashes": absent("GET", "/api/library/hashes"),
    "GET /api/library/hashes/{h}": same("GET", "/api/library/hashes/" + T,
                                        hidden_value=lambda L: ph(L.other + "/c"),
                                        missing_value="0123456789abcdef"),
    "POST /api/library/reindex": (ADMIN, None),
    "GET /api/library/availability": absent("GET", "/api/library/availability",
                                            setup=_offline_other),
    "GET /api/library/dirs": absent("GET", "/api/library/dirs"),
    "POST /api/library/dirs": (ADMIN, None),
    "DELETE /api/library/dirs": (ADMIN, None),
    "POST /api/library/scan": (ADMIN, None),
    "GET /api/library/scan/status": covered("test_library_events_name_only_what_the_account_sees"),
    "WS /api/library/ws": covered("test_library_events_name_only_what_the_account_sees"),
    "GET /api/library/counts": covered("test_lists_counts_and_pages_hold_only_what_the_account_sees"),
    "GET /api/library/artists": absent("GET", "/api/library/artists"),
    "GET /api/library/album-artists": absent("GET", "/api/library/album-artists"),
    "GET /api/library/albums": absent("GET", "/api/library/albums"),
    "GET /api/library/genres": absent("GET", "/api/library/genres"),
    "GET /api/library/years": absent("GET", "/api/library/years",
                                     markers=(str(tla.SECRET_YEAR),)),
    "GET /api/library/formats": absent("GET", "/api/library/formats", markers=("ProTracker",)),
    "GET /api/library/composers": absent("GET", "/api/library/composers"),
    "GET /api/library/games": absent("GET", "/api/library/games"),
    "GET /api/library/platforms": absent("GET", "/api/library/platforms", admin=False),
    "GET /api/library/parties": absent("GET", "/api/library/parties"),
    "GET /api/library/chips": absent("GET", "/api/library/chips", admin=False),
    "GET /api/library/discover": absent("GET", "/api/library/discover", admin=False),
    "GET /api/library/on-this-day": absent("GET", "/api/library/on-this-day", admin=False),
    "GET /api/library/upcoming-parties": absent("GET", "/api/library/upcoming-parties",
                                                admin=False),
    "GET /api/library/compo-summary": absent("GET", "/api/library/compo-summary", admin=False),
    "GET /api/library/scene-groups": absent("GET", "/api/library/scene-groups"),
    # folder tree
    "GET /api/fstree/children": same("GET", "/api/fstree/children", params={"path": T},
                                     hidden_value=lambda L: L.other,
                                     missing_value="/nonexistent/folder"),
    "POST /api/fstree/refresh": same("POST", "/api/fstree/refresh", json={"path": T},
                                     hidden_value=lambda L: L.other,
                                     missing_value="/nonexistent/folder"),
    "GET /api/fstree/tracks": same("GET", "/api/fstree/tracks", params={"path": T},
                                   hidden_value=lambda L: L.other + "/c",
                                   missing_value="/nonexistent/folder"),
    "GET /api/fstree/tracks-with-meta": same("GET", "/api/fstree/tracks-with-meta",
                                             params={"path": T},
                                             hidden_value=lambda L: L.other + "/c",
                                             missing_value="/nonexistent/folder"),
    # smart views
    "GET /api/smart/most-played": absent("GET", "/api/smart/most-played",
                                         setup=_rate_and_play_hidden, admin=False),
    "GET /api/smart/recently-added": absent("GET", "/api/smart/recently-added",
                                            params={"limit": 500}),
    "GET /api/smart/unplayed": absent("GET", "/api/smart/unplayed", params={"limit": 500}),
    "GET /api/smart/top-rated": absent("GET", "/api/smart/top-rated",
                                       setup=_rate_and_play_hidden),
    "GET /api/smart/radio": same("GET", "/api/smart/radio", params={"seed": T}),
    # the radio stations (core/radio.py): only what the account sees, its
    # names included; "Not this" of a hidden track as of a missing one
    "GET /api/smart/stations": absent("GET", "/api/smart/stations",
                                      setup=_station_rows_played, params={"scope": "all"}),
    "GET /api/smart/station": absent("GET", "/api/smart/station", setup=_station_rows,
                                     params={"kind": "library", "scope": "all", "limit": 100}),
    "POST /api/smart/not-this": same("POST", "/api/smart/not-this", json={"track_id": T}),
    # the Home page (api/home.py): every row, the account's own (its plays /
    # ratings of hidden tracks included) — tests/test_home_api.py has more
    "GET /api/home": absent("GET", "/api/home", setup=_rate_and_play_hidden,
                            params={"scope": "all", "date": "12-21"}),
    # the first start's step-3 tunes (an administrator's; P8)
    "GET /api/home/first-run": (ADMIN, None),
    "GET /api/smart/history": absent("GET", "/api/smart/history", setup=_history, admin=False),
    "GET /api/smart/duplicates": absent("GET", "/api/smart/duplicates", setup=_hidden_dups),
    "GET /api/smart/duplicates/{group_id}": same("GET", "/api/smart/duplicates/" + T,
                                                 setup=_hidden_dups,
                                                 hidden_value=lambda L: L.hidden_group,
                                                 missing_value="g-nothing"),
    "POST /api/smart/duplicates/recompute": (NONE, None),     # (edit role; counts only)
    "POST /api/smart/duplicates/{group_id}/primary": same(
        "POST", "/api/smart/duplicates/" + T + "/primary", setup=_hidden_dups,
        params_fn=lambda L: {"track_id": L.ids["other"][1]},
        hidden_value=lambda L: L.hidden_group, missing_value="g-nothing", admin=False),
    # artists / scene
    "GET /api/artist/composer": same("GET", "/api/artist/composer", params={"name": T},
                                     hidden_value=lambda L: "Cat Artist",
                                     missing_value="Nobody Atall"),
    "GET /api/artist/composers": absent("GET", "/api/artist/composers",
                                        params={"q": SECRET_ARTIST[:5]}, admin=False),
    "GET /api/artist/info": same("GET", "/api/artist/info", params={"artist": T},
                                 hidden_value=lambda L: SECRET_ARTIST,
                                 missing_value="Nobody Atall", admin=False),
    "GET /api/artist/scene": same("GET", "/api/artist/scene",
                                  params={"artist": T}, hidden_value=lambda L: SECRET_ARTIST,
                                  missing_value="Nobody Atall", admin=False),
    "GET /api/scene/csdb": (NONE, None),                     # (CSDb's own data, by id)
    "GET /api/scene/csdb/shot/{release_id}.png": (NONE, None),
    # accounts
    "GET /api/auth/status": (NONE, None),
    "POST /api/auth/reload": (NONE, None),
    "POST /api/auth/login": (NONE, None),
    "POST /api/auth/register": (NONE, None),
    "POST /api/auth/setup": (NONE, None),                 # (only while no admin exists)
    "GET /api/auth/me": covered("test_the_admin_endpoints"),
    "POST /api/auth/logout": (NONE, None),
    "POST /api/auth/change-password": (NONE, None),
    "PUT /api/me/tokens": (NONE, None),
    "GET /api/me/prefs": (NONE, None),
    "PUT /api/me/prefs": (NONE, None),
    "PUT /api/me/subsonic-password": (NONE, None),
    "GET /api/me/api-keys": (NONE, None),
    "POST /api/me/api-keys": (NONE, None),
    "DELETE /api/me/api-keys/{key_id}": (NONE, None),
    "GET /api/me/play-queue": covered("test_the_saved_play_queue_skips_hidden_songs"),
    # the web ♥ = the account's Subsonic song stars (tests/test_stars_api.py)
    "GET /api/me/stars": absent("GET", "/api/me/stars", setup=_star_hidden),
    "PUT /api/me/stars/{track_id}": same("PUT", f"/api/me/stars/{T}", json={"on": True}),
    "PUT /api/me/play-queue": same("PUT", "/api/me/play-queue",
                                   json={"ids": [T], "current": T, "position": 0},
                                   admin=False, strip=("changed",)),
    "GET /api/users/settings": (NONE, None),
    "PUT /api/users/settings": (NONE, None),
    "GET /api/users": (ADMIN, None),
    "POST /api/users": (ADMIN, None),
    "PATCH /api/users/{user_id}": (ADMIN, None),
    "POST /api/users/{user_id}/password": (ADMIN, None),
    "DELETE /api/users/{user_id}": (ADMIN, None),
    "GET /api/users/library-sources": (ADMIN, None),
    "PUT /api/users/{user_id}/library-access": (ADMIN, None),
    # stations (internet radio: no library tracks)
    "GET /api/stations/scene": (NONE, None),
    "GET /api/stations/favorites": (NONE, None),
    "GET /api/stations/search": (NONE, None),
    "GET /api/stations/world": (NONE, None),
    "GET /api/stations/country/{code}": (NONE, None),
    "POST /api/stations/favorites": (NONE, None),
    "DELETE /api/stations/favorites/{sid:path}": (NONE, None),
    "GET /api/stations/now/{sid:path}": (NONE, None),
    "GET /api/stations/nowplaying-art/{slug}": (NONE, None),
    "GET /api/stations/relay/{sid:path}": (NONE, None),
    "GET /api/stations/hubs": (NONE, None),
    "GET /api/stations/warm/{sid:path}": (NONE, None),
    # multi-room
    "GET /api/multiroom/rooms": covered("test_multiroom_rooms_and_state_hide_a_hidden_track"),
    "GET /api/multiroom/state/{room_id}": covered(
        "test_multiroom_rooms_and_state_hide_a_hidden_track"),
    "POST /api/multiroom/{room_id}/play_station": (NONE, None),
    "WS /api/multiroom/ws": covered("test_multiroom_members_dont_get_a_hidden_track"),
    # cast
    "GET /api/cast/status": (NONE, None),
    "GET /api/cast/targets": (NONE, None),
    "GET /api/cast/sessions": (NONE, None),        # (targets and state; no track data)
    "POST /api/cast/play": covered("test_cast_mints_only_for_a_visible_track"),
    "POST /api/cast/airplay/pair/begin": (NONE, None),     # (device pairing)
    "POST /api/cast/airplay/pair/finish": (NONE, None),     # (device pairing)
    "POST /api/cast/airplay/pair/forget": (NONE, None),     # (device pairing)
    "POST /api/cast/queue": covered("test_cast_mints_only_for_a_visible_track"),
    "POST /api/cast/control": (NONE, None),
    "GET /api/cast/position/{target_id}": (NONE, None),
    "POST /api/cast/preference": (NONE, None),
    "POST /api/cast/disconnect": (NONE, None),
    "GET /api/cast/telemetry": (NONE, None),
    "DELETE /api/cast/telemetry": (NONE, None),
    "HEAD /cast/{token}/{filename}": covered("test_cast_mints_only_for_a_visible_track"),
    "GET /cast/{token}/{filename}": covered("test_cast_mints_only_for_a_visible_track"),
    # DLNA Media Server: the whole library (owner decision)
    "GET /dlna/device.xml": (DLNA, None),
    "GET /dlna/cds.xml": (DLNA, None),
    "GET /dlna/cm.xml": (DLNA, None),
    "GET,HEAD /dlna/art/{track_id}.jpg": (DLNA, None),
    "POST /dlna/cds/control": (DLNA, None),
    "POST /dlna/cm/control": (DLNA, None),
    "SUBSCRIBE,UNSUBSCRIBE /dlna/cds/event": (DLNA, None),
    "SUBSCRIBE,UNSUBSCRIBE /dlna/cm/event": (DLNA, None),
    # public share links (the creator's access, read on every request)
    "GET /api/shares": (NONE, None),               # (the caller's own links)
    "POST /api/shares": same("POST", "/api/shares", json={"items": [{"id": T}]}),
    "PATCH /api/shares/{share_id}": (NONE, None),
    "DELETE /api/shares/{share_id}": (NONE, None),
    "GET,HEAD /s/{token}/stream/{idx}": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET,HEAD /s/{token}/cover/{idx}": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET /s/{token}/download/{idx}": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET,HEAD /s/{token}/data": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET,HEAD /s/{token}/oembed": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET,HEAD /s/{token}": covered("test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "GET,HEAD /s/{token}/embed": covered(
        "test_shares_only_of_visible_tracks_and_dead_once_access_goes"),
    "DELETE,GET,HEAD,PATCH,POST,PUT /s/{rest:path}": (NONE, None),
    # Channels (core/channels.py): the owner's records; the stream plays as
    # its owner (core/channel_stream.py); M3U / PLS name only the stream URL.
    "GET /api/channels": (NONE, None),
    "POST /api/channels": (NONE, None),
    "PATCH /api/channels/{cid}": (NONE, None),
    "POST /api/channels/{cid}/new-url": (NONE, None),
    "POST /api/channels/{cid}/revoke": (NONE, None),
    "POST /api/channels/{cid}/stop": (NONE, None),     # admin only; ends a stream, reads no tracks
    "DELETE /api/channels/{cid}": (NONE, None),
    "GET,HEAD /channels/{token}/stream.{ext}": covered(
        "test_channels_play_only_what_the_owner_sees"),
    "GET /channels/{token}/listen.m3u": (NONE, None),
    "GET /channels/{token}/listen.pls": (NONE, None),
    "DELETE,GET,HEAD,PATCH,POST,PUT /s": (NONE, None),
    # single sign-on (api/sso.py): the OIDC sign-in round trip is public and
    # carries no library data; its settings and per-account links are admin's
    "GET /api/auth/oidc/start": (NONE, None),
    "GET /api/auth/oidc/callback": (NONE, None),
    "GET /api/auth/sso/settings": (ADMIN, None),
    "PUT /api/auth/sso/settings": (ADMIN, None),
    "POST /api/auth/sso/oidc/test": (ADMIN, None),
    "PUT /api/auth/sso/accounts/{user_id}": (ADMIN, None),
    "DELETE /api/auth/sso/accounts/{user_id}/oidc": (ADMIN, None),
}

# A service turned off in Settings › Services (read once, at start) mounts a
# 404 stub in place of its routes (main.py): no library data.  Its own routes
# are then absent, and not reported stale (``_off_prefixes``).
STUBS = {
    "GET /api/multiroom/{rest:path}": (NONE, None),
    "POST /api/multiroom/{rest:path}": (NONE, None),
    "GET /api/cast/{rest:path}": (NONE, None),
    "POST /api/cast/{rest:path}": (NONE, None),
    "GET,HEAD /cast/{rest:path}": (NONE, None),
    "GET,POST,SUBSCRIBE,UNSUBSCRIBE /dlna/{rest:path}": (NONE, None),
    "GET /rest/{rest:path}": (NONE, None),
    "POST /rest/{rest:path}": (NONE, None),
}
ROUTES.update(STUBS)
_STUB_OF = {"/api/multiroom/": "GET /api/multiroom/{rest:path}",
            "/api/cast/": "GET /api/cast/{rest:path}",
            "/cast/": "GET,HEAD /cast/{rest:path}",
            "/dlna/": "GET,POST,SUBSCRIBE,UNSUBSCRIBE /dlna/{rest:path}",
            "/rest": "GET /rest/{rest:path}"}


# Mounted only where its files are (main.py: the manual, when docs/manual is
# present beside the package).
_OPTIONAL = {"MOUNT /manual"}


def _off_prefixes(routes) -> tuple:
    """The path prefixes of the services this run mounted as stubs (off)."""
    return tuple(p for p, stub in _STUB_OF.items() if stub in routes)

# Every route of api/admin.py and api/update.py (mounted under /api/admin) is
# admin only; the table names each one so a new one must be looked at.
ADMIN_ROUTES = """
GET /api/admin/stats|GET /api/admin/scene/status|POST /api/admin/scene/refresh-index
POST /api/admin/scene/apply|GET /api/admin/catalog/modland|POST /api/admin/catalog/modland
POST /api/admin/catalog/modland/refresh|GET /api/admin/catalog/online
POST /api/admin/catalog/online/{key}|POST /api/admin/catalog/online/{key}/refresh
GET /api/admin/demozoo/status|POST /api/admin/demozoo/refresh-index
POST /api/admin/demozoo/apply|POST /api/admin/demozoo/reset|POST /api/admin/demozoo/auto-apply
GET /api/admin/songdb/status|POST /api/admin/songdb/refresh-index|POST /api/admin/songdb/apply
POST /api/admin/songdb/reset|GET /api/admin/game-titles/status
POST /api/admin/game-titles/download/{source}|POST /api/admin/game-titles/download/{source}/stop
DELETE /api/admin/game-titles/download/{source}|DELETE /api/admin/game-titles/files/{source}
POST /api/admin/songdb/auto-apply|POST /api/admin/verify-indexes|GET /api/admin/dirs
GET /api/admin/dirs/browse|POST /api/admin/dirs/undo|POST /api/admin/dirs|DELETE /api/admin/dirs|PATCH /api/admin/dirs/alias
POST /api/admin/reindex|POST /api/admin/scan|GET /api/admin/scan/status
POST /api/admin/scan/pause|POST /api/admin/scan/resume|POST /api/admin/scan/stop
GET /api/admin/freshness/status|POST /api/admin/freshness/check_now
GET /api/admin/metadata/repair-status|GET /api/admin/length-backfill/status
POST /api/admin/metadata/repair-scan|POST /api/admin/metadata/repair-start
POST /api/admin/metadata/backfill-defects|POST /api/admin/metadata/backfill-game-albums
POST /api/admin/metadata/repair-cancel|POST /api/admin/metadata/recompute-duplicates
GET /api/admin/inflight|GET /api/admin/backup/status|GET /api/admin/export|POST /api/admin/import
POST /api/admin/restart|GET /api/admin/services|PUT /api/admin/services/{name}
GET /api/admin/external-access|PUT /api/admin/external-access
GET /api/admin/shares|POST /api/admin/shares|DELETE /api/admin/shares|POST /api/admin/shares/test
POST /api/admin/shares/reconnect|GET /api/admin/cache-stats|GET /api/admin/ftp-pool/status
PUT /api/admin/ftp-pool|PUT /api/admin/shares/{share_id}/ftp-pool
POST /api/admin/ftp-pool/reset-cap|POST /api/admin/ftp-pool/probe-cap
GET /api/admin/skip-short-coverage|GET /api/admin/mt32|GET /api/admin/renderers
POST /api/admin/ffmpeg/fetch|GET /api/admin/soundfonts|POST /api/admin/soundfonts/active
POST /api/admin/soundfonts/upload|DELETE /api/admin/soundfonts/{name}
POST /api/admin/soundfonts/download|GET /api/admin/disk-usage|POST /api/admin/cache/clear-art
POST /api/admin/cache/clear-waveforms|POST /api/admin/cache/clear-aggregations
POST /api/admin/cache/clear-lyrics|POST /api/admin/cache/clear-remote
GET /api/admin/cache/conversion|GET /api/admin/cache/conversion/stream
POST /api/admin/cache/clear-conversion|POST /api/admin/cache/clear-zip-extract
GET /api/admin/logs|GET /api/admin/hvsc/status|POST /api/admin/hvsc/download-now
POST /api/admin/hvsc/cleanup-orphans|POST /api/admin/hvsc/rescan-sids|GET /api/admin/settings
GET /api/admin/discogs|PUT /api/admin/discogs|POST /api/admin/discogs/test|GET /api/admin/igdb
PUT /api/admin/igdb|POST /api/admin/igdb/test|PUT /api/admin/settings
GET /api/admin/update|POST /api/admin/update/check|PUT /api/admin/update/settings
POST /api/admin/update/skip|GET /api/admin/update/preflight|POST /api/admin/update/upgrade
POST /api/admin/update/watchtower|POST /api/admin/update/players
GET /api/admin/flac-check/status|POST /api/admin/flac-check/start|POST /api/admin/flac-check/cancel
"""


# ── Subsonic: one entry per method (``/rest/<m>`` and ``/rest/<m>.view``) ──

def rsame(**params):
    return (LIB, P("rsame", **params))


def rabsent(admin=True, **params):
    return (LIB, P("rabsent", admin=admin, **params))


SUBSONIC: dict[str, tuple] = {
    "ping": (NONE, None), "getOpenSubsonicExtensions": (NONE, None),
    "getLicense": (NONE, None), "tokenInfo": (NONE, None),
    "getMusicFolders": rabsent(markers=("Other",)),
    "getIndexes": rabsent(), "getArtists": rabsent(),
    "getArtist": rsame(id="{artistId}"), "getAlbum": rsame(id="{albumId}"),
    "getSong": rsame(id=T), "getAlbumList2": rabsent(type="alphabeticalByName", size=500),
    "getAlbumList": rabsent(type="alphabeticalByName", size=500),
    "search2": rabsent(query=SECRET_WORD), "search3": rabsent(query=SECRET_WORD),
    "search": rabsent(any=SECRET_WORD, admin=False),
    "getRandomSongs": rabsent(size=500),
    "stream": rsame(id=T), "download": rsame(id=T),
    "getTranscodeDecision": rsame(mediaId=T, mediaType="song"),
    "getTranscodeStream": rsame(mediaId=T, mediaType="song"),
    "getCoverArt": rsame(id=T), "scrobble": rsame(id=T),
    "getPlaylists": (NONE, None),                # (names and counts — counted per account)
    "getPlaylist": covered("test_subsonic_playlists_and_bookmarks_hide_hidden_songs"),
    "createPlaylist": rsame(name="p", songId=T, strip=("id", "created", "changed")),
    "updatePlaylist": covered("test_subsonic_playlists_and_bookmarks_hide_hidden_songs"),
    "deletePlaylist": (NONE, None),
    "getUser": covered("test_subsonic_user_folders_name_the_targets_own"),
    "getStarred2": covered("test_subsonic_folders_lists_and_lookups"),
    "getStarred": covered("test_subsonic_folders_lists_and_lookups"),
    "getGenres": rabsent(), "getLyrics": rsame(artist="{artist}", title="{title}"),
    "getLyricsBySongId": rsame(id=T),
    "getSimilarSongs2": rsame(id="{artistId}"), "getSimilarSongs": rsame(id=T),
    "getSonicSimilarTracks": rsame(id=T),
    "findSonicPath": rsame(startSongId=T, endSongId="{shown}"),
    "jukeboxControl": covered("test_subsonic_jukebox_lists_only_visible_songs"),
    "getMusicDirectory": rsame(id="{parent}"),
    "getSongsByGenre": rabsent(genre=SECRET_GENRE),
    "star": rsame(id=T), "unstar": rsame(id=T), "setRating": rsame(id=T, rating=3),
    "getArtistInfo2": rsame(id="{artistId}"), "getArtistInfo": rsame(id="{artistId}"),
    "getAlbumInfo2": rsame(id="{albumId}"), "getAlbumInfo": rsame(id="{albumId}"),
    "getTopSongs": rabsent(artist=SECRET_ARTIST),
    "getPlayQueue": covered("test_the_saved_play_queue_skips_hidden_songs"),
    "savePlayQueue": rsame(id=T, current=T),
    "getScanStatus": covered("test_subsonic_scan_status_counts_what_the_account_sees"),
    "startScan": (ADMIN, None),
    "radioStream": (NONE, None), "getInternetRadioStations": (NONE, None),
    "createInternetRadioStation": (NONE, None), "updateInternetRadioStation": (NONE, None),
    "deleteInternetRadioStation": (NONE, None),     # (stations: the edit role)
    "getPlayQueueByIndex": covered("test_the_saved_play_queue_skips_hidden_songs"),
    "savePlayQueueByIndex": rsame(id=T, currentIndex=0),
    "getBookmarks": covered("test_subsonic_playlists_and_bookmarks_hide_hidden_songs"),
    "createBookmark": rsame(id=T, position=1000),
    "deleteBookmark": rsame(id=T),
    "reportPlayback": rsame(mediaId=T, mediaType="song", positionMs=0, state="playing"),
    "getNowPlaying": covered("test_subsonic_now_playing_of_others_is_skipped_not_dropped"),
    "getUsers": (ADMIN, None), "createUser": (ADMIN, None), "updateUser": (ADMIN, None),
    "deleteUser": (ADMIN, None), "changePassword": (NONE, None), "getAvatar": (NONE, None),
    "getPodcasts": (NONE, None), "getNewestPodcasts": (NONE, None), "getVideos": (NONE, None),
    "getChatMessages": (NONE, None), "refreshPodcasts": (NONE, None),
    "createPodcastChannel": (NONE, None), "deletePodcastChannel": (NONE, None),
    "deletePodcastEpisode": (NONE, None), "downloadPodcastEpisode": (NONE, None),
    "getPodcastEpisode": (NONE, None), "getVideoInfo": (NONE, None), "getCaptions": (NONE, None),
    "hls.m3u8": (NONE, None), "hls": (NONE, None), "addChatMessage": (NONE, None),
    "getShares": (NONE, None),                    # (the caller's own links)
    "createShare": rsame(id=T), "updateShare": (NONE, None), "deleteShare": (NONE, None),
}
SUBSONIC_OTHER = {"GET,POST /rest": (NONE, None),            # (an unknown method's error)
                  "GET,POST /rest/{rest:path}": (NONE, None),
                  "HEAD /rest": (NONE, None), "HEAD /rest/{rest:path}": (NONE, None)}
SUBSONIC_ADMIN_TEST = {"startScan": {}, "getUsers": {},
                       "createUser": {"username": "zz", "password": "Zz12345678!",
                                      "email": "z@example.invalid"},
                       "updateUser": {"username": "inn", "adminRole": "true"},
                       "deleteUser": {"username": "all"}}


def _routes() -> dict[str, object]:
    import soniqboom.main as main
    out: dict[str, object] = {}
    for r in main.app.routes:
        if type(r).__name__ == "_IncludedRouter":
            for c in r.effective_route_contexts():
                p = c.path or getattr(c.starlette_route, "path", "")
                ms = c.methods
                out[f"{','.join(sorted(ms)) if ms else 'WS'} {p}"] = c
        elif hasattr(r, "routes") and not hasattr(r, "endpoint"):
            out[f"MOUNT {r.path}"] = r
        else:
            ms = getattr(r, "methods", None)
            out[f"{','.join(sorted(ms)) if ms else 'WS'} {r.path}"] = r
    return out


def _table() -> dict[str, tuple]:
    t = dict(ROUTES)
    for line in ADMIN_ROUTES.strip().splitlines():
        for k in line.split("|"):
            t[k.strip()] = (ADMIN, None)
    t.update(SUBSONIC_OTHER)
    return t


_REST_RE = re.compile(r"^(?:[A-Z,]+) /rest/([A-Za-z0-9.]+?)(?:\.view)?$")


def _classify(key: str):
    t = _table()
    if key in t:
        return t[key]
    m = _REST_RE.match(key)
    if m and m.group(1) in SUBSONIC:
        return SUBSONIC[m.group(1)]
    return None


def test_every_route_is_classified():
    routes = _routes()
    assert len(routes) > 400
    missing = sorted(k for k in routes if _classify(k) is None)
    assert not missing, ("routes without a library-access classification — add each to "
                         "tests/test_library_access_routes.py: " + ", ".join(missing))
    # nor does the table name a route the app no longer has
    known = set(routes)
    off = _off_prefixes(routes)
    stale = [k for k in _table() if k not in known and k not in STUBS
             and k not in _OPTIONAL and not (off and k.split(" ", 1)[1].startswith(off))]
    names = {m.group(1) for k in routes if (m := _REST_RE.match(k))}
    if "/rest" not in off:
        stale += [f"/rest/{n}" for n in SUBSONIC if n not in names]
    assert not stale, stale
    # every "covered" names a test that exists
    for cls, probe in list(_table().values()) + list(SUBSONIC.values()):
        if probe is not None and probe.kind == "covered":
            assert callable(getattr(tla, probe.test, None)) or probe.test in globals(), probe.test


# ── Admin-only routes refuse other accounts ─────────────────────────────────

_DANGEROUS = {"POST /api/admin/restart", "POST /api/admin/update/upgrade",
              "POST /api/admin/update/watchtower", "POST /api/admin/import",
              "POST /api/admin/update/players",
              "POST /api/admin/ffmpeg/fetch", "POST /api/admin/soundfonts/download",
              "POST /api/admin/hvsc/download-now"}


def _admin_dep(route) -> bool:
    """The route's dependency tree holds an admin check."""
    dep = getattr(route, "dependant", None)
    stack = [dep] if dep is not None else []
    while stack:
        d = stack.pop()
        name = getattr(getattr(d, "call", None), "__name__", "") or ""
        if "admin" in name or name == "_require_token":
            return True
        stack.extend(getattr(d, "dependencies", []) or [])
    ep = getattr(route, "endpoint", None)
    if ep is not None:
        try:
            src = inspect.getsource(ep)
        except (OSError, TypeError):
            src = ""
        if re.search(r"require_admin|_require_admin|role != \"admin\"|role == \"admin\"", src):
            return True
    return False


def test_admin_only_routes_refuse_other_accounts(lib):
    routes = _routes()
    refused = []
    for key, (cls, _p) in sorted(_table().items()):
        if cls != ADMIN or key not in routes:
            continue
        r = routes[key]
        assert _admin_dep(r), f"{key}: no admin check found"
        method, path = key.split(" ", 1)
        if key in _DANGEROUS:
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        got = getattr(lib.as_("inn"), method.split(",")[0].lower())(url)
        assert got.status_code in (401, 403), (key, got.status_code, got.text[:200])
        refused.append(key)
    assert len(refused) > 90
    for m, params in SUBSONIC_ADMIN_TEST.items():
        got = lib.rest("res", m, **params)
        # (50: not an admin; 42: account changes refuse an API key outright)
        assert got["status"] == "failed" and got["error"]["code"] in (42, 50), (m, got)
    lib.c.cookies.clear()
    got = lib.c.get("/rest/createUser", params={
        "u": "res", "p": tla.PW, "f": "json", "v": "1.16.1", "c": "t",
        **SUBSONIC_ADMIN_TEST["createUser"]}).json()["subsonic-response"]
    assert got["status"] == "failed" and got["error"]["code"] == 50, got


# ── The probes ──────────────────────────────────────────────────────────────

def test_search_names_leaves_out_an_album_the_account_cannot_see(lib):
    """The search's Albums rows: "Hidden Harbour" (Other's) for the admin, not
    for ``res`` — who still finds the albums it can see."""
    got = {who: lib.as_(who).get("/api/search/names", params={"q": q}).json()
           for who, q in (("adm", "hidden harb"), ("res", "hidden harb"))}
    assert [a["album"] for a in got["adm"]["albums"]] == [SECRET_ALBUM]
    assert got["res"] == {"artists": [], "albums": []}
    mine = lib.as_("res").get("/api/search/names", params={"q": "album"}).json()["albums"]
    assert mine and {a["album"] for a in mine} <= {"Album 0", "Album 1"}
    assert not any(SECRET_ALBUM in str(a) or SECRET_ARTIST in str(a) for a in mine)


def _markers(L, extra=()) -> list[str]:
    return [*L.ids["other"], *L.ids["cat"], SECRET_WORD.title(), SECRET_ARTIST, SECRET_ALBUM,
            SECRET_GENRE, L.other, CAT_WORD.title(), "Cat Artist", "cat.invalid",
            tla.SECRET_GAME, tla.SECRET_CREW, tla.SECRET_PARTY, *extra]


def _norm(text: str, value: str, strip=()) -> str:
    t = text.replace(value, "X")
    for k in strip:
        t = re.sub(rf'"{k}":\s*("[^"]*"|[0-9.]+|null)', f'"{k}":"_"', t)
    return t


def _fill(obj, mapping):
    if isinstance(obj, str):
        for k, v in mapping.items():
            obj = obj.replace("{" + k + "}", v)
        return obj
    if isinstance(obj, list):
        return [_fill(x, mapping) for x in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, mapping) for k, v in obj.items()}
    return obj


def _call(L, who, probe, value):
    m = {"tid": value, "pid": getattr(L, "pid", ""), "own": getattr(L, "own", "")}
    if "{fresh}" in probe.url:
        # (a mutation: each call on a playlist of its own, made the same way)
        r = L.as_(who).post("/api/playlists", json={"name": "Fresh",
                                                   "track_ids": [L.ids["music"][0]]})
        m["fresh"] = L.fresh = r.json()["id"]
    url = _fill(probe.url, m)
    kw = {k: v for k, v in probe.kw.items()
          if k not in ("strip", "hidden_value", "missing_value", "params_fn", "markers")}
    kw = _fill(kw, m)
    if "params_fn" in probe.kw:
        kw["params"] = {**kw.get("params", {}), **probe.kw["params_fn"](L)}
    return getattr(L.as_(who), probe.method.lower())(url, **kw)


def _api_probes():
    for key, (cls, probe) in sorted(ROUTES.items()):
        if cls == LIB and probe is not None and probe.kind in ("same", "absent"):
            yield pytest.param(key, probe, id=key)


@pytest.mark.parametrize("key,probe", list(_api_probes()))
def test_a_library_route_shows_the_restricted_account_nothing_hidden(lib, key, probe):
    if key not in _routes():
        pytest.skip(f"{key}: its service is off in this run's conf (a 404 stub instead)")
    L = lib
    if probe.setup is not None:
        probe.setup(L)
    if probe.kind == "same":
        hv = probe.kw.get("hidden_value")
        hidden = hv(L) if hv else L.ids["other"][0]
        missing = probe.kw.get("missing_value") or MISSING
        strip = probe.kw.get("strip", ())
        a = _call(L, "res", probe, hidden)
        fa = getattr(L, "fresh", None)
        b = _call(L, "res", probe, missing)
        fb = getattr(L, "fresh", None)
        assert a.status_code == b.status_code, (key, a.status_code, a.text[:300],
                                                b.status_code, b.text[:300])
        ta, tb = _norm(a.text, hidden, strip), _norm(b.text, missing, strip)
        if fa and fb:
            ta, tb = ta.replace(fa, "P"), tb.replace(fb, "P")
        assert ta == tb, (key, ta[:400], tb[:400])
        for mk in _markers(L):
            if mk not in hidden:                # (the probe's own input, echoed)
                assert mk not in a.text, (key, mk)
        if probe.admin:
            c = _call(L, "adm", probe, hidden)
            assert (c.status_code, _norm(c.text, hidden, strip)) != (a.status_code, ta), \
                (key, "the admin's answer is the same — the probe shows nothing")
    else:
        a = _call(L, "res", probe, "")
        assert a.status_code == 200, (key, a.status_code, a.text[:300])
        marks = _markers(L, probe.kw.get("markers", ()))
        leaked = [mk for mk in marks if mk in a.text]
        assert not leaked, (key, leaked[:3], a.text[:400])
        if probe.admin:
            c = _call(L, "adm", probe, "")
            assert any(mk in c.text for mk in marks), (key, "the admin sees no marker",
                                                        c.text[:300])


def _subsonic_ids(L) -> dict:
    hit = L.rest("adm", "search3", query=SECRET_WORD)["searchResult3"]["song"][0]
    shown = L.rest("adm", "search3", query="Song")["searchResult3"]["song"][0]
    return {"artistId": hit["artistId"], "albumId": hit["albumId"],
            "parent": hit.get("parent") or "", "artist": SECRET_ARTIST,
            "title": hit["title"], "shown": shown["id"]}


def _sub_probes():
    for name, (cls, probe) in sorted(SUBSONIC.items()):
        if cls == LIB and probe is not None and probe.kind in ("rsame", "rabsent"):
            yield pytest.param(name, probe, id=name)


def _rest_raw(L, who, method, params):
    L.c.cookies.clear()
    q = {"apiKey": L.keys[who], "f": "json", "v": "1.16.1", "c": "test", **params}
    return L.c.get(f"/rest/{method}", params=q)


@pytest.mark.parametrize("name,probe", list(_sub_probes()))
def test_a_subsonic_method_shows_the_restricted_account_nothing_hidden(lib, name, probe):
    if "/rest" in _off_prefixes(_routes()):
        pytest.skip("Subsonic is off in this run's conf (a 404 stub instead)")
    L = lib
    ids = _subsonic_ids(L)
    hidden_map = {"tid": L.ids["other"][0], **ids}
    if probe.kind == "rsame":
        missing_map = {"tid": MISSING, "artistId": "ar:nobody-atall", "albumId": "al:nothing-here",
                       "parent": "dir:0123456789abcdef", "artist": "Nobody Atall",
                       "title": "No Such Song", "shown": ids["shown"]}
        params = {k: v for k, v in probe.kw.items() if k != "strip"}
        a = _rest_raw(L, "res", name, _fill(params, hidden_map))
        b = _rest_raw(L, "res", name, _fill(params, missing_map))
        assert a.status_code == b.status_code, (name, a.text[:300], b.text[:300])
        ta, tb = a.content, b.content
        for k in ("tid", "artistId", "albumId", "parent", "artist", "title"):
            ta = ta.replace(hidden_map[k].encode(), b"X")
            tb = tb.replace(missing_map[k].encode(), b"X")
        for k in probe.kw.get("strip", ()):
            ta = re.sub(rb'"' + k.encode() + rb'":"[^"]*"', b'"_":"_"', ta)
            tb = re.sub(rb'"' + k.encode() + rb'":"[^"]*"', b'"_":"_"', tb)
        assert ta == tb, (name, ta[:400], tb[:400])
        for mk in _markers(L):
            echoed = any(mk in v for v in hidden_map.values())     # (its own input)
            assert echoed or mk.encode() not in a.content, (name, mk)
    else:
        params = {k: v for k, v in probe.kw.items() if k != "markers"}
        a = _rest_raw(L, "res", name, params)
        body = a.json()["subsonic-response"]
        assert body["status"] == "ok", (name, body)
        marks = _markers(L, probe.kw.get("markers", ()))
        leaked = [mk for mk in marks if mk in a.text]
        assert not leaked, (name, leaked[:3], a.text[:400])
        if probe.admin:
            c = _rest_raw(L, "adm", name, params)
            assert any(mk in c.text for mk in marks), (name, "the admin sees no marker",
                                                        c.text[:300])
