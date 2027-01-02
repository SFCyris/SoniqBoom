// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Which tracks a track's Album link (and the row menu's "Go to album") opens
// when the track has no album artist (library.js region ``[album-scope:begin]``,
// run as is): a compilation — several artists, one album folder, no album-artist
// tag — opens whole, as the Albums view lists it; same-named albums of other
// artists in other folders ("Greatest Hits" by A and by B) stay out; two
// same-named albums in one flat folder (their track numbers collide) open as the
// clicked artist's; a disc folder (CD1 / Disc 2) counts as its album's folder.
// Source checks: the link and "Go to album" pass the clicked track
// (showAlbumTracks' ``of``), and an album artist scopes by itself.
// Run: node --test tests/js/album_link_scope.test.mjs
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
const { albumOfTrack, albumFolderOf } = new Function(`${region('album-scope')}\nreturn { albumOfTrack, albumFolderOf };`)();

let nextId = 1;
const row = (path, artist, track, extra = {}) => ({ id: `t${nextId++}`, path, artist, album_artist: '', track_number: track, ...extra });
const ids = (rows) => rows.map((r) => r.id).sort();

// The owner's report: "Mayday 2010 - You Make My Day", 27 tracks by 27 artists,
// no album artist, one folder.  The link on Phil Fuldner's track opened 1 track.
const COMP = '/m/Compilations/Mayday 2010 - You Make My Day';
const mayday = Array.from({ length: 27 }, (_, i) => row(`${COMP}/${String(i + 1).padStart(2, '0')}.mp3`,
  i === 0 ? 'Phil Fuldner' : `Artist ${i}`, i + 1));

test('a compilation without an album artist opens whole (all 27 tracks)', () => {
  const pick = albumOfTrack(mayday[0], mayday);
  assert.equal(pick.whole, true);
  assert.equal(pick.rows.length, 27);
  assert.deepEqual(ids(pick.rows), ids(mayday));
  // (from any of its tracks)
  assert.equal(albumOfTrack(mayday[13], mayday).rows.length, 27);
});

test('"Greatest Hits" by A and by B in their own folders: only the clicked artist\'s', () => {
  const a = Array.from({ length: 10 }, (_, i) => row(`/m/Alpha Band/Greatest Hits/${i}.mp3`, 'Alpha Band', i + 1));
  const b = Array.from({ length: 8 }, (_, i) => row(`/m/Beta Crew/Greatest Hits/${i}.mp3`, 'Beta Crew', i + 1));
  const all = [...b, ...a];
  const pa = albumOfTrack(a[3], all);
  assert.equal(pa.whole, false);
  assert.deepEqual(ids(pa.rows), ids(a));
  const pb = albumOfTrack(b[0], all);
  assert.deepEqual(ids(pb.rows), ids(b));
  // the rows keep the order they came in (the server's album order)
  assert.deepEqual(pa.rows.map((r) => r.id), all.filter((r) => r.artist === 'Alpha Band').map((r) => r.id));
});

test('a compilation and a same-named album elsewhere: the compilation\'s folder only', () => {
  const other = Array.from({ length: 5 }, (_, i) => row(`/m/Queen/Mayday 2010 - You Make My Day/${i}.mp3`, 'Queen', i + 1));
  const pick = albumOfTrack(mayday[2], [...mayday, ...other]);
  assert.equal(pick.whole, true);
  assert.deepEqual(ids(pick.rows), ids(mayday));
  assert.deepEqual(ids(albumOfTrack(other[0], [...mayday, ...other]).rows), ids(other));
});

test('two same-named albums in one flat folder (track numbers collide): the clicked artist\'s', () => {
  const g = [1, 2, 3, 4].map((n) => row(`/m/Loose/g${n}.mp3`, 'Gamma', n));
  const d = [1, 2, 3, 4].map((n) => row(`/m/Loose/d${n}.mp3`, 'Delta', n));
  const pick = albumOfTrack(d[1], [...g, ...d]);
  assert.equal(pick.whole, false);
  assert.deepEqual(ids(pick.rows), ids(d));
});

