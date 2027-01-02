// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Back keeps your place (library.js region ``[return-point:begin]``, run as is
// with the page stubbed): a return point records the list's scroll offset, the
// album grid's, the group filter's text and — a track list — the selection and
// keyboard row; its Back opens the view again (renderGroupList keeps the
// filter text: ``_restoring``) and puts the scroll and the rows back once the
// view is drawn — not when another view took over meanwhile.  A search's
// results open again as they are (``_reshowSearch``), its own Back unchanged.
// Source checks: renderGroupList renders the filtered rows at once and leaves
// the focus alone on a Back; every group row's drill gets a return-point Back;
// the album grid choice is kept.
// Run: node --test tests/js/return_point.test.mjs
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

function harness() {
  const el = (o) => ({ scrollTop: 0, hidden: false, ...o });
  const env = {
    wrap: el({ id: 'track-list-wrap', maxTop: 1e9 }),
    grid: el({ id: 'album-grid', hidden: true }),
    bar: el({ hidden: true }), input: { value: '' },
    frames: [], calls: [], loading: false, active: null, listeners: {}, hdr: { hidden: false },
  };
  // scrollTop setters clamp like a browser (maxTop: the list's height so far)
  for (const k of ['wrap', 'grid']) {
    let v = 0;
    Object.defineProperty(env[k], 'scrollTop', { get: () => v, set: (x) => { v = Math.max(0, Math.min(x, env[k].maxTop ?? 1e9)); } });
  }
  const api = new Function('env', `
    const document = {
      getElementById: (id) => (id === 'track-list-wrap' ? env.wrap : null),
      querySelector: () => env.active,
      addEventListener: (t, fn) => { (env.listeners[t] ||= new Set()).add(fn); },
      removeEventListener: (t, fn) => { env.listeners[t]?.delete(fn); },
    };
    const requestAnimationFrame = (fn) => env.frames.push(fn);
    const _albumGridEl = env.grid, groupFilterBar = env.bar, groupFilterInput = env.input;
    const browseHdr = env.hdr, browseBack = { hidden: false };
    let _browseNavGen = 0, _viewReload = null, _searchCtx = null, _preSearch = null, currentTracks = [];
    let _currentBrowsePath = null, _currentBrowseRecursive = false, _currentFolderOpts = null, _viewIsAllTracks = false;
    let _selected = new Set(), _focusedIdx = -1, _lastClickIdx = -1;
    const _trackVL = { get active() { return env.trackList; } };
    const _currentListPlace = () => ({ sel: [..._selected].map((i) => [i, currentTracks[i].id]),
      focus: _focusedIdx >= 0 ? [_focusedIdx, currentTracks[_focusedIdx].id] : null, last: null, first: null, vis: [] });
    const _idIndex = (list) => new Map(list.filter(Boolean).map((t, i) => [t.id, i]));
    const _peekTrack = (list, i) => list[i];
    const _viewLoading = () => env.loading;
    const _refreshSelectionClasses = () => env.calls.push('selection');
    const _updateSelectionBar = () => {}, _paintKbFocus = () => env.calls.push('kbfocus');
    const _snapshotCurrentView = () => () => env.calls.push('snapshot');
    const _reshowSearch = (ctx, list, pre) => env.calls.push(['reshow', ctx, list, pre]);
    const showFolder = (p) => env.calls.push(['folder', p]);
    const showAll = () => env.calls.push('all');
    ${region('return-point')}
    return {
      _viewReturnPoint, _putBack,
      get restoring() { return _restoring; },
      set(o) {
        if ('reload' in o) _viewReload = o.reload;
        if ('search' in o) _searchCtx = o.search;
        if ('pre' in o) _preSearch = o.pre;
        if ('tracks' in o) currentTracks = o.tracks;
        if ('selected' in o) _selected = new Set(o.selected);
        if ('focus' in o) _focusedIdx = o.focus;
        if ('folder' in o) _currentBrowsePath = o.folder;
      },
      bump() { return ++_browseNavGen; },
      get gen() { return _browseNavGen; },
      get selected() { return [..._selected]; },
      get focus() { return _focusedIdx; },
    };
  `)(env);
  const flush = () => { for (let i = 0; i < 200 && env.frames.length; i++) env.frames.shift()(); };
  return { api, env, flush };
}

test('a group list\'s return point: its reload, scroll offset and filter text', () => {
  const { api, env } = harness();
  const open = () => {};
  api.set({ reload: { key: 'artists', fn: open } });
  env.wrap.scrollTop = 3000;
  env.bar.hidden = false; env.input.value = 'beat';
  const rp = api._viewReturnPoint();
  assert.equal(rp.open, open);
  assert.equal(rp.key, 'artists');
  assert.equal(rp.top, 3000);
  assert.equal(rp.filterQ, 'beat');
  assert.equal(rp.gridTop, 0);
  assert.equal(rp.place, null);
  // the album grid on screen: its own offset
  env.grid.hidden = false; env.grid.scrollTop = 2500;
  assert.equal(api._viewReturnPoint().gridTop, 2500);
});

