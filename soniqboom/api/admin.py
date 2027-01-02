# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Admin API — admin-session auth, folder management, reindex, stats, export/import, soundfonts."""
from __future__ import annotations

import asyncio
import gzip
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiofiles
import httpx
from fastapi import APIRouter, Cookie, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from soniqboom.config import settings, get_data_dir
from soniqboom.core import forksafe
from soniqboom.core.data import (
    delete_scan_dir,
    delete_tracks_by_scan_root,
    rebuild_indexes,
    list_scan_dirs,
    scan_dir_key,
    upsert_scan_dir,
)
from soniqboom.core import folder_album as _folder_album
from soniqboom.core import online_cover
from soniqboom.core.filesource import is_remote_path
from soniqboom.core.scanner import get_progress, start_scan
from soniqboom.core.store import get_store

_BG_TASKS: set = set()     # strong refs to fire-and-forget tasks

router = APIRouter(prefix="/admin", tags=["admin"])

# Strong refs for fire-and-forget scan tasks.  asyncio holds only a WEAK
# reference to tasks from create_task; without this set a running scan
# task could be garbage-collected mid-flight, and an unhandled exception
# surfaced only at GC time as "Task exception was never retrieved" —
# hours after the fact (observed with the 2026-07-02 BrokenProcessPool).
_bg_scan_tasks: set[asyncio.Task] = set()


def _spawn_scan_task(coro, label: str) -> asyncio.Task:
    task = asyncio.create_task(coro, name=label)
    _bg_scan_tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        _bg_scan_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            log.error("Background scan task %s died: %r", label, exc)

    task.add_done_callback(_done)
    return task


log = logging.getLogger(__name__)


def _flag(v) -> bool:
    """A settings switch sent as JSON: a boolean, a number, or the text
    "true" / "false" / "on" / "off" / "yes" / "no" / "1" / "0" (``bool("false")``
    would be True)."""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "on", "yes")
    return bool(v)

# ── Admin authentication ──────────────────────────────────────────────────────
# Admin access requires a signed-in user with role 'admin' (session cookie
# ``sb_session``).  That is the ONLY path.  The legacy OS-credential (dscl)
# login, the static ``SONIQBOOM_ADMIN_TOKEN``, the in-memory token store, and
# the ``/auth/skip`` toggle were all removed — user accounts (bootstrapped by
# ``soniqboom-setadm``) fully supersede them, and a standing non-session
# credential is a needless liability.


def _require_token(sb_session: str = Cookie(default=None)) -> str:
    """Authorise an admin request — requires a signed-in user with
    ``role == 'admin'`` (session cookie ``sb_session``).

    No exception before the first administrator exists: then every call is
    401 "SoniqBoom isn't set up yet" (the first admin is made with the setup
    code, ``POST /api/auth/setup``, or ``soniqboom-setadm``).

    A valid session of a NON-admin user gets 403, not 401: the web client
    treats any ``/api`` 401 as an expired session and shows the sign-in
    overlay, which would sign-out-loop an edit/readonly user opening
    Settings.  401 stays for a missing or invalid session.
    """
    # Imported lazily — admin.py is loaded before users.py runs in some boot
    # orders, and ``init_user_store`` has to have run first.
    try:
        from soniqboom.core.users import get_user_store
        store = get_user_store()
    except Exception:
        # (user store not initialised yet: very early boot — nothing is open)
        raise HTTPException(503, "SoniqBoom is starting — try again in a moment.")
    if sb_session:
        user = store.lookup_session(sb_session)
        if user:
            if user.role == "admin":
                return f"user:{user.id}"
            raise HTTPException(403, "Admin role required.")
    if not store.has_any_admin():
        from soniqboom.core.setup_code import NOT_SET_UP
        raise HTTPException(401, NOT_SET_UP)
    raise HTTPException(401, "Sign in as an admin user.")


def _require_admin_session(sb_session: str = Cookie(default=None)) -> str:
    """A signed-in admin only (``_require_token``, which has no first-run
    exception any more).  Kept by name for what must never be open to an
    anonymous caller: listing the server's folders (``/dirs/browse``),
    reading the server log (it holds the first-run setup code,
    ``core/setup_code``)."""
    return _require_token(sb_session)


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/stats")
async def admin_stats(_tok: str = Depends(_require_token)):
    """Return library + index health stats.

    The ``index_*`` fields come from the last REAL integrity check (boot
    rebuild, background sweep, an /admin/reindex, or an explicit
    /admin/verify-indexes) — see core/index_health.  They are NOT recomputed
    per request (a full verify is O(library)); the background sweep keeps them
    fresh.  ``index_ok`` was previously a hardcoded ``True`` that could never
    reflect drift — it is now real.
    """
    from soniqboom.core import index_health
    dirs = await list_scan_dirs()
    store = get_store()
    count = store.track_count()
    health = index_health.snapshot()
    return {
        "track_count": count,
        "dir_count": len(dirs),
        "index_ok": health["index_ok"],
        "index_docs": count,  # retained for backward-compat (== track_count)
        "index_checked_at": health["checked_at"],
        "index_check_kind": health["last_check_kind"],
        "index_drift_detected_total": health["drift_detected_total"],
        "index_auto_heal_total": health["auto_heal_total"],
        "index_mismatches": health["last_mismatches"],
    }


@router.get("/scene/status")
async def admin_scene_status(_tok: str = Depends(_require_token)):
    """Modland scene-metadata enrichment state (index rows, last apply)."""
    from soniqboom.core import scene_metadata
    return scene_metadata.status()


@router.post("/scene/refresh-index")
async def admin_scene_refresh(_tok: str = Depends(_require_token)):
    """Download Modland's nightly allmods_md5 index (~21 MB) and rebuild the
    local sqlite join table.  Runs in an executor; returns the new status.
    A successful rebuild re-applies the index to the library in the
    background (a new index can add, change or drop matches)."""
    import asyncio as _asyncio
    from soniqboom.core import scene_metadata
    st = await _asyncio.get_running_loop().run_in_executor(
        None, scene_metadata.refresh_index)
    if not st.get("error") and scene_metadata.has_index():
        from soniqboom.core import scanner
        scanner._spawn_scene_autoapply()
        _spawn_catalogue_refill()
    return st


def _spawn_catalogue_refill() -> None:
    """The Modland catalogue's unplayed tunes take their checksums, tune
    counts and lengths from a new checksum list / song database / HVSC
    (``modland_catalog.refill_unplayed``)."""
    try:
        from soniqboom.core import modland_catalog
        if modland_catalog.enabled():
            _t = asyncio.create_task(modland_catalog._refill_quietly(),
                                     name="modland-catalog.refill")
            _BG_TASKS.add(_t)
            _t.add_done_callback(_BG_TASKS.discard)
    except Exception:                                   # noqa: BLE001
        log.debug("catalogue tune-count refill not started", exc_info=True)


@router.post("/scene/apply")
async def admin_scene_apply(_tok: str = Depends(_require_token)):
    """Join every scanned module's ``file_md5`` against the Modland index
    (exact-MD5 matches only) and apply what the match implies: store the
    ``scene_path``; fill an empty artist with the Modland credit or correct a
    legacy mis-credit; set the game album (``album_source`` "modland", or
    "modland-filename" for the gated ``<game>-<part>`` file-name guess) or
    withdraw one that no longer derives; drop the ``scene_path`` and Modland
    album of a track whose md5 left the index.  A tag album and any field the
    user edited are never touched.  The sqlite join runs in an executor; the
    store writes are compare-and-set on the loop thread.  The same pass also
    runs automatically after scans once an index has been downloaded."""
    from soniqboom.core import scene_metadata
    return await scene_metadata.apply_to_library()


# ── External sources: the Modland catalogue (core/modland_catalog.py) ──────────

@router.get("/catalog/modland")
async def admin_modland_catalog_status(_tok: str = Depends(_require_token)):
    """The Modland catalogue's state: on/off, scope, Subsonic visibility, the
    index (date, rows), the tune count, the running job and its progress, the
    last error, and how many files plays have fetched from Modland."""
    from soniqboom.core import modland_catalog
    return modland_catalog.status()


@router.post("/catalog/modland")
async def admin_modland_catalog_set(body: dict, _tok: str = Depends(_require_token)):
    """Change the Modland catalogue's settings.  ``enabled`` switches it on
    (download the index when needed, build the catalogue in the background)
    or off (remove its tunes and root — ratings, plays, stars and playlist
    entries stay for when it comes back); ``scope`` (``standard`` /
    ``all``) re-applies the index; ``subsonic`` shows / hides the catalogue
    to Subsonic and DLNA clients; ``interval`` (``daily`` / ``weekly`` /
    ``biweekly`` / ``monthly``) sets how often the index is refreshed — the
    schedule follows at once; ``tune_details`` (``intent`` / ``lists``) sets
    when tunes not played yet are read for their details.  Returns the
    status at once; a background
    job's progress is in ``GET /admin/catalog/modland``."""
    from soniqboom.core import modland_catalog as mc
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object expected")
    if "interval" in body and (not isinstance(body["interval"], str)
                               or body["interval"] not in mc.INTERVALS):
        raise HTTPException(400, f"interval must be one of {list(mc.INTERVALS)}")
    if "interval" in body:
        mc.set_interval(body["interval"])
    if "tune_details" in body:
        if body["tune_details"] not in mc.TUNE_DETAILS:
            raise HTTPException(400, f"tune_details must be one of {list(mc.TUNE_DETAILS)}")
        mc.set_tune_details(body["tune_details"])
    if "subsonic" in body:
        mc.set_subsonic(_flag(body["subsonic"]))
    scope = body.get("scope")
    if scope is not None and scope not in mc.SCOPES:
        raise HTTPException(400, f"scope must be one of {list(mc.SCOPES)}")
    if "enabled" in body:
        want = _flag(body["enabled"])
        if want and mc.conflicting_share():
            raise HTTPException(409, f"Modland's /pub/modules is already added as the "
                                     f"network share \"{mc.conflicting_share()}\" — "
                                     f"remove that share first.")
        if scope is not None and (want != mc.enabled() or not want):
            get_store().set_config(mc.CONFIG_SCOPE, scope)       # the build takes it
            scope = None
        if not want and (mc.enabled() or mc.busy() or mc.status().get("tunes")):
            mc.start_disable()                  # cancels a build still running
        elif want and (not mc.enabled() or mc.status().get("state") == "error"):
            if mc.busy():
                raise HTTPException(409, "The Modland catalogue is busy — try again when "
                                         "the current step has finished.")
            mc.start_job(mc.enable)
    if scope is not None:
        if mc.busy():
            raise HTTPException(409, "The Modland catalogue is busy — try again when "
                                     "the current step has finished.")
        if mc.enabled():
            mc.start_job(mc.set_scope, scope)
        else:
            get_store().set_config(mc.CONFIG_SCOPE, scope)
    await asyncio.sleep(0)
    return mc.status()


@router.post("/catalog/modland/refresh")
async def admin_modland_catalog_refresh(_tok: str = Depends(_require_token)):
    """Update Modland's index now — from its changelogs, or the full index
    when they can't do it — and apply the changes (added, removed, moved and
    resized files) in the background.  A failed or implausible download keeps
    the current catalogue."""
    from soniqboom.core import modland_catalog as mc
    if not mc.enabled():
        raise HTTPException(409, "The Modland catalogue is off.")
    if not mc.start_job(mc.refresh, manual=True):
        raise HTTPException(409, "The Modland catalogue is busy — try again when "
                                 "the current step has finished.")
    await asyncio.sleep(0)
    return mc.status()


# ── Online collections (core/online_catalog.py: HVSC on 6581.nl …) ─────────────

def _online(key: str):
    from soniqboom.core import online_catalog
    cat = online_catalog.get(key)
    if cat is None:
        raise HTTPException(404, f"No online collection {key!r}")
    return cat


@router.get("/catalog/online")
async def admin_online_catalogs(_tok: str = Depends(_require_token)):
    """Every online collection's state (on/off, index, tune count, the running
    job and its progress, options), in display order."""
    from soniqboom.core import online_catalog
    return {"collections": [c.status() for c in online_catalog.all_catalogues()]}


@router.post("/catalog/online/{key}")
async def admin_online_catalog_set(key: str, body: dict, _tok: str = Depends(_require_token)):
    """Change an online collection's settings.  ``enabled`` switches it on
    (download the index, list its tunes in the background) or off (remove
    them — ratings, plays, stars and playlist entries stay for when it comes
    back); ``subsonic`` shows / hides its tunes to Subsonic and DLNA clients;
    ``interval`` (``daily`` / ``weekly`` / ``biweekly`` / ``monthly``) sets how
    often its index is refreshed; ``options`` (``{name: bool}``) sets its own
    switches.  Returns the status at once; a background job's progress is in
    ``GET /admin/catalog/online``."""
    from soniqboom.core import online_catalog
    cat = _online(key)
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object expected")
    if "interval" in body:
        if body["interval"] not in online_catalog.INTERVALS:
            raise HTTPException(400, f"interval must be one of {list(online_catalog.INTERVALS)}")
        cat.set_interval(body["interval"])
    if "subsonic" in body:
        cat.set_subsonic(_flag(body["subsonic"]))
    opts = body.get("options")
    if opts is not None:
        if not isinstance(opts, dict):
            raise HTTPException(400, "options must be an object")
        for name, value in opts.items():
            try:
                cat.set_option(name, _flag(value))
            except ValueError as exc:
                raise HTTPException(400, str(exc))
    if "enabled" in body:
        want = _flag(body["enabled"])
        if not want and (cat.enabled() or cat.busy() or cat.tune_count()):
            cat.start_disable()
        elif want and (not cat.enabled() or cat.status().get("state") == "error"):
            if cat.busy():
                raise HTTPException(409, f"{cat.label} is busy — try again when the current "
                                         f"step has finished.")
            cat.start_job(cat.enable)
    await asyncio.sleep(0)
    return cat.status()


@router.post("/catalog/online/{key}/refresh")
async def admin_online_catalog_refresh(key: str, _tok: str = Depends(_require_token)):
    """Download the collection's index now and apply the changes in the
    background.  A failed or implausible download keeps the current tunes."""
    cat = _online(key)
    if not cat.enabled():
        raise HTTPException(409, f"{cat.label} is off.")
    if not cat.start_job(cat.refresh, manual=True):
        raise HTTPException(409, f"{cat.label} is busy — try again when the current step "
                                 f"has finished.")
    await asyncio.sleep(0)
    return cat.status()


@router.get("/demozoo/status")
async def admin_demozoo_status(_tok: str = Depends(_require_token)):
    """Demozoo scene-group enrichment state (index name→group rows, last apply).
    Off the event loop (it opens the index; Settings polls it during a build)."""
    from soniqboom.core import demozoo
    return await asyncio.to_thread(demozoo.status)


@router.post("/demozoo/refresh-index")
async def admin_demozoo_refresh(_tok: str = Depends(_require_token)):
    """Download Demozoo's nightly SQL dump (~200 MB) and rebuild the local
    name→scene-group sqlite index (unambiguous matches only).  Runs in an
    executor; returns the new status."""
    import asyncio as _asyncio
    from soniqboom.core import demozoo
    return await _asyncio.get_running_loop().run_in_executor(
        None, demozoo.refresh_index)


@router.post("/demozoo/apply")
async def admin_demozoo_apply(_tok: str = Depends(_require_token)):
    """Match every retro track's composer (``artist``) against the Demozoo
    index and fill in ``scene_group`` (real-name + handle, confidence-gated —
    ambiguous names are skipped).  Join in an executor; store WRITE on the loop.
    Re-enables post-scan auto-apply (an explicit Apply opts back in)."""
    from soniqboom.core import demozoo
    demozoo.set_auto_apply(True)
    return await demozoo.apply_to_library(force=True)


@router.post("/demozoo/reset")
async def admin_demozoo_reset(_tok: str = Depends(_require_token)):
    """Withdraw the Demozoo scene enrichment — the release-year backfill,
    ``scene_group``, and auto-filled ``composer`` — undoing ``/demozoo/apply``.
    The user's own hand-edits are preserved.  Scoped to the Demozoo layer: the
    separate Modland artist/``scene_path`` fill (``/scene/apply``) is left in
    place.  Turns OFF post-scan auto-apply so the reset HOLDS across scans (the
    Apply button, or the auto-apply toggle, turns it back on).  Collect in an
    executor, store WRITE on the loop."""
    from soniqboom.core import demozoo
    demozoo.set_auto_apply(False)
    return await demozoo.reset_to_file_state()


@router.post("/demozoo/auto-apply")
async def admin_demozoo_auto_apply(body: dict, _tok: str = Depends(_require_token)):
    """Enable/disable re-running the Demozoo apply automatically after a library
    scan.  ``{"enabled": bool}``.  Returns the updated status."""
    from soniqboom.core import demozoo
    raw = body.get("enabled", True)
    # Coerce safely: a JSON string like "false"/"0" is truthy under bool(), so
    # interpret non-bool inputs explicitly rather than silently enabling.
    enabled = raw if isinstance(raw, bool) else \
        str(raw).strip().lower() in ("true", "1", "yes", "on")
    demozoo.set_auto_apply(enabled)
    return await asyncio.to_thread(demozoo.status)


@router.get("/songdb/status")
async def admin_songdb_status(_tok: str = Depends(_require_token)):
    """UADE song-database enrichment state (index rows, last apply / reset,
    auto-apply)."""
    from soniqboom.core import songdb
    return songdb.status()


@router.post("/songdb/refresh-index")
async def admin_songdb_refresh(_tok: str = Depends(_require_token)):
    """Download the audacious-uade-tools song database (metadata + song
    lengths, ~27 MB) and rebuild the local sqlite index.  Runs in an executor;
    a failed or implausible download keeps the current index.  A successful
    rebuild re-applies it in the background while auto-apply is on."""
    import asyncio as _asyncio
    from soniqboom.core import songdb
    st = await _asyncio.get_running_loop().run_in_executor(None, songdb.refresh_index)
    if not st.get("error") and songdb.has_index() and songdb.auto_apply_enabled():
        from soniqboom.core import scanner
        scanner._spawn_scene_autoapply()
    if not st.get("error") and songdb.has_index():
        _spawn_catalogue_refill()
    return st


@router.post("/songdb/apply")
async def admin_songdb_apply(_tok: str = Depends(_require_token)):
    """Join every module's ``file_md5`` against the song database (exact
    matches only) and fill what is empty: artist, label, album (``album_source``
    "songdb", also over a guessed album), year (``year_source`` "songdb") and
    an unknown length.  Fields the user edited are never touched.  Turns
    post-scan auto-apply back on."""
    from soniqboom.core import songdb
    songdb.set_auto_apply(True)
    return await songdb.apply_to_library(force=True)


@router.post("/songdb/reset")
async def admin_songdb_reset(_tok: str = Depends(_require_token)):
    """Withdraw every artist, label, album and year the song database filled
    (lengths stay).  Turns post-scan auto-apply OFF so the reset holds across
    scans."""
    from soniqboom.core import songdb
    songdb.set_auto_apply(False)
    return await songdb.reset_to_file_state()


@router.get("/game-titles/status")
async def admin_game_titles_status(_tok: str = Depends(_require_token)):
    """The game-title lists a retro track's archive name is matched against
    (bundled and downloaded, with their title counts), a download in progress
    and the last pass."""
    import asyncio as _asyncio
    from soniqboom.core import game_titles
    return await _asyncio.to_thread(game_titles.status)


@router.post("/game-titles/download/{source}")
async def admin_game_titles_download(source: str, local: bool = False,
                                     _tok: str = Depends(_require_token)):
    """Download a title list on request — ``tosec`` (home computers, a ~100 MB
    DAT pack) or ``redump`` (disc consoles, ~10 MB) — in the background; the
    status reports its progress, and the archive pass runs again when it is
    in.  The downloaded files are kept and reused; ``?local=true`` builds the
    list from them alone, without the network."""
    from soniqboom.core import game_titles
    if source not in game_titles.DOWNLOAD_SOURCES:
        raise HTTPException(404, "Unknown list")
    return game_titles.start_download(source, local=bool(local))


@router.post("/game-titles/download/{source}/stop")
async def admin_game_titles_stop(source: str, _tok: str = Depends(_require_token)):
    """Stop a running title-list download (the files it finished stay kept;
    a Redump download continues from there next time)."""
    import asyncio as _asyncio
    from soniqboom.core import game_titles
    if source not in game_titles.DOWNLOAD_SOURCES:
        raise HTTPException(404, "Unknown list")
    await _asyncio.to_thread(game_titles.cancel_download, source, "you")
    return await _asyncio.to_thread(game_titles.status)


@router.delete("/game-titles/download/{source}")
async def admin_game_titles_remove(source: str, _tok: str = Depends(_require_token)):
    """Delete a downloaded title list; the archive pass runs again."""
    import asyncio as _asyncio
    from soniqboom.core import game_titles
    if source not in game_titles.DOWNLOAD_SOURCES:
        raise HTTPException(404, "Unknown list")
    try:
        game_titles.remove_download(source)
    except game_titles.DownloadRunning:
        raise HTTPException(409, "The list is being downloaded — remove it when that has finished.")
    return await _asyncio.to_thread(game_titles.status)


@router.delete("/game-titles/files/{source}")
async def admin_game_titles_delete_files(source: str, _tok: str = Depends(_require_token)):
    """Delete a title list's kept downloaded files (the list stays); the
    next download fetches them again."""
    import asyncio as _asyncio
    from soniqboom.core import game_titles
    if source not in game_titles.DOWNLOAD_SOURCES:
        raise HTTPException(404, "Unknown list")
    try:
        await _asyncio.to_thread(game_titles.delete_files, source)
    except game_titles.DownloadRunning:
        raise HTTPException(409, "The list is being downloaded — delete its files when that has finished.")
    return await _asyncio.to_thread(game_titles.status)


@router.post("/songdb/auto-apply")
async def admin_songdb_auto_apply(body: dict, _tok: str = Depends(_require_token)):
    """Enable/disable re-running the song-database apply after each library
    scan.  ``{"enabled": bool}``.  Returns the updated status."""
    from soniqboom.core import songdb
    raw = body.get("enabled", True)
    enabled = raw if isinstance(raw, bool) else \
        str(raw).strip().lower() in ("true", "1", "yes", "on")
    songdb.set_auto_apply(enabled)
    return songdb.status()


@router.post("/verify-indexes")
async def admin_verify_indexes(_tok: str = Depends(_require_token)):
    """Run a full index-integrity check NOW and return the drift report.

    Authoritative deep check: rebuilds a shadow from ``_tracks`` and diffs every
    derived index against the live one.  Synchronous and O(library) — it briefly
    pauses the event loop on a large library, so it is an explicit operator
    action, not something to poll.  Does NOT heal; use POST /admin/reindex to
    rebuild.  Updates the cached health that GET /admin/stats reports.
    """
    from soniqboom.core import index_health
    store = get_store()
    report = store.verify_indexes()
    index_health.record(report, kind="manual", healed=False)
    return report


@router.get("/dirs")
async def admin_list_dirs(_tok: str = Depends(_require_token)):
    dirs = await list_scan_dirs()
    # A share whose server refused its sign-in is not retried automatically
    # for ``auth_retry_in_s`` (Reconnect tries at once): say so on its row.
    try:
        from soniqboom.config import load_local_conf
        from soniqboom.core.filesource import share_auth_key, share_retry_wait
        shares = load_local_conf().get("network_shares", {})
        for d in dirs:
            share = shares.get(d.get("network_share_id") or "")
            if share:
                retry_in = share_retry_wait(share_auth_key(share))
                d["auth_refused"] = retry_in > 0
                d["auth_retry_in_s"] = int(retry_in)
    except Exception:                                   # noqa: BLE001
        log.debug("share sign-in status for /admin/dirs failed", exc_info=True)
    # How a local folder is kept up to date (watched, or rescanned on a timer
    # while the folder watcher can't watch it).
    try:
        from soniqboom.core import watcher
        from soniqboom.core.filesource import is_remote_path
        for d in dirs:
            if d.get("catalogue") or is_remote_path(d.get("path") or ""):
                continue
            st = watcher.root_status(d.get("path") or "")
            if st is not None:
                d["watch"] = st
    except Exception:                                   # noqa: BLE001
        log.debug("watch status for /admin/dirs failed", exc_info=True)
    from soniqboom.core import hostenv, removals
    out = {"dirs": dirs, "removing": removals.status()}
    if hostenv.is_wsl():
        out["windows_paths"] = True             # (Browse… takes C:\… too — admin.js)
    suggest = await _docker_music_suggestion(dirs)
    if suggest:
        out["suggest"] = suggest
    else:
        suggest = await _windows_music_suggestion(dirs)
        if suggest:
            out["suggest"] = suggest
            out["suggest_kind"] = "windows"     # (no key: the container's /music)
    return out


# The folder a Docker deployment mounts the music at (docker-compose.yml,
# DEPLOY.md): offered as "Add /music" while no folder of one's own is added.
_DOCKER_MUSIC_DIR = "/music"


async def _docker_music_suggestion(dirs: list) -> "str | None":
    """``/music`` when this server runs in a container, no folder of one's
    own (an online collection does not count) is added yet, and ``/music``
    is a folder with something in it; else None."""
    from soniqboom.core.update_check import install_type
    if not install_type().startswith("docker"):
        return None
    if any(not d.get("catalogue") for d in dirs):
        return None

    def _has_entries() -> bool:
        try:
            with os.scandir(_DOCKER_MUSIC_DIR) as it:
                return next(it, None) is not None
        except OSError:
            return False
    return _DOCKER_MUSIC_DIR if await asyncio.to_thread(_has_entries) else None


async def _windows_music_suggestion(dirs: list) -> "str | None":
    """On a server the Windows installer manages (``hostenv.managed``): the
    Windows user's Music folder (``hostenv.windows_music_dir``) when no
    folder of one's own is added yet and it has something in it; else None."""
    from soniqboom.core import hostenv
    if not hostenv.managed():
        return None
    if any(not d.get("catalogue") for d in dirs):
        return None

    def _pick() -> "str | None":
        p = hostenv.windows_music_dir()
        if not p:
            return None
        try:
            with os.scandir(p) as it:
                return p if next(it, None) is not None else None
        except OSError:
            return None
    return await asyncio.to_thread(_pick)


