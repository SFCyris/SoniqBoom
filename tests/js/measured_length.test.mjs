// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A render-only tune (an AdLib one is stored at 3:00) whose real length became
// known: the player's queue entries, the open Track Info and the open playlist
// take it, an overtaken re-read never puts the placeholder back.
// Runs the REAL functions of player.js / trackinfo.js / app.js / playlist.js.
// Run: node --test tests/js/measured_length.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { isRenderOnlyDuration } from '../../soniqboom/frontend/js/utils.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const read = (f) => readFileSync(resolve(HERE, '../../soniqboom/frontend/js', f), 'utf8');
const cut = (src, re, what) => { const m = src.match(re); assert.ok(m, `${what} not found`); return m[0]; };
const rol = (id, extra = {}) => ({ id, format: 'AdLib ROL', duration: 180, ...extra });

function player(queue, track = null) {
  const src = cut(read('player.js'), /\n  function takeMeasuredLengths\([\s\S]*?\n  \}\n/, 'takeMeasuredLengths');
  const ev = [];
  const take = new Function('queue', '_track', 'isRenderOnlyDuration', 'emit', '_saveQueueSoon', 'queueIdx',
    `${src}; return takeMeasuredLengths;`)(queue, track, isRenderOnlyDuration,
    (n) => ev.push(n), () => ev.push('save'), 0);
  return { take, ev };
}

test('every queue entry of the tune takes the measured length, the queue is repainted and saved', () => {
  const q = [rol('a'), rol('b'), rol('a')];
  const p = player(q, q[0]);
  assert.equal(p.take({ a: 80.26 }), true);
  assert.deepEqual(q.map((t) => t.duration), [80.26, 180, 80.26]);
  assert.deepEqual(p.ev, ['queuechange', 'save']);
});

test('the same length again, a failed probe, another format or a picked tune changes nothing', () => {
  const q = [rol('a', { duration: 80.26 }), rol('b', { subsong: 0 }), { id: 'f', format: 'FLAC', duration: 200 }, rol('z')];
  const p = player(q);
  assert.equal(p.take({ a: 80.3, b: 12, f: 50, z: 0 }), false);
  assert.deepEqual(q.map((t) => t.duration), [80.26, 180, 200, 180]);
  assert.deepEqual(p.ev, []);
});

test('Track Info on the queue’s own track object shows a length the queue took first', () => {
  const src = read('trackinfo.js');
  const fn = (n) => cut(src, new RegExp(`\\nfunction ${n}\\([\\s\\S]*?\\n\\}\\n`), n);
  const listen = cut(src, /document\.addEventListener\('soniqboom:durations-probed'[\s\S]*?\n\}\);/, 'listener');
  const row = rol('a');
  const h = {};
  const rendered = [];
  new Function('document', '_queue', 'rendered', `
    let _idx = 0, _shown = { ..._queue[0] };
    function isOpen() { return true; }
    function _render(t) { _shown = { ...t }; rendered.push(t.duration); }
    ${fn('_keptFields')}${fn('_panelBase')}${fn('_applyFields')}${listen}`)(
    { addEventListener: (n, cb) => { h[n] = cb; }, getElementById: () => null }, [row], rendered);
  row.duration = 80.26;                                  // the player's listener ran first
  h['soniqboom:durations-probed']({ detail: { durations: { a: 80.26 } } });
  h['soniqboom:durations-probed']({ detail: { durations: { a: 80.26 } } });
  assert.deepEqual(rendered, [80.26]);
});

test('an overtaken re-read of a track is dropped', async () => {
  const src = cut(read('app.js'), /const _refreshAsks[\s\S]*?\nasync function _refreshTrack\([\s\S]*?\n\}\n/, '_refreshTrack');
  const answers = [];
  const patched = [];
  const refresh = new Function('fetch', 'Player', 'Library', 'document', 'CustomEvent', `
    const playerTitle = {}, _ric = () => {}, _barTitle = () => '', multiSidTrack = () => false;
    ${src}; return _refreshTrack;`)(
    () => new Promise((r) => answers.push((d) => r({ ok: true, json: async () => [{ id: 'a', duration: d }] }))),
    { patchTrackFields: (id, f) => { patched.push(f.duration); return f; }, currentTrack: null },
    { patchTrack() {} }, { dispatchEvent() {} }, class { constructor(n, o) { Object.assign(this, o); } });
  const one = refresh('a'), two = refresh('a');
  answers[1](80.26); await two;
  answers[0](180); await one;
  assert.deepEqual(patched, [80.26]);
});

test('the open playlist’s rows take it; a picked tune keeps its own', () => {
  const src = cut(read('playlist.js'), /\nfunction _takeLengths\([\s\S]*?\n\}\n/, '_takeLengths');
  const rows = [rol('a'), rol('a', { subsong: 1, duration: 9 }), rol('b')];
  const cell = { textContent: '3:00' };
  const take = new Function('_activeTracks', '_plVL', 'fmtDur', `${src}; return _takeLengths;`)(
    rows, { rowFor: (i) => (i === 0 ? { querySelector: () => cell } : null) }, (s) => `${s}s`);
  take({ a: 80.26 });
  assert.deepEqual(rows.map((t) => t.duration), [80.26, 9, 180]);
  assert.equal(cell.textContent, '80.26s');
});

