// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The Track Info Piano tab (sidview/sid_view.js) against a stub player, viz
// engine, worker, fetch and DOM: it reads the playing tune when the tab shows
// (the file's chips, the server's chip model), paints the snapshot for
// Player.currentTime, asks the worker ahead, dims while catching up, follows
// a subsong change and a track change (the panel moves with the queue),
// drops a stale generation's chunks, pauses when hidden and stops when the
// panel closes; slow play sets the element's rate with pitch preservation
// off, comes back after a reload of the element, and goes back to 1× for
// another tune, another track in the panel, a muted voice and casting.
// Run: node --test tests/js/sid_view_tab.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';
const HERE = path.dirname(fileURLToPath(import.meta.url));
const FRONT = path.resolve(HERE, '../../soniqboom/frontend');

// ── the tab's imports ─────────────────────────────────────────────────────
const STUBS = {
  '../player.js': 'export const Player = globalThis.__svPlayer;',
  '../viz/engine.js': `export function registerViz(o) { globalThis.__svViz = o; return { refresh() {}, unregister() {} }; }
    export function vizGroupEnabled() { return !globalThis.__svVizOff; }
    export function prefersReducedMotion() { return false; }`,
  '../sid-wasm-player.js': `export function sidWasmSupported() { return globalThis.__svWasm !== false; }
    export function isC64SidTrack(t) { return String((t && t.format) || '').toUpperCase() === 'SID'; }`,
  '../voices/warm.js': `export const tuneKey = (t) => t ? \`\${t.id}:\${Number.isInteger(t.subsong) ? t.subsong : ''}\` : '';
    export const sameTune = (a, b) => !!a && !!b && a.id === b.id
      && (Number.isInteger(a.subsong) ? a.subsong : null) === (Number.isInteger(b.subsong) ? b.subsong : null);`,
  '../voices/voices_tab.js': 'export const mixer = globalThis.__svMixer;',
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/sidview/sid_view.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

// ── a DOM just big enough: innerHTML is read for its tags (class, data-*,
// aria-*), selectors are one class name ─────────────────────────────────────
class El extends EventTarget {
  constructor(tag = 'div', attrs = {}) {
    super();
    this.tagName = tag.toUpperCase(); this.attrs = { ...attrs }; this.style = {};
    this.dataset = {}; this.hidden = false; this.disabled = false; this.desc = []; this.kids = []; this._text = '';
    for (const [k, v] of Object.entries(attrs)) if (k.startsWith('data-')) this.dataset[k.slice(5)] = v;
    const cls = new Set(String(attrs.class || '').split(/\s+/).filter(Boolean));
    this.classList = { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
                       toggle: (c, on) => { if (on ?? !cls.has(c)) cls.add(c); else cls.delete(c); } };
    const self = this;
    this._node = { nodeType: 3, nextSibling: null, get data() { return self._text; }, set data(v) { self._text = String(v); self.writes++; } };
    this.writes = 0;
  }
  set innerHTML(html) {
    this.desc = []; this.kids = []; this._text = '';
    for (const m of String(html).matchAll(/<([a-z]+)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*>/gi)) {
      const attrs = {};
      for (const a of m[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = a[2] ?? '';
      const el = new El(m[1], attrs);
      this.desc.push(el);
    }
    this.kids = this.desc.slice();
  }
  get children() { return this.kids; }
  set className(v) { for (const c of String(v).split(/\s+/).filter(Boolean)) this.classList.add(c); }
  set textContent(v) { this._text = String(v); this.desc = []; this.kids = []; this.writes++; }
  get textContent() { return this._text; }
  get firstChild() { return this._text !== '' || this.writes ? this._node : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  appendChild(c) { this.desc.push(c); this.kids.push(c); return c; }
  focus() { globalThis.document.activeElement = this; }
  all() { const out = []; for (const d of this.desc) { out.push(d, ...d.all()); } return out; }
  querySelectorAll(sel) { const c = sel.replace(/^\./, ''); return this.all().filter((e) => e.classList.contains(c)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
const byId = new Map();
globalThis.document = Object.assign(new EventTarget(), {
  hidden: false, activeElement: null,
  createElement: (t) => new El(t),
  getElementById: (id) => byId.get(id) || null,
});
globalThis.window = new EventTarget();
const store = new Map();
globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
globalThis.MutationObserver = class { constructor(fn) { this.fn = fn; globalThis.__svMO = this; } observe() {} disconnect() { this.off = true; } };

// ── the player, the worker, fetch ─────────────────────────────────────────
const handlers = {};
const audio = Object.assign(new EventTarget(), { playbackRate: 1, preservesPitch: true });
globalThis.__svPlayer = {
  currentTrack: null, currentTime: 0, audio,
  on(ev, fn) { (handlers[ev] ||= []).push(fn); },
  tuneLength(t) { return t.duration || 0; },
};
const emit = (ev) => { for (const fn of handlers[ev] || []) fn({}); };
const mixListeners = [];
globalThis.__svMixer = { state: 'off', onChange(fn) { mixListeners.push(fn); } };

const workers = [];
globalThis.Worker = class {
  constructor(url) { this.url = url; this.sent = []; this.dead = false; workers.push(this); }
  postMessage(m) { this.sent.push(m); }
  terminate() { this.dead = true; }
};
const fetched = [];
let renderStatus = { sid_model: 'auto', sid_model_force: false };
function psid({ chips = 1, ntsc = false, models = 1 << 4 } = {}) {
  const h = new Uint8Array(0x7C); h.set([0x50, 0x53, 0x49, 0x44]);
  h[5] = chips >= 3 ? 4 : chips === 2 ? 3 : 2;
  const f = ((ntsc ? 2 : 1) << 2) | models; h[0x76] = f >> 8; h[0x77] = f & 255;
  if (chips >= 2) h[0x7A] = 0x42;
  if (chips >= 3) h[0x7B] = 0x44;
  return h;
}
let sidFile = psid();
globalThis.fetch = async (url) => {
  fetched.push(url);
  if (url.includes('/render-status')) {
    if (!renderStatus) return { ok: false };
    return { ok: true, json: async () => renderStatus };
  }
  return { ok: true, arrayBuffer: async () => sidFile.slice().buffer };
};

const flush = () => new Promise((r) => setTimeout(r, 5));
const PAL = 4433618.75 * 4 / 18;
const regFor = (hz) => Math.round(hz * 16777216 / PAL);

// ── mount once ────────────────────────────────────────────────────────────
let mod, overlay, pane, tabBtn, panel, tabInfo, shownCalls;
async function mount() {
  mod = await import(path.join(FRONT, 'js/sidview/sid_view.js'));
  overlay = new EventTarget();
  pane = new El('div'); tabBtn = new El('button', { id: 'ti-tab-piano' }); tabBtn.id = 'ti-tab-piano';
  panel = new El('div'); tabInfo = new El('button'); tabInfo.click = () => overlay.dispatchEvent(new CustomEvent('trackinfo:tab', { detail: { tab: 'info' } }));
  shownCalls = [];
  mod.mountSidViewTab({ overlay, tabBtn, pane, tabInfo, panel,
    showPlaying: (t) => { shownCalls.push(t); show(t); } });
}
const show = (t) => overlay.dispatchEvent(new CustomEvent('trackinfo:render', { detail: { track: t } }));
const tab = (name) => overlay.dispatchEvent(new CustomEvent('trackinfo:tab', { detail: { tab: name } }));
const draw = () => globalThis.__svViz.draw();
const lastWorker = () => workers[workers.length - 1];
const sentOf = (w, type) => w.sent.filter((m) => m.type === type);
const reply = (w, m) => w.onmessage({ data: m });
const q = (sel) => pane.querySelectorAll(sel);
const status = () => pane.querySelector('.ti-sv-status').textContent;
const noteOf = (chip, v) => q('.ti-sv-chip')[chip].querySelectorAll('.r-note')[v].children[0].textContent;
// ``n`` snapshots for ``chips`` chips: voice 1 of chip c at ``hzOf(k, c)``, gate on
function regs(start, n, chips, hzOf, ctrl = 0x41) {
  const b = new Uint8Array(n * 32 * chips);
  for (let i = 0; i < n; i++) for (let c = 0; c < chips; c++) {
    const o = i * 32 * chips + c * 32, f = regFor(hzOf(start + i, c));
    b[o] = f & 255; b[o + 1] = f >> 8; b[o + 4] = typeof ctrl === 'function' ? ctrl(start + i) : ctrl; b[o + 6] = 0x00;
    b[o + 24] = 0x1F;
  }
  return b.buffer;
}

test('the tab reads the playing tune, paints the snapshot for the time, asks ahead, catches up', { skip }, async () => {
  await mount();
  const P = globalThis.__svPlayer;
  P.currentTrack = { id: 'a', format: 'SID', duration: 100 };
  sidFile = psid({ chips: 2 });
  show({ id: 'a', format: 'SID' });
  assert.equal(tabBtn.hidden, false);
  assert.equal(panel.classList.contains('ti-sv-sid'), true);   // (wide from the track shown, before any tab)
  tab('piano');
  assert.equal(panel.classList.contains('ti-sv-sid'), true);
  await flush();
  assert.ok(fetched.some((u) => u === '/api/tracks/a/sid'));
  assert.ok(fetched.some((u) => u === '/api/stream/a/render-status'));
  const w = lastWorker();
  const load = sentOf(w, 'load')[0];
  assert.equal(load.subsong, 0);
  assert.equal(load.max, 13000);                          // (100 s + 30) × 100 — render-status gave no length here
  assert.equal(load.model, 1);                            // (both chips 6581: chip 2 takes chip 1's)
  reply(w, { type: 'loaded', gen: load.gen, chips: 2, songs: 1, tune: 0 });
  assert.equal(q('.ti-sv-chip').length, 2);
  // 200 snapshots: chip 1 A4 then C4 from 1 s; chip 2 E5 throughout
  reply(w, { type: 'regs', gen: load.gen, start: 0, count: 200,
             regs: regs(0, 200, 2, (k, c) => (c ? 659.255 : k < 100 ? 440 : 261.626)) });
  P.currentTime = 0.5; draw();
  assert.equal(noteOf(0, 0), 'A4');
  assert.equal(noteOf(1, 0), 'E5');
  const mark = q('.ti-sv-chip')[0].querySelectorAll('.ti-sv-mark')[0];
  assert.equal(mark.style.left, `${(33 / 56 * 100).toFixed(3)}%`);   // A4: white key 33
  assert.equal(mark.classList.contains('gone'), false);
  assert.equal(mark.classList.contains('off'), false);
  assert.deepEqual(sentOf(w, 'want').map((m) => m.upTo), [2000]);        // (asked at load, t = 0; 0.5 s on: not yet again)
  P.currentTime = 1.5; draw();
  assert.equal(noteOf(0, 0), 'C4');
  assert.equal(mark.style.left, `${(28 / 56 * 100).toFixed(3)}%`);   // C4: white key 28
  // a seek past what is in: dimmed, said once, the percentage aside
  P.currentTime = 5; draw();
  assert.equal(status(), 'Catching up with the tune…');
  assert.equal(q('.ti-sv-chips')[0]?.classList?.contains('ti-sv-stale') ?? pane.querySelector('.ti-sv-chips').classList.contains('ti-sv-stale'), true);
  assert.equal(pane.querySelector('.ti-sv-progress').textContent, '40 %');
  assert.deepEqual(sentOf(w, 'want').map((m) => m.upTo), [2000, 2150, 2500]);   // (1.5 s: a second on; 5 s: the seek)
  reply(w, { type: 'regs', gen: load.gen, start: 200, count: 400,
             regs: regs(200, 400, 2, (k, c) => (c ? 659.255 : 523.251)) });
  draw();
  assert.equal(status(), '');
  assert.equal(pane.querySelector('.ti-sv-chips').classList.contains('ti-sv-stale'), false);
  assert.equal(noteOf(0, 0), 'C5');
  // a seek back: at once
  P.currentTime = 0.2; draw();
  assert.equal(noteOf(0, 0), 'A4');
  // paused (the time stands): nothing written again
  const cell = q('.ti-sv-chip')[0].querySelectorAll('.r-note')[0].children[0];
  const writes = cell.writes;
  draw(); draw();
  assert.equal(cell.writes, writes);
});

test('a subsong change reads the new tune; a stale generation\'s chunks are dropped', { skip }, async () => {
  const P = globalThis.__svPlayer;
  const w = lastWorker();
  const oldGen = sentOf(w, 'load')[0].gen;
  P.currentTrack = { id: 'a', format: 'SID', duration: 100, subsong: 2 };   // the tune picker: the same file's tune 3
  emit('trackchange');
  await flush(); await flush();
  const load = sentOf(w, 'load').at(-1);
  assert.equal(load.subsong, 2);
  assert.ok(load.gen > oldGen);
  assert.equal(shownCalls.length, 0);                    // (the same file: the panel stays)
  reply(w, { type: 'loaded', gen: load.gen, chips: 1, songs: 3, tune: 3 });
  reply(w, { type: 'regs', gen: oldGen, start: 0, count: 100, regs: regs(0, 100, 1, () => 100) });   // (the old tune's: dropped)
  reply(w, { type: 'regs', gen: load.gen, start: 0, count: 100, regs: regs(0, 100, 1, () => 880) });
  P.currentTime = 0.3; draw();
  assert.equal(q('.ti-sv-chip').length, 1);
  assert.equal(noteOf(0, 0), 'A5');
});

test('the queue moving on to another SID tune moves the panel with it; a non-SID tune does not', { skip }, async () => {
  const P = globalThis.__svPlayer;
  P.currentTrack = { id: 'b', format: 'SID', duration: 60 };
  emit('trackchange');
  assert.equal(shownCalls.length, 1);
  assert.equal(shownCalls[0].id, 'b');
  await flush(); await flush();
  assert.ok(fetched.includes('/api/tracks/b/sid'));
  P.currentTrack = { id: 'm', format: 'MP3', duration: 60 };
  emit('trackchange');
  assert.equal(shownCalls.length, 1);
  await flush();
  assert.equal(status(), 'Play this tune to see its notes and registers.');
});

test('the released note: an outline for its release time, then gone', { skip }, async () => {
  const P = globalThis.__svPlayer;
  P.currentTrack = { id: 'b', format: 'SID', duration: 60 };
  emit('trackchange'); await flush(); await flush();
  const w = lastWorker();
  const load = sentOf(w, 'load').at(-1);
  reply(w, { type: 'loaded', gen: load.gen, chips: 1, songs: 1, tune: 0 });
  // gate on until snapshot 50, then off with the waveform left set; release
  // nibble 0 (6 ms → 2 snapshots)
  reply(w, { type: 'regs', gen: load.gen, start: 0, count: 100,
             regs: regs(0, 100, 1, () => 440, (k) => (k < 50 ? 0x41 : 0x40)) });
  const mark = q('.ti-sv-mark')[0];
  P.currentTime = 0.4; draw();
  assert.equal(mark.classList.contains('gone'), false); assert.equal(mark.classList.contains('off'), false);
  P.currentTime = 0.505; draw();
  assert.equal(mark.classList.contains('gone'), false); assert.equal(mark.classList.contains('off'), true);
  P.currentTime = 0.6; draw();
  assert.equal(mark.classList.contains('gone'), true);
});

test('hidden tab: the worker pauses and is not asked; closing the panel stops it', { skip }, async () => {
  const P = globalThis.__svPlayer;
  const w = lastWorker();
  tab('info');
  assert.equal(sentOf(w, 'pause').length >= 1, true);
  assert.equal(panel.classList.contains('ti-sv-sid'), true);   // (the width doesn't follow the tab)
  const wants = sentOf(w, 'want').length;
  P.currentTime = 30; draw(); draw();
  assert.equal(sentOf(w, 'want').length, wants);
  overlay.dispatchEvent(new CustomEvent('trackinfo:close'));
  assert.equal(w.dead, true);
  assert.equal(q('.ti-sv-chip').length, 0);
});

test('slow play: rate and pitch, kept through a reload, back to 1× for another tune, another track shown, a mute, casting, closing', { skip }, async () => {
  const P = globalThis.__svPlayer;
  P.currentTrack = { id: 'c', format: 'SID', duration: 60 };
  show({ id: 'c', format: 'SID' });
  tab('piano'); await flush();
  const keys = q('.ti-sv-rate');
  assert.deepEqual(keys.map((k) => k.getAttribute('aria-label')), ['1× — normal speed', '½× speed', '¼× speed']);
  keys[1].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 0.5);
  assert.equal(audio.preservesPitch, false);
  assert.deepEqual(keys.map((k) => k.getAttribute('aria-pressed')), ['false', 'true', 'false']);
  // the element reloads (a seek past the render): its rate falls back to 1, the tab sets it again
  audio.playbackRate = 1;
  audio.dispatchEvent(new Event('loadedmetadata'));
  assert.equal(audio.playbackRate, 0.5);
  // another tune: 1×
  P.currentTrack = { id: 'c', format: 'SID', duration: 60, subsong: 1 };
  emit('trackchange');
  assert.equal(audio.playbackRate, 1);
  assert.equal(audio.preservesPitch, true);
  // another track shown in the panel: 1×
  P.currentTrack = { id: 'c', format: 'SID', duration: 60 };
  show({ id: 'c', format: 'SID' }); await flush();
  keys[2].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 0.25);
  show({ id: 'z', format: 'SID' });
  assert.equal(audio.playbackRate, 1);
  assert.equal(keys[1].disabled, true);                      // (not the playing tune)
  // a voice muted on the Voices tab: 1×, the slow keys off; focus kept on a key
  show({ id: 'c', format: 'SID' }); await flush();
  keys[1].dispatchEvent(new Event('click'));
  keys[1].focus();
  globalThis.__svMixer.state = 'on';
  for (const fn of mixListeners) fn();
  assert.equal(audio.playbackRate, 1);
  assert.equal(keys[1].disabled, true);
  assert.equal(document.activeElement, keys[0]);
  assert.match(pane.querySelector('.ti-sv-speed-note').textContent, /voices are muted/);
  keys[1].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 1);                       // (refused while muted)
  globalThis.__svMixer.state = 'off';
  for (const fn of mixListeners) fn();
  assert.equal(keys[1].disabled, false);
  // a mix that failed (all voices heard from the render again): slow play not blocked
  globalThis.__svMixer.state = 'error';
  for (const fn of mixListeners) fn();
  assert.equal(keys[1].disabled, false);
  keys[1].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 0.5);
  keys[0].dispatchEvent(new Event('click'));
  globalThis.__svMixer.state = 'off';
  // casting starts: 1×
  const cast = new El('button'); byId.set('btn-cast', cast);
  keys[1].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 0.5);
  cast.classList.add('is-casting');
  globalThis.__svMO.fn([]);
  assert.equal(audio.playbackRate, 1);
  cast.classList.remove('is-casting');
  // closing the panel: 1×
  keys[2].dispatchEvent(new Event('click'));
  overlay.dispatchEvent(new CustomEvent('trackinfo:close'));
  assert.equal(audio.playbackRate, 1);
});

test('the chip model the server renders with goes to the engine; an unreadable setting is said', { skip }, async () => {
  const P = globalThis.__svPlayer;
  const run = async (st, models) => {
    renderStatus = st; sidFile = psid({ models });
    P.currentTrack = { id: `m${fetched.length}`, format: 'SID', duration: 10 };
    show({ ...P.currentTrack }); tab('piano'); await flush();
    const load = sentOf(lastWorker(), 'load').at(-1);
    return { model: load.model, warn: pane.querySelector('.ti-sv-warn').textContent };
  };
  assert.deepEqual(await run({ sid_model: '8580', sid_model_force: true }, 1 << 4), { model: 2, warn: '' });
  assert.deepEqual(await run({ sid_model: '8580', sid_model_force: false }, 0), { model: 2, warn: '' });
  assert.deepEqual(await run({ sid_model: '8580', sid_model_force: false }, 1 << 4), { model: 1, warn: '' });
  assert.deepEqual(await run({ sid_model: 'auto', sid_model_force: false }, 2 << 4), { model: 2, warn: '' });
  const r = await run(null, 0);
  assert.equal(r.model, 1);
  assert.match(r.warn, /could not be read/);
  renderStatus = { sid_model: 'auto', sid_model_force: false };
});

test('without WebAssembly SIMD: a clear message, no worker, slow play still offered', { skip }, async () => {
  const P = globalThis.__svPlayer;
  globalThis.__svWasm = false;
  const n = workers.length;
  P.currentTrack = { id: 'nw', format: 'SID', duration: 10 };
  show({ id: 'nw', format: 'SID' }); tab('piano'); await flush();
  assert.match(status(), /WebAssembly with SIMD/);
  assert.equal(q('.ti-sv-rate')[1].disabled, false);
  assert.equal(workers.length, n);
  globalThis.__svWasm = true;
});

test('Keep pitch: off by default, remembered, time-stretch only while slowed, reset with 1×', { skip }, async () => {
  const P = globalThis.__svPlayer;
  store.clear();
  P.currentTrack = { id: 'k', format: 'SID', duration: 60 };
  show({ id: 'k', format: 'SID' }); tab('piano'); await flush();
  const keys = q('.ti-sv-rate');
  const sw = pane.querySelector('.ti-sv-keep');
  assert.equal(sw.getAttribute('aria-checked'), 'false');
  assert.equal(sw.getAttribute('role'), 'switch');
  keys[1].dispatchEvent(new Event('click'));
  assert.equal(audio.preservesPitch, false);                 // (default: pitch goes down with tempo)
  sw.dispatchEvent(new Event('click'));
  assert.equal(sw.getAttribute('aria-checked'), 'true');
  assert.equal(store.get('sb_sid_keep_pitch'), '1');
  assert.equal(audio.preservesPitch, true);                  // (time-stretched now)
  assert.match(pane.querySelector('.ti-sv-speed-note').textContent, /time-stretched .*not the original sound/);
  keys[2].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 0.25); assert.equal(audio.preservesPitch, true);
  // back to 1×: the browser's default, whatever the switch says
  keys[0].dispatchEvent(new Event('click'));
  assert.equal(audio.playbackRate, 1); assert.equal(audio.preservesPitch, true);
  // a reset to 1× from elsewhere (another tune) leaves it at the default too
  keys[1].dispatchEvent(new Event('click'));
  sw.dispatchEvent(new Event('click'));                     // (off again: pitch drops)
  assert.equal(audio.preservesPitch, false);
  P.currentTrack = { id: 'k2', format: 'SID', duration: 60 }; emit('trackchange');
  assert.equal(audio.playbackRate, 1); assert.equal(audio.preservesPitch, true);
  assert.equal(store.get('sb_sid_keep_pitch'), '0');
  // the pitch flag is written only on change (a playing event re-applies the rate)
  P.currentTrack = { id: 'k', format: 'SID', duration: 60 };
  show({ id: 'k', format: 'SID' }); await flush();
  sw.dispatchEvent(new Event('click'));
  keys[1].dispatchEvent(new Event('click'));
  let writes = 0;
  let v = audio.preservesPitch;
  Object.defineProperty(audio, 'preservesPitch', { configurable: true, get: () => v, set: (x) => { writes++; v = x; } });
  audio.dispatchEvent(new Event('playing')); audio.dispatchEvent(new Event('playing'));
  assert.equal(writes, 0);
  keys[0].dispatchEvent(new Event('click'));
  assert.equal(writes, 0);                                    // (kept: already true)
  delete audio.preservesPitch; audio.preservesPitch = true;
  store.clear();
});

test('← / → on the speed keys stay there (Track Info would step to the next track)', { skip }, async () => {
  const grp = pane.querySelector('.ti-sv-speed');
  let stopped = 0;
  for (const key of ['ArrowLeft', 'ArrowRight', 'Enter']) {
    const e = new Event('keydown'); e.key = key;
    const orig = e.stopPropagation.bind(e); e.stopPropagation = () => { stopped++; orig(); };
    grp.dispatchEvent(e);
  }
  assert.equal(stopped, 2);
});

test('casting: the view says it follows this browser\'s (paused) playback, dims, and comes back', { skip }, async () => {
  const P = globalThis.__svPlayer;
  const cast = new El('button'); byId.set('btn-cast', cast);
  P.currentTrack = { id: 'cs', format: 'SID', duration: 60 };
  show({ id: 'cs', format: 'SID' }); tab('piano'); await flush();
  const w = lastWorker(); const load = sentOf(w, 'load').at(-1);
  reply(w, { type: 'loaded', gen: load.gen, chips: 1, songs: 1, tune: 0 });
  reply(w, { type: 'regs', gen: load.gen, start: 0, count: 100, regs: regs(0, 100, 1, () => 440) });
  P.currentTime = 0.5; draw();
  assert.equal(status(), '');
  cast.classList.add('is-casting'); globalThis.__svMO.fn([]);
  draw();
  assert.match(status(), /Casting — the Piano follows playback in this browser/);
  assert.equal(pane.querySelector('.ti-sv-chips').classList.contains('ti-sv-stale'), true);
  cast.classList.remove('is-casting'); globalThis.__svMO.fn([]);
  draw();
  assert.equal(status(), '');
  assert.equal(pane.querySelector('.ti-sv-chips').classList.contains('ti-sv-stale'), false);
  byId.delete('btn-cast');
});

test('back from another track: the timeline kept, no new read; the worker paused meanwhile', { skip }, async () => {
  const P = globalThis.__svPlayer;
  const w = lastWorker();
  const loads = sentOf(w, 'load').length, reads = fetched.length, pauses = sentOf(w, 'pause').length;
  show({ id: 'other', format: 'SID' }); await flush();
  assert.equal(status(), 'Play this tune to see its notes and registers.');
  assert.equal(q('.ti-sv-chip').length, 0);
  assert.ok(sentOf(w, 'pause').length > pauses);
  show({ id: 'cs', format: 'SID' }); await flush();
  assert.equal(sentOf(w, 'load').length, loads);
  assert.equal(fetched.length, reads);
  P.currentTime = 0.5; draw();
  assert.equal(q('.ti-sv-chip').length, 1);
  assert.equal(noteOf(0, 0), 'A4');
});

test('the timeline\'s length is the server render\'s; past its end the view says so', { skip }, async () => {
  const P = globalThis.__svPlayer;
  renderStatus = { sid_model: 'auto', sid_model_force: false, target_seconds: 2 };
  P.currentTrack = { id: 'len', format: 'SID' };              // (no length known here)
  show({ id: 'len', format: 'SID' }); tab('piano'); await flush();
  const w = lastWorker(); const load = sentOf(w, 'load').at(-1);
  assert.equal(load.max, 3200);                              // (2 s + 30) × 100, not 630 s
  reply(w, { type: 'loaded', gen: load.gen, chips: 1, songs: 1, tune: 0 });
  reply(w, { type: 'regs', gen: load.gen, start: 0, count: 300, regs: regs(0, 300, 1, () => 440) });
  reply(w, { type: 'end', gen: load.gen, ready: 300, error: '' });
  P.currentTime = 2.5; draw();
  assert.equal(status(), '');
  P.currentTime = 3.5; draw();
  assert.match(status(), /The registers end at 0:03/);
  assert.equal(pane.querySelector('.ti-sv-chips').classList.contains('ti-sv-stale'), true);
  P.currentTime = 1; draw();
  assert.equal(status(), '');
  renderStatus = { sid_model: 'auto', sid_model_force: false };
});

test('a non-SID track: Track Info at its normal width', { skip }, async () => {
  show({ id: 'mp3', format: 'MP3' });
  assert.equal(panel.classList.contains('ti-sv-sid'), false);
  assert.equal(tabBtn.hidden, true);
  show({ id: 'cs', format: 'SID' });
  assert.equal(panel.classList.contains('ti-sv-sid'), true);
});
