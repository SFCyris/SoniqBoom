// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * player/live_wave.js — the player bar's waveform for a station.
 *
 * A file track gets its whole-file waveform in #waveform-canvas (app.js
 * _fetchWaveform / _drawWaveform).  A station has no file, so this draws a
 * scrolling one in the same canvas from the live signal: every ~60 ms
 * (TICK_MS, ≈16 Hz, on the clock: a timer that runs late — Firefox stretches a
 * 15 ms interval to ~19 ms — still makes 16–17 bars a second) a bar is the peak
 * of the reads of the analyser's time-domain window since the last bar (one
 * every READ_MS; its fftSize of 256 is ~5 ms of audio, so one read a bar would
 * sample only a sliver of it); the newest enters at the right and older bars
 * move left.  The look is the
 * file waveform's: LIVE_BARS bars with its geometry, its √ curve, its played
 * colour (--pb-wave-on on #player-bar: the accent in Modern, amber on the LCD
 * glass in Retro hi-fi), dimmed (DIM_ALPHA); the LIVE badge and the ticker
 * over it sit on plates of the bar's glass (#player-bar.live-wave, set while
 * bars are drawn: css/app.css, css/player-styles.css; without it the bar
 * looks as before — Retro's VFD window, the LIVE pulse).
 *
 * The audio is read from Player.analyser, the node the Stations view's scope
 * reads (stations/live.js — the same peak, peakOf(), and the same auto-scale
 * envelope, createPeakEnvelope()); nothing is added to the audio graph.
 *
 * The loop runs only while a station is the now-playing item, its audio plays
 * (not paused, not waiting for data), the page is visible, Visualizations (now
 * playing) are on and motion is not reduced.  Paused / buffering / stopped:
 * the bars are cleared (flat), not frozen mid-spike.  Visualizations off: the
 * canvas stays blank.  Reduced motion: freeze, don't hide — a strip's worth of
 * reads (one bar each, ~3 s) is gathered without drawing, painted once, and
 * then stays still (repainted after anything that clears the canvas: a song
 * title or cover update, which re-runs app.js's trackchange, a resize, a look
 * change).  A tab back from hidden starts a fresh strip.  Leaving
 * the station stops everything and clears what was drawn, so the file
 * waveform path finds the canvas as before.  No analyser, or silence (Cast /
 * a multiroom follower: no local audio): no bars.
 */

export const LIVE_BARS = 200;        // the file waveform's point count (api/tracks.py points=200)
export const TICK_MS = 60;           // ≈16.7 Hz: one new bar per tick
export const READS_PER_BAR = 4;      // analyser reads per bar (every READ_MS, on time); the bar is their peak
export const READ_MS = TICK_MS / READS_PER_BAR;
export const DIM_ALPHA = 0.5;        // the bars under the LIVE badge + ticker
export const FROZEN_BARS = LIVE_BARS;  // reduced motion: one read per bar, the whole strip for the still frame
// The level → bar scale.  A file waveform is normalised to its loudest point;
// a stream has no "whole", so each bar is scaled to the recent peak
// (stations/live.js's Retro trace auto-scale: attack at once, release over
// RELEASE_S), lifted by at most MAX_GAIN, under FLOOR it is silence.
export const RELEASE_S = 3;
export const MAX_GAIN = 4;
export const FILL = 1;
export const FLOOR = 2 / 128;        // ≈ −36 dBFS (2 analyser byte steps): hiss / a muted element draws nothing

/** Peak of an analyser byte time-domain frame (128 = 0), 0…1. */
export function peakOf(td) {
  if (!td || !td.length) return 0;
  let peak = 0;
  for (let i = 0; i < td.length; i++) {
    const d = td[i] > 128 ? td[i] - 128 : 128 - td[i];
    if (d > peak) peak = d;
  }
  return Math.min(1, peak / 128);
}

/**
 * Peak hold with an exponential release: ``feed(v)`` returns the envelope
 * after ``v`` (attack at once).  ``now`` is injectable for tests.
 */
export function createPeakEnvelope({ releaseS = RELEASE_S, now = () => performance.now() } = {}) {
  let value = 0, at = null;            // (null: never fed)
  return {
    feed(v) {
      const t = now();
      const dt = at === null ? 0 : Math.max(0, t - at) / 1000;
      at = t;
      const held = value * Math.exp(-dt / releaseS);
      value = v > held ? v : held;
      return value;
    },
    reset() { value = 0; at = null; },
    get value() { return value; },
  };
}

/** One bar's height 0…1 from a raw peak and the envelope: scaled, floored, √. */
export function barLevel(peak, env, { fill = FILL, maxGain = MAX_GAIN, floor = FLOOR } = {}) {
  if (!(peak > floor)) return 0;
  const gain = Math.min(maxGain, fill / Math.max(env, 1e-3));
  return Math.sqrt(Math.max(0, Math.min(1, peak * gain)));
}

