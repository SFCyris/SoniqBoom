// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * sidview/sid_view.js — the Track Info panel's Piano tab, for a C64 SID tune:
 * a keyboard per SID chip showing the note each voice plays (one colour per
 * voice, filled while its gate is on, an outline for its release time after),
 * the chip's registers (per voice: frequency and note, pulse width, waveform
 * bits, ADSR; the filter: cutoff, resonance, routing, mode, volume) — both
 * following the playing position — and slow play (½× and ¼×).
 *
 * The registers come from the browser's SID engine (libsidplayfp + reSIDfp,
 * the server's engine) in a worker (sid-regs-worker.js): the tune is played
 * there from its start, on the chip models the server's render uses
 * (render-status ``sid_model`` → sid_regs.js engineModel), and its registers
 * kept 100 times a second; the view shows the snapshot for
 * Player.currentTime.  The tab follows the tune that plays while the panel
 * shows its file (any of its tunes); when the queue moves on from the tune
 * the panel showed to another SID tune, the panel moves with it
 * (``showPlaying``).  The worker renders only while the tab shows (up to ~20 s
 * past the playhead) and is stopped when the panel closes.  One draw callback
 * on the shared viz loop (viz/engine.js): on a new snapshot it writes only
 * what changed — precomputed strings into existing text nodes, a voice
 * marker's left / width (no layout reads, no allocation per frame).
 *
 * Slow play plays the server's render slower: the audio element's
 * playbackRate with pitch preservation off — the reference render's own
 * samples, resampled by the browser, tempo and pitch going down together (an
 * octave at ½×, two at ¼×).  It lasts while this panel shows the tune's file;
 * another tune, another track in the panel, closing the panel, casting, or
 * Mute / Solo on the Voices tab (whose mix plays at normal speed) put it back
 * to 1×.
 */
import { Player } from '../player.js';
import { registerViz, vizGroupEnabled, prefersReducedMotion } from '../viz/engine.js';
import { sidWasmSupported, isC64SidTrack } from '../sid-wasm-player.js';
import { pianoOffered } from '../ti_tabs.js';
import { sameTune, tuneKey } from '../voices/warm.js';
import { mixer } from '../voices/voices_tab.js';
import {
  REG_HZ, psidInfo, engineModel, noteFloat, noteName, centsText, HEX2, HEX3, WAVE_BITS,
  DECAY_MS, ATTACK_TEXT, DECAY_TEXT, SUSTAIN_TEXT, cutoffOf, ROUTE_BITS, MODE_BITS,
  pianoLayout, keyOfMidi, PIANO_KEYS, PIANO_WHITES, PIANO_FIRST,
  createRegTimeline, regFrameAt, nextWant, SLOW_RATES, slowPlayBlock, mixActive,
  pitchKept, KEEP_PITCH_KEY, sidPanelWide, timelineSeconds,
} from './sid_regs.js';

// (bump ?v= with every change of sid-regs-worker.js: tests/js/sid_view.test.mjs pins it)
export const WORKER_URL = '/assets/js/sid-regs-worker.js?v=2';
const MAX_S = 3600;                    // the longest stretch of a tune the view follows
const STILL_MS = 250;                  // reduced motion / visualizations off: how often it follows
const RATE_TEXT = { 1: '1×', 0.5: '½×', 0.25: '¼×' };
const RATE_LABEL = { 1: '1× — normal speed', 0.5: '½× speed', 0.25: '¼× speed' };

