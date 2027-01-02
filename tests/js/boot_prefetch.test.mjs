// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// index.html's boot-prefetch script: the boot's own requests (auth/me,
// auth/status, ui-config, tracks/count) start while the stylesheets and modules
// load, and each answer goes ONCE to the first plain fetch of its URL — the
// REAL function, cut from index.html between its markers.
// Run: node --test tests/js/boot_prefetch.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const INDEX = readFileSync(resolve(FE, 'index.html'), 'utf8');
const SRC = (() => {
  const m = /\/\/ \[boot-prefetch:begin\][^\n]*\n([\s\S]*?)\/\/ \[boot-prefetch:end\]/.exec(INDEX);
  assert.ok(m, 'boot-prefetch markers');
  return m[1];
})();
const sbBootPrefetch = new Function(`${SRC}; return sbBootPrefetch;`)();
const sbBootHomeUrl = new Function(`${SRC}; return sbBootHomeUrl;`)();

// A fake window: fetch answers from ``answers`` (url → {status} | 'fail'),
// records every request the network sees.
function fakeWin(answers) {
  const seen = [];
  const win = {
    Promise,
    fetch(url, init) {
      seen.push([url, init]);
      const a = answers[url];
      if (a === 'fail') return Promise.reject(new TypeError('network'));
      const st = a ? a.status : 200;
      return Promise.resolve({ url, status: st, ok: st >= 200 && st < 300, n: seen.length });
    },
  };
  return { win, seen };
}
const BOOT = ['/api/auth/me', '/api/auth/status', '/api/ui-config', '/api/tracks/count'];

test('the four boot requests start at once, same-origin credentials', () => {
  const { win, seen } = fakeWin({});
  const t = 0;
  const boot = sbBootPrefetch(win, () => t);
  assert.deepEqual(seen.map((s) => s[0]), BOOT);
  assert.ok(seen.every((s) => s[1] && s[1].credentials === 'same-origin'));
  assert.deepEqual(boot.pending().sort(), [...BOOT].sort());
});

test('signed in: each answer goes to the first plain fetch of its URL, once', async () => {
  const { win, seen } = fakeWin({});
  const boot = sbBootPrefetch(win, () => 0);
  const me = await win.fetch('/api/auth/me', { credentials: 'same-origin' });      // (auth.js boot)
  const st = await win.fetch('/api/auth/status', { credentials: 'same-origin' });
  const cfg = await win.fetch('/api/ui-config');                                   // (app.js)
  const cnt = await win.fetch('/api/tracks/count');                                // (library.js API)
  assert.deepEqual([me.n, st.n, cfg.n, cnt.n], [1, 2, 3, 4], 'the early answers');
  assert.equal(seen.length, 4, 'no second request');
  assert.deepEqual(boot.pending(), []);
  const again = await win.fetch('/api/ui-config');
  assert.equal(again.n, 5, 'a later read asks the server');
});

test('signed out: the sign-in answers go to boot; ui-config and the count are asked again after sign-in', async () => {
  const { win, seen } = fakeWin({ '/api/auth/me': { status: 401 }, '/api/tracks/count': { status: 401 } });
  sbBootPrefetch(win, () => 0);
  const me = await win.fetch('/api/auth/me', { credentials: 'same-origin' });
  assert.equal(me.status, 401);
  assert.equal(me.n, 1, 'boot sees the early 401 (no second request)');
  const cfg = await win.fetch('/api/ui-config');
  assert.equal(cfg.n, 5, 'a signed-out ui-config (no folder names) is not used');
  const cnt = await win.fetch('/api/tracks/count');
  assert.equal(cnt.n, 6);
  assert.equal(seen.length, 6);
});

test('a failed or refused early answer: the caller asks for itself', async () => {
  const { win, seen } = fakeWin({ '/api/auth/me': 'fail' });
  sbBootPrefetch(win, () => 0);
  await assert.rejects(win.fetch('/api/auth/me', { credentials: 'same-origin' }), TypeError,
    'network error: asked again, and boot sees that request\'s error');
  assert.equal(seen.length, 5);
  const { win: w2 } = fakeWin({ '/api/tracks/count': { status: 503 } });
  sbBootPrefetch(w2, () => 0);
  assert.equal((await w2.fetch('/api/tracks/count')).n, 5, 'only a 200 count is used');
  const { win: w3 } = fakeWin({ '/api/auth/me': { status: 503 } });
  sbBootPrefetch(w3, () => 0);
  assert.equal((await w3.fetch('/api/auth/me', { credentials: 'same-origin' })).status, 503, 'boot reads a restart (503) itself');
});

