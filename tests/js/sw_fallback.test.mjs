// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// sw.js offline: a page falls back to the cached copy of ITS OWN shell only
// (/m → /m, /multiroom → /multiroom, / → /) — never the phone page to the
// desktop page.  Install where / redirects to the phone page keeps /m and the
// files its HTML names (not the desktop files); the phone page's CACHE_PAGE
// keeps the hashed files it loaded; no /api answer is ever kept.  The REAL
// sw.js runs here, with stand-ins for the worker's globals.
// Run: node --test tests/js/sw_fallback.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const SW_FILE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/sw.js');
const SRC = readFileSync(SW_FILE, 'utf8');
const ORIGIN = 'http://sb.test:8080';
const abs = (u) => new URL(typeof u === 'string' ? u : u.url, ORIGIN).href;

class Req extends Request {
  constructor(u, o) { super(typeof u === 'string' ? abs(u) : u, o); }
}

const html = (s) => new Response(s, { status: 200, headers: { 'Content-Type': 'text/html' } });
const offline = async () => { throw new TypeError('Failed to fetch'); };

function loadSW(fetchImpl = offline, { windows = [], hung = [] } = {}) {
  const listeners = {};
  const skips = [];
  // the browser's windows: { id, url } (clients.get / clients.matchAll);
  // ``hung``: ids clients.get never answers for (Firefox: a worker still starting)
  const wins = windows;
  const store = new Map();
  const fetched = [];
  let impl = fetchImpl;
  const doFetch = (r, o) => { fetched.push(abs(r)); return impl(abs(r), o); };
  const makeCache = (m) => ({
    async match(r) { if (r == null) return undefined; const hit = m.get(abs(r)); return hit ? hit.clone() : undefined; },
    async put(r, res) { m.set(abs(r), res); },
    async add(r) {
      const res = await doFetch(r);
      if (!res || !res.ok) throw new TypeError('add failed');
      m.set(abs(r), res);
    },
    async keys() { return [...m.keys()].map((u) => new Request(u)); },
    async delete(r) { return m.delete(abs(r)); },
  });
  const caches = {
    async open(n) { if (!store.has(n)) store.set(n, new Map()); return makeCache(store.get(n)); },
    async keys() { return [...store.keys()]; },
    async has(n) { return store.has(n); },
    async delete(n) { return store.delete(n); },
  };
  const self = {
    location: new URL(`${ORIGIN}/sw.js`),
    navigator: { onLine: false },
    addEventListener: (t, f) => { listeners[t] = f; },
    skipWaiting() { skips.push(1); return Promise.resolve(); },
    clients: {
      claim: async () => {},
      get: async (id) => { if (hung.includes(id)) return new Promise(() => {}); const w = wins.find((x) => x.id === id); return w ? { id: w.id, url: abs(w.url) } : undefined; },
      matchAll: async (o) => {
        assert.ok(o && o.includeUncontrolled && o.type === 'window', 'all windows, controlled or not');
        return wins.map((w) => ({ id: w.id, url: abs(w.url) }));
      },
    },
  };
  const named = (n) => { if (!store.has(n)) store.set(n, new Map()); return store.get(n); };
  new Function('self', 'caches', 'fetch', 'Request', SRC)(self, caches, doFetch, Req);
  const shellName = [...SRC.matchAll(/const SHELL_VERSION = '(v\d+)'/g)][0][1];
  const shell = () => { const n = `soniqboom-shell-${shellName}`; if (!store.has(n)) store.set(n, new Map()); return store.get(n); };
  const nav = async (p, { clientId = '', referrer } = {}) => {
    let out = null;
    const request = new Request(abs(p), referrer ? { referrer: abs(referrer) } : undefined);
    listeners.fetch({ request, clientId, respondWith: (x) => { out = x; }, waitUntil() {} });
    return out ? await out : null;
  };
  const extend = async (type, ev) => {
    const waits = [];
    listeners[type]({ ...ev, waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);
  };
  const goOffline = () => { impl = offline; };
  return { shell, nav, extend, fetched, store, goOffline, named, skips, wins, setFetch: (f) => { impl = f; } };
}

test('offline /m with only the desktop page kept: never the desktop page', async () => {
  const sw = loadSW();
  sw.shell().set(abs('/'), html('DESKTOP'));
  const res = await sw.nav('/m');
  assert.notEqual(await res.text(), 'DESKTOP', 'the phone page fell back to the desktop page');
  assert.equal(res.status, 503);
});

test('offline /m (and a /m/… address) gets the kept phone page', async () => {
  const sw = loadSW();
  sw.shell().set(abs('/'), html('DESKTOP'));
  sw.shell().set(abs('/m'), html('PHONE'));
  assert.equal(await (await sw.nav('/m')).text(), 'PHONE');
  assert.equal(await (await sw.nav('/m/settings')).text(), 'PHONE');
  assert.equal(await (await sw.nav('/m?x=1')).text(), 'PHONE');
});

test('offline /multiroom: its own page or nothing; / gets / only', async () => {
  const sw = loadSW();
  sw.shell().set(abs('/'), html('DESKTOP'));
  assert.equal((await sw.nav('/multiroom')).status, 503);
  sw.shell().set(abs('/multiroom'), html('ROOMS'));
  assert.equal(await (await sw.nav('/multiroom/kitchen')).text(), 'ROOMS');
  assert.equal(await (await sw.nav('/')).text(), 'DESKTOP');
  const sw2 = loadSW();
  sw2.shell().set(abs('/m'), html('PHONE'));
  assert.equal((await sw2.nav('/')).status, 503, '/ never falls back to the phone page by itself');
});

const PHONE_HTML = '<html><head><script type="importmap">{"imports":{"/assets/js/player.js":"/assets/js/player.js?v=aaa111",'
  + '"/assets/js/admin.js":"/assets/js/admin.js?v=bbb222"}}</script>'
  + '<link rel="stylesheet" href="/assets/css/mobile.css?v=ccc333"></head><body>'
  + '<script type="module" src="/assets/js/mobile/app.js?v=ddd444"></script>'
  + '<script src="/assets/js/cast_picker.js?v=eee555" defer></script></body></html>';

test('install where / redirects to the phone page keeps /m, its own files and the redirect — no desktop files', async () => {
  const sw = loadSW(async (u) => {
    const p = new URL(u).pathname;
    if (p === '/') {
      const r = html(PHONE_HTML);
      return { status: 200, ok: true, redirected: true, url: `${ORIGIN}/m`, clone: () => r.clone(), text: () => r.text() };
    }
    if (p === '/m') return html(PHONE_HTML);
    return new Response('x', { status: 200 });
  });
  await sw.extend('install', {});
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, ''));
  assert.deepEqual(keys.sort(), ['/', '/assets/css/mobile.css?v=ccc333', '/assets/js/cast_picker.js?v=eee555',
    '/assets/js/mobile/app.js?v=ddd444', '/m'].sort());
  assert.ok(!sw.fetched.some((u) => /player\.js|app\.css|admin\.js/.test(u)), `desktop / import-map files fetched: ${sw.fetched}`);
  // offline, / goes on to the kept phone page
  sw.goOffline();
  const r = await sw.nav('/');
  assert.equal(r.status, 302);
  assert.equal(r.headers.get('location'), `${ORIGIN}/m`);
  assert.equal(await (await sw.nav('/m')).text(), PHONE_HTML);
});