/** Fixed-size ring of bar levels; ``at(0)`` is the newest. */
export function createLevelRing(n = LIVE_BARS) {
  const buf = new Float32Array(n);
  let head = 0, len = 0;
  return {
    push(v) { buf[head] = v; head = (head + 1) % n; if (len < n) len++; },
    at(k) { return k < len ? buf[(head - 1 - k + n) % n] : 0; },
    clear() { len = 0; head = 0; },
    get length() { return len; },
    get size() { return n; },
  };
}

/**
 * Draw the ring as the file waveform's bars: ``bars`` slots across ``w``
 * (barW = w/bars − 0.5, the gap shares the rest), each centred on the middle
 * line, ``level · 0.85h`` tall, the newest in the right-most slot.  Bars under
 * 1 px are skipped, as in _drawWaveform.  Returns the number of bars drawn.
 */
export function drawBars(g, ring, w, h, color, alpha = DIM_ALPHA, bars = LIVE_BARS) {
  g.clearRect(0, 0, w, h);
  if (!ring.length) return 0;
  const barW = Math.max(1, w / bars - 0.5);
  const gap = (w - barW * bars) / bars;
  const stride = barW + gap;
  const halfH = h * 0.85, yMid = h / 2;
  const prevAlpha = g.globalAlpha;
  g.globalAlpha = alpha;
  g.fillStyle = color;
  let drawn = 0;
  const n = Math.min(bars, ring.length);
  for (let k = 0; k < n; k++) {
    const barH = ring.at(k) * halfH;
    if (barH < 1) continue;
    g.fillRect((bars - 1 - k) * stride, yMid - barH / 2, barW, barH);
    drawn++;
  }
  g.globalAlpha = prevAlpha;
  return drawn;
}

/**
 * @param {object} o
 * @param {HTMLCanvasElement} o.canvas  #waveform-canvas (app.js sets its size + DPR transform)
 * @param {HTMLElement} o.bar           #player-bar (colour source; gets .live-wave while shown)
 * @param {object} o.player             Player (analyser, audio, playing, stationMode, currentTrack, on)
 * @param {() => boolean} o.vizOn       the now-playing Visualizations gate (app.js _nowPlayingVizOn)
 * @param {() => void} [o.place]        size / place the canvas over the seek row (app.js _resizeWaveformCanvas)
 * @param {() => boolean} [o.reducedMotion]
 * @param {() => number} [o.now]       clock in ms (tests)
 */
