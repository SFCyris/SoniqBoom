// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// R1 U8 + U3 (desktop) — the queue panel by keyboard, and removal with Undo:
//   * the rows are one Tab stop (roving tabindex) that follows its ENTRY;
//   * ↑ / ↓ / Home / End move between rows, Enter plays, Alt+↑ / ↓ moves the
//     row ("Moved to position N" for screen readers), Delete / ⌫ removes it —
//     and those keys go no further (↑ / ↓ are the page's volume);
//   * × and Delete remove at once and offer Undo, which puts the row back
//     next to its old neighbours (Player.reinsertInQueue, the real queue core);
//     removals while the offer is up join it.
// The REAL keyboard / undo region of queue.js runs against a fake list + Player;
// the placement helpers and Player.reinsertInQueue are the real ones.
// Run: node --test tests/js/queue_keyboard.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { makePlayer, rows } from './player_queue_harness.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const SRC = readFileSync(resolve(FE, 'js/queue.js'), 'utf8');
const { takeOut, placeBack } = await import(resolve(FE, 'js/playlist/listkit.js'));

// ── The placement helpers ─────────────────────────────────────────────────────
test('takeOut + placeBack (reverse order) put every entry back where it was', () => {
  const list = ['a', 'b', 'c', 'd', 'e', 'f'];
  for (const idxs of [[0], [5], [2], [1, 2], [0, 5], [1, 3, 4], [0, 1, 2, 3, 4, 5]]) {
    const { rest, recs } = takeOut(list, idxs);
    assert.deepEqual(rest, list.filter((_, i) => !idxs.includes(i)));
    const back = rest.slice();
    for (const r of [...recs].reverse()) back.splice(placeBack(back, r), 0, r.track);
    assert.deepEqual(back, list, JSON.stringify(idxs));
  }
});

test('placeBack follows the neighbours when the list moved, -1 in another list', () => {
  const rec = { track: 'x', at: 2, prev: 'b', next: 'c' };
  assert.equal(placeBack(['c', 'a', 'b', 'd'], rec), 3, 'after b, wherever b is now');
  assert.equal(placeBack(['a', 'c', 'd'], rec), 1, 'b gone: before c');
  assert.equal(placeBack(['p', 'q'], rec), -1, 'another list');
  assert.equal(placeBack([], { track: 'x', at: 0 }), 0, 'the only entry, into the emptied list');
  assert.equal(placeBack(['p'], { track: 'x', at: 0 }), -1, 'the only entry, into a new list');
  // a repeated neighbour: the copy nearest the old place
  assert.equal(placeBack(['b', 'k', 'k', 'k', 'b', 'c'], { track: 'x', at: 5, prev: 'b', next: 'c' }), 5);
  // key equality (playlist entries are re-read objects)
  const same = (a, b) => a && b && a.id === b.id;
  assert.equal(placeBack([{ id: 'a' }, { id: 'b' }], { at: 1, prev: { id: 'a' } }, same), 1);
});

// ── Player.reinsertInQueue (the real queue core) ─────────────────────────────
test('reinsertInQueue: a removed row comes back at its place, the playing entry keeps playing', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 6), 3); await p.settle();
  const before = p.ids(), playing = p.current;
  const rec = p.removeFromQueue(1);
  assert.equal(rec.track.id, before[1]);
  assert.equal(rec.current, false);
  assert.equal(p.current, playing);
  assert.ok(p.reinsertInQueue(1, rec));
  assert.deepEqual(p.ids(), before);
  assert.equal(p.queueIdx, 3, 'the marker followed the playing entry');
  assert.equal(p.current, playing);
  // after the playing one: its index does not move
  const rec5 = p.removeFromQueue(5);
  p.reinsertInQueue(5, rec5);
  assert.deepEqual(p.ids(), before);
  assert.equal(p.queueIdx, 3);
});

test('reinsertInQueue: the removed PLAYING entry plays again', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 4), 1); await p.settle();
  const before = p.ids();
  const rec = p.removeFromQueue(1);
  await p.settle();
  assert.equal(rec.current, true);
  assert.equal(p.current.id, before[2], 'the next one started');
  const plays = p.env.plays.length;
  p.reinsertInQueue(1, rec); await p.settle();
  assert.deepEqual(p.ids(), before);
  assert.equal(p.queueIdx, 1);
  assert.equal(p.env.plays.at(-1), before[1]);
  assert.ok(p.env.plays.length > plays);
  assert.equal(p.reinsertInQueue(0, null), false);
});

