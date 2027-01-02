// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The SID piano and register view (Track Info › Piano):
//  * sidview/sid_regs.js — frequency register → note at the PAL / NTSC clock,
//    note names, waveform / routing / mode bits, ADSR texts, the keyboard's
//    geometry, the PSID header read, the register timeline and the sync with
//    the playing position (regFrameAt / nextWant), slow play's gate;
//  * sid-regs-worker.js — the worker itself, in this process, on the real
//    browser SID engine (frontend/js/vendor/sidwasm.{js,wasm}): synthetic
//    PSID tunes (a few 6502 instructions) whose registers are known — the
//    snapshots carry them, at the right time (the play call counter written
//    to a frequency register at 50 Hz PAL / 60 Hz NTSC), for 1, 2 and 3 chips.
// Run: node --test tests/js/sid_view.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FRONT = path.resolve(HERE, '../../soniqboom/frontend');
const R = await import(path.join(FRONT, 'js/sidview/sid_regs.js'));

// ── pitch ──────────────────────────────────────────────────────────────────
test('frequency register → note at the PAL and NTSC clocks', () => {
  // the register for 440 Hz: f = reg × clock / 2^24
  const regFor = (hz, clock) => Math.round(hz * 16777216 / clock);
  assert.equal(regFor(440, R.CLOCK_PAL), 0x1D44);
  assert.equal(regFor(440, R.CLOCK_NTSC), 0x1C32);
  for (const clock of [R.CLOCK_PAL, R.CLOCK_NTSC]) {
    for (const [hz, midi] of [[440, 69], [261.6256, 60], [16.3516, 12], [3951.07, 107], [55, 33]]) {
      const mf = R.noteFloat(regFor(hz, clock), clock);
      assert.equal(Math.round(mf), midi, `${hz} Hz`);
      // a 16-bit register is within a few cents of the pitch above ~30 Hz
      if (hz > 30) assert.ok(Math.abs(mf - midi) < 0.05, `${hz} Hz: ${mf}`);
    }
  }
  // the same register is another note on the other clock: NTSC is ~0.65 semitones higher
  const d = R.noteFloat(0x1D45, R.CLOCK_NTSC) - R.noteFloat(0x1D45, R.CLOCK_PAL);
  assert.ok(Math.abs(d - 12 * Math.log2(R.CLOCK_NTSC / R.CLOCK_PAL)) < 1e-9);
  assert.ok(d > 0.64 && d < 0.66);
  assert.equal(R.noteFloat(0, R.CLOCK_PAL), -Infinity);
  // the highest register stays on the 8-octave keyboard (B7 at most)
  // ($FFFF: 3848.5 Hz PAL = B7 −46¢, 3995 Hz NTSC = B7 +19¢)
  assert.equal(R.keyOfMidi(Math.round(R.noteFloat(0xFFFF, R.CLOCK_PAL))), 107 - 12);
  assert.equal(R.keyOfMidi(Math.round(R.noteFloat(0xFFFF, R.CLOCK_NTSC))), 107 - 12);
  assert.ok(Math.abs((R.noteFloat(0xFFFF, R.CLOCK_PAL) - 107) * 100 + 46) < 1);
  assert.ok(Math.abs(R.freqHz(0x1D45, R.CLOCK_PAL) - 440.03) < 0.01);
  // the clocks are libsidplayfp's (c64.cpp: 4 × colour burst / divider)
  assert.ok(Math.abs(R.CLOCK_PAL - 985248.611) < 0.001);
  assert.ok(Math.abs(R.CLOCK_NTSC - 1022727.273) < 0.001);
});

test('note names, cents, hex', () => {
  assert.equal(R.noteName(60), 'C4');
  assert.equal(R.noteName(69), 'A4');
  assert.equal(R.noteName(61), 'C♯4');
  assert.equal(R.noteName(12), 'C0');
  assert.equal(R.noteName(107), 'B7');
  assert.equal(R.noteName(0), 'C-1');
  assert.equal(R.noteName(-1), '—');
  assert.equal(R.noteName(128), '—');
  assert.equal(R.centsText(0), '±0¢');
  assert.equal(R.centsText(3.4), '+3¢');
  assert.equal(R.centsText(-12.6), '−13¢');
  assert.equal(R.centsText(50), '+50¢');
  assert.equal(R.centsText(-50), '−50¢');
  assert.equal(R.HEX2[0], '00');
  assert.equal(R.HEX2[0xA7], 'A7');
  assert.equal(R.HEX2.length, 256);
});

