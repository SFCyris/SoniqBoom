// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * sidview/sid_regs.js — what the SID piano and register view (sid_view.js)
 * reads from a C64 SID chip's registers.  No DOM, no imports.
 *
 *   psidInfo(bytes)              → { clock, clockHz, chips, addrs, models }  from the PSID / RSID header
 *   engineModel(info, setting, force) → the browser engine's chip-model call for the server's setting
 *   noteFloat(freq, clockHz)     → MIDI note number (float) of a 16-bit frequency register, or -Inf
 *   noteName(midi), centsText(c) → precomputed strings ('C♯4', '+3¢')
 *   HEX2[b], HEX3[n]             → 'A7' for 0…255, '7FF' for 0…2047
 *   WAVE_BITS, ATTACK_TEXT, DECAY_TEXT, SUSTAIN_TEXT, filter helpers
 *   pianoLayout()                → key geometry of the 8-octave keyboard (C0…B7)
 *   createRegTimeline(chips, n)  → the register snapshots a render has delivered
 *   tl.gateOff(k, c, v)          → how long a voice's gate has been off (kept as chunks come in)
 *   regFrameAt(t, ready), nextWant(t, asked, end) → sync with the playing position
 *   slowPlayBlock({…})           → why slow play is off, or ''
 *   mixActive(state)             → a Voices-tab mix plays in place of the render
 *   pitchKept(rate, keep)        → the element's preservesPitch for a slow-play rate
 *   sidPanelWide(track)          → Track Info opens wide (≥ 1200 px windows) for a C64 SID tune
 *
 * Register snapshots come from the browser's SID engine (vu-sid-worker.js's
 * libsidplayfp + reSIDfp build, driven by sid-regs-worker.js): snapshot k is
 * the 32 registers of every chip, as last written, after k / REG_HZ seconds of
 * the tune — the same engine, settings and start as the server's render of
 * the audio, so snapshot k is what the tune had written at that point of the
 * stream.
 */

/** Snapshots per second of tune, and the samples (44.1 kHz) between two. */
export const REG_HZ = 100;
export const REG_SPF = 441;
/** Registers per chip. */
export const REGS = 32;

/** The C64's CPU (and SID) clock, as libsidplayfp derives it (c64.cpp
 *  getCpuFreq: 4 × the colour burst / the VIC-II's divider) — PAL-B
 *  985 248.6 Hz, NTSC-M 1 022 727.3 Hz. */
export const CLOCK_PAL = 4433618.75 * 4 / 18;
export const CLOCK_NTSC = 3579545.455 * 4 / 14;

/** A PSID / RSID file's header, as libsidplayfp (3.x, PSID.cpp) reads it
 *  and plays it with the engine's settings (PAL unless the tune asks for
 *  NTSC alone).
 *  clock: 'PAL' | 'NTSC' — flags bits 2–3 (version 2 and later) = 10 → NTSC;
 *  unknown, PAL and "PAL and NTSC" play on PAL.
 *  chips / addrs: the chips the file plays and their base addresses: $D400,
 *  then a valid second SID address (0x7A, version 3 and later), then a valid
 *  third one (0x7B, version 4 and later, not the second's) — each checked on
 *  its own, as libsidplayfp does (even, $42–$7F or $E0–$FE).
 *  models: each chip's model bits as the header gives them (flags bits 4–5,
 *  6–7, 8–9 of the chips in that order): 0 unknown, 1 6581, 2 8580, 3 both.
 *  null for a file that isn't one. */
export function psidInfo(bytes) {
  const b = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes || 0);
  if (b.length < 0x76) return null;
  const magic = String.fromCharCode(b[0], b[1], b[2], b[3]);
  if (magic !== 'PSID' && magic !== 'RSID') return null;
  const version = (b[4] << 8) | b[5];
  const flags = version >= 2 && b.length >= 0x78 ? ((b[0x76] << 8) | b[0x77]) : 0;
  const ntsc = ((flags >> 2) & 3) === 2;
  const ok = (x) => x % 2 === 0 && ((x >= 0x42 && x <= 0x7F) || (x >= 0xE0 && x <= 0xFE));
  const addrs = [0xD400];
  const models = [(flags >> 4) & 3];
  if (version >= 3 && b.length >= 0x7C) {
    if (ok(b[0x7A])) { addrs.push(0xD000 | (b[0x7A] << 4)); models.push((flags >> 6) & 3); }
    if (version >= 4 && b[0x7B] !== b[0x7A] && ok(b[0x7B])) { addrs.push(0xD000 | (b[0x7B] << 4)); models.push((flags >> 8) & 3); }
  }
  return { clock: ntsc ? 'NTSC' : 'PAL', clockHz: ntsc ? CLOCK_NTSC : CLOCK_PAL, chips: addrs.length, addrs, models };
}