test('reinsertInQueue: the removed playing entry does NOT take over once the listener played another', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 5), 1); await p.settle();
  const before = p.ids();
  const rec = p.removeFromQueue(1); await p.settle();      // t2 starts
  p.setQueue(p.queue, 3); await p.settle();                // the listener picks another row
  const playing = p.current;
  const plays = p.env.plays.length;
  p.reinsertInQueue(1, rec); await p.settle();
  assert.deepEqual(p.ids(), before, 'back in its place');
  assert.equal(p.current, playing, 'what the listener picked keeps playing');
  assert.equal(p.env.plays.length, plays, 'nothing restarted');
});

// ── queue.js: the keyboard + undo region ─────────────────────────────────────
const REGION = (() => {
  const a = SRC.indexOf('// ── Keyboard ──');
  const b = SRC.indexOf('// ── Drag to reorder');
  assert.ok(a > 0 && b > a, 'keyboard region not found in queue.js');
  return SRC.slice(a, b);
})();

function panel(n = 5, playing = 0) {
  const doc = { activeElement: null };
  const calls = [];
  const toasts = [];
  const Player = {
    queue: Array.from({ length: n }, (_, i) => ({ id: 't' + i, title: 'T' + i })),
    queueIdx: playing,
    removeFromQueue(i) {
      const track = this.queue[i];
      const current = i === this.queueIdx;
      this.queue = this.queue.filter((_, j) => j !== i);
      if (i < this.queueIdx) this.queueIdx--;
      calls.push('remove:' + i);
      return { track, current, extra: false };
    },
    reinsertInQueue(at, rec) {
      this.queue = [...this.queue.slice(0, at), rec.track, ...this.queue.slice(at)];
      if (this.queueIdx >= at) this.queueIdx++;
      calls.push('reinsert:' + at);
      return true;
    },
    moveInQueue(from, to) {
      const q = this.queue.slice();
      const [m] = q.splice(from, 1);
      q.splice(to, 0, m);
      this.queue = q;
      calls.push(`move:${from}>${to}`);
    },
    setQueue(q, i) { calls.push('play:' + i); },
  };
  // One fake row per index (a short queue: every row rendered), keyed by index.
  const rowEls = [];
  const rowAt = (i) => {
    while (rowEls.length <= i) {
      const r = { dataset: { idx: String(rowEls.length) }, tabIndex: -1, __rm: { tabIndex: -1 },
                  focus() { doc.activeElement = r; } };
      rowEls.push(r);
    }
    return rowEls[i];
  };
  const vl = {
    rows: () => Player.queue.map((_, i) => rowAt(i)),
    rowFor: (i) => (i >= 0 && i < Player.queue.length ? rowAt(i) : null),
    scrollToIndex: () => calls.push('scroll'),
    firstVisible: () => ({ idx: 0 }),
  };
  const listeners = {};
  const rowsEl = {
    addEventListener: (t, fn) => { listeners[t] = fn; },
    contains: (x) => rowEls.includes(x) || !!(x && x.inRow),
  };
  const Toast = {
    action(msg, label, fn, ms) { const t = { msg, label, ms, isConnected: true, press() { t.isConnected = false; fn(); } }; toasts.push(t); return t; },
    dismiss(t) { t.isConnected = false; },
    announce: (m) => calls.push('say:' + m),
    info: (m) => calls.push('info:' + m),
  };
  const document = { get activeElement() { return doc.activeElement; },
                     getElementById: () => ({ focus() { doc.activeElement = 'close-btn'; } }) };
  const api = new Function('Player', '_vl', 'rowsEl', 'Toast', 'document', 'placeBack', '_rowOf',
    '_playingIdx', '_rowTops', '_flipFrom', 'refresh', 'console', 'UNDO_WINDOW_MS',
    `${REGION}\nreturn { sync: _syncRoving, remove: _removeRow };`)(
    Player, vl, rowsEl, Toast, document, placeBack,
    (e) => (e.target && e.target.row) || (rowEls.includes(e.target) ? e.target : null),
    () => Player.queueIdx, () => null, () => {}, () => calls.push('refresh'), console, 5000);
  const key = (target, k, { alt = false } = {}) => {
    const ev = { target, key: k, altKey: alt, metaKey: false, ctrlKey: false, prevented: false, stopped: false,
                 preventDefault() { ev.prevented = true; }, stopPropagation() { ev.stopped = true; } };
    listeners.keydown(ev);
    return ev;
  };
  const focus = (i) => { rowAt(i).focus(); listeners.focusin({ target: rowAt(i) }); };
  const listenersRepeat = (target) => {
    const ev = { target, key: 'Delete', repeat: true, altKey: false, metaKey: false, ctrlKey: false, prevented: false, stopped: false,
                 preventDefault() { ev.prevented = true; }, stopPropagation() { ev.stopped = true; } };
    listeners.keydown(ev);
    return ev;
  };
  const stops = () => vl.rows().map((r) => r.tabIndex);
  return { Player, calls, toasts, api, key, focus, stops, listenersRepeat, row: rowAt, doc, ids: () => Player.queue.map((t) => t.id) };
}

