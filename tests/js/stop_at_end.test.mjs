// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// "Stop after this track" (the sleep timer's "End of this track") in
// soniqboom/frontend/js/player.js: armed, the playing track plays to its end
// and playback stops there — no crossfade or gapless preload starts, Repeat-One
// doesn't play it again, an endless tune goes back to its own length — and the
// NEXT queue entry is cued, so Play starts it.  The queue side runs in the
// player_queue harness (the real [queue-core] regions); the end-of-track
// helpers outside it are lifted out of player.js by name and run on stubs.
// Run: node --test tests/js/stop_at_end.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { makePlayer, makeServer, SOURCE, rows, tid } from './player_queue_harness.mjs';

const SRC = readFileSync(process.env.SB_PLAYER_JS || resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/player.js'), 'utf8');

// The text of ``function <name>(…) { … }`` (braces counted; the bodies here
// hold no brace inside a string or a comment that isn't balanced).
function fnText(name) {
  const at = SRC.indexOf(`function ${name}(`);
  assert.ok(at >= 0, `${name} not found in player.js`);
  let i = SRC.indexOf('{', SRC.indexOf(')', at));
  let depth = 0;
  for (; i < SRC.length; i++) {
    if (SRC[i] === '{') depth++;
    else if (SRC[i] === '}' && --depth === 0) return SRC.slice(at, i + 1);
  }
  throw new Error(`${name}: unbalanced`);
}
const evs = (p, name) => p.env.events.filter(([n]) => n === name).map(([, d]) => d);

test('the end of a track: advance / repeat / end, and stop while armed (over Repeat-One too)', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 0);
  await p.settle();
  assert.equal(p.endAction(), 'advance');
  p.toggleRepeat(); p.toggleRepeat();                 // none → all → one
  assert.equal(p.repeatMode, 'one');
  assert.equal(p.endAction(), 'repeat');
  p.armStopAtEnd(true);
  assert.equal(p.endAction(), 'stop', 'armed: stop, not Repeat-One');
  p.armStopAtEnd(false);
  p.toggleRepeat();                                    // one → none
  p.setQueue(rows(0, 1), 0);
  await p.settle();
  assert.equal(p.endAction(), 'end');
  p.armStopAtEnd(true);
  assert.equal(p.endAction(), 'stop');
});

test('stopped after this track: nothing plays on, the next entry is cued, the flag clears', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 0);
  await p.settle();
  p.setAudioSrc('/api/stream/t00000');                  // (the element holds the track that ended)
  const plays = p.env.plays.length, abandons = p.abandons;
  p.armStopAtEnd(true);
  p.cueAfterStop();
  await p.settle();
  assert.equal(p.env.plays.length, plays, 'a track started after the stop');
  assert.equal(p.stopAtEnd, false);
  assert.equal(p.queueIdx, 1);
  assert.equal(p.cuedTrack && p.cuedTrack.id, tid(1), 'Play starts the next entry');
  assert.equal(p.trackId, null);
  assert.equal(p.currentTrack, null);
  assert.equal(p.audioSrc, '', 'the element let go of the ended track');
  assert.equal(p.abandons, abandons + 1, 'the old start is ended (render-core _abandonStart)');
  assert.deepEqual(evs(p, 'stopatend').length, 1);
  assert.deepEqual(evs(p, 'stopatendchange').at(-1), { on: false });
  assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
  assert.ok(evs(p, 'cue').some((d) => d.track.id === tid(1)));
  assert.equal(p.endAction(), 'advance', 'the next end advances again');
});

test('Repeat-All on the last entry of a plain queue cues its first entry', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 3), 2);
  await p.settle();
  p.toggleRepeat();                                    // → all
  p.setAudioSrc('/api/stream/t00002');
  p.armStopAtEnd(true);
  p.cueAfterStop();
  assert.equal(p.queueIdx, 0);
  assert.equal(p.cuedTrack.id, tid(0));
});

test('nothing after it: the track stays loaded at its end (Play plays it again), the flag clears', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 2), 1);
  await p.settle();
  p.setAudioSrc('/api/stream/t00001');
  p.armStopAtEnd(true);
  p.cueAfterStop();
  await p.settle();
  assert.equal(p.queueIdx, 1);
  assert.equal(p.audioSrc, '/api/stream/t00001');
  assert.equal(p.trackId, tid(1));
  assert.equal(p.cuedTrack, null);
  assert.equal(p.stopAtEnd, false);
  assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
});

