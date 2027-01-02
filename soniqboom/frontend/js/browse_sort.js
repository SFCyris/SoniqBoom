// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The group lists' sort menu (library.js): which orders a list offers, the
// one it opens in, and the query each one asks the server for.  The server
// orders the rows (api/library.py ``sort=`` — core/browse_order.py); this
// module only names them.  The choice is kept per browser and per list
// (localStorage ``sb_sort_<view>``).  Pure: no DOM — tests in
// tests/js/browse_sort.test.mjs.

/** The orders of each list, the default first.  ``key``: the server's
 *  ``sort=`` value. */
export const SORTS = Object.freeze({
  albums: Object.freeze([
    { key: 'added', label: 'Recently added' },
    { key: 'played', label: 'Recently played' },
    { key: 'plays', label: 'Most played' },
    { key: 'az', label: 'A\u2013Z' },
    { key: 'year', label: 'Year' },
    { key: 'random', label: 'Random' },
  ]),
  artists: Object.freeze([
    { key: 'az', label: 'A\u2013Z' },
    { key: 'tunes', label: 'Most tunes' },
    { key: 'played', label: 'Most played' },
  ]),
});
// Album Artists and Composers take the Artists orders (the same server sorts).
const VIEW_SORTS = Object.freeze({
  albums: SORTS.albums,
  artists: SORTS.artists,
  album_artists: SORTS.artists,
  composers: SORTS.artists,
});
// The order a list opens in when this browser never chose one: Albums by
// Recently added (decision D23); the name lists A–Z, as before.
const DEFAULTS = Object.freeze({ albums: 'added', artists: 'az', album_artists: 'az', composers: 'az' });

/** The lists that have a sort menu. */
export function sortViews() { return Object.keys(VIEW_SORTS); }

/** The orders ``view`` offers (``[]`` for a list without a menu). */
export function sortsOf(view) { return VIEW_SORTS[view] || []; }

/** ``key`` when ``view`` offers it, else null. */
export function normSort(view, key) {
  return sortsOf(view).some((s) => s.key === key) ? key : null;
}

/** The default order of ``view`` (null: no menu). */
export function defaultSort(view) { return DEFAULTS[view] || null; }

const storageKey = (view) => `sb_sort_${view}`;
const _ls = (storage) => storage || globalThis.localStorage;

/** The order ``view`` opens in: the one this browser chose, else the
 *  default (an unknown saved value: the default). */
export function readSort(view, storage) {
  let saved = null;
  try { saved = _ls(storage).getItem(storageKey(view)); } catch (_) { /* private mode */ }
  return normSort(view, saved) || defaultSort(view);
}

/** Keep ``key`` as ``view``'s order; false when ``view`` does not offer it
 *  (nothing kept). */
export function saveSort(view, key, storage) {
  if (!normSort(view, key)) return false;
  try { _ls(storage).setItem(storageKey(view), key); } catch (_) { /* private mode */ }
  return true;
}

/** The query of ``view`` in order ``key``: ``{sort}`` — and ``seed`` for
 *  Random (the same seed: the same order; a new one when Random is chosen
 *  again).  The desktop always names the order: an absent ``sort`` is the
 *  server's A–Z. */
export function sortParams(view, key, seed = 0) {
  const k = normSort(view, key) || defaultSort(view);
  if (!k) return {};
  const p = { sort: k };
  if (k === 'random') p.seed = String(Math.max(0, Math.floor(Number(seed) || 0)));
  return p;
}

/** Whether the rows come in letter order — the A–Z rail belongs only to
 *  such a list. */
export function sortIsAlpha(view, key) {
  if (!sortsOf(view).length) return true;          // (a list without a menu: A–Z)
  return (normSort(view, key) || defaultSort(view)) === 'az';
}

/** A fresh Random seed (1 … 2^31−1). */
export function newSeed(rand = Math.random) {
  return 1 + Math.floor(rand() * 0x7ffffffe);
}

/** The menu's label for ``view`` in order ``key`` ("Sort: Recently added"). */
export function sortLabel(view, key) {
  const k = normSort(view, key) || defaultSort(view);
  const s = sortsOf(view).find((x) => x.key === k);
  return s ? s.label : '';
}