test('one Tab stop: the playing row, then the row last focused — kept by its entry', () => {
  const q = panel(5, 2);
  q.api.sync();
  assert.deepEqual(q.stops(), [-1, -1, 0, -1, -1], 'the playing row');
  assert.deepEqual([0, 1, 2, 3, 4].map((i) => q.row(i).__rm.tabIndex), [-1, -1, 0, -1, -1], 'only its × is in the Tab order');
  q.focus(4);
  assert.deepEqual(q.stops(), [-1, -1, -1, -1, 0], 'the focused row');
  q.Player.moveInQueue(4, 0);                    // the entry moved (a drag, another tab)
  q.api.sync();
  assert.deepEqual(q.stops(), [0, -1, -1, -1, -1], 'the stop went with the entry');
});

test('↑ / ↓ / Home / End move the focus, Enter plays — consumed; ← / → and Space are left to the page', () => {
  const q = panel(5, 0);
  q.focus(1);
  let ev = q.key(q.row(1), 'ArrowDown');
  assert.ok(ev.prevented && ev.stopped, 'not the volume too');
  assert.equal(q.doc.activeElement, q.row(2));
  q.key(q.row(2), 'ArrowUp');
  assert.equal(q.doc.activeElement, q.row(1));
  q.key(q.row(1), 'End');
  assert.equal(q.doc.activeElement, q.row(4));
  q.key(q.row(4), 'ArrowDown');                  // stays on the last
  assert.equal(q.doc.activeElement, q.row(4));
  q.key(q.row(4), 'Home');
  assert.equal(q.doc.activeElement, q.row(0));
  assert.deepEqual(q.stops(), [0, -1, -1, -1, -1]);
  ev = q.key(q.row(0), 'Enter');
  assert.ok(ev.stopped, 'not Library.playFocused too');
  assert.ok(q.calls.includes('play:0'));
  for (const k of ['ArrowLeft', 'ArrowRight', ' ']) {
    ev = q.key(q.row(0), k);
    assert.ok(!ev.prevented && !ev.stopped, k);
  }
  // the × button inside a row keeps Enter (its own click)
  const btn = { row: q.row(0), inRow: true };
  ev = q.key(btn, 'Enter');
  assert.ok(!ev.prevented);
});

test('Alt+↓ / Alt+↑ move the row one place, the focus goes with it, the new place is announced', () => {
  const q = panel(5, 0);
  q.focus(1);
  const ev = q.key(q.row(1), 'ArrowDown', { alt: true });
  assert.ok(ev.prevented && ev.stopped);
  assert.deepEqual(q.ids(), ['t0', 't2', 't1', 't3', 't4']);
  assert.equal(q.doc.activeElement, q.row(2));
  assert.ok(q.calls.includes('say:Moved to position 3'));
  q.key(q.row(2), 'ArrowDown', { alt: true });
  assert.deepEqual(q.ids(), ['t0', 't2', 't3', 't1', 't4']);
  q.key(q.row(3), 'ArrowUp', { alt: true });
  assert.deepEqual(q.ids(), ['t0', 't2', 't1', 't3', 't4']);
  assert.ok(q.calls.includes('say:Moved to position 4') && q.calls.includes('say:Moved to position 3'));
  // at the ends: no move, nothing said
  const n = q.calls.length;
  q.key(q.row(0), 'ArrowUp', { alt: true });
  q.focus(4);
  q.key(q.row(4), 'ArrowDown', { alt: true });
  assert.deepEqual(q.ids(), ['t0', 't2', 't1', 't3', 't4']);
  assert.equal(q.calls.slice(n).filter((c) => c.startsWith('move') || c.startsWith('say')).length, 0);
});

