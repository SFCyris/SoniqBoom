# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Single sign-on endpoints and the reverse-proxy header hook (``core/sso.py``).

Both ways in end in an ordinary ``sb_session``:

* **Proxy header** — ``apply_proxy_header`` runs in the request gate
  (``main._RequestGateMiddleware``) for every HTTP request and WebSocket
  handshake but ``/rest``, share links (``/s``), ``/cast``, ``/dlna`` and the
  static files.  On a request from a trusted proxy that names a user, the
  request's own ``sb_session`` cookie is checked: the same user's session is
  used as is; anything else (no cookie, another user's stale session after a
  proxy logout / user switch) gets a new session for the header's user, which
  REPLACES the cookie in the request (every reader downstream — the gate,
  ``require_user``, the admin routes, the WebSocket handlers — sees it) and is
  sent back with ``Set-Cookie``.  The other user's session is revoked.
  Minting a real session (rather than authenticating every request from the
  header) keeps one session model for every reader, keeps the WebSocket and
  stream handlers unchanged, and leaves a session that the next request finds
  at once.  A header naming no usable account strips the request's session:
  the header identity always wins.
* **OIDC** — ``GET /api/auth/oidc/start`` → the provider →
  ``GET /api/auth/oidc/callback`` (a GET with the code in the query: the
  app-wide cross-origin check refuses only state-changing methods).

Admin settings: ``GET/PUT /api/auth/sso/settings``, ``POST
/api/auth/sso/oidc/test``, ``PUT /api/auth/sso/accounts/{id}`` (email),
``DELETE /api/auth/sso/accounts/{id}/oidc`` (unlink).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
import re

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from starlette.requests import cookie_parser

from soniqboom.api.users import require_admin
from soniqboom.core import sso
from soniqboom.core.users import SessionRefused, SignInsClosed, get_user_store
from soniqboom.models.user import User

log = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

_SESSION_COOKIE = "sb_session"
_BIND_COOKIE = "sb_oidc"
_BIND_PATH = "/api/auth/oidc/"
_UI_PATHS = {"desktop": "/", "m": "/m", "multiroom": "/multiroom"}

# Paths the proxy header never applies to: the Subsonic API (apps keep their
# API keys / app passwords), share links, cast / DLNA token links, channel
# URLs, static files.
_PROXY_SKIP = ("/rest/", "/s/", "/cast/", "/dlna/", "/assets/", "/manual/", "/server/",
               "/channels/")
_PROXY_SKIP_EXACT = ("/rest", "/s", "/sw.js", "/manual")


# ── Identity → account (both methods) ────────────────────────────────────

def _store():
    return get_user_store()


# A name a sign-on may look an account up by: exactly the user-name rules
# (ASCII only — ``str.lower`` folds e.g. the Kelvin sign into "k").
_PLAIN_NAME = re.compile(r"[A-Za-z0-9._\-]{2,64}")


def _plain(name) -> bool:
    return isinstance(name, str) and _PLAIN_NAME.fullmatch(name) is not None


# One account lookup-then-link/create at a time (two first sign-ins of one
# name at once: the second finds the first one's account).
_link_lock: "asyncio.Lock | None" = None


def _lock() -> asyncio.Lock:
    global _link_lock
    if _link_lock is None:
        _link_lock = asyncio.Lock()
    return _link_lock


def _wanted_role(ident: sso.Identity, admin_group: str, default_role: str, current: str | None):
    """The role the groups give (None: leave it).  The admin group makes an
    administrator; without it an account the same method created that is an
    administrator goes back to the default role.  No groups said: no change."""
    if not admin_group or ident.groups is None:
        return None
    if admin_group in ident.groups:
        return "admin" if current != "admin" else None
    return default_role if current == "admin" else None


