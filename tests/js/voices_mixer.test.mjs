// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The voice mixer's DOM-free parts (voices/mixer.js) and the per-voice meter's
// voice names (vu/vumr.js).  Run: node --test tests/js/voices_mixer.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '../..');
const read = (p) => readFileSync(resolve(ROOT, p), 'utf8');
const VU = await import('../../soniqboom/frontend/js/vu/vumr.js');
const MX = await import('../../soniqboom/frontend/js/voices/mixer.js');

function vumr(channels, frames, { names = null, flags } = {}) {
  const tail = names ? names.map((n) => [n.length, ...Buffer.from(n, 'utf8')]).flat() : [];
  const buf = new ArrayBuffer(16 + channels + frames * channels + tail.length);
  const u = new Uint8Array(buf);
  u.set([0x56, 0x55, 0x4d, 0x52, 1, channels, flags ?? (names ? 1 : 0), 0]);
  new DataView(buf).setUint32(8, 30, true);
  new DataView(buf).setUint32(12, frames, true);
  for (let i = 0; i < frames * channels; i++) u[16 + channels + i] = (i * 37) % 256;
  u.set(tail, 16 + channels + frames * channels);
  return buf;
}

test('a sidecar with names: parsed, and the levels are as without them', () => {
  const names = ['Square 1', 'Square 2', 'Triangle'];
  const a = VU.parseVUMR(vumr(3, 10, { names }));
  const b = VU.parseVUMR(vumr(3, 10));
  assert.deepEqual(a.names, names);
  assert.equal(b.names, null);
  assert.deepEqual([...a.samples], [...b.samples]);
  assert.equal(a.frames, 10);
});

test('a damaged names block reads as no names, never as a failed sidecar', () => {
  const buf = vumr(2, 4, { names: ['A', 'B'] });
  const cut = buf.slice(0, buf.byteLength - 1);              // last name truncated
  const p = VU.parseVUMR(cut);
  assert.ok(p, 'the levels still parse');
  assert.equal(p.names, null);
  // flag set, no block at all
  assert.equal(VU.parseVUMR(vumr(2, 4, { flags: 1 })).names, null);
});

test('column labels: a short voice name where there is room, else the number', () => {
  const v = { names: ['Square 1', 'Triangle', 'DSP 3', 'FM 2', 'OPL 7 BD', 'Noise'] };
  assert.deepEqual([0, 1, 2, 3, 4, 5].map((i) => VU.vuVoiceLabel(v, i, 'roomy')),
                   ['SQ1', 'TRI', 'DSP3', 'FM2', 'BD', 'NOI']);
  assert.equal(VU.vuVoiceLabel(v, 2, 'compact'), '3');
  assert.equal(VU.vuVoiceLabel({ names: null }, 0, 'roomy'), 'CH:1');
  for (const n of ['Square 1', 'OPL 18', 'Voice 12', 'Pulse Wave 3'])
    assert.ok(VU.shortVoiceName(n).length <= 6, n);
});

test('the server builds the meters on ask for Amiga, libgme and AdLib tracks, not SID or trackers', () => {
  assert.equal(VU.serverPassTrack({ format: 'NSF' }), true);
  assert.equal(VU.serverPassTrack({ format: 'SPC' }), true);
  assert.equal(VU.serverPassTrack({ format: 'VGZ' }), true);
  assert.equal(VU.serverPassTrack({ format: 'AdLib Tracker 2' }), true);
  assert.equal(VU.serverPassTrack({ format: 'SID' }), false);
  assert.equal(VU.serverPassTrack({ format: 'MOD' }), false);
  assert.equal(VU.serverPassTrack({ format: 'MP3' }), false);
});

test('Mute / Solo → the voices heard', () => {
  assert.equal(MX.allMask(5), 0b11111);
  assert.equal(MX.allMask(32), 0xFFFFFFFF);
  assert.equal(MX.audibleMask(5, 0, 0), 0b11111);
  assert.equal(MX.audibleMask(5, 0b00001, 0), 0b11110);            // mute 1
  assert.equal(MX.audibleMask(5, 0, 0b00100), 0b00100);            // solo 3
  assert.equal(MX.audibleMask(5, 0b00100, 0b00110), 0b00010);      // solo 2+3, mute 3
  assert.equal(MX.audibleMask(5, 0b11111, 0), 0);                  // all muted
  assert.equal(MX.audibleMask(3, 0, 0b11000), 0);                  // a solo beyond the voices
});

