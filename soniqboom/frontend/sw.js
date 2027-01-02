// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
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
 *       online, and the cached copy keeps us usable offline).  Offline, a
 *       page falls back to the cached copy of ITS shell only: `/m` to `/m`,
 *       `/multiroom` to `/multiroom`, `/` to `/` (_shellKey).
 *   - Everything else (`/api/*`, `/rest/*`) → network-only, untouched
 *   - A share link's page and embed (`/s/…`): never kept, and every request
 *       it makes goes to the network as if there were no worker
 *       (_fromSharePage) — its files are always the server's current ones.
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
const SHELL_VERSION = 'v346';   // the shell cache's version: bump it by the rules above
const SHELL_CACHE = `soniqboom-shell-${SHELL_VERSION}`;
// Downloaded-for-offline audio lives in a STABLE (un-versioned) cache so it
// survives shell upgrades — the activate cleanup only reaps `soniqboom-shell-*`.
const OFFLINE_AUDIO_CACHE = 'soniqboom-offline-audio';

// Precache: entry-point HTML + the critical-path JS modules and the main CSS.
// This way a cold first visit warms the cache for the next reload
// (offline-instant on visit #2).  The files are listed by their bare paths;
// install precaches the content-hashed URL the served shell names for each
// (_shellModuleUrls: its import map, its stylesheet links) — the URL a page
// actually loads.
const SHELL_PRECACHE = [
  '/',
  // NOTE: ``/m`` is NOT in this list: a desktop install has no use for the
  // phone page.  Where ``/`` answers with the phone page (a phone, or the
  // phone page pinned), install precaches that page instead of this list
  // (_phoneShellUrls); the phone page also names the files it loaded
  // (CACHE_PAGE, below).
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
  '/assets/js/playlist/sidebar_drop.js',  // (playlist.js imports it: a drop on a sidebar playlist)
  '/assets/js/update_notice.js',
  '/assets/js/settings_link.js',  // (app.js and library.js import it)
  '/assets/js/routes.js',         // (app.js, library.js and trackinfo.js import it: the views' addresses)
  '/assets/js/settings_open.js',  // (app.js, library.js and health.js import it)
  '/assets/js/home.js',          // (Home: the landing view)
  '/assets/js/shelf.js',
  '/assets/js/home_model.js',
  '/assets/js/view_scope.js',
  '/assets/js/open_on.js',
  '/assets/js/ti_tabs.js',        // (home.js imports it: the Start-here tiles' tabs)
  '/assets/js/sid-wasm-player.js',  // (ti_tabs.js and player.js import it)
  '/assets/js/vu/vumr.js',        // (sid-wasm-player.js and player.js import it)
  '/assets/js/radio_session.js',  // (app.js and home.js import it: the radio plates)
  '/assets/js/player/voices_keys.js',  // (app.js imports it: the bar's VOICES · PIANO / PATTERN keys)
  '/assets/js/player/live_wave.js',    // (app.js and stations/live.js import it: a station's live wave)
  '/assets/js/stars.js',           // (app.js imports it: ♥)
  '/assets/js/offline_audio.js',   // (app.js imports it)
  '/assets/js/scope_key.js',       // (library.js imports it: the View switch)
  '/assets/js/browse_sort.js',     // (library.js imports it: the album sorts)
  '/assets/js/genre_list.js',      // (library.js imports it: Genres)
  '/assets/js/phone_card.js',     // (home.js: the phone card; first_run.js)
  '/assets/js/qr.js',             // (phone_card.js imports it)
  '/assets/js/subsonic_clients.js',  // (phone_card.js imports it)
  '/assets/js/app_password.js',    // (Settings › Subsonic: the app password)
  '/assets/js/first_run.js',      // (home.js: a new server's first start)
  '/assets/css/shelf.css',
  '/assets/css/home-styles.css',
  '/assets/css/home-retro.css',
  '/assets/css/phone-card.css',
  '/assets/css/first-run.css',
];