test('a compilation split into disc folders opens whole; disc numbers keep its tracks apart', () => {
  const cd = (disc) => [1, 2, 3].map((n) => row(`/m/Comp/Club Nights/CD${disc}/${n}.mp3`, `DJ ${disc}${n}`, n,
    { disc_number: disc }));
  const all = [...cd(1), ...cd(2)];
  const pick = albumOfTrack(all[4], all);
  assert.equal(pick.whole, true);
  assert.equal(pick.rows.length, 6);
  for (const dir of ['CD1', 'cd 2', 'Disc 3', 'disk_4', 'Disc-1']) {
    assert.equal(albumFolderOf(`/m/Comp/X/${dir}/a.mp3`), '/m/Comp/X', dir);
  }
  assert.equal(albumFolderOf('/m/Comp/X/a.mp3'), '/m/Comp/X');
  assert.equal(albumFolderOf('/m/Comp/CDs Of 1999/a.mp3'), '/m/Comp/CDs Of 1999');   // (not a disc folder)
});

test('tracks without numbers by several artists in one folder: one album', () => {
  const rows = ['A', 'B', 'C'].map((a) => row(`/m/Mix/${a}.mp3`, a, null));
  const pick = albumOfTrack(rows[1], rows);
  assert.equal(pick.whole, true);
  assert.equal(pick.rows.length, 3);
});

test('a single-artist album: the artist\'s tracks, not "whole" (its crumb names the artist)', () => {
  const rows = [1, 2, 3].map((n) => row(`/m/Solo/LP/${n}.mp3`, 'Solo', n));
  const pick = albumOfTrack(rows[0], rows);
  assert.equal(pick.whole, false);
  assert.equal(pick.rows.length, 3);
});

test('tracks of the name WITH another album artist elsewhere are another album; the clicked track is always in', () => {
  const va = [1, 2].map((n) => row(`/m/Comp/Mix/${n}.mp3`, `X${n}`, n, { album_artist: 'Various Artists' }));
  const mine = row('/m/Own/Mix/9.mp3', 'Lone', 9);
  const pick = albumOfTrack(mine, va);                       // (the clicked row missing from the answer)
  assert.deepEqual(pick.rows.map((r) => r.id), [mine.id]);
  // artist names compare as the server matches them: trimmed, case-insensitive
  const r1 = row('/m/A/LP/1.mp3', 'Same Name', 1), r2 = row('/m/A/LP/2.mp3', ' same name ', 2);
  const p2 = albumOfTrack(r1, [r1, r2]);
  assert.equal(p2.rows.length, 2);
  assert.equal(p2.whole, false);
});

test('a partly tagged album: the untagged track opens all of it', () => {
  // the artist's album, nine tracks with the album artist, one without
  const tagged = Array.from({ length: 9 }, (_, i) => row(`/m/A/LP/${i + 1}.mp3`, 'A', i + 1, { album_artist: 'A' }));
  const loose = row('/m/A/LP/10.mp3', 'A', 10);
  assert.equal(albumOfTrack(loose, [...tagged, loose]).rows.length, 10);
  // a compilation with "Various Artists" on some tracks only: the folder, whole
  const va = [1, 2, 3].map((n) => row(`/m/Comp/Mix/${n}.mp3`, `V${n}`, n, { album_artist: 'Various Artists' }));
  const bare = row('/m/Comp/Mix/4.mp3', 'V4', 4);
  const p = albumOfTrack(bare, [...va, bare]);
  assert.equal(p.rows.length, 4);
  assert.equal(p.whole, true);
});

test('a two-disc compilation in CD1 / CD2 folders without disc tags opens whole', () => {
  const rows = [];
  for (const d of [1, 2]) for (const n of [1, 2, 3]) rows.push(row(`/m/Comp/Club/CD${d}/${n}.mp3`, `DJ ${d}${n}`, n));
  const p = albumOfTrack(rows[4], rows);
  assert.equal(p.rows.length, 6);
  assert.equal(p.whole, true);
  // (the same with "Disc 1" / "Disc 2" and with disc tags)
  const tagged = rows.map((r) => ({ ...r, path: r.path.replace(/CD(\d)/, 'Disc $1') }));
  assert.equal(albumOfTrack(tagged[0], tagged).rows.length, 6);
});