test('past 32 voices (a tracker module: up to 127 channels) a mask is a BigInt', () => {
  const all = (1n << 64n) - 1n;
  assert.equal(MX.allMask(64), all);
  assert.equal(MX.allMask(33), (1n << 33n) - 1n);
  assert.equal(MX.noVoices(64), 0n);
  assert.equal(MX.noVoices(32), 0);
  assert.equal(MX.voiceBit(64, 40), 1n << 40n);
  assert.equal(MX.voiceBit(8, 3), 8);
  assert.equal(MX.voiceBit(32, 31), 0x80000000);
  assert.equal(MX.audibleMask(64, 0n, 0n), all);
  assert.equal(MX.audibleMask(64, MX.voiceBit(64, 40), 0n), all & ~(1n << 40n));          // mute 41
  assert.equal(MX.audibleMask(64, 0n, MX.voiceBit(64, 63)), 1n << 63n);                  // solo 64
  assert.equal(MX.audibleMask(64, 1n << 63n, (1n << 63n) | 1n), 1n);                     // solo 1+64, mute 64
  assert.equal(MX.audibleMask(64, 0, 0), all);                                           // (a Number 0 too)
  assert.equal(MX.audibleMask(127, 0n, 0n), (1n << 127n) - 1n);
  assert.ok(MX.hasVoice(all, 63) && !MX.hasVoice(all & ~(1n << 63n), 63));
  assert.ok(MX.hasVoice(0x80000000, 31) && MX.hasVoice(-2147483648, 31) && !MX.hasVoice(7, 3));
  assert.equal(MX.maskParam(all & ~1n), '18446744073709551614');
  assert.equal(MX.maskParam(0b110), '6');
  assert.equal(MX.maskParam(-2147483648), '2147483648');
});

test('a 32-channel module: every channel on again is the reference (no signed-mask mismatch)', () => {
  const m = MX.createVoiceMixer({ player: { currentTime: 0, playing: false, on() {} },
                                  fetchImpl: async () => ({ ok: false, status: 500 }) });
  m.attach({ id: 'x32' }, { voices: Array.from({ length: 32 }, (_, i) => `Channel ${i + 1}`), rate: 48000 });
  const all = MX.allMask(32);
  m.setAudible(MX.audibleMask(32, MX.voiceBit(32, 31), 0));        // mute channel 32
  assert.equal(m.audible, all - 0x80000000);
  assert.equal(m.state, 'preparing');
  m.setAudible(MX.audibleMask(32, 0, 0));                           // all on
  assert.equal(m.audible, all);
  assert.equal(m.state, 'off');
  m.setAudible(MX.audibleMask(32, 0, MX.voiceBit(32, 31)));         // solo 32: bit 31 only
  assert.equal(m.audible, 0x80000000);
  m.detach();
});

test('PCM chunks: 32-bit float (X-Voices-Format f32, a tracker mix) → one Float32Array per channel', () => {
  const buf = new ArrayBuffer(24);
  const dv = new DataView(buf);
  [0, 0.5, -1.25, 1.5, 0.125, -0.75].forEach((v, i) => dv.setFloat32(i * 4, v, true));
  const [l, r] = MX.pcmToChannels(buf, 2, 3, 'f32');
  assert.deepEqual([...l], [0, -1.25, 0.125]);
  assert.deepEqual([...r], [0.5, 1.5, -0.75]);                      // (past full scale, as the reference)
});