// ── precomputed text (the draw writes only these) ───────────────────────────
const HEX1 = '0123456789ABCDEF'.split('');
const PCT = Array.from({ length: 101 }, (_, i) => `${i} %`);
const DEC = Array.from({ length: 16 }, (_, i) => String(i));
const CUT_DEC = Array.from({ length: 2048 }, (_, i) => String(i));
const bitsSummary = (bits, v, none) => {
  const on = bits.filter((b) => v & b.bit).map((b) => b.name);
  return on.length ? on.join(', ') : none;
};
const WAVE_SAY = Array.from({ length: 256 }, (_, v) => bitsSummary(WAVE_BITS, v, 'No bits set'));
const ROUTE_SAY = Array.from({ length: 16 }, (_, v) => bitsSummary(ROUTE_BITS, v, 'Nothing through the filter'));
const MODE_SAY = Array.from({ length: 16 }, (_, v) => bitsSummary(MODE_BITS, v << 4, 'No mode set'));
// A release time in snapshots (the datasheet's, register nibble → ms), +1.
const RELEASE_SNAPS = DECAY_MS.map((ms) => Math.ceil(ms * REG_HZ / 1000) + 1);
const LAYOUT = pianoLayout();
// A key's left edge and width, in percent of the keyboard: the keys are
// placed with these, and a voice's marker moves to its key with the same two
// strings (the same rounding as the key in every engine — a transform by a
// percentage of the marker's own width lands up to 8 px off in WebKit, which
// snaps that width to whole pixels).
const KEY_LEFT = Array.from({ length: PIANO_KEYS }, (_, k) => `${(LAYOUT.keyX[k] / PIANO_WHITES * 100).toFixed(3)}%`);
const KEY_WIDTH = Array.from({ length: PIANO_KEYS }, (_, k) => `${(LAYOUT.keyW[k] / PIANO_WHITES * 100).toFixed(3)}%`);

export const SID_VIEW_NOTE = 'The notes and registers come from this browser’s copy of the SID engine the server renders with (libsidplayfp with reSIDfp), playing the tune from its start on the same chip models, in step with the audio: what the tune last wrote to each SID register, 100 times a second — a change shorter than 10 ms (a multi-speed tune’s fastest updates, a very short gate pulse) can fall between two of them. Notes are named from the frequency register at the tune’s clock (PAL or NTSC), A4 = 440 Hz. A released note shows as an outline for the release time its register sets. Slow play plays the server’s render slower: tempo and pitch go down together, an octave at ½×, two at ¼× — the sound the tune makes, slowed. With “Keep pitch” on, the browser time-stretches the render instead: the notes keep their pitch, but the sound is no longer the original.';

const fmtTime = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;

/**
 * Mount the tab.  ``showPlaying(track)``: Track Info shows ``track`` (the
 * playing one) and stays on this tab — trackinfo.js.
 */
