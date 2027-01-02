// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The "My music · Online collections · Everything" scope — its names and the
// search query each one stands for.  The server's twin is
// core/view_scope.py (SCOPES, query()); the two must agree, and
// tests/js/home_model.test.mjs pins the queries.
//
// Home's switch uses it (per account, GET/PUT /api/me/prefs ``home_scope``);
// the library-wide View switch keeps its own per-account pref ``view_scope``
// (VIEW_PREF) and narrows the browse lists with ``scope=`` (scopedUrl —
// /api/library/artists, albums, genres, years, composers … and /counts).
// Pure: no DOM, no fetch — both shells import it.

/** The scopes, in the switch's order. */
export const SCOPES = Object.freeze(['mine', 'online', 'all']);

const LABELS = Object.freeze({ mine: 'My music', online: 'Online collections', all: 'Everything' });
// What the lead "Shuffle …" key says for each scope.
const SHUFFLE = Object.freeze({
  mine: 'Shuffle my music', online: 'Shuffle the online collections', all: 'Shuffle everything',
});
// The positive forms: ``-source:collection`` counts the same set 7× slower.
const QUERIES = Object.freeze({ mine: 'source:local,share', online: 'source:collection', all: '' });

/** ``s`` when it names a scope, else null. */
export function normScope(s) {
  return SCOPES.includes(s) ? s : null;
}

/** The switch key's name ("My music"). */
export function scopeLabel(scope) {
  return LABELS[normScope(scope) || 'all'];
}

/** The lead key's words for ``scope`` ("Shuffle my music"). */
export function shuffleLabel(scope) {
  return SHUFFLE[normScope(scope) || 'all'];
}

/** The search query ``scope`` stands for ('' for Everything). */
export function scopeQuery(scope) {
  return QUERIES[normScope(scope) || 'all'];
}

/** ``q`` narrowed to ``scope`` ("source:collection chip:sid"); Everything
 *  leaves ``q`` as it is.  A query that already carries a ``source:`` term is
 *  returned unchanged — two source terms would AND to nothing. */
export function withScope(q, scope) {
  const base = String(q || '').trim();
  const sq = scopeQuery(scope);
  if (!sq) return base;
  if (/(^|\s)-?source:/.test(base)) return base;
  return base ? `${sq} ${base}` : sq;
}

/** The scope the page opens on: the saved one, else My music when the
 *  account sees own music, else Everything (the server applies the same
 *  rule when ``scope`` is omitted — decision D11). */
export function defaultScope(saved, scopes) {
  const s = normScope(saved);
  if (s) return s;
  return scopes && Number(scopes.mine) > 0 ? 'mine' : 'all';
}

/** Whether the switch is drawn: only when the account has tunes in both My
 *  music and the online collections (with one kind only, every scope but one
 *  would be empty; the page is then Everything). */
export function switchShown(scopes) {
  return !!scopes && Number(scopes.mine) > 0 && Number(scopes.online) > 0;
}

/** The switch's memory — when a picked scope is saved, and where a failed
 *  switch goes back to.  Both Home shells use one (home.js,
 *  mobile/views/home.js).  The rule: the scope picked is shown at once
 *  (``want``) and saved (``put(scope)`` → a promise of true / false) when a
 *  read **of that scope** lands, whichever read it is — the switch's own or
 *  a re-read that overtook it (a play, a scan, the warming retry, a show).
 *  A failed read while the switch is unsaved goes back to the scope it
 *  left.  The caller drops replies older than its newest request; this
 *  object keeps no replies.
 *
 *    pick(scope, {cached})  a key pressed: the scope it left is kept until
 *                           a read lands; back to the saved scope with its
 *                           rows at hand: nothing is pending
 *    landed(asked, got)     a read of ``asked`` (null: the server's choice)
 *                           came back as ``got``; returns the scope saved
 *                           by it, else null
 *    failed()               a read failed: the scope to go back to, or null
 *                           (no switch pending) */
