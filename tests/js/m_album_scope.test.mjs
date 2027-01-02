// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone opens an album by one of its tracks as the desktop's Album link
// does (D16): mobile/lists.js ``albumOfTrack`` is a copy of library.js'
// [album-scope] region — both are run over the same albums here and must pick
// the same tracks.  Then the wiring: Now Playing's "Go to album" and a Search
// album row hand the Library the track (``of``); the Library scopes by its
// album artist when it has one, else reads the name and picks; the picked rows
// are the list's queue (not every album of the name).
// Run: node --test tests/js/m_album_scope.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { albumOfTrack, albumFolderOf } from '../../soniqboom/frontend/js/mobile/lists.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (rel) => readFileSync(resolve(HERE, '../../soniqboom/frontend/js/', rel), 'utf8');
const DESK = read('library.js');
const MLIB = read('mobile/views/library.js');
const MNP = read('mobile/views/nowplaying.js');
const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const desk = new Function(`${region(DESK, 'album-scope')}\nreturn { albumOfTrack, albumFolderOf };`)();

let nextId = 1;
const row = (path, artist, track, extra = {}) => ({ id: `t${nextId++}`, path, artist, album_artist: '', track_number: track, ...extra });

// Albums of one name, as /api/search/filter?album= reads them.
const CASES = (() => {
  const out = [];
  const queen = [1, 2, 3].map((n) => row(`/m/Queen/Greatest Hits/q${n}.mp3`, 'Queen', n, { disc_number: 1 }));
  const abba = [1, 2, 3].map((n) => row(`/m/ABBA/Greatest Hits/a${n}.mp3`, 'ABBA', n, { disc_number: 1 }));
  out.push(['Queen and ABBA "Greatest Hits"', [...abba, ...queen]]);
  const comp = ['Phil Fuldner', 'DJ One', 'DJ Two', 'Mark Three'].map((a, i) => row(`/m/Mayday 2010/m${i}.mp3`, a, i + 1));
  out.push(['a compilation', comp]);
  out.push(['a compilation and an artist\'s own of the name',
    [...['A', 'B', 'C'].map((a, i) => row(`/m/Comp/Hits/${i}.mp3`, a, i + 1)),
     ...[1, 2].map((n) => row(`/m/A/Hits/${n}.mp3`, 'A', n))]]);
  out.push(['two albums in one flat folder', [
    ...[1, 2].map((n) => row(`/m/Loose/g${n}.mp3`, 'Gamma', n)),
    ...[1, 2].map((n) => row(`/m/Loose/d${n}.mp3`, 'Delta', n))]]);
  const discs = [];
  for (const d of [1, 2]) for (const n of [1, 2]) discs.push(row(`/m/Comp/Club/CD${d}/${n}.mp3`, `DJ ${d}${n}`, n));
  out.push(['a compilation in CD1 / CD2 folders', discs]);
  out.push(['a partly tagged album', [
    ...[1, 2].map((n) => row(`/m/A/LP/${n}.mp3`, 'A', n, { album_artist: 'A' })), row('/m/A/LP/3.mp3', 'A', 3)]]);
  out.push(['another album artist elsewhere', [
    ...[1, 2].map((n) => row(`/m/Comp/Mix/${n}.mp3`, `X${n}`, n, { album_artist: 'Various Artists' })),
    row('/m/Own/Mix/9.mp3', 'Lone', 9)]]);
  return out;
})();

test('the phone picks the album the desktop picks, from every track of every case', () => {
  for (const [name, rows] of CASES) {
    for (const t of rows) {
      const a = desk.albumOfTrack(t, rows);
      const b = albumOfTrack(t, rows);
      assert.deepEqual(b.rows.map((r) => r.id), a.rows.map((r) => r.id), `${name}: ${t.path}`);
      assert.equal(b.whole, a.whole, `${name}: ${t.path}`);
    }
  }
  for (const p of ['/m/X/CD1/a.mp3', '/m/X/Disc 2/a.mp3', '/m/X/a.mp3', '/m/CDs Of 1999/a.mp3', 'a.mp3', '']) {
    assert.equal(albumFolderOf(p), desk.albumFolderOf(p), p);
  }
});

test('Queen and ABBA "Greatest Hits": each opens alone; a compilation opens whole', () => {
  const [, both] = CASES[0];
  const q = albumOfTrack(both.find((r) => r.artist === 'Queen'), both);
  assert.deepEqual(q.rows.map((r) => r.artist), ['Queen', 'Queen', 'Queen']);
  assert.deepEqual(q.rows.map((r) => r.track_number), [1, 2, 3]);
  assert.equal(q.whole, false);
  const a = albumOfTrack(both.find((r) => r.artist === 'ABBA'), both);
  assert.deepEqual(a.rows.map((r) => r.artist), ['ABBA', 'ABBA', 'ABBA']);
  const [, comp] = CASES[1];
  const c = albumOfTrack(comp[0], comp);
  assert.equal(c.rows.length, 4);
  assert.equal(c.whole, true);
});

