// SPDX-FileCopyrightText: 2026 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/* SoniqBoom — SID register timeline worker (the Track Info Piano tab's
 * keyboard and register view, js/sidview/sid_view.js).  Loaded as
 * sid_view.js WORKER_URL: bump its ?v= with every change of this file
 * (tests/js/sid_view.test.mjs pins the two together).
 *
 * Plays a C64 SID tune in the browser's SID engine — the same libsidplayfp +
 * reSIDfp build, start (power-on delay 0) and chip models (``model``, from
 * the server's SID fidelity setting: sidview/sid_regs.js engineModel) as the
 * server's render of the audio — and hands up the SID registers as the tune leaves
 * them, 100 times per second of tune: snapshot k = the 32 registers of every
 * chip, as last written, after k × 441 samples (k / 100 s; the emulation runs
 * up to one 2000-cycle step, ~2 ms, ahead of the samples taken).  The audio is
 * thrown away.  It renders only as far as it is asked to (the view asks for
 * ~20 s past the playing position), so it costs nothing when the view isn't
 * shown.
 *
 * The engine loader (WASM_V, the module), the wire subsong → tune mapping
 * (tuneForWire) and softError are vu-sid-worker.js's: it is loaded here and
 * its message handler replaced, so a rebuild of the engine is bumped in one
 * place.
 *
 * Protocol (main → worker):
 *   { type: 'load', gen, sidBytes: ArrayBuffer, subsong: int (wire), max: int (snapshots),
 *     model: 0 | 1 | 2 (sid_set_model: the tune's / every chip 6581 / every chip 8580) }
 *   { type: 'want', gen, upTo: int }      render snapshots up to (not incl.) upTo
 *   { type: 'pause' }                     stop rendering (the view is hidden)
 * Protocol (worker → main):
 *   { type: 'loaded', gen, chips, songs, tune }
 *   { type: 'regs', gen, start, count, regs: ArrayBuffer (count × 32 × chips) }
 *   { type: 'end', gen, ready, error? }   the engine stopped (end of the tune's emulation, or a failure)
 *   { type: 'error', gen, error }         the tune could not be loaded
 */
'use strict';

importScripts('/assets/js/vu-sid-worker.js?v=7');   // getModule, tuneForWire, softError
/* global getModule, tuneForWire, softError, _modPromise: writable */

const REG_SPF = 441;            // samples between two snapshots (44100 / 100)
const REGS = 32;
const CHUNK = 50;               // snapshots per message (0.5 s of tune)

let job = null;                 // { gen, M, chips, per, done, upTo, max, out, running, paused }
let latest = null;              // the gen of the last 'load': only it may take the engine
let outM = null, outPtr = 0;    // the audio scratch buffer (thrown away), one per engine module

function snapshot(M, chips, dst, at) {
  const n = REGS * chips;
  for (let r = 0; r < n; r++) {
    const v = M._sid_reg(r);
    dst[at + r] = v < 0 ? 0 : v;
  }
}

// Render snapshots in chunks until ``upTo`` (or the end), yielding between
// chunks so a new 'load' / 'want' / 'pause' is taken in.
function pump() {
  const j = job;
  if (!j || j.running) return;
  j.running = true;
  const step = () => {
    if (job !== j || j.paused) { j.running = false; return; }
    const target = Math.min(j.upTo, j.max);
    if (j.done >= target) { j.running = false; return; }
    const count = Math.min(CHUNK, target - j.done);
    const regs = new Uint8Array(count * j.per);
    let made = 0, ended = false;
    try {
      for (; made < count; made++) {
        if (j.done + made > 0) {
          // snapshot k > 0: after another 441 samples of the tune
          if (j.M._sid_render(j.out, REG_SPF) < REG_SPF || !j.M._sid_is_playing()) { ended = true; break; }
        }
        snapshot(j.M, j.chips, regs, made * j.per);
      }
    } catch (err) {
      // (libsidplayfp throws on a CPU halt mid-tune; this build can't catch
      // it, so the module may be half-way: the next load starts a fresh one)
      ended = true;
      j.error = String((err && err.message) || err);
      _modPromise = null;
    }
    if (made) {
      self.postMessage({ type: 'regs', gen: j.gen, start: j.done, count: made,
                         regs: regs.buffer }, [regs.buffer]);
      j.done += made;
    }
    if (ended || j.done >= j.max) {
      self.postMessage({ type: 'end', gen: j.gen, ready: j.done, error: j.error || '' });
      j.running = false;
      j.max = j.done;
      return;
    }
    setTimeout(step, 0);
  };
  step();
}

async function load(msg) {
  const gen = msg.gen;
  latest = gen;
  job = null;
  try {
    const M = await getModule();
    if (gen !== latest) return;        // (a newer load came in meanwhile: it takes the engine)
    const bytes = new Uint8Array(msg.sidBytes || 0);
    if (!bytes.length) throw softError('no sid bytes');
    M._sid_set_sampling(0);            // INTERPOLATE: the registers don't depend on the resampler
    M._sid_set_power_delay(0);         // the server's render: sidplayfp --delay=0
    M._sid_set_model(Math.max(0, Math.min(2, Math.floor(Number(msg.model) || 0))));
    const p = M._malloc(bytes.length);
    M.HEAPU8.set(bytes, p);
    const tune = tuneForWire(bytes, msg.subsong);
    const songs = M._sid_load(p, bytes.length, tune);
    M._free(p);
    if (!songs) throw softError('the SID engine could not load the tune: ' + M.UTF8ToString(M._sid_error()));
    const chips = M._sid_chips();
    if (outM !== M) { outM = M; outPtr = M._malloc(REG_SPF * 2); }
    job = { gen, M, chips, per: REGS * chips, done: 0, upTo: 0,
            max: Math.max(1, Math.floor(Number(msg.max) || 0)), out: outPtr, running: false, paused: false };
    self.postMessage({ type: 'loaded', gen, chips, songs, tune });
  } catch (err) {
    // (a load the engine threw on can leave its module half-way: a fresh one next time)
    if (!(err && err.soft)) _modPromise = null;
    self.postMessage({ type: 'error', gen, error: String((err && err.message) || err) });
  }
}

self.onmessage = (e) => {
  const msg = e.data || {};
  if (msg.type === 'load') { load(msg); return; }
  if (msg.type === 'pause') { if (job) job.paused = true; return; }
  if (msg.type === 'want') {
    if (!job || job.gen !== msg.gen) return;
    job.paused = false;
    job.upTo = Math.max(job.upTo, Math.floor(Number(msg.upTo) || 0));
    pump();
  }
};