// The served shell names every JS module by a content-hashed URL (its import
// map: ``"/assets/js/player.js": "/assets/js/player.js?v=<hash>"``) and every
// stylesheet too (``<link rel="stylesheet" href="/assets/css/app.css?v=<hash>">``)
// — the URLs a page loads.  The precache takes those for the precached files
// (the bare path when the shell names none).
async function _shellModuleUrls(cache) {
  let imports = {};
  try {
    const res = await fetch(new Request('/', { cache: 'reload', credentials: 'same-origin' }));
    // (only the page itself: with sb_ui=mobile pinned the server redirects /
    // to /m, and a redirected answer can't stand in for / offline)
    if (res && res.status === 200 && !res.redirected) {
      await cache.put('/', res.clone());
      const html = await res.text();
      const m = /<script type="importmap">([\s\S]*?)<\/script>/.exec(html);
      if (m) imports = { ...((JSON.parse(m[1]) || {}).imports || {}) };
      // (the stylesheets: by their hashed link — not in the import map)
      for (const l of html.matchAll(/["'](\/assets\/css\/[^"'?]+\.css)\?v=([A-Za-z0-9_.-]+)["']/g)) {
        imports[l[1]] = `${l[1]}?v=${l[2]}`;
      }
    } else if (res && res.redirected) {
      await cache.delete('/');             // (an earlier install's redirected copy)
      // ``/`` sends this browser to the phone page: that page is the one to keep.
      if (new URL(res.url).pathname === '/m') return _phoneShellUrls(cache);
    }
  } catch (_) { imports = {}; }
  return SHELL_PRECACHE.filter((u) => u !== '/').map((u) => imports[u] || u);
}

// Install where ``/`` redirects to the phone page: ``/m`` is kept (asked for
// itself — a redirected answer can't stand in for a page), with the files its
// HTML names by their hashed URLs (stylesheets, the entry module, the cast
// picker); the modules the entry imports are named by the page (CACHE_PAGE).
// ``/`` keeps that redirect: offline, ``/`` goes on to the kept phone page.
// The desktop files are not fetched.
async function _phoneShellUrls(cache) {
  const urls = [];
  try {
    const res = await fetch(new Request('/m', { cache: 'reload', credentials: 'same-origin' }));
    if (res && res.status === 200 && !res.redirected) {
      await cache.put('/m', res.clone());
      await cache.put('/', Response.redirect(new URL('/m', self.location.origin).href, 302));
      // (the page's own links, not its import map: that names every module)
      const html = (await res.text()).replace(/<script type="importmap">[\s\S]*?<\/script>/g, '');
      for (const l of html.matchAll(/["'](\/assets\/(?:js|css)\/[^"'?]+\.(?:js|css))\?v=([A-Za-z0-9_.-]+)["']/g)) {
        urls.push(`${l[1]}?v=${l[2]}`);
      }
    }
  } catch (_) { /* nothing kept: the page names its files once it runs */ }
  return [...new Set(urls)];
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
  // The phone page posts it by itself (js/mobile/offline_shell.js) while it is
  // idle: taken only while no other page is open that a change of worker
  // under it would leave running old files (_skipWaitingFor).
  if (e.data && e.data.type === 'SKIP_WAITING') e.waitUntil(_skipWaitingFor(e.source));
  // A track was downloaded for offline or removed (app.js downloadTrack /
  // removeDownload): the set of offline track ids is read again.
  if (e.data && e.data.type === 'OFFLINE_AUDIO_CHANGED') e.waitUntil(_loadOfflineIds());
  // The phone page (js/mobile/offline_shell.js) names the files it loaded:
  // they and its page are kept, so a start without the server finds them.
  if (e.data && e.data.type === 'CACHE_PAGE') e.waitUntil(_cachePage(e.source, e.data.urls));
});

// A waiting worker takes over when the page that asks may decide it: the
// desktop page asks when its user accepts the update (its banner's Refresh);
// the phone page asks by itself, so it is heard only while every open window
// is a phone page or a share page (_phoneMayUpdate): a desktop tab keeps its
// own banner flow (and its files) until its user accepts; with any other page
// open (rooms, manual…) the update waits until that page is closed.
async function _skipWaitingFor(source) {
  let from = null;
  try { from = new URL(source.url).pathname; } catch (_) { from = null; }
  if (from !== null && _shellKey(from) === '/m') {
    let urls = null;
    try {
      // (uncontrolled windows too: activate claims them)
      urls = (await self.clients.matchAll({ type: 'window', includeUncontrolled: true })).map((c) => c.url);
    } catch (_) { urls = null; }
    if (!urls || !_phoneMayUpdate(urls)) return;
  }
  await self.skipWaiting();
}