test('a compilation and the clicked artist\'s own album of the same name stay apart', () => {
  const comp = ['A', 'B', 'C'].map((a, i) => row(`/m/Comp/Greatest Hits/${i + 1}.mp3`, a, i + 1));
  const own = [1, 2, 3, 4].map((n) => row(`/m/A/Greatest Hits/${n}.mp3`, 'A', n));
  const all = [...comp, ...own];
  const fromComp = albumOfTrack(comp[0], all);
  assert.deepEqual(fromComp.rows.map((r) => r.id).sort(), comp.map((r) => r.id).sort());
  assert.equal(fromComp.whole, true);
  const fromOwn = albumOfTrack(own[2], all);
  assert.deepEqual(fromOwn.rows.map((r) => r.id).sort(), own.map((r) => r.id).sort());
  assert.equal(fromOwn.whole, false);
});

test('the Album link and "Go to album" pass the clicked track; an album artist scopes by itself', () => {
  const click = SRC.slice(SRC.indexOf("const cellLink = e.target.closest('.cell-link');"), SRC.indexOf("tbody.addEventListener('dblclick'"));
  assert.match(click, /action === 'album' && t\.album\) \{\s*_openAlbumOf\(t, _backHere\(\)\);/);
  const go = SRC.match(/function _goToAlbum\(t\) \{[\s\S]*?\n\}/);
  assert.ok(go);
  assert.match(go[0], /_openAlbumOf\(t, /);
  const open = SRC.match(/function _openAlbumOf\(t, back\) \{[\s\S]*?\n\}/);
  assert.ok(open, '_openAlbumOf');
  assert.match(open[0], /if \(t\.album_artist\) showAlbumTracks\(null, t\.album_artist, t\.album, back\);/);
  assert.match(open[0], /else showAlbumTracks\(t\.artist \|\| '', '', t\.album, back, t\);/);
  // the name-only read decides, in album order: every page of it (readAlbumOf), then the pick
  const show = SRC.match(/async function showAlbumTracks\([^)]*\) \{[\s\S]*?\n\}/);
  assert.ok(show);
  assert.match(show[0], /readAlbumOf\(of, tracks, read, _DRILL_LIMIT, _COMPOSER_MAX,/);
  assert.match(region('album-read'), /albumOfTrack\(of, all\)/);
  assert.match(show[0], /order: 'album'/);
});

// showAlbumTracks run as it is, the page around it stubbed: ``rows`` is every
// track of the album name in the server's album order, read a page at a time
// (``limit`` rows from ``offset``) as /api/search/filter does; ``max``: the
// _COMPOSER_MAX the read stops at.
function albumHarness(rows, { max = 100000 } = {}) {
  const env = { calls: [], rendered: null, label: null, source: null, note: null, gen: 1 };
  const album = (() => { try { return region('album-read'); } catch (_) { return ''; } })();
  const make = new Function('env', 'API', `
    const _DRILL_LIMIT = 2000, _COMPOSER_MAX = ${max};
    let _browseNavGen = 1;
    const _hideGroupFilter = () => {}, _hideGridToggle = () => {}, restoreFullHeader = () => {};
    const _showSkeletonRows = () => {}, showAlbums = () => {};
    function setBrowseHeader(label) { env.label = label; }
    async function _viewData(gen, request) { try { return await request; } catch (_) { env.failed = true; return null; } }
    function renderTracks(list) { env.rendered = list; }
    function _setCappedSource(shown, cap, total) { env.source = { shown, cap, total }; }
    function _noteDrillCap(shown, total = 0) { env.note = { shown, total }; }
    function _setViewReload() {}
    // (UX8: the address and the View's scope — the album opens in env.scope)
    function _noteRoute() {}
    function _noteScopedEntry() {}
    function _showHeaderRadio(q) { env.radio = q; }
    const _qv = (v) => '"' + String(v).replace(/"/g, ' ').trim() + '"';
    let _drillScopeNext = null;
    function _drillIn(sc, fn) { const was = _drillScopeNext; _drillScopeNext = sc; try { return fn(); } finally { _drillScopeNext = was; } }
    const ViewScope = { ready: () => Promise.resolve(env.scope || 'all') };
    const _scopedFilter = (p, scope) => (scope === 'mine' ? { ...p, q: 'source:local,share' } : { ...p });
    ${region('album-scope')}
    ${album}
    ${SRC.match(/async function showAlbumTracks\([^)]*\) \{[\s\S]*?\n\}/)[0]}
    return { show: showAlbumTracks, nav: () => { _browseNavGen++; } };
  `);
  const h = make(env, (path, q) => {
    env.calls.push([path, { ...q }]);
    if (q.offset > 0 && env.onPage) env.onPage(q.offset);
    let list = rows;
    if (q.artist) list = list.filter((r) => r.artist === q.artist);
    const off = Number(q.offset || 0);
    return Promise.resolve(list.slice(off, off + Number(q.limit)));
  });
  return { h, env };
}

// "Greatest Hits": 2,270 tracks of 227 artists' own albums (one folder each)
// and a 30-track compilation (no album artist, one folder, 30 artists) — in the
// server's album order the compilation's tracks fall on both pages of 2,000.
function greatestHits() {
  const comp = Array.from({ length: 30 }, (_, i) => row(`/m/Comp/Greatest Hits/${i + 1}.mp3`, `DJ ${i + 1}`, i + 1, { album: 'Greatest Hits' }));
  const own = [];
  for (let a = 0; a < 227; a++) {
    for (let n = 1; n <= 10; n++) own.push(row(`/m/Solo ${a}/Greatest Hits/${n}.mp3`, `Solo ${a}`, n, { album: 'Greatest Hits' }));
  }
  const all = [];
  let c = 0;
  own.forEach((r, i) => { if (i % 76 === 0 && c < comp.length) all.push(comp[c++]); all.push(r); });
  while (c < comp.length) all.push(comp[c++]);
  return { all, comp };
}

test('a name on more tracks than one read (B1): every page is read, the compilation opens whole', async () => {
  const { all, comp } = greatestHits();
  assert.equal(all.length, 2300);
  const at = all.indexOf(comp[29]);
  assert.ok(all.indexOf(comp[0]) < 2000 && at >= 2000, 'the compilation spans both pages');
  for (const clicked of [comp[0], comp[29]]) {
    const { h, env } = albumHarness(all);
    await h.show(clicked.artist, '', 'Greatest Hits', null, clicked);
    assert.equal(env.rendered.length, 30, `from ${clicked.artist}: the whole compilation`);
    assert.deepEqual(ids(env.rendered), ids(comp));
    assert.equal(env.label, 'Greatest Hits');                          // (whole: no artist in the crumb)
    // ⌈2,300 / 2,000⌉ sequential pages of the name, in album order — no artist-scoped read
    assert.deepEqual(env.calls.map(([p, q]) => [p, q.offset || 0, q.order, q.artist || null]),
                     [['/search/filter', 0, 'album', null], ['/search/filter', 2000, 'album', null]]);
    // the list is the whole album: no capped queue source, no "listing first" note
    assert.deepEqual(env.source, { shown: 30, cap: 2000, total: 30 });
    assert.deepEqual(env.note, { shown: 30, total: 30 });
  }
  // an artist's own album of the name: just theirs, even from the second page
  const solo = all[2200];
  const { h, env } = albumHarness(all);
  await h.show(solo.artist, '', 'Greatest Hits', null, solo);
  assert.deepEqual(ids(env.rendered), ids(all.filter((r) => r.artist === solo.artist)));
  assert.equal(env.label, `${solo.artist} — Greatest Hits`);
});

test('reading the pages: another view opened meanwhile draws nothing; past the cap, the artist\'s tracks', async () => {
  const { all, comp } = greatestHits();
  const s = albumHarness(all);
  s.env.onPage = () => s.h.nav();                                     // (a nav click while page 2 loads)
  await s.h.show(comp[3].artist, '', 'Greatest Hits', null, comp[3]);
  assert.equal(s.env.rendered, null);
  // a name on _COMPOSER_MAX tracks or more: the clicked artist's tracks of it (one more read)
  const many = [...all, ...all.map((r) => ({ ...r, id: `${r.id}b` }))];   // (4,600)
  const m = albumHarness(many, { max: 4000 });
  await m.h.show(comp[3].artist, '', 'Greatest Hits', null, comp[3]);
  assert.deepEqual(m.env.calls.map(([, q]) => [q.offset || 0, q.artist || null]),
                   [[0, null], [2000, null], [0, comp[3].artist]]);
  assert.deepEqual(m.env.rendered.map((r) => r.artist), [comp[3].artist, comp[3].artist]);
  // a read that fails: said (the view's error), nothing drawn
  const f = albumHarness(all);
  f.env.onPage = () => { throw new Error('HTTP 500'); };
  await f.h.show(comp[3].artist, '', 'Greatest Hits', null, comp[3]);
  assert.equal(f.env.rendered, null);
  assert.equal(f.env.failed, true);
});