test('the player announces what it measured; the queue panel listens for a re-read track', () => {
  const p = read('player.js');
  // (whether it differs is asked before the library's row — maybe the same
  // object — takes it)
  assert.match(p, /const off = bare && isRenderOnlyDuration\(_track\)[\s\S]{0,200}emit\('durationknown'[\s\S]{0,400}if \(off\)[\s\S]{0,120}soniqboom:durations-probed/);
  for (const ev of ['track-refreshed', 'durations-probed']) {
    assert.ok(read('queue.js').includes(`addEventListener('soniqboom:${ev}', () => refresh())`));
    assert.ok(read('mobile/views/queue.js').includes(`addEventListener('soniqboom:${ev}'`));
  }
});

test('an entry behind a picked tune of the same file counts as changed too', () => {
  const src = cut(read('player.js'), /\n  function patchTrackFields\([\s\S]*?\n  \}\n/, 'patchTrackFields');
  const q = [rol('a', { subsong: 2, duration: 9 }), rol('a')];
  const patch = new Function('queue', '_track', '_TUNE_KEYS', 'navigator',
    `${src}; return patchTrackFields;`)(q, q[0], ['subsong'], {});
  assert.deepEqual(patch('a', { duration: 80.26 }), { duration: 80.26 });
  assert.deepEqual(q.map((t) => t.duration), [9, 80.26]);
  assert.deepEqual(patch('a', { duration: 80.26 }), {});
});

test('a library row scrolled away takes the length in its loaded copy', () => {
  const src = cut(read('library.js'), /\nfunction patchTrackDuration\([\s\S]*?\n\}\n/, 'patchTrackDuration');
  const run = (list) => new Function('currentTracks', 'tbody', 'isRenderOnlyDuration', '_liveWriteToRows',
    '_recordLive', 'window', '_MAX_PATCH_SEC', `${src}; return patchTrackDuration;`)(
    list, { querySelector: () => null }, isRenderOnlyDuration, () => {}, () => {}, {}, 43200)('a', 80.26);
  const plain = [rol('b'), rol('a')];
  run(plain);
  assert.deepEqual(plain.map((t) => t.duration), [180, 80.26]);
  const chunk = [rol('a'), { id: 'a', format: 'FLAC', duration: 200 }];
  run({ _isWindowedStore: true, length: 2, _chunks: new Map([[0, chunk]]) });
  assert.deepEqual(chunk.map((t) => t.duration), [80.26, 200]);
});

test('the phone reads a queued track again when the server says it changed, and only then', async () => {
  const src = read('mobile/app.js');
  const body = cut(src, /const _rereads = new Map\(\);[\s\S]*?\nfunction _trackUpdated\([\s\S]*?\n\}\n/, '_trackUpdated');
  const asked = [], told = [];
  const upd = new Function('fetch', 'Player', 'document', 'CustomEvent', 'renderMini',
    `${body}; return _trackUpdated;`)(
    async (u, o) => { asked.push(JSON.parse(o.body).ids[0]); return { ok: true, json: async () => [{ id: 'n', duration: 76.7 }] }; },
    { currentTrack: { id: 'c' }, queue: [{ id: 'c' }, { id: 'n' }], patchTrackFields: (id, f) => f },
    { dispatchEvent: (e) => told.push(e.detail) }, class { constructor(n, o) { Object.assign(this, o); } }, () => {});
  upd('elsewhere'); upd('n');
  await new Promise((r) => setTimeout(r, 5));
  assert.deepEqual(asked, ['n']);
  assert.deepEqual(told, [{ id: 'n', fields: { duration: 76.7 } }]);
  assert.match(src, /m\.event === 'track_updated' && m\.id\) \{ try \{ track\(String\(m\.id\)\)/);
});

test('the phone’s open list takes a length, also on a row object the queue patched first', () => {
  const src = cut(read('mobile/views/library.js'), /\n  function _takeLengths\([\s\S]*?\n  \}\n/, '_takeLengths');
  const tracks = [rol('a', { duration: 80.26 }), rol('a', { subsong: 1, duration: 9 }), rol('b')];
  const rows = tracks.map((t) => ({ __item: t }));
  let renders = 0;
  new Function('tracks', 'vl', `${src}; return _takeLengths;`)(
    tracks, { rows: () => rows, render: () => renders++ })({ a: 80.26 });
  assert.deepEqual(tracks.map((t) => t.duration), [80.26, 9, 180]);
  assert.deepEqual(rows.map((r) => r.__item === null), [true, false, false]);
  assert.equal(renders, 1);
});
