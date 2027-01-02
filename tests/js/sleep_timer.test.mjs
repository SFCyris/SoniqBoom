// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The sleep timer (soniqboom/frontend/js/player/sleep_timer.js): the clock part
// on a fake clock — arm, re-arm, Off, the 1-minute warning, the 6 s fade from
// the deadline (on time even when the page's timers ran late), one stop — and
// the page's timer wired to a fake Player: the fade's volume and its restore,
// what stops (a station is stopped, a cast device paused, a track paused), the
// listener stepping in during the fade, and "End of this track".
// Run: node --test tests/js/sleep_timer.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';

const MOD = '../../soniqboom/frontend/js/player/sleep_timer.js';
const { createSleepTimer, sleepStatus, SLEEP_FADE_MS, SLEEP_WARN_MS, SLEEP_CHOICES } = await import(MOD);

function clock() {
  const c = { t: 1_000_000, timers: [] };
  c.now = () => c.t;
  c.setTimeout = (fn, ms) => { const h = { at: c.t + ms, fn, live: true }; c.timers.push(h); return h; };
  c.clearTimeout = (h) => { if (h) h.live = false; };
  // Move the clock on, running due timers in order (``late``: none run — a
  // throttled background tab — until the end).
  c.advance = (ms, { late = false } = {}) => {
    const end = c.t + ms;
    if (!late) {
      for (;;) {
        const due = c.timers.filter((h) => h.live && h.at <= end).sort((a, b) => a.at - b.at)[0];
        if (!due) break;
        c.t = Math.max(c.t, due.at); due.live = false; due.fn();
      }
    }
    c.t = end;
  };
  return c;
}
function timer(extra = {}) {
  const c = clock();
  const log = [];
  const t = createSleepTimer({
    now: c.now, setTimeout: c.setTimeout, clearTimeout: c.clearTimeout,
    onChange: (s, why) => log.push(['change', s.choice, why]),
    onWarn: (left) => log.push(['warn', left]),
    onFadeStart: () => log.push(['fadeStart']),
    onFade: (v) => log.push(['fade', Math.round(v * 100) / 100]),
    onFire: () => log.push(['fire']),
    ...extra,
  });
  return { c, t, log, n: (k) => log.filter((e) => e[0] === k).length };
}

test('the choices: Off, End of this track, 15 / 30 / 60 minutes', () => {
  assert.deepEqual(SLEEP_CHOICES.map((c) => c.id), ['off', 'end', '15', '30', '60']);
  assert.equal(SLEEP_FADE_MS, 6000);
  assert.equal(SLEEP_WARN_MS, 60000);
});

test('15 minutes: a warning a minute before, a 6 s fade from the deadline, one stop', () => {
  const { c, t, log, n } = timer();
  t.arm('15');
  assert.equal(t.state.deadline, c.t + 15 * 60000);
  c.advance(13 * 60000);
  assert.equal(n('warn'), 0);
  c.advance(60000 + 1);
  assert.equal(n('warn'), 1);
  assert.equal(n('fadeStart'), 0, 'faded before the deadline');
  c.advance(60000 - 1);                                 // the deadline
  assert.equal(n('fadeStart'), 1);
  c.advance(3000);
  const mid = log.filter((e) => e[0] === 'fade').map((e) => e[1]);
  assert.ok(mid.some((v) => v > 0.45 && v < 0.6), `half way: ${mid.slice(-3)}`);
  assert.ok(mid.every((v, i) => i === 0 || v <= mid[i - 1]), 'the fade only goes down');
  assert.equal(n('fire'), 0);
  c.advance(3100);
  assert.equal(n('fire'), 1);
  assert.equal(log.filter((e) => e[0] === 'fade').at(-1)[1], 0);
  assert.equal(t.choice, 'off');
  assert.deepEqual(log.at(-1), ['change', 'off', 'fired']);
  c.advance(60 * 60000);
  assert.equal(n('fire'), 1, 'it stops once');
});