// Keep the page a window shows (its shell's copy, when there is none yet) and
// the hashed files it loaded that aren't kept yet.  Only the shells' own
// files: ``/assets/js`` and ``/assets/css`` URLs with their ``?v=`` hash —
// never an ``/api`` answer (per-user data stays out of Cache Storage).
async function _cachePage(source, list) {
  // (a newer version took over and removed this one's cache: not made again)
  if (!(await caches.has(SHELL_CACHE))) return;
  const cache = await caches.open(SHELL_CACHE);
  let shell = null;
  try { shell = _shellKey(new URL(source.url).pathname); } catch (_) { shell = null; }
  if (shell && !(await cache.match(shell))) {
    try {
      const res = await fetch(new Request(shell, { credentials: 'same-origin' }));
      if (res && res.status === 200 && !res.redirected) await cache.put(shell, res);
    } catch (_) { /* offline: nothing to keep */ }
  }
  const have = new Set((await cache.keys()).map((k) => k.url));
  const add = _pageAssetUrls(list, self.location.origin).filter((u) => !have.has(u));
  const done = await Promise.allSettled(add.map((u) => cache.add(new Request(u, { credentials: 'same-origin' }))));
  const kept = add.filter((u, i) => done[i].status === 'fulfilled');
  if (kept.length) await _dropOtherVersionsOf(cache, kept.map((u) => new URL(u)));
}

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
    // Reap older shell caches — SHELL_VERSION bump wipes them clean — after
    // taking over what they kept that this version lacks (_carryOver).
    const names = await caches.keys();
    const older = names.filter(n => n.startsWith('soniqboom-shell-') && n !== SHELL_CACHE);
    try { await _carryOver(older); } catch (_) { /* best effort */ }
    await Promise.all(older.map(n => caches.delete(n)));
    await self.clients.claim();
    await _loadOfflineIds();
  })());
});

// A new version keeps what an older one kept and it lacks: the shell pages
// this version has no copy of, and of the hashed files (a ``?v=`` copy holds
// that hash's bytes) only
//   * one a carried page names (its import map, its links) — that page, shown
//     offline, finds every file it asks for — and
//   * one of a file this version keeps no copy of at all (a module cached on
//     use), the newest such copy.
// Never another older hash of a file this version keeps: those would pile up
// at every version (each carried again by the next).  The page that named its
// files to the older version (CACHE_PAGE) names them again only when it loads
// again — until then a start without the server still finds them.
async function _carryOver(olderNames) {
  if (!olderNames.length) return;
  const cache = await caches.open(SHELL_CACHE);
  const have = new Set();
  const havePaths = new Set();
  for (const k of await cache.keys()) {
    const u = new URL(k.url);
    have.add(u.href);
    havePaths.add(u.pathname);
  }
  const named = new Set();
  const files = [];
  // (the newest older cache first, and in each the newest copies first)
  for (const name of [...olderNames].reverse()) {
    const old = await caches.open(name);
    for (const k of (await old.keys()).reverse()) {
      const u = new URL(k.url);
      if (_shellKey(u.pathname) !== null) {
        if (have.has(u.href)) continue;
        const res = await old.match(k);
        if (!res) continue;
        try {
          for (const n of _pageNamedUrls(await res.clone().text(), self.location.origin)) named.add(n);
        } catch (_) { /* an unreadable page names nothing */ }
        await cache.put(k, res);
        have.add(u.href);
      } else if (/^\/assets\/(?:js|css)\//.test(u.pathname) && u.searchParams.has('v')) {
        files.push([old, k, u]);
      }
    }
  }
  for (const [old, k, u] of files) {
    if (have.has(u.href) || (!named.has(u.href) && havePaths.has(u.pathname))) continue;
    const res = await old.match(k);
    if (!res) continue;
    await cache.put(k, res);
    have.add(u.href);
    havePaths.add(u.pathname);
  }
}

