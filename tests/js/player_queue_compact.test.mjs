// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The saved queue (localStorage ``sb_queue``) is compact: rows only around the
// current entry, ids for the rest, hydrated on restore via
// /api/tracks/meta/batch (player.js _qEncode / _hydrateQueueStubs).
// Run: node --test tests/js/player_queue_compact.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { makePlayer, makeServer, makeStorage, SOURCE, rows, tid } from './player_queue_harness.mjs';

const heavy = (from, n) => rows(from, n).map((t) => ({
  ...t, format: 'SID', stil: 'x'.repeat(400), instruments: ['a', 'b'], artist: 'A' }));
const saved = (s) => JSON.parse(s.getItem('sb_queue'));
const batchCalls = (srv) => srv.requests.filter((u) => u.endsWith('/meta/batch')).length;

test('saved queue: rows near the current entry (without heavy fields), ids for the rest', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(heavy(0, 2000), 1000);
  await a.settle();
  const s = saved(storage);
  assert.equal(s.v, 2);
  assert.equal(s.tracks.length, 2000);
  const cur = s.tracks[s.idx];
  assert.equal(cur.id, tid(1000));
  assert.equal(cur.title, 'T1000');
  assert.equal(cur.format, 'SID');
  assert.ok(!('stil' in cur) && !('instruments' in cur), 'heavy fields stored');
  assert.equal(typeof s.tracks[1000 - 5], 'object');
  assert.equal(typeof s.tracks[1000 + 20], 'object');
  assert.equal(s.tracks[1000 - 6], tid(994));
  assert.equal(s.tracks[1000 + 21], tid(1021));
  assert.equal(s.tracks[0], tid(0));
  assert.equal(s.tracks.filter((e) => typeof e === 'object').length, 26);
  // (the live queue keeps its rows: only the stored copy is slim)
  assert.ok('stil' in a.queue[1000]);
});

test('restore: the bar has the current row at once; the rest is hydrated in place, identity kept', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(rows(0, 300), 10);
  for (let i = 0; i < 50; i++) a.next();                  // 10–59 played; 10–54 are stored as ids
  a.addToQueue({ id: tid(500), title: 'T500' });          // hand-queued, far from the current entry
  await a.settle();
  assert.equal(saved(storage).tracks.at(-1), tid(500));
  const server = makeServer(1000);
  const b = makePlayer({ server, storage });
  await Promise.resolve(); await Promise.resolve();       // restore ran, the batch is in flight
  assert.equal(b.current.title, 'T60', 'the current entry had no row before the server answered');
  await b.settle();
  assert.equal(batchCalls(server), 1);
  assert.equal(b.queue.length, 301);
  assert.ok(b.queue.every((t) => t.title === 'T' + Number(t.id.slice(1))), 'an entry was not hydrated');
  assert.ok(b.isManual(b.queue.at(-1)), 'the hand-queued mark was lost on hydrate');
  b.toggleShuffle();                                      // what played stays behind, the rest is dealt
  assert.equal(b.queueIdx, 50, 'the played marks of the hydrated entries were lost');
});

test('restore: ids the library no longer holds leave the queue; the current entry stays current', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(rows(0, 400), 200);
  await a.settle();
  const server = makeServer(100);                          // t00100… are gone
  const b = makePlayer({ server, storage });
  await b.settle();
  assert.equal(b.current.id, tid(200));
  // 0–99 come back; 100–399 are gone except the stored rows around the current one (195–220)
  assert.deepEqual(b.ids(), [...Array.from({ length: 100 }, (_, i) => tid(i)),
                             ...Array.from({ length: 26 }, (_, i) => tid(195 + i))]);
  assert.equal(b.queueIdx, 105);
  assert.equal(saved(storage).tracks.length, 126, 'the pruned queue was not saved again');
});

test('restore with the server out of reach: entries stay as ids (downloads titled), hydrate later', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(rows(0, 100), 50);
  await a.settle();
  storage.setItem('sb_offline_index', JSON.stringify({ [tid(3)]: { id: tid(3), title: 'Kept', artist: 'Me', format: 'MP3' } }));
  const down = makeServer(1000);
  down.down = true;
  const b = makePlayer({ server: down, storage });
  await b.settle();
  assert.equal(b.queue.length, 100, 'an unreachable server dropped entries');
  assert.equal(b.current.title, 'T50');
  assert.equal(b.queue[3].title, 'Kept');
  assert.equal(b.queue[0].title, undefined);
  b.next(); b.next();                                     // moves on while offline: saves again
  b.setQueue(b.queue, 3);                                 // the downloaded one, its stub in the window
  await b.settle();
  const s = saved(storage);
  assert.equal(s.tracks[3], tid(3), 'a stub was stored as a row');
  assert.equal(s.tracks[0], tid(0));
  const c = makePlayer({ server: makeServer(1000), storage });
  await c.settle();
  assert.ok(c.queue.every((t) => t.title === 'T' + Number(t.id.slice(1))));
  assert.equal(c.current.id, tid(3));
});