test('a background tab whose timers ran late still stops on time: the next tick fades out at once', () => {
  const { c, t, n } = timer();
  t.arm('30');
  c.advance(30 * 60000 + SLEEP_FADE_MS + 5000, { late: true });   // nothing ran meanwhile
  assert.equal(n('fire'), 0);
  t.tick();                                             // (the Player's timeupdate, or the late timer)
  assert.equal(n('fire'), 1);
  assert.equal(n('fadeStart'), 1);
});

test('re-arm moves the deadline; Off cancels and nothing fires', () => {
  const { c, t, n, log } = timer();
  t.arm('60');
  const d1 = t.state.deadline;
  c.advance(10 * 60000);
  t.arm('15');
  assert.equal(t.state.deadline, c.t + 15 * 60000);
  assert.ok(t.state.deadline < d1);
  t.arm('off');
  assert.equal(t.choice, 'off');
  assert.deepEqual(log.at(-1), ['change', 'off', 'cancelled']);
  c.advance(2 * 60 * 60000);
  assert.equal(n('fire'), 0);
  assert.equal(n('warn'), 0);
});

test('End of this track: armed until the track ends (endReached), never by the clock', () => {
  const { c, t, log, n } = timer();
  t.arm('end');
  assert.equal(t.state.deadline, null);
  c.advance(5 * 60 * 60000);
  assert.equal(n('fire') + n('fadeStart'), 0);
  t.endReached();
  assert.equal(t.choice, 'off');
  assert.deepEqual(log.at(-1), ['change', 'off', 'end']);
});

test('the words: off, end of track, minutes left (at hh:mm), stopping', () => {
  assert.deepEqual(sleepStatus({ choice: 'off' }), { on: false, short: 'Off', long: 'Sleep timer off' });
  assert.equal(sleepStatus({ choice: 'end' }).long, 'Stops after this track');
  const at = new Date(2026, 11, 12, 23, 41).getTime();
  const w = sleepStatus({ choice: '30', deadline: at, fading: false }, at - 22.5 * 60000);
  assert.deepEqual(w, { on: true, short: '23 min', long: 'Sleep in 23 min (at 23:41)' });
  assert.equal(sleepStatus({ choice: '30', deadline: at, fading: true }, at + 1).short, 'Stopping');
});

// ── the page's timer, wired to a fake Player ──────────────────────────────────
// ``fixed``: an element that ignores volume writes and reads 1 (iOS).
// ``endless``: a looping tune past its length — Player.setStopAtEnd(true)
// without keepLooping stops it at once (player.js: _cueAfterStop).
function fakePage({ station = false, casting = false, fixed = false, endless = false } = {}) {
  const h = {};
  const L = {};
  const vlisteners = [];
  const audio = {
    _v: fixed ? 1 : 0.8, paused: false, writes: [],
    get volume() { return this._v; },
    set volume(v) { this.writes.push(v); if (fixed) return; this._v = v; queueMicrotask(() => vlisteners.forEach((f) => f())); },
    addEventListener: (ev, fn) => { if (ev === 'volumechange') vlisteners.push(fn); },
    removeEventListener: (ev, fn) => { const i = vlisteners.indexOf(fn); if (i >= 0) vlisteners.splice(i, 1); },
  };
  const calls = [];
  const Player = {
    audio, stopAtEnd: false, stationMode: station, playing: true, isStarting: false,
    on: (ev, fn) => (L[ev] ||= []).push(fn),
    emit: (ev, d) => (L[ev] || []).forEach((f) => f(d)),
    setStopAtEnd(on, o = {}) {
      if (!!on === this.stopAtEnd) return;
      calls.push(['stopAtEnd', !!on, !!o.keepLooping]);
      if (on && endless && !o.keepLooping) {             // (stops now: the flag clears, nothing armed)
        audio.paused = true; this.playing = false;
        this.emit('stopatend', {}); this.emit('stopatendchange', { on: false }); this.emit('statechange', { playing: false });
        return;
      }
      this.stopAtEnd = !!on;
      this.emit('stopatendchange', { on: !!on });
    },
    pauseNow() { calls.push('pauseNow'); audio.paused = true; this.playing = false; this.emit('statechange', { playing: false }); },
    cancelCrossfade() { calls.push('cancelXf'); },
    stopStation() { calls.push('player.stopStation'); },
  };
  const toasts = [];
  const toast = { info: (m) => toasts.push(['info', m]), action: (m, l, fn) => { const el = { m, l, fn }; toasts.push(['action', m, l, fn]); return el; },
                  dismiss: (el) => toasts.push(['dismiss', el.m]) };
  Object.assign(h, { audio, Player, calls, toasts, toast });
  h.opts = {
    Player, toast,
    isStation: () => station,
    stopStation: () => calls.push('stopStation'),
    isCasting: () => casting,
    castPause: () => calls.push('castPause'),
  };
  return h;
}
// attachSleepTimer keeps one timer per page (module state): a fresh module per page.
let _n = 0;
async function attach(h) {
  const m = await import(`${MOD}?page=${++_n}`);
  return { s: m.attachSleepTimer(h.opts) };
}

