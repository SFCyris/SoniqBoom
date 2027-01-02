// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone Library's group lists and album pages
// (soniqboom/frontend/js/mobile/lists.js, views/library.js):
//   * the A–Z strip: which letter a name files under, where a letter's rows
//     start (the desktop rail's rule), the letter under a finger;
//   * the filter over a group list: a word start, case and accents ignored;
//   * an album's page: its rows' numbers ("2-07" on several discs), its
//     pages, its queue and Play in album order — a shuffle without it;
//   * Back from a group's tracks shows the list kept (no request), and the
//     Library leaves a view's history entry to app.js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  AZ_LETTERS, AZ_GROUPS, AZ_MIN_ROWS, initialOf, indexForLetter, letterAt, filterItems,
  isMultiDisc, trackNumberLabel,
} from '../../soniqboom/frontend/js/mobile/lists.js';

const LIB = readFileSync(new URL('../../soniqboom/frontend/js/mobile/views/library.js', import.meta.url), 'utf8');

test('the strip: A to Z, then # at the foot; by-name lists only, from 41 rows', () => {
  assert.equal(AZ_LETTERS.length, 27);
  assert.equal(AZ_LETTERS[0], 'A');
  assert.equal(AZ_LETTERS[25], 'Z');
  assert.equal(AZ_LETTERS[26], '#');
  assert.equal(AZ_GROUPS.has('artists'), true);
  assert.equal(AZ_GROUPS.has('albums'), true);
  assert.equal(AZ_GROUPS.has('years'), false);       // (by number)
  assert.equal(AZ_GROUPS.has('playlists'), false);
  assert.equal(AZ_MIN_ROWS, 40);
  // (library.js shows it above that many rows)
  assert.match(LIB, /groupItems\.length > AZ_MIN_ROWS/);
});

test('a name files under its first letter; a digit, a sign or another script under #', () => {
  assert.equal(initialOf('Abba'), 'A');
  assert.equal(initialOf('  zz top'), 'Z');
  assert.equal(initialOf('808 State'), '#');
  assert.equal(initialOf('[No Artist]'), '#');
  assert.equal(initialOf('Édith Piaf'), '#');           // (the server files é after z)
  assert.equal(initialOf('坂本龍一'), '#');
  assert.equal(initialOf(''), '#');
  assert.equal(initialOf(null), '#');
});

test('a letter: its first row; none under it — the next letter down, else the last row; # with none: -1', () => {
  //                 0    1    2    3    4    5    6
  const initials = ['#', 'A', 'A', 'C', 'M', 'Z', '#'];
  assert.equal(indexForLetter(initials, 'A'), 1);
  assert.equal(indexForLetter(initials, 'C'), 3);
  assert.equal(indexForLetter(initials, 'B'), 3);        // (no B: the C rows)
  assert.equal(indexForLetter(initials, 'N'), 5);        // (no N…Y: the Z rows)
  assert.equal(indexForLetter(initials, '#'), 0);        // (the first # row: digits at the top)
  assert.equal(indexForLetter(['A', 'B'], 'Q'), 1);      // (none after it: the last row)
  assert.equal(indexForLetter(['A', 'B'], '#'), -1);
  assert.equal(indexForLetter([], 'A'), -1);
  // (a # row after the last letter is not "after" Q)
  assert.equal(indexForLetter(['A', 'B', '#'], 'Q'), 2);
});

test('the letter under a finger: by height, clamped to the ends', () => {
  const h = 27 * 20;                                      // 20 px a letter
  assert.equal(letterAt(0, h), 'A');
  assert.equal(letterAt(19.9, h), 'A');
  assert.equal(letterAt(20, h), 'B');
  assert.equal(letterAt(12 * 20 + 5, h), 'M');
  assert.equal(letterAt(26 * 20 + 1, h), '#');
  assert.equal(letterAt(-40, h), 'A');
  assert.equal(letterAt(h + 99, h), '#');
  assert.equal(letterAt(10, 0), 'A');
});