test('waveform, routing and mode bits; ADSR texts', () => {
  assert.deepEqual(R.WAVE_BITS.map((b) => b.key), ['NOI', 'PUL', 'SAW', 'TRI', 'TST', 'RNG', 'SYN', 'GATE']);
  assert.deepEqual(R.WAVE_BITS.map((b) => b.bit), [0x80, 0x40, 0x20, 0x10, 0x08, 0x04, 0x02, 0x01]);
  const on = (v) => R.WAVE_BITS.filter((b) => v & b.bit).map((b) => b.key);
  assert.deepEqual(on(0x41), ['PUL', 'GATE']);
  assert.deepEqual(on(0x15), ['TRI', 'RNG', 'GATE']);
  assert.deepEqual(R.ROUTE_BITS.map((b) => b.bit), [1, 2, 4, 8]);
  assert.deepEqual(R.MODE_BITS.map((b) => [b.key, b.bit]), [['LP', 0x10], ['BP', 0x20], ['HP', 0x40], ['3OFF', 0x80]]);
  assert.equal(R.cutoffOf(0x07, 0xFF), 2047);
  assert.equal(R.cutoffOf(0xF8, 0x00), 0);          // (only bits 0–2 of the low register count)
  assert.equal(R.cutoffOf(0x05, 0x80), 0x405);
  assert.equal(R.ATTACK_TEXT[0], '2 ms');
  assert.equal(R.ATTACK_TEXT[8], '100 ms');
  assert.equal(R.ATTACK_TEXT[12], '1 s');
  assert.equal(R.ATTACK_TEXT[15], '8 s');
  assert.equal(R.DECAY_TEXT[0], '6 ms');
  assert.equal(R.DECAY_TEXT[9], '750 ms');
  assert.equal(R.DECAY_TEXT[10], '1.5 s');
  assert.equal(R.DECAY_TEXT[15], '24 s');
  assert.equal(R.SUSTAIN_TEXT[0], '0 %');
  assert.equal(R.SUSTAIN_TEXT[15], '100 %');
  assert.equal(R.SUSTAIN_TEXT[8], '53 %');
  for (const a of [R.ATTACK_TEXT, R.DECAY_TEXT, R.SUSTAIN_TEXT]) assert.equal(a.length, 16);
});

test('the keyboard: 96 keys C0…B7, 56 white, black keys between their neighbours', () => {
  const L = R.pianoLayout();
  assert.equal(L.whites, R.PIANO_WHITES);
  assert.equal(L.black.reduce((a, b) => a + b, 0), 40);
  assert.equal(L.keyX[0], 0); assert.equal(L.black[0], 0);           // C0
  assert.equal(L.black[1], 1); assert.ok(Math.abs(L.keyX[1] - 0.7) < 1e-6);   // C♯0 over the C0|D0 line
  assert.equal(L.keyX[2], 1);                                        // D0
  assert.equal(L.keyX[12], 7);                                       // C1
  assert.equal(L.keyX[95], 55); assert.equal(L.keyW[95], 1);         // B7, the last white key
  assert.equal(R.keyOfMidi(11), -1);
  assert.equal(R.keyOfMidi(12), 0);
  assert.equal(R.keyOfMidi(107), 95);
  assert.equal(R.keyOfMidi(108), -1);
  // A4 (MIDI 69) is white key 4·7 + 5 = 33 (C0 is white key 0)
  assert.equal(L.keyX[R.keyOfMidi(69)], 33);
});

// ── a PSID, built here ─────────────────────────────────────────────────────
// init ($1000): writes the song index it is called with (A) to $D41E,
// copies 25 register values per chip from tables to $D400 / $D420 / $D440 and
// zeroes a counter; play ($1030): counter += 1, written to voice 2's
// frequency high byte ($D408).  For one chip the stores to $D420 / $D440
// become loads (on a one-SID C64 those addresses mirror $D400).
const T1 = [0x45, 0x1D, 0x00, 0x08, 0x41, 0x09, 0xF0,   // v1: A4 at PAL, PW $800, pulse+gate, A0 D9, S15 R0
            0x00, 0x00, 0x00, 0x00, 0x21, 0x00, 0xF0,   // v2: freq set by play, saw+gate
            0x00, 0x00, 0x00, 0x00, 0x10, 0x58, 0xA9,   // v3: freq 0, triangle, gate off
            0x07, 0xFF, 0xF1, 0x1F];                    // cutoff $7FF, res 15 + V1, LP + vol 15
