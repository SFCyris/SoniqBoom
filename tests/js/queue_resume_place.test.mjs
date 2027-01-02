// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The place a paused entry was left at survives a reload (player.js
// ``sb_queue_pos``): Play resumes it there, ``cuedSec`` says it (Home's resume
// card — its bar and "n left"), and the server save keeps it.  Before this a
// reload cued the entry at 0 ("4:00 left", 0 % bar after pause + reload).
// Run: node --test tests/js/queue_resume_place.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { makePlayer, makeStorage, rows, tid } from './player_queue_harness.mjs';

const saved = (list, idx) => JSON.stringify({ v: 2, tracks: list, idx, shuffle: false, savedAt: 1_700_000_000_000 });
const posOf = (o) => JSON.stringify({ ss: null, at: 1_700_000_500_000, ...o });

test('cold: a reload cues the entry at the place kept for it (cuedSec, cuedSavedAt, the server save)', async () => {
  const storage = makeStorage({ sb_queue: saved(rows(0, 5), 2), sb_queue_pos: posOf({ id: tid(2), idx: 2, sec: 95.5 }) });
  const p = makePlayer({ storage });
  await p.settle();
  assert.equal(p.cuedTrack.id, tid(2));
  assert.equal(p.cuedSec, 95.5);
  assert.equal(p.cuedSavedAt, 1_700_000_500_000);        // "Paused here · …": when it was left
  assert.equal(p._qsyncBody().position, 95500);            // (a later save never writes 0 over it)
  const cue = p.env.events.filter(([n]) => n === 'cue').pop();
  assert.equal(cue[1].sec, 95.5);
  // Play starts it there (the start takes _resumeAt as the real one does)
  p.playTrackDirect(p.cuedTrack);
  assert.equal(p.resumeSeek.sec, 95.5);
  assert.equal(p.storage.getItem('sb_queue_pos'), null);   // (a start drops the kept place)
});

test('a place kept for another entry or tune is not used', async () => {
  for (const pos of [{ id: tid(9), idx: 2, sec: 50 }, { id: tid(2), idx: 2, sec: 50, ss: 3 },
                     { id: tid(2), idx: 2, sec: 0.5 }, { id: tid(2), idx: 2, sec: 'x' }]) {
    const p = makePlayer({ storage: makeStorage({ sb_queue: saved(rows(0, 5), 2), sb_queue_pos: posOf(pos) }) });
    await p.settle();
    assert.equal(p.cuedTrack.id, tid(2));
    assert.equal(p.cuedSec, 0, JSON.stringify(pos));
    assert.equal(p.cuedSavedAt, 1_700_000_000_000);       // (the queue's own save)
  }
  const p = makePlayer({ storage: makeStorage({ sb_queue: saved(rows(0, 5), 2), sb_queue_pos: '{not json' }) });
  await p.settle();
  assert.equal(p.cuedSec, 0);
});

test('warm: a pause keeps the place, a reload resumes there; near the end nothing is kept', async () => {
  const storage = makeStorage();
  const p = makePlayer({ storage });
  p.setQueue(rows(10, 4), 1);
  await p.settle();
  assert.equal(p.trackId, tid(11));
  p.env.currentTime = 61.25;
  p.setAudioDuration(240);
  p.firePause();
  const kept = JSON.parse(storage.getItem('sb_queue_pos'));
  assert.deepEqual([kept.id, kept.idx, kept.sec, kept.ss], [tid(11), 1, 61.25, null]);
  assert.ok(kept.at > 0);
  // the reload (the same storage, a new page)
  const q = makePlayer({ storage });
  await q.settle();
  assert.equal(q.cuedTrack.id, tid(11));
  assert.equal(q.cuedSec, 61.25);
  // pausing again while it is still cued leaves the place alone
  q.firePause();
  assert.equal(JSON.parse(storage.getItem('sb_queue_pos')).sec, 61.25);
  // at its end (the 'pause' before 'ended'): nothing to resume
  p.env.currentTime = 239.6;
  p.firePause();
  assert.equal(storage.getItem('sb_queue_pos'), null);
  // a place under a second is none
  p.env.currentTime = 0.4;
  p.firePause();
  assert.equal(storage.getItem('sb_queue_pos'), null);
});

test('a long queue is saved as a slice: the place is still found (by the entry, not its index)', async () => {
  // (_saveQueueNow keeps entries from 20 before the playing one: its idx is
  // the slice's, the place was kept at the whole queue's 140)
  const storage = makeStorage({ sb_queue: saved(rows(120, 30), 20), sb_queue_pos: posOf({ id: tid(140), idx: 140, sec: 33 }) });
  const p = makePlayer({ storage });
  await p.settle();
  assert.equal(p.cuedTrack.id, tid(140));
  assert.equal(p.cuedSec, 33);
  assert.equal(p.cuedSavedAt, 1_700_000_500_000);
});

