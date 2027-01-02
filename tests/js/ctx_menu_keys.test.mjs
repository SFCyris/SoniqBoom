// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The row context menu owns the arrow keys while it is open (library.js
// region ``[ctx-keys:begin]``, run as is against stubs): ↑/↓ move the focus
// through its buttons (wrapping) and Home/End to the ends, each with
// preventDefault + stopPropagation — the listener is a document CAPTURE one,
// so the global shortcuts (↑/↓ = volume) never see the key; Esc closes the
// menu and puts the focus back on the row it was opened on.  The rating
// stars are keys (UX6 B4): one stop for ↑/↓ (roving tabindex — the current
// rating's star), ←/→ move between them (with ``[rating-keys]``' clamp).
// Run: node --test tests/js/ctx_menu_keys.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

function harness() {
  const doc = { activeElement: null, body: { tag: 'body' }, documentElement: { tag: 'html' } };
  const btn = (name) => { const b = { name, focus() { doc.activeElement = b; } }; return b; };
  const items = ['Play', 'Play next', 'Add to queue', 'Get info'].map(btn);
  const row = { tag: 'tr', isConnected: true, attrs: {}, focused: 0,
                hasAttribute(k) { return k in this.attrs; },
                set tabIndex(v) { this.attrs.tabindex = v; },
                focus(o) { this.focused++; this.focusOpts = o; doc.activeElement = this; } };
  const state = { menu: { querySelectorAll: () => items, contains: (el) => items.includes(el) }, closed: 0 };
  const tbody = { querySelector: (sel) => (sel === 'tr[data-idx="7"]' ? row : null) };
  const api = new Function('document', 'tbody', 'state', `
    let _ctxMenu = state.menu;
    ${region('rating-keys')}
    function _closeCtxMenu() { state.closed++; _ctxMenu = null; _ctxOpener = null; }
    ${region('ctx-keys')}
    _ctxOpener = { idx: 7, prev: document.body };
    return { _onCtxKey };
  `)(doc, tbody, state);
  const key = (k, target = doc.activeElement) => {
    const ev = { key: k, target, prevented: 0, stopped: 0,
                 preventDefault() { this.prevented++; }, stopPropagation() { this.stopped++; } };
    api._onCtxKey(ev);
    return ev;
  };
  items[0].focus();                       // the menu opens with its first item focused
  return { doc, items, row, state, key, api };
}

test('↓ / ↑ move through the items, wrap, and never reach the global handler', () => {
  const h = harness();
  let ev = h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'Play next');
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
  h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'Add to queue');
  h.key('ArrowDown'); h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'Play');           // wrapped
  ev = h.key('ArrowUp');
  assert.equal(h.doc.activeElement.name, 'Get info');       // wrapped back
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
});

test('Home / End go to the first / last item', () => {
  const h = harness();
  h.key('End');
  assert.equal(h.doc.activeElement.name, 'Get info');
  h.key('Home');
  assert.equal(h.doc.activeElement.name, 'Play');
});

test('Esc closes the menu and puts the focus back on its row', () => {
  const h = harness();
  const ev = h.key('Escape');
  assert.equal(h.state.closed, 1);
  assert.equal(h.doc.activeElement, h.row);
  assert.equal(h.row.attrs.tabindex, -1);
  assert.deepEqual(h.row.focusOpts, { preventScroll: true });
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
});

test('other keys pass (Enter presses the focused item; letters reach their shortcuts)', () => {
  const h = harness();
  for (const k of ['Enter', ' ', 'a', 'Tab']) {
    const ev = h.key(k);
    assert.deepEqual([ev.prevented, ev.stopped], [0, 0], k);
  }
});

test('←/→ stay in the menu (no seek); a menu opened by touch (focus nowhere) takes ↓ too', () => {
  const h = harness();
  for (const k of ['ArrowLeft', 'ArrowRight']) {
    const ev = h.key(k);
    assert.deepEqual([ev.prevented, ev.stopped], [1, 1], k);
    assert.equal(h.doc.activeElement.name, 'Play');
  }
  h.doc.activeElement = h.doc.body;
  const ev = h.key('ArrowDown', h.doc.body);
  assert.equal(h.doc.activeElement.name, 'Play');
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
});

test('keys typed with the focus outside the menu (Tab to a field) are left alone', () => {
  const h = harness();
  const field = { tag: 'input' };
  for (const k of ['ArrowDown', 'ArrowUp', 'Home', 'ArrowLeft']) {
    const ev = h.key(k, field);
    assert.deepEqual([ev.prevented, ev.stopped], [0, 0], k);
  }
  assert.equal(h.doc.activeElement.name, 'Play');
});

test('the listener is a capture one on the document and the menu has its roles', () => {
  assert.match(SRC, /document\.addEventListener\('keydown', _onCtxKey, true\);/);
  assert.match(SRC, /menu\.setAttribute\('role', 'menu'\);/);
  assert.match(SRC, /el\.setAttribute\('role', 'menuitem'\);/);
  assert.match(SRC, /_ctxOpener = \{ idx: i, prev: document\.activeElement \};/);
});