const T2 = [0x67, 0x11, 0x00, 0x04, 0x11, 0x00, 0x80,   // chip 2 v1: C4 at PAL, triangle+gate
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x00, 0x10, 0x22, 0x2A];
const T3 = [0xDA, 0x2B, 0x00, 0x00, 0x81, 0x00, 0x00,   // chip 3 v1: E5 at PAL, noise+gate
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x03, 0x20, 0x44, 0x4F];
export function buildPsid({ chips = 1, ntsc = false, songs = 1, start = 1, models = 0x10 } = {}) {
  const code = new Uint8Array(0xA2);
  const put = (at, bytes) => code.set(bytes, at - 0x1000);
  put(0x1000, [0x8D, 0x1E, 0xD4,            // STA $D41E (the song index)
               0xA2, 0x00,                  // LDX #0
               0xBD, 0x40, 0x10,            // LDA $1040,X
               0x9D, 0x00, 0xD4,            // STA $D400,X
               0xBD, 0x60, 0x10,            // LDA $1060,X
               chips >= 2 ? 0x9D : 0xBD, 0x20, 0xD4,   // STA / LDA $D420,X
               0xBD, 0x80, 0x10,            // LDA $1080,X
               chips >= 3 ? 0x9D : 0xBD, 0x40, 0xD4,   // STA / LDA $D440,X
               0xE8,                        // INX
               0xE0, 0x19,                  // CPX #25
               0xD0, 0xE9,                  // BNE $1005
               0xA9, 0x00, 0x8D, 0xA0, 0x10, // LDA #0 : STA $10A0
               0x60]);                      // RTS
  put(0x1030, [0xEE, 0xA0, 0x10,            // INC $10A0
               0xAD, 0xA0, 0x10,            // LDA $10A0
               0x8D, 0x08, 0xD4,            // STA $D408
               0x60]);
  put(0x1040, T1); put(0x1060, T2); put(0x1080, T3);
  const h = new Uint8Array(0x7C);
  h.set([0x50, 0x53, 0x49, 0x44]);           // 'PSID'
  const version = chips >= 3 ? 4 : chips === 2 ? 3 : 2;
  const w16 = (o, v) => { h[o] = v >> 8; h[o + 1] = v & 255; };
  w16(0x04, version); w16(0x06, 0x7C);
  w16(0x08, 0); w16(0x0A, 0x1000); w16(0x0C, 0x1030);   // load address 0: the first two data bytes hold it
  w16(0x0E, songs); w16(0x10, start);
  h.set(new TextEncoder().encode('sid view test'), 0x16);
  w16(0x76, ((ntsc ? 2 : 1) << 2) | models);    // clock; chip models (default: chip 1 6581)
  if (chips >= 2) h[0x7A] = 0x42;               // $D420
  if (chips >= 3) h[0x7B] = 0x44;               // $D440
  const out = new Uint8Array(0x7C + 2 + code.length);
  out.set(h); out[0x7C] = 0x00; out[0x7D] = 0x10; out.set(code, 0x7E);  // load address $1000, then the code
  return out;
}

test('the PSID header: clock, chips and their addresses', () => {
  assert.deepEqual(R.psidInfo(buildPsid()), { clock: 'PAL', clockHz: R.CLOCK_PAL, chips: 1, addrs: [0xD400], models: [1] });
  assert.deepEqual(R.psidInfo(buildPsid({ chips: 3, models: (2 << 4) | (0 << 6) | (1 << 8) })).models, [2, 0, 1]);
  assert.equal(R.psidInfo(buildPsid({ ntsc: true })).clock, 'NTSC');
  assert.equal(R.psidInfo(buildPsid({ ntsc: true })).clockHz, R.CLOCK_NTSC);
  assert.deepEqual(R.psidInfo(buildPsid({ chips: 2 })).addrs, [0xD400, 0xD420]);
  assert.deepEqual(R.psidInfo(buildPsid({ chips: 3 })).addrs, [0xD400, 0xD420, 0xD440]);
  // "PAL and NTSC" (11) and unknown (00) play on PAL, as libsidplayfp's default model
  const both = buildPsid(); both[0x77] = (3 << 2); assert.equal(R.psidInfo(both).clock, 'PAL');
  const unk = buildPsid(); unk[0x77] = 0; assert.equal(R.psidInfo(unk).clock, 'PAL');
  // the third address is checked on its own (libsidplayfp PSID.cpp): an
  // invalid second one with a valid third gives two chips, $D400 and the third
  const odd = buildPsid({ chips: 3 }); odd[0x7A] = 0x43;           // (odd: invalid)
  assert.deepEqual(R.psidInfo(odd).addrs, [0xD400, 0xD440]);
  const same = buildPsid({ chips: 3 }); same[0x7B] = 0x42;         // (third = second: one extra)
  assert.deepEqual(R.psidInfo(same).addrs, [0xD400, 0xD420]);
  const mid = buildPsid({ chips: 2 }); mid[0x7A] = 0x80;           // ($D800: invalid)
  assert.deepEqual(R.psidInfo(mid).addrs, [0xD400]);
  const hi = buildPsid({ chips: 2 }); hi[0x7A] = 0xE0;             // ($DE00: valid)
  assert.deepEqual(R.psidInfo(hi).addrs, [0xD400, 0xDE00]);
  const v3 = buildPsid({ chips: 3 }); v3[5] = 3;                   // (version 3: no third chip)
  assert.deepEqual(R.psidInfo(v3).addrs, [0xD400, 0xD420]);
  // a version 1 header has no flags: PAL
  const v1 = buildPsid({ ntsc: true }); v1[5] = 1; assert.equal(R.psidInfo(v1).clock, 'PAL');
  assert.equal(R.psidInfo(new Uint8Array(10)), null);
  assert.equal(R.psidInfo(new TextEncoder().encode('X'.repeat(200))), null);
});

