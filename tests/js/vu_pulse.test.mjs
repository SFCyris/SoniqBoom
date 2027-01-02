// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Modern's meter, "Pulse" (vu/pulse.js): the dB position mapping, the 30 Hz
// interpolation, the ballistics, the L / R history read from the player's taps,
// the reduced-motion 2 s reading, the layout by voice count and the drawing
// (mirrored capsules; a silent voice a dot) — and its wiring: Modern only, a
// tune's voices or ordinary audio in stereo; Retro keeps its LED columns and
// needles.  Run: node --test tests/js/vu_pulse.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '../..');
const read = (p) => readFileSync(resolve(ROOT, p), 'utf8');
const PL = await import('../../soniqboom/frontend/js/vu/pulse.js');
const { PULSE } = PL;
const near = (a, b, eps = 1e-4) => assert.ok(Math.abs(a - b) <= eps, `${a} ≉ ${b}`);

/** A parsed VUMR object (vu/vumr.js parseVUMR's shape) from rows of levels 0…255. */
function vumr(rows, { names = null, pan = null } = {}) {
  const channels = rows[0].length;
  return { channels, rateHz: 30, frames: rows.length, samples: Uint8Array.from(rows.flat()),
           pan: Uint8Array.from(pan || Array(channels).fill(0)), names };
}

test('positions: −36 … 0 dB → 0 … 1, silence and below the floor are 0', () => {
  assert.equal(PL.levelToPos(0), 0);
  assert.equal(PL.levelToPos(1), 1);
  near(PL.levelToPos(10 ** (-18 / 20)), 0.5);           // −18 dB: half way
  assert.equal(PL.levelToPos(10 ** (-40 / 20)), 0);     // under −36 dB
  assert.equal(PL.levelToPos(-1), 0);
});

test('the 30 Hz frames are interpolated; nothing before the start, the last frame after the end', () => {
  const v = vumr([[0, 255], [255, 255], [255, 0]]);
  near(PL.vumrPositionAt(v, 0, 0.5 / 30), PL.levelToPos(127.5 / 255));
  assert.equal(PL.vumrPositionAt(v, 1, 99), 0);
  assert.equal(PL.vumrPositionAt(v, 0, 99), 1);
  assert.equal(PL.vumrPositionAt(v, 1, -0.1), 0, 'a burst shows no history before the tune began');
  assert.equal(PL.vumrPositionAt(v, 2, 0), 0);          // more meter columns than voices
  assert.equal(PL.vumrPositionAt({ ...v, frames: 0 }, 1, 1), 0);   // a streaming render's first partial
});

test('ballistics: instant attack, 40 dB/s linear release, then at rest', () => {
  const d = new Float32Array(1);
  PL.stepBallistics(d, Float32Array.of(1), 1 / 60);
  assert.equal(d[0], 1);                                // attack within one frame
  let t = 0, active = true;
  while (active && t < 5) { const was = d[0]; active = PL.stepBallistics(d, null, 1 / 60); assert.ok(was - d[0] < 0.02); t += 1 / 60; }
  near(t, 0.9, 1 / 60 + 1e-6);                          // full scale to rest in 36 / 40 s
  PL.stepBallistics(d, Float32Array.of(0.7), 1 / 60);   // a louder target interrupts the fall
  near(d[0], 0.7);
});

test('reduced motion: each voice\'s average over the 2 s before t', () => {
  const v = vumr(Array.from({ length: 90 }, (_, i) => [i >= 60 ? 255 : 0, 0]));
  const avg = new Float32Array(2);
  PL.vumrAverage(v, 89 / 30, avg);
  near(avg[0], 0.5, 1e-6);                              // 30 of the 60 frames lit
  assert.equal(avg[1], 0);
  PL.vumrAverage(v, 1 / 30, avg);                       // the first 2 frames only
  assert.equal(avg[0], 0);
});

test('the L / R history: between readings, before the first, past the newest, after it wrapped', () => {
  const h = PL.createLevelHistory(8);
  assert.equal(h.at(0, 100), 0);
  h.push(100, 0, 1); h.push(200, 1, 0);
  near(h.at(0, 150), 0.5); near(h.at(1, 125), 0.75);
  assert.equal(h.at(0, 99), 0); assert.equal(h.at(1, 99), 0);
  assert.equal(h.at(0, 100), 0); assert.equal(h.at(1, 100), 1);
  assert.equal(h.at(0, 999), 1);
  for (let i = 3; i <= 20; i++) h.push(i * 100, i / 20, 0);
  assert.equal(h.length, 8);
  for (let ms = 1300; ms <= 2000; ms += 50) near(h.at(0, ms), ms / 2000, 1e-6);
  assert.equal(h.at(0, 1200), 0, 'older than the ring holds');
  const out = new Float32Array(2);
  h.average(2000, out, 0.1);                            // the two readings of the last 100 ms
  near(out[0], 0.975, 1e-6);
  h.clear(); assert.equal(h.at(0, 2000), 0);
});