test('a desktop install keeps / and the desktop files, never /m', async () => {
  const sw = loadSW(async (u) => (new URL(u).pathname === '/'
    ? html('<script type="importmap">{"imports":{"/assets/js/player.js":"/assets/js/player.js?v=aaa111"}}</script>')
    : new Response('x', { status: 200 })));
  await sw.extend('install', {});
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, ''));
  assert.ok(keys.includes('/') && keys.includes('/assets/js/player.js?v=aaa111'));
  assert.ok(!keys.includes('/m') && !sw.fetched.some((u) => new URL(u).pathname === '/m'));
});

test('CACHE_PAGE keeps the page\'s hashed files and its own shell — nothing else', async () => {
  const sw = loadSW(async (u) => (new URL(u).pathname === '/m' ? html('PHONE') : new Response('x', { status: 200 })));
  sw.shell().set(abs('/assets/js/utils.js?v=old000'), new Response('old'));
  const urls = [
    `${ORIGIN}/assets/js/utils.js?v=new111`, '/assets/css/mobile.css?v=c1', `${ORIGIN}/assets/js/mobile/app.js?v=d1`,
    `${ORIGIN}/assets/js/utils.js?v=new111`,                  // twice: kept once
    `${ORIGIN}/api/tracks?v=1`, `${ORIGIN}/api/auth/me`,       // data: never
    'https://cdn.example/assets/js/x.js?v=1',                  // another origin
    `${ORIGIN}/assets/js/bare.js`, `${ORIGIN}/assets/js/q.js?v=1&try=2`, `${ORIGIN}/assets/icons/i.png?v=1`, 42, null,
  ];
  await sw.extend('message', { data: { type: 'CACHE_PAGE', urls }, source: { url: `${ORIGIN}/m#library` } });
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, '')).sort();
  assert.deepEqual(keys, ['/assets/css/mobile.css?v=c1', '/assets/js/mobile/app.js?v=d1', '/assets/js/utils.js?v=new111', '/m']);
  assert.ok(!sw.fetched.some((u) => u.includes('/api/')));
});

