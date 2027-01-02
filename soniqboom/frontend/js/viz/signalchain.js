// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * viz/signalchain.js — decode-pipeline visualization for the Track Info modal.
 *
 * Structural (NOT audio-reactive) so it never competes with the VU/waveform.
 * Shows the per-format decode chain for the playing track — e.g.
 * SID → libsidplay → PCM → ReplayGain → WebAudio → 🔊 — with the active
 * stage pulsing as a signal dot flows through.  Driven by the current
 * format + whether playback is active, via an accessor the caller passes.
 */
import { registerViz, svgEl, clamp, textPx } from './engine.js';
import { TRACKER_FORMAT_NAMES, XMP_FORMAT_NAMES } from '../utils.js';

const VB_W = 440, VB_H = 120;

// Per-format decode chains.  Renderer names match the real backend dispatch
// (libsidplay / libopenmpt / ffmpeg / libgme).
const CHAINS = {
  SID:   ['SID', 'libsidplay', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  MOD:   ['MOD', 'libopenmpt', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  XM:    ['XM', 'libopenmpt', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  IT:    ['IT', 'libopenmpt', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  S3M:   ['S3M', 'libopenmpt', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  // HivelyTracker (.hvl) and AHX (.ahx) are NOT decoded by libopenmpt —
  // .hvl uses the bundled HivelyTracker replay (hvl2wav), .ahx uses uade123.
  HVL:   ['HVL', 'hvl2wav', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  AHX:   ['AHX', 'uade123', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  FLAC:  ['FLAC', 'ffmpeg', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  ALAC:  ['ALAC', 'ffmpeg', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  MP3:   ['MP3', 'decode', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  DSF:   ['DSF', 'ffmpeg DSD', 'PCM 24b', 'ReplayGain', 'WebAudio', '🔊'],
  DFF:   ['DFF', 'ffmpeg DSD', 'PCM 24b', 'ReplayGain', 'WebAudio', '🔊'],
  NSF:   ['NSF', 'libgme', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  SPC:   ['SPC', 'libgme', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
  MIDI:  ['MIDI', 'fluidsynth', 'PCM', 'ReplayGain', 'WebAudio', '🔊'],
};
const TRACKER = new Set(['MOD', 'XM', 'IT', 'S3M', 'MPTM', 'MTM', 'UMX',
  ...[...TRACKER_FORMAT_NAMES].map(n => n.toUpperCase())]);   // (libopenmpt's)
const XMP = new Set([...XMP_FORMAT_NAMES].map(n => n.toUpperCase()));

// The server's renderer key (Track Info's /extended ``renderer``) → its label
// in the chain; a key not listed shows as itself (xmprender, mdxrender …).
const ENGINE_LABELS = {
  openmpt123: 'libopenmpt', sidplayfp: 'libsidplay', gme: 'libgme', zxtune123: 'ZXTune',
  'furnace-headless': 'Furnace', furnace: 'Furnace',
};

/**
 * The decode chain of a track: ``renderer`` (the server's key for the engine
 * that plays it, when known) decides the engine stage — its own label, the
 * file's suffix (``ext``) as the source; without it the chain is guessed
 * from the format name.
 */
function chainFor(fmt, renderer, ext) {
  if (renderer) {
    const engine = ENGINE_LABELS[renderer] || renderer;
    const src = String(ext || fmt || 'audio').replace(/^\./, '').toUpperCase();
    return [src, engine, 'PCM', 'ReplayGain', 'WebAudio', '🔊'];
  }
  const F = String(fmt || '').toUpperCase();
  if (CHAINS[F]) return CHAINS[F];
  if (F.includes('SID')) return CHAINS.SID;
  // HivelyTracker / AHX must be checked BEFORE the generic TRACKER fallback —
  // "HivelyTracker" contains "TRACKER" but is decoded by hvl2wav, not libopenmpt.
  if (F === 'HIVELYTRACKER' || F.includes('HIVELY') || F === 'HVL') return CHAINS.HVL;
  if (F === 'AHX' || F === 'THX' || F.includes('ABYSS')) return CHAINS.AHX;
  if (TRACKER.has(F)) return CHAINS.MOD;
  if (XMP.has(F)) return [F, 'xmprender', 'PCM', 'ReplayGain', 'WebAudio', '🔊'];
  if (F.includes('FLAC')) return CHAINS.FLAC;
  if (F.includes('DSD') || F.includes('DSF') || F.includes('DFF')) return CHAINS.DSF;
  if (F.includes('MIDI') || F === 'MID') return CHAINS.MIDI;
  // Generic lossy fallback.
  return [F || 'audio', 'decode', 'PCM', 'ReplayGain', 'WebAudio', '🔊'];
}

/**
 * Mount the signal chain into ``host``.
 * @param {HTMLElement} host
 * @param {() => {format: string, renderer?: string, ext?: string, playing: boolean}} getState
 * @returns {{ unregister: ()=>void, rebuild: ()=>void }}
 */
export function mountSignalChain(host, getState) {
  host.classList.add('viz-signal-chain');
  const svg = svgEl('svg', {
    viewBox: `0 0 ${VB_W} ${VB_H}`,
    preserveAspectRatio: 'xMidYMid meet',
    'aria-hidden': 'true',
  });
  host.appendChild(svg);

  // A11y: a real ordered-list mirror for screen readers (SVG is decorative).
  const ol = document.createElement('ol');
  ol.className = 'viz-sr-only';
  host.appendChild(ol);

  let nodes = [];
  let curFmt = null;
  let t = 0;

  // Retro hi-fi: the 440 × 120 drawing, scaled to the host.  Modern: drawn at
  // the host's own size, so its names are 11 px on screen (Modern's floor),
  // each box as wide as its name (up to the room it has).
  const modern = () => textPx(1) !== 1;
  // (its layout size — not getBoundingClientRect, which an opening panel's
  // scale transition shrinks for a moment)
  const box = () => [Math.round(svg.clientWidth || 0), Math.round(svg.clientHeight || 0)];
  // (hidden — no box — keeps the drawing it has)
  const sizeKey = () => {
    if (!modern()) return 'r';
    const [w, h] = box();
    return w > 0 && h > 0 ? `m${w}x${h}` : (curFmt || '').split('|').pop();
  };
  const keyOf = st => `${st.format || ''}|${st.renderer || ''}|${st.ext || ''}|${sizeKey()}`;

  function render(st) {
    curFmt = keyOf(st);
    svg.textContent = '';
    ol.textContent = '';
    const steps = chainFor(st.format, st.renderer, st.ext);
    const n = steps.length;
    const [bw0, bh0] = box();
    const m = modern() && bw0 > 0 && bh0 > 0;
    const vbW = m ? Math.max(120, bw0) : VB_W;
    const vbH = m ? Math.max(60, bh0) : VB_H;
    svg.setAttribute('viewBox', `0 0 ${vbW} ${vbH}`);
    // (Modern: the speaker takes only its circle's room, the names the rest)
    const pad = m ? 6 : 26, outW = m ? 46 : 0;
    const gapw = m ? (vbW - pad * 2 - outW) / Math.max(1, n - 1) : (vbW - pad * 2) / n;
    const xOf = (i) => (m && i === n - 1 ? pad + gapw * i + outW / 2 : pad + gapw * i + gapw / 2);
    nodes = steps.map((label, i) => {
      const cx = xOf(i);
      const cy = vbH / 2;
      const isOut = i === n - 1;
      if (i < n - 1) {
        const nx = xOf(i + 1);
        svg.appendChild(svgEl('line', {
          x1: cx + 24, y1: cy, x2: nx - 24, y2: cy,
          stroke: '#243043', 'stroke-width': 1.6,
        }));
      }
      const g = svgEl('g');
      const shape = isOut
        ? svgEl('circle', { cx, cy, r: 20, class: 'viz-node' })
        : svgEl('rect', { x: cx - 28, y: cy - 20, width: 56, height: 40, rx: 9, class: 'viz-node' });
      const tx = svgEl('text', {
        x: cx, y: isOut ? cy + 7 : cy + 4, 'text-anchor': 'middle',
        class: 'viz-node-label',
      });
      tx.textContent = isOut ? '🔊' : label;
      if (isOut) tx.setAttribute('style', 'font-size:17px');
      else if (m) tx.setAttribute('style', 'font-size:11px');
      else if (label.length > 9) tx.setAttribute('style', 'font-size:9px');
      g.append(shape, tx);
      svg.appendChild(g);
      if (m && !isOut) {
        // the box fits its name; a name wider than the room is drawn narrower
        const room = Math.max(24, gapw - 4), fit = room - 8;
        let w = 0;
        try { w = tx.getComputedTextLength(); } catch (_) { w = 0; }
        if (w > fit) { tx.setAttribute('textLength', String(fit)); tx.setAttribute('lengthAdjust', 'spacingAndGlyphs'); w = fit; }
        const bw = Math.min(room, Math.max(56, w + 14));
        shape.setAttribute('x', String(cx - bw / 2));
        shape.setAttribute('width', String(bw));
      }
      const li = document.createElement('li');
      li.textContent = label;
      ol.appendChild(li);
      return { shape, cx, cy };
    });
    ol.setAttribute('aria-label', 'Decode pipeline: ' + steps.join(' → '));
  }

  render(getState());
  // (Modern draws at the box's own size: a new size, a new drawing)
  const ro = typeof ResizeObserver === 'function'
    ? new ResizeObserver(() => { const st = getState(); if (keyOf(st) !== curFmt) render(st); })
    : null;
  if (ro) ro.observe(svg);

  const ctl = registerViz({
    // trackinfo.js owns this embed's visibility: it hides the whole
    // #ti-section-signal wrapper (header + this host) when the now-playing
    // group is off and unregisters/re-mounts on toggle.  So the engine must
    // NOT also hide the host — doing so left the host stuck hidden after a
    // re-mount (the old entry that hid it is gone, the new one never knows).
    // hideWhenOff:false → the engine only freezes; trackinfo does the hiding.
    host, group: 'nowPlaying', fps: 20, hideWhenOff: false,
    draw(dt) {
      const st = getState();
      if (keyOf(st) !== curFmt) render(st);
      if (!nodes.length) return;
      // Only flow while playing; when paused, light the output stage.
      const steps = nodes.length;
      if (!st.playing) {
        nodes.forEach((node, i) => node.shape.classList.toggle('active', i === steps - 1));
        [...svg.querySelectorAll('circle.viz-sig')].forEach(c => c.remove());
        return;
      }
      t += dt;
      const cycle = 2600, per = cycle / steps;
      const active = Math.floor((t % cycle) / per);
      nodes.forEach((node, i) => node.shape.classList.toggle('active', i === active));
      const localU = ((t % cycle) % per) / per;
      [...svg.querySelectorAll('circle.viz-sig')].forEach(c => c.remove());
      if (active < steps - 1) {
        const a = nodes[active], b = nodes[active + 1];
        const sx = a.cx + (b.cx - a.cx) * clamp(localU, 0, 1);
        svg.appendChild(svgEl('circle', {
          class: 'viz-sig', cx: sx, cy: a.cy, r: 4,
          fill: 'var(--viz-res, #74e09a)',
          filter: 'drop-shadow(0 0 6px var(--viz-res, #74e09a))',
        }));
      }
    },
    freeze() {
      // Static frame: output stage lit, no flowing dot.
      if (!nodes.length) render(getState());
      nodes.forEach((node, i) => node.shape.classList.toggle('active', i === nodes.length - 1));
      [...svg.querySelectorAll('circle.viz-sig')].forEach(c => c.remove());
    },
  });

  return {
    unregister() { if (ro) ro.disconnect(); ctl.unregister(); },
    rebuild() { render(getState()); ctl.refresh(); },
  };
}