test('a 64-channel tracker module: the mask goes as a decimal, the f32 mix plays at 48 kHz', async () => {
  const buffers = [];
  const param = () => ({ value: 1, cancelScheduledValues() {}, setValueAtTime(v) { this.value = v; },
                         linearRampToValueAtTime(v) { this.value = v; } });
  const ctx = {
    currentTime: 10,
    createGain() { return { gain: param(), connect() {} }; },
    createBuffer(ch, n, rate) {
      const b = { ch, n, rate, data: [], copyToChannel(d, c) { b.data[c] = [...d.slice(0, 2)]; } };
      buffers.push(b);
      return b;
    },
    createBufferSource() { return { connect() {}, start() {}, stop() {} }; },
  };
  const player = { currentTime: 120, playing: true, audio: { volume: 1, muted: false },
                   voiceOverlay: () => ({ ctx, input: {}, gate: { gain: param() } }), on() {} };
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    const frames = Number(new URL(url, 'http://x').searchParams.get('count'));
    const h = new Map([['X-Voices-Channels', '2'], ['X-Voices-Frames', String(frames)],
                       ['X-Voices-Total', '99999999'], ['X-Voices-Format', 'f32']]);
    const buf = new ArrayBuffer(frames * 8);
    new DataView(buf).setFloat32(0, 1.25, true);                    // (frame 0, left)
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null }, arrayBuffer: async () => buf };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  const names = Array.from({ length: 64 }, (_, i) => `Channel ${i + 1}`);
  m.attach({ id: 'it' }, { voices: names, rate: 48000, scope_rate: 6000, scope: true });
  try {
    assert.equal(m.audible, (1n << 64n) - 1n);
    m.setAudible(MX.audibleMask(64, MX.voiceBit(64, 40), 0n));       // mute channel 41
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(m.state, 'on');
    const q = new URL(urls[0], 'http://x').searchParams;
    assert.equal(q.get('mask'), (((1n << 64n) - 1n) & ~(1n << 40n)).toString());
    assert.equal(Number(q.get('start')), Math.round((120 + MX.LEAD_S) * 48000));
    assert.equal(Number(q.get('count')), Math.round(MX.FIRST_S * 48000));
    assert.equal(buffers[0].rate, 48000);
    assert.equal(buffers[0].data[0][0], 1.25);
    m.setAudible(MX.allMask(64));                                    // all on → the reference
    assert.equal(m.state, 'off');
  } finally { m.detach(); }
});

test('PCM chunks: int16 little-endian interleaved → one Float32Array per channel', () => {
  const buf = new ArrayBuffer(12);
  const dv = new DataView(buf);
  [0, 16384, -32768, 32767, -1, 1].forEach((v, i) => dv.setInt16(i * 2, v, true));
  const [l, r] = MX.pcmToChannels(buf, 2, 3);
  assert.deepEqual([...l], [0, -1, -1 / 32768]);
  assert.deepEqual([...r], [0.5, 32767 / 32768, 1 / 32768]);
  const [m] = MX.pcmToChannels(buf, 1, 6);
  assert.equal(m.length, 6);
});