def _typed_folder(raw: str) -> str:
    """A folder as typed into "Add folder", "Browse…" or a scan request, as
    this server names it (``hostenv.typed_folder``): under WSL ``C:\\Music``
    is ``/mnt/c/Music``, and a network path is refused (400).  Elsewhere
    ``raw`` unchanged."""
    from soniqboom.core import hostenv
    try:
        return hostenv.typed_folder(raw)
    except hostenv.NetworkPathError:
        raise HTTPException(400, "That is a network path. Add it as a network share instead.")


# Folder browser of "Add folder" (``GET /dirs/browse``): at most this many
# folders per answer, and this many entries read from one directory.
_BROWSE_MAX_DIRS = 500
_BROWSE_MAX_SCAN = 20_000
_BROWSE_TIMEOUT_SEC = 10.0
# Listings at most in progress at once: a listing that timed out keeps its
# thread (and its slot) until the filesystem answers, so a stalled mount can
# tie up two threads, never more; a third request gets 503 at once.
_BROWSE_SLOTS = threading.BoundedSemaphore(2)


def _utf8_ok(s: str) -> bool:
    """``s`` (a name from the filesystem) can go into a JSON answer: a name
    that isn't valid UTF-8 on disk comes back with surrogate escapes."""
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _browse_listing(raw: str) -> dict:
    """The sub-folders of ``raw`` (``_browse_dirs``): an absolute path,
    ``~`` expanded, then resolved (``realpath`` — symlinks and ``..`` are
    followed, the answer names the real folder).  Hidden entries (a leading
    dot) are left out.  An entry is a folder by its directory entry type —
    no ``stat`` of it, so a stalled network mount among the entries is never
    touched; a symlink is listed (``link``) without being followed until it
    is opened.  A folder whose name isn't valid UTF-8 can't be shown: it is
    left out and counted (``unreadable``)."""
    raw = (raw or "").strip()
    if not raw:
        raw = _DOCKER_MUSIC_DIR if (
            _in_container_now() and os.path.isdir(_DOCKER_MUSIC_DIR)) else _windows_start()
    raw = _typed_folder(raw)
    if "\x00" in raw or "://" in raw:
        raise HTTPException(400, "Only folders on the server's own disks can be browsed.")
    p = os.path.expanduser(raw)
    if not os.path.isabs(p):
        from soniqboom.core import hostenv
        raise HTTPException(400, "Give a full path (starting with / or a drive letter, "
                                 "such as C:\\)." if hostenv.is_wsl()
                            else "Give a full path (starting with /).")
    real = os.path.realpath(p)
    if not _utf8_ok(real):
        raise HTTPException(400, "That folder's path has characters that can't be shown.")
    if not os.path.isdir(real):
        raise HTTPException(404, f"Not a folder: {real}")
    out: list[dict] = []
    unreadable = 0
    seen = 0
    truncated = False
    try:
        with os.scandir(real) as it:
            for e in it:
                seen += 1
                if seen > _BROWSE_MAX_SCAN:
                    truncated = True
                    break
                if e.name.startswith("."):
                    continue
                try:
                    link = e.is_symlink()
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if not (is_dir or link):
                    continue
                if not _utf8_ok(e.name):
                    unreadable += 1
                    continue
                out.append({"name": e.name, "path": os.path.join(real, e.name),
                            "link": link})
    except PermissionError:
        raise HTTPException(403, f"No permission to open {real}.")
    except OSError as e:
        raise HTTPException(400, f"Can't open {real}: {e.strerror or e}")
    out.sort(key=lambda d: (d["name"].casefold(), d["name"]))
    if len(out) > _BROWSE_MAX_DIRS:
        out = out[:_BROWSE_MAX_DIRS]
        truncated = True
    parent = os.path.dirname(real)
    return {"path": real, "parent": parent if parent != real else None,
            "dirs": out, "truncated": truncated, "unreadable": unreadable}


def _windows_start() -> str:
    """Where "Browse…" opens without a path: on a server the Windows
    installer manages, the folder holding the drive letters (``/mnt``);
    elsewhere ``~``."""
    from soniqboom.core import hostenv
    if hostenv.managed():
        root = hostenv.automount_root().rstrip("/") or "/"
        if os.path.isdir(root):
            return root
    return "~"


def _in_container_now() -> bool:
    from soniqboom.core.update_check import install_type
    return install_type().startswith("docker")


@router.get("/dirs/browse")
async def admin_browse_dirs(path: str = "", _tok: str = Depends(_require_admin_session)):
    """The folders in one folder of the server, for "Browse…" next to the
    Music Folders path field: ``{path, parent, dirs: [{name, path, link}],
    truncated, unreadable}`` (``_browse_listing``).  A signed-in admin only —
    never before the first account exists (``_require_admin_session``).  At
    most two listings run at once (``_BROWSE_SLOTS``: 503 when both are busy);
    one that takes longer than ``_BROWSE_TIMEOUT_SEC`` answers 504 and keeps
    its slot until its thread ends."""
    if not _BROWSE_SLOTS.acquire(blocking=False):
        raise HTTPException(503, "The server is still reading other folders — try again "
                                 "in a moment.", headers={"Retry-After": "5"})

    def _run():
        try:
            return _browse_listing(path)
        finally:
            _BROWSE_SLOTS.release()
    try:
        fut = asyncio.get_running_loop().run_in_executor(None, _run)
    except BaseException:
        _BROWSE_SLOTS.release()
        raise
    try:
        return await asyncio.wait_for(asyncio.shield(fut), _BROWSE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        raise HTTPException(504, "That folder took too long to list.")


@router.post("/dirs/undo")
async def admin_undo_remove(body: dict, _tok: str = Depends(_require_token)):
    """Undo a folder / share removal while it still waits (``core/removals``:
    409 once it has started)."""
    from soniqboom.core import removals
    path = (body.get("path") or "").strip()
    if not removals.is_removing(path):
        raise HTTPException(404, "Nothing is being removed there.")
    if not removals.undo(path):
        raise HTTPException(409, "Too late to undo: it is being removed.")
    return {"dirs": await list_scan_dirs(), "removing": removals.status()}


@router.post("/dirs")
async def admin_add_dir(body: dict, _tok: str = Depends(_require_token)):
    raw = (body.get("path") or "").strip()
    if not raw:
        raise HTTPException(400, "path is required")
    raw = _typed_folder(raw)
    def _check() -> "tuple[str, bool]":       # (a realpath and a stat: off the loop)
        p = str(Path(raw).expanduser().resolve())
        return p, Path(p).is_dir()
    path, is_dir = await asyncio.to_thread(_check)
    if not is_dir:
        raise HTTPException(400, f"Directory not found: {path}")
    from soniqboom.core import removals
    removals.cancel(path)                   # (added again while its removal waits)
    await upsert_scan_dir(path)

    # Honour the scan_zips toggle sent with this request.  The frontend's
    # add-dir form has its own checkbox; when the user explicitly unchecks it,
    # persist that choice as the new global setting so the scanner (which reads
    # settings.scan_zips) picks it up for this scan and all future ones.
    from soniqboom.config import load_local_conf, save_local_conf
    conf = load_local_conf()

    if "scan_zips" in body:
        want_zips = _flag(body["scan_zips"])
        if want_zips != settings.scan_zips:
            conf["scan_zips"] = want_zips
            settings.scan_zips = want_zips      # runtime update for the scan
            save_local_conf(conf)

    # Store alias in config file if provided
    alias = (body.get("alias") or "").strip()
    if alias:
        aliases = conf.get("folder_aliases", {})
        aliases[path] = alias
        conf["folder_aliases"] = aliases
        # What was written — a concurrent save's aliases included.
        settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})

    # Automatically scan the newly added folder in the background
    from soniqboom.api.library import _broadcast

    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    await start_scan([path], on_progress=_progress_cb)

    # Arm the filesystem watcher for the new root so future changes are
    # picked up without a manual rescan.  Remote shares are excluded.
    if not is_remote_path(raw):
        try:
            from soniqboom.core import watcher
            await watcher.add_root(path)
        except Exception:
            log.exception("watcher.add_root failed for %s", path)
    else:
        # Remote: arm the adaptive-freshness poll loop instead.
        try:
            from soniqboom.core import remote_freshness
            await remote_freshness.add_share(path)
        except Exception:
            log.exception("freshness.add_share failed for %s", path)

    return {"dirs": await list_scan_dirs()}


@router.delete("/dirs")
async def admin_remove_dir(body: dict, _tok: str = Depends(_require_token)):
    """
    Remove a scan directory.
    Body: { "path": "...", "purge_tracks": true/false }

    Track purging runs in the background so the HTTP response returns immediately
    (large libraries can have 100K+ tracks under a single root).
    """
    raw = (body.get("path") or "").strip()
    purge = _flag(body.get("purge_tracks", False))
    if not raw:
        raise HTTPException(400, "path is required")
    path = await scan_dir_key(raw)          # (no realpath on the loop: a stalled mount)
    if purge and path in get_store()._scan_dirs:
        # Gone for every listener now; dropped and purged after the undo
        # window (``core/removals``).
        from soniqboom.core import removals
        await removals.begin(path)
        return {"removed": path, "purging": True, "undo_s": removals.UNDO_S,
                "dirs": await list_scan_dirs(), "removing": removals.status()}

    await delete_scan_dir(path)

    # Remove alias from config file if it exists
    from soniqboom.config import load_local_conf, save_local_conf
    conf = load_local_conf()
    aliases = conf.get("folder_aliases", {})
    if path in aliases:
        del aliases[path]
        conf["folder_aliases"] = aliases
        # What was written — a concurrent save's aliases included.
        settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})

    if purge:
        _spawn_scan_task(_bg_purge_tracks(path), label=f"purge[{path}]")

    # Disarm the filesystem watcher for the removed root.
    try:
        from soniqboom.core import watcher
        from soniqboom.core.scanner import forget_root
        forget_root(path)
        await watcher.remove_root(path)
    except Exception:
        log.exception("watcher.remove_root failed for %s", path)
    # Disarm the adaptive-freshness poll loop for the removed remote share.
    if is_remote_path(path):
        try:
            from soniqboom.core import remote_freshness
            await remote_freshness.remove_share(path)
        except Exception:
            log.exception("freshness.remove_share failed for %s", path)

    return {
        "removed": path,
        "purging": purge,
        "dirs": await list_scan_dirs(),
    }


@router.patch("/dirs/alias")
async def admin_update_alias(body: dict, _tok: str = Depends(_require_token)):
    """Set or clear the alias for a scan directory. Stored in SoniqBoom.conf only."""
    raw = (body.get("path") or "").strip()
    alias = (body.get("alias") or "").strip()
    if not raw:
        raise HTTPException(400, "path is required")
    path = await scan_dir_key(raw)

    from soniqboom.config import load_local_conf, save_local_conf
    conf = load_local_conf()
    aliases = conf.get("folder_aliases", {})
    if alias:
        aliases[path] = alias
    else:
        aliases.pop(path, None)
    conf["folder_aliases"] = aliases
    settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})

    return {"ok": True, "folder_aliases": aliases}


async def _bg_purge_tracks(root_path: str):
    """Background task: delete all tracks under a scan root."""
    try:
        n = await delete_tracks_by_scan_root(root_path)
        log.info("Purged %d tracks from %s", n, root_path)
    except Exception:
        log.exception("Background purge failed for %s", root_path)


def _is_remote(path: str) -> bool:
    # WebDAV scan roots start with http:// or https://.  Without these in
    # the match list, reindex / rescan would dispatch them to the LOCAL
    # scanner which then tries Path(http://…).resolve() and fails.
    return is_remote_path(path)


async def _scan_dirs_split(dirs: list[str], progress_cb=None) -> dict:
    """Route local dirs to the local scanner, remote dirs to remote scanner.

    Returns a summary dict so the caller can surface failures to the user:
      * ``started`` — list of scan roots that actually launched
      * ``skipped`` — list of ``{path, reason}`` for ones that didn't,
        typically because a remote share is offline or its source could
        not be reconnected.  Without this, the API previously returned
        ``{started: true}`` for a reindex that silently skipped every
        unreachable FTP share, and the user saw "Done" with no actual
        work because the badge stayed pinned at the previous scan's
        final broadcast.
    """
    from soniqboom.core import catalogue as _catalogue
    # A catalogue root (core/catalogue.py) is never scanned — its index is
    # refreshed instead (Settings › Online collections).
    dirs = [d for d in dirs if not _catalogue.is_catalogue_root(d)]
    local = [d for d in dirs if not _is_remote(d)]
    remote = [d for d in dirs if _is_remote(d)]
    started: list[str] = []
    skipped: list[dict] = []

    if local:
        await start_scan(local, on_progress=progress_cb)
        started.extend(local)

    if remote:
        from soniqboom.config import load_local_conf
        from soniqboom.core.credentials import decrypt
        from soniqboom.core.filesource import create_source, get_source, register_source
        from soniqboom.core.scanner import start_remote_scan

        conf = load_local_conf()
        shares = conf.get("network_shares", {})
        from soniqboom.core.filesource import credentials_refused
        for scan_root in remote:
            source = get_source(scan_root)
            share_id = None
            reconnect_err: str | None = None
            if source is None and credentials_refused(scan_root):
                # Its server refused the credentials (back-off running): a
                # scan would only log in with them again.
                reason = "the server refused the share's credentials — fix them or press Reconnect"
                skipped.append({"path": scan_root, "reason": reason})
                log.warning("Scan: skipping %s — %s", scan_root, reason)
                continue
            if source is None:
                # Try to reconnect from config
                from soniqboom.core.filesource import share_auth_key, share_retry_wait
                for sid, share in shares.items():
                    if _scan_root_for_share(share) == scan_root:
                        share_id = sid
                        if share_retry_wait(share_auth_key(share)) > 0:
                            # Refused before it ever connected: no login now.
                            reconnect_err = ("the server refused the share's "
                                             "credentials — fix them or press Reconnect")
                            break
                        password = decrypt(share.get("password_enc", "")) or ""
                        try:
                            source = create_source(share, password=password)
                            register_source(scan_root, source)
                        except Exception as exc:
                            log.warning(
                                "Scan: reconnect failed for %s (%s)",
                                scan_root, exc,
                            )
                            reconnect_err = f"{type(exc).__name__}: {exc}"
                        break
            else:
                for sid, share in shares.items():
                    if _scan_root_for_share(share) == scan_root:
                        share_id = sid
                        break
            if source and share_id:
                _spawn_scan_task(
                    start_remote_scan(share_id, scan_root, source,
                                      on_progress=progress_cb),
                    label=f"scan.remote[{scan_root}]",
                )
                started.append(scan_root)
            else:
                reason = (
                    reconnect_err if reconnect_err
                    else "no matching share configured" if not share_id
                    else "share not connected (reconnect from Admin UI)"
                )
                skipped.append({"path": scan_root, "reason": reason})
                log.warning("Scan: skipping %s — %s", scan_root, reason)

    return {"started": started, "skipped": skipped}


@router.post("/reindex")
async def admin_reindex(_tok: str = Depends(_require_token)):
    """Rebuild all in-memory indexes, then rescan all registered folders.

    Response surfaces ``skipped`` so the UI can warn the user when one or
    more remote shares couldn't be reached — previously a silent skip
    made it look like a re-index "jumped to Done" because no scan task
    actually ran for those shares.  ``reindex_skipped`` names why the index
    swap itself was skipped (store writes kept landing during the rebuild);
    the live indexes, maintained incrementally, then stay in place.
    """
    report = await rebuild_indexes()   # diagnoses drift + heals it (atomic swap)
    # A store write that lands during the build (an enrichment pass, a play)
    # makes the rebuild skip its swap (``skipped``) rather than install
    # indexes that miss it; retry a couple of times, then report the skip.
    for _ in range(2):
        # Only a write that raced the build is worth another try; a running
        # scan keeps the batch for minutes.
        if report.get("skipped") != "concurrent-mutation":
            break
        report = await rebuild_indexes()
    from soniqboom.core import index_health
    if not report.get("skipped"):
        index_health.record(report, kind="reindex", healed=True)
    if not report.get("index_ok", True):
        log.warning("admin_reindex corrected index drift: %s", report.get("mismatches"))
    # Invalidate the HTTP aggregation cache immediately after the rebuild — not
    # only via scan completion (scanner.py) — so a long, skipped, or crashed
    # trailing scan can't leave /library/formats serving pre-reindex counts.
    from soniqboom.api.library import invalidate_agg_cache
    invalidate_agg_cache()
    scan_dir_docs = await list_scan_dirs()
    dirs = [d["path"] for d in scan_dir_docs]

    from soniqboom.api.library import _broadcast

    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    result = {"started": [], "skipped": []}
    if dirs:
        result = await _scan_dirs_split(dirs, _progress_cb)
    return {
        "reindexed": not report.get("skipped"),
        "reindex_skipped": report.get("skipped"),
        "drift_detected": not report.get("index_ok", True),
        "drift": report.get("mismatches", []),
        "scanning":  bool(result["started"]),
        "dirs":      dirs,
        "started":   result["started"],
        "skipped":   result["skipped"],
    }


@router.post("/scan")
async def admin_scan(body: dict | None = None, _tok: str = Depends(_require_token)):
    """Start a scan. Body: { "dirs": [...] } or omit to scan all registered folders."""
    if body and body.get("dirs"):
        typed = [d if _is_remote(d) else _typed_folder(d) for d in body["dirs"]]
        dirs = await asyncio.to_thread(lambda: [
            d if _is_remote(d) else str(Path(d).expanduser().resolve())
            for d in typed
        ])
    else:
        scan_dir_docs = await list_scan_dirs()
        dirs = [d["path"] for d in scan_dir_docs]

    if not dirs:
        raise HTTPException(400, "No scan directories configured.")

    from soniqboom.api.library import _broadcast

    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    result = await _scan_dirs_split(dirs, _progress_cb)
    return {
        "started": bool(result["started"]),
        "dirs":    dirs,
        "scanned": result["started"],
        "skipped": result["skipped"],
    }


@router.get("/scan/status")
async def admin_scan_status(_tok: str = Depends(_require_token)):
    return get_progress().to_dict()


@router.post("/scan/pause")
async def admin_scan_pause(_tok: str = Depends(_require_token)):
    """Pause the scanner.  In-flight files complete; no new files
    are submitted until ``/admin/scan/resume`` is called.

    Idempotent.  ``flipped`` in the response tells the UI whether the
    call actually changed state (so a double-tap doesn't toggle back).
    """
    from soniqboom.core.scanner import pause_scan, get_progress
    flipped = pause_scan()
    # Broadcast the new state so any open UI updates without polling.
    from soniqboom.api.library import _broadcast
    await _broadcast({"event": "scan_progress", **get_progress().to_dict()})
    return {"paused": True, "flipped": flipped}


@router.post("/scan/resume")
async def admin_scan_resume(_tok: str = Depends(_require_token)):
    """Resume the scanner if paused.  Idempotent."""
    from soniqboom.core.scanner import resume_scan, get_progress
    flipped = resume_scan()
    from soniqboom.api.library import _broadcast
    await _broadcast({"event": "scan_progress", **get_progress().to_dict()})
    return {"paused": False, "flipped": flipped}


@router.post("/scan/stop")
async def admin_scan_stop(_tok: str = Depends(_require_token)):
    """Stop the running scans (local and shares) and drop the queued ones.

    What was already read is kept (committed); a stopped scan removes
    nothing — no stale or ghost cleanup on a partial walk — and the pause is
    cleared.  The next automatic or manual scan runs normally.  Waits up to
    10 s for the scans to end (``ended``); a scan still ending then sends its
    own ``running: false, stopped: true`` frame.  409 when nothing runs.
    """
    from soniqboom.core.scanner import get_progress, scans_stopping, stop_scan
    res = stop_scan()
    if not res["stopping"] and not res["dropped"] and not scans_stopping():
        raise HTTPException(409, "No scan is running.")
    from soniqboom.api.library import _broadcast
    await _broadcast({"event": "scan_progress", **get_progress().to_dict()})
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10.0
    while scans_stopping() and loop.time() < deadline:
        await asyncio.sleep(0.05)
    return {"stopped": True, "ended": not scans_stopping(), **res}


# ── Remote freshness ─────────────────────────────────────────────────────────
#
# Adaptive background polling for FTP/SMB/WebDAV shares that don't
# support push notifications.  The admin UI uses these endpoints to:
#   - GET   /admin/freshness/status — per-share cadence + last_check + next_check
#   - POST  /admin/freshness/check_now/<urlencoded scan_root> — user "Check now"
#                                                               button bypasses
#                                                               the pool gate
#
# See ``soniqboom/core/remote_freshness.py`` for the cadence math.

@router.get("/freshness/status")
async def admin_freshness_status(_tok: str = Depends(_require_token)):
    """Return per-share freshness state for the admin UI."""
    from soniqboom.core import remote_freshness
    return {
        "enabled": remote_freshness.is_enabled(),
        "shares":  remote_freshness.get_status(),
    }


@router.post("/freshness/check_now")
async def admin_freshness_check_now(
    body: dict, _tok: str = Depends(_require_token),
):
    """Trigger an immediate freshness poll for *scan_root*.

    Body: ``{"scan_root": "ftp://…"}``.  Skips the pool-pressure gate
    (the user is actively waiting on the result).  Returns the scan
    plan from the scanner so the UI can show "Checked: walked=N,
    fresh=M, skipped=K".
    """
    scan_root = str(body.get("scan_root", "")).strip()
    if not scan_root:
        raise HTTPException(400, "scan_root required")
    from soniqboom.core import remote_freshness
    plan = await remote_freshness.check_now(scan_root, reason="user")
    return {"ok": True, "scan_root": scan_root, "plan": plan}


# ── Metadata repair ─────────────────────────────────────────────────────────
#
# Find tracks whose stored title / artist / album contains U+FFFD (the
# replacement character produced by the old broken ASCII-replace
# tracker-header decoder) and re-extract them in place.  Local files
# extract synchronously; remote files re-download via the scan-lane
# pool so live streaming isn't impacted.

@router.get("/metadata/repair-status")
async def metadata_repair_status(_tok: str = Depends(_require_token)):
    """Return progress for the most recent / current repair task.

    The shape mirrors ``/admin/scan/status`` so the frontend can reuse
    its badge/progress rendering.  Always returns 200 — when no repair
    has ever run, ``running=False`` and ``total=0``.
    """
    from soniqboom.core.repair import get_progress as _rep_progress
    return _rep_progress().to_dict()


@router.get("/length-backfill/status")
async def length_backfill_status(_tok: str = Depends(_require_token)):
    """Status of the one-time length backfill of network-share MP3 / Ogg
    tracks (``core/partial_length.py`` ``get_status``): whether it runs, the
    share it is reading (shown without credentials), the checked / fixed /
    skipped / unreachable counts for that share and the whole run, and the
    last finished run's summary (``last``, None before one).  Read-only."""
    from soniqboom.core.partial_length import get_status
    return get_status()


@router.post("/metadata/repair-scan")
async def metadata_repair_scan(
    body: dict | None = None,
    _tok: str = Depends(_require_token),
):
    """Dry-run: count tracks with U+FFFD-tainted metadata.

    Body: ``{"tracker_only": bool}`` — filters to known tracker /
    chiptune extensions when True (saves the operator from queuing
    network re-downloads of regular FLAC files that the decoder fix
    couldn't have touched).

    Returns ``{count, kinds, sample: [paths…]}``.  ``kinds`` counts the
    candidates per reason (``repair.repair_kind``: garbled / placeholder /
    bad-title / cp437).  ``sample`` is capped at 50 paths for the UI preview.
    """
    body = body or {}
    tracker_only = _flag(body.get("tracker_only", False))

    from soniqboom.core.repair import find_corrupt_tracks, repair_kind
    candidates = find_corrupt_tracks(tracker_only=tracker_only)
    kinds: dict[str, int] = {}
    for t in candidates:
        k = repair_kind(t) or "other"
        kinds[k] = kinds.get(k, 0) + 1

    return {
        "count": len(candidates),
        "kinds": kinds,
        "tracker_only": tracker_only,
        "sample": [t.get("path", "") for t in candidates[:50]],
    }


def _repair_busy_error() -> HTTPException:
    """The 409 for a start refused because a repair is running — or its last
    run is still finishing (its album-cache refresh / duplicate re-group), when
    the status already says it is done."""
    from soniqboom.core.repair import is_running
    if is_running():
        return HTTPException(409, "A repair/backfill task is already running")
    return HTTPException(409, "The last repair/backfill is still finishing — "
                              "try again in a moment")


@router.post("/metadata/repair-start")
async def metadata_repair_start(
    body: dict | None = None,
    _tok: str = Depends(_require_token),
):
    """Kick off the repair task in the background.

    Body: ``{"tracker_only": bool, "limit": int}`` — ``limit`` 0 means
    unlimited.

    Returns 409 if a repair is already running.  Otherwise returns
    ``{"started": True, "total": int}``.  Watch ``repair_progress`` WS
    events or poll ``/admin/metadata/repair-status`` for progress.
    """
    body = body or {}
    tracker_only = _flag(body.get("tracker_only", False))
    limit = int(body.get("limit", 0))

    from soniqboom.core.repair import (
        find_corrupt_tracks, start_repair, is_running,
    )
    if is_running():
        raise HTTPException(409, "A repair task is already running")

    candidates = find_corrupt_tracks(tracker_only=tracker_only)
    if limit > 0:
        candidates = candidates[:limit]

    started = await start_repair(candidates)
    if not started:
        # Race: another caller started in the meantime, or the last run is
        # still finishing.
        raise _repair_busy_error()

    return {"started": True, "total": len(candidates)}


@router.post("/metadata/backfill-defects")
async def metadata_backfill_defects(_tok: str = Depends(_require_token)):
    """Backfill the track-health ``defect`` badge onto EXISTING tracks.

    A normal (incremental) scan skips unchanged files, so the ``defect`` field
    added later never lands on tracks indexed before the feature.  This re-runs
    the extractor over the defect-eligible formats (currently ``YM`` — its
    corruption check reads only the file header, so it's cheap) and stamps
    ``defect="corrupt"`` on the undecodable ones.  Non-destructive: only the
    ``defect``/``defect_detail`` fields are written, and only when they change.
    Reuses the repair task machinery (watch ``repair_progress`` WS events /
    poll ``/admin/metadata/repair-status``).  409 if a repair is already
    running.  Sonix "partial" tracks backfill via the play path, not here.
    """
    from soniqboom.core.repair import (
        find_defect_backfill_candidates, start_repair, is_running,
    )
    if is_running():
        raise HTTPException(409, "A repair/backfill task is already running")

    candidates = find_defect_backfill_candidates()
    started = await start_repair(candidates)
    if not started:
        raise _repair_busy_error()

    return {"started": True, "total": len(candidates)}