test('the filter: a word of the name begins with the text; case and accents do not count', () => {
  const items = [{ n: 'The Beatles' }, { n: 'Beat Happening' }, { n: 'Björk' }, { n: 'Abbey Road' },
                 { n: 'Sigur Rós' }, { n: '坂本龍一' }];
  const names = (q) => filterItems(items, (it) => it.n, q).map((it) => it.n);
  assert.deepEqual(names('beat'), ['The Beatles', 'Beat Happening']);
  assert.deepEqual(names('bjork'), ['Björk']);
  assert.deepEqual(names('ROS'), ['Sigur Rós']);
  assert.deepEqual(names('eat'), []);                     // (inside a word: no)
  assert.deepEqual(names('本龍'), ['坂本龍一']);           // (no spaces in the script: anywhere)
  assert.equal(filterItems(items, (it) => it.n, '  '), items);   // (nothing typed: the list itself)
  assert.equal(filterItems(items, (it) => it.n, ''), items);
});

test('an album on several discs: a row on disc 2 or a disc total above 1', () => {
  assert.equal(isMultiDisc([{ disc_number: 1 }, { disc_number: 1 }]), false);
  assert.equal(isMultiDisc([{ disc_number: 1 }, { disc_number: 2 }]), true);
  assert.equal(isMultiDisc([{ disc_number: '1/2' }]), true);
  assert.equal(isMultiDisc([{ disc_number: 1, total_discs: 2 }]), true);
  assert.equal(isMultiDisc([{}, null]), false);
});

test("a row's number: the track's, '2-07' on several discs, '–' without one", () => {
  assert.equal(trackNumberLabel({ track_number: 7 }), '7');
  assert.equal(trackNumberLabel({ track_number: '3/12' }), '3');
  assert.equal(trackNumberLabel({ track_number: 7, disc_number: 2 }, true), '2-07');
  assert.equal(trackNumberLabel({ track_number: 12, disc_number: '2/2' }, true), '2-12');
  assert.equal(trackNumberLabel({ track_number: 7, disc_number: 2 }, false), '7');
  assert.equal(trackNumberLabel({ track_number: 7 }, true), '7');       // (no disc on the row)
  assert.equal(trackNumberLabel({}), '–');
  assert.equal(trackNumberLabel({ track_number: 0 }), '–');
});

// ── An album's page and queue: album order ───────────────────────────────────

const fnOf = (name) => {
  const m = LIB.match(new RegExp(`\\n  function ${name}\\(\\) \\{(?:[^\\n]*\\}\\n|[\\s\\S]*?\\n  \\}\\n)`));
  assert.ok(m, `${name} not found`);
  return m[0];
};
// (``allScope``: All's View params — library.js; {} for Everything)
const crumbFns = (crumb, allScope = {}) => new Function('crumb', 'allScope',
  `${['isAlbumCrumb', 'crumbFilter', 'crumbOrdered', 'listSource'].map(fnOf).join('')}
   return { isAlbumCrumb, crumbFilter, crumbOrdered, listSource };`)(crumb, allScope);

test("an album's tracks come, and play, in album order; its shuffle and other groups' lists without it", () => {
  const album = crumbFns({ field: 'album', value: 'Ordered Album', label: 'Ordered Album', count: 12 });
  assert.deepEqual(album.crumbOrdered(), { album: 'Ordered Album', order: 'album' });
  const src = album.listSource();
  assert.deepEqual(src.ordered, { url: '/api/search/filter', params: { album: 'Ordered Album', order: 'album' } });
  assert.deepEqual(src.shuffle, { url: '/api/tracks/shuffled', params: { album: 'Ordered Album' } });
  assert.equal(src.count, 12);
  assert.equal(src.total, null);
  assert.equal(src.label, 'Ordered Album');
  // an artist: the server's own order
  const artist = crumbFns({ field: 'artist', value: 'Whiskas', label: 'Whiskas' });
  assert.deepEqual(artist.crumbOrdered(), { artist: 'Whiskas' });
  assert.deepEqual(artist.listSource().ordered.params, { artist: 'Whiskas' });
  // a scene group (its own address): no album order
  const scene = crumbFns({ field: 'album', value: 'x', label: 'x', url: '/api/scene/tracks' });
  assert.equal(scene.isAlbumCrumb(), false);
  assert.deepEqual(scene.crumbOrdered(), { album: 'x' });
  // All tracks
  const all = crumbFns(null);
  assert.deepEqual(all.listSource().ordered, { url: '/api/tracks', params: {} });
  assert.equal(all.listSource().label, 'All Tracks');
});

