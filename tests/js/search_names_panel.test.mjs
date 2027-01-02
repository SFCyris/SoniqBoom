// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A search finds artists and albums (GET /api/search/names):
// • desktop (library.js region ``[search-names:begin]``, run with stubs): the
//   panel over the results has Artists / Albums / Composers rows; an artist
//   opens as the Artists view opens it (a scene musician's page, else his
//   albums), an album as its Album link does (_openAlbumOf with the row's
//   ``of`` track — a compilation without album artist opens whole), each with
//   the Back it is given; the Back of every row is the search as it was;
// • the preview dropdown (search.js): artist / album rows are options (.sp-row)
//   the arrow keys reach, opened through Library.openSearchName;
// • phone (mobile/views/search.js region ``[m-name-rows:begin]``): one row per
//   album (two "Greatest Hits" are two rows), each with the ``of`` track it
//   opens by, the scope's kinds only; a tap goes through the Library's
//   'sb:m-open-group' with that track and a Back to the Search.
// Run: node --test tests/js/search_names_panel.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (rel) => readFileSync(resolve(HERE, '../../soniqboom/frontend/js/', rel), 'utf8');
const LIB = read('library.js');
const SEARCH = read('search.js');
const MSEARCH = read('mobile/views/search.js');
const MLIB = read('mobile/views/library.js');
const region = (src, name) => {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

function desktop() {
  const calls = [];
  calls.scopes = [];
  const api = new Function('calls', `
    const esc = (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    const showComposer = (...a) => { calls.scopes.push(_drillScopeNext); calls.push(['showComposer', ...a]); };
    const showAlbums = (...a) => calls.push(['showAlbums', ...a]);
    const showAlbumTracks = (...a) => calls.push(['showAlbumTracks', ...a]);
    const showArtistTracks = (...a) => calls.push(['showArtistTracks', ...a]);
    const _openAlbumOf = (...a) => { calls.scopes.push(_drillScopeNext); calls.push(['_openAlbumOf', ...a]); };
    let _drillScopeNext = null;     // (routes: a search's names open whole)
    const _drillIn = (sc, fn) => { const was = _drillScopeNext; _drillScopeNext = sc; try { return fn(); } finally { _drillScopeNext = was; } };
    ${region(LIB, 'search-names')}
    return { searchNameText, searchNamesHtml, openSearchName };
  `)(calls);
  return { ...api, calls };
}

const NAMES = {
  artists: [{ artist: 'The Beatles', count: 4 }, { artist: 'Jeroen Tel', count: 90, composer: 'Jeroen Tel' },
            { artist: 'A <b> "x"', count: 1 }],
  albums: [
    { album: 'Mayday Hits', artist: '', album_artist: '', compilation: true, count: 6, track_id: 'cp0',
      of: { id: 'cp0', artist: 'Raver 0', album: 'Mayday Hits', album_artist: '', path: '/m/Mayday Hits/CD1/0.mp3' } },
    { album: 'Greatest Hits', artist: 'Alpha Band', album_artist: 'Alpha Band', compilation: false, count: 3,
      track_id: 'ga0', of: { id: 'ga0', artist: 'Alpha Band', album: 'Greatest Hits', album_artist: 'Alpha Band', path: '/a/0.mp3' } },
  ],
};

test('the search text: no operators, no quotes, nothing under 2 characters', () => {
  const { searchNameText } = desktop();
  assert.equal(searchNameText('year:>2000 beatles'), 'beatles');
  assert.equal(searchNameText('artist:"The Cure" -live "abbey road"'), '-live  abbey road');   // (the server leaves out the exclusion)
  assert.equal(searchNameText('b'), '');
  assert.equal(searchNameText('format:sid'), '');
});

test('the panel: Artists, Albums, Composers rows, escaped, a musician once', () => {
  const { searchNamesHtml } = desktop();
  const html = searchNamesHtml(NAMES, [{ name: 'Jeroen Tel', count: 90 }]);
  const order = ['>Artists<', '>Albums<', '>Composers<'].map((k) => html.indexOf(k));
  assert.ok(order.every((i) => i >= 0) && order[0] < order[1] && order[1] < order[2], html);
  // (the musician is in the Composers row: not again as an artist)
  assert.equal((html.match(/Jeroen Tel/g) || []).length, 3);     // (the composer chip: data-name, title, label)
  assert.ok(!/data-kind="artist" data-i="1"/.test(html));
  assert.ok(html.includes('A &lt;b&gt; &quot;x&quot;') && !html.includes('<b>'));
  assert.ok(html.includes('Various artists'));                    // (the compilation's row)
  assert.ok(/data-kind="album" data-i="1">Greatest Hits <span class="scp-also">— Alpha Band/.test(html));
  // nothing named: no panel
  assert.equal(searchNamesHtml({ artists: [], albums: [] }, []), '');
  assert.equal(searchNamesHtml(null, null), '');
  // no composers answer: the musician stays an artist row
  assert.ok(/data-kind="artist" data-i="1"/.test(searchNamesHtml(NAMES, null)));
});

test('a row opens what the Artists / Albums views open, with the Back it is given', () => {
  const d = desktop();
  const back = () => 'back';
  d.openSearchName('artist', NAMES.artists[0], back);
  d.openSearchName('artist', NAMES.artists[1], back);
  d.openSearchName('album', NAMES.albums[0], back);
  d.openSearchName('album', NAMES.albums[1], back);
  d.openSearchName('composer', { name: 'Hubbard' }, back);
  d.openSearchName('album', null, back);
  assert.deepEqual(d.calls.map((c) => c.slice(0, -1)), [
    ['showAlbums', 'The Beatles', null, 'artist'],
    ['showComposer', 'Jeroen Tel'],
    ['_openAlbumOf', NAMES.albums[0].of],
    ['_openAlbumOf', NAMES.albums[1].of],
    ['showComposer', 'Hubbard'],
  ]);
  // (a search doesn't follow the View: what its names open is whole — routes R4)
  assert.deepEqual(d.calls.scopes, ['all', 'all', 'all', 'all']);
  assert.ok(d.calls.every((c) => c[c.length - 1] === back));
  // never by the clicked track's artist alone: a compilation goes through the
  // Album link's rule (the whole folder), not showAlbumTracks(artist, …)
  assert.ok(!d.calls.some((c) => c[0] === 'showAlbumTracks' || c[0] === 'showArtistTracks'));
});

test('desktop wiring: the panel is the search\'s, its Back the search as it was', () => {
  // both the first paint and a Back's reshow go through _paintSearchNames
  assert.match(LIB, /function _reshowSearch[\s\S]*?_paintSearchNames\(ctx\.q, ctx\)/);
  assert.match(LIB, /_installSearch\(ctx, ctx\.total \? _newSearchStore\(ctx, head\) : \[\]\);\s*_paintSearchNames\(q, ctx\);/);
  // the answer is kept on the search: a Back paints it at once (no refetch)
  assert.match(LIB, /async function _paintSearchNames\(q, ctx\) \{\s*if \(ctx\.names\) \{ _showSearchNames\(ctx\); return; \}/);
  // every row's Back (composers too) is the view on screen — the search
  assert.match(LIB, /openSearchName\(kind, row, _backHere\(\) \|\| _snapshotCurrentView\(\)\)/);
  assert.ok(!/showComposer\(b\.dataset\.name, _snapshotCurrentView\(\)\)/.test(LIB));
  assert.match(LIB, /API\('\/search\/names', \{ q: text, limit: 6 \}\)/);
  assert.match(LIB, /if \(names \|\| composers\) ctx\.names = \{ names, composers \};/);
  assert.match(LIB, /function _refreshSearchInPlace[\s\S]*?c\.names = null; _paintSearchNames\(c\.q, c\);/);
  assert.match(LIB, /openSearchName: \(kind, row\) => openSearchName\(kind, row, _backHere\(\)/);
});

test('preview dropdown: artist and album rows are options the arrow keys reach', () => {
  assert.match(SEARCH, /fetch\(`\/api\/search\/names\?q=\$\{encodeURIComponent\(text\)\}&limit=2`/);
  assert.match(SEARCH, /row\.className = 'sp-row sp-name-row';\s*row\.dataset\.kind = kind;\s*_optionize\(row\);/);
  // the full results first, then the row over them (its Back: the results)
  assert.match(SEARCH, /Library\.showSearch\(text, \{ exact: _exactFor === text \}\)\s*\.then\(\(done\) => \{ if \(done === 'ok'\) Library\.openSearchName\(kind, r\); \}\)/);
  // the rows sit in the listbox before the tracks; ↓ walks every .sp-row
  assert.match(SEARCH, /const named = !stationsFirst && _renderNameGroup\(listbox, names\);/);
  assert.match(SEARCH, /function _navigatePreview\(delta\) \{[\s\S]*?querySelectorAll\('\.sp-row'\)/);
  // a station re-render keeps them
  assert.match(SEARCH, /_lastTracksText === text \? _lastNames : null\);/);
  // only names, no tracks: no "no matches" help
  assert.match(SEARCH, /if \(!tracks\.length && !stations\.length && !named\)/);
});

function phone() {
  return new Function(`${region(MSEARCH, 'm-name-rows')}; return { nameRows };`)();
}

test('phone rows: the scope\'s kinds, one row per album with the track it opens by', () => {
  const { nameRows } = phone();
  const of = (id, artist, aa = '') => ({ id, artist, album: 'x', album_artist: aa, path: `/m/${id}.mp3` });
  const j = {
    artists: [{ artist: 'Beat 1', count: 1 }, { artist: 'Beat 2', count: 2, composer: 'Beat Two' },
              { artist: 'Beat 3', count: 3 }],
    albums: [
      { album: 'Greatest Hits', artist: 'Alpha Band', album_artist: 'Alpha Band', count: 3, of: of('a1', 'Alpha Band', 'Alpha Band') },
      { album: 'Greatest Hits', artist: 'Beta Crew', album_artist: '', count: 2, of: of('b1', 'Beta Crew') },
      { album: 'Mayday Hits', artist: '', album_artist: '', compilation: true, count: 6, of: of('m1', 'DJ A') },
      { album: 'Abbey Road', artist: 'The Beatles', album_artist: '', count: 1, of: of('r1', 'The Beatles') },
    ],
  };
  const all = nameRows(j, ['artist', 'album'], 2);
  assert.deepEqual(all.map((r) => [r.kind, r.value, r.sub]), [
    ['artist', 'Beat 1', 'Artist · 1 track'],
    ['artist', 'Beat 2', 'Artist · 2 tracks'],
    ['album', 'Greatest Hits', 'Album · Alpha Band · 3 tracks'],
    ['album', 'Greatest Hits', 'Album · Beta Crew · 2 tracks'],
  ]);
  // each album row opens by its own track (the Library opens that album alone)
  assert.deepEqual(all.slice(2).map((r) => r.of.id), ['a1', 'b1']);
  assert.deepEqual(all.map((r) => r.count), [1, 2, 3, 2]);
  assert.deepEqual(nameRows(j, ['album'], 3).map((r) => r.sub),
    ['Album · Alpha Band · 3 tracks', 'Album · Beta Crew · 2 tracks', 'Album · Various artists · 6 tracks']);
  assert.deepEqual(nameRows(j, ['artist'], 3).map((r) => r.kind), ['artist', 'artist', 'artist']);
  assert.deepEqual(nameRows({}, ['artist', 'album'], 3), []);
  // a scene musician's row keeps his composer identity (the Library opens his tracks)
  assert.equal(all[1].composer, 'Beat Two');
  assert.equal(all[0].composer, undefined);
  // a row without a name is left out; one without ``of`` (an older server) opens by name
  const bare = nameRows({ albums: [{ album: ' ', count: 1 }, { album: 'Hits', artist: 'A', count: 4 }] }, ['album'], 2);
  assert.deepEqual(bare.map((r) => [r.value, r.of]), [['Hits', undefined]]);
});

test('phone wiring: the Library opens the group, its Back returns to the Search', () => {
  // the phone search dispatches the Library's own event after showing it — no listener of its own
  assert.match(MSEARCH, /ctx\.navigate\('library', \(\) => \{\s*document\.dispatchEvent\(new CustomEvent\('sb:m-open-group', \{\s*detail: \{ kind: n\.kind, value: n\.value, back: \(\) => ctx\.navigate\('search'\),\s*\.\.\.\(n\.composer \? \{ composer: n\.composer \} : \{\}\),\s*\.\.\.\(n\.of \? \{ of: n\.of \} : \{\}\)/);
  // the Library takes the album's track (that one album) and the count
  assert.match(MLIB, /\.\.\.\(g === 'albums' && d\.of && typeof d\.of === 'object' \? \{ of: d\.of \} : \{\}\)/);
  // the listener hands a scene musician's identity to openGroup (its composer branch)
  assert.match(MLIB, /\.\.\.\(g === 'artists' && d\.composer \? \{ composer: String\(d\.composer\) \} : \{\}\)/);
  assert.ok(!/addEventListener\('sb:m-open-group'/.test(MSEARCH));
  assert.equal((MLIB.match(/addEventListener\('sb:m-open-group'/g) || []).length, 1);
  // the Library keeps the way back on the crumb, and one level up takes it
  assert.match(MLIB, /if \(crumb && typeof d\.back === 'function'\) crumb\.back = d\.back;/);
  assert.match(MLIB, /const back = crumb\.back;\s*crumb = null;\s*render\(\{ restore: snap \}\);\s*if \(back\) back\(\);/);
  // only for ALL / ARTIST / ALBUM, without filters
  assert.match(MSEARCH, /\{ all: \['artist', 'album'\], artist: \['artist'\], album: \['album'\] \}\[scope\]/);
  assert.match(MSEARCH, /if \(!want \|\| Object\.keys\(filters\)\.length \|\| text\.length < 2\) return;/);
});
