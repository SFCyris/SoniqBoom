// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The web / mobile queue kept on the server (PUT/GET /api/me/play-queue) — the
// REAL code from player.js, run through the queue harness.
// Run: node --test tests/js/queue_sync.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { makePlayer, makeServer, makeStorage, rows } from './player_queue_harness.mjs';

// A signed-in page (the sync is off without one), for the length of a test.
function signedIn(t) {
  globalThis.window = { __sbAuth: { user: { id: 'u' } }, addEventListener() {} };
  t.after(() => { delete globalThis.window; });
}

// The harness server, plus /api/me/play-queue from ``pq`` (``status``, ``get``).
function withQueueEndpoint(srv, pq) {
  const base = srv.fetch;
  pq.puts = [];
  srv.fetch = async (url, opts = {}) => {
    if (url === '/api/me/play-queue') {
      srv.requests.push(`${opts.method || 'GET'} ${url}`);
      if (pq.status && pq.status !== 200) return { ok: false, status: pq.status, json: async () => ({}) };
      if (opts.method === 'PUT') {
        const b = JSON.parse(opts.body);
        pq.puts.push(b);
        // ``okOnly``: the server answers {ok: true} and keeps the stamp to itself.
        pq.saved = { ids: b.ids, current_index: b.current_index, position: b.position,
                     changed: 1000 + pq.puts.length, changed_by: b.client };
        return { ok: true, status: 200, json: async () => (pq.okOnly ? { ok: true } : { changed: pq.saved.changed }) };
      }
      if (pq.okOnly && pq.saved) return { ok: true, status: 200, json: async () => pq.saved };
      return { ok: true, status: 200, json: async () => pq.get || null };
    }
    return base(url, opts);
  };
  return srv;
}

test('the queue sent: library entries around the current one, tune ids, the current index inside that window', async (t) => {
  signedIn(t);
  const pq = {};
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), pq) });
  const list = rows(0, 6);
  list[1] = { ...list[1], subsong: 2 };                 // a pinned tune
  list.splice(2, 0, { id: '', station: true, title: 'Radio' });   // not a library track
  p.setQueue(list, 4);                                   // t00003
  p.env.currentTime = 42.5;
  await p._pushQueueSync();
  assert.equal(pq.puts.length, 1);
  assert.deepEqual(pq.puts[0].ids, ['t00000', 't00001~2', 't00002', 't00003', 't00004', 't00005']);
  assert.equal(pq.puts[0].current_index, 3);
  assert.equal(pq.puts[0].position, 42500);
  assert.equal(pq.puts[0].client, 'SoniqBoom Web');
  assert.equal(p.storage.getItem('sb_queue_sync_own'), '1001', 'this browser\'s save is remembered');

  // A long queue: 50 behind the current entry, 450 ahead of it.
  const p2 = makePlayer({ server: withQueueEndpoint(makeServer(2000), pq) });
  p2.setQueue(rows(0, 2000), 1000);
  await p2._pushQueueSync();
  const last = pq.puts.at(-1);
  assert.equal(last.ids.length, 500);
  assert.equal(last.ids[0], 't00950');
  assert.equal(last.ids[last.current_index], 't01000');
});

test('nothing is sent again until the window, the current entry or the position (to 5 s) changes', async (t) => {
  signedIn(t);
  const pq = {};
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), pq) });
  p.setQueue(rows(0, 5), 0);
  p.env.currentTime = 10;
  await p._pushQueueSync();
  await p._pushQueueSync();                              // a paused tab: same state
  p.env.currentTime = 12;
  await p._pushQueueSync();                              // same 5 s bucket
  assert.equal(pq.puts.length, 1);
  p.env.currentTime = 16;
  await p._pushQueueSync();
  assert.equal(pq.puts.length, 2);
  p.next();
  await p._pushQueueSync();
  assert.equal(pq.puts.length, 3);
  assert.equal(pq.puts.at(-1).current_index, 1);
});

