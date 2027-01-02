// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// R1 U7 — the desktop's playback keys and the shortcut sheet (app.js):
//   * → / ← seek 10 s forward / back, Shift+→ / ← press the player bar's
//     ►► / ◄◄ (next / previous track; they surf the stations in radio mode);
//   * never where something else owns the arrows — a widget that handled the
//     key already (defaultPrevented), a composite widget (slider, tabs, tree,
//     list box, menu…), Track Info (its ← / → step through the tracks), a
//     text field / select, Settings, a focused dialog;
//   * ↑ / ↓ stay the volume;
//   * the ? sheet is a modal dialog: focus on its × when it opens, trapped
//     while open, back where it was when it closes (Escape, ?, ×, backdrop).
// The REAL code from app.js runs against stubs.
// Run: node --test tests/js/playback_keys.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/app.js'), 'utf8');
const HTML = readFileSync(resolve(HERE, '../../soniqboom/frontend/index.html'), 'utf8');

const slice = (from, to, what) => {
  const a = APP.indexOf(from);
  const b = APP.indexOf(to, a + from.length);
  assert.ok(a > 0 && b > a, `${what} not found in app.js`);
  return APP.slice(a, b);
};
// The arrow-owner list + the global handler.
const HANDLER = (() => {
  const a = APP.indexOf('// Widgets whose arrow keys are their own');
  const b = APP.indexOf('\n});\n', APP.indexOf("document.addEventListener('keydown', (e) => {\n  // Don't intercept when typing"));
  assert.ok(a > 0 && b > a, 'global keydown handler not found');
  return APP.slice(a, b + 4);
})();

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

function harness({ tiOpen = false, settingsOpen = false, dialogFocused = false } = {}) {
  const calls = [];
  let handler = null;
  const overlay = { getClientRects: () => (settingsOpen ? [{}] : []) };
  const hidden = { classList: { contains: () => true } };
  const document = {
    addEventListener: (type, fn) => { if (type === 'keydown') handler = fn; },
    querySelector: () => (dialogFocused ? {} : null),
    getElementById: (id) => (id === 'admin-overlay' ? overlay : { focus() {} }),
    body: { classList: { contains: (c) => c === 'ti-open' && tiOpen } },
  };
  const volBar = { value: '0.5' };
  const stubs = {
    document, volBar,
    Player: { playPause: () => calls.push('playPause'), setVolume: (v) => calls.push('vol:' + v) },
    btnNext: { click: () => calls.push('next') },
    btnPrev: { click: () => calls.push('prev') },
    _seekBySec: (s) => calls.push('seek:' + s),
    _openShortcuts: () => calls.push('open-sheet'),
    _closeShortcuts: () => calls.push('close-sheet'),
    _shortcutsOverlay: hidden, _linksOverlay: null, npArt: null,
    Library: { playFocused: () => calls.push('playFocused') },
    // (app.js's one volume path — its own test: volume_ui)
    _applyVolume: (v) => { volBar.value = v; calls.push('vol:' + v); },
    _toggleMute: () => calls.push('mute'),
  };
  const names = Object.keys(stubs);
  new Function(...names, `let _prevVolume = 0.8;\n${HANDLER}`)(...names.map((k) => stubs[k]));
  assert.ok(handler);
  const press = (target, code, { shift = false, key = code, prevented = false, repeat = false } = {}) => {
    let p = prevented;
    handler({ target, code, key, shiftKey: shift, metaKey: false, ctrlKey: false, altKey: false, repeat,
              get defaultPrevented() { return p; }, preventDefault: () => { p = true; } });
    return p;
  };
  return { calls, press };
}

const BODY = el('BODY');

test('→ / ← seek 10 s, Shift+→ / ← press ►► / ◄◄ — from the page, a button, a list row', () => {
  for (const target of [BODY, el('BUTTON'), el('DIV', { role: 'listitem' }), el('TR')]) {
    const h = harness();
    assert.equal(h.press(target, 'ArrowRight'), true, 'prevented (no page scroll)');
    h.press(target, 'ArrowLeft');
    h.press(target, 'ArrowRight', { shift: true });
    h.press(target, 'ArrowLeft', { shift: true });
    assert.deepEqual(h.calls, ['seek:10', 'seek:-10', 'next', 'prev'], target.tagName);
  }
});

test('a held Shift+→ moves one track, not one per auto-repeat; a held → keeps seeking', () => {
  const h = harness();
  h.press(BODY, 'ArrowRight', { shift: true });
  assert.equal(h.press(BODY, 'ArrowRight', { shift: true, repeat: true }), true, 'still prevented');
  h.press(BODY, 'ArrowRight', { repeat: true });
  assert.deepEqual(h.calls, ['next', 'seek:10']);
});