# ── Library check: damaged FLAC files ───────────────────────────────────────

@router.post("/flac-check/start")
async def flac_check_start(_tok: str = Depends(_require_token)):
    """Read every FLAC in the library once and mark the ones with missing
    audio "damaged" (``core/flac_damage.py``; a file that decodes whole loses
    an old mark).  Network-share files stream on the scan lane.  409 while a
    check runs.  Poll ``GET /admin/flac-check/status``."""
    from soniqboom.core import flac_damage
    try:
        return flac_damage.start_check()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))


@router.get("/flac-check/status")
async def flac_check_status(_tok: str = Depends(_require_token)):
    """The current or last library check: counts, the file being read and
    the damaged files found (``found``, at most 500)."""
    from soniqboom.core import flac_damage
    return flac_damage.get_status()


@router.post("/flac-check/cancel")
async def flac_check_cancel(_tok: str = Depends(_require_token)):
    """Stop the library check after the files being read."""
    from soniqboom.core import flac_damage
    return {"cancelled": flac_damage.request_cancel()}


@router.post("/metadata/backfill-game-albums")
async def metadata_backfill_game_albums(
    body: dict | None = None,
    _tok: str = Depends(_require_token),
):
    """Backfill the in-file GAME name into the album of EXISTING console rips
    (SPC ID666, NSF / NSFe, GBS, VGM / VGZ GD3, the PSF family's ``game=`` →
    ``album_source="tag"``), and
    re-read the GAME tag of every modern file (MP3 / FLAC / M4A / Ogg / Opus …
    — only their ``game`` is written; a network-share MP3 / FLAC / M4A is
    read only as far as its tags, ``tag_window``).

    A normal (incremental) scan skips unchanged files, so tracks indexed
    before the extractor read the game keep an empty (or folder / Modland-
    derived) album and no game.  This re-runs the extractor over those
    formats and writes only what changed: a header game replaces a derived
    album, a derived album stays when the header has none, and an album or
    game the user edited is never touched.  (The console rips alone are also
    read once automatically — ``repair.run_album_backfill_once`` and
    ``run_remote_album_backfill``.)

    Body (optional): ``{"include_remote": bool}`` — default true; false reads
    local files only.  Files in a music folder that is away (a network share
    marked offline, a local folder gone or empty — ``_offline_local_roots``)
    are left out (``deferred``); with nothing to read no run starts
    (``started`` False, ``total`` 0).  Reuses the repair task machinery
    (watch ``repair_progress`` WS events / poll
    ``/admin/metadata/repair-status``; ``/admin/metadata/repair-cancel``
    stops it).  409 while a repair runs or its last run is still finishing
    (``_repair_busy_error``)."""
    from soniqboom.core.repair import (
        _defer_offline_roots, find_album_backfill_candidates,
        find_game_tag_candidates, start_repair, is_running,
    )
    from soniqboom.core.store import get_store
    include_remote = _flag((body or {}).get("include_remote", True))
    if is_running():
        raise HTTPException(409, "A repair/backfill task is already running")

    store = get_store()
    from soniqboom.core.repair import _offline_local_roots
    offline = await _offline_local_roots(store)
    if is_running():
        raise HTTPException(409, "A repair/backfill task is already running")
    candidates = find_album_backfill_candidates(include_remote=include_remote)
    # Modern files: their GAME tag only (the rest of their tags stay as scanned).
    tagged = await find_game_tag_candidates(include_remote=include_remote)
    candidates, deferred = _defer_offline_roots(store, candidates, offline)
    tagged, deferred_tagged = _defer_offline_roots(store, tagged, offline)
    if not candidates and not tagged:
        return {"started": False, "total": 0, "game_tag_files": 0,
                "deferred": deferred + deferred_tagged}
    started = await start_repair(candidates + tagged,
                                 game_only_ids={t["id"] for t in tagged},
                                 kind="game-names")
    if not started:
        raise _repair_busy_error()

    return {"started": True, "total": len(candidates) + len(tagged),
            "game_tag_files": len(tagged), "deferred": deferred + deferred_tagged}


@router.post("/metadata/repair-cancel")
async def metadata_repair_cancel(_tok: str = Depends(_require_token)):
    """Ask the in-flight repair task to stop after the current file."""
    from soniqboom.core.repair import request_cancel
    flipped = request_cancel()
    return {"cancelled": True, "flipped": flipped}


@router.post("/metadata/recompute-duplicates")
async def metadata_recompute_duplicates(_tok: str = Depends(_require_token)):
    """Recompute every track's duplicate-group annotation against current
    metadata.  Repair runs this automatically after re-titling, but it's
    exposed standalone so a stale ``is_duplicate_primary`` (e.g. tracks that
    were re-titled by an earlier repair before this hook existed) can be
    corrected without a full reindex.  Returns ``{annotated: int}``."""
    from soniqboom.core.repair import recompute_duplicate_groups_now
    n = await recompute_duplicate_groups_now()
    return {"annotated": n}


# ── Diagnostics ─────────────────────────────────────────────────────────────

@router.get("/inflight")
async def admin_inflight(_tok: str = Depends(_require_token)):
    """Return every HTTP request the deadlock watchdog is currently
    tracking, with how long it has been in-flight.

    Lives at ``/admin/inflight``.  Useful when the UI feels stuck:
    a glance at the response tells you whether work is genuinely
    backed up (long ``age_s`` on every entry) versus a frontend bug
    showing a stale spinner.

    ``dumped: true`` on an entry means the watchdog has already
    written a full-thread stack dump to the server log for that
    request — grep ``soniqboom.log`` for ``DEADLOCK SUSPECTED`` to
    find it.
    """
    from soniqboom.core import deadlock_watchdog
    return {
        "inflight": deadlock_watchdog.get_inflight_snapshot(),
        "stuck_threshold_s": deadlock_watchdog.STUCK_THRESHOLD,
        "poll_interval_s": deadlock_watchdog.POLL_INTERVAL,
    }


@router.get("/backup/status")
async def admin_backup_status(_tok: str = Depends(_require_token)):
    """On-disk snapshot files under the data dir: the live index, the previous
    write (``.bak``), and the **last known-good** copy (``.prev``, refreshed on
    each clean startup — see ``persistence.make_prev_backup``).  Sizes + mtimes
    only (no parse), so it's cheap enough to fetch when the Backup panel opens.
    """
    dd = get_data_dir()

    def _info(name: str) -> dict:
        p = dd / name
        try:
            st = p.stat()
            return {"exists": True, "size": st.st_size, "mtime": int(st.st_mtime)}
        except OSError:
            return {"exists": False, "size": 0, "mtime": 0}

    return {
        "primary":    _info("library.json"),
        "backup":     _info("library.json.bak"),
        "known_good": _info("library.json.prev"),
    }


@router.get("/export")
async def admin_export(_tok: str = Depends(_require_token)):
    """Stream a gzip-compressed JSON backup of the library: ``data`` (the
    snapshot, database ``db_version``) and ``users_map`` (account id → user
    name: an import maps the per-user data onto its accounts by name)."""
    from soniqboom.core.persistence import DB_VERSION, encode_state_bytes
    store = get_store()
    try:
        from soniqboom.core.users import get_user_store
        users_map = {u.id: u.username for u in get_user_store().list_users()}
    except RuntimeError:                                # (no user store yet)
        users_map = {}
    from soniqboom.core import radiodir
    favorites = await asyncio.to_thread(radiodir.favorites_by_user)
    payload = {"version": 2, "db_version": DB_VERSION, "users_map": users_map,
               "favorites": favorites, "data": store.to_snapshot()}
    # Encoded HERE, on the event loop — the snapshot holds the live store's
    # dicts, which the loop's writes change: one C call (orjson, as the
    # shutdown snapshot's) reads them consistently; encoding in a worker
    # thread raced those writes.  The gzip (seconds for a big library) runs
    # on a thread.
    raw = encode_state_bytes(payload)
    del payload
    compressed = await asyncio.to_thread(gzip.compress, raw)
    return StreamingResponse(
        iter([compressed]),
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment; filename=soniqboom.sbz"},
    )


async def _save_imported_library() -> str | None:
    """Write the imported store as ``library.json`` and drop the AOF records of
    the library it replaced — the shutdown snapshot's path (``consume_aof``).
    Without it the import lived in memory only: the next start loaded the old
    ``library.json`` + AOF.  None when saved; else why not: "not-owner" (this
    server doesn't hold the data directory — ``owns_library``), "empty" (no
    tracks in the backup and some in the library: refused, as at shutdown),
    "failed" (the write failed — logged)."""
    from soniqboom import main as _main_mod
    from soniqboom.core.persistence import owns_library, write_snapshot_sync

    data_dir = get_data_dir()
    if not owns_library():
        log.warning("Import: this server doesn't hold %s — the import is not saved", data_dir)
        return "not-owner"
    if get_store().track_count() == 0:
        from soniqboom.core.persistence import _try_load_json
        old = _try_load_json(data_dir / "library.json")
        if isinstance(old, dict) and old.get("tracks"):
            log.warning("Import: the backup has no tracks — the saved library is left as it is")
            return "empty"
    writer = getattr(_main_mod, "_aof_writer", None)
    if writer is not None and (writer.sealed or getattr(writer, "_intake_closed", False)):
        writer = None                                   # stopping: the shutdown saves it
    try:
        if writer is not None:
            writer.cancel_flush_task()                  # (on the loop; stop() runs off it)
        try:
            saved = await asyncio.to_thread(write_snapshot_sync, data_dir, True, writer,
                                            asyncio.get_running_loop(), "Import")
        finally:
            # not when the server began stopping meanwhile (its shutdown
            # cancelled the flush task and stops the writer itself)
            if (writer is not None and not writer.sealed
                    and not getattr(writer, "_intake_closed", False)):
                await writer.start_auto_flush()
        return None if saved else "failed"
    except Exception:
        log.exception("Import: saving the imported library failed")
        return "failed"


@router.post("/import")
async def admin_import(
    file: UploadFile = File(...),
    _tok: str = Depends(_require_token),
):
    """Import a .sbz backup file."""
    raw = await file.read()
    try:
        # gzip + JSON decode of a large backup is CPU-bound; keep it off
        # the event loop so other requests don't stall mid-import.
        payload = await asyncio.to_thread(
            lambda: json.loads(gzip.decompress(raw).decode()),
        )
    except Exception as exc:
        raise HTTPException(400, f"Invalid .sbz file: {exc}")

    version = payload.get("version")
    if version not in (1, 2):
        raise HTTPException(400, "Unsupported export version")

    store = get_store()
    if version == 2:
        from soniqboom.core.persistence import (DatabaseVersionError, import_backup_state,
                                                populate_store)
        data = payload.get("data", {})
        if not (data.get("tracks") if isinstance(data, dict) else None) and store.track_count():
            raise HTTPException(400, "This backup holds no tracks — the library was left as it is.")
        # Per-user data (plays, history, ratings) lands on this server's
        # accounts by user name; a user with no account here keeps it aside
        # until one exists (never given to the importing admin), and an older
        # backup's shared data goes to this server's legacy owner — its shared
        # ratings to every account here.
        from soniqboom.core.user_data import claim_accounts
        from soniqboom.core.users import legacy_owner_id
        try:
            from soniqboom.core.users import get_user_store
            users = get_user_store().list_users()
        except RuntimeError:                            # (no user store yet)
            users = []
        favorites: dict = {}
        try:
            data = import_backup_state(payload, accounts=claim_accounts(users),
                                       legacy_owner=legacy_owner_id(users) or "",
                                       favorites_out=favorites,
                                       account_ids=[u.id for u in users])
        except DatabaseVersionError as exc:
            raise HTTPException(400, str(exc))
        populate_store(data)
        if favorites:
            # The backup's favourites replace the stored ones: a list of an
            # account the backup doesn't hold (or an older kept-aside one) goes.
            from soniqboom.core import radiodir
            for key in list(radiodir.favorites_by_user()):
                if key not in favorites:
                    radiodir.delete_favorites(key)
            for key, stations in favorites.items():
                radiodir.set_favorites(key, stations)
        from soniqboom.api.users import claim_unowned_user_data
        claim_unowned_user_data()
        # A backup exported by a build that stored FTP listing times as host
        # time carries no conversion marker: convert it now, as a start would
        # (one from this build says "done" and is left as it is).
        try:
            from soniqboom.core import ftp_mtime_migration
            ftp_mtime_migration.run(store)
        except Exception:                               # noqa: BLE001
            log.warning("import: converting stored FTP listing times failed", exc_info=True)
        store.rebuild_indexes()
        # (the folder-browse cache's copy on disk is the replaced library's: a
        # start would restore it — its check is the per-root track count)
        try:
            from soniqboom.api.fstree import invalidate_browse_cache
            invalidate_browse_cache(drop_disk=True)
        except Exception:                               # noqa: BLE001
            log.warning("import: the folder-browse cache could not be dropped", exc_info=True)
        # Open pages re-read their counts, view and folder tree now.
        from soniqboom.api.library import broadcast_library_replaced
        try:
            await broadcast_library_replaced()
        except Exception:                               # noqa: BLE001
            log.debug("import: library-changed broadcast failed", exc_info=True)
        why = await _save_imported_library()
        return {"imported": store.track_count(), "errors": 0,
                "saved": why is None, "not_saved_reason": why}

    raise HTTPException(400, "Version 1 exports are no longer supported — re-export from a v2 instance")


# ── Restart ─────────────────────────────────────────────────────────────────


def _detect_app_bundle() -> Path | None:
    """If running from inside a macOS ``.app`` bundle, return its path.

    Walks the parents of ``sys.executable`` (and ``sys.argv[0]`` as a
    fallback) looking for a directory ending in ``.app``. Returns ``None``
    on non-macOS platforms or when no bundle parent is found (the normal
    case for source installs running ``python -m soniqboom``).
    """
    if sys.platform != "darwin":
        return None
    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    argv0 = Path(sys.argv[0]).resolve() if sys.argv else None
    if argv0:
        for parent in argv0.parents:
            if parent.suffix == ".app":
                return parent
    return None


def _graceful_pre_exec_flush(loop=None) -> None:
    """Run the work FastAPI's shutdown hook would do before ``os.execv``.

    ``execv`` replaces the process image, so neither FastAPI's shutdown event
    nor any ``atexit`` handler fires.  These things have to happen here (the
    caller, ``_do_restart``, has already made the server refuse requests and
    sign-ins — ``main.begin_exec_restart``):

      0. Quiesce the background work that writes the store (``loop``: the
         server's event loop, this running in a worker thread —
         ``main.quiesce_for_exec``): the conversion-cache packer, the shares'
         warm-up, index re-warms and cover rounds, the share health monitor, the folder
         watcher and its supervisor, the remote freshness loops, the
         availability watch, the index-integrity sweep, a pending startup
         reconcile, the duplicate re-group runner, then the scans and
         post-scan passes (as the normal stop's step 1b) — so their last
         writes reach the journal before it ends.

      1. Stop the scan worker pools and the TOSEC / Redump downloads — first,
         so no scan or download writes after the flush.  ``execv`` keeps the
         pid, so pool workers left running would stay this process's
         children for good (the exec'd image's first start reaps its
         leftover forkserver — ``main._reap_at_start``); a download must not
         write after the stop.  Both are bounded: a pool whose worker can't
         exit is left to that reap.
      2. Flush the AOF buffer and end the journal (``AOFWriter.seal``): a
         write still arriving after it (a request or job that was already
         running) is set aside in ``library.aof.late-exec-*``, which the next
         start appends to the journal before it loads
         (``persistence.adopt_exec_late_records``).
      3. Terminate the background merger process.  ``execv`` keeps the
         parent PID alive but loses the daemon-cleanup guarantee — without
         an explicit terminate, the old merger keeps running and the new
         exec'd instance spawns *another* merger, both racing on
         ``library.json.new``.
      4. Last, write the sign-in sessions (``sessions.json``) a coalesced
         write may still hold back, so nobody is signed out by the restart
         (no session is issued after it: sign-ins are closed).
    """
    if loop is not None:
        try:
            from soniqboom import main as _main_quiesce
            asyncio.run_coroutine_threadsafe(_main_quiesce.quiesce_for_exec(), loop).result(
                timeout=24.0)              # (its own steps' bounds add up to 21.5 s)
        except Exception:
            log.exception("Pre-restart stop of the background work failed — continuing")
    try:
        from soniqboom.core import game_titles, scanner
        game_titles.cancel_downloads()
        scanner.shutdown_worker_pools()
    except Exception:
        log.exception("Pre-restart scan-pool / download stop failed — continuing")
    try:
        from soniqboom import main as _main_mod
        from soniqboom.core.aof import AOFWriter
        writer = getattr(_main_mod, "_aof_writer", None)
        # A duplicate-relevant write after the re-group delta was saved
        # (``quiesce_for_exec``) → one full pass at the next start, as the
        # stop does before its flush.
        from soniqboom.core.scanner import finalize_dup_pending
        finalize_dup_pending()
        if writer is not None:
            writer.late_tag = "late-exec"     # replayed by the exec'd image's start
            writer.stop()  # flush_sync + close fd
            writer.close_intake()
            writer.seal(AOFWriter._FLOCK_BUDGET_SECONDS * 2)
    except Exception:
        log.exception("Pre-restart AOF flush failed — continuing with restart")
    try:
        from soniqboom import main as _main_mod
        proc = getattr(_main_mod, "_merger_proc", None)
        if proc is not None and proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2)
    except Exception:
        log.exception("Pre-restart merger terminate failed — continuing")
    try:
        from soniqboom.core.users import get_user_store
        get_user_store().flush_sessions()      # sign-ins survive the restart
    except Exception:
        log.exception("Pre-restart session flush failed — continuing with restart")


def _tell_pages_restarting(loop) -> None:
    """Open pages learn of the restart first (``library.broadcast_server_
    restarting``): a play that fails while the server is away is then waited
    out, not reported and skipped.  Best-effort, 2.5 s at most."""
    if loop is None:
        return
    try:
        from soniqboom.api.library import broadcast_server_restarting
        asyncio.run_coroutine_threadsafe(broadcast_server_restarting(), loop).result(timeout=2.5)
    except Exception:
        log.debug("restart: telling the open pages failed", exc_info=True)


# How long the source install's restart waits, before it refuses requests, for
# a merge holding the AOF to end (``AOFWriter.drain``).
_PRE_GATE_DRAIN_S = 15.0


def _do_restart(loop=None) -> None:
    """Perform the actual process restart — blocking, runs in a worker thread
    (``loop``: the server's event loop, for ``_graceful_pre_exec_flush``)."""
    _tell_pages_restarting(loop)
    bundle = _detect_app_bundle()
    if bundle is not None:
        # Relaunch the bundle via LaunchServices so the Dock / window wrapper
        # cleanly replaces the old process.  ``-n`` forces a new instance.
        log.info("Restart: relaunching bundle at %s", bundle)
        try:
            # close_fds=False → CPython takes the fork-free posix_spawn
            # path (absolute executable, no cwd).  This runs in a WORKER
            # THREAD of the CF-initialised server: the default fork path
            # is the segfault hazard class from the 2026-07-02 incident —
            # on the one endpoint that must not fail (restart).
            subprocess.Popen(["/usr/bin/open", "-n", str(bundle)],
                             close_fds=False)
        except Exception as exc:  # pragma: no cover — last-ditch
            log.exception("Restart: open -n failed: %s", exc)
        # Give LaunchServices a breath, then ask uvicorn to shut down
        # gracefully.  SIGTERM triggers FastAPI's shutdown event, which
        # flushes the AOF buffer and closes the merger cleanly — replacing
        # the previous ``os._exit(0)`` that bypassed all of that.
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)
    else:
        # Source install — exec in place so the PID is reused and any parent
        # shell keeps its terminal.  execv won't run shutdown hooks, so flush
        # the AOF synchronously first.
        log.info("Restart: exec'ing %s with argv=%r", sys.executable, sys.argv)
        from soniqboom import main as _main_mod
        # While requests are still answered: what is buffered goes to the
        # journal now, waiting out a merge that holds it — the window in which
        # requests are refused (below) then doesn't include that wait.
        writer = getattr(_main_mod, "_aof_writer", None)
        if writer is not None and hasattr(writer, "drain"):
            t0 = time.monotonic()
            ok = writer.drain(_PRE_GATE_DRAIN_S)
            log.info("Restart: journal written before requests are refused (%d ms%s)",
                     (time.monotonic() - t0) * 1000, "" if ok else ", the AOF stayed busy")
        _main_mod.begin_exec_restart()          # requests and sign-ins refused (503)
        _graceful_pre_exec_flush(loop)
        try:
            _main_mod.note_exec_leftovers()     # the exec'd image waits for them
        except Exception:
            log.debug("recording the children for the exec'd image failed", exc_info=True)
        try:
            os.execv(sys.executable, [sys.executable, *sys.argv])
        except Exception as exc:  # pragma: no cover
            log.exception("Restart: execv failed: %s", exc)
            os.environ.pop(_main_mod._EXEC_LEFTOVERS_ENV, None)
            _exec_failed_keep_records()
            os.kill(os.getpid(), signal.SIGTERM)


def _exec_failed_keep_records() -> None:
    """The exec failed and the usual stop follows: the records set aside for
    the exec'd image since the seal (``library.aof.late-exec-*``) are written
    to the AOF now — the stop either replays them next start with it, or its
    snapshot holds them and drops the AOF — and later stragglers go to a plain
    set-aside file (``AOFWriter.retire_late_exec``)."""
    try:
        from soniqboom import main as _main_mod
        from soniqboom.core import persistence
        writer = getattr(_main_mod, "_aof_writer", None)
        if writer is None or not hasattr(writer, "retire_late_exec"):
            return
        writer.retire_late_exec()
        data_dir = writer.path.parent
        with persistence.library_files_locked(data_dir):
            n = persistence.adopt_exec_late_records(data_dir)
        if n:
            log.info("Restart: the exec failed — %d record(s) written after the seal kept "
                     "in the AOF", n)
    except Exception:
        log.exception("Restart: the records set aside for the exec could not be kept")


_RESTART_TASKS: set = set()


@router.post("/restart")
async def admin_restart(_tok: str = Depends(_require_token)):
    """Restart the application.

    Returns a 200 response immediately, then triggers the restart from a
    worker thread so the browser gets a clean acknowledgement to react to.
    The reply carries ``started`` (this run's ``/api/health`` ``started``:
    an answer with another value comes from the new run) and
    ``last_start_ms`` (how long this run took to start, null while it is
    still starting) — restart.js's progress estimate.
    """
    async def _go() -> None:
        # Let the response flush all the way to the client.
        await asyncio.sleep(0.4)
        # Run the blocking restart in a thread of its own so the event loop
        # can finish any pending writes — not in the shared pool, where jobs
        # stuck on a share that stopped answering would hold it back (the
        # restart page counts on the old run stopping within ~18 s).  Not a
        # daemon: stopped by a signal mid-way, the exit still waits for its
        # flush, as it waited for the pool's workers.
        loop = asyncio.get_running_loop()
        threading.Thread(target=_do_restart, args=(loop,), name="sb-restart",
                         daemon=False).start()

    from soniqboom.core import startup_status
    run = startup_status.get_status()
    task = asyncio.create_task(_go())
    _RESTART_TASKS.add(task)                  # (a task nobody holds can be collected)
    task.add_done_callback(_RESTART_TASKS.discard)
    in_bundle = _detect_app_bundle() is not None
    return {"status": "restarting", "mode": "app" if in_bundle else "python",
            "started": run.get("started_at"),
            "last_start_ms": run.get("elapsed_ms") if run.get("ready") else None}


# ── Optional access services (subsonic / multiroom / cast) ─────────────────
#
# Toggle endpoints used by Settings → Services.  Reads/writes the same
# ``services.<name>`` keys in SoniqBoom.conf as the CLI command, so the two
# stay in sync.  A restart is required for the change to take effect — the
# response carries ``needs_restart: true`` so the UI can prompt.

@router.get("/services")
async def admin_services_list(_tok: str = Depends(_require_token)):
    """Return the current enable-state of every optional access service.

    ``enabled`` is the saved switch; ``running`` whether the service runs in
    this process (a restart-bound one keeps its startup state until the next
    restart, so ``enabled != running`` means a restart is pending)."""
    from soniqboom.config import (
        SERVICE_LIVE, SERVICE_NAMES, SERVICE_LABELS, is_service_enabled,
        is_service_running,
    )
    return {
        "services": [
            {
                "name":    n,
                "label":   SERVICE_LABELS.get(n, n),
                "enabled": is_service_enabled(n),
                "running": is_service_running(n),
                "live":    n in SERVICE_LIVE,
            }
            for n in SERVICE_NAMES
        ],
    }


@router.put("/services/{name}")
async def admin_services_set(
    name: str,
    payload: dict,
    _tok: str = Depends(_require_token),
):
    """Set ``services.<name>`` to ``payload["enabled"]`` (boolean)."""
    from soniqboom.config import SERVICE_LIVE, SERVICE_NAMES, set_service_enabled
    if name not in SERVICE_NAMES:
        raise HTTPException(404, f"Unknown service: {name}")
    enabled = _flag(payload.get("enabled"))
    set_service_enabled(name, enabled)
    return {"name": name, "enabled": enabled, "needs_restart": name not in SERVICE_LIVE}


# ── External access (Settings › Services) ───────────────────────────────────

def _external_doc() -> dict:
    """``enabled``: the external address is in use (switched on and set);
    ``address``: the saved one, kept while it is off; ``oidc``: OpenID Connect
    sign-in is on (it returns to the saved address either way);
    ``phone_card``: Home shows "SoniqBoom on your phone" to the accounts."""
    from soniqboom import config
    from soniqboom.api.shares import external_base
    from soniqboom.core import sso
    conf = config._load_conf(config._CONF_PATH)
    return {"enabled": bool(external_base()),
            "address": str(conf.get("share_base_url") or "").strip().rstrip("/"),
            "oidc": bool(sso.oidc_conf().enabled),
            "phone_card": conf.get("phone_card") is not False}


