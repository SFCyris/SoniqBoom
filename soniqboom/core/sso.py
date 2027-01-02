# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Single sign-on: a reverse proxy's user header, and OpenID Connect.

Both are off by default and set in Settings → Users → Sign-in (SoniqBoom.conf,
key ``sso``).  Neither replaces the password sign-in; both end in an ordinary
``sb_session`` (``api/sso.py``), so every session reader — the ``/api`` gate,
the WebSockets, the admin routes, the stream handlers — sees one kind of
session.

**Reverse-proxy header** (``proxy``): a proxy that authenticates every request
(Authelia, Authentik, Caddy ``forward_auth``, nginx ``auth_request``) names the
user in a header (default ``Remote-User``).  The header is honoured only when
the TCP peer — the address that opened the connection, never one read from
``X-Forwarded-For`` (``PEER_KEY``, stored before uvicorn's proxy-header
rewrite) — is in an explicit list of addresses / networks.

**OpenID Connect** (``oidc``): Authorization Code flow with PKCE (S256), a
single-use ``state`` bound to the browser by a cookie, a ``nonce``, and an ID
token verified here with ``cryptography`` against the provider's JWKS
(RS256 / PS256 / ES256 only).  The redirect URI is built from the configured
public address (``share_base_url``), never from the request's Host header.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# The scope key the outermost middleware (``main._PeerMiddleware``) stores the
# TCP peer under, before any proxy-header rewrite of ``scope["client"]``.
PEER_KEY = "soniqboom.peer"
# True when ``PEER_KEY`` is the real TCP peer: ``soniqboom`` (``main.cli``)
# turns uvicorn's own proxy-header handling off and runs it inside the app,
# after the peer was stored.  Served any other way (``uvicorn
# soniqboom.main:app`` with proxy headers on), the stored peer may already be
# an address taken from ``X-Forwarded-For``: header sign-in stays off then.
PEER_IS_TCP = False

AUTO_ROLES = ("readonly", "edit")
_HEADER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_CLAIM_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
_SCOPE_RE = re.compile(r"^[\x21\x23-\x5B\x5D-\x7E]{1,64}$")
_URL_RE = re.compile(r"^https?://[^\s\"'<>\\]{1,500}$")
_ALLOWED_ALGS = ("RS256", "PS256", "ES256")
CLOCK_SKEW_SEC = 60
_HTTP_TIMEOUT = 10.0
_MAX_DOC_BYTES = 1024 * 1024
_MAX_TOKEN_LEN = 16 * 1024

# Tests point this at an ``httpx.MockTransport`` (an in-process provider).
_transport = None


