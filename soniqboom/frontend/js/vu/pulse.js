// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * vu/pulse.js — the Modern look's meter ("Pulse"): rounded capsules mirrored
 * about a centre line on a canvas, no scale and no numbers but the voice
 * labels.  Silence is a row of dots.  Retro keeps its LED columns and needles
 * (app.js _initVU, player/vu_needles.js, player-styles.css).
 *
 * Two sources:
 *   voices  the VUMR sidecar (vu/vumr.js), read at the playback position
 *   stereo  ordinary audio (MP3, FLAC, MIDI …): the L / R levels of what is
 *           heard (Player.vuTaps()), kept for a few seconds (createLevelHistory)
 *
 * Layout (pulseLayout):
 *   stereo      → what was just heard runs outwards from the middle: the left
 *                 channel to the left, the right one to the right
 *   ≤ 4 voices  → a burst each: now in its middle, older outwards; its name
 *                 (SQ1, TRI … or its number; V1 V2 V3 for a SID) below
 *   5 … 32+     → a capsule each, its height the level; names or numbers
 *                 below — all while they fit, else 1 · 8 · 16 · 24 · 32
 *   a capsule < 2 px wide → one dot per voice, its size the level
 *
 * Position is a dB mapping (−36 … 0 dB → 0 … 1).  No figures: a level means
 * different things per format (a tracker's 0 is the mixer's full scale, a SID
 * voice's the tune's loudest moment), so numbers would mislead.
 *
 * Motion: a capsule per voice attacks within one display frame and falls
 * 40 dB/s; bursts and stereo scroll the levels themselves.  On pause all fall
 * to rest, then the loop stops.  Reduced motion: no animation — the last 2 s'
 * average, read once a second while playing (paused, hidden or off-screen: no
 * timer until kick()).
 *
 * Hover: the voice's full name ("Square 1", else "Voice 2" / "Channel 3 ·
 * left") is the canvas's tooltip.
 *
 * Colours are the --vu-* custom properties of the host (css/app.css: dark and
 * light values).  Pure helpers are exported for tests (tests/js/vu_pulse.test.mjs).
 */
import { shortVoiceName } from './vumr.js';

export const PULSE = {
  DB_RANGE: 36,               // the position scale: −36 dB … 0 dB
  RELEASE_PER_S: 40 / 36,     // 40 dB/s, in position units per second
  FADE_PER_S: 7,              // bursts and stereo: how fast they fall on pause / rise on play
  AVG_S: 2,                   // reduced motion: the window averaged
  RM_FIRST_MS: 400,           // reduced motion, stereo: the first picture waits for a few readings
  RM_REFRESH_MS: 1000,        // reduced motion: one reading per second
  REST: 0.03,                 // below this a capsule is a dot in the rail colour
  WARM_FROM: 0.8,             // the top fifth turns warm → orange
  BURST_MAX: 4,               // up to this many voices: a burst each
  STEP: 5, BAR: 3,            // bursts and stereo: capsule pitch and width, px
  STEREO_RATE: 30,            // capsules per second of history, outwards
  BURST_RATE: 24,
  LABEL_PX: 11,               // Modern's 11 px floor
  LABEL_H: 13,                // the label row
  READ_MS: 50,                // stereo: analyser reads ≤ 20 per second (Firefox: keep the main thread light)
  READ_WINDOW_MS: 52,         // … each of the last 52 ms (player.js sizes the buffers for it): no gap between two
  STEREO_LAG_MS: 70,          // stereo is drawn this far behind the reads, so it interpolates
  NO_TAPS_MS: 4000,           // playing this long without Web Audio: there is no stereo meter
};

/** A linear level 0…1 → its position on the −36…0 dB scale, 0…1. */
export function levelToPos(x) {
  if (!(x > 0)) return 0;
  const p = 1 + 20 * Math.log10(x) / PULSE.DB_RANGE;
  return p <= 0 ? 0 : p >= 1 ? 1 : p;
}

/** Voice ``ch``'s position at ``t`` seconds, interpolated between the 30 Hz
 *  frames (so an onset takes at most one frame to show); 0 before the start. */
