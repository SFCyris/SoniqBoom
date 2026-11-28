// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Track Info panel's Voices tab (voices/voices_tab.js) against a stub
// player, viz engine and DOM: reads of the voices that land together (a tab
// click with a panel redraw, a track change) attach the mixer once — never a
// read that re-attaches, reads again, without end, the scopes left blank.  A
// redraw reads the voices again (a catalogue SID's chip count comes late);
// with reduced motion the still frame waits for every voice's data.
// Run: node --test tests/js/voices_tab.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

// (in-thread module hooks: Node 22.15 / 23.5 and later — skipped before)
const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

// ── the tab's imports: a stub player, viz engine and format sets ──────────
const STUBS = {
  '../player.js': 'export const Player = globalThis.__vtPlayer;',
  '../viz/engine.js': `export function registerViz() { return { refresh() {}, unregister() {} }; }
    export function vizGroupEnabled() { return true; }
    export function prefersReducedMotion() { return !!globalThis.__vtReducedMotion; }`,
  '../utils.js': `export const TRACKER_FORMAT_NAMES = new Set(['ProTracker']);
    export const CHIP_FORMAT_NAMES = new Set(['SPC']);
    export const ADLIB_FORMAT_NAMES = new Set(['AdLib Tracker 2']);`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && (context.parentURL.includes('/voices/voices_tab.js')
        || context.parentURL.includes('/voices/warm.js')) && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

// ── a DOM small enough for the tab ────────────────────────────────────────
class El extends EventTarget {
  constructor(tag = 'div') {
    super();
    this.tagName = tag; this.children = []; this.attrs = {}; this.dataset = {}; this.hidden = false;
    this._q = new Map(); this._text = '';
    const cls = new Set();
    this.classList = { toggle: (c, on) => { if (on ?? !cls.has(c)) cls.add(c); else cls.delete(c); },
                       add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) };
  }
  set innerHTML(_) { this._q.clear(); this.children = []; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  querySelector(sel) {
    if (!this._q.has(sel)) this._q.set(sel, new El());
    return this._q.get(sel);
  }
  get clientWidth() { return 200; }
  get clientHeight() { return 34; }
  // (a canvas: counts its frames — a clear each — and the traces drawn;
  // ``last``: how far the last frame's trace strays from the centre line, px)
  getContext() {
    const k = (this._ctx ||= { frames: 0, traces: 0, dev: 0, last: 0 });
    const at = (_x, y) => { k.dev = Math.max(k.dev, Math.abs(y - this.clientHeight / 2)); };
    return { clearRect: () => { k.frames++; k.dev = 0; k.last = 0; }, fillRect() {}, beginPath() {},
             moveTo: at, lineTo: at, stroke: () => { k.traces++; k.last = k.dev; },
             set fillStyle(_) {}, set strokeStyle(_) {}, set lineWidth(_) {} };
  }
  appendChild(c) {
    if (c && c.isFragment) this.children.push(...c.children);
    else this.children.push(c);
    return c;
  }
  click() { this.dispatchEvent(new Event('click')); }
}
globalThis.document = {
  hidden: false,
  createElement: (tag) => new El(tag),
  createDocumentFragment: () => Object.assign(new El('#fragment'), { isFragment: true }),
};
globalThis.window = globalThis.window || { addEventListener() {}, devicePixelRatio: 1 };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });

// ── the player and the server ─────────────────────────────────────────────
const handlers = {};
const TUNE = { id: 't-3sid', title: 'Three chips', format: 'SID' };
const OTHER = { id: 't-other', title: 'Another', format: 'SID' };
globalThis.__vtPlayer = {
  currentTrack: TUNE, currentTime: 12, playing: true, audio: { volume: 1, muted: false },
  on(evt, fn) { (handlers[evt] ||= []).push(fn); },
};
const emit = (evt, arg) => (handlers[evt] || []).forEach((fn) => fn(arg));

