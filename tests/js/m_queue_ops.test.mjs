// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's queue actions (js/mobile/queue_ops.js) on the REAL queue code of
// player.js (player_queue_harness.mjs): "Play now" plays the track right after
// the current one and keeps the rest of the queue, also with shuffle on;
// "Play next" / "Add to end of queue" are taken back by their Undo; a swiped-out
// row's Undo puts it back where it was; Clear's Undo brings back the queue with
// its source and deal.
// Run: node --test tests/js/m_queue_ops.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { makePlayer, makeServer, SOURCE, rows, tid } from './player_queue_harness.mjs';
import { playNow, playNext, addToEnd, removeAt, clearQueue }
  from '../../soniqboom/frontend/js/mobile/queue_ops.js';

const ids = (p) => p.queue.map((t) => t.id);

async function viewBacked({ shuffle = false } = {}) {
  const p = makePlayer({ server: makeServer(3000) });
  if (shuffle) p.toggleShuffle();
  p.setQueue(rows(0, 100), 0, { source: { ...SOURCE(3000), offset: 0 } });
  await p.settle();
  p.next(); await p.settle();
  p.next(); await p.settle();           // (two played: history behind the current track)
  return p;
}

test('Play now: the track plays right after the current one; the rest of the queue stays', async () => {
  const p = await viewBacked();
  const before = ids(p), idx = p.queueIdx;
  const mine = { id: 'mine-now', title: 'Mine' };
  assert.equal(playNow(p, mine), true);
  assert.equal(p.queue.length, before.length + 1);
  assert.equal(p.queueIdx, idx + 1);
  assert.equal(p.current, mine);
  assert.equal(p.env.plays.at(-1), 'mine-now');
  // everything else in its place: the old current track behind it, the rest after
  assert.deepEqual(ids(p).filter((x) => x !== 'mine-now'), before);
  assert.equal(p.queue[p.queueIdx - 1].id, before[idx]);
  assert.equal(p.queue[p.queueIdx + 1].id, before[idx + 1]);
  assert.equal(p.st.mode, 'ordered');               // (the source was kept: a jump)
  p.next(); await p.settle();
  assert.equal(p.current.id, before[idx + 1], 'Next goes on with the list');
});

test('Play now with shuffle on keeps the deal: the next track is the one dealt next', async () => {
  const p = await viewBacked({ shuffle: true });
  assert.equal(p.st.mode, 'shuffled');
  const seed = p.st.seed, before = ids(p), idx = p.queueIdx;
  const mine = { id: 'mine-shuf', title: 'Mine' };
  playNow(p, mine);
  assert.equal(p.current, mine);
  assert.equal(p.queue.length, before.length + 1);
  assert.equal(p.st.seed, seed);
  assert.equal(p.st.mode, 'shuffled');
  p.next(); await p.settle();
  assert.equal(p.current.id, before[idx + 1]);
  // (hand-queued: a later re-deal keeps it where it is)
  assert.equal(p.isManual(mine), true);
});

test('Play now on an empty queue starts that one track', () => {
  const p = makePlayer();
  const mine = { id: 'solo', title: 'Solo' };
  playNow(p, mine);
  assert.deepEqual(ids(p), ['solo']);
  assert.equal(p.queueIdx, 0);
  assert.equal(p.env.plays.at(-1), 'solo');
});

test('Play next goes right after the current track; its Undo takes back that entry only', async () => {
  const p = await viewBacked({ shuffle: true });
  const before = ids(p), idx = p.queueIdx;
  // The same object queued twice: the Undo takes back the one it put in.
  const dup = p.queue[idx + 5];
  const op = playNext(p, dup);
  assert.equal(p.queue[idx + 1], dup);
  assert.equal(p.queue[idx + 6], dup);
  assert.equal(op.undo(), true);
  assert.deepEqual(ids(p), before);
  assert.equal(p.queue[idx + 5], dup, 'the dealt copy is still in its place');
  assert.equal(p.queueIdx, idx);
});

test('Play next with nothing on starts the track (as Play now); no Undo is offered', () => {
  const p = makePlayer();
  const mine = { id: 'solo-next', title: 'Solo' };
  const op = playNext(p, mine);
  assert.equal(op.started, true);
  assert.equal(op.undo, null);
  assert.deepEqual(ids(p), ['solo-next']);
  assert.equal(p.queueIdx, 0);
  assert.equal(p.env.plays.at(-1), 'solo-next');
});

