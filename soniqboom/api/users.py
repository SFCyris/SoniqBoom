# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""User authentication + management API.

Endpoints fall into three groups:

1. **Public** — ``/auth/login``, ``/auth/register``, ``/auth/me``.
2. **Authed** — ``/auth/logout``, ``/auth/change-password``, ``/me/tokens``,
   ``/me/subsonic-password`` (Subsonic app password), ``/me/api-keys``
   (Subsonic API keys), ``/me/play-queue`` (the saved play queue Subsonic's
   getPlayQueue / savePlayQueue share).
3. **Admin-only** — ``/users`` (list / create / update / delete / role-change).

Session model: HTTP-only cookie ``sb_session`` issued on login.  Same-site
``Lax``, ``Secure`` only when the request was HTTPS (so localhost dev still
works).  TTL is 7 days from the last use: the server-side expiry slides on
every authed request, and the cookie is sent again (``main``'s request gate,
``UserStore.session_cookie_due``) about once an hour so the browser's copy
follows it.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Literal

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StrictBool

from soniqboom.core.users import (
    DISPLAY_NAME_MAX_LEN,
    PasswordChangedMeanwhile,
    SessionRefused,
    SignInsClosed,
    _SESSION_TTL_SEC,
    bind_request_client,
    get_user_store,
    role_rank,
    validate_password,
    validate_username,
)
from soniqboom.models.user import ROLES, Role, User

log = logging.getLogger(__name__)

# The answer to a change of one's own password that an administrator's reset
# (or another change of it) overtook — web and Subsonic.
PASSWORD_CHANGED_MEANWHILE = ("Your password was changed by an administrator — "
                              "sign in again.")

router = APIRouter(tags=["auth"])

_SESSION_COOKIE = "sb_session"


# ── Open-WebSocket registry (used to slam shut sessions on demote/disable) ──
#
# Other modules (api/library.py, api/multiroom etc.) register/unregister their
# accepted WebSocket on accept/close so admin actions that revoke a user's
# privileges can iterate the user's live sockets and close them with code
# ``4401`` — without this an open WS could keep streaming events after its
# owner was demoted to read-only or disabled.
#
# Registry is a plain dict from user-id to a set of WebSocket objects.  We
# don't hold weak references because a closed WebSocket should be removed
# explicitly by its handler's ``finally`` block; lingering entries would
# mean the producer forgot to call ``unregister_open_ws`` and we want that
# to surface as a "set still contained sockets after handler returned" log
# message rather than be silently masked.
_open_ws_by_user: dict[str, set] = {}
# Per registered socket, what its account stood on when the socket was let
# in: ``(role rank, password hash)`` — ``_close_ws_revoked`` closes a socket
# whose account no longer stands there.  None when the account wasn't loaded
# then: such a socket closes only when its account is gone or disabled.
_ws_admitted: dict = {}
_NOW = object()


def ws_standing(user) -> tuple:
    """``(role rank, password hash)`` of ``user`` (a ``User``).  A WebSocket
    handler takes it from the account its session check looked up, before
    ``accept()`` yields, and hands it to ``register_open_ws``; right after
    registering, ``ws_revoked_since_admitted`` compares it with the account
    as it is then."""
    return (role_rank(user.role), user.password_hash)


def register_open_ws(user_id: str, ws, standing=_NOW) -> None:
    """Register an accepted WebSocket against ``user_id``, with the standing
    its account had when the socket was let in (``ws_standing``; by default
    the account's standing now, None when it isn't loaded).

    Idempotent — registering the same socket twice is a no-op (set
    semantics; the first registration's standing stays).
    """
    if not user_id:
        return
    _open_ws_by_user.setdefault(user_id, set()).add(ws)
    if ws not in _ws_admitted:
        if standing is _NOW:
            try:
                u = get_user_store().get(user_id)
            except Exception:
                u = None
            standing = ws_standing(u) if u is not None else None
        _ws_admitted[ws] = standing


def _revoked_why(user, was) -> str | None:
    """Why a socket let in at standing ``was`` must close now that its account
    is ``user`` (None: gone), or None when it may stay."""
    if user is None:
        return "removed"
    if not user.enabled:
        return "disabled"
    if was is None:
        return None
    if role_rank(user.role) < was[0]:
        return "demoted"
    if user.password_hash != was[1]:
        return "password changed"
    return None


def ws_revoked_since_admitted(user_id: str, ws) -> str | None:
    """Called right after ``register_open_ws``, with no ``await`` between:
    why ``ws`` must be closed (4401) at once, or None.

    The account changed after the session check, while the socket was being
    accepted.  A reload whose close pass (``_close_ws_revoked``) ran during
    that accept did not see the socket, because it was not registered yet.
    A reload that runs after this check does see it.  A socket that must
    close is dropped from the registry here, so a reload running during the
    caller's close does not close it a second time.  Unknown sockets and
    lookup errors give None."""
    was = _ws_admitted.get(ws, _NOW)
    if was is _NOW:
        return None
    try:
        user = get_user_store().get(user_id)
    except Exception:
        return None
    why = _revoked_why(user, was)
    if why:
        unregister_open_ws(user_id, ws)
        log.info("Closing a WebSocket for user %s at once (%s while it opened)",
                 user.username if user is not None else user_id, why)
    return why


def unregister_open_ws(user_id: str, ws) -> None:
    """Drop ``ws`` from the open-socket registry for ``user_id``.

    Safe to call when the user_id has no entry (handler tearing down after
    auth failure).
    """
    _ws_admitted.pop(ws, None)
    if not user_id:
        return
    bucket = _open_ws_by_user.get(user_id)
    if not bucket:
        return
    bucket.discard(ws)
    if not bucket:
        _open_ws_by_user.pop(user_id, None)


async def close_open_ws_for(user_id: str, code: int = 4401,
                            keep_session: "str | None" = None) -> int:
    """Close every WebSocket currently registered for ``user_id``.

    Used by the demote / disable / password paths to slam shut a user's live
    sessions so they can't keep streaming server-pushed events with stale
    privileges.  ``keep_session``: the session that stays signed in (one's own
    password change) — its sockets stay, admitted at the account's standing
    now, so a later reload doesn't close them either.
    Returns the number of sockets closed.
    """
    import asyncio
    bucket = _open_ws_by_user.get(user_id)
    if not bucket:
        return 0
    kept = [ws for ws in bucket if keep_session and _ws_session(ws) == keep_session]
    sockets = [ws for ws in bucket if ws not in kept]
    if kept:
        u = get_user_store().get(user_id)
        for ws in kept:
            _ws_admitted[ws] = ws_standing(u) if u is not None else None
    for ws in sockets:
        unregister_open_ws(user_id, ws)
    await asyncio.gather(*(_close_ws(ws, code) for ws in sockets), return_exceptions=True)
    return len(sockets)


def _ws_session(ws) -> "str | None":
    """The session cookie ``ws`` was opened with, or None."""
    try:
        return ws.cookies.get("sb_session")
    except Exception:                                   # noqa: BLE001
        return None


async def _close_ws_password_changed(user_id: str, keep_session: "str | None") -> None:
    """After a password change: close the account's sockets (their sessions
    ended with it), but ``keep_session``'s.  Best-effort — the change stands."""
    try:
        closed = await close_open_ws_for(user_id, keep_session=keep_session)
        if closed:
            log.info("Closed %d WebSocket(s) for user %s (password changed)", closed, user_id)
    except Exception:
        log.exception("Error closing WSs after a password change of %s", user_id)


async def _close_ws(ws, code: int) -> bool:
    """Close ``ws`` with ``code``, waiting at most 1 s.  False when the close
    failed or did not finish in that time."""
    try:
        await asyncio.wait_for(ws.close(code=code), timeout=1.0)
        return True
    except Exception:
        return False


