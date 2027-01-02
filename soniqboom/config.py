# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Centralised settings.

Loading order (highest priority wins):
  1. Environment variables  SONIQBOOM_*
  2. ~/.soniqboom.env
  3. SoniqBoom.conf  (JSON, in the app data directory — see below)
  4. Built-in defaults

Config / data directory (highest priority wins):
  1. SONIQBOOM_CONF env var  → path to a specific SoniqBoom.conf file
  2. <project-root>/SoniqBoom.conf  (legacy; auto-migrated on first run)
  3. Platform default:
       macOS:  ~/Library/Application Support/SoniqBoom/SoniqBoom.conf
       Linux:  ~/.local/share/soniqboom/SoniqBoom.conf

The JSON config is the human-friendly knob; env vars are for CI / containers.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import warnings
from pathlib import Path
from typing import Any

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# ── Platform-local app directory ─────────────────────────────────────────────

def _default_app_dir() -> Path:
    """Platform-appropriate local app directory (always on local disk).

    macOS:  ~/Library/Application Support/SoniqBoom
    Linux:  ~/.local/share/soniqboom
    other:  ~/.soniqboom
    """
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SoniqBoom"
    elif sys.platform.startswith("linux"):
        xdg = os.environ.get("XDG_DATA_HOME", "")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
        return base / "soniqboom"
    return Path.home() / ".soniqboom"


APP_DIR = _default_app_dir()


# ── SoniqBoom.conf location ─────────────────────────────────────────────────
# Resolved once at import time.  Priority:
#   1. SONIQBOOM_CONF env var
#   2. <project-root>/SoniqBoom.conf  (legacy — migrated to APP_DIR)
#   3. APP_DIR / SoniqBoom.conf       (new default)

_PROJECT_ROOT = Path(__file__).parent.parent
_LEGACY_CONF  = _PROJECT_ROOT / "SoniqBoom.conf"
_LEGACY_PREFS = Path.home() / ".soniqboom.prefs.json"


def _resolve_conf_path() -> Path:
    """Find (or create) the canonical SoniqBoom.conf location."""
    # Explicit override — honour it as-is.
    env = os.environ.get("SONIQBOOM_CONF")
    if env:
        return Path(env)

    target = APP_DIR / "SoniqBoom.conf"

    # Migrate legacy project-root config if the new location is empty.
    # Strip stale keys (e.g. "redis") that no longer apply.
    _STALE_KEYS = {"redis", "embedding", "embedding_model", "redis_url", "redis_index"}
    if _LEGACY_CONF.exists() and not target.exists():
        APP_DIR.mkdir(parents=True, exist_ok=True)
        try:
            raw = json.loads(_LEGACY_CONF.read_text(encoding="utf-8"))
            for key in _STALE_KEYS:
                raw.pop(key, None)
            target.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        except Exception:
            shutil.copy2(_LEGACY_CONF, target)  # fallback: copy as-is

    # Migrate legacy prefs file (~/.soniqboom.prefs.json → APP_DIR).
    prefs_target = APP_DIR / "prefs.json"
    if _LEGACY_PREFS.exists() and not prefs_target.exists():
        APP_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_LEGACY_PREFS, prefs_target)

    return target


_CONF_PATH = _resolve_conf_path()
PREFS_PATH = APP_DIR / "prefs.json"


# ── Local conf loader ─────────────────────────────────────────────────────────

