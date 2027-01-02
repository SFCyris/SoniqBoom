// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * genre_list.js — which genres the web Genres view lists (pure; tests in
 * tests/js/genre_list.test.mjs).
 *
 * A retro library's genre tag often holds a game's or a group's name, so most
 * of its genres name one track each (14,828 of 30,924 on one library).  The
 * Genres view lists the genres of two tracks or more; a key in its filter bar
 * shows all of them ("Show all 30,924 genres"), and the choice is kept on the
 * device (localStorage ``sb_genres_all``).  The counts are the ones the list
 * already carries (``/api/library/genres``, the store's genre aggregate): the
 * library is never read for this.  Subsonic's genre list is not affected.
 *
 * Real genres by default: the list is asked with ``names=0`` (withNamesParam)
 * — the game, group and party names only genre derivation gave are left out
 * — unless the account's "Games, groups, parties" switch (pref
 * ``genre_names_web``, default off) is on (``names=1``).  The reply's
 * ``names_available`` is false while the server's "Game and group names as
 * genres" setting is off: the switch is not drawn then.
 */

export const GENRES_ALL_KEY = 'sb_genres_all';

const _n = (k) => Number(k || 0).toLocaleString('en-US');

/** A genre row of one track (the "[No Genre]" row, ``label``, always shows). */
export function isSingleTrackGenre(item) {
  return !!item && !item.label && (Number(item.count) || 0) <= 1;
}

/**
 * The rows to list: every row when ``showAll``, else those of two tracks or
 * more.  → { rows, total, single } (``single``: how many rows name one track).
 */
export function genreRows(items, showAll) {
  const all = Array.isArray(items) ? items : [];
  let single = 0;
  const kept = [];
  for (const g of all) {
    if (isSingleTrackGenre(g)) { single++; if (showAll) kept.push(g); }
    else kept.push(g);
  }
  return { rows: showAll ? all.slice() : kept, total: all.length, single };
}

/** The filter bar key's text and tooltip, or null when no genre names one track. */
export function genreToggleText({ total, single }, showAll) {
  if (!single) return null;
  return showAll
    ? { text: `Hide ${_n(single)} one-track genre${single === 1 ? '' : 's'}`,
        title: 'List only the genres of two tracks or more' }
    : { text: `Show all ${_n(total)} genres`,
        title: `${_n(single)} genre${single === 1 ? '' : 's'} of one track ${single === 1 ? 'is' : 'are'} not listed — often a game's or group's name in the genre tag` };
}

export function readShowAllGenres(storage) {
  try { return (storage || globalThis.localStorage).getItem(GENRES_ALL_KEY) === '1'; } catch (_) { return false; }
}
export function saveShowAllGenres(on, storage) {
  try { (storage || globalThis.localStorage).setItem(GENRES_ALL_KEY, on ? '1' : '0'); } catch (_) { /* private mode */ }
}

// ── The "Games, groups, parties" switch ────────────────────────────────────

/** The per-account pref the switch is kept in (GET/PUT /api/me/prefs). */
export const GENRE_NAMES_PREF = 'genre_names_web';

/** Whether the account lists the game / group / party names (default off). */
export function readGenreNames(prefs) {
  return !!(prefs && prefs[GENRE_NAMES_PREF] === true);
}

/** ``url`` (/api/library/genres or /api/library/counts, maybe with a query)
 *  with ``names=1`` (``on``) or ``names=0`` — always explicit: without it the
 *  genres reply is the old bare list (real genres only). */
export function withNamesParam(url, on) {
  const raw = String(url || '');
  const hashAt = raw.indexOf('#');
  const hash = hashAt >= 0 ? raw.slice(hashAt) : '';
  const base = hashAt >= 0 ? raw.slice(0, hashAt) : raw;
  const qAt = base.indexOf('?');
  const head = qAt >= 0 ? base.slice(0, qAt) : base;
  const params = new URLSearchParams(qAt >= 0 ? base.slice(qAt + 1) : '');
  params.set('names', on ? '1' : '0');
  return `${head}?${params.toString()}${hash}`;
}

/** The switch key's words: ``{text, title, pressed}``. */
export function namesSwitchText(on) {
  return {
    text: 'Games, groups, parties',
    title: on ? 'Leave out the game, group and party names (list only real genres)'
              : 'Also list game, group and party names as genres',
    pressed: !!on,
  };
}

/** Whether the switch is drawn: only when the server makes such names
 *  (the reply's ``names_available``). */
export function namesSwitchShown(reply) {
  return !!(reply && reply.names_available);
}

/** The rows of a ``/api/library/genres?names=…`` reply (the object form), or
 *  of the old bare list. */
export function genreReplyRows(reply) {
  if (Array.isArray(reply)) return reply;
  return reply && Array.isArray(reply.genres) ? reply.genres : [];
}