/** Player.vuTaps()'s pair, giving a sine of ``l`` / ``r`` amplitude. */
const tapsOf = (l, r, size = 4096, rate = 48000) => ({ ch: [l, r].map((a) => ({ fftSize: size, context: { sampleRate: rate },
  getFloatTimeDomainData(b) { for (let i = 0; i < b.length; i++) b[i] = a * Math.sin(i * 2 * Math.PI / 32); } })) });

test('a stereo reading: L and R apart, a sine\'s peak on the scale, the volume setting taken out', () => {
  const h = PL.createLevelHistory();
  const buf = PL.readStereoLevels(tapsOf(1, 0.5), h, 1, 1000);
  assert.equal(h.length, 2, 'two points a read');
  near(h.at(0, 1000), 1, 1e-3);
  near(h.at(1, 1000), 1 - 6.0206 / 36, 1e-3);
  PL.readStereoLevels(tapsOf(0.25, 0), h, 4, 1050, buf);          // volume at 25 %
  near(h.at(0, 1050), 1, 1e-3);
  assert.equal(h.at(1, 1050), 0);
  PL.readStereoLevels(tapsOf(0, 0), h, 0, 1100, buf);             // muted
  assert.equal(h.at(0, 1100), 0);
});

test('stereo readings: 50 ms apart nothing is missed or out of order, at any sample rate', () => {
  for (const [size, rate] of [[2048, 16000], [4096, 44100], [4096, 48000], [8192, 96000], [16384, 192000]]) {
    const pts = [];
    for (const now of [1000, 1050]) PL.readStereoLevels(tapsOf(1, 1, size, rate), { push: (ms) => pts.push(ms) }, 1, now);
    for (let i = 1; i < pts.length; i++) assert.ok(pts[i] > pts[i - 1] && pts[i] - pts[i - 1] <= 26.5, `${rate}: ${pts.map((x) => x.toFixed(1))}`);
  }
  const h = PL.createLevelHistory();
  h.push(10, 1, 1); h.push(9, 0, 0);
  assert.equal(h.length, 1, 'a point older than the newest is dropped');
});

test('layout by voice count: bursts ≤ 4, capsules, then dots under 2 px', () => {
  const s = PL.pulseLayout(2, 248, 44, { stereo: true });
  assert.equal(s.mode, 'stereo');
  assert.ok(s.cx + s.N * PULSE.STEP <= 248 - 16 && s.N >= 20);
  assert.equal(PL.pulseLayout(2, 60, 44, { stereo: true }).ends, false);       // no room for L / R
  for (const n of [1, 2, 3, 4]) {
    const L = PL.pulseLayout(n, 248, 44);
    assert.equal(L.mode, 'bursts', `${n}`);
    const right = L.cxs[n - 1] + L.N * PULSE.STEP + PULSE.BAR / 2, left = L.cxs[0] - L.N * PULSE.STEP - PULSE.BAR / 2;
    assert.ok(left >= 0 && right <= 248, `${n}: ${left} … ${right}`);
    for (let c = 1; c < n; c++) assert.ok(L.cxs[c] - L.cxs[c - 1] >= 2 * L.N * PULSE.STEP + PULSE.BAR + 4, 'bursts stay apart');
  }
  assert.equal(PL.pulseLayout(4, 58, 44).mode, 'cols', 'a narrow well: a capsule each');
  const c8 = PL.pulseLayout(8, 248, 44);
  assert.equal(c8.mode, 'cols'); assert.equal(c8.every, true);
  const c31 = PL.pulseLayout(31, 248, 44);
  assert.equal(c31.mode, 'cols'); assert.equal(c31.every, false);
  assert.ok(c31.colW >= 2);
  assert.equal(PL.pulseLayout(32, 100, 44).mode, 'dots');
  assert.equal(PL.pulseLayout(23, 211, 26).labelH, 0);             // too short for labels
});