// The server: …/voices names ``server.voices`` SID voices; …/voices/pcm
// scope chunks are 202 while ``server.scope`` is 'none', every voice's data
// marked partial while 'partial', whole when 'full'; with ``server.have`` set,
// the voices from that one on are not rendered yet (silent, partial).
const reads = [], scopeAsks = [];
const server = { voices: 9, scope: 'full', have: null, notPlaying: 0 };
globalThis.fetch = async (url) => {
  const u = String(url);
  await new Promise((r) => setTimeout(r, 2));
  if (u.includes('/voices/pcm?')) {
    scopeAsks.push(u);
    const q = new URL(u, 'http://x').searchParams;
    const count = Number(q.get('count')), ch = server.voices;
    if (server.scope === 'none') return { ok: true, status: 202, headers: { get: () => null } };
    const short = server.have !== null && server.have < ch;
    const hdr = { 'X-Voices-Channels': String(ch), 'X-Voices-Frames': String(count), 'X-Voices-Done': '0',
                  'X-Voices-Partial': server.scope === 'partial' || short ? '1' : null };
    const pcm = new Int16Array(ch * count).map((_, i) =>
      (short && i >= server.have * count) ? 0 : Math.round(8000 * Math.sin(i / 7)));
    return { ok: true, status: 200, headers: { get: (k) => hdr[k] ?? null }, arrayBuffer: async () => pcm.buffer };
  }
  if (/\/voices(\?|$)/.test(u)) reads.push(u);
  if (/\/voices(\?|$)/.test(u) && server.notPlaying > 0) {
    server.notPlaying--;                       // (the play hasn't reached the server yet)
    const body = { family: 'sid', voices: [], mute: false, scope: false, pending: false, playing: false, reason: 'not-playing' };
    return { ok: true, status: 200, json: async () => body, headers: { get: () => null } };
  }
  const voices = Array.from({ length: server.voices }, (_, i) => `SID ${1 + (i / 3 | 0)} Voice ${1 + i % 3}`);
  const body = { family: 'sid', voices, mute: true, scope: true, rate: 44100, scope_rate: 22050,
                 pending: false, playing: true, reason: '' };
  return { ok: true, status: 200, json: async () => body, headers: { get: () => null },
           arrayBuffer: async () => new ArrayBuffer(0) };
};

const { mountVoicesTab, mixer } = HOOKS
  ? await import('../../soniqboom/frontend/js/voices/voices_tab.js') : { mountVoicesTab: null, mixer: null };
const overlay = new El('div');
const tabBtn = Object.assign(new El('button'), { id: 'ti-tab-voices' });
const tabInfo = new El('button');
const pane = new El('div');
if (HOOKS) mountVoicesTab({ overlay, tabBtn, pane, tabInfo });
const listEl = pane.querySelector('.ti-voices-list');
const statusEl = pane.querySelector('.ti-voices-status');
const settle = (ms) => new Promise((r) => setTimeout(r, ms));
const show = (track) => overlay.dispatchEvent(new CustomEvent('trackinfo:render', { detail: { track } }));
const tab = (name) => overlay.dispatchEvent(new CustomEvent('trackinfo:tab', { detail: { tab: name } }));
const player = globalThis.__vtPlayer;

// Each test from the same start: the panel on TUNE (playing), the Info tab
// current, the mixer detached, no reads counted.
async function fresh() {
  tab('info');
  mixer.detach();
  globalThis.__vtReducedMotion = false;
  server.voices = 9; server.scope = 'full'; server.have = null;
  player.currentTrack = TUNE;
  show(TUNE);
  await settle(20);
  reads.length = 0;
}
// The mixer's changes while a test runs: the tune it holds after each.
function watch() {
  const seen = [];
  const off = mixer.onChange(() => seen.push(mixer.track ? mixer.track.id : null));
  return { seen, off, attaches: () => seen.filter(Boolean).length };
}

