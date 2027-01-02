// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone page's service worker and offline start (js/mobile/offline_shell.js):
// registered on a secure context only; a new worker takes over only while
// nothing plays (else at the next start); the page names the hashed files it
// loaded (CACHE_PAGE); a start that can't reach the server waits under the
// banner (auth.js's unreachable handler), not the sign-in card.
// Run: node --test tests/js/m_offline_shell.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { loadedAssetUrls, takeUpdateNow, mediaBusy, retryDelayMs, registerPhoneWorker, OfflineBanner } from '../../soniqboom/frontend/js/mobile/offline_shell.js';

const read = (rel) => readFileSync(new URL(`../../soniqboom/frontend/${rel}`, import.meta.url), 'utf8');
const O = 'https://sb.example';

test('the files to keep: this origin\'s hashed /assets/js and /assets/css only', () => {
  const urls = loadedAssetUrls([
    { name: `${O}/assets/js/player.js?v=a1` }, { name: `${O}/assets/css/mobile.css?v=b2` },
    { name: `${O}/assets/js/player.js?v=a1` }, { name: `${O}/assets/js/bare.js` },
    { name: `${O}/api/tracks?v=1` }, { name: `${O}/assets/icons/i.png?v=1` }, { name: 'https://cdn.example/assets/js/x.js?v=1' },
    { name: 42 }, null,
  ], O);
  assert.deepEqual(urls, [`${O}/assets/js/player.js?v=a1`, `${O}/assets/css/mobile.css?v=b2`]);
});

test('an update takes over only when a worker controls the page and nothing plays', () => {
  assert.equal(takeUpdateNow({ controlled: true, busy: false }), true);
  assert.equal(takeUpdateNow({ controlled: true, busy: true }), false);
  assert.equal(takeUpdateNow({ controlled: false, busy: false }), false);
  assert.equal(takeUpdateNow({ controlled: true, busy: false, offline: true }), false, 'not while offline');
  const doc = (els) => ({ querySelectorAll: () => els });
  assert.equal(mediaBusy(doc([])), false);
  assert.equal(mediaBusy(doc([{ src: 'x', paused: false, ended: false, currentTime: 0, readyState: 0 }])), true, 'playing');
  assert.equal(mediaBusy(doc([{ src: 'x', paused: true, ended: false, currentTime: 12, readyState: 4 }])), true, 'paused part way');
  assert.equal(mediaBusy(doc([{ src: 'x', paused: true, ended: true, currentTime: 90, readyState: 4 }])), false, 'ended');
  assert.equal(mediaBusy(doc([{ src: '', currentSrc: '', paused: true, ended: false, currentTime: 0, readyState: 0 }])), false, 'no source');
  assert.equal(mediaBusy({ querySelectorAll() { throw new Error('x'); } }), true, 'errs busy');
  assert.deepEqual([0, 1, 2, 3, 4, 9].map(retryDelayMs), [5000, 7500, 11250, 16875, 25313, 30000]);
});

function fakeWin({ secure = true, controller = {}, waiting = null, installing = null, playing = false, onLine = true } = {}) {
  const posted = [];
  const worker = (state, name) => {
    const ls = [];
    return { name, state, postMessage: (m) => posted.push([name, m.type]), addEventListener: (t, f) => ls.push(f),
      set: function (s) { this.state = s; ls.forEach((f) => f()); } };
  };
  const reg = { waiting: waiting && worker('installed', 'waiting'), installing: installing && worker('installing', 'installing'),
    active: worker('activated', 'active'), update: () => Promise.resolve(), addEventListener() {} };
  const regs = [];
  const swListeners = {};
  const win = {
    isSecureContext: secure,
    location: { origin: O },
    performance: { getEntriesByType: () => [{ name: `${O}/assets/js/mobile/app.js?v=d1` }, { name: `${O}/api/auth/me` }] },
    document: { readyState: 'complete', querySelectorAll: () => (playing ? [{ src: 'x', paused: false, ended: false }] : []) },
    addEventListener() {},
    navigator: { onLine, serviceWorker: { controller, ready: Promise.resolve(reg),
      addEventListener: (t, f) => { swListeners[t] = f; },
      register: (u, o) => { regs.push([u, o.scope]); return Promise.resolve(reg); } } },
  };
  return { win, posted, regs, reg, swListeners, worker };
}
const settle = () => new Promise((r) => setTimeout(r, 0));

test('registered on a secure context only, at /sw.js with scope /', async () => {
  const insecure = fakeWin({ secure: false });
  assert.equal(registerPhoneWorker({ win: insecure.win }), false);
  assert.deepEqual(insecure.regs, []);
  const ok = fakeWin();
  assert.equal(registerPhoneWorker({ win: ok.win }), true);
  await settle();
  assert.deepEqual(ok.regs, [['/sw.js', '/']]);
  assert.deepEqual(ok.posted, [['active', 'CACHE_PAGE']], 'the loaded files go to the active worker');
  // a worker that takes over is told again (its cache starts without them)
  ok.win.navigator.serviceWorker.controller = ok.worker('activated', 'new');
  ok.swListeners.controllerchange();
  assert.deepEqual(ok.posted.at(-1), ['new', 'CACHE_PAGE']);
});