test('labels: names where they fit, else numbers, else 1 · 8 · 16 · 24 · 32; tooltips name the side', () => {
  const v = vumr([[0, 0, 0]], { names: ['Square 1', 'Triangle', 'Noise'], pan: [1, 0, 2] });
  assert.deepEqual([0, 1, 2].map((i) => PL.voiceLabel(v, i)), ['SQ1', 'TRI', 'NOI']);
  assert.equal(PL.voiceLabel(vumr([[0, 0]]), 1), '2');
  assert.deepEqual([0, 1].map((i) => PL.voiceLabel(vumr([[0, 0]]), i, 'voice')), ['V1', 'V2']);
  assert.equal(PL.voiceTitle(v, 0, 'voice'), 'Square 1 · left');
  assert.equal(PL.voiceTitle(v, 1), 'Triangle');
  assert.equal(PL.voiceTitle(vumr([[0, 0]], { pan: [1, 2] }), 1), 'Channel 2 · right');
  assert.equal(PL.voiceTitle(vumr([[0, 0]]), 1, 'voice'), 'Voice 2');
  const names = ['SQ1', 'SQ2', 'TRI', 'NOI', 'DMC'];
  assert.deepEqual(PL.pulseLayout(5, 248, 44, { labels: names }).labels, names);
  assert.deepEqual(PL.pulseLayout(5, 70, 44, { labels: names }).labels, ['1', '2', '3', '4', '5']);
  const shown = [...Array(32).keys()].filter((i) => PL.columnLabelShown(i, false)).map((i) => i + 1);
  assert.deepEqual(shown, [1, 8, 16, 24, 32]);
});

/** A 2D context that records what is painted. */
function recCtx() {
  const ops = [];
  let fill = null;
  const path = [];
  const ctx = {
    ops, grads: 0,
    set fillStyle(v) { fill = v; }, get fillStyle() { return fill; },
    font: '', textAlign: '', textBaseline: '', globalAlpha: 1,
    clearRect() {}, beginPath() { path.length = 0; }, moveTo(x, y) { path.push([x, y]); }, arcTo(x1, y1, x2, y2) { path.push([x1, y1], [x2, y2]); },
    closePath() {}, arc(x, y, r) { path.push([x - r, y - r], [x + r, y + r]); },
    fill() {
      const xs = path.map((p) => p[0]), ys = path.map((p) => p[1]);
      ops.push({ op: 'fill', style: fill, alpha: ctx.globalAlpha, x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys) });
    },
    fillText(t, x, y) { ops.push({ op: 'text', style: fill, t, x, y, font: ctx.font }); },
    measureText(t) { return { width: String(t).length * 6 }; },
    createLinearGradient() { ctx.grads++; const g = { stops: [], addColorStop(o, c) { g.stops.push([o, c]); } }; return g; },
  };
  return ctx;
}
const COLORS = { body: 'B', warm: 'W', hot: 'H', rail: 'R', label: 'T', font: 'x' };
const caps = (ctx) => ctx.ops.filter((o) => o.op === 'fill');
const texts = (ctx) => ctx.ops.filter((o) => o.op === 'text').map((o) => o.t);

test('drawing capsules: mirrored about the centre, the height the level, silence a dot, the loud ends hot', () => {
  const L = PL.pulseLayout(8, 248, 44);
  const ctx = recCtx(), disp = new Float32Array(8);
  disp[0] = 1; disp[1] = 0.5;
  PL.drawPulse(ctx, L, { disp }, COLORS);
  const c = caps(ctx);
  assert.equal(c.length, 8);
  for (const o of c) near((o.y0 + o.y1) / 2, L.cy, 1e-6);          // mirrored
  near(c[0].y1 - c[0].y0, L.H); near(c[1].y1 - c[1].y0, L.H / 2);
  assert.equal(c[2].style, 'R'); near(c[2].y1 - c[2].y0, L.colW); near(c[2].x1 - c[2].x0, L.colW);
  assert.deepEqual(c[0].style.stops.map(([o, k]) => [+o.toFixed(3), k]),
    [[0, 'H'], [0.1, 'W'], [0.1, 'B'], [0.9, 'B'], [0.9, 'W'], [1, 'H']]);
  assert.deepEqual(texts(ctx), ['1', '2', '3', '4', '5', '6', '7', '8']);
  for (const o of ctx.ops.filter((p) => p.op === 'text')) assert.match(o.font, /^600 11px /);
  // the gradient is made once per layout and colour set, not per frame
  for (let i = 0; i < 5; i++) PL.drawPulse(ctx, L, { disp }, COLORS);
  assert.equal(ctx.grads, 1);
  PL.drawPulse(ctx, L, { disp }, { ...COLORS });                   // a theme switch: new colours
  assert.equal(ctx.grads, 2);
});

