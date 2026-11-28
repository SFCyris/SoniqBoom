/* SoniqBoom — client-side SID per-voice VU worker.
 *
 * Renders a C64 SID tune with a libsidplayfp + libresidfp (reSIDfp) WASM core
 * and produces a VUMR v1 sidecar (byte-identical in structure to the server's
 * serialize_vumr, core/openmpt_vu.py) so the meter renderer (_parseVUMR) and
 * the shared cache consume it unchanged.  This offloads the server's per-voice
 * sidplayfp renders to the browser; the main thread uploads a one-chip result
 * to /api/tracks/{id}/vu so every later play (any client) hits the cache.
 *
 * Protocol (main → worker):
 *   { id, sidBytes:ArrayBuffer, subsong:int, dur:number, chips?:int, mode? }
 *   ``chips``: the SID chips the meter is for (the tune's stored count, 1–3;
 *   none = 1).  1: 3 voices — for a file that plays more chips, each voice
 *   number's loudest over the chips (what this worker always made).  2 / 3:
 *   3 voices per chip, 6 / 9 — only when the file plays that many chips
 *   (sid_chips); another count is an error (the server's pass meters it).
 * Protocol (worker → main):
 *   { id, type:'partial', done, samples, channels }         // streaming snapshot (VU-only mode)
 *   { id, type:'done', vumr:ArrayBuffer, frames, tune, chips, channels }  // final sidecar (transferable)
 *   { id, type:'error', error:string }
 *
 * The VU algorithm follows core/sid_vu.build_vu: fixed 1470-sample (44100/30)
 * windows, per-voice peak, normalised by the song-wide peak across all voices,
 * frame-major uint8 — from one reSIDfp pass whose per-voice tap reads every
 * voice of every chip before the filter (the server: one isolation render
 * per voice, after the filter).
 */
'use strict';

const VENDOR = '/assets/js/vendor/';
const WASM_V = '5';                      // cache-bust the glue+wasm on rebuild
importScripts(VENDOR + 'sidwasm.js?v=' + WASM_V);   // defines global createSidModule

const RATE = 44100;
const VU_HZ = 30;
const SPF = Math.floor(RATE / VU_HZ);   // 1470 samples per VU frame
const MAX_DUR = 600;                    // server's _SID_VU_MAX_DURATION

// ``subsong`` arrives as the WIRE index (the ?subsong= the stream uses), not a
// tune number: wire 0 is the file's default tune (its PSID start song) and,
// when that is not tune 1, wire start-1 is tune 1 — the mapping in utils.js
// subsongWireToTune, repeated here because a classic worker cannot import the
// module.  sid_load takes the 1-based tune number (0 = the start song), as
// sidplayfp's -o does; the header's song count and start song are read from
// the PSID/RSID bytes themselves (big-endian u16 at 0x0E / 0x10).
function tuneForWire(bytes, wire) {
  const w = Math.max(0, Math.floor(Number(wire) || 0));
  if (w === 0) return 0;
  let songs = 0, start = 1;
  if (bytes.length >= 0x12) {
    const magic = String.fromCharCode(bytes[0], bytes[1], bytes[2], bytes[3]);
    if (magic === 'PSID' || magic === 'RSID') {
      songs = (bytes[0x0e] << 8) | bytes[0x0f];
      start = (bytes[0x10] << 8) | bytes[0x11];
    }
  }
  if (!(start >= 1 && (!(songs > 0) || start <= songs))) start = 1;
  if (start !== 1 && w === start - 1) return 1;
  return w + 1;
}

let _modPromise = null;
function getModule() {
  if (!_modPromise) {
    _modPromise = createSidModule({ locateFile: (p) => VENDOR + p + '?v=' + WASM_V });
  }
  return _modPromise;
}

// A failure the engine came out of whole (a refusal, a silent tune): the
// next render reuses it.  Anything else rebuilds it (see onmessage).
function softError(message) {
  const e = new Error(message);
  e.soft = true;
  return e;
}

