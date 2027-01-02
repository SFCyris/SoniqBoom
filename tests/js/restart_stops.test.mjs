// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The restart overlay (soniqboom/frontend/js/restart.js, runRestartFlow) when
// playback is stopped while the server is away — the sleep timer's stop
// (Player 'pausenow'), "End of this track" ('stopatend'), a pause from the
// media keys: once the server is back the flow does not start playback
// again, in either of its branches (coasting on the buffer; faded out and
// parked).  Runs the REAL restart.js (its Player import swapped for a fake)
// on a fake clock, a fake DOM and a fake /api/health.
// Run: node --test tests/js/restart_stops.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const RS = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/restart.js'), 'utf8');

const tick = () => new Promise((r) => setImmediate(r));

function fakeClock() {
  const c = { t: 1_000_000, timers: [], seq: 0 };
  c.now = () => c.t;
  c.setTimeout = (fn, ms) => { const h = { at: c.t + Math.max(0, ms || 0), fn, id: ++c.seq }; c.timers.push(h); return h; };
  c.clearTimeout = (h) => { c.timers = c.timers.filter((x) => x !== h); };
  c.setInterval = (fn, ms) => {
    const h = { at: c.t + ms, every: ms, fn, id: ++c.seq };
    c.timers.push(h); return h;
  };
  c.clearInterval = c.clearTimeout;
  // Run due timers in order up to ``ms`` from now, letting promises settle
  // between them.
  c.advance = async (ms) => {
    const end = c.t + ms;
    for (;;) {
      await tick();
      const due = c.timers.filter((h) => h.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
      if (!due) break;
      c.t = Math.max(c.t, due.at);
      if (due.every) due.at += due.every; else c.clearTimeout(due);
      due.fn();
    }
    c.t = end;
    await tick();
  };
  return c;
}

function stubEl() {
  const cls = new Set();
  const el = {
    style: {}, hidden: false, textContent: '', children: [],
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c),
                 toggle: (c, on) => { if (on ?? !cls.has(c)) cls.add(c); else cls.delete(c); } },
    setAttribute() {}, removeAttribute() {}, focus() {}, addEventListener() {},
    querySelector: () => stubEl(), contains: () => false, replaceChildren() {}, appendChild() {},
    get firstElementChild() { return { style: {} }; },
  };
  return el;
}

// A page: the Player's element (``buffered`` seconds ahead of the playhead),
// the Player's events, and a server that answers as the old run for 2 s, is
// down until 10 s, then answers as the new run.
function page({ buffered = 30 } = {}) {
  const clock = fakeClock();
  const L = {};
  const listeners = {};
  const audio = {
    paused: false, ended: false, volume: 0.8, currentTime: 42, src: 'http://x/api/stream/t1',
    plays: 0, srcSets: [],
    get currentSrc() { return this.src; },
    buffered: { length: 1, start: () => 0, end: () => 42 + buffered },
    play() { this.plays++; this.paused = false; return Promise.resolve(); },
    pause() { if (this.paused) return; this.paused = true; setImmediate(() => this.fire('pause')); },
    fire(ev) { for (const fn of (listeners[ev] || []).slice()) fn(); },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    removeEventListener(ev, fn) { const a = listeners[ev] || []; const i = a.indexOf(fn); if (i >= 0) a.splice(i, 1); },
  };
  // (src writes recorded: the faded branch opens the parked source again)
  let _src = audio.src;
  Object.defineProperty(audio, 'src', { get: () => _src, set: (v) => { _src = v; audio.srcSets.push(v); } });
  const Player = {
    audio, currentTrackId: 't1',
    on: (ev, fn) => (L[ev] ||= []).push(fn),
    emit: (ev, d) => (L[ev] || []).forEach((f) => f(d)),
  };
  const els = {};
  const document = {
    title: 'SoniqBoom', activeElement: null, body: { appendChild() {} },
    getElementById: (id) => (els[id] ||= stubEl()),
    createElement: () => stubEl(),
  };
  const window = { addEventListener() {}, location: { reload() { window.reloaded = true; } } };
  const t0 = clock.t;
  const fetch = async () => {
    const t = clock.t - t0;
    if (t < 2000) return { ok: true, json: async () => ({ started: 1, version: '1' }) };
    if (t < 10000) throw new TypeError('Failed to fetch');
    return { ok: true, json: async () => ({ started: 2, version: '1' }) };
  };
  const body = RS.replace(/^import .*$/m, '').replace(/^export /gm, '');
  const mod = new Function('Player', 'document', 'window', 'fetch', 'setTimeout', 'clearTimeout',
    'setInterval', 'clearInterval', 'Date',
    `${body}\nreturn { runRestartFlow, restartFlowBusy, restartFlowHoldsVolume: typeof restartFlowHoldsVolume === 'function' ? restartFlowHoldsVolume : () => false };`)(
    Player, document, window, fetch, clock.setTimeout, clock.clearTimeout, clock.setInterval,
    clock.clearInterval, { now: clock.now });
  return { clock, audio, Player, mod, window };
}