test('a server without the endpoint turns the sync off for the page', async (t) => {
  signedIn(t);
  const pq = { status: 404 };
  const srv = withQueueEndpoint(makeServer(100), pq);
  const p = makePlayer({ server: srv });
  p.setQueue(rows(0, 5), 0);
  await p._offerServerQueue();
  assert.equal(p.queueSyncSupported, false);
  await p._pushQueueSync();
  assert.equal(srv.requests.filter((r) => r.startsWith('PUT')).length, 0);
  assert.equal(p.env.toasts.length, 0);

  // Found out by a save (no offer asked first): one try, then off.
  const srv2 = withQueueEndpoint(makeServer(100), { status: 405 });
  const p2 = makePlayer({ server: srv2 });
  p2.setQueue(rows(0, 5), 0);
  await p2._pushQueueSync();
  p2.next();
  await p2._pushQueueSync();
  assert.equal(srv2.requests.filter((r) => r.startsWith('PUT')).length, 1);
  assert.equal(p2.queueSyncSupported, false);
});

test('switched off in this browser: nothing sent, nothing offered', async (t) => {
  signedIn(t);
  const pq = { get: { ids: ['t00002'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' } };
  const srv = withQueueEndpoint(makeServer(100), pq);
  const p = makePlayer({ server: srv, storage: makeStorage({ sb_queue_sync: '0' }) });
  p.setQueue(rows(0, 5), 0);
  await p._pushQueueSync();
  await p._offerServerQueue();
  assert.equal(srv.requests.filter((r) => r.includes('play-queue')).length, 0);
  assert.equal(p.env.toasts.length, 0);
});

test('a newer queue from another device is offered, and Resume loads it without playing', async (t) => {
  signedIn(t);
  const pq = { get: { ids: ['t00002', 't00003~1', 'gone-id'], current_index: 1, position: 9000,
                      changed: 5e9, changed_by: 'DSub' } };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), pq) });
  await p._offerServerQueue();
  const offer = p.env.toasts.find((x) => x[0] === 'action');
  assert.ok(offer, 'offered');
  assert.equal(offer[1], 'Resume the queue from DSub?');
  assert.equal(offer[2], 'Resume');
  const played = p.env.plays.length;
  await offer[3]();
  await p.settle();
  assert.deepEqual(p.ids(), ['t00002', 't00003'], 'a vanished track is left out');
  assert.equal(p.queue[1].subsong, 1, 'the tune id became a pinned tune');
  assert.equal(p.queueIdx, 1);
  assert.equal(p.env.plays.length, played, 'nothing starts on its own');
  assert.equal(p.resumeAt.entry, p.queue[1]);
  assert.equal(p.resumeAt.sec, 9);
});

test('no offer for this browser\'s own save, an older copy, or the same queue', async (t) => {
  signedIn(t);
  const get = { ids: ['t00000', 't00001'], current_index: 1, position: 0, changed: 1700000000, changed_by: 'DSub' };
  // Saved by this browser.
  let p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }),
                      storage: makeStorage({ sb_queue_sync_own: '1700000000' }) });
  await p._offerServerQueue();
  assert.equal(p.env.toasts.length, 0, 'own save');
  // This browser's queue is newer.
  p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }),
                   storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(5, 2), idx: 0, savedAt: 1700000001000 }) }) });
  await p.settle();
  await p._offerServerQueue();
  assert.equal(p.env.toasts.filter((x) => x[0] === 'action').length, 0, 'older copy');
  // The very queue that is here already.
  p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }),
                   storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(0, 2), idx: 1, savedAt: 1 }) }) });
  await p.settle();
  await p._offerServerQueue();
  assert.equal(p.env.toasts.filter((x) => x[0] === 'action').length, 0, 'same queue');
});

