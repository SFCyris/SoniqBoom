// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The exact drill-downs (library.js ``[exact-drill:begin]`` and
// ``_openExactDrill``, run as they are with stubs): a genre / year / artist /
// scene entry / chip / untagged bucket lists EVERY track the row counts —
// GET /api/tracks with the drill's predicates, sized by /api/tracks/count's
// ``visible`` — one list up to 5,000 rows, a windowed store (chunks read as
// they scroll in, the first page's rows primed) above that; a column sort is
// the server's over the whole set, and the view's reload / Back reopen it in
// that order.  Source checks: every drill view goes through it with its
// predicates (no capped /search/filter page any more), the column click keeps
// the drill's reload, a windowed store keeps its own filter.
// Run: node --test tests/js/drill_windowed.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { scopeTrackParams } from '../../soniqboom/frontend/js/scope_key.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};
const fnSrc = (name) => {
  const m = SRC.match(new RegExp(`(?:async )?function ${name}\\(.*\\) \\{\\n[\\s\\S]*?\\n\\}`));
  if (!m) throw new Error(`${name} not found`);
  return m[0];
};

const { drillPageParams, drillIsWhole, DRILL_ARRAY_MAX } =
  new Function(`${region('exact-drill')}\nreturn { drillPageParams, drillIsWhole, DRILL_ARRAY_MAX };`)();
const optional = (fn) => { try { return fn(); } catch (_) { return ''; } };

// _openExactDrill with the page around it stubbed: ``api(path, q)`` answers.
function harness(api, saved = {}, scope = 'all') {
  const env = { calls: [], rendered: null, installed: null, reload: null, painted: 0, sorted: null, ls: { ...saved }, scoped: [] };
  const make = new Function('env', 'API', 'scopeTrackParams', `
    const localStorage = { getItem: (k) => (k in env.ls ? env.ls[k] : null) };
    // (the View: UX8 R4 — a drill follows the account's scope)
    const ViewScope = { ready: () => Promise.resolve(${JSON.stringify(scope)}) };
    let _drillScopeNext = null;
    function _drillIn(sc, fn) { const was = _drillScopeNext; _drillScopeNext = sc; try { return fn(); } finally { _drillScopeNext = was; } }
    function _noteScopedEntry(gen, again) { env.scoped.push(gen); }
    const CHUNK_SIZE = 2000;
    const WINDOWED_SORT_KEYS = new Set(['title', 'artist', 'album_artist', 'album', 'year', 'duration', 'format']);
    let _browseNavGen = 1, _reloadingView = false, currentTracks = [], _vsStart = 0, _vsEnd = 0;
    let _windowedFilter = null, _windowedLabel = null, sortKey = 'year', sortAsc = false;
    async function _viewData(gen, request) { try { return await request; } catch (_) { env.failed = true; return null; } }
    function renderTracks(list) { env.rendered = list; currentTracks = list; _browseNavGen++; }
    function _sortRows(rows, key, asc) { env.sorted = { key, asc }; return [...rows].sort((a, b) => (a[key] < b[key] ? -1 : 1) * (asc ? 1 : -1)); }
    function _newAllTracksStore(total, sortBy, sortOrder) {
      const store = { _isWindowedStore: true, length: total, total, sortBy, sortOrder, filter: { ..._windowedFilter },
                      primed: [], _pending: new Map(), prime(c, rows) { this.primed.push([c, rows.length]); return true; },
                      ensureRange() {} };
      return store;
    }
    function _installWindowedStore(store, total, sortBy, sortOrder, o) { env.installed = { store, total, sortBy, sortOrder, o, label: _windowedLabel }; currentTracks = store; _browseNavGen++; }
    function _paintSortIndicator() { env.painted++; }
    function _setViewReload(key, fn, o) { env.reload = { key, fn, resort: o && o.resort, scoped: !!(o && o.scoped) }; }
    ${region('exact-drill')}
    ${optional(() => fnSrc('_savedSort'))}
    ${fnSrc('_scopedDrill')}
    ${fnSrc('_openExactDrill')}
    return {
      open: (d, sort) => _openExactDrill(_browseNavGen, d, sort),
      openStale: (d) => { const g = _browseNavGen; _browseNavGen++; return _openExactDrill(g, d, null); },
      state: () => ({ sortKey, sortAsc, filter: _windowedFilter, gen: _browseNavGen }),
      inScope: (sc, fn) => _drillIn(sc, fn),
    };
  `);
  const h = make(env, (path, q) => { env.calls.push([path, { ...q }]); return Promise.resolve(api(path, q)); }, scopeTrackParams);
  return { h, env };
}
const rows = (n, at = 0) => Array.from({ length: n }, (_, i) => ({ id: `t${at + i}`, title: `T${String(at + i).padStart(5, '0')}`, track_number: (i % 9) + 1 }));
const drill = (again = () => {}) => ({ key: 'genre\0Chiptune', preds: { genre: 'Chiptune' }, label: 'Genre: Chiptune', again });