test('drawing stereo: L runs left and R right from the middle, now first, older fainter', () => {
  const L = PL.pulseLayout(2, 248, 44, { stereo: true }), ctx = recCtx();
  // L: loud now, silent before; R: silent now, loud 1/30 s ago
  PL.drawPulse(ctx, L, { level: (c, ago) => (c === 0 ? (ago === 0 ? 1 : 0) : (Math.abs(ago - 1 / 30) < 1e-9 ? 1 : 0)) }, COLORS);
  const lit = caps(ctx).filter((o) => o.style !== 'R');
  assert.equal(caps(ctx).length, 2 * L.N);
  assert.equal(lit.length, 2);
  near((lit[0].x0 + lit[0].x1) / 2, L.cx - 2.5); near((lit[1].x0 + lit[1].x1) / 2, L.cx + 7.5);
  assert.ok(lit[1].alpha < lit[0].alpha);
  assert.deepEqual(texts(ctx), ['L', 'R']);
});

test('drawing bursts: one per voice, symmetric, its label under its middle', () => {
  const L = PL.pulseLayout(3, 248, 44, { labels: ['V1', 'V2', 'V3'] }), ctx = recCtx();
  PL.drawPulse(ctx, L, { level: (c) => (c === 1 ? 1 : 0) }, COLORS);
  assert.equal(caps(ctx).length, 3 * (2 * L.N + 1));
  const lit = caps(ctx).filter((o) => o.style !== 'R');
  assert.equal(lit.length, 2 * L.N + 1);
  near((Math.min(...lit.map((o) => o.x0)) + Math.max(...lit.map((o) => o.x1))) / 2, L.cxs[1]);
  const h = (o) => o.y1 - o.y0;
  assert.ok(h(lit[0]) > h(lit[lit.length - 1]), 'tallest in the middle');
  const lab = ctx.ops.filter((o) => o.op === 'text');
  assert.deepEqual(lab.map((o) => o.t), ['V1', 'V2', 'V3']);
  near(lab[1].x, L.cxs[1]);
});

test('the voice under the pointer: bursts, capsules and dots; none in stereo', () => {
  const b = PL.pulseLayout(4, 248, 44);
  for (let c = 0; c < 4; c++) assert.equal(PL.voiceUnder(b, b.cxs[c], 20), c);
  const k = PL.pulseLayout(23, 248, 44);
  assert.equal(PL.voiceUnder(k, 247, 1), 22); assert.equal(PL.voiceUnder(k, 0, 1), 0);
  const d = PL.pulseLayout(32, 100, 44);
  assert.equal(PL.voiceUnder(d, d.cell * 1.5, 44 / 2 + d.cell / 2), 17);
  assert.equal(PL.voiceUnder(PL.pulseLayout(2, 248, 44, { stereo: true }), 10, 10), -1);
  assert.equal(PL.voiceUnder(b, -1, 10), -1);
});

/** A minimal window / document / host for createPulseMeter: rAF and timers
 *  are queued by hand (step them with run()). */
