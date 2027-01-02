// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's one-time "Add SoniqBoom to your Home Screen" notice
// (js/mobile/install_hint.js): from the third open in a browser tab, never
// when it runs as an installed app, shown once (a dismissed notice never comes
// back); and the phone's first view (js/mobile/app.js [m-initial-view]): a
// desktop route (#/album/…) opens the Library.
// Run: node --test tests/js/m_install_hint.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { INSTALL_HINT_KEY, INSTALL_HINT_OPENS, readHintState, noteOpen, hintDue, hintKind, hintText,
         isStandalone, isIos, maybeShowInstallHint } from '../../soniqboom/frontend/js/mobile/install_hint.js';

test('state: cleaned from whatever is stored', () => {
  assert.deepEqual(readHintState(null), { opens: 0, done: false });
  assert.deepEqual(readHintState('not json'), { opens: 0, done: false });
  assert.deepEqual(readHintState('{"opens":-3,"done":"yes"}'), { opens: 0, done: false });
  assert.deepEqual(readHintState('{"opens":4,"done":true}'), { opens: 4, done: true });
  assert.deepEqual(noteOpen({ opens: 2, done: false }), { opens: 3, done: false });
  assert.deepEqual(noteOpen({ opens: 7, done: true }), { opens: 8, done: true });
});

test('due from the third open, not standalone, not done', () => {
  assert.equal(INSTALL_HINT_OPENS, 3);
  assert.equal(hintDue({ opens: 1 }), false);
  assert.equal(hintDue({ opens: 2 }), false);
  assert.equal(hintDue({ opens: 3 }), true);
  assert.equal(hintDue({ opens: 9 }), true);
  assert.equal(hintDue({ opens: 3 }, { standalone: true }), false, 'installed app');
  assert.equal(hintDue({ opens: 3, done: true }), false, 'shown or dismissed before');
});

test('the kind and its words', () => {
  assert.equal(hintKind({ hasPrompt: true, ios: true }), 'prompt');
  assert.equal(hintKind({ ios: true }), 'ios');
  assert.equal(hintKind({}), 'menu');
  assert.equal(hintText('prompt').key, 'Install');
  assert.match(hintText('ios').text, /Share, then “Add to Home Screen”/);
  assert.match(hintText('menu').text, /browser’s menu/);
});

test('standalone and iOS detection', () => {
  const mm = (q) => ({ matches: q === '(display-mode: standalone)' });
  assert.equal(isStandalone({ matchMedia: mm, navigator: {} }), true);
  assert.equal(isStandalone({ matchMedia: () => ({ matches: false }), navigator: { standalone: true } }), true);
  assert.equal(isStandalone({ matchMedia: () => ({ matches: false }), navigator: {} }), false);
  assert.equal(isIos({ userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)' }), true);
  assert.equal(isIos({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15)', maxTouchPoints: 5 }), true, 'iPad');
  assert.equal(isIos({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15)', maxTouchPoints: 0 }), false);
  assert.equal(isIos({ userAgent: 'Mozilla/5.0 (Linux; Android 14)' }), false);
});

function fakeWin({ standalone = false, ua = 'Mozilla/5.0 (Linux; Android 14)', storage = true } = {}) {
  const store = new Map();
  return {
    store,
    matchMedia: (q) => ({ matches: standalone && q === '(display-mode: standalone)' }),
    navigator: { userAgent: ua },
    localStorage: storage ? { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, v) }
      : { getItem() { throw new Error('off'); }, setItem() { throw new Error('off'); } },
  };
}
const fakeToast = () => { const shown = []; return { shown, action: (text, key, fn, ms) => shown.push({ text, key, fn, ms }) }; };

test('shown once, on the third open; never again (dismissed or not)', () => {
  const win = fakeWin({ ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)' });
  const toast = fakeToast();
  const kinds = [];
  for (let i = 0; i < 6; i++) kinds.push(maybeShowInstallHint({ toast, win }));
  assert.deepEqual(kinds, [null, null, 'ios', null, null, null]);
  assert.equal(toast.shown.length, 1);
  assert.equal(toast.shown[0].key, 'OK');
  assert.deepEqual(JSON.parse(win.store.get(INSTALL_HINT_KEY)), { opens: 3, done: true });
});

test('installed (standalone): never shown, marked done', () => {
  const win = fakeWin({ standalone: true });
  win.store.set(INSTALL_HINT_KEY, JSON.stringify({ opens: 5, done: false }));
  const toast = fakeToast();
  assert.equal(maybeShowInstallHint({ toast, win }), null);
  assert.equal(toast.shown.length, 0);
  assert.equal(JSON.parse(win.store.get(INSTALL_HINT_KEY)).done, true);
});

test('storage off: never shown (it could not be shown only once)', () => {
  const win = fakeWin({ storage: false });
  const toast = fakeToast();
  for (let i = 0; i < 4; i++) assert.equal(maybeShowInstallHint({ toast, win }), null);
  assert.equal(toast.shown.length, 0);
});

// ── the first view ────────────────────────────────────────────────────────
const APP = readFileSync(new URL('../../soniqboom/frontend/js/mobile/app.js', import.meta.url), 'utf8');
const region = APP.match(/\/\/ \[m-initial-view:begin\][^\n]*\n([\s\S]*?)\/\/ \[m-initial-view:end\]/)[1];
const { initialViewOf } = new Function(`${region}\nreturn { initialViewOf };`)();
const VIEWS = { library: {}, search: {}, radio: {}, queue: {}, nowplaying: {}, settings: {} };

test('[m-initial-view] a phone view by hash or path; a desktop route opens the Library', () => {
  assert.equal(initialViewOf('#search', '/m', VIEWS), 'search');
  assert.equal(initialViewOf('', '/m/queue', VIEWS), 'queue');
  assert.equal(initialViewOf('#/album/x', '/m', VIEWS), 'library');
  assert.equal(initialViewOf('#/track/abc', '/m/nowplaying', VIEWS), 'nowplaying', 'the path still counts');
  assert.equal(initialViewOf('#/settings', '/m', VIEWS), 'library', 'not the phone\'s settings by a desktop route');
  assert.equal(initialViewOf('#constructor', '/m', VIEWS), 'library', 'no inherited names');
  assert.equal(initialViewOf('', '/m', VIEWS), 'library');
});