// A page whose timer runs on a fake clock: attachSleepTimer uses the real one,
// so these tests drive it through its own tick() after moving Date.now.
async function pageAt(opts) {
  const h = fakePage(opts);
  const realNow = Date.now;
  let now = 5_000_000;
  Date.now = () => now;
  const realST = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms) => ({ fn, ms, unref() {} });   // timers never fire by themselves
  const { s } = await attach(h);
  const go = async (ms) => { now += ms; s._timer.tick(); await new Promise((r) => realST(r, 0)); };
  h.restore = () => { Date.now = realNow; globalThis.setTimeout = realST; };
  return { h, s, go };
}

test('a timed stop: the track fades out, pauses, the volume comes back; the fade owns the volume', async () => {
  const { h, s, go } = await pageAt({});
  try {
    s.arm('15');
    await go(15 * 60000);                                  // the deadline: the fade starts
    assert.ok(h.calls.includes('cancelXf'), 'a crossfade under way stops');
    assert.deepEqual(h.calls.find((c) => Array.isArray(c)), ['stopAtEnd', true, true], 'no crossfade / next track starts; a looping tune keeps looping');
    await go(3000);
    assert.ok(Math.abs(h.audio.volume - 0.4) < 0.02, `half way ${h.audio.volume}`);
    await go(3100);
    assert.ok(h.calls.includes('pauseNow'));
    assert.equal(h.audio.volume, 0.8, 'the volume came back');
    assert.equal(h.Player.stopAtEnd, false, 'the flag the fade set is let go');
    assert.equal(s.state.choice, 'off');
    assert.ok(h.toasts.some(([k, m]) => k === 'info' && /stopped/.test(m)));
  } finally { h.restore(); }
});

test('a station is stopped (not paused); a cast device (Beta) is paused, with no fade', async () => {
  const st = await pageAt({ station: true });
  try {
    st.s.arm('15');
    await st.go(15 * 60000 + 6100);
    assert.ok(st.h.calls.includes('stopStation'));
    assert.ok(!st.h.calls.includes('pauseNow'));
    assert.ok(!st.h.calls.some((c) => Array.isArray(c) && c[0] === 'stopAtEnd'), 'a station has no track end');
  } finally { st.h.restore(); }
  const ca = await pageAt({ casting: true });
  try {
    ca.s.arm('30');
    await ca.go(30 * 60000 + 3000);
    assert.equal(ca.h.audio.volume, 0.8, 'no local fade while casting');
    await ca.go(3100);
    assert.ok(ca.h.calls.includes('castPause'));
    assert.ok(!ca.h.calls.includes('pauseNow'));
    assert.equal(ca.s.endOffered, false, '"End of this track" is not offered while casting');
    ca.s.arm('end');
    assert.equal(ca.s.state.choice, 'off');
  } finally { ca.h.restore(); }
});

test('the listener steps in during the fade: a volume change ends it and keeps their volume', async () => {
  const { h, s, go } = await pageAt({});
  try {
    s.arm('15');
    await go(15 * 60000 + 2000);
    h.audio.volume = 0.3;                                  // (the slider / ↑↓ / mute)
    await go(0);
    assert.equal(s.state.choice, 'off');
    await go(10000);
    assert.ok(!h.calls.includes('pauseNow'), 'it still stopped');
    assert.equal(h.audio.volume, 0.3);
    assert.equal(h.Player.stopAtEnd, false);
  } finally { h.restore(); }
});

