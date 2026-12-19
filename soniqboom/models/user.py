# SPDX-FileCopyrightText: 2026 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""User account model.

A SoniqBoom user is identified by ``id`` (UUID) and addressed by ``username``.
Three roles gate what they can do:

* ``admin``    — full access; manages users, settings, library config.
* ``edit``     — can play, rate, build playlists, edit track metadata.
                  Cannot manage users or change global settings.
* ``readonly`` — can play, rate (each account's ratings are its own), and
                  build *personal* playlists; cannot edit metadata or
                  settings.

Password storage uses stdlib ``hashlib.scrypt`` (memory-hard, NIST-recommended).
The stored hash string is self-describing: ``scrypt$N$r$p$<salt_hex>$<key_hex>``.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Literal


Role = Literal["admin", "edit", "readonly"]
ROLES: tuple[Role, ...] = ("admin", "edit", "readonly")


@dataclass
class User:
    id: str
    username: str
    password_hash: str
    role: Role
    created_at: float
    enabled: bool = True
    display_name: str | None = None
    last_login_at: float | None = None
    # Which music folders, shares and online collections the account sees
    # (core/access.py): None = everything (the default, also for an account a
    # proxy / OIDC sign-in makes); ``{"roots": [path hash…], "collections":
    # [key…]}`` = only those.  Admins always see everything.  Absent in older
    # records: None.
    library_access: dict | None = None
    # Per-user scrobble tokens (filled when the user enables scrobbling
    # under Settings › Account in the UI).  Kept here so they migrate
    # with the user record on backup/restore.
    listenbrainz_token: str | None = None
    lastfm_session_key: str | None = None
    # Subsonic token secret.  Token auth (``?u&s&t``) needs the server to
    # compute ``md5(secret + salt)``, so it must be recoverable as plaintext in
    # memory; on disk it is encrypted (``enc:v2:``, key ``<data>/secret.key`` —
    # see core/users.py).  Three states:
    #   None — never set: seeded with the login password at creation or at
    #          the next browser sign-in;
    #   ""   — explicitly removed: token sign-in is off, never re-seeded;
    #   text — the secret: a copy of the login password, or a generated app
    #          password (whether it is custom lives in UserStore._ss_custom,
    #          persisted as ``subsonic_password_custom``).
    subsonic_password: str | None = None
    # Created by self-registration (``POST /api/auth/register``) rather than
    # by an admin: a restored backup's data kept aside for a user name never
    # attaches to such an account (``user_data.claim_pending``) — anyone may
    # register any free name.  Absent in older records: False.
    self_registered: bool = False
    # Single sign-on (core/sso.py) — optional, absent in older records (None).
    # ``auth_source``: None for a password account (made by an administrator,
    # the CLI or self-registration); "oidc" / "proxy" for one created at its
    # first sign-in through that method (its password is a random one nobody
    # knows until an administrator sets one).  ``email``: what an OIDC
    # sign-in with a verified email may link by (Settings → Users → Sign-in).
    # ``oidc_iss`` + ``oidc_sub``: the OIDC identity the account is linked to.
    auth_source: str | None = None
    email: str | None = None
    oidc_iss: str | None = None
    oidc_sub: str | None = None
    # A password someone knows: set by ``UserStore.set_password`` (an
    # administrator setting it, the account changing it, ``soniqboom-setadm``)
    # and by a sign-in with the account password.  For an account single
    # sign-on created (``auth_source``) it says whether Settings › Account
    # offers a password change — which still asks for the current password.
    # Absent in older records: False.
    local_password: bool = False

    def to_public(self) -> dict:
        """Fields safe to return over the API (no password hash)."""
        d = asdict(self)
        d.pop("password_hash", None)
        # Tokens are sensitive — only return whether they're set, not the value.
        d["listenbrainz_token"] = bool(d.get("listenbrainz_token"))
        d["lastfm_session_key"] = bool(d.get("lastfm_session_key"))
        # Don't leak the Subsonic plaintext password over the API — just
        # whether one is configured.  The user can rotate it via
        # ``PUT /api/me/subsonic-password`` if they forget it.
        d["subsonic_password"] = bool(d.pop("subsonic_password", None))
        return d

    def to_storage(self) -> dict:
        """Fields persisted to users.json on disk."""
        return asdict(self)

    @classmethod
    def from_storage(cls, d: dict) -> "User":
        # Tolerate older records that pre-date some fields.
        return cls(
            id=d["id"],
            username=d["username"],
            password_hash=d["password_hash"],
            role=d.get("role", "readonly"),
            created_at=float(d.get("created_at", 0.0)),
            enabled=bool(d.get("enabled", True)),
            display_name=d.get("display_name"),
            last_login_at=d.get("last_login_at"),
            library_access=_library_access(d.get("library_access")),
            listenbrainz_token=d.get("listenbrainz_token"),
            lastfm_session_key=d.get("lastfm_session_key"),
            subsonic_password=d.get("subsonic_password"),
            self_registered=d.get("self_registered") is True,
            auth_source=_opt_str(d.get("auth_source")),
            email=_opt_str(d.get("email")),
            oidc_iss=_opt_str(d.get("oidc_iss")),
            oidc_sub=_opt_str(d.get("oidc_sub")),
            local_password=d.get("local_password") is True,
        )


def _opt_str(v) -> str | None:
    return v if isinstance(v, str) and v else None


def _library_access(raw) -> dict | None:
    from soniqboom.core.access import from_storage
    return from_storage(raw)
