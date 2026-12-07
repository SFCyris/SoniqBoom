// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The desktop's global keyboard shortcuts (app.js document keydown) must not
// fire where a control owns the key: a focused <select> (↑/↓ pick an option,
// letters type ahead), anywhere while Settings (#admin-overlay) is open, and
// Space on a focused native button / summary / link (it presses that control).
// Shortcuts still fire with nothing interactive focused, and letter shortcuts
// still reach the handler from a focused station row (role=button).  The REAL
// handler from app.js runs against stubs.
// Run: node --test tests/js/global_keys_guard.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/app.js'), 'utf8');

const SRC = (() => {
  const a = APP.indexOf("document.addEventListener('keydown', (e) => {\n  // Don't intercept when typing");
  const b = APP.indexOf('\n});\n', a);
  assert.ok(a > 0 && b > a, 'global keydown handler not found in app.js');
  return APP.slice(a, b + 4);
})();

// A tiny element model: enough of matches()/closest() for the guard's selectors.
function el(tagName, { role = null, href = false, parent = null } = {}) {
  const node = { tagName, isContentEditable: false, parentElement: parent, blur() {} };
  const one = (sel) => {
    sel = sel.trim();
    let m = sel.match(/^\[role="(\w+)"\]$/);
    if (m) return role === m[1];
    m = sel.match(/^(\w+)\[href\]$/);
    if (m) return tagName === m[1].toUpperCase() && href;
    return tagName === sel.toUpperCase();
  };
  node.matches = (s) => s.split(',').some(one);
  node.closest = (s) => { for (let n = node; n; n = n.parentElement) if (n.matches(s)) return n; return null; };
  return node;
}

function harness({ settingsOpen = false } = {}) {
  const calls = [];
  let handler = null;
  const overlay = { getClientRects: () => (settingsOpen ? [{}] : []) };
  const hiddenOverlay = { classList: { contains: () => true, toggle() {}, add() {} } };
  const document = {
    addEventListener: (type, fn) => { if (type === 'keydown') handler = fn; },
    querySelector: () => null,                          // no focused [role=dialog]
    getElementById: (id) => (id === 'admin-overlay' ? overlay : { focus: () => calls.push('focus:' + id) }),
    body: { classList: { contains: () => false } },
  };
  const volBar = { value: '0.5' };
  const Player = {
    playPause: () => calls.push('playPause'),
    setVolume: (v) => calls.push('setVolume:' + v),
    toggleRepeat: () => { calls.push('repeat'); return 'all'; },
  };
  const stubs = {
    document, volBar, Player,
    _shortcutsOverlay: hiddenOverlay, _linksOverlay: null, npArt: null,
    closeNowPlayingArt() {}, toggleNowPlayingArt: () => calls.push('npArt'),
    localStorage: { setItem() {} },
    _toggleShuffleFromUi: () => calls.push('shuffle'),
    _renderRepeatBtn() {},
    loadVisualizer: () => { calls.push('visualizer'); return Promise.resolve({ toggleMode() {} }); },
    Equalizer: { toggle: () => calls.push('eq') },
    Queue: { toggle: () => calls.push('queue') },
    _openNowPlayingInfo: () => calls.push('info'),
    Library: { playFocused: () => calls.push('playFocused'), navigateTrack: () => calls.push('nav'),
               addFocusedToQueue: () => calls.push('addq') },
    _deactivateAllNav: () => calls.push('nav-reset'),
    smartViews: {}, views: {},
  };
  const names = Object.keys(stubs);
  // _prevVolume is a module-level let in app.js; give it one here too.
  new Function(...names, `let _prevVolume = 0.8;\n${SRC}`)(...names.map((k) => stubs[k]));
  assert.ok(handler, 'handler registered');
  const press = (target, code, key) => {
    let prevented = false;
    handler({ target, code, key: key ?? (code === 'Space' ? ' ' : code.replace(/^Key/, '').toLowerCase()),
              metaKey: false, ctrlKey: false, altKey: false, shiftKey: false,
              preventDefault: () => { prevented = true; } });
    return prevented;
  };
  return { calls, press, volBar };
}