// ── The rating stars (UX6 B4) ───────────────────────────────────────────────
// A menu of Play / Add to queue, the five stars (the track rated 3: star 3 is
// the roving stop), then Get info.  querySelectorAll honours the one selector
// part that matters here: ``:not([tabindex="-1"])``.
function starHarness(rating = 3) {
  const doc = { activeElement: null, body: { tag: 'body' }, documentElement: { tag: 'html' } };
  const mk = (name, extra = {}) => {
    const b = { name, tabIndex: 0, classList: { contains: (c) => (b.cls || []).includes(c) },
                focus() { doc.activeElement = b; }, ...extra };
    return b;
  };
  const rowEl = { querySelectorAll: (sel) => (sel === '.ctx-star' ? stars : []) };
  const stars = [1, 2, 3, 4, 5].map((v) => mk(`star${v}`, {
    cls: ['ctx-star'], dataset: { val: String(v) }, tabIndex: v === Math.max(1, rating) ? 0 : -1, parentNode: rowEl,
  }));
  const before = [mk('Play'), mk('Add to queue')];
  const after = [mk('Get info')];
  const all = [...before, ...stars, ...after];
  const menu = {
    querySelectorAll: (sel) => (sel.includes(':not([tabindex="-1"])') ? all.filter((b) => b.tabIndex !== -1) : all),
    contains: (el) => all.includes(el),
  };
  const state = { menu, closed: 0 };
  const api = new Function('document', 'tbody', 'state', `
    let _ctxMenu = state.menu;
    ${region('rating-keys')}
    function _closeCtxMenu() { state.closed++; _ctxMenu = null; _ctxOpener = null; }
    ${region('ctx-keys')}
    return { _onCtxKey };
  `)(doc, { querySelector: () => null }, state);
  const key = (k, target = doc.activeElement) => {
    const ev = { key: k, target, prevented: 0, stopped: 0,
                 preventDefault() { this.prevented++; }, stopPropagation() { this.stopped++; } };
    api._onCtxKey(ev);
    return ev;
  };
  before[0].focus();
  return { doc, stars, key };
}

test('↓ reaches the stars as one stop: the current rating\'s star, then on past them', () => {
  const h = starHarness(3);
  h.key('ArrowDown');                                   // Add to queue
  h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'star3');
  h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'Get info');   // not star4
  h.key('ArrowUp');
  assert.equal(h.doc.activeElement.name, 'star3');
});

test('an unrated track: the stop is the first star', () => {
  const h = starHarness(0);
  h.key('ArrowDown'); h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'star1');
});

test('←/→ move between the stars (clamped at 1 and 5), the stop moves with them, and never seek', () => {
  const h = starHarness(3);
  h.key('ArrowDown'); h.key('ArrowDown');
  let ev = h.key('ArrowRight');
  assert.equal(h.doc.activeElement.name, 'star4');
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
  h.key('ArrowRight'); h.key('ArrowRight');
  assert.equal(h.doc.activeElement.name, 'star5');      // stays at 5
  assert.deepEqual(h.stars.map((s) => s.tabIndex), [-1, -1, -1, -1, 0]);
  for (let i = 0; i < 6; i++) ev = h.key('ArrowLeft');
  assert.equal(h.doc.activeElement.name, 'star1');
  assert.deepEqual([ev.prevented, ev.stopped], [1, 1]);
  assert.deepEqual(h.stars.map((s) => s.tabIndex), [0, -1, -1, -1, -1]);
  // ↓ / ↑ leave the row from the star now holding the stop, and come back to it
  h.key('ArrowDown');
  assert.equal(h.doc.activeElement.name, 'Get info');
  h.key('ArrowUp');
  assert.equal(h.doc.activeElement.name, 'star1');
});

test('Enter / Space on a star are its own (a native button press: the rating)', () => {
  const h = starHarness(3);
  h.key('ArrowDown'); h.key('ArrowDown');
  for (const k of ['Enter', ' ']) {
    const ev = h.key(k);
    assert.deepEqual([ev.prevented, ev.stopped], [0, 0], k);
  }
});

test('the stars are buttons with a radio role, a label, a roving tabindex and a keyboard refocus', () => {
  assert.match(SRC, /const star = document\.createElement\('button'\);/);
  assert.match(SRC, /star\.setAttribute\('role', 'menuitemradio'\);/);
  assert.match(SRC, /star\.setAttribute\('aria-checked', s === cur \? 'true' : 'false'\);/);
  assert.match(SRC, /star\.setAttribute\('aria-label', `\$\{s\} star\$\{s === 1 \? '' : 's'\}`\);/);
  assert.match(SRC, /star\.tabIndex = s === Math\.max\(1, cur\) \? 0 : -1;/);
  assert.match(SRC, /if \(ev\.detail === 0\) _refocusCtxOpener\(opener\);/);
});