async def _close_ws_revoked(store) -> int:
    """users.json was just read again from disk (``POST /auth/reload``):
    close (4401) every registered WebSocket whose account no longer stands
    where it stood when the socket registered (``_ws_admitted``) — the
    account is gone, disabled, demoted, or has another password.  The admin's
    PATCH / DELETE close a user's sockets for a demote, disable or delete
    made in this process; a change ``soniqboom-setadm`` wrote reaches the
    server from disk, and a library WebSocket's session is checked again
    only when the server next pushes it an event (``api.library.
    _verify_ws_session``) — on a quiet server such a socket stayed open, and
    a demotion (the session stays valid) never closed it.

    Checked against the accounts in memory now, not as a diff of this one
    reload: a save that merged setadm's change in before its knock arrived
    (``UserStore._merge_disk``), or an earlier knock that failed, is caught
    too.  After an account's own password change made here, the sockets of
    the sign-in it kept stay open (``close_open_ws_for(keep_session=)``).  A
    socket still being accepted while this runs is not registered yet; its
    handler checks it right after registering (``ws_revoked_since_admitted``).

    All the sockets close at once; each close waits at most 1 s (setadm waits
    5 s for the answer).  Returns the number of sockets whose close did not
    fail or time out."""
    users = {u.id: u for u in store.list_users()}
    doomed: list[tuple[str, object, str]] = []
    for uid, bucket in list(_open_ws_by_user.items()):
        user = users.get(uid)
        for ws in list(bucket):
            why = _revoked_why(user, _ws_admitted.get(ws))
            if why:
                doomed.append((uid, ws, why))
    if not doomed:
        return 0
    for uid, ws, _ in doomed:
        unregister_open_ws(uid, ws)
    done = await asyncio.gather(*(_close_ws(ws, 4401) for _, ws, _ in doomed))
    per_user: dict[tuple[str, str], list[int]] = {}
    for (uid, _, why), ok in zip(doomed, done):
        n = per_user.setdefault((uid, why), [0, 0])
        n[0] += ok
        n[1] += 1
    for (uid, why), (closed, asked) in per_user.items():
        name = users[uid].username if uid in users else uid
        log.info("Closed %d of %d WebSocket(s) for user %s at a users.json "
                 "reload (%s since the socket opened)", closed, asked, name, why)
    return sum(done)


def claim_unowned_user_data() -> bool:
    """Accounts are loaded or added (a start, a reload, a restored
    users.json, an account created): the legacy data goes to the legacy
    owner (``user_data.claim_unowned``) and a restored backup's data kept
    for a user name to that user's account (``user_data.claim_pending``).
    Runs on the event loop; a failure is logged.  True when data moved."""
    try:
        from soniqboom.core.store import get_store
        from soniqboom.core.user_data import claim_pending, claim_unowned
        store, users = get_store(), get_user_store()
        moved = claim_unowned(store, users)
        moved = claim_pending(store, users) or moved
    except Exception:                                   # noqa: BLE001
        log.exception("The listening data could not be given to its accounts")
        return False
    if moved:
        log.info("Listening data kept for accounts went to them (legacy owner: %s)",
                 store.user_data_owner() or "none")
    return moved


def _pub(user: User) -> dict:
    """A user as the API returns it — ``to_public()`` plus whether the
    Subsonic token secret is a generated app password
    (``subsonic_password_custom``, see ``UserStore.public``)."""
    fn = getattr(get_user_store(), "public", None)
    return fn(user) if fn is not None else user.to_public()


# ── Request / response schemas ───────────────────────────────────────────────

# Field length ceilings (the request body itself is capped by the request
# gate in ``main``): a username is validated to 64 characters and a password
# to 1024 — these only stop absurd input before any work is done on it.
_NAME_FIELD = Field(max_length=256)
_PW_FIELD = Field(max_length=4096)
_DISPLAY_FIELD = Field(default=None, max_length=DISPLAY_NAME_MAX_LEN)
_TOKEN_MAX_LEN = 512


class LoginBody(BaseModel):
    username: str = _NAME_FIELD
    password: str = _PW_FIELD


class RegisterBody(BaseModel):
    username: str = _NAME_FIELD
    password: str = _PW_FIELD
    display_name: str | None = _DISPLAY_FIELD


class SetupBody(BaseModel):
    code: str = Field(max_length=64)
    username: str = _NAME_FIELD
    password: str = _PW_FIELD
    display_name: str | None = _DISPLAY_FIELD


class ChangePasswordBody(BaseModel):
    current_password: str = _PW_FIELD
    new_password: str = _PW_FIELD


class CreateUserBody(BaseModel):
    username: str = _NAME_FIELD
    password: str = _PW_FIELD
    role: Literal["admin", "edit", "readonly"] = "readonly"
    display_name: str | None = _DISPLAY_FIELD


class UpdateUserBody(BaseModel):
    role: Literal["admin", "edit", "readonly"] | None = None
    enabled: bool | None = None
    display_name: str | None = _DISPLAY_FIELD


class AdminSetPasswordBody(BaseModel):
    new_password: str = _PW_FIELD


class UpdateTokensBody(BaseModel):
    listenbrainz_token: str | None = Field(default=None, max_length=_TOKEN_MAX_LEN,
                                           description="Empty string clears it")
    lastfm_session_key: str | None = Field(default=None, max_length=_TOKEN_MAX_LEN,
                                           description="Empty string clears it")


# ── Auth helpers (FastAPI dependencies) ─────────────────────────────────────

def request_is_tls(scheme: str, forwarded_proto: str | None) -> bool:
    """The wire is TLS: the request's own scheme, or a TLS-terminating
    reverse proxy's ``X-Forwarded-Proto`` (nginx, Caddy, Cloudflare)."""
    fwd = (forwarded_proto or "").lower().split(",")[0].strip()
    return scheme in ("https", "wss") or fwd == "https"


def session_cookie_header(token: str, secure: bool) -> bytes:
    """The ``Set-Cookie`` value of the session cookie: HttpOnly, SameSite=Lax,
    path /, Max-Age = the session TTL, ``Secure`` on TLS."""
    r = Response()
    r.set_cookie(key=_SESSION_COOKIE, value=token, max_age=int(_SESSION_TTL_SEC),
                 httponly=True, samesite="lax", secure=secure, path="/")
    return next(v for k, v in r.raw_headers if k == b"set-cookie")


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    """Issue the session cookie.  ``Secure`` is set whenever the wire is
    TLS — honour ``X-Forwarded-Proto`` so deployments behind a TLS-
    terminating reverse proxy (nginx, Caddy, Cloudflare) get the right
    flag.  Without this the cookie would lack ``Secure`` even on real
    HTTPS, leaking to any downgrade attack."""
    secure = request_is_tls(request.url.scheme, request.headers.get("x-forwarded-proto"))
    response.raw_headers.append(
        (b"set-cookie", session_cookie_header(token, secure)))


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(_SESSION_COOKIE, path="/")


# The auth dependencies are ``async def``: they only read the user store's
# in-memory maps (no I/O, no lock), and FastAPI runs a plain ``def`` dependency
# in its thread pool — a thread hop per dependency per request (a signed-in
# /api/me/api-keys, two of them: 718 → 545 µs in-process).

async def current_user(
    sb_session: str | None = Cookie(default=None),
) -> User | None:
    """Resolve the calling user from the ``sb_session`` cookie, or None.

    Use this on endpoints that *may* be accessed anonymously (public UI
    config, ping, etc.).  For required-auth endpoints, use
    :func:`require_user`.
    """
    if not sb_session:
        return None
    return get_user_store().lookup_session(sb_session)


async def require_user(user: User | None = Depends(current_user)) -> User:
    """Reject if there's no signed-in user."""
    if user is None:
        raise HTTPException(401, "Not signed in.")
    return user


