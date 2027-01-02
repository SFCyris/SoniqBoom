// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The desktop's View switch — "View: My music · Online · All" beside the
// search box (decision D22).  It narrows All Tracks, the group lists, their
// counts, Recently Added and Shuffle to the account's own music or the online
// collections; a search is never narrowed (its counts line says how the
// matches split instead).  The choice is the account's ``view_scope`` pref
// (GET / PUT /api/me/prefs), Home's own ``home_scope`` untouched (O4).  The
// switch is drawn only while the account sees both kinds of music
// (view_scope.js switchShown); with one kind every list is Everything.
// A change is announced with ``sb:view-scope`` on ``document``
// (detail ``{scope, prev}``): the view on screen opens again through its own
// view entry (library.js).
//
// The pure part (keyStates, effectiveScope, scopeTrackParams,
// searchCountQueries) is tested in tests/js/scope_key.test.mjs; the
// controller takes its fetch and document from the caller.

import { SCOPES, normScope, switchShown, readViewScope, VIEW_PREF, withScope, countsLine } from './view_scope.js';

/** The keys, in order: the scope and its word on the key. */
export const VIEW_KEYS = Object.freeze([
  Object.freeze({ scope: 'mine', label: 'My music' }),
  Object.freeze({ scope: 'online', label: 'Online' }),
  Object.freeze({ scope: 'all', label: 'All' }),
]);

/** The scope the lists use: the saved one while the switch is drawn, else
 *  Everything (an account with one kind of music, or before its counts are
 *  known). */
export function effectiveScope(saved, kinds) {
  return switchShown(kinds) ? (normScope(saved) || 'all') : 'all';
}

/** The keys' states for ``scope``: ``[{scope, label, checked}]``. */
export function keyStates(scope) {
  const s = normScope(scope) || 'all';
  return VIEW_KEYS.map((k) => ({ scope: k.scope, label: k.label, checked: k.scope === s }));
}

/** /api/tracks (and /count, /shuffled) params narrowed to ``scope``: ``q``
 *  set to the scope's query (``source:local,share`` / ``source:collection``)
 *  AND-ed with a ``q`` already there; Everything: the params unchanged.  A
 *  new object. */
export function scopeTrackParams(params, scope) {
  const p = { ...(params || {}) };
  const q = withScope(p.q || '', scope);
  if (q) p.q = q; else delete p.q;
  return p;
}

/** The two count queries of a search's counts line, or null when there is
 *  no line to show: no text, or a search that names its own ``source:``
 *  (both counts would be the same set). */
export function searchCountQueries(q) {
  const text = String(q || '').trim();
  if (!text) return null;
  if (/(^|\s)-?source:/.test(text)) return null;
  return { mine: withScope(text, 'mine'), online: withScope(text, 'online') };
}

/** The counts line of a search ("12 in my music · 31 online"), '' when the
 *  library has only one kind of music (``kinds``) or nothing matched. */
export function searchCountsText(counts, kinds) {
  if (!switchShown(kinds)) return '';
  return countsLine(counts);
}

const _num = (j) => {
  if (!j || typeof j !== 'object') return null;
  const n = Number(j.visible ?? j.count);
  return Number.isFinite(n) ? n : null;
};

/**
 * The switch's state and memory.  ``fetchImpl``: fetch; ``doc``: the
 * document events go to (null: none); ``signedIn()``: whether an account is
 * signed in; ``authReady()``: a promise of the sign-in (Auth.ready).
 *
 *   ready(ms)        resolves with scope() once the prefs and the two kinds'
 *                    sizes are in — at once when the prefs say Everything —
 *                    or after ``ms``; never rejects.  Once loaded, a load
 *                    that missed the sizes or ran signed out is read again
 *                    in the background (its scope change announced)
 *   scope()          the scope the lists use now (effectiveScope)
 *   shown()          whether the switch is drawn
 *   kinds            {mine, online} track counts, or null (not known)
 *   pick(scope)      a key pressed: shown at once, saved (PUT); a failed save
 *                    goes back — resolves true / false
 *   refreshKinds()   the two sizes read again (a scan ended, a collection
 *                    came or went); announces a change of scope()
 *   reset()          another account signed in: everything read again
 *   prefs            the account's prefs (null: none — not signed in)
 *   putPrefs(patch)  PUT /api/me/prefs → true / false (the prefs it returns
 *                    are kept)
 *   searchCounts(q)  the counts line for a search (memoised per text for a
 *                    minute; '' when there is none); ``drop()`` forgets them
 *   onChange(fn)     fn({scope, prev, changed}) after any state change
 *                    (``changed``: scope() is another now)
 */
