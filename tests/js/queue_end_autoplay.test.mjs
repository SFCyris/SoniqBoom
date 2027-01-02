// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The queue's end (UX8 autoplay): player.js ``_queueEndStep`` in the REAL
// [queue-core] regions (player_queue_harness.mjs).  With a provider
// (Player.setQueueEndProvider) the queue goes on with its tracks as ``auto``
// rows after the last track; null / a throw / no answer in time / nothing
// playable → it stops as before.  The 'ended' handler (outside the regions)
// asks it only for 'end' — never for 'stop' (the sleep timer), 'repeat' or
// 'advance' (Repeat-All) — read from the source.
// Run: node --test tests/js/queue_end_autoplay.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { makePlayer, rows, tid } from './player_queue_harness.mjs';

const SRC = readFileSync(process.env.SB_PLAYER_JS || resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/player.js'), 'utf8');
const evs = (p, name) => p.env.events.filter(([n]) => n === name).map(([, d]) => d);
const mix = (from, n) => Array.from({ length: n }, (_, i) => ({ id: tid(from + i), title: 'M' + (from + i) }));

async function atEnd(n = 2) {
  const p = makePlayer();
  p.setQueue(rows(0, n), n - 1);              // on the last track
  await p.settle();
  assert.equal(p.endAction(), 'end');
  return p;
}

test('a provider: the queue goes on with its tracks as auto rows after the last track', async () => {
  const p = await atEnd(2);
  const asked = [];
  p.setQueueEndProvider(async (last, opts) => { asked.push([last && last.id, !!(opts && opts.signal)]); return { tracks: mix(100, 3), label: 'like “T1”' }; });
  const before = p.env.plays.length;
  const ok = await p.queueEndStep(p.current);
  assert.equal(ok, true);
  assert.deepEqual(asked, [[tid(1), true]], 'asked once, with the last track and a signal');
  assert.deepEqual(p.ids(), [tid(0), tid(1), tid(100), tid(101), tid(102)]);
  assert.equal(p.current.id, tid(100), 'the first new track plays');
  assert.equal(p.env.plays.length, before + 1);
  assert.equal(p.autoAhead, 2, 'the rest are the app\'s own picks, lined up next');
  assert.deepEqual(evs(p, 'queueend').at(-1), { track: p.queue[1], continued: true, label: 'like “T1”' });
  // (the Play key said "stopped" once, while it asked — then the new track plays)
  assert.equal(evs(p, 'statechange').filter((d) => d && d.playing === false).length, 1, 'stopped said once, at the end');
});

test('Play on the ended track while it asks wins: nothing is added, no queueend', async () => {
  const p = await atEnd(2);
  let release;
  p.setQueueEndProvider(() => new Promise((r) => { release = r; }));
  const step = p.queueEndStep(p.current);
  await Promise.resolve();
  p.setAudioPaused(false);                     // the listener pressed Play: the track again
  release({ tracks: mix(100, 3), label: 'x' });
  assert.equal(await step, false);
  assert.deepEqual(p.ids(), [tid(0), tid(1)], 'queue unchanged');
  assert.equal(evs(p, 'queueend').length, 0, 'no queueend: it plays');
});

test('rows queued while it asks (a refill landed) play on, even with no answer', async () => {
  const p = await atEnd(2);
  p.setQueueEndProvider(async () => { p.addAllToQueue(mix(300, 2), { auto: true }); return null; });
  assert.equal(await p.queueEndStep(p.current), true);
  assert.equal(p.current.id, tid(300));
  assert.equal(evs(p, 'queueend').at(-1).continued, true);
});

for (const [name, provider] of [
  ['null', async () => null],
  ['no tracks', async () => ({ tracks: [] })],
  ['a throw', async () => { throw new Error('boom'); }],
  ['a sync throw', () => { throw new Error('boom'); }],
  ['rows without ids', async () => ({ tracks: [{ title: 'x' }, null] })],
]) {
  test(`provider gives ${name} → it stops as before`, async () => {
    const p = await atEnd(2);
    p.setQueueEndProvider(provider);
    const plays = p.env.plays.length;
    assert.equal(await p.queueEndStep(p.current), false);
    assert.deepEqual(p.ids(), [tid(0), tid(1)], 'queue unchanged');
    assert.equal(p.env.plays.length, plays, 'nothing started');
    assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
    assert.equal(evs(p, 'queueend').at(-1).continued, false);
  });
}

test('no answer in time: the wait ends (4 s timer), the signal aborts, it stops', async () => {
  const p = await atEnd(2);
  let sig = null;
  p.setQueueEndProvider((_last, { signal }) => { sig = signal; return new Promise(() => {}); });
  const step = p.queueEndStep(p.current);
  await p.settle();                            // runs the due timers: the 4 s wait
  assert.equal(await step, false);
  assert.ok(p.env.delays.includes(4000), `waited 4000 ms: ${p.env.delays}`);
  assert.equal(sig.aborted, true);
  assert.deepEqual(p.ids(), [tid(0), tid(1)]);
  assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
});

test('no provider: it stops at once, as before', async () => {
  const p = await atEnd(1);
  assert.equal(await p.queueEndStep(p.current), false);
  assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
  assert.equal(evs(p, 'queueend').at(-1).continued, false);
});

test('a station: the provider is not asked', async () => {
  const p = await atEnd(2);
  let asked = 0;
  p.setQueueEndProvider(async () => { asked++; return { tracks: mix(100, 2) }; });
  p.setStationMode(true);
  assert.equal(await p.queueEndStep(p.current), false);
  assert.equal(asked, 0);
  assert.deepEqual(p.ids(), [tid(0), tid(1)]);
});

test('a start meanwhile (a click while it asks) wins: nothing is added', async () => {
  const p = await atEnd(2);
  let release;
  p.setQueueEndProvider(() => new Promise((r) => { release = r; }));
  const step = p.queueEndStep(p.current);
  await new Promise((r) => setImmediate(r));
  p.setQueue(rows(50, 2), 0);                  // the listener picked something else
  release({ tracks: mix(100, 3) });
  assert.equal(await step, false);
  assert.deepEqual(p.ids(), [tid(50), tid(51)]);
  assert.equal(p.current.id, tid(50));
});

test('none of the new tracks can play: no wrap to the old queue\'s start', async () => {
  const p = await atEnd(2);
  p.setOfflineSkip(true);
  p.setQueueEndProvider(async () => ({ tracks: [{ id: tid(100), title: 'X', offline: 'drive' }] }));
  const plays = p.env.plays.length;
  assert.equal(await p.queueEndStep(p.current), false);
  assert.equal(p.env.plays.length, plays, 'the first track did not play again');
  assert.deepEqual(evs(p, 'statechange').at(-1), { playing: false });
});

test('the sleep timer (stop at end) and Repeat-All never reach the provider', async () => {
  const p = await atEnd(2);
  p.armStopAtEnd(true);
  assert.equal(p.endAction(), 'stop');
  p.armStopAtEnd(false);
  p.toggleRepeat();                            // none → all
  assert.equal(p.endAction(), 'advance');
  p.toggleRepeat(); p.toggleRepeat();          // → one → none
  assert.equal(p.endAction(), 'end');
});

test('the ended handler asks _queueEndStep only in its last branch (\'end\')', () => {
  const at = SRC.indexOf("audio.addEventListener('ended'");
  assert.ok(at > 0);
  const body = SRC.slice(at, SRC.indexOf('\n  });', at));
  const tail = body.slice(body.indexOf('const act = _endAction();'));
  assert.match(tail, /if \(act === 'stop'\) \{ _cueAfterStop\(\); return; \}/);
  assert.match(tail, /else if \(act === 'advance'\) \{[\s\S]*_advance\(true\);[\s\S]*\} else \{[\s\S]*_queueEndStep\(/);
  assert.equal((body.match(/_queueEndStep\(/g) || []).length, 1, 'called once');
  // …and the step lives inside a [queue-core] region (the harness runs it).
  const regions = [...SRC.matchAll(/\/\/ \[queue-core:begin\][^\n]*\n([\s\S]*?)\/\/ \[queue-core:end\]/g)];
  assert.equal(regions.length, 3);
  assert.ok(regions.some((m) => m[1].includes('async function _queueEndStep(')));
});

test('startedByUser: the listener\'s starts yes; the queue moving on by itself and autoplay no', async () => {
  const p = makePlayer();
  p.setQueue(rows(0, 4), 0);
  await p.settle();
  assert.equal(p.startedByUser, true, 'a list the listener started');
  p.autoAdvance();                              // the track played out
  assert.equal(p.current.id, tid(1));
  assert.equal(p.startedByUser, false, 'the queue\'s own advance');
  p.next();                                     // the Next key
  assert.equal(p.current.id, tid(2));
  assert.equal(p.startedByUser, true);
  p.autoAdvance();
  assert.equal(p.startedByUser, false);
  p.playTrackDirect({ id: tid(50) });          // a row the listener clicked
  assert.equal(p.startedByUser, true);
  // autoplay going on at the queue's end
  const q = await atEnd(2);
  q.setQueueEndProvider(async () => ({ tracks: mix(100, 2), label: 'x' }));
  assert.equal(q.startedByUser, true);
  assert.equal(await q.queueEndStep(q.current), true);
  assert.equal(q.current.id, tid(100));
  assert.equal(q.startedByUser, false, 'autoplay brought it in');
  // the 'ended' handler (outside the regions) advances with byQueue too
  assert.match(SRC, /act === 'advance'\) \{[\s\S]{0,400}?_advance\(true\)/);
});

// ── Owner decisions (UX8 QA): a tune played on its own, and the radio's STOP ──
const provide = (p) => { const asked = []; p.setQueueEndProvider(async (last) => { asked.push(last && last.id); return { tracks: mix(100, 3), label: 'x' }; }); return asked; };

test('a one-off play (setQueue opts.oneOff): its end starts no radio', async () => {
  const p = makePlayer();
  p.setQueue([rows(0, 1)[0]], 0, { oneOff: true });
  await p.settle();
  const asked = provide(p);
  assert.equal(p.autoplayHeld, true);
  assert.equal(await p.queueEndStep(p.current), false);
  assert.deepEqual(asked, [], 'the provider is never asked');
  assert.deepEqual(p.ids(), [tid(0)]);
  assert.equal(evs(p, 'queueend').at(-1).continued, false);
});

test('a list play (even of one track) still autoplays at its end', async () => {
  for (const n of [1, 3]) {
    const p = makePlayer();
    p.setQueue(rows(0, n), n - 1);              // (a 1-track album keeps autoplay: no length rule)
    await p.settle();
    const asked = provide(p);
    assert.equal(p.autoplayHeld, false);
    assert.equal(await p.queueEndStep(p.current), true);
    assert.deepEqual(asked, [tid(n - 1)]);
    assert.equal(p.current.id, tid(100));
  }
  // a list play after a one-off clears the mark
  const q = makePlayer();
  q.setQueue(rows(0, 1), 0, { oneOff: true }); await q.settle();
  q.setQueue(rows(10, 2), 1); await q.settle();
  provide(q);
  assert.equal(await q.queueEndStep(q.current), true);
});

test('a one-off the listener then adds to is a queue again: it autoplays', async () => {
  for (const add of ['addToQueue', 'addAllToQueue', 'playNext']) {
    const p = makePlayer();
    p.setQueue(rows(0, 1), 0, { oneOff: true }); await p.settle();
    const extra = rows(20, 1)[0];
    if (add === 'addAllToQueue') p.addAllToQueue([extra]); else p[add](extra);
    assert.equal(p.autoplayHeld, false, add);
    p.autoAdvance(); await p.settle();
    const asked = provide(p);
    assert.equal(await p.queueEndStep(p.current), true, add);
    assert.deepEqual(asked, [tid(20)]);
  }
  // the app's own auto rows (a refill) do not clear it
  const q = makePlayer();
  q.setQueue(rows(0, 1), 0, { oneOff: true }); await q.settle();
  q.addAllToQueue(mix(300, 1), { auto: true });
  assert.equal(q.autoplayHeld, true);
});

test('the radio\'s STOP: no autoplay at the queue\'s end until the listener plays again', async () => {
  const p = await atEnd(2);
  p.holdAutoplay();
  let asked = provide(p);
  assert.equal(await p.queueEndStep(p.current), false, 'STOP then the end: nothing');
  assert.deepEqual(asked, []);
  // STOP, then a play the listener starts → the end autoplays again
  for (const play of [(x) => x.setQueue(rows(0, 2), 1), (x) => x.playTrackDirect(x.queue[1]),
                      (x) => x.pressPlay(), (x) => x.setQueue(x.queue, 1)]) {
    const q = await atEnd(2);
    q.holdAutoplay();
    play(q); await q.settle();
    asked = provide(q);
    assert.equal(q.autoplayHeld, false);
    assert.equal(await q.queueEndStep(q.current), true);
    assert.equal(asked.length, 1);
  }
  // the queue moving on by itself is no listener's play: still held
  const r = makePlayer();
  r.setQueue(rows(0, 3), 0); await r.settle();
  r.holdAutoplay();
  r.autoAdvance(); r.autoAdvance(); await r.settle();
  provide(r);
  assert.equal(await r.queueEndStep(r.current), false);
});

test('STOP wiring: the three Stop controls hold autoplay; Play re-arms it; the saved pref is untouched', () => {
  const read = (f) => readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js/', f), 'utf8');
  assert.match(read('app.js'), /'radio-chip-stop'\)\?\.addEventListener\('click', \(\) => \{\s*Player\.holdAutoplay\?\.\(\);/);
  assert.match(read('radio.js'), /function stop\(\) \{\s*const s = radioSession\(\);\s*if \(s && s\.active\) Player\.holdAutoplay\?\.\(\);/);
  for (const m of read('multiroom/sync.js').matchAll(/Player\.playTrack\([^)]*\)/g)) assert.match(m[0], /\{ follower: true \}/, 'a follower\'s track leaves the hold alone');
  assert.match(read('mobile/views/nowplaying.js'), /Player\.holdAutoplay\?\.\(\);[^\n]*\n\s*RS\.stop\(\);/);
  assert.match(SRC, /async function playPause\(\) \{\s*if \(_extAudio\) return;[^\n]*\n[^\n]*\n\s*if \(!audio\.src \|\| audio\.paused\) _autoplayHeld = false;/);
  assert.doesNotMatch(SRC.slice(SRC.indexOf('function holdAutoplay'), SRC.indexOf('function holdAutoplay') + 200), /setAutoplay|prefs/);
});

test('one-off callers pass { oneOff: true }; list plays do not', () => {
  const read = (f) => readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../../soniqboom/frontend/js/', f), 'utf8');
  const want = { 'first_run.js': 1, 'trackinfo.js': 1, 'home.js': 1, 'library.js': 4, 'search.js': 1,
                 'mobile/views/home.js': 1, 'mobile/views/nowplaying.js': 1 };
  for (const [f, n] of Object.entries(want)) {
    assert.equal((read(f).match(/setQueue\(\[[^;]*?\], 0, \{ oneOff: true \}\)/g) || []).length, n, f);
  }
  // no single-track setQueue literal is left unmarked (radio_session's own seed / entry excepted)
  for (const f of Object.keys(want)) {
    assert.equal((read(f).match(/setQueue\(\[[^\]\n]+\], 0\)/g) || []).length, 0, f);
  }
});

test('a multiroom follower\'s track (opts.follower): not the listener\'s start, the STOP hold stays', async () => {
  const p = await atEnd(2);
  p.holdAutoplay();
  p.playTrackDirect({ id: tid(70) }, { follower: true });
  assert.equal(p.startedByUser, false);
  assert.equal(p.autoplayHeld, true);
  p.playTrackDirect({ id: tid(71) });              // a track this listener clicked
  assert.equal(p.startedByUser, true);
  assert.equal(p.autoplayHeld, false);
});