export function vumrPositionAt(vumr, ch, t) {
  if (!vumr || !(vumr.frames >= 1) || ch >= vumr.channels || !(t >= 0)) return 0;
  const x = t * vumr.rateHz, last = vumr.frames - 1;
  const i = Math.min(last, Math.floor(x)), f = i === last ? 0 : x - i;
  const a = vumr.samples[i * vumr.channels + ch];
  const b = f ? vumr.samples[(i + 1) * vumr.channels + ch] : a;
  return levelToPos((a + (b - a) * f) / 255);
}

/** Reduced motion: each voice's average position over the ``seconds`` before
 *  ``t`` (the sidecar's frames in that window), into ``out``. */
export function vumrAverage(vumr, t, out, seconds = PULSE.AVG_S) {
  out.fill(0);
  if (!vumr || !(vumr.frames >= 1)) return out;
  const n = Math.min(out.length, vumr.channels);
  const end = Math.min(vumr.frames - 1, Math.max(0, Math.floor((t || 0) * vumr.rateHz)));
  const start = Math.max(0, end - Math.max(1, Math.round(seconds * vumr.rateHz)) + 1);
  for (let fr = start; fr <= end; fr++) {
    for (let ch = 0; ch < n; ch++) out[ch] += levelToPos(vumr.samples[fr * vumr.channels + ch] / 255);
  }
  for (let ch = 0; ch < n; ch++) out[ch] /= end - start + 1;
  return out;
}

/** The last few seconds of two channels' positions: push(ms, l, r) in time
 *  order, at(ch, ms) between them (0 before the first), average(ms, out). */
export function createLevelHistory(size = 256) {
  const ts = new Float64Array(size), v = [new Float32Array(size), new Float32Array(size)];
  let n = 0;                                // pushed so far; the newest at (n − 1) % size
  const idx = (k) => ((n - 1 - k) % size + size) % size;
  const len = () => Math.min(n, size);
  return {
    push(ms, l, r) { if (n && ms <= ts[idx(0)]) return; const i = n % size; ts[i] = ms; v[0][i] = l; v[1][i] = r; n++; },
    clear() { n = 0; },
    get length() { return len(); },
    at(ch, ms) {
      const m = len();
      if (!m) return 0;
      if (ms >= ts[idx(0)]) return v[ch][idx(0)];
      // (binary search: the first k, newest first, not after ``ms``)
      let lo = 0, hi = m;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (ts[idx(mid)] <= ms) hi = mid; else lo = mid + 1; }
      if (lo >= m) return 0;                // before the first reading
      const a = idx(lo), b = idx(lo - 1), d = ts[b] - ts[a];
      return v[ch][a] + (v[ch][b] - v[ch][a]) * (d > 0 ? (ms - ts[a]) / d : 1);
    },
    average(ms, out, seconds = PULSE.AVG_S) {
      out[0] = out[1] = 0;
      let k = 0;
      for (; k < len() && ts[idx(k)] >= ms - seconds * 1000; k++) { out[0] += v[0][idx(k)]; out[1] += v[1][idx(k)]; }
      if (k) { out[0] /= k; out[1] /= k; }
      return out;
    },
  };
}

/** One reading of the two channel analysers into ``hist`` as two points (the
 *  halves of its last READ_WINDOW_MS), the volume setting taken out by ``gain`` (1 / volume; 0 =
 *  muted).  A sine's peak is the scale's 0 dB (RMS × √2).  Returns the buffer
 *  to reuse. */
export function readStereoLevels(taps, hist, gain, now, buf = null) {
  const size = taps.ch[0].fftSize, rate = taps.ch[0].context?.sampleRate || 44100;
  const half = Math.min(size, Math.round(rate * PULSE.READ_WINDOW_MS / 1000)) >> 1, from = size - 2 * half;
  if (!buf || buf.length !== size) buf = new Float32Array(size);
  const pos = [[0, 0], [0, 0]];
  for (let c = 0; c < 2; c++) {
    taps.ch[c].getFloatTimeDomainData(buf);
    for (let h = 0; h < 2; h++) {
      let sum = 0;
      for (let k = from + h * half, e = k + half; k < e; k++) sum += buf[k] * buf[k];
      pos[h][c] = levelToPos(Math.sqrt(2 * sum / half) * gain);
    }
  }
  const ms = half / rate * 1000;
  hist.push(now - 1.5 * ms, pos[0][0], pos[0][1]);
  hist.push(now - 0.5 * ms, pos[1][0], pos[1][1]);
  return buf;
}