test('page params: predicates, window, list fields, a server sort only when given', () => {
  assert.deepEqual(drillPageParams({ genre: 'Rock' }, 2000, 2000, null),
                   { genre: 'Rock', offset: 2000, limit: 2000, fields: 'list' });
  assert.deepEqual(drillPageParams({ year_min: 1993, year_max: 1993 }, 0, 5000, { key: 'title', asc: false }),
                   { year_min: 1993, year_max: 1993, offset: 0, limit: 5000, fields: 'list', sort: 'title', order: 'desc' });
  assert.equal(DRILL_ARRAY_MAX, 5000);
  assert.equal(drillIsWhole(300, 300), true);
  assert.equal(drillIsWhole(5000, 5000), true);           // exactly one page: whole
  assert.equal(drillIsWhole(5292, 5000), false);
  assert.equal(drillIsWhole(9000, 4100), true);           // (a page shorter than asked: the set shrank — whole)
});

test('a drill longer than one page: a windowed store sized from visible, its first page primed', async () => {
  const { h, env } = harness((path) => path === '/tracks/count' ? { count: 5400, visible: 5292 } : rows(5000));
  assert.equal(await h.open(drill(), null), true);
  assert.deepEqual(env.calls.map((c) => c[0]), ['/tracks/count', '/tracks']);
  assert.deepEqual(env.calls[0][1], { genre: 'Chiptune' });
  assert.deepEqual(env.calls[1][1], { genre: 'Chiptune', offset: 0, limit: 5000, fields: 'list' });
  const st = env.installed.store;
  assert.equal(env.installed.total, 5292);                 // visible, not count
  assert.deepEqual(st.filter, { genre: 'Chiptune' });      // the chunks it reads are the drill's
  assert.deepEqual(st.primed, [[0, 2000], [1, 2000]]);    // (whole chunks only)
  assert.equal(st._drillKey, 'genre\0Chiptune');
  assert.equal(env.installed.label, 'Genre: Chiptune');    // the queue's name
  assert.equal(env.rendered, null);
  assert.deepEqual([h.state().sortKey, env.painted], [null, 0]);   // default order: no arrow
  assert.equal(env.reload.key, 'genre\0Chiptune');
});

test('a drill of one page: the plain list, every row', async () => {
  const { h, env } = harness((path) => path === '/tracks/count' ? { count: 294, visible: 294 } : rows(294));
  await h.open(drill(), null);
  assert.equal(env.installed, null);
  assert.equal(env.rendered.length, 294);
});

test('sorted by a column the server sorts: asked sorted, the arrow painted', async () => {
  const { h, env } = harness((path) => path === '/tracks/count' ? { visible: 9000 } : rows(5000));
  await h.open(drill(), { key: 'title', asc: false });
  assert.deepEqual(env.calls[1][1], { genre: 'Chiptune', offset: 0, limit: 5000, fields: 'list', sort: 'title', order: 'desc' });
  assert.deepEqual([env.installed.sortBy, env.installed.sortOrder], ['title', 'desc']);
  assert.deepEqual([h.state().sortKey, h.state().sortAsc, env.painted], ['title', false, 1]);
});

test('Track and Location (B2): the server sorts a drill by them, a list or a windowed one', async () => {
  for (const [key, asc] of [['track_number', true], ['path', false]]) {
    const { h, env } = harness((path) => path === '/tracks/count' ? { visible: 120 } : rows(120));
    await h.open(drill(), { key, asc });
    assert.equal(env.calls[1][1].sort, key);                // (asked of the server)
    assert.equal(env.calls[1][1].order, asc ? 'asc' : 'desc');
    assert.equal(env.sorted, null);                         // (not sorted again in the browser)
    assert.equal(h.state().sortKey, key);
    const w = harness((path) => path === '/tracks/count' ? { visible: 7000 } : rows(5000));
    await w.h.open(drill(), { key, asc });
    assert.deepEqual([w.env.installed.sortBy, w.env.installed.sortOrder], [key, asc ? 'asc' : 'desc']);
    assert.deepEqual([w.h.state().sortKey, w.h.state().sortAsc, w.env.painted], [key, asc, 1]);
  }
  // a key no server list sorts by: in the browser for a list, the default order for a windowed one
  const { h, env } = harness((path) => path === '/tracks/count' ? { visible: 120 } : rows(120));
  await h.open(drill(), { key: 'bpm', asc: true });
  assert.deepEqual(env.sorted, { key: 'bpm', asc: true });
  assert.equal(env.calls[1][1].sort, undefined);
  const w = harness((path) => path === '/tracks/count' ? { visible: 7000 } : rows(5000));
  await w.h.open(drill(), { key: 'bpm', asc: true });
  assert.equal(w.env.installed.sortBy, null);
  assert.equal(w.h.state().sortKey, null);
  assert.equal(w.env.painted, 0);
});

