// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone Library's View key and genres (js/mobile/views/library.js
// [m-scope-lists]): where the key shows, its words, the group lists' requests
// (scope=, names=), the genres without one-track rows, and the A–Z keys in
// the server's letters-first order ('#' rows last, another script between).
// Run: node --test tests/js/m_scope_lists.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { scopedUrl, listInitial } from '../../soniqboom/frontend/js/view_scope.js';
import { VIEW_KEYS } from '../../soniqboom/frontend/js/scope_key.js';
import { genreRows, genreReplyRows, namesSwitchShown, withNamesParam } from '../../soniqboom/frontend/js/genre_list.js';
import { indexForLetter } from '../../soniqboom/frontend/js/mobile/lists.js';

const SRC = readFileSync(new URL('../../soniqboom/frontend/js/mobile/views/library.js', import.meta.url), 'utf8');
const region = SRC.match(/\/\/ \[m-scope-lists:begin\][^\n]*\n([\s\S]*?)\/\/ \[m-scope-lists:end\]/)[1];
const L = new Function('scopedUrl', 'listInitial', 'VIEW_KEYS', 'genreRows', 'genreReplyRows', 'namesSwitchShown', 'withNamesParam',
  `${region.replace(/export /g, '')}\nreturn { viewKeyText, viewKeyPlace, groupListUrl, groupReplyRowsOf, azKeyOf };`)(
  scopedUrl, listInitial, VIEW_KEYS, genreRows, genreReplyRows, namesSwitchShown, withNamesParam);

test('the View key: All and the group lists only, while the switch is shown', () => {
  assert.equal(L.viewKeyPlace({ group: 'all', shown: true }), 'head');
  for (const g of ['artists', 'album_artists', 'albums', 'genres', 'years', 'composers', 'games', 'platforms', 'parties']) {
    assert.equal(L.viewKeyPlace({ group: g, shown: true }), 'filter', g);
  }
  for (const g of ['home', 'folders', 'playlists']) assert.equal(L.viewKeyPlace({ group: g, shown: true }), null, g);
  assert.equal(L.viewKeyPlace({ group: 'albums', crumb: true, shown: true }), null, 'a group\'s tracks');
  assert.equal(L.viewKeyPlace({ group: 'albums', shown: false }), null, 'one kind of music');
  assert.equal(L.viewKeyText('mine'), 'View: My music');
  assert.equal(L.viewKeyText('online'), 'View: Online');
  assert.equal(L.viewKeyText('all'), 'View: All');
  assert.equal(L.viewKeyText(undefined), 'View: All');
});

test('the requests: scope= for a narrowed View, none for All; genres always with names=', () => {
  assert.equal(L.groupListUrl('/api/library/albums', 'albums', 'online'), '/api/library/albums?scope=online');
  assert.equal(L.groupListUrl('/api/library/albums', 'albums', 'all'), '/api/library/albums');
  assert.equal(L.groupListUrl('/api/library/genres', 'genres', 'all', false), '/api/library/genres?names=0');
  assert.equal(L.groupListUrl('/api/library/genres', 'genres', 'mine', true), '/api/library/genres?scope=mine&names=1');
});

test('genres: one-track rows left out unless all are asked; the names switch follows names_available', () => {
  const reply = { genres: [{ genre: 'Amiga', count: 5 }, { genre: 'Funk', count: 1 }, { label: '[No Genre]', count: 1 }],
                  names_available: true };
  const def = L.groupReplyRowsOf('genres', reply, false);
  assert.deepEqual(def.rows.map((g) => g.genre || g.label), ['Amiga', '[No Genre]']);
  assert.deepEqual(def.genre, { total: 3, single: 1, namesShown: true });
  assert.equal(L.groupReplyRowsOf('genres', reply, true).rows.length, 3);
  assert.equal(L.groupReplyRowsOf('genres', { ...reply, names_available: false }, false).genre.namesShown, false);
  assert.deepEqual(L.groupReplyRowsOf('albums', [{ album: 'X' }], false), { rows: [{ album: 'X' }], genre: null });
  assert.deepEqual(L.groupReplyRowsOf('albums', null, false).rows, []);
});

test('A–Z keys in the letters-first order: "#" jumps to the rows at the end, past another script', () => {
  const names = ['Ångström', 'Bach', 'Zappa', '日本', '808 State', '(The) Who'];
  const keys = names.map(L.azKeyOf);
  assert.deepEqual(keys, ['A', 'B', 'Z', '~', '#', '#']);
  assert.equal(indexForLetter(keys, '#'), 4, 'the digit rows, not the other script');
  assert.equal(indexForLetter(keys, 'A'), 0, 'an accented A files under A');
  assert.equal(indexForLetter(keys, 'Q'), 2, 'no Q: the next letter');
});