test('…another track ends it and gives the volume back; a stop at the track end during the fade is the stop', async () => {
  const a = await pageAt({});
  try {
    a.s.arm('15');
    await a.go(15 * 60000 + 3000);
    a.h.Player.emit('trackchange', {});
    assert.equal(a.s.state.choice, 'off');
    assert.equal(a.h.audio.volume, 0.8);
  } finally { a.h.restore(); }
  const b = await pageAt({});
  try {
    b.s.arm('15');
    await b.go(15 * 60000 + 3000);
    b.h.Player.stopAtEnd = false;                          // (the track ended: _cueAfterStop)
    b.h.Player.emit('stopatend', {});
    b.h.Player.emit('statechange', { playing: false });
    assert.equal(b.s.state.choice, 'off');
    assert.equal(b.h.audio.volume, 0.8);
    await b.go(10000);
    assert.ok(!b.h.calls.includes('pauseNow'));
  } finally { b.h.restore(); }
});

test('End of this track arms the Player; its stop turns the timer off; Off disarms it', async () => {
  const { h, s } = await pageAt({});
  try {
    s.arm('end');
    assert.equal(h.Player.stopAtEnd, true);
    assert.equal(s.state.choice, 'end');
    h.Player.stopAtEnd = false;
    h.Player.emit('stopatend', {});
    h.Player.emit('stopatendchange', { on: false });
    assert.equal(s.state.choice, 'off');
    s.arm('end');
    s.arm('off');
    assert.equal(h.Player.stopAtEnd, false);
    s.arm('end');
    s.arm('30');                                           // a timed one instead
    assert.equal(h.Player.stopAtEnd, false);
    assert.equal(s.state.choice, '30');
  } finally { h.restore(); }
});

test('the warning toast: Keep playing turns the timer off', async () => {
  const { h, s, go } = await pageAt({});
  try {
    s.arm('15');
    await go(14 * 60000 + 1);
    const warn = h.toasts.find(([k]) => k === 'action');
    assert.ok(warn && /1 min/.test(warn[1]) && warn[2] === 'Keep playing');
    warn[3]();
    assert.equal(s.state.choice, 'off');
    await go(2 * 60000);
    assert.ok(!h.calls.includes('pauseNow'));
  } finally { h.restore(); }
});

test('iOS (volume writes ignored, reads 1): no fade, and the timed stop still stops at the end', async () => {
  const { h, s, go } = await pageAt({ fixed: true });
  try {
    s.arm('15');
    await go(15 * 60000);
    for (let i = 0; i < 10; i++) await go(300);
    assert.equal(s.state.choice, '15', 'the fade went on (not taken for the listener\'s volume)');
    assert.ok(h.audio.writes.length <= 3, `the fade gave up writing: ${h.audio.writes.length} writes`);
    await go(4000);
    assert.ok(h.calls.includes('pauseNow'), 'it stopped');
    assert.equal(s.state.choice, 'off');
  } finally { h.restore(); }
});

test('a new choice during the fade: the volume comes back, the stop the fade armed goes, no later cancel', async () => {
  const { h, s, go } = await pageAt({});
  try {
    s.arm('15');
    await go(15 * 60000 + 3000);
    assert.ok(h.audio.volume < 0.5);
    assert.equal(h.Player.stopAtEnd, true);
    s.arm('30');                                           // (snooze)
    await go(0);
    assert.equal(h.audio.volume, 0.8, 'the volume came back');
    assert.equal(h.Player.stopAtEnd, false, 'no stop at the track end');
    assert.equal(s.state.choice, '30');
    h.audio.volume = 0.5;                                  // a later, unrelated volume change
    await go(0);
    assert.equal(s.state.choice, '30', 'it does not cancel the new timer');
    await go(30 * 60000 + 6100);
    assert.ok(h.calls.includes('pauseNow'));
    assert.equal(h.audio.volume, 0.5, 'the volume the listener set comes back');
  } finally { h.restore(); }
});