async def _sync_role(user: User, ident: sso.Identity, admin_group: str, default_role: str) -> User:
    want = _wanted_role(ident, admin_group, default_role, user.role)
    if want is None or (want != "admin" and user.auth_source != ident.method):
        return user
    if want == "admin" and not _store().has_any_admin():
        # No enabled administrator: the first one comes from the setup code
        # or the CLI only — never from a sign-on (as the proxy header).
        log.warning("Sign-on (%s): %s is not made an administrator — no enabled "
                    "administrator exists yet", ident.method, user.username)
        return user
    from soniqboom.api.users import close_open_ws_for
    try:
        user = await asyncio.to_thread(_store().update, user.id, role=want)
    except ValueError as e:              # the last enabled admin stays one
        log.warning("Sign-on: %s keeps the admin role (%s)", user.username, e)
        return user
    except KeyError:
        raise sso.SsoError("no_account", "account deleted meanwhile")
    log.info("Sign-on (%s): %s is now %s (admin group %r)", ident.method, user.username,
             want, admin_group)
    if want != "admin":
        await close_open_ws_for(user.id)
    elif user.library_access is not None:
        # (an admin keeps its library list, unused — core/access.py: its open
        # pages re-read the whole library now)
        try:
            from soniqboom.api.library import reconnect_user
            await reconnect_user(user.id)
        except Exception:                               # noqa: BLE001
            log.debug("library sockets of %s not reconnected", user.id, exc_info=True)
    return user


async def _create(ident: sso.Identity, name: str, admin_group: str, default_role: str) -> User:
    from soniqboom.core.users import validate_username
    try:
        validate_username(name)
    except ValueError:
        raise sso.SsoError("bad_name", f"name {name!r}")
    store = _store()
    if not store.has_any_admin():
        # (no enabled administrator: the first one comes from the setup code
        # or the CLI only, and nobody signs up before it exists)
        raise sso.SsoError("not_set_up", f"no account created for {name!r}: no "
                                         "enabled administrator exists yet")
    if store.get_by_username(name) is not None:
        raise sso.SsoError("username_taken", f"name {name!r}")
    role = "admin" if (admin_group and ident.groups and admin_group in ident.groups) else default_role
    # A random password nobody knows (an administrator can set one later).
    pw = secrets.token_urlsafe(24) + "aA1!"
    try:
        # self_registered: whoever the provider admits gets the account, so a
        # restored backup's data kept for that name never goes to it
        # (user_data.claim_accounts) — an administrator creates that account.
        user = await asyncio.to_thread(store.create, username=name, password=pw, role=role,
                                       self_registered=True)
    except ValueError:
        raise sso.SsoError("username_taken", f"name {name!r}")
    fields = {"auth_source": ident.method}
    if ident.method == "oidc":
        fields.update(oidc_iss=ident.iss, oidc_sub=ident.sub,
                      email=ident.email if ident.email_verified else None)
    user = await asyncio.to_thread(store.set_sso_fields, user.id, **fields)
    # Token sign-in off until the user makes an app password (the seeded
    # secret is the random password).
    user = await asyncio.to_thread(store.update, user.id, subsonic_password="",
                                   subsonic_password_custom=False)
    log.info("Sign-on (%s): created account %s (role=%s)", ident.method, name, role)
    from soniqboom.api.users import claim_unowned_user_data
    claim_unowned_user_data()
    return user


async def resolve_proxy(ident: sso.Identity, conf: sso.ProxyConf) -> User:
    if not _plain(ident.username):
        raise sso.SsoError("bad_name", f"header name {ident.username!r}")
    store = _store()
    async with _lock():
        user = store.get_by_username(ident.username)
        if user is None:
            if not conf.auto_create:
                raise sso.SsoError("no_account", f"no account {ident.username!r}")
            user = await _create(ident, ident.username, conf.admin_group, conf.default_role)
    if not user.enabled:
        raise sso.SsoError("disabled", user.username)
    return await _sync_role(user, ident, conf.admin_group, conf.default_role)


async def resolve_oidc(ident: sso.Identity, conf: sso.OidcConf) -> User:
    """The account of an OIDC identity: the one linked to ``(iss, sub)``; else
    a first link — by verified email (when allowed), then by user name (when
    allowed) — to an account not linked to this provider yet; else a new
    account (when auto-create is on)."""
    store = _store()
    async with _lock():
        user = await _link_or_create(store, ident, conf)
    if not user.enabled:
        raise sso.SsoError("disabled", user.username)
    return await _sync_role(user, ident, conf.admin_group, conf.default_role)