test('no offer once the listener has started something on this page', async (t) => {
  signedIn(t);
  const get = { ids: ['t00007'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }) });
  p.setQueue(rows(0, 3), 0);                             // a click before the offer came
  await p._offerServerQueue();
  assert.equal(p.queueSyncSupported, true, 'still asked: that is how support is found out');
  assert.equal(p.env.toasts.filter((x) => x[0] === 'action').length, 0);
});

test('a server that answers a save with {ok} only: its stamp is read back once', async (t) => {
  signedIn(t);
  const pq = { okOnly: true };
  const srv = withQueueEndpoint(makeServer(100), pq);
  const p = makePlayer({ server: srv });
  p.setQueue(rows(0, 4), 2);
  await p._pushQueueSync();
  assert.deepEqual(srv.requests.filter((r) => r.includes('play-queue')), ['PUT /api/me/play-queue', 'GET /api/me/play-queue']);
  assert.equal(p.storage.getItem('sb_queue_sync_own'), '1001');
  // …so this browser's next page load does not offer its own queue back.
  const p2 = makePlayer({ server: srv, storage: p.storage });
  await p2._offerServerQueue();
  assert.equal(p2.env.toasts.filter((x) => x[0] === 'action').length, 0);
});

test('a different window around the same current song is not offered', async (t) => {
  signedIn(t);
  // The server holds 50 + 450 around the current song; this browser stored a
  // shorter slice of the same queue.
  const get = { ids: rows(0, 30).map((r) => r.id), current_index: 20, position: 5000, changed: 5e9, changed_by: 'SoniqBoom Web' };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }),
                        storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(15, 10), idx: 5, savedAt: 1 }) }) });
  await p.settle();
  await p._offerServerQueue();
  assert.equal(p.env.toasts.filter((x) => x[0] === 'action').length, 0);
});

test('the offer goes once anything starts playing, and its Resume then does nothing', async (t) => {
  signedIn(t);
  const get = { ids: ['t00007', 't00008'], current_index: 1, position: 4000, changed: 5e9, changed_by: 'DSub' };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }) });
  await p._offerServerQueue();
  const offer = p.env.toasts.find((x) => x[0] === 'action');
  assert.ok(offer);
  assert.equal(p.queueOffer, 'DSub', 'the Queue panel entry is open too');
  assert.deepEqual(p.env.events.filter((e) => e[0] === 'queueoffer').map((e) => e[1].who), ['DSub']);
  p.setQueue(rows(0, 3), 0);                             // the listener plays something else
  assert.equal(p.queueOffer, null);
  assert.deepEqual(p.env.dismissed, [offer[4]], 'the toast is closed');
  assert.deepEqual(p.env.events.filter((e) => e[0] === 'queueoffer').map((e) => e[1].who), ['DSub', null]);
  await offer[3]();                                      // a stale click on Resume
  await p.settle();
  assert.deepEqual(p.ids(), ['t00000', 't00001', 't00002'], 'the playing queue is left alone');
  assert.equal(p.resumeQueueOffer(), false);
});

test('Resume from the Queue panel entry loads the queue like the toast does', async (t) => {
  signedIn(t);
  const get = { ids: ['t00004', 't00005'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }) });
  await p._offerServerQueue();
  const offer = p.env.toasts.find((x) => x[0] === 'action');
  assert.equal(p.resumeQueueOffer(), true);
  await p.settle();
  assert.deepEqual(p.ids(), ['t00004', 't00005']);
  assert.equal(p.queueOffer, null, 'the offer is used up');
  assert.deepEqual(p.env.dismissed, [offer[4]], 'and its toast closed');
  assert.ok(p.env.toasts.some((x) => x[0] === 'ok' && /Press Play\.$/.test(x[1])));
});

