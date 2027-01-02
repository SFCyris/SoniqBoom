// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// R1 U3 (desktop) — removing tracks from a playlist: no confirm, at once, with
// an Undo that puts them back where they were (next to their old neighbours,
// in the playlist as the server has it then, saved with the reorder PUT).
// Removals and Undos reach the server one at a time, in order: a fast double
// remove followed by an Undo while both DELETEs are still on their way ends
// with the playlist as it was — not with the late DELETEs taking the restored
// tracks out again.  The REAL region of playlist.js runs against a fake server
// whose requests land after a delay (DELETE slow, GET / PUT fast).
// SB_PLAYLIST_JS: point at another copy (mutation-testing this test).
// Run: node --test tests/js/playlist_remove_undo.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const SRC = readFileSync(process.env.SB_PLAYLIST_JS || resolve(FE, 'js/playlist.js'), 'utf8');
const { takeOut, placeBack } = await import(resolve(FE, 'js/playlist/listkit.js'));
const { entryKey, remapSelection, remapIndex } = await import(resolve(FE, 'js/playlist/edit_view.js'));

const cut = (from, to) => {
  const a = SRC.indexOf(from), b = SRC.indexOf(to, a);
  assert.ok(a > 0 && b > a, `${from} not found in playlist.js`);
  return SRC.slice(a, b);
};
const REGION = cut('// ── Remove tracks, with Undo', 'function _updateSidebarActive() {');
const PL_ENTRY = cut('function _plEntry(t) {', '\n}\n') + '\n}\n';

const T = (id, extra = {}) => ({ id, title: id.toUpperCase(), ...extra });

// A playlist server: requests land (are applied) after their delay.
function server(entries, { slowDelete = 30, fail = false } = {}) {
  const srv = { ids: entries.slice(), log: [] };
  const key = (e) => (typeof e === 'string' ? e : `${e.id}#${e.subsong}`);
  const track = (e) => (typeof e === 'string' ? T(e) : T(e.id, { subsong: e.subsong }));
  srv.api = (path, opts = {}) => new Promise((res, rej) => {
    const m = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    setTimeout(() => {
      srv.log.push(m);
      if (fail && m === 'DELETE') { rej(new Error('API 500')); return; }
      if (m === 'DELETE') {
        const drop = new Set(body.track_ids.map(key));
        srv.ids = srv.ids.filter((e) => !drop.has(key(e)));
        res({});
      } else if (m === 'PUT') { srv.ids = body.track_ids.slice(); res({}); }
      else res({ tracks: srv.ids.map(track) });
    }, m === 'DELETE' ? slowDelete : 1);
  });
  srv.keys = () => srv.ids.map(key);
  return srv;
}

