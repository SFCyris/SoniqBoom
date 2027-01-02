// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A double-click on a row's artist / album link plays the row instead of
// following the link (library.js region ``[cell-link:begin]``, run as is with
// fake timers): the first click schedules the link LINK_NAV_DELAY_MS later,
// the second click (detail 2), the dblclick handler and playFrom cancel it,
// and a view opened meanwhile drops it — a library view, or any other (every
// pointer press / key press, a sidebar pick, a history step).  Source checks: the click handler
// goes through _linkClick, the dblclick handler and playFrom cancel.
// Run: node --test tests/js/cell_link_dblclick.test.mjs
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
  const timers = new Map();
  let next = 1;
  const nav = { gen: 0 };
  const api = new Function('setTimeout', 'clearTimeout', 'nav', `
    ${region('cell-link').replace(/_browseNavGen/g, 'nav.gen')}
    return { _linkClick, _cancelLinkNav, LINK_NAV_DELAY_MS, _onLinkNavInput: typeof _onLinkNavInput === "function" ? _onLinkNavInput : () => {} };
  `)((fn, ms) => { const id = next++; timers.set(id, { fn, ms }); return id; },
     (id) => timers.delete(id), nav);
  const run = () => { const all = [...timers.values()]; timers.clear(); all.forEach((t) => t.fn()); };
  return { api, timers, run, nav };
}

test('a single click follows the link after the delay', () => {
  const h = harness();
  let went = 0;
  h.api._linkClick({ detail: 1 }, () => went++);
  assert.equal(went, 0);
  assert.equal([...h.timers.values()][0].ms, 250);
  h.run();
  assert.equal(went, 1);
});

test('the second click of a double-click cancels it (the row plays)', () => {
  const h = harness();
  let went = 0;
  h.api._linkClick({ detail: 1 }, () => went++);
  h.api._linkClick({ detail: 2 }, () => went++);
  h.run();
  assert.equal(went, 0);
  assert.equal(h.timers.size, 0);
});

test('the dblclick handler / a play cancel a pending link', () => {
  const h = harness();
  let went = 0;
  h.api._linkClick({ detail: 1 }, () => went++);
  h.api._cancelLinkNav();
  h.run();
  assert.equal(went, 0);
});

test('a view opened meanwhile drops the pending link', () => {
  const h = harness();
  let went = 0;
  h.api._linkClick({ detail: 1 }, () => went++);
  h.nav.gen++;
  h.run();
  assert.equal(went, 0);
});

test('a click without a count (keyboard, assistive tech) follows at once', () => {
  const h = harness();
  let went = 0;
  h.api._linkClick({ detail: 0 }, () => went++);
  assert.equal(went, 1);
  assert.equal(h.timers.size, 0);
});

test('the row click, dblclick and playFrom are wired to it', () => {
  assert.match(SRC, /const cellLink = e\.target\.closest\('\.cell-link'\);\n  if \(cellLink\) \{\n    e\.stopPropagation\(\);\n    const action = cellLink\.dataset\.action;\n    _linkClick\(e, \(\) => \{/);
  assert.match(SRC, /tbody\.addEventListener\('dblclick', \(e\) => \{\n  _cancelLinkNav\(\);/);
  assert.match(SRC, /function playFrom\(idx, o = \{\}\) \{\n  _cancelLinkNav\(\);/);
});

test('any pointer or key press before the link opens cancels it (e.g. a Stations › Favorites click)', () => {
  for (const ev of [{ type: 'pointerdown' }, { type: 'keydown', key: 'r' }, { type: 'keydown', key: 'Escape' }, { type: 'keydown', key: '4' }]) {
    const h = harness();
    let went = 0;
    h.api._linkClick({ detail: 1 }, () => went++);
    h.api._onLinkNavInput(ev);
    assert.equal(h.timers.size, 0, JSON.stringify(ev));
    h.run();
    assert.equal(went, 0, JSON.stringify(ev));
  }
});

test('a lone modifier key does not cancel it', () => {
  for (const k of ['Shift', 'Control', 'Alt', 'Meta']) {
    const h = harness();
    let went = 0;
    h.api._linkClick({ detail: 1 }, () => went++);
    h.api._onLinkNavInput({ type: 'keydown', key: k });
    h.run();
    assert.equal(went, 1, k);
  }
});

test('the page-wide cancels are wired: pointer and key presses (capture), sidebar pick, history step', () => {
  const i = SRC.indexOf('// [cell-link:end]');
  const w = SRC.slice(i, i + 700);
  assert.match(w, /document\.addEventListener\('pointerdown', _onLinkNavInput, true\);/);
  assert.match(w, /document\.addEventListener\('keydown', _onLinkNavInput, true\);/);
  assert.match(w, /document\.addEventListener\('sb:library-pick', _cancelLinkNav\);/);
  assert.match(w, /window\.addEventListener\('popstate', _cancelLinkNav\);/);
});