export function createViewScope({ fetchImpl = (...a) => globalThis.fetch(...a), doc = null,
                                  now = () => Date.now(), countsTtlMs = 60000,
                                  signedIn = () => true, authReady = () => null } = {}) {
  let prefs = null;
  let loaded = false;      // (the first load came back)
  let saved = null;
  let kinds = null;
  let loading = null;
  let gen = 0;
  let gaveUp = false;      // (a ready() stopped waiting: a view was drawn for Everything)
  const listeners = new Set();
  const counts = new Map();        // q → { at, p } (the line's promise)

  const getJson = (url, opts) => fetchImpl(url, { credentials: 'same-origin', ...(opts || {}) })
    .then((r) => (r && r.ok ? r.json() : null)).catch(() => null);

  // (every listener hears every state change — the switch repaints when it
  // is drawn or not; the event goes out only when the scope changed)
  // (``quiet``: the first load — the views it decides waited for it in
  // ready(); nothing on screen was drawn for another scope)
  function announce(prev, quiet = false) {
    const scope = api.scope();
    const changed = scope !== prev;
    for (const fn of listeners) { try { fn({ scope, prev, changed }); } catch (_) { /* a listener's own problem */ } }
    if (!changed || quiet) return;
    if (doc && typeof doc.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
      try { doc.dispatchEvent(new CustomEvent('sb:view-scope', { detail: { scope, prev } })); } catch (_) { /* old engine */ }
    }
  }

  async function readKinds() {
    const [m, o] = await Promise.all([
      getJson(`/api/tracks/count?q=${encodeURIComponent(withScope('', 'mine'))}`),
      getJson(`/api/tracks/count?q=${encodeURIComponent(withScope('', 'online'))}`),
    ]);
    const mine = _num(m), online = _num(o);
    return mine == null || online == null ? null : { mine, online };
  }

  // One read of the prefs and the two sizes.  It first waits for the sign-in
  // (``authReady``: a page opened at the sign-in card reads the account's
  // prefs once it is in).  Signed out — a server before its first admin —
  // no prefs are asked (a 401 would ask for a sign-in); a later ready() once
  // an account is signed in reads them again (``loadedAs``).  ``early``
  // resolves as soon as the prefs say the lists show Everything (no choice
  // saved, or All): such a page needs no sizes before it draws.
  let loadedAs = false;    // (the last load read an account's prefs)
  let early = null;
  let lastTry = 0, retries = 0;
  function load() {
    const my = ++gen;
    const first = !loaded;
    lastTry = now();
    let earlyDone;
    early = new Promise((res) => { earlyDone = res; });
    loading = (async () => {
      try { await authReady(); } catch (_) { /* no auth module: go on */ }
      const as = !!signedIn();
      const pP = as ? getJson('/api/me/prefs') : Promise.resolve(null);
      pP.then((p) => {
        // (the prefs at once — a view that goes on before the sizes reads
        // them, e.g. the Genres names switch; the scope itself only below)
        if (my === gen && p && typeof p === 'object') prefs = p;
        if (!(normScope(p && p[VIEW_PREF]) || null) || normScope(p[VIEW_PREF]) === 'all') earlyDone(true);
      });
      const [p, k] = await Promise.all([pP, readKinds()]);
      earlyDone(false);
      if (my !== gen) return;
      const prev = api.scope();
      prefs = p && typeof p === 'object' ? p : null;
      saved = prefs ? (normScope(prefs[VIEW_PREF]) || null) : null;
      kinds = k;
      loadedAs = as && !!prefs;
      retries = k ? 0 : retries + 1;
      loaded = true;
      // (quiet unless a view stopped waiting and drew Everything meanwhile)
      announce(prev, first && !gaveUp);
      // (an account signed in while this load ran signed out: its prefs now)
      if (!as && signedIn()) load();
    })();
    return loading;
  }
  // (a load that missed the sizes, or ran signed out: read again — the sizes
  // after a growing pause, 5 s … 60 s; at once after a sign-in)
  function maybeReload() {
    if (loading && !loaded) return;
    const signedInNow = !!signedIn();
    if (signedInNow && !loadedAs) { load(); return; }
    if (kinds == null && now() - lastTry >= Math.min(60000, 5000 * 2 ** Math.max(0, retries - 1))) load();
  }

  const api = {
    get kinds() { return kinds; },
    get prefs() { return prefs; },
    get saved() { return saved; },
    scope() { return effectiveScope(saved, kinds); },
    shown() { return switchShown(kinds); },
    get loaded() { return loaded; },
    ready(ms = 2000) {
      if (loaded) {
        // (the scope known now; a missing piece is read again in the
        // background — a change of scope is announced: sb:view-scope)
        const s = api.scope();
        maybeReload();
        return Promise.resolve(s);
      }
      if (!loading) load();
      const wait = loading;
      // (Everything known from the prefs alone: no wait for the sizes)
      const quick = early.then((all) => (all ? undefined : wait));
      let timer = 0;
      return Promise.race([quick, new Promise((res) => { timer = setTimeout(() => { if (!loaded) gaveUp = true; res(); }, ms); })])
        .then(() => { clearTimeout(timer); return api.scope(); });
    },
    pick(scope) {
      const s = normScope(scope);
      if (!s || !api.shown() || s === api.scope()) return Promise.resolve(false);
      const prev = api.scope();
      const before = saved;
      saved = s;
      announce(prev);
      return api.putPrefs({ [VIEW_PREF]: s }).then((ok) => {
        if (ok) return true;
        if (saved === s) {               // (no newer pick meanwhile: back to what it was)
          const now2 = api.scope();
          saved = before;
          announce(now2);
        }
        return false;
      });
    },
    putPrefs(patch) {
      return fetchImpl('/api/me/prefs', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin',
        body: JSON.stringify(patch),
      }).then((r) => (r && r.ok ? r.json().catch(() => null) : null)).then((j) => {
        if (!j || typeof j !== 'object') return false;
        prefs = j;
        return true;
      }).catch(() => false);
    },
    async refreshKinds() {
      const my = gen;
      const k = await readKinds();
      if (my !== gen || !k) return api.scope();
      const prev = api.scope();
      kinds = k;
      counts.clear();
      announce(prev);
      return api.scope();
    },
    reset() { counts.clear(); return load(); },
    searchCounts(q) {
      const qs = searchCountQueries(q);
      if (!qs || !api.shown()) return Promise.resolve('');
      const key = String(q).trim();
      const hit = counts.get(key);
      if (hit && now() - hit.at < countsTtlMs) return hit.p;
      const p = Promise.all([
        getJson(`/api/tracks/count?q=${encodeURIComponent(qs.mine)}`),
        getJson(`/api/tracks/count?q=${encodeURIComponent(qs.online)}`),
      ]).then(([m, o]) => {
        const mine = _num(m), online = _num(o);
        if (mine == null || online == null) { counts.delete(key); return ''; }
        return searchCountsText({ mine, online }, kinds);
      });
      counts.set(key, { at: now(), p });
      if (counts.size > 40) counts.delete(counts.keys().next().value);
      return p;
    },
    drop() { counts.clear(); },
    onChange(fn) { listeners.add(fn); return () => listeners.delete(fn); },
  };
  return api;
}