test('no /api answer is intercepted or kept', async () => {
  const sw = loadSW();
  assert.equal(await sw.nav('/api/tracks'), null);
  assert.equal(await sw.nav('/api/auth/me'), null);
  for (const m of sw.store.values()) assert.ok(![...m.keys()].some((k) => k.includes('/api/')));
  assert.equal(/const SHELL_VERSION = '(v\d+)'/.exec(SRC)[1], 'v346');
});

test('offline, a file that isn\'t kept is a failed load (never a null answer); a kept one is served', async () => {
  const sw = loadSW();
  const r = await sw.nav('/assets/icons/icon-192.png');
  assert.ok(r, 'answered');
  assert.equal(r.type, 'error');
  sw.shell().set(abs('/assets/css/mobile.css?v=c1'), new Response('CSS'));
  assert.equal(await (await sw.nav('/assets/css/mobile.css?v=c1')).text(), 'CSS');
});

test('a reverse proxy\'s 502/503/504 for a shell page: the kept page; another answer passes', async () => {
  for (const status of [502, 503, 504]) {
    const sw = loadSW(async () => new Response('proxy says no', { status }));
    sw.shell().set(abs('/m'), html('PHONE'));
    assert.equal(await (await sw.nav('/m')).text(), 'PHONE', String(status));
    const none = await sw.nav('/multiroom');
    assert.equal(none.status, status, 'nothing kept: the answer as it came');
  }
  const sw = loadSW(async () => new Response('gone', { status: 404 }));
  sw.shell().set(abs('/m'), html('PHONE'));
  assert.equal((await sw.nav('/m')).status, 404);
});

// a kept phone page that names its files by hash (import map + links)
const phonePage = (h) => html('<script type="importmap">{"imports":{"/assets/js/utils.js":"/assets/js/utils.js?v=u' + h
  + '","/assets/js/player.js":"/assets/js/player.js?v=p' + h + '"}}</script>'
  + '<link rel="stylesheet" href="/assets/css/mobile.css?v=c' + h + '">'
  + '<script type="module" src="/assets/js/mobile/app.js?v=a' + h + '"></script>');

test('a new version takes over the pages it lacks and the files they name (exact URL)', async () => {
  const sw = loadSW();
  const old = sw.named('soniqboom-shell-v1');
  old.set(abs('/m'), phonePage('1'));
  old.set(abs('/'), html('OLD DESKTOP'));
  old.set(abs('/assets/js/utils.js?v=u1'), new Response('U1'));
  old.set(abs('/assets/js/player.js?v=p1'), new Response('P1'));
  old.set(abs('/assets/css/mobile.css?v=c1'), new Response('C1'));
  old.set(abs('/assets/js/mobile/app.js?v=a1'), new Response('A1'));
  old.set(abs('/assets/icons/i.png'), new Response('ICON'));
  sw.shell().set(abs('/'), html('NEW DESKTOP'));
  sw.shell().set(abs('/assets/js/player.js?v=p2'), new Response('P2'));
  await sw.extend('activate', {});
  assert.ok(!sw.store.has('soniqboom-shell-v1'), 'the older cache is removed');
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, '')).sort();
  assert.deepEqual(keys, ['/', '/assets/css/mobile.css?v=c1', '/assets/js/mobile/app.js?v=a1', '/assets/js/player.js?v=p1',
    '/assets/js/player.js?v=p2', '/assets/js/utils.js?v=u1', '/m'],
  'the carried page finds the hashes it names (also an older hash of a file this version keeps); no icon (unversioned)');
  assert.equal(await sw.shell().get(abs('/')).clone().text(), 'NEW DESKTOP', 'its own copy wins');
  // offline, the carried phone page and every file it names are served
  for (const u of ['/assets/js/utils.js?v=u1', '/assets/js/player.js?v=p1', '/assets/css/mobile.css?v=c1', '/assets/js/mobile/app.js?v=a1']) {
    const r = await sw.nav(u);
    assert.ok(r && r.status === 200, u);
  }
  assert.match(await (await sw.nav('/m')).text(), /mobile\/app\.js\?v=a1/);
});