test('only plain GETs of the exact URL, within 15 s', async () => {
  let now = 0;
  const { win, seen } = fakeWin({});
  sbBootPrefetch(win, () => now);
  assert.equal((await win.fetch('/api/ui-config', { cache: 'no-store' })).n, 5, 'own cache mode');
  assert.equal((await win.fetch('/api/ui-config', { method: 'POST' })).n, 6);
  assert.equal((await win.fetch('/api/ui-config', { credentials: 'include' })).n, 7);
  assert.equal((await win.fetch('/api/ui-config?x=1')).n, 8, 'another URL');
  assert.equal((await win.fetch({ url: '/api/ui-config' })).n, 9, 'a Request');
  assert.equal((await win.fetch('/api/ui-config')).n, 3, 'the plain one still gets it');
  now = 15001;
  assert.equal((await win.fetch('/api/tracks/count')).n, 10, 'too old: asked again');
  assert.equal(seen.length, 10);
});

test('no fetch / no Promise: nothing is changed', () => {
  assert.equal(sbBootPrefetch({ Promise }, () => 0), null);
  const w = { fetch() {} };
  assert.equal(sbBootPrefetch(w, () => 0), null);
});

test('index.html: it runs before the stylesheets and modules, not on the way to /m', () => {
  const at = INDEX.indexOf('[boot-prefetch:begin]');
  assert.ok(at > 0 && at < INDEX.indexOf('<link rel="stylesheet"') && at < INDEX.indexOf('type="module"'));
  assert.ok(at > INDEX.indexOf('[ui-detect:end]'), 'after the phone / desktop pick');
  assert.match(INDEX, /if \(document\.documentElement\.style\.visibility !== 'hidden'\) \{\s*var sbHome = null;\s*try \{ sbHome = sbBootHomeUrl\(window\.localStorage, new Date\(\)\); \} catch \(_\) \{ sbHome = null; \}\s*window\.__sbBoot = sbBootPrefetch\(window, function \(\) \{ return Date\.now\(\); \}, sbHome\);/);
  // (ui-detect hides the page right before it leaves for /m — with the hash:
  // a #setup= link keeps its code, UX8 P9)
  assert.match(INDEX, /de\.style\.visibility = 'hidden';\s*\/\/ no paint of this page on the way out\s*location\.replace\('\/m' \+ location\.hash\);/);
});

// ── The other boot duplicates (E8) ─────────────────────────────────────────

test('cast_picker.js asks for cast sessions only when this run serves Cast', async () => {
  const src = readFileSync(resolve(FE, 'js/cast_picker.js'), 'utf8');
  const m = /async function _initialSessionCheck\(\) \{[\s\S]*?\n  \}\n/.exec(src);
  assert.ok(m, '_initialSessionCheck');
  assert.match(src, /\/\/ Initial sync so a page reload[\s\S]{0,400}_initialSessionCheck\(\);\n  \}/);
  const run = async (window) => {
    let asked = 0;
    const fn = new Function('window', '_checkActiveSession', `${m[0]}; return _initialSessionCheck;`)(window, () => { asked++; });
    await fn();
    return asked;
  };
  assert.equal(await run({ __sbConfigP: Promise.resolve({ cast: false }) }), 0, 'Cast off: no 404 probe');
  assert.equal(await run({ __sbConfigP: Promise.resolve({ cast: true }) }), 1);
  assert.equal(await run({ __sbConfigP: Promise.resolve({}) }), 1, 'an older server (no key): asked');
  assert.equal(await run({ __sbConfigP: Promise.reject(new Error('x')) }), 1, 'ui-config failed: asked');
  assert.equal(await run({}), 1, 'a page without the boot ui-config (phone, multi-room): asked as before');
});