class SsoError(Exception):
    """A sign-in that can't go on.  ``code`` is the short reason the sign-in
    page turns into a message (``MESSAGES``); ``detail`` goes to the log."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


# What the sign-in page says for each refusal (the page has the same list).
MESSAGES = {
    "unavailable": "Single sign-on isn't set up on this server.",
    "offline": "Offline mode is on: the sign-in provider can't be reached.",
    "provider": "The sign-in provider couldn't be reached or answered with an error.",
    "denied": "The sign-in was cancelled at the provider.",
    "state": "That sign-in expired or was started in another browser — try again.",
    "token": "The sign-in provider's answer couldn't be verified.",
    "no_account": "There is no SoniqBoom account for you — ask an administrator.",
    "disabled": "Your SoniqBoom account is disabled.",
    "linked_elsewhere": "That SoniqBoom account is linked to another sign-in.",
    "username_taken": "The user name your provider gives is already taken here — ask an administrator.",
    "bad_name": "The user name your provider gives isn't valid here (2–64 letters, digits, . _ -).",
    "ambiguous": "More than one account has your email address — ask an administrator.",
    "restarting": "The server is restarting — sign in again in a moment.",
    "admin_link": "An administrator's account isn't linked by user name — sign in with "
                  "your password, or ask for the admin group at your provider.",
    "proxy_header": "The sign-in proxy sent its user or groups header more than once — "
                    "ask an administrator.",
    "not_set_up": "SoniqBoom has no administrator yet — create one with the setup code "
                  "from the server log, then sign in.",
}


# ── Settings ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProxyConf:
    enabled: bool = False
    user_header: str = "Remote-User"
    groups_header: str = ""
    trusted: tuple = ()                 # ipaddress networks
    admin_group: str = ""
    auto_create: bool = False
    default_role: str = "readonly"
    logout_url: str = ""

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.trusted)


@dataclass(frozen=True)
class OidcConf:
    enabled: bool = False
    label: str = "SSO"
    issuer: str = ""
    client_id: str = ""
    client_secret_enc: str = ""
    scopes: tuple = ("openid", "profile", "email")
    username_claim: str = "preferred_username"
    groups_claim: str = ""
    admin_group: str = ""
    auto_create: bool = False
    default_role: str = "readonly"
    link_by_username: bool = False      # on only where the provider controls names
    link_by_email: bool = False
    hide_password: bool = False
    public_base: str = ""               # share_base_url

    def client_secret(self) -> str:
        if not self.client_secret_enc:
            return ""
        from soniqboom.core.credentials import decrypt
        return decrypt(self.client_secret_enc) or ""

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_base}/api/auth/oidc/callback" if self.public_base else ""


def _read_conf() -> dict:
    from soniqboom.config import load_local_conf
    try:
        conf = load_local_conf()
    except Exception:                                   # noqa: BLE001
        return {}
    out = dict(conf.get("sso") or {}) if isinstance(conf.get("sso"), dict) else {}
    out["_share_base_url"] = conf.get("share_base_url") or ""
    return out


def _write_conf(fn) -> None:
    """``fn(sso_dict, conf)`` edits the ``sso`` section (and may set
    ``share_base_url`` on ``conf``) under the conf lock."""
    from soniqboom.config import update_local_conf

    def _upd(conf: dict) -> None:
        cur = conf.get("sso")
        cur = json.loads(json.dumps(cur)) if isinstance(cur, dict) else {}
        fn(cur, conf)
        conf["sso"] = cur
    update_local_conf(_upd)


def parse_networks(items) -> tuple:
    """The trusted proxy list: addresses or CIDR networks.  ``ValueError``
    for anything else, and for a network wider than /16 (IPv4) or /64
    (IPv6) — the list names the proxy, never "any private address"."""
    if isinstance(items, str):
        items = re.split(r"[\s,]+", items)
    nets = []
    for raw in items or ():
        s = str(raw).strip()
        if not s:
            continue
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError:
            raise ValueError(f"Not an address or network: {s!r}")
        if isinstance(net, ipaddress.IPv6Network) and net.network_address.ipv4_mapped:
            m = net.network_address.ipv4_mapped
            net = ipaddress.ip_network(f"{m}/{max(0, net.prefixlen - 96)}", strict=False)
        floor = 16 if net.version == 4 else 64
        if net.prefixlen < floor:
            raise ValueError(f"{s} is too wide: name the proxy (at most a /{floor} network)")
        nets.append(net)
    if len(nets) > 32:
        raise ValueError("At most 32 trusted proxy addresses.")
    return tuple(nets)


_bad_trusted_logged = ""


def _bool(v, default=False) -> bool:
    return v if isinstance(v, bool) else default


def _str(v, default="", cap=512) -> str:
    return v.strip()[:cap] if isinstance(v, str) else default


def _role(v) -> str:
    return v if v in AUTO_ROLES else "readonly"


def _proxy_from(d: dict) -> ProxyConf:
    d = d if isinstance(d, dict) else {}
    hdr = _str(d.get("user_header"), "Remote-User", 64)
    grp = _str(d.get("groups_header"), "", 64)
    try:
        trusted = parse_networks(d.get("trusted") or [])
    except ValueError as e:
        global _bad_trusted_logged
        if _bad_trusted_logged != str(e):
            _bad_trusted_logged = str(e)
            log.error("sso.proxy.trusted in SoniqBoom.conf is invalid (%s) — header "
                      "sign-in is off", e)
        trusted = ()
    url = _str(d.get("logout_url"))
    return ProxyConf(
        enabled=_bool(d.get("enabled")),
        user_header=hdr if _HEADER_RE.match(hdr) else "Remote-User",
        groups_header=grp if _HEADER_RE.match(grp) else "",
        trusted=trusted,
        admin_group=_str(d.get("admin_group"), "", 128),
        auto_create=_bool(d.get("auto_create")),
        default_role=_role(d.get("default_role")),
        logout_url=url if _URL_RE.match(url) else "",
    )


def _issuer_ok(s: str) -> bool:
    if not _URL_RE.match(s):
        return False
    from urllib.parse import urlsplit
    try:
        p = urlsplit(s)
    except ValueError:
        return False
    return bool(p.hostname) and not p.query and not p.fragment and not p.username


def _oidc_from(d: dict, share_base: str) -> OidcConf:
    d = d if isinstance(d, dict) else {}
    issuer = _str(d.get("issuer"))
    raw_scopes = d.get("scopes")
    toks = raw_scopes.split() if isinstance(raw_scopes, str) else ["openid", "profile", "email"]
    scopes = tuple(dict.fromkeys(["openid"] + [t for t in toks if _SCOPE_RE.match(t)][:20]))
    uc = _str(d.get("username_claim"), "preferred_username", 64)
    gc = _str(d.get("groups_claim"), "", 64)
    from soniqboom.api.shares import _BASE_RE
    base = (share_base or "").strip()
    return OidcConf(
        enabled=_bool(d.get("enabled")),
        label=_str(d.get("label"), "SSO", 40) or "SSO",
        issuer=issuer if _issuer_ok(issuer) else "",
        client_id=_str(d.get("client_id"), "", 256),
        client_secret_enc=_str(d.get("client_secret_enc"), "", 4096),
        scopes=scopes,
        username_claim=uc if _CLAIM_RE.match(uc) else "preferred_username",
        groups_claim=gc if _CLAIM_RE.match(gc) else "",
        admin_group=_str(d.get("admin_group"), "", 128),
        auto_create=_bool(d.get("auto_create")),
        default_role=_role(d.get("default_role")),
        link_by_username=_bool(d.get("link_by_username")),
        link_by_email=_bool(d.get("link_by_email")),
        hide_password=_bool(d.get("hide_password")),
        public_base=base.rstrip("/") if base and _BASE_RE.fullmatch(base) else "",
    )


_conf_lock = threading.Lock()
_conf_cache: tuple = (0.0, None, None)
_CONF_TTL = 2.0


def _load() -> tuple:
    global _conf_cache
    now = time.monotonic()
    at, p, o = _conf_cache
    if p is not None and now - at < _CONF_TTL:
        return p, o
    with _conf_lock:
        d = _read_conf()
        p, o = _proxy_from(d.get("proxy")), _oidc_from(d.get("oidc"), d.get("_share_base_url"))
        _conf_cache = (now, p, o)
    return p, o


def invalidate() -> None:
    global _conf_cache
    _conf_cache = (0.0, None, None)


def proxy_conf() -> ProxyConf:
    return _load()[0]


def oidc_conf() -> OidcConf:
    return _load()[1]


def oidc_state(conf: "OidcConf | None" = None) -> tuple[bool, str | None]:
    """``(available, reason)`` of the OIDC sign-in: None/None when it is off."""
    c = conf or oidc_conf()
    if not c.enabled:
        return False, None
    if not (c.issuer and c.client_id):
        return False, "unavailable"
    if not c.public_base:
        return False, "unavailable"
    from soniqboom.core import netpolicy
    if netpolicy.blocked(c.issuer):
        return False, "offline"
    return True, None


def password_hidden() -> bool:
    """Non-admins sign in only with the provider (admins keep the password —
    the break-glass way in).  Only while OIDC sign-in is available."""
    c = oidc_conf()
    return c.hide_password and oidc_state(c)[0]


# What a Subsonic app / a stream URL is told while ``password_hidden`` (the
# same text for every account name).  Stream URLs take no API key.
APP_PASSWORD_HINT = ("Accounts without admin rights sign in to apps with a Subsonic app "
                     "password or an API key (SoniqBoom: Settings \u203a Account).")
STREAM_PASSWORD_HINT = ("Accounts without admin rights use a Subsonic app password here "
                        "(SoniqBoom: Settings \u203a Account).")


def account_password_refused(user) -> bool:
    """With "Password sign-in for administrators only" in force
    (``password_hidden``), the ACCOUNT password of a non-admin signs in
    nowhere — not the web page, not Subsonic (``p=``, HTTP Basic, or a token
    made from the Subsonic secret while that secret is the login password's
    copy), not a stream URL.  A generated app password and an API key still
    do.  Admins are never affected."""
    return (user is not None and getattr(user, "role", None) != "admin"
            and password_hidden())


def burn_password_check(plain: str) -> None:
    """The time of one scrypt check, against nothing: a refused account
    password answers as slowly as a wrong one (no timing tells which names
    exist).  Blocking — run it off the event loop."""
    from soniqboom.core.users import UserStore, verify_password
    verify_password(plain or "", UserStore._dummy_hash())


def is_app_password(store, user) -> bool:
    """Is ``user``'s Subsonic secret a generated app password (not the seeded
    copy of the login password, and not unknown)?"""
    flag = getattr(store, "subsonic_password_custom", None)
    return bool(user.subsonic_password) and flag is not None and flag(user) is True


# ── Reverse-proxy header ─────────────────────────────────────────────────

def peer_ip(scope):
    """The TCP peer of ``scope`` (a v4-mapped IPv6 address as IPv4), or None
    when it isn't known exactly (``PEER_IS_TCP``) or isn't an IP address."""
    if not PEER_IS_TCP:
        return None
    peer = scope.get(PEER_KEY)
    if not peer:
        return None
    try:
        ip = ipaddress.ip_address(str(peer[0]).split("%", 1)[0])
    except (ValueError, IndexError, TypeError):
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def peer_trusted(scope, conf: ProxyConf) -> bool:
    ip = peer_ip(scope)
    return ip is not None and any(ip.version == n.version and ip in n for n in conf.trusted)


_untrusted_log: dict = {}
_UNTRUSTED_LINES = 20                   # log lines per 10 minutes, all addresses


def note_untrusted(scope, conf: ProxyConf) -> None:
    """A user header from a peer that isn't a trusted proxy: ignored, and
    logged once per address (an IPv6 address per /64) per 10 minutes, at
    most 20 lines per 10 minutes in all."""
    ip = peer_ip(scope)
    if ip is None:
        key = "?"
    elif ip.version == 6:
        key = str(ipaddress.ip_network(f"{ip}/64", strict=False))
    else:
        key = str(ip)
    now = time.monotonic()
    for k in [k for k, t in _untrusted_log.items() if now - t >= 600]:
        _untrusted_log.pop(k, None)
    if key in _untrusted_log or len(_untrusted_log) > _UNTRUSTED_LINES:
        return
    _untrusted_log[key] = now
    if len(_untrusted_log) > _UNTRUSTED_LINES:
        log.warning("Ignored %s headers from more addresses than the log shows: not "
                    "trusted proxies (the next lines in 10 minutes)", conf.user_header)
        return
    why = "" if PEER_IS_TCP else " (the server's peer address isn't exact: run it with the soniqboom command)"
    log.warning("Ignored a %s header from %s: not a trusted proxy%s",
                conf.user_header, key, why)


def header_values(scope, name: str) -> list[bytes]:
    n = name.lower().encode("latin-1")
    return [v for k, v in scope.get("headers") or () if k == n]


def split_groups(values) -> list[str]:
    out = []
    for v in values:
        s = v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
        out += [g.strip() for g in s.split(",") if g.strip()]
    return out[:256]


# ── Sessions an SSO sign-in started (for minting app credentials) ──────────
# A credential that outlives the session (an API key, an app password) needs
# the login password again (``api.users._verify_own_password``).  An account
# made by SSO has no password anyone knows: a sign-in at the provider in the
# last _PROOF_SEC stands in for it.  In memory (lost at a restart: sign in
# again).

_PROOF_SEC = 600.0
_proof: dict[str, tuple[str, float]] = {}


def _thash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def note_sso_session(token: str, user_id: str) -> None:
    now = time.time()
    if len(_proof) > 4096:
        for k in [k for k, (_u, t) in _proof.items() if now - t > _PROOF_SEC]:
            _proof.pop(k, None)
    _proof[_thash(token)] = (user_id, now)


def recent_sso_session(token: "str | None", user_id: str) -> bool:
    if not token:
        return False
    hit = _proof.get(_thash(token))
    return bool(hit and hit[0] == user_id and time.time() - hit[1] <= _PROOF_SEC)


# ── OIDC: pending sign-ins (state) ───────────────────────────────────────

_PENDING_TTL = 600.0
_PENDING_MAX = 2000
_pending: dict[str, dict] = {}
_pending_lock = threading.Lock()


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64u_dec(s: str) -> bytes:
    if not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def pkce_challenge(verifier: str) -> str:
    return _b64u(hashlib.sha256(verifier.encode("ascii")).digest())


_PENDING_PER_CLIENT = 30


def begin_pending(ui: str, client: str = "") -> dict:
    """A new pending sign-in: ``state``, ``nonce``, PKCE ``verifier`` and the
    browser ``binding`` (the cookie value; only its hash is kept).  One
    ``client`` (address) holds at most 30: its own oldest go first, so a
    flood from one address doesn't push out everyone's sign-ins."""
    rec = {"state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
           "verifier": secrets.token_urlsafe(48), "binding": secrets.token_urlsafe(32),
           "ui": ui}
    now = time.monotonic()
    with _pending_lock:
        for k in [k for k, r in _pending.items() if now > r["exp"]]:
            _pending.pop(k, None)
        mine = [k for k, r in _pending.items() if r["client"] == client]
        for k in mine[:max(0, len(mine) - _PENDING_PER_CLIENT + 1)]:
            _pending.pop(k, None)
        while len(_pending) >= _PENDING_MAX:
            _pending.pop(next(iter(_pending)))
        _pending[rec["state"]] = {
            "bind": hashlib.sha256(rec["binding"].encode()).digest(),
            "nonce": rec["nonce"], "verifier": rec["verifier"], "ui": ui,
            "client": client, "exp": now + _PENDING_TTL}
    return rec


def take_pending(state: "str | None", binding: "str | None") -> dict:
    """The pending sign-in ``state`` names — removed whatever the outcome
    (single use).  ``SsoError("state")`` when it is unknown, expired, or was
    started in another browser (``binding`` is the cookie's value)."""
    if not state or not isinstance(state, str) or len(state) > 128:
        raise SsoError("state", "no state")
    with _pending_lock:
        rec = _pending.pop(state, None)
    if rec is None:
        raise SsoError("state", "unknown or used state")
    if time.monotonic() > rec["exp"]:
        raise SsoError("state", "expired state")
    got = hashlib.sha256((binding or "").encode()).digest()
    if not binding or not secrets.compare_digest(got, rec["bind"]):
        raise SsoError("state", "state not bound to this browser")
    return rec


# ── OIDC: provider metadata and keys ─────────────────────────────────────

_disc: dict = {}
_jwks: dict = {}
_DISC_TTL = 3600.0
_JWKS_REFETCH_MIN = 60.0


async def _get_json(method: str, url: str, headers: "dict | None" = None, **kw) -> dict:
    import httpx
    from soniqboom.core import netpolicy
    if netpolicy.blocked(url):
        raise SsoError("offline", f"offline mode: {url}")
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=False,
                                     transport=_transport) as cx:
            async with cx.stream(method, url,
                                 headers={"Accept": "application/json", **(headers or {})},
                                 **kw) as r:
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > _MAX_DOC_BYTES:
                        raise SsoError("provider", f"{url}: answer too large")
                status = r.status_code
    except SsoError:
        raise
    except Exception as exc:                            # noqa: BLE001
        raise SsoError("provider", f"{url}: {exc!r}")
    try:
        doc = json.loads(body)
    except ValueError:
        raise SsoError("provider", f"{url}: HTTP {status}, not JSON")
    if status != 200:
        err = doc.get("error") if isinstance(doc, dict) else None
        raise SsoError("provider", f"{url}: HTTP {status} {str(err)[:80] if err else ''}")
    if not isinstance(doc, dict):
        raise SsoError("provider", f"{url}: not a JSON object")
    return doc