// The chips a meter is for (the caller's ``chips``, 1–3; none = 1).
function wantedChips(chips) {
  return Math.max(1, Math.min(3, Math.floor(Number(chips) || 1)));
}

// The meter's channels for a tune the engine plays on ``have`` chips: 3 for a
// one-chip meter (want 1), 3 per chip when ``want`` is the engine's count.
function meterChannels(want, have) {
  if (want === 1) return 3;
  if (want === have) return 3 * have;
  throw softError(`the tune plays ${have} SID chip(s), its meter is for ${want}`);
}

// Copy ``got`` frames of per-voice peaks (3 * ``have`` floats a frame, the
// engine's order: chip 0's voices 1-3, then chip 1's, …) from ``view`` into
// ``cols`` from frame ``at``: one column per voice of every chip, or — a
// one-chip meter (3 columns) of a tune that plays more — each voice number's
// loudest over the chips.
function takeFrames(view, got, have, cols, at) {
  const per = 3 * have;
  if (cols.length === per) {
    for (let f = 0; f < got; f++) {
      for (let ch = 0; ch < per; ch++) cols[ch][at + f] = view[f * per + ch];
    }
    return;
  }
  for (let f = 0; f < got; f++) {
    for (let v = 0; v < 3; v++) {
      let m = 0;
      for (let c = 0; c < have; c++) { const x = view[f * per + 3 * c + v]; if (x > m) m = x; }
      cols[v][at + f] = m;
    }
  }
}

// Normalise the first `frames` per-voice peaks to a frame-major uint8 buffer,
// scaled by the global peak across all voices & those frames.  Returns
// { samples: Uint8Array(frames*channels), peak }.  Called both per-chunk
// (streaming) and for the final blob, so early frames re-scale as the global
// peak grows.
function normalizeSamples(cols, frames) {
  const channels = cols.length;
  let peak = 0;
  for (let v = 0; v < channels; v++) {
    const c = cols[v];
    for (let f = 0; f < frames; f++) if (c[f] > peak) peak = c[f];
  }
  const samples = new Uint8Array(frames * channels);
  if (peak > 0) {
    for (let f = 0; f < frames; f++) {
      const b = f * channels;
      for (let ch = 0; ch < channels; ch++) {
        let val = Math.floor((cols[ch][f] * 255) / peak);
        if (val > 255) val = 255;
        samples[b + ch] = val;
      }
    }
  }
  return { samples, peak };
}

function buildVUMR(cols, frames) {
  const { samples, peak } = normalizeSamples(cols, frames);
  if (peak <= 0) return null;                 // silent render → caller FFT-fallback
  const channels = cols.length;
  const buf = new ArrayBuffer(16 + channels + frames * channels);
  const dv = new DataView(buf);
  dv.setUint8(0, 0x56); dv.setUint8(1, 0x55); dv.setUint8(2, 0x4D); dv.setUint8(3, 0x52); // "VUMR"
  dv.setUint8(4, 1);           // version
  dv.setUint8(5, channels);    // channels
  dv.setUint8(6, 0);           // flags
  dv.setUint8(7, 0);           // reserved
  dv.setUint32(8, VU_HZ, true);
  dv.setUint32(12, frames, true);
  new Uint8Array(buf).set(samples, 16 + channels);   // pan[] stays 0 (centre)
  return buf;
}