/** One display frame of ``dt`` seconds toward ``target`` (positions; null =
 *  at rest, e.g. paused): instant attack, linear release.  Returns whether
 *  anything is still above rest (the loop can stop when it isn't). */
export function stepBallistics(disp, target, dt) {
  let active = false;
  for (let ch = 0; ch < disp.length; ch++) {
    const tg = target ? target[ch] : 0;
    disp[ch] = tg >= disp[ch] ? tg : Math.max(tg, disp[ch] - PULSE.RELEASE_PER_S * dt);
    if (disp[ch] > 0) active = true;
  }
  return active;
}

/** The label of voice ``i``: its short name (SQ1, TRI, NOI …), else its number
 *  — "V1" … when the unnamed voices are a chip's (``unnamed: 'voice'``, a
 *  SID's three), a bare number for a tracker's channels. */
export function voiceLabel(vumr, i, unnamed = 'channel') {
  const name = vumr && vumr.names && vumr.names[i];
  if (name) return shortVoiceName(name);
  return unnamed === 'voice' ? `V${i + 1}` : String(i + 1);
}

/** Voice ``i``'s full name for its tooltip: the sidecar's ("Square 1"), else
 *  "Voice 2" / "Channel 3" (the Voices tab's names for unnamed ones), with the
 *  side it is panned to. */
export function voiceTitle(vumr, i, unnamed = 'channel') {
  const name = (vumr && vumr.names && vumr.names[i]) || `${unnamed === 'voice' ? 'Voice' : 'Channel'} ${i + 1}`;
  const pan = vumr && vumr.pan ? vumr.pan[i] : 0;
  return name + (pan === 1 ? ' · left' : pan === 2 ? ' · right' : '');
}

/** Whether a column carries its label: all of them while ``every`` (they fit),
 *  else 1 and every 8th (1 · 8 · 16 · 24 · 32). */
export function columnLabelShown(i, every) {
  return every || i === 0 || (i + 1) % 8 === 0;
}

/** Where everything goes in a ``w`` × ``h`` px meter of ``n`` voices
 *  (``stereo``: the L / R picture).  ``labels``: the voices' labels;
 *  ``textW(s)``: a label's width, for the fit. */
export function pulseLayout(n, w, h, { stereo = false, labels = null, textW = (s) => s.length * 6 } = {}) {
  const { STEP, BAR, LABEL_H } = PULSE;
  if (stereo) {
    const cx = Math.floor(w / 2), edge = w >= 90 ? 16 : 0;      // (a very narrow well: no L / R)
    return { mode: 'stereo', n: 2, w, h, cx, cy: h / 2, H: h, N: Math.max(1, Math.floor((w / 2 - edge) / STEP)), ends: edge > 0 };
  }
  n = Math.max(1, n | 0);
  labels = labels || Array.from({ length: n }, (_, i) => String(i + 1));
  const labelH = h >= 30 ? LABEL_H : 0, H = h - labelH, cy = H / 2;
  if (n <= PULSE.BURST_MAX) {
    const gap = w >= 160 ? 14 : 8, bw = (w - gap * (n - 1)) / n, N = Math.floor((bw / STEP - 1) / 2);
    if (N >= 2) {
      const cxs = Array.from({ length: n }, (_, c) => Math.floor(c * (bw + gap) + (bw - BAR) / 2) + BAR / 2);
      return { mode: 'bursts', n, w, h, H, cy, labelH, labels, every: true, pitch: bw + gap, bw, gap, N, cxs };
    }
  }
  const pitch = w / n, colW = Math.min(6, Math.floor(pitch * 0.58));
  if (colW < 2) {
    const rows = n <= 32 ? 2 : 4, cols = Math.ceil(n / rows);
    return { mode: 'dots', n, w, h, rows, cols, cell: Math.min(h / rows, w / cols) };
  }
  let every = labels.every((s) => textW(s) + 4 <= pitch);
  if (!every) {                                 // names don't fit: numbers, then every 8th
    labels = labels.map((_, i) => String(i + 1));
    every = textW(labels[n - 1]) + 3 <= pitch;
  }
  return { mode: 'cols', n, w, h, H, cy, labelH, labels, every, pitch, colW };
}

function _capsule(ctx, cx, cy, w, h) {
  const x = cx - w / 2, y = cy - h / 2, r = Math.min(w, h) / 2;
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
  ctx.fill();
}