test('a start while the resumed tracks load wins: the queue is not replaced', async (t) => {
  signedIn(t);
  const get = { ids: ['t00004', 't00005'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
  const srv = withQueueEndpoint(makeServer(100), { get });
  const p = makePlayer({ server: srv });
  await p._offerServerQueue();
  let release;
  srv.gate = () => new Promise((r) => { release = r; });   // hold /meta/batch open
  const applying = p._applyServerQueue(get);
  await p.settle();
  p.setQueue(rows(20, 2), 0);                            // a double-click meanwhile
  release();
  await applying;
  await p.settle();
  assert.deepEqual(p.ids(), ['t00020', 't00021']);
  assert.equal(p.env.toasts.filter((x) => x[0] === 'ok').length, 0);
});

test('a queue saved by the same app in a browser of the same kind is "from another browser"', async (t) => {
  signedIn(t);
  const get = { ids: ['t00002'], current_index: 0, position: 0, changed: 5e9, changed_by: 'SoniqBoom Web' };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), { get }) });
  await p._offerServerQueue();
  assert.equal(p.env.toasts.find((x) => x[0] === 'action')[1], 'Resume the queue from another browser?');
});

test('the saving client names the browser and OS, within the server\'s 64 characters', (t) => {
  const had = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const setUA = (ua) => Object.defineProperty(globalThis, 'navigator', { value: { userAgent: ua }, configurable: true });
  t.after(() => { if (had) Object.defineProperty(globalThis, 'navigator', had); else delete globalThis.navigator; delete globalThis.window; });
  const p = makePlayer();
  setUA('Mozilla/5.0 (Macintosh; Intel Mac OS X 14.6; rv:130.0) Gecko/20100101 Firefox/130.0');
  assert.equal(p.qsyncClient(), 'SoniqBoom Web · Firefox on Mac');
  setUA('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36 Edg/128.0');
  assert.equal(p.qsyncClient(), 'SoniqBoom Web · Edge on Windows');
  setUA('Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1');
  globalThis.window = { __sbClientLabel: 'SoniqBoom Mobile' };
  assert.equal(p.qsyncClient(), 'SoniqBoom Mobile · Safari on iPhone');
  globalThis.window = { __sbClientLabel: 'x'.repeat(80) };
  assert.equal(p.qsyncClient().length, 60);
  setUA('Node.js/22');
  globalThis.window = {};
  assert.equal(p.qsyncClient(), 'SoniqBoom Web', 'an unknown browser adds nothing');
});

test('after Resume the player knows what Play starts and where; a start or radio clears it', async (t) => {
  signedIn(t);
  const pq = { get: { ids: ['t00002', 't00003'], current_index: 1, position: 9000, changed: 5e9, changed_by: 'DSub' } };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), pq) });
  await p._offerServerQueue();
  await p.env.toasts.find((x) => x[0] === 'action')[3]();
  await p.settle();
  assert.equal(p.cuedTrack, p.queue[1]);
  assert.equal(p.cuedSec, 9);
  const cue = p.env.events.filter((e) => e[0] === 'cue').at(-1);
  assert.ok(cue, "'cue' emitted");
  assert.equal(cue[1].track, p.queue[1]);
  assert.equal(cue[1].sec, 9);
  // Radio took the output: its takeover leaves trackId on the entry, src gone.
  p.setExtAudio(true);
  assert.equal(p.cuedTrack, null);
  p.setExtAudio(false);
  p.setTrackId(p.queue[1].id);
  assert.equal(p.cuedTrack, null, 'a start is under way (or radio detached it)');
  p.setTrackId(null);
  p.setAudioSrc('/api/stream/x');
  assert.equal(p.cuedTrack, null, 'something is loaded');
  p.setAudioSrc('');
  assert.equal(p.cuedTrack, p.queue[1]);
  p.setQueue(p.queue, 1);                                // Play
  assert.equal(p.cuedTrack, null);
  assert.equal(p.cuedSec, 0);
});

test('a queue restored after a reload is cued at its current entry, from the start', async () => {
  const p = makePlayer({ storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(0, 3), idx: 2, savedAt: 1 }) }) });
  await p.settle();
  const cue = p.env.events.find((e) => e[0] === 'cue');
  assert.ok(cue);
  assert.equal(cue[1].track.id, 't00002');
  assert.equal(cue[1].sec, 0);
  assert.equal(p.cuedTrack, p.queue[2]);
});

