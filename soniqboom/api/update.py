# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Update notice and upgrade — ``/api/admin/update`` (admins only).

Every route needs a signed-in admin (``admin._require_token``, and not the
first-run window before any account exists — nobody could set the Watchtower
address there for the token an admin types later); the state-changing ones
(POST / PUT) are refused when another site started them
(``main._cross_origin_refused``).

* ``GET  /update``            — this server's version and install type, the
  latest release found, whether one is available / skipped, the update steps
  for this install, the upgrade's progress and last result, the settings.
* ``POST /update/check``      — look now (409 while offline).
* ``POST /update/players``    — look at the players now and update what isn't at
  this version's (202; 409 while one runs or on an install that has none of
  its own); its steps come as ``players_update`` frames.
* ``PUT  /update/settings``   — ``{"check": bool}``, ``{"players": bool}``
  (update players automatically), ``{"watchtower_url": "…"}``,
  ``{"watchtower_token": "…"}`` (empty removes it; saved encrypted).
* ``POST /update/skip``       — ``{"version"}``: no toast or badge for it.
* ``GET  /update/preflight``  — ``{"needs_install"}`` from the release's
  ``.install-inputs`` asset (null when unknown), for the confirmation.
* ``POST /update/upgrade``    — ``{"version"}`` (must be the latest found):
  starts the one-click upgrade of a ZIP / git install (202); progress comes
  as ``update_progress`` frames on the library WebSocket.
* ``POST /update/watchtower`` — asks Watchtower to update the container (a
  container of the prebuilt image only).
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from soniqboom import __version__
from soniqboom.api.admin import _require_token
from soniqboom.core import hostenv, netpolicy, players
from soniqboom.core import update_check as uc
from soniqboom.core import updater

log = logging.getLogger(__name__)
router = APIRouter()

_tasks: set = set()


def _real_admin(tok: str = Depends(_require_token)) -> str:
    if not str(tok).startswith("user:"):
        raise HTTPException(403, "Create an admin account first.")
    return tok


def _install_pending(result: "dict | None") -> bool:
    """The last upgrade changed what install.sh installs, install.sh hasn't
    run since (its stamp still differs from this tree), and the server's own
    look at the players (``core/players``) left something for it."""
    if not (result and result.get("status") == "ok" and result.get("needs_install")
            and result.get("to") == __version__):
        return False
    if not players.needs_admin():
        return False
    from soniqboom.core import install_inputs
    return install_inputs.read_stamp(uc.APP_ROOT / ".venv") != install_inputs.digest(uc.APP_ROOT)


def _offline() -> bool:
    """Offline mode keeps the check (and the upgrade) from GitHub — the same
    test the requests themselves make (``netpolicy.blocked``)."""
    return netpolicy.blocked(uc.API_LATEST)


def _status() -> dict:
    state = uc.load_state()
    kind = uc.install_type()
    sup = uc.supervisor() if kind in ("zip", "git") else None
    rel = uc.available(state)
    latest = state.get("latest") if isinstance(state.get("latest"), dict) else None
    wt = updater.watchtower_settings()
    tok = wt["token"]
    result = updater.last_result()
    out = {
        "version": __version__,
        "install_type": kind,
        "one_click": None if sup else uc.one_click_kind(kind),
        "supervisor": sup,
        "check_enabled": uc.check_enabled(),
        "offline": _offline(),
        "last_check": state.get("last_check"),
        "last_error": state.get("last_error"),
        "latest": latest,
        "available": rel is not None,
        "skipped": state.get("skipped"),
        "steps": uc.update_steps(kind, (rel or latest or {}).get("version"), supervisor=sup),
        "releases_page": uc.RELEASES_PAGE,
        "progress": updater.progress(),
        "result": result,
        "install_pending": _install_pending(result),
        "players": players.status(),
        "watchtower": {"url": wt["url"], "token_set": bool(tok),
                       "ends_with": tok[-4:] if len(tok) >= 8 else ""},
    }
    if hostenv.managed():
        # (installed by the Windows installer: the notices name its Start-menu
        #  entry instead of install.sh — update_notice.js; no key elsewhere)
        out["windows"] = True
    return out


@router.get("/update")
async def update_status(_tok: str = Depends(_real_admin)):
    return await asyncio.to_thread(_status)


@router.post("/update/check")
async def update_check_now(_tok: str = Depends(_real_admin)):
    if _offline():
        raise HTTPException(409, "Offline mode is on: SoniqBoom doesn't look for updates.")
    await uc.check_now()
    return await asyncio.to_thread(_status)


