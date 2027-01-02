// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX5 E3 / E5 — player.js, run for real against stubs:
//   * the OS media controls (lock screen, headset, media keys): Play and Pause
//     are not toggles; Pause while a track is still starting stops that start;
//     "seekto" seeks; the position state carries a length the player trusts
//     and a position clamped into it (iOS throws past the end), and none while
//     a growing render's length is unknown, for a station, or between a track
//     change and the new source;
//   * the wake policy (Player.setWakePolicy / refreshWake): none set = the
//     screen is kept on while playing, as before; a policy that says no takes
//     no lock and lets go of one held;
//   * Play / Space (playPause) leave a track that is still starting alone.
// Run: node --test tests/js/media_session.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/player.js'), 'utf8');
const slice = (from, to, what) => {
  const a = SRC.indexOf(from);
  const b = SRC.indexOf(to, a + 1);
  assert.ok(a > 0 && b > a, `${what} not found in player.js`);
  return SRC.slice(a, b);
};

// ── Media Session ────────────────────────────────────────────────────────────
const SESSION = slice('  // ── Media Session: lock screen', "  document.addEventListener('visibilitychange'", 'media session block');

function sessionHarness(state = {}) {
  const calls = [];
  const handlers = {};
  const positions = [];
  const L = {};
  const audio = {
    src: '/api/stream/t1', paused: true, playbackRate: 1, duration: 200,
    addEventListener: (ev, fn) => { (L[ev] ||= []).push(fn); },
  };
  const fire = (ev) => (L[ev] || []).forEach((fn) => fn());
  const navigator = { mediaSession: {
    setActionHandler: (a, fn) => { handlers[a] = fn; },
    setPositionState: (s) => positions.push(s === undefined ? null : { ...s }),
  } };
  const st = { trackId: 't1', station: false, ext: false, provisional: false, endless: false,
               starting: false, failed: false, dur: 200, cur: 0, ...state };
  const _handlers = { trackchange: [], statechange: [], durationknown: [] };
  const env = {
    navigator, audio, _handlers,
    _isStarting: () => st.starting,
    _cancelPendingStart: () => calls.push('cancel'),
    playPause: () => calls.push('playPause'),
    seek: (pct) => calls.push(['seek', Math.round(pct * 100) / 100]),
    prev: () => calls.push('prev'), next: () => calls.push('next'),
    _duration: () => st.dur,
    _currentTime: () => st.cur,
    _provisionalLength: (d) => d > 3 * 3600,
    _startFailedNow: () => st.failed,
  };
  const names = Object.keys(env);
  // (the module-level lets the block reads)
  const prelude = `let trackId = st.trackId, _stationMode = st.station, _extAudio = st.ext,
                     _provisional = st.provisional, _endlessOn = st.endless;
                   const sync = () => { trackId = st.trackId; _stationMode = st.station; _extAudio = st.ext;
                                        _provisional = st.provisional; _endlessOn = st.endless; };`;
  const api = new Function('st', ...names, `${prelude}\n${SESSION}\nreturn { _setSessionHandlers, _syncPositionState, sync };`)(
    st, ...names.map((k) => env[k]));
  api._setSessionHandlers();
  const set = (o) => { Object.assign(st, o); api.sync(); };
  return { calls, handlers, positions, audio, fire, st, set, api, _handlers };
}

test('Play and Pause are not toggles: each does only what it says', () => {
  const h = sessionHarness();
  h.audio.paused = false;                      // playing
  h.handlers.play();
  assert.deepEqual(h.calls, [], 'play while playing: nothing (it used to pause)');
  h.handlers.pause();
  assert.deepEqual(h.calls, ['playPause']);
  h.calls.length = 0;
  h.audio.paused = true;                       // paused
  h.handlers.pause();
  assert.deepEqual(h.calls, [], 'pause while paused: nothing (it used to start)');
  h.handlers.play();
  assert.deepEqual(h.calls, ['playPause']);
});

test('Pause while a track is still starting stops the start; Play leaves it alone', () => {
  const h = sessionHarness({ starting: true });
  h.audio.paused = true;                       // (the element waits for its data)
  h.handlers.play();
  assert.deepEqual(h.calls, []);
  h.handlers.pause();
  assert.deepEqual(h.calls, ['cancel']);
});

test('seekto seeks to that place of the track; not in a station, the radio, or without a length', () => {
  const h = sessionHarness();
  h.handlers.seekto({ seekTime: 50 });
  assert.deepEqual(h.calls, [['seek', 25]]);
  h.handlers.seekto({ seekTime: 900 });        // past the end → clamped
  assert.deepEqual(h.calls.at(-1), ['seek', 100]);
  h.calls.length = 0;
  h.set({ station: true }); h.handlers.seekto({ seekTime: 10 });
  h.set({ station: false, ext: true }); h.handlers.seekto({ seekTime: 10 });
  h.set({ ext: false, dur: 0 }); h.handlers.seekto({ seekTime: 10 });
  h.set({ dur: 200 }); h.handlers.seekto({ seekTime: NaN });
  assert.deepEqual(h.calls, []);
  assert.equal(typeof h.handlers.nexttrack, 'function');
  assert.equal(typeof h.handlers.previoustrack, 'function');
});

