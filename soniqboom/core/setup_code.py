# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The one-time setup code of a first run: "Create the first administrator"
in the browser (``POST /api/auth/setup``, ``api/users.py``).

While no enabled admin account exists (and the user store is not in recovery),
the server makes a random code at start (``issue``) and writes it to the
server log at WARNING — and to stderr when that is not the log file already
(``docker logs``).  Whoever can read the server's log can create the first
admin in the browser with it; nobody else can.  The code:

* is 12 characters from the RFC 4648 base32 alphabet (60 bits from
  ``secrets``), shown as ``XXXX-XXXX-XXXX``; dashes, spaces and case are
  ignored when it is typed in;
* lives in this process's memory only — never in a file the server writes on
  purpose other than its log, never in ``/api/auth/status`` or any answer;
* is logged with its setup link(s) on the same line (``setup_url``:
  ``http://localhost:<port>/#setup=CODE``, and the Public address's when one
  is set): the page fills the code in from the fragment, which no browser
  sends to a server;
* is compared in constant time (``secrets.compare_digest``);
* is spent by the admin it creates (``consume``), and dropped for good once
  an admin made any other way is seen (``discard`` — from every
  ``/api/auth/status`` answer, ``soniqboom-setadm``'s reload, the
  restored-accounts check and the endpoint itself: ``api.users.
  _browser_setup_open``), so it never comes back to life when that admin is
  later disabled;
* expires ``_LIFETIME_SEC`` (24 h, wall clock — the time a computer sleeps
  counts) after it was made — a restart makes a new one;