function fakeEnv({ reduced = false, w = 248, h = 44 } = {}) {
  const rafs = new Map(), timers = new Map();
  let id = 0, now = 0;
  const listeners = [];
  const mq = { matches: reduced, addEventListener: (_, f) => listeners.push(f), removeEventListener: (_, f) => listeners.splice(listeners.indexOf(f), 1) };
  const resMQs = [];                   // matchMedia('(resolution: …dppx)') lists, for a DPR change
  const win = {
    devicePixelRatio: 2,
    performance: { now: () => now },
    matchMedia: (q) => { const l = { q, fns: [], addEventListener: (_, f) => l.fns.push(f), removeEventListener: (_, f) => { l.fns = l.fns.filter((g) => g !== f); } }; resMQs.push(l); return l; },
    requestAnimationFrame: (f) => { rafs.set(++id, f); return id; },
    cancelAnimationFrame: (i) => rafs.delete(i),
    setTimeout: (f, ms) => { timers.set(++id, [f, now + ms]); return id; },
    clearTimeout: (i) => timers.delete(i),
    getComputedStyle: () => ({ fontFamily: 'x', paddingLeft: '0', paddingRight: '0', paddingTop: '0', paddingBottom: '0',
      getPropertyValue: (v) => ({ '--vu-body': 'B', '--vu-warm': 'W', '--vu-hot': 'H', '--vu-rail': 'R', '--vu-label': 'T' })[v] || '' }),
  };
  const doc = { hidden: false, defaultView: win, documentElement: {},
    createElement: () => {
      const ctx = recCtx(); ctx.setTransform = () => {};
      const attrs = {}, evs = {};
      const c = { style: {}, width: 0, height: 0, ctx, evs,
                  setAttribute(k, v) { attrs[k] = String(v); }, removeAttribute(k) { delete attrs[k]; }, getAttribute: (k) => (k in attrs ? attrs[k] : null),
                  set title(v) { attrs.title = String(v); }, get title() { return attrs.title || ''; },
                  addEventListener(t, f) { (evs[t] ||= []).push(f); }, removeEventListener(t, f) { evs[t] = (evs[t] || []).filter((g) => g !== f); },
                  remove() { c.removed = true; }, getContext: () => ctx,
                  getBoundingClientRect: () => ({ left: 100, top: 50, width: w, height: h }) };
      return c;
    } };
  const hostAttrs = {};
  const host = { ownerDocument: doc, dataset: {}, clientWidth: w, clientHeight: h, children: [], appendChild(c) { this.children.push(c); },
                 getAttribute: (k) => (k in hostAttrs ? hostAttrs[k] : null), setAttribute: (k, v) => { hostAttrs[k] = String(v); } };
  win.document = doc;
  const run = (ms = 16) => {           // one animation frame (and any timer due)
    now += ms;
    const fs = [...rafs.values()]; rafs.clear(); fs.forEach((f) => f(now));
    for (const [i, [f, at]] of [...timers]) if (at <= now) { timers.delete(i); f(); }
  };
  return { win, doc, host, mq, rafs, timers, run, resMQs, flipReduced(v) { mq.matches = v; listeners.slice().forEach((f) => f()); } };
}

test('voices: the meter falls to rest when paused and stops its loop; play restarts it; destroy cleans up', () => {
  for (const n of [4, 6]) {                              // bursts, capsules
    const E = fakeEnv();
    let playing = true, t = 1;
    const v = vumr(Array.from({ length: 300 }, () => [255, 128, 0, 64, 0, 0].slice(0, n)));
    const m = PL.createPulseMeter({ host: E.host, vumr: v, channels: n, now: () => t, playing: () => playing, reducedMotion: E.mq });
    assert.equal(E.host.dataset.layout, n === 4 ? 'bursts' : 'cols');
    for (let i = 0; i < 90; i++) { t += 0.016; E.run(); }
    assert.equal(m.state.running, true);
    near(m.state.levels[0], 1, 0.01);
    assert.equal(m.state.levels[2], 0, 'a silent voice stays at rest');
    playing = false; m.kick();
    for (let i = 0; i < 300 && m.state.running; i++) E.run();
    assert.equal(m.state.running, false, 'the loop stops once everything is at rest');
    assert.deepEqual(m.state.levels, Array(n).fill(0));
    playing = true; m.kick();
    assert.equal(E.rafs.size, 1, 'play starts it again');
    assert.equal(m.voiceAt(100 + 247, 60), n - 1);
    m.destroy();
    assert.equal(E.rafs.size, 0); assert.equal(E.timers.size, 0);
    assert.equal(E.host.children[0].removed, true);
    assert.equal(E.host.dataset.layout, undefined);
  }
});

test('stereo: follows the taps at ≤ 20 reads a second, falls on pause, releases the taps', () => {
  const E = fakeEnv();
  let playing = true, released = 0, vol = 0.5;
  const taps = tapsOf(0.5, 0.125);
  const m = PL.createPulseMeter({ host: E.host, playing: () => playing, reducedMotion: E.mq,
    stereo: { taps: () => taps, release: () => released++, volume: () => vol } });
  assert.equal(E.host.dataset.layout, 'stereo');
  for (let i = 0; i < 125; i++) E.run();                 // 2 s
  assert.ok(m.state.reads >= 38 && m.state.reads <= 42, `${m.state.reads} reads in 2 s`);
  near(m.state.levels[0], 1, 0.01); near(m.state.levels[1], 1 - 12.04 / 36, 0.01);
  assert.equal(m.voiceAt(150, 60), -1);
  playing = false; m.kick();
  const reads = m.state.reads;
  for (let i = 0; i < 300 && m.state.running; i++) E.run();
  assert.equal(m.state.running, false);
  assert.equal(m.state.reads, reads, 'no reads while paused');
  assert.deepEqual(m.state.levels, [0, 0]);
  m.destroy(); m.destroy();
  assert.equal(released, 1);
});