test('the position state: the trusted length, the position clamped into it', () => {
  const h = sessionHarness({ cur: 42 });
  h.fire('loadedmetadata');
  assert.deepEqual(h.positions.at(-1), { duration: 200, playbackRate: 1, position: 42 });
  h.set({ cur: 250 });                         // past the end (a stale element time)
  h.fire('seeked');
  assert.deepEqual(h.positions.at(-1), { duration: 200, playbackRate: 1, position: 200 });
  h.audio.playbackRate = 0;                    // (0 is refused: 1)
  h.fire('ratechange');
  assert.equal(h.positions.at(-1).playbackRate, 1);
});

test('no position state while the length is unknown, for a station, the radio, a failed start', () => {
  for (const o of [{ provisional: true }, { station: true }, { ext: true }, { endless: true },
                   { failed: true }, { trackId: null }, { dur: 0 }, { dur: 6 * 3600 + 1 }]) {
    const h = sessionHarness(o);
    h.fire('loadedmetadata');
    h._handlers.statechange.forEach((fn) => fn({ playing: true }));
    assert.ok(h.positions.length > 0);
    assert.ok(h.positions.every((p) => p === null), `${JSON.stringify(o)}: cleared, never a length`);
  }
});

test('after a track change, none until the new source loads (the element still has the last one)', () => {
  const h = sessionHarness();
  h._handlers.trackchange.forEach((fn) => fn({ id: 't2' }));
  h._handlers.statechange.forEach((fn) => fn({ playing: false }));   // playTrack's own, at once
  assert.deepEqual(h.positions, [null, null]);
  h.fire('loadstart');
  h.fire('loadedmetadata');
  assert.deepEqual(h.positions.at(-1), { duration: 200, playbackRate: 1, position: 0 });
});

test('a browser without setPositionState / an action: nothing breaks', () => {
  const navigator = { mediaSession: { setActionHandler: (a) => { if (a === 'seekto') throw new TypeError('no'); } } };
  const names = ['_isStarting', '_cancelPendingStart', 'playPause', 'seek', 'prev', 'next',
                 '_duration', '_currentTime', '_provisionalLength', '_startFailedNow'];
  const run = new Function('navigator', 'audio', '_handlers', ...names,
    `let trackId = 't', _stationMode = false, _extAudio = false, _provisional = false, _endlessOn = false;
     ${SESSION}; _setSessionHandlers(); _syncPositionState(); return true;`);
  assert.equal(run(navigator, { addEventListener() {}, playbackRate: 1 }, { trackchange: [], statechange: [], durationknown: [] },
    () => false, () => {}, () => {}, () => {}, () => {}, () => {}, () => 100, () => 1, () => false, () => false), true);
});

// ── The wake policy ──────────────────────────────────────────────────────────
const WAKE = slice('  let _wakeLock = null;', '  // ── Media Session: lock screen', 'wake lock block');

function wakeHarness() {
  const log = [];
  const sentinels = [];
  const navigator = { wakeLock: { request: async (kind) => {
    log.push('request:' + kind);
    const s = { released: false, L: {}, release: async () => { s.released = true; log.push('release'); },
                addEventListener: (ev, fn) => { s.L[ev] = fn; } };
    sentinels.push(s);
    return s;
  } } };
  const document = { visibilityState: 'visible', createElement() { throw new Error('no fallback in this test'); }, body: {} };
  const audio = { paused: true };
  const _handlers = { statechange: [] };
  const timers = [];
  const env = { navigator, document, audio, _handlers, console: { info() {}, debug() {} },
                setInterval: (fn) => { timers.push(fn); return timers.length; }, clearInterval() {}, setTimeout: () => 0 };
  const names = Object.keys(env);
  const api = new Function(...names, `${WAKE}\nreturn { setWakePolicy, refreshWake, get held() { return _wakeLock; } };`)(
    ...names.map((k) => env[k]));
  const settle = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r)); };
  const state = async (playing) => { audio.paused = !playing; _handlers.statechange.forEach((fn) => fn({ playing })); await settle(); };
  return { api, log, sentinels, audio, state, settle };
}

test('no policy (the desktop): the screen is kept on while playing, as before', async () => {
  const w = wakeHarness();
  await w.state(true);
  assert.deepEqual(w.log, ['request:screen']);
  assert.ok(w.api.held);
  await w.state(false);
  assert.deepEqual(w.log, ['request:screen', 'release']);
});

