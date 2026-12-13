// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's long-press track sheet (js/mobile/views/_common.js trackActions)
// on the REAL queue code (player_queue_harness): "Play now" plays the track
// right after the current one and keeps the queue (length + 1), "Play next"
// and "Add to end of queue" offer an Undo that takes the entry back.
// Run: node --test tests/js/m_track_sheet.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import { makePlayer, makeServer, SOURCE, rows } from './player_queue_harness.mjs';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

globalThis.__tsToasts = [];
const STUBS = {
  '../../utils.js': `export const artPlaceholderEmoji = () => '';
    export const staticArtUrl = () => '';
    export const esc = (s) => String(s ?? ''); export const fmtDur = () => '';
    export const Toast = { action: (msg, label, fn, ms) => { const el = { msg, label, fn, ms }; globalThis.__tsToasts.push(el); return el; },
                           info: (msg) => { const el = { msg, info: true }; globalThis.__tsToasts.push(el); return el; },
                           dismiss: (el) => { el.dismissed = true; } };`,
  '../../offline.js': 'export const offlineKind = () => ""; export const offlineBadge = () => null;',
  '../../health.js': `export const healthBadge = () => null; export const canReport = () => false;
    export const mark = () => {}; export const isUnplayable = () => false;`,
  // (__tsShare: true / false / null — not known yet; __tsRole: the account's, default 'edit')
  '../../share_link.js': `export const sharingOn = () => globalThis.__tsShare === true;
    export const sharingKnown = () => globalThis.__tsShare === true || globalThis.__tsShare === false;
    export const serviceEntry = (on) => { const role = globalThis.__tsRole || 'edit';
      if (role !== 'admin' && role !== 'edit') return null; return on ? 'use' : (role === 'admin' ? 'explain' : null); };
    export const shareItems = (t) => (Number.isInteger(t.subsong) ? { id: t.id, subsong: t.subsong } : t.id);
    export const quickShare = (items, title) => { globalThis.__tsShared = { items, title }; };`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/mobile/views/_common.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});
globalThis.document = { addEventListener() {} };
const { trackActions } = HOOKS ? await import('../../soniqboom/frontend/js/mobile/views/_common.js') : {};

async function setup() {
  const p = makePlayer({ server: makeServer(3000) });
  p.toggleShuffle();
  p.setQueue(rows(0, 100), 0, { source: { ...SOURCE(3000), offset: 0 } });
  await p.settle();
  p.next(); await p.settle();
  const ctx = { player: p, toast() {}, showSheet() {} };
  const act = (t, label) => trackActions(t, ctx).find((a) => a.label.includes(label)).onSelect();
  return { p, act };
}
const ids = (p) => p.queue.map((t) => t.id);

test('the sheet offers Play now, Play next and Add to end of queue', { skip }, () => {
  const labels = trackActions({ id: 'x', title: 'X' }, { player: null }).map((a) => a.label);
  assert.ok(labels[0].endsWith('Play now'));
  assert.ok(labels[1].endsWith('Play next'));
  assert.equal(labels[2], '+ Add to end of queue');
});

test('Play now: queue length + 1, the track on, the rest kept (shuffle on)', { skip }, async () => {
  const { p, act } = await setup();
  const before = ids(p), idx = p.queueIdx;
  const mine = { id: 'mine', title: 'Mine' };
  act(mine, 'Play now');
  assert.equal(p.queue.length, before.length + 1);
  assert.equal(p.current, mine);
  assert.deepEqual(ids(p).filter((x) => x !== 'mine'), before);
  assert.equal(p.queue[p.queueIdx + 1].id, before[idx + 1]);
});

test('Play next and Add to end of queue: "… · Undo" takes the entry back', { skip }, async () => {
  const { p, act } = await setup();
  const before = ids(p), idx = p.queueIdx;
  const a = { id: 'a', title: 'Alpha' }, b = { id: 'b', title: 'Beta' };
  act(a, 'Play next');
  assert.equal(p.queue[idx + 1], a);
  const ta = __tsToasts.at(-1);
  assert.equal(ta.msg, 'Playing “Alpha” next.');
  assert.equal(ta.label, 'Undo');
  act(b, 'Add to end');
  assert.equal(p.queue.at(-1), b);
  const tb = __tsToasts.at(-1);
  assert.equal(tb.msg, 'Added “Beta” to the end of the queue.');
  ta.fn();
  tb.fn();
  assert.deepEqual(ids(p), before);
});

test('Play next with nothing on starts the track, and the toast says so (no "next", no Undo)', { skip }, () => {
  const p = makePlayer();
  const ctx = { player: p, toast() {}, showSheet() {} };
  const mine = { id: 'h0', title: 'Hubbard 0' };
  trackActions(mine, ctx).find((a) => a.label.includes('Play next')).onSelect();
  assert.deepEqual(ids(p), ['h0']);
  assert.equal(p.queueIdx, 0);
  assert.equal(p.current, mine);
  assert.equal(p.env.plays.at(-1), 'h0');
  const t = __tsToasts.at(-1);
  assert.equal(t.msg, 'Playing “Hubbard 0”.');
  assert.equal(t.info, true);
});

test('Share… is offered only while sharing is on for this account, with the row\'s tune', { skip }, () => {
  globalThis.__tsShare = false;
  assert.ok(!trackActions({ id: 'x', title: 'X' }, { player: null }).some((a) => a.label.includes('Share')));
  globalThis.__tsShare = true;
  const share = trackActions({ id: 'x', title: 'X', subsong: 2 }, { player: null }).find((a) => a.label.includes('Share'));
  assert.ok(share);
  share.onSelect();
  assert.deepEqual(globalThis.__tsShared, { items: [{ id: 'x', subsong: 2 }], title: 'X' });
  globalThis.__tsShare = false;
});

test('sharing off: an admin\'s Share… says where it is turned on; nobody else gets one', { skip }, () => {
  const sheets = [];
  const ctx = { player: null, showSheet: (o) => sheets.push(o) };
  globalThis.__tsShare = false;
  for (const role of ['edit', 'readonly', 'listener']) {
    globalThis.__tsRole = role;
    assert.ok(!trackActions({ id: 'x', title: 'X' }, ctx).some((a) => a.label.includes('Share')), role);
  }
  globalThis.__tsRole = 'admin';
  const entry = trackActions({ id: 'x', title: 'X' }, ctx).find((a) => a.label.includes('Share'));
  assert.ok(entry, 'admin, sharing off: the entry');
  globalThis.__tsShared = null;
  entry.onSelect();
  assert.equal(globalThis.__tsShared, null, 'no link is made');
  assert.equal(sheets.length, 1);
  assert.equal(sheets[0].title, 'Public share links are off');
  assert.match(sheets[0].text, /Turn on Public share links on the desktop under Settings › Services/);
  assert.deepEqual(sheets[0].actions, []);
  // not known yet (the phone's config not read): no entry rather than a wrong note
  globalThis.__tsShare = null;
  assert.ok(!trackActions({ id: 'x', title: 'X' }, ctx).some((a) => a.label.includes('Share')));
  // on: the admin's entry makes a link
  globalThis.__tsShare = true;
  trackActions({ id: 'y', title: 'Y' }, ctx).find((a) => a.label.includes('Share')).onSelect();
  assert.deepEqual(globalThis.__tsShared, { items: ['y'], title: 'Y' });
  globalThis.__tsShare = false;
  globalThis.__tsRole = undefined;
});
