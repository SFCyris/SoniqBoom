// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone shell (soniqboom/frontend/js/mobile/nav.js, app.js, views/*):
//   * the system Back from Now Playing or Settings returns to the view it was
//     opened from (one history entry; its tab again goes back over it);
//   * Settings › Playback "Keep the screen on": while Now Playing shows
//     (default), always, never — handed to the player;
//   * a list that failed to load tries again by itself when the connection
//     comes back or the page / view shows again, once, only while its error
//     is on screen;
//   * the play key reads a track still starting (Player.isStarting);
//   * a reload on Now Playing / Settings keeps the way back (adoptViewEntry):
//     its tab goes back over the entry, no Back that does nothing;
//   * a pressed Try again hands its focus to a key that stays (retryFocus).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  PUSH_VIEWS, viewStep, KEEP_SCREEN_KEY, KEEP_SCREEN_CHOICES, keepScreenChoice, keepScreenOn, autoRetry,
  adoptViewEntry, retryFocus,
} from '../../soniqboom/frontend/js/mobile/nav.js';

const read = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), 'utf8');
const APP = read('soniqboom/frontend/js/mobile/app.js');

test('Now Playing and Settings open on top of a view: one entry, Back returns', () => {
  assert.deepEqual([...PUSH_VIEWS].sort(), ['nowplaying', 'settings']);
  const tok = 'abc';
  // Library → Now Playing: an entry that says where it came from
  assert.deepEqual(viewStep({ prev: 'library', next: 'nowplaying', state: null, token: tok }),
                   { op: 'push', state: { sbView: 'library', sbViewTok: tok } });
  // …over a Library group's entry: not its mark (the Library would take the
  // view's entry for its own — and go back over it, to the view before)
  assert.deepEqual(viewStep({ prev: 'library', next: 'settings', state: { sbLib: true }, token: tok }),
                   { op: 'push', state: { sbView: 'library', sbViewTok: tok } });
  // …the action sheet's mark is not copied
  assert.deepEqual(viewStep({ prev: 'search', next: 'nowplaying', state: { sbSheet: 1 }, token: tok }),
                   { op: 'push', state: { sbView: 'search', sbViewTok: tok } });
  // Now Playing → Settings: on top again (Back: Now Playing, then the view before)
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'settings', state: { sbView: 'library', sbViewTok: tok }, token: tok }),
                   { op: 'push', state: { sbView: 'nowplaying', sbViewTok: tok } });
});

test("the view it came from (its tab): back over the entry, not a second one", () => {
  const tok = 'abc';
  const st = { sbView: 'library', sbViewTok: tok };
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'library', state: st, token: tok }), { op: 'back' });
  // another tab: only the address changes (the entry stays: Back still returns)
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'search', state: st, token: tok }), { op: 'replace' });
  // an entry of an earlier page load is not ours
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'library', state: { sbView: 'library', sbViewTok: 'old' }, token: tok }),
                   { op: 'replace' });
  // tab to tab, the first view, the same view, a switch the history made: no entry
  assert.deepEqual(viewStep({ prev: 'library', next: 'search', state: null, token: tok }), { op: 'replace' });
  assert.deepEqual(viewStep({ prev: null, next: 'nowplaying', state: null, token: tok }), { op: 'replace' });
  assert.deepEqual(viewStep({ prev: 'settings', next: 'settings', state: null, token: tok }), { op: 'replace' });
  assert.deepEqual(viewStep({ prev: 'library', next: 'nowplaying', state: null, token: tok, push: false }), { op: 'replace' });
});

