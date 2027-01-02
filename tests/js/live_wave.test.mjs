// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The player bar's station waveform (js/player/live_wave.js): the peak read,
// the envelope, the ring, the bar drawing (the file waveform's geometry), and
// the loop's lifecycle — runs only for a playing station with Visualizations
// on, flat on pause / buffering, gone when the station goes, frozen (not
// hidden) with reduced motion; stations/live.js shares the same peak helpers.
// Run: node --test tests/js/live_wave.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');

// ── a small browser: timers by hand, rAF immediate-ish, no DOM ──────────────
const timers = new Map(); let tid = 0;
globalThis.setInterval = (fn, ms) => { timers.set(++tid, { fn, ms }); return tid; };
globalThis.clearInterval = (id) => { timers.delete(id); };
let clock = 0;   // the module's clock: each tick is one interval later
const runTicks = (n) => { for (let i = 0; i < n; i++) for (const t of [...timers.values()]) { clock += t.ms; t.fn(); } };
let runBars;   // (after the import: READS_PER_BAR reads make a bar)
let rafQ = [];
globalThis.requestAnimationFrame = (fn) => { rafQ.push(fn); return rafQ.length; };
const flushRaf = () => { const q = rafQ; rafQ = []; q.forEach((f) => f(0)); };
let rmMatches = false;
const rmListeners = [];
globalThis.window = {
  matchMedia: () => ({ get matches() { return rmMatches; }, addEventListener: (_e, f) => rmListeners.push(f) }),
  _l: {}, addEventListener(ev, f) { (this._l[ev] ||= []).push(f); },
  dispatch(ev) { (this._l[ev] || []).forEach((f) => f()); },
};
const docL = {};
globalThis.document = {
  hidden: false, documentElement: {},
  addEventListener: (ev, f) => { (docL[ev] ||= []).push(f); },
};
const fireDoc = (ev) => (docL[ev] || []).forEach((f) => f());
const moCbs = [];
globalThis.MutationObserver = class { constructor(cb) { moCbs.push(cb); } observe() {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: (k) => (k === '--pb-wave-on' ? '#ffb12b' : '') });
globalThis.performance = globalThis.performance || { now: () => Date.now() };

const { peakOf, createPeakEnvelope, barLevel, createLevelRing, drawBars, createLiveWave,
  LIVE_BARS, TICK_MS, READ_MS, READS_PER_BAR, FROZEN_BARS, FLOOR, MAX_GAIN } = await import('../../soniqboom/frontend/js/player/live_wave.js');
runBars = (n) => runTicks(n * READS_PER_BAR);

// A 2-D context that records its rectangles.
function fakeCtx() {
  const g = { rects: [], clears: 0, globalAlpha: 1, fillStyle: '' };
  g.clearRect = () => { g.rects = []; g.clears++; };
  g.fillRect = (x, y, w, h) => g.rects.push({ x, y, w, h, alpha: g.globalAlpha, color: g.fillStyle });
  return g;
}
const frame = (amp) => {                       // a byte time-domain frame of a sine at ``amp``
  const td = new Uint8Array(256);
  for (let i = 0; i < 256; i++) td[i] = Math.round(128 + 127 * amp * Math.sin((i / 256) * 2 * Math.PI * 4));
  return td;
};

test('peakOf: the frame\'s largest deviation from 128, 0…1', () => {
  assert.equal(peakOf(new Uint8Array(256).fill(128)), 0);
  assert.ok(Math.abs(peakOf(frame(0.5)) - 0.5) < 0.02);
  assert.equal(peakOf(Uint8Array.of(128, 0, 255)), 1);
  assert.equal(peakOf(null), 0);
});

test('envelope: attack at once, exponential release', () => {
  let t = 0;
  const e = createPeakEnvelope({ releaseS: 1, now: () => t });
  assert.equal(e.feed(0.8), 0.8);
  t = 1000;                                    // one release constant later
  assert.ok(Math.abs(e.feed(0) - 0.8 / Math.E) < 1e-9);
  assert.equal(e.feed(0.9), 0.9);
  e.reset(); assert.equal(e.value, 0);
});

