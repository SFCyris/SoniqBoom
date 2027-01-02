// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Tracks dropped on a playlist in the sidebar (KNOWN-ISSUES "Sidebar playlist
// rows take no drop", UX8 P10): js/playlist/sidebar_drop.js on a fake row —
// the row takes a track drag (copy, lit), the drop adds through the open
// playlist's own path, a smart or imported playlist refuses with a notice —
// and playlist.js binds every sidebar row.
// Run: node --test tests/js/playlist_sidebar_drop.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { bindSidebarDrop, dropVerdict, dropIds, TRACK_MIME } from '../../soniqboom/frontend/js/playlist/sidebar_drop.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const PL = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/playlist.js'), 'utf8');

function fakeRow() {
  const classes = new Set(), on = {};
  return {
    classes,
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
    addEventListener: (ev, fn) => (on[ev] ||= []).push(fn),
    contains: () => false,
    async fire(ev, e) { for (const fn of on[ev] || []) await fn(e); },
  };
}
function dragEvent(payload, types = [TRACK_MIME]) {
  const e = {
    prevented: false, stopped: false,
    dataTransfer: { types, dropEffect: 'none', getData: (k) => (k === TRACK_MIME ? payload : '') },
    preventDefault() { this.prevented = true; },
    stopPropagation() { this.stopped = true; },
    relatedTarget: null,
  };
  return e;
}
function harness(pl, { fail = false } = {}) {
  const li = fakeRow();
  const added = [], toasts = [];
  bindSidebarDrop(li, pl, {
    addTracks: async (id, ids) => { added.push([id, ids]); return !fail; },
    toast: { ok: (m) => toasts.push(['ok', m]), info: (m) => toasts.push(['info', m]) },
  });
  return { li, added, toasts };
}

test('verdict and ids: a plain playlist adds; smart and imported refuse; the drag\'s ids read safely', () => {
  assert.equal(dropVerdict({ id: 'p' }), 'add');
  assert.equal(dropVerdict({ id: 'p', smart: true }), 'smart');
  assert.equal(dropVerdict({ id: 'p', subscribed: true }), 'subscribed');
  assert.deepEqual(dropIds(JSON.stringify({ id: 'a' })), ['a']);
  assert.deepEqual(dropIds(JSON.stringify([{ id: 'a' }, { id: 'b' }, null, { id: 3 }])), ['a', 'b']);
  assert.deepEqual(dropIds('{nope'), []);
});

test('before the fix a sidebar row had no drop handler: now dragover takes a track drag (copy) and lights the row', async () => {
  const { li } = harness({ id: 'p1', name: 'Mix' });
  const e = dragEvent(JSON.stringify({ id: 't1' }));
  await li.fire('dragover', e);
  assert.equal(e.prevented, true, 'the drop is allowed');
  assert.equal(e.dataTransfer.dropEffect, 'copy');
  assert.ok(li.classes.has('drop-over'));
  await li.fire('dragleave', { relatedTarget: null });
  assert.ok(!li.classes.has('drop-over'));
  // another kind of drag (a playlist row being reordered, files): not taken
  const other = dragEvent('', ['application/x-soniqboom-pl-idx']);
  await li.fire('dragover', other);
  assert.equal(other.prevented, false);
});

test('a drop adds the tracks to that playlist (one and several) and says so', async () => {
  const { li, added, toasts } = harness({ id: 'p1', name: 'Mix' });
  await li.fire('drop', dragEvent(JSON.stringify({ id: 't1' })));
  await li.fire('drop', dragEvent(JSON.stringify([{ id: 't2' }, { id: 't3' }])));
  assert.deepEqual(added, [['p1', ['t1']], ['p1', ['t2', 't3']]]);
  assert.deepEqual(toasts, [['ok', 'Added 1 track to \u201cMix\u201d.'], ['ok', 'Added 2 tracks to \u201cMix\u201d.']]);
  assert.ok(!li.classes.has('drop-over'));
});

test('a failed add says nothing more (the add path reports it); an empty drag adds nothing', async () => {
  const { li, added, toasts } = harness({ id: 'p1', name: 'Mix' }, { fail: true });
  await li.fire('drop', dragEvent(JSON.stringify({ id: 't1' })));
  assert.equal(added.length, 1);
  assert.deepEqual(toasts, []);
  await li.fire('drop', dragEvent('[]'));
  assert.equal(added.length, 1);
});

test('smart and imported playlists refuse: no-drop cursor, shown on the row, said once as the drag comes over', async () => {
  for (const [pl, word] of [[{ id: 's', name: 'Fresh', smart: true }, 'smart playlist'],
                            [{ id: 'x', name: 'Theirs', subscribed: true }, 'someone else']]) {
    const { li, added, toasts } = harness(pl);
    await li.fire('dragenter', dragEvent(JSON.stringify({ id: 't1' })));
    const over = dragEvent(JSON.stringify({ id: 't1' }));
    await li.fire('dragover', over);
    assert.equal(over.dataTransfer.dropEffect, 'none', 'the no-drop cursor');
    assert.ok(li.classes.has('drop-refused') && !li.classes.has('drop-over'));
    await li.fire('dragenter', dragEvent(JSON.stringify({ id: 't1' })));   // (back over it at once: not said again)
    await li.fire('drop', dragEvent(JSON.stringify({ id: 't1' })));
    assert.deepEqual(added, []);
    assert.equal(toasts.length, 1);
    assert.equal(toasts[0][0], 'info');
    assert.ok(toasts[0][1].includes(word) && toasts[0][1].includes(pl.name), toasts[0][1]);
  }
});

test('playlist.js: every sidebar row is bound, with the drop zone\'s own add path; _addTracks answers', () => {
  assert.match(PL, /import \{ bindSidebarDrop \} from '\.\/playlist\/sidebar_drop\.js';/);
  const i = PL.indexOf('function _renderSidebar() {');
  const body = PL.slice(i, PL.indexOf('\n}\n', i));
  assert.match(body, /bindSidebarDrop\(li, pl, \{ addTracks: _addTracks, toast: Toast \}\);/);
  const a = PL.indexOf('async function _addTracks(playlistId, trackIds) {');
  const add = PL.slice(a, PL.indexOf('\n}\n', a));
  assert.match(add, /return true;/);
  assert.match(add, /return false;/);
});