test('an older hash of a file this version keeps, named by no carried page, is not carried', async () => {
  const sw = loadSW();
  const old = sw.named('soniqboom-shell-v1');
  old.set(abs('/'), html('<script type="importmap">{"imports":{"/assets/js/utils.js":"/assets/js/utils.js?v=u1"}}</script>'));
  old.set(abs('/assets/js/utils.js?v=u1'), new Response('U1'));
  old.set(abs('/assets/js/lazy.js?v=z1'), new Response('Z1'));      // cached on use: this version has none
  sw.shell().set(abs('/'), html('NEW'));
  sw.shell().set(abs('/assets/js/utils.js?v=u2'), new Response('U2'));
  await sw.extend('activate', {});
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, '')).sort();
  assert.deepEqual(keys, ['/', '/assets/js/lazy.js?v=z1', '/assets/js/utils.js?v=u2']);
});

// Two releases in a row, a desktop page in use: the copies per file stay flat.
async function release(prev, n, extra = () => {}) {
  const sw = loadSW();
  sw.store.set('soniqboom-shell-v1', prev);
  // the new version's install: / and the precached files by this release's hashes
  sw.shell().set(abs('/'), html(`DESKTOP ${n}`));
  for (const f of ['utils.js', 'library.js']) sw.shell().set(abs(`/assets/js/${f}?v=r${n}`), new Response(f));
  sw.shell().set(abs(`/assets/css/app.css?v=r${n}`), new Response('css'));
  extra(sw);
  await sw.extend('activate', {});
  return sw;
}
const copies = (m) => {
  const per = {};
  for (const k of m.keys()) { const u = new URL(k); if (u.searchParams.has('v')) per[u.pathname] = (per[u.pathname] || 0) + 1; }
  return per;
};

test('two releases: one copy of each precached file, a module cached on use carried once', async () => {
  const v0 = new Map();
  v0.set(abs('/'), html('DESKTOP 0'));
  for (const f of ['utils.js', 'library.js']) v0.set(abs(`/assets/js/${f}?v=r0`), new Response(f));
  v0.set(abs('/assets/css/app.css?v=r0'), new Response('css'));
  v0.set(abs('/assets/js/admin.js?v=x0'), new Response('admin'));     // loaded on use
  const sw1 = await release(v0, 1);
  const sw2 = await release(sw1.shell(), 2);
  for (const sw of [sw1, sw2]) {
    const per = copies(sw.shell());
    assert.deepEqual(per, { '/assets/js/utils.js': 1, '/assets/js/library.js': 1, '/assets/css/app.css': 1, '/assets/js/admin.js': 1 });
    assert.equal(sw.shell().size, 5);
  }
});

test('two releases with a phone page kept from the first: it still finds its files offline; nothing piles up', async () => {
  const v0 = new Map();
  v0.set(abs('/'), html('DESKTOP 0'));
  v0.set(abs('/m'), phonePage('0'));
  for (const u of ['/assets/js/utils.js?v=u0', '/assets/js/player.js?v=p0', '/assets/css/mobile.css?v=c0', '/assets/js/mobile/app.js?v=a0']) {
    v0.set(abs(u), new Response(u));
  }
  const sw1 = await release(v0, 1);
  const sw2 = await release(sw1.shell(), 2);
  assert.equal(copies(sw1.shell())['/assets/js/utils.js'], 2, 'the kept page\'s hash and release 1\'s');
  const per = copies(sw2.shell());
  assert.equal(per['/assets/js/utils.js'], 2, 'the kept page\'s hash and release 2\'s — not release 1\'s too');
  assert.ok(!sw2.shell().has(abs('/assets/js/utils.js?v=r1')) && sw2.shell().has(abs('/assets/js/utils.js?v=u0')));
  assert.equal(sw2.shell().size, sw1.shell().size, 'the cache stays the same size');
  sw2.goOffline();
  assert.match(await (await sw2.nav('/m')).text(), /utils\.js\?v=u0/);
  for (const u of ['/assets/js/utils.js?v=u0', '/assets/js/player.js?v=p0', '/assets/css/mobile.css?v=c0', '/assets/js/mobile/app.js?v=a0']) {
    const r = await sw2.nav(u);
    assert.ok(r && r.status === 200, `offline ${u}`);
  }
});