/** The chip models the server's render plays a tune on, and the browser
 *  engine's sid_set_model call that gives the same ones.
 *  ``setting``: the server's SID fidelity chip model ('auto' | '6581' |
 *  '8580'), ``force``: its "over the tune's own choice" switch — sidplayfp's
 *  -mo / -mn [f].  libsidplayfp (player.cpp sidCreate): chip 1 takes its
 *  header model, or the default (6581 unless the setting names one) when the
 *  header names none or both; a further chip takes its own, or chip 1's;
 *  forced, every chip takes the setting's.  The engine's call is 0 (the
 *  tune's models, default 6581), 1 (every chip 6581) or 2 (every chip 8580):
 *  when every chip ends up the same model it forces that one — exact; mixed
 *  models take the tune's, exact unless chip 1 names none with an 8580
 *  default (``exact`` false: the engine plays chip 1 as a 6581).
 *  → { model, models: ['6581' | '8580', …], exact } */
export function engineModel(info, setting, force) {
  const set = String(setting || 'auto').toLowerCase();
  const def = set === '8580' ? 8580 : 6581;
  const named = (m) => (m === 1 ? 6581 : m === 2 ? 8580 : 0);
  const hdr = (info && info.models && info.models.length) ? info.models : [0];
  let eff;
  if (force && (set === '6581' || set === '8580')) eff = hdr.map(() => def);
  else {
    const first = named(hdr[0]) || def;
    eff = hdr.map((m, i) => (i === 0 ? first : (named(m) || first)));
  }
  const models = eff.map(String);
  if (eff.every((m) => m === 6581)) return { model: 1, models, exact: true };
  if (eff.every((m) => m === 8580)) return { model: 2, models, exact: true };
  return { model: 0, models, exact: !!named(hdr[0]) || def === 6581 };
}

/** The pitch a frequency register (0…65535) gives at ``clockHz``:
 *  f = freq × clock / 2^24 Hz, as a MIDI note number (69 = A4 = 440 Hz),
 *  -Infinity for 0. */
export function noteFloat(freq, clockHz) {
  if (!(freq > 0)) return -Infinity;
  return 69 + 12 * Math.log2((freq * clockHz / 16777216) / 440);
}

/** Hz of a frequency register. */
export function freqHz(freq, clockHz) { return freq * clockHz / 16777216; }

const NAMES = ['C', 'C♯', 'D', 'D♯', 'E', 'F', 'F♯', 'G', 'G♯', 'A', 'A♯', 'B'];
const BLACK = [0, 1, 0, 1, 0, 0, 1, 0, 1, 0, 1, 0];
const _noteNames = [];
for (let m = 0; m < 128; m++) _noteNames.push(NAMES[m % 12] + (Math.floor(m / 12) - 1));
/** 'C4' / 'C♯4' (scientific pitch: MIDI 60 = C4), '—' out of 0…127. */
export function noteName(midi) { return midi >= 0 && midi < 128 ? _noteNames[midi] : '—'; }

const _cents = [];
for (let c = -50; c <= 50; c++) _cents.push(c === 0 ? '±0¢' : (c > 0 ? '+' : '−') + Math.abs(c) + '¢');
/** '+3¢' / '−12¢' / '±0¢' for −50…50. */
export function centsText(c) { const i = Math.round(c) + 50; return i >= 0 && i <= 100 ? _cents[i] : ''; }

/** Two hex digits of every byte; three of every 11-bit value (the cutoff). */
export const HEX2 = Array.from({ length: 256 }, (_, i) => i.toString(16).toUpperCase().padStart(2, '0'));
export const HEX3 = Array.from({ length: 2048 }, (_, i) => i.toString(16).toUpperCase().padStart(3, '0'));

/** The control register's bits, high to low (register 4 / 11 / 18 of a voice). */
export const WAVE_BITS = [
  { bit: 0x80, key: 'NOI', name: 'Noise' },
  { bit: 0x40, key: 'PUL', name: 'Pulse' },
  { bit: 0x20, key: 'SAW', name: 'Sawtooth' },
  { bit: 0x10, key: 'TRI', name: 'Triangle' },
  { bit: 0x08, key: 'TST', name: 'Test' },
  { bit: 0x04, key: 'RNG', name: 'Ring modulation' },
  { bit: 0x02, key: 'SYN', name: 'Sync' },
  { bit: 0x01, key: 'GATE', name: 'Gate' },
];

/** Envelope rates of the 6581 / 8580 datasheet: attack (0 → peak) and
 *  decay / release (peak → 0) times, per register nibble. */