/**
 * Draw the switch for ``vs`` (createViewScope) right after ``anchor`` (the
 * search box's wrapper).  Keys: a radio group (←/→, Home / End move and
 * pick, as Home's own switch).  Returns ``{el, paint()}``; ``hide(bool)``
 * hides it on top of shown() (Home on screen: its own switch rules there).
 */
export function mountViewSwitch(doc, anchor, vs) {
  const el = doc.createElement('div');
  el.id = 'view-scope';
  el.className = 'view-scope';
  el.setAttribute('role', 'radiogroup');
  el.setAttribute('aria-label', 'View: the music the lists show');
  el.hidden = true;
  const label = doc.createElement('span');
  label.className = 'view-scope-label';
  label.textContent = 'View';
  label.setAttribute('aria-hidden', 'true');
  el.appendChild(label);
  const keys = VIEW_KEYS.map((k) => {
    const b = doc.createElement('button');
    b.type = 'button';
    b.className = 'view-scope-key';
    b.dataset.scope = k.scope;
    b.setAttribute('role', 'radio');
    b.textContent = k.label;
    b.addEventListener('click', () => { vs.pick(k.scope); });
    el.appendChild(b);
    return b;
  });
  el.addEventListener('keydown', (e) => {
    const i = keys.indexOf(doc.activeElement);
    if (i < 0) return;
    let j = null;
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % keys.length;
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i + keys.length - 1) % keys.length;
    else if (e.key === 'Home') j = 0;
    else if (e.key === 'End') j = keys.length - 1;
    if (j == null) return;
    e.preventDefault();
    e.stopPropagation();
    keys[j].focus();
    vs.pick(keys[j].dataset.scope);
  });
  if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(el, anchor.nextSibling);
  let hiddenByView = false;
  function paint() {
    const states = keyStates(vs.scope());
    states.forEach((s, i) => {
      keys[i].setAttribute('aria-checked', String(s.checked));
      keys[i].tabIndex = s.checked ? 0 : -1;
      keys[i].classList.toggle('on', s.checked);
      keys[i].title = s.scope === 'all' ? 'Show all music in the lists'
        : s.scope === 'mine' ? 'Show only your own music in the lists'
        : 'Show only the online collections in the lists';
    });
    el.hidden = hiddenByView || !vs.shown();
  }
  vs.onChange(paint);
  paint();
  return {
    el, paint,
    hide(on) { hiddenByView = !!on; paint(); },
  };
}

export { SCOPES, readViewScope };
