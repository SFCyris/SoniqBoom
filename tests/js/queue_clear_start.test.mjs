// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// A start still awaiting when the queue is cleared, or when the entry being
// started is removed (UX6 defect 2): the start is over at once — the bar stops
// saying "Starting…", nothing plays the removed track later (no late source,
// no render recovery, no retry) — and a newer start supersedes it.  The real
// queue-core (player_queue_harness) and render-core (render_core_harness)
// regions of player.js; playTrack's own awaits are checked in its source.
// Run: node --test tests/js/queue_clear_start.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { makePlayer, rows, tid, makeServer as makeQueueServer, makeStorage } from './player_queue_harness.mjs';
import { makeCore, makeServer } from './render_core_harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const PLAYER = readFileSync(process.env.SB_PLAYER_JS
  || resolve(HERE, '../../soniqboom/frontend/js/player.js'), 'utf8');

// ── queue-core: the clear and the removal end the start ──────────────────────
test('clearing the queue ends a start of its entry', () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 0);
  assert.equal(p.abandons, 0);
  p.setQueue([], 0);
  assert.equal(p.abandons, 1, 'setQueue([]) must end the start still awaiting');
});

test('removing the only (playing) entry ends its start', () => {
  const p = makePlayer();
  p.setQueue(rows(0, 1), 0);
  p.removeFromQueue(0);
  assert.equal(p.queue.length, 0);
  assert.equal(p.abandons, 1);
});

test('removing the playing entry with others left starts the next one (a newer start)', () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 0);
  const plays = p.env.plays.length;
  p.removeFromQueue(0);
  assert.equal(p.abandons, 0, 'superseded by the next start, not abandoned');
  assert.equal(p.env.plays.length, plays + 1);
  assert.equal(p.env.plays.at(-1), tid(1));
});

test('removing another entry, or clearing while a station plays, leaves the start alone', () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 0);
  p.removeFromQueue(2);
  assert.equal(p.abandons, 0);
  p.setExtAudio(true);                  // the phone's radio owns the output
  p.setQueue([], 0);
  assert.equal(p.abandons, 0, 'the station plays on: nothing of a start to end');
});

// ── render-core: what ending the start does ─────────────────────────────────
test('an abandoned start stops saying "Starting…" at once and never plays later', async () => {
  const srv = makeServer([{ state: 'rendering' }, { state: 'rendering' }, { state: 'complete' }]);
  const c = makeCore({ server: srv });
  assert.equal(typeof c._abandonStart, 'function', 'player.js has no _abandonStart');
  const t = { id: 'a1', title: 'Intro', format: 'TFMX', duration: 0 };
  const seq = c.startPending(t);
  c.audio.src = '/api/stream/a1';
  let gaveUp = 0;
  c._startRenderRecovery(t, seq, () => { gaveUp++; });   // waiting for the render
  await c.tick();
  assert.equal(c.starting, true);
  c.audio.removeAttribute('src');                         // (what the queue clear does)
  const loads = c.audio.loads;
  c._abandonStart();
  assert.equal(c.audio.loads, loads + 1, 'load(): the stream request of the removed track ends');
  assert.equal(c.starting, false);
  assert.deepEqual(c.env.events.filter(([n]) => n === 'startingchange').at(-1),
                   ['startingchange', { starting: false }]);
  assert.equal(c.seq, seq + 1, 'every await of that start sees a newer start');
  assert.equal(c.env.badge.shown, false);
  assert.equal(c.cancelled, false, 'Play does not start the removed track again');
  await c.run();
  assert.equal(c.audio.plays, 0, 'the render finishing later must not start the removed track');
  assert.equal(c.audio.src, '');
  assert.equal(gaveUp, 0, 'and no failure is reported for it');
  assert.equal(c.env.events.filter(([n]) => n === 'startfailed').length, 0);
});

test('an abandoned start whose transcode retry is running is never reported failed', async () => {
  const c = makeCore({ server: makeServer([{}]) });
  const t = { id: 'f1', title: 'Flac', format: 'FLAC', duration: 100 };
  const seq = c.startPending(t);
  c._codecRetryBegin(seq);
  c._abandonStart();
  assert.equal(c.starting, false);
  c._codecRetryEnd(seq, false);
  await c.run();
  assert.equal(c.env.events.filter(([n]) => n === 'startfailed').length, 0);
});