test('Add to end of queue: at the end; its Undo takes it back, never the track on', async () => {
  const p = await viewBacked();
  const before = ids(p);
  const mine = { id: 'mine-end', title: 'Mine' };
  const op = addToEnd(p, mine);
  assert.equal(p.queue.at(-1), mine);
  assert.equal(op.undo(), true);
  assert.deepEqual(ids(p), before);
  // started meanwhile (it is the track on): the Undo leaves it
  const op2 = addToEnd(p, mine);
  p.setQueue(p.queue, p.queue.length - 1);
  assert.equal(p.current, mine);
  assert.equal(op2.undo(), false);
  assert.equal(p.current, mine);
});

test('swipe-remove + Undo restores the exact order (a row ahead, behind, and the one on)', async () => {
  for (const where of ['ahead', 'behind', 'current']) {
    const p = await viewBacked();
    const before = ids(p), idx = p.queueIdx;
    const at = where === 'ahead' ? idx + 3 : where === 'behind' ? idx - 1 : idx;
    const op = removeAt(p, at);
    assert.equal(op.track.id, before[at]);
    assert.equal(p.queue.length, before.length - 1);
    assert.equal(op.undo(), true);
    assert.deepEqual(ids(p), before, `${where}: same order after Undo`);
    // The track on is still on; the one that was on (its removal had started
    // the next) plays again.
    assert.equal(p.current.id, before[idx], `${where}: the track on`);
    assert.equal(p.queueIdx, idx);
  }
});

test('swipe-remove + Undo: the row is not hand-queued afterwards (saved man is null), like desktop', async () => {
  for (const shuffle of [false, true]) {
    for (const where of ['ahead', 'current']) {
      const p = await viewBacked({ shuffle });
      const at = where === 'ahead' ? p.queueIdx + 3 : p.queueIdx;
      const t = p.queue[at];
      const op = removeAt(p, at);
      assert.equal(op.undo(), true);
      await p.settle();
      assert.equal(p.isManual(t), false, `${where}/${shuffle}: not hand-queued`);
      const saved = JSON.parse(p.storage.getItem('sb_queue'));
      assert.ok(saved, 'the queue was saved');
      assert.equal(saved.man ?? null, null, `${where}/${shuffle}: saved man`);
    }
  }
});

test('swipe-remove + Undo after the queue moved on: back between the same neighbours', async () => {
  const p = await viewBacked();
  const before = ids(p), idx = p.queueIdx;
  const op = removeAt(p, idx + 2);
  const gone = before[idx + 2];
  p.next(); await p.settle();
  p.moveInQueue(p.queue.length - 1, 0);  // (every index shifts by one)
  op.undo();
  const q = ids(p);
  const at = q.indexOf(gone);
  assert.equal(q[at - 1], before[idx + 1]);
  assert.equal(q[at + 1], before[idx + 3]);
});

test('swipe-remove + Undo once the queue was replaced: nothing is put into the new one', async () => {
  const p = await viewBacked();
  const op = removeAt(p, p.queueIdx + 3);
  p.setQueue(rows(500, 20), 0);                 // (an album started from the Library)
  const now = ids(p);
  assert.equal(op.undo(), false);
  assert.deepEqual(ids(p), now);
  // (the queue's only track: back into the empty queue)
  const q = makePlayer();
  q.setQueue(rows(0, 1), 0);
  const solo = removeAt(q, 0);
  assert.equal(q.queue.length, 0);
  assert.equal(solo.undo(), true);
  assert.deepEqual(ids(q), [rows(0, 1)[0].id]);
});

test('Clear + Undo brings back the queue, its place and its deal', async () => {
  const p = await viewBacked({ shuffle: true });
  const before = ids(p), idx = p.queueIdx, seed = p.st.seed;
  const op = clearQueue(p);
  assert.equal(op.count, before.length);
  assert.equal(p.queue.length, 0);
  assert.equal(op.undo(), true);
  await p.settle();
  assert.deepEqual(ids(p).slice(0, before.length), before);
  assert.equal(p.queueIdx, idx);
  assert.equal(p.st.seed, seed);
  assert.equal(clearQueue(makePlayer()), null, 'nothing to clear: no offer');
});

test('rows helper sanity (ids are the harness ones)', () => {
  assert.equal(rows(3, 1)[0].id, tid(3));
});