test('wiring: Now Playing and the Search hand the Library the track; the Library opens that album', () => {
  // Now Playing's "Go to album": the playing track goes with it
  assert.match(MNP, /const of = \{ id: t\.id, artist: t\.artist \|\| '', album: t\.album, album_artist: t\.album_artist \|\| '',\s*path: t\.path \|\| '' \};/);
  assert.match(MNP, /openIn\('album', album, \{ of \}\)/);
  // the Library: an album artist scopes by itself; else the name is read and albumOfTrack picks
  const open = MLIB.match(/function openGroup\(item\) \{[\s\S]*?\n  \}/);
  assert.ok(open, 'openGroup');
  assert.match(open[0], /groupField === 'album' && item\.of && typeof item\.of === 'object'/);
  assert.match(open[0], /extraField: 'album_artist', extraValue: aa/);
  assert.match(open[0], /: \{ label: display, field: 'album', value: String\(value\), of: item\.of \}/);
  const load = MLIB.match(/async function loadAlbumOf\(\) \{[\s\S]*?\n  \}/);
  assert.ok(load, 'loadAlbumOf');
  assert.match(load[0], /album: c\.value, order: 'album'/);
  assert.match(load[0], /const pick = albumOfTrack\(me, all\);/);
  assert.match(load[0], /appendTracks\(pick\.rows\)/);
  // the picked rows are the queue: a row's tap, Play and Shuffle (never the name's every album)
  assert.match(MLIB, /if \(crumb && crumb\.of\) \{ Player\.setQueue\(tracks, startIdx\); return; \}/);
  assert.match(MLIB, /if \(crumb && \(crumb\.playlistId \|\| crumb\.of\)\) \{/);
  assert.match(MLIB, /if \(crumb && crumb\.of\) \{ loadAlbumOf\(\); return; \}/);
});

test('a picked album: Play / Shuffle once its rows are here; past one read, the artist\'s list (counted, loaded once)', () => {
  const LIB = readFileSync(new URL('../../soniqboom/frontend/js/mobile/views/library.js', import.meta.url), 'utf8');
  const load = LIB.match(/async function loadAlbumOf\(\) \{[\s\S]*?\n  \}\n/)[0];
  // the fallback hands the load over: its loading mark and spinner stay loadTrackPage's
  assert.match(load, /delete c\.of;\s*delete c\.count;/);
  assert.match(load, /handed = true;\s*loadTrackPage\(\);\s*return;/);
  assert.match(load, /finally \{\s*if \(!handed\) \{\s*if \(loadingGen === gen\) loadingGen = -1;/);
  // an error repaints the head of its own list only
  assert.match(load, /if \(gen === viewGen\) paintListHead\(0\);\s*showLoadError\(gen\);/);
  // the kept playlist list: a count that no longer matches its tracks is read again on Back
  assert.match(LIB, /if \(shown && Number\(shown\.track_count \|\| 0\) !== plTracks\.length\) snapStale\(\);/);
});

// B1 on the phone: a name on more tracks than one read (2,000) is read page
// after page (``[m-album-read]``, run as is) and picked like the desktop's
// Album link (library.js ``[album-read]``): the same album from every track.
test('a name past one read: every page, then the desktop\'s pick (a compilation spanning both pages opens whole)', async () => {
  const { readAlbumPages } = new Function(`${region(MLIB, 'm-album-read')}\nreturn { readAlbumPages };`)();
  const deskRead = new Function(`${region(DESK, 'album-scope')}\n${region(DESK, 'album-read')}\nreturn readAlbumOf;`)();
  const comp = Array.from({ length: 30 }, (_, i) => row(`/m/Comp/Greatest Hits/${i + 1}.mp3`, `DJ ${i + 1}`, i + 1));
  const all = [];
  let c = 0;
  for (let a = 0; a < 227; a++) {
    for (let n = 1; n <= 10; n++) {
      if (all.length % 77 === 0 && c < comp.length) all.push(comp[c++]);
      all.push(row(`/m/Solo ${a}/Greatest Hits/${n}.mp3`, `Solo ${a}`, n));
    }
  }
  while (c < comp.length) all.push(comp[c++]);
  assert.ok(all.indexOf(comp[0]) < 2000 && all.indexOf(comp[29]) >= 2000);
  const offsets = [];
  const read = (off) => { offsets.push(off); return Promise.resolve(all.slice(off, off + 2000)); };
  const rows = await readAlbumPages(all.slice(0, 2000), read, 2000, 100000, () => true);
  assert.deepEqual(offsets, [2000]);
  assert.equal(rows.length, all.length);
  for (const t of [comp[0], comp[29], all[1500], all[2250]]) {
    const phone = albumOfTrack(t, rows);
    const desk = await deskRead(t, all.slice(0, 2000), (off) => Promise.resolve(all.slice(off, off + 2000)), 2000, 100000);
    assert.equal(desk.capped, false);
    assert.deepEqual(phone.rows.map((r) => r.id), desk.rows.map((r) => r.id), t.artist);
    assert.equal(phone.whole, desk.whole);
  }
  assert.equal(albumOfTrack(comp[29], rows).rows.length, 30);
  // another list opened while a page loads: no rows (nothing drawn)
  let live = true;
  const stale = await readAlbumPages(all.slice(0, 2000), (off) => { live = false; return read(off); }, 2000, 100000, () => live);
  assert.equal(stale, null);
  // a short first read: nothing more is read
  offsets.length = 0;
  assert.equal((await readAlbumPages(all.slice(0, 10), read, 2000, 100000, () => true)).length, 10);
  assert.deepEqual(offsets, []);
  // the Library reads with it; only a name on ALBUM_MAX tracks or more falls back to the artist's list
  const load = MLIB.match(/async function loadAlbumOf\(\) \{[\s\S]*?\n  \}/)[0];
  assert.match(load, /const all = await readAlbumPages\(first, readAt, ALBUM_READ, ALBUM_MAX, \(\) => gen === viewGen\);/);
  assert.match(load, /if \(!all \|\| gen !== viewGen\) return;/);
  assert.match(load, /if \(all\.length >= ALBUM_MAX\) \{\s*delete c\.of;/);
  assert.match(MLIB, /const ALBUM_MAX = 100000;/);
});
