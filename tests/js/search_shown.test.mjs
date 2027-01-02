// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A search put back on screen (the Back of a view opened from its results:
// library.js _reshowSearch → ``sb:search-shown``) fills the search box with
// its query again — unless the box holds text typed since the last search
// that wasn't Entered: that draft stays (search.js ``[search-shown:begin]``,
// run as is).  Source checks: what marks the box edited (typing, an inserted
// operator) and what clears the mark (a search run, the clear button, a search
// asked by another view, the box filled by a put-back search).
// Run: node --test tests/js/search_shown.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/search.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const { shownBoxAction } = new Function(`${region('search-shown')}\nreturn { shownBoxAction };`)();

test('a draft typed after the search stays when Back puts that search back', () => {
  assert.equal(shownBoxAction('jazz', 'korn', true), 'keep');
  assert.equal(shownBoxAction('  jazz ', 'korn', true), 'keep');
});

test('otherwise the box shows the search it returns to', () => {
  assert.equal(shownBoxAction('', 'korn', false), 'fill');          // (box emptied by another view)
  assert.equal(shownBoxAction('jazz', 'korn', false), 'fill');      // (jazz was a search, not a draft)
  assert.equal(shownBoxAction('', 'korn', true), 'fill');           // (typed, then deleted: nothing to keep)
  assert.equal(shownBoxAction('   ', 'korn', true), 'fill');
  assert.equal(shownBoxAction('korn', 'korn', true), 'keep');       // (already shown)
  assert.equal(shownBoxAction('jazz', '', false), 'keep');          // (no query: nothing to show)
  assert.equal(shownBoxAction('jazz', '  ', false), 'keep');
});

test('wiring: typing and an inserted operator mark the box; a search, clear and a fill unmark it', () => {
  const body = (re) => { const m = SRC.match(re); assert.ok(m, String(re)); return m[0]; };
  assert.match(SRC, /^let _boxEdited\s+= false;/m);
  assert.match(body(/input\.addEventListener\('input', \(\) => \{[\s\S]*?\n\}\);/), /_boxEdited = true;/);
  assert.match(body(/function _insertOperator\(op\) \{[\s\S]*?\n\}/), /_boxEdited = true;/);
  assert.match(body(/async function query\(text\) \{[\s\S]*?\n\}/), /^\s*_boxEdited = false;/m);
  assert.match(body(/clear\.addEventListener\('click', \(\) => \{[\s\S]*?\n\}\);/), /_boxEdited = false;/);
  // a search asked by another view runs query() (which unmarks the box)
  assert.match(body(/document\.addEventListener\('sb:search-for', \(e\) => \{[\s\S]*?\n\}\);/), /query\(text\);/);
  const shown = body(/document\.addEventListener\('sb:search-shown', \(e\) => \{[\s\S]*?\n\}\);/);
  assert.match(shown, /if \(shownBoxAction\(input\.value, text, _boxEdited\) !== 'fill'\) return;/);
  assert.match(shown, /_boxEdited = false;[\s\S]*input\.value = text;/);
  assert.match(shown, /if \(input\.value === text\) _boxEdited = false;/);   // (a put-back the box already shows)
  // a search opened from the preview (a name row, Stations' "Show all") is a search too
  assert.match(body(/row\.addEventListener\('click', \(\) => \{\n\s*_boxEdited = false;[\s\S]*?Library\.showSearch\(text/), /_boxEdited = false;/);
  assert.match(body(/all\.addEventListener\('click', \(e\) => \{[\s\S]*?showSearchResults/), /_boxEdited = false;/);
  // the Stations view's Enter is a search too
  assert.match(SRC, /if \(stationsFirst\) \{\n\s*_boxEdited = false;/);
});
