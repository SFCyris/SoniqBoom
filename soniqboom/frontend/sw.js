// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Service Worker — offline-instant shell.
 *
 * Caches the static UI (index.html / app.js / CSS / mobile shell) so a
 * second visit to a running SoniqBoom paints in ~50 ms instead of the
 * ~600 ms first-visit cost.  Track data + audio streams + admin APIs
 * always pass through to the network — only the immutable shell is
 * served from cache.
 *
 * Cache strategy:
 *   - `/assets/css/...`, `/assets/js/...`, `/assets/icons/...` →
 *       cache-first with stale-while-revalidate background update
 *   - `/`, `/m`, `/multiroom` and their assets → network-first with
 *       cached fallback (so a fresh HTML edit is picked up immediately
 *       online, and the cached copy keeps us usable offline)
 *   - Everything else (`/api/*`, `/rest/*`) → network-only, untouched
 *
 * Cache name is keyed by version so a SW update wipes the old shell
 * cleanly.  Bump SHELL_VERSION when you change which files are in the
 * shell precache list, OR when the cache key derivation changes; you
 * don't need to bump for normal file edits because the cache-busting
 * `?v=N` query strings in app.js's imports already invalidate per-file.
 */

// NOTE: bump SHELL_VERSION whenever the precache list changes, the cache
// strategy below changes, or app.js's `?v=N` cache-buster rolls over.  A
// future improvement is to inject this version string at server-build
// time so it auto-tracks the app.js version — until then, edit by hand.
const SHELL_VERSION = 'v337';   // the shell cache's version: bump it by the rules above
const SHELL_CACHE = `soniqboom-shell-${SHELL_VERSION}`;
// Downloaded-for-offline audio lives in a STABLE (un-versioned) cache so it
// survives shell upgrades — the activate cleanup only reaps `soniqboom-shell-*`.
const OFFLINE_AUDIO_CACHE = 'soniqboom-offline-audio';

// Precache: entry-point HTML + the critical-path JS modules and the main CSS.
// This way a cold first visit warms the cache for the next reload
// (offline-instant on visit #2).  The modules are listed by their bare paths;
// install precaches the content-hashed URL the served shell's import map names
// for each (_shellModuleUrls) — the URL a page actually loads.
const SHELL_PRECACHE = [
  '/',
  // NOTE: ``/m`` is deliberately NOT precached.  Fetching it during SW
  // install would pin desktop browsers to the mobile shell (the route used
  // to set a sticky sb_ui=mobile cookie; even without that, precaching the
  // mobile shell on a desktop install is wasted work).  The mobile shell is
  // cached on first real visit by the network-first navigation handler.
  '/assets/css/app.css',
  '/assets/js/player.js',
  '/assets/js/equalizer.js',
  '/assets/js/library.js',
  '/assets/js/cover_status.js',
  '/assets/js/lib_sync.js',
  '/assets/js/vlist.js',
  '/assets/js/tunes.js',
  '/assets/js/offline.js',
  '/assets/js/health.js',
  '/assets/js/utils.js',
  '/assets/js/queue.js',
  '/assets/js/share_link.js',   // (library.js imports it)
  '/assets/js/channels.js',     // (Channels: loaded on use by playlist.js / admin.js)
  '/assets/js/update_notice.js',
];

// The served shell names every JS module by a content-hashed URL (its import
// map: ``"/assets/js/player.js": "/assets/js/player.js?v=<hash>"``) — the URLs
// a page loads.  The precache takes those for the precached modules (the bare
// path when the shell has no map).
async function _shellModuleUrls(cache) {
  let imports = {};
  try {
    const res = await fetch(new Request('/', { cache: 'reload', credentials: 'same-origin' }));
    // (only the page itself: with sb_ui=mobile pinned the server redirects /
    // to /m, and a redirected answer can't stand in for / offline)
    if (res && res.status === 200 && !res.redirected) {
      await cache.put('/', res.clone());
      const m = /<script type="importmap">([\s\S]*?)<\/script>/.exec(await res.text());
      if (m) imports = (JSON.parse(m[1]) || {}).imports || {};
    } else if (res && res.redirected) {
      await cache.delete('/');             // (an earlier install's redirected copy)
    }
  } catch (_) { imports = {}; }
  return SHELL_PRECACHE.filter((u) => u !== '/').map((u) => imports[u] || u);
}