// A module or stylesheet cached under a new content hash replaces its older
// versions (the shell cache would otherwise keep every hash until
// SHELL_VERSION changes).
async function _dropOtherVersions(cache, url) {
  const keys = await cache.keys();
  await Promise.all(keys.map((k) => {
    const u = new URL(k.url);
    return (u.pathname === url.pathname && u.search !== url.search) ? cache.delete(k) : null;
  }));
}
// Whether the cache holds ``url``'s file under another ``?v=`` with exactly
// the bytes of ``res`` (read only when there is such a copy).
async function _keptElsewhere(cache, url, res) {
  const others = (await cache.keys()).filter((k) => {
    const u = new URL(k.url);
    return u.pathname === url.pathname && u.search !== url.search;
  });
  if (!others.length) {
    if (res.body) res.body.cancel().catch(() => {});
    return false;
  }
  const a = new Uint8Array(await res.arrayBuffer());
  for (const k of others) {
    const hit = await cache.match(k);
    if (!hit) continue;
    const b = new Uint8Array(await hit.arrayBuffer());
    if (a.length === b.length && a.every((x, n) => x === b[n])) return true;
  }
  return false;
}
// The same for several new URLs at once (one read of the keys).
async function _dropOtherVersionsOf(cache, urls) {
  const keep = new Map(urls.map((u) => [u.pathname, u.search]));
  const keys = await cache.keys();
  await Promise.all(keys.map((k) => {
    const u = new URL(k.url);
    return (keep.has(u.pathname) && keep.get(u.pathname) !== u.search) ? cache.delete(k) : null;
  }));
}

// [shell-fallback:begin] pure (tests/js/sw_fallback.test.mjs runs the whole worker)
// The shell a page belongs to: the cached copy an offline navigation may fall
// back to.  Each page falls back to its OWN shell only — the phone page never
// to the desktop page (nor the rooms page to either): each shell's scripts
// expect their own page.  null: not a shell route.
function _shellKey(path) {
  if (path === '/m' || path.startsWith('/m/')) return '/m';
  if (path === '/multiroom' || path.startsWith('/multiroom/')) return '/multiroom';
  return path === '/' ? '/' : null;
}
// A share link's page or embed (``/s/…``): the worker keeps its hands off.
function _sharePath(path) {
  return path === '/s' || path.startsWith('/s/');
}
// Whether the phone page may make a waiting worker take over: every open
// window (``urls``) is a phone page or a share page.
function _phoneMayUpdate(urls) {
  return urls.every((raw) => {
    let p;
    try { p = new URL(raw).pathname; } catch (_) { return false; }
    return _shellKey(p) === '/m' || _sharePath(p);
  });
}
// The hashed files a kept page names: its import map's and its links' quoted
// ``/assets/js|css/…?v=<hash>`` URLs, absolute.
function _pageNamedUrls(html, origin) {
  const out = new Set();
  for (const m of String(html).matchAll(/["'](\/assets\/(?:js|css)\/[^"'?\s]+\.(?:js|css)\?v=[A-Za-z0-9_.-]+)["']/g)) {
    out.add(new URL(m[1], origin).href);
  }
  return out;
}
// The files a page names to keep (CACHE_PAGE): this origin's ``/assets/js`` and
// ``/assets/css`` files with a ``?v=`` hash, each once, at most 600.
function _pageAssetUrls(list, origin) {
  const out = new Set();
  for (const raw of Array.isArray(list) ? list : []) {
    if (typeof raw !== 'string' || out.size >= 600) continue;
    let u;
    try { u = new URL(raw, origin); } catch (_) { continue; }
    if (u.origin !== origin || u.hash || !/^\/assets\/(?:js|css)\/[A-Za-z0-9_./-]+\.(?:js|css)$/.test(u.pathname)
        || u.pathname.includes('..')) continue;
    const v = u.searchParams.get('v');
    if (!v || [...u.searchParams.keys()].length !== 1) continue;
    out.add(u.href);
  }
  return [...out];
}
// [shell-fallback:end]