def _endpoint(doc: dict, key: str, issuer: str) -> str:
    v = doc.get(key)
    if not isinstance(v, str) or not _URL_RE.match(v):
        raise SsoError("provider", f"discovery: no valid {key}")
    if issuer.startswith("https://") and not v.startswith("https://"):
        raise SsoError("provider", f"discovery: {key} is not https")
    return v


async def discover(conf: OidcConf, fresh: bool = False) -> dict:
    """The provider's metadata (``/.well-known/openid-configuration``),
    cached an hour per issuer.  Its ``issuer`` must be the configured one (a
    trailing ``/`` aside); ID tokens are then checked against the document's
    exact value."""
    now = time.monotonic()
    hit = _disc.get(conf.issuer)
    if hit and not fresh and now - hit["at"] < _DISC_TTL:
        return hit["doc"]
    failed = _disc_failed.get(conf.issuer)
    if failed and not fresh and now - failed[0] < _DISC_RETRY:
        raise SsoError(failed[1].code, failed[1].detail)   # (no fetch per click)
    try:
        return await _discover(conf, now)
    except SsoError as e:
        _disc_failed[conf.issuer] = (now, e)
        raise


_disc_failed: dict = {}
_DISC_RETRY = 15.0


async def _discover(conf: OidcConf, now: float) -> dict:
    url = conf.issuer.rstrip("/") + "/.well-known/openid-configuration"
    doc = await _get_json("GET", url)
    iss = doc.get("issuer")
    if not isinstance(iss, str) or iss.rstrip("/") != conf.issuer.rstrip("/"):
        raise SsoError("provider", f"discovery issuer {iss!r} is not {conf.issuer!r}")
    meta = {"issuer": iss,
            "authorization_endpoint": _endpoint(doc, "authorization_endpoint", iss),
            "token_endpoint": _endpoint(doc, "token_endpoint", iss),
            "jwks_uri": _endpoint(doc, "jwks_uri", iss),
            "auth_methods": [m for m in doc.get("token_endpoint_auth_methods_supported") or []
                             if isinstance(m, str)],
            "pkce": [m for m in doc.get("code_challenge_methods_supported") or []
                     if isinstance(m, str)]}
    from soniqboom.core import netpolicy
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if netpolicy.blocked(meta[k]):
            raise SsoError("offline", f"offline mode: {meta[k]}")
    _disc[conf.issuer] = {"at": now, "doc": meta}
    _disc_failed.pop(conf.issuer, None)
    return meta