test('a looping tune: the fade keeps it looping and fades it out; a stop the start set off leaves the volume whole', async () => {
  const a = await pageAt({ endless: true });
  try {
    a.s.arm('15');
    await a.go(15 * 60000);
    assert.deepEqual(a.h.calls.find((c) => Array.isArray(c)), ['stopAtEnd', true, true]);
    await a.go(3000);
    assert.ok(Math.abs(a.h.audio.volume - 0.4) < 0.02, `it fades: ${a.h.audio.volume}`);
    await a.go(3100);
    assert.ok(a.h.calls.includes('pauseNow'));
    assert.equal(a.h.audio.volume, 0.8);
  } finally { a.h.restore(); }
  // (should the Player stop at once all the same — statechange inside the
  // fade's start — no fade step writes after the restore)
  const b = await pageAt({});
  try {
    b.h.Player.setStopAtEnd = function () {
      b.h.audio.paused = true; this.playing = false;
      this.emit('statechange', { playing: false });
    };
    b.s.arm('15');
    await b.go(15 * 60000 + 1000);
    assert.equal(b.s.state.choice, 'off');
    assert.equal(b.h.audio.volume, 0.8, 'not left at 0');
    assert.ok(!b.h.audio.writes.includes(0), `writes: ${b.h.audio.writes}`);
  } finally { b.h.restore(); }
});

test('a station: its new song during the fade does not end it; a station starting turns "End of this track" off', async () => {
  const a = await pageAt({ station: true });
  try {
    a.s.arm('15');
    await a.go(15 * 60000 + 2000);
    a.h.Player.emit('trackchange', {});                    // (setStationNowPlaying / updateStationArt)
    assert.equal(a.s.state.choice, '15');
    await a.go(4100);
    assert.ok(a.h.calls.includes('stopStation'));
  } finally { a.h.restore(); }
  const b = await pageAt({});
  try {
    b.s.arm('end');
    assert.equal(b.h.Player.stopAtEnd, true);
    b.s.stationStarted();                                  // (the phone's MobileRadio 'change')
    assert.equal(b.s.state.choice, 'off');
    assert.equal(b.h.Player.stopAtEnd, false);
    assert.ok(b.h.toasts.some(([k, m]) => k === 'info' && /station has no track end/.test(m)));
  } finally { b.h.restore(); }
});

test('the track ends during the timed fade: that is the stop — the timer is off, the volume back, one toast', async () => {
  const { h, s, go } = await pageAt({});
  try {
    s.arm('15');
    await go(15 * 60000 + 2000);
    h.Player.stopAtEnd = false;                            // (_cueAfterStop: the fade's flag clears…)
    h.Player.emit('stopatend', {});
    h.Player.emit('stopatendchange', { on: false });
    h.Player.emit('statechange', { playing: false });
    assert.equal(s.state.choice, 'off');
    assert.equal(h.audio.volume, 0.8);
    assert.equal(h.toasts.filter(([k, m]) => k === 'info' && /playback stopped/.test(m)).length, 1);
  } finally { h.restore(); }
});

test('fadeElement: the phone\'s station element is the one faded and given back', async () => {
  const h = fakePage({ station: true });
  const other = { _v: 0.6, get volume() { return this._v; }, set volume(v) { this._v = v; }, addEventListener() {}, removeEventListener() {} };
  h.opts.fadeElement = () => other;
  const realNow = Date.now, realST = globalThis.setTimeout;
  let now = 9_000_000;
  Date.now = () => now;
  globalThis.setTimeout = (fn, ms) => ({ fn, ms });
  try {
    const { s } = await attach(h);
    s.arm('15');
    now += 15 * 60000; s.tick();
    now += 3000; s.tick();
    assert.ok(Math.abs(other.volume - 0.3) < 0.02, `the station element fades: ${other.volume}`);
    assert.equal(h.audio.volume, 0.8, 'the Player\'s element untouched');
    now += 3100; s.tick();
    assert.equal(other.volume, 0.6);
    assert.ok(h.calls.includes('stopStation'));
  } finally { Date.now = realNow; globalThis.setTimeout = realST; }
});

