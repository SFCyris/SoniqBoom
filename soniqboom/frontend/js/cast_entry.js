// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * cast_entry.js — the Cast keys (#btn-cast in the desktop player bar, Modern
 * and Retro, with its ⋯ fold-menu item; #btn-cast in the phone's mini player
 * and #m-np-cast on its Now Playing deck).  They show only while this server
 * run serves Cast: GET /api/ui-config ``cast`` (main.py — the Cast API is
 * mounted at start, so a service switched in Settings counts from the next
 * restart).  Cast off: #btn-cast hidden (app.css's [hidden] rule; the desktop
 * fold menu leaves out the item of a hidden key) and ``<html data-sb-cast-off>``
 * (mobile.css hides the phone's keys and drops their mini-player column).
 */

/** Whether ui-config ``cfg`` says Cast is served.  Only an explicit
 *  ``cast: false`` hides the keys: no answer (a failed request) leaves
 *  them as the page has them. */
export function castOn(cfg) {
  return !(cfg && cfg.cast === false);
}

/** Show or hide the Cast keys of ``doc`` (default: this page).  Returns ``on``. */
export function paintCastEntries(on, doc = (typeof document !== 'undefined' ? document : null)) {
  if (!doc) return on;
  if (doc.documentElement) doc.documentElement.toggleAttribute('data-sb-cast-off', !on);
  const btn = doc.getElementById('btn-cast');
  if (btn) btn.hidden = !on;
  return on;
}