export function mountSidViewTab({ overlay, tabBtn, pane, tabInfo, panel, showPlaying }) {
  if (!overlay || !tabBtn || !pane) return null;
  pane.setAttribute('role', 'tabpanel');
  pane.setAttribute('aria-labelledby', tabBtn.id);
  pane.tabIndex = 0;
  pane.innerHTML = `
    <div class="ti-sv">
      <div class="ti-sv-head">
        <span class="ti-sv-status" aria-live="polite"></span>
        <span class="ti-sv-progress" aria-hidden="true"></span>
        <div class="ti-sv-speed" role="group" aria-label="Slow play">
          <span class="ti-sv-speed-lbl" aria-hidden="true">Speed</span>
          ${SLOW_RATES.map((r) => `<button type="button" class="ti-sv-rate" data-rate="${r}"
             aria-pressed="${r === 1}" aria-label="${RATE_LABEL[r]}">${RATE_TEXT[r]}</button>`).join('')}
          <button type="button" class="ti-sv-keep" role="switch" aria-checked="false"
             title="Slow play keeps the notes' pitch: the browser time-stretches the render, so it no longer sounds as the original">Keep pitch <span class="ti-sv-keep-sub">(time-stretched — not the original sound)</span></button>
        </div>
      </div>
      <p class="ti-sv-speed-note" aria-live="polite"></p>
      <p class="ti-sv-warn"></p>
      <div class="ti-sv-chips"></div>
      <p class="ti-sv-note"></p>
    </div>`;
  const statusEl = pane.querySelector('.ti-sv-status');
  const progressEl = pane.querySelector('.ti-sv-progress');
  const speedNote = pane.querySelector('.ti-sv-speed-note');
  const warnEl = pane.querySelector('.ti-sv-warn');
  const rateBtns = [...pane.querySelectorAll('.ti-sv-rate')];
  const keepBtn = pane.querySelector('.ti-sv-keep');
  // ← / → on the speed keys and the switch stay theirs (Track Info would step
  // to the next track: trackinfo.js's keydown on the document).
  pane.querySelector('.ti-sv-speed').addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') e.stopPropagation();
  });
  const chipsEl = pane.querySelector('.ti-sv-chips');
  pane.querySelector('.ti-sv-note').textContent = SID_VIEW_NOTE;

  let shownTrack = null;               // the track the panel displays
  let active = false;                  // the Piano tab is the current one
  let open = false;                    // the panel is open
  let cur = null;                      // the tune the timeline is for (the playing one)
  let tl = null, info = null, chipViews = [], loadGen = 0, asked = 0, maxFrames = 0;
  let lastK = -1, catching = false, catchPct = -1, endNote = '';
  let loading = false;                 // a read of ``cur`` is under way
  let stuck = '';                      // ``cur`` could not be shown (why): no retry until it is asked for again
  let loadQueued = false;
  let worker = null;
  let lastPlaying = Player.currentTrack || null;
  let castingNow = false;              // a cast plays: this browser's element is paused, the view says so
  let castShown = false, pastEnd = false;

  function setStatus(t) { if (statusEl.textContent !== (t || '')) statusEl.textContent = t || ''; }
  function setText(el, s) {
    const n = el.firstChild;
    if (n && n.nodeType === 3 && !n.nextSibling) { if (n.data !== s) n.data = s; }
    else el.textContent = s;
  }

  // ── the worker ──────────────────────────────────────────────────────────
  function getWorker() {
    if (worker) return worker;
    try {
      worker = new Worker(WORKER_URL);
    } catch (e) {
      return null;
    }
    worker.onmessage = onWorker;
    worker.onerror = () => {
      stopWorker();
      tl = null; loading = false;
      fail('The SID engine stopped — open this tab again to retry.');
    };
    return worker;
  }
  function stopWorker() {
    if (worker) { try { worker.terminate(); } catch (_) {} }
    worker = null;
  }
  function onWorker(e) {
    const m = e.data || {};
    if (m.gen !== loadGen) return;                       // (another tune's)
    if (m.type === 'loaded') {
      loading = false;
      tl = createRegTimeline(m.chips, maxFrames);
      asked = 0; lastK = -1; catching = false; catchPct = -1;
      if (playingShown()) { buildChips(m.chips); setStatus(''); follow(); }   // (else when the panel comes back to it)
    } else if (m.type === 'regs') {
      if (tl) tl.add(m.start, new Uint8Array(m.regs));
    } else if (m.type === 'end') {
      if (!tl) return;
      tl.ended = true;
      if (m.error) {
        endNote = `The SID engine stopped at ${fmtTime((m.ready || 0) / REG_HZ)} (${m.error}): the registers after that are not shown.`;
        setStatus(endNote);
      }
    } else if (m.type === 'error') {
      tl = null; loading = false;
      fail(`The SID engine could not play this tune (${m.error}).`);
    }
  }

  // ── which tune ───────────────────────────────────────────────────────────
  // The panel shows the playing tune's file (any of its tunes: the tune
  // picker plays them in place of the file's row).
  const playingShown = () => {
    const t = Player.currentTrack;
    return !!shownTrack && !!t && !t.station && shownTrack.id === t.id;
  };

  function syncTab() {
    const on = pianoOffered(shownTrack);                // (ti_tabs.js)
    tabBtn.hidden = !on;
    if (!on && active && tabInfo) tabInfo.click();
  }

  function fail(message) { stuck = message; paintEmpty(message); }
  function paintEmpty(message) {
    chipsEl.textContent = '';
    chipsEl.classList.remove('ti-sv-stale');
    chipViews = [];
    lastK = -1; catching = false; catchPct = -1; castShown = false; pastEnd = false;
    setText(progressEl, '');
    setText(warnEl, '');
    setStatus(message);
  }

  async function fetchSid(t) {
    try {
      const r = await fetch(`/api/tracks/${encodeURIComponent(t.id)}/sid`, { credentials: 'include' });
      return r.ok ? await r.arrayBuffer() : null;
    } catch (_) { return null; }
  }
  async function fetchModel(t) {
    try {
      const q = Number.isInteger(t.subsong) ? `?subsong=${t.subsong}` : '';
      const r = await fetch(`/api/stream/${encodeURIComponent(t.id)}/render-status${q}`, { credentials: 'include' });
      return r.ok ? await r.json() : null;
    } catch (_) { return null; }
  }

  const NOT_SHOWN = 'Play this tune to see its notes and registers.';
  async function load() {
    if (!active || !open) return;
    const t = Player.currentTrack;
    if (!playingShown()) {
      // Another track in the panel: the playing tune's timeline is kept (the
      // worker paused) for when the panel comes back to it; another tune
      // playing drops it.
      if (cur && !(t && sameTune(cur, t))) { cur = null; tl = null; loadGen++; loading = false; }
      if (worker) worker.postMessage({ type: 'pause' });
      asked = 0;
      paintEmpty(NOT_SHOWN);
      return;
    }
    if (cur && sameTune(cur, t) && (tl || loading || stuck)) {
      // (this tune's: in, on its way, or not to be had) — back from another
      // track: its chips again, from the timeline kept
      if (tl && !chipViews.length) { buildChips(tl.chips); setStatus(endNote); asked = 0; follow(); }
      else if (stuck && !tl && !loading) paintEmpty(stuck);
      return;
    }
    cur = t; tl = null; info = null; stuck = ''; endNote = '';
    const gen = ++loadGen;
    if (!sidWasmSupported()) {
      fail('This browser can’t run the SID engine (it needs WebAssembly with SIMD), so the piano and registers can’t be shown. Slow play works.');
      return;
    }
    loading = true;
    paintEmpty('Reading the tune…');
    const [bytes, st] = await Promise.all([fetchSid(t), fetchModel(t)]);
    if (gen !== loadGen) return;
    if (!bytes) { loading = false; fail('The tune could not be read.'); return; }
    info = psidInfo(bytes);
    const eng = engineModel(info, st && st.sid_model, st && st.sid_model_force);
    info.models = eng.models;
    const w = getWorker();
    if (!w) { loading = false; fail('The SID engine could not be started in this browser.'); return; }
    const len = timelineSeconds(st, Player.tuneLength ? Player.tuneLength(t) : 0, t.duration);
    maxFrames = Math.ceil(Math.min(MAX_S, len + 30) * REG_HZ);
    setStatus('Starting the SID engine…');
    setText(warnEl, !st ? 'The server’s SID chip-model setting could not be read: the tune’s own chip models are used, which can differ from what you hear.'
      : !eng.exact ? 'This tune names no chip model for its first SID and the server plays it as an 8580 while another chip names its own: the browser’s engine plays the first as a 6581, so its registers can differ from what you hear.'
      : '');
    w.postMessage({ type: 'load', gen, sidBytes: bytes, subsong: Number.isInteger(t.subsong) ? t.subsong : 0,
                    max: maxFrames, model: eng.model }, [bytes]);
  }

  // ── the chips' markup ────────────────────────────────────────────────────
  function buildChips(n) {
    chipsEl.textContent = '';
    chipViews = [];
    const clock = info ? info.clock : 'PAL';
    for (let c = 0; c < n; c++) {
      const known = !!(info && info.addrs[c]);
      const addr = known ? `$${HEX2[info.addrs[c] >> 8]}${HEX2[info.addrs[c] & 255]}` : '';
      const model = info && info.models && info.models[c] ? info.models[c] : '';
      const sec = document.createElement('section');
      sec.className = 'ti-sv-chip';
      sec.setAttribute('aria-label', `SID chip ${c + 1}${addr ? ` at ${addr}` : ''}`);
      const whites = [], blacks = [];
      for (let k = 0; k < PIANO_KEYS; k++) {
        const midi = PIANO_FIRST + k;
        const c0 = midi % 12 === 0 ? `<span class="ti-sv-oct" aria-hidden="true">${noteName(midi)}</span>` : '';
        (LAYOUT.black[k] ? blacks : whites).push(
          `<span class="ti-sv-key${LAYOUT.black[k] ? ' blk' : ''}" style="left:${KEY_LEFT[k]};width:${KEY_WIDTH[k]}">${c0}</span>`);
      }
      const voiceCol = (v) => `<th scope="col"><span class="ti-sv-sw" data-v="${v}" aria-hidden="true"></span>Voice ${v + 1}</th>`;
      const row = (name, cls) => `<tr><th scope="row">${name}</th>${[0, 1, 2].map((v) => `<td class="${cls}" data-v="${v}"></td>`).join('')}</tr>`;
      sec.innerHTML = `
        <div class="ti-sv-chip-hdr">
          <span class="ti-sv-chip-name">Chip ${c + 1}</span>
          <span class="ti-sv-chip-addr">${addr}</span>
          <span class="ti-sv-chip-model">${model}</span>
          <span class="ti-sv-chip-clock">${clock}</span>
        </div>
        <div class="ti-sv-piano" role="img" aria-label="Keyboard of chip ${c + 1}: the note each voice plays (the voice registers below name them)">
          <div class="ti-sv-keys">${whites.join('')}${blacks.join('')}</div>
          <div class="ti-sv-marks">${[0, 1, 2].map((v) => `<span class="ti-sv-mark gone" data-v="${v}"></span>`).join('')}</div>
        </div>
        <table class="ti-sv-regs">
          <caption class="sr-only">Voice registers of chip ${c + 1}</caption>
          <thead><tr><td></td>${[0, 1, 2].map(voiceCol).join('')}</tr></thead>
          <tbody>
            ${row('Note', 'r-note')}${row('Frequency', 'r-freq')}${row('Pulse width', 'r-pw')}
            ${row('Waveform', 'r-wave')}${row('Attack', 'r-a')}${row('Decay', 'r-d')}
            ${row('Sustain', 'r-s')}${row('Release', 'r-r')}
          </tbody>
        </table>
        <div role="group" aria-label="Filter and volume of chip ${c + 1}">
          <dl class="ti-sv-filter">
            <div><dt>Cutoff</dt><dd class="f-cut"></dd></div>
            <div><dt>Resonance</dt><dd class="f-res"></dd></div>
            <div><dt>Routing</dt><dd class="f-route"></dd></div>
            <div><dt>Mode</dt><dd class="f-mode"></dd></div>
            <div><dt>Volume</dt><dd class="f-vol"></dd></div>
          </dl>
        </div>`;
      chipsEl.appendChild(sec);
      chipViews.push(makeChipView(sec));
    }
  }

  // Lamps for bit fields: one span per bit (aria-hidden) and a spoken summary.
  function lamps(cell, bits) {
    cell.innerHTML = `<span class="ti-sv-bits" aria-hidden="true">${bits.map((b) =>
      `<span class="ti-sv-bit" title="${b.name}">${b.key}</span>`).join('')}</span><span class="sr-only"></span>`;
    return { els: [...cell.querySelectorAll('.ti-sv-bit')], say: cell.querySelector('.sr-only'), bits, last: -1 };
  }
  function setLamps(l, v, sayTable) {
    if (l.last === v) return;
    l.last = v;
    for (let i = 0; i < l.els.length; i++) {
      const on = (v & l.bits[i].bit) !== 0;
      if (l.els[i].classList.contains('on') !== on) l.els[i].classList.toggle('on', on);
    }
    setText(l.say, sayTable[l.bits === MODE_BITS ? v >> 4 : v]);
  }
  // A cell of ``n`` parts (spans), each written only when it changes.
  function parts(el, n) {
    el.innerHTML = '<span></span>'.repeat(n);
    return { spans: [...el.children], last: new Array(n).fill(null) };
  }
  function makeChipView(sec) {
    const cells = (cls, n) => [...sec.querySelectorAll(`.${cls}`)].map((td) => parts(td, n));
    return {
      marks: [...sec.querySelectorAll('.ti-sv-mark')],
      voices: [0, 1, 2].map(() => ({ key: -2, gate: -1 })),
      note: cells('r-note', 2), freq: cells('r-freq', 3), pw: cells('r-pw', 4),
      wave: [...sec.querySelectorAll('.r-wave')].map((td) => lamps(td, WAVE_BITS)),
      a: cells('r-a', 1), d: cells('r-d', 1), s: cells('r-s', 1), r: cells('r-r', 1),
      cut: parts(sec.querySelector('.f-cut'), 3),
      res: parts(sec.querySelector('.f-res'), 1),
      vol: parts(sec.querySelector('.f-vol'), 1),
      route: lamps(sec.querySelector('.f-route'), ROUTE_BITS),
      mode: lamps(sec.querySelector('.f-mode'), MODE_BITS),
    };
  }
  // Write ``s`` into part ``i`` of a cell when it differs.
  function put(cell, i, s) {
    if (cell.last[i] === s) return;
    cell.last[i] = s;
    setText(cell.spans[i], s);
  }

  // ── paint one snapshot ───────────────────────────────────────────────────
  function paint(k) {
    const buf = tl.buf;
    const clock = info ? info.clockHz : 0;
    for (let c = 0; c < chipViews.length; c++) {
      const cv = chipViews[c];
      const o = tl.offset(k, c);
      for (let v = 0; v < 3; v++) {
        const b = o + 7 * v;
        const freq = buf[b] | (buf[b + 1] << 8);
        const pw = buf[b + 2] | ((buf[b + 3] & 15) << 8);
        const ctrl = buf[b + 4], ad = buf[b + 5], sr = buf[b + 6];
        const mf = noteFloat(freq, clock);
        const midi = mf > -1 ? Math.round(mf) : -1;
        // the piano: a marker while a waveform or the gate is set — filled
        // with the gate on, an outline for the release time after it went off
        const gate = ctrl & 1;
        let sounding = (ctrl & 0xF1) !== 0;
        if (sounding && !gate && tl.gateOff(k, c, v) >= RELEASE_SNAPS[sr & 15]) sounding = false;
        const shownKey = sounding ? keyOfMidi(midi) : -1;
        const vs = cv.voices[v];
        const m = cv.marks[v];
        if (vs.key !== shownKey) {
          if (shownKey < 0) m.classList.add('gone');
          else {
            m.style.left = KEY_LEFT[shownKey];
            m.style.width = KEY_WIDTH[shownKey];
            if (vs.key < 0) m.classList.remove('gone');
          }
          vs.key = shownKey;
        }
        if (vs.gate !== gate) { m.classList.toggle('off', !gate); vs.gate = gate; }
        // the registers
        put(cv.note[v], 0, midi >= 0 ? noteName(midi) : '—');
        put(cv.note[v], 1, midi >= 0 ? centsText((mf - midi) * 100) : '');
        put(cv.freq[v], 0, '$');
        put(cv.freq[v], 1, HEX2[freq >> 8]);
        put(cv.freq[v], 2, HEX2[freq & 255]);
        put(cv.pw[v], 0, '$');
        put(cv.pw[v], 1, HEX1[pw >> 8]);
        put(cv.pw[v], 2, HEX2[pw & 255]);
        put(cv.pw[v], 3, PCT[Math.round(pw * 100 / 4095)]);
        setLamps(cv.wave[v], ctrl, WAVE_SAY);
        put(cv.a[v], 0, ATTACK_TEXT[ad >> 4]);
        put(cv.d[v], 0, DECAY_TEXT[ad & 15]);
        put(cv.s[v], 0, SUSTAIN_TEXT[sr >> 4]);
        put(cv.r[v], 0, DECAY_TEXT[sr & 15]);
      }
      const cut = cutoffOf(buf[o + 21], buf[o + 22]);
      put(cv.cut, 0, '$');
      put(cv.cut, 1, HEX3[cut]);
      put(cv.cut, 2, CUT_DEC[cut]);
      put(cv.res, 0, DEC[buf[o + 23] >> 4]);
      setLamps(cv.route, buf[o + 23] & 15, ROUTE_SAY);
      setLamps(cv.mode, buf[o + 24] & 0xF0, MODE_SAY);
      put(cv.vol, 0, DEC[buf[o + 24] & 15]);
    }
  }

  // ── follow the playing position ──────────────────────────────────────────
  function follow() {
    if (!active || !open) return;
    const t = Player.currentTrack;
    if (!cur || !t || !sameTune(cur, t)) {
      // another tune plays (a track or subsong change): read it, once
      if ((cur || playingShown()) && !loadQueued) {
        loadQueued = true;
        setTimeout(() => { loadQueued = false; load(); }, 0);
      }
      return;
    }
    if (!tl || !chipViews.length) return;
    if (castingNow) {
      // A cast plays the tune on the device; this browser's element is
      // paused — its registers would be presented as live: dimmed, said.
      if (!castShown) {
        castShown = true;
        chipsEl.classList.add('ti-sv-stale');
        setStatus('Casting — the Piano follows playback in this browser, which is paused while casting.');
      }
      return;
    }
    if (castShown) { castShown = false; chipsEl.classList.remove('ti-sv-stale'); setStatus(endNote); lastK = -1; }
    const time = Player.currentTime;
    const want = nextWant(time, asked, maxFrames);
    if (want >= 0 && worker) { asked = want; worker.postMessage({ type: 'want', gen: loadGen, upTo: want }); }
    const k = regFrameAt(time, tl.ready, tl.ended);
    if (k < 0) {
      // not rendered that far yet (a seek ahead, the tab opened mid-tune):
      // the last snapshot shown is dimmed, the status says so once
      if (!catching) {
        catching = true;
        chipsEl.classList.add('ti-sv-stale');
        setStatus('Catching up with the tune…');
      }
      const pct = Math.min(99, Math.floor(tl.ready / Math.max(1, time * REG_HZ) * 100));
      if (pct !== catchPct) { catchPct = pct; setText(progressEl, PCT[pct]); }
      return;
    }
    if (catching) {
      catching = false; catchPct = -1;
      chipsEl.classList.remove('ti-sv-stale');
      setText(progressEl, '');
      setStatus(endNote);
    }
    // The timeline ended (its length reached) and the tune plays on past it:
    // the last registers stay, dimmed, and the status says why.
    const past = tl.ended && !endNote && time * REG_HZ >= tl.ready;
    if (past !== pastEnd) {
      pastEnd = past;
      chipsEl.classList.toggle('ti-sv-stale', past);
      setStatus(past ? `The registers end at ${fmtTime(tl.ready / REG_HZ)}, the length this tune was read for; it plays on past it.` : endNote);
    }
    if (k === lastK) return;
    lastK = k;
    paint(k);
  }

  // One callback on the shared viz loop (fps 120: every display frame — a
  // cap at 60 skips every other one of a 60 Hz display); with reduced motion
  // or the now-playing visualizations off, a slower step instead (the view
  // was asked for), paused while the page is hidden.
  const loop = registerViz({
    host: pane, group: 'nowPlaying', fps: 120, hideWhenOff: false,
    draw: () => follow(),
    freeze: () => stillStep(),
  });
  let stillTimer = null;
  function stillStep() {
    clearTimeout(stillTimer); stillTimer = null;
    if (!active || !open || document.hidden) return;
    if (!prefersReducedMotion() && vizGroupEnabled('nowPlaying')) return;   // (the loop runs)
    follow();
    stillTimer = setTimeout(stillStep, STILL_MS);
  }
  function refreshLoop() { loop.refresh(); stillStep(); }
  window.addEventListener('sb:viz-settings', refreshLoop);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) stillStep(); });

  // ── slow play ────────────────────────────────────────────────────────────
  let rate = 1, rateKey = '';
  let keep = false;                    // "Keep pitch" (per browser, KEEP_PITCH_KEY)
  try { keep = localStorage.getItem(KEEP_PITCH_KEY) === '1'; } catch (_) { keep = false; }
  const castBtn = () => document.getElementById('btn-cast');
  const casting = () => !!castBtn()?.classList.contains('is-casting');
  // While the panel is open, the cast key's state is watched (the cast
  // picker pauses the element directly: no player event says so): a cast
  // starting puts slow play back to 1× and the view says it doesn't follow.
  let castWatch = null;
  function watchCast(on) {
    if (!on) { if (castWatch) { castWatch.disconnect(); castWatch = null; } castingNow = false; return; }
    castingNow = casting();
    const b = castBtn();
    if (castWatch || !b || typeof MutationObserver !== 'function') return;
    castWatch = new MutationObserver(() => {
      castingNow = casting();
      if (rate !== 1 && castingNow) setRate(1);
      else if (open) paintSpeed();
      if (active) follow();
    });
    castWatch.observe(b, { attributes: true, attributeFilter: ['class'] });
  }
  function blockReason() {
    return slowPlayBlock({ playingThis: playingShown(), casting: casting(), mixerState: mixer && mixer.state });
  }
  // The pitch flag for the rate: written only when it changes (an element's
  // playing event re-applies the rate).
  const keepFor = () => keep;
  function setPitchFlag(a, want) {
    for (const k of ['preservesPitch', 'mozPreservesPitch', 'webkitPreservesPitch']) {
      if (!(k in a) && k !== 'preservesPitch') continue;     // (a prefixed one only where the browser has it)
      try { if (a[k] !== want) a[k] = want; } catch (_) {}
    }
  }
  function applyRate() {
    const a = Player.audio;
    if (!a) return;
    setPitchFlag(a, pitchKept(rate, keepFor()));
    try { if (a.playbackRate !== rate) a.playbackRate = rate; } catch (_) {}
  }
  function setRate(r, why = '') {
    rate = SLOW_RATES.includes(r) ? r : 1;
    rateKey = rate !== 1 ? tuneKey(Player.currentTrack) : '';
    applyRate();
    if (open) watchCast(true);         // (the cast key may have come after the panel opened)
    paintSpeed(why);
  }
  function paintSpeed(why = '') {
    const block = blockReason();
    for (const b of rateBtns) {
      const r = Number(b.dataset.rate);
      b.setAttribute('aria-pressed', r === rate ? 'true' : 'false');
      const dis = !!block && r !== 1;
      if (dis && document.activeElement === b) rateBtns[0].focus();   // (a disabled key would drop focus to the page)
      b.disabled = dis;
    }
    keepBtn.setAttribute('aria-checked', keep ? 'true' : 'false');
    const kept = rate !== 1 && keepFor();
    const msg = why || (rate === 1 ? (block && shownTrack ? block : '')
      : kept ? `Playing at ${RATE_TEXT[rate]} speed, time-stretched to keep the pitch — not the original sound.`
      : `Playing at ${RATE_TEXT[rate]} speed — ${rate === 0.5 ? 'an octave' : 'two octaves'} lower.`);
    if (speedNote.textContent !== msg) speedNote.textContent = msg;
  }
  rateBtns.forEach((b) => b.addEventListener('click', () => {
    const r = Number(b.dataset.rate);
    if (r !== 1 && blockReason()) { paintSpeed(); return; }
    setRate(r);
  }));
  keepBtn.addEventListener('click', () => {
    keep = !keep;
    try { localStorage.setItem(KEEP_PITCH_KEY, keep ? '1' : '0'); } catch (_) {}
    applyRate();
    paintSpeed();
  });
  // A reload of the element (a seek past what the server has rendered, a
  // stream recovery) puts playbackRate back to 1: set it again for this
  // tune; another tune plays at 1×.
  const reapply = () => {
    if (rate === 1) return;
    const block = slowPlayBlock({ playingThis: true, casting: casting(), mixerState: mixer && mixer.state });
    if (tuneKey(Player.currentTrack) === rateKey && !block) applyRate();
    else setRate(1);
  };
  if (Player.audio) {
    Player.audio.addEventListener('loadedmetadata', reapply);
    Player.audio.addEventListener('playing', reapply);
  }
  if (mixer && typeof mixer.onChange === 'function') {
    mixer.onChange(() => {
      if (rate !== 1 && mixActive(mixer.state)) setRate(1, 'Back to normal speed: voices are muted (Voices tab).');
      else if (open) paintSpeed();
    });
  }

  // ── the panel's events ───────────────────────────────────────────────────
  // The panel's width follows the track it shows, never the tab: wide (in a
  // window of 1200 px and more — css/sidview.css) for a C64 SID tune.
  function setWide() { if (panel) panel.classList.toggle('ti-sv-sid', sidPanelWide(shownTrack)); }
  function setActive(on) {
    active = on;
    if (!on) {
      if (worker) worker.postMessage({ type: 'pause' });
      asked = 0;                      // (shown again: asked again from the playhead)
    } else {
      if (stuck && stuck !== NOT_SHOWN) { stuck = ''; cur = null; }   // (asked for again: try again)
      load();
      lastK = -1;
      follow();
    }
    refreshLoop();
    paintSpeed();
  }
  overlay.addEventListener('trackinfo:render', (e) => {
    open = true;
    shownTrack = e?.detail?.track || null;
    setWide();
    syncTab();
    watchCast(true);
    // (slow play is for the tune the panel shows: another track shown, back to 1×)
    if (rate !== 1 && !playingShown()) setRate(1);
    if (active) { load(); paintSpeed(); }
  });
  overlay.addEventListener('trackinfo:tab', (e) => setActive(e?.detail?.tab === 'piano'));
  overlay.addEventListener('trackinfo:close', () => {
    open = false;
    setActive(false);
    watchCast(false);
    if (rate !== 1) setRate(1);
    stopWorker();
    cur = null; tl = null; loadGen++; loading = false; stuck = ''; endNote = '';
    paintEmpty('');
  });
  Player.on('trackchange', () => {
    const prev = lastPlaying;
    const t = Player.currentTrack || null;
    lastPlaying = t;
    if (rate !== 1 && tuneKey(t) !== rateKey) setRate(1);
    // The panel showed the tune that played and the queue moved on to
    // another SID tune: the panel moves with it (same tab).
    if (active && open && typeof showPlaying === 'function' && shownTrack && prev
        && shownTrack.id === prev.id && t && t.id !== shownTrack.id && !t.station && isC64SidTrack(t)) {
      showPlaying(t);
      return;
    }
    if (active) setTimeout(load, 0);
  });
  Player.on('statechange', () => { if (open) paintSpeed(); });

  return { refresh: load, get rate() { return rate; }, setRate };
}