self.addEventListener('install', (e) => {
  e.waitUntil((async () => {
    const cache = await caches.open(SHELL_CACHE);
    // Best-effort precache — a missing entry shouldn't abort install.
    const urls = await _shellModuleUrls(cache);
    await Promise.allSettled(
      urls.map(url => cache.add(new Request(url, { cache: 'reload' }))),
    );
    await Promise.allSettled(urls.filter((u) => u.includes('?v='))
      .map((u) => _dropOtherVersions(cache, new URL(u, self.location.origin))));
    // NOTE: we deliberately do NOT self.skipWaiting() here.  An UPDATE (a new
    // SW found while an old one still controls open tabs) now goes to the
    // "waiting" state, and app.js surfaces a "new version — refresh" prompt;
    // the new SW activates only once the user accepts (via the SKIP_WAITING
    // message below).  The first-ever install still activates immediately
    // (nothing is controlling the clients yet), so cold visits are unaffected.
    // This makes an update apply on ONE reload (the prompt's Refresh) instead
    // of the old skipWaiting flow that needed a second manual reload.
  })());
});

// app.js posts this when the user clicks "Refresh" on the update prompt.
self.addEventListener('message', (e) => {
  if (e.data && e.data.type === 'SKIP_WAITING') self.skipWaiting();
  // A track was downloaded for offline or removed (app.js downloadTrack /
  // removeDownload): the set of offline track ids is read again.
  if (e.data && e.data.type === 'OFFLINE_AUDIO_CHANGED') e.waitUntil(_loadOfflineIds());
});

// The track ids downloaded for offline (``/api/stream/<id>`` in the offline
// audio cache), known synchronously in the fetch handler: a stream request
// for any OTHER track is not intercepted at all — the browser plays it from
// the network as if there were no service worker.  (Intercepting every
// stream request made the browser report each request a page cancels — the
// player re-requesting a growing render — as a service-worker failure.)
// ``null`` until read: then only a request the page marks (``dl=1``) is.
let _offlineIds = null;
async function _loadOfflineIds() {
  try {
    const cache = await caches.open(OFFLINE_AUDIO_CACHE);
    const keys = await cache.keys();
    _offlineIds = new Set(keys.map(r => {
      const m = /\/api\/stream\/([^/?#]+)/.exec(new URL(r.url).pathname);
      return m ? decodeURIComponent(m[1]) : null;
    }).filter(Boolean));
  } catch (_) {
    _offlineIds = null;
  }
}
_loadOfflineIds();

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    // Reap older shell caches — SHELL_VERSION bump wipes them clean.
    const names = await caches.keys();
    await Promise.all(
      names
        .filter(n => n.startsWith('soniqboom-shell-') && n !== SHELL_CACHE)
        .map(n => caches.delete(n)),
    );
    await self.clients.claim();
    await _loadOfflineIds();
  })());
});