/** Paint one frame.  ``view``: {level(ch, ago) — a channel's position ``ago``
 *  seconds back (bursts, stereo), disp — the capsules' positions (columns,
 *  dots)}; ``C``: colours {body, warm, hot, rail, label, font}. */
export function drawPulse(ctx, L, view, C) {
  const P = PULSE, n = L.n;
  ctx.globalAlpha = 1;
  ctx.clearRect(0, 0, L.w, L.h);
  if (L.mode === 'dots') {                      // (a very narrow meter)
    const { cell, cols } = L, rMax = Math.max(1, cell / 2 - 0.5), rMin = Math.max(0.7, cell * 0.12);
    const oy = (L.h - L.rows * cell) / 2;
    for (let i = 0; i < n; i++) {
      const cx = (i % cols + 0.5) * cell, cy = oy + (Math.floor(i / cols) + 0.5) * cell, d = view.disp[i];
      const lit = d >= P.REST;
      ctx.fillStyle = !lit ? C.rail : d >= P.WARM_FROM ? C.hot : C.body;
      ctx.beginPath(); ctx.arc(cx, cy, lit ? rMin + (rMax - rMin) * d : rMin + 0.4, 0, Math.PI * 2); ctx.fill();
    }
    return;
  }
  const { cy, H } = L;
  // (the gradient: once per layout and colour set)
  if (!L._g || L._g.C !== C || L._g.ctx !== ctx) {
    const g = ctx.createLinearGradient(0, cy - H / 2, 0, cy + H / 2), e = (1 - P.WARM_FROM) / 2;
    g.addColorStop(0, C.hot); g.addColorStop(e, C.warm);
    g.addColorStop(e, C.body); g.addColorStop(1 - e, C.body);
    g.addColorStop(1 - e, C.warm); g.addColorStop(1, C.hot);
    L._g = { C, ctx, g };
  }
  const cap = (cx, w, v, alpha) => {
    const lit = v >= P.REST;
    ctx.globalAlpha = lit ? alpha : 1;
    ctx.fillStyle = lit ? L._g.g : C.rail;
    _capsule(ctx, cx, cy, w, Math.max(w, v * H));
  };
  if (L.mode === 'stereo') {
    for (let c = 0; c < 2; c++) {
      for (let i = 0; i < L.N; i++) {
        cap(L.cx + (c ? 1 : -1) * (i + 0.5) * P.STEP, P.BAR, view.level(c, i / P.STEREO_RATE), 1 - 0.72 * i / L.N);
      }
    }
  } else if (L.mode === 'bursts') {
    for (let c = 0; c < n; c++) {
      for (let i = 0; i <= L.N; i++) {
        const k = i / L.N, v = view.level(c, i / P.BURST_RATE) * (1 - 0.45 * k), a = 1 - 0.6 * k;
        cap(L.cxs[c] + i * P.STEP, P.BAR, v, a);
        if (i) cap(L.cxs[c] - i * P.STEP, P.BAR, v, a);
      }
    }
  } else {
    for (let c = 0; c < n; c++) cap(Math.round((c + 0.5) * L.pitch - L.colW / 2) + L.colW / 2, L.colW, view.disp[c], 1);
  }
  ctx.globalAlpha = 1;
  ctx.fillStyle = C.label;
  ctx.font = `600 ${P.LABEL_PX}px ${C.font || 'system-ui, sans-serif'}`;
  if (L.mode === 'stereo') {
    if (!L.ends) return;
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left'; ctx.fillText('L', 0, cy + 0.5);
    ctx.textAlign = 'right'; ctx.fillText('R', L.w, cy + 0.5);
    return;
  }
  if (!L.labelH) return;
  ctx.textBaseline = 'alphabetic'; ctx.textAlign = 'center';
  for (let c = 0; c < n; c++) {
    if (!columnLabelShown(c, L.every)) continue;
    const s = L.labels[c], max = L.mode === 'bursts' ? L.bw : L.w;
    const half = Math.min(max, ctx.measureText(s).width) / 2;
    const x = L.mode === 'bursts' ? L.cxs[c] : (c + 0.5) * L.pitch;
    ctx.fillText(s, Math.max(half, Math.min(L.w - half, x)), L.h - 1, max);
  }
}

