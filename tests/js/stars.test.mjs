// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// soniqboom/frontend/js/stars.js — the account's ♥ (GET /api/me/stars, PUT
// /api/me/stars/{id}) against a fake server: load, has (a tune id asks for its
// file), toggle shown at once and put back when the server refuses, the change
// events, one toggle at a time per track, a newer load wins.
// Run: node --test tests/js/stars.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const { createStars, starKey, Stars } = await import(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/stars.js'));

function server({ song = [] } = {}) {
  const srv = { song: [...song], calls: [], refuse: false, hold: null };
  srv.fetch = async (url, opts = {}) => {
    srv.calls.push([url, opts.method || 'GET', opts.body ? JSON.parse(opts.body) : null]);
    if (srv.hold) await srv.hold;
    if (url === '/api/me/stars') return { ok: true, json: async () => ({ song: srv.song, changed_ms: 1 }) };
    const m = /^\/api\/me\/stars\/(.+)$/.exec(url);
    if (m && opts.method === 'PUT') {
      if (srv.refuse) return { ok: false, status: 404, json: async () => ({}) };
      const id = decodeURIComponent(m[1]).split('~')[0];
      const on = JSON.parse(opts.body).on;
      srv.song = srv.song.filter((x) => x !== id);
      if (on) srv.song.unshift(id);
      return { ok: true, json: async () => ({ id, on }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  return srv;
}

test('starKey: a tune id stands for its file', () => {
  assert.equal(starKey('abc~3'), 'abc');
  assert.equal(starKey('abc'), 'abc');
  assert.equal(starKey(null), '');
});

test('load, has, toggle on and off (the server keeps it)', async () => {
  const srv = server({ song: ['a', 'b'] });
  const st = createStars({ fetchImpl: srv.fetch });
  const seen = [];
  st.onChange((d) => seen.push(d));
  assert.equal(st.has('a'), false, 'nothing before the load');
  assert.equal(await st.load(), true);
  assert.equal(st.has('a'), true);
  assert.equal(st.has('b~2'), true, 'a tune of a starred file');
  assert.equal(st.has('c'), false);
  assert.equal(await st.toggle('c'), true);
  assert.equal(st.has('c'), true);
  assert.deepEqual(srv.calls.at(-1), ['/api/me/stars/c', 'PUT', { on: true }]);
  assert.deepEqual(srv.song[0], 'c');
  assert.equal(await st.toggle('a'), false);
  assert.equal(st.has('a'), false);
  assert.deepEqual(seen, [{ all: true }, { id: 'c', on: true }, { id: 'a', on: false }]);
});

test('a refused toggle is put back (and says so)', async () => {
  const srv = server();
  const st = createStars({ fetchImpl: srv.fetch });
  await st.load();
  srv.refuse = true;
  const seen = [];
  st.onChange((d) => seen.push(d));
  assert.equal(await st.toggle('x'), null);
  assert.equal(st.has('x'), false);
  assert.deepEqual(seen, [{ id: 'x', on: true }, { id: 'x', on: false }], 'shown at once, then put back');
});

test('two quick toggles of one track run one after the other: back where it was', async () => {
  const srv = server();
  const st = createStars({ fetchImpl: srv.fetch });
  await st.load();
  const [a, b] = await Promise.all([st.toggle('t'), st.toggle('t')]);
  assert.deepEqual([a, b], [true, false]);
  assert.equal(st.has('t'), false);
  assert.deepEqual(srv.song, []);
  assert.deepEqual(srv.calls.filter((c) => c[1] === 'PUT').map((c) => c[2].on), [true, false]);
});

test('a tune id stars its file', async () => {
  const srv = server();
  const st = createStars({ fetchImpl: srv.fetch });
  await st.load();
  assert.equal(await st.toggle('f~4'), true);
  assert.equal(st.has('f'), true);
  assert.equal(st.has('f~1'), true);
  assert.deepEqual(srv.song, ['f']);
});

test('clear() then a newer load wins over an older one still on its way', async () => {
  const srv = server({ song: ['old'] });
  const st = createStars({ fetchImpl: srv.fetch });
  let release; srv.hold = new Promise((r) => { release = r; });
  const first = st.load();
  st.clear();
  srv.hold = null;
  srv.song = ['new'];
  const second = st.load();
  release();
  assert.equal(await second, true);
  assert.equal(await first, false, 'the older answer dropped');
  assert.equal(st.has('new'), true);
});

test('the shared Stars is one instance', () => {
  assert.equal(typeof Stars.toggle, 'function');
  assert.equal(Stars.loaded, false);
});

test('a ♥ given while a load is on its way stays (the list read before it)', async () => {
  const srv = server({ song: ['a'] });
  const s = createStars({ fetchImpl: srv.fetch });
  let release; const gate = new Promise((r) => { release = r; });
  // the GET waits; the PUT goes through at once
  const f = srv.fetch;
  let snapshot = null;
  srv.fetch = async (url, opts = {}) => {
    if (url === '/api/me/stars') { snapshot = [...srv.song]; await gate; return { ok: true, json: async () => ({ song: snapshot }) }; }
    return f(url, opts);
  };
  const loading = s.load();
  await Promise.resolve();
  assert.equal(await s.toggle('b'), true);
  release();
  assert.equal(await loading, true);
  assert.ok(s.has('a') && s.has('b'), 'the list predates the ♥ of b: it stays');
  // a later load that has it settles it
  srv.fetch = f;
  await s.load();
  assert.ok(s.has('b'));
});

test('a refused ♥ that answers after clear() (another account) changes nothing', async () => {
  const srv = server({ song: ['x'] });
  const s = createStars({ fetchImpl: srv.fetch });
  await s.load();
  srv.refuse = true;
  let release; srv.hold = new Promise((r) => { release = r; });
  const t = s.set('x', false);                 // (refused: the rollback would put x back)
  s.clear();
  srv.hold = null; release();
  assert.equal(await t, null);
  assert.equal(s.has('x'), false);
  assert.equal(s.size, 0, 'nothing of the old account written back');
});