export const ATTACK_MS = [2, 8, 16, 24, 38, 56, 68, 80, 100, 250, 500, 800, 1000, 3000, 5000, 8000];
export const DECAY_MS = [6, 24, 48, 72, 114, 168, 204, 240, 300, 750, 1500, 2400, 3000, 9000, 15000, 24000];
const _ms = (ms) => (ms < 1000 ? `${ms} ms` : `${ms / 1000} s`);
export const ATTACK_TEXT = ATTACK_MS.map(_ms);
export const DECAY_TEXT = DECAY_MS.map(_ms);
/** Sustain: the level held while the gate is on, n / 15 of the peak. */
export const SUSTAIN_TEXT = Array.from({ length: 16 }, (_, n) => `${Math.round(n * 100 / 15)} %`);

/** The filter's 11-bit cutoff: register 21 bits 0–2, register 22 bits 3–10. */
export function cutoffOf(lo, hi) { return (lo & 7) | ((hi & 0xFF) << 3); }
/** Register 23: resonance (high nibble), routing (bit 0–2: voice 1–3, bit 3: external input). */
export const ROUTE_BITS = [
  { bit: 0x01, key: 'V1', name: 'Voice 1' },
  { bit: 0x02, key: 'V2', name: 'Voice 2' },
  { bit: 0x04, key: 'V3', name: 'Voice 3' },
  { bit: 0x08, key: 'EXT', name: 'External input' },
];
/** Register 24: mode (bit 4 low pass, 5 band pass, 6 high pass, 7 voice 3 off), volume (low nibble). */
export const MODE_BITS = [
  { bit: 0x10, key: 'LP', name: 'Low pass' },
  { bit: 0x20, key: 'BP', name: 'Band pass' },
  { bit: 0x40, key: 'HP', name: 'High pass' },
  { bit: 0x80, key: '3OFF', name: 'Voice 3 off' },
];

/** The keyboard: 8 octaves, C0 (MIDI 12) … B7 (MIDI 107) — every pitch a SID
 *  voice can play above 16 Hz (a frequency register's highest, $FFFF, is
 *  ~3848 Hz PAL / ~3995 Hz NTSC: B7 −46¢ / +19¢).  Geometry in white-key widths:
 *  keyX = left edge, keyW = width; black keys 0.6 wide, centred on the line
 *  between their white neighbours. */
export const PIANO_FIRST = 12;
export const PIANO_KEYS = 96;
export const PIANO_WHITES = 56;
export function pianoLayout() {
  const keyX = new Float32Array(PIANO_KEYS);
  const keyW = new Float32Array(PIANO_KEYS);
  const black = new Uint8Array(PIANO_KEYS);
  let whites = 0;
  for (let k = 0; k < PIANO_KEYS; k++) {
    const pc = (PIANO_FIRST + k) % 12;
    if (BLACK[pc]) { black[k] = 1; keyX[k] = whites - 0.3; keyW[k] = 0.6; }
    else { keyX[k] = whites; keyW[k] = 1; whites++; }
  }
  return { keyX, keyW, black, whites };
}
/** The key index (0…95) of a MIDI note, or -1 off the keyboard. */
export function keyOfMidi(midi) {
  const k = midi - PIANO_FIRST;
  return k >= 0 && k < PIANO_KEYS ? k : -1;
}

/** Gate-off runs saturate here: "off for at least this long", and "never
 *  on since the tune started". */
export const GATE_NEVER = 0xFFFF;

/** The register snapshots a render has delivered so far, in one buffer
 *  sized for ``frames`` snapshots (the most the render is asked for), grown
 *  by doubling past that (never per frame).  ``add(start, bytes)`` takes a
 *  worker chunk (snapshots ``start…``, 32 × chips bytes each, in order);
 *  ``ready`` = snapshots in; ``ended`` = the engine stopped (the tune's
 *  emulation ended or failed) — the last snapshot stands after it.
 *  ``gateOff(k, c, v)``: how many snapshots voice ``v`` of chip ``c`` has had
 *  its gate off at snapshot ``k`` (0: on; GATE_NEVER: not on since the start,
 *  or off for that long) — counted as the chunks come in, so the view reads
 *  it in one step. */