// ── the server restarting (the desktop's restart overlay, restart.js) ─────────
// ``rs``: what restart.js answers — busy (its overlay runs), held (it faded
// playback out and parked it: the volume is its own).
async function restartPage() {
  const rs = { busy: false, held: false };
  const h = fakePage({});
  h.opts.restartBusy = () => rs.busy;
  h.opts.volumeHeld = () => rs.held;
  const realNow = Date.now, realST = globalThis.setTimeout;
  let now = 7_000_000;
  Date.now = () => now;
  globalThis.setTimeout = (fn, ms) => ({ fn, ms, unref() {} });
  const { s } = await attach(h);
  const go = async (ms) => { now += ms; s._timer.tick(); await new Promise((r) => realST(r, 0)); };
  h.restore = () => { Date.now = realNow; globalThis.setTimeout = realST; };
  return { h, s, go, rs };
}

test('restart overlay: its own volume writes during the fade are not the listener\'s; the fade still stops playback', async () => {
  const { h, s, go, rs } = await restartPage();
  try {
    s.arm('15');
    await go(15 * 60000 + 2000);                           // the fade is under way (0.8 → …)
    rs.busy = true; rs.held = true;                        // the restart overlay fades to 0 and parks
    for (const v of [0.4, 0.2, 0]) h.audio.volume = v;
    h.audio.paused = true;
    await go(0);
    assert.equal(s.state.choice, '15', 'not cancelled by the overlay\'s fade');
    await go(2000);
    assert.equal(h.audio.volume, 0, 'no fade step writes over the parked volume');
    await go(2100);                                        // the deadline + 6 s passes during the overlay
    assert.ok(h.calls.includes('pauseNow'), 'it stopped');
    assert.equal(s.state.choice, 'off');
    assert.equal(h.audio.volume, 0.8, 'the listener\'s volume (from before the fade) is back');
  } finally { h.restore(); }
});

test('restart overlay: a fade that starts while the overlay holds the volume reads it when let go', async () => {
  const { h, s, go, rs } = await restartPage();
  try {
    s.arm('15');
    rs.busy = true; rs.held = true;
    h.audio.volume = 0;                                    // (parked by the overlay)
    await go(15 * 60000 + 1000);
    assert.equal(s.state.fading, true);
    assert.equal(h.audio.volume, 0);
    // the server is back before the fade ends: the overlay fades back in
    for (const v of [0.3, 0.6, 0.8]) h.audio.volume = v;
    await go(0);
    rs.held = false; rs.busy = false;
    await go(2000);                                        // half way: 0.8 × (1 − 3/6)
    assert.ok(Math.abs(h.audio.volume - 0.4) < 0.02, `fades from the given-back volume: ${h.audio.volume}`);
    assert.equal(s.state.choice, '15');
    await go(3100);
    assert.ok(h.calls.includes('pauseNow'));
    assert.equal(h.audio.volume, 0.8, 'not left at the parked 0');
  } finally { h.restore(); }
});

test('restart overlay: a "not playing" while it runs (the player waiting for the server) does not end the fade', async () => {
  const { h, s, go, rs } = await restartPage();
  try {
    s.arm('15');
    await go(15 * 60000 + 1000);
    rs.busy = true;                                        // coasting on the buffer: no volume hold
    h.Player.emit('statechange', { playing: false });      // (player.js _waitServerRestart)
    assert.equal(s.state.choice, '15', 'the fade goes on');
    await go(2000);
    assert.ok(h.audio.volume < 0.5, `still fading: ${h.audio.volume}`);
    await go(3100);
    assert.ok(h.calls.includes('pauseNow'), 'and stops at its end');
    assert.equal(h.audio.volume, 0.8);
  } finally { h.restore(); }
});