export function createLiveWave({ canvas, bar, player, vizOn, place = null, reducedMotion = null,
                                 now = () => performance.now() }) {
  const g = canvas ? canvas.getContext('2d') : null;
  const rm = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  const reduced = reducedMotion || (() => !!(rm && rm.matches));
  const ring = createLevelRing(LIVE_BARS);
  const env = createPeakEnvelope();
  const stats = { ticks: 0, reads: 0, paints: 0, drawn: 0 };
  let timer = 0;          // the read interval (the loop)
  let barPeak = 0, nextBar = 0;   // the peak of the reads since the last bar; when the next is due
  let mode = 'off';       // 'off' | 'live' | 'frozen' (reduced motion: gathering, then still)
  let frozenDone = false; // reduced motion: the still frame is up
  let shown = false;      // the bar carries .live-wave (bars are being drawn)
  let waiting = false;    // the element waits for data (buffering)
  let td = null;
  let color = null;
  let sid = null;         // the station the ring belongs to
  let painted = false;    // something of ours is on the canvas

  const station = () => {
    const t = player.currentTrack;
    return !!(player.stationMode && t && t.station);
  };

  function _color() {
    if (color) return color;
    const cs = getComputedStyle(bar || document.documentElement);
    color = (cs.getPropertyValue('--pb-wave-on') || '').trim()
      || getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()
      || '#f0722a';
    return color;
  }

  function _size() {
    const w = parseFloat(canvas.style.width) || 0;
    const h = parseFloat(canvas.style.height) || 0;
    return { w, h };
  }

  function _paint() {
    if (!g) return;
    let { w, h } = _size();
    if ((!w || !h) && place) { place(); ({ w, h } = _size()); }
    if (!w || !h) return;
    stats.paints++;
    stats.drawn = drawBars(g, ring, w, h, _color());
    painted = true;
  }

  function _blank() {
    if (g && painted) {
      const { w, h } = _size();
      g.clearRect(0, 0, w || canvas.width, h || canvas.height);
    }
    painted = false;
    stats.drawn = 0;
  }

  /** The raw peak of the analyser's current window (0: no analyser). */
  function _read() {
    const an = player.analyser;
    if (!an) return 0;
    if (!td || td.length !== an.fftSize) td = new Uint8Array(an.fftSize);
    an.getByteTimeDomainData(td);
    return peakOf(td);
  }

  function _pushBar(p) {
    stats.ticks++;
    ring.push(barLevel(p, env.feed(p)));
  }

  function _tick() {
    stats.reads++;
    const p = _read();
    if (mode === 'frozen') {            // one read a bar: the still frame fills in ~3 s
      _pushBar(p);
      if (ring.length >= FROZEN_BARS) { _stopTimer(); frozenDone = true; _sync(); _paint(); }
      return;
    }
    if (p > barPeak) barPeak = p;
    const t = now();
    if (t < nextBar) return;
    // Due: one bar; the next one TICK_MS after this one was due (a late timer
    // catches up), unless the loop fell far behind (a busy or throttled page).
    nextBar = t - nextBar > TICK_MS ? t + TICK_MS : nextBar + TICK_MS;
    _pushBar(barPeak);
    barPeak = 0;
    _paint();
  }

  function _start() {
    barPeak = 0; nextBar = now() + TICK_MS;
    if (place && !_size().w) place();   // (the canvas placed before the glass shows)
    timer = setInterval(_tick, READ_MS);
  }

  function _stopTimer() { if (timer) { clearInterval(timer); timer = 0; } }

  function _flat() {
    _stopTimer();
    ring.clear();
    env.reset();
    frozenDone = false;
    _blank();
  }

  // .live-wave (the plates, Retro's glass in place of its VFD window, the LIVE
  // badge holding still) only while bars are drawn.
  function _sync() {
    const on = (mode === 'live' && !!timer) || (mode === 'frozen' && frozenDone);
    if (on === shown) return;
    shown = on;
    if (bar) bar.classList.toggle('live-wave', on);
  }

  /** Decide what runs now (called on every relevant change). */
  function evaluate() { _evaluate(); _sync(); }
  function _evaluate() {
    const st = station();
    const viz = st && vizOn();
    if (!st) { sid = null; mode = 'off'; _flat(); return; }
    const t = player.currentTrack;
    const nowSid = (player.station && player.station.sid) || (t && t.sid) || null;
    if (nowSid !== sid) { sid = nowSid; _flat(); }   // a new station starts empty
    const playing = !!player.playing && !waiting;
    if (!viz || !playing) { mode = 'off'; _flat(); return; }
    if (document.hidden) {               // resumes on return: a fresh strip (the still frame stays)
      if (mode === 'live') _flat(); else _stopTimer();
      mode = 'off';
      return;
    }
    if (reduced()) {
      if (mode === 'live') { _stopTimer(); ring.clear(); env.reset(); frozenDone = false; }
      mode = 'frozen';
      if (frozenDone) { _paint(); return; }          // the still frame stays (a repaint keeps it)
      if (!timer) { ring.clear(); env.reset(); _blank(); _start(); }
      return;
    }
    if (mode === 'frozen') { _stopTimer(); frozenDone = false; ring.clear(); env.reset(); }
    mode = 'live';
    if (!timer) _start();
  }

  /** Repaint what is shown (a resize / look change cleared the canvas). */
  function repaint() {
    if (!station() || !vizOn()) return;
    if (mode === 'live' || (mode === 'frozen' && frozenDone)) _paint();
  }

  // ── Wiring ────────────────────────────────────────────────────────────────
  // app.js's own trackchange handler — registered after this one — clears the
  // canvas (_fetchWaveform), also for a station's song title / cover update:
  // what is shown comes back in the next frame.
  player.on('trackchange', () => { evaluate(); requestAnimationFrame(repaint); });
  player.on('statechange', evaluate);
  const a = player.audio;
  if (a && a.addEventListener) {
    a.addEventListener('waiting', () => { waiting = true; evaluate(); });
    a.addEventListener('stalled', () => { if (a.readyState < 3) { waiting = true; evaluate(); } });
    a.addEventListener('emptied', () => { waiting = true; evaluate(); });
    for (const ev of ['playing', 'canplay']) a.addEventListener(ev, () => { if (!a.paused) { waiting = false; evaluate(); } });
    for (const ev of ['play', 'pause', 'ended']) a.addEventListener(ev, evaluate);
  }
  document.addEventListener('visibilitychange', evaluate);
  window.addEventListener('sb:viz-settings', evaluate);
  if (rm) { try { rm.addEventListener('change', evaluate); } catch (_) { rm.addListener?.(evaluate); } }
  // A look / theme change re-reads the colour; app.js re-sizes the canvas on
  // the same change (clearing it) a frame earlier, so repaint after it.
  new MutationObserver(() => { color = null; requestAnimationFrame(repaint); })
    .observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-ui-style'] });
  // (repainting in the next frame, not inside the observer: a first paint may
  // place the canvas, which would resize it within its own notification)
  if (canvas && window.ResizeObserver) new ResizeObserver(() => requestAnimationFrame(repaint)).observe(canvas);
  // (app.js re-sizes the canvas on a window resize in a frame of its own, which
  // clears it even when its CSS box — all the observer sees — stays the same)
  window.addEventListener('resize', () => requestAnimationFrame(() => requestAnimationFrame(repaint)));

  return {
    evaluate, repaint,
    get running() { return !!timer; },
    get mode() { return mode; },
    get shown() { return shown; },
    get bars() { return ring.length; },
    get stats() { return { ...stats }; },
    resetStats() { stats.ticks = 0; stats.reads = 0; stats.paints = 0; stats.drawn = 0; },
  };
}