test('a pause while cued at a restored place keeps that place (not 0)', async () => {
  const storage = makeStorage({ sb_queue: saved(rows(0, 5), 2), sb_queue_pos: posOf({ id: tid(2), idx: 2, sec: 70 }) });
  const p = makePlayer({ storage });
  await p.settle();
  assert.equal(p.cuedSec, 70);
  storage.removeItem('sb_queue_pos');                      // (so the rewrite is seen)
  p.firePause();
  assert.equal(JSON.parse(storage.getItem('sb_queue_pos')).sec, 70);
});

test('a place kept at a tune\'s end (or in its last two seconds) cues it from the top; one short of that keeps it', async () => {
  const withDur = rows(0, 5).map((r) => ({ ...r, duration: 16 }));
  for (const [sec, want] of [[16, 0], [15, 0], [14.5, 0], [13.9, 13.9]]) {
    const p = makePlayer({ storage: makeStorage({ sb_queue: saved(withDur, 2), sb_queue_pos: posOf({ id: tid(2), idx: 2, sec }) }) });
    await p.settle();
    assert.equal(p.cuedTrack.id, tid(2));
    assert.equal(p.cuedSec, want, `sec ${sec}`);
  }
  // (without a known length the place is kept as it is)
  const p = makePlayer({ storage: makeStorage({ sb_queue: saved(rows(0, 5), 2), sb_queue_pos: posOf({ id: tid(2), idx: 2, sec: 16 }) }) });
  await p.settle();
  assert.equal(p.cuedSec, 16);
});

// ── "▶ Resume" (Home's card): its answer waits for the start's outcome (UX8 P10) ──
// KNOWN-ISSUES "▶ Resume in a browser that refuses the start after the rows
// load": resumeQueueOffer({play: true}) said 'playing' as soon as the start was
// under way, so a refusal by the browser after that dropped Home's card.  Now
// 'playing' only once the element's play() resolved, 'cued' when it was
// refused or failed, 'none' when another start took over.
const offerQ = { ids: [tid(2), tid(3), tid(4)], current_index: 1, position: 9000, changed: 5e9, changed_by: 'DSub' };
async function resumeWith(t, settle) {
  globalThis.window = { __sbAuth: { user: { id: 'u' } }, addEventListener() {} };
  t.after(() => { delete globalThis.window; });
  const { makeServer } = await import('./player_queue_harness.mjs');
  const srv = makeServer(100);
  const base = srv.fetch;
  srv.fetch = async (url, opts = {}) => (url === '/api/me/play-queue'
    ? { ok: true, status: 200, json: async () => offerQ } : base(url, opts));
  const p = makePlayer({ server: srv });
  p.setOfferSurface(() => true);
  for (let i = 0; i < 40; i++) await new Promise((r) => setImmediate(r));
  assert.ok(p.queueOfferInfo, 'the offer is open');
  let out = 'pending';
  const res = p.resumeQueueOffer({ play: true });
  res.then((r) => { out = r; });
  for (let i = 0; i < 80 && !p.env.plays.length; i++) await new Promise((r) => setImmediate(r));
  assert.deepEqual(p.env.plays, [tid(3)], 'the saved entry starts');
  await new Promise((r) => setImmediate(r));
  assert.equal(out, 'pending', 'no answer while its play() is pending');
  settle(p);
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  return { p, out };
}

test('▶ Resume: "playing" only once the start\'s play() resolved', async (t) => {
  const { out } = await resumeWith(t, (p) => p.settleStart(true));
  assert.equal(out, 'playing');
});

test('▶ Resume: a start the browser refused answers "cued" (Home keeps its card)', async (t) => {
  const { p, out } = await resumeWith(t, (p) => p.settleStart(false));
  assert.equal(out, 'cued');
  assert.equal(p.trackId, tid(3), 'the track stays loaded (paused): the bar\'s Play / the card\'s Play plays it');
});

test('▶ Resume: a start that ended on the bus — played (render recovery) or failed — answers too', async (t) => {
  const a = await resumeWith(t, (p) => p.emitEvent('statechange', { playing: true }));
  assert.equal(a.out, 'playing');
  const b = await resumeWith(t, (p) => p.emitEvent('startfailed', { track: null }));
  assert.equal(b.out, 'cued');
  // (a "stopped" statechange of the start is no answer by itself)
  const c = await resumeWith(t, (p) => p.emitEvent('statechange', { playing: false }));
  assert.equal(c.out, 'pending');
  c.p.settleStart(false);
});

test('▶ Resume: another start meanwhile — the old start\'s play() resolving late answers "none"', async (t) => {
  const { out } = await resumeWith(t, (p) => {
    const seq = p.playSeq;
    p.playTrackDirect({ id: 'other' });                     // a row double-click
    p.settleStart(true, seq);                               // (the old start's play() resolving late)
  });
  assert.equal(out, 'none');
});

test('▶ Resume: a newer start\'s outcome ends the wait with "none"', async (t) => {
  const { out } = await resumeWith(t, (p) => {
    p.playTrackDirect({ id: 'other' });
    p.settleStart(true);                                    // the newer start played
  });
  assert.equal(out, 'none');
});