async def _link_or_create(store, ident: sso.Identity, conf: sso.OidcConf) -> User:
    user = store.find_oidc(ident.iss, ident.sub)
    if user is None:
        cand = None
        if conf.link_by_email and ident.email and ident.email_verified:
            hits = store.find_by_email(ident.email)
            if len(hits) > 1:
                raise sso.SsoError("ambiguous", ident.email)
            cand = hits[0] if hits else None
        if cand is None and ident.link_username and _plain(ident.username):
            cand = store.get_by_username(ident.username)
            # An administrator's account is never handed over by a name
            # alone (a provider may let anyone pick a name): only to a
            # member of the admin group, or by verified email.
            if (cand is not None and cand.role == "admin"
                    and not (conf.admin_group and ident.groups
                             and conf.admin_group in ident.groups)):
                raise sso.SsoError("admin_link", cand.username)
        if cand is not None:
            if cand.oidc_sub and cand.oidc_iss == ident.iss:
                raise sso.SsoError("linked_elsewhere", cand.username)
            if not cand.enabled:
                raise sso.SsoError("disabled", cand.username)
            cand = await asyncio.to_thread(store.set_sso_fields, cand.id,
                                           oidc_iss=ident.iss, oidc_sub=ident.sub)
            log.info("Sign-on (oidc): linked account %s to the provider", cand.username)
            user = cand
        elif conf.auto_create:
            name = ident.username
            from soniqboom.core.users import validate_username
            try:
                validate_username(name)
            except ValueError:
                name = sso.sanitize_username(name) or ident.fallback_name
            if not name:
                raise sso.SsoError("bad_name", "no usable name claim")
            user = await _create(ident, name, conf.admin_group, conf.default_role)
        else:
            raise sso.SsoError("no_account", f"sub {ident.sub!r} / name {ident.username!r}")
    return user


# ── The proxy header in the request gate ─────────────────────────────────

def _scope_cookies(scope) -> dict:
    """The request's cookies as the request gate and Starlette read them
    (every Cookie header, the last value winning; a malformed cookie of
    another site doesn't hide the rest)."""
    out: dict = {}
    for k, v in scope.get("headers") or ():
        if k == b"cookie":
            out.update(cookie_parser(v.decode("latin-1")))
    return out


def _set_scope_session(scope, token: "str | None") -> None:
    """Replace the request's ``sb_session`` cookie with ``token`` (None:
    remove it), keeping every other cookie: one Cookie header (Starlette
    reads only the first)."""
    keep = []
    for k, v in scope.get("headers") or ():
        if k != b"cookie":
            continue
        for part in v.decode("latin-1").split(";"):
            name = part.split("=", 1)[0].strip()
            if part.strip() and name != _SESSION_COOKIE:
                keep.append(part.strip())
    if token:
        keep.append(f"{_SESSION_COOKIE}={token}")
    headers = [(k, v) for k, v in scope.get("headers") or () if k != b"cookie"]
    if keep:
        headers.append((b"cookie", "; ".join(keep).encode("latin-1")))
    scope["headers"] = headers


# Sessions minted for (user, the cookie the request came with) in the last few
# seconds: the parallel requests of one page load share one.
_recent: dict = {}
_RECENT_SEC = 30.0


def _proxy_applies(scope) -> bool:
    path = scope.get("path") or ""
    return not (path in _PROXY_SKIP_EXACT or path.startswith(_PROXY_SKIP))


def _state(scope) -> dict:
    st = scope.get("state")
    if st is None:
        st = scope["state"] = {}
    return st