test('a resumed queue saved again keeps its place (it used to be overwritten with position 0)', async (t) => {
  signedIn(t);
  const pq = { get: { ids: ['t00002', 't00003'], current_index: 1, position: 9000,
                      changed: 5e9, changed_by: 'DSub' } };
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), pq) });
  await p._offerServerQueue();
  await p.env.toasts.find((x) => x[0] === 'action')[3]();       // Resume
  await p.settle();
  assert.equal(p.trackId, null, 'cued, not loaded');
  const body = p._qsyncBody();
  assert.equal(body.current_index, 1);
  assert.equal(body.position, 9000, 'the cued place is what a save sends');
  await p._pushQueueSync();
  assert.equal(pq.puts.at(-1).position, 9000, 'the server keeps the place');
  // A different input: a cued entry with no saved place still goes at 0.
  const q2 = { get: { ids: ['t00004'], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' } };
  const p2 = makePlayer({ server: withQueueEndpoint(makeServer(100), q2) });
  await p2._offerServerQueue();
  await p2.env.toasts.find((x) => x[0] === 'action')[3]();
  await p2.settle();
  assert.equal(p2._qsyncBody().position, 0);
});

// ── Home's resume card: the offer surface (setOfferSurface / whenQueueOffer) ──

// Microtasks and pending I/O only — the page's timers (the 2.5 s check, the
// debounced saves) are NOT run, unlike p.settle().
const flush = async () => { for (let i = 0; i < 40; i++) await new Promise((r) => setImmediate(r)); };
const offerGet = (over = {}) => ({ get: { ids: ['t00002', 't00003~1', 't00004'], current_index: 1, position: 9000,
                                          changed: 5e9, changed_by: 'DSub', ...over } });
const actions = (p) => p.env.toasts.filter((x) => x[0] === 'action');
const queueGets = (srv) => srv.requests.filter((r) => r === 'GET /api/me/play-queue').length;
// A promise that must settle soon (a broken check would otherwise hang the run).
const soon = (pr, ms = 2000) => Promise.race([pr, new Promise((_, rej) => {
  const id = setTimeout(() => rej(new Error('still pending')), ms); id.unref?.(); })]);

test('no surface: the offer is the toast, asked 2.5 s after load and after the gate (as before)', async (t) => {
  signedIn(t);
  const srv = withQueueEndpoint(makeServer(100), offerGet());
  const p = makePlayer({ server: srv });
  let open;
  p.setOfferGate(() => new Promise((r) => { open = r; }));
  await flush();
  assert.equal(queueGets(srv), 0, 'nothing asked before the timer');
  assert.ok(p.env.delays.includes(2500), 'the first check waits 2.5 s');
  const seen = p.whenQueueOffer();
  await p.settle();                                      // the 2.5 s timer
  await flush();
  assert.equal(queueGets(srv), 1);
  assert.equal(actions(p).length, 0, 'no toast while the gate is shut');
  open();
  await flush();
  assert.equal(actions(p).length, 1);
  assert.equal(actions(p)[0][1], 'Resume the queue from DSub?');
  const info = await soon(seen);
  assert.equal(info.who, 'DSub');
  assert.equal(p.queueOffer, 'DSub');
});