// The sleep timer's timed stop as player.js does it (Player.pauseNow).
function sleepStop(p) {
  p.audio.pause();
  p.Player.emit('statechange', { playing: false });
  p.Player.emit('pausenow', {});
}

async function run(p, during) {
  const done = p.mod.runRestartFlow({ since: 1 });
  await p.clock.advance(5000);                            // the server is down now
  if (during) await during(p);
  await p.clock.advance(20000);                           // … and back (10 s)
  return done;
}

test('coasting on the buffer: the sleep timer stops playback during the outage — it stays stopped', async () => {
  const p = page();
  assert.equal(await run(p, async () => { sleepStop(p); await tick(); }), true);
  assert.equal(p.audio.plays, 0, 'not started again');
  assert.equal(p.audio.paused, true);
});

test('coasting: no stop during the outage — the stalled element is nudged on (the control)', async () => {
  const p = page();
  assert.equal(await run(p), true);
  assert.equal(p.audio.plays, 1);
  assert.equal(p.audio.paused, false);
});

test('coasting: a pause from the media keys (the element pauses) stays a pause', async () => {
  const p = page();
  await run(p, async () => { p.audio.pause(); await tick(); });
  assert.equal(p.audio.plays, 0);
});

test('coasting: "End of this track" stops at the end during the outage — it stays stopped', async () => {
  const p = page();
  await run(p, async () => {
    p.audio.ended = true; p.audio.pause(); await tick();  // (the element's own pause at the end …)
    p.Player.emit('stopatend', {});                       // (… then player.js _cueAfterStop)
    p.audio.ended = false;
  });
  assert.equal(p.audio.plays, 0);
});

test('coasting: a track that just ends (the player goes on to the next) is no stop', async () => {
  const p = page();
  await run(p, async () => { p.audio.ended = true; p.audio.pause(); await tick(); p.audio.ended = false; });
  assert.equal(p.audio.plays, 1, 'nudged as before');
});

test('faded out and parked: the sleep timer stops playback during the outage — not opened again, the volume back', async () => {
  const p = page({ buffered: 0.2 });
  let held = null;
  await run(p, async () => {
    held = p.mod.restartFlowHoldsVolume();
    assert.equal(p.audio.paused, true, 'parked');
    assert.equal(p.audio.volume, 0);
    sleepStop(p);                                         // (no 'pause': it is parked)
    await tick();
  });
  assert.equal(held, true, 'the flow holds the volume while parked');
  assert.equal(p.audio.srcSets.length, 0, 'the parked source is not opened again');
  assert.equal(p.audio.plays, 0);
  assert.equal(p.audio.paused, true);
  assert.equal(p.audio.volume, 0.8, 'the volume the fade took is back');
  assert.equal(p.mod.restartFlowHoldsVolume(), false);
  assert.equal(p.mod.restartFlowBusy(), false);
});

test('faded: the sleep timer already gave the listener\'s volume back — it is kept', async () => {
  const p = page({ buffered: 0.2 });
  p.audio.volume = 0.5;                                   // (the sleep fade under way when the restart came)
  await run(p, async () => { sleepStop(p); p.audio.volume = 0.8; await tick(); });
  assert.equal(p.audio.plays, 0);
  assert.equal(p.audio.volume, 0.8, 'not the mid-fade 0.5 the flow saw');
});

test('faded: no stop — the parked track is opened again where it was and fades in (the control)', async () => {
  const p = page({ buffered: 0.2 });
  await run(p);
  assert.deepEqual(p.audio.srcSets, ['http://x/api/stream/t1']);
  assert.equal(p.audio.plays, 1);
  assert.ok(Math.abs(p.audio.volume - 0.8) < 1e-9, `${p.audio.volume}`);
});

test('the flow holds the volume only when it faded: not while coasting', async () => {
  const p = page();
  let held = null;
  await run(p, async () => { held = p.mod.restartFlowHoldsVolume(); });
  assert.equal(held, false);
});