test('the mixer: a muted voice plays the server render in place of the reference, all on gives it back', async () => {
  // A fake AudioContext / player: enough to see what is scheduled when.
  const started = [];
  const param = (log) => ({ value: 1, cancelScheduledValues() {},
    setValueAtTime(v, t) { this.value = v; },
    linearRampToValueAtTime(v, t) { this.value = v; if (log) log.push([v, t]); } });
  const ctx = {
    currentTime: 10,
    createGain() { return { gain: param(null), connect() {} }; },
    createBuffer(ch, n, rate) { return { ch, n, rate, copyToChannel() {} }; },
    createBufferSource() {
      const s = { connect() {}, start(when, off) { started.push({ when, off, n: s.buffer.n }); }, stop() {} };
      return s;
    },
  };
  const gateCalls = [];
  const gate = { gain: param(gateCalls) };
  const handlers = {};
  const player = {
    currentTime: 3, playing: true, audio: { volume: 0.5, muted: false },
    voiceOverlay: () => ({ ctx, input: {}, gate }),
    on(evt, fn) { (handlers[evt] ||= []).push(fn); },
  };
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    const q = new URL(url, 'http://x').searchParams;
    const frames = Number(q.get('count'));
    const h = new Map([['X-Voices-Channels', '2'], ['X-Voices-Frames', String(frames)],
                       ['X-Voices-Total', '9999999']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null },
             arrayBuffer: async () => new ArrayBuffer(frames * 4) };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  m.attach({ id: 't1', subsong: 2 }, { voices: ['A', 'B', 'C'], rate: 44100, scope_rate: 22050, scope: true });
  try {
  assert.equal(m.state, 'off');
  m.setAudible(0b110);                                 // mute voice 1
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(m.state, 'on');
  const q = new URL(urls[0], 'http://x').searchParams;
  assert.equal(q.get('kind'), 'mix');
  assert.equal(q.get('mask'), '6');
  assert.equal(q.get('subsong'), '2');
  // the first buffer starts where the tune will be when it plays (3 s + the
  // lead), and is a short one (a render that can start at the playhead — a
  // SID mix, sidmix — is heard as soon as it comes)
  assert.ok(MX.LEAD_S > 0 && MX.LEAD_S <= 0.15, `lead ${MX.LEAD_S}`);
  assert.equal(Number(q.get('start')), Math.round((3 + MX.LEAD_S) * 44100));
  assert.equal(Number(q.get('count')), Math.round(MX.FIRST_S * 44100));
  assert.ok(MX.FIRST_S < MX.CHUNK_S);
  assert.equal(started[0].when, 10 + MX.LEAD_S);
  // the reference's own path ramps out from that instant (5 ms, the two crossing over)
  assert.deepEqual(gateCalls.at(-1), [0, 10 + MX.LEAD_S + MX.RAMP_S]);
  // a seek while muted: the reference stays out (silence, never the muted voice)
  const n0 = gateCalls.length, u0 = urls.length;
  player.currentTime = 40;
  (handlers.seeked || []).forEach((f) => f());
  assert.ok(gateCalls.slice(n0).every(([v]) => v === 0), 'the gate opened on a re-anchor');
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(m.state, 'on');
  // the first chunk after the seek starts where the tune will be then; the
  // next one follows it back to back
  const starts = urls.slice(u0).map((u) => Number(new URL(u, 'http://x').searchParams.get('start')));
  assert.equal(starts[0], Math.round((40 + MX.LEAD_S) * 44100));
  if (starts.length > 1) assert.equal(starts[1], starts[0] + Math.round(MX.FIRST_S * 44100));
  if (starts.length > 2) assert.equal(starts[2], starts[1] + MX.CHUNK_S * 44100);
  m.setAudible(0b111);                                 // all on → the reference
  assert.equal(m.state, 'off');
  assert.equal(gateCalls.at(-1)[0], 1);
  } finally { m.detach(); }
});

