// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Sidebar folds (app.js ``[sidebar-folds:begin]`` + index.html + app.css):
// a section's title folds it to its heading, the choice is kept per browser
// (``sb_fold_<section>``) and put on <html data-sb-fold> before first paint;
// nothing stored = nothing folded (the default layout).  The region is lifted
// out by its markers and run with a stub <html> and storage; the markup and
// CSS contracts are checked on the source.
// Run: node --test tests/js/sidebar_folds.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const FE = resolve(here, '../../soniqboom/frontend');
const APP = readFileSync(resolve(FE, 'js/app.js'), 'utf8');
const HTML = readFileSync(resolve(FE, 'index.html'), 'utf8');
const CSS = readFileSync(resolve(FE, 'css/app.css'), 'utf8');

const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

function folds() {
  return new Function(`${region(APP, 'sidebar-folds')}
    return { FOLD_SECTIONS, foldedSections, setSectionFolded };`)();
}
const fakeRoot = () => {
  const attrs = {};
  return {
    attrs,
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: (k) => { delete attrs[k]; },
  };
};
const fakeStore = () => {
  const m = new Map();
  return { m, setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k), getItem: (k) => m.get(k) ?? null };
};

test('nothing folded by default: no attribute, nothing stored', () => {
  const f = folds();
  assert.deepEqual(f.foldedSections(fakeRoot()), []);
  assert.deepEqual(f.FOLD_SECTIONS, ['library', 'stations', 'smart']);   // (owner decision O7)
});

test('folding and unfolding keeps <html data-sb-fold> and sb_fold_* in step', () => {
  const f = folds(), root = fakeRoot(), store = fakeStore();
  assert.deepEqual(f.setSectionFolded(root, store, 'smart', true), ['smart']);
  assert.deepEqual(f.setSectionFolded(root, store, 'stations', true), ['stations', 'smart']);
  assert.equal(root.attrs['data-sb-fold'], 'stations smart');
  assert.equal(store.getItem('sb_fold_smart'), '1');
  assert.equal(store.getItem('sb_fold_stations'), '1');
  f.setSectionFolded(root, store, 'smart', false);
  assert.equal(root.attrs['data-sb-fold'], 'stations');
  assert.equal(store.getItem('sb_fold_smart'), null);
  f.setSectionFolded(root, store, 'stations', false);
  assert.equal('data-sb-fold' in root.attrs, false);  // (back to the default layout)
  assert.equal(store.m.size, 0);
});

test('an unknown name or a stray attribute word changes nothing', () => {
  const f = folds(), root = fakeRoot(), store = fakeStore();
  root.setAttribute('data-sb-fold', 'smart bogus');
  assert.deepEqual(f.foldedSections(root), ['smart']);
  assert.deepEqual(f.setSectionFolded(root, store, 'plugins', true), ['smart']);
  assert.deepEqual(f.setSectionFolded(root, store, 'folders', true), ['smart']);   // (not foldable)
  assert.equal(store.m.size, 0);
});

test('storage that refuses (private mode) still folds this page', () => {
  const f = folds(), root = fakeRoot();
  const store = { setItem() { throw new Error('quota'); }, removeItem() { throw new Error('quota'); } };
  assert.deepEqual(f.setSectionFolded(root, store, 'library', true), ['library']);
  assert.equal(root.attrs['data-sb-fold'], 'library');
});

test('index.html puts the stored folds on <html> before first paint, the same names', () => {
  const head = HTML.slice(0, HTML.indexOf('<link rel="stylesheet" href="/assets/css/app.css'));
  assert.match(head, /localStorage\.getItem\('sb_fold_' \+ n\) === '1'/);
  assert.match(head, /\['library', 'stations', 'smart'\]\.forEach/);
  assert.match(head, /setAttribute\('data-sb-fold', f\.join\(' '\)\)/);
  // (its own try: a style setting that can't be read leaves the folds alone)
  assert.match(head, /data-ui-style', u\);\s*\} catch \(_\) \{[^}]*\}\s*try \{\s*\/\/ The sidebar sections folded/);
});

test('each section title is the toggle: an inline span with button semantics, no new key', () => {
  const ids = { library: 'nav-library', stations: 'nav-stations', smart: 'nav-smart' };
  for (const [name, controls] of Object.entries(ids)) {
    const re = new RegExp(`<span class="sec-fold" data-fold="${name}" role="button" tabindex="0" `
      + `aria-expanded="true" aria-controls="${controls}"[^>]*>[A-Z][a-z]+</span>`);
    assert.match(HTML, re, name);
  }
  // (the only buttons in the headings are the ones there before: ▼, the open key, +)
  const sidebar = HTML.slice(HTML.indexOf('<nav id="sidebar"'), HTML.indexOf('</nav>', HTML.indexOf('<nav id="sidebar"')));
  const heads = sidebar.match(/<h3[\s\S]*?<\/h3>/g);
  const keys = heads.join('').match(/<button[^>]*id="([^"]+)"/g).map((b) => b.match(/id="([^"]+)"/)[1]);
  assert.deepEqual(keys, ['btn-folders-open', 'btn-folders-toggle', 'btn-sidebar-playlist-new']);
  assert.equal((sidebar.match(/class="sec-fold"/g) || []).length, 3);   // (Folders, Playlists: as before)
});

test('the CSS folds to the heading and leaves an unfolded heading\'s box alone', () => {
  const block = CSS.slice(CSS.indexOf('/* Sidebar folds'), CSS.indexOf('.section-hdr-collapsible {'));
  assert.ok(block.length > 100, 'fold block not found');
  // The title itself: no box change (no padding / margin / size / display, no line-height).
  const own = block.match(/\.sec-fold \{([^}]*)\}/)[1];
  assert.doesNotMatch(own, /padding|margin|width|height|display|line-height|font/);
  assert.match(block, /\.sec-fold::after \{[^}]*position: absolute/);
  for (const n of ['library', 'stations', 'smart']) {
    assert.match(block, new RegExp(`:root\\[data-sb-fold~="${n}"\\] +#sidebar #section-${n}`));
    assert.match(block, new RegExp(`:root\\[data-sb-fold~="${n}"\\] +#section-${n} +> :not\\(h3\\)`));
  }
  assert.match(block, /flex: none !important;\s*height: auto !important;\s*min-height: 0 !important;/);
  assert.match(block, /visibility: hidden; pointer-events: none;/);
});

test('app.js re-runs the stale-height check after an unfold and never treats a title as a drawer pick', () => {
  assert.match(APP, /function _resetStaleSplits\(\)/);
  assert.match(APP, /requestAnimationFrame\(_resetStaleSplits\);/);
  assert.match(APP, /if \(!folded\) requestAnimationFrame\(_resetStaleSplits\)/);
  const pick = APP.match(/const _PICK = '([^']+)'/)[1];
  assert.doesNotMatch(pick, /sec-fold|h3/);
});