def _external_address(text: str) -> str:
    """An external address as typed → as stored ("" for none).  Without a
    scheme a name gets https://, a bare IP address http://; a fragment and the
    phone page's ``/m`` (an address copied from a browser) are left out; an
    international name is stored in its ASCII form.  400 for one that isn't an
    http(s) address, or that names this computer only."""
    from soniqboom.api.shares import _BASE_RE, valid_host
    bad = HTTPException(400, "That isn't an address SoniqBoom can use: it must look like "
                             "https://music.example.com.")
    text = text.strip().split("#", 1)[0]
    if not text:
        return ""
    if len(text) > 512:
        raise bad
    scheme, sep, rest = text.partition("://")
    if not sep:
        scheme, rest = "", text
    rest = rest.rstrip("/")
    netloc, slash, tail = rest.partition("/")
    if not netloc.isascii():
        import idna
        name, colon, port = netloc.partition(":")
        try:
            netloc = idna.encode(name, uts46=True).decode("ascii") + colon + port
        except idna.IDNAError:
            raise bad
    netloc = netloc.lower()
    # (``https//name``: a mistyped scheme, not a server called "https")
    if not valid_host(netloc) or netloc.partition(":")[0] in ("http", "https"):
        raise bad
    host = netloc[1:netloc.index("]")] if netloc.startswith("[") else netloc.partition(":")[0]
    try:
        ip = ipaddress.ip_address(host)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        local = ip.is_loopback or ip.is_unspecified
    except ValueError:
        ip = None
        local = host == "localhost" or host.endswith(".localhost")
    if local:
        raise HTTPException(400, "That address names this computer only: other devices can't open it.")
    if tail == "m" or tail.endswith("/m"):
        tail = tail[:-1].rstrip("/")
    base = f"{scheme.lower() or ('https' if ip is None else 'http')}://{netloc}" + (f"{slash}{tail}" if tail else "")
    if not _BASE_RE.fullmatch(base):
        raise bad
    return base


@router.get("/external-access")
async def admin_external_access_get(_tok: str = Depends(_require_token)):
    return _external_doc()


@router.put("/external-access")
async def admin_external_access_set(payload: dict, _tok: str = Depends(_require_token)):
    """``{"enabled": bool?, "address": str?, "phone_card": bool?}`` — only what
    is sent, applied at once.  ``enabled`` true needs an address (sent, or saved
    before); false keeps the saved one."""
    from soniqboom import config
    from soniqboom.core import sso
    enabled = _flag(payload["enabled"]) if payload.get("enabled") is not None else None
    card = _flag(payload["phone_card"]) if payload.get("phone_card") is not None else None
    if enabled is None and card is None:
        raise HTTPException(400, "Nothing to change.")
    raw = payload.get("address")
    if raw is not None and not isinstance(raw, str):
        raise HTTPException(400, "address must be text.")
    address = None                  # (off: the saved one stays as it is)
    if enabled:
        address = _external_address(raw if raw is not None else _external_doc()["address"])
        if not address:
            raise HTTPException(400, "Enter the external address first.")

    def _upd(conf: dict) -> None:
        if card is not None:
            conf["phone_card"] = card
        if enabled is not None:
            conf["external_access"] = enabled
        if address is not None:
            conf["share_base_url"] = address
    await asyncio.to_thread(config.update_local_conf, _upd, config._CONF_PATH)
    sso.invalidate()                # (OpenID Connect's return address)
    return _external_doc()


# ── Network shares ──────────────────────────────────────────────────────────


def _slug(s: str) -> str:
    """Lowercase, hyphen-only slug for use in share IDs."""
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s or "x"


def _auto_share_id(proto: str, host: str, share_name: str,
                    remote_path: str, existing: dict) -> str:
    """Generate a unique share id from (proto, host, share, remote_path).

    Earlier versions used just `<proto>-<host>` which collided whenever a user
    added more than one share for the same host (e.g. multiple FTP roots on
    10.0.0.88), silently overwriting the previous entry. We now incorporate
    the share name (SMB) and remote path so each scan root gets its own id.
    """
    parts = [proto, _slug(host)]
    if proto == "smb" and share_name:
        parts.append(_slug(share_name))
    if remote_path and remote_path != "/":
        parts.append(_slug(remote_path))
    base = "-".join(parts)
    if base not in existing:
        return base
    # Disambiguate against an unrelated share that already grabbed this id.
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _normalize_webdav_url(base_url: str):
    """``(url, parts, user, password)``: a WebDAV base URL with its scheme and
    host lowercased (the path is case-sensitive and kept), the scheme's
    default port dropped, no trailing slash and no ``user:pass@`` — which is
    returned separately (it would otherwise sit in the scan root, every track
    path and the logs).  ``Https://Cloud.Example.com/dav`` stored as typed
    was not even recognised as a URL (``is_remote_path``) — its tracks were
    looked up on the local disk.  400 for anything but an http(s) URL with a
    host."""
    from urllib.parse import unquote, urlsplit, urlunsplit
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        raise HTTPException(400, f"Invalid WebDAV URL: {base_url}")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(400, "WebDAV URL must use http:// or https://")
    host = parts.hostname                       # urlsplit lowercases it
    if ":" in host:
        host = f"[{host}]"                      # IPv6 literal
    if port == {"http": 80, "https": 443}[parts.scheme]:
        port = None
    netloc = host + (f":{port}" if port else "")
    url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    url = url.rstrip("/")
    return (url, urlsplit(url), unquote(parts.username or ""),
            unquote(parts.password or ""))


def _scan_root_for_share(share: dict) -> str:
    # One definition, shared with the startup connect (main.py) — a copy there
    # without WebDAV left WebDAV shares unconnected after every restart.
    from soniqboom.core.filesource import scan_root_for_share
    return scan_root_for_share(share)


@router.get("/shares")
async def list_shares(_tok: str = Depends(_require_token)):
    """List configured network shares with connection status."""
    from soniqboom.config import load_local_conf
    from soniqboom.core.filesource import get_source

    conf = load_local_conf()
    shares = conf.get("network_shares", {})
    result = []
    from soniqboom.core.filesource import share_auth_key, share_retry_wait
    for share_id, share in shares.items():
        scan_root = _scan_root_for_share(share)
        source = get_source(scan_root)
        retry_in = share_retry_wait(share_auth_key(share))
        result.append({
            "id": share_id,
            "protocol": share.get("protocol"),
            "host": share.get("host"),
            "share": share.get("share", ""),
            "remote_path": share.get("remote_path", "/"),
            "username": share.get("username", ""),
            "alias": share.get("alias", ""),
            "auto_connect": share.get("auto_connect", True),
            "scan_root": scan_root,
            "connected": source is not None,
            # The server refused its credentials: not retried automatically
            # for ``auth_retry_in_s`` (Reconnect tries at once).
            "auth_refused": retry_in > 0,
            "auth_retry_in_s": int(retry_in),
        })
    return {"shares": result}


@router.post("/shares")
async def add_share(body: dict, _tok: str = Depends(_require_token)):
    """Add a network share — validates connectivity, encrypts credentials, starts scan."""
    from soniqboom.config import load_local_conf, save_local_conf
    from soniqboom.core.credentials import encrypt
    from soniqboom.core.filesource import create_source, register_source
    from soniqboom.core.scanner import start_remote_scan

    proto = (body.get("protocol") or "").strip().lower()
    host = (body.get("host") or "").strip()
    if proto not in ("smb", "ftp", "webdav", "webdavs", "httpindex"):
        raise HTTPException(400, "protocol must be 'smb', 'ftp', 'webdav', 'webdavs' "
                                 "or 'httpindex'")

    share_name = (body.get("share") or "").strip()
    remote_path = (body.get("remote_path") or "/").strip()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    alias = (body.get("alias") or "").strip()
    base_url = (body.get("base_url") or "").strip()

    if proto in ("webdav", "webdavs", "httpindex"):
        # WebDAV (and a web folder listing) identifies a share by its full base URL.  Validate the URL
        # shape and synthesize host / share / remote_path so downstream
        # code (scan_root, share-id) gets a uniform record.
        if not base_url:
            raise HTTPException(400, "base_url is required for WebDAV and web folders")
        # The scan root (and every track path ``<root>:<path>``) is the base
        # URL: stored with a lowercase scheme + host and without a trailing
        # slash, so the root boundary is always ``…/Music:/x`` rather than
        # ``…/Music/:/x``.
        base_url, parts, url_user, url_pass = _normalize_webdav_url(base_url)
        host        = parts.netloc
        remote_path = parts.path or "/"
        share_name  = ""
        if url_user and not username:           # credentials typed into the URL
            username, password = url_user, password or url_pass
    else:
        if not host:
            raise HTTPException(400, "host is required")
        if proto == "smb" and not share_name:
            raise HTTPException(400, "share name is required for SMB")

    # Look up existing shares once so the auto-id stays unique.
    from soniqboom.config import load_local_conf
    existing_shares = load_local_conf().get("network_shares", {})
    explicit_id = (body.get("id") or "").strip()
    share_id = explicit_id or _auto_share_id(
        proto, host, share_name, remote_path, existing_shares,
    )

    share_conf = {
        "protocol": proto,
        "host": host,
        "share": share_name,
        "remote_path": remote_path,
        "username": username,
        "password_enc": encrypt(password) if password else "",
        "alias": alias,
        "auto_connect": True,
    }
    if proto in ("webdav", "webdavs", "httpindex"):
        share_conf["base_url"] = base_url
    from soniqboom.core import catalogue as _catalogue
    from soniqboom.core.filesource import scan_root_for_share as _srfs
    try:
        _new_root = _srfs(share_conf).rstrip("/")
    except Exception:
        _new_root = ""
    if _new_root and any(_new_root.lower() == r["root"].lower() for r in _catalogue.roots()):
        raise HTTPException(409, "This folder is already in the library as a catalogue "
                                 "(Settings › Online collections).")
    scan_root = _scan_root_for_share(share_conf)

    try:
        source = create_source(share_conf, password=password)
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, source.is_dir, "/")
        if not ok:
            raise Exception(getattr(source, "last_error", None)
                            or "Root directory not accessible")
    except Exception as exc:
        raise HTTPException(502, f"Could not connect: {exc}")

    # New (or corrected) credentials: any refused-login back-off is over.
    from soniqboom.core.filesource import reset_share_backoff, share_auth_key
    reset_share_backoff(share_auth_key(share_conf))
    from soniqboom.core import removals
    removals.cancel(scan_root)              # (added again while its removal waits)
    register_source(scan_root, source)

    from soniqboom.config import save_local_conf
    conf = load_local_conf()
    shares = conf.get("network_shares", {})
    shares[share_id] = share_conf
    conf["network_shares"] = shares
    if alias:
        aliases = conf.get("folder_aliases", {})
        aliases[scan_root] = alias
        conf["folder_aliases"] = aliases
    written = save_local_conf(conf)
    if alias:
        settings.folder_aliases = dict(written.get("folder_aliases") or {})

    # Re-bind any orphaned scan_dir for this scan_root to the new share id.
    # Prior versions of `_auto_share_id` collided on host alone, so an existing
    # scan_dir may carry a stale `network_share_id` pointing at a share that
    # was overwritten. Update it so Reconnect/Delete in the UI work correctly.
    await upsert_scan_dir(scan_root, network_share_id=share_id, status="ok")
    # Background freshness polling for the new share (armed at startup for
    # the others) — without it new files only arrived after a restart.
    try:
        from soniqboom.core import remote_freshness
        await remote_freshness.add_share(scan_root)
    except Exception:
        log.exception("freshness.add_share failed for %s", scan_root)

    from soniqboom.api.library import _broadcast

    async def _progress_cb(p):
        await _broadcast({"event": "scan_progress", **p.to_dict()})

    _spawn_scan_task(
        start_remote_scan(share_id, scan_root, source, on_progress=_progress_cb),
        label=f"scan.remote[{scan_root}]",
    )

    return {"id": share_id, "scan_root": scan_root, "dirs": await list_scan_dirs()}


@router.delete("/shares")
async def remove_share(body: dict, _tok: str = Depends(_require_token)):
    """Remove a network share. Optionally purge tracks and clear cache.

    Handles orphaned scan_dir entries whose share was already removed
    from the config (e.g., after a previous partial cleanup).
    """
    from soniqboom.config import load_local_conf, save_local_conf
    from soniqboom.core.filesource import remove_source
    from soniqboom.core.remote_cache import get_cache

    share_id = (body.get("id") or "").strip()
    purge = _flag(body.get("purge_tracks", False))
    if not share_id:
        raise HTTPException(400, "id is required")

    conf = load_local_conf()
    shares = conf.get("network_shares", {})
    share = shares.pop(share_id, None)

    # Only delete the scan_dir whose path equals this share's actual scan_root.
    # Older versions iterated by `network_share_id` to find "orphaned" dirs,
    # but combined with the host-only id collision that produced cascading
    # deletes — removing one share would wipe every other share that had
    # collided on the same id. Bind deletion strictly to the computed
    # scan_root so siblings are never touched.
    scan_roots: list[str] = []
    if share:
        scan_roots.append(_scan_root_for_share(share))
    elif body.get("scan_root"):
        # Caller may pass an explicit scan_root to clean up an orphan whose
        # share record was already lost (e.g. previous partial cleanup).
        scan_roots.append(str(body["scan_root"]))

    if not scan_roots:
        raise HTTPException(404, f"Share '{share_id}' not found")

    if not share:
        log.info("Cleaning up orphaned scan dirs for share %s: %s", share_id, scan_roots)
    elif purge:
        # Gone for every listener now; disconnected and purged after the undo
        # window (``core/removals``).
        from soniqboom.core import removals
        for scan_root in scan_roots:
            await removals.begin(scan_root, share_id=share_id)
        return {"removed": share_id, "purging": True, "undo_s": removals.UNDO_S,
                "dirs": await list_scan_dirs(), "removing": removals.status()}

    aliases = conf.get("folder_aliases", {})
    for scan_root in scan_roots:
        remove_source(scan_root)
        try:
            from soniqboom.core import remote_freshness
            await remote_freshness.remove_share(scan_root)
        except Exception:
            log.exception("freshness.remove_share failed for %s", scan_root)
        await delete_scan_dir(scan_root)
        try:
            get_cache().invalidate_share(scan_root)
        except Exception:
            pass  # cache may not be initialised
        aliases.pop(scan_root, None)
        if purge:
            _spawn_scan_task(_bg_purge_tracks(scan_root), label=f"purge[{scan_root}]")

    conf["folder_aliases"] = aliases
    conf["network_shares"] = shares
    settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})

    return {"removed": share_id, "purging": purge, "dirs": await list_scan_dirs()}


@router.post("/shares/test")
async def test_share(body: dict, _tok: str = Depends(_require_token)):
    """Test connectivity to a network share without saving."""
    from soniqboom.core.filesource import create_source

    proto = (body.get("protocol") or "").strip().lower()
    host  = (body.get("host") or "").strip()
    base_url = (body.get("base_url") or "").strip()
    if proto in ("webdav", "webdavs", "httpindex"):
        if not base_url:
            raise HTTPException(400, "base_url is required for WebDAV and web folders")
        base_url, parts, url_user, url_pass = _normalize_webdav_url(base_url)
        host = parts.netloc
    if not proto or (proto not in ("webdav", "webdavs", "httpindex") and not host):
        raise HTTPException(400, "protocol and host are required")

    share_conf: dict = {
        "protocol":   proto,
        "host":       host,
        "share":      (body.get("share") or "").strip(),
        "remote_path": (body.get("remote_path") or "/").strip(),
        "username":   (body.get("username") or "").strip(),
    }
    if base_url:
        share_conf["base_url"] = base_url
    password = body.get("password") or ""
    if proto in ("webdav", "webdavs", "httpindex") and url_user and not share_conf["username"]:
        share_conf["username"], password = url_user, password or url_pass

    try:
        source = create_source(share_conf, password=password)
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, source.is_dir, "/")
        source.close()
        if not ok:
            raise Exception(getattr(source, "last_error", None)
                            or "Root directory not accessible")
    except Exception as exc:
        raise HTTPException(502, f"Connection failed: {exc}")

    return {"ok": True, "message": f"Connected to {host} via {proto.upper()}"}


@router.post("/shares/reconnect")
async def reconnect_share(body: dict, _tok: str = Depends(_require_token)):
    """Manually reconnect a disconnected share."""
    from soniqboom.config import load_local_conf
    from soniqboom.core.credentials import decrypt
    from soniqboom.core.filesource import create_source, register_source

    share_id = (body.get("id") or "").strip()
    if not share_id:
        raise HTTPException(400, "id is required")

    conf = load_local_conf()
    shares = conf.get("network_shares", {})
    share = shares.get(share_id)
    if not share:
        raise HTTPException(404, f"Share '{share_id}' not found")

    scan_root = _scan_root_for_share(share)
    password = decrypt(share.get("password_enc", "")) or ""
    # A manual Reconnect always tries now: it ends any refused-login back-off
    # of these credentials, and re-arms it when the server refuses again.
    from soniqboom.core.filesource import (
        is_auth_failure, note_share_auth_failure, reset_share_backoff, share_auth_key,
    )
    akey = share_auth_key(share)
    reset_share_backoff(akey)

    source = None
    try:
        source = create_source(share, password=password)
        loop = asyncio.get_running_loop()
        ok = await loop.run_in_executor(None, source.is_dir, "/")
        if not ok:
            raise Exception(getattr(source, "last_error", None)
                            or "Root directory not accessible")
    except Exception as exc:
        if is_auth_failure(exc) or getattr(source, "last_error_auth", False):
            note_share_auth_failure(akey, scan_root)
        if source is not None:
            try:
                source.close()
            except Exception:
                pass
        raise HTTPException(502, f"Reconnect failed: {exc}")

    register_source(scan_root, source)
    await upsert_scan_dir(scan_root, network_share_id=share_id, status="ok")

    return {"id": share_id, "connected": True, "scan_root": scan_root}


# ── FTP pool tuning ──────────────────────────────────────────────────────────
#
# The FTP pool is shared across all scan + stream work for a given
# (host, port, user, pass).  These endpoints let the operator:
#   1. See its current state + the auto-learned server cap
#   2. Tune the scan / stream worker budgets per share
#   3. Actively probe the server's cap (rare — usually the reactive
#      detector handles it; this is the "Test now" button)
#   4. Reset a learned cap after the operator changes the server config
#      ("I bumped MaxClientsPerHost to 30, stop throttling me").
#
# All endpoints share the same admin-token guard as the rest of /admin.

@router.get("/cache-stats")
async def cache_stats_endpoint(_tok: str = Depends(_require_token)):
    """Per-tier cache hit/miss telemetry for the cache-cascade visualization.

    Process-lifetime counters (reset on restart, not persisted).  See
    ``soniqboom/core/cache_stats.py``.  Returns ``{uptime_sec, tiers:{...}}``
    where each tier carries ``hits, misses, hit_rate, rate_1s, size``.
    The cascade viz uses ``hit_rate`` as each tier's real resolve
    probability and ``rate_1s`` to pace the particle drop cadence.
    """
    from soniqboom.core import cache_stats
    return cache_stats.snapshot()


@router.get("/ftp-pool/status")
async def ftp_pool_status(_tok: str = Depends(_require_token)):
    """Return per-server pool snapshots + persisted server caps.

    Critical: results are deduped by ``host:port``, NOT per share.  The
    underlying pool registry is keyed by ``(host, port, user, pass,
    encoding)`` — six shares on the same NAS share ONE pool, so the UI
    must render ONE card per server (listing the shares that use it),
    not one card per share (which previously made three "Save" buttons
    on the same pool race each other).
    """
    from soniqboom.config import load_local_conf
    from soniqboom.core import ftp_pool_config
    from soniqboom.core.filesource import (
        list_ftp_pool_status, _resolve_pool_size,
        _FTP_POOL_SCAN_DEFAULT, _FTP_POOL_STREAM_DEFAULT,
    )

    live = list_ftp_pool_status()
    detected = ftp_pool_config.get_all()
    live_by_label = {p["label"]: p for p in live}

    conf = load_local_conf() if isinstance(load_local_conf(), dict) else {}
    # Re-fetch unconditionally — the above guard is just to satisfy mypy.
    conf = load_local_conf() or {}
    shares = conf.get("network_shares", {}) if isinstance(conf, dict) else {}

    # Group shares by host:port.  Each group becomes one card.
    servers: dict[str, dict] = {}
    for share_id, share in shares.items():
        if not isinstance(share, dict): continue
        if share.get("protocol", "").lower() != "ftp": continue
        host = share.get("host", "")
        port = int(share.get("port", 21))
        label = f"{host}:{port}"
        entry = servers.setdefault(label, {
            "label": label, "host": host, "port": port, "shares": [],
        })
        entry["shares"].append({
            "share_id": share_id,
            "name":     share.get("name") or share_id,
            "alias":    share.get("alias") or "",
        })

    out: list[dict] = []
    for label, info in servers.items():
        host = info["host"]
        port = info["port"]
        max_size, _min, configured_total, det = _resolve_pool_size(host, port)
        # Read the canonical per-server config back from the conf so the
        # UI shows what's saved.  _resolve_pool_size folds the legacy
        # per-share fallback in, but for the UI we want to surface the
        # raw saved values so the sliders match disk state.
        pools_map = conf.get("ftp_pools") or {}
        pool_cfg = pools_map.get(label) if isinstance(pools_map, dict) else None
        auto_grow = False
        if isinstance(pool_cfg, dict):
            scan_budget   = int(pool_cfg.get("scan",   _FTP_POOL_SCAN_DEFAULT))
            stream_budget = int(pool_cfg.get("stream", _FTP_POOL_STREAM_DEFAULT))
            auto_grow     = bool(pool_cfg.get("auto_grow", False))
        else:
            # No saved value — derive from the folded total (covers the
            # legacy-per-share migration window: shows the inherited
            # values until the user saves and writes the canonical key).
            scan_budget   = max(1, configured_total - _FTP_POOL_STREAM_DEFAULT)
            stream_budget = _FTP_POOL_STREAM_DEFAULT
            # If configured_total came from a legacy share with a
            # different split, fold that back: configured_total - stream
            # might miscount.  Re-read legacy directly for accuracy.
            for s in shares.values():
                if not isinstance(s, dict): continue
                if s.get("host") != host or int(s.get("port", 21)) != port: continue
                if s.get("protocol", "").lower() != "ftp": continue
                legacy = s.get("ftp_pool")
                if isinstance(legacy, dict):
                    try:
                        scan_budget   = max(1, int(legacy.get("scan",   scan_budget)))
                        stream_budget = max(1, int(legacy.get("stream", stream_budget)))
                    except (TypeError, ValueError):
                        pass
                    break

        out.append({
            "label":            label,
            "host":             host,
            "port":             port,
            "shares":           info["shares"],   # list of {share_id, name, alias}
            "scan_budget":      scan_budget,
            "stream_budget":    stream_budget,
            "auto_grow":        auto_grow,
            "configured_total": scan_budget + stream_budget,
            "effective_max":    max_size,
            "detected_cap":     det,
            "live":             live_by_label.get(label),
            "defaults": {
                "scan":   _FTP_POOL_SCAN_DEFAULT,
                "stream": _FTP_POOL_STREAM_DEFAULT,
            },
        })
    # Stable order — alphabetical by label so the UI doesn't reshuffle
    # between refreshes.
    out.sort(key=lambda x: x["label"])
    return {"servers": out, "detected_caps": detected}


@router.put("/ftp-pool")
async def set_ftp_pool(body: dict, _tok: str = Depends(_require_token)):
    """Save per-server scan / stream pool budget.

    Body: ``{"host": str, "port": int, "scan": int, "stream": int}``.
    All four required.  The pair (host, port) identifies the actual
    physical pool — shares sharing those credentials share this
    configuration.  Values clamped to ``[1, 32]`` so a UI typo can't
    request 1000 connections.

    Storage is canonical at ``conf["ftp_pools"]["{host}:{port}"]``.
    Any legacy per-share ``ftp_pool`` fields under matching shares are
    REMOVED so the two sources can't disagree on the next read.

    Resizes the live pool live — in-flight borrows complete on the
    old size; the next ones see the new ceiling.
    """
    from soniqboom.config import load_local_conf, save_local_conf
    from soniqboom.core.filesource import reload_ftp_pool_sizes

    host = (body.get("host") or "").strip()
    if not host:
        raise HTTPException(400, "host is required")
    try:
        port   = int(body.get("port", 21))
        scan   = max(1, min(32, int(body.get("scan",   6))))
        stream = max(1, min(32, int(body.get("stream", 2))))
    except (TypeError, ValueError):
        raise HTTPException(400, "port / scan / stream must be integers")
    # Auto-grow toggle: when on, the pool's keepalive loop attempts to
    # add one extra connection per cycle (while there's saturation)
    # and bumps the configured scan budget on success.  Off by default
    # — user must opt in per-server because some shared NAS appliances
    # treat over-the-cap probes as abuse.
    auto_grow = _flag(body.get("auto_grow", False))

    label = f"{host}:{port}"
    conf = load_local_conf()
    if not isinstance(conf, dict):
        conf = {}

    pools_map = conf.get("ftp_pools")
    if not isinstance(pools_map, dict):
        pools_map = {}
    # Preserve (or accept) the per-server "browse" lane budget introduced with
    # the dedicated interactive-listing lane.  The UI may not send it yet, so
    # fall back to any existing value, then the default of 1 — never drop it.
    _prev = pools_map.get(label) if isinstance(pools_map.get(label), dict) else {}
    pools_map[label] = {
        "scan":      scan,
        "stream":    stream,
        "browse":    max(1, int(body.get("browse", _prev.get("browse", 1)))),
        "auto_grow": auto_grow,
    }
    conf["ftp_pools"] = pools_map

    # Strip any legacy per-share ``ftp_pool`` fields for this host:port
    # so a future read can't get confused between two sources of truth.
    shares = conf.get("network_shares", {})
    if isinstance(shares, dict):
        for s in shares.values():
            if not isinstance(s, dict): continue
            if s.get("host") != host: continue
            if int(s.get("port", 21)) != port: continue
            s.pop("ftp_pool", None)
        conf["network_shares"] = shares

    save_local_conf(conf)
    changes = reload_ftp_pool_sizes()
    return {
        "host":      host,
        "port":      port,
        "label":     label,
        "scan":      scan,
        "stream":    stream,
        "auto_grow": auto_grow,
        "applied":   changes,
    }