const BODY = el('BODY');

test('nothing focused: Space plays/pauses, ↓ lowers the volume, S shuffles', () => {
  const h = harness();
  assert.equal(h.press(BODY, 'Space'), true);
  h.press(BODY, 'ArrowDown', 'ArrowDown');
  h.press(BODY, 'KeyS');
  assert.deepEqual(h.calls, ['playPause', 'setVolume:0.45', 'shuffle']);
  assert.equal(String(h.volBar.value), '0.45');
});

test('a focused <select>: ↓ / ↑ / letters / Space reach the select, not the shortcuts', () => {
  const h = harness();
  const sel = el('SELECT');
  for (const [code, key] of [['ArrowDown', 'ArrowDown'], ['ArrowUp', 'ArrowUp'], ['KeyS'], ['KeyM'], ['Space']]) {
    assert.equal(h.press(sel, code, key), false, `${code} was prevented on the select`);
  }
  assert.deepEqual(h.calls, []);
  assert.equal(h.volBar.value, '0.5', 'volume unchanged');
});

test('Settings open: Space, arrows, letters and digits do nothing — focus inside or on body', () => {
  const h = harness({ settingsOpen: true });
  const insideBtn = el('BUTTON');
  for (const target of [BODY, insideBtn, el('DIV')]) {
    for (const [code, key] of [['Space'], ['ArrowDown', 'ArrowDown'], ['KeyS'], ['KeyR'], ['KeyM'],
                               ['KeyV'], ['KeyE'], ['KeyQ'], ['KeyH'], ['KeyD'], ['Digit2', '2'], ['Slash', '/'],
                               ['Enter', 'Enter']]) {
      assert.equal(h.press(target, code, key), false, `${code} prevented behind Settings`);
    }
  }
  assert.deepEqual(h.calls, []);
  assert.equal(h.volBar.value, '0.5');
});

test('Space on a focused native <button> / <summary> / link is left to that control', () => {
  const h = harness();
  const summary = el('SUMMARY');
  const iconInButton = el('SPAN', { parent: el('BUTTON') });
  for (const target of [el('BUTTON'), summary, el('A', { href: true }), iconInButton]) {
    assert.equal(h.press(target, 'Space'), false, `Space prevented on ${target.tagName}`);
  }
  assert.deepEqual(h.calls, [], 'no playPause');
  // a link without href is not a control: Space still plays/pauses there
  h.press(el('A'), 'Space');
  assert.deepEqual(h.calls, ['playPause']);
});

test('a focused native button still passes letter shortcuts and ↑/↓ (only Space is its own)', () => {
  const h = harness();
  const btn = el('BUTTON');
  h.press(btn, 'KeyS');
  h.press(btn, 'ArrowUp', 'ArrowUp');
  assert.deepEqual(h.calls, ['shuffle', 'setVolume:0.55']);
});

test('a focused station row (role=button): letters still fire, Space/arrows/Enter stay with the row', () => {
  const h = harness();
  const row = el('DIV', { role: 'button' });
  h.press(row, 'KeyV');
  h.press(row, 'KeyE');
  assert.deepEqual(h.calls, ['visualizer', 'eq']);
  h.calls.length = 0;
  for (const [code, key] of [['Space'], ['ArrowDown', 'ArrowDown'], ['Enter', 'Enter']]) h.press(row, code, key);
  assert.deepEqual(h.calls, []);
});

test('Enter is unchanged: plays the focused track from body, a native button keeps it', () => {
  const h = harness();
  assert.equal(h.press(BODY, 'Enter', 'Enter'), true);
  assert.equal(h.press(el('BUTTON'), 'Enter', 'Enter'), false);
  assert.deepEqual(h.calls, ['playFocused']);
});
