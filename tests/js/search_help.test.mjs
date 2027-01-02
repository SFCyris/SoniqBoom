// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The words of a search that found nothing, or only near matches
// (soniqboom/frontend/js/search_help.js) — one module for the desktop preview,
// the desktop results and the phone, so all three say the same:
//   * near matches: "No exact matches — showing results for <what ran>" and an
//     "Only exact matches" link that asks for the search again, exactly;
//   * nothing: 'No matches for "X". Check the spelling, try fewer words, or
//     search a field:' and one chip per field operator (the desktop hint's).
// Also: the three views use these builders (grepped), not their own copy, and
// the desktop list keeps the line when it is re-sorted.
// Run: node --test tests/js/search_help.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend/js');
const H = await import(resolve(FE, 'search_help.js'));

// A tiny document: elements with children, text, classes, dataset, listeners.
function fakeDoc() {
  class El {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {};
      this.attrs = {}; this.listeners = {}; this._text = ''; this.className = ''; this.parent = null; }
    append(...xs) { for (const x of xs) { if (typeof x === 'object') x.parent = this; this.children.push(x); } }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); }
    set textContent(v) { this._text = String(v); this.children = []; }
    get textContent() { return this._text + this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(''); }
    closest(sel) {
      for (let e = this; e; e = e.parent) if (sel === 'button[data-op]' && e.tagName === 'BUTTON' && e.dataset.op) return e;
      return null;
    }
    click() {
      const ev = { target: this, preventDefault() {} };
      for (let e = this; e; e = e.parent) for (const fn of e.listeners.click || []) fn(ev);
    }
    all(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.children) if (typeof c === 'object') c.all(pred, out); return out; }
  }
  return { createElement: (t) => new El(t) };
}

test('the no-matches line and its chips', () => {
  assert.equal(H.noMatchText('hubbbard'),
    'No matches for "hubbbard". Check the spelling, try fewer words, or search a field:');
  const picked = [];
  const box = H.buildNoMatchHelp(fakeDoc(), '  zzz ', (op) => picked.push(op), 'sp-nomatch', 'sp-hint-op');
  assert.equal(box.children[0].textContent,
    'No matches for "zzz". Check the spelling, try fewer words, or search a field:');
  const chips = box.all((e) => e.tagName === 'BUTTON');
  assert.deepEqual(chips.map((c) => c.dataset.op), H.HINT_OPS.map(([op]) => op));
  assert.equal(chips[3].textContent, 'year:>2020');
  assert.equal(chips[0].className, 'sp-hint-op');
  chips[3].click();
  assert.deepEqual(picked, ['year:>']);
  // the phone's own first sentence (its scope and filters), the same help after it
  const p = H.buildNoMatchHelp(fakeDoc(), 'x', () => {}, 'm-nomatch', 'm-key m-hint-op',
    'No matches for "x" in Artist with this filter.');
  assert.equal(p.children[0].textContent,
    'No matches for "x" in Artist with this filter. Check the spelling, try fewer words, or search a field:');
  p.all((e) => e.tagName === 'BUTTON')[0].click();          // (two classes on a chip: still picked)
});

test('the corrected line names what ran and links to exact matches', () => {
  assert.equal(H.correctedText(null), null);
  assert.equal(H.correctedText({ corrected: null, corrected_q: null }), null);
  assert.equal(H.correctedText({ corrected: { hubbbard: 'hubbard' }, corrected_q: 'hubbard' }), 'hubbard');
  // (the corrections only — not the operators or the phone's scope and filters)
  assert.equal(H.correctedText({ corrected: { hubbbard: 'hubbard' },
                                 corrected_q: 'artist:"rob hubbard" format:sid' }), 'hubbard');
  assert.equal(H.correctedText({ corrected: { a: 'b', c: 'd' }, corrected_q: 'b x d' }), 'b d');
  assert.equal(H.correctedLine('hubbard'), 'No exact matches — showing results for hubbard');
  let asked = 0;
  const box = H.buildCorrectedNote(fakeDoc(), 'hubbard', () => { asked++; }, 'search-fix');
  assert.equal(box.className, 'search-fix');
  // Only the line is a live region: the button is not read out with it.
  assert.equal(box.attrs.role, undefined);
  const line = box.all((e) => e.className === 'search-fix-text')[0];
  assert.equal(line.attrs.role, 'status');
  assert.equal(box.all((e) => e.attrs && e.attrs.role === 'status').length, 1);
  assert.equal(box.textContent, 'No exact matches — showing results for hubbard Only exact matches');
  const link = box.all((e) => e.tagName === 'BUTTON')[0];
  assert.equal(link.className, 'search-fix-exact');
  link.click();
  assert.equal(asked, 1);
});

test('the desktop preview, the desktop results and the phone use the shared words', () => {
  const src = (f) => readFileSync(resolve(FE, f), 'utf8');
  const prev = src('search.js'), lib = src('library.js'), mob = src('mobile/views/search.js');
  for (const s of [prev, lib, mob]) {
    assert.match(s, /buildNoMatchHelp\(/);
    assert.match(s, /buildCorrectedNote\(/);
    assert.match(s, /search_help\.js'/);
    assert.doesNotMatch(s, /textContent = 'No matches'/);
  }
  // "Only exact matches" asks for the search again with exact=1, everywhere
  assert.match(prev, /&exact=1/);
  assert.match(lib, /p\.exact = 1/);
  assert.match(mob, /p\.set\('exact', '1'\)/);
  // a re-sorted list (a column, Best match) paints the line again: renderTracks drops it
  for (const fn of ['_sortSearchInBrowser', '_resortSearch', '_installSearch']) {
    const body = lib.slice(lib.indexOf(`function ${fn}(`), lib.indexOf('\n}\n', lib.indexOf(`function ${fn}(`)));
    assert.match(body, /renderTracks\([\s\S]*_paintSearchFix\(/, fn);
  }
  // the hint chips are the shared list
  assert.match(prev, /const _HINT_OPS = HINT_OPS;/);
});