test('barLevel: √ of the peak scaled to the envelope, silence under the floor is 0', () => {
  assert.equal(barLevel(0, 0), 0);
  assert.equal(barLevel(FLOOR / 2, FLOOR / 2), 0);            // hiss / a muted element
  assert.equal(barLevel(1 / 128, 1 / 128), 0);                // one analyser byte step of hiss
  assert.equal(barLevel(0.5, 0.5), 1);                        // the recent peak fills the bar
  assert.ok(Math.abs(barLevel(0.25, 0.5) - Math.sqrt(0.5)) < 1e-9);   // the √ curve
  assert.ok(Math.abs(barLevel(0.02, 0.02) - Math.sqrt(0.02 * MAX_GAIN)) < 1e-9);  // lifted at most MAX_GAIN
});

test('ring: newest first, bounded, clear', () => {
  const r = createLevelRing(3);
  [1, 2, 3, 4].forEach((v) => r.push(v));
  assert.deepEqual([r.at(0), r.at(1), r.at(2), r.at(3)], [4, 3, 2, 0]);
  assert.equal(r.length, 3);
  r.clear(); assert.equal(r.length, 0); assert.equal(r.at(0), 0);
});

test('drawBars: the file waveform\'s geometry, newest at the right, dimmed, sub-pixel bars skipped', () => {
  const g = fakeCtx(), r = createLevelRing(LIVE_BARS);
  r.push(1); r.push(0); r.push(0.5);           // oldest 1, then 0 (not drawn), newest 0.5
  const w = 600, h = 44;
  const n = drawBars(g, r, w, h, '#ffb12b');
  assert.equal(n, 2);
  const barW = Math.max(1, w / LIVE_BARS - 0.5), stride = barW + (w - barW * LIVE_BARS) / LIVE_BARS;
  const [newest, older] = g.rects;           // drawn newest first
  assert.ok(Math.abs(newest.x - (LIVE_BARS - 1) * stride) < 1e-9, 'newest in the right-most slot');
  assert.ok(Math.abs(older.x - (LIVE_BARS - 3) * stride) < 1e-9);
  assert.ok(Math.abs(newest.h - 0.5 * h * 0.85) < 1e-9 && Math.abs(older.h - h * 0.85) < 1e-9);
  assert.ok(Math.abs(newest.y + newest.h / 2 - h / 2) < 1e-9, 'centred on the middle line');
  assert.equal(newest.w, barW);
  assert.ok(newest.alpha < 1 && g.globalAlpha === 1, 'drawn dimmed, alpha restored');
  assert.equal(drawBars(g, createLevelRing(4), w, h, '#fff'), 0);
  assert.equal(g.rects.length, 0, 'an empty ring clears the canvas');
});

// ── the loop ────────────────────────────────────────────────────────────────
function rig({ viz = true } = {}) {
  timers.clear(); rafQ = []; rmMatches = false;
  const g = fakeCtx();
  const canvas = { style: { width: '600px', height: '44px' }, width: 1200, height: 88, getContext: () => g };
  const cls = new Set();
  const bar = { classList: { toggle: (c, on) => (on ? cls.add(c) : cls.delete(c)) } };
  const ah = {};
  const audio = { paused: true, readyState: 4, addEventListener: (ev, f) => { (ah[ev] ||= []).push(f); } };
  const ph = {};
  let amp = 0.6, nRead = 0;            // amp: a level, or a list cycled read by read
  const analyser = { fftSize: 256, getByteTimeDomainData: (b) => b.set(frame(Array.isArray(amp) ? amp[nRead++ % amp.length] : amp)) };
  const player = {
    analyser, audio, stationMode: false, currentTrack: null, station: null,
    get playing() { return !audio.paused; },
    on: (ev, f) => { (ph[ev] ||= []).push(f); },
  };
  const state = { viz };
  const lw = createLiveWave({ canvas, bar, player, vizOn: () => state.viz, reducedMotion: () => rmMatches, now: () => clock });
  const fireA = (ev) => (ah[ev] || []).forEach((f) => f());
  const fireP = (ev) => (ph[ev] || []).forEach((f) => f());
  return {
    g, lw, cls, player, audio, state, fireA, fireP,
    setAmp: (v) => { amp = v; },
    playStation(sid = 'custom:a') {
      player.stationMode = true; player.station = { sid };
      player.currentTrack = { id: '', station: true, sid };
      audio.paused = false; fireP('trackchange'); fireA('playing'); fireP('statechange');
    },
    playFile() {
      player.stationMode = false; player.station = null;
      player.currentTrack = { id: 'f1', format: 'FLAC' };
      audio.paused = false; fireP('trackchange'); fireA('playing');
    },
  };
}