test('a surface that takes the offer: asked at once, no toast, the offer open for the card and the Queue panel', async (t) => {
  signedIn(t);
  const srv = withQueueEndpoint(makeServer(100), offerGet());
  const p = makePlayer({ server: srv });
  p.setOfferGate(() => new Promise(() => {}));          // the guide never closes: the card does not wait for it
  const asked = [];
  p.setOfferSurface((info) => { asked.push(info); return true; });
  await flush();
  assert.equal(queueGets(srv), 1, 'asked without waiting for the 2.5 s timer');
  assert.equal(actions(p).length, 0, 'no toast');
  assert.equal(asked.length, 1);
  assert.equal(asked[0].who, 'DSub');
  assert.equal(asked[0].currentId, 't00003');
  assert.equal(p.queueOffer, 'DSub');
  assert.deepEqual(p.env.events.filter((e) => e[0] === 'queueoffer').map((e) => e[1].who), ['DSub']);
  const info = await soon(p.whenQueueOffer());
  assert.deepEqual(info, p.queueOfferInfo);
  assert.equal(info.index, 1);
  await p.settle();                                      // the 2.5 s timer: no second check, no toast later
  await flush();
  assert.equal(queueGets(srv), 1);
  assert.equal(actions(p).length, 0);
});

test('a surface that declines or throws: the toast, as without one', async (t) => {
  for (const fn of [() => false, () => { throw new Error('view gone'); }, () => 'yes']) {
    signedIn(t);
    const p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
    p.setOfferSurface(fn);
    await flush();
    assert.equal(actions(p).length, 1, String(fn));
    assert.equal(p.queueOffer, 'DSub');
    assert.equal((await soon(p.whenQueueOffer())).who, 'DSub');
  }
});

test('Home coming on screen while the guide is open takes the offer once the gate opens', async (t) => {
  signedIn(t);
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
  let open, onHome = false;
  p.setOfferGate(() => new Promise((r) => { open = r; }));
  p.setOfferSurface(() => onHome);
  await flush();
  assert.equal(p.queueOffer, null, 'declined, waiting for the gate');
  onHome = true;
  open();
  await flush();
  assert.equal(actions(p).length, 0);
  assert.equal(p.queueOffer, 'DSub');
});

test('whenQueueOffer resolves null when nothing is offered (none saved / this browser\'s own)', async (t) => {
  signedIn(t);
  let p = makePlayer({ server: withQueueEndpoint(makeServer(100), {}) });
  p.setOfferSurface(() => true);
  assert.equal(await soon(p.whenQueueOffer()), null);
  assert.equal(p.queueOfferInfo, null);
  p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet({ changed: 1700000000 })),
                   storage: makeStorage({ sb_queue_sync_own: '1700000000' }) });
  p.setOfferSurface(() => true);
  assert.equal(await soon(p.whenQueueOffer()), null);
  // No surface: resolved by the 2.5 s check.
  p = makePlayer({ server: withQueueEndpoint(makeServer(100), {}) });
  const w = p.whenQueueOffer();
  await p.settle();
  assert.equal(await soon(w), null);
});

test('a surface registered before the sign-in asks once signed in', async (t) => {
  delete globalThis.window;
  const srv = withQueueEndpoint(makeServer(100), offerGet());
  const p = makePlayer({ server: srv });
  p.setOfferSurface(() => true);
  await flush();
  assert.equal(queueGets(srv), 0, 'not signed in: not asked');
  assert.ok(p.env.delays.includes(250));
  signedIn(t);
  await p.settle();                                      // the 250 ms wait runs, finds the sign-in
  await flush();
  assert.equal(queueGets(srv), 1);
  assert.equal(p.queueOffer, 'DSub');
  assert.equal(actions(p).length, 0);
});

test('queueOfferInfo: a queue of 24 at index 3 (a pinned tune), 61.5 s in', async (t) => {
  signedIn(t);
  const ids = rows(0, 24).map((r) => r.id);
  ids[3] = 't00003~2';
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100),
    { get: { ids, current_index: 3, position: 61500, changed: 1765000000.25, changed_by: 'SoniqBoom Mobile · Safari on iPhone' } }) });
  p.setOfferSurface(() => true);
  await flush();
  assert.deepEqual(p.queueOfferInfo, { who: 'SoniqBoom Mobile · Safari on iPhone', changed: 1765000000250,
                                       count: 24, index: 3, position: 61.5, currentId: 't00003', subsong: 2 });
  // A different input: the first entry, no place, a plain id.
  signedIn(t);
  const p2 = makePlayer({ server: withQueueEndpoint(makeServer(100),
    { get: { ids: ['t00009', 't00010'], current_index: 0, position: 0, changed: 5e9, changed_by: '' } }) });
  p2.setOfferSurface(() => true);
  await flush();
  assert.deepEqual(p2.queueOfferInfo, { who: 'another device', changed: 5e12, count: 2, index: 0, position: 0,
                                        currentId: 't00009', subsong: 0 });
});

