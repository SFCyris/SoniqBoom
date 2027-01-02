// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * welcome_lead.js — what the welcome guide leads with (app.js _openWelcome;
 * pure — tests/js/desktop_switches.test.mjs).  An empty library (or one not
 * counted yet) is led by "Add your music"; a library that has music already
 * is led by "Start listening", with adding more music the second key.
 */

/**
 * ``tracks``: the library's track count (null / undefined: not known).
 * ``canAdd``: the account can add a music folder (an administrator).  Without
 * it there is no add key (``add: null``): the guide leads with its dismiss key,
 * and a library known to be empty says who can add music (``ask``).
 */
export function welcomeLead(tracks, { canAdd = true } = {}) {
  const n = Number(tracks);
  const has = Number.isFinite(n) && n > 0;
  if (!canAdd) {
    const empty = tracks !== null && tracks !== undefined && n === 0;
    return has ? { lead: 'dismiss', add: null, dismiss: 'Start listening', ask: null }
               : { lead: 'dismiss', add: null, dismiss: 'Explore on my own',
                   ask: empty ? 'Ask an administrator to add a music folder.' : null };
  }
  if (has) {
    return { lead: 'dismiss', add: 'Add more music', dismiss: 'Start listening' };
  }
  return { lead: 'add', add: 'Add your music', dismiss: 'Explore on my own' };
}