async def apply_proxy_header(scope) -> "dict | None":
    """The proxy-header sign-in for one HTTP request or WebSocket handshake
    (see the module doc).  Returns ``{"set": token}`` when a new session was
    minted, ``{"clear": True}`` when a stale one was stripped, else None."""
    conf = sso.proxy_conf()
    if not conf.active or not _proxy_applies(scope):
        return None
    vals = sso.header_values(scope, conf.user_header)
    if not vals:
        return None
    if not sso.peer_trusted(scope, conf):
        sso.note_untrusted(scope, conf)
        return None
    try:
        store = _store()
    except RuntimeError:
        return None
    if not store.has_any_admin():
        return None                     # (the first admin: setup code or the CLI only)
    cookies = _scope_cookies(scope)
    stale = cookies.get(_SESSION_COOKIE)
    try:
        if len(vals) != 1:
            raise sso.SsoError("proxy_header", "several user headers")
        try:
            name = vals[0].decode("utf-8").strip()
        except UnicodeDecodeError:
            raise sso.SsoError("bad_name", "undecodable user header")
        if not name or len(name) > 256:
            raise sso.SsoError("no_account", "empty user header")
        groups = None
        if conf.groups_header:
            gvals = sso.header_values(scope, conf.groups_header)
            if len(gvals) > 1:
                # A visitor's own header next to the proxy's: never merged.
                raise sso.SsoError("proxy_header", "several groups headers")
            # No groups header at all: the role stays as it is.
            groups = sso.split_groups(gvals) if gvals else None
        ident = sso.Identity(method="proxy", username=name, groups=groups)
        user = await resolve_proxy(ident, conf)
    except sso.SsoError as e:
        _state(scope)["sb_proxy"] = {"refused": e.code}
        if stale:
            _set_scope_session(scope, None)
            return {"clear": True}
        return None
    _state(scope)["sb_proxy"] = {"user_id": user.id}
    cur = store.lookup_session(stale) if stale else None
    if cur is not None and cur.id == user.id:
        return None
    key = (user.id, sso._thash(stale or ""))
    now = time.monotonic()
    token = None
    hit = _recent.get(key)
    if hit and now - hit[1] < _RECENT_SEC:
        u = store.lookup_session(hit[0])
        token = hit[0] if (u is not None and u.id == user.id) else None
    if token is None:
        try:
            token, _exp = store.issue_session(user.id)
        except (SignInsClosed, SessionRefused):
            if stale:
                _set_scope_session(scope, None)
                return {"clear": True}
            return None
        if len(_recent) > 1024:
            for k in [k for k, (_t, at) in _recent.items() if now - at >= _RECENT_SEC]:
                _recent.pop(k, None)
        _recent[key] = (token, now)
        await asyncio.to_thread(store.record_sso_sign_in, user.id)
        log.info("user '%s' (role=%s) signed in through the proxy header", user.username,
                 user.role)
    if cur is not None:
        # Another user's session in this browser (a proxy logout / user switch).
        await asyncio.to_thread(store.revoke_session, stale)
    _set_scope_session(scope, token)
    return {"set": token}


def proxy_signed_in(request: Request, user: User) -> bool:
    """This request came from a trusted proxy that names ``user``."""
    st = request.scope.get("state") or {}
    return (st.get("sb_proxy") or {}).get("user_id") == user.id


def proxy_refused(request: Request) -> "str | None":
    st = request.scope.get("state") or {}
    return (st.get("sb_proxy") or {}).get("refused")


def proxy_logout_url(request: Request) -> "str | None":
    st = request.scope.get("state") or {}
    if (st.get("sb_proxy") or {}).get("user_id"):
        return sso.proxy_conf().logout_url or None
    return None


# ── Status for the sign-in page ──────────────────────────────────────────

def status_doc(request: Request) -> dict:
    """``/api/auth/status``'s ``sso`` part (public)."""
    c = sso.oidc_conf()
    ok, reason = sso.oidc_state(c)
    oidc = None
    if c.enabled:
        oidc = {"label": c.label, "available": ok,
                "reason": sso.MESSAGES.get(reason) if reason else None}
    refused = proxy_refused(request)
    return {"oidc": oidc, "password_hidden": sso.password_hidden(),
            "proxy_refused": sso.MESSAGES.get(refused) if refused else None}


# ── OIDC flow ────────────────────────────────────────────────────────────

def _ui_of(v: "str | None") -> str:
    return v if v in _UI_PATHS else "desktop"