async def _jwks_keys(meta: dict, refetch: bool = False) -> list[dict]:
    """The provider's signing keys, cached an hour; ``refetch`` (an unknown
    ``kid``: a rotated key) reads them again — at most once a minute."""
    uri = meta["jwks_uri"]
    now = time.monotonic()
    hit = _jwks.get(uri)
    if hit and not refetch and now - hit["at"] < _DISC_TTL:
        return hit["keys"]
    if hit and refetch and now - hit.get("refetched", -1e9) < _JWKS_REFETCH_MIN:
        return hit["keys"]
    doc = await _get_json("GET", uri)
    keys = [k for k in doc.get("keys") or [] if isinstance(k, dict)]
    _jwks[uri] = {"at": now, "keys": keys,
                  "refetched": now if refetch else (hit or {}).get("refetched", -1e9)}
    return keys


def forget_provider_cache() -> None:
    _disc.clear()
    _disc_failed.clear()
    _jwks.clear()


# ── OIDC: ID token verification ──────────────────────────────────────────

def _int_from(b64: str) -> int:
    return int.from_bytes(_b64u_dec(b64), "big")


def _public_key(jwk: dict, alg: str):
    """The ``cryptography`` public key of ``jwk`` for ``alg``, or None when
    the key isn't one ``alg`` may use."""
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    if jwk.get("use") not in (None, "sig"):
        return None
    if jwk.get("alg") not in (None, alg):
        return None
    ops = jwk.get("key_ops")
    if ops is not None and (not isinstance(ops, list) or "verify" not in ops):
        return None
    try:
        if alg in ("RS256", "PS256"):
            if jwk.get("kty") != "RSA":
                return None
            n, e = _int_from(jwk["n"]), _int_from(jwk["e"])
            if n.bit_length() < 2048:
                return None
            return rsa.RSAPublicNumbers(e, n).public_key()
        if alg == "ES256":
            if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
                return None
            x, y = _int_from(jwk["x"]), _int_from(jwk["y"])
            return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    except (KeyError, ValueError, TypeError):
        return None
    return None