// ── playTrack: every await is followed by the superseded check ──────────────
test('playTrack gives up after each await once a newer start (or a clear) came', () => {
  const a = PLAYER.indexOf('  async function playTrack(track, opts = {}) {');
  const b = PLAYER.indexOf('\n  }\n', PLAYER.indexOf('_reportPlayFailure(track, title, err, attempt);', a));
  assert.ok(a > 0 && b > a, 'playTrack not found');
  const body = PLAYER.slice(a, b);
  for (const wait of ['await ctx.resume()', 'await _endlessOk(track)', 'await _waitForBuffer(']) {
    const at = body.indexOf(wait);
    assert.ok(at > 0, `${wait} not found`);
    const next = body.slice(at, at + 500);
    assert.match(next, /if \(attempt !== _playSeq\) return;/, `no superseded check after ${wait}`);
  }
});

// ── around it ───────────────────────────────────────────────────────────────
test('clearing the queue keeps the "Resume the queue from …?" offer good', async () => {
  globalThis.window = { __sbAuth: { user: { id: 'u' } }, addEventListener() {} };
  try {
    const pq = { ids: [tid(7), tid(8)], current_index: 0, position: 0, changed: 5e9, changed_by: 'DSub' };
    const srv = makeQueueServer(100);
    const base = srv.fetch;
    srv.fetch = async (url, opts = {}) => (url === '/api/me/play-queue'
      ? { ok: true, status: 200, json: async () => pq } : base(url, opts));
    const p = makePlayer({ server: srv,
      storage: makeStorage({ sb_queue: JSON.stringify({ tracks: rows(0, 3), idx: 1, savedAt: 1 }) }) });
    await p.settle();
    await p._offerServerQueue();
    assert.ok(p.queueOffer, 'the offer is open');
    p.setQueue([], 0);                                    // Clear (queue panel, the phone)
    assert.equal(p.resumeQueueOffer(), true, 'Resume still takes the other device\'s queue');
    await p.settle();
    assert.deepEqual(p.ids(), [tid(7), tid(8)]);
  } finally {
    delete globalThis.window;
  }
});

test('a late error of a source the queue clear took away is not retried or reported', () => {
  const i = PLAYER.indexOf("audio.addEventListener('error', () => {");
  assert.ok(i > 0);
  const body = PLAYER.slice(i, PLAYER.indexOf('\n  });\n', i));
  const guard = body.indexOf("if (!audio.getAttribute('src')) return;");
  assert.ok(guard > 0, 'no guard for an element without a source');
  assert.ok(guard < body.indexOf('_codecRetryBegin('), 'before the transcode retry');
  assert.ok(guard < body.indexOf('_waitServerRestart('), 'before the restart wait');
});

// ── nothing loaded after a clear: the same track added again + Play plays (UX8 P10) ──
// The emptied queue let go of the element's source but kept ``trackId``, so
// playPause's "no source" branch (cur && trackId !== cur.id) took the same
// track, added again, for the one loaded: Play did nothing.
test('clearing the queue forgets the loaded track: the same track added again is cued for Play', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 1);
  await p.settle();
  assert.equal(p.trackId, tid(1));
  p.setAudioSrc('/api/stream/' + tid(1));
  p.setQueue([], 0);                                       // Clear
  assert.equal(p.trackId, null, 'nothing loaded');
  assert.equal(p.currentTrack, null);
  p.addToQueue(rows(1, 1)[0]);                             // the same track again
  assert.equal(p.cuedTrack && p.cuedTrack.id, tid(1), 'Play (playPause\'s own test) starts it');
});

test('removing the last (playing) entry forgets it too; a station clear leaves the loaded track alone', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 1), 0);
  await p.settle();
  p.setAudioSrc('/api/stream/' + tid(0));
  p.removeFromQueue(0);
  assert.equal(p.trackId, null);
  p.addToQueue(rows(0, 1)[0]);
  assert.equal(p.cuedTrack && p.cuedTrack.id, tid(0));
  const q = makePlayer();
  q.setQueue(rows(0, 2), 0);
  await q.settle();
  q.setExtAudio(true);                                     // the phone's radio owns the output
  q.setQueue([], 0);
  assert.equal(q.trackId, tid(0), 'a station plays on: the queue clear clears the queue only');
});

test('playPause\'s "no source" branch starts the queue\'s entry only when trackId is not it', () => {
  const i = PLAYER.indexOf('  async function playPause() {');
  const body = PLAYER.slice(i, PLAYER.indexOf('\n  }\n', i));
  assert.match(body, /if \(cur && trackId !== cur\.id\) \{/);
  const sq = PLAYER.slice(PLAYER.indexOf('  function setQueue(tracks, startIdx = 0, opts = {}) {'));
  assert.match(sq.slice(0, 2500), /_abandonStart\(\);[^\n]*\n\s*_forgetLoaded\(\);/);
});