test('Back: the view opens with its filter kept (_restoring), then its scroll and grid offsets come back', async () => {
  const { api, env, flush } = harness();
  let seen = null;
  const open = async () => {
    api.bump();                                       // (a view entry: the token first)
    await null;                                       // (its data read)
    seen = api.restoring;                             // what renderGroupList reads then
    api.set({ reload: { key: 'albums\0\0', fn: open } });
    env.grid.hidden = false;
  };
  api.set({ reload: { key: 'albums\0\0', fn: open } });
  env.bar.hidden = false; env.input.value = 'mix';
  env.grid.hidden = false; env.grid.scrollTop = 2500; env.wrap.scrollTop = 0;
  const rp = api._viewReturnPoint();
  env.grid.scrollTop = 0; env.input.value = '';
  env.loading = true;
  await api._putBack(rp);
  assert.equal(seen.rp, rp);
  assert.equal(seen.gen, api.gen);
  assert.equal(api.restoring, null);                  // (consumed)
  env.grid.maxTop = 1800;                             // the grid not tall enough yet…
  env.frames.shift()?.();
  env.loading = false;
  for (let i = 0; i < 3; i++) env.frames.shift()?.();
  assert.equal(env.grid.scrollTop, 1800);
  env.grid.maxTop = 1e9;                              // …a frame later it is
  flush();
  assert.equal(env.grid.scrollTop, 2500);
});

test('Back to a list another view replaced meanwhile: nothing is scrolled', async () => {
  const { api, env, flush } = harness();
  const open = async () => { api.bump(); await null; api.set({ reload: { key: 'genre\0Other', fn: () => {} } }); };
  api.set({ reload: { key: 'genres', fn: open } });
  env.wrap.scrollTop = 900;
  const rp = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  await api._putBack(rp);
  flush();
  assert.equal(env.wrap.scrollTop, 0);
  // …and a still() that says no (a search opened) stops it too
  const open2 = async () => { api.bump(); await null; api.set({ reload: { key: 'genres', fn: open2 } }); };
  api.set({ reload: { key: 'genres', fn: open2 } });
  env.wrap.scrollTop = 900;
  const rp2 = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  await api._putBack(rp2, () => false);
  flush();
  assert.equal(env.wrap.scrollTop, 0);
});

test('a track list: the selection and the keyboard row come back by track id', async () => {
  const { api, env, flush } = harness();
  env.trackList = true;
  const tracks = ['a', 'b', 'c', 'd', 'e'].map((id) => ({ id }));
  const open = async () => { api.bump(); await null; api.set({ reload: { key: 'genre\0Rock', fn: open }, tracks: [tracks[4], ...tracks.slice(0, 4)], selected: [], focus: -1 }); };
  api.set({ reload: { key: 'genre\0Rock', fn: open }, tracks, selected: [1, 3], focus: 2 });
  const rp = api._viewReturnPoint();
  assert.equal(rp.place.n, 5);
  await api._putBack(rp);
  flush();
  // (the list came back one row down: b, d selected at 2, 4; c focused at 3)
  assert.deepEqual(api.selected.sort(), [2, 4]);
  assert.equal(api.focus, 3);
  assert.ok(env.calls.includes('selection') && env.calls.includes('kbfocus'));
});

test('a search\'s return point opens its results again as they are, with the view it came from', () => {
  const { api, env } = harness();
  const ctx = { q: 'comp', total: 27 };
  const store = { _isWindowedStore: true, _search: ctx, length: 27 };
  const pre = { open: () => {}, top: 10 };
  api.set({ reload: { key: 'search\0comp', fn: () => {} }, search: ctx, tracks: store, pre });
  const rp = api._viewReturnPoint();
  assert.equal(rp.key, null);
  rp.open();
  const call = env.calls.find((c) => Array.isArray(c) && c[0] === 'reshow');
  assert.deepEqual(call.slice(1), [ctx, store, pre]);
});

test('a folder, then nothing known', () => {
  const { api, env } = harness();
  api.set({ folder: '/m/x' });
  api._viewReturnPoint().open();
  assert.deepEqual(env.calls.at(-1), ['folder', '/m/x']);
  api.set({ folder: null, tracks: { _isWindowedStore: true, length: 3 } });
  assert.equal(api._viewReturnPoint(), null);
});