test('engineModel: the browser engine plays the chips the server\'s render plays', () => {
  const info = (...models) => ({ models });
  // no setting: the tune's own (6581 when it names none / both)
  assert.deepEqual(R.engineModel(info(0), 'auto', false), { model: 1, models: ['6581'], exact: true });
  assert.deepEqual(R.engineModel(info(2), 'auto', false), { model: 2, models: ['8580'], exact: true });
  assert.deepEqual(R.engineModel(info(3), 'auto', false), { model: 1, models: ['6581'], exact: true });
  // a default: only where the tune names none
  assert.deepEqual(R.engineModel(info(0), '8580', false), { model: 2, models: ['8580'], exact: true });
  assert.deepEqual(R.engineModel(info(1), '8580', false), { model: 1, models: ['6581'], exact: true });
  // forced: every chip
  assert.deepEqual(R.engineModel(info(1, 1), '8580', true), { model: 2, models: ['8580', '8580'], exact: true });
  assert.deepEqual(R.engineModel(info(2, 0, 2), '6581', true), { model: 1, models: ['6581', '6581', '6581'], exact: true });
  // a further chip naming none takes chip 1's (player.cpp sidCreate)
  assert.deepEqual(R.engineModel(info(2, 0), 'auto', false), { model: 2, models: ['8580', '8580'], exact: true });
  // mixed: the tune's models; exact unless chip 1 names none under an 8580 default
  assert.deepEqual(R.engineModel(info(1, 2), 'auto', false), { model: 0, models: ['6581', '8580'], exact: true });
  assert.deepEqual(R.engineModel(info(0, 1), '8580', false), { model: 0, models: ['8580', '6581'], exact: false });
  assert.deepEqual(R.engineModel(info(0, 2), '6581', false), { model: 0, models: ['6581', '8580'], exact: true });
  // nothing known (no status): the tune's own
  assert.deepEqual(R.engineModel(null, undefined, undefined), { model: 1, models: ['6581'], exact: true });
  assert.equal(R.HEX3[0x7FF], '7FF'); assert.equal(R.HEX3[5], '005'); assert.equal(R.HEX3.length, 2048);
});

test('the timeline counts how long each voice has been released, as chunks come in', () => {
  const tl = R.createRegTimeline(2, 4);                 // (sized for 4: grows past it)
  const chunk = (from, n, gateOn) => {
    const b = new Uint8Array(n * 64);
    for (let i = 0; i < n; i++) b[i * 64 + 32 + 7 * 2 + 4] = gateOn(from + i) ? 0x21 : 0x20;   // chip 2, voice 3
    return b;
  };
  const on = (k) => k >= 2 && k < 4;                    // gate on at snapshots 2–3 only
  tl.add(0, chunk(0, 3, on)); tl.add(3, chunk(3, 7, on));
  // never on since the start: GATE_NEVER (≥ any release time) — not k + 1
  assert.equal(tl.gateOff(0, 1, 2), R.GATE_NEVER);
  assert.equal(tl.gateOff(1, 1, 2), R.GATE_NEVER);
  assert.equal(tl.gateOff(2, 1, 2), 0);
  assert.equal(tl.gateOff(3, 1, 2), 0);
  assert.equal(tl.gateOff(4, 1, 2), 1);
  assert.equal(tl.gateOff(9, 1, 2), 6);
  assert.equal(tl.gateOff(9, 0, 2), R.GATE_NEVER);     // (chip 1's voice 3: never on)
  // the probe: a voice never gated is past the longest release time at once
  const RELEASE_MAX_SNAPS = Math.ceil(R.DECAY_MS[15] * R.REG_HZ / 1000) + 1;
  assert.ok(tl.gateOff(1, 1, 2) >= RELEASE_MAX_SNAPS);
});

// ── the timeline and the sync ──────────────────────────────────────────────
test('the register timeline takes chunks in order and grows', () => {
  const tl = R.createRegTimeline(2);
  assert.equal(tl.per, 64);
  const chunk = (start, n) => { const b = new Uint8Array(n * 64); for (let i = 0; i < n; i++) b[i * 64] = (start + i) & 255; return b; };
  assert.equal(tl.add(0, chunk(0, 50)), true);
  assert.equal(tl.ready, 50);
  assert.equal(tl.add(100, chunk(100, 50)), false);     // (a gap: a stale chunk is refused)
  assert.equal(tl.ready, 50);
  const before = tl.buf.length;
  for (let s = 50; s < 7000; s += 50) assert.equal(tl.add(s, chunk(s, 50)), true);
  assert.equal(tl.ready, 7000);
  assert.ok(tl.buf.length > before);                    // (grew past its first minute)
  for (const k of [0, 49, 50, 6000, 6999]) assert.equal(tl.buf[tl.offset(k, 0)], k & 255);
  assert.equal(tl.offset(3, 1), 3 * 64 + 32);
});