test('a tab click and a panel redraw together: two reads, one attach', { skip }, async () => {
  await fresh();
  const w = watch();
  tab('voices');
  show(TUNE);                   // (the panel redrawn while the first read is out)
  await settle(150);
  w.off();
  assert.equal(reads.length, 2, `reads: ${reads.length}`);
  // the later read wins; the earlier one's answer attaches nothing
  assert.equal(w.attaches(), 1, `changes: ${JSON.stringify(w.seen)}`);
  // the mixer never reported "no track" while attaching (the loop's trigger)
  assert.ok(!w.seen.includes(null), `changes: ${JSON.stringify(w.seen)}`);
  assert.equal(mixer.track.id, TUNE.id);
  assert.equal(listEl.children.length, 9);
  assert.equal(statusEl.textContent, '9 voices');
});

test('a panel redraw of the tune shown keeps its rows: one quiet read, the same scopes', { skip }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  const rowsBefore = listEl.children.slice();
  assert.equal(rowsBefore.length, 9);
  reads.length = 0;
  const w = watch();
  show(TUNE);
  await settle(40);
  w.off();
  assert.equal(reads.length, 1);              // (the voices read again: the same)
  assert.equal(w.attaches(), 0);
  assert.equal(listEl.children.length, 9);
  rowsBefore.forEach((r, i) => assert.equal(listEl.children[i], r, `row ${i} was rebuilt`));
});

test('a redraw whose read names more voices (a SID chip count stored late) rebuilds the rows once', { skip }, async () => {
  await fresh();
  server.voices = 3;                          // (read as the tune started: one chip)
  tab('voices');
  await settle(40);
  assert.equal(listEl.children.length, 3);
  server.voices = 9;                          // its first play's read of the file landed
  reads.length = 0;
  const w = watch();
  show(TUNE);                                 // (Track Info redraws with the fields read)
  await settle(60);
  assert.equal(reads.length, 1);
  assert.equal(w.attaches(), 1, `changes: ${JSON.stringify(w.seen)}`);
  assert.equal(mixer.voices, 9);
  assert.equal(listEl.children.length, 9);
  assert.equal(statusEl.textContent, '9 voices');
  const rows9 = listEl.children.slice();
  show(TUNE);                                 // a later redraw: the same nine — kept
  await settle(60);
  w.off();
  assert.equal(w.attaches(), 1);
  rows9.forEach((r, i) => assert.equal(listEl.children[i], r, `row ${i} was rebuilt`));
});

test('a track change with the tab open: the old rows go at once, one attach for the new tune', { skip }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  reads.length = 0;
  const w = watch();
  player.currentTrack = OTHER;
  emit('trackchange', OTHER);   // (the mixer detaches; the tab reads on the change)
  // the old tune's rows are gone before the new read (their Mute / Solo did nothing)
  assert.equal(listEl.children.length, 0);
  assert.equal(statusEl.textContent, 'Reading the voices…');
  show(OTHER);                  // (the panel follows the tune)
  await settle(150);
  w.off();
  assert.equal(reads.length, 2, `reads: ${reads.length}`);
  assert.equal(w.attaches(), 1, `changes: ${JSON.stringify(w.seen)}`);
  assert.equal(mixer.track.id, OTHER.id);
  assert.equal(listEl.children.length, 9);
});

test('the mixer detached while the tab is hidden: opening it again reads once, attaches once', { skip }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  tab('info');
  player.currentTrack = OTHER;
  emit('trackchange', OTHER);   // (detaches while the Voices tab is not shown)
  show(OTHER);
  await settle(20);
  reads.length = 0;
  const w = watch();
  tab('voices');
  await settle(150);
  w.off();
  assert.equal(reads.length, 1, `reads: ${reads.length}`);
  assert.equal(w.attaches(), 1, `changes: ${JSON.stringify(w.seen)}`);
  assert.equal(mixer.track.id, OTHER.id);
  assert.equal(listEl.children.length, 9);
});

test('the mixer: an attach is one change, with the new tune already in place', { skip }, () => {
  const w = watch();
  mixer.attach(TUNE, { voices: ['A', 'B', 'C'], rate: 44100, scope_rate: 22050, scope: true });
  mixer.attach(OTHER, { voices: ['A', 'B', 'C'], rate: 44100, scope_rate: 22050, scope: true });
  mixer.detach();
  w.off();
  assert.deepEqual(w.seen, [TUNE.id, OTHER.id, null]);
  assert.equal(mixer.state, 'off');
});

