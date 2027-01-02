// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX5 E5 / D5 — one volume UI for every way the volume changes (app.js): the
// slider, the speaker glyph (a mute key), M and ↑ / ↓ all keep the glyph
// (🔉 / 🔇), its tooltip, the slider, aria-valuetext and #player-bar.is-muted
// (Retro prints MUTE) in step.  M and ↑ / ↓ used to leave the glyph and its
// tooltip stale ("🔉 Mute (currently 80%)" with the slider at 0).
// The REAL volume block and global key handler from app.js run against stubs.
// Run: node --test tests/js/volume_ui.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const APP = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/app.js'), 'utf8');
const VOLUME = (() => {
  const a = APP.indexOf('// ── Volume: one UI for every way it changes');
  const b = APP.indexOf('// ── Sidebar navigation', a);
  assert.ok(a > 0 && b > a, 'volume block not found in app.js');
  return APP.slice(a, b);
})();
const HANDLER = (() => {
  const a = APP.indexOf('// Widgets whose arrow keys are their own');
  const b = APP.indexOf('\n});\n', APP.indexOf("document.addEventListener('keydown', (e) => {\n  // Don't intercept when typing"));
  assert.ok(a > 0 && b > a, 'global keydown handler not found');
  return APP.slice(a, b + 4);
})();

function classList() {
  const set = new Set();
  return { contains: (c) => set.has(c), add: (c) => set.add(c), remove: (c) => set.delete(c),
           toggle: (c, on) => { if (on === undefined ? !set.has(c) : on) set.add(c); else set.delete(c); } };
}

function harness(start = '0.8') {
  const calls = [];
  const L = {};
  const glyph = { textContent: '🔉', title: '', style: {}, A: {}, L: {},
                  setAttribute(k, v) { this.A[k] = v; }, removeAttribute(k) { delete this.A[k]; },
                  addEventListener(ev, fn) { this.L[ev] = fn; } };
  const volBar = { value: start, previousElementSibling: glyph, A: {},
                   setAttribute(k, v) { this.A[k] = v; },
                   addEventListener: (ev, fn) => { (L[ev] ||= []).push(fn); } };
  const bar = { classList: classList() };
  let keydown = null;
  const hidden = { classList: { contains: () => true } };
  const document = {
    addEventListener: (type, fn) => { if (type === 'keydown') keydown = fn; },
    querySelector: () => null,
    getElementById: (id) => (id === 'player-bar' ? bar : (id === 'admin-overlay' ? { getClientRects: () => [] } : { focus() {} })),
    body: { classList: { contains: () => false } },
  };
  const stubs = {
    document, volBar,
    Player: { setVolume: (v) => calls.push(Math.round(v * 100) / 100), playPause() {} },
    localStorage: { setItem() {} },
    btnNext: { click() {} }, btnPrev: { click() {} }, _seekBySec() {},
    _openShortcuts() {}, _closeShortcuts() {}, _shortcutsOverlay: hidden, _linksOverlay: null, npArt: null,
    Library: { playFocused() {} }, _toggleShuffleFromUi() {}, _renderRepeatBtn() {},
  };
  const names = Object.keys(stubs);
  new Function(...names, `let _prevVolume = 0.8;\n${VOLUME}\n${HANDLER}`)(...names.map((k) => stubs[k]));
  const press = (code) => keydown({ target: { tagName: 'BODY', isContentEditable: false, closest: () => null, matches: () => false },
                                    code, key: code, shiftKey: false, metaKey: false, ctrlKey: false, altKey: false,
                                    repeat: false, defaultPrevented: false, preventDefault() {} });
  const slide = (v) => { volBar.value = String(v); (L.input || []).forEach((fn) => fn()); };
  return { calls, glyph, volBar, bar, press, slide };
}