test('stations, streams and unscanned files are stored whole; a pinned tune keeps its own fields', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  const tune = { id: tid(7), title: 'T7', subsong: 2, subsongTotal: 5, subsongStart: 1,
                 subsongLabel: 'Tune 3', duration: 77, tune_lengths: [10, 20, 77, 5, 6] };
  const station = { id: 'st-1', station: { uuid: 'u1', name: 'Radio' }, title: 'Radio' };
  const stream = { id: 'http://x/s', stream: true, title: 'Stream' };
  const stub = { id: 'f-abc', _scanned: false, title: 'loose.mod', path: '/m/loose.mod' };
  a.setQueue([...rows(0, 60), tune, station, stream, stub], 0);
  await a.settle();
  const s = saved(storage).tracks;
  assert.deepEqual(s[60], { r: tid(7), subsong: 2, subsongTotal: 5, subsongStart: 1,
                            subsongLabel: 'Tune 3', duration: 77, tune_lengths: [10, 20, 77, 5, 6] });
  assert.deepEqual(s[61], station);
  assert.deepEqual(s[62], stream);
  assert.deepEqual(s[63], stub);
  const b = makePlayer({ server: makeServer(1000), storage });
  await b.settle();
  assert.equal(b.queue.length, 64, 'an entry the server cannot hand back by id was dropped');
  const t = b.queue[60];
  assert.equal(t.title, 'T7');                            // hydrated…
  assert.equal(t.subsong, 2);                             // …and still that tune
  assert.equal(t.duration, 77);
  assert.equal(t.subsongLabel, 'Tune 3');
  assert.deepEqual(b.queue.slice(61), [station, stream, stub]);
});

test('a shuffled view-backed queue keeps its extras and source across the compact save', async () => {
  const server = makeServer(3000);
  const storage = makeStorage();
  const a = makePlayer({ server, storage });
  a.setQueue(rows(10, 100), 0, { source: { ...SOURCE(3000), offset: 10 } });
  a.toggleShuffle();                                      // the rows at hand go into ``extras``
  await a.settle();
  for (let i = 0; i < 30; i++) { a.next(); await a.settle(); }
  const s = saved(storage);
  assert.equal(s.src.mode, 'shuffled');
  assert.ok(s.src.extras.includes(tid(10)), 'extras were not saved');
  const b = makePlayer({ server, storage });
  await b.settle();
  assert.equal(b.current.id, a.current.id);
  for (let i = 0; i < 100; i++) { b.next(); await b.settle(); }
  const all = [...a.env.plays, ...b.env.plays];
  assert.equal(new Set(all).size, all.length, 'a track played twice in one pass after the reload');
});

test('a queue saved before the compact format (rows only) still restores, then saves compactly', async () => {
  const old = { tracks: rows(0, 200), idx: 150, shuffle: false, savedAt: 1 };
  const storage = makeStorage({ sb_queue: JSON.stringify(old) });
  const server = makeServer(1000);
  const b = makePlayer({ server, storage });
  await b.settle();
  assert.equal(b.queue.length, 200);
  assert.equal(b.current.id, tid(150));
  assert.equal(b.queue[0].title, 'T0');
  assert.equal(batchCalls(server), 0, 'old rows were fetched again');
  b.next(); await b.settle();
  const s = saved(storage);
  assert.equal(s.v, 2);
  assert.equal(s.tracks[0], tid(0));
});

test('restore: an entry played while the rows are on their way stays, even when the library lost it', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(rows(0, 300), 10);
  await a.settle();
  const server = makeServer(200);                          // t00200… are gone
  let open;
  server.gate = () => new Promise((r) => { open = r; });   // the batch waits
  const b = makePlayer({ server, storage });
  await Promise.resolve(); await Promise.resolve();
  b.setQueue(b.queue, 250);                                // the listener plays a far entry meanwhile
  assert.equal(b.env.plays.at(-1), tid(250));
  open(); await b.settle();
  assert.equal(b.current.id, tid(250), 'the playing entry was taken out of the queue');
  assert.ok(b.ids().includes(tid(250)) && !b.ids().includes(tid(251)));
});

test('restore: a failing server (HTTP error) is asked again later, and the rows arrive', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue(rows(0, 100), 50);
  await a.settle();
  const server = makeServer(1000);
  server.failBatch = true;
  const b = makePlayer({ server, storage });
  await b.settle();                                        // (runs the first retry timer too: still failing)
  assert.equal(b.queue[0].title, undefined);
  assert.equal(b.queue.length, 100, 'a failing server dropped entries');
  server.failBatch = false;
  await b.settle(); await b.settle();                      // the next retry timer, then its answer
  assert.equal(b.queue[0].title, 'T0', 'never asked again after an HTTP error');
  assert.ok(b.queue.every((t) => t.title === 'T' + Number(t.id.slice(1))));
});

test('a pinned tune still waiting for its row is stored as a reference, not as a bare row', async () => {
  const storage = makeStorage();
  const a = makePlayer({ storage });
  a.setQueue([...rows(0, 60), { id: tid(7), title: 'T7', subsong: 4, subsongLabel: 'Tune 5' }], 0);
  await a.settle();
  const down = makeServer(1000);
  down.down = true;
  const b = makePlayer({ server: down, storage });
  await b.settle();
  b.setQueue(b.queue, 59);                                 // the stub is now near the current entry
  await b.settle();
  assert.deepEqual(saved(storage).tracks[60], { r: tid(7), subsong: 4, subsongLabel: 'Tune 5' });
});
