// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The group lists' sort menu (browse_sort.js): the orders each list offers,
// the one it opens in (Albums: Recently added; the name lists: A–Z), the
// choice kept per browser and list, the query each order asks, and the A–Z
// rail only for a list in letter order.
// Run: node --test tests/js/browse_sort.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  SORTS, sortViews, sortsOf, normSort, defaultSort, readSort, saveSort, sortParams, sortIsAlpha, newSeed, sortLabel,
} from '../../soniqboom/frontend/js/browse_sort.js';

const mem = () => {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), m };
};

test('the menus: Albums six orders, the name lists three, as the review names them', () => {
  assert.deepEqual(SORTS.albums.map((s) => s.label),
    ['Recently added', 'Recently played', 'Most played', 'A\u2013Z', 'Year', 'Random']);
  assert.deepEqual(SORTS.albums.map((s) => s.key), ['added', 'played', 'plays', 'az', 'year', 'random']);
  for (const v of ['artists', 'album_artists', 'composers']) {
    assert.deepEqual(sortsOf(v).map((s) => s.key).sort(), ['az', 'played', 'tunes'], v);
  }
  assert.deepEqual(sortViews().sort(), ['album_artists', 'albums', 'artists', 'composers']);
  assert.deepEqual(sortsOf('genres'), []);
});

test('the server sort values are the ones api/library.py takes', () => {
  // ALBUM_SORTS / NAME_SORTS of core/browse_order.py
  const albums = new Set(['az', 'added', 'year', 'played', 'plays', 'random']);
  const names = new Set(['az', 'tunes', 'played']);
  for (const s of SORTS.albums) assert.ok(albums.has(s.key), s.key);
  for (const s of SORTS.artists) assert.ok(names.has(s.key), s.key);
});

test('readSort: the default when nothing (or something unknown) is kept', () => {
  const st = mem();
  assert.equal(readSort('albums', st), 'added');            // D23
  assert.equal(readSort('artists', st), 'az');
  assert.equal(readSort('composers', st), 'az');
  st.setItem('sb_sort_albums', 'tunes');                    // (an Artists order: not an album one)
  assert.equal(readSort('albums', st), 'added');
  st.setItem('sb_sort_artists', 'bogus');
  assert.equal(readSort('artists', st), 'az');
  assert.equal(readSort('genres', st), null);
  // (storage that throws: the default)
  const bad = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
  assert.equal(readSort('albums', bad), 'added');
  assert.equal(saveSort('albums', 'year', bad), true);       // (nothing kept, no throw)
});

test('saveSort keeps a list\'s order on its own key; a key the list lacks is refused', () => {
  const st = mem();
  assert.equal(saveSort('albums', 'year', st), true);
  assert.equal(saveSort('artists', 'tunes', st), true);
  assert.equal(saveSort('artists', 'year', st), false);
  assert.equal(st.getItem('sb_sort_albums'), 'year');
  assert.equal(st.getItem('sb_sort_artists'), 'tunes');
  assert.equal(readSort('albums', st), 'year');
  assert.equal(readSort('artists', st), 'tunes');
  assert.equal(readSort('album_artists', st), 'az');        // (its own key)
});

test('sortParams always names the order; Random carries its seed', () => {
  assert.deepEqual(sortParams('albums', 'added'), { sort: 'added' });
  assert.deepEqual(sortParams('albums', null), { sort: 'added' });
  assert.deepEqual(sortParams('albums', 'random', 42), { sort: 'random', seed: '42' });
  assert.deepEqual(sortParams('albums', 'random', -3.7), { sort: 'random', seed: '0' });
  assert.deepEqual(sortParams('artists', 'played'), { sort: 'played' });
  assert.deepEqual(sortParams('artists', 'year'), { sort: 'az' });
  assert.deepEqual(sortParams('genres', 'az'), {});
});

test('the A\u2013Z rail only for a list in letter order', () => {
  assert.equal(sortIsAlpha('albums', 'az'), true);
  assert.equal(sortIsAlpha('albums', 'added'), false);
  assert.equal(sortIsAlpha('albums', null), false);          // (the default: Recently added)
  assert.equal(sortIsAlpha('artists', null), true);
  assert.equal(sortIsAlpha('artists', 'tunes'), false);
  assert.equal(sortIsAlpha('genres', null), true);           // (no menu: A–Z as before)
});

test('seeds and labels', () => {
  assert.equal(newSeed(() => 0), 1);
  assert.ok(newSeed(() => 0.999999999) <= 0x7fffffff);
  const a = newSeed(), b = newSeed();
  assert.ok(Number.isInteger(a) && a >= 1);
  assert.ok(a !== b || newSeed() !== a);                     // (fresh ones differ)
  assert.equal(sortLabel('albums', 'plays'), 'Most played');
  assert.equal(sortLabel('albums', 'nope'), 'Recently added');
  assert.equal(normSort('composers', 'tunes'), 'tunes');
  assert.equal(defaultSort('genres'), null);
});