test('a pageable window whose next page is still coming: the entry is cued once it arrives', async () => {
  const server = makeServer(500);
  const p = makePlayer({ server });
  let release;
  server.gate = () => new Promise((r) => { release = r; });   // the first page request waits
  p.setQueue(rows(0, 2), 1, { source: { ...SOURCE(500), offset: 0 } });
  p.setAudioSrc('/api/stream/t00001');
  p.armStopAtEnd(true);
  p.cueAfterStop();
  assert.equal(p.cuedTrack, null, 'nothing to cue before the page');
  release();
  await p.settle();
  assert.equal(p.current.id, tid(2));
  assert.equal(p.cuedTrack && p.cuedTrack.id, tid(2));
  assert.equal(p.env.plays.filter((id) => id === tid(2)).length, 0, 'the next track started');
});

test('…but a Play (or another start) before the page arrives is left alone', async () => {
  const server = makeServer(500);
  const p = makePlayer({ server });
  let release;
  server.gate = () => new Promise((r) => { release = r; });
  p.setQueue(rows(0, 2), 1, { source: { ...SOURCE(500), offset: 0 } });
  p.setAudioSrc('/api/stream/t00001');
  p.armStopAtEnd(true);
  p.cueAfterStop();
  p.playTrackDirect({ id: 'x9', title: 'other' });           // the listener started something
  release();
  await p.settle();
  assert.equal(p.trackId, 'x9');
  assert.equal(p.audioSrc, '/api/stream/t00001', 'the new start was parked');
});

// ── the end-of-track helpers outside the queue-core regions ──────────────────
function maybeCrossfade({ armed, repeat = 'none' }) {
  const calls = [];
  const fn = new Function('S', `
    let { _stationMode, _extAudio, _stopAtEnd, repeatMode, _crossfading, _xf, queue, audio } = S;
    const _getCrossfade = () => 3, _peekNext = () => ({ id: 'b' }), _srcPageable = () => false;
    const _startCrossfade = (r) => S.calls.push(['xfade', r]);
    const _autoAdvance = () => S.calls.push(['advance']);
    const _cancelCrossfade = () => S.calls.push(['cancel']);
    ${fnText('_maybeCrossfade')}
    return _maybeCrossfade;`)({ _stationMode: false, _extAudio: false, _stopAtEnd: armed, repeatMode: repeat,
    _crossfading: false, _xf: null, queue: [{ id: 'a' }, { id: 'b' }], audio: { paused: false }, calls });
  fn(100, 98);
  return calls;
}

test('crossfade: armed, no fade starts near the end (unarmed it does)', () => {
  assert.deepEqual(maybeCrossfade({ armed: false }), [['xfade', 2]]);
  assert.deepEqual(maybeCrossfade({ armed: true }), []);
});

function maybeGapless({ armed }) {
  const fetches = [];
  const fn = new Function('S', `
    let { _stationMode, _stopAtEnd, queue, _nextPreload } = S;
    const _gaplessEnabled = () => true, _getCrossfade = () => 0, _peekNext = () => ({ id: 'b' });
    const _dropNextPreload = () => {}, _qualityParams = () => ({});
    const fetch = (u) => { S.fetches.push(u); return new Promise(() => {}); };
    const GAPLESS_WINDOW_S = 20, GAPLESS_MAX_BYTES = 1e9;
    ${fnText('_maybeGaplessPreload')}
    return _maybeGaplessPreload;`)({ _stationMode: false, _stopAtEnd: armed, queue: [{ id: 'a' }, { id: 'b' }],
    _nextPreload: null, fetches });
  fn(100, 90);
  return fetches;
}

test('gapless: armed, the next track is not preloaded (unarmed it is)', () => {
  assert.equal(maybeGapless({ armed: false }).length, 1);
  assert.equal(maybeGapless({ armed: true }).length, 0);
});

function setStopAtEnd(S) {
  S.calls = [];
  const api = new Function('S', `
    let _stopAtEnd = false, _xf = S.xf, _endlessOn = S.endless, _stationMode = false, _extAudio = false;
    let _passStop = null, _playSeq = 7;
    const _track = { duration: S.len };
    ${fnText('_endlessStopPlan')}
    const _armStopAtEnd = (on) => { _stopAtEnd = !!on; };
    const _cancelCrossfade = () => S.calls.push('cancelXf');
    const _dropNextPreload = () => S.calls.push('dropPreload');
    const _currentTime = () => S.at;
    const _setEndless = (on, at) => S.calls.push(['endless', on, at]);
    const _cueAfterStop = () => { _stopAtEnd = false; S.calls.push('stopNow'); };
    const emit = (n, d) => S.calls.push([n, d]);
    ${fnText('setStopAtEnd')}
    return { setStopAtEnd, get armed() { return _stopAtEnd; }, get endless() { return _endlessOn; },
             get passStop() { return _passStop; } };`)(S);
  return api;
}