def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge *override* into a copy of *base*."""
    result = dict(base)
    for k, v in override.items():
        if k.startswith("_"):
            continue                        # skip comment keys
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        elif v is not None:                 # null values keep the default
            result[k] = v
    return result


_CONF_DEFAULTS: dict[str, Any] = {
    "server": {"host": "0.0.0.0", "port": 8080},
    "art_cache_dir": "",
    "conversion_cache_dir": "",
    "conversion_cache_max_bytes": 4294967296,   # 4 GB default — configurable in Settings → Renderers
    "data_dir": "",
    "merger_interval": 120,
    "merger_max_aof_mb": 32,
    "merger_max_age": 1800,
    "aof_flush_interval": 0.1,
    "scan_zips": True,
    "scan_remote_zips": True,   # also crack open .zip on remote (FTP/SMB) sources
    "startup_reconcile_scan": True,   # incremental rescan of local folders shortly after startup
    "loudness_scan": True,      # measure the loudness of local files without ReplayGain while idle
    "expose_local_files": True,
    "display_startup_logo": True,
    # Internet-radio now-playing cover lookup (library → Discogs → MusicBrainz).
    "radio_art_lookup": True,
    "discogs_token": "",        # optional Discogs personal access token
    # No requests to internet hosts at all (radio directory, lyrics, artist
    # info, online collections, scrobbling, downloads …); env SONIQBOOM_OFFLINE.
    "offline": False,
    "folder_aliases": {},          # { "/abs/path": "alias", ... }
    "network_shares": {},          # { "share_id": { protocol, host, ... }, ... }
    "remote_cache_max_mb": 2048,   # LRU cache limit for remote audio files
    # The longest a Cast / AirPlay / DLNA sender link lives, in hours
    # (core/cast_tokens.ttl_for_playback; CAST_LINK_MAX_HOURS_RANGE).
    "cast_link_max_hours": 24,
    # Sign-in page "Create account" link (read-only accounts; needs an admin
    # to exist first).  Settings → Users.
    "self_registration": True,
    # Passwords set from now on must be 10+ characters with upper- and
    # lowercase letters, a number and a symbol.  Settings → Users.
    "strong_passwords": False,
    "renderers": {
        "sidplayfp_path": "",
        "fluidsynth_path": "",
        "openmpt123_path": "",
        # uade123 (Unix Amiga Delitracker Emulator) covers AHX, Hively,
        # and ~200 other Amiga formats that openmpt123 doesn't decode.
        # Optional; degrades to "renderer not installed" on missing.
        "uade123_path": "",
        # adplay (AdPlug) renders AdLib/OPL2 FM formats — id/Apogee IMF, ROL,
        # CMF, D00, RAD, …  Optional; degrades to a clear 501 when missing.
        "adplay_path": "",
        "soundfont_path": "",
        "soundfonts_dir": "",
        "sid_default_duration": 180,
        "hvsc_autodetect": True,
        "hvsc_source": "local",
    },
    # ── Optional access services ────────────────────────────────────────────
    # Each toggle gates whether the corresponding router + frontend page is
    # mounted on the FastAPI app.  All default ON to preserve historical
    # behaviour — flip individual flags in the Settings → Services panel,
    # via the CLI (``soniqboom services disable subsonic``), or in this
    # config file to disable a service.  Disabled services become 404 to
    # callers, removing both the network attack surface and the startup
    # banner entry.
    "services": {
        "subsonic":   True,   # OpenSubsonic REST API at /rest/* (DSub etc.)
        "multiroom":  True,   # Multiroom controller at /multiroom + WS
        "cast":       True,   # Cast / AirPlay / DLNA discovery (/api/cast)
        # DLNA Media Server — SSDP + UPnP-AV ContentDirectory.  OFF by
        # default because announcing the user's library on the LAN is a
        # privacy-sensitive opt-in: anyone on the same network can
        # browse the track list once enabled.  Flip via Settings →
        # Services or ``soniqboom services enable dlna_server``.
        "dlna_server": False,
        # Public share links (/s/<token>) and Subsonic shares — OFF by
        # default: a link plays its tracks to anyone who has it, with no
        # account.  Unlike the others it applies at once (no restart).
        "sharing": False,
        # Channels (/channels/<token>/stream.mp3): round-the-clock streams of
        # a playlist that any device plays with no account — OFF by default,
        # like share links, and applied at once (no restart).
        "channels": False,
    },
    # The address a share link starts with (e.g. "https://music.example.com")
    # — "" = the address the request that made the link came to (its Host /
    # X-Forwarded-Host).  For a server reached under several names, or one
    # whose Subsonic apps connect by another address than the public one.
    "share_base_url": "",
    # Settings › Services › External access: whether share links, channel URLs
    # and the phone card use ``share_base_url`` (when one is set).  False = the
    # server is used on its own network only: they start with the address the
    # page is open at, and the saved address stays for the next time it is
    # turned on (OpenID Connect goes on returning to it).
    "external_access": True,
    # Settings › Services: "SoniqBoom on your phone" (the QR code and the apps)
    # on desktop Home and in the first start, for every account.
    "phone_card": True,
}


# ── Service-toggle helpers ─────────────────────────────────────────────────
#
# Treated as a tiny module-level API so ``main.py`` can gate router
# inclusion at startup AND admin endpoints can flip flags at runtime
# without re-importing the config module.

SERVICE_NAMES: tuple[str, ...] = ("subsonic", "multiroom", "cast", "dlna_server", "sharing",
                                  "channels")
SERVICE_LABELS: dict[str, str] = {
    "subsonic":    "OpenSubsonic REST API",
    "multiroom":   "Multiroom controller",
    "cast":        "Cast / AirPlay / DLNA (outgoing) — Beta",
    "dlna_server": "DLNA Media Server (incoming) — Beta",
    "sharing":     "Public share links",
    "channels":    "Channels (24/7 streams)",
}
# Services whose switch takes effect at once (checked at every request), not
# at the next restart.
SERVICE_LIVE: frozenset[str] = frozenset({"sharing", "channels"})


def is_service_enabled(name: str) -> bool:
    """Return True when ``name`` (one of :data:`SERVICE_NAMES`) is enabled.

    Looks up ``services.<name>`` in the active config; falls back to the
    default (currently True) when the key is missing — so an older
    SoniqBoom.conf written before this feature shipped doesn't silently
    disable services after upgrade.
    """
    default = _CONF_DEFAULTS["services"].get(name, True)
    try:
        conf = load_local_conf()
    except Exception:
        return default
    svc = conf.get("services") or {}
    val = svc.get(name)
    return default if val is None else bool(val)


# The state of every service as this process started it (``main`` mounts the
# routes once, at import): ``None`` until :func:`record_running_services` ran.
_RUNNING_SERVICES: dict[str, bool] | None = None


def record_running_services() -> dict[str, bool]:
    """Note the switches this run started with (``main``, before it mounts the
    service routes).  A restart-bound service runs as noted here until the next
    restart, whatever its switch says since."""
    global _RUNNING_SERVICES
    _RUNNING_SERVICES = {n: is_service_enabled(n) for n in SERVICE_NAMES}
    return dict(_RUNNING_SERVICES)


def is_service_running(name: str) -> bool:
    """True when ``name`` runs in this process: its switch now for a service
    that applies at once (:data:`SERVICE_LIVE`), else its switch when the
    process started (its switch now when nothing was noted — a router mounted
    without ``main``)."""
    if name in SERVICE_LIVE or _RUNNING_SERVICES is None or name not in _RUNNING_SERVICES:
        return is_service_enabled(name)
    return _RUNNING_SERVICES[name]


def set_service_enabled(name: str, enabled: bool) -> None:
    """Persist ``services.<name> = enabled`` to SoniqBoom.conf atomically."""
    if name not in SERVICE_NAMES:
        raise ValueError(f"Unknown service: {name!r}")
    conf = load_local_conf()
    svc = dict(conf.get("services") or {})
    svc[name] = bool(enabled)
    conf["services"] = svc
    save_local_conf(conf)


def _conf_flag(key: str, default: bool) -> bool:
    """A boolean setting read strictly: a hand-edited ``"false"`` / ``"off"`` /
    ``0`` counts as off and ``"true"`` / ``"on"`` / ``1`` as on; anything
    else (missing, unreadable) is ``default``."""
    try:
        val = load_local_conf().get(key)
    except Exception:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("true", "on", "yes", "1"):
            return True
        if v in ("false", "off", "no", "0"):
            return False
    return default


def is_self_registration_enabled() -> bool:
    """True when visitors may create their own (read-only) account from the
    sign-in page.  Defaults to True when the key is missing."""
    return _conf_flag("self_registration", True)


def set_self_registration_enabled(enabled: bool) -> None:
    """Persist ``self_registration`` to SoniqBoom.conf atomically."""
    def _set(conf: dict) -> None:
        conf["self_registration"] = bool(enabled)
    update_local_conf(_set)


def is_strong_passwords_required() -> bool:
    """True when new passwords must meet the complexity rule
    (``core.users.validate_password``).  Defaults to False."""
    return _conf_flag("strong_passwords", False)


def set_strong_passwords_required(required: bool) -> None:
    """Persist ``strong_passwords`` to SoniqBoom.conf atomically."""
    def _set(conf: dict) -> None:
        conf["strong_passwords"] = bool(required)
    update_local_conf(_set)


# ── Default config template ──────────────────────────────────────────────────
# Written on first run when no SoniqBoom.conf exists anywhere.  Uses a raw
# string so it stays human-readable with inline comments (JSON doesn't support
# comments, but we use _comment keys that are stripped on load).

_CONF_TEMPLATE = """\
{
  "_comment": "SoniqBoom configuration. All fields are optional; missing values use sensible defaults. Restart the server after editing.",

  "server": {
    "_comment": "Bind address and port. Use 127.0.0.1 to restrict to localhost only.",
    "host": "0.0.0.0",
    "port": 8080
  },

  "_comment_storage": "Paths below default to the platform data directory. Set to an absolute path to override.",
  "data_dir": "",
  "art_cache_dir": "",
  "conversion_cache_dir": "",
  "conversion_cache_max_bytes": 4294967296,

  "_comment_persistence": "merger_interval: seconds between checks of the change journal (library.aof); it is folded into library.json once it reaches merger_max_aof_mb megabytes or its oldest change is merger_max_age seconds old. aof_flush_interval: seconds between AOF buffer flushes.",
  "merger_interval": 120,
  "merger_max_aof_mb": 32,
  "merger_max_age": 1800,
  "aof_flush_interval": 0.1,

  "scan_zips": true,
  "scan_remote_zips": true,
  "startup_reconcile_scan": true,
  "expose_local_files": true,
  "display_startup_logo": true,
  "radio_art_lookup": true,
  "discogs_token": "",

  "_comment_offline": "offline: true makes no request to any host on the internet (radio directory, lyrics, artist info, online collections, scrobbling, downloads). Same as SONIQBOOM_OFFLINE=1.",
  "offline": false,

  "_comment_aliases": "Map absolute directory paths to short display names in the UI.",
  "folder_aliases": {},

  "_comment_network": "Network shares are managed via the admin UI. remote_cache_max_mb limits the local cache for remote audio files.",
  "network_shares": {},
  "remote_cache_max_mb": 2048,

  "_comment_ftp_pools": "Optional per-server FTP connection-pool tuning, keyed by 'host:port'. Each entry may set 'scan' (bulk re-index, default 6), 'stream' (playback, default 2), and 'browse' (interactive folder listing, default 1) connection budgets, plus 'auto_grow' (bool) to let the pool probe one extra connection under demand. Managed via the admin UI; env overrides: SONIQBOOM_FTP_SCAN_CONN_PER_HOST / SONIQBOOM_FTP_STREAM_CONN_PER_HOST / SONIQBOOM_FTP_BROWSE_CONN_PER_HOST. Example: {'192.168.1.100:21': {'scan': 6, 'stream': 2, 'browse': 1, 'auto_grow': true}}.",

  "renderers": {
    "_comment": "Leave empty to auto-detect from PATH. Set absolute paths to override.",
    "sidplayfp_path": "",
    "fluidsynth_path": "",
    "openmpt123_path": "",
    "soundfont_path": "",
    "soundfonts_dir": "",
    "sid_default_duration": 180,
    "hvsc_autodetect": true,
    "hvsc_source": "local"
  },

  "_comment_services": "Optional access services. Disable a flag to remove the corresponding router from the FastAPI app — clients then get 404. Toggle live from Settings › Services or `soniqboom services enable|disable <name>`.",
  "services": {
    "subsonic":  true,
    "multiroom": true,
    "cast":      true
  }
}
"""


# Cast sender-link cap (``cast_link_max_hours``, Settings › Services › Cast):
# at least 1 h (the 30-min floor plus a typical track's 2 × duration), at most
# a week — a leaked link stays IP-bound but lives no longer than that.
CAST_LINK_MAX_HOURS_RANGE = (1, 168)
CAST_LINK_MAX_HOURS_DEFAULT = 24


def normalize_cast_link_max_hours(value: Any) -> int:
    """A ``cast_link_max_hours`` value as used: a whole number of hours in
    ``CAST_LINK_MAX_HOURS_RANGE`` (clamped); unreadable → the default."""
    try:
        if isinstance(value, bool):
            raise TypeError
        h = int(value)
    except (TypeError, ValueError, OverflowError):
        return CAST_LINK_MAX_HOURS_DEFAULT
    lo, hi = CAST_LINK_MAX_HOURS_RANGE
    return max(lo, min(hi, h))


def _ensure_conf_file(path: Path) -> None:
    """Create a default SoniqBoom.conf if none exists."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_CONF_TEMPLATE, encoding="utf-8")