test('resumeQueueOffer() works from the toast\'s offer and from the card\'s: cued, "Press Play"', async (t) => {
  for (const surface of [null, () => true]) {
    signedIn(t);
    const p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
    if (surface) p.setOfferSurface(surface);
    else { await p.settle(); }
    await flush();
    assert.equal(p.queueOffer, 'DSub');
    assert.equal(p.resumeQueueOffer(), true, 'still a boolean');
    await flush();
    assert.deepEqual(p.ids(), ['t00002', 't00003', 't00004']);
    assert.equal(p.cuedTrack, p.queue[1]);
    assert.equal(p.cuedSec, 9);
    assert.equal(p.env.plays.length, 0);
    assert.ok(p.env.toasts.some((x) => x[0] === 'ok' && /Press Play\.$/.test(x[1])));
    assert.equal(p.queueOffer, null);
  }
});

test('resumeQueueOffer({play: true}) starts the saved entry at its place once the tracks are in', async (t) => {
  for (const surface of [null, () => true]) {
    signedIn(t);
    const srv = withQueueEndpoint(makeServer(100), offerGet());
    const p = makePlayer({ server: srv });
    if (surface) p.setOfferSurface(surface);
    else { await p.settle(); }
    await flush();
    let release;
    srv.gate = () => new Promise((r) => { release = r; });   // hold /meta/batch open
    const res = p.resumeQueueOffer({ play: true });
    assert.ok(res && typeof res.then === 'function', 'a promise');
    await flush();
    assert.equal(p.env.plays.length, 0, 'nothing starts before the rows are in');
    release();
    for (let i = 0; i < 50 && !p.env.plays.length; i++) await flush();
    p.settleStart(true);                                     // (the element's play() resolved)
    assert.equal(await soon(res), 'playing');
    assert.deepEqual(p.ids(), ['t00002', 't00003', 't00004']);
    assert.deepEqual(p.env.plays, ['t00003'], 'the saved entry');
    assert.equal(p.queueIdx, 1);
    assert.deepEqual(p.resumeSeek && p.resumeSeek.sec, 9, 'at its saved place');
    assert.equal(p.explicitPick, true);
    assert.equal(p.queueOffer, null);
    assert.equal(p.env.toasts.filter((x) => x[0] === 'ok').length, 0, 'no "Press Play"');
  }
});

test('resumeQueueOffer({play: true}) with the click\'s activation spent: left cued, Play starts it', async (t) => {
  const had = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  t.after(() => { if (had) Object.defineProperty(globalThis, 'navigator', had); else delete globalThis.navigator; });
  Object.defineProperty(globalThis, 'navigator', { value: { userAgent: '', userActivation: { isActive: false } }, configurable: true });
  signedIn(t);
  const p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
  p.setOfferSurface(() => true);
  await flush();
  assert.equal(await soon(p.resumeQueueOffer({ play: true })), 'cued');
  assert.equal(p.env.plays.length, 0);
  assert.equal(p.cuedTrack, p.queue[1]);
  assert.equal(p.cuedSec, 9);
  assert.equal(p.cuedSavedAt, 5e12, 'the card then reads "paused … ago" from the other device\'s save');
  assert.ok(p.env.toasts.some((x) => x[0] === 'ok' && /Press Play\.$/.test(x[1])));
  // Nothing left to resume: 'none' (and the boolean form says false).
  assert.equal(await soon(p.resumeQueueOffer({ play: true })), 'none');
  assert.equal(p.resumeQueueOffer(), false);
});

