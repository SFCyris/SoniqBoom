// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The startup logo (js/startup_intro.js + app.js's intro): not under reduced
// motion, not when Settings › System turns it off, and the first key, pointer
// press or wheel ends it at once.
// Run: node --test tests/js/intro_dismiss.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (f) => readFileSync(resolve(FE, f), 'utf8');
const { introWanted, armIntroDismiss, INTRO_DISMISS_EVENTS } = await import(resolve(FE, 'js/startup_intro.js'));

const win = (reduce) => ({ matchMedia: (q) => ({ matches: reduce && q === '(prefers-reduced-motion: reduce)' }) });

test('the logo plays only when switched on and motion is not reduced', () => {
  assert.equal(introWanted({ display_startup_logo: true }, win(false)), true);
  assert.equal(introWanted({ display_startup_logo: true }, win(true)), false, 'reduced motion: skipped');
  assert.equal(introWanted({ display_startup_logo: false }, win(false)), false, 'switched off');
  assert.equal(introWanted(null, win(false)), false, 'ui-config not known');
  assert.equal(introWanted({ display_startup_logo: true }, {}), true, 'no matchMedia: as set');
  assert.equal(introWanted({ display_startup_logo: true }, { matchMedia() { throw new Error('x'); } }), true);
});

test('any key, pointer press or wheel ends it, once; the listeners go', () => {
  assert.deepEqual([...INTRO_DISMISS_EVENTS], ['keydown', 'pointerdown', 'wheel']);
  for (const type of INTRO_DISMISS_EVENTS) {
    const target = new EventTarget();
    const added = [], removed = [];
    const add = target.addEventListener.bind(target), rem = target.removeEventListener.bind(target);
    target.addEventListener = (t, fn, o) => { added.push([t, o]); add(t, fn, o); };
    target.removeEventListener = (t, fn, o) => { removed.push(t); rem(t, fn, o); };
    let n = 0;
    armIntroDismiss(target, () => { n++; });
    assert.ok(added.every(([, o]) => o.capture === true), 'capture phase');
    assert.ok(added.filter(([t]) => t !== 'keydown').every(([, o]) => o.passive === true), 'never blocks scrolling');
    // the key that ends it goes no further; a press or a scroll does what it does
    let later = 0;
    target.addEventListener(type, () => { later++; });
    const ev = new Event(type, { cancelable: true });
    target.dispatchEvent(ev);
    assert.equal(ev.defaultPrevented, type === 'keydown', `${type}: default prevented only for the key`);
    assert.equal(later, type === 'keydown' ? 0 : 1, `${type}: the page's own listeners`);
    target.dispatchEvent(new Event(type));
    for (const other of INTRO_DISMISS_EVENTS) target.dispatchEvent(new Event(other));
    assert.equal(n, 1, `${type}: ended once`);
    assert.deepEqual(removed.sort(), [...INTRO_DISMISS_EVENTS].sort());
  }
});

test('a logo that ends by itself stops listening (disarm)', () => {
  const target = new EventTarget();
  let n = 0;
  const disarm = armIntroDismiss(target, () => { n++; });
  disarm();
  disarm();
  target.dispatchEvent(new Event('keydown'));
  assert.equal(n, 0);
});

test('app.js: the intro uses them, ends through one path, listens on the window', () => {
  const app = read('js/app.js');
  const intro = app.slice(app.indexOf('// ── Startup intro animation'), app.indexOf('// ── Init ──'));
  // (a ui-config that never answers: no logo after 8 s, and the guide is not held up)
  assert.match(intro, /cfg = await Promise\.race\(\[window\.__sbConfigP,\s*new Promise\(\(_, rej\) => setTimeout\(\(\) => rej\(new Error\('timeout'\)\), 8000\)\)\]\);/);
  // (a page opened at a Settings address: no logo either)
  assert.match(intro, /if \(_bootSettingsLink \|\| !introWanted\(cfg, window\)\) \{ _maybeShowFirstRunWelcome\(cfg\); return; \}/);
  assert.match(intro, /disarm = armIntroDismiss\(window, end\);/);
  const end = intro.slice(intro.indexOf('const end = () => {'), intro.indexOf('disarm = armIntroDismiss'));
  for (const step of ['ended = true;', 'disarm();', 'cancelAnimationFrame(_elecRaf);', 'overlay.remove();', 'setTimeout(_maybeShowFirstRunWelcome, 0);']) {
    assert.ok(end.includes(step), step);
  }
  // the timers are the logo's (300 + 2000 + 1000 ms, not shortened) and each
  // returns early once it ended; the run ends through end()
  assert.deepEqual([...intro.matchAll(/await pause\((\d+)\);\s*(?:if \(ended\) return;)?/g)].map((m) => Number(m[1])), [300, 2000, 1000]);
  assert.equal((intro.match(/if \(ended\) return;/g) || []).length >= 3, true);
  assert.match(intro, /\} catch \(_\) \{ \/\* \(the page as it is\) \*\/ \}\s*end\(\);\s*\}\)\(\);/);
  // (the overlay takes no input itself: why the listeners are on the window)
  assert.match(read('css/app.css'), /#sb-intro-overlay \{[^}]*pointer-events: none/);
});

test('Settings › Library options has the switch, saved for the server like the other instant rows', () => {
  const html = read('index.html');
  const start = html.indexOf('id="tab-library-options"');
  const sys = html.slice(start, html.indexOf('<!-- Page:', start));
  assert.match(sys, /<label for="setting-display-startup-logo">Show the logo when the page opens<\/label>\s*<p class="setting-desc">Shows the SoniqBoom logo/);
  assert.match(sys, /<input id="setting-display-startup-logo" type="checkbox" checked>/);
  const admin = read('js/admin.js');
  assert.match(admin, /'setting-display-startup-logo': \{ body: el => \(\{ display_startup_logo: el\.checked \}\), note: 'From the next time a page opens\.' \},/);
  assert.match(admin, /if \(logoEl\) logoEl\.checked = s\.display_startup_logo !== false;/);
});