test('CACHE_PAGE: a failed fetch keeps the older copy; an older version\'s message makes no cache', async () => {
  const sw = loadSW(async (u) => (u.includes('utils.js') ? new Response('', { status: 500 }) : new Response('x', { status: 200 })));
  sw.shell().set(abs('/m'), html('PHONE'));
  sw.shell().set(abs('/assets/js/utils.js?v=old'), new Response('OLD'));
  await sw.extend('message', { data: { type: 'CACHE_PAGE', urls: [`${ORIGIN}/assets/js/utils.js?v=new`] }, source: { url: `${ORIGIN}/m` } });
  assert.ok(sw.shell().has(abs('/assets/js/utils.js?v=old')), 'not dropped for a fetch that failed');
  const sw2 = loadSW(async () => new Response('x', { status: 200 }));
  await sw2.extend('message', { data: { type: 'CACHE_PAGE', urls: [`${ORIGIN}/assets/js/a.js?v=1`] }, source: { url: `${ORIGIN}/m` } });
  assert.equal(sw2.store.size, 1, 'only the offline-audio cache (read at start): no shell cache made');
});

// ── share pages (/s/…): the worker keeps its hands off ────────────────────────
test('a share page\'s files come from the network, never from or into the cache', async () => {
  const sw = loadSW(async (u) => new Response(`NET ${new URL(u).pathname}`, { status: 200 }),
    { windows: [{ id: 'share1', url: '/s/abc' }, { id: 'embed1', url: '/s/abc/embed' }, { id: 'desk', url: '/' }] });
  sw.shell().set(abs('/assets/js/ui_style.js'), new Response('STALE'));             // bare, kept by another page
  sw.shell().set(abs('/assets/js/utils.js?v=h1'), new Response('KEPT'));
  for (const id of ['share1', 'embed1']) {
    assert.equal(await (await sw.nav('/assets/js/ui_style.js', { clientId: id })).text(), 'NET /assets/js/ui_style.js', id);
    assert.equal(await (await sw.nav('/assets/js/utils.js?v=h1', { clientId: id })).text(), 'NET /assets/js/utils.js', id);
    assert.equal(await (await sw.nav('/assets/css/share.css?v=s1', { clientId: id })).text(), 'NET /assets/css/share.css', id);
  }
  const keys = [...sw.shell().keys()].map((k) => k.replace(ORIGIN, '')).sort();
  assert.deepEqual(keys, ['/assets/js/ui_style.js', '/assets/js/utils.js?v=h1'], 'nothing kept for the share page');
  // (its referrer, when the window isn't known: the page's own links)
  assert.equal(await (await sw.nav('/assets/css/np-medium.css?v=n1', { referrer: '/s/abc' })).text(), 'NET /assets/css/np-medium.css');
  assert.ok(!sw.shell().has(abs('/assets/css/np-medium.css?v=n1')));
  // the app's pages are served as before
  assert.equal(await (await sw.nav('/assets/js/utils.js?v=h1', { clientId: 'desk' })).text(), 'KEPT');
  assert.equal(await (await sw.nav('/assets/js/utils.js?v=h1', { clientId: 'gone' })).text(), 'KEPT', 'an unknown window: as before');
  // the share page itself and its data: not intercepted
  assert.equal(await sw.nav('/s/abc'), null);
  assert.equal(await sw.nav('/s/abc/data', { clientId: 'share1' }), null);
});

// ── SKIP_WAITING: the phone page asks by itself ────────────────────────────
const skip = async (sw, from) => sw.extend('message', { data: { type: 'SKIP_WAITING' }, source: { url: abs(from) } });