test('a start clears the offer, the card\'s as the toast\'s', async (t) => {
  for (const surface of [null, () => true]) {
    signedIn(t);
    const p = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
    if (surface) p.setOfferSurface(surface);
    else { await p.settle(); }
    await flush();
    assert.ok(p.queueOfferInfo);
    p.setQueue(rows(40, 3), 0);
    assert.equal(p.queueOffer, null);
    assert.equal(p.queueOfferInfo, null);
    assert.equal(await soon(p.whenQueueOffer()), null);
    assert.deepEqual(p.env.events.filter((e) => e[0] === 'queueoffer').map((e) => e[1].who), ['DSub', null]);
    assert.equal(p.env.dismissed.length, surface ? 0 : 1, 'the toast, where there was one, is closed');
    assert.equal(await soon(p.resumeQueueOffer({ play: true })), 'none');
    assert.deepEqual(p.ids(), ['t00040', 't00041', 't00042']);
  }
});

test('cuedSavedAt: a restored queue\'s save time as found at load; none without a queue', async () => {
  const p = makePlayer({ storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(0, 3), idx: 1, savedAt: 1765000000000 }) }) });
  await p.settle();                                      // (a restore may save again: the load-time stamp stays)
  assert.equal(p.cuedTrack, p.queue[1]);
  assert.equal(p.cuedSavedAt, 1765000000000);
  p.addToQueue(rows(50, 1));                             // a queue edit saves again (now), nothing starts
  await p.settle();
  assert.ok(JSON.parse(p.storage.getItem('sb_queue')).savedAt > 1765000000000, 'saved again');
  assert.equal(p.cuedSavedAt, 1765000000000, 'still the pause before the reload');
  const p2 = makePlayer({ storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(5, 2), idx: 0, savedAt: 1700000000000 }) }) });
  await p2.settle();
  assert.equal(p2.cuedSavedAt, 1700000000000);
  p2.setQueue(p2.queue, 0);                              // Play: nothing cued
  assert.equal(p2.cuedSavedAt, null);
  const p3 = makePlayer();
  await p3.settle();
  assert.equal(p3.cuedTrack, null);
  assert.equal(p3.cuedSavedAt, null);
});

test('cuedSavedAt follows the queue: a replaced restored queue, a resumed queue played here', async (t) => {
  // The restored queue cleared and another one queued, nothing started: not the old stamp.
  const p = makePlayer({ storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(0, 3), idx: 1, savedAt: 1765000000000 }) }) });
  await p.settle();
  p.setQueue([]);
  p.addToQueue(rows(60, 2));
  await p.settle();
  assert.ok(p.cuedTrack && p.cuedTrack.id !== 't00001', 'another queue is cued');
  const saved = JSON.parse(p.storage.getItem('sb_queue')).savedAt;
  assert.ok(saved > 1765000000000);
  assert.equal(p.cuedSavedAt, saved, 'that queue\'s own save');
  // A resumed queue that played here and was parked back (radio took the output):
  // this browser's save, no longer the other device's.
  signedIn(t);
  const p2 = makePlayer({ server: withQueueEndpoint(makeServer(100), offerGet()) });
  p2.setOfferSurface(() => true);
  await flush();
  assert.equal(p2.resumeQueueOffer(), true);
  await p2.settle();
  assert.equal(p2.cuedSavedAt, 5e12);
  p2.setQueue(p2.queue, 1);                              // Play
  await p2.settle();
  p2.setTrackId(null);                                   // …parked: cued again, nothing loaded
  assert.equal(p2.cuedTrack, p2.queue[1]);
  assert.equal(p2.cuedSavedAt, JSON.parse(p2.storage.getItem('sb_queue')).savedAt);
  assert.notEqual(p2.cuedSavedAt, 5e12);
});