test('cast_picker.js: a ui-config that never answers holds the session check up 8 s at most', async (t) => {
  const src = readFileSync(resolve(FE, 'js/cast_picker.js'), 'utf8');
  const m = /async function _initialSessionCheck\(\) \{[\s\S]*?\n  \}\n/.exec(src);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let asked = 0;
  const fn = new Function('window', '_checkActiveSession', `${m[0]}; return _initialSessionCheck;`)(
    { __sbConfigP: new Promise(() => {}) }, () => { asked++; });
  const done = fn();
  await Promise.resolve();
  t.mock.timers.tick(7999);
  await Promise.resolve();
  assert.equal(asked, 0);
  t.mock.timers.tick(1);
  await done;
  assert.equal(asked, 1);
});

test('cast_picker.js: while the sign-in card is up, the session check waits for the config (no 401 probe)', async (t) => {
  const src = readFileSync(resolve(FE, 'js/cast_picker.js'), 'utf8');
  const m = /async function _initialSessionCheck\(\) \{[\s\S]*?\n  \}\n/.exec(src);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let asked = 0, answer;
  const cfgP = new Promise((res) => { answer = res; });
  const document = { body: { classList: { contains: (c) => c === 'auth-blocked' } } };
  const fn = new Function('window', 'document', '_checkActiveSession', `${m[0]}; return _initialSessionCheck;`)(
    { __sbConfigP: cfgP }, document, () => { asked++; });
  const done = fn();
  await Promise.resolve();
  t.mock.timers.tick(30000);                   // long past the 8 s: still signed out
  for (let i = 0; i < 5; i++) await Promise.resolve();
  assert.equal(asked, 0, 'no request while nobody is signed in');
  answer({ cast: true });                      // signed in: the config arrives
  await done;
  assert.equal(asked, 1);
});

test('one ui-config and one playlists request at boot', () => {
  const app = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
  // promised before the first await (cast_picker.js runs while app.js awaits the sign-in)…
  const head = app.slice(0, app.indexOf('await Auth.boot();'));
  assert.match(head, /window\.__sbConfigP = new Promise\(/);
  assert.doesNotMatch(head, /^await /m, 'no top-level await before it');
  // …asked for once, after it; every other boot reader awaits it
  assert.equal((app.match(/fetch\('\/api\/ui-config'\)/g) || []).length, 2, 'the boot one + the dirs-changed refresh');
  assert.match(app, /await Auth\.ready;\nfetch\('\/api\/ui-config'\)\.then/);
  assert.doesNotMatch(app, /window\.__sbConfig \|\| await fetch\('\/api\/ui-config'\)/);
  // playlist.js reads no list at load (before the sign-in); app.js does, once signed in
  const pl = readFileSync(resolve(FE, 'js/playlist.js'), 'utf8');
  const init = pl.slice(pl.indexOf('// ── Init ──'));
  assert.doesNotMatch(init.slice(0, init.indexOf('Player.on(')), /^refresh\(\);/m);
  assert.match(app.slice(app.indexOf('await Auth.ready;')), /\nPlaylist\.refresh\(\);\n/);
});

// ── Home as the landing (open_on.js) ───────────────────────────────────────

const ls = (o) => ({ getItem: (k) => (Object.prototype.hasOwnProperty.call(o, k) ? o[k] : null) });
const DEC21 = new Date(2026, 11, 21, 9, 30);
const HOME_URL = '/api/home?date=12-21';

test('the landing rule: Home unless "Open on: The last view" with a saved view', async () => {
  const saved = (v, section = 'library') => JSON.stringify({ section, view: v });
  assert.equal(sbBootHomeUrl(ls({}), DEC21), HOME_URL, 'a new browser');
  assert.equal(sbBootHomeUrl(ls({ sb_last_view: saved('albums') }), DEC21), HOME_URL, 'saved view, no choice: Home');
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'home', sb_last_view: saved('albums') }), DEC21), HOME_URL);
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last', sb_last_view: saved('albums') }), DEC21), null, 'the last view');
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last', sb_last_view: saved('all') }), DEC21), null, 'All Tracks');
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last', sb_last_view: saved('history', 'smart') }), DEC21), null);
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last', sb_last_view: saved('home') }), DEC21), HOME_URL, 'last = Home');
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last' }), DEC21), HOME_URL, 'last, nothing saved');
  assert.equal(sbBootHomeUrl(ls({ sb_open_on: 'last', sb_last_view: '{bad' }), DEC21), HOME_URL, 'unreadable');
  assert.equal(sbBootHomeUrl(ls({}), new Date(2026, 0, 5)), '/api/home?date=01-05', 'two-digit month-day');
  // the same URL home_model.homeUrl makes (home.js's first request)
  const { homeUrl } = await import('../../soniqboom/frontend/js/home_model.js');
  for (const d of [DEC21, new Date(2026, 0, 5), new Date(2027, 1, 28, 23, 59)]) {
    assert.equal(sbBootHomeUrl(ls({}), d), homeUrl(d));
  }
});

