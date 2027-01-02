// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * queue_ops.js — The phone's queue actions, each with its undo, on the shared
 * Player API (no imports: the Player is passed in — tests/js/m_queue_ops.test.mjs
 * runs them on the real queue code).  The queue is always in play order
 * (DEVELOPER-REFERENCE §5.5), so "after the current track" is ``queueIdx + 1``
 * with shuffle on or off, and jumping to a row of the SAME array keeps the
 * queue's source and deal.
 *
 *   playNow(P, t)     — t right after the current track, and start it; the rest
 *                       of the queue stays (its length grows by one)
 *   playNext(P, t)    — t right after the current track → { undo }; with
 *                       nothing on (queueIdx < 0) it starts t, as playNow →
 *                       { started: true, undo: null }
 *   addToEnd(P, t)    — t at the end of the queue → { undo }
 *   removeAt(P, idx)  — the row out of the queue → { track, undo } (undo puts it
 *                       back between the same neighbours — none of them left: the
 *                       queue was replaced, nothing is done; the row that was on
 *                       plays again).  Put back by Player.reinsertInQueue, as
 *                       desktop's row Undo: hand-queued again only if it was.
 *   clearQueue(P)     — everything out → { count, undo } (undo = restoreQueue:
 *                       the queue with its source and deal, as desktop's Clear)
 *
 * An undo returns true when it changed the queue.
 */

// The place of ``t`` in ``q`` nearest ``hint`` (the queue may hold one track
// object twice: a row queued again from the list it is playing from).
export function indexNear(q, t, hint) {
  const n = q.length;
  hint = Math.max(0, Math.min(n - 1, hint | 0));
  for (let d = 0; d < n; d++) {
    if (hint + d < n && q[hint + d] === t) return hint + d;
    if (d && hint - d >= 0 && q[hint - d] === t) return hint - d;
  }
  return -1;
}

// Take out the entry ``t`` put in near ``hint`` — not while it is the one on
// (it started meanwhile: an undo must not stop the music).
function _takeBack(P, t, hint) {
  const i = indexNear(P.queue, t, hint);
  if (i < 0 || i === P.queueIdx) return false;
  P.removeFromQueue(i);
  return true;
}

export function playNow(P, t) {
  if (!t) return false;
  const at = P.queueIdx >= 0 ? P.queueIdx + 1 : 0;   // (where playNext puts it)
  P.playNext(t);
  return P.setQueue(P.queue, at) !== false;            // (the same array: a jump)
}

export function playNext(P, t) {
  if (!t) return null;
  // Nothing on: "next" is now — start it, as Play now does (no Undo: taking
  // it back would stop the music).
  if (P.queueIdx < 0) return playNow(P, t) ? { started: true, undo: null } : null;
  const at = P.queueIdx + 1;
  P.playNext(t);
  return { undo: () => _takeBack(P, t, at) };
}

export function addToEnd(P, t) {
  if (!t) return null;
  P.addToQueue(t);
  const at = P.queue.length - 1;
  return { undo: () => _takeBack(P, t, at) };
}

export function removeAt(P, idx) {
  const q = P.queue;
  if (!(idx >= 0 && idx < q.length)) return null;
  const t = q[idx];
  const before = idx > 0 ? q[idx - 1] : null;
  const after = idx + 1 < q.length ? q[idx + 1] : null;
  const rec = P.removeFromQueue(idx);
  return {
    track: t,
    undo: () => {
      // Between the same neighbours (the queue may have been extended or its
      // history trimmed meanwhile); with neither left, the queue is another one.
      const cur = P.queue;
      let at = after ? indexNear(cur, after, idx) : -1;
      if (at < 0 && before) { const b = indexNear(cur, before, idx - 1); if (b >= 0) at = b + 1; }
      if (at < 0) {
        if (before || after) return false;
        at = 0;                                  // (it was the only one)
      }
      // reinsertInQueue restores its shuffle membership and, when it was the
      // one on (its removal started the next), plays it again.
      return P.reinsertInQueue(at, rec);
    },
  };
}

export function clearQueue(P) {
  const count = P.queue.length;
  if (!count) return null;
  const snap = P.snapshotQueue();
  P.setQueue([], 0);
  return { count, undo: () => P.restoreQueue(snap) };
}