test('↑ / ↓ are still the volume, Space still play / pause', () => {
  const h = harness();
  h.press(BODY, 'ArrowUp');
  h.press(BODY, 'ArrowDown');
  h.press(BODY, 'Space', { key: ' ' });
  assert.deepEqual(h.calls, ['vol:0.55', 'vol:0.5', 'playPause']);
});

test('a widget that owns the arrows keeps them (slider, tabs, radios, tree, list box, menu, splitter)', () => {
  const owners = ['slider', 'tablist', 'tab', 'radiogroup', 'radio', 'tree', 'treeitem', 'listbox', 'option',
                  'grid', 'menu', 'menuitem', 'menuitemradio', 'toolbar', 'spinbutton', 'separator'];
  for (const role of owners) {
    const h = harness();
    const inside = el('SPAN', { parent: el('DIV', { role }) });
    for (const shift of [false, true]) {
      assert.equal(h.press(inside, 'ArrowRight', { shift }), false, `${role}: prevented`);
      h.press(inside, 'ArrowLeft', { shift });
    }
    assert.deepEqual(h.calls, [], role);
  }
  // role=button rows (station rows, folder-tree rows) were already theirs
  const h = harness();
  h.press(el('DIV', { role: 'button' }), 'ArrowRight');
  h.press(el('DIV', { role: 'button' }), 'ArrowLeft', { shift: true });
  assert.deepEqual(h.calls, []);
});

test('a key a list already handled (defaultPrevented) is not seen again', () => {
  const h = harness();
  h.press(el('DIV'), 'ArrowRight', { prevented: true });
  h.press(el('DIV'), 'ArrowLeft', { prevented: true, shift: true });
  assert.deepEqual(h.calls, []);
});

test('Track Info open: ← / → are its own (step the tracks) — no seek, no next', () => {
  const h = harness({ tiOpen: true });
  assert.equal(h.press(BODY, 'ArrowRight'), false);
  h.press(BODY, 'ArrowLeft', { shift: true });
  assert.deepEqual(h.calls, []);
});

test('text fields, selects, Settings and a focused dialog keep every arrow', () => {
  for (const target of [el('INPUT'), el('TEXTAREA'), el('SELECT')]) {
    const h = harness();
    h.press(target, 'ArrowRight'); h.press(target, 'ArrowLeft', { shift: true });
    assert.deepEqual(h.calls, [], target.tagName);
  }
  for (const opts of [{ settingsOpen: true }, { dialogFocused: true }]) {
    const h = harness(opts);
    h.press(BODY, 'ArrowRight'); h.press(BODY, 'ArrowLeft', { shift: true });
    assert.deepEqual(h.calls, [], JSON.stringify(opts));
  }
});

test('? opens / closes the sheet through its dialog functions', () => {
  const h = harness();
  h.press(BODY, 'Slash', { key: '?', shift: true });
  assert.deepEqual(h.calls, ['open-sheet']);
});

// ── _seekBySec ────────────────────────────────────────────────────────────────
function seeker({ duration = 200, current = 50, station = false } = {}) {
  const seeks = [];
  const Player = { stationMode: station, currentTime: current, seek: (pct) => seeks.push(pct) };
  const fn = new Function('Player', '_tuLatest', '_tuLast',
    `${slice('function _seekBySec(sec) {', '\n}\n', '_seekBySec')}\n}\nreturn _seekBySec;`)(
    Player, duration === null ? null : { duration }, { pct: 0 });
  return { fn, seeks };
}

test('the seek: ±10 s of the length, clamped to the track; nothing in a station or without a length', () => {
  let s = seeker();
  s.fn(10); s.fn(-10);
  assert.deepEqual(s.seeks, [30, 20]);                    // 60 s and 40 s of 200 s
  s = seeker({ current: 195 }); s.fn(10);
  assert.deepEqual(s.seeks, [100]);                       // the end, not past it
  s = seeker({ current: 4 }); s.fn(-10);
  assert.deepEqual(s.seeks, [0]);
  for (const o of [{ station: true }, { duration: 0 }, { duration: null }, { duration: Infinity }]) {
    s = seeker(o); s.fn(10);
    assert.deepEqual(s.seeks, [], JSON.stringify(o));
  }
});