test('restart overlay: playback stopped while it ran (the queue cleared) — once it is gone the fade ends there', async () => {
  const { h, s, go, rs } = await restartPage();
  try {
    s.arm('15');
    await go(15 * 60000 + 1000);
    rs.busy = true;
    h.audio.paused = true; h.Player.playing = false;       // (stopped during the outage)
    h.Player.emit('statechange', { playing: false });
    await go(500);
    assert.equal(s.state.choice, '15', 'ignored while the overlay runs');
    rs.busy = false;
    await go(100);
    assert.equal(s.state.choice, 'off', 'the stop ends the fade');
    assert.equal(h.audio.volume, 0.8, 'the volume back');
    assert.equal(h.Player.stopAtEnd, false, 'no stop left armed for a later Play');
    assert.ok(!h.calls.includes('pauseNow'));
  } finally { h.restore(); }
});

// ── "End of this track" on a tune playing endlessly (player.js, D32) ─────────
// Past the tune's own length it used to stop at once (_cueAfterStop), and with
// no known length too.  Now: before its length → its usual stream (ends
// there); past it → the end of the pass it is in, len·⌈at/len⌉; length
// unknown → endless off, it ends where the render ends.  Never at once.
import { readFileSync as _rf } from 'node:fs';
import { fileURLToPath as _fu } from 'node:url';
import { dirname as _dn, resolve as _rs } from 'node:path';
const _PLAYER = _rf(process.env.SB_PLAYER_JS || _rs(_dn(_fu(import.meta.url)), '../../soniqboom/frontend/js/player.js'), 'utf8');
function _region(src, name) {
  const m = src.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  assert.ok(m, `${name} region not found`);
  return m[1];
}
const { _endlessStopPlan } = new Function(`${_region(_PLAYER, 'stop-at-end')}\nreturn { _endlessStopPlan };`)();

test('End of this track, endless tune: before its length, back to its own end', () => {
  assert.deepEqual(_endlessStopPlan(10, 180), { mode: 'own' });
  assert.deepEqual(_endlessStopPlan(178.9, 180), { mode: 'own' });
});

test('End of this track, endless tune past its length: the end of the pass it is in', () => {
  assert.deepEqual(_endlessStopPlan(179.5, 180), { mode: 'pass', stopAt: 180 });
  assert.deepEqual(_endlessStopPlan(200, 180), { mode: 'pass', stopAt: 360 });
  assert.deepEqual(_endlessStopPlan(361, 180), { mode: 'pass', stopAt: 540 });
  assert.deepEqual(_endlessStopPlan(360, 180), { mode: 'pass', stopAt: 360 });   // (a pass's end: there)
});

test('End of this track, endless tune of unknown length: the render\'s end, not at once', () => {
  assert.deepEqual(_endlessStopPlan(500, 0), { mode: 'render' });
  assert.deepEqual(_endlessStopPlan(500, NaN), { mode: 'render' });
  assert.deepEqual(_endlessStopPlan(-3, 180), { mode: 'own' });
});

test('wiring: setStopAtEnd never stops an endless tune at once; the pass end is checked on timeupdate', () => {
  const i = _PLAYER.indexOf('  function setStopAtEnd(on, { keepLooping = false } = {}) {');
  assert.ok(i > 0);
  const body = _PLAYER.slice(i, _PLAYER.indexOf('\n  }\n', i));
  assert.doesNotMatch(body, /_cueAfterStop\(\)/, 'no stop at once');
  assert.match(body, /const len = Number\(_track && _track\.duration\) \|\| 0;\n\s*const plan = _endlessStopPlan\(at, len\);/);
  assert.match(body, /if \(plan\.mode === 'pass'\) _passStop = \{ seq: _playSeq, sec: plan\.stopAt, len \};\n\s*else _setEndless\(false, at\);/);
  assert.match(body, /_passStop = null;/, 'a disarm (or re-arm) drops the pass stop');
  assert.match(_PLAYER, /function _onTimeUpdate\(\) \{[\s\S]{0,400}if \(_passStop\) _checkPassStop\(current\);/);
  const c = _PLAYER.slice(_PLAYER.indexOf('  function _checkPassStop(current) {'));
  assert.match(c.slice(0, 900), /if \(p\.seq !== _playSeq \|\| !_stopAtEnd \|\| !_endlessOn\) \{ _passStop = null; return; \}/);
  assert.match(c.slice(0, 900), /_endlessOn = false;\n\s*_cueAfterStop\(\);/);
});