test('the mixer: another set of voices while a mix plays crosses over to it — no silence between', async () => {
  const gains = [], sources = [];
  const param = (log) => ({ value: 1, cancelScheduledValues() {},
    setValueAtTime(v) { this.value = v; },
    linearRampToValueAtTime(v, t) { this.value = v; log.push([v, t]); } });
  const ctx = {
    currentTime: 10,
    createGain() { const g = { log: [], connect() {}, disconnect() {} }; g.gain = param(g.log); gains.push(g); return g; },
    createBuffer(ch, n, rate) { return { ch, n, rate, copyToChannel() {} }; },
    createBufferSource() {
      const src = { stops: [], connect(g) { src.out = g; }, start(when) { src.when = when; },
                    stop(at) { src.stops.push(at); } };
      sources.push(src);
      return src;
    },
  };
  const gateLog = [];
  const gate = { gain: param(gateLog) };
  const player = { currentTime: 3, playing: true, audio: { volume: 0.5, muted: false },
                   voiceOverlay: () => ({ ctx, input: {}, gate }), on() {} };
  let hold = null;                                     // (an answer held back: the server rendering)
  const fetchImpl = async (url) => {
    const frames = Number(new URL(url, 'http://x').searchParams.get('count'));
    if (hold) await hold;
    const h = new Map([['X-Voices-Channels', '2'], ['X-Voices-Frames', String(frames)], ['X-Voices-Total', '9999999']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null },
             arrayBuffer: async () => new ArrayBuffer(frames * 4) };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  m.attach({ id: 't1' }, { voices: ['A', 'B', 'C'], rate: 44100, scope_rate: 22050, scope: true });
  try {
    m.setAudible(0b110);                               // Mute voice 1: the first mix
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(m.state, 'on');
    const first = sources.filter((x) => x.when !== undefined);
    const firstOut = first[0].out;
    assert.ok(first.length >= 1 && first.every((x) => x.out === firstOut));
    // Solo voice 2, the server's answer not in yet: the first mix plays on
    let release;
    hold = new Promise((r) => { release = r; });
    ctx.currentTime = 11;
    m.setAudible(0b010);
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(m.state, 'on');
    assert.ok(first.every((x) => x.stops.length === 0), 'the first mix stopped before the next came');
    assert.ok(firstOut.log.every(([v]) => v > 0), 'the first mix faded before the next came');
    // the answer: the new mix starts at 11 + the lead; there the two cross over
    hold = null; release();
    await new Promise((r) => setTimeout(r, 30));
    const T = 11 + MX.LEAD_S;
    const next = sources.filter((x) => x.when !== undefined && x.out !== firstOut);
    assert.ok(next.length >= 1 && next[0].when === T, `next starts ${next[0] && next[0].when}`);
    // from the instant it starts, the two cross over (RAMP_S), both sounding
    assert.deepEqual(firstOut.log.at(-1), [0, T + MX.RAMP_S]);
    assert.deepEqual(next[0].out.log.at(-1), [0.5, T + MX.RAMP_S]);
    assert.ok(first.every((x) => x.stops.at(-1) === T + MX.RAMP_S));
    assert.ok(gateLog.every(([v]) => v === 0), 'the reference came back between the mixes');
    // and another set again: a third mix, the second crossing over to it
    const before = sources.length;
    m.setAudible(0b011);
    await new Promise((r) => setTimeout(r, 30));
    assert.ok(sources.length > before);
    assert.ok(next.every((x) => x.stops.length === 1), 'the second mix stopped once, at the third');
  } finally { m.detach(); }
});

test('the mixer: a second key before the next mix came — the mix heard plays on to the third', async () => {
  const sources = [];
  const param = (log) => ({ value: 1, cancelScheduledValues() {}, setValueAtTime(v) { this.value = v; },
    linearRampToValueAtTime(v, t) { this.value = v; log.push([v, t]); } });
  const ctx = {
    currentTime: 10,
    createGain() { const g = { log: [], connect() {}, disconnect() {} }; g.gain = param(g.log); return g; },
    createBuffer(ch, n, rate) { return { ch, n, rate, copyToChannel() {} }; },
    createBufferSource() {
      const src = { stops: [], connect(g) { src.out = g; }, start(when) { src.when = when; }, stop(at) { src.stops.push(at); } };
      sources.push(src); return src;
    },
  };
  const gate = { gain: param([]) };
  let overlayOk = true;
  const player = { currentTime: 3, playing: true, audio: { volume: 0.5, muted: false },
                   voiceOverlay: () => (overlayOk ? { ctx, input: {}, gate } : null), on() {} };
  const holds = [];
  const fetchImpl = async (url) => {
    const frames = Number(new URL(url, 'http://x').searchParams.get('count'));
    if (holds.length) await holds[0].p;
    const h = new Map([['X-Voices-Channels', '2'], ['X-Voices-Frames', String(frames)], ['X-Voices-Total', '9999999']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null }, arrayBuffer: async () => new ArrayBuffer(frames * 4) };
  };
  const hold = () => { let release; const p = new Promise((r) => { release = r; }); holds.push({ p, release }); };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  m.attach({ id: 't1' }, { voices: ['A', 'B', 'C'], rate: 44100, scope_rate: 22050, scope: true });
  try {
    m.setAudible(0b110);                                   // the first mix
    await new Promise((r) => setTimeout(r, 30));
    const first = sources.filter((x) => x.when !== undefined);
    assert.ok(first.length >= 1);
    hold();
    m.setAudible(0b010);                                   // a second key: its mix not in yet …
    await new Promise((r) => setTimeout(r, 10));
    m.setAudible(0b100);                                   // … and a third
    await new Promise((r) => setTimeout(r, 10));
    assert.ok(first.every((x) => x.stops.length === 0), 'the mix heard was cut before the next came');
    assert.ok(first[0].out.log.every(([v]) => v > 0), 'the mix heard faded before the next came');
    holds.shift().release();
    await new Promise((r) => setTimeout(r, 40));
    const later = sources.filter((x) => x.when !== undefined && x.out !== first[0].out);
    assert.ok(later.length >= 1);
    assert.ok(first.every((x) => x.stops.length === 1 && x.stops[0] === later[0].when + MX.RAMP_S),
              JSON.stringify(first.map((x) => x.stops)));
    assert.equal(m.state, 'on');
    // the overlay gone at a crossover (no Web Audio): a held mix never plays on, unstopped
    overlayOk = false;
    m.setAudible(0b001);
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(m.state, 'error');
    assert.ok(later.every((x) => x.stops.length === 1), 'a held mix left playing');
  } finally { overlayOk = true; m.detach(); }
});

test('scopes: a chunk short of what was asked (the render not done) is asked again', async () => {
  const player = { currentTime: 0.2, playing: true, audio: { volume: 1, muted: false }, on() {} };
  const starts = [];
  const fetchImpl = async (url) => {
    const q = new URL(url, 'http://x').searchParams;
    const count = Number(q.get('count'));
    starts.push(Number(q.get('start')));
    // the server's wait ran out with half the chunk rendered (not done, not marked partial)
    const frames = count / 2;
    const h = new Map([['X-Voices-Channels', '2'], ['X-Voices-Frames', String(frames)], ['X-Voices-Done', '0']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null },
             arrayBuffer: async () => new ArrayBuffer(frames * 2 * 2) };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  m.attach({ id: 't1' }, { voices: ['A', 'B'], rate: 44100, scope_rate: 22050, scope: true });
  const out = new Float32Array(64);
  const drawing = setInterval(() => m.scopeWindow(0, 64, out), 50);     // (a scope view draws)
  try {
    m.wantScopes(true);
    await new Promise((r) => setTimeout(r, 1200));
    assert.ok(starts.filter((k) => k === 0).length >= 2, `chunk 0 asked ${starts.filter((k) => k === 0).length}x`);
  } finally { clearInterval(drawing); m.wantScopes(false); m.detach(); }
});

test('scopes: a new tune does not wait out the last tune\'s fetch back-off', async () => {
  const player = { currentTime: 30, playing: true, audio: { volume: 1, muted: false }, on() {} };
  const asked = [];
  let fail = true;
  const fetchImpl = async (url) => {
    asked.push(url);
    if (fail) return { ok: false, status: 500, headers: { get: () => null }, arrayBuffer: async () => new ArrayBuffer(0) };
    const count = Number(new URL(url, 'http://x').searchParams.get('count'));
    const h = new Map([['X-Voices-Channels', '1'], ['X-Voices-Frames', String(count)], ['X-Voices-Done', '1']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null },
             arrayBuffer: async () => new ArrayBuffer(count * 2) };
  };
  const m = MX.createVoiceMixer({ player, fetchImpl });
  const info = { voices: ['A'], rate: 44100, scope_rate: 22050, scope: true };
  m.attach({ id: 'old' }, info);
  const out = new Float32Array(64);
  const drawing = setInterval(() => m.scopeWindow(0, 64, out), 50);
  try {
    m.wantScopes(true);
    await new Promise((r) => setTimeout(r, 150));
    assert.ok(asked.some((u) => u.includes('/old/')), 'the first tune asked');
    fail = false;                         // (its fetch failed: a 4 s back-off)
    m.attach({ id: 'new' }, info);
    player.currentTime = 0.2;
    await new Promise((r) => setTimeout(r, 600));
    assert.ok(asked.some((u) => u.includes('/new/')), 'the new tune waited out the old back-off');
  } finally { clearInterval(drawing); m.wantScopes(false); m.detach(); }
});

// A server answering every scope chunk in full, with ``ch`` voices.
function fullScopes(ch, starts) {
  return async (url) => {
    const q = new URL(url, 'http://x').searchParams;
    const count = Number(q.get('count'));
    starts.push(Number(q.get('start')));
    const h = new Map([['X-Voices-Channels', String(ch)], ['X-Voices-Frames', String(count)], ['X-Voices-Done', '1']]);
    const pcm = new Int16Array(ch * count).fill(9000);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null }, arrayBuffer: async () => pcm.buffer };
  };
}