test('arming drops a fade not yet handed over and the preload; a running crossfade stays', () => {
  const a = { xf: { mode: 'arming' }, endless: false, len: 200, at: 10 };
  const x = setStopAtEnd(a);
  x.setStopAtEnd(true);
  assert.equal(x.armed, true);
  assert.deepEqual(a.calls, ['cancelXf', 'dropPreload', ['stopatendchange', { on: true }]]);
  const b = { xf: { mode: 'crossfade' }, endless: false, len: 200, at: 10 };
  const y = setStopAtEnd(b);
  y.setStopAtEnd(true);
  assert.ok(!b.calls.includes('cancelXf'), 'the next track already started: its fade-in goes on');
  y.setStopAtEnd(true);                                     // (no change: no second event)
  assert.equal(b.calls.filter((c) => Array.isArray(c) && c[0] === 'stopatendchange').length, 1);
});

test('arming an endless tune: back to its own length — past it, the end of its pass; length unknown, the render\'s end (D32)', () => {
  const a = { xf: null, endless: true, len: 200, at: 120 };
  setStopAtEnd(a).setStopAtEnd(true);
  assert.deepEqual(a.calls.find((c) => Array.isArray(c) && c[0] === 'endless'), ['endless', false, 120]);
  // past its length: it keeps looping, armed, to the end of the pass it is in (2 × 200 s)
  const b = { xf: null, endless: true, len: 200, at: 260 };
  const x = setStopAtEnd(b);
  x.setStopAtEnd(true);
  assert.ok(!b.calls.includes('stopNow'), 'never a stop at once');
  assert.equal(x.endless, true);
  assert.equal(x.armed, true);
  assert.deepEqual(x.passStop, { seq: 7, sec: 400, len: 200 });
  // a disarm drops that stop
  x.setStopAtEnd(false);
  assert.equal(x.passStop, null);
  // length unknown (0): endless off where it is — its usual stream ends where the render ends
  const c = { xf: null, endless: true, len: 0, at: 260 };
  const y = setStopAtEnd(c);
  y.setStopAtEnd(true);
  assert.ok(!c.calls.includes('stopNow'));
  assert.deepEqual(c.calls.find((k) => Array.isArray(k) && k[0] === 'endless'), ['endless', false, 260]);
  assert.equal(y.armed, true);
  assert.equal(y.passStop, null);
});

// The pass stop itself (_checkPassStop, on timeupdate): the end of the pass it
// is in, again after a seek into another pass; a new start / disarm drops it.
function passStop(sec, len) {
  const S = { calls: [] };
  return new Function('S', `
    let _stopAtEnd = true, _endlessOn = true, _playSeq = 7;
    let _passStop = { seq: 7, sec: ${sec}, len: ${len} };
    ${fnText('_endlessStopPlan')}
    const _cueAfterStop = () => { _stopAtEnd = false; S.calls.push('stop'); };
    ${fnText('_checkPassStop')}
    return { tick: (t) => _checkPassStop(t), calls: S.calls, newStart: () => { _playSeq++; },
             get endless() { return _endlessOn; }, get pending() { return _passStop && _passStop.sec; } };`)(S);
}
test('pass stop: plays on to the pass end, then stops there (endless off)', () => {
  const p = passStop(400, 200);
  for (const t of [250, 300, 399.5]) p.tick(t);
  assert.deepEqual(p.calls, []);
  p.tick(399.97);
  assert.deepEqual(p.calls, ['stop']);
  assert.equal(p.endless, false);
  assert.equal(p.pending, null);
});
test('pass stop: a seek back into an earlier pass stops at that pass\'s end; on past it, at the later one', () => {
  const p = passStop(600, 200);          // (armed in pass 3)
  p.tick(50);                            // seek back into pass 1
  assert.equal(p.pending, 200);
  assert.deepEqual(p.calls, []);
  p.tick(199.98);
  assert.deepEqual(p.calls, ['stop']);
  const q = passStop(400, 200);
  q.tick(450);                           // seek on into pass 3
  assert.equal(q.pending, 600);
  assert.deepEqual(q.calls, []);
});
test('pass stop: a new start drops it, no stop', () => {
  const p = passStop(400, 200);
  p.newStart();
  p.tick(399.99);
  assert.deepEqual(p.calls, []);
  assert.equal(p.pending, null);
});