export function createRegTimeline(chips, frames = REG_HZ * 60) {
  const per = REGS * chips;
  const nv = 3 * chips;
  let cap = Math.max(1, frames);
  let buf = new Uint8Array(per * cap);
  let off = new Uint16Array(nv * cap);
  const tl = {
    chips, per, ready: 0, ended: false,
    get buf() { return buf; },
    add(start, bytes) {
      if (start !== tl.ready) return false;                 // (out of order: a stale chunk)
      const n = Math.floor(bytes.length / per);
      if (start + n > cap) {
        let c2 = cap;
        while (c2 < start + n) c2 *= 2;
        const nb = new Uint8Array(per * c2); nb.set(buf.subarray(0, tl.ready * per)); buf = nb;
        const no = new Uint16Array(nv * c2); no.set(off.subarray(0, tl.ready * nv)); off = no;
        cap = c2;
      }
      buf.set(bytes.subarray(0, n * per), start * per);
      for (let k = start; k < start + n; k++) {
        for (let c = 0; c < chips; c++) {
          for (let v = 0; v < 3; v++) {
            const i = k * nv + c * 3 + v;
            if (buf[k * per + c * REGS + 7 * v + 4] & 1) off[i] = 0;
            else off[i] = k === 0 ? GATE_NEVER : Math.min(GATE_NEVER, off[i - nv] + 1);
          }
        }
      }
      tl.ready = start + n;
      return true;
    },
    /** Byte offset of snapshot ``k``'s chip ``c`` in ``buf``. */
    offset(k, c) { return k * per + c * REGS; },
    gateOff(k, c, v) { return off[k * nv + c * 3 + v]; },
  };
  return tl;
}

/** The snapshot for tune time ``t`` seconds: floor(t × REG_HZ); -1 when it
 *  isn't in yet (``ready`` snapshots in).  After the end of a render that
 *  ``ended``, its last snapshot. */
export function regFrameAt(t, ready, ended = false) {
  const k = Math.max(0, Math.floor((Number(t) || 0) * REG_HZ));
  if (k < ready) return k;
  return ended && ready > 0 ? ready - 1 : -1;
}

/** How far the render should be asked to go for tune time ``t``: ``AHEAD_S``
 *  past it, capped at ``end`` snapshots — returned only when that is at least
 *  a second past what was ``asked`` already (else -1: no message). */
export const AHEAD_S = 20;
export function nextWant(t, asked, end) {
  const want = Math.min(end, Math.max(0, Math.floor((Number(t) || 0) * REG_HZ)) + AHEAD_S * REG_HZ);
  return want >= asked + REG_HZ || (want === end && want > asked) ? want : -1;
}

/** Slow play's rates (playbackRate of the reference render). */
export const SLOW_RATES = [1, 0.5, 0.25];

/** A Voices-tab mix plays (or is being started) in place of the render:
 *  voices/mixer.js states 'preparing' and 'on'.  ('error': all voices are
 *  heard from the render again — no mix.) */
export function mixActive(state) { return state === 'on' || state === 'preparing'; }

/** Why slow play can't be used now, or '' when it can: it slows this
 *  browser's own playback of the server's render, so not while casting,
 *  not while the Voices tab's Mute / Solo plays a mix in its place (a mix
 *  is scheduled at normal speed), and not for a tune other than the one
 *  playing. */
export function slowPlayBlock({ playingThis, casting, mixerState }) {
  if (!playingThis) return 'Play this tune to slow it down.';
  if (casting) return 'Slow play is for playback in this browser — not while casting.';
  if (mixActive(mixerState)) return 'Slow play is off while voices are muted (Voices tab).';
  return '';
}

/** The element's preservesPitch for slow play at ``rate``: at 1× always the
 *  browser's default (true — normal playback is never touched); slowed, off
 *  (the accurate mode: tempo and pitch go down together) unless "Keep pitch"
 *  is on (the browser time-stretches the render). */
export function pitchKept(rate, keep) { return rate === 1 ? true : !!keep; }

/** Where "Keep pitch" is remembered (per browser).  It is offered at ½× and
 *  ¼× alike: measured (2026-11-30, Playwright Chromium / WebKit / Firefox)
 *  the browser's time-stretch keeps an A4 tone at 440 Hz at both rates, at
 *  the rate's pace, with no dropouts once the rate has settled. */
export const KEEP_PITCH_KEY = 'sb_sid_keep_pitch';

/** Track Info opens wide — for every tab, so changing tabs moves nothing —
 *  when it shows a C64 SID tune (it has the Piano tab); the width itself is
 *  css/sidview.css's, for windows of 1200 px and wider. */
export function sidPanelWide(track) {
  if (!track || track.station) return false;
  const f = String(track.format || '').split('/')[0].trim().toUpperCase();
  return f === 'SID' || f === 'PSID' || f === 'RSID';
}

/** The render's length for the view's timeline, in seconds: the server's
 *  (render-status ``target_seconds``) first, else the player's idea of the
 *  tune's length, else the track's duration, else ``fallback``. */
export function timelineSeconds(status, tuneLen, duration, fallback = 600) {
  const n = (x) => (Number(x) > 0 ? Number(x) : 0);
  return n(status && status.target_seconds) || n(tuneLen) || n(duration) || fallback;
}
