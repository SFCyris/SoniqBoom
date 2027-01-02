// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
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
    export const ADLIB_FORMAT_NAMES = new Set(['AdLib Tracker 2']);
    export const UADE_FORMAT_NAMES = new Set(['AHX']);`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/export_audio.js') && specifier === './player.js') {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS['../player.js']), shortCircuit: true };
    }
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
    this._q = new Map(); this._text = ''; this.style = {};
    const cls = new Set();
    this.classList = { toggle: (c, on) => { if (on ?? !cls.has(c)) cls.add(c); else cls.delete(c); },
                       add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) };
  }
  set innerHTML(_) { this._q.clear(); this.children = []; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  hasAttribute(k) { return k in this.attrs; }
  toggleAttribute(k, on) { const v = on ?? !(k in this.attrs); if (v) this.attrs[k] = ''; else delete this.attrs[k]; return v; }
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
  focus() { globalThis.document.activeElement = this; }
  remove() {}
}
globalThis.document = {
  hidden: false,
  activeElement: null,
  body: { appendChild() {} },
  createElement: (tag) => new El(tag),
  createDocumentFragment: () => Object.assign(new El('#fragment'), { isFragment: true }),
};
globalThis.window = globalThis.window || { addEventListener() {}, devicePixelRatio: 1 };
// (the notices: ``said`` — Toast.announce's lines; ``notices`` — Toast.action's)
const said = [], notices = [];
globalThis.window.Toast = {
  announce: (m) => said.push(m),
  action: (msg, label, fn, ms, opts) => {
    const span = new El('span'); span.textContent = msg;
    const el = Object.assign(new El('div'), { firstChild: span, isConnected: true });
    notices.push({ msg, label, fn, ms, opts, el });
    return el;
  },
  dismiss: (el) => { el.isConnected = false; },
  info: (m) => notices.push({ msg: m, label: null }),
  error: (m) => notices.push({ msg: m, label: null }),
};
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
const server = { voices: 9, scope: 'full', have: null, notPlaying: 0, family: 'sid', instruments: null };
const exportCalls = [];
let exportPoll = null;          // the state an export's poll reads (a test sets it)
let exportPost = null;          // the POST's answer ({status, body}; default: 202 rendering)
let exportGone = false;         // GET /api/exports/{id} answers 404
let exportPostBody = null;      // a 202's body other than "rendering" (a quick export: done at once)
let exportOpts = null;          // GET /api/exports/options (null: unreadable — no Logic Pro keys)
// (the page's events — export_audio.exportOptionsChanged's)
const pageEvents = new EventTarget();
globalThis.addEventListener = pageEvents.addEventListener.bind(pageEvents);
globalThis.dispatchEvent = pageEvents.dispatchEvent.bind(pageEvents);
globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  await new Promise((r) => setTimeout(r, 2));
  if (u === '/api/exports/options') {
    exportCalls.push(`GET ${u}`);
    return { ok: !!exportOpts, status: exportOpts ? 200 : 500, json: async () => exportOpts };
  }
  if (u.includes('/export?') || u.startsWith('/api/exports/')) {
    exportCalls.push(`${opts.method || 'GET'} ${u}`);
    if (opts.method === 'POST' && exportPost) {
      return { ok: false, status: exportPost.status, json: async () => exportPost.body };
    }
    if (!opts.method && exportGone) return { ok: false, status: 404, json: async () => ({}) };
    const body = opts.method === 'POST' ? (exportPostBody || { id: 'x1', state: 'rendering', phase: 'render', progress: 0 })
      : opts.method === 'DELETE' ? { ok: true } : exportPoll;
    return { ok: true, status: opts.method === 'POST' ? 202 : 200, json: async () => body };
  }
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
  const voices = Array.from({ length: server.voices }, (_, i) => (server.family === 'tracker'
    ? `Channel ${i + 1}` : `SID ${1 + (i / 3 | 0)} Voice ${1 + i % 3}`));
  const body = { family: server.family, voices, mute: true, scope: true, rate: 44100, scope_rate: 22050,
                 pending: false, playing: true, reason: '' };
  if (server.instruments) Object.assign(body, { instruments: server.instruments.length, instrument_list: server.instruments });
  if (server.source === false) body.source = false;
  return { ok: true, status: 200, json: async () => body, headers: { get: () => null },
           arrayBuffer: async () => new ArrayBuffer(0) };
};

const { mountVoicesTab, mixer } = HOOKS
  ? await import('../../soniqboom/frontend/js/voices/voices_tab.js') : { mountVoicesTab: null, mixer: null };
// (the same module the tab uses: its "Half done." time a test may shorten)
const EA = HOOKS ? await import('../../soniqboom/frontend/js/export_audio.js') : {};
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
  server.voices = 9; server.scope = 'full'; server.have = null; server.family = 'sid'; server.instruments = null;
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

test('a 64-channel module: compact rows, and Mute / Solo of channels past 32 (BigInt masks)', { skip }, async () => {
  await fresh();
  server.voices = 64;
  tab('voices');
  await settle(40);
  assert.equal(listEl.children.length, 64);
  assert.equal(listEl.classList.contains('ti-voices-many'), true);
  const all = (1n << 64n) - 1n;
  assert.equal(mixer.audible, all);
  const row = listEl.children[40];
  row.querySelector('.ti-voice-m').click();                       // mute channel 41
  assert.equal(mixer.audible, all & ~(1n << 40n));
  assert.equal(row.querySelector('.ti-voice-m').attrs['aria-pressed'], 'true');
  assert.equal(row.classList.contains('ti-voice-off'), true);
  listEl.children[63].querySelector('.ti-voice-s').click();      // solo channel 64
  assert.equal(mixer.audible, 1n << 63n);
  assert.equal(listEl.children[0].classList.contains('ti-voice-off'), true);
  const reset = pane.querySelector('.ti-voices-reset');
  // (U1: "All voices" keeps its place either way — shown, or invisible but laid out)
  assert.equal(reset.hidden, false);
  assert.equal(reset.style.visibility, '');
  reset.focus();
  reset.click();                                                  // "All voices"
  assert.equal(mixer.audible, all);
  assert.equal(reset.hidden, false);
  assert.equal(reset.style.visibility, 'hidden');
  assert.equal(document.activeElement, listEl.children[0].querySelector('.ti-voice-m'));
  assert.equal(row.querySelector('.ti-voice-m').attrs['aria-pressed'], 'false');
  // back to a 9-voice tune: Number masks again, rows not compact
  server.voices = 9;
  mixer.detach();
  emit('trackchange', TUNE);
  await settle(40);
  assert.equal(listEl.children.length, 9);
  assert.equal(listEl.classList.contains('ti-voices-many'), false);
  listEl.children[1].querySelector('.ti-voice-m').click();
  assert.equal(mixer.audible, 0b111111101);
});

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

test('a libgme, AdLib or tracker tune starting is read ahead too (its mix run, its meter)', { skip, timeout: 12000 }, async () => {
  await fresh();
  const V = { id: 't-vgz', format: 'SPC' }, A = { id: 't-a2m', format: 'AdLib Tracker 2' },
    M = { id: 't-mod', format: 'ProTracker', genre: ['Tracker', 'Module'] },
    U = { id: 't-uade', format: 'ProTracker', genre: ['Amiga', 'Module'] },
    H = { id: 't-ahx', format: 'AHX' };
  for (const t of [V, A, M, U, H]) {
    player.currentTrack = t;
    emit('trackchange', t);
    await settle(1700);
  }
  const of = (id) => reads.filter((u) => u.includes(`/api/tracks/${id}/voices`)).length;
  assert.equal(of('t-vgz'), 1, `reads: ${reads.join(', ')}`);
  assert.equal(of('t-a2m'), 1, `reads: ${reads.join(', ')}`);
  assert.equal(of('t-mod'), 1, `reads: ${reads.join(', ')}`);
  assert.equal(of('t-uade'), 0, 'a module uade plays has no mixer');
  assert.equal(of('t-ahx'), 0, 'AHX (uade) has no mixer');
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

test('an export follows its tune: under another tune it says whose, the keys wait, none engaged; an ended line goes with it', { skip, timeout: 10000 }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  const zip = pane.querySelector('.ti-voices-zip');
  const words = pane.querySelector('.ti-voices-export-words');
  const line = pane.querySelector('.ti-voices-export');
  const cancel = pane.querySelector('.ti-voices-export-cancel');
  assert.equal(pane.querySelector('.ti-voices-save').hidden, false);
  assert.equal(zip.textContent, 'Download all stems (ZIP)');               // (a SID: one key)
  assert.equal(pane.querySelector('.ti-voices-zip-inst').hidden, true);
  exportPoll = { id: 'x1', state: 'rendering', phase: 'files', progress: 0.3, files_done: 3, files_total: 10 };
  zip.click();
  // (N7: the line and its Cancel at once; "Starting…" and the engaged look wait 400 ms)
  assert.equal(words.textContent, '');
  assert.equal(line.hidden, false);
  assert.equal(cancel.hidden, false);
  assert.equal(zip.hasAttribute('data-busy'), false);
  assert.ok(zip.disabled);
  await settle(800);
  assert.equal(words.textContent, 'All stems: 3 of 10 files');
  assert.ok(zip.hasAttribute('data-busy') && zip.disabled);
  // the panel moves to another tune (not playing): the line names the export's
  show(OTHER);
  await settle(20);
  assert.equal(words.textContent, 'All stems of “Three chips”: 3 of 10 files');
  assert.equal(zip.hasAttribute('data-busy'), false);
  assert.ok(zip.disabled);
  assert.equal(zip.title, 'Another export is being made — wait for it or cancel it');
  rows: for (const r of listEl.children) { assert.fail(`rows for a tune not playing: ${r}`); break rows; }
  // Cancel: removed on the server, said; the line goes once the panel shows another tune
  said.length = 0;
  cancel.focus();
  cancel.click();
  await settle(30);
  assert.ok(exportCalls.includes('DELETE /api/exports/x1'), exportCalls.join('\n'));
  assert.equal(words.textContent, 'Cancelled — nothing was saved.');
  // (seen under the other tune too: said, and focus back on the key — not lost)
  assert.deepEqual(said, ['Cancelled — nothing was saved.']);
  assert.equal(document.activeElement, zip);
  assert.equal(zip.disabled, false);
  show(TUNE);
  await settle(30);
  assert.equal(line.hidden, true);
  exportPoll = null;
});

test('a ZIP from the tab: focus to Cancel, the phases said, then Download again focused and kept until the file is gone', { skip, timeout: 15000 }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  said.length = 0; notices.length = 0; exportCalls.length = 0;
  const zip = pane.querySelector('.ti-voices-zip');
  const words = pane.querySelector('.ti-voices-export-words');
  const cancel = pane.querySelector('.ti-voices-export-cancel');
  const again = pane.querySelector('.ti-voices-export-again');
  const bar = pane.querySelector('.ti-voices-export-bar');
  exportPoll = { id: 'x1', state: 'rendering', phase: 'render', progress: 0 };
  const halfWas = EA.HALF_AFTER.ms;
  EA.HALF_AFTER.ms = 600;                                        // (a long export, in test time)
  zip.focus();
  zip.click();
  assert.equal(document.activeElement, cancel);                  // (U9: the key pressed waits now)
  assert.equal(cancel.hidden, false);
  await settle(800);
  assert.match(words.textContent, /^Rendering “Three chips” first…/);
  assert.equal(bar.hasAttribute('value'), false);                 // (no fraction while it renders)
  exportPoll = { id: 'x1', state: 'rendering', phase: 'files', progress: 0.6, files_done: 6, files_total: 10 };
  await settle(800);
  assert.equal(words.textContent, 'All stems: 6 of 10 files');
  exportPoll = { id: 'x1', state: 'done', phase: 'files', progress: 1, files_done: 10, files_total: 10,
                 filename: 'Three chips - stems.zip', size: 24_600_000, source: true, source_files: 1, stems: 9 };
  await settle(800);
  assert.equal(words.textContent,
    'Sent to your downloads: “Three chips - stems” (24.6 MB) — the full mix, 9 voices and the source file.');
  assert.equal(again.hidden, false);
  assert.equal(again.href, '/api/exports/x1/file');
  assert.equal(cancel.hidden, true);
  assert.equal(document.activeElement, again);                   // (on to the way on)
  assert.deepEqual(said, ['Saving all stems of “Three chips”.', 'Rendered — making 10 files.', 'Half done.',
                          words.textContent]);                    // (4 at most: start, files, half, end)
  EA.HALF_AFTER.ms = halfWas;
  assert.equal(notices.length, 0);                               // (seen on the line: no notice)
  assert.ok(zip.disabled === false && !zip.hasAttribute('data-busy'));
  // Download again: a link — no new export
  const posts = exportCalls.filter((c) => c.startsWith('POST')).length;
  again.click();
  assert.equal(exportCalls.filter((c) => c.startsWith('POST')).length, posts);
  // the tab shown again after the file went: no key, said so
  exportGone = true;
  tab('info'); tab('voices');
  await settle(60);
  assert.equal(words.textContent, 'This file is no longer kept — save it again.');
  assert.equal(again.hidden, true);
  exportGone = false; exportPoll = null;
  show(OTHER); await settle(20); show(TUNE); await settle(20);
});

test('a refused ZIP: Try again starts it again, Play plays the tune; the panel closed mid-export moves it to a notice', { skip, timeout: 15000 }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  notices.length = 0; exportCalls.length = 0;
  const zip = pane.querySelector('.ti-voices-zip');
  const words = pane.querySelector('.ti-voices-export-words');
  const retry = pane.querySelector('.ti-voices-export-retry');
  const play = pane.querySelector('.ti-voices-export-play');
  const line = pane.querySelector('.ti-voices-export');
  exportPost = { status: 429, body: { detail: 'Other exports are still being made — try again when they are done.' } };
  zip.focus();
  zip.click();
  await settle(40);
  // (P6: the server's sentence after "Not saved:" starts lower-case)
  assert.equal(words.textContent, 'Not saved: other exports are still being made — try again when they are done.');
  assert.ok(line.classList.contains('ti-voices-export-error'));
  assert.equal(retry.hidden, false);
  assert.equal(play.hidden, true);
  assert.equal(document.activeElement, retry);
  exportPost = { status: 409, body: { detail: 'Play this tune first.' } };
  retry.click();
  await settle(40);
  assert.equal(exportCalls.filter((c) => c.startsWith('POST')).length, 2);      // (Try again: asked again)
  assert.equal(words.textContent, 'Not saved: play this tune first.');
  assert.equal(play.hidden, false);
  assert.equal(retry.hidden, true);
  const played = [];
  player.playTrack = (t) => played.push(t.id);
  play.click();
  assert.deepEqual(played, ['t-3sid']);
  delete player.playTrack;
  // started, then the panel closes: on in a notice with Cancel and no ×
  exportPost = null;
  exportPoll = { id: 'x1', state: 'rendering', phase: 'render', progress: 0 };
  zip.click();
  await settle(40);
  overlay.classList.add('hidden');
  overlay.dispatchEvent(new CustomEvent('trackinfo:close'));
  await settle(20);
  const n = notices.find((x) => x.label === 'Cancel');
  assert.ok(n, JSON.stringify(notices.map((x) => x.msg)));
  assert.equal(n.opts?.closable, false);
  assert.equal(n.ms, 0);
  n.fn();                                                     // (its Cancel)
  await settle(800);
  assert.ok(exportCalls.includes('DELETE /api/exports/x1'), exportCalls.join('\n'));
  overlay.classList.remove('hidden');
  exportPoll = null;
  show(OTHER); await settle(20); show(TUNE); await settle(20);
});

// ── N7: a quick export (its stems kept on the server) never flashes ─────────
test('a quick export: no "Starting…", no engaged flash, focus Cancel → Download again, one thing said', { skip, timeout: 10000 }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  said.length = 0;
  const zip = pane.querySelector('.ti-voices-zip');
  const words = pane.querySelector('.ti-voices-export-words');
  const cancel = pane.querySelector('.ti-voices-export-cancel');
  const again = pane.querySelector('.ti-voices-export-again');
  exportPostBody = { id: 'q1', state: 'done', phase: 'files', progress: 1, files_done: 10, files_total: 10,
                     filename: 'Three chips - stems.zip', size: 24_600_000, source: true, source_files: 1, stems: 9 };
  const trace = [];
  zip.focus();
  zip.click();
  assert.equal(document.activeElement, cancel);
  for (let i = 0; i < 6; i++) { trace.push([words.textContent, zip.hasAttribute('data-busy')]); await settle(100); }
  assert.ok(!trace.some(([w]) => /Starting|Rendering/.test(w)), JSON.stringify(trace));
  assert.ok(!trace.some(([, busy]) => busy), JSON.stringify(trace));
  assert.match(words.textContent, /^Sent to your downloads: “Three chips - stems”/);
  assert.equal(document.activeElement, again);
  assert.deepEqual(said, [words.textContent]);                    // (the end alone)
  exportPostBody = null;
  show(OTHER); await settle(20); show(TUNE); await settle(20);
});

// ── P3 / P5: an export in its files phase within QUIET_MS ─────────────────
test('files under way before the quiet ends: no words or fraction flashed, one start line with the number, no "Half done."', { skip, timeout: 10000 }, async () => {
  await fresh();
  tab('voices');
  await settle(40);
  said.length = 0;
  const zip = pane.querySelector('.ti-voices-zip');
  const words = pane.querySelector('.ti-voices-export-words');
  const bar = pane.querySelector('.ti-voices-export-bar');
  const files = { id: 'f1', state: 'rendering', phase: 'files', progress: 0.8, files_done: 8, files_total: 10 };
  exportPostBody = files;
  exportPoll = files;
  zip.click();
  await settle(150);
  // (P5: quiet — no words, no fraction, whatever the phase)
  assert.deepEqual([words.textContent, bar.hasAttribute('value')], ['', false]);
  await settle(450);
  assert.equal(words.textContent, 'All stems: 8 of 10 files');
  assert.ok(Math.abs(bar.value - 0.8) < 1e-9);
  exportPoll = { ...files, state: 'done', progress: 1, files_done: 10, filename: 'Three chips - stems.zip',
                 size: 24_600_000, source: true, source_files: 1, stems: 9 };
  await settle(900);
  assert.match(words.textContent, /^Sent to your downloads/);
  // (P3: start and files in one line; past half within 5 s: no "Half done.")
  assert.deepEqual(said, ['Saving all stems of “Three chips” — 10 files.', words.textContent]);
  exportPostBody = null; exportPoll = null;
  show(OTHER); await settle(20); show(TUNE); await settle(20);
});

// ── N5 / N3: a tracker module — "channels", and its instruments one by one ──
const MOD = { id: 't-mod', title: 'Action', format: 'ProTracker' };
const INSTR = [{ n: 1, nn: '01', name: 'Kick' }, { n: 3, nn: '03', name: 'Bass' }, { n: 5, nn: '05', name: 'Lead' }];

test('a tracker module\'s words say channels; another family keeps voices', { skip, timeout: 10000 }, async () => {
  await fresh();
  // (not playing yet: told by its format)
  show(MOD);
  tab('voices');
  await settle(40);
  assert.equal(statusEl.textContent, 'Play this tune to mute, solo, watch and download its channels.');
  server.family = 'tracker'; server.voices = 4;
  player.currentTrack = MOD;
  mixer.detach();
  emit('trackchange', MOD);
  await settle(60);
  assert.equal(statusEl.textContent, '4 channels');
  assert.equal(pane.querySelector('.ti-voices-reset').textContent, 'All channels');
  assert.equal(listEl.getAttribute('aria-label'), 'Channels');
  // (the save row's note: a module's ZIPs carry its samples too — §3: two sentences)
  assert.equal(pane.querySelector('.ti-voices-save-note').textContent,
    'FLAC files of the full mix and of each channel or instrument (sample) that is heard, alone. With the module’s source file and its samples as WAV files.');
  assert.equal(pane.querySelector('.ti-voices-zip').dataset.title,
    'The full mix and every channel that is heard, alone (FLAC), with the source file and the samples (WAV), in one ZIP');
  assert.equal(pane.querySelector('.ti-voices-zip-inst').dataset.title,
    'The full mix and every instrument (or sample) that is heard, alone (FLAC), with the source file and the samples (WAV), in one ZIP');
  // (P1: "Channel n" is only the row's number — marked, so a narrow panel shows the number; the name whole in its title)
  const row0 = listEl.children[0];
  assert.equal(row0.dataset.generic, '');
  assert.equal(row0.querySelector('.ti-voice-name').title, 'Channel 1');
  // (no source file in the ZIPs: its sentence — and the samples, from it — left out whole)
  server.source = false;
  mixer.detach();
  emit('trackchange', MOD);
  await settle(60);
  assert.equal(pane.querySelector('.ti-voices-save-note').textContent,
    'FLAC files of the full mix and of each channel or instrument (sample) that is heard, alone.');
  assert.equal(pane.querySelector('.ti-voices-zip').dataset.title, 'The full mix and every channel that is heard, alone (FLAC), in one ZIP');
  delete server.source;
  server.voices = 1;
  mixer.detach();
  emit('trackchange', MOD);
  await settle(60);
  assert.equal(statusEl.textContent, '1 channel');
  // a SID again: voices
  player.currentTrack = TUNE;
  server.family = 'sid'; server.voices = 3;
  show(TUNE);
  mixer.detach();
  emit('trackchange', TUNE);
  await settle(60);
  assert.equal(statusEl.textContent, '3 voices');
  assert.equal(pane.querySelector('.ti-voices-reset').textContent, 'All voices');
  assert.doesNotMatch(pane.querySelector('.ti-voices-save-note').textContent, /samples/);
  assert.equal(pane.querySelector('.ti-voices-save-note').textContent,
    'FLAC files of the full mix and of each voice that is heard, alone, with the tune’s source file.');
  // ("SID 1 Voice 1" is a name of its own: not marked)
  assert.equal(listEl.children[0].dataset.generic, undefined);
});

test('one instrument alone: the list (collapsed, one Tab stop, arrows), its key asks kind=instrument', { skip, timeout: 10000 }, async () => {
  await fresh();
  server.family = 'tracker'; server.voices = 4; server.instruments = INSTR;
  player.currentTrack = MOD;
  show(MOD);
  tab('voices');
  await settle(60);
  const wrap = pane.querySelector('.ti-voices-inst');
  const toggle = pane.querySelector('.ti-voices-inst-toggle');
  const list = pane.querySelector('.ti-voices-inst-list');
  assert.equal(wrap.hidden, false);
  assert.equal(pane.querySelector('.ti-voices-inst-k').textContent, ' (3)');
  assert.notEqual(toggle.getAttribute('aria-expanded'), 'true');      // (the markup's "false": collapsed)
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(list.hidden, false);
  const keys = list.children.map((li) => li.querySelector('.ti-inst-save'));
  assert.deepEqual(list.children.map((li) => li.querySelector('.ti-inst-n').textContent), ['01', '03', '05']);
  assert.deepEqual(keys.map((b) => b.tabIndex), [0, -1, -1]);
  assert.equal(keys[2].getAttribute('aria-label'), 'Download 05 Lead alone (FLAC)');
  const key = (k) => list.dispatchEvent(Object.assign(new Event('keydown', { cancelable: true }), { key: k }));
  key('ArrowDown');
  assert.equal(document.activeElement, keys[1]);
  assert.deepEqual(keys.map((b) => b.tabIndex), [-1, 0, -1]);
  key('End');
  assert.equal(document.activeElement, keys[2]);
  key('Home');
  assert.equal(document.activeElement, keys[0]);
  // its key: the instrument alone
  exportCalls.length = 0;
  exportPoll = { id: 'x1', state: 'rendering', phase: 'files', progress: 0.2, files_done: 0, files_total: 1 };
  keys[2].focus();
  keys[2].click();
  assert.equal(document.activeElement, pane.querySelector('.ti-voices-export-cancel'));
  await settle(800);
  assert.ok(exportCalls.some((c) => /^POST \/api\/tracks\/t-mod\/export\?kind=instrument&instrument=5(&|$)/.test(c)),
    exportCalls.join('\n'));
  assert.equal(pane.querySelector('.ti-voices-export-words').textContent, '“05 Lead”: making the FLAC…');
  assert.ok(keys[2].hasAttribute('data-busy') && keys[0].disabled && !keys[0].hasAttribute('data-busy'));
  pane.querySelector('.ti-voices-export-cancel').click();
  await settle(30);
  exportPoll = null;
  // a SID: no list
  server.family = 'sid'; server.voices = 3; server.instruments = null;
  player.currentTrack = TUNE;
  show(TUNE);
  mixer.detach();
  emit('trackchange', TUNE);
  await settle(60);
  assert.equal(wrap.hidden, true);
  show(OTHER); await settle(20); show(TUNE); await settle(20);
});

// ── LX: the Logic Pro project and the MIDI file keys ──────────────────────
test('LX: Logic Pro project (and a tracker\'s MIDI file) beside the stems keys, with the switch on; the note says what the project holds', { skip, timeout: 10000 }, async () => {
  await fresh();
  delete store.sb_logic_tracks;
  player.isRenderedTrack = () => true;                       // (export_audio.canSaveAudio)
  exportOpts = { source: true, source_for: 'all', tunes_max: 50, logic: true };
  EA.exportOptionsChanged();
  tab('voices');
  await settle(60);
  const logic = pane.querySelector('.ti-voices-zip-logic');
  const midi = pane.querySelector('.ti-voices-zip-midi');
  const note = pane.querySelector('.ti-voices-save-note');
  // a SID: the project, no MIDI file
  assert.deepEqual([logic.hidden, midi.hidden], [false, true]);
  assert.equal(note.textContent, 'FLAC files of the full mix and of each voice that is heard, alone, with the tune’s source file.'
    + ' The Logic Pro project has an audio track per voice and the source file.');
  // a tracker module: both, and its sentence — per channel, or per channel and instrument as this browser says
  server.family = 'tracker'; server.voices = 4;
  player.currentTrack = MOD;
  show(MOD);
  mixer.detach();
  emit('trackchange', MOD);
  await settle(60);
  assert.deepEqual([logic.hidden, midi.hidden], [false, false]);
  assert.match(note.textContent, / The Logic Pro project has an audio track per channel with a region per note, the notes as MIDI tracks, a Sampler instrument file for each, the MIDI file and the source file\.$/);
  exportCalls.length = 0;
  EA.setLogicTracks('instrument');                           // (Settings: the row saved)
  assert.equal(store.sb_logic_tracks, 'instrument');
  assert.match(note.textContent, / an audio track per channel and instrument with a region per note/);   // (at once)
  await settle(40);
  assert.ok(!exportCalls.includes('GET /api/exports/options'), 'a setting of this browser: the options not read again');
  assert.match(note.textContent, / an audio track per channel and instrument with a region per note/);
  assert.deepEqual([logic.hidden, midi.hidden], [false, false]);
  // the project: asked with the setting; the keys wait, the line as the stems'
  exportCalls.length = 0; said.length = 0;
  exportPoll = { id: 'L1', state: 'rendering', phase: 'files', progress: 0.5, files_done: 6, files_total: 12, family: 'tracker' };
  logic.focus();
  logic.click();
  const cancel = pane.querySelector('.ti-voices-export-cancel');
  assert.equal(document.activeElement, cancel);
  await settle(800);
  assert.ok(exportCalls.some((c) => c === 'POST /api/tracks/t-mod/export?kind=logic&tracks=instrument'), exportCalls.join('\n'));
  const words = pane.querySelector('.ti-voices-export-words');
  assert.equal(words.textContent, 'Logic Pro project: 6 of 12 files');
  assert.ok(logic.disabled && logic.hasAttribute('data-busy'));
  assert.ok(midi.disabled && !midi.hasAttribute('data-busy'));
  assert.equal(midi.title, 'Another export is being made — wait for it or cancel it');
  assert.ok(pane.querySelector('.ti-voices-zip').disabled);
  assert.equal(said[0], 'Saving “Action” as a Logic Pro project — 12 files.');
  exportPoll = { id: 'L1', state: 'done', phase: 'files', progress: 1, family: 'tracker', filename: 'Artist - Action - LogicPro.zip',
                 size: 128_000_000, layout: 'notes', audio_tracks: 4, midi_tracks: 16, source: true, source_files: 1 };
  await settle(900);
  assert.equal(words.textContent, 'Sent to your downloads: “Artist - Action - LogicPro” (128.0 MB) — a Logic Pro project of 4 audio and 16 MIDI tracks, the full mix, the MIDI file and the source file.');
  const again = pane.querySelector('.ti-voices-export-again');
  assert.equal(document.activeElement, again);
  assert.equal(again.href, '/api/exports/L1/file');
  assert.ok(!logic.disabled && !midi.disabled);
  // the MIDI file: refused (the switch turned off meanwhile) — the server's words, no way out, the keys go
  // once the options read again say so; focus not lost with them
  exportCalls.length = 0;
  exportOpts = { ...exportOpts, logic: false };
  exportPost = { status: 403, body: { detail: 'Logic Pro and MIDI exports are turned off on this server.' } };
  midi.focus();
  midi.click();
  await settle(80);
  assert.ok(exportCalls.includes('POST /api/tracks/t-mod/export?kind=midi'), exportCalls.join('\n'));
  assert.ok(exportCalls.includes('GET /api/exports/options'), exportCalls.join('\n'));      // (read again)
  assert.equal(document.activeElement, pane.querySelector('.ti-voices-zip'));
  assert.equal(words.textContent, 'Not saved: Logic Pro and MIDI exports are turned off on this server.');
  assert.deepEqual(['retry', 'play', 'again'].map((k) => pane.querySelector(`.ti-voices-export-${k}`).hidden), [true, true, true]);
  assert.deepEqual([logic.hidden, midi.hidden], [true, true]);   // (the options read again: off)
  assert.doesNotMatch(note.textContent, /Logic Pro/);
  exportPost = null; exportPoll = null; exportOpts = null; delete store.sb_logic_tracks;
  EA.exportOptionsChanged();
  player.currentTrack = TUNE;
  server.family = 'sid'; server.voices = 9;
  show(TUNE); mixer.detach(); emit('trackchange', TUNE);
  await settle(60);
});

test('LX: an AdLib tune\'s project is per channel; with the switch off (or an older server) no key and no sentence', { skip, timeout: 10000 }, async () => {
  await fresh();
  player.isRenderedTrack = () => true;
  exportOpts = { source: true, source_for: 'all', tunes_max: 50, logic: true };
  EA.exportOptionsChanged();
  server.family = 'adlib'; server.voices = 9;
  tab('voices');
  mixer.detach(); emit('trackchange', TUNE);
  await settle(60);
  const logic = pane.querySelector('.ti-voices-zip-logic');
  const midi = pane.querySelector('.ti-voices-zip-midi');
  const note = pane.querySelector('.ti-voices-save-note');
  assert.deepEqual([logic.hidden, midi.hidden], [false, true]);
  assert.match(note.textContent, / The Logic Pro project has an audio track per channel and the source file\.$/);
  // (no source file in the ZIPs: the sentence names none)
  server.source = false;
  mixer.detach(); emit('trackchange', TUNE);
  await settle(60);
  assert.match(note.textContent, / The Logic Pro project has an audio track per channel\.$/);
  delete server.source;
  mixer.detach(); emit('trackchange', TUNE);
  await settle(60);
  for (const o of [{ source: true, source_for: 'all', tunes_max: 50, logic: false }, { source: true, source_for: 'all', tunes_max: 50 }]) {
    exportOpts = o;
    const was = [logic.hidden, note.textContent];
    EA.exportOptionsChanged();
    // (the keys and note as they were until the new options are in — no flicker)
    assert.deepEqual([logic.hidden, note.textContent], was);
    await settle(40);
    assert.deepEqual([logic.hidden, midi.hidden], [true, true]);
    assert.doesNotMatch(note.textContent, /Logic Pro/);
  }
  exportOpts = null;
  EA.exportOptionsChanged();
  server.family = 'sid';
  delete player.isRenderedTrack;
});