test('a playing station runs the loop at ~16 Hz; each tick adds one bar at the right and the content moves', () => {
  const r = rig();
  assert.equal(r.lw.running, false);
  r.playStation();
  assert.equal(r.lw.running, true);
  assert.equal(timers.size, 1);
  assert.equal([...timers.values()][0].ms, READ_MS);
  assert.equal(READ_MS * READS_PER_BAR, TICK_MS);
  assert.ok(1000 / TICK_MS >= 15 && 1000 / TICK_MS <= 20, 'a bar at 15–20 Hz');
  assert.ok(r.cls.has('live-wave'));
  r.setAmp(0.6); runBars(5);
  r.setAmp(0.15); runBars(5);
  const xs = r.g.rects.map((b) => b.x), hs = r.g.rects.map((b) => b.h);
  assert.equal(r.g.rects.length, 10);
  assert.ok(Math.max(...xs) > Math.min(...xs));
  assert.ok(new Set(hs.map((h) => h.toFixed(2))).size >= 2, 'bars differ in height');
  const before = r.g.rects.find((b) => b.h === Math.max(...hs)).x;
  runBars(3);
  const after = r.g.rects.find((b) => b.h === Math.max(...r.g.rects.map((q) => q.h))).x;
  assert.ok(after < before, 'older bars move left');
});

test('pause and buffering flatten the bars and stop the loop; play resumes it', () => {
  const r = rig();
  r.playStation(); runBars(6);
  assert.ok(r.g.rects.length > 0);
  r.audio.paused = true; r.fireA('pause');
  assert.equal(r.lw.running, false);
  assert.equal(r.g.rects.length, 0, 'flat, no frozen spike');
  assert.equal(r.lw.bars, 0);
  r.audio.paused = false; r.fireA('play'); r.fireA('playing');
  assert.equal(r.lw.running, true);
  runBars(2); assert.equal(r.g.rects.length, 2);
  r.fireA('waiting');
  assert.equal(r.lw.running, false); assert.equal(r.g.rects.length, 0);
  r.fireA('playing');
  assert.equal(r.lw.running, true);
});

test('a silent stream / no local audio draws no bars; no analyser draws none either', () => {
  const r = rig();
  r.setAmp(0); r.playStation(); runBars(10);
  assert.equal(r.g.rects.length, 0);
  r.player.analyser = null; runBars(5);
  assert.equal(r.g.rects.length, 0);
});

test('Visualizations off: no loop, blank canvas, no .live-wave; on again resumes', () => {
  const r = rig();
  r.playStation(); runBars(4);
  r.state.viz = false; window.dispatch('sb:viz-settings');
  assert.equal(r.lw.running, false); assert.equal(r.g.rects.length, 0); assert.ok(!r.cls.has('live-wave'));
  r.state.viz = true; window.dispatch('sb:viz-settings');
  assert.equal(r.lw.running, true); assert.ok(r.cls.has('live-wave'));
});

test('a hidden page stops the loop; visible again resumes it', () => {
  const r = rig();
  r.playStation();
  document.hidden = true; fireDoc('visibilitychange');
  assert.equal(r.lw.running, false);
  document.hidden = false; fireDoc('visibilitychange');
  assert.equal(r.lw.running, true);
});