async def listener_uid(user: User | None = Depends(current_user)) -> str:
    """Whose plays and listening history a request reads or records: the
    signed-in user's id; before any account exists, the no-user bucket
    ``""``; otherwise 401 (every account's data is its own — no one,
    admins included, reads another's)."""
    if user is not None:
        return user.id
    try:
        store = get_user_store()
    except RuntimeError:
        return ""                       # (no user store yet: early boot, as the gate)
    if store.has_any():
        raise HTTPException(401, "Not signed in.")
    return ""


async def optional_listener_uid(user: User | None = Depends(current_user)) -> str | None:
    """:func:`listener_uid` for a request that only MAY read plays (the
    search box's ``plays:`` / ``played:``): None instead of a 401 when
    accounts exist and nobody is signed in."""
    if user is not None:
        return user.id
    try:
        store = get_user_store()
    except RuntimeError:
        return ""
    return None if store.has_any() else ""


def require_role(*allowed: Role):
    """Build a FastAPI dependency that lets through only listed roles."""
    async def _dep(user: User = Depends(require_user)) -> User:
        if user.role not in allowed:
            raise HTTPException(403, f"Requires role {' or '.join(allowed)}.")
        return user
    return _dep


async def require_admin(user: User = Depends(require_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Admin role required.")
    return user


# Mutation of SHARED library/config data (track tags, delete, duplicate
# recompute, server-local station favorites) — allowed for admin or edit,
# blocked for readonly.  Per-user data (own playlists, own ratings) and
# playback stay on ``require_user`` / ``listener_uid``.
EDIT_ROLES = ("admin", "edit")
require_edit = require_role(*EDIT_ROLES)


def has_edit_role(user: User | None) -> bool:
    """Does ``user`` hold the ``require_edit`` roles?  For an endpoint any
    signed-in user may call that writes shared data only for edit users
    (the web lyrics lookup's tag write-back)."""
    return getattr(user, "role", None) in EDIT_ROLES


# ── Public endpoints ─────────────────────────────────────────────────────────

def _registration_open(store) -> bool:
    """Self-registration needs an admin to exist (the first one comes from
    ``soniqboom-setadm`` or the setup code, ``/auth/setup``) and
    the "Allow self-registration" setting (Settings → Users) to be on."""
    from soniqboom.config import is_self_registration_enabled
    from soniqboom.core.sso import password_hidden
    # (not while non-admins sign in only with the OIDC provider)
    return store.has_any_admin() and is_self_registration_enabled() and not password_hidden()


@router.get("/auth/status")
async def auth_status(request: Request):
    """Public summary of the auth setup (``_auth_status_doc``)."""
    return _auth_status_doc(request)


def _auth_status_doc(request: Request, cli: bool = False) -> dict:
    """Public summary of the auth setup — used by the login UI to decide
    whether to show the "Create account" link (only when at least one
    admin already exists) or, before that, "Create the first administrator"
    (``browser_setup``, ``POST /auth/setup``) and the setup hint.

    ``data_dir`` (the folder the server reads users.json from) is included
    for an admin, and — while no admin account is loaded (first run, or
    recovery) — for a request from the server's own host: the sign-in
    screen's setup hint shows it, so a shell using another
    ``SONIQBOOM_DATA_DIR`` shows up.  ``soniqboom-setadm``'s reload (it
    proved it is the server's own CLI with the run's reload token) always
    gets it: that is how it checks the server it notified serves its data
    dir.  Anyone else gets ``null``."""
    from soniqboom.config import get_data_dir, is_strong_passwords_required
    from soniqboom.core.users import RECOVERY_MESSAGE
    store = get_user_store()
    recovery = getattr(store, "recovery_required", False) is True
    if cli:
        show_dir = True
    elif not store.has_any_admin():
        show_dir = _is_loopback_request(request)
    else:
        u = store.lookup_session(request.cookies.get(_SESSION_COOKIE) or "")
        show_dir = u is not None and u.enabled and u.role == "admin"
    return {
        # (False in recovery: no account is loaded, nobody can sign in —
        # ``has_any()`` stays True there to keep the gates closed)
        "has_any_user":  False if recovery else store.has_any(),
        "has_any_admin": store.has_any_admin(),
        "recovery_required": recovery,
        "recovery_message": RECOVERY_MESSAGE if recovery else None,
        "registration_open": _registration_open(store),
        "strong_passwords": is_strong_passwords_required(),
        "session_cookie": _SESSION_COOKIE,
        "data_dir":      str(get_data_dir().absolute()) if show_dir else None,
        # No admin yet: how this server is installed (the hint shows that
        # install's commands), and whether "Create the first administrator"
        # with the setup code from the server log is open (``POST
        # /auth/setup``).  The code itself is never in any answer.
        "install_kind":  None if store.has_any_admin() else _install_kind(),
        "browser_setup": _browser_setup_open(store),
        # Single sign-on: the "Sign in with …" button, whether the password
        # form is for administrators only, a refused proxy sign-in (api/sso.py)
        "sso":           _sso_status(request),
    }


_INSTALL_KIND: list = []


def _install_kind() -> str | None:
    """``update_check.install_type()`` (docker / docker-prebuilt /
    docker-source / app / git / zip), looked up once per process."""
    if not _INSTALL_KIND:
        try:
            from soniqboom.core.update_check import install_type
            _INSTALL_KIND.append(install_type())
        except Exception:                               # noqa: BLE001
            log.debug("install type", exc_info=True)
            return None
    return _INSTALL_KIND[0]


def _browser_setup_open(store) -> bool:
    """``POST /auth/setup`` can create the first admin now: a setup code was
    issued, no enabled admin exists, the store is not in recovery.  A code
    still held once an admin exists (made by ``soniqboom-setadm``, or a
    restored users.json) is dropped here for good — it never comes back to
    life when that admin is later disabled.  (Every status answer and every
    reload — setadm's included — passes here.)"""
    from soniqboom.core import setup_code
    if not setup_code.active():
        return False
    if store.has_any_admin():
        setup_code.discard("an administrator exists")
        return False
    if getattr(store, "recovery_required", False):
        setup_code.discard("the user accounts file could not be read")
        return False
    return True


def _sso_status(request: Request) -> dict | None:
    try:
        from soniqboom.api.sso import status_doc
        return status_doc(request)
    except Exception:                                   # noqa: BLE001
        log.exception("sign-on status")
        return None


# Headers a reverse proxy adds for the client it relays.  A proxy on this host
# reaches us over loopback, so the peer address alone would pass its remote
# clients off as local.  (A proxy that sets none of them still does.)
_FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip",
                       "x-forwarded-host", "x-forwarded-proto", "via")


def _direct_peer_ip(request: Request):
    """The peer's address (a v4-mapped IPv6 address as IPv4) when no
    proxy-forwarding header is present, else None (also for a peer that is
    not an IP address)."""
    if any(h in request.headers for h in _FORWARDING_HEADERS):
        return None
    import ipaddress
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _is_loopback_request(request: Request) -> bool:
    """True iff *request* came straight from a process on this host: the peer
    is a loopback address (``127.0.0.0/8``, ``::1``, or v4-mapped
    ``::ffff:127.x``) and no proxy-forwarding header is present."""
    ip = _direct_peer_ip(request)
    return ip is not None and ip.is_loopback


_LAN_NETS = None


def is_lan_request(request: Request) -> bool:
    """True iff *request* came straight from the local network: the peer is a
    loopback, link-local or private-network address (10/8, 172.16/12 — Docker's
    bridge networks —, 192.168/16, IPv6 fc00::/7) and no proxy-forwarding
    header is present.  An explicit list: ``ipaddress.is_private`` also counts
    documentation, benchmark and Teredo ranges.  (A proxy or port forwarder
    that adds no header — Docker Desktop's, an SSH tunnel — makes its peers
    look local.)"""
    global _LAN_NETS
    ip = _direct_peer_ip(request)
    if ip is None:
        return False
    if ip.is_loopback or ip.is_link_local:
        return True
    if _LAN_NETS is None:
        import ipaddress
        _LAN_NETS = tuple(ipaddress.ip_network(n) for n in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
    return any(ip in n for n in _LAN_NETS)


@router.post("/auth/reload")
async def auth_reload(request: Request):
    """Re-read users.json from disk so the running server sees an account
    that ``soniqboom-setadm`` just created or changed — no process restart.

    Two callers, and only these are let in (the path is on the middleware's
    public allowlist, so the gate lives here):

    * **the CLI** — ``soniqboom-setadm`` on the same host, or inside the same
      container via ``docker compose exec``: a loopback client that sends this
      run's reload token, which it can only have read from THIS server's
      ``startup-status.json`` (owner-only, in the data dir).  A wrong token is
      409 and nothing is reloaded — the caller changed another data dir, so a
      stale status file or a copied data dir never reloads the wrong server;
    * **the login overlay's "re-check" button** — any browser, no token, but
      only while accounts are loaded and none of them is an enabled admin.
      Otherwise it gets 403 and falls back to ``GET /auth/status`` (auth.js).

    While NO account is loaded — recovery (users.json unreadable on a set-up
    install) or a fresh install — only the CLI's token reloads: a reload reads
    and may move aside (quarantine) whatever users.json holds at that instant,
    so an anonymous caller could otherwise move away a users.json an admin is
    still copying back in.  Without the CLI the server picks a restored file
    up by itself (``UserStore.check_restored``, polled from the lifespan),
    and that path never moves a file aside.  A loopback address alone is no
    proof of the CLI: a reverse proxy on the same host connects from it too.

    The re-check button's reload never moves a file aside either (a
    users.json still being copied in, read half-written, is left alone and
    nothing in memory changes): it adopts users.json only when that holds a
    valid account list (``UserStore.adopt_from_disk``).

    Everyone else gets 403: a reload takes the users.json flock and rolls the
    in-memory ``last_login_at`` values back to their last-persisted ones.  500
    when users.json could not be read, so the CLI never reports a change live
    that the server failed to load.  The CLI's answer carries ``data_dir``.

    After either reload, every open WebSocket whose account is gone,
    disabled, demoted or has another password since the socket opened is
    closed with 4401 (``_close_ws_revoked``)."""
    import secrets
    from soniqboom.core import startup_status
    store = get_user_store()
    token = request.headers.get(startup_status.RELOAD_TOKEN_HEADER)
    if token is not None:
        if not _is_loopback_request(request):
            raise HTTPException(403, "Reloading user accounts is only allowed "
                                     "from the server's own host or container.")
        expected = startup_status.reload_token()
        if not (expected and secrets.compare_digest(
                token.encode("utf-8"), expected.encode("utf-8"))):
            raise HTTPException(409, "This server does not serve the data dir "
                                     "that reload token came from.")
    elif store.count() == 0:
        # Recovery or a fresh install: only soniqboom-setadm (with the token).
        raise HTTPException(403, "While no user account is loaded, user accounts "
                                 "are reloaded only by soniqboom-setadm on the "
                                 "server; a restored users.json is picked up by "
                                 "itself.")
    elif store.has_any_admin():
        raise HTTPException(403, "Reloading user accounts is only allowed "
                                 "from the server's own host or container.")
    else:
        # The re-check button: accounts loaded, none an enabled admin.
        await asyncio.to_thread(store.adopt_from_disk, False)
        await _close_ws_revoked(store)
        claim_unowned_user_data()
        return _auth_status_doc(request)
    ok = await asyncio.to_thread(store.reload)
    # (also when the read failed: a save may have merged a change in already)
    await _close_ws_revoked(store)
    if not ok:
        raise HTTPException(500, "users.json could not be read — see the server log.")
    claim_unowned_user_data()
    return _auth_status_doc(request, cli=True)


def _issue_session(store, user_id: str, pw_hash: str | None = None) -> tuple[str, float]:
    """``store.issue_session`` — 503 while the server is restarting (sign-ins
    closed, ``UserStore.close_sign_ins``); 401 when the password changed
    while the sign-in ran (``SessionRefused``)."""
    try:
        return store.issue_session(user_id, pw_hash)
    except SignInsClosed:
        raise HTTPException(503, "The server is restarting — sign in again in a moment.",
                            headers={"Retry-After": "2"})
    except SessionRefused:
        raise HTTPException(401, "Wrong username or password.")


# Self-registration attempts accepted per client address, and in all, per
# hour (a default install has self-registration on: an anonymous client must
# not be able to grow users.json without bound).
_REGISTER_PER_CLIENT = 10
_REGISTER_TOTAL = 60
_REGISTER_WINDOW_SEC = 3600.0
_register_log: "collections.deque[tuple[float, str]]" = collections.deque()


def _register_allowed(client: str) -> float:
    """0 when a registration from ``client`` may proceed now (and it is
    counted), else the seconds until one may."""
    now = time.monotonic()
    while _register_log and now - _register_log[0][0] >= _REGISTER_WINDOW_SEC:
        _register_log.popleft()
    mine = [t for t, c in _register_log if c == client]
    if len(mine) >= _REGISTER_PER_CLIENT:
        return _REGISTER_WINDOW_SEC - (now - mine[0])
    if len(_register_log) >= _REGISTER_TOTAL:
        return _REGISTER_WINDOW_SEC - (now - _register_log[0][0])
    _register_log.append((now, client))
    return 0.0


# Password checks of the web sign-in (scrypt: ~70 ms and 32 MB each) run on
# the loop's default executor, which every other ``asyncio.to_thread`` job
# shares: an anonymous flood of sign-ins (random user names, so no lockout)
# used to fill it — 200 of them made a no-op worker job wait 1.4 s.  At most
# _SIGNIN_SLOTS run at once, and one client address holds at most
# _SIGNIN_PER_CLIENT of them (running or waiting) — more answer 429 at once —
# so one address can't queue the owner's sign-in behind its own.
_SIGNIN_SLOTS = 4
_SIGNIN_PER_CLIENT = 2
_signin_gate: dict = {"loop": None, "sem": None}
_signin_inflight: dict[str, int] = {}


async def _gated_password_check(request: Request, fn, *args):
    """``fn(*args)`` (a scrypt password check) in a worker thread, behind
    the sign-in gate — 429 when this client already has
    _SIGNIN_PER_CLIENT checks running or waiting."""
    from soniqboom.core.users import request_client_key
    loop = asyncio.get_running_loop()
    if _signin_gate["loop"] is not loop:
        _signin_gate.update(loop=loop, sem=asyncio.Semaphore(_SIGNIN_SLOTS))
        _signin_inflight.clear()
    client = request_client_key(request)
    if _signin_inflight.get(client, 0) >= _SIGNIN_PER_CLIENT:
        raise HTTPException(429, "Too many sign-in attempts at once — wait a moment.",
                            headers={"Retry-After": "1"})
    _signin_inflight[client] = _signin_inflight.get(client, 0) + 1
    try:
        async with _signin_gate["sem"]:
            return await asyncio.to_thread(fn, *args)
    finally:
        n = _signin_inflight.get(client, 1) - 1
        if n > 0:
            _signin_inflight[client] = n
        else:
            _signin_inflight.pop(client, None)


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response):
    """Sign in.  ``authenticate`` runs scrypt which blocks ~80ms — move it
    off the event loop so concurrent requests (multiroom heartbeats,
    other users' API calls) aren't stalled during password verify."""
    import asyncio
    store = get_user_store()
    # (the guesses count per client address: a stranger's wrong passwords
    # lock out only the stranger — core/users.py _LOCKOUT_MAX_ATTEMPTS)
    bind_request_client(request)
    remaining = store.sign_in_wait(body.username or "")
    if remaining > 0:
        # Don't tell an unauthenticated caller *who* is locked beyond what
        # they asked about — but for the actual user, a clear "try again
        # in N min" is preferable to a generic 401.
        mins = max(1, int(remaining // 60))
        raise HTTPException(
            429,
            f"Too many failed attempts. Try again in about {mins} minute"
            + ("s" if mins != 1 else "") + ".",
            headers={"Retry-After": str(int(remaining) + 1)},
        )
    from soniqboom.core import sso as _sso
    hidden = _sso.password_hidden()
    wrong = "Wrong username or password."
    if hidden:
        # One answer for every failure — a right password of a non-admin
        # included — so it tells nothing about an account or its password.
        wrong = (f"Wrong username or password. Only administrators sign in with a "
                 f"password here; everyone else uses Sign in with {_sso.oidc_conf().label}.")
        cand = store.get_by_username(body.username or "")
        if _sso.account_password_refused(cand):
            # (admins keep their password: the way in when the provider is
            # down.)  Never checked: a wrong password's scrypt time, one
            # failed try, no sign-in bookkeeping.
            await _gated_password_check(request, _sso.burn_password_check, body.password)
            store.note_failed_attempt(body.username, "")
            raise HTTPException(401, wrong)
    hit = await _gated_password_check(request, store.authenticate_with_hash,
                                      body.username, body.password)
    if not hit:
        raise HTTPException(401, wrong)
    user, verified = hit
    if user.role != "admin" and _sso.password_hidden():
        # (demoted or option turned on meanwhile)
        raise HTTPException(401, wrong)
    if user.auth_source and not user.local_password:
        # (an account single sign-on created, signed in with a password an
        # administrator gave it: its Account page offers a change now)
        await asyncio.to_thread(store.note_local_password, user.id)
    # (bound to the hash just verified: a reset that ran meanwhile ends it)
    token, expiry = _issue_session(store, user.id, verified)
    _set_session_cookie(response, request, token)
    log.info("user '%s' (role=%s) signed in", user.username, user.role)
    return {"user": _pub(user), "expires_at": expiry}


@router.post("/auth/register")
async def register(body: RegisterBody, request: Request, response: Response):
    """Self-service account creation.

    Allowed only after at least one admin exists (created via the
    ``soniqboom-setadm`` CLI).  Pre-admin, registration is closed so a
    drive-by visitor can't grant themselves admin on a fresh install.
    """
    store = get_user_store()
    if not store.has_any_admin():
        raise HTTPException(
            403,
            "Registration is closed — an administrator must exist first. "
            "Create one with the setup code from the server log, or with "
            "`soniqboom-setadm --setup-admin` on the server.",
        )
    if not _registration_open(store):
        raise HTTPException(403, "Registration is turned off. Ask an administrator for an account.")
    from soniqboom.core.users import request_client_key
    # (per address — an IPv6 client by its /64: one host holds a whole /64)
    wait = _register_allowed(request_client_key(request))
    if wait:
        mins = max(1, int(wait // 60) + 1)
        raise HTTPException(429, f"Too many new accounts — try again in about {mins} minute"
                                 + ("s" if mins != 1 else "") + ".",
                            headers={"Retry-After": str(int(wait) + 1)})
    try:
        # (scrypt + a durable users.json write: off the event loop)
        user = await asyncio.to_thread(
            store.create,
            username=body.username,
            password=body.password,
            role="readonly",
            display_name=body.display_name,
            self_registered=True,
        )
    except ValueError as e:
        msg = str(e)
        # Don't enumerate existing usernames to anonymous registration
        # callers — pen-test #1 P1-2.  Validation failures (username
        # format / password length) still leak through with the specific
        # message because they aren't existence oracles.
        if "already taken" in msg.lower():
            raise HTTPException(400, "Username unavailable.")
        raise HTTPException(400, msg)
    # Signing up signs the new account in: recorded like a password sign-in
    # (last sign-in, Subsonic token seed) so the Users list doesn't show
    # "Never signed in" for an account with a live session.
    bind_request_client(request)
    user = await _gated_password_check(request, store.authenticate,
                                       body.username, body.password) or user
    token, expiry = _issue_session(store, user.id, user.password_hash)
    _set_session_cookie(response, request, token)
    log.info("user '%s' self-registered (role=readonly)", user.username)
    return {"user": _pub(user), "expires_at": expiry}


# One first-admin setup at a time (``POST /auth/setup``): the checks, the code
# comparison and the account's creation run under it, so two requests with the
# right code make one admin, and a burst of wrong codes from one client is
# counted one by one.  Held only for that — never across the wrong-code delay,
# so a flood of wrong codes can't keep the owner's right one waiting.
_setup_gate: dict = {"loop": None, "lock": None}


def _setup_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if _setup_gate["loop"] is not loop:
        _setup_gate.update(loop=loop, lock=asyncio.Lock())
    return _setup_gate["lock"]


def _setup_client_key(request: Request) -> str:
    """The setup code's per-address key: ``request_client_key``, with a
    global IPv6 client by its /48 instead of its /64 (a site is often given a
    whole /48 to rotate through)."""
    from soniqboom.core.users import request_client_key
    key = request_client_key(request)
    if key.endswith("/64"):
        import ipaddress
        try:
            return str(ipaddress.ip_network(key).supernet(new_prefix=48))
        except ValueError:
            pass
    return key


class _WrongSetupCode(Exception):
    """A wrong code, counted under the lock; answered (403) after the delay,
    outside it."""


_SETUP_CLOSED = ("An administrator exists already — sign in, or ask an "
                 "administrator for an account.")


@router.post("/auth/setup")
async def first_admin_setup(body: SetupBody, request: Request, response: Response):
    """"Create the first administrator" in the browser, with the one-time
    setup code the server wrote to its log at start (``core/setup_code``).

    Open only while no enabled admin exists and the store is not in recovery
    (409 / 403 otherwise; the code is then dropped).  Per client address
    ``setup_code._PER_CLIENT_FAILS`` wrong codes per 15 minutes, then 429 with
    Retry-After (an IPv6 client by its /48, ``_setup_client_key``); a wrong
    code is counted and answered 403 after ``setup_code.WRONG_CODE_DELAY_SEC``
    — waited outside the lock, so wrong codes never hold up anyone else's
    request; the code is never replaced; invalid account fields (400) are judged before the code
    and count nothing; a users.json that can't be read or written is 503.
    Accounts may exist already (none an enabled admin): the setup is then
    logged as a recovery.  The checks and the creation run under
    one lock, and the account is created by ``create_first_admin``, which
    checks again under the users.json flock — so with two right requests at
    once, or ``soniqboom-setadm`` creating an admin meanwhile, exactly one
    admin is made by this path.  On success the code is spent, the new admin
    is signed in (session cookie) and listening data without an owner goes
    to them, as after the CLI's first admin."""
    from soniqboom.core import setup_code
    store = get_user_store()
    client = _setup_client_key(request)
    try:
        async with _setup_lock():
            user, accounts_before = await _first_admin_setup_locked(body, store, client)
    except _WrongSetupCode:
        # (the slow-down, outside the lock: this caller waits, nobody else)
        await asyncio.sleep(setup_code.WRONG_CODE_DELAY_SEC)
        raise HTTPException(403, "Wrong setup code. Copy it from the server log "
                                 "(the line with \"First-run setup code\").")
    token, expiry = _issue_session(store, user.id, user.password_hash)
    _set_session_cookie(response, request, token)
    claim_unowned_user_data()
    if accounts_before:
        log.warning("Administrator '%s' created in the browser with the setup code while "
                    "no administrator was enabled — a recovery setup; %d account(s) "
                    "existed (client %s)", user.username, accounts_before, client)
    else:
        log.warning("First administrator '%s' created in the browser with the setup code "
                    "(client %s)", user.username, client)
    return {"user": _pub(user), "expires_at": expiry}


async def _first_admin_setup_locked(body: SetupBody, store, client: str):
    """``first_admin_setup``'s checks and the account's creation, under the
    setup lock.  Returns (the new admin, the number of accounts before it)."""
    from soniqboom.core import setup_code
    from soniqboom.core.users import FirstAdminExists, validate_display_name
    if getattr(store, "recovery_required", False):
        setup_code.discard("the user accounts file could not be read")
        raise HTTPException(403, "The user accounts file could not be read — restore "
                                 "users.json or create an admin on the server.")
    if store.has_any_admin():
        setup_code.discard("an administrator exists")
        raise HTTPException(409, _SETUP_CLOSED)
    if not setup_code.active():
        if setup_code.expired():
            raise HTTPException(409, "The setup code has expired — restart SoniqBoom "
                                     "for a new one, or create the first "
                                     "administrator on the server.")
        raise HTTPException(409, "Setup in the browser isn't available — create the "
                                 "first administrator on the server.")
    wait = setup_code.retry_after(client)
    if wait:
        mins = max(1, int(wait // 60) + 1)
        raise HTTPException(429, f"Too many wrong setup codes — try again in about "
                                 f"{mins} minute" + ("s" if mins != 1 else "") + ".",
                            headers={"Retry-After": str(int(wait) + 1)})
    try:
        validate_username(body.username)
        validate_password(body.password)
        validate_display_name(body.display_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not setup_code.matches(body.code):
        setup_code.note_failure(client)
        raise _WrongSetupCode()
    accounts_before = store.count()
    try:
        # (scrypt + a durable users.json write: off the event loop)
        user = await asyncio.to_thread(store.create_first_admin, body.username,
                                       body.password, body.display_name)
    except FirstAdminExists:
        setup_code.discard("an administrator exists")
        raise HTTPException(409, _SETUP_CLOSED)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        # (UsersFileUnreadable: users.json changed on disk and can't be read
        # now — nothing was written; or the write itself failed)
        log.error("First administrator not created: the user accounts file "
                  "couldn't be saved (%s)", e)
        raise HTTPException(503, "The user accounts file (users.json) couldn't be "
                                 "read or saved — nothing was created. Check the "
                                 "server log, then try again.")
    setup_code.consume()
    return user, accounts_before


@router.get("/auth/me")
async def me(user: User | None = Depends(current_user)):
    """Returns the current user, plus server-level scrobble readiness so
    Settings › Account can honestly report whether tokens will actually
    fire (a session-key set with no server API key silently no-ops)."""
    if user is None:
        raise HTTPException(401, "Not signed in.")
    from soniqboom.core.scrobble import (
        lastfm_keys_configured, dropped_scrobbles, queue_depth,
    )
    return {
        "user": _pub(user),
        "server": {
            "lastfm_keys_configured": lastfm_keys_configured(),
            "scrobble_queue_depth":   queue_depth(),
            "scrobble_dropped":       dropped_scrobbles(),
        },
    }


# ── Authed endpoints ─────────────────────────────────────────────────────────

@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    sb_session: str | None = Cookie(default=None),
):
    """Sign out.  Signed in through a reverse proxy's user header, the answer
    carries ``redirect`` — the proxy's logout address when one is set (the
    proxy would sign the browser in again at once otherwise)."""
    if sb_session:
        import asyncio
        # (writes sessions.json before answering — off the event loop)
        await asyncio.to_thread(get_user_store().revoke_session, sb_session)
    _clear_session_cookie(response)
    from soniqboom.api.sso import proxy_logout_url
    return {"ok": True, "redirect": proxy_logout_url(request)}


@router.post("/auth/change-password")
async def change_password(
    body: ChangePasswordBody,
    request: Request,
    user: User = Depends(require_user),
    sb_session: str | None = Cookie(default=None),
):
    """Change the signed-in user's own password.  Every other session of the
    account ends; this one stays signed in (bound to the new password).

    The change applies only over the password that was verified: when the
    account's password changes between the check of ``current_password`` and
    the write (an administrator's reset), the request is refused with 409 and
    the other change stands."""
    import asyncio
    store = get_user_store()
    bind_request_client(request)
    # scrypt off the event loop — same reason as /auth/login.
    hit = await _gated_password_check(request, store.authenticate_with_hash, user.username,
                                      body.current_password)
    if not hit or hit[0].id != user.id:
        raise HTTPException(401, "Current password is incorrect.")
    verified_hash = hit[1]
    try:
        validate_password(body.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        await asyncio.to_thread(store.set_password, user.id, body.new_password, sb_session,
                                expected_hash=verified_hash, keep_session_shares=True)
    except PasswordChangedMeanwhile:
        raise HTTPException(409, PASSWORD_CHANGED_MEANWHILE)
    except KeyError:                    # deleted meanwhile
        raise HTTPException(404, "User not found.")
    await _close_ws_password_changed(user.id, sb_session)
    return {"ok": True}


@router.put("/me/tokens")
async def update_my_tokens(body: UpdateTokensBody, user: User = Depends(require_user)):
    """Update the signed-in user's scrobble tokens (used by E-11)."""
    store = get_user_store()
    try:
        await asyncio.to_thread(
            store.update, user.id,
            listenbrainz_token=body.listenbrainz_token,
            lastfm_session_key=body.lastfm_session_key,
        )
    except KeyError:
        raise HTTPException(404, "User not found.")
    u = store.get(user.id)
    if u is None:                       # deleted meanwhile
        raise HTTPException(404, "User not found.")
    return {"user": _pub(u)}


async def _verify_own_password(request: Request, user: User, password: str) -> str:
    """Re-check the signed-in user's login password before a credential that
    outlives the session is made (an API key, an app password): a session
    cookie alone — taken from an unlocked browser, say — can't mint one.  The
    password hash it was verified against, else 403 (not 401: the session
    itself is fine, and a 401 would open the sign-in overlay).  Wrong guesses
    count toward the sign-in lockout, as at /auth/login.

    An account single sign-on created (``auth_source``) has no password
    anyone knows: with an empty password, a sign-in at the provider stands in
    for it — this request came through the trusted proxy naming the user, or
    its session began with an OIDC sign-in in the last 10 minutes."""
    if not password and user.auth_source in ("oidc", "proxy"):
        from soniqboom.api.sso import proxy_signed_in
        from soniqboom.core.sso import recent_sso_session
        if proxy_signed_in(request, user) or recent_sso_session(
                request.cookies.get(_SESSION_COOKIE), user.id):
            return user.password_hash
        raise HTTPException(403, "Sign out and sign in with your provider again, then "
                                 "create it within 10 minutes.")
    if not password:
        raise HTTPException(403, "Enter your current password.")
    store = get_user_store()
    bind_request_client(request)
    remaining = store.sign_in_wait(user.username)
    if remaining > 0:                   # (as /auth/login: too many wrong guesses)
        mins = max(1, int(remaining // 60))
        raise HTTPException(
            429, f"Too many wrong passwords. Try again in about {mins} minute"
            + ("s" if mins != 1 else "") + ".",
            headers={"Retry-After": str(int(remaining) + 1)})
    hit = await _gated_password_check(request, store.authenticate_with_hash, user.username,
                                      password)
    if not hit or hit[0].id != user.id:
        raise HTTPException(403, "Current password is incorrect.")
    return hit[1]


class SubsonicPasswordBody(BaseModel):
    """``password``: a non-empty string sets the Subsonic app password;
    null / empty removes it.  The client picks the value (the web UI
    generates a long random one and shows it once).  Setting one needs
    ``current_password`` (the login password); removing one does not."""
    password: str | None = Field(default=None, max_length=1024,
                                 description="Plaintext Subsonic app password, or empty to remove")
    current_password: str = Field(default="", max_length=4096,
                                  description="The login password — needed to set one")


@router.put("/me/subsonic-password")
async def update_my_subsonic_password(
    body: SubsonicPasswordBody,
    request: Request,
    user: User = Depends(require_user),
):
    """Set or remove the signed-in user's Subsonic app password — the
    secret Subsonic token-mode sign-in (``t = md5(password + salt)``) is
    checked against, which needs it in plaintext.  Kept separate from the
    scrypt-hashed login password: a login never overwrites a password set
    here, and a removal stays a removal (token sign-in off) until a new one
    is set.  A change or reset of the login password revokes it (token
    sign-in off until a new one is generated).  Setting one needs the
    current login password (403 without it; 409 when the password was reset
    meanwhile).  An app password equal to the login password is refused
    (400): it would count as an app password where the login password may
    not sign in ("Password sign-in for administrators only").  Apps that
    send the password itself (``p=``) keep working with the login password
    unless that option is in force for the account."""
    store = get_user_store()
    pw = (body.password or "").strip()  # empty string → remove; non-empty → set
    verified = await _verify_own_password(request, user, body.current_password) if pw else None
    if pw:
        from soniqboom.core.users import verify_password
        if await asyncio.to_thread(verify_password, pw, user.password_hash):
            raise HTTPException(400, "Choose an app password that differs from your "
                                     "SoniqBoom password.")
    try:
        u = await asyncio.to_thread(store.set_subsonic_password, user.id, pw,
                                    expected_hash=verified)
    except PasswordChangedMeanwhile:
        raise HTTPException(409, PASSWORD_CHANGED_MEANWHILE)
    except KeyError:
        raise HTTPException(404, "User not found.")
    return {"user": _pub(u)}


class CreateApiKeyBody(BaseModel):
    name: str = Field(default="", max_length=64,
                      description="Label shown in the key list (e.g. the client's name)")
    current_password: str = Field(default="", max_length=4096,
                                  description="The login password — needed to create a key")


# OpenSubsonic ``apiKeyAuthentication``: per-user keys a Subsonic client sends
# as ``apiKey=`` instead of a username + password.  The plaintext is returned
# ONCE, by the create call; the server keeps only its sha256.

@router.get("/me/api-keys")
async def list_my_api_keys(user: User = Depends(require_user)):
    """The signed-in user's Subsonic API keys (id, name, created, last used)."""
    return {"keys": get_user_store().list_api_keys(user.id)}


@router.post("/me/api-keys")
async def create_my_api_key(body: CreateApiKeyBody, request: Request,
                            user: User = Depends(require_user)):
    """Mint a Subsonic API key.  ``key`` in the response is the only time the
    plaintext is ever shown.  Needs the current login password (403 without
    it; 409 when the password was reset meanwhile).  A change or reset of the
    login password revokes every key of the account."""
    verified = await _verify_own_password(request, user, body.current_password)
    try:
        key, ent = await asyncio.to_thread(get_user_store().create_api_key, user.id, body.name,
                                           expected_hash=verified)
    except PasswordChangedMeanwhile:
        raise HTTPException(409, PASSWORD_CHANGED_MEANWHILE)
    except KeyError:                    # deleted meanwhile
        raise HTTPException(404, "User not found.")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"key": key, **ent}


@router.delete("/me/api-keys/{key_id}")
async def revoke_my_api_key(key_id: str, user: User = Depends(require_user)):
    """Revoke one of the signed-in user's API keys (immediately invalid)."""
    if not await asyncio.to_thread(get_user_store().revoke_api_key, user.id, key_id):
        raise HTTPException(404, "API key not found.")
    return {"ok": True}


# ── Saved play queue (shared with Subsonic) ─────────────────────────────────
# The same per-user record Subsonic's savePlayQueue / getPlayQueue (and the
# indexBasedQueue variants) read and write (core/subsonic_state.py), so a
# queue saved in the web / mobile player can be resumed in a Subsonic app and
# the other way round.  Ids only: the client hydrates them in one request
# (``POST /api/tracks/meta/batch``).  Both handlers stay on the event loop.

class PlayQueueBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=10_000,
                           description="Song ids in play order (a tune: '<id>~<n>'); "
                                       "empty clears the saved queue")
    current_index: int | None = Field(default=None, ge=0,
                                      description="Index of the current song in ids")
    position: int = Field(default=0, ge=0, description="Position in the current song, ms")
    client: str = Field(default="SoniqBoom Web", max_length=64,
                        description="Shown to other players as who saved the queue")


@router.get("/me/play-queue")
async def get_my_play_queue(user: User = Depends(require_user)):
    """The signed-in user's saved play queue — ``{ids, current,
    current_index, position (ms), changed (epoch s), changed_by}`` — or
    ``{}`` when none is saved."""
    from soniqboom.core import access as _access
    from soniqboom.core.subsonic_state import get_state
    # (without the songs the account doesn't see — core/access.py)
    return _access.filter_queue(get_state().play_queue(user.id) or {})


@router.put("/me/play-queue")
async def save_my_play_queue(body: PlayQueueBody, user: User = Depends(require_user)):
    """Save (empty ``ids``: clear) the signed-in user's play queue — what a
    Subsonic app's getPlayQueue then resumes.  Unusable ids are dropped and
    the list capped by the state layer, as for savePlayQueue.  A JSON body
    (never a form post) keeps this out of reach of cross-site forms.
    Answers ``{ok, changed}`` — the saved queue's ``changed`` stamp (epoch s,
    as GET reports it; ``null`` after a clear), so the player needs no
    follow-up GET to learn it."""
    from soniqboom.core import subsonic_state
    ids, idx = body.ids, body.current_index
    ok = lambda i: 0 < len(i) <= subsonic_state._MAX_ID_LEN      # noqa: E731
    keep = [i for i in ids if ok(i)]
    if len(keep) != len(ids) and idx is not None and idx < len(ids):
        # The state layer drops unusable ids: keep the index on the SAME song.
        idx = sum(1 for i in ids[:idx] if ok(i)) if ok(ids[idx]) else None
    changed = await subsonic_state.get_state().save_play_queue(
        user.id, keep, current_index=idx, position=body.position,
        changed_by=(body.client or "").strip() or "SoniqBoom Web")
    return {"ok": True, "changed": changed}


# ── The account's ♥ (its Subsonic song stars) ───────────────────────────────
# The web player's heart is the account's Subsonic song star (UX8 D13): the
# same per-account list ``star`` / ``unstar`` / ``getStarred2`` read and write
# (core/subsonic_state.py), so a ♥ given in the browser shows in a Subsonic
# app and back.  A tune of a multi-tune file (``<track id>~<n>``) stars the
# file, as Subsonic star does.  Only what the account sees is listed or
# changed (core/access.py: a hidden track answers as a missing one).

class StarBody(BaseModel):
    on: StrictBool = Field(..., description="true: ♥ the track; false: take the ♥ away "
                                            "(a JSON boolean: \"yes\", 1 or \"true\" are refused)")


@router.get("/me/stars")
async def get_my_stars(user: User = Depends(require_user)):
    """``{"song": [track ids, newest first], "changed_ms"}`` — the account's
    ♥ (Subsonic song stars) it can see; ``changed_ms`` moves with every
    change (a client's cache version)."""
    from soniqboom.core import access as _access
    from soniqboom.core.store import get_store as _lib_store
    from soniqboom.core.subsonic_state import get_state
    st = get_state()
    store = _lib_store()
    songs = st.starred(user.id, "song")
    order = sorted(songs.items(), key=lambda kv: -_star_ts(kv[1]))
    ids = [k for k, _v in order if store.get_track(k) is not None]
    return {"song": _access.filter_ids(ids, store),
            "changed_ms": st.starred_changed_ms(user.id, "song")}


def _star_ts(v) -> float:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else 0.0


@router.put("/me/stars/{track_id}")
async def put_my_star(track_id: str, body: StarBody, user: User = Depends(require_user)):
    """♥ (``on``) or un-♥ a track → ``{"id": the file id stored, "on"}``;
    404 for a track the account can't see (or that doesn't exist)."""
    from soniqboom.api.subsonic import _split_id
    from soniqboom.core import access as _access
    from soniqboom.core.store import get_store as _lib_store
    from soniqboom.core.subsonic_state import _MAX_ID_LEN, get_state
    store = _lib_store()
    base = _split_id(store, track_id)[0] if 0 < len(track_id) <= _MAX_ID_LEN else None
    if base is None or store.get_track(base) is None or not _access.allows_id(base, store):
        raise HTTPException(404, "Track not found")
    st = get_state()
    if body.on:
        await st.star(user.id, "song", [base])
    else:
        await st.unstar(user.id, "song", [base])
    return {"id": base, "on": body.on}


# ── Admin: user management ──────────────────────────────────────────────────

class AccountSettingsBody(BaseModel):
    self_registration: bool | None = None
    strong_passwords: bool | None = None


def _account_settings() -> dict:
    from soniqboom.config import is_self_registration_enabled, is_strong_passwords_required
    return {"self_registration": is_self_registration_enabled(),
            "strong_passwords": is_strong_passwords_required()}


@router.get("/users/settings")
async def get_account_settings(_admin: User = Depends(require_admin)):
    """Settings → Users: self-registration and the strong-password rule."""
    return _account_settings()


@router.put("/users/settings")
async def set_account_settings(body: AccountSettingsBody, admin: User = Depends(require_admin)):
    from soniqboom import config
    if body.self_registration is not None:
        config.set_self_registration_enabled(body.self_registration)
        log.info("self-registration %s by '%s'",
                 "enabled" if body.self_registration else "disabled", admin.username)
    if body.strong_passwords is not None:
        config.set_strong_passwords_required(body.strong_passwords)
        log.info("strong passwords %s by '%s'",
                 "required" if body.strong_passwords else "not required", admin.username)
    return _account_settings()


@router.get("/users")
async def list_users(_admin: User = Depends(require_admin)):
    store = get_user_store()
    return {"users": [_pub(u) for u in store.list_users()]}


@router.post("/users")
async def create_user(
    body: CreateUserBody,
    _admin: User = Depends(require_admin),
):
    store = get_user_store()
    try:
        validate_username(body.username)
        validate_password(body.password)
        # (scrypt + a durable users.json write: off the event loop —
        # ``UserStore`` serialises its writers with its own locks)
        user = await asyncio.to_thread(
            store.create,
            username=body.username,
            password=body.password,
            role=body.role,
            display_name=body.display_name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    claim_unowned_user_data()           # (a restored backup's data kept for this name)
    return {"user": _pub(user)}


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    body: UpdateUserBody,
    admin: User = Depends(require_admin),
):
    store = get_user_store()
    target = store.get(user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    # Guard rails: an admin cannot demote / disable themselves if they
    # would be the last enabled admin remaining.
    if target.id == admin.id and (
        (body.role is not None and body.role != "admin")
        or (body.enabled is False)
    ):
        others = [
            u for u in store.list_users()
            if u.id != admin.id and u.role == "admin" and u.enabled
        ]
        if not others:
            raise HTTPException(
                400,
                "You're the last enabled admin — promote another user "
                "to admin first.",
            )
    # Snapshot pre-update state so we can detect demote / disable below.
    was_rank = role_rank(target.role)
    was_enabled = target.enabled
    try:
        target = await asyncio.to_thread(
            store.update, user_id,
            role=body.role,
            enabled=body.enabled,
            display_name=body.display_name,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "User not found.")
    # If the user was demoted (to any lower role) or disabled, slam any open
    # WebSocket connections so they can't keep receiving server-pushed
    # events under the previous privilege level (their sessions ended with
    # it — ``UserStore.update``).  Cheap no-op when the user has no live
    # sockets.
    demoted = role_rank(target.role) < was_rank
    disabled = was_enabled and not target.enabled
    if demoted or disabled:
        try:
            closed = await close_open_ws_for(target.id)
            if closed:
                log.info(
                    "Closed %d WebSocket(s) for user %s (%s)",
                    closed, target.username,
                    "disabled" if disabled else "demoted",
                )
        except Exception:
            log.exception("Error closing WSs for user %s", target.username)
    elif (target.role == "admin" and role_rank(target.role) > was_rank
          and target.library_access is not None):
        # Promoted to admin with a kept library list (core/access.py: admins
        # see everything, the list applies again on a demotion): its open
        # pages reconnect and re-read the whole library now.
        try:
            from soniqboom.api.library import reconnect_user
            await reconnect_user(target.id)
        except Exception:                               # noqa: BLE001
            log.debug("library sockets of %s not reconnected", target.id, exc_info=True)
    return {"user": _pub(target)}


@router.post("/users/{user_id}/password")
async def admin_set_password(
    user_id: str,
    body: AdminSetPasswordBody,
    _admin: User = Depends(require_admin),
    sb_session: str | None = Cookie(default=None),
):
    """Set a user's password: every session of that account ends — the
    calling admin's own stays when it is their own account."""
    store = get_user_store()
    if not store.get(user_id):
        raise HTTPException(404, "User not found.")
    keep = sb_session if user_id == _admin.id else None
    try:
        await asyncio.to_thread(store.set_password, user_id, body.new_password, keep)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "User not found.")
    await _close_ws_password_changed(user_id, keep)
    return {"ok": True}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    admin: User = Depends(require_admin),
):
    if user_id == admin.id:
        raise HTTPException(
            400, "You can't delete your own account while signed in.",
        )
    store = get_user_store()
    # The account's plays and history go WITH it: marked first (nothing is
    # recorded for it or handed to another account meanwhile), dropped right
    # after the delete — no await in between.
    from soniqboom.core.store import get_store as _lib_store
    lib = _lib_store()
    lib.user_deleting(user_id)
    try:
        await asyncio.to_thread(store.delete, user_id)
    except BaseException as e:
        lib.user_deleting(user_id, False)
        if isinstance(e, ValueError):
            raise HTTPException(400, str(e))
        raise
    lib.delete_user_data(user_id)
    # Tear down any live WebSocket sessions the now-deleted user held.
    try:
        closed = await close_open_ws_for(user_id)
        if closed:
            log.info("Closed %d WebSocket(s) for deleted user %s", closed, user_id)
    except Exception:
        log.exception("Error closing WSs for deleted user %s", user_id)
    # Their play counts and listening history, Subsonic state (stars,
    # ratings, play queue, bookmarks) and now-playing entries go too — the
    # same cleanup as Subsonic deleteUser.
    # Imported here: api/subsonic imports this module.  A failure is logged,
    # never turned into an error for a delete that already happened.
    try:
        from soniqboom.api.subsonic import forget_user
        await forget_user(user_id)
    except Exception:
        log.exception("Error dropping the data of deleted user %s", user_id)
    return {"ok": True}


# ── Admin: per-account library access (core/access.py) ──────────────────────

class LibraryAccessBody(BaseModel):
    # None: everything; else {"roots": [path hash…], "collections": [key…]}
    library_access: dict | None = None


@router.get("/users/library-sources")
async def library_sources(_admin: User = Depends(require_admin)):
    """What an account's library access can name: every music folder, network
    share and online collection registered now (``access.label_sources``)."""
    from soniqboom.core import access
    return {"sources": access.label_sources()}


@router.put("/users/{user_id}/library-access")
async def set_library_access(user_id: str, body: LibraryAccessBody,
                             admin: User = Depends(require_admin)):
    """Set which music folders, shares and online collections an account
    sees: ``{"library_access": null}`` = everything (the default), else an
    allowlist — a root or collection added later is not in it.  Admins always
    see everything.  Applies to the account's next request; its open pages
    reconnect and re-read their lists."""
    store = get_user_store()
    target = store.get(user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    if target.role == "admin" and body.library_access is not None:
        raise HTTPException(400, "Admins always see the whole library.")
    try:
        target = await asyncio.to_thread(store.set_library_access, user_id,
                                         body.library_access)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except KeyError:
        raise HTTPException(404, "User not found.")
    log.info("library access of '%s' changed by '%s'", target.username, admin.username)
    try:
        from soniqboom.api.library import reconnect_user
        await reconnect_user(user_id)
    except Exception:                                   # noqa: BLE001
        log.debug("library sockets of %s not reconnected", user_id, exc_info=True)
    return {"user": _pub(target)}