export function scopeSaver(put) {
  let want = null;          // the scope asked for (null: the server's choice)
  let saved = null;         // the account's saved scope, as far as the page knows
  let from = null;          // a switch not saved yet: the scope it left
  return {
    get want() { return want; },
    get saved() { return saved; },
    get pending() { return from != null; },
    pick(scope, { cached = false, shown = null } = {}) {
      if (from == null) from = shown;
      want = scope;
      if (cached && scope === saved) from = null;
    },
    landed(asked, got) {
      if (!got) return null;
      // (the server's choice — before any pick — is the saved scope; one
      // asked before a pick and landing after it says nothing about the pick)
      if (!asked) { if (!want) { saved = got; from = null; } return null; }
      if (want && asked !== want) return null;        // (another scope asked meanwhile)
      from = null;
      if (got !== asked) { if (want) want = got; return null; }   // (the server can't show it)
      if (!want || got === saved) return null;
      const prev = saved;
      saved = got;                                    // (one save per switch, not per read)
      Promise.resolve().then(() => put(got)).catch(() => false).then((ok) => {
        if (!ok && saved === got) saved = prev;       // (the next read of it tries again)
      });
      return got;
    },
    failed() {
      if (from == null) return null;
      const back = from;
      from = null;
      want = back;
      return back;
    },
  };
}

// ── The library-wide View switch (``view_scope``) ──────────────────────────

/** The per-account pref the View switch is kept in (GET/PUT /api/me/prefs);
 *  Home's own choice stays ``home_scope``. */
export const VIEW_PREF = 'view_scope';

/** The View switch's scope from the account's prefs: the saved one, else
 *  Everything (an account that never chose sees the lists as before). */
export function readViewScope(prefs) {
  return normScope(prefs && prefs[VIEW_PREF]) || 'all';
}

/** The ``scope=`` value a browse list is asked with — null for Everything
 *  (the list as before: no parameter). */
export function listScopeParam(scope) {
  const s = normScope(scope);
  return s && s !== 'all' ? s : null;
}

/** ``url`` (absolute or a path, maybe with a query and a hash) asking for
 *  ``scope``: ``scope=`` set (replacing one already there), or taken out for
 *  Everything. */
export function scopedUrl(url, scope) {
  const raw = String(url || '');
  const hashAt = raw.indexOf('#');
  const hash = hashAt >= 0 ? raw.slice(hashAt) : '';
  const base = hashAt >= 0 ? raw.slice(0, hashAt) : raw;
  const qAt = base.indexOf('?');
  const head = qAt >= 0 ? base.slice(0, qAt) : base;
  const params = new URLSearchParams(qAt >= 0 ? base.slice(qAt + 1) : '');
  const p = listScopeParam(scope);
  if (p) params.set('scope', p); else params.delete('scope');
  const q = params.toString();
  return `${head}${q ? `?${q}` : ''}${hash}`;
}

const fmtN = (n) => (Number(n) || 0).toLocaleString('en-US');

/** The search counts line — "12 in my music · 31 online" (a part of 0 left
 *  out; '' when both are 0).  Numbers grouped as Home's ("1,234"). */
export function countsLine(counts) {
  const { mine, online } = counts || {};
  const parts = [];
  if (Number(mine) > 0) parts.push(`${fmtN(mine)} in my music`);
  if (Number(online) > 0) parts.push(`${fmtN(online)} online`);
  return parts.join(' \u00b7 ');
}

// Latin letters NFD leaves whole, folded by hand (core/browse_order.py
// ``_LATIN_EXTRA``: the server's order puts them beside their base letter).
const LATIN_EXTRA = { 'ł': 'l', 'ø': 'o', 'æ': 'a', 'œ': 'o', 'đ': 'd', 'ð': 'd', 'þ': 't',
  'ı': 'i', 'ħ': 'h', 'ŧ': 't' };

/** The A–Z rail key of a list name in the web lists' letters-first order
 *  (/api/library/artists, albums, genres …, core/browse_order.py): 'A'–'Z'
 *  for a Latin letter (accents folded: "Ångström" → 'A'), '#' for a name
 *  that does not begin with a letter (digits, punctuation — the end of the
 *  list), and '' for a letter of another script ("日本": after Z, before
 *  the '#' rows; a rail has no key for it). */
export function listInitial(name) {
  const t = String(name == null ? '' : name).trimStart();
  if (!t) return '#';
  const first = String.fromCodePoint(t.codePointAt(0));
  if (!/^\p{L}$/u.test(first)) return '#';
  const low = first.toLowerCase();
  const base = (LATIN_EXTRA[low] || low.normalize('NFD').replace(/\p{M}+/gu, '')).charAt(0);
  return /^[a-z]$/.test(base) ? base.toUpperCase() : '';
}