test('landing on Home: /api/home instead of /api/tracks/count, handed once as a 200', async () => {
  const { win, seen } = fakeWin({});
  const boot = sbBootPrefetch(win, () => 0, HOME_URL);
  assert.deepEqual(seen.map((s) => s[0]), ['/api/auth/me', '/api/auth/status', '/api/ui-config', HOME_URL]);
  assert.ok(!boot.pending().includes('/api/tracks/count'), 'no count asked for');
  const h = await win.fetch(HOME_URL, { credentials: 'same-origin' });            // (home.js)
  assert.equal(h.n, 4, 'the early answer');
  assert.equal((await win.fetch(HOME_URL, { credentials: 'same-origin' })).n, 5, 'once');
  assert.equal((await win.fetch('/api/tracks/count')).n, 6, 'the count: its own request');
  // another scope / an n: not the boot's URL
  assert.equal((await win.fetch('/api/home?scope=mine&date=12-21')).n, 7);
});

test('landing on Home: a failed or non-200 /api/home is asked again by the caller', async () => {
  for (const ans of [{ status: 500 }, { status: 401 }, 'fail']) {
    const { win, seen } = fakeWin({ [HOME_URL]: ans });
    sbBootPrefetch(win, () => 0, HOME_URL);
    const before = seen.length;
    await win.fetch(HOME_URL, { credentials: 'same-origin' }).catch(() => null);
    assert.equal(seen.length, before + 1, `${JSON.stringify(ans)}: asked again`);
  }
  // signed out: not handed out (ui-config rule: the sign-in check said no)
  const { win, seen } = fakeWin({ '/api/auth/me': { status: 401 } });
  sbBootPrefetch(win, () => 0, HOME_URL);
  await win.fetch(HOME_URL, { credentials: 'same-origin' });
  assert.equal(seen.length, 5, 'signed out: asked again');
});

test('the prefetch and app.js land on the same view (sb_last_view / sb_open_on matrix)', async () => {
  const { landing, readOpenOn } = await import('../../soniqboom/frontend/js/open_on.js');
  const APP = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
  // app.js's own reading of the saved view (an unreadable one is none)
  assert.match(APP, /try \{ saved = JSON\.parse\(localStorage\.getItem\('sb_last_view'\) \|\| 'null'\); \} catch \(_\) \{ saved = null; \}/);
  assert.match(APP, /if \(saved && typeof saved !== 'object'\) saved = null;/);
  const appLanding = (store) => {
    let saved = null;
    try { saved = JSON.parse(store.getItem('sb_last_view') || 'null'); } catch (_) { saved = null; }
    if (saved && typeof saved !== 'object') saved = null;
    return landing(readOpenOn(store), saved, { known: () => true });
  };
  const views = [undefined, '{bad', 'null', '"albums"', '42', JSON.stringify({ section: 'library', view: 'albums' }),
    JSON.stringify({ section: 'library', view: 'all' }), JSON.stringify({ section: 'library', view: 'home' }),
    JSON.stringify({ section: 'smart', view: 'history' }), JSON.stringify({ section: 'library' })];
  for (const openOn of [undefined, 'home', 'last', 'bogus']) {
    for (const v of views) {
      const o = {};
      if (openOn !== undefined) o.sb_open_on = openOn;
      if (v !== undefined) o.sb_last_view = v;
      const store = ls(o);
      const target = appLanding(store);
      const appHome = !target || target.view === 'home';
      assert.equal(sbBootHomeUrl(store, DEC21) !== null, appHome, `open_on=${openOn} saved=${v}`);
    }
  }
});