* is guarded against guessing without ever being replaced (a replacement a
  stranger could force would void the code the owner read from the log):
  every wrong code is answered after ``WRONG_CODE_DELAY_SEC`` (waited outside
  the endpoint's lock, so it never holds up the owner), 60 bits are out of
  reach anyway, and ``_PER_CLIENT_FAILS`` wrong codes per client address (an
  IPv6 client by its /48, ``api.users._setup_client_key``) in ``_WINDOW_SEC``
  give 429 until the oldest one ages out — loose, because behind a proxy that
  isn't in
  ``FORWARDED_ALLOW_IPS`` every visitor has the proxy's address, the owner
  too;
* is written to an owner-only log: making it, the log folder and the log
  files lose their group/other permissions (``_restrict_log_files``), and the
  data folder too on a first run (no users.json yet).

Not thread-safe by itself: everything calls it on the event loop (the
endpoint under its ``asyncio.Lock``) or from the lifespan.
"""
from __future__ import annotations

import collections
import logging
import os
import secrets
import sys
import time

log = logging.getLogger(__name__)

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"      # RFC 4648 base32
_LENGTH = 12                                        # 60 bits
_PER_CLIENT_FAILS = 50
_WINDOW_SEC = 15 * 60.0
_LIFETIME_SEC = 24 * 3600.0
# Seconds before a wrong code is answered (``api/users.first_admin_setup``),
# waited outside the setup lock: the caller who guessed waits, nobody else.
WRONG_CODE_DELAY_SEC = 0.5

# The 401 every /api call but the first-run page's gets while no enabled
# administrator exists (``main._api_auth_refused``, ``api.admin._require_token``).
NOT_SET_UP = ("SoniqBoom isn't set up yet: create the first administrator "
              "(open SoniqBoom in a browser and enter the setup code from the "
              "server log, or run soniqboom-setadm --setup-admin on the server).")

_code: "str | None" = None          # normalized (no dashes), or None: no setup by code
_issued_at = 0.0                    # time.time() when _code was made (wall clock:
                                    # monotonic stands still while the machine sleeps)
_global_fails = 0
_fails: "dict[str, collections.deque[float]]" = {}
_FAILS_MAX_CLIENTS = 10_000


def _fmt(code: str) -> str:
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def normalize(text: "str | None") -> str:
    """What was typed, as the code is kept: upper case, without dashes and
    white space; at most 64 characters are looked at."""
    s = (text or "")[:64]
    return "".join(c for c in s.upper() if not c.isspace() and c != "-")


def active() -> bool:
    """A setup code exists and has not expired (browser setup is possible).
    An expired code is dropped here."""
    if _code is not None and time.time() - _issued_at >= _LIFETIME_SEC:
        discard("it is more than 24 hours old (restart SoniqBoom for a new one)")
    return _code is not None


def expired() -> bool:
    """The last code was dropped for its age (not spent, not superseded by an
    admin)."""
    return _expired


_expired = False


def setup_url(code: str, base: str) -> str:
    """The setup link: ``base`` (no trailing slash) with the code in the
    fragment — the page fills it in (``auth.js``), and a fragment is never
    sent to a server, so no proxy logs it."""
    return f"{base.rstrip('/')}/#setup={code}"


def issue(accounts_exist: bool = False, data_dir=None,
          base_url: "str | None" = None, public_url: "str | None" = None) -> str:
    """Make the code, log it, return it formatted.  ``accounts_exist``:
    accounts exist but no enabled admin among them (said in the log line).
    ``data_dir``: the data folder, made owner-only when it holds no
    users.json yet (a first run).  ``base_url`` (``http://localhost:<port>``)
    and ``public_url`` (the Public address, when one is set): the setup links
    the line names — on the same line, so ``grep "First-run setup code"``
    shows them."""
    global _code, _issued_at, _global_fails, _expired
    _restrict_log_files(data_dir)
    _code = "".join(secrets.choice(_ALPHABET) for _ in range(_LENGTH))
    _issued_at = time.time()
    _global_fails = 0
    _expired = False
    shown = _fmt(_code)
    lead = ("No user account is an enabled administrator. " if accounts_exist else "")
    links = []
    for b in (base_url, public_url):
        if b and setup_url(shown, b) not in links:
            links.append(setup_url(shown, b))
    if links:
        # (the server's own port: a host that maps another port to it — Docker's
        # ``ports: "8090:8080"`` — reaches it at that port instead)
        mapped = ("; where another host port maps to it, as with Docker, use that port"
                  if base_url and links[0] == setup_url(shown, base_url) else "")
        how = (f"to create the first administrator, open {links[0]} (it fills the code in"
               + mapped
               + (f"; from another device: {links[1]}" if len(links) > 1 else "")
               + ") or enter the code in SoniqBoom in a browser.")
    else:
        how = "open SoniqBoom in a browser and enter it to create the first administrator."
    msg = (f"{lead}First-run setup code: {shown} — {how} Do not share this code: "
           f"whoever has it can create that administrator. Valid for 24 hours or "
           f"until an administrator exists.")
    log.warning("%s", msg)
    _echo_stderr(msg)
    return shown


def at_start(store, base_url: "str | None" = None, public_url: "str | None" = None) -> bool:
    """At the server's start, once the user store is loaded: a code when no
    enabled admin exists and the store is not in recovery (then users.json is
    restored, or an admin made on the server), else none.  True when a code
    was issued.  ``base_url`` / ``public_url``: as ``issue``."""
    if store.has_any_admin() or getattr(store, "recovery_required", False):
        discard()
        return False
    data_dir = getattr(store, "_path", None)
    issue(accounts_exist=bool(store.has_any()),
          data_dir=data_dir.parent if data_dir is not None else None,
          base_url=base_url, public_url=public_url)
    return True


def _owner_only(p) -> None:
    """Drop the group/other permission bits of ``p`` (never adds any)."""
    try:
        mode = os.stat(p).st_mode & 0o7777
        if mode & 0o077:
            os.chmod(p, mode & ~0o077)
    except OSError as e:
        log.debug("couldn't restrict %s: %s", p, e)


def _restrict_log_files(data_dir=None) -> None:
    """Before the code is logged: the log files the root logger writes (and
    their rotated copies), their folder, and — on a first run, no users.json
    yet — the data folder lose their group/other permissions, so only the
    server's own user can read the code.  Never adds a permission; a later
    rotation's new file holds no code (the code is logged only here)."""
    seen = set()
    for h in logging.getLogger().handlers:
        name = getattr(h, "baseFilename", None)
        if not name or name in seen:
            continue
        seen.add(name)
        if not os.path.isfile(name):           # a log sent to /dev/null: never /dev itself
            continue
        folder = os.path.dirname(name)
        _owner_only(folder)
        base = os.path.basename(name)
        try:
            for entry in os.scandir(folder):
                if entry.name == base or entry.name.startswith(base + "."):
                    _owner_only(entry.path)
        except OSError:
            pass
    if data_dir is not None and not os.path.exists(os.path.join(data_dir, "users.json")):
        _owner_only(data_dir)


def _echo_stderr(msg: str) -> None:
    """The code on stderr too when the log's records don't reach it: a
    container's stderr is what ``docker logs`` shows, and the log file stays
    inside the container's data volume.  Not when stderr is a terminal (the
    console log handler prints the record already) nor when stderr is the log
    file itself (``run.sh`` appends stderr to soniqboom.log)."""
    err = sys.stderr
    try:
        if err is None or getattr(err, "isatty", lambda: False)():
            return
        fd = err.fileno()
        st = os.fstat(fd)
        for h in logging.getLogger().handlers:
            name = getattr(h, "baseFilename", None)
            if name:
                try:
                    lst = os.stat(name)
                except OSError:
                    continue
                if (lst.st_dev, lst.st_ino) == (st.st_dev, st.st_ino):
                    return
    except (OSError, ValueError, AttributeError):
        pass                    # (no real fd — a test's capture: print anyway)
    try:
        print(f"\n  {msg}\n", file=err, flush=True)
    except (OSError, ValueError):
        pass


def discard(why: str = "") -> None:
    """No setup by code any more (an admin exists, the store is in recovery,
    the code expired)."""
    global _code, _expired
    if _code is not None:
        _code = None
        _expired = why.startswith("it is more than 24 hours old")
        if why:
            log.info("The first-run setup code is no longer valid: %s", why)


def consume() -> None:
    """The code created the first admin: spent."""
    global _code
    _code = None
    _fails.clear()


def retry_after(client: str) -> float:
    """Seconds until ``client`` may try a code again (0: now)."""
    q = _fails.get(client)
    if not q:
        return 0.0
    now = time.monotonic()
    while q and now - q[0] >= _WINDOW_SEC:
        q.popleft()
    if not q:
        _fails.pop(client, None)
        return 0.0
    if len(q) < _PER_CLIENT_FAILS:
        return 0.0
    return max(1.0, _WINDOW_SEC - (now - q[0]))


def matches(candidate: "str | None") -> bool:
    """``candidate`` (as typed) is the current code — constant time."""
    code = _code
    if code is None:
        return False
    got = normalize(candidate).encode("utf-8", "replace")
    return secrets.compare_digest(got, code.encode("ascii"))


def note_failure(client: str) -> None:
    """A wrong code from ``client``: counted per client and in all (the code
    itself never changes).  Logged at WARNING for a client's first and
    limit-reaching wrong code and at 1, 10, 100, … in all — a flood of
    wrong codes doesn't flood the log."""
    global _global_fails
    if len(_fails) >= _FAILS_MAX_CLIENTS and client not in _fails:
        # (bounded: the clients first recorded go first)
        for k in list(_fails)[: _FAILS_MAX_CLIENTS // 10]:
            _fails.pop(k, None)
    q = _fails.setdefault(client, collections.deque())
    q.append(time.monotonic())
    while len(q) > _PER_CLIENT_FAILS:
        q.popleft()
    _global_fails += 1
    n = _global_fails
    if len(q) == 1 or len(q) == _PER_CLIENT_FAILS or (n >= 1 and 10 ** len(str(n)) // 10 == n):
        log.warning("Wrong first-run setup code from %s (%d from it in %d minutes, "
                    "%d in all)", client, len(q), int(_WINDOW_SEC // 60), n)


def _reset_for_tests() -> None:
    global _code, _global_fails, _issued_at, _expired
    _code = None
    _issued_at = 0.0
    _global_fails = 0
    _expired = False
    _fails.clear()