// ── reduced motion: one still frame, once every voice's data is in ────────
const canvases = () => listEl.children.map((r) => r.querySelector('.ti-voice-scope')._ctx || { frames: 0, traces: 0 });
const frames = () => canvases().map((k) => k.frames);
const traced = () => canvases().filter((k) => k.traces > 0).length;
const showing = () => canvases().filter((k) => k.last > 2).length;   // voices with a wave in the frame

test('reduced motion: the still frame is drawn again once every voice is in, then never', { skip }, async () => {
  await fresh();
  globalThis.__vtReducedMotion = true;
  player.currentTime = 12.5;                  // (inside a scope chunk)
  server.scope = 'partial';                   // (some voices' renders still queued)
  tab('voices');
  await settle(1200);
  assert.equal(listEl.children.length, 9);
  const early = frames()[0];
  assert.ok(early >= 1 && early <= 2, `frames while partial: ${early}`);
  assert.equal(traced(), 9);
  server.scope = 'full';                      // the last renders reached the playhead
  await settle(1500);
  const done = frames()[0];
  assert.equal(done, early + 1, `one more frame once whole: ${early} → ${done}`);
  scopeAsks.length = 0;
  show(TUNE);                                 // a panel redraw keeps the frame
  await settle(1200);
  assert.equal(frames()[0], done, 'no frame after the whole one');
  assert.equal(scopeAsks.length, 0, `scope data asked after the frame: ${scopeAsks.length}`);
});

test('reduced motion: a tune whose voices take longer than 5 s still gets its frame', { skip, timeout: 20000 }, async () => {
  await fresh();
  globalThis.__vtReducedMotion = true;
  player.currentTime = 12.5;
  server.scope = 'none';                      // 202: nothing rendered yet
  tab('voices');
  await settle(5500);
  assert.equal(traced(), 0);
  server.scope = 'full';
  await settle(1200);
  assert.equal(traced(), 9, 'every voice drawn once its data came');
});

test('reduced motion: the still frame fills in as the voices come (3, then 8, then 9), then stops', { skip, timeout: 20000 }, async () => {
  await fresh();
  globalThis.__vtReducedMotion = true;
  player.currentTime = 12.5;
  server.have = 3;                            // (voices 4–9 queued for render slots)
  tab('voices');
  await settle(1200);
  assert.equal(showing(), 3, `voices showing: ${showing()}`);
  const f1 = frames()[0];
  server.have = 8;                            // five more rendered: still partial
  await settle(1500);
  assert.equal(showing(), 8, `voices showing: ${showing()}`);
  const f2 = frames()[0];
  assert.ok(f2 > f1, `a frame for the voices come in: ${f1} → ${f2}`);
  server.have = null;                         // every voice in
  await settle(1500);
  assert.equal(showing(), 9);
  const f3 = frames()[0];
  assert.ok(f3 > f2);
  scopeAsks.length = 0;
  await settle(1200);
  assert.equal(frames()[0], f3, 'no frame once whole');
  assert.equal(scopeAsks.length, 0);
});

test('reduced motion: the tab shown again draws a new still frame', { skip }, async () => {
  await fresh();
  globalThis.__vtReducedMotion = true;
  player.currentTime = 12.5;
  tab('voices');
  await settle(800);
  const done = frames()[0];
  assert.ok(done >= 1);
  tab('info');
  player.currentTime = 20.5;                  // (played on meanwhile)
  tab('voices');
  await settle(800);
  assert.ok(frames()[0] > done, `a new frame on showing the tab: ${done} → ${frames()[0]}`);
  assert.equal(showing(), 9);
});

test.after(() => { if (HOOKS) { tab('info'); mixer.detach(); globalThis.__vtReducedMotion = false; } });

// ── a SID tune's mixer warmed ahead of a click (api/voices.py sidmix) ─────
const store = {};
globalThis.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } };

test('the panel on the playing SID tune, another tab shown: its voices are read once, ahead', { skip }, async () => {
  await fresh();
  const THIRD = { id: 't-third', title: 'Third', format: 'SID' };
  player.currentTrack = THIRD;
  show(THIRD);                                     // (the Info tab is the one shown)
  await settle(30);
  assert.equal(reads.length, 1, `reads: ${reads.length}`);
  assert.ok(reads[0].includes('/api/tracks/t-third/voices'));
  show(THIRD);                                     // (a redraw: no second read)
  await settle(30);
  assert.equal(reads.length, 1);
  show(OTHER);                                     // (a tune that isn't playing: none)
  show({ id: 't-flac', format: 'FLAC' });          // (and not for a tune without voices)
  await settle(30);
  assert.equal(reads.length, 1);
  assert.equal(mixer.track, null, 'a read ahead attaches nothing');
});

test('a SID tune starting with the tab hidden is read ahead once its play has reached the server', { skip, timeout: 10000 }, async () => {
  await fresh();
  const B = { id: 't-b', format: 'SID' }, S = { id: 't-s', format: 'FLAC' };
  player.currentTrack = B;
  emit('trackchange', B);
  await settle(200);
  assert.equal(reads.length, 0, 'not before the play has reached the server');
  await settle(1500);
  assert.equal(reads.length, 1, `reads: ${reads.length}`);
  assert.ok(reads[0].includes('/api/tracks/t-b/voices'));
  assert.equal(mixer.track, null, 'a read ahead attaches nothing');
  assert.equal(Object.keys(store).length, 0, 'nothing kept in this browser');
  // a tune without voices, and a SID tune skipped before the read: none
  reads.length = 0;
  player.currentTrack = S;
  emit('trackchange', S);
  await settle(1700);
  const C = { id: 't-skipped', format: 'SID' };
  player.currentTrack = C;
  emit('trackchange', C);
  await settle(300);
  player.currentTrack = S;
  emit('trackchange', S);
  await settle(1700);
  assert.equal(reads.length, 0, `reads: ${reads.join(', ')}`);
});

test('a libgme or AdLib tune starting is read ahead too (its mix run, its meter)', { skip, timeout: 10000 }, async () => {
  await fresh();
  const V = { id: 't-vgz', format: 'SPC' }, A = { id: 't-a2m', format: 'AdLib Tracker 2' },
    M = { id: 't-mod', format: 'ProTracker' };
  for (const t of [V, A, M]) {
    player.currentTrack = t;
    emit('trackchange', t);
    await settle(1700);
  }
  const of = (id) => reads.filter((u) => u.includes(`/api/tracks/${id}/voices`)).length;
  assert.equal(of('t-vgz'), 1, `reads: ${reads.join(', ')}`);
  assert.equal(of('t-a2m'), 1, `reads: ${reads.join(', ')}`);
  assert.equal(of('t-mod'), 0, 'a tracker module has no mixer');
});

test('a read ahead the server answers "not playing" (its play not in yet) is asked again', { skip, timeout: 10000 }, async () => {
  await fresh();
  server.notPlaying = 2;
  const C = { id: 't-c', format: 'SID' };
  player.currentTrack = C;
  show(C);
  await settle(40);
  assert.equal(reads.length, 1);
  await settle(1600);
  assert.equal(reads.length, 2, `reads: ${reads.length}`);
  await settle(1600);
  assert.equal(reads.length, 3, 'asked until the server knows the play');
  await settle(1700);
  assert.equal(reads.length, 3, 'then no more');
  server.notPlaying = 0;
});

test('a SID tune played again after others is read ahead again (its run may be gone)', { skip, timeout: 15000 }, async () => {
  await fresh();
  const A = { id: 't-again', format: 'SID' }, X = { id: 't-x', format: 'FLAC' };
  for (const t of [A, X, A]) {
    player.currentTrack = t;
    emit('trackchange', t);
    await settle(1650);
  }
  const ofA = reads.filter((u) => u.includes('/api/tracks/t-again/voices')).length;
  assert.equal(ofA, 2, `reads of the tune: ${ofA}`);
});