test('scopes: paused just past a chunk boundary, the chunk before is fetched too — the view is whole', async () => {
  const player = { currentTime: 10.01, playing: false, audio: { volume: 1, muted: false }, on() {} };
  const starts = [];
  const m = MX.createVoiceMixer({ player, fetchImpl: fullScopes(2, starts) });
  m.attach({ id: 't1' }, { voices: ['A', 'B'], rate: 44100, scope_rate: 22050, scope: true });
  const out = new Float32Array(1146);
  const drawing = setInterval(() => m.scopeWindow(0, 1146, out), 50);
  try {
    m.wantScopes(true);
    await new Promise((r) => setTimeout(r, 1200));
    assert.ok(starts.includes(9 * 22050), `chunks asked: ${[...new Set(starts)]}`);
    assert.equal(m.scopeReady(1146), 'full');
    m.scopeWindow(0, 1146, out);
    assert.equal(out.filter((x) => x === 0).length, 0, 'no silent samples in the view');
  } finally { clearInterval(drawing); m.wantScopes(false); m.detach(); }
});

test('scopes: a chunk with fewer voices than the tune (renders for one chip) is asked again, not full', async () => {
  const player = { currentTime: 3.5, playing: false, audio: { volume: 1, muted: false }, on() {} };
  const starts = [];
  const m = MX.createVoiceMixer({ player, fetchImpl: fullScopes(3, starts) });
  m.attach({ id: 't1' }, { voices: Array.from({ length: 9 }, (_, i) => `V${i + 1}`), rate: 44100, scope_rate: 22050, scope: true });
  const out = new Float32Array(64);
  const drawing = setInterval(() => m.scopeWindow(0, 64, out), 50);
  try {
    m.wantScopes(true);
    await new Promise((r) => setTimeout(r, 1500));
    assert.ok(starts.filter((k) => k === 3 * 22050).length >= 2, `chunk 3 s asked ${starts.filter((k) => k === 3 * 22050).length}x`);
    assert.equal(m.scopeReady(64), 'partial');
  } finally { clearInterval(drawing); m.wantScopes(false); m.detach(); }
});