def _fail(ui: str, code: str) -> RedirectResponse:
    r = RedirectResponse(f"{_UI_PATHS[_ui_of(ui)]}?sso_error={code}", status_code=303)
    r.delete_cookie(_BIND_COOKIE, path=_BIND_PATH)
    return r


@router.get("/auth/oidc/start")
async def oidc_start(request: Request, ui: str = "desktop"):
    """Begin a sign-in at the provider (a top-level navigation from the
    sign-in page): a pending ``state`` bound to this browser (``sb_oidc``
    cookie, 10 min), then a redirect to the provider."""
    ui = _ui_of(ui)
    conf = sso.oidc_conf()
    ok, reason = sso.oidc_state(conf)
    if not ok:
        return _fail(ui, reason or "unavailable")
    try:
        meta = await sso.discover(conf)
    except sso.SsoError as e:
        log.warning("OIDC sign-in: %s", e.detail)
        return _fail(ui, e.code)
    rec = sso.begin_pending(ui, request.client.host if request.client else "")
    from soniqboom.api.users import request_is_tls
    r = RedirectResponse(sso.authorization_url(meta, conf, rec), status_code=303)
    r.set_cookie(_BIND_COOKIE, rec["binding"], max_age=600, path=_BIND_PATH, httponly=True,
                 samesite="lax",
                 secure=request_is_tls(request.url.scheme, request.headers.get("x-forwarded-proto")))
    r.headers["Cache-Control"] = "no-store"
    return r


@router.get("/auth/oidc/callback")
async def oidc_callback(request: Request, state: str | None = None, code: str | None = None,
                        error: str | None = None,
                        sb_oidc: str | None = Cookie(default=None),
                        sb_session: str | None = Cookie(default=None)):
    """The provider sends the browser back here.  Single use: the pending
    state is gone whatever the outcome."""
    ui = "desktop"
    try:
        rec = sso.take_pending(state, sb_oidc)
        ui = rec["ui"]
        if error:
            raise sso.SsoError("denied" if error == "access_denied" else "provider",
                               f"provider error {error[:64]!r}")
        conf = sso.oidc_conf()
        ok, reason = sso.oidc_state(conf)
        if not ok:
            raise sso.SsoError(reason or "unavailable")
        meta = await sso.discover(conf)
        id_token = await sso.exchange_code(meta, conf, code, rec["verifier"])
        claims = await sso.verify_id_token(id_token, meta, conf, rec["nonce"])
        user = await resolve_oidc(sso.oidc_identity(claims, conf), conf)
        store = _store()
        from soniqboom.api.users import _set_session_cookie
        try:
            token, _exp = store.issue_session(user.id)
        except SignInsClosed:
            raise sso.SsoError("restarting")
        except SessionRefused:
            raise sso.SsoError("disabled", user.username)
    except sso.SsoError as e:
        log.warning("OIDC sign-in refused (%s): %s", e.code, e.detail)
        return _fail(ui, e.code)
    if sb_session:
        old = store.lookup_session(sb_session)
        if old is not None:
            await asyncio.to_thread(store.revoke_session, sb_session)
    sso.note_sso_session(token, user.id)
    await asyncio.to_thread(store.record_sso_sign_in, user.id)
    log.info("user '%s' (role=%s) signed in with OIDC", user.username, user.role)
    r = RedirectResponse(_UI_PATHS[ui], status_code=303)
    r.delete_cookie(_BIND_COOKIE, path=_BIND_PATH)
    _set_session_cookie(r, request, token)
    r.headers["Cache-Control"] = "no-store"
    return r


# ── Admin settings ───────────────────────────────────────────────────────

class ProxyBody(BaseModel):
    enabled: bool | None = None
    user_header: str | None = Field(default=None, max_length=64)
    groups_header: str | None = Field(default=None, max_length=64)
    trusted: str | None = Field(default=None, max_length=2048)
    admin_group: str | None = Field(default=None, max_length=128)
    auto_create: bool | None = None
    default_role: str | None = Field(default=None, max_length=16)
    logout_url: str | None = Field(default=None, max_length=512)


