// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * multiroom_entry.js — the links to the multi-room page (/multiroom): the
 * desktop header ⋯ menu's "Multi-room…", the "Open multi-room ↗" link on
 * Settings › Services › Multi-room and the phone Settings row.  They show
 * only while this server run serves multi-room: GET /api/ui-config
 * ``multiroom`` (main.py — the routes are mounted at start, so a service
 * switched in Settings counts from the next restart, as /multiroom does).
 */
export const MULTIROOM_URL = '/multiroom';

/** Whether ui-config ``cfg`` says multi-room is served (an older server,
 *  without the key, or no answer: no links — never one that 404s). */
export function multiroomOn(cfg) {
  return !!cfg && cfg.multiroom === true;
}

/** Show or hide the entry points ``els`` (``hidden``, and display for the
 *  phone page, whose CSS has no [hidden] rule).  Returns ``on``. */
export function paintMultiroomEntries(on, els) {
  for (const el of els) {
    if (!el) continue;
    el.hidden = !on;
    if (el.style) el.style.display = on ? '' : 'none';
  }
  if (typeof document !== 'undefined' && document.documentElement) {
    document.documentElement.toggleAttribute('data-sb-multiroom', !!on);
  }
  return on;
}