test('app.js switches views by viewStep, answers Back over a view entry, and marks it for the Library', () => {
  const act = APP.match(/function activate\(viewName, [\s\S]*?\n\}\n/)[0];
  assert.match(act, /step = viewStep\(\{ prev, next: viewName, state: history\.state, token: _navToken, push \}\);/);
  assert.match(act, /if \(step\.op === 'push'\) history\.pushState\(step\.state, '', `#\$\{viewName\}`\);/);
  assert.match(act, /history\.replaceState\(history\.state, '', `#\$\{viewName\}`\);/);
  assert.match(act, /Player\.refreshWake\?\.\(\);/);
  // a Back over a view's entry: the view hears it is shown once the Back is over
  // (the Library would stack its own entry on the one being left)
  assert.match(act, /_viewThen = \(\) => \{ _runThen\(notify\); _runThen\(then\); \};/);
  assert.match(act, /\} else \{ _runThen\(notify\); _runThen\(then\); \}/);
  // the popstate handler: after the sheet's; marks what it answered
  const sheetAt = APP.indexOf("window.addEventListener('popstate', (e) => {\n  if (_sheetBack)");
  const viewAt = APP.indexOf('// [m-view-history] (registered after the sheet');
  assert.ok(sheetAt > 0 && viewAt > sheetAt, 'the view handler follows the sheet handler');
  const h = APP.slice(viewAt, viewAt + 1400);
  assert.match(h, /e\.sbView = 'consumed';/);
  assert.match(h, /e\.sbView = 'shown';\s*activate\(hash, \{ push: false \}\);/);
  // the address typed / a hash link: no new entry
  assert.match(APP, /if \(VIEWS\[hash\] && hash !== _current\) activate\(hash, \{ push: false \}\);/);
});