test('a policy that says no takes no lock; refreshWake takes it when it says yes, lets go when no', async () => {
  const w = wakeHarness();
  let want = false;
  w.api.setWakePolicy(() => want);
  await w.state(true);
  assert.deepEqual(w.log, [], 'not wanted: no request');
  want = true;
  w.api.refreshWake();
  await w.settle();
  assert.deepEqual(w.log, ['request:screen']);
  want = false;
  w.api.refreshWake();
  await w.settle();
  assert.deepEqual(w.log, ['request:screen', 'release']);
  assert.equal(w.api.held, null);
});

test('two wake requests at once take one lock — a "no" later lets go of it', async () => {
  const w = wakeHarness();
  let want = true;
  w.api.setWakePolicy(() => want);
  w.audio.paused = false;
  w.api.refreshWake();                         // (both before the first request answers)
  w.api.refreshWake();
  await w.settle();
  assert.deepEqual(w.log, ['request:screen'], 'one request in flight at a time');
  want = false;
  w.api.refreshWake();
  await w.settle();
  assert.ok(w.sentinels.every((x) => x.released), 'no lock left held');
});

test('refreshWake while paused takes nothing; a throwing policy counts as "yes" (today\'s behaviour)', async () => {
  const w = wakeHarness();
  w.api.setWakePolicy(() => true);
  w.api.refreshWake();
  await w.settle();
  assert.deepEqual(w.log, []);
  w.api.setWakePolicy(() => { throw new Error('boom'); });
  await w.state(true);
  assert.deepEqual(w.log, ['request:screen']);
});

// ── Play / Space while a track is still starting ─────────────────────────────
const PLAYPAUSE = slice('  async function playPause() {', '  function setVolume(v) {', 'playPause');

function playPauseHarness({ starting, src = '/api/stream/t1', paused = false, startedAgoMs = 300 } = {}) {
  const calls = [];
  const audio = { src, paused, pause: () => { calls.push('pause'); audio.paused = true; },
                  play: () => { calls.push('play'); audio.paused = false; return Promise.resolve(); } };
  const env = { audio, emit: (n, d) => calls.push([n, d]), _cancelCrossfade() {}, console,
                _isStarting: () => starting, _playCurrent: () => calls.push('playCurrent'), playTrack: () => calls.push('playTrack'),
                _startingSince: Date.now() - startedAgoMs, START_STOP_AFTER_MS: 10000,
                _cancelPendingStart: () => calls.push('cancel') };
  const names = Object.keys(env);
  const playPause = new Function(...names,
    `let _extAudio = false, _cancelledStart = false, _track = null, trackId = 't1', queue = [], queueIdx = -1,
         _explicitPick = false, ctx = null;
     ${PLAYPAUSE}; return playPause;`)(...names.map((k) => env[k]));
  return { playPause, calls, audio };
}

test('Play / Space while a track is still starting leave the start alone (no pause)', async () => {
  const h = playPauseHarness({ starting: true, paused: false });   // play() under way: paused is false
  await h.playPause();
  assert.deepEqual(h.calls, [], 'the pending start is not paused');
  assert.equal(h.audio.paused, false);
  // …but a start that hangs is no trap: after 10 s a press stops it
  const g = playPauseHarness({ starting: true, paused: false, startedAgoMs: 12000 });
  await g.playPause();
  assert.deepEqual(g.calls, ['cancel']);
});

test('Play / Space once it plays: pause and resume as before', async () => {
  const h = playPauseHarness({ starting: false, paused: false });
  await h.playPause();
  assert.deepEqual(h.calls, ['pause', ['statechange', { playing: false }]]);
  h.calls.length = 0;
  await h.playPause();
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(h.calls, ['play', ['statechange', { playing: true }]]);
});

test('a resume that fails says so: the key back to ▶ and "startfailed" (not for an interruption)', async () => {
  for (const [name, fails] of [['NotAllowedError', true], ['AbortError', false]]) {
    const h = playPauseHarness({ starting: false, paused: true });
    h.audio.play = () => { const e = new Error('x'); e.name = name; return Promise.reject(e); };
    const warn = console.warn; console.warn = () => {};
    try { await h.playPause(); await new Promise((r) => setImmediate(r)); } finally { console.warn = warn; }
    assert.deepEqual(h.calls.find((c) => c[0] === 'statechange'), ['statechange', { playing: false }]);
    assert.equal(h.calls.some((c) => c[0] === 'startfailed'), fails, name);
  }
});

// The phone's radio takes the media session over from the library player: a
// live station has no place to seek to — the library's "seekto" (which would
// seek the parked track) is taken away, and so is the position on the lock screen.
test('the phone radio takes seekto and the position state away while a station plays', () => {
  const R = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/mobile/radio-player.js'), 'utf8');
  const a = R.indexOf('function _takeOver(station)');
  const b = R.indexOf('\n}\n', a);
  assert.ok(a > 0 && b > a, '_takeOver not found');
  const body = R.slice(a, b);
  assert.match(body, /setActionHandler\('seekto', null\)/);
  assert.match(body, /setPositionState\?\.\(\)/);
});
