// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// soniqboom/frontend/js/radio_session.js — the page's radio session, run
// against the REAL queue core (player_queue_harness.mjs) plus a fake server
// for /api/smart/station, /api/smart/not-this and /api/me/prefs: start, the
// refill threshold with ``exclude``, stop, the end when another list or a
// station plays (D10), Not this, and autoplay (the queue-end provider) on and off.
// Run: node --test tests/js/radio_session.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { makePlayer, rows, tid } from './player_queue_harness.mjs';

const RS = await import(resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js/radio_session.js'));
const { createRadioSession, excludeIds, stationUrl, seedLabel, REFILL_AT, EXCLUDE_MAX } = RS;

// The harness core + the few Player members the session uses beyond it.
function makeRig({ prefs = { autoplay: true } } = {}) {
  const p = makePlayer();
  const handlers = {};
  const fire = (ev, d) => (handlers[ev] || []).forEach((fn) => fn(d));
  // forward the core's events to the session's listeners
  const events = p.env.events;
  const push = events.push.bind(events);
  events.push = (e) => { const r = push(e); fire(e[0], e[1]); return r; };
  // (the harness's playTrack stub says no 'trackchange': the real one does)
  const plays = p.env.plays;
  const pushPlay = plays.push.bind(plays);
  plays.push = (id) => { const r = pushPlay(id); fire('trackchange', p.currentTrack); return r; };
  let next = 1000;
  const srv = { calls: [], prefs: { ...prefs }, fail: false, hold: null, empty: false };
  const fetchImpl = async (url, opts = {}) => {
    srv.calls.push({ url, opts });
    if (srv.hold) await srv.hold;
    const u = new URL(url, 'http://x');
    if (srv.holdStation && u.pathname === '/api/smart/station') await srv.holdStation;
    if (u.pathname === '/api/me/prefs') {
      if (opts.method === 'PUT') {
        if (srv.refusePrefs) return { ok: false, status: 503, json: async () => ({}) };
        Object.assign(srv.prefs, JSON.parse(opts.body)); return { ok: true, json: async () => srv.prefs };
      }
      const snap = { ...srv.prefs };
      if (srv.holdPrefsGet) await srv.holdPrefsGet;
      return { ok: true, json: async () => snap };
    }
    if (u.pathname === '/api/smart/not-this') return { ok: true, json: async () => ({ ok: true }) };
    if (u.pathname === '/api/smart/station') {
      if (srv.fail) return { ok: false, status: 500, json: async () => ({}) };
      const lim = Number(u.searchParams.get('limit') || 30);
      const kind = u.searchParams.get('kind');
      const seed = u.searchParams.get('seed');
      const tracks = [];
      if (kind === 'seed' && seed) tracks.push({ id: seed, title: 'seed' });
      if (!srv.empty && !(kind === 'seed' && srv.seedDry)) for (let i = 0; i < lim; i++) tracks.push({ id: tid(next++), title: 'R' + next });
      return { ok: true, json: async () => ({ kind, key: u.searchParams.get('key') || '', label: kind === 'library' ? 'Library Radio' : 'seed', tracks }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const player = {
    get queue() { return p.queue; }, get queueIdx() { return p.queueIdx; },
    get currentTrack() { return p.currentTrack; }, get currentTrackId() { return p.trackId; },
    get autoAhead() { return p.autoAhead; }, get stationMode() { return !!player._station; },
    get playing() { return !!player._playing; },
    setQueue: (...a) => p.setQueue(...a), addAllToQueue: (...a) => p.addAllToQueue(...a),
    clearAutoUpcoming: () => p.clearAutoUpcoming(), setRadioActive: (v) => p.setRadioActive(v),
    next: () => p.next(),
    on(ev, fn) { (handlers[ev] ||= []).push(fn); },
    _station: false, _playing: false,
  };
  const s = createRadioSession({ player, fetchImpl });
  return { p, s, srv, player, fire, stationCalls: () => srv.calls.filter((c) => c.url.startsWith('/api/smart/station')) };
}

test('helpers: label, exclude window, the address', () => {
  assert.equal(seedLabel({ title: 'Monty' }), 'like \u201cMonty\u201d');
  const q = Array.from({ length: 400 }, (_, i) => ({ id: 'x' + i }));
  const ex = excludeIds(q, 300);
  assert.equal(ex.length, EXCLUDE_MAX);
  assert.equal(ex[0], 'x300', 'the current track first');
  assert.ok(ex.includes('x399') && ex.includes('x299') && !ex.includes('x0'), 'what is lined up, then just before it');
  assert.deepEqual(excludeIds([{ id: 'a' }, { id: 'a' }, null, { id: 'b' }], 0), ['a', 'b']);
  const url = stationUrl({ kind: 'platform', key: 'chip:sid', scope: 'mine', q: '' }, { exclude: ['a', 'b'], limit: 30 });
  assert.equal(url, '/api/smart/station?kind=platform&key=chip%3Asid&scope=mine&limit=30&exclude=a%2Cb');
  assert.ok(stationUrl({ kind: 'library' }, { exclude: q.map((t) => t.id) }).length < 8000, 'stays under a proxy\'s URL limit');
});

test('a station starts: its first track plays, the rest are auto rows, radio active', async () => {
  const { p, s, stationCalls } = makeRig();
  const seen = [];
  s.onChange((d) => seen.push(d && d.label));
  assert.equal(await s.start({ kind: 'library' }), true);
  assert.equal(s.active, true);
  assert.equal(s.desc.label, 'Library Radio', 'the server\'s label');
  assert.equal(s.desc.origin, 'user');
  assert.equal(p.radioActive, true);
  assert.equal(p.queue.length, 40);
  assert.equal(p.queueIdx, 0);
  assert.equal(p.autoAhead, 39);
  assert.match(stationCalls()[0].url, /kind=library&limit=40$/);
  assert.deepEqual(seen, ['Library Radio']);
});

test('a seeded radio: the seed keeps playing, the mix lands behind it (seed left out)', async () => {
  const { p, s, stationCalls } = makeRig();
  p.setQueue(rows(0, 3), 1);
  await p.settle();
  const seed = p.currentTrack;
  assert.equal(await s.start({ kind: 'seed', seedTrack: seed }), true);
  assert.equal(p.trackId, seed.id, 'no restart');
  assert.equal(s.desc.label, 'like \u201cT1\u201d');
  assert.equal(p.queue.filter((t) => t.id === seed.id).length, 1, 'the seed once');
  const url = new URL(stationCalls()[0].url, 'http://x');
  assert.equal(url.searchParams.get('seed'), seed.id);
  assert.equal(url.searchParams.get('exclude'), [tid(2), tid(0)].join(','), 'queued ids left out, not the seed');
  assert.equal(p.autoAhead, 40, 'the seed + 40 asked: 40 behind it');
});

test('refill: only under the threshold, with the queued ids excluded', async () => {
  const { p, s, stationCalls } = makeRig();
  await s.start({ kind: 'library' });
  assert.equal(await s.maybeRefill(), 0, 'plenty ahead: no request');
  assert.equal(stationCalls().length, 1);
  // play on until fewer than REFILL_AT are ahead
  while (p.autoAhead >= REFILL_AT) p.next();
  await p.settle();
  // the trackchange that crossed the line asked already; let it land
  assert.equal(stationCalls().length, 2, 'one refill');
  const url = new URL(stationCalls()[1].url, 'http://x');
  const ex = url.searchParams.get('exclude').split(',');
  assert.equal(ex[0], p.currentTrack.id);
  assert.ok(ex.length > REFILL_AT && ex.length <= EXCLUDE_MAX);
  assert.ok(p.autoAhead >= REFILL_AT + 20, `refilled: ${p.autoAhead} ahead`);
  const ids = p.queue.map((t) => t.id);
  assert.equal(new Set(ids).size, ids.length, 'no track twice');
});

test('stop: inactive, the radio flag off, no more refills', async () => {
  const { p, s, stationCalls } = makeRig();
  await s.start({ kind: 'library' });
  assert.equal(s.stop(), true);
  assert.equal(s.active, false);
  assert.equal(p.radioActive, false);
  assert.equal(p.queue.length, 40, 'the queued tracks keep playing');
  while (p.autoAhead > 2) p.next();
  await p.settle();
  assert.equal(stationCalls().length, 1, 'no refill after Stop');
  assert.equal(s.stop(), false, 'twice: nothing');
});

test('the listener plays another list → the session ends (D10); a row of its own queue → it stays', async () => {
  const { p, s, player, fire } = makeRig();
  await s.start({ kind: 'library' });
  p.setQueue(p.queue, 5);                     // a click on a row of the radio's own queue
  await p.settle();
  assert.equal(s.active, true);
  p.setQueue(rows(500, 4), 0);                // an album
  await p.settle();
  assert.equal(s.active, false);
  assert.equal(p.radioActive, false);
  // a station start ends one too
  await s.start({ kind: 'library' });
  assert.equal(s.active, true);
  player._station = true;
  fire('trackchange', {});
  assert.equal(s.active, false);
});

test('a failed or empty start leaves no session (and an older session stays)', async () => {
  const { s, srv } = makeRig();
  srv.fail = true;
  assert.equal(await s.start({ kind: 'library' }), false);
  assert.equal(s.active, false);
  srv.fail = false;
  await s.start({ kind: 'library' });
  srv.empty = true;
  assert.equal(await s.start({ kind: 'deep' }), false);
  assert.equal(s.desc.kind, 'library');
  assert.equal(await s.start({ kind: 'platform' }), false, 'a platform needs its key');
  assert.equal(await s.start({ kind: 'nope' }), false);
});

test('Not this: POST for the playing track, then on to the next at once', async () => {
  const { p, s, srv } = makeRig();
  await s.start({ kind: 'library' });
  const was = p.currentTrack.id;
  assert.equal(s.notThis(), true);
  const post = srv.calls.find((c) => c.url === '/api/smart/not-this');
  assert.ok(post, 'posted');
  assert.equal(post.opts.method, 'POST');
  assert.deepEqual(JSON.parse(post.opts.body), { track_id: was });
  assert.notEqual(p.currentTrack.id, was, 'skipped');
});

test('autoplay on: the queue end starts a seeded session from the last track', async () => {
  const { p, s, stationCalls } = makeRig();
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  p.setQueueEndProvider(s.autoplayProvider);
  assert.equal(await p.queueEndStep(p.current), true);
  assert.equal(s.active, true);
  assert.equal(s.desc.origin, 'autoplay');
  assert.equal(s.desc.label, 'like \u201cT1\u201d');
  assert.equal(new URL(stationCalls()[0].url, 'http://x').searchParams.get('seed'), tid(1));
  assert.notEqual(p.currentTrack.id, tid(1), 'a new track plays');
  assert.equal(p.radioActive, true);
  assert.ok(p.autoAhead > REFILL_AT);
});

test('autoplay off (the pref read again at the end): nothing; the falsifying control', async () => {
  const { p, s, srv, stationCalls } = makeRig({ prefs: { autoplay: false } });
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  p.setQueueEndProvider(s.autoplayProvider);
  assert.equal(await p.queueEndStep(p.current), false);
  assert.equal(s.active, false);
  assert.equal(stationCalls().length, 0);
  assert.ok(srv.calls.some((c) => c.url === '/api/me/prefs'), 'read the pref');
  assert.equal(s.autoplay, false);
});

test('Turn off: the pref is saved false, the next queue end stops', async () => {
  const { p, s, srv } = makeRig();
  p.setQueue(rows(0, 1), 0);
  await p.settle();
  p.setQueueEndProvider(s.autoplayProvider);
  assert.equal(await p.queueEndStep(p.current), true);
  assert.equal(await s.setAutoplay(false), true);
  assert.equal(srv.prefs.autoplay, false);
  s.stop();
  p.clearAutoUpcoming();
  assert.equal(p.autoAhead, 0, 'the unplayed autoplay rows went');
  assert.equal(await p.queueEndStep(p.current), false);
});

test('a session that ran dry: the queue end asks for more of it (no new session)', async () => {
  const { p, s } = makeRig();
  await s.start({ kind: 'library' });
  const d = s.desc;
  while (p.queueIdx < p.queue.length - 1) { p.setQueue(p.queue, p.queue.length - 1); }
  await p.settle();
  p.setQueueEndProvider(s.autoplayProvider);
  const len = p.queue.length;
  assert.equal(await p.queueEndStep(p.current), true);
  assert.equal(s.desc.kind, d.kind);
  assert.equal(s.desc.origin, 'user');
  assert.ok(p.queue.length > len);
});

test('a station plays: autoplay does nothing', async () => {
  const { p, s, player, stationCalls } = makeRig();
  p.setQueue(rows(0, 1), 0);
  await p.settle();
  player._station = true;
  assert.equal(await s.autoplayProvider(p.current, {}), null);
  assert.equal(stationCalls().length, 0);
});

test('the queue changed while autoplay asked: it gives nothing and starts no session', async () => {
  const { p, s, srv } = makeRig();
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  // (a) while the pref is read
  let release; srv.hold = new Promise((r) => { release = r; });
  let ask = s.autoplayProvider(p.current, {});
  p.setQueue(rows(500, 3), 0);                 // the listener played an album meanwhile
  srv.hold = null; release();
  assert.equal(await ask, null);
  assert.equal(s.active, false);
  assert.equal(p.radioActive, false);
  // (b) while the mix is fetched
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  srv.holdStation = new Promise((r) => { release = r; });
  ask = s.autoplayProvider(p.current, {});
  await new Promise((r) => setImmediate(r));
  p.setQueue(rows(600, 3), 0);
  srv.holdStation = null; release();
  assert.equal(await ask, null);
  assert.equal(s.active, false);
  assert.equal(p.radioActive, false);
});

test('an aborted autoplay ask (the player gave up) commits nothing', async () => {
  const { p, s } = makeRig();
  p.setQueue(rows(0, 1), 0);
  await p.settle();
  const ac = new AbortController();
  const ask = s.autoplayProvider(p.current, { signal: ac.signal });
  ac.abort();
  assert.equal(await ask, null);
  assert.equal(s.active, false);
});

test('a seeded mix with nothing new left goes on with Library Radio (refill and autoplay); the label stays', async () => {
  const { p, s, srv, stationCalls } = makeRig();
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  await s.start({ kind: 'seed', seedTrack: p.currentTrack });
  srv.seedDry = true;                          // everything like the seed is queued now
  const n = stationCalls().length;
  assert.ok(await s.maybeRefill(true) > 0);
  const kinds = stationCalls().slice(n).map((c) => new URL(c.url, 'http://x').searchParams.get('kind'));
  assert.deepEqual(kinds, ['seed', 'library']);
  assert.equal(s.desc.kind, 'seed');
  assert.equal(s.desc.label, 'like \u201cT1\u201d');
  // autoplay from a fresh queue end: the same fallback
  s.stop();
  p.setQueue(rows(700, 1), 0);
  await p.settle();
  p.setQueueEndProvider(s.autoplayProvider);
  const m = stationCalls().length;
  assert.equal(await p.queueEndStep(p.current), true);
  assert.deepEqual(stationCalls().slice(m).map((c) => new URL(c.url, 'http://x').searchParams.get('kind')), ['seed', 'library']);
  assert.equal(s.desc.origin, 'autoplay');
});

test('a seeded start that fails still ends the session before it (its queue is gone)', async () => {
  const { p, s, srv } = makeRig();
  await s.start({ kind: 'deep' });
  assert.equal(s.desc.kind, 'deep');
  srv.fail = true;
  const other = { id: tid(900), title: 'Other' };
  assert.equal(await s.start({ kind: 'seed', seedTrack: other }), false);
  assert.equal(p.trackId, tid(900), 'the seed plays');
  assert.equal(s.active, false, 'the Deep cuts session is over');
  assert.equal(p.radioActive, false);
  const n = srv.calls.length;
  srv.fail = false;
  assert.equal(await s.maybeRefill(true), 0, 'no refill for the old session');
  assert.equal(srv.calls.length, n);
});

test('a start overtaken by a newer one → null (not a failure)', async () => {
  const { s, srv } = makeRig();
  let release; srv.holdStation = new Promise((r) => { release = r; });
  const a = s.start({ kind: 'library' });
  await new Promise((r) => setImmediate(r));
  srv.holdStation = null;
  const b = s.start({ kind: 'deep' });
  release();
  assert.equal(await a, null);
  assert.equal(await b, true);
  assert.equal(s.desc.kind, 'deep');
});

test('autoplay pref: a change the server refused holds on this page; a read under way loses to a change', async () => {
  const { s, srv } = makeRig({ prefs: { autoplay: true } });
  srv.refusePrefs = true;
  assert.equal(await s.setAutoplay(false), false);
  assert.equal(await s.loadPrefs(), false, 'the server still says true: the refused off holds');
  srv.refusePrefs = false;
  assert.equal(await s.setAutoplay(true), true);
  assert.equal(await s.loadPrefs(), true);
  // a read in flight while the listener changes it
  let release; srv.holdPrefsGet = new Promise((r) => { release = r; });
  const reading = s.loadPrefs();
  await new Promise((r) => setImmediate(r));
  srv.holdPrefsGet = null;
  await s.setAutoplay(false);
  release();
  assert.equal(await reading, false, 'the older read does not flip it back');
  assert.equal(s.autoplay, false);
  // another account: its own value
  srv.prefs.autoplay = true;
  srv.refusePrefs = true;
  await s.setAutoplay(false);
  srv.refusePrefs = false;
  assert.equal(await s.resetPrefs(), true);
});

test('the queue ends with nothing more (continued:false) → the session ends', async () => {
  const { p, s, srv } = makeRig();
  await s.start({ kind: 'library' });
  p.setQueueEndProvider(async () => null);
  srv.empty = true;                            // (its refill finds nothing more)
  p.setQueue(p.queue, p.queue.length - 1);
  await p.settle();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  assert.equal(s.active, true);
  await p.queueEndStep(p.current);
  assert.equal(s.active, false);
  assert.equal(p.radioActive, false);
});

test('Not this with none of the session ahead: the refill lands first, never back to the top', async () => {
  const { p, s, srv } = makeRig();
  await s.start({ kind: 'library' });
  srv.empty = true;                            // (the refill on the way there finds nothing)
  p.setQueue(p.queue, p.queue.length - 1);     // the last of its rows
  await p.settle();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  srv.empty = false;
  assert.equal(p.autoAhead, 0);
  const lastId = p.trackId;
  let release; srv.holdStation = new Promise((r) => { release = r; });
  assert.equal(s.notThis(), true);
  await new Promise((r) => setImmediate(r));
  assert.equal(p.trackId, lastId, 'waits for the refill');
  srv.holdStation = null; release();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  assert.notEqual(p.trackId, lastId);
  assert.notEqual(p.queueIdx, 0, 'not the top of the queue');
  assert.equal(p.queueIdx, 40, 'the first refilled row');
});

test('freshRows: another copy of a queued song (duplicate_group_id) or a repeat in the batch never comes', () => {
  const { freshRows } = RS;
  const queue = [{ id: 'mp3a', duplicate_group_id: 'g1' }, { id: 'solo' }];
  const res = { tracks: [
    { id: 'flaca', duplicate_group_id: 'g1' },   // the queued song, another file
    { id: 'solo' },                               // queued id
    { id: 'x1', duplicate_group_id: 'g2' },
    { id: 'x2', duplicate_group_id: 'g2' },       // second copy within the batch
    { id: 'plain' }, { id: 'plain' },
  ] };
  assert.deepEqual(freshRows(res, queue).map((t) => t.id), ['x1', 'plain']);
  assert.deepEqual(freshRows(null, queue), []);
  assert.deepEqual(freshRows({ tracks: [{ id: 'a' }] }, null).map((t) => t.id), ['a']);
});