test('a drill opens in the saved column sort (extra a); an explicit default order and a Back keep theirs', async () => {
  const api = (path) => path === '/tracks/count' ? { visible: 9000 } : rows(5000);
  // saved: Title A–Z (sb_sort_key / sb_sort_asc, as _saveSortState writes them)
  let t = harness(api, { sb_sort_key: 'title', sb_sort_asc: '1' });
  await t.h.open(drill(), null);
  assert.equal(t.env.calls[1][1].sort, 'title');
  assert.equal(t.env.calls[1][1].order, 'asc');
  assert.deepEqual([t.env.installed.sortBy, t.h.state().sortKey, t.env.painted], ['title', 'title', 1]);
  // saved: Location Z–A — a drill key too
  t = harness(api, { sb_sort_key: 'path', sb_sort_asc: '0' });
  await t.h.open(drill(), null);
  assert.deepEqual([t.env.calls[1][1].sort, t.env.calls[1][1].order], ['path', 'desc']);
  // nothing saved, or a key no drill sorts by: the server's default order
  for (const saved of [{}, { sb_sort_key: 'bpm', sb_sort_asc: '1' }]) {
    t = harness(api, saved);
    await t.h.open(drill(), null);
    assert.equal(t.env.calls[1][1].sort, undefined);
    assert.equal(t.h.state().sortKey, null);
  }
  // the order asked wins over the saved one
  const opened = [];
  t = harness(api, { sb_sort_key: 'title', sb_sort_asc: '1' });
  await t.h.open(drill((s) => opened.push(s)), { key: 'year', asc: false });
  assert.equal(t.env.calls[1][1].sort, 'year');
  // the default order asked explicitly (a reload / Back of a list shown in it) stays the default
  t = harness(api, { sb_sort_key: 'title', sb_sort_asc: '1' });
  await t.h.open(drill((s) => opened.push(s)), { key: null, asc: true });
  assert.equal(t.env.calls[1][1].sort, undefined);
  // a list opened in the default order reopens in it even after the saved sort changed
  t = harness(api, {});
  opened.length = 0;
  await t.h.open(drill((s) => opened.push(s)), null);
  t.env.reload.fn();
  assert.equal(opened.length, 1);
  assert.ok(opened[0] && opened[0].key === null, 'reload asks the default order explicitly');
  // and one opened in the saved order reopens in that order
  t = harness(api, { sb_sort_key: 'artist', sb_sort_asc: '0' });
  opened.length = 0;
  await t.h.open(drill((s) => opened.push(s)), null);
  t.env.reload.fn();
  assert.deepEqual(opened, [{ key: 'artist', asc: false }]);
});

test('its reload and its resort open it again — in the order it is in / the order asked', async () => {
  const opened = [];
  const { h, env } = harness((path) => path === '/tracks/count' ? { visible: 10 } : rows(10));
  await h.open(drill((s) => opened.push(s)), { key: 'year', asc: true });
  env.reload.fn();
  env.reload.resort({ key: 'title', asc: false });
  assert.deepEqual(opened, [{ key: 'year', asc: true }, { key: 'title', asc: false }]);
});

test('a newer view meanwhile, or a failed read: nothing is drawn', async () => {
  const { h, env } = harness((path) => path === '/tracks/count' ? { visible: 10 } : rows(10));
  assert.equal(await h.openStale(drill()), false);
  assert.equal(env.rendered, null);
  const f = harness((path) => (path === '/tracks/count' ? Promise.reject(new Error('HTTP 500')) : rows(10)));
  assert.equal(await f.h.open(drill(), null), false);
  assert.equal(f.env.rendered, null);
});