// Whether a request comes from a share page (``/s/…``): its window (by the
// fetch's clientId; known per window once found), else its referrer (the
// page's own links — a module imported by a module names that module).
// A file a web worker asks for (``/assets/js/…-worker.js``: importScripts, the
// WASM) is answered at once, without asking for its client: ``clients.get`` of
// a worker that is still starting answers only once it has started (Firefox),
// and the worker starts only once it has the file.  Share pages use no worker.
// Any other client that isn't known within SHARE_ASK_MS is taken for no share
// page: a file never waits on the question for good.
const SHARE_ASK_MS = 1500;
const _shareClients = new Map();          // clientId → Promise<boolean>
function _fromSharePage(e) {
  try {
    if (e.request.referrer) {
      const from = new URL(e.request.referrer).pathname;
      if (_sharePath(from)) return Promise.resolve(true);
      if (/^\/assets\/js\/(?:[^/]+\/)*[^/]+-worker\.js$/.test(from)) return Promise.resolve(false);
    }
  } catch (_) { /* no usable referrer */ }
  const id = e.clientId;
  if (!id || !self.clients || typeof self.clients.get !== 'function') return Promise.resolve(false);
  const known = _shareClients.get(id);
  if (known) return known;
  let timer = null;
  const late = new Promise((done) => { timer = setTimeout(() => done(null), SHARE_ASK_MS); });
  const p = Promise.race([self.clients.get(id), late]).then((c) => {
    clearTimeout(timer);
    if (!c) { _shareClients.delete(id); return false; }   // (not known yet: asked again next time)
    return _sharePath(new URL(c.url).pathname);
  }).catch(() => { clearTimeout(timer); _shareClients.delete(id); return false; });
  if (_shareClients.size >= 200) _shareClients.delete(_shareClients.keys().next().value);
  _shareClients.set(id, p);
  return p;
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
    // Content-versioned assets (``?v=`` — app.css, app.js, cast_picker.js…)
    // are IMMUTABLE per URL: a content change ships a NEW url, so a cache hit
    // is served straight from cache with NO background revalidation —
    // dropping a redundant network round-trip on every load.  (Every JS
    // module and every stylesheet is versioned: the served shells name each
    // by its content hash.)  Anything unversioned (icons, a bare URL) keeps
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
      // (a share page's files: from the network, never from or into the cache)
      if (await _fromSharePage(e)) return fetch(req);
      const cache = await caches.open(SHELL_CACHE);
      const hit = await cache.match(key);
      if (versioned && hit) return hit;   // immutable — cache-first, no revalidate
      // Background refresh — don't block the response on it.
      const fetchAndUpdate = fetch(req).then(res => {
        if (res && res.status === 200) {
          const copy = res.clone();
          const hashed = versioned && /^\/assets\/(js|css)\//.test(path);
          const probe = hashed ? res.clone() : null;
          (async () => {
            // A tab a newer version took over without a reload asks its page's
            // older ``?v=``; the server answers the file's current bytes.  The
            // same bytes kept under another ``?v=``: that copy stays, and
            // nothing is kept under the older hash.
            if (hashed && await _keptElsewhere(cache, url, probe)) {
              if (copy.body) copy.body.cancel().catch(() => {});
              return;
            }
            await cache.put(key, copy);
            if (hashed) await _dropOtherVersions(cache, url);
          })().catch(() => {});
        }
        return res;
      }).catch(() => null);
      if (hit) return hit;
      // (no copy and no network: a failed load, never a null answer)
      return (await fetchAndUpdate) || Response.error();
    })());
    return;
  }

  // Shell HTML routes: network-first with cached fallback (so a fresh
  // deploy is picked up online, and an offline reload still works).
  if (path === '/' || path === '/m' || path.startsWith('/m/') ||
      path === '/multiroom' || path.startsWith('/multiroom/')) {
    e.respondWith((async () => {
      // Offline: this URL's copy, else its own shell's (never another shell's).
      const kept = async () => {
        const cache = await caches.open(SHELL_CACHE);
        return await cache.match(req) || await cache.match(_shellKey(path));
      };
      try {
        const res = await fetch(req);
        if (res && res.status === 200) {
          const cache = await caches.open(SHELL_CACHE);
          cache.put(req, res.clone());
        }
        // (a reverse proxy's error page while SoniqBoom is down: the kept page)
        if (res && [502, 503, 504].includes(res.status)) return (await kept()) || res;
        return res;
      } catch {
        const hit = await kept();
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
