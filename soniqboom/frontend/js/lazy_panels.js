// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// What the desktop page does when a lazily loaded panel fails (lazy_load.js),
// and the Stations loader every entry point shares (the sidebar in app.js,
// the search box in search.js) — ONE instance of stations.js per page; the
// same for Home (home.js).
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

// Home (library.js showHome): the landing view, so app.js starts this load at
// boot when the page opens on Home.
export const loadHome = lazyModule('./home.js', { onFail: panelFailed('Home') });

// ── Idle preload of the panels that load later ──────────────────────────────
//
// preloadLater(): once the page has been up ``delayMs`` and is idle, the
// modules Settings, Track Info and Stations need beyond the boot's go into the
// HTTP cache — fetched one at a time at low priority, by the import map's
// content-hashed URL (the same URL the panel's import asks for; immutable, so
// that import is a cache hit).  Fetched, NOT imported and NOT <link
// rel=modulepreload>: a module fetch that fails stays failed in the page's
// module map (Chromium and WebKit never ask again, lazy_load.js), so a preload
// during a restart or a network drop would leave the panel unopenable until a
// reload — a failed fetch() leaves nothing behind.  Nothing runs: the panels'
// code is only parsed and run when they open.  Skipped with Data Saver or on
// 2G, and where import.meta.resolve is missing (the plain URL is another
// cache entry); waits while the audio is buffering; stops at the first
// failure.  sw.js precaches none of this (its /assets handler keeps what
// goes by).
// [preload-core:begin] — tests/js/lazy_preload_list.test.mjs runs this region
// The static import closure of admin.js, trackinfo.js and stations.js minus
// app.js's (kept equal to it by the test).
const PRELOAD_LATER = [
  'admin.js', 'restart.js', 'settings_forms.js', 'settings_log.js', 'settings_rows.js',
  'settings_search.js', 'settings_status.js', 'viz/cachecascade.js', 'viz/ftplanes.js',
  'viz/scanflow.js', 'subsonic_clients.js', 'phone_card.js', 'qr.js',
  'trackinfo.js', 'csdb_view.js', 'sidview/sid_regs.js', 'sidview/sid_view.js',
  'viz/signalchain.js', 'voices/mixer.js', 'voices/voices_tab.js',
  'stations.js', 'stations/dial.js', 'stations/live.js', 'stream_recovery.js',
];
const PRELOAD_BUSY_WAIT_MS = 1000;   // a look at ``busy`` every second …
const PRELOAD_BUSY_GIVE_UP = 120;    // … 2 min of waiting in all, then stop

// Fetch ``urls`` one by one into the HTTP cache (bodies read through, so the
// entry is complete).  ``env``: { fetch, busy, sleep }.  Resolves to the
// number warmed; stops at the first failure or when busy too long.
async function warmModules(urls, env) {
  let warmed = 0;
  let waits = 0;
  for (const url of urls) {
    while (env.busy()) {
      if (waits++ >= PRELOAD_BUSY_GIVE_UP) return warmed;
      await env.sleep(PRELOAD_BUSY_WAIT_MS);
    }
    try {
      const res = await env.fetch(url, { credentials: 'same-origin', priority: 'low' });
      if (!res.ok) return warmed;
      await res.arrayBuffer();
    } catch {
      return warmed;
    }
    warmed++;
  }
  return warmed;
}

// The data saver / 2G check (``navigator.connection``, where there is one).
function preloadAllowed(conn) {
  if (!conn) return true;
  if (conn.saveData) return false;
  return !/(^|-)2g$/.test(String(conn.effectiveType || ''));
}
// [preload-core:end]

let _preloadStarted = false;
export function preloadLater({ delayMs = 5000, busy = () => false } = {}) {
  if (_preloadStarted) return Promise.resolve(0);
  _preloadStarted = true;
  if (!preloadAllowed(navigator.connection) || typeof import.meta.resolve !== 'function') {
    return Promise.resolve(0);
  }
  let urls;
  try { urls = PRELOAD_LATER.map((rel) => import.meta.resolve(`./${rel}`)); } catch { return Promise.resolve(0); }
  const idle = (cb) => (typeof window.requestIdleCallback === 'function'
    ? window.requestIdleCallback(cb, { timeout: 2000 }) : setTimeout(cb, 0));
  return new Promise((resolve) => {
    setTimeout(() => idle(() => {
      warmModules(urls, {
        fetch: (...a) => fetch(...a),
        busy,
        sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
      }).then(resolve, () => resolve(0));
    }), delayMs);
  });
}