test('a waiting update takes over at start while idle; one found while playing waits', async () => {
  const idle = fakeWin({ waiting: true });
  registerPhoneWorker({ win: idle.win }); await settle();
  assert.ok(idle.posted.some(([w, t]) => w === 'waiting' && t === 'SKIP_WAITING'));
  const busy = fakeWin({ waiting: true, playing: true });
  registerPhoneWorker({ win: busy.win }); await settle();
  assert.ok(!busy.posted.some(([, t]) => t === 'SKIP_WAITING'), 'not while playing');
  const mid = fakeWin({ installing: true, playing: true });
  registerPhoneWorker({ win: mid.win }); await settle();
  mid.reg.installing.set('installed');
  assert.ok(!mid.posted.some(([, t]) => t === 'SKIP_WAITING'), 'installed while playing: next start');
  const radio = fakeWin({ waiting: true });
  registerPhoneWorker({ win: radio.win, busy: () => true }); await settle();
  assert.ok(!radio.posted.some(([, t]) => t === 'SKIP_WAITING'), 'the radio plays (no media element in the page)');
  const off = fakeWin({ waiting: true, onLine: false });
  registerPhoneWorker({ win: off.win }); await settle();
  assert.ok(!off.posted.some(([, t]) => t === 'SKIP_WAITING'), 'offline: next start');
  const first = fakeWin({ installing: true, controller: null });
  registerPhoneWorker({ win: first.win }); await settle();
  first.reg.installing.set('installed');
  assert.ok(!first.posted.some(([, t]) => t === 'SKIP_WAITING'), 'the first worker takes over by itself');
});

test('the phone page registers before the sign-in and waits under the banner, not the card', () => {
  const app = read('js/mobile/app.js');
  const reg = app.indexOf('registerPhoneWorker({ busy');
  const boot = app.indexOf('await _bootReachable();');
  assert.ok(reg > 0 && boot > reg && boot < app.indexOf('while (!Auth.user) {'));
  const fn = app.slice(app.indexOf('async function _bootReachable()'), boot);
  assert.match(fn, /Auth\.setUnreachableHandler\(\(\) => \{ unreachable = true; \}\);/);
  assert.match(fn, /await Auth\.boot\(\);\s*if \(!unreachable\) break;\s*waited = true;\s*await OfflineBanner\.wait\(\);/);
  // back after waiting and signed in: the page loads again (the one shown may be an older kept copy);
  // otherwise (a card, a throw) the banner goes and the page is usable
  assert.match(fn, /reloading = waited && !!Auth\.user;\s*\} finally \{\s*Auth\.setUnreachableHandler\(null\);\s*if \(!reloading\) OfflineBanner\.hide\(\);\s*\}/);
  assert.match(fn, /if \(reloading\) \{ location\.reload\(\); await new Promise\(\(\) => \{\}\); \}/);
  assert.match(app, /registerPhoneWorker\(\{ busy: \(\) => MobileRadio\.playing \}\);/);
  const auth = read('js/auth.js');
  const b = auth.slice(auth.indexOf('async function boot()'));
  assert.match(b, /AbortSignal\.timeout\(8000\)/);
  assert.match(b, /fetch\('\/api\/auth\/me',\s*\{ credentials: 'same-origin', signal \}\)/);
  assert.match(b, /const signal = _onUnreachable && /, 'a time limit only with a handler (the desktop page: none)');
  assert.match(b, /if \(!networkOk\) \{\s*if \(_onUnreachable && !restarting\) \{ _onUnreachable\(\); return null; \}\s*_showUnavailable\(restarting\);/);
  // the desktop page sets no handler: its card is unchanged
  assert.doesNotMatch(read('js/app.js'), /setUnreachableHandler/);
});

// A small DOM for the banner.
function fakeDoc() {
  const mk = (tag) => {
    const el = { tag, children: [], attrs: {}, listeners: {}, hidden: false, textContent: '', className: '', id: '',
      setAttribute(k, v) { this.attrs[k] = v; }, appendChild(c) { this.children.push(c); return c; },
      addEventListener(t, f) { (this.listeners[t] ||= []).push(f); },
      click() { (this.listeners.click || []).forEach((f) => f()); } };
    return el;
  };
  const winL = {};
  const docL = {};
  const app = { inert: false };
  const doc = { body: mk('body'), visibilityState: 'visible', createElement: mk,
    getElementById: (id) => (id === 'm-app' ? app : null),
    addEventListener: (t, f) => { (docL[t] ||= []).push(f); },
    defaultView: { addEventListener: (t, f) => { (winL[t] ||= []).push(f); } } };
  return { doc, app, fire: (t) => (winL[t] || []).concat(docL[t] || []).forEach((f) => f()) };
}

test('the banner: shown with the page inert, Retry / online / shown again try at once, hide() restores', async () => {
  const { doc, app, fire } = fakeDoc();
  let n = 0;
  const p1 = OfflineBanner.wait(doc).then(() => { n++; });
  const el = doc.body.children[0];
  const [text, key] = el.children;
  await new Promise((r) => setTimeout(r, 0));     // (the text follows the shown region)
  assert.equal(el.hidden, false);
  assert.equal(app.inert, true, 'the page behind is inert');
  assert.equal(text.attrs.role, 'alert', 'the text is the live region');
  assert.equal(key.attrs.role, undefined);
  assert.equal(text.textContent, 'Can’t reach SoniqBoom');
  assert.equal(key.textContent, 'Retry');
  key.click(); await p1;
  assert.equal(n, 1);
  assert.equal(key.textContent, 'Trying…');
  key.click(); key.click();                         // presses during a try: nothing
  assert.equal(n, 1);
  const p2 = OfflineBanner.wait(doc).then(() => { n++; });
  assert.equal(key.textContent, 'Retry');
  fire('online'); await p2;
  const p3 = OfflineBanner.wait(doc).then(() => { n++; });
  fire('visibilitychange'); await p3;
  assert.equal(n, 3);
  assert.equal(doc.body.children.length, 1, 'one banner');
  OfflineBanner.hide(doc);
  assert.equal(el.hidden, true);
  assert.equal(app.inert, false);
  assert.equal(text.textContent, '', 'announced again when it shows again');
});