test('stereo: turning the volume down shows no false peak', () => {
  const E = fakeEnv();
  let vol = 1;
  const m = PL.createPulseMeter({ host: E.host, playing: () => true,
    stereo: { taps: () => tapsOf(0.1, 0.1), release() {}, volume: () => vol } });   // (the samples lag the setting)
  for (let i = 0; i < 30; i++) E.run();
  const was = m.state.levels[0];
  vol = 0.1;                                             // one read later the samples have followed
  for (let i = 0; i < 3; i++) { E.run(); assert.ok(m.state.levels[0] <= was + 1e-6); }
  m.destroy();
});

test('a meter made mid-tune (Track Info opens) shows its bursts at once', () => {
  const E = fakeEnv();
  const m = PL.createPulseMeter({ host: E.host, vumr: vumr(Array.from({ length: 90 }, () => [255, 0, 0])), channels: 3, now: () => 2, playing: () => true });
  assert.deepEqual(m.state.levels, [1, 0, 0]);
  m.destroy();
});

test('stereo without Web Audio: says so once, after it has played a while', () => {
  const E = fakeEnv();
  let gone = 0, playing = false;
  const m = PL.createPulseMeter({ host: E.host, playing: () => playing,
    stereo: { taps: () => null, release() {}, volume: () => 1, unavailable: () => gone++ } });
  for (let i = 0; i < 400; i++) E.run();
  assert.equal(gone, 0, 'not while nothing plays');
  playing = true; m.kick();
  for (let i = 0; i < 600; i++) E.run();
  assert.equal(gone, 1);
  m.destroy();
});

test('reduced motion: no animation frames, one still a second; none while paused or hidden', () => {
  for (const stereo of [false, true]) {
    const E = fakeEnv({ reduced: true });
    let playing = true;
    const v = vumr(Array.from({ length: 300 }, () => [255, 0]));
    const m = PL.createPulseMeter({ host: E.host, channels: 2, now: () => 5, playing: () => playing, reducedMotion: E.mq,
      ...(stereo ? { stereo: { taps: () => tapsOf(1, 0), release() {}, volume: () => 1 } } : { vumr: v }) });
    const ctx = E.host.children[0].ctx;
    ctx.ops.length = 0;
    for (let i = 0; i < 188; i++) E.run();               // 3 s
    const draws = ctx.ops.filter((o) => o.op === 'text').length / 2;
    assert.ok(draws >= 2 && draws <= 3, `${draws} stills in 3 s`);
    assert.equal(E.rafs.size, 0); assert.equal(E.timers.size, 1);
    near(m.state.levels[0], 1, 0.01); assert.equal(m.state.levels[1], 0);
    playing = false;
    for (let i = 0; i < 70; i++) E.run();
    assert.equal(E.timers.size, 0, 'no timer while paused');
    assert.deepEqual(m.state.levels, [0, 0]);
    playing = true; m.kick();
    assert.equal(E.timers.size, 1, 'play reads again');
    E.doc.hidden = true;
    for (let i = 0; i < 70; i++) E.run();
    assert.equal(E.timers.size, 0, 'no timer while the tab is hidden');
    E.doc.hidden = false; m.kick();
    E.flipReduced(false);
    assert.equal(E.timers.size, 0); assert.equal(E.rafs.size, 1, 'switching back animates');
    m.destroy();
    assert.equal(E.rafs.size, 0); assert.equal(E.timers.size, 0);
  }
});

test('hover names the voice (with the Voices key\'s title); a DPR change re-sizes the canvas', () => {
  const E = fakeEnv();
  E.host.setAttribute('title', 'Voices — mute or solo (X)');
  const m = PL.createPulseMeter({ host: E.host, vumr: vumr([[0, 0, 0]]), channels: 3, now: () => 0, playing: () => false, unnamed: 'voice' });
  const c = E.host.children[0];
  const move = (x) => c.evs.pointermove.forEach((f) => f({ clientX: 100 + x, clientY: 60 }));
  move(124);
  assert.equal(c.title, 'Voice 2\nVoices — mute or solo (X)');
  move(240);
  assert.match(c.title, /^Voice 3\n/);
  c.evs.pointerleave.forEach((f) => f({}));
  assert.equal(c.getAttribute('title'), null);
  assert.equal(c.width, 248 * 2);
  const live = E.resMQs[E.resMQs.length - 1];
  assert.equal(live.q, '(resolution: 2dppx)');
  E.win.devicePixelRatio = 1;
  live.fns.forEach((f) => f());
  assert.equal(c.width, 248);
  assert.equal(E.resMQs[E.resMQs.length - 1].q, '(resolution: 1dppx)', 'watches the new ratio');
  assert.equal(live.fns.length, 0, 'and no longer the old one');
  m.destroy();
  assert.equal(E.resMQs[E.resMQs.length - 1].fns.length, 0);
  assert.equal((c.evs.pointermove || []).length, 0);
});

