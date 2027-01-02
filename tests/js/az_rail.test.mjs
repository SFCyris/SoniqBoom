// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The A–Z rail shows only where the list is in letter order (library.js
// region ``[az-rail:begin]``, run as is): a track list sorted by a name column
// (its header arrow painted — a remembered sort most views don't apply has none),
// and group lists by name (not Years, not the upcoming series).  A list's own
// order — newest added, an album's track order, a search's Best match, a
// folder's file order, a year / duration sort — has no rail.  Source checks:
// Galaxy (the list hidden) has no rail and a clicked letter keeps no focus.
// Run: node --test tests/js/az_rail.test.mjs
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
// ``painted``: the column whose header arrow the view painted (null: none).
const compile = (sortKey, painted = sortKey) => new Function('sortKey', 'document', `
  ${region('az-rail')}
  return { _azSortKey, _azGroupAlpha };
`)(sortKey, { querySelector: (sel) => (painted && sel === `th[data-sort="${painted}"].sorted` ? {} : null) });

test('no rail without a column sort (newest added, track order, folder order, a search)', () => {
  assert.equal(compile(null)._azSortKey(), null);
  assert.equal(compile('')._azSortKey(), null);
});

test('a remembered title sort the view did not apply (no arrow: an album, Most Played, a folder) has no rail', () => {
  assert.equal(compile('title', null)._azSortKey(), null);
  assert.equal(compile('artist', 'year')._azSortKey(), null);
});

test('a name-column sort has the rail, a number / date sort has none', () => {
  for (const k of ['title', 'artist', 'album', 'album_artist']) assert.equal(compile(k)._azSortKey(), k);
  for (const k of ['year', 'duration', 'track_number', 'format', 'rating', 'path']) assert.equal(compile(k)._azSortKey(), null, k);
});

test('group lists by name have it; Years and the upcoming series do not', () => {
  const { _azGroupAlpha } = compile(null);
  for (const k of ['artist', 'album_artist', 'album', 'genre', 'folder', 'platform']) assert.equal(_azGroupAlpha(k), true, k);
  assert.equal(_azGroupAlpha('year'), false);
  assert.equal(_azGroupAlpha('upcoming'), false);
});

test('Galaxy hides the rail; a clicked letter is blurred', () => {
  const galaxy = SRC.slice(SRC.indexOf('async function showGalaxy'), SRC.indexOf('async function showGalaxy') + 2500);
  assert.match(galaxy, /if \(wrap\) wrap\.style\.display = 'none';[\s\S]*?_updateAzRail\(\);/);
  assert.match(SRC, /const wrapShown  = !!wrap && wrap\.style\.display !== 'none';/);
  assert.match(SRC, /if \(!wrapShown\) show = false;/);
  assert.match(SRC, /b\.addEventListener\('click', \(\) => \{ b\.blur\(\); _jumpToLetter\(ch\); \}\);/);
  // the rail is re-read when a view paints its sort arrow (after its rows)
  assert.match(SRC, /function _paintSortIndicator\(\) \{[\s\S]*?_updateAriaSort\(th, sortAsc\);\n    _updateAzRail\(\);/);
});