test('keep the screen on: while Now Playing shows by default; always; never', () => {
  assert.equal(KEEP_SCREEN_KEY, 'sb_m_keep_screen');
  assert.deepEqual([...KEEP_SCREEN_CHOICES], ['np', 'always', 'never']);
  assert.equal(keepScreenChoice(null), 'np');
  assert.equal(keepScreenChoice('bogus'), 'np');
  assert.equal(keepScreenChoice('never'), 'never');
  assert.equal(keepScreenOn(null, 'nowplaying'), true);
  assert.equal(keepScreenOn(null, 'library'), false);
  assert.equal(keepScreenOn('np', 'settings'), false);
  assert.equal(keepScreenOn('always', 'library'), true);
  assert.equal(keepScreenOn('never', 'nowplaying'), false);
  // app.js hands the rule to the player; Settings saves the choice and asks again
  assert.match(APP, /Player\.setWakePolicy\?\.\(\(\) => \{[\s\S]*?localStorage\.getItem\(KEEP_SCREEN_KEY\)[\s\S]*?return keepScreenOn\(choice, _current\);/);
  const set = read('soniqboom/frontend/js/mobile/views/settings.js');
  assert.match(set, /<select id="set-keep-screen"/);
  assert.match(set, /localStorage\.setItem\(KEEP_SCREEN_KEY, keepScreenChoice\(keepScreen\.value\)\);[\s\S]{0,80}Player\.refreshWake\?\.\(\);/);
});

/** A fake window / document / view root: listeners by event name. */
function fakes() {
  const mk = () => {
    const on = {};
    return {
      on,
      addEventListener: (n, f) => { (on[n] ||= new Set()).add(f); },
      removeEventListener: (n, f) => { on[n]?.delete(f); },
      fire(n) { for (const f of [...(on[n] || [])]) f({ type: n }); },
    };
  };
  const win = mk(), doc = mk(), root = mk();
  doc.visibilityState = 'visible';
  return { win, doc, root };
}

test('a failed list tries again by itself: back online, the page or the view shown again', async () => {
  const { win, doc, root } = fakes();
  let showing = true, runs = 0, release;
  const stop = autoRetry(root, () => showing, () => { runs++; return new Promise((r) => { release = r; }); }, { win, doc });
  win.fire('online');
  assert.equal(runs, 1);
  // one at a time: a second event while it runs starts none
  root.fire('viewactive');
  doc.fire('visibilitychange');
  assert.equal(runs, 1);
  release(); await new Promise((r) => setTimeout(r, 0));
  root.fire('viewactive');
  assert.equal(runs, 2);
  release(); await new Promise((r) => setTimeout(r, 0));
  // a hidden page: nothing; shown again: once
  doc.visibilityState = 'hidden';
  doc.fire('visibilitychange');
  assert.equal(runs, 2);
  doc.visibilityState = 'visible';
  doc.fire('visibilitychange');
  assert.equal(runs, 3);
  release(); await new Promise((r) => setTimeout(r, 0));
  // no error on screen: nothing
  showing = false;
  win.fire('online'); root.fire('viewactive');
  assert.equal(runs, 3);
  // a retry that throws, or one that fails, leaves it ready for the next event
  showing = true;
  stop();
  win.fire('online');
  assert.equal(runs, 3);                                  // (stopped: no listener left)
  let n2 = 0;
  autoRetry(root, () => true, () => { n2++; throw new Error('x'); }, { win, doc });
  win.fire('online'); await new Promise((r) => setTimeout(r, 0));
  win.fire('online');
  assert.equal(n2, 2);
});

test('the Library, Search and Radio errors have Try again, and run it by themselves', () => {
  const lib = read('soniqboom/frontend/js/mobile/views/library.js');
  assert.match(lib, /showError\('Couldn’t load this list\. Check the connection, then try again\.', 'Try again', retry\);/);
  assert.match(lib, /autoRetry\(root, \(\) => !!_errRetry && emptyEl\.dataset\.kind === 'error'/);
  const search = read('soniqboom/frontend/js/mobile/views/search.js');
  assert.match(search, /again\.addEventListener\('click', \(\) => \{[\s\S]{0,160}runQuery\(\{ exact \}\);/);
  assert.match(search, /autoRetry\(root, \(\) => !!_failed/);
  const radio = read('soniqboom/frontend/js/mobile/views/radio.js');
  assert.match(radio, /autoRetry\(root, \(\) => !!_retry/);
});

test('the play keys read a track still starting: pause glyph, busy, STARTING on the display', () => {
  assert.match(APP, /Player\.on\('startingchange'/);
  assert.match(APP, /const starting = Player\.isStarting === true;/);
  assert.match(APP, /mini\.dataset\.state = starting \? 'starting' : playing \? 'playing' : 'paused';/);
  const np = read('soniqboom/frontend/js/mobile/views/nowplaying.js');
  assert.match(np, /Player\.on\('startingchange', \(\) => \{\s*if \(!MobileRadio\.active\) paintState\(\);/);
  assert.match(np, /\(starting \? 'STARTING' : ''\)/);
  const css = read('soniqboom/frontend/css/mobile.css');
  assert.match(css, /\.m-miniplayer\[data-state="starting"\] \.m-mp-play::before,\s*\.m-np\[data-starting="on"\] \.m-np-btn\.primary::before \{\s*background: var\(--hx-amber\);/);
});

test("the phone's theme colour follows the scheme (the top bar's colour); the shared manifest is the desktop's too", () => {
  const html = read('soniqboom/frontend/mobile.html');
  const metas = [...html.matchAll(/<meta name="theme-color"([^>]*)>/g)].map((m) => m[1]);
  assert.equal(metas.length, 2);
  assert.ok(metas.some((a) => /media="\(prefers-color-scheme: dark\)"/.test(a) && /content="#2a2c30"/.test(a)), metas.join(' | '));
  assert.ok(metas.some((a) => /media="\(prefers-color-scheme: light\)"/.test(a) && /content="#dfe1e4"/.test(a)), metas.join(' | '));
});

test('a reload on a view entry: the entry is this load\'s, so its tab goes back over it', () => {
  const old = { sbView: 'library', sbViewTok: 'old' };
  assert.deepEqual(adoptViewEntry(old, 'nowplaying', 'new'), { sbView: 'library', sbViewTok: 'new' });
  assert.deepEqual(adoptViewEntry(old, 'settings', 'new'), { sbView: 'library', sbViewTok: 'new' });
  // …and viewStep then goes back over it (before: a replace — one Back more, doing nothing)
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'library', state: old, token: 'new' }), { op: 'replace' });
  assert.deepEqual(viewStep({ prev: 'nowplaying', next: 'library', state: adoptViewEntry(old, 'nowplaying', 'new'),
                              token: 'new' }), { op: 'back' });
  // not: this load's own, no view entry, another view's hash, a sheet's entry left over, the Library's
  assert.equal(adoptViewEntry({ sbView: 'library', sbViewTok: 'new' }, 'nowplaying', 'new'), null);
  assert.equal(adoptViewEntry(null, 'nowplaying', 'new'), null);
  assert.equal(adoptViewEntry(old, 'library', 'new'), null);
  assert.equal(adoptViewEntry({ ...old, sbSheet: true }, 'nowplaying', 'new'), null);
  assert.equal(adoptViewEntry({ sbLib: true }, 'nowplaying', 'new'), null);
  // app.js puts it in before the first view shows; a view first mounted by a
  // Back over the entry hears ``viewactive`` once the Back is over
  assert.match(APP, /const own = adoptViewEntry\(history\.state, \(location\.hash \|\| ''\)\.replace\(\/\^#\/, ''\), _navToken\);\s*if \(own\) history\.replaceState\(own, ''\);[\s\S]{0,80}activate\(initialView\(\)\);/);
  assert.match(APP, /if \(step\.op === 'back' && viewName === 'library'\) notify = \(\) => v\.el\.dispatchEvent\(new CustomEvent\('viewactive'\)\);/);
  // the Library takes an entry of its own an earlier load left as its own (and out, at the top)
  const LIB = read('soniqboom/frontend/js/mobile/views/library.js');
  const sync = LIB.match(/function syncHistory\(\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(sync, /if \(!_pushed && history\.state && history\.state\[SENTINEL\] && !history\.state\.sbSheet\) _pushed = true;/);
});

test('a pressed Try again hands its focus to a key that stays', () => {
  const doc = { activeElement: null };
  const key = { id: 'retry' };
  const chip = { focused: 0, focus() { this.focused++; doc.activeElement = this; } };
  doc.activeElement = key;
  assert.equal(retryFocus(key, () => chip, { doc }), true);
  assert.equal(chip.focused, 1);
  assert.equal(doc.activeElement, chip);
  // not held (a tap in Safari never focuses it): nothing moves
  doc.activeElement = { id: 'other' };
  assert.equal(retryFocus(key, () => chip, { doc }), false);
  assert.equal(chip.focused, 1);
  // no key that stays: no throw
  doc.activeElement = key;
  assert.equal(retryFocus(key, () => null, { doc }), true);
  assert.equal(retryFocus(key, () => { throw new Error('x'); }, { doc }), true);
  // wired in the Library (Back key, else the chip), the Search (its scope) and the Radio (its tab)
  const LIB = read('soniqboom/frontend/js/mobile/views/library.js');
  const SEARCH = read('soniqboom/frontend/js/mobile/views/search.js');
  const RADIO = read('soniqboom/frontend/js/mobile/views/radio.js');
  assert.match(LIB, /const had = retryFocus\(b, steadyKey\);/);
  assert.match(LIB, /return !crumbBar\.classList\.contains\('hidden'\) \? backBtn : groupBar\.querySelector\('\.m-group-chip\.active'\);/);
  assert.match(LIB, /function takeRetryFocus\(b\) \{\s*if \(!b \|\| _retryFocusGen !== viewGen\) return;/);
  assert.match(SEARCH, /const had = retryFocus\(again, \(\) => scopesEl\.querySelector\('\[aria-checked="true"\]'\)\);/);
  assert.match(RADIO, /const had = retryFocus\(key, \(\) => root\.querySelector\('\.m-group-chip\.active'\)\);/);
});
