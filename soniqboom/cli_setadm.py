# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``soniqboom-setadm`` — create or promote an admin user from the CLI.

Designed to be safe to run on the same machine without an HTTP request,
which is intentionally the only way to bootstrap the very first admin on
a fresh install (registration via the UI is locked until at least one
admin exists, so an unauthenticated visitor can't make themselves one).

Usage::

    soniqboom-setadm -user alice -passwd 's3cret-9-things'
    soniqboom-setadm -user alice -passwd s3cret -role edit
    soniqboom-setadm -user alice -passwd s3cret -disable

If the user exists, the password and role are updated in place.  If not,
a new user is created with the requested role (defaulting to ``admin``).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from soniqboom.config import get_data_dir
from soniqboom.core.users import (
    UserStore,
    validate_password,
    validate_username,
)
from soniqboom.models.user import ROLES


# Single-dash long-option style (-user, -passwd, ...) is intentional — the
# spec asked for it.  Argparse, however, treats a single-dash multi-char token
# as a long option *with prefix matching*, and that matching is NOT disabled
# by ``allow_abbrev=False`` (a long-standing CPython quirk).  Without the
# guard below, ``-p secret`` would silently bind to ``-passwd``, which is the
# kind of surprise that produces "I disabled the account but it set the
# password instead" bug reports.
_VALID_FLAGS = frozenset({
    "-user", "--user",
    "-passwd", "--passwd",
    "-role", "--role",
    "-display-name", "--display-name",
    "-disable", "--disable",
    "-enable", "--enable",
    "-h", "--help",
})


def _reject_prefix_matches(argv: list[str]) -> None:
    """Abort if any ``-flag`` token isn't an exact match for a defined flag.

    Runs before argparse so a prefix like ``-p`` can't silently bind to
    ``-passwd``.  Bare values (no leading dash) and ``--`` separators pass
    through untouched."""
    for tok in argv:
        if tok == "--" or not tok.startswith("-") or tok == "-":
            continue
        # Strip ``-flag=value`` form for the membership test.
        head = tok.split("=", 1)[0]
        if head not in _VALID_FLAGS:
            print(
                f"error: unknown flag {head!r}.  Valid flags: "
                "-user, -passwd, -role, -display-name, -disable, -enable.",
                file=sys.stderr,
            )
            print(
                "hint: argparse won't reject prefixes like '-p' for '-passwd' "
                "on its own — spell the flag in full.",
                file=sys.stderr,
            )
            raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="soniqboom-setadm",
        description=(
            "Create or modify a SoniqBoom user.  Run on the server host. "
            "The first run on a fresh install bootstraps the admin account; "
            "subsequent runs can update password, role, or enabled state. "
            "\n\nExamples:"
            "\n  soniqboom-setadm -user alice -passwd 'changeme123'"
            "\n  soniqboom-setadm -user alice -passwd 'newer-pw-9' -role admin"
            "\n  soniqboom-setadm -user bob -disable"
        ),
        # Disable prefix-matching for double-dash flags; single-dash prefix
        # matching is handled out-of-band by ``_reject_prefix_matches``
        # (allow_abbrev does not cover that case).
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Single-dash style preserved (the user explicitly asked for
    # `setAdm -user <username> -passwd <password>`).  Double-dash variants
    # are accepted as aliases for users who muscle-memory GNU conventions.
    p.add_argument("-user",   "--user",   required=True, dest="user",
                   help="Username (2-64 chars, letters/digits/._-).")
    p.add_argument("-passwd", "--passwd", dest="passwd",
                   help="Password.  Omit to keep the existing "
                        "password on an existing user.")
    p.add_argument("-role",   "--role",   dest="role", choices=ROLES, default=None,
                   help="Role to assign.  Defaults to 'admin' for new users; "
                        "leaves the existing role untouched on an update.")
    p.add_argument("-display-name", "--display-name", dest="display_name", default=None,
                   help="Optional display name shown in the UI.")
    p.add_argument("-disable", "--disable", dest="disable", action="store_true",
                   help="Disable the account.  Existing sessions are revoked; "
                        "the user can't sign in until re-enabled.")
    p.add_argument("-enable",  "--enable",  dest="enable",  action="store_true",
                   help="Re-enable a previously disabled account.")
    return p


def _note_recovery(store: UserStore, data_dir: Path) -> None:
    """Explain the recovery state (``UserStore.recovery_required``): the
    server's sign-in is locked until users.json is restored or an account is
    created here — which starts a new account list."""
    if not getattr(store, "recovery_required", False):
        return
    print(
        f"\nNo user account could be read from {data_dir / 'users.json'} (or its "
        "backup); an unreadable copy is kept beside it (users.json*.corrupt-*).\n"
        "The server keeps sign-in locked until users.json is restored or an admin "
        "account is created with this command (which starts a new account list).\n",
        file=sys.stderr,
    )


def _ensure_admin_interactive(verbose: bool = False) -> int:
    """First-run bootstrap: if no admin account exists yet, prompt for a
    username + password (hidden via getpass) and create one.

    No-op (exit 0) when an admin already exists, or when stdin/stdout isn't a
    TTY — so a backgrounded or CI start never hangs waiting on input.  Always
    returns 0: a failed bootstrap must never block the server from starting.

    Two entry points:
      * ``--ensure-admin`` (``verbose=False``) — the *silent* auto-bootstrap
        used by ``run.sh`` / ``install.sh``: once an admin exists it prints
        nothing, so it never nags on every start.
      * ``--setup-admin``  (``verbose=True``)  — the *explicit* entry used by
        ``setup-admin.sh``: when an admin already exists it PRINTS what's there
        and how to add / reset one, so the operator never sees a silent
        "nothing happened".
    """
    import getpass

    data_dir = get_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        store = UserStore(data_dir)
    except (OSError, RuntimeError) as e:
        print(f"setadm: couldn't open user store at {data_dir}: {e}", file=sys.stderr)
        return 0

    _note_recovery(store, data_dir)
    if store.has_any_admin():
        if verbose:
            admins = [u.username for u in store.list_users()
                      if u.role == "admin" and u.enabled]
            print("")
            print(f"  An admin account already exists: {', '.join(admins) or '(unnamed)'}")
            print("  The web UI is unlocked — sign in with it.")
            print("")
            print("  To add another admin or reset a password, run:")
            print("    bash setup-admin.sh -user <name> -passwd '<password>' -role admin")
            print(f"  (user store: {data_dir / 'users.json'})")
            print("")
        return 0   # already bootstrapped — nothing to do

    recovery = getattr(store, "recovery_required", False)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            ("Sign-in stays locked and this start is non-interactive.\n" if recovery else
             "SoniqBoom has no admin account yet and this start is "
             "non-interactive.\n")
            + "Create one with:  soniqboom-setadm -user <name> -passwd <password>",
            file=sys.stderr,
        )
        return 0

    print("")
    print("  ──────────────────────────────────────────────────────")
    if recovery:
        print("  Create a SoniqBoom admin account (or press Ctrl+C and")
        print("  restore users.json from a backup instead)")
    else:
        print("  First-run setup — create the SoniqBoom admin account")
    print("  ──────────────────────────────────────────────────────")
    if not recovery:
        print("  Web-UI registration stays locked until one admin exists,")
        print("  so let's create it now.")
    print("")
    try:
        while True:
            username = input("  Admin username: ").strip()
            try:
                validate_username(username)
                break
            except ValueError as e:
                print(f"    {e}")
        while True:
            pw1 = getpass.getpass("  Admin password: ")
            try:
                validate_password(pw1)
            except ValueError as e:
                print(f"    {e}")
                continue
            if getpass.getpass("  Confirm password: ") != pw1:
                print("    Passwords don't match — try again.")
                continue
            break
    except (EOFError, KeyboardInterrupt):
        print("\n  Setup cancelled — no admin created.  The server will start,")
        print("  but the web UI stays locked until you run soniqboom-setadm.")
        return 0

    try:
        user = store.create(username=username, password=pw1, role="admin")
    except (ValueError, OSError) as e:
        print(f"  setadm: couldn't create admin: {e}", file=sys.stderr)
        return 0

    print("")
    print(f"  ✓ Admin '{user.username}' created — sign in with it once the")
    print("    server is ready.")
    print("")
    if verbose:
        # setup-admin.sh may run while the server is up; run.sh's silent
        # --ensure-admin runs before it starts, so there's nobody to tell.
        _notify_server_reload(data_dir)
    return 0


def _pid_alive(pid: int) -> bool:
    """Whether process *pid* exists.  On Windows ``os.kill(pid, 0)`` is no
    probe (signal 0 is ``CTRL_C_EVENT`` there — it would interrupt the
    server), so there we assume alive and let the HTTP probe + data-dir check
    decide."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True        # exists, owned by another user
    except OSError:
        return False
    return True


def _loopback_host(bind_host: str) -> str | None:
    """The loopback address that reaches a server bound to *bind_host*, or
    None when it is bound to a non-loopback interface (loopback can't reach
    it, and ``/api/auth/reload`` only accepts loopback callers).  A hostname
    is resolved the way uvicorn binds it (first IPv4 address)."""
    import ipaddress
    import socket
    h = (bind_host or "").strip().strip("[]").lower()
    if h in ("", "0.0.0.0"):
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        try:       # "localhost", or Debian's "127.0.1.1 <hostname>"
            first = socket.getaddrinfo(h, None, socket.AF_INET, socket.SOCK_STREAM)[0]
            ip = ipaddress.ip_address(first[4][0])
        except (OSError, IndexError, ValueError):
            return None
    if ip.is_unspecified:
        return "::1"       # "::" — the IPv6 wildcard
    if ip.is_loopback:
        return str(ip)
    return None


def _same_dir(a: str, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


# What a server's reload token looks like (``secrets.token_urlsafe``).  Checked
# before it goes into a header: a mangled file must not crash setadm after the
# account was already written.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")


def _read_status(data_dir: Path) -> dict | None:
    """The server record in ``<data_dir>/startup-status.json``, or None when
    there is none usable: no file, unparseable, or written by a server that
    records no port / pid / data dir / reload token (a version before this).
    Raises PermissionError when the file exists but this user can't read it."""
    import json
    try:
        text = (data_dir / "startup-status.json").read_text(encoding="utf-8")
    except PermissionError:
        raise
    except OSError:
        return None
    try:
        status = json.loads(text)
    except ValueError:
        return None
    if not isinstance(status, dict):
        return None
    port, pid = status.get("port"), status.get("pid")
    if isinstance(port, bool) or isinstance(pid, bool):
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    token = status.get("reload_token")
    if not (0 < port < 65536 and isinstance(pid, int) and pid > 0
            and isinstance(status.get("data_dir"), str)
            and isinstance(token, str) and _TOKEN_RE.fullmatch(token)):
        return None
    status["port"] = port
    return status


# How long to wait for a server that is still starting (its HTTP port opens
# only once startup finishes — a big library takes a while), how long one
# reload may take, and how much of its answer to read.
_READY_WAIT_S = 60.0
_TIMEOUT_S = 5.0
_MAX_ANSWER = 64 * 1024
# A port that keeps refusing may belong to a server that is restarting (in a
# container the new run can even get the same pid): this long for its new
# status file to appear before giving up.
_RESTART_GRACE_S = 10.0


def _notify_server_reload(data_dir: Path) -> None:
    """Best-effort: ask the server that serves *data_dir* to re-read
    ``users.json`` so a just-created or -updated account takes effect
    immediately — no restart.

    The server records its pid, bind address, port, data dir and a per-run
    reload token in ``<data_dir>/startup-status.json`` at startup; that file —
    not this process's own ``settings.port`` — says where to knock.  The token
    goes along, and a server refuses a token that isn't its own without
    reloading anything, so a throw-away instance (another ``SONIQBOOM_DATA_DIR``),
    a copied data dir or a stale status file never reloads some other server.
    A server that is still starting is waited for (up to ``_READY_WAIT_S``);
    one that restarted meanwhile (new token) is knocked again.  "Live now" is
    printed only when the server reloaded users.json and reported this same
    data dir; every other outcome says why it wasn't.

    ``/api/auth/reload`` takes these calls from loopback only; inside a Docker
    container that is the server in the same container, which is why
    ``docker compose exec … soniqboom-setadm`` needs no restart.
    """
    try:
        _notify(data_dir)
    except KeyboardInterrupt:
        print("\nStopped — users.json is written; if the server doesn't show the "
              "change, restart it.")


def _reload_outcome(raw: bytes, data_dir: Path, port) -> str:
    """What to print for a 200 answer ``raw`` of ``POST /api/auth/reload``:
    "live now" only when it is a SoniqBoom status naming this ``data_dir``
    (the server shows ``data_dir`` to the reload token's caller)."""
    import json
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        body = None
    served = body.get("data_dir") if isinstance(body, dict) else None
    if not isinstance(served, str):
        return (f"Whatever answered on port {port} isn't a SoniqBoom server — "
                "restart the server to apply the change.")
    if not _same_dir(served, data_dir):
        return (f"The server on port {port} serves {served}, not {data_dir} — "
                "restart the server to apply the change.")
    return (f"Notified the running server (port {port}) — the change is live now "
            "(no restart needed).")


def _notify(data_dir: Path) -> None:
    import http.client
    import json
    import time
    import urllib.error
    import urllib.request
    from soniqboom.core.startup_status import RELOAD_TOKEN_HEADER

    def _no_server(why: str = "") -> None:
        print(f"No running server found for {data_dir}{why} — a server starting "
              "now picks the change up by itself; one that is already running "
              "needs a restart to apply it.")

    def _not_live(why: str) -> None:
        print(f"{why} — restart the server to apply the change.")

    def _restarted(token: str) -> bool:
        """The status file now names a newer run of this data dir's server."""
        try:
            fresh = _read_status(data_dir)
        except PermissionError:
            return False
        return (fresh is not None and fresh["reload_token"] != token
                and _same_dir(fresh["data_dir"], data_dir))

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None          # a redirect is an answer, not a place to go

    # Never through an HTTP(S)_PROXY from the environment: the proxy would
    # relay the request from elsewhere, and the server refuses relayed reloads.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    for _round in range(3):      # a restart mid-way → find the new run, knock again
        # ── Find this data dir's running server, waiting while it starts ──
        deadline = None
        while True:
            try:
                status = _read_status(data_dir)
            except PermissionError as e:
                print(f"Can't read {data_dir / 'startup-status.json'} ({e.strerror}) "
                      "— run soniqboom-setadm as the server's OS user.  users.json "
                      "is written; restart the server to apply the change.")
                return
            if status is None:
                _no_server()
                return
            if not _same_dir(status["data_dir"], data_dir):
                # A copied data dir: the file is the original's server's.
                _no_server(f" (its startup-status.json is the server's for "
                           f"{status['data_dir']})")
                return
            if status["pid"] == os.getpid() or not _pid_alive(status["pid"]):
                _no_server()
                return
            if status.get("ready"):
                break
            if deadline is None:
                print(f"Waiting for the server for {data_dir} to finish starting…",
                      flush=True)
                deadline = time.monotonic() + _READY_WAIT_S
            elif time.monotonic() >= deadline:
                print(f"The server for {data_dir} is still starting after "
                      f"{_READY_WAIT_S:.0f} s — if it loaded its accounts before this "
                      "change, restart it once it is up to apply the change.")
                return
            time.sleep(0.5)

        # ── Knock ──
        port, token = status["port"], status["reload_token"]
        target = _loopback_host(status.get("host") or "")
        if target is None:
            _not_live(f"The server for {data_dir} listens only on "
                      f"{status.get('host')}:{port}, not on loopback, so it couldn't "
                      "be notified")
            return
        url_host = f"[{target}]" if ":" in target else target
        req = urllib.request.Request(
            f"http://{url_host}:{port}/api/auth/reload", data=b"", method="POST",
            headers={RELOAD_TOKEN_HEADER: token})
        raw = None
        # Retry a refused connection briefly — the server marks itself ready a
        # beat before uvicorn opens the port.
        for attempt in range(5):
            try:
                with opener.open(req, timeout=_TIMEOUT_S) as resp:  # nosec B310 - loopback URL
                    raw = resp.read(_MAX_ANSWER)
                break
            except urllib.error.HTTPError as e:
                code = e.code
                try:
                    detail = json.loads(e.read(4096)).get("detail")
                except Exception:
                    detail = None
                e.close()
                if code == 409 and _restarted(token):
                    break                    # → next round with the new run
                if code == 409:
                    _no_server(f" (the server on port {port} serves another data "
                               "dir — the status file is stale)")
                elif code == 500:
                    print(f"The server for {data_dir} failed to reload users.json "
                          f"(HTTP 500: {detail or e.reason}) — the change is NOT live.  "
                          "See the server log.  If it moved users.json aside "
                          "(users.json.corrupt-*), restore that file and fix its "
                          "owner/permissions first, then run soniqboom-setadm again "
                          "as the server's OS user.")
                else:
                    _not_live(f"The server on port {port} refused the reload "
                              f"(HTTP {code})")
                return
            except urllib.error.URLError as e:
                if not isinstance(e.reason, ConnectionRefusedError):
                    _not_live(f"Couldn't connect to port {port} ({e.reason})")
                    return
                if attempt < 4:
                    time.sleep(0.4)
            except TimeoutError:
                # It may have received the request — don't send it again.
                print(f"The server on port {port} didn't answer within "
                      f"{_TIMEOUT_S:.0f} s — the change may or may not be live; "
                      "restart the server to be sure.")
                return
            except (OSError, http.client.HTTPException) as e:
                _not_live(f"Whatever answered on port {port} isn't a SoniqBoom "
                          f"server ({type(e).__name__})")
                return
        else:
            give_up = time.monotonic() + _RESTART_GRACE_S
            while not _restarted(token) and time.monotonic() < give_up:
                time.sleep(0.5)
            if _restarted(token):
                continue                     # it went down and came back
            _not_live(f"The server for {data_dir} isn't answering on port {port}")
            return
        if raw is None:
            continue                         # 409 from a restarted server
        print(_reload_outcome(raw, data_dir, port))
        return
    _not_live(f"The server for {data_dir} kept restarting while it was notified")


def main(argv: list[str] | None = None) -> int:
    raw = argv if argv is not None else sys.argv[1:]
    # First-run bootstrap mode (used by run.sh): create an admin interactively
    # when none exists.  Handled before the parser because the normal path
    # requires -user, whereas this mode takes no other flags.
    if "--ensure-admin" in raw or "-ensure-admin" in raw:
        return _ensure_admin_interactive(verbose=False)
    # ``--setup-admin`` is the explicit, *verbose* variant used by
    # setup-admin.sh: same prompt when no admin exists, but it reports the
    # existing admin (instead of a silent no-op) when one already does.
    if "--setup-admin" in raw or "-setup-admin" in raw:
        return _ensure_admin_interactive(verbose=True)
    _reject_prefix_matches(raw)
    args = _build_parser().parse_args(raw)

    if args.disable and args.enable:
        print("error: -disable and -enable are mutually exclusive", file=sys.stderr)
        return 2

    try:
        validate_username(args.user)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    data_dir = get_data_dir()
    # Surface a friendly error if the data dir is unwriteable instead of a
    # Python traceback — the most common failure mode here is "you ran the
    # CLI as a different user than the server" or "data dir on a read-only
    # mount".  Probe both readability and writeability up front.
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / f".cli-probe-{os.getpid()}"
        probe.write_text("x")
        probe.unlink()
    except (OSError, PermissionError) as e:
        print(
            f"error: data dir {data_dir} is not writable ({e.__class__.__name__}: {e}).",
            file=sys.stderr,
        )
        print(
            "hint: run the CLI as the same OS user as the server, or set "
            "SONIQBOOM_DATA_DIR to a writable folder.",
            file=sys.stderr,
        )
        return 3

    try:
        store = UserStore(data_dir)
    except (OSError, RuntimeError) as e:
        print(f"error: couldn't open user store at {data_dir}: {e}", file=sys.stderr)
        return 3
    _note_recovery(store, data_dir)
    existing = store.get_by_username(args.user)

    # ── Create flow ──────────────────────────────────────────────────────
    if existing is None:
        if not args.passwd:
            print(
                f"error: user '{args.user}' does not exist — supply -passwd "
                "to create it.",
                file=sys.stderr,
            )
            return 2
        try:
            validate_password(args.passwd)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        role = args.role or "admin"
        try:
            user = store.create(
                username=args.user,
                password=args.passwd,
                role=role,
                display_name=args.display_name,
            )
            if args.disable:
                store.update(user.id, enabled=False)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        except OSError as e:
            print(
                f"error: couldn't write {data_dir / 'users.json'} ({e.__class__.__name__}: {e}).",
                file=sys.stderr,
            )
            return 3
        print(
            f"Created user '{user.username}' (role={user.role}, "
            f"enabled={user.enabled}, id={user.id}).",
        )
        _notify_server_reload(data_dir)
        return 0

    # ── Update flow ──────────────────────────────────────────────────────
    changes: list[str] = []
    try:
        if args.passwd:
            try:
                validate_password(args.passwd)
            except ValueError as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
            store.set_password(existing.id, args.passwd)
            changes.append("password")
        update_kwargs: dict = {}
        if args.role:
            update_kwargs["role"] = args.role
            changes.append(f"role={args.role}")
        if args.display_name is not None:
            update_kwargs["display_name"] = args.display_name
            changes.append("display_name")
        if args.disable:
            update_kwargs["enabled"] = False
            changes.append("disabled")
        if args.enable:
            update_kwargs["enabled"] = True
            changes.append("enabled")
        if update_kwargs:
            store.update(existing.id, **update_kwargs)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(
            f"error: couldn't write {data_dir / 'users.json'} ({e.__class__.__name__}: {e}).",
            file=sys.stderr,
        )
        return 3

    if not changes:
        # Hint when nothing happened — common cause: operator forgot
        # -passwd / -role and expected something to change.
        print(
            f"user '{existing.username}' unchanged "
            f"(role={existing.role}, enabled={existing.enabled}). "
            "Use -passwd to reset the password, -role to change the role, "
            "or -disable/-enable to gate sign-in.",
        )
    else:
        print(
            f"Updated user '{existing.username}': {', '.join(changes)}.",
        )
        _notify_server_reload(data_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