async function renderVU(sidBytes, subsong, durSec, chips, onPartial) {
  const EMIT_EVERY = 30;                          // stream a snapshot every ~1 s of VU
  let lastEmit = 0;
  const M = await getModule();
  const bytes = new Uint8Array(sidBytes);
  const load = M.cwrap('sid_load', 'number', ['number', 'number', 'number']);
  const chipsFn = M.cwrap('sid_chips', 'number', []);
  const renderVu = M.cwrap('sid_render_vu', 'number', ['number', 'number', 'number']);
  const setd = M.cwrap('sid_set_power_delay', null, ['number']);
  const sets = M.cwrap('sid_set_sampling', null, ['number']);
  const errFn = M.cwrap('sid_error', 'string', []);

  const frames = Math.max(1, Math.round(durSec * VU_HZ));

  sets(0);   // INTERPOLATE — VU-adequate, ~faster; identical envelope to RESAMPLE
  setd(0);   // pinned warm-up → deterministic client render
  const p = M._malloc(bytes.length);
  M.HEAPU8.set(bytes, p);
  const tune = tuneForWire(bytes, subsong);      // reported with the result: the server checks it
  const songs = load(p, bytes.length, tune);
  M._free(p);
  if (!songs) throw softError('sid_load failed: ' + errFn());
  const have = chipsFn();                         // the SID chips the engine plays the tune on
  const channels = meterChannels(wantedChips(chips), have);
  const cols = Array.from({ length: channels }, () => new Float64Array(frames));

  // Single reSIDfp pass with the per-voice tap — much faster than one mute
  // pass per voice, and all voices advance together, so we can render in
  // chunks and stream progress.  sid_render_vu writes `got * 3 * have` floats
  // (per-voice peaks per frame) and advances the engine, so successive calls
  // continue where they left off.
  const CHUNK_FRAMES = 90;                        // ~3 s of VU per emit
  const per = 3 * have;
  const outPtr = M._malloc(CHUNK_FRAMES * per * 4);
  let done = 0;
  try {
    while (done < frames) {
      const n = Math.min(CHUNK_FRAMES, frames - done);
      const got = renderVu(outPtr, n, SPF);
      const view = M.HEAPF32.subarray(outPtr >> 2, (outPtr >> 2) + got * per);
      takeFrames(view, got, have, cols, done);
      done += got;
      // Stream a live snapshot: re-normalise the frames rendered so far and hand
      // them up so the meter fills in from t=0 instead of waiting for the whole
      // render.  Throttled to keep postMessage traffic modest on long tunes.
      if (onPartial && (done - lastEmit >= EMIT_EVERY || done >= frames)) {
        lastEmit = done;
        onPartial(done, normalizeSamples(cols, done).samples, channels);
      }
      if (got < n) break;                          // tune ended early
    }
  } finally {
    M._free(outPtr);
  }
  const nf = done || frames;
  return { vumr: buildVUMR(cols, nf), frames: nf, tune, chips: have, channels };
}

