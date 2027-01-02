// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Open on: Home / The last view" — which view a page load lands on.  A
// per-browser setting (``localStorage.sb_open_on``, shared by the desktop and
// the phone page of that browser): ``home`` (the default) or ``last``.
//
//   landing('home', anything)            → Home
//   landing('last', a saved, known view) → that view
//   landing('last', nothing / unknown)   → Home
//
// The desktop hands in its ``sb_last_view`` record ({section, view}); the
// phone its Library chip (a string).  ``known`` says whether the shell can
// still open the saved view (a sidebar entry that no longer exists, a chip
// that was removed).  Pure apart from the storage helpers, which take the
// storage as an argument for the tests.

export const OPEN_ON_KEY = 'sb_open_on';
export const OPEN_ON_VALUES = Object.freeze(['home', 'last']);
/** The desktop's Home, in ``sb_last_view``'s shape. */
export const HOME_VIEW = Object.freeze({ section: 'library', view: 'home' });

/** ``v`` as a setting value: ``last`` only when it says so, else ``home``. */
export function normOpenOn(v) {
  return v === 'last' ? 'last' : 'home';
}

function _store(storage) {
  if (storage) return storage;
  try { return globalThis.localStorage || null; } catch (_) { return null; }
}

/** The browser's setting (``home`` when unset, unreadable or unknown). */
export function readOpenOn(storage) {
  try { return normOpenOn(_store(storage)?.getItem(OPEN_ON_KEY)); } catch (_) { return 'home'; }
}

/** Store the setting; returns the value stored (``home`` for anything else). */
export function writeOpenOn(v, storage) {
  const val = normOpenOn(v);
  try { _store(storage)?.setItem(OPEN_ON_KEY, val); } catch (_) {}
  return val;
}

// A saved desktop view names its entry; a phone chip is its name.
function _savedName(saved) {
  if (typeof saved === 'string') return saved;
  return saved && typeof saved === 'object' && typeof saved.view === 'string' ? saved.view : '';
}

/** The view to open at boot.
 *  @param {string} openOn   the setting (``home`` / ``last``; anything else = home)
 *  @param {object|string|null} saved  the last view the shell kept
 *  @param {{known?: (saved) => boolean, home?: any}} [opts]
 *         ``known`` — can the shell open ``saved``? (default: any non-empty name);
 *         ``home`` — what to answer for Home (default ``HOME_VIEW``; the phone
 *         passes ``'home'``).
 *  @returns the saved view, or ``home``. */
export function landing(openOn, saved, opts = {}) {
  const home = 'home' in opts ? opts.home : HOME_VIEW;
  if (normOpenOn(openOn) !== 'last') return home;
  const name = _savedName(saved);
  if (!name) return home;
  const known = typeof opts.known === 'function' ? opts.known : () => true;
  let ok = false;
  try { ok = !!known(saved); } catch (_) { ok = false; }
  return ok ? saved : home;
}

/** Whether ``landing``'s answer is Home. */
export function isHome(view) {
  return _savedName(view) === 'home';
}

// ── D9: "Home is the new start page" ────────────────────────────────────────
// Once per browser (``sb_home_notice``, shared by both shells), for someone
// who had another landing before Home, with no "Open on" choice made yet:
// this browser kept a view / chip that isn't Home, or the account has plays
// (an existing listener who always landed on the default All Tracks keeps
// no view).  A brand-new account in a fresh browser: no notice.
export const HOME_NOTICE_KEY = 'sb_home_notice';

/** Is the one-time notice due?  ``saved``: the shell's last view as
 *  ``landing`` takes it (the desktop's {section, view}, the phone's chip),
 *  read at boot before anything writes it.  ``opts.plays``: the account's
 *  play count (``GET /api/home`` ``plays``) — unknown before the first
 *  reply (then only ``saved`` decides). */
export function homeNoticeDue(saved, storage, opts = {}) {
  const s = _store(storage);
  if (!s) return false;
  try {
    if (s.getItem(OPEN_ON_KEY) != null || s.getItem(HOME_NOTICE_KEY) === '1') return false;
  } catch (_) { return false; }
  const name = _savedName(saved);
  if (name && name !== 'home') return true;
  const plays = Number(opts && opts.plays);
  return Number.isFinite(plays) && plays > 0;
}

/** The notice was shown: never again in this browser. */
export function markHomeNoticeShown(storage) {
  try { _store(storage)?.setItem(HOME_NOTICE_KEY, '1'); } catch (_) {}
}