test('leaving the station stops the loop and clears the canvas; station → file → station starts fresh', () => {
  const r = rig();
  r.playStation('custom:a'); runBars(8);
  r.playFile();
  assert.equal(r.lw.running, false); assert.equal(r.g.rects.length, 0); assert.ok(!r.cls.has('live-wave'));
  const clears = r.g.clears;
  runBars(5);                                  // nothing of ours draws over the file waveform
  assert.equal(r.g.clears, clears);
  r.fireP('statechange'); r.fireA('playing');
  assert.equal(r.lw.running, false);
  r.playStation('custom:b');
  assert.equal(r.lw.running, true); assert.equal(r.lw.bars, 0);
  runBars(1); assert.equal(r.lw.bars, 1);
});

test('another station empties the ring', () => {
  const r = rig();
  r.playStation('custom:a'); runBars(8); assert.equal(r.lw.bars, 8);
  r.player.station = { sid: 'custom:b' }; r.player.currentTrack = { id: '', station: true, sid: 'custom:b' };
  r.fireP('trackchange');
  assert.equal(r.lw.bars, 0);
});

test('reduced motion: freeze, don\'t hide — gather FROZEN_BARS bars unseen, paint once, then still', () => {
  const r = rig();
  rmMatches = true;
  r.playStation();
  assert.equal(r.lw.mode, 'frozen');
  assert.equal(FROZEN_BARS, LIVE_BARS, 'the still frame fills the strip');
  runTicks(FROZEN_BARS - 1);
  assert.equal(r.g.rects.length, 0, 'nothing moves while gathering');
  assert.ok(!r.cls.has('live-wave'), 'the bar looks as before until the frame is up');
  runTicks(1);
  assert.equal(r.lw.running, false);
  assert.ok(r.cls.has('live-wave'));
  const shot = r.g.rects.length;
  assert.ok(shot > 0, 'the still frame is shown');
  runTicks(5); assert.equal(r.g.rects.length, shot);
  r.g.clearRect(); r.lw.repaint();             // a resize cleared it: the same frame comes back
  assert.equal(r.g.rects.length, shot);
  rmMatches = false; rmListeners.forEach((f) => f());
  assert.equal(r.lw.mode, 'live'); assert.equal(r.lw.running, true);
});

test('reduced motion: the still frame survives a song-title update that clears the canvas after us', () => {
  const r = rig();
  rmMatches = true;
  // app.js's trackchange handler is registered after the hook: _fetchWaveform('') clears the canvas
  r.player.on('trackchange', () => r.g.clearRect());
  r.playStation(); runTicks(FROZEN_BARS);
  const shot = r.g.rects.length;
  assert.ok(shot > 0);
  r.player.currentTrack.title = 'Next song'; r.fireP('trackchange');   // setStationNowPlaying
  assert.equal(r.g.rects.length, 0, '(cleared by the later listener)');
  flushRaf();
  assert.equal(r.g.rects.length, shot, 'repainted in the next frame');
  rmMatches = false; rmListeners.forEach((f) => f());
});

test('a bar is the peak of its READS_PER_BAR reads, not one snapshot', () => {
  const r = rig();
  r.playStation();
  r.setAmp([0.1, 0.1, 0.8, 0.1]);              // one loud read among four
  runBars(1);
  const loud = r.g.rects[0].h;
  r.setAmp(0.1); runBars(1);
  const quiet = r.g.rects[0].h;                 // (the newest is drawn first)
  assert.ok(loud > quiet * 1.5, `${loud} vs ${quiet}`);
  assert.equal(r.lw.stats.reads, 2 * READS_PER_BAR);
});

test('.live-wave only while bars are drawn: off when paused, buffering, viz off', () => {
  const r = rig();
  r.playStation();
  assert.ok(r.cls.has('live-wave'));
  r.audio.paused = true; r.fireA('pause');
  assert.ok(!r.cls.has('live-wave'));
  r.audio.paused = false; r.fireA('playing');
  assert.ok(r.cls.has('live-wave'));
  r.fireA('waiting'); assert.ok(!r.cls.has('live-wave'));
});