@router.put("/shares/{share_id}/ftp-pool")
async def set_share_ftp_pool_legacy(
    share_id: str, body: dict, _tok: str = Depends(_require_token),
):
    """Legacy alias: resolve the share to host:port then delegate to
    the canonical per-server endpoint above.

    Kept so an already-loaded UI from before this fix doesn't 404 on
    save.  New frontend code should hit ``PUT /admin/ftp-pool`` with
    ``{host, port, scan, stream}`` directly.
    """
    from soniqboom.config import load_local_conf

    conf = load_local_conf()
    share = (conf.get("network_shares") or {}).get(share_id) if isinstance(conf, dict) else None
    if not share:
        raise HTTPException(404, f"Share '{share_id}' not found")
    if share.get("protocol", "").lower() != "ftp":
        raise HTTPException(400, "FTP pool tuning only applies to FTP shares")

    return await set_ftp_pool({
        "host":   share.get("host", ""),
        "port":   int(share.get("port", 21)),
        "scan":   body.get("scan",   6),
        "stream": body.get("stream", 2),
    }, _tok=_tok)


@router.post("/ftp-pool/reset-cap")
async def ftp_pool_reset_cap(body: dict, _tok: str = Depends(_require_token)):
    """Forget the learned server cap for a share's host:port.

    Use after changing the FTP server's MaxClients setting upward —
    next borrow falls back to the user-configured budget without the
    old (low) auto-clamp.

    Body: ``{"share_id": "..."}`` or ``{"host": "...", "port": 21}``.
    """
    from soniqboom.config import load_local_conf
    from soniqboom.core import ftp_pool_config
    from soniqboom.core.filesource import reload_ftp_pool_sizes

    host, port = _resolve_host_port_from_body(body)
    if not host:
        raise HTTPException(400, "share_id (or host + port) is required")

    removed = ftp_pool_config.reset_detected_cap(host, port)
    # Grow the live pool back up to the user-configured budget.
    changes = reload_ftp_pool_sizes()
    return {
        "host":     host,
        "port":     port,
        "removed":  removed,
        "applied":  changes,
    }


@router.post("/ftp-pool/probe-cap")
async def ftp_pool_probe_cap(body: dict, _tok: str = Depends(_require_token)):
    """Actively probe the FTP server's concurrent-client cap.

    Opens connections one at a time up to ``max_probe`` (default 16)
    until the server rejects with too-many-clients.  Records the cap as
    one below the highest successful count; resizes the live pool to
    match.

    Body: either ``{"share_id": "..."}`` or ``{"host": "...", "port": 21}``
    (host+port resolves to a matching configured FTP share to borrow its
    credentials — the probe must authenticate, and shares to the same
    host:port share a credential pool).  Optional ``"max_probe": int``
    (default 16; capped at 32).

    SECURITY: only run this when no scan or stream is active — the
    probe will eat scan slots while it works.
    """
    from soniqboom.config import load_local_conf
    from soniqboom.core.credentials import decrypt
    from soniqboom.core import ftp_pool_config
    from soniqboom.core.filesource import (
        _build_ftp_factory, reload_ftp_pool_sizes,
    )

    conf = load_local_conf()
    share = _resolve_ftp_share_from_body(body, conf)
    if not share:
        raise HTTPException(
            404,
            "No matching FTP share found — provide share_id, or the host"
            " (and port) of a configured FTP share.",
        )
    if share.get("protocol", "").lower() != "ftp":
        raise HTTPException(400, "Probe only applies to FTP shares")

    host = share["host"]
    port = int(share.get("port", 21))
    username = share.get("username", "") or "anonymous"
    password = decrypt(share.get("password_enc", "")) or ""
    encoding = "utf-8"
    max_probe = max(2, min(32, int(body.get("max_probe", 16))))

    factory = _build_ftp_factory(host, port, username, password, encoding)
    opened: list = []
    detected = None
    found_limit = False   # True only if the probe was actually REJECTED
    last_error = ""
    try:
        for n in range(1, max_probe + 1):
            try:
                # Run the connect in a thread so we don't block the loop
                # for the full TCP+LOGIN round trip (~100-300 ms × N).
                conn = await asyncio.to_thread(factory)
                opened.append(conn)
            except Exception as exc:
                # The factory's own retry loop already handled transient
                # errors; landing here means the rejection was permanent
                # (which is exactly what "too many clients" looks like).
                last_error = f"{type(exc).__name__}: {exc}"
                # The n-th open was REJECTED while the previous n-1 are still
                # held (opened isn't drained until the finally) — so the server
                # accepted n-1 concurrent and the cap is n-1, NOT n.  This
                # matches the reactive path (record_too_many_clients stores
                # observed_in_use-1) and the no-rejection floor branch (which
                # stores len(opened)); storing n over-reported by one and, once
                # F1 pins it, froze that too-high value so an out-of-band
                # health-check connection using the reserved headroom slot
                # would trip 421/530 forever.  Floor at 1 (a first-connection
                # rejection ⇒ hard saturation).
                detected = max(1, n - 1)
                found_limit = True
                break
        else:
            # Made it to max_probe without rejection — this is only a FLOOR
            # (the server tolerates AT LEAST max_probe), NOT the real limit.
            detected = max_probe
    finally:
        for conn in opened:
            try:
                conn.quit()
            except Exception:
                try: conn.close()
                except Exception: pass

    if detected is not None:
        # Pin only when we actually FOUND the limit (got rejected).  A no-
        # rejection floor is recorded decay-eligible so the AIMD recovery can
        # still creep it toward the configured budget — pinning a floor as an
        # authoritative ceiling would strand the pool below the real limit.
        ftp_pool_config.set_detected_cap(host, port, detected, manual=found_limit)

    changes = reload_ftp_pool_sizes()
    return {
        "host":       host,
        "port":       port,
        "detected":   detected,
        "last_error": last_error or None,
        "applied":    changes,
    }


def _resolve_host_port_from_body(body: dict) -> tuple[str, int]:
    """Pull (host, port) from a body that's either ``{share_id}`` or
    ``{host, port}``.  Returns ``("", 21)`` if nothing usable.
    """
    sid = (body.get("share_id") or "").strip()
    if sid:
        from soniqboom.config import load_local_conf
        share = load_local_conf().get("network_shares", {}).get(sid)
        if share:
            return share.get("host", ""), int(share.get("port", 21))
    return (body.get("host") or "").strip(), int(body.get("port", 21))


def _resolve_ftp_share_from_body(body: dict, conf: dict) -> dict | None:
    """Resolve the FTP share to operate on from a body that is either
    ``{share_id}`` or ``{host[, port]}``.

    With an explicit ``share_id`` the share is looked up directly.  With
    ``host`` (and optional ``port``, default 21) we return the first
    configured FTP share matching that host:port — the probe needs a share to
    borrow credentials from, and shares to the same endpoint share a pool.
    Returns ``None`` when nothing matches.
    """
    shares = conf.get("network_shares", {})
    sid = (body.get("share_id") or "").strip()
    if sid:
        return shares.get(sid)
    host = (body.get("host") or "").strip()
    if not host:
        return None
    try:
        port = int(body.get("port", 21) or 21)
    except (TypeError, ValueError):
        port = 21
    for s in shares.values():
        if (s.get("protocol", "").lower() == "ftp"
                and s.get("host", "") == host
                and int(s.get("port", 21) or 21) == port):
            return s
    return None


# ── Renderers ────────────────────────────────────────────────────────────────

# Exec-probeable plain-binary renderers: (key, settings.<attr>).  Shared by the
# admin panel (below) and the startup health probe (main.py) so both agree on
# what "present but broken" means.  ffmpeg has its own richer feature-probe; gme
# is an in-process libgme binding; ym2wav/hvl2wav build on first use — none has a
# standalone binary to exec here.
_PROBE_RENDERER_SPECS = (
    ("sidplayfp", "sidplayfp_path"), ("fluidsynth", "fluidsynth_path"),
    ("openmpt123", "openmpt123_path"), ("uade123", "uade123_path"),
    ("adplay", "adplay_path"), ("psgplay", "psgplay_path"),
    ("sc68", "sc68_path"), ("zxtune123", "zxtune123_path"),
    ("kssrender", "kssrender_path"), ("dsfrender", "dsfrender_path"),
    ("milkyrender", "milkyrender_path"), ("mlrender", "mlrender_path"),
    ("mdxrender", "mdxrender_path"), ("gt2reloc", "gt2reloc_path"),
    ("sunvoxrender", "sunvoxrender_path"), ("furnace", "furnace_path"),
    ("xmprender", "xmprender_path"), ("sawteethrender", "sawteethrender_path"),
    ("soundmonrender", "soundmonrender_path"), ("midirender", "midirender_path"),
)


# Renderer keys whose program goes by another name on PATH: the names looked
# up, in order (install.sh and the image install Furnace's headless build as
# furnace-headless; a "furnace" on PATH is Furnace the tracker, which plays
# FamiTracker modules too).
_RENDERER_BINARIES = {"furnace": ("furnace-headless", "furnace")}


def which_renderer(key: str) -> "str | None":
    """The program of renderer ``key`` on PATH (``_RENDERER_BINARIES``)."""
    for name in _RENDERER_BINARIES.get(key, (key,)):
        found = shutil.which(name)
        if found:
            return found
    return None


async def probe_renderer_runs(path: str) -> bool | None:
    """Does the binary actually LOAD and start?  ``probe_renderer``'s
    verdict alone."""
    return (await probe_renderer(path))[0]


async def probe_renderer(path: str) -> "tuple[bool | None, str]":
    """``(runs, output)``: does the binary actually LOAD and start, and what
    its ``--version`` printed (stdout + stderr; "" when it printed nothing
    or didn't run).  ``runs``:  ``installed`` only means the
    file is present — a prebuilt/from-source binary whose shared libs were
    upgraded out from under it (e.g. Homebrew bumped boost under a from-source
    zxtune123 → dyld symbol-not-found abort) still passes ``is_file()``.  Exec the
    binary and watch for a dynamic-LOADER failure (aborted before it ran → killed
    by a signal / negative returncode, or a loader banner on stderr).  A plain
    non-zero exit (a tool with no ``--version`` printing usage) still means it
    LOADED → True.  ``None`` when there's nothing to probe.  MUST use
    ``forksafe.spawn`` (no fork) — ``subprocess.run`` fork()s unsafely from a
    Core-Foundation process on macOS (see the ffmpeg probe below)."""
    if not path:
        return None, ""
    # Furnace writes a config folder under HOME even for --version: it runs
    # with a temp HOME of its own (removed after).
    home = (tempfile.mkdtemp(prefix="sbfurnace") if Path(path).name.startswith("furnace")
            else None)
    try:
        return await _probe_renderer_in(path, home)
    finally:
        if home:
            shutil.rmtree(home, ignore_errors=True)


def _furnace_env(home: str) -> dict:
    """The environment Furnace runs in with the temp home ``home``: HOME
    there and no XDG_CONFIG_HOME (Furnace puts its config folder there
    before HOME)."""
    env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
    env["HOME"] = home
    env["CFFIXED_USER_HOME"] = home     # (macOS: Application Support follows it, not HOME)
    return env


async def _probe_renderer_in(path: str, home: "str | None") -> "tuple[bool | None, str]":
    """``probe_renderer``'s run of ``path --version`` (with HOME ``home``
    when given)."""
    try:
        proc = await forksafe.spawn(
            path, "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **({"env": _furnace_env(home)} if home else {}),
        )
    except (FileNotFoundError, PermissionError, OSError):
        return False, ""
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=4)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        return True, ""                    # started and kept running → it loaded fine
    if proc.returncode is not None and proc.returncode < 0:
        return False, ""                   # killed by a signal → loader abort
    text = out.decode("utf-8", "replace") + err.decode("utf-8", "replace")
    blob = text.lower()
    return not any(m in blob for m in (
        "dyld", "symbol not found", "error while loading shared librar",
        "image not found", "cannot open shared object",
    )), text


# The version each renderer's ``--version`` (ffmpeg: ``-version``) states —
# the first match of its pattern; any other binary: the first version-like
# token.  ``renderer_version``.
_VERSION_PATTERNS = {
    "ffmpeg": r"ffmpeg version\s+(\S+)",
    "sidplayfp": r"sidplayfp\s+v?(\d[\w.\-]*)",
    "fluidsynth": r"version\s+(\d[\w.\-]*)",
    "openmpt123": r"openmpt123\s+v?(\d[\w.\-]*)",
    "uade123": r"uade123\s+v?(\d[\w.\-]*)",
    "adplay": r"adplay\S*\s+v?(\d[\w.\-]*)",
    "oplvoices": r"oplvoices\s+v?(\d[\w.\-]*)",
    "psgplay": r"version\s+v?(\d[\w.\-]*)",
    "sc68": r"version\s+v?(\d[\w.\-]*)",
    "zxtune123": r"zxtune123\s+(r\d\w*)",
    "kssrender": r"kssrender\s+v?(\d[\w.\-]*)",
    "dsfrender": r"dsfrender\s+v?(\d[\w.\-]*)",
    "milkyrender": r"milkyrender\s+v?(\d[\w.\-]*)",
    "mlrender": r"mlrender\s+v?(\d[\w.\-]*)",
    "mdxrender": r"mdxrender\s+v?(\d[\w.\-]*)",
    "sunvoxrender": r"sunvoxrender\s+v?(\d[\w.\-]*)",
    "furnace": r"Furnace version\s+v?(\d+(?:\.\d+)*)",
    "xmprender": r"xmprender\s+v?(\d[\w.\-]*)",
    "sawteethrender": r"sawteethrender\s+v?(\d[\w.\-]*)",
    "soundmonrender": r"soundmonrender\s+v?(\d[\w.\-]*)",
}
_VERSION_ANY = r"(?<![\w.])v?(\d+(?:\.\d+)+[\w.\-+]*|r\d+\w*)"


def renderer_version(name: str, text: str) -> "tuple[str, str]":
    """``(version, detail)`` from renderer ``name``'s version output: the
    version it states ("" when none is found) and the lines that state it
    (the line with the version and any other naming a library), for a
    tooltip.  Pure."""
    # (Furnace logs its start — "[debug] …", "[trace] …", in ANSI colour —
    # before it states its version: colours stripped, log lines skipped)
    text = re.sub(r"\x1b\[[0-9;]*m", "", text or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.lower().startswith("warning")
             and not re.match(r"\[(trace|debug|info|warning|error)\]", ln, re.IGNORECASE)][:8]
    # Any version-like token only on the first two lines, and never in usage
    # or option text (a default value is no version).
    head = [ln for ln in lines[:2]
            if "usage" not in ln.lower() and not ln.startswith("-")]
    for pat, scan in ((_VERSION_PATTERNS.get(name), lines), (_VERSION_ANY, head)):
        if not pat:
            continue
        for ln in scan:
            m = re.search(pat, ln, re.IGNORECASE)
            if m:
                detail = [ln[:200]] + [o[:200] for o in lines
                                       if o is not ln and re.search(r"\blib\w+\s+v?\d", o)]
                return m.group(1)[:40], "\n".join(detail[:3])
    return "", ""