@router.put("/update/settings")
async def update_settings(body: dict, _tok: str = Depends(_real_admin)):
    from soniqboom.config import ConfUnreadable, update_local_conf
    if not isinstance(body, dict):
        raise HTTPException(400, "Send a JSON object.")
    if "check" in body:
        if not isinstance(body["check"], bool):
            raise HTTPException(400, '"check" is true or false.')
    if "players" in body and not isinstance(body["players"], bool):
        raise HTTPException(400, '"players" is true or false.')
    url = body.get("watchtower_url")
    if url is not None:
        if not isinstance(url, str) or (url.strip() and not updater.valid_watchtower_url(url.strip())):
            raise HTTPException(400, "The Watchtower URL is an http:// or https:// address "
                                     "(e.g. http://watchtower:8080).")
    token = body.get("watchtower_token")
    if token is not None and (not isinstance(token, str) or len(token) > 512
                              or any(c.isspace() for c in token.strip())):
        raise HTTPException(400, "That isn't a Watchtower API token.")
    enc = None
    if isinstance(token, str) and token.strip():
        from soniqboom.core.credentials import encrypt
        enc = encrypt(token.strip())

    def _apply(conf: dict) -> dict:
        if "check" in body:
            conf["update_check"] = body["check"]
        if "players" in body:
            conf["players_auto"] = body["players"]
        if url is not None:
            if url.strip():
                conf["watchtower_url"] = url.strip()
            else:
                conf.pop("watchtower_url", None)
        if token is not None:
            if enc:
                conf["watchtower_token_enc"] = enc
            else:
                conf.pop("watchtower_token_enc", None)
        return conf
    try:
        await asyncio.to_thread(update_local_conf, _apply)
    except ConfUnreadable as exc:
        raise HTTPException(409, f"SoniqBoom.conf couldn't be read, so nothing was saved: {exc}")
    if body.get("players") is True and players.status().get("pending"):
        players.start()                                 # (what it found while it was off)
    return await asyncio.to_thread(_status)


@router.post("/update/players")
async def update_players(tok: str = Depends(_real_admin)):
    if not await asyncio.to_thread(players.applies):
        raise HTTPException(409, "This install brings its players with it.")
    if updater.is_running():
        raise HTTPException(409, "An upgrade is running; the players are looked at after it.")
    if players.busy() or players.start(force=True) is None:
        raise HTTPException(409, "The players are being looked at already.")
    log.info("players: a check requested by %s", tok)
    return JSONResponse({"started": True}, status_code=202)


@router.post("/update/skip")
async def update_skip(body: dict, _tok: str = Depends(_real_admin)):
    ver = body.get("version") if isinstance(body, dict) else None
    if uc.parse_version(ver) is None:
        raise HTTPException(400, 'Send {"version": "x.y.z"}.')
    await asyncio.to_thread(uc.skip_version, ".".join(map(str, uc.parse_version(ver))))
    return await asyncio.to_thread(_status)


def _latest_version_or_409(body) -> str:
    ver = body.get("version") if isinstance(body, dict) else None
    rel = uc.available(uc.load_state())
    if rel is None:
        raise HTTPException(409, "No newer release is known — check for updates first.")
    if ver != rel["version"]:
        raise HTTPException(409, f"The latest release is {rel['version']}.")
    return ver


@router.get("/update/preflight")
async def update_preflight(_tok: str = Depends(_real_admin)):
    rel = uc.available(uc.load_state())
    if rel is None or netpolicy.blocked(updater.release_urls(rel["version"])["inputs"]):
        return {"needs_install": None}
    return {"needs_install": await asyncio.to_thread(updater.release_needs_install,
                                                     rel["version"])}


@router.post("/update/upgrade")
async def update_upgrade(body: dict, tok: str = Depends(_real_admin)):
    version = _latest_version_or_409(body)
    if netpolicy.blocked(updater.release_urls(version)["zip"]):
        raise HTTPException(409, "Offline mode is on: the upgrade can't download the release.")
    kind = uc.install_type()
    try:
        updater.check_can_start(version, kind)
    except updater.UpdateError as exc:
        raise HTTPException(409, str(exc))
    await players.stop()               # (a build's sources are about to be replaced)
    log.warning("upgrade to %s requested by %s", version, tok)
    loop = asyncio.get_running_loop()

    def _restart(lp) -> None:
        from soniqboom.api.admin import _do_restart
        _do_restart(lp)

    async def _go() -> None:
        try:
            await asyncio.to_thread(updater.run, version, kind=kind, loop=loop, restart=_restart)
        except updater.UpdateError as exc:
            log.warning("upgrade refused: %s", exc)
        except Exception:                               # noqa: BLE001
            log.exception("upgrade failed")
        if updater.progress().get("error"):             # (no restart follows: look at them now)
            players.start()
    t = asyncio.create_task(_go(), name="soniqboom_upgrade")
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return JSONResponse({"started": True, "version": version, "kind": kind}, status_code=202)


@router.post("/update/watchtower")
async def update_watchtower(tok: str = Depends(_real_admin)):
    if uc.one_click_kind(uc.install_type()) != "watchtower":
        raise HTTPException(409, "Watchtower updates a container of the prebuilt image; "
                                 "this server isn't one — use the update steps shown.")
    wt = await asyncio.to_thread(updater.watchtower_settings)
    try:
        res = await updater.trigger_watchtower(wt["url"], wt["token"])
    except updater.UpdateError as exc:
        raise HTTPException(502, str(exc))
    log.warning("Watchtower update requested by %s", tok)
    return {**res, "message": "Watchtower is pulling the new image; SoniqBoom restarts "
                              "when it is ready."}