test('the pieces the flow relies on: player.js pauseNow says "pausenow" and holds a restart wait; app.js tells the sleep timer', () => {
  const FE = resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js');
  const PL = readFileSync(resolve(FE, 'player.js'), 'utf8');
  const pn = PL.slice(PL.indexOf('function pauseNow()'), PL.indexOf('function pauseNow()') + 500);
  assert.match(pn, /_holdRestartWait\(true\)/);
  assert.match(pn, /emit\('pausenow'/);
  assert.match(PL, /audio\.addEventListener\('play', \(\) => _holdRestartWait\(false\)\)/);
  const AP = readFileSync(resolve(FE, 'app.js'), 'utf8');
  const at = AP.slice(AP.indexOf('sl.attachSleepTimer({'), AP.indexOf('sl.attachSleepTimer({') + 1200);
  assert.match(at, /restartBusy: \(\) => !!window\.SoniqBoomRestart\?\.busy\?\.\(\)/);
  assert.match(at, /volumeHeld: \(\) => !!window\.SoniqBoomRestart\?\.holdsVolume\?\.\(\)/);
  assert.match(RS, /window\.SoniqBoomRestart = \{ busy: restartFlowBusy, holdsVolume: restartFlowHoldsVolume \}/);
});

test('_volumeBack: the saved volume unless someone else set one since the fade', () => {
  const m = RS.match(/\/\/ \[restart-core:begin\][^\n]*\n([\s\S]*?)\/\/ \[restart-core:end\]/);
  const vb = new Function(`${m[1]}\nreturn typeof _volumeBack === 'function' ? _volumeBack : null;`)();
  assert.ok(vb, '_volumeBack missing');
  assert.equal(vb(0.8, 0, 0), 0.8);
  assert.equal(vb(0.5, 0, 0.8), 0.8);
  assert.equal(vb(0.8, 0, 0.001), 0.8);
});

test('faded: the track ends during the flow\'s fade and the next one starts — it is not parked, its volume comes back', async () => {
  const p = page({ buffered: 0.2 });
  const done = p.mod.runRestartFlow({ since: 1 });
  await p.clock.advance(200);                             // (inside the 500 ms fade)
  p.Player.currentTrackId = 't2';
  p.audio.src = 'http://x/api/stream/t2';                 // (player.js: the next entry starts)
  await p.clock.advance(5000);
  assert.equal(p.audio.paused, false, 'the next track is not parked');
  assert.equal(p.audio.volume, 0.8, 'at its volume during the outage');
  assert.equal(p.mod.restartFlowHoldsVolume(), false);
  await p.clock.advance(20000);
  assert.equal(await done, true);
  assert.equal(p.audio.volume, 0.8);
  assert.equal(p.audio.paused, false);
});

test('faded: another writer sets the volume during the flow\'s fade (the sleep timer\'s stop) — the fade stops and leaves it', async () => {
  const p = page({ buffered: 0.2 });
  p.audio.volume = 0.5;                                   // (mid sleep fade)
  const done = p.mod.runRestartFlow({ since: 1 });
  await p.clock.advance(200);
  sleepStop(p); p.audio.volume = 0.8;                     // (the timer fires: pause, the listener's volume back)
  await p.clock.advance(25000);
  assert.equal(await done, true);
  assert.equal(p.audio.volume, 0.8, 'not faded on to 0, not set to the mid-fade 0.5');
  assert.equal(p.audio.plays, 0);
  assert.equal(p.audio.srcSets.length, 0, 'not opened again');
});

test('coasting: the queue runs out during the outage (the last track ends) — it is not started over', async () => {
  const p = page();
  await run(p, async () => { p.audio.ended = true; p.audio.pause(); await tick(); });   // (stays at its end)
  assert.equal(p.audio.plays, 0, 'play() on an ended element would start it from 0');
});

test('coasting: Next from the media keys (another track starts) is no stop', async () => {
  const p = page();
  await run(p, async () => {
    p.Player.currentTrackId = 't2';                       // (player.js names the new track, then pauses to switch)
    p.audio.pause(); await tick();
    p.audio.src = 'http://x/api/stream/t2';
  });
  assert.equal(p.audio.plays, 1, 'nudged as before');
});

test('coasting: an element "ended" by a network error (Firefox, the stream cut by the outage) is still nudged', async () => {
  const p = page();
  await run(p, async () => { p.audio.ended = true; p.audio.error = { code: 2 }; p.audio.pause(); await tick(); });
  assert.equal(p.audio.plays, 1);
});
