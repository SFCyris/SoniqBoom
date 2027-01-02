// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone page's one ui-config answer (E8): mobile/app.js promises
// ``window.__sbConfigP`` before its first await — so cast_picker.js (a
// deferred classic script after it in mobile.html) finds it and asks for no
// Cast session while this run has Cast off, nor while signed out — and asks
// for it once signed in; share_link.js reads the sharing flag from it instead
// of a request of its own (it asked signed out, too).
// Run: node --test tests/js/m_config.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = (rel) => readFileSync(new URL(`../../soniqboom/frontend/${rel}`, import.meta.url), 'utf8');
const APP = read('js/mobile/app.js');
const HTML = read('mobile.html');
const SHARE = read('js/share_link.js');
const CAST = read('js/cast_picker.js');

test('the phone promises its ui-config before its first await, and asks for it once signed in', () => {
  const promised = APP.indexOf('window.__sbConfigP = new Promise(');
  assert.ok(promised > 0, 'promised');
  const firstAwait = APP.search(/^await /m);
  assert.ok(firstAwait > promised, 'before the first top-level await');
  // asked after the sign-in wait, settled either way
  const signedIn = APP.indexOf('while (!Auth.user) {');
  const ask = APP.indexOf("fetch('/api/ui-config', { credentials: 'same-origin' }).then((r) => {");
  assert.ok(signedIn > 0 && ask > signedIn, 'asked once signed in');
  assert.match(APP.slice(ask, ask + 200), /\.then\(_cfgSettle\.res, _cfgSettle\.rej\);/);
  // cast_picker.js runs after the module (deferred, later in the page) and waits on it
  assert.ok(HTML.indexOf('/assets/js/mobile/app.js') < HTML.indexOf('/assets/js/cast_picker.js'));
  assert.match(HTML, /<script src="\/assets\/js\/cast_picker\.js[^"]*" defer><\/script>/);
  assert.match(CAST, /if \(window\.__sbConfigP\) \{[\s\S]*?if \(cfg && cfg\.cast === false\) return;/);
});

test('share_link.js reads the sharing flag from the page\'s answer (no request of its own, none signed out)', () => {
  const ask = SHARE.match(/function _ask\(\) \{[\s\S]*?\n\}/)[0];
  assert.match(ask, /const own = typeof window !== 'undefined' && window\.__sbConfigP;/);
  assert.match(ask, /own \? own\.catch\(\(\) => null\)/);
  // the phone asks after the modules ran (app.js's promise is there by then)
  assert.match(SHARE, /\.test\(location\.pathname \|\| ''\)\) setTimeout\(_ask, 0\);/);
});