/** The voice under ``x``, ``y`` (px inside the meter), or −1; −1 in stereo. */
export function voiceUnder(L, x, y) {
  if (!L || L.mode === 'stereo' || x < 0 || y < 0 || x >= L.w || y >= L.h) return -1;
  let i;
  if (L.mode === 'dots') {
    const c = Math.floor(x / L.cell), r = Math.floor((y - (L.h - L.rows * L.cell) / 2) / L.cell);
    if (c >= L.cols || r < 0 || r >= L.rows) return -1;
    i = r * L.cols + c;
  } else i = Math.floor((x + (L.gap || 0) / 2) / L.pitch);
  return i < L.n ? i : -1;
}

const _TOKENS = [['body', '--vu-body'], ['warm', '--vu-warm'], ['hot', '--vu-hot'],
                 ['rail', '--vu-rail'], ['label', '--vu-label']];

/** The meter: a canvas in ``host``, moving while ``playing()``.
 *  Voices: ``vumr``, ``channels`` and ``now()`` (the playback position, s);
 *  ``unnamed``: what an unnamed voice is called — 'voice' (a SID's: V1 …,
 *  "Voice 1") or 'channel' (a tracker's: 1 …, "Channel 1").
 *  Stereo: ``stereo`` = {taps() → Player.vuTaps()'s pair or null, release(),
 *  volume() → the volume setting 0…1, unavailable() — called once when audio
 *  plays but there is nothing to read (no Web Audio)}.
 *  ``reducedMotion``: a MediaQueryList (or null); ``onScreen()``: false pauses
 *  the drawing.  Returns {kick(), resize(), voiceAt(clientX, clientY),
 *  destroy(), state}. */