// ── The sheet as a dialog ─────────────────────────────────────────────────────
function fakeDom() {
  const doc = { activeElement: null };
  const node = (name) => {
    const n = {
      name, isConnected: true, children: [], parent: null, listeners: {},
      classList: {
        set: new Set(),
        contains(c) { return this.set.has(c); }, add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); },
      },
      addEventListener(t, fn) { (n.listeners[t] ||= []).push(fn); },
      contains(x) { for (let p = x; p; p = p.parent) if (p === n) return true; return false; },
      focus() { doc.activeElement = n; },
      shown: true,
      getClientRects() { return n.shown ? [{}] : []; },
      fire(t, ev = {}) { (n.listeners[t] || []).forEach((fn) => fn({ target: n, preventDefault() {}, stopPropagation() {}, ...ev })); },
    };
    return n;
  };
  const body = node('body');
  const overlay = node('overlay'); overlay.classList.add('hidden');
  const close = node('close'); close.parent = overlay;
  const opener = node('opener'); opener.parent = body;
  doc.body = body;
  doc.activeElement = body;
  doc.getElementById = (id) => ({ 'shortcuts-overlay': overlay, 'shortcuts-close': close }[id]);
  const traps = [];
  const trapFocus = (root) => { const t = { root, released: false }; traps.push(t); return () => { t.released = true; }; };
  const api = new Function('document', 'trapFocus',
    `${slice("const _shortcutsOverlay = document.getElementById('shortcuts-overlay');", '// ── Find-music', 'sheet')}
     return { open: _openShortcuts, close: _closeShortcuts };`)(doc, trapFocus);
  return { doc, overlay, close, opener, body, traps, api };
}

test('the sheet: focus on × when it opens, trapped, back on the opener after Escape', () => {
  const d = fakeDom();
  d.opener.focus();
  d.api.open();
  assert.equal(d.overlay.classList.contains('hidden'), false);
  assert.equal(d.doc.activeElement, d.close, 'focus on the ×');
  assert.equal(d.traps.length, 1);
  assert.equal(d.traps[0].root, d.overlay, 'Tab trapped in the sheet');
  d.api.open();                                   // a second open stacks nothing
  assert.equal(d.traps.length, 1);
  d.overlay.fire('keydown', { key: 'Escape' });
  assert.equal(d.overlay.classList.contains('hidden'), true);
  assert.equal(d.doc.activeElement, d.opener, 'focus back where it was');
  assert.equal(d.traps[0].released, true);
});

test('the sheet closes on ?, on × and on its backdrop — focus back each time', () => {
  for (const how of ['?', 'x', 'backdrop']) {
    const d = fakeDom();
    d.opener.focus();
    d.api.open();
    if (how === '?') d.overlay.fire('keydown', { key: '?' });
    else if (how === 'x') d.close.fire('click');
    else d.overlay.fire('click');               // (target = the overlay itself)
    assert.equal(d.overlay.classList.contains('hidden'), true, how);
    assert.equal(d.doc.activeElement, d.opener, how);
    assert.equal(d.traps[0].released, true, how);
  }
});

test('opened with nothing focused: closing leaves the focus alone; a gone opener is not focused', () => {
  let d = fakeDom();
  d.api.open();
  d.api.close();
  assert.equal(d.doc.activeElement, d.close, 'nothing to go back to (the × is hidden with the sheet)');
  d = fakeDom();
  d.opener.focus();
  d.api.open();
  d.opener.isConnected = false;
  d.api.close();
  assert.notEqual(d.doc.activeElement, d.opener);
  // an opener that is hidden as the sheet opens (the guide's link) is not remembered
  d = fakeDom();
  d.opener.focus();
  d.opener.shown = false;
  d.api.open();
  d.api.close();
  assert.notEqual(d.doc.activeElement, d.opener);
});

test('markup: the sheet is a labelled modal dialog listing the new keys; the guide link opens it as a dialog', () => {
  const tag = HTML.match(/<div id="shortcuts-overlay"[^>]*>/)[0];
  assert.match(tag, /role="dialog"/);
  assert.match(tag, /aria-modal="true"/);
  assert.match(tag, /aria-labelledby="shortcuts-title"/);
  assert.match(HTML, /id="shortcuts-title"[^>]*>Keyboard Shortcuts</);
  const sheet = HTML.slice(HTML.indexOf('id="shortcuts-overlay"'), HTML.indexOf('<!-- `crossorigin'));
  for (const s of ['Next track', 'Previous track', 'Forward / back 10 seconds', 'move the row up / down',
                   'remove the row']) assert.ok(sheet.includes(s), s);
  const link = slice("getElementById('welcome-shortcuts-link')", '});', 'welcome link');
  assert.match(link, /_closeWelcome\(\);[\s\S]*_openShortcuts\(\);/);
  assert.doesNotMatch(link, /classList\.remove\('hidden'\)/);
});