async def _run_for_output(path: str, *args: str) -> "tuple[bool, str]":
    """``(exit 0, stdout + stderr)`` of ``path args`` (10 s at most)."""
    try:
        proc = await forksafe.spawn(
            path, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except (FileNotFoundError, PermissionError, OSError):
        return False, ""
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        return False, ""
    return proc.returncode == 0, (out.decode("utf-8", "replace")
                                  + err.decode("utf-8", "replace"))


async def validate_renderers() -> "dict[str, dict]":
    """Full exec-probe of every plain-binary renderer — the eight in
    ``_PROBE_RENDERER_SPECS`` plus ffmpeg — for the startup health summary.
    Returns ``{name: {"path": str, "status": "ok"|"broken"|"missing"}}``.  Each is
    resolved via its configured ``*_path`` setting when that names an existing
    file, else via PATH (ffmpeg's default setting is the literal ``"ffmpeg"``,
    i.e. PATH); ``broken`` means present but fails to LOAD — the zxtune123/boost
    and sidplayfp/libsidplayfp orphan class.  gme (in-process libgme binding) and
    ym2wav/hvl2wav (compiled on first use) have no standalone binary to probe here
    and are validated at use time."""
    resolved: "dict[str, str]" = {}
    for name, attr in list(_PROBE_RENDERER_SPECS) + [("ffmpeg", "ffmpeg_path")]:
        configured = getattr(settings, attr, "") or ""
        if name == "ffmpeg" and configured == "ffmpeg":
            configured = ""                       # the literal default means "use PATH"
        path = configured if (configured and Path(configured).is_file()) else which_renderer(name)
        resolved[name] = path or ""
    names = list(resolved)
    results = await asyncio.gather(
        *(probe_renderer_runs(resolved[n]) if resolved[n] else _none() for n in names)
    )
    out: "dict[str, dict]" = {}
    for name, runs in zip(names, results):
        path = resolved[name]
        out[name] = {"path": path,
                     "status": "missing" if not path else ("ok" if runs else "broken")}
    return out


async def renderer_label(key: "str | None") -> "str | None":
    """``"<renderer> <version>"`` for the renderer ``key`` (a Settings →
    Renderers key, ``stream.renderer_key_for``) as it is installed now — the
    name alone when it states no version; None for no key.  Runs it once
    (``--version``) for a plain binary."""
    if not key:
        return None
    if key == "gme":
        from soniqboom.core import gme_render
        v = gme_render.lib_version()
        return f"libgme {v}" if v else "libgme"
    if key in ("ym2wav", "hvl2wav"):
        return key
    attr = dict(_PROBE_RENDERER_SPECS).get(key) or (key == "oplvoices" and "oplvoices_path")
    if not attr:
        return key
    configured = getattr(settings, attr, "") or ""
    path = configured if (configured and Path(configured).is_file()) else which_renderer(key)
    if not path:
        return key
    runs, text = await probe_renderer(path)
    v = renderer_version(key, text)[0] if runs else ""
    return f"{key} {v}" if v else key


async def _none():
    """Awaitable that yields ``None`` (for a renderer with no resolved path)."""
    return None


@router.get("/skip-short-coverage")
async def skip_short_coverage(_tok: str = Depends(_require_token)):
    """How many retro tunes have a known length — what "Skip short tunes"
    can act on — and how many known tunes each choice would pass by
    (core/skip_rules.coverage)."""
    from soniqboom.core import skip_rules
    from soniqboom.core.store import get_store
    tracks = list(get_store()._tracks.values())       # (a stable list for the thread)
    return await asyncio.to_thread(skip_rules.coverage, tracks)


@router.get("/mt32")
async def mt32_roms(path: "str | None" = None, _tok: str = Depends(_require_token)):
    """The MT-32 ROM folder's state (``stream.mt32_rom_state``): the saved
    folder's, or with ``path`` that of a folder typed but not saved yet —
    ``{"state": "not_set" | "invalid" | "ok", "error"?, "machine"?,
    "control"?, "pcm"?}``.  SoniqBoom ships no ROMs; libmt32emu identifies the
    user's images by content."""
    from soniqboom.api.stream import mt32_rom_state
    folder = settings.mt32_rom_dir if path is None else str(path).strip()
    if len(folder) > 4096:
        raise HTTPException(422, "That path is too long.")
    return await asyncio.to_thread(mt32_rom_state, folder)


@router.get("/renderers")
async def check_renderers(_tok: str = Depends(_require_token)):
    """Check which format renderers are installed."""

    def _check(configured: str, binary_name: str) -> dict:
        if configured:
            found = Path(configured).is_file()
            return {"installed": found, "path": configured}
        path = shutil.which(binary_name)
        return {"installed": path is not None, "path": path or ""}

    # Augment the ffmpeg check with the encoder/demuxer feature audit so
    # the admin UI can surface "bundled ffmpeg missing — refetch?" when
    # the running binary lacks libmp3lame/libvorbis or DSD demuxers.
    # User reported (2026-05-23): Amperfy DSF playback emitted silence
    # because Homebrew's stock ffmpeg can demux DSF but cannot encode to
    # MP3 — libmp3lame isn't in the default bottle.
    ff_check = _check(
        settings.ffmpeg_path if settings.ffmpeg_path != "ffmpeg" else "",
        "ffmpeg",
    )
    try:
        import subprocess as _sub
        bin_ = settings.ffmpeg_path or "ffmpeg"
        if ff_check.get("installed"):
            import types
            async def _probe(arg: str):
                # Retry once: a single ffmpeg spawn can transiently time out or
                # be killed under heavy scan load (many concurrent ffmpeg
                # processes + FTP I/O).  A flaked probe must NOT be read as
                # "the binary lacks codecs" — that produced a scary, WRONG
                # "bundled ffmpeg is missing everything" banner + a needless
                # re-download prompt for a perfectly healthy binary.
                #
                # MUST use forksafe.spawn, NOT subprocess.run: on macOS a
                # fork() from a Core-Foundation-initialised process segfaults in
                # subprocess._execute_child — both on the main thread (which also
                # STARVED the event loop, stalling an in-flight /admin/reindex
                # index refill so ``_tag_format`` stayed cleared-but-empty and
                # format filters returned 0) AND from a worker thread (so
                # ``asyncio.to_thread`` does not help — see scanner.py:882).
                # forksafe.spawn starts it without a fork (posix_spawn) and never
                # blocks the loop; it's the same pattern used everywhere else here.
                for _ in range(2):
                    try:
                        proc = await forksafe.spawn(
                            bin_, "-hide_banner", arg,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                    except (FileNotFoundError, OSError):
                        return None
                    try:
                        out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
                    except asyncio.TimeoutError:
                        try:
                            proc.kill()
                            await proc.wait()
                        except ProcessLookupError:
                            pass
                        continue
                    if proc.returncode == 0:
                        return types.SimpleNamespace(
                            stdout=out.decode("utf-8", "replace"),
                            stderr=err.decode("utf-8", "replace"),
                            returncode=0,
                        )
                return None

            _ok, _text = await _run_for_output(ff_check.get("path") or bin_, "-version")
            _v, _d = renderer_version("ffmpeg", _text)
            if _v:
                ff_check["version"], ff_check["version_detail"] = _v, _d
            r  = await _probe("-formats")
            r2 = await _probe("-encoders")
            fmts    = (r.stdout or "").lower() if r else ""
            enc_out = ((r2.stdout or "") + (r2.stderr or "")) if r2 else ""
            # A successful probe always emits a large table (hundreds of rows);
            # empty / short output or a non-zero exit means we couldn't really
            # run the binary, NOT that it lacks features.  Distinguish the two.
            probe_ok = len(fmts) > 2000 and len(enc_out) > 500
            if probe_ok:
                # ffmpeg -formats rows are "<flags> <name> <long name>", e.g.
                # " D  dsf   DSD Stream File".  The flag field is 2 chars (D/E,
                # blank when absent) and the whitespace width varies, so split
                # on whitespace runs instead of matching a fixed column layout —
                # the old " d   {d} " (3-space) check never matched ffmpeg's
                # 2-space output and reported every DSD demuxer as missing.
                def _has_demuxer(name: str) -> bool:
                    for _ln in fmts.splitlines():
                        _parts = _ln.split()
                        # flag token is column 0 after whitespace-split; the demux
                        # bit is its first char ("d", "de" → demux; "e" → mux-only).
                        if len(_parts) >= 2 and _parts[1] == name and _parts[0][:1] == "d":
                            return True
                    return False
                demuxers_ok = all(_has_demuxer(d) for d in ("dsf", "iff", "wsd"))
                encoders_present = {
                    name: name in enc_out
                    for name in ("libmp3lame", "libvorbis", "libopus",
                                 "flac", "aac")
                }
                missing = [k for k, v in encoders_present.items() if not v]
                if not demuxers_ok:
                    missing.insert(0, "dsd-demuxers")
                ff_check["demuxers_ok"]   = demuxers_ok
                ff_check["encoders"]      = encoders_present
                ff_check["missing"]       = missing
                ff_check["fully_capable"] = (not missing)
            else:
                # Couldn't probe — report UNVERIFIED (fully_capable = None) so
                # the UI shows no scary "missing" banner.  The startup resolver
                # already trusts a bundled binary that executes, so a flaked
                # probe here doesn't change which binary is in use.
                ff_check["probe_failed"]  = True
                ff_check["fully_capable"] = None
                ff_check["missing"]       = []
                log.warning(
                    "ffmpeg feature probe could not run %s (transient under "
                    "load) — reporting unverified, not missing.", bin_,
                )
            # Whether a bundled copy exists alongside — informs the UI
            # whether to offer "Use bundled" vs "Download bundled".
            bundled_path = Path(get_data_dir()) / "bin" / "ffmpeg"
            ff_check["bundled_present"] = bundled_path.is_file()
            ff_check["bundled_path"]    = str(bundled_path)
            ff_check["using_bundled"]   = (
                ff_check.get("path") == str(bundled_path)
            )
    except Exception:
        log.exception("ffmpeg feature probe failed")

    def _check_gme() -> dict:
        """GME status mirrors _render_gme's preference order: in-process
        libgme first, then the (rare) CLI.  ffmpeg-with-libgme also works
        as a render fallback but isn't probed here — by the time it
        matters, one of the first two is virtually always present."""
        from soniqboom.core import gme_render
        if gme_render.is_available():
            lib = gme_render.lib_path()
            out = {"installed": True,
                   "path": f"in-process libgme ({lib or gme_render.lib_name()})"}
            ver = gme_render.lib_version()
            if ver:
                out["version"], out["version_detail"] = ver, f"libgme {ver}"
            return out
        return _check(settings.gme_path, "gme")

    # Bundled compile-on-first-use engines (HivelyTracker, StSound).  Available
    # if EITHER a pre-built binary is present — on PATH (baked into a multi-stage
    # Docker image) or already compiled into the data dir — OR a compiler is on
    # hand to build one on first use.  The PATH check must mirror the playback
    # path (``_ensure_hvl2wav``/``_ensure_ym2wav`` in api/stream.py), which uses
    # ``shutil.which`` first; without it the slim Docker image (pre-built binary,
    # no compiler) wrongly reported these as missing while they play fine.
    def _bundled(binary_name: str, compilers: tuple, kind: str) -> dict:
        """A bundled engine: on the PATH, built in the data folder, or built on
        first use with one of ``compilers`` (a ``kind`` compiler: hvl2wav is C,
        ym2wav C++)."""
        from soniqboom.config import get_data_dir
        import shutil as _sh
        pre = _sh.which(binary_name)
        if pre:
            return {"installed": True, "path": pre, "version": "bundled"}
        built = get_data_dir() / "native" / binary_name
        if built.exists():
            return {"installed": True, "path": str(built), "version": "bundled"}
        cc = next((c for c in compilers if _sh.which(c)), None)
        return {"installed": bool(cc), **({"version": "bundled"} if cc else {}),
                "path": f"(builds on first use{'' if cc else f' — NO {kind} compiler found'})"}

    _status = {
        "ffmpeg": ff_check,
        "sidplayfp": _check(settings.sidplayfp_path, "sidplayfp"),
        "fluidsynth": _check(settings.fluidsynth_path, "fluidsynth"),
        "openmpt123": _check(settings.openmpt123_path, "openmpt123"),
        # QA M5/MN1 2026-07-02: the panel showed green while these 501'd.
        "uade123": _check(settings.uade123_path, "uade123"),
        # gme: the render path PREFERS the in-process libgme ctypes binding
        # (core/gme_render.py) — a standalone `gme` CLI almost never exists
        # (Homebrew's game-music-emu ships only the library), so probing
        # the CLI alone showed ✗ on hosts where chiptunes play fine.
        "gme": _check_gme(),
        "adplay": _check(settings.adplay_path, "adplay"),
        "psgplay": _check(settings.psgplay_path, "psgplay"),
        "sc68": _check(settings.sc68_path, "sc68"),
        "zxtune123": _check(settings.zxtune123_path, "zxtune123"),
        "kssrender": _check(settings.kssrender_path, "kssrender"),
        "dsfrender": _check(settings.dsfrender_path, "dsfrender"),
        "milkyrender": _check(settings.milkyrender_path, "milkyrender"),
        "mlrender": _check(settings.mlrender_path, "mlrender"),
        "mdxrender": _check(settings.mdxrender_path, "mdxrender"),
        "gt2reloc": _check(settings.gt2reloc_path, "gt2reloc"),
        "sunvoxrender": _check(settings.sunvoxrender_path, "sunvoxrender"),
        # (``which_renderer``: furnace-headless, else a "furnace" on PATH)
        "furnace": (_check(settings.furnace_path, "furnace")
                    if settings.furnace_path else
                    {"installed": bool(which_renderer("furnace")),
                     "path": which_renderer("furnace") or ""}),
        "xmprender": _check(settings.xmprender_path, "xmprender"),
        "sawteethrender": _check(settings.sawteethrender_path, "sawteethrender"),
        "soundmonrender": _check(settings.soundmonrender_path, "soundmonrender"),
        "midirender": _check(settings.midirender_path, "midirender"),
        # Clean keys — they double as the frontend's element-id suffixes
        # (renderer-icon-<key>); the "bundled" note lives in the label.
        "ym2wav": _bundled("ym2wav", ("c++", "clang++", "g++"), "C++"),
        "hvl2wav": _bundled("hvl2wav", ("cc", "clang", "gcc"), "C"),
    }
    # ``installed`` only means the file exists.  Actually EXEC the plain-binary
    # renderers so a present-but-broken one (dyld/loader failure — e.g. a
    # prebuilt zxtune123 orphaned by a Homebrew boost bump) reports runs:false
    # and shows red in the UI instead of a false ✓.  ffmpeg carries its own
    # richer feature-probe above; gme is the in-process libgme binding and
    # ym2wav/hvl2wav build on first use, so none of those has a standalone binary
    # to run here.  Probed concurrently with a short timeout, so the added
    # latency is one slow probe, not their sum.
    _probe_keys = [
        k for k in ("sidplayfp", "fluidsynth", "openmpt123", "uade123",
                    "adplay", "psgplay", "sc68", "zxtune123", "kssrender",
                    "dsfrender", "milkyrender", "mlrender", "mdxrender",
                    "gt2reloc", "sunvoxrender", "furnace", "xmprender", "sawteethrender",
                    "soundmonrender", "midirender")
        if _status[k].get("installed") and _status[k].get("path")
    ]
    if _probe_keys:
        # Defensive: probing is best-effort UI enrichment — an unexpected escape
        # (a transport error, or CancelledError on client disconnect mid-probe)
        # must not 500 the whole panel.  Leave ``runs`` unset on failure.
        try:
            _runs = await asyncio.gather(
                *(probe_renderer(_status[k]["path"]) for k in _probe_keys)
            )
            for _k, (_r, _text) in zip(_probe_keys, _runs):
                if _r is not None:
                    _status[_k]["runs"] = _r
                _v, _d = renderer_version(_k, _text) if _r else ("", "")
                if _v:
                    _status[_k]["version"], _status[_k]["version_detail"] = _v, _d
        except Exception:
            log.debug("renderer run-probe failed", exc_info=True)
    return _status


# ── Bundled ffmpeg installer ────────────────────────────────────────────────

@router.post("/ffmpeg/fetch")
async def admin_fetch_ffmpeg(_tok: str = Depends(_require_token)):
    """Download / refresh the bundled ffmpeg with full DSD + lossy-encoder
    support.  Same code path as the ``soniqboom fetch-ffmpeg`` CLI command —
    centralised here so the admin UI can offer a one-click "Re-download
    ffmpeg" affordance when the runtime probe finds an incomplete binary.

    Returns a JSON envelope that's safe to surface in the UI; the long
    download itself runs on a worker thread so the request doesn't block
    the event loop for the ~10 s the fetch takes on a fast LAN.
    """
    import asyncio as _asyncio
    from soniqboom.core import netpolicy
    if netpolicy.blocked():
        raise HTTPException(503, "Offline mode is on — ffmpeg can't be downloaded")
    try:
        from scripts.fetch_ffmpeg import install as _ff_install, _default_dest
    except ImportError:
        # Wheel install — the script ships beside the package.
        try:
            from soniqboom.scripts.fetch_ffmpeg import install as _ff_install, _default_dest  # type: ignore
        except ImportError:
            raise HTTPException(500, "fetch_ffmpeg helper not found in install tree.")

    loop = _asyncio.get_running_loop()

    def _do_install() -> dict:
        dest_dir = _default_dest()
        # ``force=True`` so a stale (older version) bundled binary gets
        # overwritten — operators expect the button to actually refresh,
        # not no-op when a binary already exists.
        log.info("admin/ffmpeg/fetch: re-downloading bundled ffmpeg into %s (force=True)…",
                 dest_dir)
        result = _ff_install(dest_dir=dest_dir, force=True)
        path = str(result.get("path") if isinstance(result, dict) else result)
        log.info("admin/ffmpeg/fetch: bundled ffmpeg installed at %s", path)
        return {"ok": True, "path": path, "dest": str(dest_dir)}

    try:
        res = await loop.run_in_executor(None, _do_install)
    except Exception as exc:
        log.exception("admin/ffmpeg/fetch failed")
        raise HTTPException(502, f"Download failed: {exc}")

    # Re-probe the binary so the runtime ``settings.ffmpeg_path`` points
    # at the newly-installed bundled copy without requiring a full server
    # restart.  We mutate in-memory only — the operator can pin via
    # config later if they want this to persist past restart-with-config
    # changes (it already persists by virtue of the file being on disk).
    try:
        from pathlib import Path as _P
        bundled = _P(get_data_dir()) / "bin" / "ffmpeg"
        if bundled.is_file():
            settings.ffmpeg_path = str(bundled)
            res["active_path"] = str(bundled)
    except Exception:
        pass

    return res


# ── Soundfonts ───────────────────────────────────────────────────────────────

def _safe_soundfont_filename(name: str, *, require_ext: bool = True) -> str:
    """Reject path-traversal attempts in caller-supplied soundfont filenames.

    Returns the basename of *name* after validating it has no path separators,
    parent traversal, or hidden-file prefix.  Normalises to Unicode NFC so
    macOS HFS+/APFS round-tripping (which stores NFD on disk) doesn't make
    delete fail-to-match what upload wrote.  Raises HTTP 400 otherwise.
    """
    import unicodedata

    if not name:
        raise HTTPException(400, "Soundfont name is required")
    name = unicodedata.normalize("NFC", name)
    # Reject anything that isn't a plain filename.  Path separators, parent
    # traversal, NULs, and leading dots all map to "give me a file outside
    # the soundfonts directory" attacks.
    if "/" in name or "\\" in name or "\x00" in name:
        raise HTTPException(400, "Invalid soundfont name")
    base = os.path.basename(name)
    if base != name or base in ("", ".", "..") or base.startswith("."):
        raise HTTPException(400, "Invalid soundfont name")
    if require_ext and not base.lower().endswith((".sf2", ".sf3")):
        raise HTTPException(400, "Only .sf2 and .sf3 files are accepted")
    return base


@router.get("/soundfonts")
async def list_soundfonts(_tok: str = Depends(_require_token)):
    """List all soundfonts in the soundfonts directory."""
    from soniqboom.config import get_soundfonts_dir, get_active_soundfont, missing_soundfont

    import unicodedata

    sf_dir = get_soundfonts_dir()
    active = get_active_soundfont()
    missing = missing_soundfont()
    # Filesystem listings on HFS+ are NFD-form while config-derived names
    # round-trip through ``_safe_soundfont_filename`` (NFC).  Normalise both
    # sides before comparing so the active flag isn't wrong on case-folded
    # or decomposed Unicode.
    active_name = unicodedata.normalize("NFC", active.name) if active else None

    fonts = []
    for f in sorted(sf_dir.iterdir()):
        if f.suffix.lower() in (".sf2", ".sf3") and f.is_file():   # (not a dangling link)
            display_name = unicodedata.normalize("NFC", f.name)
            fonts.append({
                "name": display_name,
                "size": f.stat().st_size,
                "active": display_name == active_name,
                "path": str(f),
            })
    # ``missing``: the chosen SoundFont's path when it can't be found — MIDI
    # tunes then refuse to play rather than use another SoundFont.
    return {"soundfonts": fonts, "active": active_name, "missing": missing}


@router.post("/soundfonts/active")
async def set_active_soundfont(body: dict, _tok: str = Depends(_require_token)):
    """Set the active soundfont by filename."""
    from soniqboom.config import get_soundfonts_dir, save_local_conf, load_local_conf

    name = _safe_soundfont_filename(body.get("name", ""))
    sf_path = get_soundfonts_dir() / name
    if not sf_path.exists():
        raise HTTPException(404, f"Soundfont '{name}' not found")

    conf = load_local_conf()
    if "renderers" not in conf:
        conf["renderers"] = {}
    conf["renderers"]["soundfont_path"] = str(sf_path)
    save_local_conf(conf)
    settings.soundfont_path = str(sf_path)
    return {"active": name}


@router.post("/soundfonts/upload")
async def upload_soundfont(
    file: UploadFile = File(...),
    _tok: str = Depends(_require_token),
):
    """Upload a .sf2/.sf3 soundfont file.

    Writes to a sibling ``.partial`` first and ``os.replace``s onto the
    final path so a truncated/aborted upload can't leave a half-written
    file at ``dest`` (FluidSynth would happily load it and segfault).
    """
    from soniqboom.config import get_soundfonts_dir

    safe_name = _safe_soundfont_filename(file.filename or "")
    sf_dir = get_soundfonts_dir()
    dest = sf_dir / safe_name
    # Per-call unique tmp filename so two concurrent uploads of the same
    # ``foo.sf2`` don't both write to ``foo.sf2.partial`` and clobber each
    # other before the ``os.replace`` swap.
    tmp = dest.with_suffix(dest.suffix + f".{os.getpid()}.{secrets.token_hex(4)}.partial")

    try:
        async with aiofiles.open(tmp, "wb") as f:
            while chunk := await file.read(65536):
                await f.write(chunk)
        await asyncio.to_thread(os.replace, str(tmp), str(dest))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {"name": safe_name, "size": dest.stat().st_size}


@router.delete("/soundfonts/{name}")
async def delete_soundfont(name: str, _tok: str = Depends(_require_token)):
    """Delete a soundfont file."""
    from soniqboom.config import get_soundfonts_dir

    safe_name = _safe_soundfont_filename(name)
    sf_path = get_soundfonts_dir() / safe_name
    if not sf_path.exists():
        raise HTTPException(404, f"Soundfont '{safe_name}' not found")
    sf_path.unlink()
    return {"deleted": safe_name}


@router.post("/soundfonts/download")
async def download_known_soundfont(body: dict, _tok: str = Depends(_require_token)):
    """Download a well-known soundfont by name or URL."""
    url = body.get("url", "")
    name = body.get("name", "")
    if not url:
        raise HTTPException(400, "url and name required")
    from soniqboom.core import netpolicy
    if netpolicy.blocked(url):
        raise HTTPException(503, "Offline mode is on — the SoundFont can't be downloaded")
    return await fetch_soundfont(url, name)


def _soundfont_deadline(length: "int | None") -> float:
    """How long a whole SoundFont download may take: at least an hour, and
    as long as ``length`` bytes take at 16 KB/s (+ 10 min) — MuseScore
    General's 216 MB ~3.9 h; 4 h when the host names no length.  (A transfer
    that stalls ends sooner: httpx's 300 s read timeout.)"""
    if not length:
        return 4 * 3600.0
    return max(3600.0, 600.0 + length / 16384)


def _soundfont_ready(tmp: Path) -> None:
    """Make the downloaded ``tmp`` the SoundFont itself, or raise ValueError
    (what is wrong): a ZIP gives its largest ``.sf2`` — its largest ``.sf3``
    when it has none (GeneralUser GS ships as one — a ZIP saved as ``.sf2``
    fails every MIDI render with "renderer exited with status 255"); then
    the file must be a SoundFont (``RIFF`` … ``sfbk``: SF2, or SF3, whose
    samples are Vorbis inside the same form) — a host's HTML page (a bot
    check, a moved file) or an SF2Pack (``sfpk``, which FluidSynth refuses)
    is never kept."""
    import shutil
    import zipfile
    if zipfile.is_zipfile(tmp):
        try:
            with zipfile.ZipFile(tmp) as zf:
                names = zf.namelist()
                members = ([m for m in names if m.lower().endswith(".sf2")]
                           or [m for m in names if m.lower().endswith(".sf3")])
                if not members:
                    raise ValueError("The downloaded archive contains no .sf2 / .sf3 SoundFont.")
                member = max(members, key=lambda m: zf.getinfo(m).file_size)
                out_tmp = tmp.with_name(tmp.name + ".x")
                try:
                    with zf.open(member) as src, open(out_tmp, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.replace(out_tmp, tmp)
                finally:
                    out_tmp.unlink(missing_ok=True)
        except zipfile.BadZipFile:
            raise ValueError("The downloaded SoundFont archive is corrupt.")
    with open(tmp, "rb") as fh:
        head = fh.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"sfbk":
        what = ("an SF2Pack, which FluidSynth can't read (it reads .sf2 and .sf3)"
                if head[8:12] == b"sfpk" else "not a SoundFont (.sf2 / .sf3)")
        raise ValueError(f"The downloaded file is {what}.")


async def fetch_soundfont(url: str, name: str) -> dict:
    """Download the SoundFont at ``url`` into the SoundFonts folder as
    ``name`` (``_safe_soundfont_filename``) — Settings' download, and a
    setup request's (``core/setup_requests``).  Into a temp file first,
    renamed onto ``name`` only when complete and a SoundFont 2
    (``_soundfont_ready``; 422 otherwise): a download cut off part-way, or a
    page in its place, never leaves a broken SoundFont there (FluidSynth may
    crash on one).  The whole download within ``_soundfont_deadline`` of its
    length (504).  A ``name`` that is a link (the Docker image's own General MIDI
    SoundFont, ``config.seed_default_soundfont``) is never written through:
    409 while it leads to a file, a dead link is replaced.
    ``{"name", "size"}``."""
    from soniqboom.config import get_soundfonts_dir

    safe_name = _safe_soundfont_filename(name)
    sf_dir = get_soundfonts_dir()
    dest = sf_dir / safe_name
    if dest.is_symlink():
        if dest.exists():
            raise HTTPException(409, f"{safe_name} is already there (the image's own SoundFont)")
        dest.unlink(missing_ok=True)
    tmp = dest.with_name(f".{safe_name}.{os.getpid()}.{secrets.token_hex(4)}.partial")

    t0 = time.monotonic()

    async def _get() -> None:
        async with httpx.AsyncClient(follow_redirects=True, timeout=300) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                try:
                    length = int(resp.headers.get("content-length") or 0)
                except ValueError:
                    length = 0
                limit = _soundfont_deadline(length)

                async def body() -> None:
                    async with aiofiles.open(tmp, "wb") as f:
                        async for chunk in resp.aiter_bytes(65536):
                            await f.write(chunk)
                try:
                    await asyncio.wait_for(body(), max(0.0, limit - (time.monotonic() - t0)))
                except asyncio.TimeoutError:
                    m = max(1, int(limit // 60))
                    raise HTTPException(
                        504, f"The SoundFont download took longer than {m} minute"
                             f"{'' if m == 1 else 's'} (the link is too slow for it).")
    try:
        await _get()
        try:
            await asyncio.to_thread(_soundfont_ready, tmp)
        except ValueError as e:
            raise HTTPException(422, str(e))
        await asyncio.to_thread(os.replace, str(tmp), str(dest))
    finally:
        tmp.unlink(missing_ok=True)
    return {"name": safe_name, "size": dest.stat().st_size}


# ── Disk usage stats ─────────────────────────────────────────────────────────

def _dir_size(path: Path) -> int:
    """Return total size (bytes) of a directory tree.

    ``os.scandir`` returns cached file/dir-type info per entry so we avoid
    the two ``stat()`` calls that ``rglob`` + ``is_file()`` + ``stat()``
    triggered per file — on a 170K-thumb art cache that's ~340K syscalls
    cut to ~170K, plus a tight C-level recursion.
    """
    if not path.exists():
        return 0

    def _walk(p: str) -> int:
        total = 0
        try:
            with os.scandir(p) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            total += _walk(entry.path)
                    except OSError:
                        continue
        except (PermissionError, FileNotFoundError, OSError):
            pass
        return total

    try:
        return _walk(str(path))
    except Exception:
        return -1


# Short-TTL memo for the expensive dir-tree walks (see disk_usage).  Re-walking
# the (up to ~170K-thumb) art cache on every poll cost ~1–2s; the Settings panel
# polls this, so cache the three sizes for a minute.
_disk_usage_memo: dict = {"sizes": None, "at": 0.0}
_DISK_USAGE_TTL = 60.0


@router.get("/disk-usage")
async def disk_usage(_tok: str = Depends(_require_token)):
    """Return disk usage for data, art cache, soundfonts."""
    from soniqboom.config import get_art_cache_dir, get_soundfonts_dir, get_data_dir
    import asyncio
    import time as _time

    art_dir = get_art_cache_dir()
    sf_dir = get_soundfonts_dir()
    data_dir = get_data_dir()

    # The dir-tree walks are the only slow part; memoize just those for a short
    # TTL.  The cheap live stats below (remote cache, track count) stay fresh.
    now = _time.monotonic()
    memo = _disk_usage_memo
    if memo["sizes"] is not None and (now - memo["at"]) < _DISK_USAGE_TTL:
        data_size, art_size, sf_size = memo["sizes"]
    else:
        loop = asyncio.get_event_loop()
        data_size, art_size, sf_size = await asyncio.gather(
            loop.run_in_executor(None, _dir_size, data_dir),
            loop.run_in_executor(None, _dir_size, art_dir),
            loop.run_in_executor(None, _dir_size, sf_dir),
        )
        memo["sizes"] = (data_size, art_size, sf_size)
        memo["at"] = now

    # Remote cache stats (cheap — just sums the in-memory index)
    from soniqboom.core.remote_cache import get_cache
    try:
        rc = get_cache()
        rc_size = rc.total_size()
        rc_count = rc.entry_count()
        rc_max_mb = rc.max_mb
    except Exception:
        rc_size, rc_count, rc_max_mb = 0, 0, 2048

    return {
        "data_dir": data_size,
        "data_dir_path": str(data_dir),
        "art_cache": art_size,
        "art_cache_path": str(art_dir),
        "soundfonts": sf_size,
        "soundfonts_path": str(sf_dir),
        "remote_cache": rc_size,
        "remote_cache_files": rc_count,
        "remote_cache_max_mb": rc_max_mb,
        "track_count": get_store().track_count(),
    }


# ── Cache management ─────────────────────────────────────────────────────────

def _purge_art_dir(*, keep_online: bool = False) -> tuple[int, list[str]]:
    """Recursively unlink every file in the on-disk art cache directory.

    Returns ``(removed_count, error_samples)``.  Continues on individual
    ``unlink`` failures so one locked/permission-denied file doesn't abort the
    whole clear.  Shared by the clear-art endpoint and the ``use_folder_art``
    settings change (both need a full art re-evaluation on next request).
    ``keep_online``: the online covers (``online/``, core/online_cover.py),
    the game box covers (``igdb/``, core/igdb_cover.py) and the CSDb answers
    (``csdb/``, core/csdb.py) stay — they depend on no setting of the tracks'
    own covers; otherwise they go too and what the server holds of them in
    memory is forgotten."""
    from soniqboom.config import get_art_cache_dir
    from soniqboom.core import csdb, gen_cover, igdb_cover
    art_dir = get_art_cache_dir()
    online_dir = os.path.join(str(art_dir), "online")
    kept_dirs = {online_dir, os.path.join(str(art_dir), "igdb"), os.path.join(str(art_dir), "csdb")}
    count = 0
    errors: list[str] = []

    def _scan_and_unlink(d: str) -> None:
        nonlocal count
        try:
            with os.scandir(d) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            try:
                                os.unlink(entry.path)
                                count += 1
                            except OSError as exc:
                                # Basename-only — the directory portion is
                                # operator-private layout, not useful in
                                # the response, and used to leak full
                                # paths through the admin endpoint.
                                errors.append(
                                    f"{entry.name}: {exc.strerror or 'error'}"
                                )
                        elif entry.is_dir(follow_symlinks=False):
                            if keep_online and entry.path in kept_dirs:
                                continue
                            _scan_and_unlink(entry.path)
                    except OSError:
                        continue
        except (PermissionError, FileNotFoundError, OSError):
            return

    if not keep_online:
        online_cover.forget_all()               # (queued lookups too: they would store into the gap)
        igdb_cover.forget_all()
    _scan_and_unlink(str(art_dir))
    gen_cover.forget_all()
    if not keep_online:
        online_cover.forget_all()               # (an answer noted while the files went)
        igdb_cover.forget_all()
        csdb.forget_all()
    # What each folder holds (core/folder_art_index) lives in the same folder
    # and was just removed; forget it in memory too, so "this folder has no
    # image" is found out again under the new rule.
    from soniqboom.core import folder_art_index
    folder_art_index.forget_all()
    return count, errors


@router.post("/cache/clear-art")
async def clear_art_cache(_tok: str = Depends(_require_token)):
    """Clear the artwork cache directory.

    Continues on individual ``unlink`` failures so a single locked or
    permission-denied file doesn't abort the whole clear (which previously
    surfaced as a 500 even though most files had been removed already).
    """
    from soniqboom.config import get_art_cache_dir
    art_dir = get_art_cache_dir()
    count, errors = _purge_art_dir()
    # The on-disk pass above removed the positive thumbnails AND the ``.absent``
    # sentinels, but the in-memory negative cache (``store._art_absent``) is a
    # separate layer the serve path checks FIRST — so without this, a track
    # marked absent earlier in this process keeps returning the placeholder
    # after a "clear image cache" until the next restart.  Clear it too so every
    # track is genuinely re-evaluated (embedded + folder art) on next request.
    get_store().clear_art_absent()
    # Open pages remember which rows have no cover (``POST /api/art/status``,
    # js/cover_status.js) and which covers they hold: they ask again.
    try:
        from soniqboom.api.library import _broadcast
        await _broadcast({"event": "art_refresh"})
    except Exception:                                   # noqa: BLE001
        log.debug("art_refresh not sent", exc_info=True)
    out: dict = {"cleared": count, "path": str(art_dir)}
    if errors:
        out["failed"] = len(errors)
        out["failed_samples"] = errors[:5]
        # Operator-side diagnostic trail — the response only carries the
        # first 5 sample failures, so log the full count + sample so the
        # admin doesn't have to guess what couldn't be removed.
        log.warning(
            "clear-art: %d files could not be removed (e.g. %s)",
            len(errors), "; ".join(errors[:5]),
        )
    return out


@router.post("/cache/clear-waveforms")
async def clear_waveforms(_tok: str = Depends(_require_token)):
    """Clear all waveform data."""
    cleared = get_store().clear_waveforms()
    return {"cleared": cleared}


@router.post("/cache/clear-aggregations")
async def clear_aggregation_cache(_tok: str = Depends(_require_token)):
    """Clear the in-memory aggregation cache."""
    from soniqboom.api.library import invalidate_agg_cache
    invalidate_agg_cache()
    return {"cleared": True}


@router.post("/cache/clear-lyrics")
async def clear_lyrics_cache_ep(_tok: str = Depends(_require_token)):
    """Empty the resolved-lyrics cache (Settings › Storage & backup › Other caches).
    The next LYRICS open re-resolves online — use this if a track cached a
    wrong or stale match."""
    from soniqboom.api.tracks import clear_lyrics_cache
    return {"cleared": clear_lyrics_cache()}


@router.post("/cache/clear-remote")
async def clear_remote_cache(_tok: str = Depends(_require_token)):
    """Clear all cached remote audio files."""
    from soniqboom.core.remote_cache import get_cache
    try:
        count = get_cache().clear_all()
    except Exception:
        count = 0
    return {"cleared": count}


@router.get("/cache/conversion")
async def get_conversion_cache_stats(_tok: str = Depends(_require_token)):
    """Return conversion-cache fill stats for the Settings → Renderers panel."""
    from soniqboom.core.conversion_cache import cache_stats
    return await cache_stats()


@router.get("/cache/conversion/stream")
async def stream_conversion_cache_stats(_tok: str = Depends(_require_token)):
    """Server-Sent Events stream of cache-fill stats.

    Frontends open one EventSource while the Settings → Renderers panel is
    visible.  Pushes a fresh stats payload every 2 seconds plus an
    immediate snapshot on connect.  Lets the fill bar animate in real time
    as a playlist warms the cache without polling.
    """
    from fastapi.responses import StreamingResponse
    from soniqboom.core.conversion_cache import cache_stats
    import json as _json

    async def _gen():
        # Heartbeat budget: 60 s before the connection idle-closes from
        # the client end (uvicorn defaults).  We push every 2 s anyway,
        # so the heartbeat doubles as data.
        while True:
            try:
                stats = await cache_stats()
            except Exception:
                stats = {"error": "cache_stats failed"}
            yield f"data: {_json.dumps(stats)}\n\n"
            await asyncio.sleep(2.0)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            # nginx-style hint to disable buffering for SSE.
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/cache/clear-conversion")
async def clear_conversion_cache(
    types: str = "all",
    _tok: str = Depends(_require_token),
):
    """Clear conversion-cache entries.

    ``types`` is a comma-separated list of any FORMAT_TYPES key
    (``sid`` / ``midi`` / ``tracker`` / ``uade`` / ``hvl`` / ``gme`` /
    ``adlib`` / ``imf`` / ``sndh`` / ``ym`` / ``sc68`` / ``psf`` /
    ``transcoded``), or ``all``.  Unknown names are silently dropped by
    ``clear_cache``.  The Settings UI typically sends ``transcoded``
    only — that lets a user reclaim DSD/ALAC disk without losing the
    (much more expensive to regenerate) chip-music renders."""
    from soniqboom.core.conversion_cache import clear_cache
    selected = None if types == "all" else [t.strip() for t in types.split(",") if t.strip()]
    return await clear_cache(selected)


@router.post("/cache/clear-zip-extract")
async def clear_zip_extract_cache(_tok: str = Depends(_require_token)):
    """Clear the per-track extracted-from-ZIP audio cache.

    The cache is owned by ``stream.py`` — it has both an in-memory index and
    on-disk files under ``<data_dir>/zip-extracts/``, populated whenever a file
    inside a ZIP is played (extracting the member is expensive, especially for
    nested ZIPs, so the extracted bytes are kept on disk until eviction).

    Delegates to :func:`soniqboom.api.stream.clear_zip_extract_cache`, which
    drops the in-memory index, resets the byte counter, and unlinks the on-disk
    files while honouring read-pins (an actively-streamed member is deferred,
    not yanked mid-Range).
    """
    from soniqboom.api.stream import clear_zip_extract_cache as _clear
    return await _clear()


# ── Log viewer ───────────────────────────────────────────────────────────────

@router.get("/logs")
async def get_logs(
    lines: int = 200,
    _tok: str = Depends(_require_admin_session),
):
    """Return the most recent *lines* from soniqboom.log.

    A signed-in admin only, also on a fresh install (the log holds the
    first-run setup code); the code is masked in the lines all the same.

    Uses an efficient tail-read: seeks backwards from EOF so we never load
    the entire file into memory regardless of rotation size.
    """
    from soniqboom.config import get_data_dir
    log_file = get_data_dir() / "log" / "soniqboom.log"

    if not log_file.exists():
        return {"lines": ["Log file not found."], "count": 1}

    try:
        # Read tail efficiently — 8 KB covers ~80-120 typical log lines.
        # Double the chunk if we didn't get enough lines.
        chunk = max(8192, lines * 120)   # ~120 bytes per line estimate
        size = log_file.stat().st_size
        with open(log_file, "rb") as f:
            f.seek(max(0, size - chunk))
            if f.tell() > 0:
                f.readline()  # skip partial first line
            raw = f.read().decode("utf-8", errors="replace")
        result = [ln for ln in raw.split("\n") if ln][-lines:]
    except Exception as exc:
        result = [f"Error reading log: {exc}"]

    # Credential query strings (Subsonic p/t/s, apiKey, stream tokens) are
    # redacted at READ time too: the access-log filter only cleans lines
    # written since it existed, and never sees a URL another logger printed.
    from soniqboom.core.log_control import redact_query
    result = [redact_query(ln) if "?" in ln else ln for ln in result]
    result = [_SETUP_CODE_RE.sub(r"\1****-****-****", ln) if "setup code" in ln or "#setup=" in ln
              else ln for ln in result]
    return {"lines": result, "count": len(result)}


# (the code itself, and in the setup link of the same line: core/setup_code.setup_url)
_SETUP_CODE_RE = re.compile(r"(setup code: |#setup=)[A-Z2-7]{4}-[A-Z2-7]{4}-[A-Z2-7]{4}")


# ── HVSC integration ─────────────────────────────────────────────────────────

@router.get("/hvsc/status")
async def hvsc_status(_tok: str = Depends(_require_token)):
    """Report whether HVSC is currently configured and how many entries
    the database has loaded.  Used by the Renderers tab status pill."""
    from soniqboom.core import hvsc_download
    from soniqboom.core.hvsc import get_hvsc
    h = get_hvsc()
    if not hvsc_download.busy():
        # (parses several MB: off the loop — and not again by every poll of
        # a check under way, whose apply reads the documents itself)
        await asyncio.to_thread(h._ensure_loaded)
    try:
        from soniqboom.core import online_hvsc
        online = online_hvsc.fallback_active()
    except Exception:                                   # noqa: BLE001
        online = False
    return {
        "enabled":     h.is_configured(),
        # The online HVSC collection's documents are no folder of the user's
        # own: the path field stays empty and the status says where they are.
        "docs_path":   "" if online else (str(h._docs_path) if h._docs_path else ""),
        "source":      "online" if online else ("folder" if h.is_configured() else ""),
        # The card's choice (Download from the internet / Local folder) and
        # the download's state (last check, HVSC release date, error, next).
        "source_setting": settings.hvsc_source,
        "local_path":  settings.hvsc_docs_path or "",
        "download":    hvsc_download.status(),
        "songlengths": len(h._songlengths),
        "stil":        len(h._stil),
    }


@router.post("/hvsc/download-now")
async def hvsc_download_now(_tok: str = Depends(_require_token)):
    """"Check now" for the downloaded HVSC documents (``core/hvsc_download``):
    one conditional download from the HVSC mirror, started at once in the
    background — ``{"started": True, "job": n}`` (its progress in
    ``/hvsc/status`` → ``download.progress``), ``{"busy": True}`` while a
    check runs, or ``{"error": …}`` when none can run."""
    from soniqboom.core import hvsc_download
    return hvsc_download.check_now()


@router.post("/hvsc/cleanup-orphans")
async def hvsc_cleanup_orphans(_tok: str = Depends(_require_token)):
    """Remove scan dirs that an older release auto-imported from the
    HVSC tree.

    Prior to the in-place HVSC re-extract, clicking "Re-extract SID
    metadata" routed through ``start_scan(parent_dirs_of_all_SIDs)``,
    which had the side effect of *registering* every one of those parent
    directories as a scan root via ``upsert_scan_dir``.  Users ended up
    with dozens of ``/.../MUSICIANS/<letter>/<artist>/`` rows in their
    library folder list.

    Heuristic for "orphaned": the path is a subdirectory of the
    configured HVSC root (parent of DOCUMENTS) AND every track under it
    has format == SID.  That keeps any folder the user *explicitly*
    added (e.g. their own SID collection that happens to live under
    HVSC too) safe — provided it has at least one non-SID file, which
    the heuristic detects.  When in doubt we err on the side of keeping
    the dir; the operator can hand-Remove the rest.
    """
    from soniqboom.core.hvsc import get_hvsc
    from soniqboom.core.store import get_store
    hvsc = get_hvsc()
    if not hvsc.is_configured() or not hvsc._docs_path:
        return {"removed": 0, "message": "HVSC isn't configured — nothing to clean."}
    hvsc_root = hvsc._docs_path.parent.resolve()
    try:
        hvsc_root_str = str(hvsc_root)
    except Exception:
        return {"removed": 0, "message": "HVSC root unresolvable — clean up manually."}

    store = get_store()
    all_dirs = await list_scan_dirs()
    # Map scan_root → list of formats under it (lowercased).
    formats_by_root: dict[str, set[str]] = {}
    for t in store.all_track_metas():
        p = t.get("path") or ""
        # Skip remote tracks; they can't live under an HVSC root.
        if is_remote_path(p):
            continue
        for sd in all_dirs:
            sdp = sd.get("path") or ""
            if not sdp or is_remote_path(sdp):
                continue
            if p == sdp or p.startswith(sdp.rstrip("/") + "/"):
                formats_by_root.setdefault(sdp, set()).add(
                    str(t.get("format", "")).upper(),
                )

    candidates: list[str] = []
    for sd in all_dirs:
        sdp = sd.get("path") or ""
        if not sdp:
            continue
        if is_remote_path(sdp):
            continue
        try:
            sdp_abs = str(Path(sdp).resolve())
        except Exception:
            continue
        # Must live UNDER the HVSC root (not the HVSC root itself — the
        # user may legitimately want their HVSC root as a scan dir).
        if sdp_abs == hvsc_root_str:
            continue
        if not sdp_abs.startswith(hvsc_root_str.rstrip("/") + "/"):
            continue
        # Only remove if every track under this dir is a SID — anything
        # else suggests the user mixed in their own content.
        fmts = formats_by_root.get(sdp, set())
        if fmts and fmts == {"SID"}:
            candidates.append(sdp)

    if not candidates:
        return {"removed": 0, "message": "No orphaned HVSC scan dirs found."}

    # Reuse the existing remove path for each — keeps alias / scan_dir
    # bookkeeping consistent.
    from soniqboom.config import load_local_conf, save_local_conf
    conf = load_local_conf()
    aliases = conf.get("folder_aliases", {})
    removed: list[str] = []
    for path in candidates:
        await delete_scan_dir(path)
        aliases.pop(path, None)
        removed.append(path)
    conf["folder_aliases"] = aliases
    settings.folder_aliases = dict(save_local_conf(conf).get("folder_aliases") or {})
    return {
        "removed": len(removed),
        "paths":   removed,
        "message": (
            f"Removed {len(removed)} scan dir(s) that older releases "
            f"auto-imported from the HVSC tree."
        ),
    }


@router.post("/hvsc/rescan-sids")
async def hvsc_rescan_sids(_tok: str = Depends(_require_token)):
    """Re-apply HVSC durations + STIL to every SID track in the library.

    The scanner is incremental (skips unchanged files), and SID extraction runs
    in spawn worker processes whose HVSC singleton is unconfigured — so this
    MAIN-process pass is where HVSC data actually gets applied.  It joins the
    cached whole-file MD5 (``sid_md5``) against the HVSC index, reloading the
    databases first so an updated release is reflected.  We also clear the
    scanner's HVSC probe cache so a freshly-dropped DOCUMENTS folder is
    re-detected on the next scan.
    """
    from soniqboom.core import hvsc_download
    from soniqboom.core.hvsc import get_hvsc
    from soniqboom.core.hvsc_apply import apply_hvsc_to_library, loaded_counts
    from soniqboom.core.scanner import reset_hvsc_probe_cache
    if not get_hvsc().is_configured():
        reset_hvsc_probe_cache()
        return await apply_hvsc_to_library(reload=True)     # (its "not configured" answer)
    if hvsc_download.busy():
        # (one pass at a time: the running one — a download's apply or an
        # earlier click — already joins the documents onto every SID)
        return {"busy": True, "updated": 0,
                "message": "The HVSC database is being applied already — see its progress above."}
    reset_hvsc_probe_cache()
    # Its progress is the HVSC card's (``hvsc_download.progress``).
    job = hvsc_download.apply_started(kind="reextract")
    try:
        res = await apply_hvsc_to_library(reload=True,
                                          progress=hvsc_download.apply_reporter(job))
    except BaseException as exc:
        hvsc_download.apply_failed(exc, job=job)
        raise
    hvsc_download.apply_finished(res, job=job, **loaded_counts())
    return res


# ── Settings panel ───────────────────────────────────────────────────────────

def _skip_short_secs() -> int:
    from soniqboom.core import skip_rules
    return skip_rules.short_secs()


def _offline_mode() -> str:
    from soniqboom.core import availability
    return availability.mode()


def _unplayable_mode() -> str:
    from soniqboom.core import availability
    return availability.unplay_mode()


# Render options (2.3.0, core/render_options.py): renderers.* keys, validated.
_RENDER_OPTION_KEYS = ("amiga_resampler", "stereo_width", "tracker_loops", "tracker_fade",
                       "chip_loops", "chip_fade", "sid_fade")


def _normalize_render_option(key: str, val):
    """A render option's value as ``core/render_options`` reads it."""
    from soniqboom.core import render_options as ro
    if key == "amiga_resampler":
        return ro.normalize_amiga(val)
    if key == "stereo_width":
        return ro.normalize_width(val)
    if key.endswith("_loops"):
        return ro.normalize_loops(val)
    return ro.normalize_fade(val, allow_default=key != "sid_fade")


def _render_options_settings() -> dict:
    from soniqboom.core import render_options as ro
    return {"amiga_resampler": ro.amiga_resampler(),
            "stereo_width": ro.stereo_width(),
            "tracker_loops": ro.loops("tracker"), "tracker_fade": ro.fade("tracker"),
            "chip_loops": ro.loops("chip"), "chip_fade": ro.fade("chip"),
            "sid_fade": ro.fade("sid")}


@router.get("/settings")
async def get_settings(_tok: str = Depends(_require_token)):
    """Return current application settings (safe subset)."""
    from soniqboom.config import load_local_conf
    from soniqboom.core.data import folder_dedup_enabled, get_config
    from soniqboom.core import log_control
    from soniqboom.api.tracks import lyrics_cache_size as _lyrics_cache_size
    conf = load_local_conf()
    return {
        "server": conf["server"],
        "renderers": {
            "sidplayfp_path": settings.sidplayfp_path,
            "fluidsynth_path": settings.fluidsynth_path,
            "openmpt123_path": settings.openmpt123_path,
            "soundfont_path": settings.soundfont_path,
            "soundfonts_dir": settings.soundfonts_dir,
            "sid_default_duration": settings.sid_default_duration,
            "psgplay_path": settings.psgplay_path,
            "sc68_path": settings.sc68_path,
            "zxtune123_path": settings.zxtune123_path,
            "kssrender_path": settings.kssrender_path,
            "dsfrender_path": settings.dsfrender_path,
            "milkyrender_path": settings.milkyrender_path,
            "mlrender_path": settings.mlrender_path,
            "mdxrender_path": settings.mdxrender_path,
            "gt2reloc_path": settings.gt2reloc_path,
            "sunvoxrender_path": settings.sunvoxrender_path,
            "furnace_path": settings.furnace_path,
            "xmprender_path": settings.xmprender_path,
            "sawteethrender_path": settings.sawteethrender_path,
            "soundmonrender_path": settings.soundmonrender_path,
            "midirender_path": settings.midirender_path,
            "midi_synth": settings.midi_synth,
            "game_midi_synth": settings.game_midi_synth,
            "mt32_rom_dir": settings.mt32_rom_dir,
            "uade123_path": settings.uade123_path,
            "gme_path": settings.gme_path,
            "adplay_path": settings.adplay_path,
            "sid_model": settings.sid_model,
            "sid_model_force": settings.sid_model_force,
            "sid_filter": settings.sid_filter,
            "sid_filter_curve": settings.sid_filter_curve,
            "sid_digiboost": settings.sid_digiboost,
            # Amiga resampler, stereo width, loops / endings (2.3.0 —
            # core/render_options.py: validated values)
            **_render_options_settings(),
            "hvsc_docs_path": settings.hvsc_docs_path,
            "hvsc_autodetect": settings.hvsc_autodetect,
            "hvsc_source": settings.hvsc_source,
        },
        "scan_zips": settings.scan_zips,
        "scan_remote_zips": settings.scan_remote_zips,
        "startup_reconcile_scan": settings.startup_reconcile_scan,
        # Settings › Library options "Show the logo when the page opens" (ui-config's
        # display_startup_logo — the desktop page's startup logo).
        "display_startup_logo": bool(settings.display_startup_logo),
        "art_cache_dir": settings.art_cache_dir,
        "expose_local_files": settings.expose_local_files,
        "folder_aliases": conf.get("folder_aliases", {}),
        "filter_duplicates": await get_config("filter_duplicates", False),
        # Folder-tree duplicate filter — independent of the search/library
        # ``filter_duplicates`` above.  When True, ``/api/fstree/tracks-with-meta``
        # collapses duplicate alternate encodings while browsing folders;
        # default on (the EFFECTIVE value — see ``data.folder_dedup_enabled``).
        "dedup_folders": await folder_dedup_enabled(),
        # Tracks whose drive / share is offline and that no cached copy can
        # serve: "mark" (listed dimmed with an offline badge — the default),
        # "hide" (left out of searches and track lists) or "show" (as before).
        # Read by core/availability.py.
        "offline_tracks": _offline_mode(),
        # Tracks that can't be played (reported broken, corrupt, refused twice
        # by their renderer — skip_rules.cant_play): "mark" (listed with their
        # badge — the default) or "hide" (left out of searches and track
        # lists).  Read by core/availability.py.
        "unplayable_tracks": _unplayable_mode(),
        # Tunes shorter than this many seconds are passed by when a list plays
        # through (0 = off) — core/skip_rules.py.
        "skip_short_tunes": _skip_short_secs(),
        "use_folder_art": await get_config("use_folder_art", True),
        # Look up a cover online for tracks that have none of their own
        # (core/online_cover.py).
        "online_cover_lookup": await online_cover.setting_value(),
        # Retro tracks without a cover get one drawn in their platform's
        # style (core/gen_cover.py) — on by default.
        "generated_covers": await _gen_cover_setting(),
        # Track Info of a SID asks CSDb for the releases that use the tune
        # (core/csdb.py) — on by default.
        "csdb_lookup": await _csdb_setting(),
        # Offer the Logic Pro project and MIDI file exports (Voices tab, Track
        # Info, the library's right-click menu) — api/export_audio.py; on by
        # default.
        "daw_exports": await get_config("daw_exports", True),
        # Sidebar folder-tree filter.  When True, ``/api/fstree/children``
        # drops subdirectories whose subtree contains zero indexed audio
        # tracks (e.g. photo dumps, build dirs, video-only folders
        # sharing a scan root with the music library).
        "hide_empty_folders": await get_config("hide_empty_folders", False),
        # Comma-separated, case-insensitive, ordered list of filenames the
        # folder-art fallback walks (first match wins).  Empty string =
        # ship the historical default (cover.jpg, folder.jpg, front.jpg,
        # album.jpg + their .png/.jpeg variants, in that order).
        "folder_art_names": await get_config("folder_art_names", ""),
        # When on, lyrics fetched online (LRCLib) for a LOCAL track that has no
        # embedded lyrics are written back into the file's tags.  Files that
        # already carry lyrics are never modified.  Off by default — it mutates
        # the user's files.
        "lyrics_writeback": await get_config("lyrics_writeback", False),
        # Retro album enrichment (core/folder_album.py, core/scene_metadata.py).
        # ``retro_album_from_folder``: opt-in — fill an empty retro album from
        # the folder name.  ``modland_filename_game``: fill an empty tracker/
        # Amiga album from a "<game>-<part>" Modland file name when the local
        # title equals <part>.
        "retro_album_from_folder": await get_config("retro_album_from_folder", False),
        "modland_filename_game": await get_config("modland_filename_game", True),
        # A retro track's game from its archive's name when that is a known
        # game of the track's platform (core/game_titles.py) — on by default.
        "game_from_archive_name": await get_config("game_from_archive_name", True),
        # Retro tracks with no genre of their own get derived genres (category
        # and platform, core/genre_derive.py); this adds the game, scene group
        # and party names to them — on by default.
        "genre_names_in_genres": await get_config("genre_names_in_genres", True),
        # Subsonic: group album-less tracks into per-folder albums (read by
        # api/subsonic.py; same default as there — on).
        "subsonic_folder_albums": await get_config(
            _folder_album.SUBSONIC_FOLDER_ALBUMS_KEY,
            _folder_album.SUBSONIC_FOLDER_ALBUMS_DEFAULT),
        # Playback: render the next retro/Amiga track ahead of time, and the
        # extra per-voice VU pass for uade (Amiga) renders (read by the render
        # pipeline).
        "render_prewarm": await get_config("render_prewarm", True),
        "uade_vu_meters": await get_config("uade_vu_meters", True),
        # In-memory resolved-lyrics cache size (Settings › Storage & backup › Other caches).
        "lyrics_cache_size": _lyrics_cache_size(),
        # Log verbosity dials (see core/log_control.py): app level +
        # HTTP access-log mode, both applied live and persisted in config.
        **log_control.current(),
        "remote_cache_max_mb": conf.get("remote_cache_max_mb", 2048),
        "conversion_cache_max_mb": int(conf.get("conversion_cache_max_bytes", 4 * 1024 ** 3) / (1024 ** 2)),
        # ZIP-extract cache budget — keeps extracted-from-ZIP audio bytes
        # on disk between plays.  Default 2 GB matches the rough size of a
        # typical chiptune/tracker ZIP collection's hot working set.
        "zip_extract_cache_max_mb": int(conf.get("zip_extract_cache_max_mb", 2048)),
        # The longest a cast sender link lives (hours; core/cast_tokens).
        "cast_link_max_hours": settings.cast_link_max_hours,
    }


# ── Discogs personal access token (radio now-playing covers) ────────────────
# Saved encrypted in SoniqBoom.conf as ``discogs_token_enc``
# (``core.credentials``; read at start by ``config._discogs_token_from_conf``);
# ``core/nowplaying_art`` reads ``settings.discogs_token``.  The token itself
# is never sent back.

def _discogs_env_override() -> bool:
    """Does SONIQBOOM_DISCOGS_TOKEN (the environment, or ~/.soniqboom.env)
    set the token — which then wins over SoniqBoom.conf?"""
    key = "SONIQBOOM_DISCOGS_TOKEN"
    if any(k.upper() == key for k in os.environ):
        return True
    try:
        for line in (Path.home() / ".soniqboom.env").read_text(encoding="utf-8").splitlines():
            name = line.strip().removeprefix("export ").split("=", 1)[0].strip()
            if name.upper() == key and "=" in line:
                return True
    except OSError:
        pass
    return False


def _discogs_state() -> dict:
    from soniqboom.core import netpolicy
    token = (settings.discogs_token or "").strip()
    return {"set": bool(token), "ends_with": token[-4:] if len(token) >= 8 else "",
            "from_env": _discogs_env_override(),
            "lookup_off": not settings.radio_art_lookup, "offline": netpolicy.offline()}


@router.get("/discogs")
async def get_discogs(_tok: str = Depends(_require_token)):
    """Whether a Discogs token is set (its last four characters), whether the
    environment sets it, and whether radio cover lookups run at all."""
    return _discogs_state()


@router.put("/discogs")
async def put_discogs(body: dict, _tok: str = Depends(_require_token)):
    """Save (``{"token": "…"}``) or remove (``{"token": ""}``) the Discogs
    personal access token, encrypted in SoniqBoom.conf; it applies at once,
    and the songs no cover was found for are looked up again.  A token set
    by the environment can't be changed here (409)."""
    from soniqboom.config import ConfUnreadable, update_local_conf
    from soniqboom.core import nowplaying_art
    from soniqboom.core.credentials import encrypt
    if not isinstance(body, dict) or not isinstance(body.get("token"), str):
        raise HTTPException(400, 'Send {"token": "…"} — an empty one removes it.')
    token = body["token"].strip()
    if _discogs_env_override():
        raise HTTPException(409, "SONIQBOOM_DISCOGS_TOKEN sets the Discogs token — change it there.")
    if token and not nowplaying_art.discogs_token_ok(token):
        raise HTTPException(400, "That isn't a Discogs personal access token "
                                 "(8–128 letters and digits).")
    enc = encrypt(token) if token else ""

    def _apply(conf: dict) -> dict:
        conf.pop("discogs_token", None)
        if enc:
            conf["discogs_token_enc"] = enc
        else:
            conf.pop("discogs_token_enc", None)
        settings.discogs_token = token          # (under the conf lock: in step with the file)
        return conf
    try:
        await asyncio.to_thread(update_local_conf, _apply)
    except ConfUnreadable as exc:
        raise HTTPException(409, f"SoniqBoom.conf couldn't be read, so nothing was saved: {exc}")
    if token:
        await asyncio.to_thread(nowplaying_art.forget_misses)
        # (the library's online covers ask Discogs too: their "none" is asked again)
        await asyncio.to_thread(online_cover.forget_misses)
    return _discogs_state()


@router.post("/discogs/test")
async def test_discogs(body: dict | None = None, _tok: str = Depends(_require_token)):
    """Check a Discogs token with Discogs: the one in ``{"token": …}`` (typed,
    not saved yet), else the saved one."""
    from soniqboom.core import nowplaying_art
    typed = (body or {}).get("token") if isinstance(body, dict) else None
    token = (typed.strip() if isinstance(typed, str) else "") or (settings.discogs_token or "").strip()
    if not token:
        return {"ok": False, "error": "No Discogs token is set."}
    return await nowplaying_art.discogs_identity(token)


async def _gen_cover_setting() -> bool:
    from soniqboom.core import gen_cover
    return gen_cover.enabled_now()


async def _csdb_setting() -> bool:
    from soniqboom.core import csdb
    return await csdb.setting_value()


# ── IGDB (game box covers) with the user's own Twitch application ───────────
# The client id is kept in SoniqBoom.conf as ``igdb_client_id``, the secret
# encrypted as ``igdb_client_secret_enc`` (``core.credentials``; read at start
# by ``config._igdb_secret_from_conf``); ``core/igdb_cover`` reads both from
# ``settings``.  The secret is never sent back.

def _igdb_env_override() -> bool:
    """Do SONIQBOOM_IGDB_CLIENT_ID / _SECRET (the environment, or
    ~/.soniqboom.env) set the credentials — which then win over the conf?"""
    keys = {"SONIQBOOM_IGDB_CLIENT_ID", "SONIQBOOM_IGDB_CLIENT_SECRET"}
    if any(k.upper() in keys for k in os.environ):
        return True
    try:
        for line in (Path.home() / ".soniqboom.env").read_text(encoding="utf-8").splitlines():
            name = line.strip().removeprefix("export ").split("=", 1)[0].strip()
            if name.upper() in keys and "=" in line:
                return True
    except OSError:
        pass
    return False


def _igdb_state() -> dict:
    from soniqboom.core import netpolicy
    cid = (settings.igdb_client_id or "").strip()
    secret = (settings.igdb_client_secret or "").strip()
    return {"set": bool(cid and secret), "client_id": cid,
            "from_env": _igdb_env_override(), "offline": netpolicy.offline()}


@router.get("/igdb")
async def get_igdb(_tok: str = Depends(_require_token)):
    """Whether IGDB credentials are set (the client id; never the secret)."""
    return _igdb_state()


@router.put("/igdb")
async def put_igdb(body: dict, _tok: str = Depends(_require_token)):
    """Save (``{"client_id": "…", "client_secret": "…"}``) or remove (both
    empty) the Twitch application IGDB is asked with; the secret is kept
    encrypted.  Applies at once; the games no box cover was found for are
    asked again.  Credentials set by the environment can't be changed here
    (409)."""
    from soniqboom.config import ConfUnreadable, update_local_conf
    from soniqboom.core import igdb_cover
    from soniqboom.core.credentials import encrypt
    if not isinstance(body, dict) or not isinstance(body.get("client_id"), str) \
            or not isinstance(body.get("client_secret"), str):
        raise HTTPException(400, 'Send {"client_id": "…", "client_secret": "…"} — both empty remove them.')
    cid, secret = body["client_id"].strip(), body["client_secret"].strip()
    if _igdb_env_override():
        raise HTTPException(409, "SONIQBOOM_IGDB_CLIENT_ID / _SECRET set the IGDB credentials — change them there.")
    if (cid or secret) and not igdb_cover.credentials_ok(cid, secret):
        raise HTTPException(400, "That isn't a Twitch client id and secret "
                                 "(8–64 letters and digits each).")
    enc = encrypt(secret) if secret else ""

    def _apply(conf: dict) -> dict:
        conf.pop("igdb_client_secret", None)
        if cid:
            conf["igdb_client_id"] = cid
        else:
            conf.pop("igdb_client_id", None)
        if enc:
            conf["igdb_client_secret_enc"] = enc
        else:
            conf.pop("igdb_client_secret_enc", None)
        settings.igdb_client_id = cid
        settings.igdb_client_secret = secret
        return conf
    try:
        await asyncio.to_thread(update_local_conf, _apply)
    except ConfUnreadable as exc:
        raise HTTPException(409, f"SoniqBoom.conf couldn't be read, so nothing was saved: {exc}")
    igdb_cover.credentials_changed()
    if cid and secret:
        await asyncio.to_thread(igdb_cover.forget_misses)
    from soniqboom.api.library import _broadcast
    await _broadcast({"event": "art_refresh"})
    return _igdb_state()


@router.post("/igdb/test")
async def test_igdb(body: dict | None = None, _tok: str = Depends(_require_token)):
    """Ask Twitch for a token with the typed pair (``{"client_id", "client_secret"}``),
    else the saved one."""
    from soniqboom.core import igdb_cover
    b = body if isinstance(body, dict) else {}
    cid = (b.get("client_id") or "").strip() if isinstance(b.get("client_id"), str) else ""
    secret = (b.get("client_secret") or "").strip() if isinstance(b.get("client_secret"), str) else ""
    if not (cid and secret):
        cid, secret = igdb_cover.credentials()
    if not (cid and secret):
        return {"ok": False, "error": "No IGDB client id and secret are set."}
    if not igdb_cover.credentials_ok(cid, secret):
        return {"ok": False, "error": "That isn't a Twitch client id and secret."}
    return await igdb_cover.test_credentials(cid, secret)


@router.put("/settings")
async def update_settings(body: dict, _tok: str = Depends(_require_token)):
    """Update application settings (persisted to SoniqBoom.conf)."""
    from soniqboom.config import load_local_conf, save_local_conf

    conf = load_local_conf()
    # (refused before anything is changed: a cap outside its range)
    cast_cap: int | None = None
    if "cast_link_max_hours" in body:
        from soniqboom.config import CAST_LINK_MAX_HOURS_RANGE
        lo, hi = CAST_LINK_MAX_HOURS_RANGE
        v = body["cast_link_max_hours"]
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            v = None
        try:
            f = float(v) if v is not None else float("nan")
        except ValueError:
            f = float("nan")
        if not (f.is_integer() and lo <= f <= hi):
            raise HTTPException(422, f"cast_link_max_hours must be a whole number of hours, {lo}–{hi}.")
        cast_cap = int(f)
    # Merge allowed fields
    if "renderers" in body:
        if "renderers" not in conf:
            conf["renderers"] = {}
        # (the MIDI synth choices: refused before anything is changed)
        _r = body["renderers"] if isinstance(body["renderers"], dict) else {}
        if "midi_synth" in _r and str(_r["midi_synth"]).lower() not in (
                "soundfont", "opl3", "opn2", "mt32"):
            raise HTTPException(422, "midi_synth must be soundfont, opl3, opn2 or mt32.")
        if "game_midi_synth" in _r and str(_r["game_midi_synth"]).lower() not in (
                "opl3", "opn2", "mt32"):
            raise HTTPException(422, "game_midi_synth must be opl3, opn2 or mt32.")
        for k in ("sidplayfp_path", "fluidsynth_path", "openmpt123_path",
                   "soundfont_path", "soundfonts_dir", "sid_default_duration",
                   "hvsc_docs_path", "hvsc_autodetect", "hvsc_source",
                   "sid_model", "sid_model_force", "sid_filter",
                   "sid_filter_curve", "sid_digiboost",
                   "psgplay_path", "sc68_path", "zxtune123_path",
                   "uade123_path", "gme_path", "adplay_path", "kssrender_path",
                   "dsfrender_path", "milkyrender_path", "mlrender_path",
                   "mdxrender_path", "gt2reloc_path", "sunvoxrender_path",
                   "furnace_path", "xmprender_path", "sawteethrender_path",
                   "soundmonrender_path", *_RENDER_OPTION_KEYS,
                   "midirender_path", "midi_synth", "game_midi_synth", "mt32_rom_dir"):
            if k in body["renderers"]:
                val = body["renderers"][k]
                if k in _RENDER_OPTION_KEYS:
                    val = _normalize_render_option(k, val)
                elif k in ("hvsc_autodetect", "sid_model_force", "sid_filter",
                         "sid_digiboost"):
                    val = _flag(val)           # coerce — keep the schema honest
                elif k in ("midi_synth", "game_midi_synth"):
                    val = str(val).lower()         # (checked above)
                elif k == "mt32_rom_dir":
                    val = str(val or "").strip()
                elif k == "hvsc_source":
                    val = "online" if str(val).lower() == "online" else "local"
                elif k == "sid_model":
                    val = str(val).lower()
                    if val not in ("auto", "6581", "8580"):
                        val = "auto"
                elif k == "sid_filter_curve":
                    try:
                        val = float(val)
                    except (TypeError, ValueError):
                        val = -1.0
                    if not (0.0 <= val <= 1.0):
                        val = -1.0             # -1 = sidplayfp default curve
                elif k == "sid_default_duration":
                    # QA M3: was written raw via setattr — a string 500'd the
                    # renderer, a huge int parked a render slot for years.
                    try:
                        val = int(val)
                    except (TypeError, ValueError):
                        val = 180
                    val = max(5, min(1800, val))
                    _prev_default = settings.sid_default_duration
                else:
                    val = str(val)             # every remaining key is a path
                conf["renderers"][k] = val
                # Live-update settings so the change takes effect without
                # restart; HVSC re-indexes on the next SID extract.
                if hasattr(settings, k):
                    setattr(settings, k, val)
                if k == "sid_default_duration":
                    # Tracks stored at the old default keep meaning "unknown
                    # length" ("Skip short tunes" — core/skip_rules).
                    from soniqboom.core import availability, skip_rules
                    try:
                        prev = float(_prev_default)
                    except (TypeError, ValueError):
                        prev = None
                    skip_rules.note_default_length(previous=prev)
                    availability.notify_changed()
        # If hvsc_docs_path changed, reconfigure the HVSC singleton so the
        # next SID extract (or "Re-extract SID metadata" click) picks it up.
        if "hvsc_docs_path" in body["renderers"] or "hvsc_source" in body["renderers"]:
            try:
                from soniqboom.core import hvsc_download, online_hvsc
                from soniqboom.core.hvsc import get_hvsc
                local = online_hvsc.local_docs_path()
                if local or not online_hvsc.fallback_active():
                    # (The downloaded documents in use stay as they are: no
                    # reload, no second library apply.)
                    get_hvsc().configure(local or None)
                # No local HVSC folder in use: the downloaded documents step in
                # (the card's "Download from the internet", or the online
                # collection's "Use for my own SID files"), and the card's
                # weekly download is armed — or stopped.
                online_hvsc.apply_docs_fallback()
                hvsc_download.start()
                if get_hvsc().is_configured() and not online_hvsc.fallback_active():
                    # Scans only join HVSC onto the tracks they changed: apply
                    # the new database to the SIDs already indexed, once.
                    from soniqboom.core.hvsc_apply import apply_hvsc_to_library

                    async def _apply_new_hvsc() -> None:
                        # (its progress on the HVSC card, as a download's)
                        from soniqboom.core.hvsc_apply import loaded_counts
                        job = hvsc_download.apply_started(kind="apply", follow=False)
                        try:
                            res = await apply_hvsc_to_library(
                                reload=False, progress=hvsc_download.apply_reporter(job))
                        except Exception as exc:
                            hvsc_download.apply_failed(exc, job=job)
                            log.exception("HVSC apply after a path change failed")
                        except BaseException as exc:
                            hvsc_download.apply_failed(exc, job=job)
                            raise
                        else:
                            hvsc_download.apply_finished(res, job=job, **loaded_counts())
                    _t = asyncio.create_task(_apply_new_hvsc(), name="hvsc-apply")
                    _spawn_catalogue_refill()
                    _BG_TASKS.add(_t)
                    _t.add_done_callback(_BG_TASKS.discard)
            except Exception:
                log.exception("HVSC reconfigure failed")
    if "scan_zips" in body:
        conf["scan_zips"] = _flag(body["scan_zips"])
        settings.scan_zips = conf["scan_zips"]   # runtime effect, no restart (mirror scan_remote_zips)
    if "scan_remote_zips" in body:
        conf["scan_remote_zips"] = _flag(body["scan_remote_zips"])
        settings.scan_remote_zips = conf["scan_remote_zips"]   # runtime effect, no restart
    if "startup_reconcile_scan" in body:
        conf["startup_reconcile_scan"] = _flag(body["startup_reconcile_scan"])
        settings.startup_reconcile_scan = conf["startup_reconcile_scan"]
    if "display_startup_logo" in body:
        conf["display_startup_logo"] = _flag(body["display_startup_logo"])
        settings.display_startup_logo = conf["display_startup_logo"]   # ui-config: from the next page load
    if "art_cache_dir" in body:
        conf["art_cache_dir"] = body["art_cache_dir"]
    if "expose_local_files" in body:
        conf["expose_local_files"] = _flag(body["expose_local_files"])
    if "folder_aliases" in body and isinstance(body["folder_aliases"], dict):
        conf["folder_aliases"] = body["folder_aliases"]

    if "remote_cache_max_mb" in body:
        try:
            mb = max(100, min(50000, int(body["remote_cache_max_mb"])))
        except (TypeError, ValueError):
            mb = 2048
        conf["remote_cache_max_mb"] = mb
        # Update the live cache instance so eviction kicks in immediately
        from soniqboom.core.remote_cache import get_cache
        try:
            get_cache().set_max_mb(mb)
        except Exception:
            pass

    if "conversion_cache_max_mb" in body:
        # Clamp to 256 MB – 100 GB.  Below 256 MB the cache thrashes (a
        # single DSD album exceeds it); above 100 GB is almost certainly
        # a typo (the entire library would fit on most users' disks).
        try:
            mb = max(256, min(102400, int(body["conversion_cache_max_mb"])))
        except (TypeError, ValueError):
            mb = 4096
        new_bytes = mb * 1024 * 1024
        conf["conversion_cache_max_bytes"] = new_bytes
        settings.conversion_cache_max_bytes = new_bytes
        # Run the eviction loop once with the new budget so the cache
        # shrinks immediately if the user lowered the limit.
        try:
            from soniqboom.core.conversion_cache import _maybe_evict
            await asyncio.to_thread(_maybe_evict)
        except Exception:
            log.exception("Conversion-cache eviction after budget change failed")

    if cast_cap is not None:
        conf["cast_link_max_hours"] = cast_cap
        settings.cast_link_max_hours = cast_cap      # (live: the next link minted)

    if "zip_extract_cache_max_mb" in body:
        # Same clamp shape as the conversion cache — 100 MB floor avoids
        # turning the cache off accidentally, 100 GB ceiling guards against
        # typos.  Persisted only; eviction is owned by stream.py and reads
        # this value on next access.
        try:
            mb = max(100, min(102400, int(body["zip_extract_cache_max_mb"])))
        except (TypeError, ValueError):
            mb = 2048
        conf["zip_extract_cache_max_mb"] = mb

    if "offline_tracks" in body:
        from soniqboom.core import availability
        from soniqboom.core.data import set_config as _set_cfg
        mode = str(body.get("offline_tracks") or "").strip().lower()
        # (An unknown value is ignored, like the other coerced settings — a
        # 422 here would leave the fields applied above half-saved.)
        if mode in availability.MODES and mode != availability.mode():
            await _set_cfg(availability.MODE_KEY, mode)
            # Lists, counts and shuffles key on the mode — tell open pages.
            availability.notify_changed()

    if "unplayable_tracks" in body:
        from soniqboom.core import availability
        from soniqboom.core.data import set_config as _set_cfg
        mode = str(body.get("unplayable_tracks") or "").strip().lower()
        # (An unknown value is ignored, like "offline_tracks" above.)
        if mode in availability.UNPLAY_MODES and mode != availability.unplay_mode():
            await _set_cfg(availability.UNPLAY_KEY, mode)
            availability.notify_changed()

    if "skip_short_tunes" in body:
        from soniqboom.core import availability, skip_rules
        from soniqboom.core.data import set_config as _set_cfg
        try:
            secs = int(body.get("skip_short_tunes"))
        except (TypeError, ValueError):
            secs = None
        # (A value that isn't one of the choices is ignored, like the other
        # coerced settings — never read as "off".)
        if secs in skip_rules.SHORT_CHOICES and secs != skip_rules.short_secs():
            await _set_cfg(skip_rules.SHORT_KEY, secs)
            skip_rules.bump()
            # Open pages re-read their rows; Subsonic listings follow at once.
            availability.notify_changed()

    if (
        "filter_duplicates" in body
        or "dedup_folders" in body
        or "use_folder_art" in body
        or "online_cover_lookup" in body
        or "generated_covers" in body
        or "csdb_lookup" in body
        or "folder_art_names" in body
        or "hide_empty_folders" in body
    ):
        from soniqboom.core.data import set_config, get_config
        if "hide_empty_folders" in body:
            await set_config("hide_empty_folders", _flag(body["hide_empty_folders"]))
        if "filter_duplicates" in body:
            await set_config("filter_duplicates", _flag(body["filter_duplicates"]))
            # The HTTP aggregation cache (/library/formats etc.) is not keyed on
            # this toggle, and the store's format aggregate now counts primaries
            # only when it's on — so a toggle must drop both caches, else the
            # Galaxy legend keeps serving counts computed under the old mode.
            from soniqboom.api.library import invalidate_agg_cache
            invalidate_agg_cache()
        if "dedup_folders" in body:
            await set_config("dedup_folders", _flag(body["dedup_folders"]))
            # From here on the stored value is the user's own (data.folder_dedup_enabled).
            await set_config("dedup_folders_set", True)
        if "use_folder_art" in body:
            new_val = _flag(body["use_folder_art"])
            old_val = bool(await get_config("use_folder_art", True))
            await set_config("use_folder_art", new_val)
            # The folder-art fallback is read per art request, but cover art
            # (folder AND embedded) is cached and the serve path short-circuits
            # on a cache hit — so a flip was invisible until each track happened
            # to re-resolve (or, on turn-OFF, NEVER, since nothing invalidated).
            # On an ACTUAL change, purge the art cache so every track is
            # re-evaluated under the new setting (embedded art re-extracts
            # unchanged; folder art appears on ON / disappears on OFF), clear the
            # in-memory negative cache, and tell every client to re-request its
            # on-screen covers now.  Gated on old!=new so an unrelated Save (which
            # always re-sends this field) doesn't needlessly drop all art.
            if new_val != old_val:
                _purge_art_dir(keep_online=True)
                get_store().clear_art_absent()
                from soniqboom.api.library import _broadcast
                await _broadcast({"event": "art_refresh"})
        if "online_cover_lookup" in body:
            new_val = _flag(body["online_cover_lookup"])
            old_val = await online_cover.enabled()
            await set_config(online_cover.SETTING, new_val)
            # Read per cover request; on an actual change every client asks
            # for its on-screen covers again (online covers go when it is
            # switched off, and are looked up when it is switched on).
            if new_val != old_val:
                try:
                    from soniqboom.core import cast_session
                    cast_session.forget_artwork()
                except Exception:               # noqa: BLE001 — cast is optional
                    pass
                from soniqboom.api.library import _broadcast
                await _broadcast({"event": "art_refresh"})
        if "generated_covers" in body:
            from soniqboom.core import gen_cover
            new_val = _flag(body["generated_covers"])
            old_val = gen_cover.enabled_now()
            await set_config(gen_cover.SETTING, new_val)
            # Read per cover request; on an actual change every client asks
            # for its on-screen covers again (the format emoji comes back, or
            # goes).
            if new_val != old_val:
                try:
                    from soniqboom.core import cast_session
                    cast_session.forget_artwork()
                except Exception:               # noqa: BLE001 — cast is optional
                    pass
                from soniqboom.api.library import _broadcast
                await _broadcast({"event": "art_refresh"})
        if "csdb_lookup" in body:
            from soniqboom.core import csdb
            await set_config(csdb.SETTING, _flag(body["csdb_lookup"]))
        if "folder_art_names" in body:
            # Stored verbatim as a CSV; the lookup side
            # (``_parse_folder_art_names`` in api/art.py) trims / lowercases
            # / dedupes / falls back to the default when empty.  Keeping the
            # raw user-typed string here means the admin UI can round-trip
            # exactly what the user entered (including capitalisation),
            # which is helpful for "what did I set this to last week?".
            raw = body["folder_art_names"]
            csv = str(raw or "").strip()
            prev = str(await get_config("folder_art_names", "") or "").strip()
            await set_config("folder_art_names", csv)
            # Re-evaluate previously-absent tracks under the new priority
            # list — same reasoning as the ``use_folder_art`` toggle above.
            # We don't blow away the *positive* cache (already-extracted
            # thumbnails stay) because that would force re-extraction for
            # the entire library on every priority tweak; the operator can
            # rebuild the art cache from the System tab if they want a
            # full refresh after reordering the list.  Clear both the in-memory
            # AND the on-disk negative cache (the sentinel would otherwise
            # re-mark tracks absent before the new priority list is consulted).
            # Only when the value actually CHANGED — re-saving the form
            # unchanged shouldn't wipe every sentinel + storm a full re-eval.
            if csv != prev:
                from soniqboom.api.art import purge_absent_sentinels
                from soniqboom.core import folder_art_index
                get_store().clear_art_absent()
                purge_absent_sentinels()
                # Which image each folder holds was recorded under the old
                # names — forget it; list rows that were told "no cover"
                # (``POST /api/art/status``) ask again.
                folder_art_index.forget_all()
                from soniqboom.api.library import _broadcast
                await _broadcast({"event": "art_refresh"})

    # Log verbosity dials — applied LIVE (no restart) and persisted via config
    # so startup's ``log_control.apply_from_config`` restores them.  The
    # ``apply_*`` helpers normalise unknown values to the default, so we persist
    # exactly what took effect.
    if "log_level" in body or "access_log" in body:
        from soniqboom.core.data import set_config
        from soniqboom.core import log_control
        if "log_level" in body:
            await set_config("log_level", log_control.apply_app_log_level(str(body["log_level"])))
        if "access_log" in body:
            await set_config("access_log", log_control.apply_access_log_mode(str(body["access_log"])))

    # Lyrics write-back toggle — persisted in config; read live by the lyrics
    # endpoint (api/tracks.py ``_maybe_writeback_lyrics``).
    if "lyrics_writeback" in body:
        from soniqboom.core.data import set_config
        await set_config("lyrics_writeback", _flag(body["lyrics_writeback"]))

    # Plain config-backed toggles, each read live by its owner.  Only keys the
    # form actually sent are written, so an older cached admin page (which
    # doesn't know them) can never flip them.
    result: dict = {"updated": True}
    for key in ("subsonic_folder_albums", "render_prewarm", "uade_vu_meters"):
        if key in body:
            from soniqboom.core.data import set_config
            await set_config(key, _flag(body[key]))
    if "uade_vu_meters" in body and _flag(body["uade_vu_meters"]):
        # Saving the VU option ON retries a build that earlier refused the
        # per-voice dump (the latch would otherwise hold for hours).  Off needs
        # nothing: the setting alone gates the pass.
        from soniqboom.api.stream import reset_uade_vu_latch
        reset_uade_vu_latch()

    # Persist the conf-file settings NOW — the album passes below can take
    # seconds, and a concurrent Save must not have its conf write clobbered by
    # this request writing back the conf it loaded before awaiting them.
    save_local_conf(conf)

    # Retro album options act immediately, but only on an actual CHANGE (an
    # unrelated Save re-sends the current value): switching ON fills now,
    # switching OFF reverts exactly the albums that option stamped
    # (``album_source``), never a tag or a hand edit.  The setting itself is
    # stored first, so a failing pass is reported without undoing the choice.
    if "retro_album_from_folder" in body or "modland_filename_game" in body:
        from soniqboom.core.data import set_config, get_config
        from soniqboom.core import folder_album
        if "retro_album_from_folder" in body:
            new_val = _flag(body["retro_album_from_folder"])
            old_val = bool(await get_config(folder_album.CONFIG_KEY, False))
            await set_config(folder_album.CONFIG_KEY, new_val)
            if old_val and not new_val:
                # Recorded with the option (no await between), so a restart
                # before the revert below finishes still resumes it.
                folder_album.mark_revert_pending(folder_album.SOURCE_FOLDER)
            if new_val != old_val:
                try:
                    if new_val:
                        res = await folder_album.apply_folder_albums(force=True)
                        result["folder_albums_filled"] = res.get("albums", 0)
                        result["folder_tracks_updated"] = res.get("updated", 0)
                    else:
                        result["folder_albums_reverted"] = \
                            await folder_album.revert_album_source(folder_album.SOURCE_FOLDER)
                        result["folder_tracks_updated"] = \
                            folder_album.status()["last_revert"]["updated"]
                except Exception as exc:                # noqa: BLE001
                    log.exception("folder-album pass failed")
                    result["album_pass_error"] = str(exc)
        if "modland_filename_game" in body:
            from soniqboom.core import scene_metadata
            key = scene_metadata.MODLAND_FILENAME_CONFIG_KEY
            new_val = _flag(body["modland_filename_game"])
            old_val = bool(await get_config(key, True))
            await set_config(key, new_val)
            if old_val and not new_val:
                folder_album.mark_revert_pending(folder_album.SOURCE_MODLAND_FILENAME)
            if new_val != old_val:
                try:
                    if new_val:
                        # Re-run the Modland join (exact-MD5 matches only)
                        # when an index exists; otherwise the next manual
                        # Apply uses the setting.
                        if scene_metadata.has_index():
                            st = await scene_metadata.apply_to_library()
                            if st.get("error") == "apply already running":
                                # A running apply (post-scan runner or a
                                # manual Apply) may have read the option
                                # before this switch: queue a follow-up auto
                                # apply.  Its skip signature includes the
                                # option, so it really joins, and the runner
                                # retries while the running one holds the lock.
                                from soniqboom.core import scanner
                                scanner._spawn_scene_autoapply()
                                result["started"] = True
                            elif st.get("error"):
                                result["album_pass_error"] = st["error"]
                            else:
                                la = st.get("last_apply") or {}
                                result["modland_albums_filled"] = la.get("albums", 0)
                                result["modland_tracks_updated"] = la.get("updated", 0)
                    else:
                        result["modland_albums_reverted"] = \
                            await folder_album.revert_album_source(
                                folder_album.SOURCE_MODLAND_FILENAME)
                        n = folder_album.status()["last_revert"]["updated"]
                        # Albums freed by the revert may now take a folder name.
                        if folder_album.enabled():
                            res = await folder_album.apply_folder_albums(force=True)
                            n += res.get("updated", 0)
                        result["modland_tracks_updated"] = n
                except Exception as exc:                # noqa: BLE001
                    log.exception("Modland file-name album pass failed")
                    result["album_pass_error"] = str(exc)

    # Logic Pro and MIDI exports: offered or not, for every account
    # (api/export_audio.py reads it at each request).
    if "daw_exports" in body:
        from soniqboom.core.data import set_config
        from soniqboom.api import export_audio
        await set_config(export_audio.DAW_EXPORTS_KEY, _flag(body["daw_exports"]))
        result["daw_exports"] = _flag(body["daw_exports"])

    # Game from the archive name: switching it runs the pass at once (on:
    # names every matching archive member, off: withdraws those names).
    if "game_from_archive_name" in body:
        from soniqboom.core.data import set_config, get_config
        from soniqboom.core import game_titles
        new_val = _flag(body["game_from_archive_name"])
        old_val = bool(await get_config(game_titles.CONFIG_KEY, True))
        await set_config(game_titles.CONFIG_KEY, new_val)
        if new_val != old_val:
            try:
                res = await game_titles.apply_archive_games(force=True)
                result["archive_tracks_updated"] = res.get("updated", 0)
                result["archive_games_named"] = res.get("named", 0)
                result["archive_games_primary"] = res.get("primary", 0)
            except Exception as exc:                    # noqa: BLE001
                log.exception("game-from-archive pass failed")
                result["album_pass_error"] = str(exc)

    # Game and group names as genres: switching it re-derives the genres of
    # every retro track at once (core/genre_derive.py).
    if "genre_names_in_genres" in body:
        from soniqboom.core.data import set_config, get_config
        from soniqboom.core import genre_derive
        new_val = _flag(body["genre_names_in_genres"])
        old_val = bool(await get_config(genre_derive.CONFIG_KEY, True))
        await set_config(genre_derive.CONFIG_KEY, new_val)
        if new_val != old_val:
            try:
                res = await genre_derive.apply_derived_genres(force=True)
                result["genre_tracks_updated"] = res.get("updated", 0)
                result["genre_tracks_derived"] = res.get("derived")
            except Exception as exc:                    # noqa: BLE001
                log.exception("derived-genre pass failed")
                result["album_pass_error"] = str(exc)

    return result