# mtime-keyed cache so repeated calls (every admin POST hit ~7 callsites
# previously) don't re-stat + re-parse the JSON file each time.  ``save_local_conf``
# invalidates the entry via ``_invalidate_conf_cache``.
_conf_cache: dict[Path, tuple[float, int, dict[str, Any]]] = {}


def _invalidate_conf_cache(path: Path | None = None) -> None:
    if path is None:
        _conf_cache.clear()
    else:
        _conf_cache.pop(path, None)


class _LoadedConf(dict):
    """A conf as ``load_local_conf`` returned it, remembering that state
    (``_base``): ``save_local_conf`` then writes only what the caller changed
    onto the file as it is when saving — so a save made in between (another
    request, the CLI) is kept, not overwritten with the caller's stale copy."""
    __slots__ = ("_base",)


def _loaded(conf: dict) -> "_LoadedConf":
    out = _LoadedConf(json.loads(json.dumps(conf)))
    out._base = json.loads(json.dumps(conf))
    return out


_MISSING = object()


def _merge3(base: dict, ours: dict, theirs: dict) -> dict:
    """``theirs`` with the changes ``ours`` made to ``base`` applied — key by
    key, nested sections (shares, aliases, services …) key by key too."""
    out = dict(theirs)
    for k in set(base) | set(ours):
        b, o = base.get(k, _MISSING), ours.get(k, _MISSING)
        if o == b:
            continue                                    # not changed by the caller
        if o is _MISSING:
            out.pop(k, None)
            continue
        t = theirs.get(k, _MISSING)
        if isinstance(o, dict) and isinstance(t, dict):
            # A section both sides have: key by key (one neither the defaults
            # nor the loaded file had — e.g. ftp_pools — from an empty base).
            out[k] = _merge3(b if isinstance(b, dict) else {}, o, t)
        else:
            out[k] = o
    return out