test("an album's page asks for album order, in list rows; play from here and Play use the same order", () => {
  const load = LIB.match(/async function loadTrackPage\(\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(load, /new URLSearchParams\(\{ \.\.\.crumbOrdered\(\), limit: String\(PAGE_SIZE\), offset: String\(offset\),\s*fields: 'list' \}\)/);
  const play = LIB.match(/async function playFrom\(startIdx\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(play, /const base = listSource\(\);/);
  assert.match(play, /const filter = base\.ordered\.params;/);
  const head = LIB.match(/function playList\(shuffle, key\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(head, /startSource\(listSource\(\), shuffle, key\);/);
});

test('Back from a group shows the list kept when it was opened, with no request', () => {
  const open = LIB.match(/function openGroup\(item\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(open, /groupSnap = mode === 'groups' && groupAll\.length\s*\? \{ group, all: groupAll, filter: gFilter, scrollTop: root\.scrollTop, stale: false,\s*raw: groupRaw, genre: genreMeta \} : null;/);
  const up = LIB.match(/function up\(\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(up, /render\(\{ restore: snap \}\);/);
  const restore = LIB.match(/function restoreGroupList\(snap\) \{[\s\S]*?\n  \}\n/)[0];
  assert.doesNotMatch(restore, /fetch\(|loadGroupList\(/);
  assert.match(restore, /root\.scrollTop = snap\.scrollTop \|\| 0;/);
  assert.match(restore, /if \(snap\.stale\) rereadGroups\(\)/);
  assert.match(LIB, /if \(restore && restore\.group === group && Array\.isArray\(restore\.all\)\) restoreGroupList\(restore\);\s*else loadGroupList\(\);/);
});

test("the Library leaves a view's history entry (Now Playing, Settings) to app.js", () => {
  const at = LIB.indexOf("window.addEventListener('popstate'");
  const head = LIB.slice(at, at + 400);
  assert.match(head, /if \(e && e\.sbView\) \{ _consume = false; return; \}/);
});

test("Play / Shuffle shown by a row's tap: the click after the finger's release is no press of them", () => {
  const paint = LIB.match(/function paintListHead\(n\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(paint, /if \(on && !was\) _headAt = performance\.now\(\);/);
  const play = LIB.match(/function playList\(shuffle, key\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(play, /if \(\(!crumb && group !== 'all'\) \|\| performance\.now\(\) - _headAt < HEAD_SETTLE_MS\) return;/);
  assert.match(LIB, /const HEAD_SETTLE_MS = (\d+);/);
  assert.ok(Number(LIB.match(/const HEAD_SETTLE_MS = (\d+);/)[1]) >= 300);
});

test('the filter typed while a group list loads applies when it comes; another chip starts without it', () => {
  const apply = LIB.match(/function applyGroupFilter\(\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(apply, /if \(gFilterIn\.value === gFilter\) return;\s*gFilter = gFilterIn\.value;[\s\S]*?if \(mode !== 'groups'\) return;/);
  const load = LIB.match(/async function loadGroupList\(\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(load, /groupItems = filterItems\(groupAll, groupName, gFilter\);/);
  const chip = LIB.match(/function chooseChip\(g, \{ remember = true \} = \{\}\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(chip, /gFilter = '';\s*gFilterIn\.value = '';/);
  assert.match(chip, /if \(remember\) \{ try \{ localStorage\.setItem\(CHIP_KEY, g\); \}/);
});

test('the All list has Play / Shuffle too (E9: every list), its size said once known', () => {
  const paint = LIB.match(/function paintListHead\(n\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(paint, /const on = !inFolder\(\) && \(!!crumb \|\| group === 'all'\) && \(n == null \|\| n > 0 \|\| none\);/);
  // (All narrowed by the View, empty: the head stays for its View key, no Play / Shuffle)
  assert.match(paint, /const none = n === 0 && !crumb && group === 'all' && !inFolder\(\) && !!vs && vs\.shown\(\) && vs\.scope\(\) !== 'all';/);
  assert.match(paint, /headPlay\.classList\.toggle\('hidden', none\);/);
  assert.match(LIB, /if \(crumb && crumb\.of\) paintListHead\(0\);\s*else paintListHead\(crumb \? crumb\.count : null\);/);
  // (a failed first page hides it only while its list still shows)
  assert.match(LIB, /if \(offset === 0 && gen === viewGen\) \{ paintListHead\(0\); showLoadError\(gen\); \}/);
  const play = LIB.match(/function playList\(shuffle, key\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(play, /startSource\(listSource\(\), shuffle, key\);/);
  // a list opened without its size: the list itself when whole, else /api/tracks/count
  const size = LIB.match(/function noteListSize\(gen\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(size, /if \(exhausted\) \{ setListSize\(offset\); return; \}/);
  assert.match(size, /fetch\(`\/api\/tracks\/count/);
  assert.match(size, /Number\(j\.visible\)/);
});

test('a group another view opens (Now Playing, Search) leaves the chip the user chose kept', () => {
  const at = LIB.indexOf("document.addEventListener('sb:m-open-group'");
  assert.ok(at > 0);
  assert.match(LIB.slice(at, at + 600), /chooseChip\(g, \{ remember: false \}\);/);
});

test('Back from a playlist shows the list kept when it was opened, with no request, unless it changed', () => {
  const load = LIB.match(/async function loadPlaylistList\(restore = null\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(load, /if \(restore && restore\.group === 'playlists' && Array\.isArray\(restore\.pls\) && !restore\.stale\) \{\s*renderPlaylistList\(restore\.pls\);\s*root\.scrollTop = restore\.scrollTop \|\| 0;\s*return;\s*\}/);
  assert.ok(load.indexOf('return;') < load.indexOf("fetch('/api/playlists')"), 'no request before it');
  // kept at the tap (a smart one: stale — playing moves what it holds)
  assert.match(LIB, /groupSnap = \{ group: 'playlists', scrollTop: root\.scrollTop, pls: _plShown, stale: !!p\.smart \};/);
  // changed: a track removed here, a playlist made or added to (the track sheet), the library
  const remove = LIB.match(/async function removeFromPlaylist\(idx\) \{[\s\S]*?\n  \}\n/)[0];
  assert.match(remove, /snapStale\(\);/);
  assert.match(LIB, /document\.addEventListener\('sb:m-playlists-changed', snapStale\);/);
  const COMMON = readFileSync(new URL('../../soniqboom/frontend/js/mobile/views/_common.js', import.meta.url), 'utf8');
  assert.equal((COMMON.match(/playlistsChanged\(\);/g) || []).length, 2);
});

test('All, narrowed by the View: its list, count, Play / Shuffle and queue ask with the View\'s q', () => {
  const q = { q: 'source:collection' };
  const f = crumbFns(null, q);
  assert.deepEqual(f.crumbFilter(), q);
  const src = f.listSource();
  assert.equal(src.ordered.url, '/api/tracks');
  assert.deepEqual(src.ordered.params, q);
  assert.deepEqual(src.shuffle.params, q);
  // (a copy: the list's params can't change the View's)
  f.crumbFilter().q = 'x';
  assert.equal(q.q, 'source:collection');
  // a group's tracks are never narrowed
  assert.deepEqual(crumbFns({ field: 'artist', value: 'A', label: 'A' }, q).crumbFilter(), { artist: 'A' });
});