test('Delete removes the row at once (focus to the next one); Undo puts it back where it was', () => {
  const q = panel(5, 0);
  q.focus(2);
  const ev = q.key(q.row(2), 'Delete');
  assert.ok(ev.prevented && ev.stopped);
  assert.deepEqual(q.ids(), ['t0', 't1', 't3', 't4']);
  assert.equal(q.doc.activeElement, q.row(2), 'focus on the row that took its place');
  assert.equal(q.toasts.length, 1);
  assert.deepEqual([q.toasts[0].msg, q.toasts[0].label, q.toasts[0].ms], ['Removed "T2"', 'Undo', 5000]);
  q.toasts[0].press();
  assert.deepEqual(q.ids(), ['t0', 't1', 't2', 't3', 't4']);
});

test('removals while the offer is up join it ("Removed 2 tracks"); one Undo restores the order', () => {
  const q = panel(6, 0);
  q.focus(1);
  q.key(q.row(1), 'Delete');                     // t1
  q.key(q.row(1), 'Backspace');                  // t2 (now at 1) — the Mac's Delete key
  q.api.remove(3);                               // t5 by its × (now at 3)
  assert.deepEqual(q.ids(), ['t0', 't3', 't4']);
  assert.equal(q.toasts.length, 3);
  assert.equal(q.toasts[0].isConnected, false, 'the earlier offers made way');
  assert.equal(q.toasts[2].msg, 'Removed 3 tracks');
  q.Player.moveInQueue(2, 0);                    // the queue moved meanwhile: t4 t0 t3
  q.toasts[2].press();
  // t5 was after t4, t1 / t2 after t0 — each goes back beside its neighbour
  assert.deepEqual(q.ids(), ['t4', 't5', 't0', 't1', 't2', 't3'], 'each back beside its neighbours');
});

test('a held Delete (auto-repeat) removes one row, not the queue', () => {
  const q = panel(5, 0);
  q.focus(1);
  q.key(q.row(1), 'Delete');
  const ev = q.listenersRepeat(q.row(1));
  assert.ok(ev.prevented && ev.stopped);
  assert.deepEqual(q.ids(), ['t0', 't2', 't3', 't4']);
});

test('Undo into a new queue that has the removed entry again adds no second copy', () => {
  const q = panel(4, 0);
  const all = q.Player.queue.slice();
  q.api.remove(2);
  q.Player.queue = all.slice();                    // the same album started again: same entries
  q.toasts[0].press();
  assert.deepEqual(q.ids(), ['t0', 't1', 't2', 't3']);
});

test('Undo after the queue was replaced puts nothing into the new queue (and says so)', () => {
  const q = panel(4, 0);
  q.api.remove(2);
  q.Player.queue = [{ id: 'n1' }, { id: 'n2' }];   // a new queue was started
  q.toasts[0].press();
  assert.deepEqual(q.ids(), ['n1', 'n2']);
  assert.ok(q.calls.some((c) => c.startsWith('info:')));
});

test('removing the last row hands focus to the panel close button', () => {
  const q = panel(1, 0);
  q.focus(0);
  q.key(q.row(0), 'Delete');
  assert.deepEqual(q.ids(), []);
  assert.equal(q.doc.activeElement, 'close-btn');
  q.toasts[0].press();
  assert.deepEqual(q.ids(), ['t0'], 'back into the emptied queue');
});

test('markup: rows are list items with their place, the × names its track, Clear drops the row offer', () => {
  assert.match(SRC, /row\.setAttribute\('role', 'listitem'\)/);
  assert.match(SRC, /setAttribute\('aria-posinset'/);
  assert.match(SRC, /setAttribute\('aria-setsize'/);
  assert.match(SRC, /`Remove \$\{track\.title \|\| 'this track'\} from queue`/);
  assert.match(SRC, /onRender: \(\) => _syncRoving\(\)/);
  assert.match(SRC, /row\.__rm\.tabIndex = -1;/);
  const clear = SRC.slice(SRC.indexOf("getElementById('btn-queue-clear').addEventListener"));
  assert.match(clear.slice(0, 900), /_dismissRowUndo\(\);[\s\S]*Player\.setQueue\(\[\], 0\)/);
  const html = readFileSync(resolve(FE, 'index.html'), 'utf8');
  assert.match(html, /<div id="queue-rows" class="qx-rows" role="list" aria-label="[^"]+">/);
});
