// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

// The voice mixer's read-ahead (voices/warm.js) on its own — as the page has
// it before Track Info (and its Voices tab) ever loads: a SID, libgme or
// AdLib tune that starts playing has its voices read once, after its play
// reached the server; a tune skipped first, or one without voices, none.
// The server answering "not playing" is asked again, a few times.
//
// Run: node --test tests/js/voices_warm.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';

const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

const STUBS = {
  '../player.js': 'export const Player = globalThis.__vwPlayer;',
  '../utils.js': `export const TRACKER_FORMAT_NAMES = new Set(['ProTracker']);
    export const CHIP_FORMAT_NAMES = new Set(['VGZ', 'SPC']);
    export const ADLIB_FORMAT_NAMES = new Set(['AdLib Tracker 2']);
    export const UADE_FORMAT_NAMES = new Set(['AHX']);`,
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/voices/warm.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});

const handlers = {};
globalThis.__vwPlayer = { currentTrack: null, on(evt, fn) { (handlers[evt] ||= []).push(fn); } };
const emit = (evt) => (handlers[evt] || []).forEach((fn) => fn());
const reads = [];
const server = { notPlaying: 0 };
globalThis.fetch = async (url) => {
  reads.push(String(url));
  const np = server.notPlaying > 0 && server.notPlaying--;
  return { ok: true, json: async () => ({ voices: np ? [] : ['a'], reason: np ? 'not-playing' : '' }) };
};
const settle = (ms) => new Promise((r) => setTimeout(r, ms));
const W = HOOKS ? await import('../../soniqboom/frontend/js/voices/warm.js') : null;
const play = (t) => { globalThis.__vwPlayer.currentTrack = t; emit('trackchange'); };

test('a tune with voices that starts playing is read ahead once, after its play reached the server', { skip, timeout: 15000 }, async () => {
  reads.length = 0;
  play({ id: 'sid1', format: 'SID' });
  await settle(300);
  assert.equal(reads.length, 0, 'not at once');
  await settle(1400);
  assert.deepEqual(reads, ['/api/tracks/sid1/voices?warm=1']);
  for (const [id, format] of [['vgz1', 'VGZ'], ['opl1', 'AdLib Tracker 2']]) {
    play({ id, format });
    await settle(1700);
  }
  play({ id: 'sub', format: 'SID', subsong: 3 });
  await settle(1700);
  assert.deepEqual(reads, ['/api/tracks/sid1/voices?warm=1', '/api/tracks/vgz1/voices?warm=1', '/api/tracks/opl1/voices?warm=1',
                           '/api/tracks/sub/voices?subsong=3&warm=1']);
});

test('a tune skipped before the read, one without voices and a radio station are not read', { skip, timeout: 15000 }, async () => {
  reads.length = 0;
  play({ id: 'skipped', format: 'SID' });
  await settle(400);
  for (const t of [{ id: 'mod', format: 'ProTracker', genre: ['Amiga', 'Module'] }, { id: 'flac', format: 'FLAC' },
                   { id: 'radio', format: 'SID', station: true }]) {
    play(t);
    await settle(1700);
  }
  assert.deepEqual(reads, []);
});

test('the guard (the Voices tab reading the voices itself) holds the read back', { skip, timeout: 15000 }, async () => {
  reads.length = 0;
  W.setWarmGuard(() => true);
  play({ id: 'guarded', format: 'SID' });
  await settle(1700);
  W.setWarmGuard(null);
  assert.deepEqual(reads, []);
  await W.warmVoices(globalThis.__vwPlayer.currentTrack);       // (the panel shows it: read now)
  assert.deepEqual(reads, ['/api/tracks/guarded/voices?warm=1']);
  await W.warmVoices(globalThis.__vwPlayer.currentTrack);       // (once per play)
  assert.equal(reads.length, 1);
});

test('a "not playing" answer is asked again, a few times', { skip, timeout: 20000 }, async () => {
  reads.length = 0;
  server.notPlaying = 2;
  play({ id: 'late', format: 'SPC' });
  await settle(1700 + 1600 + 1600 + 300);
  assert.deepEqual(reads, ['/api/tracks/late/voices?warm=1', '/api/tracks/late/voices?warm=1', '/api/tracks/late/voices?warm=1']);
  await settle(1700);
  assert.equal(reads.length, 3, 'then no more');
});

test('LX: trackerOffered — a tracker module the Voices tab mixes (the MIDI file\'s rows); not a SID, a chip tune or a uade module', { skip }, () => {
  assert.equal(W.trackerOffered({ id: 'm1', format: 'ProTracker' }), true);
  assert.equal(W.trackerOffered({ id: 'm2', format: ' ProTracker ' }), true);
  for (const t of [{ id: 's', format: 'SID' }, { id: 'v', format: 'VGZ' }, { id: 'a', format: 'AdLib Tracker 2' },
                   { id: 'u', format: 'ProTracker', genre: ['Amiga', 'Module'] }, { id: 'h', format: 'AHX' },
                   { id: 'r', format: 'ProTracker', station: true }, null]) {
    assert.equal(W.trackerOffered(t), false, JSON.stringify(t));
  }
});