test('every exact drill view opens through it with its predicates', () => {
  const body = (name) => SRC.match(new RegExp(`async function ${name}\\([^)]*\\) \\{\\n([\\s\\S]*?)\\n\\}`))[1];
  const want = {
    showGenreTracks: /preds: \{ genre \}/,
    showYearTracks: /preds: \{ year_min: year, year_max: year \}/,
    showArtistTracks: /preds: \{ artist \}/,
    showAlbumArtistTracks: /preds: \{ album_artist: albumArtist \}/,
    _showChipTracks: /preds: \{ q: `chip:\$\{key\}` \}/,
    showUntaggedTracks: /preds: \{ \.\.\.\(scope \|\| \{\}\), untagged: field \}/,
    showFacetTracks: /preds: params/,
  };
  for (const [fn, re] of Object.entries(want)) {
    const b = body(fn);
    assert.match(b, /await _openExactDrill\(_gen, /, fn);
    assert.match(b, re, fn);
    if (fn !== 'showFacetTracks') assert.doesNotMatch(b, /search\/filter|_noteDrillCap|_DRILL_LIMIT/, fn);
  }
  // a party keeps the server's competition order, every entry page by page
  const party = body('showFacetTracks');
  assert.match(party, /if \(facet !== 'party'\) \{/);
  assert.match(party, /_restPages\(params, first, total \|\| 0, \(\) => _gen === _browseNavGen\)/);
  assert.match(party, /if \(tracks\.length >= _COMPOSER_MAX\) \{/);
});

test('a column click on a windowed drill sorts every drill column on the server (no toast for Track / Location)', () => {
  const click = fnSrc('_onSortHeaderClick');
  assert.match(click, /const serverKeys = currentTracks && currentTracks\._drillKey \? DRILL_SORT_KEYS : WINDOWED_SORT_KEYS;/);
  assert.match(click, /&& \(!serverKeys\.has\(key\) \|\| inFolder\)\) \{/);
  const keys = new Function(`${region('exact-drill')}\nreturn DRILL_SORT_KEYS;`)();
  for (const k of ['title', 'artist', 'album_artist', 'album', 'year', 'duration', 'format', 'track_number', 'path']) {
    assert.ok(keys.has(k), k);
  }
  // every sortable header of the track table is a drill key
  for (const m of SRC.matchAll(/data-sort="([a-z_]+)"/g)) assert.ok(keys.has(m[1]), m[1]);
  // (search and All Tracks keep the indexed keys only)
  assert.match(SRC, /const WINDOWED_SORT_KEYS = new Set\(\[\n  'title', 'artist', 'album_artist', 'album',\n  'year', 'duration', 'format',\n\]\);/);
  assert.deepEqual(drillPageParams({ genre: 'Rock' }, 0, 5000, { key: 'path', asc: true }),
                   { genre: 'Rock', offset: 0, limit: 5000, fields: 'list', sort: 'path', order: 'asc' });
});

test('a column click keeps an exact drill the view (its reload / Back in the new order)', () => {
  const click = fnSrc('_onSortHeaderClick');
  assert.match(click, /const reload = _viewReload && _viewReload\.resort \? _viewReload : null;/);
  assert.match(click, /_setViewReload\(reload\.key, \(\) => reload\.resort\(sort\), \{ resort: reload\.resort \}\);/);
  assert.equal((click.match(/keepDrill\(\);/g) || []).length, 2, 'windowed and in-memory sorts');
  assert.match(click, /if \(drillKey\) currentTracks\._drillKey = drillKey;/);
  // the windowed store's chunks read the filter it was made with
  const store = fnSrc('_newAllTracksStore');
  assert.match(store, /const filter = _windowedFilter \? \{ \.\.\._windowedFilter \} : null;/);
  assert.match(store, /if \(filter\) Object\.assign\(params, filter\);/);
  assert.doesNotMatch(store, /Object\.assign\(params, _windowedFilter\)/);
});

test('a composer page reads every tune in the platform order, page by page', async () => {
  const pages = [];
  const make = (total, liveUntil = Infinity) => new Function('API', `
    const _DRILL_LIMIT = 2000;
    ${SRC.match(/function _composerPage\([^)]*\) \{[\s\S]*?\n\}/)[0]}
    ${SRC.match(/const _COMPOSER_MAX = \d+;/)[0]}
    ${fnSrc('_restPages')}
    ${fnSrc('_composerRest')}
    return _composerRest;
  `)((path, q) => {
    pages.push([path, q.offset, q.order, q.fields]);
    const n = Math.max(0, Math.min(q.limit, total - q.offset));
    return Promise.resolve(Array.from({ length: n }, (_, i) => ({ id: q.offset + i })));
  });
  const first = Array.from({ length: 2000 }, (_, i) => ({ id: i }));
  // count says 4,500: pages at 2,000 and 4,000 read at once; every row once, in order
  let all = await make(4500)('Hubbard', first, 4500);
  assert.equal(all.length, 4500);
  assert.ok(all.every((r, i) => r.id === i));
  assert.deepEqual(pages, [['/search/filter', 2000, 'platform', 'list'], ['/search/filter', 4000, 'platform', 'list']]);
  // the count behind (6,100 tunes, count 4,000): on while a page comes back full
  pages.length = 0;
  all = await make(6100)('Hubbard', first, 4000);
  assert.equal(all.length, 6100);
  assert.ok(all.every((r, i) => r.id === i));
  // another view opened: no more pages
  pages.length = 0;
  all = await make(9000)('Hubbard', first, 2000, () => false);
  assert.deepEqual(pages, []);
  // a first page short of a full one: nothing more to read
  pages.length = 0;
  assert.equal((await make(10)('X', first.slice(0, 10), 10)).length, 10);
  assert.deepEqual(pages, []);
  assert.match(fnSrc('showComposer'), /_composerRest\(name, first, page\.count \|\| 0, \(\) => _gen === _browseNavGen, sq\)/);
  // (UX8 R4) the View's scope: every page asks with it
  pages.length = 0;
  const seen = [];
  const scoped = new Function('API', `
    const _DRILL_LIMIT = 2000;
    ${SRC.match(/function _composerPage\([^)]*\) \{[\s\S]*?\n\}/)[0]}
    ${SRC.match(/const _COMPOSER_MAX = \d+;/)[0]}
    ${fnSrc('_restPages')}
    ${fnSrc('_composerRest')}
    return { rest: _composerRest, page: _composerPage };
  `)((path, q) => {
    seen.push(q.q);
    const n = Math.max(0, Math.min(q.limit, 4500 - q.offset));
    return Promise.resolve(Array.from({ length: n }, (_, i) => ({ id: q.offset + i })));
  });
  assert.equal(scoped.page('Hubbard', 0, 'source:local,share').q, 'source:local,share');
  assert.equal('q' in scoped.page('Hubbard', 0), false);
  all = await scoped.rest('Hubbard', first, 4500, () => true, 'source:collection');
  assert.equal(all.length, 4500);
  assert.deepEqual(seen, ['source:collection', 'source:collection']);
});

// UX8 R4 (lead decision): a list opened from a scoped list follows the View —
// the drill's predicates AND the scope's ``q``; All: unchanged; a chip's drill
// (the chips' list is not the View's) stays unscoped.
test('a drill follows the View: My music / Online add the scope q, All and a chip do not', async () => {
  const api = (path, q) => (path === '/tracks/count' ? { count: 3, visible: 3 } : rows(3));
  for (const [scope, want] of [['mine', 'source:local,share'], ['online', 'source:collection']]) {
    const { h, env } = harness(api, {}, scope);
    assert.equal(await h.open(drill()), true);
    for (const [, q] of env.calls) {
      assert.equal(q.genre, 'Chiptune');
      assert.equal(q.q, want, `${scope}: ${JSON.stringify(q)}`);
    }
    assert.equal(env.reload.key, `genre\0Chiptune\0@${scope}`);
    assert.equal(env.reload.scoped, true);
    assert.equal(env.scoped.length, 1);
  }
  // All: exactly the old requests
  const all = harness(api, {}, 'all');
  await all.h.open(drill());
  for (const [, q] of all.env.calls) assert.equal('q' in q, false);
  assert.equal(all.env.reload.key, 'genre\0Chiptune');
  // a chip: its own q only, not scoped, no re-entry on a View change
  const chip = harness(api, {}, 'mine');
  await chip.h.open({ key: 'chip\0sid', preds: { q: 'chip:sid' }, label: 'Chip: SID', again: () => {}, unscoped: true });
  for (const [, q] of chip.env.calls) assert.equal(q.q, 'chip:sid');
  assert.equal(chip.env.reload.scoped, false);
  assert.equal(chip.env.scoped.length, 0);
  // opened from a track the View may leave out (_drillIn 'all'): whole, kept whole, no re-entry
  const fromRow = harness(api, {}, 'mine');
  let reopened = null;
  await fromRow.h.inScope('all', () => fromRow.h.open(drill((s) => { reopened = s; })));
  for (const [, q] of fromRow.env.calls) assert.equal('q' in q, false);
  assert.equal(fromRow.env.reload.scoped, false);
  assert.equal(fromRow.env.scoped.length, 0);
  // a newer view while the scope was read: nothing asked, nothing drawn
  const stale = harness(api, {}, 'mine');
  assert.equal(await stale.h.openStale(drill()), false);
  assert.deepEqual(stale.env.calls, []);
});
