# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-account library access: which music folders, network shares and
online collections an account sees (Settings → Users → Library access).

**The rule.**  An account's user record carries ``library_access``:

* ``None`` (every account until an admin restricts it, and every new one —
  also one made by a proxy / OIDC sign-in) — the whole library;
* ``{"roots": [<path hash>…], "collections": [<collection key>…]}`` — an
  allowlist: only the scan roots named by their ``path_hash`` (the store's
  ``scan_root_hash``) and the online collections named by their key
  (``catalogue.key_of``: "modland", "hvsc", …).  A root added later is not
  in it until an admin ticks it.

Admins always see everything (``for_user`` → None).

**Nested roots.**  Granting a root grants every track whose path lies under
it — also the tracks an inner registered root owns (the scanner's owner rule
tags each track with the innermost root holding it).  So granting ``/M``
alone shows ``/M/Box/CD2``'s tracks too; granting only ``/M/Box/CD2`` shows
just the tracks under that folder (those still tagged with ``/M`` before a
scan handed them over included).  "Under" is the scanner's test: the path is
the root, or starts with ``<root>/`` or ``<root>:/`` (a share's or a
collection's ``<root>:/<rel>`` track paths).  Roots being removed
(``core/removals``) stay hidden from everyone, as before.

**Enforcement.**  The request's account is bound to a context variable
(``bind`` / ``bound``) where it signs in — the ``/api`` request gate, the
stream handlers' own sign-in, Subsonic's ``_require_user``, the WebSocket
handlers, a public share (its creator's access), a cast link (its minting
account's).  Readers ask ``current()``:

* by id — ``data.get_track`` / ``data.get_tracks_batch`` answer None for a
  track the account can't see, so every endpoint that resolves its track
  there answers exactly as for a track that doesn't exist;
* lists, counts, searches, aggregates — ``availability.hidden`` (the id set
  every list leaves out) includes ``hidden_ids``, and the cache keys built
  from ``availability.hide_token`` / ``swap_token`` / ``token`` carry
  ``LibraryAccess.token``;
* the rest (folder trees, playlists, Subsonic, shares, multi-room, cast,
  WebSocket events) call ``allows_id`` / ``allows_track`` / ``allows_path``
  themselves.

**Cost.**  ``current()`` is one context-variable read; None (an account
that sees everything) is the fast path everywhere — no per-row work, no
extra set.  For a restricted account ``allows_track`` is a set lookup on the
row's root hash (a path test only for a root holding a granted inner root);
``hidden_ids`` is built once per change of the library or the roots
(O(library) set arithmetic, ~10–30 ms at 270k tracks) and shared by every
account with the same allowlist.

**Contract for other features (``for_user``).**  ``for_user(user)`` → None
when the account sees everything, else a ``LibraryAccess`` whose
``allows_id(tid)`` / ``allows_track(row)`` say whether one track is visible
and whose ``hidden_ids()`` is the frozen id set to leave out of a list (the
same object until it changes — memos may key on its identity).  To run code
on behalf of an account outside a request (a channel's own task), wrap it in
``with access.bound(access.for_user(owner)):``.

**Background work: whose view does it run with?**  The binding is a context
variable, and Python copies the context into new work: ``asyncio.create_task``
/ ``ensure_future``, ``asyncio.to_thread``, ``loop.call_later`` /
``call_soon`` / ``call_soon_threadsafe`` and ``Future.add_done_callback`` all
run their callable with the context of the code that *scheduled* it — the
request's, account binding included.  (``loop.run_in_executor`` doesn't copy
it: an executor job runs unrestricted.)  So a job a restricted account's
request happens to start sees that account's library unless it says
otherwise.  Two kinds of job:

* **per-account** — work done *for* the requesting account and answered to
  it alone (an export, a cast session, a Subsonic prewarm of the next song,
  later a channel's task): keep the inherited binding — or bind the owner's
  explicitly with ``bound(for_user(owner))`` when it outlives the request.
* **library-wide** — work whose result is shared or decides something for
  everyone: caches and memos, aggregates and indexes, duplicate grouping and
  primaries, scans and "not in the library → remove / re-ingest / mark"
  decisions, enrichment, renders and conversions, art, loudness, catalogue
  merges, store writes, and every broadcast whose payload is computed once
  for all sockets.  It must never run with one account's view: decorate the
  job's function with ``@access.library_wide`` (a sync or async def — the
  whole call runs unrestricted, wherever it is scheduled from) or wrap the
  deciding block in ``with access.unrestricted():``.  Either costs one
  context-variable set and reset per call.

A library-wide job may still be *triggered* by a restricted request with
input the request chose (ids it queued, a folder it asked to refresh): filter
that input with the request's binding BEFORE handing it over
(``filter_ids``, ``visible_track``), then let the job run unrestricted.  A
broadcast to the library WebSockets (``api/library._broadcast``) re-shapes
each frame per recipient; what the job computes once must be the
whole-library value."""
from __future__ import annotations

import collections
import contextlib
import functools
import hashlib
import inspect
import re
import threading
from contextvars import ContextVar
from typing import Any, Iterable

FIELD = "library_access"
MAX_ITEMS = 1024
_HASH_RE = re.compile(r"^[0-9a-f]{16}$")
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")

_current: ContextVar["LibraryAccess | None"] = ContextVar("soniqboom_library_access",
                                                          default=None)


# ── The stored field ─────────────────────────────────────────────────────────

def normalize_spec(raw: Any) -> "dict | None":
    """An admin's ``library_access`` value as stored: None (everything) or
    ``{"roots": [sorted path hashes], "collections": [sorted keys]}``.
    ``{"all": true}`` is None too.  Raises ValueError on anything else."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("library_access must be null or an object.")
    extra = set(raw) - {"all", "roots", "collections"}
    if extra:
        raise ValueError(f"Unknown library_access field: {sorted(extra)[0]}")
    if raw.get("all") is True:
        return None
    if "all" in raw and raw.get("all") not in (False, None):
        raise ValueError("library_access.all must be true or false.")
    out: dict[str, list[str]] = {}
    for name, rx in (("roots", _HASH_RE), ("collections", _KEY_RE)):
        vals = raw.get(name) or []
        if not isinstance(vals, list) or len(vals) > MAX_ITEMS:
            raise ValueError(f"library_access.{name} must be a list (at most {MAX_ITEMS}).")
        seen: set[str] = set()
        for v in vals:
            if not isinstance(v, str) or not rx.match(v.strip().lower()):
                raise ValueError(f"Invalid library_access.{name} entry: {v!r}")
            seen.add(v.strip().lower())
        out[name] = sorted(seen)
    return out


def from_storage(raw: Any) -> "dict | None":
    """The stored value read back: a valid spec as it is; anything broken
    (hand-edited, truncated) fails CLOSED — an allowlist of nothing."""
    if raw is None:
        return None
    try:
        return normalize_spec(raw)
    except ValueError:
        return {"roots": [], "collections": []}


# ── Paths ───────────────────────────────────────────────────────────────────

def path_hash(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:16]


def under(path: str, root: str) -> bool:
    """``path`` (a track or folder path) lies at or under scan root ``root``:
    the root itself, ``<root>/…`` or — a share's or a collection's root
    (``scheme://…``) — ``<root>:/…`` (their track paths).  A root spelled
    with a trailing slash (``ftp://host/``) counts with and without it.  (A
    local folder named ``Jazz:`` beside a root ``Jazz`` is not under it.)"""
    if not isinstance(path, str) or not isinstance(root, str) or not root:
        return False
    r = root.rstrip("/")
    if path == r or path == root:
        return True
    if path.startswith(r + "/"):
        return True
    return "://" in root and (path.startswith(r + ":/") or path.startswith(root + ":/"))


_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def is_plain(path) -> bool:
    """``path`` names a file the plain way — no ``.`` / ``..`` / empty segment
    (a scheme's ``//`` aside), no trailing ``/`` — before any ``::`` archive
    member: a path an account sends (an on-demand play from the folder tree)
    is tested against its granted roots as a string, so ``<granted>/../x``
    must not pass."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    outer = path.split("::", 1)[0]
    m = _SCHEME_RE.match(outer)
    rest = outer[m.end():] if m else outer
    if not m:
        if not rest.startswith("/"):
            return False
        rest = rest[1:]
    return all(seg not in ("", ".", "..") for seg in rest.split("/"))


class _Resolved:
    """An allowlist applied to the roots registered right now."""

    __slots__ = ("sig", "fast", "granted", "covered", "partial", "roots")

    def __init__(self, sig, granted, covered, partial, roots, fast=None) -> None:
        self.sig = sig
        self.fast = fast                                 # (store, root paths, catalogue generation)
        self.granted: tuple[str, ...] = granted          # granted root paths
        self.covered: frozenset = covered                # hashes of roots fully visible
        self.partial: dict[str, tuple[str, ...]] = partial  # hash → granted paths inside
        self.roots: tuple[tuple[str, str], ...] = roots  # (path, hash) of covered roots


def _registry(store) -> tuple[tuple, list[tuple[str, str]], dict[str, str]]:
    """``(signature, [(root path, hash)], {collection root (no slash): key})``
    of the roots registered now — stored state only, O(number of roots)."""
    from soniqboom.core import catalogue
    sds = getattr(store, "_scan_dirs", None) or {}
    rows: list[tuple[str, str]] = []
    for p, sd in list(sds.items()):
        if not isinstance(p, str) or not p:
            continue
        h = (sd.get("path_hash") if isinstance(sd, dict) else None) or path_hash(p)
        rows.append((p, h))
    cats = {c["root"].rstrip("/"): c["key"] for c in catalogue.roots()}
    sig = (tuple(rows), catalogue.generation())
    return sig, rows, cats


class LibraryAccess:
    """One allowlist (shared by every account that has the same one — see
    ``for_user``).  Thread-safe; the sets it hands out are frozen and stay the
    same objects until they change."""

    def __init__(self, roots: Iterable[str], collections: Iterable[str]) -> None:
        self.roots = frozenset(roots)
        self.collections = frozenset(collections)
        self.key = "r:" + ",".join(sorted(self.roots)) + "|c:" + ",".join(sorted(self.collections))
        self._kh = hashlib.sha256(self.key.encode()).hexdigest()[:10]
        self._lock = threading.RLock()
        self._res: _Resolved | None = None
        self._vis: tuple | None = None        # (key, visible frozenset)
        self._hid: tuple | None = None        # (key, hidden frozenset)
        self._ver = 0                         # moves when the visible set changes
        self._unions: dict[int, tuple] = {}

    @property
    def key_hash(self) -> str:
        """A short name of this allowlist (not of its version): a cache key
        part for what is kept per allowlist."""
        return self._kh

    def __repr__(self) -> str:                 # (no paths)
        return f"<LibraryAccess {len(self.roots)} roots, {len(self.collections)} collections>"

    # ── Resolution ───────────────────────────────────────────────────────
    def resolved(self, store=None) -> _Resolved:
        store = _store(store)
        # (the registered root paths and the catalogue's generation decide
        # the registry — a path's hash is a function of the path: checked
        # without building it, as this runs for every row a list filters)
        fast = (id(store), _retry(lambda: tuple(getattr(store, "_scan_dirs", None) or ())),
                _catalogue().generation())
        res = self._res
        if res is not None and res.fast == fast:
            return res
        sig, rows, cats = _registry(store)
        if res is not None and res.sig == sig:
            res.fast = fast
            return res
        granted: list[str] = []
        for p, h in rows:
            key = cats.get(p.rstrip("/"))
            if h in self.roots or (key is not None and key in self.collections):
                granted.append(p)
        covered: set[str] = set()
        partial: dict[str, list[str]] = {}
        vis_roots: list[tuple[str, str]] = []
        for p, h in rows:
            if any(under(p, g) for g in granted):
                covered.add(h)
                vis_roots.append((p, h))
            else:
                inside = [g for g in granted if under(g, p) and g.rstrip("/") != p.rstrip("/")]
                if inside:
                    partial[h] = inside
        res = _Resolved(sig, tuple(granted), frozenset(covered),
                        {h: tuple(v) for h, v in partial.items()}, tuple(vis_roots), fast)
        self._res = res
        return res

    # ── One track / path / root ──────────────────────────────────────────
    def allows_track(self, t, store=None) -> bool:
        """Whether the account sees track ``t`` (a store row: needs
        ``scan_root_hash``, and ``path`` for a root with a granted root
        inside it)."""
        if not t:
            return False
        try:
            h = t.get("scan_root_hash")
            res = self.resolved(store)
            if h in res.covered:
                return True
            inside = res.partial.get(h)
            if inside:
                p = t.get("path") or ""
                return any(under(p, g) for g in inside)
        except AttributeError:
            return False
        return False

    def allows_id(self, tid, store=None) -> bool:
        store = _store(store)
        if not isinstance(tid, str):
            return False
        return self.allows_track(store._tracks.get(tid), store)

    def allows_path(self, path, store=None) -> bool:
        """A folder or track path under a granted root."""
        if not isinstance(path, str) or not path:
            return False
        return any(under(path, g) for g in self.resolved(store).granted)

    def overlaps(self, path, store=None, below: bool = True) -> bool:
        """A folder / root path that holds something the account sees: under
        a granted root, or (``below``) a folder with a granted root inside it
        (an outer root's scan walking toward a granted inner root)."""
        if not isinstance(path, str) or not path:
            return False
        granted = self.resolved(store).granted
        if any(under(path, g) for g in granted):
            return True
        return below and any(under(g, path) for g in granted)

    def allows_root(self, root_or_hash, store=None) -> bool:
        """A registered root (its path or path hash) the account sees whole."""
        res = self.resolved(store)
        if root_or_hash in res.covered:
            return True
        return any(p == root_or_hash or p.rstrip("/") == str(root_or_hash).rstrip("/")
                   for p, _h in res.roots)

    def visible_roots(self, store=None) -> tuple[tuple[str, str], ...]:
        """``((path, hash), …)`` of the registered roots shown whole."""
        return self.resolved(store).roots

    def granted_paths(self, store=None) -> tuple[str, ...]:
        return self.resolved(store).granted

    # ── Id sets ──────────────────────────────────────────────────────────
    def _set_key(self, store, res: _Resolved) -> tuple:
        rev = getattr(store, "_root_rev", None) or {}
        hs = sorted(res.covered | set(res.partial))
        return (id(store), res.sig, getattr(store, "_catalog_seq", None),
                id(getattr(store, "_tag_scan_root_hash", None)),
                tuple(rev.get(h, 0) for h in hs))

    def visible_ids(self, store=None) -> frozenset:
        """Every id the account sees (the same object until it changes)."""
        store = _store(store)
        res = self.resolved(store)
        key = self._set_key(store, res)
        hit = self._vis
        if hit is not None and hit[0] == key:
            return hit[1]
        with self._lock:
            hit = self._vis
            if hit is not None and hit[0] == key:
                return hit[1]
            vis = _retry(lambda: self._build_visible(store, res))
            if hit is None or hit[1] != vis:
                self._ver += 1
            else:
                vis = hit[1]                    # (same content: keep the identity)
            self._vis = (key, vis)
            return vis

    def _build_visible(self, store, res: _Resolved) -> frozenset:
        idx = getattr(store, "_tag_scan_root_hash", None) or {}
        parts = [s for h in res.covered if (s := idx.get(h))]
        picks: set[str] = set()
        if res.partial:
            tracks = store._tracks
            for h, inside in res.partial.items():
                for tid in list(idx.get(h) or ()):
                    t = tracks.get(tid)
                    p = t.get("path") if t else None
                    if p and any(under(p, g) for g in inside):
                        picks.add(tid)
        if picks:
            parts.append(picks)
        if not parts:
            return frozenset()
        if len(parts) == 1:
            return frozenset(parts[0])
        return frozenset().union(*parts)

    def hidden_ids(self, store=None) -> frozenset:
        """Every id in the library the account doesn't see — what a list
        leaves out (the same object until it changes)."""
        store = _store(store)
        vis = self.visible_ids(store)
        key = (id(vis), getattr(store, "_catalog_seq", None), len(store._tracks))
        hit = self._hid
        if hit is not None and hit[0] == key:
            return hit[1]
        with self._lock:
            hit = self._hid
            if hit is not None and hit[0] == key:
                return hit[1]
            hid = _retry(lambda: frozenset(store._tracks.keys() - vis))
            if hit is not None and hit[1] == hid:
                hid = hit[1]
            self._hid = (key, hid)
            self._unions.clear()
            return hid

    def union(self, base, store=None) -> frozenset:
        """``base`` (another hidden set, maybe None) ∪ ``hidden_ids`` — the
        same object while both stay the same."""
        hid = self.hidden_ids(store)
        if not base:
            return hid
        if not hid:
            return base
        k = id(base)
        hit = self._unions.get(k)
        if hit is not None and hit[0] is base and hit[1] is hid:
            return hit[2]
        both = frozenset(base | hid)
        if len(self._unions) > 8:
            self._unions.clear()
        self._unions[k] = (base, hid, both)
        return both

    def token(self, store=None) -> str:
        """Part of every cache key / ETag of what this account is shown: the
        allowlist and the version of its visible set."""
        store = _store(store)
        self.visible_ids(store)
        return f"a{self._kh}.{self._ver}"


def _retry(fn, tries: int = 4):
    """``fn()`` again when a worker thread met a dict changing under it."""
    for i in range(tries):
        try:
            return fn()
        except RuntimeError:
            if i == tries - 1:
                raise
    return fn()


def _store(store=None):
    if store is not None:
        return store
    from soniqboom.core.store import get_store
    return get_store()


def _catalogue():
    global _catalogue_mod
    if _catalogue_mod is None:
        from soniqboom.core import catalogue
        _catalogue_mod = catalogue
    return _catalogue_mod


_catalogue_mod = None


# ── Accounts ─────────────────────────────────────────────────────────────────

_instances: "collections.OrderedDict[str, LibraryAccess]" = collections.OrderedDict()
_instances_lock = threading.Lock()
_INSTANCES_MAX = 32


def _instance(spec: dict) -> LibraryAccess:
    roots = spec.get("roots") or ()
    cols = spec.get("collections") or ()
    key = "r:" + ",".join(sorted(roots)) + "|c:" + ",".join(sorted(cols))
    with _instances_lock:
        acc = _instances.get(key)
        if acc is None:
            acc = LibraryAccess(roots, cols)
            _instances[key] = acc
            while len(_instances) > _INSTANCES_MAX:
                _instances.popitem(last=False)
        else:
            _instances.move_to_end(key)
        return acc


def nothing() -> LibraryAccess:
    """An allowlist of nothing — for an account that can't be looked up
    (fail closed)."""
    return _instance({"roots": [], "collections": []})


def spec_of(user) -> "dict | None":
    """The account's stored allowlist (None: everything)."""
    return getattr(user, FIELD, None)


def for_user(user) -> "LibraryAccess | None":
    """THE visible-sources filter of account ``user``: None when it sees the
    whole library (no account — anonymous DLNA, first-run setup —, an admin,
    or no allowlist), else its ``LibraryAccess``.  Read from the live user
    record on every call, so an admin's change applies to the next request
    of every session, API key and Subsonic login of that account."""
    if user is None or getattr(user, "role", None) == "admin":
        return None
    spec = getattr(user, FIELD, None)
    if spec is None:
        return None
    if not isinstance(spec, dict):
        spec = {"roots": [], "collections": []}
    return _instance(spec)


# ── The request's account ────────────────────────────────────────────────────

def current() -> "LibraryAccess | None":
    """The access of the account the running request (or task) acts for;
    None: everything."""
    return _current.get()


def bind(acc: "LibraryAccess | None"):
    """Make ``acc`` the current access; returns the token for ``reset``."""
    return _current.set(acc)


def bind_user(user):
    return _current.set(for_user(user))


def reset(token) -> None:
    try:
        _current.reset(token)
    except ValueError:                     # (another context: leave it)
        pass


@contextlib.contextmanager
def bound(acc: "LibraryAccess | None"):
    tok = _current.set(acc)
    try:
        yield acc
    finally:
        reset(tok)


def unrestricted():
    """``with access.unrestricted():`` — the block runs with the whole
    library, whoever's request (or task, or timer) it runs in; the binding
    is restored on exit.  For a library-wide decision inside per-account
    code (see "Background work" above)."""
    return bound(None)


def library_wide(fn):
    """Decorator for a library-wide job (see "Background work" above): every
    call of ``fn`` — a plain or an ``async`` function — runs unrestricted,
    however it was scheduled (a task, a thread, a timer started from a
    restricted account's request).  The caller's own binding is untouched:
    an awaited coroutine's set/reset happens in the caller's context and is
    undone before it returns."""
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def run_async(*a, **kw):
            with bound(None):
                return await fn(*a, **kw)
        run_async.library_wide = True
        return run_async

    @functools.wraps(fn)
    def run(*a, **kw):
        with bound(None):
            return fn(*a, **kw)
    run.library_wide = True
    return run


# ── Helpers for the current account (None: everything) ─────────────────────

def allows_id(tid, store=None) -> bool:
    acc = _current.get()
    return acc is None or acc.allows_id(tid, store)


def allows_track(t, store=None) -> bool:
    acc = _current.get()
    return acc is None or acc.allows_track(t, store)


def allows_path(path, store=None) -> bool:
    acc = _current.get()
    return acc is None or acc.allows_path(path, store)


def allows_root(root_or_hash, store=None) -> bool:
    acc = _current.get()
    return acc is None or acc.allows_root(root_or_hash, store)


def hidden(store=None) -> "frozenset | None":
    """The ids the current account doesn't see (None: everything visible)."""
    acc = _current.get()
    return None if acc is None else acc.hidden_ids(store)


def filter_ids(ids, store=None) -> list:
    """``ids`` without the ones the current account can't see (order kept)."""
    acc = _current.get()
    if acc is None:
        return ids if isinstance(ids, list) else list(ids)
    store = _store(store)
    return [i for i in ids if acc.allows_id(i, store)]


def filter_rows(rows, store=None) -> list:
    """Track rows (dicts with ``id``) the current account can see.  A row is
    judged by the store's own record of its id, never by fields a caller
    built."""
    acc = _current.get()
    if acc is None:
        return rows if isinstance(rows, list) else list(rows)
    store = _store(store)
    tracks = store._tracks
    return [r for r in rows if isinstance(r, dict)
            and acc.allows_track(tracks.get(r.get("id")), store)]


def token(store=None) -> "str | None":
    acc = _current.get()
    return None if acc is None else acc.token(store)


def filter_queue(q, store=None):
    """A saved play queue (``subsonic_state.play_queue``: ``{ids, current,
    current_index, position, …}``) without the songs the current account
    doesn't see; the index and position follow the current song, which —
    when it is hidden — becomes the next song it sees (position 0), else the
    queue is empty (``{}``).  ``q`` itself for an account that sees all."""
    acc = _current.get()
    if acc is None or not isinstance(q, dict) or not isinstance(q.get("ids"), list):
        return q
    store = _store(store)
    ids = q["ids"]
    idx = q.get("current_index")
    keep: list = []
    new_idx = None
    hidden_cur = False
    for k, i in enumerate(ids):
        ok = isinstance(i, str) and acc.allows_id(i.split("~", 1)[0], store)
        if ok:
            if k == idx or (hidden_cur and new_idx is None):
                new_idx = len(keep)
            keep.append(i)
        elif k == idx:
            hidden_cur = True
    if not keep:
        return {}
    if new_idx is None:
        new_idx = 0
        hidden_cur = True
    out = {**q, "ids": keep, "current_index": new_idx, "current": keep[new_idx]}
    if hidden_cur:
        out["position"] = 0
    return out


def label_sources(store=None) -> list[dict]:
    """What an admin can grant: ``[{id, kind, label, path, collection?}]`` —
    one row per registered scan root (``kind`` folder / share / collection;
    a collection's ``id`` is ``c:<key>``, a root's its path hash), roots
    being removed left out, sorted collections last, then by label."""
    store = _store(store)
    from soniqboom.core import catalogue, removals
    from soniqboom.core.filesource import _sanitise_url_for_log, is_remote_path
    gone = set(removals.registry(store))
    try:
        from soniqboom.config import settings
        aliases = dict(getattr(settings, "folder_aliases", None) or {})
    except Exception:                                   # noqa: BLE001
        aliases = {}
    out = []
    for d in store.list_scan_dirs():
        p = d.get("path") or ""
        if not p or p in gone:
            continue
        key = d.get("catalogue") or catalogue.key_of(p)
        if key:
            out.append({"id": f"c:{key}", "kind": "collection", "collection": key,
                        "label": d.get("label") or catalogue.label_of(p) or key, "path": p,
                        "tracks": d.get("track_count", 0)})
        else:
            remote = is_remote_path(p)
            # (a share's address may carry ``user:pass@``: never shown)
            shown = _sanitise_url_for_log(p) if remote else p
            out.append({"id": d.get("path_hash") or path_hash(p),
                        "kind": "share" if remote else "folder",
                        "label": aliases.get(p) or d.get("alias") or shown, "path": shown,
                        "tracks": d.get("track_count", 0)})
    out.sort(key=lambda r: (r["kind"] == "collection", str(r["label"]).lower()))
    return out
