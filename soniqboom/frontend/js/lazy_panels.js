// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the desktop page does when a lazily loaded panel fails (lazy_load.js),
// and the Stations loader every entry point shares (the sidebar in app.js,
// the search box in search.js) — ONE instance of stations.js per page.
import { lazyModule } from './lazy_load.js';
import { Toast } from './utils.js';

// Ask the service worker to look for a new version now (its "new version"
// banner, app.js, comes up when there is one).
export function lookForUpdate() {
  try {
    navigator.serviceWorker?.getRegistration?.('/')
      .then((reg) => reg?.update())
      .catch(() => {});
  } catch (_) { /* no service worker here */ }
}

// onFail for lazyModule: a load somebody asked for is told, with Reload —
// one toast per panel per 30 s; a background (quiet) load only logs.  Either
// way, look for a new version: a server that moved on under this page is a
// cause a retry can't cure.
const _toldAt = new Map();
export function panelFailed(what) {
  return (err, { quiet, exhausted }) => {
    console.warn(`${what} couldn't load:`, err);
    lookForUpdate();
    if (quiet) return;
    const now = Date.now();
    if (now - (_toldAt.get(what) || 0) < 30000) return;
    _toldAt.set(what, now);
    Toast.action(exhausted ? `${what} couldn't load. Reload the page to use it.`
                           : `${what} couldn't load. Try again, or reload the page.`,
                 'Reload', () => location.reload());
  };
}

export const loadStations = lazyModule('./stations.js', {
  pick: (m) => m.Stations, onFail: panelFailed('Stations'),
});
