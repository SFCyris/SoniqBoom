# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The first administrator from the environment: a container or an app store
(Umbrel) sets it up without a terminal and without the setup code.

``SONIQBOOM_ADMIN_USER`` names the account; its password comes from the file
``SONIQBOOM_ADMIN_PASSWORD_FILE`` names (a Docker secret — it wins when both
are set, with a warning) or from ``SONIQBOOM_ADMIN_PASSWORD``.  At the start
(``main``'s lifespan, right before ``setup_code.at_start``):

* only while no enabled administrator exists and the user store is not in
  recovery is the account made (``UserStore.create_first_admin``, which judges
  that again under the users.json lock, so two starts at once make one);
* once an administrator exists the variables are ignored — one info line says
  so; a password is never reset from here (as ``soniqboom-setadm``);
* anything wrong (half the pair, an unreadable file, a password the rules
  refuse, a taken name) is logged as one line with the reason, and the setup
  code is issued as without the variables;
* no log line holds the password or the value of
  ``SONIQBOOM_ADMIN_PASSWORD_FILE`` (a password put there by mistake): the
  lines name the variables only;
* an account made with a password that is not strong (``users.
  is_strong_password``) while "Require strong passwords" is off is made, with
  a warning;
* ``SONIQBOOM_ADMIN_PASSWORD`` is removed from this process's environment
  when this runs, so a program the server starts after that doesn't inherit
  it.  One started earlier in the start-up still has it, and the operating
  system keeps the environment the process started with (on Linux,
  ``/proc/<pid>/environ``): a Docker secret (the file) keeps the password out
  of the environment altogether.

The file's content is the password with its trailing line break(s) dropped.
"""
from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping

log = logging.getLogger(__name__)

ENV_USER = "SONIQBOOM_ADMIN_USER"
ENV_PASSWORD = "SONIQBOOM_ADMIN_PASSWORD"
ENV_PASSWORD_FILE = "SONIQBOOM_ADMIN_PASSWORD_FILE"

# (a password longer than the store's limit is refused by validate_password:
# a file is read only that far)
_READ_MAX = 4096


def _read_password_file(name: str) -> str:
    with open(name, "r", encoding="utf-8") as f:
        return f.read(_READ_MAX + 1).rstrip("\r\n")


def ensure_from_env(user_store, environ=None) -> "str | None":
    """Create the first administrator from ``SONIQBOOM_ADMIN_*`` in
    ``environ`` (default ``os.environ``) when none exists.  Returns the new
    account's name, or None (nothing set, an administrator exists, or the
    account could not be made — the reason is in the log)."""
    from soniqboom.core.users import FirstAdminExists
    env = os.environ if environ is None else environ
    user = (env.get(ENV_USER) or "").strip()
    pw_file = (env.get(ENV_PASSWORD_FILE) or "").strip()
    plain = env.get(ENV_PASSWORD)
    # (read once: not left for the programs the server starts)
    if plain is not None and isinstance(env, MutableMapping):
        env.pop(ENV_PASSWORD, None)
    if not user and not pw_file and not plain:
        return None
    if user_store.has_any_admin():
        log.info("SONIQBOOM_ADMIN_* ignored: an administrator exists "
                 "(the variables only create the first one; they never change a password)")
        return None
    if getattr(user_store, "recovery_required", False):
        log.warning("SONIQBOOM_ADMIN_* not used: the user accounts file could not be read "
                    "— restore users.json or create an administrator on the server")
        return None
    if not user:
        log.warning("SONIQBOOM_ADMIN_* not used: %s is not set (a password alone names "
                    "no account) — the setup code is issued instead", ENV_USER)
        return None
    if pw_file:
        if plain:
            log.warning("Both %s and %s are set: the password is read from the file",
                        ENV_PASSWORD_FILE, ENV_PASSWORD)
        try:
            password = _read_password_file(pw_file)
        except (OSError, UnicodeDecodeError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
            # (never the variable's value: a password set there by mistake)
            log.warning("SONIQBOOM_ADMIN_* not used: the file %s names could not be read: %s "
                        "— the setup code is issued instead", ENV_PASSWORD_FILE, reason)
            return None
    elif plain:
        password = plain
    else:
        log.warning("SONIQBOOM_ADMIN_* not used: %s is set but neither %s nor %s "
                    "— the setup code is issued instead", ENV_USER, ENV_PASSWORD_FILE,
                    ENV_PASSWORD)
        return None
    accounts_before = user_store.count() if hasattr(user_store, "count") else 0
    try:
        created = user_store.create_first_admin(user, password)
    except FirstAdminExists:
        log.info("SONIQBOOM_ADMIN_* ignored: an administrator exists")
        return None
    except ValueError as exc:
        # (the store's own texts: the rule broken, never the password)
        log.warning("SONIQBOOM_ADMIN_* not used for '%s': %s — the setup code is issued "
                    "instead", user, exc)
        return None
    except OSError as exc:
        log.warning("SONIQBOOM_ADMIN_* not used for '%s': users.json could not be written "
                    "(%s) — the setup code is issued instead", user, type(exc).__name__)
        return None
    from soniqboom.core.users import STRONG_PASSWORD_MIN_LEN, is_strong_password
    if not is_strong_password(password):
        # (the rule it misses, never the password)
        log.warning("Administrator '%s' from %s has a password that is not strong "
                    "(at least %d characters with upper and lower case, a digit and a "
                    "symbol) — change it in Settings → Account", created.username,
                    ENV_USER, STRONG_PASSWORD_MIN_LEN)
    if accounts_before:
        # (as the setup code's: accounts existed, none an enabled administrator)
        log.warning("Administrator '%s' created from %s while no administrator was "
                    "enabled — a recovery setup; %d account(s) existed",
                    created.username, ENV_USER, accounts_before)
    else:
        log.warning("First administrator '%s' created from %s", created.username, ENV_USER)
    return created.username