export function createPulseMeter({ host, vumr = null, channels = 2, now = () => 0, stereo = null, playing,
                                   reducedMotion = null, onScreen = () => true, unnamed = 'channel' }) {
  const doc = host.ownerDocument, win = doc.defaultView;
  const n = stereo ? 2 : Math.max(1, channels | 0);
  const canvas = doc.createElement('canvas');
  canvas.className = 'vu-pulse';
  canvas.setAttribute('aria-hidden', 'true');
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('no 2D canvas');
  host.appendChild(canvas);
  const labels = Array.from({ length: n }, (_, i) => voiceLabel(vumr, i, unnamed));
  const disp = new Float32Array(n), target = new Float32Array(n), avg = new Float32Array(n);
  const hist = stereo ? createLevelHistory() : null;
  let L = null, C = null, raf = 0, rmTimer = 0, last = 0, dead = false, cssW = 0, cssH = 0, tipVoice = -1;
  let amt = playing() ? 1 : 0;                  // bursts / stereo: 0 at rest … 1 playing (made mid-tune: up at once)
  let clock = 0;                                // stereo: the time drawn, ms
  let taps = null, tapBuf = null, lastRead = -Infinity, noTapsSince = 0, reads = 0, gone = false, lastGain = NaN;

  const reduced = () => !!(reducedMotion && reducedMotion.matches);

  // ── Levels ────────────────────────────────────────────────────────────────
  const view = {
    disp,
    level: (c, ago) => amt * (stereo ? hist.at(c, clock - ago * 1000) : vumrPositionAt(vumr, c, now() - ago)),
  };
  const still = { disp: avg, level: (c) => avg[c] };          // reduced motion: the average, unmoving

  function readTaps(ts) {
    if (gone || ts - lastRead < PULSE.READ_MS - 4) return;    // (−4: not every 4th frame instead of every 3rd)
    if (ts - lastRead > 400) hist.clear();      // (a pause, a hidden tab: no ramp across the gap)
    lastRead = ts; reads++;
    if (!taps) taps = stereo.taps();
    if (!taps) {
      // Audio without a Web Audio graph: nothing to read, now or later.
      noTapsSince = noTapsSince || ts;
      if (ts - noTapsSince > PULSE.NO_TAPS_MS) {
        gone = true;
        if (stereo.unavailable) win.setTimeout(() => { if (!dead) stereo.unavailable(); }, 0);
      }
      return;
    }
    // The taps hear the volume setting; take it out (silence stays silence).
    const vol = Number(stereo.volume());
    const gain = vol > 0.001 ? 1 / Math.min(1, vol) : 0;
    // (the setting just moved: these samples are from before and after it — the
    // smaller gain, or turning down would flash a false peak)
    tapBuf = readStereoLevels(taps, hist, lastGain === lastGain ? Math.min(gain, lastGain) : gain, ts, tapBuf);
    lastGain = gain;
  }

  // ── Layout and drawing ────────────────────────────────────────────────────
  function readColors() {
    const cs = win.getComputedStyle(host);
    C = { font: cs.fontFamily };
    for (const [k, v] of _TOKENS) C[k] = cs.getPropertyValue(v).trim() || '#888';
  }
  function layout() {
    // (client sizes, not the bounding box: Track Info opens with a scale()
    // transform that a ResizeObserver never reports the end of)
    const cs = win.getComputedStyle(host);
    cssW = Math.floor(Math.max(0, host.clientWidth - parseFloat(cs.paddingLeft || 0) - parseFloat(cs.paddingRight || 0)));
    cssH = Math.floor(Math.max(0, host.clientHeight - parseFloat(cs.paddingTop || 0) - parseFloat(cs.paddingBottom || 0)));
    const dpr = win.devicePixelRatio || 1;
    canvas.style.width = cssW + 'px'; canvas.style.height = cssH + 'px';
    canvas.width = Math.max(1, Math.round(cssW * dpr)); canvas.height = Math.max(1, Math.round(cssH * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    readColors();
    ctx.font = `600 ${PULSE.LABEL_PX}px ${C.font}`;
    L = pulseLayout(n, cssW, cssH, { stereo: !!stereo, labels, textW: (s) => ctx.measureText(s).width });
    host.dataset.layout = L.mode;
  }
  const paint = (v) => { if (L && cssW && cssH) drawPulse(ctx, L, v, C); };
  const scrolls = () => !!L && (L.mode === 'stereo' || L.mode === 'bursts');

  function frame(ts) {
    raf = 0;
    if (dead) return;
    if (doc.hidden || !onScreen() || reduced()) { last = 0; return; }
    if (last && ts - last < 14) { raf = win.requestAnimationFrame(frame); return; }   // (≤ ~60 Hz on faster displays)
    const dt = last ? Math.min(0.1, Math.max(0, (ts - last) / 1000)) : 1 / 60;
    last = ts;
    const on = playing();
    if (stereo) {
      if (on) { readTaps(ts); clock = ts - PULSE.STEREO_LAG_MS; }      // (paused: the picture stands and falls)
      if (dead) return;
    }
    amt += ((on ? 1 : 0) - amt) * Math.min(1, dt * PULSE.FADE_PER_S);
    if (!on && amt < PULSE.REST) amt = 0;
    if (!stereo && on) { const t = now(); for (let c = 0; c < n; c++) target[c] = vumrPositionAt(vumr, c, t); }
    const falling = stereo ? false : stepBallistics(disp, on ? target : null, dt);
    paint(view);
    if (on || (scrolls() ? amt > 0 : falling)) raf = win.requestAnimationFrame(frame);
    else { last = 0; amt = 0; disp.fill(0); if (hist) hist.clear(); }  // at rest and paused: the loop stops
  }

  // ── Reduced motion ────────────────────────────────────────────────────────
  let rmDrawn = -Infinity;
  function rmDraw(ts) {
    rmDrawn = ts;
    if (!playing()) avg.fill(0);
    else if (stereo) hist.average(ts, avg);
    else vumrAverage(vumr, now(), avg);
    paint(still);
  }
  function rmTick() {
    rmTimer = 0;
    if (dead || !reduced()) return;
    // Hidden or off-screen: no reading and no timer — kick() restarts it on
    // the way back.  Paused: one still at rest, then no timer — play kicks.
    if (doc.hidden || !onScreen()) return;
    const ts = win.performance.now();
    if (stereo && playing()) readTaps(ts);
    if (!playing() || ts - rmDrawn >= PULSE.RM_REFRESH_MS - 20) rmDraw(ts);
    // (stereo: the levels are read in between, so the average has enough of them)
    if (playing()) rmTimer = win.setTimeout(rmTick, stereo ? PULSE.RM_REFRESH_MS / 5 : PULSE.RM_REFRESH_MS);
    else if (hist) hist.clear();
  }

  /** (Re)start the drawing: after a play / pause, the tab or the meter coming
   *  back into view, a reduced-motion switch. */
  function kick() {
    if (dead) return;
    if (reduced()) {
      if (raf) { win.cancelAnimationFrame(raf); raf = 0; }
      disp.fill(0); amt = 0; last = 0;
      if (rmTimer) { win.clearTimeout(rmTimer); rmTimer = 0; }
      rmDrawn = stereo && playing() ? win.performance.now() - PULSE.RM_REFRESH_MS + PULSE.RM_FIRST_MS : -Infinity;
      rmTick();
      return;
    }
    if (rmTimer) { win.clearTimeout(rmTimer); rmTimer = 0; }
    if (!raf && !doc.hidden && onScreen()) { last = 0; raf = win.requestAnimationFrame(frame); }
  }
  const repaint = () => paint(reduced() ? still : view);

  const ro = 'ResizeObserver' in win ? new win.ResizeObserver(() => { layout(); repaint(); }) : null;
  if (ro) ro.observe(host);
  // A devicePixelRatio change (the window moved to another display, a zoom)
  // resizes nothing the observer sees: watch the resolution itself.
  let dprMQ = null;
  const onDpr = () => { if (dead) return; layout(); repaint(); watchDpr(); };
  function unwatchDpr() {
    if (!dprMQ) return;
    if (dprMQ.removeEventListener) dprMQ.removeEventListener('change', onDpr);
    else if (dprMQ.removeListener) dprMQ.removeListener(onDpr);
    dprMQ = null;
  }
  function watchDpr() {
    unwatchDpr();
    if (typeof win.matchMedia !== 'function') return;
    dprMQ = win.matchMedia(`(resolution: ${win.devicePixelRatio || 1}dppx)`);
    if (!dprMQ) return;
    if (dprMQ.addEventListener) dprMQ.addEventListener('change', onDpr);
    else if (dprMQ.addListener) dprMQ.addListener(onDpr);
  }
  watchDpr();
  // Hover: the voice's name as the tooltip (the well's own title — the
  // Voices key's — on a second line).
  function onMove(e) {
    const i = api.voiceAt(e.clientX, e.clientY);
    if (i === tipVoice) return;
    tipVoice = i;
    if (i < 0) { canvas.removeAttribute('title'); return; }
    const keyTitle = host.getAttribute('title');
    canvas.title = voiceTitle(vumr, i, unnamed) + (keyTitle ? '\n' + keyTitle : '');
  }
  function onLeave() { tipVoice = -1; canvas.removeAttribute('title'); }
  canvas.addEventListener('pointermove', onMove);
  canvas.addEventListener('pointerleave', onLeave);
  // A theme switch changes the --vu-* colours.
  const mo = 'MutationObserver' in win
    ? new win.MutationObserver(() => { readColors(); repaint(); }) : null;
  if (mo) mo.observe(doc.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-ui-style'] });
  const onRM = () => kick();
  if (reducedMotion) {
    if (reducedMotion.addEventListener) reducedMotion.addEventListener('change', onRM);
    else if (reducedMotion.addListener) reducedMotion.addListener(onRM);
  }

  layout();
  // (connect now: an analyser read right after connecting returns silence)
  if (stereo) taps = stereo.taps();
  paint(view);

  const api = {
    kick,
    resize() { layout(); repaint(); },
    /** The voice under a pointer, or −1 (always, in stereo). */
    voiceAt(clientX, clientY) {
      const r = canvas.getBoundingClientRect();
      return voiceUnder(L, clientX - r.left, clientY - r.top);
    },
    destroy() {
      if (dead) return;
      dead = true;
      if (raf) win.cancelAnimationFrame(raf);
      if (rmTimer) win.clearTimeout(rmTimer);
      raf = 0; rmTimer = 0;
      if (stereo) stereo.release();
      taps = null;
      if (ro) ro.disconnect();
      if (mo) mo.disconnect();
      unwatchDpr();
      canvas.removeEventListener('pointermove', onMove);
      canvas.removeEventListener('pointerleave', onLeave);
      if (reducedMotion) {
        if (reducedMotion.removeEventListener) reducedMotion.removeEventListener('change', onRM);
        else if (reducedMotion.removeListener) reducedMotion.removeListener(onRM);
      }
      canvas.remove();
      delete host.dataset.layout;
    },
    get state() {
      const v = reduced() ? still : view;
      const levels = scrolls() ? Array.from({ length: n }, (_, c) => v.level(c, 0)) : Array.from(v.disp);
      return { mode: L && L.mode, layout: L, levels, amt, running: !!raf, rm: !!rmTimer, reads, taps: !!taps, cssW, cssH };
    },
  };
  kick();
  return api;
}