test('app.js: Modern draws the Pulse — voices, or ordinary audio in stereo; Retro / spectrum keep theirs', () => {
  const app = read('soniqboom/frontend/js/app.js');
  assert.match(app, /import \{ createPulseMeter \} from '\.\/vu\/pulse\.js';/);
  assert.match(app, /return !!useVUMR && !_vuPulseFailed && getUiStyle\(\) !== 'retro';/);
  // the tracks Retro's needles show for, in Modern
  assert.match(app, /return !!t && !t\.station && !_vuEligible\(t\) && _nowPlayingVizOn\(\)\n\s*&& !_vuPulseFailed && !_vuStereoFailed && getUiStyle\(\) !== 'retro';/);
  assert.match(app, /if \(!_startStereoPulse\(track\)\) _syncTiVuSlot\(false\);/);
  assert.match(app, /if \(_vuStereo && getUiStyle\(\) === 'retro'\) _stopVU\(\);\n\s*else _startStereoPulse\(Player\.currentTrack\);\n\s*_placeVUContainer\(\);/);
  // a track skipped while its sidecar was on the way never paints over the next one's meter
  assert.match(app, /if \(key !== _vuKey\) return;[^\n]*\n\s*const vuUnavailable/);
  // one draw chain: a nested rebuild's timer is replaced, not doubled
  assert.match(app, /if \(_vuDrawTimer\) clearTimeout\(_vuDrawTimer\);\n\s*_vuDrawTimer = setTimeout\(/);
  // under the title lines in both looks; Track Info: Retro over the cover, Modern under it
  assert.match(app, /const meta = _playerBarEl \? _playerBarEl\.querySelector\('\.player-meta'\) : null;/);
  assert.match(app, /_tiArtEl\.after\(vuContainer\);/);
  // pause / play restart the falling meter; the style switch rebuilds it
  assert.match(app, /Player\.on\('statechange', \(\) => \{ if \(_vuPulse\) _vuPulse\.kick\(\); \}\);/);
  assert.match(app, /_wantPulse\(!!_vumr\) !== !!_vuPulse/);
  // the CSS tokens exist for both themes
  const css = read('soniqboom/frontend/css/app.css');
  for (const t of ['--vu-body', '--vu-warm', '--vu-hot', '--vu-rail', '--vu-label']) assert.ok(css.includes(`${t}:`), t);
  assert.match(css, /:root\[data-theme="light"\] \{[^}]*--vu-body: #1583b8;/);
});

test('player.js: the taps go with their last owner (a look switch starts one meter before it stops the other)', () => {
  const p = read('soniqboom/frontend/js/player.js');
  const src = p.slice(p.indexOf('  let _vuTaps = null;'), p.indexOf('  // Another element routed through this graph'))
    + p.slice(p.indexOf("  function vuTaps(owner = 'needles') {"), p.indexOf('  // ── Helpers ──'));
  let links = 0;
  const node = () => ({ fftSize: 0, connect() { links++; }, disconnect() { links--; } });
  const ctx = { createAnalyser: node, createGain: node, sampleRate: 48000, createChannelSplitter: () => ({ connect() { links++; }, disconnect() { links -= 2; } }) };
  const { vuTaps, releaseVuTaps } = new Function('ctx', 'analyser', 'replayGain', `${src}; return { vuTaps, releaseVuTaps };`)(ctx, node(), null);
  const t = vuTaps('pulse');
  assert.equal(links, 4); assert.equal(t.ch[0].fftSize, 4096);
  assert.equal(vuTaps(), t); assert.equal(links, 4);               // Retro's needles start …
  releaseVuTaps('pulse');                                          // … then Modern's meter stops
  assert.equal(links, 4, 'still connected for the needles');
  assert.equal(t.ch[1].fftSize, 1024);
  releaseVuTaps('pulse'); assert.equal(links, 4);
  releaseVuTaps(); assert.equal(links, 0);
  assert.equal(vuTaps().ch[0].fftSize, 1024); assert.equal(links, 4);
});

/** app.js's own meter functions, run over stubs. */
function appMeter() {
  const app = read('soniqboom/frontend/js/app.js');
  const fn = (name) => {
    const i = app.search(new RegExp(`^(async )?function ${name}\\(`, 'm'));
    assert.ok(i >= 0, name);
    return app.slice(i, app.indexOf('\n}\n', i) + 3);
  };
  const W = { ui: 'modern', viz: true, made: [], sidecar: async () => null };
  const body = `
    let _vuPulse = null, _vuStereo = false, _vuPulseFailed = false, _vuStereoFailed = false, _vuLastTrack = null, _vuKey = '';
    let _vuRunning = false, _vuDrawTimer = null, _vuAnimFrame = null, _vuAnalyser = null, _vuBars = [], _vuBuffer = null, _vumr = null, _vuChannelCount = 0, _sidPollActive = '', _vuOnScreen = true;
    const _vuRM = null, volBar = { value: '1' }, window = {}, _vuNeedles = { sync() {} }, _FFT_FALLBACK_BARS = 32;
    const Player = { playing: true, vuTaps() {}, releaseVuTaps() {} };
    const vuContainer = { hidden: true, dataset: {}, innerHTML: '', style: { removeProperty() {} } };
    const getUiStyle = () => W.ui, _nowPlayingVizOn = () => W.viz, _vuEligible = (t) => t.voices > 0, _vuKeyOf = (t) => (t ? t.id : '');
    const syncVoicesButton = () => {}, _placeVUContainer = () => {}, _syncTiVuSlot = () => {}, _removeFallbackLabel = () => {}, _addFallbackLabel = () => {};
    const serverPassTrack = () => false, vuExpectedVoices = () => 0, _fetchVUMR = (id) => W.sidecar(id);
    const createPulseMeter = (o) => { const m = { o, dead: false, destroy() { this.dead = true; } }; W.made.push(m); return m; };
    const _initVU = (n, o) => { _stopVU(); vuContainer.hidden = false; _vuChannelCount = n; _vumr = o.vumr || null; _vuPulse = createPulseMeter({ voices: n }); };
    ${['_wantStereoPulse', '_startStereoPulse', '_stopVU', '_handleVU'].map(fn).join('\n')}
    W.handle = _handleVU; W.now = () => ({ meter: _vuPulse, stereo: _vuStereo, hidden: vuContainer.hidden });`;
  new Function('W', 'console', body)(W, console);
  return W;
}

test('app.js: one ordinary track after another keeps the running meter; a module, a station or viz off ends it', async () => {
  const W = appMeter();
  await W.handle({ id: 'a' });
  const first = W.now();
  assert.ok(first.meter && first.stereo && !first.hidden);
  await W.handle({ id: 'b' });                          // a crossfade, a gapless album
  await W.handle({ id: 'b', genre: ['x'] });            // a tag edit
  assert.equal(W.now().meter, first.meter); assert.equal(first.meter.dead, false);
  W.sidecar = async () => ({ channels: 4 });
  await W.handle({ id: 'm', voices: 4 });
  assert.equal(first.meter.dead, true);
  assert.equal(W.now().meter.o.voices, 4); assert.equal(W.now().stereo, false);
  await W.handle({ id: 'c' });                          // and back
  assert.ok(W.now().stereo && W.now().meter !== first.meter);
  await W.handle({ id: 's', station: {} });
  assert.deepEqual(W.now(), { meter: null, stereo: false, hidden: true });
  await W.handle({ id: 'c' }); W.viz = false; await W.handle({ id: 'd' });
  assert.equal(W.now().meter, null);
  W.viz = true; W.ui = 'retro'; await W.handle({ id: 'd' });
  assert.deepEqual(W.now(), { meter: null, stereo: false, hidden: true });
  assert.equal(W.made.filter((m) => !m.dead).length, 0);
});

test('app.js: a module skipped while its sidecar is on the way leaves the next track\'s meter alone', async () => {
  const W = appMeter();
  let answer;
  W.sidecar = () => new Promise((r) => { answer = r; });
  const slow = W.handle({ id: 'm', voices: 4 });
  await W.handle({ id: 'a' });
  const stereo = W.now().meter;
  answer({ channels: 4 }); await slow;
  assert.equal(W.now().meter, stereo); assert.equal(W.now().stereo, true);
});