test('regFrameAt: the snapshot for a time, none past what is in, the last after an end', () => {
  assert.equal(R.regFrameAt(0, 10), 0);
  assert.equal(R.regFrameAt(0.0099, 10), 0);
  assert.equal(R.regFrameAt(0.01, 10), 1);
  assert.equal(R.regFrameAt(0.095, 10), 9);
  assert.equal(R.regFrameAt(0.1, 10), -1);             // (not rendered yet)
  assert.equal(R.regFrameAt(-3, 10), 0);
  assert.equal(R.regFrameAt(NaN, 10), 0);
  assert.equal(R.regFrameAt(5, 10, true), 9);          // (the tune's emulation ended: its last state)
  assert.equal(R.regFrameAt(5, 0, true), -1);
  // a seek back: an earlier snapshot, at once
  assert.equal(R.regFrameAt(12.345, 3000), 1234);
  assert.equal(R.regFrameAt(1.5, 3000), 150);
});

test('nextWant: ~20 s past the playhead, a message only per second of progress, capped', () => {
  const end = 300 * R.REG_HZ;
  const w0 = R.nextWant(0, 0, end);
  assert.equal(w0, R.AHEAD_S * R.REG_HZ);
  assert.equal(R.nextWant(0.5, w0, end), -1);           // (half a second on: no message)
  assert.equal(R.nextWant(1.0, w0, end), w0 + R.REG_HZ);
  assert.equal(R.nextWant(120, w0, end), 140 * R.REG_HZ);   // a seek forward asks at once
  assert.equal(R.nextWant(10, 140 * R.REG_HZ, end), -1);    // a seek back asks nothing
  assert.equal(R.nextWant(295, 290 * R.REG_HZ, end), end);  // the end is asked for even under a second on
  assert.equal(R.nextWant(299, end, end), -1);
});

test('slow play is offered for the tune that plays here, not while casting or a voice mix plays', () => {
  assert.equal(R.slowPlayBlock({ playingThis: true, casting: false, mixerState: 'off' }), '');
  assert.equal(R.slowPlayBlock({ playingThis: true, casting: false, mixerState: undefined }), '');
  assert.match(R.slowPlayBlock({ playingThis: false, casting: false, mixerState: 'off' }), /Play this tune/);
  assert.match(R.slowPlayBlock({ playingThis: true, casting: true, mixerState: 'off' }), /casting/);
  for (const st of ['preparing', 'on']) {
    assert.match(R.slowPlayBlock({ playingThis: true, casting: false, mixerState: st }), /muted/);
  }
  // a mix that failed plays nothing: all voices are heard from the render — not blocked
  assert.equal(R.slowPlayBlock({ playingThis: true, casting: false, mixerState: 'error' }), '');
  assert.equal(R.mixActive('error'), false);
  assert.equal(R.mixActive('off'), false);
  assert.equal(R.mixActive('on'), true);
  assert.equal(R.mixActive('preparing'), true);
  assert.deepEqual(R.SLOW_RATES, [1, 0.5, 0.25]);
});

test('Keep pitch: preservesPitch is the browser default at 1×, off when slowed unless kept', () => {
  assert.equal(R.pitchKept(1, false), true);
  assert.equal(R.pitchKept(1, true), true);              // (normal playback never touched)
  assert.equal(R.pitchKept(0.5, false), false);          // (the accurate mode: the default)
  assert.equal(R.pitchKept(0.25, false), false);
  assert.equal(R.pitchKept(0.5, true), true);
  assert.equal(R.pitchKept(0.25, true), true);
  assert.equal(R.KEEP_PITCH_KEY, 'sb_sid_keep_pitch');
});