test('renderGroupList puts the filter back at once on a Back, and leaves the keyboard where it is', () => {
  const r = SRC.match(/function renderGroupList\([^)]*\) \{[\s\S]*?\n\}/)[0];
  assert.match(r, /const back = \(_restoring && _restoring\.gen === _browseNavGen\) \? _restoring\.rp : null;/);
  assert.match(r, /groupFilterInput\.value = backQ;/);
  assert.match(r, /if \(!_reloadingView && !back\) setTimeout\(/);
  assert.match(r, /if \(_typingElsewhere\(groupFilterInput\)\) return;/);
  assert.match(r, /const shown = _groupFilterQ \? _filterGroupItems\(items, _groupFilterQ, nameKey\) : items;/);
  assert.match(r, /_renderAlbumGrid\(shown, /);
  assert.match(r, /_renderGroupRows\(shown, /);
});

test('every group list\'s drill gets a Back to the list as it was', () => {
  for (const [fn, n] of [['showArtists', 1], ['showAlbumArtists', 1], ['showAlbums', 1], ['showNameAlbums', 1],
                         ['showGenres', 1], ['showYears', 1], ['showFacet', 1]]) {
    const b = SRC.match(new RegExp(`async function ${fn}\\([^)]*\\) \\{\\n([\\s\\S]*?)\\n\\}`))[1];
    assert.equal((b.match(/_backHere\(\)/g) || []).length, n, fn);
  }
  // the Album link, "Go to artist / album", the leave-search path
  assert.match(SRC, /_openAlbumOf\(t, _backHere\(\)\);/);
  assert.match(SRC, /const back = _backHere\(\) \|\| _snapshotCurrentView\(\);/);
  const leave = SRC.slice(SRC.indexOf('async function leaveSearch('), SRC.indexOf('// Open the full results of a search'));
  assert.match(leave, /await _putBack\(back, \(\) => !_searchCtx\)/);
});

test('the album grid choice is kept (sb_grid_view), hiding its key does not reset it', () => {
  // (UX8 D23: the grid unless this browser saved the list — "0")
  assert.match(SRC, /let _gridView = \(\(\) => \{ try \{ return localStorage\.getItem\('sb_grid_view'\) !== '0'; \} catch \(_\) \{ return true; \}/);
  const hide = SRC.match(/function _hideGridToggle\(\) \{[\s\S]*?\n\}/)[0];
  assert.doesNotMatch(hide, /_gridView = false/);
  assert.match(SRC, /localStorage\.setItem\(_GRID_KEY, _gridView \? '1' : '0'\)/);
});

test('the user scrolling or clicking while the list comes back has the last word', async () => {
  const { api, env, flush } = harness();
  const open = async () => { api.bump(); await null; api.set({ reload: { key: 'genres', fn: open } }); };
  api.set({ reload: { key: 'genres', fn: open } });
  env.wrap.scrollTop = 900;
  const rp = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  env.loading = true;
  await api._putBack(rp);
  env.frames.shift()();
  for (const fn of env.listeners.wheel) fn();         // (a wheel turn)
  env.loading = false;
  flush();
  assert.equal(env.wrap.scrollTop, 0);
  assert.equal([...Object.values(env.listeners)].reduce((n, s) => n + s.size, 0), 0, 'listeners removed');
  // …and without one, the listeners go once the scroll is back
  const open2 = async () => { api.bump(); await null; api.set({ reload: { key: 'genres', fn: open2 } }); };
  api.set({ reload: { key: 'genres', fn: open2 } });
  env.wrap.scrollTop = 700;
  const rp2 = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  await api._putBack(rp2);
  flush();
  assert.equal(env.wrap.scrollTop, 700);
  assert.equal([...Object.values(env.listeners)].reduce((n, s) => n + s.size, 0), 0);
});

test('a sidebar view (opened by its entry\'s click) gets its place back once it has drawn', async () => {
  const { api, env, flush } = harness();
  env.trackList = true;
  const tracks = ['a', 'b', 'c'].map((id) => ({ id }));
  // the entry's click: a view entry that draws a frame later (no promise)
  env.active = { click: () => { api.bump(); env.loading = true; env.frames.push(() => { api.bump(); env.loading = false; api.set({ tracks, selected: [], focus: -1 }); }); } };
  env.hdr.hidden = true;                              // (a root view: no Back of its own)
  api.set({ reload: null, tracks, selected: [2], focus: 2 });
  env.wrap.scrollTop = 1200;
  const rp = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  assert.ok(!env.calls.includes('snapshot'));
  const back = api._putBack(rp);
  env.frames.shift()();                               // (the view draws)
  env.frames.shift()();                               // (_clickAndDraw sees it)
  await back;
  flush();
  assert.equal(env.wrap.scrollTop, 1200);
  assert.deepEqual(api.selected, [2]);
});

test('a view that fails to open: nothing thrown, nothing restored', async () => {
  const { api, env, flush } = harness();
  api.set({ reload: { key: 'genres', fn: async () => { api.bump(); throw new Error('HTTP 500'); } } });
  env.wrap.scrollTop = 500;
  const rp = api._viewReturnPoint();
  env.wrap.scrollTop = 0;
  await api._putBack(rp);
  flush();
  assert.equal(env.wrap.scrollTop, 0);
});