// A module cached under a new content hash replaces its older versions (the
// shell cache would otherwise keep every hash until SHELL_VERSION changes).
async function _dropOtherVersions(cache, url) {
  const keys = await cache.keys();
  await Promise.all(keys.map((k) => {
    const u = new URL(k.url);
    return (u.pathname === url.pathname && u.search !== url.search) ? cache.delete(k) : null;
  }));
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  // Only handle same-origin requests — third-party resources (CDN
  // fonts etc.) pass through untouched.
  if (url.origin !== self.location.origin) return;

  const path = url.pathname;

  // Offline audio: serve a downloaded track from the offline cache (works both
  // online and off). Only the exact /api/stream/<id> audio URL is considered —
  // status/cancel sub-endpoints fall through. A cache MISS goes straight to the
  // network, so tracks that aren't downloaded stream exactly as before.
  const streamId = /^\/api\/stream\/([^/]+)$/.exec(path);
  if (streamId) {
    const id = decodeURIComponent(streamId[1]);
    const online = self.navigator ? self.navigator.onLine !== false : true;
    // Online, only a downloaded track's default tune is served from here: one
    // the page marks (``dl=1``) or this worker knows.  Everything else — also
    // before the set is read — goes to the network untouched.  A tune of a
    // multi-tune file (``subsong``) is never the download (its default tune).
    const sub = url.searchParams.has('subsong');
    const downloaded = url.searchParams.get('dl') === '1'
      || (_offlineIds !== null && _offlineIds.has(id));
    if (online && (sub || !downloaded)) return;                          // network, untouched
    // (The match ignores the query: ``dl``, ``path`` and the page id ``pg`` —
    // one per page load, player.js — never split the download's cache key.)
    // A request the page cancelled (it re-requests a growing render) needs no
    // answer: a quiet one, never a failed respondWith.
    const quiet = () => new Response(null, { status: 499, statusText: 'Cancelled' });
    e.respondWith(
      caches.open(OFFLINE_AUDIO_CACHE)
        .then(c => (sub ? null : c.match(req, { ignoreSearch: true })))
        .then(hit => hit || fetch(req))
        .catch(() => (req.signal && req.signal.aborted ? quiet() : fetch(req)))
        .catch(() => (req.signal && req.signal.aborted ? quiet() : Response.error())),
    );
    return;
  }

  // Never cache data / streams / live admin endpoints.
  if (path.startsWith('/api/') ||
      path.startsWith('/rest/') ||
      path.startsWith('/admin/')) {
    return;
  }

  // Static asset path.
  if (path.startsWith('/assets/')) {
    // Content-versioned assets (``?v=N`` cache-busters — app.css, app.js,
    // cast_picker.js…) are IMMUTABLE per URL: a content change ships a NEW url,
    // so a cache hit is served straight from cache with NO background
    // revalidation — dropping a redundant network round-trip on every load.
    // (Every JS module is versioned: the served shells name each by its
    // content hash.)  Anything unversioned (icons, a bare URL) keeps
    // stale-while-revalidate as its between-SHELL_VERSION freshness net.
    const versioned = url.searchParams.has('v');
    // A page's retry of a failed module import (lazy_load.js retryUrl adds
    // ``try=N``) is the same file: kept under its URL without ``try``, so the
    // next page load (which asks for that URL) finds it.
    let key = req;
    if (url.searchParams.has('try')) {
      url.searchParams.delete('try');
      key = url.href;
    }
    e.respondWith((async () => {
      const cache = await caches.open(SHELL_CACHE);
      const hit = await cache.match(key);
      if (versioned && hit) return hit;   // immutable — cache-first, no revalidate
      // Background refresh — don't block the response on it.
      const fetchAndUpdate = fetch(req).then(res => {
        if (res && res.status === 200) {
          cache.put(key, res.clone())
            .then(() => (versioned && path.startsWith('/assets/js/') ? _dropOtherVersions(cache, url) : null))
            .catch(() => {});
        }
        return res;
      }).catch(() => null);
      return hit || fetchAndUpdate || fetch(req);
    })());
    return;
  }

  // Shell HTML routes: network-first with cached fallback (so a fresh
  // deploy is picked up online, and an offline reload still works).
  if (path === '/' || path === '/m' || path.startsWith('/m/') ||
      path === '/multiroom' || path.startsWith('/multiroom/')) {
    e.respondWith((async () => {
      try {
        const res = await fetch(req);
        if (res && res.status === 200) {
          const cache = await caches.open(SHELL_CACHE);
          cache.put(req, res.clone());
        }
        return res;
      } catch {
        const cache = await caches.open(SHELL_CACHE);
        const hit = await cache.match(req) || await cache.match('/');
        if (hit) return hit;
        return new Response('Offline — SoniqBoom is unreachable.', {
          status: 503, headers: { 'Content-Type': 'text/plain' },
        });
      }
    })());
    return;
  }

  // Everything else: pass through unchanged.
});