test('Track Info is wide for a C64 SID tune on every tab, 720 px for the rest (the width rule)', () => {
  assert.equal(R.sidPanelWide({ id: 'a', format: 'SID' }), true);
  assert.equal(R.sidPanelWide({ id: 'a', format: 'PSID' }), true);
  assert.equal(R.sidPanelWide({ id: 'a', format: 'MP3' }), false);
  assert.equal(R.sidPanelWide({ id: 'a', format: 'SID', station: true }), false);
  assert.equal(R.sidPanelWide(null), false);
  const css = fs.readFileSync(path.join(FRONT, 'css/sidview.css'), 'utf8');
  // the width hangs on the track's class inside a ≥ 1200 px media query — never on a tab
  assert.match(css, /@media \(min-width: 1200px\) \{\s*#ti-panel\.ti-sv-sid \{ width: 1060px; \}/);
  assert.doesNotMatch(css, /ti-sv-wide/);
  const view = fs.readFileSync(path.join(FRONT, 'js/sidview/sid_view.js'), 'utf8');
  assert.doesNotMatch(view, /ti-sv-wide/);
  assert.match(view, /panel\.classList\.toggle\('ti-sv-sid', sidPanelWide\(shownTrack\)\)/);
});

test('timelineSeconds: the server render\'s length first', () => {
  assert.equal(R.timelineSeconds({ target_seconds: 245 }, 180, 120), 245);
  assert.equal(R.timelineSeconds({}, 180, 120), 180);
  assert.equal(R.timelineSeconds(null, 0, 120), 120);
  assert.equal(R.timelineSeconds(null, 0, 0), 600);
  assert.equal(R.timelineSeconds({ target_seconds: 0 }, NaN, undefined, 300), 300);
});

// ── version coupling: the workers' cache-busters ───────────────────────────
// The vendor engine's loader (vu-sid-worker.js) is named with one ?v= in three
// places; the Piano tab's worker (sid-regs-worker.js) is named by sid_view.js
// WORKER_URL, whose ?v= must change whenever the file does (a service worker
// keeps /assets/js files by URL).
const SID_REGS_WORKER = { v: '2', sha256: '53a7add9dbe21374' };
test('the three vu-sid-worker.js URLs carry the same ?v=', () => {
  const vs = ['js/app.js', 'js/sid-wasm-player.js', 'js/sid-regs-worker.js'].map((f) => {
    const m = fs.readFileSync(path.join(FRONT, f), 'utf8').match(/vu-sid-worker\.js\?v=(\d+)/g) || [];
    assert.ok(m.length >= 1, f);
    return [...new Set(m)];
  });
  const all = new Set(vs.flat());
  assert.equal(all.size, 1, `vu-sid-worker.js is loaded with different ?v= : ${[...all].join(', ')} — bump all three together`);
});
test('sid-regs-worker.js is pinned to sid_view.js WORKER_URL ?v=', async () => {
  const { createHash } = await import('node:crypto');
  const src = fs.readFileSync(path.join(FRONT, 'js/sid-regs-worker.js'));
  const sha = createHash('sha256').update(src).digest('hex').slice(0, 16);
  const view = fs.readFileSync(path.join(FRONT, 'js/sidview/sid_view.js'), 'utf8');
  const v = (view.match(/sid-regs-worker\.js\?v=(\d+)/) || [])[1];
  assert.equal(v, SID_REGS_WORKER.v, 'sid_view.js WORKER_URL ?v= changed: record it here with the file\'s hash');
  assert.equal(sha, SID_REGS_WORKER.sha256,
    `sid-regs-worker.js changed (sha256 ${sha}): bump WORKER_URL's ?v= in js/sidview/sid_view.js and record the new ?v= and hash in SID_REGS_WORKER here`);
});

// ── the worker, on the real engine ─────────────────────────────────────────
// A classic-worker scope in this process: importScripts runs the scripts in
// this context (as a worker would), the engine's .wasm read from disk.
async function startWorker() {
  const posted = [];
  const ctx = vm.createContext({
    console, setTimeout, clearTimeout, TextDecoder, TextEncoder, URL, WebAssembly,
    performance, process, Buffer, require: createRequire(import.meta.url),
    __dirname: path.join(FRONT, 'js/vendor'), __filename: path.join(FRONT, 'js/vendor/sidwasm.js'),
  });
  ctx.self = ctx;
  ctx.postMessage = (m) => posted.push(m);
  ctx.importScripts = (...urls) => {
    for (const u of urls) {
      const rel = new URL(u, 'http://x').pathname.replace(/^\/assets\//, '');
      let src = fs.readFileSync(path.join(FRONT, rel), 'utf8');
      if (rel.endsWith('vendor/sidwasm.js')) {
        // (the page loads the .wasm by URL; here from the file next to it)
        src += `\n;(function(){ const make = createSidModule; createSidModule = (o) => make(Object.assign({}, o,
          { locateFile: (p) => ${JSON.stringify(path.join(FRONT, 'js/vendor/'))} + p })); })();`;
      }
      vm.runInContext(src, ctx, { filename: rel });
    }
  };
  vm.runInContext(fs.readFileSync(path.join(FRONT, 'js/sid-regs-worker.js'), 'utf8'), ctx,
                  { filename: 'sid-regs-worker.js' });
  const send = (m) => ctx.onmessage({ data: m });
  const until = async (pred, ms = 20000) => {
    const t0 = Date.now();
    for (;;) {
      const m = posted.find(pred);
      if (m) return m;
      if (Date.now() - t0 > ms) throw new Error('worker: no such message');
      await new Promise((r) => setTimeout(r, 5));
    }
  };
  return { ctx, posted, send, until };
}

async function renderRegs(w, gen, bytes, upTo, extra = {}) {
  w.send({ type: 'load', gen, sidBytes: bytes.slice().buffer, subsong: 0, max: 100000, ...extra });
  const loaded = await w.until((m) => m.gen === gen && (m.type === 'loaded' || m.type === 'error'));
  assert.equal(loaded.type, 'loaded', loaded.error);
  w.send({ type: 'want', gen, upTo });
  let tl = null;
  for (;;) {
    tl = tl || R.createRegTimeline(loaded.chips);
    for (const m of w.posted.splice(0)) {
      if (m.gen === gen && m.type === 'regs') assert.equal(tl.add(m.start, new Uint8Array(m.regs)), true);
    }
    if (tl.ready >= upTo) break;
    await new Promise((r) => setTimeout(r, 5));
  }
  return { loaded, tl };
}

const regsAt = (tl, k, c) => tl.buf.subarray(tl.offset(k, c), tl.offset(k, c) + 32);

test('the worker: a PAL tune\'s registers, at the time they are written', { timeout: 60000 }, async () => {
  const w = await startWorker();
  const { loaded, tl } = await renderRegs(w, 1, buildPsid(), 301);
  assert.equal(loaded.chips, 1);
  assert.equal(loaded.songs, 1);
  assert.equal(tl.ready, 301);
  // snapshot 0: before the tune ran — nothing written yet
  assert.ok(regsAt(tl, 0, 0).every((x) => x === 0));
  // the init's registers (after the first 10 ms)
  const r = regsAt(tl, 100, 0);
  assert.deepEqual([...r.subarray(0, 7)], T1.slice(0, 7));
  assert.deepEqual([...r.subarray(21, 25)], T1.slice(21, 25));
  assert.equal(r[4] & 1, 1);                                     // v1 gate on
  assert.equal(r[18] & 1, 0);                                    // v3 gate off
  const f = r[0] | (r[1] << 8);
  assert.equal(R.noteName(Math.round(R.noteFloat(f, R.psidInfo(buildPsid()).clockHz))), 'A4');
  // the play call counter at 50 Hz: ~50 per second of tune, rising with time
  const at = (s) => regsAt(tl, s * 100, 0)[8];
  for (const s of [1, 2, 3]) assert.ok(Math.abs(at(s) - 50 * s) <= 2, `t=${s}s: ${at(s)}`);
  assert.ok(at(1) < at(2) && at(2) < at(3));
});

test('the worker: an NTSC tune plays at 60 Hz; 2SID and 3SID give every chip', { timeout: 90000 }, async () => {
  const w = await startWorker();
  const ntsc = await renderRegs(w, 2, buildPsid({ ntsc: true }), 201);
  const c = (s) => regsAt(ntsc.tl, s * 100, 0)[8];
  for (const s of [1, 2]) assert.ok(Math.abs(c(s) - 60 * s) <= 2, `NTSC t=${s}s: ${c(s)}`);

  const two = await renderRegs(w, 3, buildPsid({ chips: 2 }), 101);
  assert.equal(two.loaded.chips, 2);
  assert.deepEqual([...regsAt(two.tl, 100, 0).subarray(0, 25)].filter((_, i) => i !== 8),
                   T1.filter((_, i) => i !== 8));
  assert.deepEqual([...regsAt(two.tl, 100, 1).subarray(0, 25)], T2);

  const three = await renderRegs(w, 4, buildPsid({ chips: 3 }), 101);
  assert.equal(three.loaded.chips, 3);
  assert.deepEqual([...regsAt(three.tl, 100, 1).subarray(0, 25)], T2);
  assert.deepEqual([...regsAt(three.tl, 100, 2).subarray(0, 25)], T3);
  const clock = R.CLOCK_PAL;
  const note = (rr) => R.noteName(Math.round(R.noteFloat(rr[0] | (rr[1] << 8), clock)));
  assert.equal(note(regsAt(three.tl, 100, 1)), 'C4');
  assert.equal(note(regsAt(three.tl, 100, 2)), 'E5');
});

test('the worker: the wire subsong picks the tune, as the server\'s stream does', { timeout: 60000 }, async () => {
  const w = await startWorker();
  // 3 tunes, start song 2: wire 0 = the start song (tune 2), wire 1 = tune 1
  // (the start song's place), wire 2 = tune 3 — utils.js subsongWireToTune
  const bytes = buildPsid({ songs: 3, start: 2 });
  const songIdx = async (gen, wire) => {
    w.send({ type: 'load', gen, sidBytes: bytes.slice().buffer, subsong: wire, max: 1000 });
    const m = await w.until((x) => x.gen === gen && x.type === 'loaded');
    w.send({ type: 'want', gen, upTo: 20 });
    const chunk = await w.until((x) => x.gen === gen && x.type === 'regs');
    return { tune: m.tune, a: new Uint8Array(chunk.regs)[10 * 32 + 30] };
  };
  assert.deepEqual(await songIdx(1, 0), { tune: 0, a: 1 });
  assert.deepEqual(await songIdx(2, 1), { tune: 1, a: 0 });
  assert.deepEqual(await songIdx(3, 2), { tune: 3, a: 2 });
});

test('the worker: the chip model it is given (the server\'s setting) is the one played', { timeout: 60000 }, async () => {
  // A tune that reads voice 3's oscillator (OSC3, $D41B — pulse + sawtooth,
  // a combined waveform the two chip models make differently) and writes it
  // to $D41D every frame: on a 6581 it reads 0, on an 8580 not — a tune that
  // looks at its chip writes other registers on the other model.
  const code = new Uint8Array(0x60);
  code.set([0xA2, 0x00, 0xBD, 0x40, 0x10, 0x9D, 0x0E, 0xD4, 0xE8, 0xE0, 0x07, 0xD0, 0xF5, 0x60], 0);  // v3 regs from $1040
  code.set([0xAD, 0x1B, 0xD4, 0x8D, 0x1D, 0xD4, 0x60], 0x20);                                    // LDA $D41B : STA $D41D
  code.set([0x00, 0x10, 0x00, 0x08, 0x61, 0x00, 0xF0], 0x40);                                    // freq $1000, PW $800, pulse+saw+gate
  const h = new Uint8Array(0x7C); h.set([0x50, 0x53, 0x49, 0x44]);
  const w16 = (o, v) => { h[o] = v >> 8; h[o + 1] = v & 255; };
  w16(4, 2); w16(6, 0x7C); w16(8, 0); w16(10, 0x1000); w16(12, 0x1020); w16(14, 1); w16(16, 1); w16(0x76, (1 << 2) | (1 << 4));
  const bytes = new Uint8Array(0x7E + code.length); bytes.set(h); bytes[0x7D] = 0x10; bytes.set(code, 0x7E);
  const w = await startWorker();
  const osc = async (gen, model) => {
    const { tl } = await renderRegs(w, gen, bytes, 60, { model });
    return Array.from({ length: 60 }, (_, k) => regsAt(tl, k, 0)[29]);
  };
  const m6581 = await osc(1, 1), m8580 = await osc(2, 2), tune = await osc(3, 0);
  assert.ok(m6581.every((x) => x === 0), `6581: ${m6581}`);
  assert.ok(m8580.filter((x) => x !== 0).length >= 10, `8580: ${m8580}`);
  assert.deepEqual(tune, m6581);                          // (the tune names a 6581)
});

test('the worker: a newer load wins; a stale gen\'s want is ignored; pause stops', { timeout: 60000 }, async () => {
  const w = await startWorker();
  w.send({ type: 'load', gen: 10, sidBytes: buildPsid().buffer, subsong: 0, max: 1000 });
  w.send({ type: 'load', gen: 11, sidBytes: buildPsid({ chips: 2 }).buffer, subsong: 0, max: 1000 });
  const m = await w.until((x) => x.type === 'loaded');
  assert.equal(m.gen, 11);
  assert.equal(m.chips, 2);
  w.send({ type: 'want', gen: 10, upTo: 500 });
  await new Promise((r) => setTimeout(r, 100));
  assert.equal(w.posted.filter((x) => x.type === 'regs').length, 0);
  w.send({ type: 'want', gen: 11, upTo: 1000 });
  w.send({ type: 'pause' });
  await new Promise((r) => setTimeout(r, 200));
  const got = w.posted.filter((x) => x.type === 'regs').reduce((a, x) => a + x.count, 0);
  assert.ok(got <= 50, `paused after one chunk at most: ${got}`);
  // the end: max reached
  w.send({ type: 'want', gen: 11, upTo: 1000 });
  const end = await w.until((x) => x.type === 'end');
  assert.equal(end.ready, 1000);
});

test('the view wires one tab, follows Player.currentTime and gates slow play (source contract)', () => {
  const src = fs.readFileSync(path.join(FRONT, 'js/sidview/sid_view.js'), 'utf8');
  // one draw callback on the shared viz loop, none of its own
  assert.match(src, /registerViz\(\{/);
  assert.doesNotMatch(src, /requestAnimationFrame/);
  // the time it shows is the player's, the worker is asked through nextWant
  assert.match(src, /regFrameAt\(time, tl\.ready, tl\.ended\)/);
  assert.match(src, /nextWant\(time, asked, maxFrames\)/);
  // no layout reads in the draw path
  const paint = src.slice(src.indexOf('function paint('), src.indexOf('// ── follow the playing position'));
  assert.doesNotMatch(paint, /getBoundingClientRect|offset(Width|Height|Top|Left)|clientWidth|getComputedStyle/);
  assert.doesNotMatch(paint, /`/);                       // (no template strings: precomputed text only)
  // slow play: pitch preservation off, re-applied after a reload of the element
  assert.match(src, /setPitchFlag\(a, pitchKept\(rate, keepFor\(\)\)\)/);
  assert.match(src, /addEventListener\('loadedmetadata', reapply\)/);
  assert.match(src, /sidWasmSupported\(\)/);
  const ti = fs.readFileSync(path.join(FRONT, 'js/trackinfo.js'), 'utf8');
  assert.match(ti, /mountSidViewTab\(\{ overlay, tabBtn: tabPiano, pane: pianoPane/);
  const html = fs.readFileSync(path.join(FRONT, 'index.html'), 'utf8');
  assert.match(html, /id="ti-tab-piano"[^>]*hidden/);
  assert.match(html, /id="ti-piano-pane"/);
  assert.match(html, /css\/sidview\.css/);
});