class OidcBody(BaseModel):
    enabled: bool | None = None
    label: str | None = Field(default=None, max_length=40)
    issuer: str | None = Field(default=None, max_length=512)
    client_id: str | None = Field(default=None, max_length=256)
    client_secret: str | None = Field(default=None, max_length=1024,
                                      description="New secret; \"\" removes it; omitted keeps it")
    scopes: str | None = Field(default=None, max_length=512)
    username_claim: str | None = Field(default=None, max_length=64)
    groups_claim: str | None = Field(default=None, max_length=64)
    admin_group: str | None = Field(default=None, max_length=128)
    auto_create: bool | None = None
    default_role: str | None = Field(default=None, max_length=16)
    link_by_username: bool | None = None
    link_by_email: bool | None = None
    hide_password: bool | None = None


class SettingsBody(BaseModel):
    proxy: ProxyBody | None = None
    oidc: OidcBody | None = None
    public_base_url: str | None = Field(default=None, max_length=512)


def _settings_doc(request: Request) -> dict:
    p, o = sso.proxy_conf(), sso.oidc_conf()
    ok, reason = sso.oidc_state(o)
    ip = sso.peer_ip(request.scope)
    return {
        "proxy": {"enabled": p.enabled, "user_header": p.user_header,
                  "groups_header": p.groups_header,
                  "trusted": ", ".join(str(n) if n.num_addresses > 1 else str(n.network_address)
                                       for n in p.trusted),
                  "admin_group": p.admin_group, "auto_create": p.auto_create,
                  "default_role": p.default_role, "logout_url": p.logout_url,
                  "peer_exact": sso.PEER_IS_TCP},
        "oidc": {"enabled": o.enabled, "label": o.label, "issuer": o.issuer,
                 "client_id": o.client_id, "client_secret_set": bool(o.client_secret_enc),
                 "scopes": " ".join(o.scopes), "username_claim": o.username_claim,
                 "groups_claim": o.groups_claim, "admin_group": o.admin_group,
                 "auto_create": o.auto_create, "default_role": o.default_role,
                 "link_by_username": o.link_by_username, "link_by_email": o.link_by_email,
                 "hide_password": o.hide_password, "redirect_uri": o.redirect_uri,
                 "available": ok, "reason": sso.MESSAGES.get(reason) if reason else None},
        "public_base_url": o.public_base,
        "your_address": str(ip) if ip is not None else None,
    }


@router.get("/auth/sso/settings")
async def get_sso_settings(request: Request, _a: User = Depends(require_admin)):
    return _settings_doc(request)


def _check_text(v: str, what: str, pattern=None) -> str:
    v = v.strip()
    if pattern is not None and v and not pattern.match(v):
        raise HTTPException(400, f"{what} isn't valid.")
    return v