function load(srv, tracks, { activeId = 'p1' } = {}) {
  const toasts = [], errors = [];
  let renders = 0, refreshes = 0;
  const Toast = {
    action(msg, label, fn, ms) { const t = { msg, label, ms, isConnected: true, press() { t.isConnected = false; fn(); } }; toasts.push(t); return t; },
    dismiss(t) { t.isConnected = false; },
    error: (m) => errors.push(m),
  };
  const api = new Function('Toast', '_api', 'refresh', '_renderTracks', '_updateSelBar', 'plActiveCt',
    'takeOut', 'placeBack', 'entryKey', 'remapSelection', 'remapIndex', 'console', 'tracks0', 'activeId0', `
    let _activeId = activeId0, _activeRO = false, _activeSmart = false;
    let _activeTracks = tracks0, _selectedIdxs = new Set(), _anchorIdx = null;
    function _clearSelection() { _selectedIdxs.clear(); _anchorIdx = null; }
    ${PL_ENTRY}
    ${REGION}
    return {
      removeTrack: (t) => _removeTrack(_activeId, t),
      select: (idxs) => { _selectedIdxs = new Set(idxs); },
      removeSelected: () => _removeSelected(),
      get tracks() { return _activeTracks; },
      get ids() { return _activeTracks.map(entryKey); },
      close() { _activeId = null; },
    };`)(Toast, srv.api, () => { refreshes++; }, () => { renders++; }, () => {}, { textContent: '' },
    takeOut, placeBack, entryKey, remapSelection, remapIndex, { warn() {} }, tracks, activeId);
  return { api, toasts, errors, renders: () => renders, refreshes: () => refreshes };
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const LIST = ['a', 'b', 'c', 'd', 'e'];

test('×: the row goes at once (no confirm), the server is told, Undo puts it back at its place', async () => {
  const srv = server(LIST);
  const p = load(srv, LIST.map((id) => T(id)));
  const done = p.api.removeTrack(p.api.tracks[2]);
  assert.deepEqual(p.api.ids, ['a', 'b', 'd', 'e'], 'optimistic');
  assert.equal(p.toasts.length, 1);
  assert.deepEqual([p.toasts[0].msg, p.toasts[0].label], ['Removed "C"', 'Undo']);
  await done;
  assert.deepEqual(srv.keys(), ['a', 'b', 'd', 'e']);
  p.toasts[0].press();
  await wait(40);
  assert.deepEqual(srv.keys(), LIST, 'saved back in its place');
  assert.deepEqual(p.api.ids, LIST, 'and shown there');
  assert.deepEqual(srv.log, ['DELETE', 'GET', 'PUT']);
});

test('a fast double remove, then Undo while both DELETEs are on their way: the playlist ends as it was', async () => {
  const srv = server(LIST, { slowDelete: 30 });
  const p = load(srv, LIST.map((id) => T(id)));
  p.api.removeTrack(p.api.tracks[1]);           // b
  p.api.removeTrack(p.api.tracks[2]);           // d (now at 2)
  assert.deepEqual(p.api.ids, ['a', 'c', 'e']);
  assert.equal(p.toasts.at(-1).msg, 'Removed 2 tracks', 'the second removal joined the offer');
  p.toasts.at(-1).press();                      // before either DELETE landed
  await wait(120);
  assert.deepEqual(srv.log, ['DELETE', 'DELETE', 'GET', 'PUT'], 'one at a time, in order');
  assert.deepEqual(srv.keys(), LIST);
  assert.deepEqual(p.api.ids, LIST);
});

test('Undo keeps an edit made since (the server list is the base) and works with the playlist closed', async () => {
  const srv = server(LIST);
  const p = load(srv, LIST.map((id) => T(id)));
  await p.api.removeTrack(p.api.tracks[3]);     // d
  srv.ids = ['e', 'a', 'b', 'c', 'x'];          // reordered + added elsewhere
  p.api.close();
  p.toasts[0].press();
  await wait(20);
  assert.deepEqual(srv.keys(), ['e', 'a', 'b', 'c', 'd', 'x'], 'after c, its old neighbour');
});

test('selection remove: no confirm, every copy of the entry goes and comes back; tunes are their own entries', async () => {
  const ids = ['a', { id: 's', subsong: 2 }, 'b', 'a', { id: 's', subsong: 4 }];
  const srv = server(ids);
  const p = load(srv, [T('a'), T('s', { subsong: 2 }), T('b'), T('a'), T('s', { subsong: 4 })]);
  p.api.select([0, 1]);                          // a (twice in the list) + tune 2 of s
  await p.api.removeSelected();
  assert.deepEqual(p.api.ids, ['b', 's#4']);
  assert.deepEqual(srv.keys(), ['b', 's#4']);
  assert.equal(p.toasts[0].msg, 'Removed 3 tracks');
  p.toasts[0].press();
  await wait(20);
  assert.deepEqual(srv.keys(), ['a', 's#2', 'b', 'a', 's#4']);
});

test('Undo pressed before a DELETE that then fails: no second copy is saved', async () => {
  const srv = server(LIST, { fail: true, slowDelete: 20 });
  const p = load(srv, LIST.map((id) => T(id)));
  const done = p.api.removeTrack(p.api.tracks[1]);
  p.toasts[0].press();                          // while the DELETE is on its way
  await done;
  await wait(40);
  assert.deepEqual(srv.keys(), LIST, 'b once, in its place');
  assert.deepEqual(p.api.ids, LIST);
});

test('a fast double remove re-reads the playlist once, after the last DELETE', async () => {
  const srv = server(LIST, { slowDelete: 10 });
  const p = load(srv, LIST.map((id) => T(id)));
  const a = p.api.removeTrack(p.api.tracks[0]);
  const b = p.api.removeTrack(p.api.tracks[0]);
  await Promise.all([a, b]);
  assert.equal(p.refreshes(), 1);
  assert.deepEqual(srv.keys(), ['c', 'd', 'e']);
});

test('a failed remove: rows restored, the offer withdrawn, an error shown', async () => {
  const srv = server(LIST, { fail: true, slowDelete: 1 });
  const p = load(srv, LIST.map((id) => T(id)));
  await p.api.removeTrack(p.api.tracks[0]);
  assert.deepEqual(p.api.ids, LIST);
  assert.equal(p.toasts[0].isConnected, false);
  assert.equal(p.errors.length, 1);
});

test('source: no confirm left on the track removals; Delete playlist keeps its confirm', () => {
  assert.doesNotMatch(REGION, /__sbConfirm/);
  assert.match(SRC, /label: 'Delete playlist…'[\s\S]{0,200}__sbConfirm\(/);
});