test('stalled flattens only when the element has run dry; canplay while paused does not resume', () => {
  const r = rig();
  r.playStation(); runBars(3);
  r.audio.readyState = 4; r.fireA('stalled');
  assert.equal(r.lw.running, true, 'stalled with data buffered: keeps going');
  r.audio.readyState = 2; r.fireA('stalled');
  assert.equal(r.lw.running, false); assert.equal(r.g.rects.length, 0);
  r.audio.paused = true; r.audio.readyState = 4; r.fireA('canplay');
  assert.equal(r.lw.running, false);
  r.audio.paused = false; r.fireA('play'); r.fireA('playing');
  assert.equal(r.lw.running, true);
});

test('playStation\'s real order: trackchange on the old stream, pause, emptied, play, playing', () => {
  const r = rig();
  r.playStation('custom:a'); runBars(10);
  // station → station: Player sets the new station and emits trackchange first
  r.player.station = { sid: 'custom:b' }; r.player.currentTrack = { id: '', station: true, sid: 'custom:b' };
  r.fireP('trackchange');
  assert.equal(r.lw.bars, 0, 'the old station\'s bars go');
  r.audio.paused = true; r.fireA('pause'); r.fireA('emptied');
  assert.equal(r.lw.running, false);
  r.audio.paused = false; r.fireA('play');
  assert.equal(r.lw.running, false, 'not before audio arrives (emptied → waiting)');
  r.fireA('playing'); r.fireP('statechange');
  assert.equal(r.lw.running, true);
  runBars(2); assert.equal(r.lw.bars, 2);
});

test('a tab back from hidden starts a fresh strip', () => {
  const r = rig();
  r.playStation(); runBars(6);
  document.hidden = true; fireDoc('visibilitychange');
  assert.equal(r.lw.bars, 0); assert.equal(r.g.rects.length, 0);
  document.hidden = false; fireDoc('visibilitychange');
  assert.equal(r.lw.running, true); assert.equal(r.lw.bars, 0);
});

test('a late timer (Firefox: a 15 ms interval fires every ~19 ms) still makes a bar every TICK_MS on average', () => {
  const r = rig();
  r.playStation();
  const t = [...timers.values()][0];
  const t0 = clock;
  for (let i = 0; i < 160; i++) { clock += 18.75; t.fn(); }   // 3 s
  const hz = r.lw.stats.ticks / ((clock - t0) / 1000);
  assert.ok(hz >= 15 && hz <= 17, `${hz.toFixed(2)} bars/s`);
  // a long stall (a throttled page) does not burst catch-up bars afterwards
  const before = r.lw.stats.ticks;
  clock += 5000; t.fn(); t.fn();
  assert.equal(r.lw.stats.ticks - before, 1);
});

test('a look / theme change re-reads the colour and repaints after app.js re-sized the canvas', () => {
  const r = rig();
  r.playStation(); runBars(3);
  r.g.clearRect();                              // app.js _resizeWaveformCanvas cleared it
  moCbs.forEach((cb) => cb()); flushRaf();
  assert.equal(r.g.rects.length, 3);
});

test('wiring: app.js hooks it with the VU meter\'s gate; the Stations scope shares the peak helpers', () => {
  const A = read('js/app.js');
  assert.match(A, /import \{ createLiveWave \} from '\.\/player\/live_wave\.js';/);
  assert.match(A, /createLiveWave\(\{\s*canvas: waveformCanvas, bar: document\.getElementById\('player-bar'\), player: Player,\s*vizOn: _nowPlayingVizOn, place: _resizeWaveformCanvas,/);
  const L = read('js/stations/live.js');
  assert.match(L, /import \{ peakOf, createPeakEnvelope \} from '\.\.\/player\/live_wave\.js';/);
  assert.match(L, /const peak = peakOf\(td\);/);
  assert.match(L, /createPeakEnvelope\(\{ releaseS: SCOPE_RELEASE_S \}\)/);
  const R = read('css/player-styles.css');
  assert.match(R, /#player-bar\.radio-mode\.live-wave #waveform-canvas\[style\]/);
  assert.match(R, /#player-bar\.radio-mode\.live-wave \.radio-nowplaying \{\n\s+background: none;/);
});
