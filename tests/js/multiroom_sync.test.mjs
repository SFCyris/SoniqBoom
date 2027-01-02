// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The multi-room slave engine (soniqboom/frontend/js/multiroom/sync.js), run
// outside a browser with a fake clock, a fake <audio> whose position follows
// the clock, and a fake WebSocket:
//  - drift correction: a real step (a 1.5 s stall) and a calibration that sees
//    more than 1 s of desync are corrected within a few samples, while single
//    spikes are still ignored;
//  - the client id is per tab; a duplicated tab (which copies sessionStorage)
//    takes a fresh one, and so does a socket the server closed because another
//    tab took its id;
//  - a master that rejoins a room that had lost it restarts the members.
// Run: node --test tests/js/multiroom_sync.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(process.env.SB_SYNC_JS || resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/multiroom/sync.js'), 'utf8');

const STEP_MS = 500;                  // one master state_update per half second

function storage(map) {
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

// BroadcastChannel between the tabs of one test: delivered on flush(), never
// to the sender (like the real one, which is asynchronous).
function channelBus() {
  const chans = [], queue = [];
  class FakeBC {
    constructor(name) { this.name = name; this.onmessage = null; chans.push(this); }
    postMessage(data) {
      for (const c of chans) {
        if (c !== this && c.name === this.name) queue.push(() => c.onmessage && c.onmessage({ data: structuredClone(data) }));
      }
    }
  }
  const flush = () => { while (queue.length) queue.shift()(); };
  return { FakeBC, flush };
}

const settle = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

function load({ session = new Map(), local = new Map(), bus = null } = {}) {
  const clock = { now: 1_000_000 };
  const timers = [];
  const setT = (fn, ms) => { const t = { at: clock.now + (ms || 0), fn, live: true }; timers.push(t); return t; };
  const clearT = (t) => { if (t) t.live = false; };
  const sockets = [];
  class FakeWS {
    static CONNECTING = 0; static OPEN = 1; static CLOSED = 3;
    constructor(url) { this.url = url; this.sent = []; this.L = {}; this.readyState = 0; sockets.push(this); }
    addEventListener(ev, fn) { (this.L[ev] ||= []).push(fn); }
    send(s) { this.sent.push(JSON.parse(s)); }
    close() { this.readyState = 3; }
    fire(ev, arg) { (this.L[ev] || []).slice().forEach((f) => f(arg)); }
    open() { this.readyState = 1; this.fire('open'); }
    serverClose(code) { this.readyState = 3; this.fire('close', { code }); }
  }
  // The master's position follows the clock from t0; the slave's audio is the
  // master's position plus a lead (offsetMs; negative = behind) that only a
  // seek or a playbackRate != 1 changes, plus a one-sample measurement spike.
  const env = { t0: clock.now, offsetMs: 0, spikeMs: 0, seeks: [] };
  const masterPos = () => (clock.now - env.t0) / 1000;
  const audio = {
    playbackRate: 1, paused: false,
    get currentTime() { return masterPos() + (env.offsetMs + env.spikeMs) / 1000; },
    set currentTime(v) { env.seeks.push(v); env.offsetMs = (v - masterPos()) * 1000; },
    pause() { this.paused = true; }, play() { this.paused = false; return Promise.resolve(); },
  };
  const Player = { audio, currentTrackId: 't1', stationMode: false, currentTrack: { id: 't1' } };
  const body = SRC
    .replace(/^import \{ Player \} from '\.\.\/player\.js';$/m, '')
    .replace(/^export const Sync = new SyncEngine\(\);\s*$/m, 'return SyncEngine;');
  const SyncEngine = new Function(
    'Player', 'navigator', 'window', 'localStorage', 'sessionStorage', 'Date', 'WebSocket', 'location',
    'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'BroadcastChannel', body,
  )(Player, { userAgent: 'node', platform: 'Linux', maxTouchPoints: 0 }, {}, storage(local), storage(session),
    { now: () => clock.now }, FakeWS, { protocol: 'http:', host: 'test' }, setT, clearT, setT, clearT,
    bus ? bus.FakeBC : undefined);
  const run = (ms) => {
    clock.now += ms;
    for (;;) {
      const t = timers.filter((x) => x.live && x.at <= clock.now).sort((a, b) => a.at - b.at)[0];
      if (!t) break;
      t.live = false;
      t.fn();
    }
  };
  return { SyncEngine, clock, env, audio, sockets, run };
}

// A slave past its post-barrier grace, fed one fresh master sample per step.
function slave(opts) {
  const h = load(opts);
  const s = new h.SyncEngine();
  s.role = 'slave';
  s._graceUntil = 0;
  const sample = ({ spikeMs = 0 } = {}) => {
    // playbackRate nudges move the slave relative to the master
    h.env.offsetMs += (h.audio.playbackRate - 1) * STEP_MS;
    h.clock.now += STEP_MS;
    h.env.spikeMs = spikeMs;
    const now = h.clock.now;
    s._evaluateDrift({ trackId: 't1', playing: true, position: (now - h.env.t0) / 1000,
                       sampledAtServer: now, ts: now });
    h.env.spikeMs = 0;
  };
  return { ...h, s, sample };
}

const calibrate = (x) => { for (let i = 0; i < 3; i++) x.sample(); assert.notEqual(x.s._driftBaseline, null); };

test('a 1.5 s stall is corrected by a hard seek within a few samples', () => {
  const x = slave();
  calibrate(x);
  for (let i = 0; i < 5; i++) x.sample();
  assert.equal(x.env.seeks.length, 0);
  x.env.offsetMs = -1500;                          // the slave stalled: 1.5 s behind
  let n = 0;
  while (x.env.seeks.length === 0 && n < 10) { x.sample(); n++; }
  assert.equal(x.env.seeks.length, 1, 'never seeked: the step was dropped as an outlier forever');
  assert.ok(n <= 5, `seek took ${n} samples`);
  for (let i = 0; i < 6; i++) x.sample();          // and it stays in step afterwards
  assert.ok(Math.abs(x.env.offsetMs) < 20, `left ${x.env.offsetMs} ms off`);
  assert.ok(Math.abs(x.s.lastDrift) < 20, `drift shows ${x.s.lastDrift} ms`);
});

test('a calibration that sees more than 1 s of desync corrects it instead of calling it the zero', () => {
  for (const lead of [1200, -1800, 3000]) {
    const x = slave();
    x.env.offsetMs = lead;                         // out of step from the start
    calibrate(x);
    assert.equal(x.s._driftBaseline, 0, 'an implausible baseline is not a platform offset');
    let n = 0;
    while (x.env.seeks.length === 0 && n < 10) { x.sample(); n++; }
    assert.equal(x.env.seeks.length, 1, `lead ${lead}: never corrected`);
    assert.ok(n <= 3, `lead ${lead}: seek took ${n} samples`);
    x.sample();
    assert.ok(Math.abs(x.env.offsetMs) < 20, `lead ${lead}: left ${x.env.offsetMs} ms off`);
  }
});

test('a plausible baseline (a platform offset) is still learned and not chased', () => {
  const x = slave();
  x.env.offsetMs = 400;                            // e.g. Safari's currentTime lag
  calibrate(x);
  assert.ok(Math.abs(x.s._driftBaseline - 400) < 1);
  for (let i = 0; i < 10; i++) x.sample();
  assert.equal(x.env.seeks.length, 0);
  assert.equal(x.audio.playbackRate, 1);
  assert.ok(Math.abs(x.s.lastDrift) < 1);
});

test('single spikes, and two in a row, are still ignored; a step after them is still corrected', () => {
  const x = slave();
  calibrate(x);
  for (let i = 0; i < 4; i++) x.sample();
  const spikes = [[1500], [-1200], [900, 900], [2000, -2000, 2000], [1500, -1500, 1500, -1500]];
  for (const run of spikes) {
    for (const spikeMs of run) {
      x.sample({ spikeMs });
      assert.equal(x.env.seeks.length, 0, `spike run ${run} seeked`);
      assert.equal(x.audio.playbackRate, 1, `spike run ${run} nudged the rate`);
      assert.ok(Math.abs(x.s.lastDrift) < 20, `spike run ${run} moved the estimate to ${x.s.lastDrift}`);
    }
    x.sample();
    x.sample();
  }
  x.env.offsetMs = 1500;                           // now a real step (ahead)
  let n = 0;
  while (x.env.seeks.length === 0 && n < 10) { x.sample(); n++; }
  assert.equal(x.env.seeks.length, 1);
  assert.ok(n <= 5, `seek took ${n} samples`);
});

test('a seek that lands 900 ms off target is still corrected (by rate), not left showing locked', () => {
  const x = slave();
  calibrate(x);
  x.env.offsetMs = 3000;                           // a 3 s step: a tier-3 seek once it is believed...
  const real = Object.getOwnPropertyDescriptor(x.audio, 'currentTime').set;
  let first = true;
  Object.defineProperty(x.audio, 'currentTime', {
    get: Object.getOwnPropertyDescriptor(x.audio, 'currentTime').get,
    set(v) { real.call(this, first ? v - 0.9 : v); first = false; },   // ...that lands 900 ms behind
    configurable: true,
  });
  let n = 0;
  while (x.env.seeks.length === 0 && n < 10) { x.sample(); n++; }
  assert.equal(x.env.seeks.length, 1);
  assert.ok(n <= 3, `seek took ${n} samples`);
  assert.ok(Math.abs(x.env.offsetMs + 900) < 1);
  let m = 0;
  while (Math.abs(x.s.lastDrift + 900) >= 50 && m < 10) { x.sample(); m++; }
  assert.ok(m <= 3, `the estimate still shows ${x.s.lastDrift} ms ${m} samples after a seek that missed by 900 ms`);
  assert.ok(x.audio.playbackRate > 1, 'closing the gap: the rate speeds up');
  assert.equal(x.env.seeks.length, 1, 'a 900 ms remainder is rate-corrected, not seeked again');
});

test('one spike among the calibration samples neither becomes the baseline nor causes a seek', () => {
  for (const [base, spikes] of [[0, [0, 0, 8000]], [0, [0, 3600, 0]], [400, [8000, 0, 0]]]) {
    const x = slave();
    x.env.offsetMs = base;
    for (const sp of spikes) x.sample({ spikeMs: sp });
    assert.ok(Math.abs(x.s._driftBaseline - base) < 1, `${spikes}: baseline ${x.s._driftBaseline}`);
    for (let i = 0; i < 8; i++) x.sample();
    assert.equal(x.env.seeks.length, 0, `${spikes}: seeked`);
    assert.equal(x.audio.playbackRate, 1, `${spikes}: nudged the rate`);
  }
});

test('a spike right after a hard seek does not cause a second seek', () => {
  for (const spikeMs of [1100, -2600, 3000]) {
    const x = slave();
    calibrate(x);
    x.env.offsetMs = -3000;
    let n = 0;
    while (x.env.seeks.length === 0 && n < 10) { x.sample(); n++; }
    assert.equal(x.env.seeks.length, 1);
    x.sample({ spikeMs });                          // the noisiest reading: right after the seek
    for (let i = 0; i < 8; i++) x.sample();
    assert.equal(x.env.seeks.length, 1, `spike ${spikeMs} after a seek seeked again`);
    assert.ok(Math.abs(x.env.offsetMs) < 20);
  }
});

// ── client id ────────────────────────────────────────────────────────────

test('the client id is per tab: kept across a reload, a second tab gets its own', () => {
  const local = new Map();
  const tab1 = new Map();
  const a = new (load({ session: tab1, local }).SyncEngine)();
  const reload = new (load({ session: tab1, local }).SyncEngine)();
  const b = new (load({ session: new Map(), local }).SyncEngine)();
  assert.equal(reload.clientId, a.clientId, 'a reload rejoins under the same id');
  assert.notEqual(b.clientId, a.clientId, 'two tabs, two ids');
});

test('an id older builds kept in localStorage moves to the first tab only', () => {
  const local = new Map([['sb_mr_client_id', 'legacy-id']]);
  const a = new (load({ session: new Map(), local }).SyncEngine)();
  const b = new (load({ session: new Map(), local }).SyncEngine)();
  assert.equal(a.clientId, 'legacy-id');
  assert.notEqual(b.clientId, 'legacy-id');
  assert.equal(local.has('sb_mr_client_id'), false);
});

test('a duplicated tab (sessionStorage copied) takes a fresh id; the original and a reload keep theirs', async () => {
  const bus = channelBus();
  const a = load({ session: new Map([['sb_mr_client_id', 'orig-id']]), bus });
  const orig = new a.SyncEngine();
  a.run(200);                                      // the original's own probe: nobody else has the id
  await settle();
  assert.equal(orig.clientId, 'orig-id');
  const copySession = new Map([['sb_mr_client_id', 'orig-id']]);
  const b = load({ session: copySession, bus });
  const copy = new b.SyncEngine();
  bus.flush();                                     // the copy asks, the original answers
  bus.flush();
  b.run(200);
  await settle();
  assert.notEqual(copy.clientId, 'orig-id');
  assert.equal(copySession.get('sb_mr_client_id'), copy.clientId);
  assert.equal(orig.clientId, 'orig-id');
  // The copy's hello carries its own id.
  const p = copy.connect({ roomId: 'r1', roomName: 'R', role: 'slave', label: 'L' });
  await settle();
  b.sockets[0].open();
  await p;
  assert.equal(b.sockets[0].sent[0].client_id, copy.clientId);
  assert.equal(b.sockets[0].sent[0].id_per_tab, true);
  // A reload of the original (its old page gone, so nobody answers) keeps the id.
  const c = load({ session: new Map([['sb_mr_client_id', 'reload-id']]), bus });
  const reloaded = new c.SyncEngine();
  bus.flush();
  c.run(200);
  await settle();
  assert.equal(reloaded.clientId, 'reload-id');
});

test('a socket replaced by another tab with the same id reconnects under a fresh id; a stale socket is ignored', async () => {
  const session = new Map([['sb_mr_client_id', 'dup-id']]);    // a copy the probe could not see
  const h = load({ session });
  const s = new h.SyncEngine();
  const p = s.connect({ roomId: 'r1', roomName: 'R', role: 'slave', label: 'L' });
  await settle();
  h.sockets[0].open();
  await p;
  assert.equal(h.sockets[0].sent[0].type, 'hello');
  assert.equal(h.sockets[0].sent[0].client_id, 'dup-id');
  h.sockets[0].serverClose(4409);                  // the server gave the id to the other tab
  h.run(1000);                                     // reconnect backoff
  assert.equal(h.sockets.length, 2);
  h.sockets[1].open();
  const hello = h.sockets[1].sent.find((m) => m.type === 'hello');
  assert.notEqual(hello.client_id, 'dup-id');
  assert.equal(session.get('sb_mr_client_id'), hello.client_id, 'a reload keeps the fresh id');
  // An ordinary drop reconnects under the same id.
  h.sockets[1].serverClose(1006);
  h.run(1000);
  h.sockets[2].open();
  assert.equal(h.sockets[2].sent.find((m) => m.type === 'hello').client_id, hello.client_id);
  // A socket this engine already replaced (a second connect()) closing later
  // must neither reconnect nor change the id.
  const p2 = s.connect({ roomId: 'r1', roomName: 'R', role: 'slave', label: 'L' });
  await settle();
  h.sockets[3].open();
  await p2;
  h.sockets[2].serverClose(4409);
  h.run(20000);
  assert.equal(h.sockets.length, 4, 'a stale socket reconnected');
  assert.equal(s.clientId, hello.client_id);
  assert.equal(s.ws, h.sockets[3]);
});

test('a master back in a room that had lost it restarts the members where it is now', async () => {
  const h = load();
  const s = new h.SyncEngine();
  const p = s.connect({ roomId: 'r1', roomName: 'R', role: 'master', label: 'L' });
  await settle();
  h.sockets[0].open();
  await p;
  const welcome = (extra) => h.sockets.at(-1).fire('message', { data: JSON.stringify({
    type: 'welcome', your_role: 'master', client_id: s.clientId, room_id: 'r1', room_name: 'R',
    master_id: s.clientId, clients: [], last_state: null, ...extra }) });
  welcome({ master_was_vacant: true });            // created the room: nothing to restart
  assert.equal(h.sockets[0].sent.filter((m) => m.type === 'play_at').length, 0);
  // The room dropped this master (a stalled send) and paused the members;
  // it reconnects and is master again while still playing.
  h.sockets[0].serverClose(4408);
  h.run(1000);
  h.sockets[1].open();
  h.clock.now += 5000;                             // the track kept playing here
  const pos = h.audio.currentTime;
  welcome({ master_was_vacant: true });
  const playAt = h.sockets[1].sent.find((m) => m.type === 'play_at');
  assert.ok(playAt, 'the members were left paused');
  assert.ok(playAt.serverEpochMs > h.clock.now);
  const lead = (playAt.serverEpochMs - h.clock.now) / 1000;
  assert.ok(Math.abs(playAt.positionAtStart - (pos + lead)) < 0.001, 'the members start where this device will be');
  assert.ok(h.sockets[1].sent.some((m) => m.type === 'state_update'));
  // A rejoin that kept the master (its older socket was still open) restarts nothing.
  h.sockets[1].serverClose(1006);
  h.run(2000);
  h.sockets[2].open();
  welcome({ master_was_vacant: false });
  assert.equal(h.sockets[2].sent.filter((m) => m.type === 'play_at').length, 0);
});

// ── Leave while a (re)connect is under way ─────────────────────────────────

const hellos = (h) => h.sockets.flatMap((w) => w.sent).filter((m) => m.type === 'hello').length;

test('leaving during a reconnect does not rejoin when its socket opens', async () => {
  const h = load();
  const s = new h.SyncEngine();
  const p = s.connect({ roomId: 'room', roomName: 'R', role: 'slave', label: 'L' }).catch(() => {});
  await settle();
  h.sockets[0].open();
  await settle();
  assert.equal(hellos(h), 1);
  h.sockets[0].serverClose(1006);               // the network dropped
  h.run(60_000);                                // … the reconnect starts
  await settle();
  assert.equal(h.sockets.length, 2);
  s.close();                                    // Leave, while it connects
  assert.equal(h.sockets[1].readyState, 3);     // (that socket is closed too)
  h.sockets[1].open();                          // … and opens all the same
  await settle();
  assert.equal(hellos(h), 1, 'no hello from the left tab');
  assert.equal(h.sockets[1].readyState, 3);
  h.sockets[1].serverClose(1006);
  h.run(120_000);
  assert.equal(h.sockets.length, 2, 'and no further reconnect');
  void p;
});

test('leave, then join again at once: the old socket changes nothing', async () => {
  const h = load();
  const s = new h.SyncEngine();
  const p = s.connect({ roomId: 'room', roomName: 'R', role: 'slave', label: 'L' }).catch(() => {});
  await settle();
  h.sockets[0].open();
  await settle();
  s.close();
  const q = s.connect({ roomId: 'room2', roomName: 'R', role: 'slave', label: 'L' }).catch(() => {});
  await settle();
  await settle();
  const cur = h.sockets.at(-1);
  h.sockets[0].serverClose(1000);               // the old one's close arrives late
  cur.open();
  await settle();
  assert.equal(cur.readyState, 1);
  assert.equal(cur.sent.filter((m) => m.type === 'hello').length, 1);
  h.run(5_000);
  assert.equal(h.sockets.length, 2, 'one new socket, no reconnect for the old');
  void p; void q;
});
