// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The phone's VOICES sheet model (js/mobile/voices_sheet.js
// [m-voices-model]): Mute / Solo keys → the voices heard, through
// voices/mixer.js audibleMask (Number masks up to 32 voices, BigInt beyond),
// the key's lamp (engaged) and the status words.
// Run: node --test tests/js/m_voices_sheet.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { audibleMask, allMask, noVoices, voiceBit, hasVoice } from '../../soniqboom/frontend/js/voices/mixer.js';

const SRC = readFileSync(new URL('../../soniqboom/frontend/js/mobile/voices_sheet.js', import.meta.url), 'utf8');
const region = SRC.match(/\/\/ \[m-voices-model:begin\][^\n]*\n([\s\S]*?)\/\/ \[m-voices-model:end\]/)[1];
const M = new Function('audibleMask', 'allMask', 'noVoices', 'voiceBit', 'hasVoice',
  `${region.replace(/export /g, '')}\nreturn { toggleVoice, sheetModel, statusText, noVoicesText };`)(
  audibleMask, allMask, noVoices, voiceBit, hasVoice);

test('Solo on voice 1 of a SID (3 voices): only voice 1 heard — the mask the mixer gets is 1', () => {
  const st = M.toggleVoice(3, null, 'solo', 0);
  assert.deepEqual(st, { muted: 0, soloed: 1 });
  const m = M.sheetModel(3, st.muted, st.soloed);
  assert.equal(m.heard, 1);
  assert.equal(m.engaged, true);
  assert.deepEqual(m.rows.map((r) => r.heard), [true, false, false]);
  assert.deepEqual(m.rows.map((r) => r.soloed), [true, false, false]);
});

test('Mute voice 2 of 4: heard 1, 3, 4 (mask 0b1101); muting it again: all heard, not engaged', () => {
  let st = M.toggleVoice(4, null, 'mute', 1);
  let m = M.sheetModel(4, st.muted, st.soloed);
  assert.equal(m.heard, 0b1101);
  assert.equal(m.engaged, true);
  st = M.toggleVoice(4, st, 'mute', 1);
  m = M.sheetModel(4, st.muted, st.soloed);
  assert.equal(m.heard, allMask(4));
  assert.equal(m.engaged, false);
});

test('Solo 1 + Mute 1: nothing heard (still engaged); All voices: back to every voice', () => {
  let st = M.toggleVoice(3, null, 'solo', 0);
  st = M.toggleVoice(3, st, 'mute', 0);
  assert.equal(M.sheetModel(3, st.muted, st.soloed).heard, 0);
  assert.equal(M.sheetModel(3, st.muted, st.soloed).engaged, true);
  st = M.toggleVoice(3, st, 'all');
  assert.deepEqual(st, { muted: 0, soloed: 0 });
  assert.equal(M.sheetModel(3, 0, 0).engaged, false);
});

test('a tracker module of 64 channels: BigInt masks, solo channel 40', () => {
  const st = M.toggleVoice(64, null, 'solo', 40);
  assert.equal(typeof st.soloed, 'bigint');
  const m = M.sheetModel(64, st.muted, st.soloed);
  assert.equal(m.heard, 1n << 40n);
  assert.equal(m.rows.filter((r) => r.heard).length, 1);
  assert.equal(m.rows[40].heard, true);
});

test('a key out of range, or a mask of the wrong kind (another tune\'s), is ignored / reset', () => {
  assert.deepEqual(M.toggleVoice(3, { muted: 0, soloed: 0 }, 'mute', 7), { muted: 0, soloed: 0 });
  // (a 4-voice Number state handed to a 64-channel tune: starts afresh)
  const st = M.toggleVoice(64, { muted: 5, soloed: 0 }, 'mute', 0);
  assert.deepEqual(st, { muted: 1n, soloed: 0n });
});

test('status words', () => {
  assert.equal(M.statusText({ state: 'off', engaged: false, n: 3 }), '3 voices');
  assert.equal(M.statusText({ state: 'off', engaged: false, n: 4, tracker: true }), '4 channels');
  assert.equal(M.statusText({ state: 'preparing', engaged: true, playing: true, n: 3 }), 'Preparing the mix…');
  assert.equal(M.statusText({ state: 'preparing', engaged: true, playing: false, n: 3 }), 'Muted voices play when the tune plays');
  assert.equal(M.statusText({ state: 'on', engaged: true, n: 3 }), 'Playing with voices muted');
  assert.match(M.statusText({ state: 'error', engaged: true, n: 3 }), /could not be played/);
  assert.match(M.noVoicesText({ reason: 'not-playing' }), /Play the tune/);
  assert.match(M.noVoicesText({ reason: 'unsupported' }), /not available on this server/);
  assert.match(M.noVoicesText(null), /could not be read/);
});