test('a starting worker\'s files never wait for its client (Firefox answers for it only once it has started)', async () => {
  const js = async () => new Response('JS', { status: 200, headers: { 'Content-Type': 'text/javascript' } });
  const within = (p, ms) => Promise.race([p, new Promise((_, no) => { setTimeout(() => no(new Error('hung')), ms).unref(); })]);
  const sw = loadSW(js, { hung: ['w1', 'w2'] });
  const a = await within(sw.nav('/assets/js/vu-sid-worker.js?v=7',
    { clientId: 'w1', referrer: '/assets/js/sid-regs-worker.js?v=2' }), 500);
  assert.equal(await a.text(), 'JS');
  // a kept copy too
  sw.shell().set(abs('/assets/js/vendor/sidwasm.js?v=5'), new Response('KEPT', { status: 200 }));
  const b = await within(sw.nav('/assets/js/vendor/sidwasm.js?v=5',
    { clientId: 'w1', referrer: '/assets/js/sid-regs-worker.js?v=2' }), 500);
  assert.equal(await b.text(), 'KEPT');
  // no referrer to go by: answered after the limit, not never
  const c = await within(sw.nav('/assets/js/vu-sid-worker.js?v=7', { clientId: 'w2' }), 4000);
  assert.equal(await c.text(), 'JS');
});

test('the idle phone page does not take an update while a desktop or rooms tab is open', async () => {
  for (const other of ['/', '/multiroom', '/library/albums', '/manual/']) {
    const sw = loadSW(offline, { windows: [{ id: 'p', url: '/m' }, { id: 'o', url: other }] });
    await skip(sw, '/m');
    assert.equal(sw.skips.length, 0, `taken with ${other} open`);
  }
});

test('the phone page takes an update when only phone and share pages are open; the desktop\'s Refresh always', async () => {
  const sw = loadSW(offline, { windows: [{ id: 'p', url: '/m' }, { id: 'p2', url: '/m/settings' }, { id: 's', url: '/s/abc' }] });
  await skip(sw, '/m');
  assert.equal(sw.skips.length, 1);
  const desk = loadSW(offline, { windows: [{ id: 'p', url: '/m' }, { id: 'd', url: '/' }] });
  await skip(desk, '/');
  assert.equal(desk.skips.length, 1, 'the desktop banner\'s Refresh is in charge');
});

// ── a tab a newer version took over without a reload asks an older hash ─────
const settle = () => new Promise((r) => setTimeout(r, 5));
const kept = (sw) => [...sw.shell().keys()].map((k) => k.replace(ORIGIN, '')).sort();

test('an older ?v= answered with the current bytes neither replaces the kept copy nor is kept beside it', async () => {
  // the server answers any v with the file's bytes now: CURRENT, later NEW
  let now = 'CURRENT';
  const sw = loadSW(async () => new Response(now, { status: 200 }));
  sw.shell().set(abs('/assets/js/channels.js?v=c1'), new Response('CURRENT'));
  // the old tab's request (its page named c0): served from the network
  assert.equal(await (await sw.nav('/assets/js/channels.js?v=c0', { clientId: 'old' })).text(), 'CURRENT');
  await settle();
  assert.deepEqual(kept(sw), ['/assets/js/channels.js?v=c1'], 'the current copy stays; nothing stored under the old hash');
  assert.equal(await sw.shell().get(abs('/assets/js/channels.js?v=c1')).clone().text(), 'CURRENT');
  // a new version of the file (other bytes): kept, and it replaces the older copy
  now = 'NEW';
  assert.equal(await (await sw.nav('/assets/js/channels.js?v=c2')).text(), 'NEW');
  await settle();
  assert.deepEqual(kept(sw), ['/assets/js/channels.js?v=c2']);
});

test('a hand-set ?v= that moves on (a worker script) replaces its older copy; with none kept, a miss is kept', async () => {
  const sw = loadSW(async (u) => new Response(`BYTES ${new URL(u).search}`, { status: 200 }));
  sw.shell().set(abs('/assets/js/vu-sid-worker.js?v=7'), new Response('BYTES ?v=7'));
  await sw.nav('/assets/js/vu-sid-worker.js?v=8');
  await sw.nav('/assets/js/admin.js?v=a0');
  await settle();
  assert.deepEqual(kept(sw), ['/assets/js/admin.js?v=a0', '/assets/js/vu-sid-worker.js?v=8']);
  sw.goOffline();
  assert.equal(await (await sw.nav('/assets/js/admin.js?v=a0')).text(), 'BYTES ?v=a0');
});
