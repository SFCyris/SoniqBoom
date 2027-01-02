// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A track row's ▶ key (library.js region ``[row-play:begin]``, run as is):
// a click on it plays from that row and changes no selection (D8); a click
// elsewhere on the row is the row's own (select); the second click of a
// double-click on the key plays nothing more.  Source checks: the row
// template has the real button, the click handler asks the key first, the
// double-click handler leaves the key alone, the CSS moved to the button.
// Run: node --test tests/js/row_play_button.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const CSS = readFileSync(resolve(HERE, '../../soniqboom/frontend/css/app.css'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const { rowPlayKey, rowPlayClick } = new Function(`${region('row-play')}; return { rowPlayKey, rowPlayClick };`)();

// A target whose closest() finds '.row-play-btn' when it is (inside) the key.
const el = (inKey) => ({ closest: (sel) => (sel === '.row-play-btn' && inKey ? { key: true } : null) });

test('a click on the key plays; elsewhere on the row it is the row\'s own click', () => {
  assert.equal(rowPlayClick({ target: el(true), detail: 1 }), 'play');
  assert.equal(rowPlayClick({ target: el(true), detail: 0 }), 'play');     // (keyboard / AT: no count)
  assert.equal(rowPlayClick({ target: el(false), detail: 1 }), null);
  assert.equal(rowPlayClick({ target: null, detail: 1 }), null);
  assert.equal(rowPlayClick({ target: {}, detail: 1 }), null);             // (a text node: no closest)
});

test('the second click of a double-click on the key plays nothing more', () => {
  assert.equal(rowPlayClick({ target: el(true), detail: 2 }), 'ignore');
  assert.equal(rowPlayClick({ target: el(true), detail: 3 }), 'ignore');
  assert.ok(rowPlayKey(el(true)));
  assert.equal(rowPlayKey(el(false)), null);
});

test('the row template has a real button (not a glyph) in the # cell', () => {
  assert.match(SRC, /<td class="col-num"><button type="button" class="row-play-btn" aria-label="Play" title="Play from here" tabindex="-1">▶<\/button><span class="row-num"><\/span><\/td>/);
  assert.doesNotMatch(SRC, /row-play-glyph/);
});

test('the tbody click asks the key before selecting, plays and stops; dblclick leaves the key alone', () => {
  const click = SRC.slice(SRC.indexOf("tbody.addEventListener('click'"), SRC.indexOf("tbody.addEventListener('dblclick'"));
  const key = click.indexOf('rowPlayClick(e)');
  assert.ok(key > 0);
  assert.ok(key < click.indexOf('_selected.clear()'), 'the key is asked before any selection change');
  assert.match(click, /if \(playKey\) \{\s*e\.stopPropagation\(\);\s*if \(playKey === 'play'\) playFrom\(i\);/);
  const dbl = SRC.slice(SRC.indexOf("tbody.addEventListener('dblclick'"), SRC.indexOf("tbody.addEventListener('dblclick'") + 400);
  assert.match(dbl, /if \(rowPlayKey\(e\.target\)\) return;/);
});

test('the hover reveal moved to the button in both looks; the playing row has none', () => {
  assert.doesNotMatch(CSS, /row-play-glyph/);
  assert.match(CSS, /#track-table tbody tr:hover \.row-play-btn,\s*#track-table tbody tr:focus-within \.row-play-btn \{ display: inline-block; \}/);
  assert.match(CSS, /#track-table tbody tr\.playing \.row-play-btn \{ display: none; \}/);
  assert.match(CSS, /:root\[data-ui-style="retro"\] \.row-play-btn \{/);
});
