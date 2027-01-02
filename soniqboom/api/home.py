# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Home page's data and the account's page preferences.

Endpoints
─────────
    GET /home[?scope=mine|online|all][&date=MM-DD][&n=12]
        Every row of the Home page in one reply (``core/home.py`` builds
        them): ``{v, scope, scopes, day, added_week, plays, warming, rows,
        empty, notices}``.  ``scope`` omitted: the account's saved
        ``home_scope``, else ``mine`` when it sees own music, else ``all``
        (an account that sees only one kind of source always gets ``all``).
        ``date``: the listener's month-day (Rediscover's "On this day").
        ``n``: cards per shelf, 6–24; a shelf ``n`` cuts (Recently added,
        New online, Most played, Top rated) that had more says
        ``"has_more": true``.  ``Cache-Control: private, no-cache``
        and an ETag (304 on an unchanged reload).  Also ``phone_card`` (the
        desktop's phone card until Hide) and, among ``notices``,
        ``add_music`` (no music folder added) / ``folders_offline`` (every
        one offline while their tunes are hidden).
    GET /home/first-run  (administrators) the first start's step-3 tunes —
        ``{"families": {c64|amiga|consoles|pc: {"own", "tracks"}},
        "warming"}`` (``core/home.py first_run_reply``); never kept.
    GET /me/prefs        ``{"home_scope": …, "home_start_hidden": …}``
    PUT /me/prefs        a partial JSON object of those (any role) → all of
                         them; an unknown key or value: 422.

Caching (``_LIB``, ``_USER``; the scope counts in ``_BASE``): the library
part of a reply is kept per library view
(scope, n, day, the hour, the browse state ``_current_agg_seq``, the
aggregate epoch — a scan's end, a "Hide duplicates" toggle —, the duration
writes, the dedup setting, the availability Hide / swap tokens, the
account's library access, the catalogue registry): LRU of 64.  The user
part per account on top of it (its play and rating clocks, its history, its
preferences, its favourite stations, its role): LRU of 256.  One build per
key at a time (the other requests await it).  Builders yield to the loop
between steps.  While the search indexes a start defers are being built
(``warming``) nothing is kept and the rows that read them are left out —
the page asks again.  The track rows are made for each reply from the store
(``core.home.materialize``)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response

from soniqboom.api.users import require_user
from soniqboom.core import home as _home
from soniqboom.core import view_scope
from soniqboom.core.store import get_store
from soniqboom.models.user import User, prefs_view

log = logging.getLogger(__name__)
router = APIRouter(tags=["home"])

LIB_MAX = 64
USER_MAX = 256
_LIB: "OrderedDict[tuple, dict]" = OrderedDict()
_USER: "OrderedDict[tuple, dict]" = OrderedDict()
_BASE: "OrderedDict[tuple, dict]" = OrderedDict()       # library view → scope counts
_FLIGHT: dict = {}                                       # key → asyncio.Task


def clear() -> None:
    """Forget every kept part (tests; a library loaded anew needs nothing —
    its sequences move)."""
    _LIB.clear()
    _USER.clear()
    _BASE.clear()


def _lru_get(memo: OrderedDict, key):
    hit = memo.get(key)
    if hit is not None:
        memo.move_to_end(key)
    return hit


def _lru_put(memo: OrderedDict, key, value, cap: int) -> None:
    memo[key] = value
    memo.move_to_end(key)
    while len(memo) > cap:
        memo.popitem(last=False)


async def _single(key, build):
    """``await build()`` — once per ``key`` at a time: a request arriving
    while it runs awaits the same task (shielded: a request that goes away
    doesn't cancel the others' build)."""
    task = _FLIGHT.get(key)
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(build())
        _FLIGHT[key] = task

        def _done(t, key=key):
            if _FLIGHT.get(key) is t:
                _FLIGHT.pop(key, None)
            if not t.cancelled():
                t.exception()                   # (retrieved: no "never retrieved" log)
        task.add_done_callback(_done)
    return await asyncio.shield(task)


def _view_key(store) -> tuple:
    """What the library part depends on besides scope, n and day."""
    from soniqboom.api import library as _lib
    from soniqboom.core import access, availability, catalogue, skip_rules
    acc = access.current()
    # (``_search_seq``: the search indexes — chips, compo places, parties —
    # move without a browse write when an enrichment pass sets their fields;
    # ``availability.token`` + ``marks_gen``: what ``Ctx.playable`` reads —
    # the offline snapshot, the skip rules' setting and marks; the remote
    # cache's generation: what ``catalogue.is_cached`` reads for Start here)
    return (id(store), _lib._current_agg_seq(), _lib._AGG_EPOCH, _lib._duration_seq(),
            getattr(store, "_search_seq", 0),
            view_scope.dedup_on(store), availability.hide_token(store),
            availability.swap_token(store), None if acc is None else acc.token(store),
            availability.token(store), skip_rules.marks_gen(), _remote_cache_gen(),
            catalogue.generation(), _lib._BOOT_ID)


def _remote_cache_gen():
    """The remote cache's change counters (None before it exists — the
    lookup doesn't create it)."""
    from soniqboom.core import remote_cache
    c = remote_cache._cache
    if c is None:
        return None
    for _ in range(3):
        try:
            return (id(c), c._gen_all, sum(tuple(c._share_gen.values())))
        except RuntimeError:                # (a share counted meanwhile: again)
            continue
    return object()                         # (a key nothing matches: no stale hit)


def _effective_scope(asked, saved, counts: dict) -> str:
    """The scope a reply is built for (``GET /home``'s rule)."""
    if not counts.get("mine") or not counts.get("online"):
        return "all"                        # (one kind of source: no switch)
    for s in (asked, saved):
        if view_scope.normalize(s):
            return s
    return "mine"


def _user_stamp(store, user: User) -> tuple:
    from soniqboom.core import radiodir
    hist = store._history.get(user.id) or []
    last = hist[-1] if hist else None
    # (the whole list: a favourite renamed in place changes its card too)
    favs = json.dumps(radiodir.get_favorites(user.id), sort_keys=True, default=str)
    prefs = tuple(sorted((user.prefs or {}).items()))
    from soniqboom.core import composers
    return (user.id, user.role, store._play_seq, store._rating_seq, len(hist),
            (last.get("ts"), last.get("track_id")) if isinstance(last, dict) else None,
            prefs, favs,
            # (the composer identities: a part built before the first build
            # landed — Continue's composer cards, More by — is rebuilt then)
            composers.version_of(store))


async def _library_part(ctx: _home.Ctx) -> dict:
    out: dict = {}
    for _name, step in _home.library_steps(ctx):
        step(out)
        await asyncio.sleep(0)
    return out


async def _user_part(ctx: _home.Ctx, user: User, lib: dict, idx) -> dict:
    out: dict = {}
    for _name, step in _home.user_steps(ctx, user.id, role=user.role,
                                        prefs=prefs_view(user.prefs), lib=lib, idx=idx):
        step(out)
        await asyncio.sleep(0)
    return out


async def _composer_index(store):
    """The composer identities as they are (None while none is built on a
    big library, or while the search indexes are being built)."""
    if store._sx_todo is not None:
        return None
    try:
        return await store.composer_index_async(cold=False)
    except Exception:                                   # noqa: BLE001 — rows without it
        log.debug("composer index unavailable for Home", exc_info=True)
        return None


async def build(user: User, scope: str | None, date: str | None, n: int,
                now: float | None = None) -> dict:
    """The reply for ``user`` (memoised parts; see the module docstring)."""
    from soniqboom.core import scene_discovery as sd
    import datetime
    store = get_store()
    now = time.time() if now is None else now
    mo, d = sd.parse_day(date, datetime.date.fromtimestamp(now))
    n = _home.clamp_n(n)
    warming = store._sx_todo is not None
    vkey = _view_key(store)
    counts = None if warming else _lru_get(_BASE, vkey)
    if counts is None:
        counts = view_scope.counts(store)
        if not warming:
            _lru_put(_BASE, vkey, counts, LIB_MAX)
        await asyncio.sleep(0)
    eff = _effective_scope(scope, (user.prefs or {}).get("home_scope"), counts)
    ctx = _home.Ctx(store, eff, n, mo, d, now=now)
    ctx.memo["scopes"] = counts
    if ctx.warming:
        # (nothing kept; one build per library view and account at a time —
        # every tab of a restart asks at once)
        async def _build_warm():
            lib = await _library_part(ctx)
            part = await _user_part(ctx, user, lib, None)
            return _home.reply(ctx, lib, part, user.id)
        return await _single(("warm", vkey, eff, n, ctx.day_key, user.id,
                              _user_stamp(store, user)), _build_warm)
    lkey = (vkey, eff, n, ctx.day_key, int(now // 3600))
    lib = _lru_get(_LIB, lkey)
    if lib is None:
        async def _build_lib():
            part = await _library_part(ctx)
            if store._sx_todo is None:
                _lru_put(_LIB, lkey, part, LIB_MAX)
            return part
        lib = await _single(("lib", lkey), _build_lib)
    ukey = (lkey, _user_stamp(store, user))
    upart = _lru_get(_USER, ukey)
    if upart is None:
        async def _build_user():
            idx = await _composer_index(store)
            await asyncio.sleep(0)
            part = await _user_part(ctx, user, lib, idx)
            if store._sx_todo is None:
                _lru_put(_USER, ukey, part, USER_MAX)
            return part
        upart = await _single(("user", ukey), _build_user)
    return _home.reply(ctx, lib, upart, user.id)


def _etag_of(body: bytes) -> str:
    return hashlib.md5(body).hexdigest()  # noqa: S324 — non-cryptographic


def _inm_match(inm: str | None, etag: str) -> bool:
    if not inm:
        return False
    for tok in inm.split(","):
        t = tok.strip()
        if t.startswith(("W/", "w/")):
            t = t[2:]
        t = t.strip('"')
        if t == etag or t == "*":
            return True
    return False


@router.get("/home")
async def home(request: Request,
               scope: str | None = Query(None, pattern="^(mine|online|all)$"),
               date: str | None = Query(None, max_length=10),
               n: int = Query(_home.N_DEFAULT, ge=_home.N_MIN, le=_home.N_MAX),
               user: User = Depends(require_user)):
    """Every row of the Home page — see the module docstring and
    ``core/home.py``."""
    from soniqboom.api.tracks import json_bytes
    payload = await build(user, scope, date, n)
    body = json_bytes(payload)
    etag = _etag_of(body)
    headers = {"ETag": f'"{etag}"', "Cache-Control": "private, no-cache"}
    if _inm_match(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/home/first-run")
async def home_first_run(user: User = Depends(require_user)):
    """The first start's step-3 tunes (frontend/js/first_run.js) — see the
    module docstring.  Asked only while an administrator's steps are open,
    so nothing is kept."""
    if user.role != "admin":
        raise HTTPException(403, "Administrators only")
    import datetime
    today = datetime.date.today()
    ctx = _home.Ctx(get_store(), "all", _home.N_DEFAULT, today.month, today.day)
    return _home.first_run_reply(ctx, user.id)


# ── Preferences ──────────────────────────────────────────────────────────────

@router.get("/me/prefs")
async def get_my_prefs(user: User = Depends(require_user)):
    """The signed-in account's page preferences (every key, defaults filled
    in)."""
    return prefs_view(user.prefs)


@router.put("/me/prefs")
async def put_my_prefs(body: dict = Body(...), user: User = Depends(require_user)):
    """Change some of the account's page preferences (a partial JSON object;
    ``null`` resets a key) — any role.  An unknown key or a value it doesn't
    take: 422, nothing changed."""
    from soniqboom.core.users import get_user_store
    try:
        return await asyncio.to_thread(get_user_store().set_prefs, user.id, body)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except KeyError:
        raise HTTPException(404, "No such account") from None