// Wrap mono 16-bit 44100 Hz PCM in a WAV container the browser <audio> can play.
function buildWav(pcm) {
  const n = pcm.length;
  const buf = new ArrayBuffer(44 + n * 2);
  const dv = new DataView(buf);
  const ws = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
  ws(0, 'RIFF'); dv.setUint32(4, 36 + n * 2, true); ws(8, 'WAVE');
  ws(12, 'fmt '); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
  dv.setUint32(24, RATE, true); dv.setUint32(28, RATE * 2, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
  ws(36, 'data'); dv.setUint32(40, n * 2, true);
  new Int16Array(buf, 44).set(pcm);        // copies out of the WASM heap
  return buf;
}

// Full browser playback path: render the SID's audio AND per-voice VU in ONE
// pass, returning a WAV blob buffer (for <audio>) + the VUMR (for the meter).
async function renderAudioVU(sidBytes, subsong, durSec, chips) {
  const M = await getModule();
  const bytes = new Uint8Array(sidBytes);
  const load = M.cwrap('sid_load', 'number', ['number', 'number', 'number']);
  const chipsFn = M.cwrap('sid_chips', 'number', []);
  const rav = M.cwrap('sid_render_audio_vu', 'number', ['number', 'number', 'number', 'number']);
  const setd = M.cwrap('sid_set_power_delay', null, ['number']);
  const sets = M.cwrap('sid_set_sampling', null, ['number']);
  const errFn = M.cwrap('sid_error', 'string', []);
  // RESAMPLE_INTERPOLATE, sidplayfp's own default: with the pinned power-on
  // delay this audio is the server's render (`sidplayfp --delay=0 -m`, the
  // same libsidplayfp / libresidfp) sample for sample — up to where ~97.4 s
  // of the tune are left, where sidplayfp drops some 100–150 samples (one
  // short buffer, its 32-bit buffer-size arithmetic) — so a warmed cache slot
  // holds what the server would have rendered.  (~6 % slower than the meter's
  // INTERPOLATE; the meter path keeps that.)
  sets(1); setd(0);
  const p = M._malloc(bytes.length); M.HEAPU8.set(bytes, p);
  const tune = tuneForWire(bytes, subsong);
  const songs = load(p, bytes.length, tune); M._free(p);
  if (!songs) throw softError('sid_load failed: ' + errFn());
  const have = chipsFn();                         // the SID chips the engine plays the tune on
  const channels = meterChannels(wantedChips(chips), have);
  const frames = Math.max(1, Math.round(durSec * VU_HZ));
  const aPtr = M._malloc(frames * SPF * 2);      // 16-bit mono PCM
  const vPtr = M._malloc(frames * 3 * have * 4); // per-voice peaks (float), 3 per chip
  try {
    const got = rav(aPtr, vPtr, frames, SPF);
    // Read straight out — no intervening alloc that could grow/move the heap.
    const wav = buildWav(M.HEAP16.subarray(aPtr >> 1, (aPtr >> 1) + got * SPF));
    const cols = Array.from({ length: channels }, () => new Float64Array(got));
    takeFrames(M.HEAPF32.subarray(vPtr >> 2, (vPtr >> 2) + got * 3 * have), got, have, cols, 0);
    return { wav, vumr: buildVUMR(cols, got), frames: got, tune, chips: have, channels };
  } finally {
    M._free(aPtr); M._free(vPtr);
  }
}

self.onmessage = async (e) => {
  const msg = e.data || {};
  const { id, sidBytes, subsong } = msg;
  let durSec = Math.round(Number(msg.dur) || 0);
  if (!(durSec > 0)) durSec = 180;                // fallback if metadata lacks a length
  if (durSec > MAX_DUR) durSec = MAX_DUR;
  try {
    if (!sidBytes || !sidBytes.byteLength) throw softError('no sid bytes');
    if (msg.mode === 'audiovu') {
      // Browser-plays-SID path: audio blob + VU, one pass.
      const { wav, vumr, frames, tune, chips, channels } = await renderAudioVU(
        sidBytes, Number(subsong) || 0, durSec, msg.chips);
      if (!wav) throw softError('render produced no audio');
      const transfer = vumr ? [wav, vumr] : [wav];
      // ``tune``: the 1-based tune rendered (0 = the file's default) — an
      // upload of a tune other than the default must name it.
      self.postMessage({ id, type: 'done', wav, vumr, frames, tune, chips, channels }, transfer);
    } else {
      // VU-only offload path: stream partial snapshots, final VUMR for upload.
      const { vumr, frames, tune, chips, channels } = await renderVU(
        sidBytes, Number(subsong) || 0, durSec, msg.chips,
        (done, samples, n) => self.postMessage(
          { id, type: 'partial', done, samples, channels: n }, [samples.buffer]),
      );
      if (!vumr) throw softError('silent render (no VU)');
      self.postMessage({ id, type: 'done', vumr, frames, tune, chips, channels }, [vumr]);
    }
  } catch (err) {
    // A failed call can leave the engine's module half-way (libsidplayfp
    // rejects a malformed tune by throwing, which this build does not catch,
    // so the call aborts): the next render starts from a fresh one.
    if (!(err && err.soft)) _modPromise = null;
    self.postMessage({ id, type: 'error', error: String((err && err.message) || err) });
  }
};