test('keepLooping (the sleep timer\'s fade): an endless tune keeps looping, armed, past its length too', () => {
  for (const at of [120, 260]) {
    const a = { xf: null, endless: true, len: 200, at };
    const x = setStopAtEnd(a);
    x.setStopAtEnd(true, { keepLooping: true });
    assert.equal(x.armed, true, `at ${at}`);
    assert.equal(x.endless, true, `at ${at}: still looping`);
    assert.ok(!a.calls.includes('stopNow') && !a.calls.some((c) => Array.isArray(c) && c[0] === 'endless'), `at ${at}: ${JSON.stringify(a.calls)}`);
  }
});

test('Repeat-All + shuffle at the end of a plain queue: a new order is dealt, as the wrap-around does', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 6), 0);
  await p.settle();
  p.toggleShuffle();
  await p.settle();
  p.toggleRepeat();                                    // → all
  const before = p.queue.map((t) => t.id);
  const last = before.length - 1;
  // (on to the last entry of this order, as if it had played through)
  for (let i = 0; i < 20 && p.queueIdx !== last; i++) { p.next(); await p.settle(); }
  assert.equal(p.queueIdx, last, 'on the last entry');
  const before2 = p.queue.map((t) => t.id);
  assert.deepEqual(before2, before, 'the order held while stepping');
  const lastId = p.queue[last].id;
  p.setAudioSrc(`/api/stream/${lastId}`);
  p.armStopAtEnd(true);
  p.cueAfterStop();
  const after = p.queue.map((t) => t.id);
  assert.notDeepEqual(after, before, 'a new order');
  assert.deepEqual([...after].sort(), [...before].sort(), 'the same tracks');
  assert.notEqual(after[0], lastId, 'not the track that just ended first');
  assert.equal(p.queueIdx, 0);
  assert.equal(p.cuedTrack.id, after[0]);
});

test('pauseNow: a start under way is cancelled (as the badge ×), else the fade stops and it pauses', () => {
  const run = (starting) => {
    const S = { calls: [], audio: { paused: false, pause() { this.paused = true; S.calls.push('pause'); } } };
    const pauseNow = new Function('S', `
      const _extAudio = false, audio = S.audio;
      const _isStarting = () => ${starting};
      const _cancelPendingStart = () => S.calls.push('cancelStart');
      const _cancelCrossfade = () => S.calls.push('cancelXf');
      const emit = (n, d) => S.calls.push([n, d]);
      const _holdRestartWait = (on) => S.calls.push(['holdRestartWait', on]);
      ${fnText('pauseNow')}
      return pauseNow;`)(S);
    pauseNow();
    return S.calls;
  };
  assert.deepEqual(run(true), ['cancelStart', ['pausenow', {}]]);
  // (a wait for a restarting server loads the track again but doesn't play it;
  // 'pausenow' tells the restart overlay — restart.js — playback was stopped)
  assert.deepEqual(run(false), ['cancelXf', 'pause', ['holdRestartWait', true],
    ['statechange', { playing: false }], ['pausenow', {}]]);
});

test('wiring: the ended handler asks _endAction after the crossfade check; endless respects the flag', () => {
  const ended = SRC.slice(SRC.indexOf("audio.addEventListener('ended', async () => {"));
  const body = ended.slice(0, ended.indexOf('\n  });\n'));
  const xf = body.indexOf('if (_crossfading) { _crossfading = false; return; }');
  const act = body.indexOf("const act = _endAction();\n    if (act === 'stop') { _cueAfterStop(); return; }");
  const rep = body.indexOf("if (act === 'repeat') {");
  assert.ok(xf > 0 && act > xf && rep > act, 'stop check missing or out of order');
  assert.ok(body.indexOf('_switchToFullSid') < act, 'a SID partial still switches to its full render first');
  assert.match(fnText('_endlessWanted'), /&& !_stopAtEnd/);
  assert.match(SRC, /setStopAtEnd, get stopAtEnd\(\) \{ return _stopAtEnd; \}, pauseNow,/);
});
