// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

// The ways in to two features that had none (review R1, U2 / U4):
//   * Voices (Mute / Solo): the player bar's per-voice meter is a button for a
//     tune with voices (the Voices tab's own test, voices/warm.js voicesKind),
//     X opens it (app.js's REAL keydown handler, behind the wave-1 key guard),
//     and the first tune with voices that plays gives one hint, never again.
//   * Multi-room: its links show only while ui-config says the run serves it.
// Run: node --test tests/js/discover_entries.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

const STUBS = {
  '../player.js': 'export const Player = { currentTrack: null, on() {} };',
  '../utils.js': `export const TRACKER_FORMAT_NAMES = new Set(['ProTracker']);
    export const CHIP_FORMAT_NAMES = new Set(['VGZ', 'SPC', 'ProTracker']);
    export const ADLIB_FORMAT_NAMES = new Set(['AdLib Tracker 2']);
    export const UADE_FORMAT_NAMES = new Set(['AHX']);`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/voices/warm.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});
const D = HOOKS ? await import('../../soniqboom/frontend/js/voices/discover.js') : null;
const W = HOOKS ? await import('../../soniqboom/frontend/js/voices/warm.js') : null;
// The server's answer to a read of a tune's voices (warm.js keeps its word).
async function serverSays(t, reason) {
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ voices: reason ? [] : ['a'], mute: !reason, reason }) });
  await W.readVoices(t, true);
}
const M = await import('../../soniqboom/frontend/js/multiroom_entry.js');

const SID = { id: 's1', format: 'SID' };
const VGZ = { id: 'v1', format: 'VGZ' };
const OPL = { id: 'o1', format: 'AdLib Tracker 2' };
const MP3 = { id: 'm1', format: 'MP3' };
// (a module uade plays — genre Amiga + Module: per-channel meter, no Mute / Solo)
const MOD = { id: 'p1', format: 'ProTracker', genre: ['Amiga', 'Module'] };
const STATION = { id: 'r1', format: 'SID', station: true };
const XM = { id: 'x1', format: 'ProTracker', genre: ['Tracker', 'Module'] };   // (libopenmpt: Mute / Solo)

function fakeEl() {
  const attrs = {}, classes = new Set();
  return {
    hidden: false, attrs,
    classList: { contains: (c) => classes.has(c), add: (c) => classes.add(c), remove: (c) => classes.delete(c),
                 toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); return on; } },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: (k) => { delete attrs[k]; },
  };
}

test('a tune the server says it cannot mix (an old MED, past the length cap): no Voices key', { skip }, async () => {
  // An old MED module is "OctaMED" like any other: offered until the server
  // says it can't mix it (zxtune plays MED 2–4), then not.
  const OLD = { id: 'med4', format: 'OctaMED', genre: ['Tracker', 'Module'] };
  assert.equal(D.voicesButtonOn(OLD), true, 'until the server says');
  await serverSays(OLD, 'unsupported');
  assert.equal(D.voicesButtonOn(OLD), false);
  const XM2 = { id: 'x2', format: 'ProTracker', genre: ['Tracker', 'Module'] };
  assert.equal(D.voicesButtonOn(XM2), true, 'until the server says');
  await serverSays(XM2, 'unsupported');
  assert.equal(D.voicesButtonOn(XM2), false);
  await serverSays(XM2, 'not-playing');
  assert.equal(D.voicesButtonOn(XM2), false, '"not playing" is no answer');
});

test('the meter is the Voices button exactly for a tune with voices, shown, in the player bar', { skip }, () => {
  for (const t of [SID, VGZ, OPL, XM]) assert.equal(D.voicesButtonOn(t), true, t.format);
  assert.match(D.VOICES_NONE_TEXT, /tracker/);
  for (const t of [MP3, MOD, STATION, null]) assert.equal(D.voicesButtonOn(t), false, String(t && t.format));
  assert.equal(D.voicesButtonOn(SID, { hidden: true }), false, 'hidden meter');
  assert.equal(D.voicesButtonOn(SID, { inModal: true }), false, 'over Track Info');

  const el = fakeEl();
  assert.equal(D.syncVoicesButton(el, SID), true);
  assert.deepEqual(el.attrs, { role: 'button', tabindex: '0', 'aria-label': D.VOICES_BTN_LABEL, title: D.VOICES_BTN_LABEL });
  assert.equal(el.classList.contains('vu-voices-btn'), true);
  assert.match(D.VOICES_BTN_LABEL, /Voices.*mute or solo.*\(X\)/);
  // a track without voices, the meter hidden, or moved over Track Info: a plain meter
  assert.equal(D.syncVoicesButton(el, MOD), false);
  assert.deepEqual(el.attrs, {});
  D.syncVoicesButton(el, SID);
  el.hidden = true;
  assert.equal(D.syncVoicesButton(el, SID), false);
  assert.deepEqual(el.attrs, {});
  el.hidden = false;
  el.classList.add('in-modal');
  assert.equal(D.syncVoicesButton(el, VGZ), false);
  assert.equal(el.classList.contains('vu-voices-btn'), false);
});