def _sig_ok(key, alg: str, signing_input: bytes, sig: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    try:
        if alg == "RS256":
            key.verify(sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
        elif alg == "PS256":
            key.verify(sig, signing_input,
                       padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                       hashes.SHA256())
        elif alg == "ES256":
            if len(sig) != 64:
                return False
            der = encode_dss_signature(int.from_bytes(sig[:32], "big"),
                                       int.from_bytes(sig[32:], "big"))
            key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
        else:
            return False
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


class UnknownKid(SsoError):
    def __init__(self, kid):
        super().__init__("token", f"unknown kid {kid!r}")


def parse_jws(token: str) -> tuple[dict, dict, bytes, bytes]:
    if not isinstance(token, str) or len(token) > _MAX_TOKEN_LEN:
        raise SsoError("token", "id_token missing or too long")
    parts = token.split(".")
    if len(parts) != 3:
        raise SsoError("token", "id_token is not a signed JWT")
    try:
        header = json.loads(_b64u_dec(parts[0]))
        claims = json.loads(_b64u_dec(parts[1]))
        sig = _b64u_dec(parts[2])
    except (ValueError, UnicodeDecodeError):
        raise SsoError("token", "id_token is malformed")
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise SsoError("token", "id_token is malformed")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), sig


def verify_signature(token: str, keys: list[dict]) -> dict:
    """The claims of ``token`` when one of ``keys`` signed it with an allowed
    algorithm; ``UnknownKid`` when its ``kid`` is in none of them."""
    header, claims, signing_input, sig = parse_jws(token)
    alg = header.get("alg")
    if alg not in _ALLOWED_ALGS:
        raise SsoError("token", f"id_token alg {alg!r} not allowed")
    if "crit" in header:
        raise SsoError("token", "id_token has critical header parameters")
    kid = header.get("kid")
    cands = [k for k in keys if kid is None or k.get("kid") == kid]
    if kid is not None and not cands:
        raise UnknownKid(kid)
    for jwk in cands:
        pub = _public_key(jwk, alg)
        if pub is not None and _sig_ok(pub, alg, signing_input, sig):
            return claims
    raise SsoError("token", "id_token signature does not verify")


def check_claims(claims: dict, *, issuer: str, client_id: str, nonce: str,
                 now: "float | None" = None) -> dict:
    now = time.time() if now is None else now
    if claims.get("iss") != issuer:
        raise SsoError("token", f"iss {claims.get('iss')!r} is not {issuer!r}")
    aud = claims.get("aud")
    auds = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else None
    if not auds or client_id not in auds:
        raise SsoError("token", "aud does not name this client")
    azp = claims.get("azp")
    if (len(auds) > 1 or azp is not None) and azp != client_id:
        raise SsoError("token", "azp is not this client")

    def _num(k, required):
        v = claims.get(k)
        if v is None and not required:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise SsoError("token", f"{k} missing or not a number")
        return float(v)
    exp, iat, nbf = _num("exp", True), _num("iat", True), _num("nbf", False)
    if exp <= now - CLOCK_SKEW_SEC:
        raise SsoError("token", "id_token expired")
    if iat > now + CLOCK_SKEW_SEC:
        raise SsoError("token", "id_token issued in the future")
    if nbf is not None and nbf > now + CLOCK_SKEW_SEC:
        raise SsoError("token", "id_token not valid yet")
    got = claims.get("nonce")
    if not isinstance(got, str) or not secrets.compare_digest(got.encode(), nonce.encode()):
        raise SsoError("token", "nonce mismatch")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 255:
        raise SsoError("token", "sub missing")
    return claims


async def verify_id_token(token: str, meta: dict, conf: OidcConf, nonce: str) -> dict:
    keys = await _jwks_keys(meta)
    try:
        claims = verify_signature(token, keys)
    except UnknownKid:
        claims = verify_signature(token, await _jwks_keys(meta, refetch=True))
    return check_claims(claims, issuer=meta["issuer"], client_id=conf.client_id, nonce=nonce)


def authorization_url(meta: dict, conf: OidcConf, rec: dict) -> str:
    from urllib.parse import urlencode
    q = {"response_type": "code", "client_id": conf.client_id,
         "redirect_uri": conf.redirect_uri, "scope": " ".join(conf.scopes),
         "state": rec["state"], "nonce": rec["nonce"],
         "code_challenge": pkce_challenge(rec["verifier"]),
         "code_challenge_method": "S256"}
    ep = meta["authorization_endpoint"]
    return ep + ("&" if "?" in ep else "?") + urlencode(q)


async def exchange_code(meta: dict, conf: OidcConf, code: str, verifier: str) -> str:
    """The ID token for ``code`` (token endpoint, PKCE verifier, the client
    secret as HTTP Basic unless the provider only takes it in the body)."""
    from urllib.parse import quote
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise SsoError("provider", "no code")
    form = {"grant_type": "authorization_code", "code": code,
            "redirect_uri": conf.redirect_uri, "code_verifier": verifier}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    secret = conf.client_secret()
    methods = meta.get("auth_methods") or []
    if secret and (not methods or "client_secret_basic" in methods):
        cred = f"{quote(conf.client_id, safe='')}:{quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
    else:
        form["client_id"] = conf.client_id
        if secret:
            form["client_secret"] = secret
    doc = await _get_json("POST", meta["token_endpoint"], data=form, headers=headers)
    tok = doc.get("id_token")
    if not isinstance(tok, str):
        raise SsoError("token", "no id_token in the token answer")
    return tok


# ── Identity → account ───────────────────────────────────────────────────

@dataclass
class Identity:
    method: str                        # "proxy" | "oidc"
    username: str                      # the name to match / create with
    groups: "list[str] | None" = None  # None: the provider says nothing about groups
    iss: str = ""
    sub: str = ""
    email: str = ""
    email_verified: bool = False
    link_username: bool = False        # may a first link go by user name
    fallback_name: str = ""            # a name to create with (OIDC: from the email)
    extra: dict = field(default_factory=dict)


def sanitize_username(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._\-]", "_", (name or "").strip())[:64]
    return s if len(s) >= 2 else ""


def oidc_identity(claims: dict, conf: OidcConf) -> Identity:
    raw = claims.get(conf.username_claim)
    name = raw.strip() if isinstance(raw, str) else ""
    email = claims.get("email") if isinstance(claims.get("email"), str) else ""
    groups = None
    if conf.groups_claim:
        g = claims.get(conf.groups_claim)
        if isinstance(g, list):
            groups = [str(x) for x in g if isinstance(x, (str, int))][:256]
        elif isinstance(g, str):
            groups = split_groups([g])
    return Identity(method="oidc", username=name, groups=groups,
                    iss=str(claims.get("iss")), sub=claims["sub"], email=email.strip(),
                    email_verified=claims.get("email_verified") is True,
                    link_username=conf.link_by_username,
                    fallback_name="" if name else sanitize_username(email.split("@", 1)[0]))
