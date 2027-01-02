// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// soniqboom/frontend/js/offline_audio.js — the offline downloads moved out of
// app.js (UX8) with the same keys: the Cache Storage bucket
// 'soniqboom-offline-audio', the localStorage index 'sb_offline_index' (what
// player.js reads), and the OFFLINE_AUDIO_CHANGED message to the service
// worker — against stand-in globals.  Also: app.js keeps no private copy.
// Run: node --test tests/js/offline_audio.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const JS = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js');
const OA = await import(resolve(JS, 'offline_audio.js'));

function env({ status = 200 } = {}) {
  const store = new Map(), buckets = new Map(), posted = [], fetched = [];
  globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
  globalThis.fetch = async (url, opts) => {
    fetched.push([url, opts]);
    return { ok: status === 200, status, clone() { return { body: 'audio:' + url }; } };
  };
  globalThis.caches = {
    async open(name) {
      if (!buckets.has(name)) buckets.set(name, new Map());
      const b = buckets.get(name);
      return { put: async (u, r) => { b.set(u, r); }, delete: async (u) => b.delete(u), match: async (u) => b.get(u) };
    },
  };
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
    serviceWorker: { ready: Promise.resolve({ active: { postMessage: (m) => posted.push(m) } }) } } });
  return { store, buckets, posted, fetched };
}
const tick = () => new Promise((r) => setImmediate(r));

test('the keys are the ones app.js and player.js / sw.js always used', () => {
  assert.equal(OA.OFFLINE_AUDIO_CACHE, 'soniqboom-offline-audio');
  assert.equal(OA.OFFLINE_IDX_KEY, 'sb_offline_index');
  const sw = readFileSync(resolve(JS, '../sw.js'), 'utf8');
  assert.match(sw, /soniqboom-offline-audio/);
  assert.match(readFileSync(resolve(JS, 'player.js'), 'utf8'), /'sb_offline_index'/);
});

test('download: the stream is cached, indexed, the worker told; remove undoes it', async () => {
  const e = env();
  assert.equal(OA.isDownloaded('t1'), false);
  assert.equal(await OA.downloadTrack({ id: 't1', title: 'Tune', artist: 'Me', format: 'MOD' }), true);
  assert.deepEqual(e.fetched[0], ['/api/stream/t1', { cache: 'no-store' }]);
  assert.ok(e.buckets.get('soniqboom-offline-audio').has('/api/stream/t1'));
  const ix = JSON.parse(e.store.get('sb_offline_index'));
  assert.deepEqual(Object.keys(ix), ['t1']);
  assert.equal(ix.t1.title, 'Tune');
  assert.equal(ix.t1.format, 'MOD');
  assert.equal(OA.isDownloaded('t1'), true);
  await tick();
  assert.deepEqual(e.posted, [{ type: 'OFFLINE_AUDIO_CHANGED' }]);
  await OA.removeDownload('t1');
  assert.equal(OA.isDownloaded('t1'), false);
  assert.equal(e.buckets.get('soniqboom-offline-audio').has('/api/stream/t1'), false);
  await tick();
  assert.equal(e.posted.length, 2);
});

test('an HTTP error throws and keeps nothing', async () => {
  const e = env({ status: 503 });
  await assert.rejects(OA.downloadTrack({ id: 't2' }), /HTTP 503/);
  assert.equal(OA.isDownloaded('t2'), false);
  assert.equal(e.store.has('sb_offline_index'), false);
  assert.equal(await OA.downloadTrack({}), false, 'no id: nothing');
});

test('a damaged index reads as empty', () => {
  const e = env();
  e.store.set('sb_offline_index', '{not json');
  assert.deepEqual(OA.offlineIndex(), {});
  assert.equal(OA.isDownloaded('x'), false);
});

test('app.js imports it and keeps no private copy', () => {
  const app = readFileSync(resolve(JS, 'app.js'), 'utf8');
  assert.match(app, /import \{ isDownloaded, downloadTrack, removeDownload \} from '\.\/offline_audio\.js';/);
  assert.doesNotMatch(app, /const OFFLINE_AUDIO_CACHE|function _offlineIndex|async function downloadTrack/);
});