@router.put("/auth/sso/settings")
async def put_sso_settings(body: SettingsBody, request: Request, admin: User = Depends(require_admin)):
    """Save the Sign-in settings (only the fields sent).  400 for a value
    that isn't valid — nothing is saved then."""
    from soniqboom.api.shares import _BASE_RE
    p: dict = {}
    o: dict = {}
    if body.proxy is not None:
        for k, v in body.proxy.model_dump(exclude_none=True).items():
            if k in ("user_header", "groups_header"):
                v = _check_text(v, "The header name", sso._HEADER_RE)
                if k == "user_header" and not v:
                    raise HTTPException(400, "The user header name is needed.")
            elif k == "trusted":
                try:
                    v = [str(n) for n in sso.parse_networks(v)]
                except ValueError as e:
                    raise HTTPException(400, str(e))
            elif k == "logout_url":
                v = _check_text(v, "The logout address", sso._URL_RE)
            elif k == "default_role":
                if v not in sso.AUTO_ROLES:
                    raise HTTPException(400, "The default role is Read-only or Edit.")
            elif k == "admin_group":
                v = v.strip()
            p[k] = v
    if body.oidc is not None:
        for k, v in body.oidc.model_dump(exclude_none=True).items():
            if k == "issuer":
                v = v.strip()
                if v and not sso._issuer_ok(v):
                    raise HTTPException(400, "The issuer must be an http(s) address "
                                             "without a query.")
            elif k in ("username_claim", "groups_claim"):
                v = _check_text(v, "The claim name", sso._CLAIM_RE)
                if k == "username_claim" and not v:
                    v = "preferred_username"
            elif k == "scopes":
                toks = v.split()
                if any(not sso._SCOPE_RE.match(t) for t in toks) or len(toks) > 20:
                    raise HTTPException(400, "The scopes aren't valid.")
                v = " ".join(dict.fromkeys(["openid"] + toks))
            elif k == "default_role":
                if v not in sso.AUTO_ROLES:
                    raise HTTPException(400, "The default role is Read-only or Edit.")
            elif k == "client_secret":
                from soniqboom.core.credentials import encrypt
                k, v = "client_secret_enc", (encrypt(v) if v else "")
            elif isinstance(v, str):
                v = v.strip()
            o[k] = v
    base = None
    if body.public_base_url is not None:
        base = body.public_base_url.strip().rstrip("/")
        if base and not _BASE_RE.fullmatch(base):
            raise HTTPException(400, "The public address must look like "
                                     "https://music.example.com.")

    def _apply(cur: dict, conf: dict) -> None:
        if p:
            cur["proxy"] = {**(cur.get("proxy") or {}), **p}
        if o:
            cur["oidc"] = {**(cur.get("oidc") or {}), **o}
        if base is not None:
            # (saving it here, for OpenID Connect, never turns Services ›
            # External access on)
            if not (conf.get("external_access") is not False
                    and _BASE_RE.fullmatch(str(conf.get("share_base_url") or "").strip())):
                conf["external_access"] = False
            conf["share_base_url"] = base
    await asyncio.to_thread(sso._write_conf, _apply)
    sso.invalidate()
    sso.forget_provider_cache()
    log.info("Sign-in settings changed by '%s' (%s)", admin.username,
             ", ".join(f"{s}.{k}" for s, d in (("proxy", p), ("oidc", o)) for k in d)
             + (", public address" if base is not None else ""))
    return _settings_doc(request)


@router.post("/auth/sso/oidc/test")
async def test_oidc(_a: User = Depends(require_admin)):
    """Read the provider's discovery document and keys now."""
    conf = sso.oidc_conf()
    if not (conf.issuer and conf.client_id):
        raise HTTPException(400, "Enter the issuer and the client ID first.")
    try:
        meta = await sso.discover(conf, fresh=True)
        keys = await sso._jwks_keys(meta, refetch=True)
    except sso.SsoError as e:
        raise HTTPException(400, f"{sso.MESSAGES.get(e.code, e.code)} ({e.detail})")
    warn = []
    if meta["pkce"] and "S256" not in meta["pkce"]:
        warn.append("The provider doesn't list PKCE S256.")
    if not conf.public_base:
        warn.append("Set the public address: the sign-in needs it for the return address.")
    return {"ok": True, "issuer": meta["issuer"], "keys": len(keys), "warnings": warn}


class AccountBody(BaseModel):
    email: str | None = Field(default=None, max_length=254)


@router.put("/auth/sso/accounts/{user_id}")
async def set_account_email(user_id: str, body: AccountBody, _a: User = Depends(require_admin)):
    """An account's email address (what an OIDC sign-in with a verified
    email may link by); "" clears it."""
    email = (body.email or "").strip()
    if email and ("@" not in email or any(c.isspace() for c in email)):
        raise HTTPException(400, "That isn't an email address.")
    try:
        u = await asyncio.to_thread(_store().set_sso_fields, user_id, email=email or None)
    except KeyError:
        raise HTTPException(404, "User not found.")
    from soniqboom.api.users import _pub
    return {"user": _pub(u)}


@router.delete("/auth/sso/accounts/{user_id}/oidc")
async def unlink_account(user_id: str, _a: User = Depends(require_admin)):
    """Forget the OIDC identity an account is linked to (its next OIDC sign-in
    links again by the rules)."""
    try:
        u = await asyncio.to_thread(_store().set_sso_fields, user_id, oidc_iss=None,
                                    oidc_sub=None)
    except KeyError:
        raise HTTPException(404, "User not found.")
    from soniqboom.api.users import _pub
    return {"user": _pub(u)}