test('the hint: once, on the first tune with voices the server confirmed; a tune without voices keeps it; no storage, no hint', { skip }, async () => {
  const store = new Map();
  const ls = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
  assert.equal(D.takeVoicesHint(MP3, ls), false);
  assert.equal(D.takeVoicesHint(MOD, ls), false);
  assert.equal(D.takeVoicesHint(SID, ls), false, 'not before the server said yes');
  assert.equal(store.size, 0, 'a tune without voices does not use the hint up');
  await serverSays(SID, '');
  assert.equal(D.takeVoicesHint(SID, ls), true);
  assert.equal(store.get(D.VOICES_HINT_KEY), '1');
  for (const t of [SID, VGZ, OPL]) assert.equal(D.takeVoicesHint(t, ls), false, 'never again');
  const broken = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
  assert.equal(D.takeVoicesHint(SID, broken), false);
});

// ── X: the REAL global keydown handler from app.js (as global_keys_guard.test.mjs) ──
const APP = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
const SRC = (() => {
  const a = APP.indexOf("document.addEventListener('keydown', (e) => {\n  // Don't intercept when typing");
  const b = APP.indexOf('\n});\n', a);
  assert.ok(a > 0 && b > a, 'global keydown handler not found in app.js');
  return APP.slice(a, b + 4);
})();
function el(tagName) {
  const node = { tagName, isContentEditable: false, parentElement: null };
  node.matches = (s) => s.split(',').some((x) => x.trim().toUpperCase() === tagName);
  node.closest = (s) => (node.matches(s) ? node : null);
  return node;
}
function harness({ settingsOpen = false } = {}) {
  const calls = [];
  let handler = null;
  const hidden = { classList: { contains: () => true, toggle() {}, add() {} } };
  const document = {
    addEventListener: (type, fn) => { if (type === 'keydown') handler = fn; },
    querySelector: () => null,
    getElementById: (id) => (id === 'admin-overlay' ? { getClientRects: () => (settingsOpen ? [{}] : []) } : null),
    body: { classList: { contains: () => false } },
  };
  const stubs = {
    document, volBar: { value: '0.5' }, Player: {}, _shortcutsOverlay: hidden, _linksOverlay: null, npArt: null,
    localStorage: { setItem() {} }, _openVoices: () => calls.push('voices'),
    _openNowPlayingInfo: () => calls.push('info'), Queue: { toggle: () => calls.push('queue') },
    Equalizer: { toggle: () => calls.push('eq') },
  };
  const names = Object.keys(stubs);
  new Function(...names, `let _prevVolume = 0.8;\n${SRC}`)(...names.map((k) => stubs[k]));
  const press = (target, code, mods = {}) => handler({
    target, code, key: code.replace(/^Key/, '').toLowerCase(),
    metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, ...mods, preventDefault() {} });
  return { calls, press };
}

test('X opens Voices; not behind Settings, not in a <select>/<input>, not with ⌘/Ctrl', () => {
  let h = harness();
  h.press(el('BODY'), 'KeyX');
  h.press(el('BUTTON'), 'KeyX');                       // a focused button still passes letters
  assert.deepEqual(h.calls, ['voices', 'voices']);
  h = harness({ settingsOpen: true });
  h.press(el('BODY'), 'KeyX');
  assert.deepEqual(h.calls, [], 'behind Settings');
  h = harness();
  h.press(el('SELECT'), 'KeyX');
  h.press(el('INPUT'), 'KeyX');
  h.press(el('BODY'), 'KeyX', { metaKey: true });      // ⌘X cuts
  h.press(el('BODY'), 'KeyX', { ctrlKey: true });
  assert.deepEqual(h.calls, []);
});

test('X was free: no other shortcut in the desktop bundle answers KeyX', () => {
  assert.equal(APP.split("e.code === 'KeyX'").length - 1, 1, 'exactly one KeyX handler in app.js');
  const sheet = readFileSync(resolve(FE, 'index.html'), 'utf8');
  assert.equal((sheet.match(/<kbd>X<\/kbd><span>Voices/g) || []).length, 1, 'one X row on the ? sheet');
  const i = sheet.indexOf('<kbd>I</kbd><span>Track info</span>');
  const x = sheet.indexOf('<kbd>X</kbd><span>Voices');
  assert.ok(i > 0 && x > i && x - i < 200, 'the X row sits next to the panel keys (I)');
});

test('multi-room links follow ui-config: on only for multiroom === true', () => {
  assert.equal(M.multiroomOn({ multiroom: true }), true);
  for (const cfg of [{ multiroom: false }, {}, null, undefined, { multiroom: 'yes' }]) {
    assert.equal(M.multiroomOn(cfg), false, JSON.stringify(cfg));
  }
  const a = { hidden: true, style: { display: 'none' } };
  const b = { hidden: true };                           // (no style: still fine)
  assert.equal(M.paintMultiroomEntries(true, [a, b, null]), true);
  assert.deepEqual([a.hidden, a.style.display, b.hidden], [false, '', false]);
  M.paintMultiroomEntries(false, [a, b]);
  assert.deepEqual([a.hidden, a.style.display, b.hidden], [true, 'none', true]);
  assert.equal(M.MULTIROOM_URL, '/multiroom');
});

test('"skipped" or a pending read is no "no": the Voices key stays', { skip }, async () => {
  const T1 = { id: 'sk1', format: 'ProTracker', genre: ['Tracker', 'Module'] };
  await serverSays(T1, 'skipped');
  assert.equal(D.voicesButtonOn(T1), true, 'skipped expires on the server');
  const T2 = { id: 'pd1', format: 'ProTracker', genre: ['Tracker', 'Module'] };
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ voices: [], mute: false, pending: true }) });
  await W.readVoices(T2, true);
  assert.equal(D.voicesButtonOn(T2), true, 'pending: read again');
});