class ConfUnreadable(RuntimeError):
    """SoniqBoom.conf exists but can't be parsed — saving now would replace
    what it holds (shares, aliases …) with defaults."""


def load_local_conf(path: Path = _CONF_PATH) -> dict[str, Any]:
    """Load and validate SoniqBoom.conf; return merged-with-defaults dict
    (a fresh copy the caller may change and hand to ``save_local_conf``)."""
    return _loaded(_load_conf(path))


def _load_conf(path: Path, *, strict: bool = False) -> dict[str, Any]:
    """The merged-with-defaults conf (the cached object — callers must not
    change it).  ``strict``: read the file afresh (no cache) and raise
    ``ConfUnreadable`` when it can't be parsed, instead of returning defaults
    — what a save under the lock needs."""
    _ensure_conf_file(path)
    if strict:
        _invalidate_conf_cache(path)
    try:
        st = path.stat()
        cached = _conf_cache.get(path)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    except OSError:
        st = None

    conf = dict(_CONF_DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        conf = _deep_merge(conf, raw)
    except Exception as exc:
        if strict and path.exists():
            raise ConfUnreadable(f"SoniqBoom.conf ({path}) can't be read: {exc}") from exc
        warnings.warn(f"SoniqBoom.conf: could not load '{path}': {exc}", stacklevel=2)
        return conf

    if st is not None:
        _conf_cache[path] = (st.st_mtime_ns, st.st_size, json.loads(json.dumps(conf)))
    return conf


def _atomic_write_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically.

    The previous code did ``path.write_text(...)``: a crash mid-write leaves
    a half-written ``SoniqBoom.conf`` / ``prefs.json`` and the next launch
    falls back to defaults.  Write to a per-call unique tmp file in the same
    directory (so two concurrent writers can't overwrite each other's tmp
    on the way to ``os.replace``), fsync file *and* parent directory (so a
    power loss can't lose the rename), then ``os.replace`` to swap.
    """
    import secrets

    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = f".{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp = path.with_suffix(path.suffix + suffix)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    # fsync the directory so the rename itself is durable across crashes.
    try:
        dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _conf_flock(path: Path):
    """Context-manager helper that flocks the sidecar lock for *path*.

    Yields ``(lock_fd, lock_path)`` — caller releases it with
    ``_conf_flock_release`` (the lock file is kept).  Falls through with ``lock_fd=None``
    if fcntl isn't available (Windows) so callers can still proceed
    best-effort.
    """
    lock_path = path.with_suffix(path.suffix + ".lock")
    try:
        import fcntl
    except ImportError:
        return None, lock_path

    try:
        lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return lock_fd, lock_path
    except OSError as exc:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "config: flock on %s failed (%s); proceeding without "
            "inter-process serialisation",
            lock_path, exc,
        )
        return None, lock_path


def _conf_flock_release(lock_fd, lock_path: Path) -> None:
    if lock_fd is None:
        return
    try:
        import fcntl as _f
        _f.flock(lock_fd, _f.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(lock_fd)
    except OSError:
        pass
    # The sidecar is kept: unlinking it let a waiter lock the old file while a
    # new writer created and locked a fresh one — two "exclusive" holders.


def update_local_conf(
    updater,
    path: Path = _CONF_PATH,
) -> dict[str, Any]:
    """Atomically read-modify-write SoniqBoom.conf under the inter-process lock.

    ``updater(conf)`` receives the merged-with-defaults conf dict and may
    mutate it in place or return a replacement.  The whole load → mutate
    → save cycle stays under ``fcntl.flock`` so two concurrent
    ``update_local_conf`` calls can't lose each other's updates.
    """
    lock_fd, lock_path = _conf_flock(path)
    try:
        conf = _loaded(_load_conf(path, strict=True))
        new_conf = updater(conf)
        if new_conf is None:
            new_conf = conf
        # Write under the lock already held: flock is per open file, so
        # save_local_conf taking it again on a new fd would wait forever.
        _write_local_conf(new_conf, path)
        return new_conf
    finally:
        _conf_flock_release(lock_fd, lock_path)


def save_local_conf(data: dict[str, Any], path: Path = _CONF_PATH) -> dict[str, Any]:
    """Persist updated conf (round-trips comments as they are stripped by json).

    Read-modify-write is serialised via a sidecar ``.lock`` file and
    ``fcntl.flock`` so two processes (e.g. server + a CLI invocation, or
    two admin POSTs racing) can't lose each other's update — only the
    tmp-file collision was fixed previously.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd, lock_path = _conf_flock(path)
    try:
        if isinstance(data, _LoadedConf):
            # Only the caller's own changes, onto the conf as it is now (read
            # afresh: a same-size write within one mtime tick must not be
            # merged against a stale cached copy).  An unreadable file is not
            # overwritten with defaults + this change: ConfUnreadable.
            ours = json.loads(json.dumps(data))
            merged = _merge3(data._base, ours, _load_conf(path, strict=True))
            _write_local_conf(merged, path)
            # A second save of this conf adds only what changed after this one
            # (never re-applies what it saved over another writer's change).
            data._base = ours
            return merged
        _write_local_conf(data, path)
        return data
    finally:
        _conf_flock_release(lock_fd, lock_path)


def _write_local_conf(data: dict[str, Any], path: Path) -> None:
    """Write ``data`` to ``path``; the caller holds the conf lock."""
    # Preserve top-level _comment if the file already has one
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    merged = {k: v for k, v in existing.items() if k.startswith("_")}
    merged.update({k: v for k, v in data.items() if not k.startswith("_")})
    _atomic_write_text(path, json.dumps(merged, indent=2))
    _invalidate_conf_cache(path)



# Load once at import time
_local_conf = load_local_conf()


def _conf_int(section: str, key: str, default: int) -> int:
    """Read an int from the local conf WITHOUT letting a garbage value brick
    startup — eager ``int(...)`` in a Settings class-body default runs at
    import time, so ``sid_render_parallel: "abc"`` would raise before the
    server could even log a complaint.  Fall back to the default instead."""
    try:
        return int(_local_conf.get(section, {}).get(key, default))
    except (TypeError, ValueError):
        return default


def _conf_float(section: str, key: str, default: float) -> float:
    """``_conf_int`` for a float value."""
    try:
        return float(_local_conf.get(section, {}).get(key, default))
    except (TypeError, ValueError):
        return default


# ── Pydantic settings ─────────────────────────────────────────────────────────

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SONIQBOOM_",
        env_file=str(Path.home() / ".soniqboom.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server — defaults from SoniqBoom.conf
    host: str = _local_conf["server"]["host"]
    port: int = _local_conf["server"]["port"]

    # Audio
    ffmpeg_path:      str = "ffmpeg"
    ffprobe_path:     str = "ffprobe"
    transcode_format: str = "flac"

    # Library — bootstrap dirs (can also be set via the UI)
    library_dirs: list[str] = []

    # Plugin discovery path
    plugin_dirs: str = ""

    # Art cache — filesystem directory for cover art thumbnails and full art
    art_cache_dir: str = _local_conf.get("art_cache_dir", "")

    # Renderers for non-PCM formats (SID, MIDI, tracker modules)
    sidplayfp_path:     str = _local_conf.get("renderers", {}).get("sidplayfp_path", "")
    fluidsynth_path:    str = _local_conf.get("renderers", {}).get("fluidsynth_path", "")
    openmpt123_path:    str = _local_conf.get("renderers", {}).get("openmpt123_path", "")
    uade123_path:       str = _local_conf.get("renderers", {}).get("uade123_path", "")
    # adplay (AdPlug) — AdLib/OPL2 FM formats: id/Apogee IMF, ROL, CMF, D00,
    # RAD, LucasArts LAA, Sierra SCI, DOSBox DRO, …  Optional; clear 501 if absent.
    adplay_path:        str = _local_conf.get("renderers", {}).get("adplay_path", "")
    # Atari ST renderers.  psgplay (SNDH) is built from source by install.sh;
    # sc68 (.sc68 disks) comes from Homebrew/distro packages.  StSound (.ym)
    # is vendored + compiled on first use — no path setting needed.
    psgplay_path:       str = _local_conf.get("renderers", {}).get("psgplay_path", "")
    sc68_path:          str = _local_conf.get("renderers", {}).get("sc68_path", "")
    # zxtune123 — PSF console-music family (PSF/PSF2/USF/GSF/2SF/SSF/DSF).
    zxtune123_path:     str = _local_conf.get("renderers", {}).get("zxtune123_path", "")
    # kssrender (libkss) — MSX / Sega Master System KSS, built from source by
    # install.sh (soniqboom/native/kssrender); without it KSS plays through libgme.
    kssrender_path:     str = _local_conf.get("renderers", {}).get("kssrender_path", "")
    # dsfrender (Highly Theoretical) — Dreamcast / Naomi DSF, built from source by
    # install.sh (soniqboom/native/dsfrender); without it DSF plays through zxtune123.
    dsfrender_path:     str = _local_conf.get("renderers", {}).get("dsfrender_path", "")
    # milkyrender (MilkyPlay) — early DSIK modules ("DSM\x10" .dsm), built from
    # source by install.sh (soniqboom/native/milkyrender); without it they
    # don't play (a RIFF DSMF .dsm plays through libopenmpt either way).
    milkyrender_path:   str = _local_conf.get("renderers", {}).get("milkyrender_path", "")
    # mlrender (musicline_playback) — Musicline Editor tunes uade renders only
    # as silence, built from source by install.sh (soniqboom/native/mlrender).
    mlrender_path:      str = _local_conf.get("renderers", {}).get("mlrender_path", "")
    # mdxrender (portable_mdx: MXDRV + X68Sound) — Sharp X68000 MDX songs and
    # their PDX samples, built from source by install.sh (soniqboom/native/mdxrender).
    mdxrender_path:     str = _local_conf.get("renderers", {}).get("mdxrender_path", "")
    # gt2reloc (GoatTracker 2) — converts a GoatTracker song to a C64 .sid
    # that sidplayfp plays; built from source by install.sh
    # (soniqboom/native/goattracker).
    gt2reloc_path:      str = _local_conf.get("renderers", {}).get("gt2reloc_path", "")
    # sunvoxrender (the SunVox Library) — SunVox projects, built from source by
    # install.sh (soniqboom/native/sunvoxrender).
    sunvoxrender_path:  str = _local_conf.get("renderers", {}).get("sunvoxrender_path", "")
    # furnace (Furnace's headless player) — FamiTracker modules, built from
    # source by install.sh (soniqboom/native/furnace).
    furnace_path:       str = _local_conf.get("renderers", {}).get("furnace_path", "")
    # xmprender (libxmp) — the modules only libxmp plays (Archimedes Tracker,
    # Coconizer, FlexTrax, Funktracker, Liquid Tracker, Megatracker, packed
    # Amiga modules), built from source by install.sh (soniqboom/native/xmprender).
    xmprender_path:     str = _local_conf.get("renderers", {}).get("xmprender_path", "")
    # sawteethrender (NostalgicPlayer's Sawteeth player, ported to C) — Sawteeth
    # songs, built from source by install.sh (soniqboom/native/sawteethrender).
    sawteethrender_path: str = _local_conf.get("renderers", {}).get("sawteethrender_path", "")
    # soundmonrender (NostalgicPlayer's SoundMon player, ported to C) — SoundMon
    # 1.0 modules, which uade refuses; built from source by install.sh
    # (soniqboom/native/soundmonrender).
    soundmonrender_path: str = _local_conf.get("renderers", {}).get("soundmonrender_path", "")
    # midirender (libADLMIDI / libOPNMIDI / libmt32emu) — MIDI-family songs
    # on an OPL3 or OPN2 FM synth or an MT-32, and the game MIDI formats (XMI,
    # DMX MUS, HMI / HMP …); built from source by install.sh
    # (soniqboom/native/midirender).
    midirender_path:    str = _local_conf.get("renderers", {}).get("midirender_path", "")
    # The synth Standard MIDI files (.mid / .kar / .rmi) play on: "soundfont"
    # (FluidSynth with the chosen SoundFont — the default), "opl3", "opn2" or
    # "mt32"; and the one the game MIDI formats play on: "opl3" (the default,
    # with the format's own FM bank), "opn2" or "mt32".
    midi_synth:         str = (lambda v: v if v in ("soundfont", "opl3", "opn2", "mt32")
                               else "soundfont")(
        str(_local_conf.get("renderers", {}).get("midi_synth", "soundfont")).lower())
    game_midi_synth:    str = (lambda v: v if v in ("opl3", "opn2", "mt32") else "opl3")(
        str(_local_conf.get("renderers", {}).get("game_midi_synth", "opl3")).lower())
    # The folder holding the user's own MT-32 / CM-32L control and PCM ROM
    # images (SoniqBoom ships none); empty = not set (MT-32 can't play).
    mt32_rom_dir:       str = _local_conf.get("renderers", {}).get("mt32_rom_dir", "")
    soundfont_path:     str = _local_conf.get("renderers", {}).get("soundfont_path", "")
    soundfonts_dir:     str = _local_conf.get("renderers", {}).get("soundfonts_dir", "")
    sid_default_duration: int = _local_conf.get("renderers", {}).get("sid_default_duration", 180)
    # SID render pool size — caps concurrent sidplayfp AUDIO renders.  Applies
    # SEPARATELY to each of the two render paths: the PROGRESSIVE pool (web-UI
    # streaming; live streams plus abandoned-but-finishing "detached" renders,
    # live-first) and the BLOCKING pool (Subsonic/DLNA/cast + web plays that
    # spill past the progressive pool).  Each render holds ~one CPU core at
    # ~15x realtime.  Worst-case concurrent sidplayfp is therefore
    # 2×sid_render_parallel (both pools full) + up to 3 more from the separate
    # per-voice VU generator (one tune, 3 isolation passes).  Lower on small
    # hosts.
    sid_render_parallel: int = _conf_int("renderers", "sid_render_parallel", 3)
    # SID render fidelity (sidplayfp, ReSIDfp core).  Defaults leave sidplayfp
    # honouring each tune's own PSID header — i.e. exactly the pre-setting
    # behaviour, so existing conversion-cache keys stay valid until changed.
    #   sid_model:        "auto" (tune decides) | "6581" (-mo) | "8580" (-mn)
    #   sid_model_force:  append sidplayfp's 'f' — override even tunes that
    #                     declare a specific chip (else the flag is a hint)
    #   sid_filter:       False adds -nf (filter emulation off)
    #   sid_filter_curve: 0.0-1.0 -> --fcurve=<num>; -1 = sidplayfp default
    #   sid_digiboost:    8580 digiboost hack for louder sample playback
    sid_model:          str   = _local_conf.get("renderers", {}).get("sid_model", "auto")
    sid_model_force:    bool  = bool(_local_conf.get("renderers", {}).get("sid_model_force", False))
    sid_filter:         bool  = bool(_local_conf.get("renderers", {}).get("sid_filter", True))
    sid_filter_curve:   float = float(_local_conf.get("renderers", {}).get("sid_filter_curve", -1.0))
    sid_digiboost:      bool  = bool(_local_conf.get("renderers", {}).get("sid_digiboost", False))
    # Amiga modules, stereo width and loops / endings (2.3.0) — read through
    # ``core/render_options`` (which validates them):
    #   amiga_resampler: libopenmpt's Amiga (Paula) resampler for Amiga
    #                    modules: "auto" (default) | "a500" | "a1200" | "off"
    #   stereo_width:    retro tunes' stereo width at playback, percent
    #                    (100 = as rendered; the render stays the reference)
    #   tracker_loops / chip_loops: loop count, 0 = the engine's default
    #   tracker_fade / chip_fade:   fade seconds, -1 = the engine's default
    #   sid_fade:        fade over the end of a SID's length, 0 = none
    amiga_resampler:    str   = str(_local_conf.get("renderers", {}).get("amiga_resampler", "auto"))
    stereo_width:       int   = _conf_int("renderers", "stereo_width", 100)
    tracker_loops:      int   = _conf_int("renderers", "tracker_loops", 0)
    tracker_fade:       float = _conf_float("renderers", "tracker_fade", -1.0)
    chip_loops:         int   = _conf_int("renderers", "chip_loops", 0)
    chip_fade:          float = _conf_float("renderers", "chip_fade", -1.0)
    sid_fade:           float = _conf_float("renderers", "sid_fade", 0.0)
    # HVSC integration — point at the High Voltage SID Collection's
    # ``DOCUMENTS/`` folder (containing Songlengths.md5 + STIL.txt) to
    # get per-tune accurate durations and STIL commentary.  Empty = off.
    hvsc_docs_path:    str = _local_conf.get("renderers", {}).get("hvsc_docs_path", "")
    # When true (default), a scan that turns up SID files but has no HVSC path
    # configured will look for a ``DOCUMENTS/`` folder up the tree and auto-set
    # it.  Never overrides a path the user set.  Turn off to disable detection.
    hvsc_autodetect:   bool = bool(_local_conf.get("renderers", {}).get("hvsc_autodetect", True))
    # Where the HVSC documents come from: "local" (``hvsc_docs_path``, empty =
    # no HVSC) or "online" (downloaded from the 6581.nl mirror and checked
    # weekly — ``core/hvsc_download``; the local path is then not used).
    hvsc_source:       str = ("online" if _local_conf.get("renderers", {}).get("hvsc_source")
                              == "online" else "local")
    # libgme renderer (E-14) — covers NSF/SPC/GBS/VGM/AY/KSS/SAP/HES/GYM.
    # Path to the ``gme`` CLI (from gme-tools or similar) that writes WAV
    # to stdout from a chiptune file.  Empty disables — falls back to
    # ffmpeg's gme plugin if it's compiled in.
    gme_path:          str = _local_conf.get("renderers", {}).get("gme_path", "")

    # Conversion cache (rendered SID/MIDI/tracker WAV files)
    conversion_cache_dir: str = _local_conf.get("conversion_cache_dir", "")
    conversion_cache_max_bytes: int = int(
        _local_conf.get("conversion_cache_max_bytes", 4 * 1024 ** 3)
    )
    # Finished renders are compressed losslessly in the background (WavPack
    # through ffmpeg; ``core/conversion_cache`` packed entries).  False keeps
    # new renders as plain WAV (packs already made are still read).
    conversion_cache_pack: bool = bool(_local_conf.get("conversion_cache_pack", True))

    # ZIP-extract cache (stable disk path for ZIP-contained tracks so a
    # browser's 5–20 Range requests per playback don't re-extract the
    # whole archive each time).  Defaults to 2 GB — the stream layer
    # also caps live to min(2 GB, conversion_cache_max_bytes/4) so a
    # cache-budget cut implicitly tightens the ZIP budget too.
    zip_extract_cache_max_mb: int = int(
        _local_conf.get("zip_extract_cache_max_mb", 2048)
    )
    # The longest a Cast / AirPlay / DLNA sender link lives (hours, 1–168);
    # Settings › Services › Cast sets it live (core/cast_tokens reads it).
    cast_link_max_hours: int = normalize_cast_link_max_hours(
        _local_conf.get("cast_link_max_hours", CAST_LINK_MAX_HOURS_DEFAULT))

    # Persistence (in-memory store → disk)
    data_dir: str = _local_conf.get("data_dir", "")
    merger_interval: int = int(_local_conf.get("merger_interval", 120))
    # A merge (a full rewrite of library.json) runs once the AOF reaches this
    # size or its oldest change this age — not at every check (core/merger.py).
    merger_max_aof_mb: float = float(_local_conf.get("merger_max_aof_mb", 32))
    merger_max_age: float = float(_local_conf.get("merger_max_age", 1800))
    aof_flush_interval: float = float(_local_conf.get("aof_flush_interval", 0.1))

    # ZIP scanning — treat ZIP files as virtual directories
    scan_zips: bool = _local_conf.get("scan_zips", True)
    # Remote ZIP traversal — also crack open .zip on FTP/SMB sources (each
    # archive is downloaded once to the remote cache, then enumerated).
    scan_remote_zips: bool = _local_conf.get("scan_remote_zips", True)
    # A few minutes after startup, incrementally rescan the local folders so
    # files added / changed / removed while the server was stopped are picked
    # up (the folder watcher only sees changes while it runs).
    startup_reconcile_scan: bool = bool(_local_conf.get("startup_reconcile_scan", True))
    # While no render runs, measure the loudness (EBU R128) of local files
    # without ReplayGain tags, for volume leveling (``core/loudness``).
    loudness_scan: bool = bool(_local_conf.get("loudness_scan", True))

    # UI — startup logo animation
    display_startup_logo: bool = _local_conf.get("display_startup_logo", True)

    # Internet-radio now-playing cover lookup.  ``radio_art_lookup`` gates
    # sending the ICY artist/title to MusicBrainz/Discogs to find a cover (on
    # by default; turn off for strict privacy).  ``discogs_token`` (optional
    # personal access token) enables the Discogs source, tried before
    # MusicBrainz when present; the web page saves it encrypted, as
    # ``discogs_token_enc`` (``_discogs_token_from_conf``).
    radio_art_lookup: bool = bool(_local_conf.get("radio_art_lookup", True))
    discogs_token: str = _local_conf.get("discogs_token", "")

    # Game box covers from IGDB (``core/igdb_cover``) with the user's own
    # Twitch application: its client id and secret (both empty = off).  The
    # web page saves the secret encrypted, as ``igdb_client_secret_enc``
    # (``_igdb_secret_from_conf``).
    igdb_client_id: str = _local_conf.get("igdb_client_id", "")
    igdb_client_secret: str = _local_conf.get("igdb_client_secret", "")

    # Offline mode (``SONIQBOOM_OFFLINE=1`` / conf ``offline: true``): the
    # server makes no request to a host on the internet — ``core.netpolicy``.
    offline: bool = bool(_local_conf.get("offline", False))

    # Location / alias display
    expose_local_files: bool = _local_conf.get("expose_local_files", True)
    folder_aliases: dict = _local_conf.get("folder_aliases", {})

    @field_validator("library_dirs", mode="before")
    @classmethod
    def _parse_list(cls, v):
        if isinstance(v, str):
            return json.loads(v) if v.startswith("[") else [v]
        return v


def load_prefs() -> dict:
    try:
        if PREFS_PATH.exists():
            return json.loads(PREFS_PATH.read_text())
    except (OSError, ValueError):
        # Corrupt/unreadable prefs must not raise — callers (and the demozoo
        # auto-apply toggle) fall back to defaults, and the next save_prefs
        # overwrites the bad file, self-healing.  Mirrors load_local_conf.
        import logging
        logging.getLogger(__name__).warning(
            "prefs file unreadable/corrupt; using defaults", exc_info=True)
    return {}


def save_prefs(data: dict) -> None:
    _atomic_write_text(PREFS_PATH, json.dumps(data, indent=2))


settings = Settings()


def _discogs_token_from_conf() -> None:
    """The Discogs token the web page saved — encrypted, as
    ``discogs_token_enc`` (``core.credentials``) — when neither the
    environment nor a plain ``discogs_token`` in the conf sets one."""
    if settings.discogs_token or not _local_conf.get("discogs_token_enc"):
        return
    try:
        from soniqboom.core.credentials import decrypt
        settings.discogs_token = decrypt(str(_local_conf["discogs_token_enc"])) or ""
    except Exception:                                   # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("the saved Discogs token couldn't be read")


_discogs_token_from_conf()


def _igdb_secret_from_conf() -> None:
    """The IGDB (Twitch) client secret the web page saved — encrypted, as
    ``igdb_client_secret_enc`` — when neither the environment nor a plain
    ``igdb_client_secret`` in the conf sets one."""
    if settings.igdb_client_secret or not _local_conf.get("igdb_client_secret_enc"):
        return
    try:
        from soniqboom.core.credentials import decrypt
        settings.igdb_client_secret = decrypt(str(_local_conf["igdb_client_secret_enc"])) or ""
    except Exception:                                   # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("the saved IGDB client secret couldn't be read")


_igdb_secret_from_conf()


def get_soundfonts_dir() -> Path:
    """Return resolved soundfonts directory, creating it if needed."""
    if settings.soundfonts_dir:
        p = Path(settings.soundfonts_dir)
    else:
        # The previous fallback resolved next to the source tree.  Inside the
        # Nuitka-built .app bundle that path is read-only, so any upload
        # attempt raised PermissionError.  Detect a bundled layout (the
        # module ends up under ``.app/Contents/.../soniqboom``) and fall
        # back to a user-writable directory in Application Support.
        module_root = Path(__file__).resolve()
        if ".app/Contents/" in str(module_root):
            p = Path.home() / "Library" / "Application Support" / "SoniqBoom" / "soundfonts"
        else:
            p = module_root.parent.parent / "soundfonts"
    p.mkdir(parents=True, exist_ok=True)
    return p


def seed_default_soundfont() -> Path | None:
    """Link ``SONIQBOOM_DEFAULT_SOUNDFONT`` (the Docker image's General MIDI
    SoundFont) into the SoundFonts folder when that folder holds none — the
    image keeps the folder on the /data volume, which starts empty.  The link
    made, or None."""
    src = os.environ.get("SONIQBOOM_DEFAULT_SOUNDFONT", "")
    if not src or not Path(src).is_file():
        return None
    sf_dir = get_soundfonts_dir()
    fonts = [*sf_dir.glob("*.sf2"), *sf_dir.glob("*.sf3")]
    for f in fonts:
        if f.is_symlink() and not f.exists():           # a link to a font that's gone
            try:
                f.unlink()
            except OSError:
                pass
    if any(f.is_file() for f in fonts):
        return None
    link = sf_dir / Path(src).name
    try:
        link.symlink_to(src)
    except OSError:
        return None
    return link


def get_active_soundfont() -> Path | None:
    """Return the active soundfont path, or None.

    The chosen one (``renderers.soundfont_path``) when it can be read, else a
    file of the same name in the SoundFonts folder (the same SoundFont moved
    there) — never another SoundFont in its place: a chosen one that can't
    be found is None (``missing_soundfont`` names it).  With none chosen, the
    first SoundFont in the folder by name."""
    if settings.soundfont_path:
        p = Path(settings.soundfont_path)
        if p.exists():
            return p
        same = get_soundfonts_dir() / p.name
        if p.name and same.is_file():
            return same
        return None
    # Try to find any .sf2/.sf3 in soundfonts dir
    sf_dir = get_soundfonts_dir()
    for sf in sorted(sf_dir.glob("*.sf2")):
        if sf.is_file():
            return sf
    for sf in sorted(sf_dir.glob("*.sf3")):
        if sf.is_file():
            return sf
    return None


async def active_soundfont_async() -> Path | None:
    """``get_active_soundfont`` off the event loop (its stats may reach an
    external or network drive)."""
    import asyncio
    return await asyncio.to_thread(get_active_soundfont)


def missing_soundfont() -> str | None:
    """The chosen SoundFont's path when it can't be found (neither where it
    was chosen nor by name in the SoundFonts folder), else None."""
    if settings.soundfont_path and get_active_soundfont() is None:
        return str(settings.soundfont_path)
    return None


def get_data_dir() -> Path:
    """Return resolved data directory for persistence (library.json, library.aof).

    Defaults to APP_DIR (~/Library/Application Support/SoniqBoom on macOS)
    so that AOF writes and merger snapshots hit the local SSD, not a
    potentially slow NFS/SMB mount.  Override with ``data_dir`` in
    SoniqBoom.conf or the SONIQBOOM_DATA_DIR env var.
    """
    if settings.data_dir:
        p = Path(settings.data_dir)
    else:
        p = APP_DIR
        # Auto-migrate from the old project-relative location (which may
        # sit on a network volume).  Check for the snapshot file, not the
        # directory — the config migration may have already created APP_DIR.
        old_dir = _PROJECT_ROOT / "data"
        if old_dir.exists() and not (p / "library.json").exists():
            p.mkdir(parents=True, exist_ok=True)
            for name in ("library.json", "library.json.bak", "library.aof"):
                src = old_dir / name
                dst = p / name
                if src.exists() and not dst.exists():
                    shutil.copy2(src, dst)
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_art_cache_dir() -> Path:
    """Return resolved art cache directory, creating it if needed.

    Defaults to APP_DIR/cache/art (local SSD) rather than the project
    directory which may sit on a slow network mount.
    """
    if settings.art_cache_dir:
        p = Path(settings.art_cache_dir)
    else:
        p = APP_DIR / "cache" / "art"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_conversion_cache_dir() -> Path:
    """Return resolved conversion cache directory, creating sub-dirs if needed.

    Defaults to APP_DIR/cache/conversion (local SSD).
    """
    if settings.conversion_cache_dir:
        p = Path(settings.conversion_cache_dir)
    else:
        p = APP_DIR / "cache" / "conversion"
    # All rendered format_types (``_cache_path`` also mkdirs on demand, but
    # pre-creating keeps the layout predictable and warmup_from_disk happy).
    # Keep in sync via conversion_cache.FORMAT_TYPES (imported lazily to
    # avoid a config<->cache import cycle at boot).
    for sub in ("sid", "midi", "tracker", "uade", "hvl", "gme",
                "adlib", "imf", "sndh", "ym", "sc68", "psf", "transcoded"):
        (p / sub).mkdir(parents=True, exist_ok=True)
    return p