test('the Voices tab: mounted by the Track Info panel, scopes through the viz engine', () => {
  const ti = read('soniqboom/frontend/js/trackinfo.js');
  assert.match(ti, /mountVoicesTab\(\{ overlay, tabBtn: tabVoices, pane: voicesPane, tabInfo \}\)/);
  assert.match(ti, /new CustomEvent\('trackinfo:tab', \{ detail: \{ tab \} \}\)/);
  const tab = read('soniqboom/frontend/js/voices/voices_tab.js');
  assert.match(tab, /registerViz\(\{\s*host: listEl, group: 'nowPlaying'/);
  const html = read('soniqboom/frontend/index.html');
  assert.match(html, /id="ti-tab-voices"[^>]*hidden/);
  assert.match(html, /id="ti-voices-pane"/);
  // the server's poll window covers the voices tab's poll too
  const py = read('soniqboom/api/voices.py');
  const f = py.match(/^_POLL_FRESH_S\s*=\s*([\d.]+)/m);
  const poll = tab.match(/const POLL_MS = (\d+)/);
  assert.ok(f && poll && Number(poll[1]) <= Number(f[1]) * 1000 - 5000);
});

test('scopes: the voices a view shows go with each scope ask (vis), a change asks again at once', async () => {
  globalThis.performance ||= { now: () => Date.now() };
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    const q = new URL(url, 'http://x').searchParams;
    const count = Number(q.get('count'));
    const h = new Map([['X-Voices-Channels', '64'], ['X-Voices-Frames', String(count)], ['X-Voices-Partial', '1']]);
    return { ok: true, status: 200, headers: { get: (k) => h.get(k) ?? null },
             arrayBuffer: async () => new ArrayBuffer(64 * count * 2) };
  };
  const m = MX.createVoiceMixer({ player: { currentTime: 120, playing: true, on() {} }, fetchImpl });
  m.attach({ id: 'it' }, { voices: Array.from({ length: 64 }, (_, i) => `Channel ${i + 1}`),
                           rate: 48000, scope_rate: 8000, scope: true });
  try {
    m.setScopeFocus(10, 33);
    const buf = new Float32Array(400);
    m.scopeWindow(0, 400, buf);                                    // (a view draws: scopes wanted)
    m.wantScopes(true);
    await new Promise((r) => setTimeout(r, 60));
    const q = new URL(urls.at(-1), 'http://x').searchParams;
    assert.equal(q.get('kind'), 'scope');
    assert.equal(q.get('vis'), '10-33');
    assert.deepEqual(m.scopeFocus, [10, 33]);
    const n = urls.length;
    m.setScopeFocus(40, 63);                                       // (scrolled: asked again now)
    await new Promise((r) => setTimeout(r, 60));
    assert.ok(urls.length > n);
    assert.equal(new URL(urls.at(-1), 'http://x').searchParams.get('vis'), '40-63');
  } finally { m.wantScopes(false); m.detach(); }
});