test('M mutes and unmutes: glyph, tooltip, slider, aria and the bar\'s is-muted all follow', () => {
  const h = harness('0.8');
  assert.equal(h.glyph.textContent, '🔉');
  assert.equal(h.glyph.title, 'Mute (currently 80%)');
  h.press('KeyM');
  assert.equal(Number(h.volBar.value), 0);
  assert.equal(h.glyph.textContent, '🔇', 'the glyph is not left stale');
  assert.equal(h.glyph.title, 'Unmute (80%)');
  assert.equal(h.glyph.A['aria-pressed'], 'true');
  assert.equal(h.volBar.A['aria-valuetext'], 'Muted');
  assert.ok(h.bar.classList.contains('is-muted'));
  h.press('KeyM');
  assert.equal(Number(h.volBar.value), 0.8);
  assert.equal(h.glyph.textContent, '🔉');
  assert.equal(h.glyph.title, 'Mute (currently 80%)');
  assert.ok(!h.bar.classList.contains('is-muted'));
  assert.deepEqual(h.calls, [0, 0.8]);
});

test('↑ / ↓ change the volume and the tooltip with it; ↓ to 0 shows muted', () => {
  const h = harness('0.1');
  h.press('ArrowUp');
  assert.equal(h.glyph.title, 'Mute (currently 15%)');
  assert.equal(h.volBar.A['aria-valuetext'], '15%');
  h.press('ArrowDown');
  h.press('ArrowDown');
  h.press('ArrowDown');
  assert.equal(Number(h.volBar.value), 0);
  assert.equal(h.glyph.textContent, '🔇');
  assert.ok(h.bar.classList.contains('is-muted'));
  assert.deepEqual(h.calls, [0.15, 0.1, 0.05, 0]);
});

test('the glyph click and the slider go the same way', () => {
  const h = harness('0.5');
  h.glyph.L.click();
  assert.equal(Number(h.volBar.value), 0);
  assert.equal(h.glyph.textContent, '🔇');
  assert.equal(h.glyph.title, 'Unmute (50%)');
  h.glyph.L.click();
  assert.equal(Number(h.volBar.value), 0.5);
  h.slide(0.3);
  assert.equal(h.glyph.title, 'Mute (currently 30%)');
  assert.equal(h.volBar.A['aria-valuetext'], '30%');
  h.slide(0);
  assert.equal(h.glyph.textContent, '🔇');
  assert.ok(h.bar.classList.contains('is-muted'));
  // the glyph is a real (focusable, labelled) toggle, not aria-hidden
  assert.equal(h.glyph.A.role, 'button');
  assert.equal(h.glyph.A['aria-hidden'], undefined);
});

test('Retro: the VOL legend reads MUTE while muted (CSS)', () => {
  const css = readFileSync(resolve(HERE, '../../soniqboom/frontend/css/player-styles.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(css, /:root\[data-ui-style="retro"\] #player-bar\.is-muted \.volume-wrap > span::before \{[^}]*content: 'MUTE'/);
});

test('Retro: the mute key stays a key Tab reaches, with a focus ring round its legend (CSS)', () => {
  // UX6 defect 5: Retro hid the glyph with visibility: hidden — a hidden
  // element is no Tab stop (M still muted).  It is now drawn transparent:
  // the box and the legend stay, and the key keeps its focus.
  const css = readFileSync(resolve(HERE, '../../soniqboom/frontend/css/player-styles.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  const rules = [...css.matchAll(/([^{}]+)\{([^}]*)\}/g)]
    .map(([, sel, body]) => [sel.trim(), body]);
  const key = rules.filter(([sel]) => /^:root\[data-ui-style="retro"\] #player-bar(\.is-muted)? \.volume-wrap > span(:[\w-]+)?$/.test(sel));
  assert.ok(key.length > 0, 'Retro mute key rules not found');
  for (const [sel, body] of key) {
    assert.doesNotMatch(body, /visibility\s*:\s*hidden|display\s*:\s*none/, `${sel} hides the key`);
  }
  const base = key.find(([sel]) => sel.endsWith('.volume-wrap > span'));
  assert.match(base[1], /color:\s*transparent/);
  const ring = rules.find(([sel]) => sel === ':root[data-ui-style="retro"] #player-bar .volume-wrap > span:focus-visible::before');
  assert.ok(ring, 'no focus ring for the Retro mute key');
  assert.match(ring[1], /outline:\s*2px solid var\(--pb-focus\)/);
});
