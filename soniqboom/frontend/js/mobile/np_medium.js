// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * np_medium.js — the medium the phone's Now Playing deck shows (Retro hi-fi):
 * a cassette for ordinary music (CD rips included), radio and anything
 * unclassified; for retro music the medium of its machine:
 *
 *   floppy525  5¼-inch floppy   C64 (SID), Atari 8-bit (SAP), PC / DOS AdLib,
 *                                X68000 (MDX), PC-98 (S98), Sierra AGI
 *   disk3      3-inch disk       ZX Spectrum (+3) / Amstrad CPC AY tunes (zxtune)
 *   floppy35   3½-inch DD disk   Amiga (modules, uade, AHX / HVL), Atari ST
 *                                (SNDH, YM, SC68), PC trackers, MSX (MGSDRV),
 *                                SAM Coupé, Archimedes, DOS game MIDI
 *   cart       game cartridge    NES, SNES, Game Boy / GBA / DS, Mega Drive,
 *                                PC Engine (a card), N64, MSX ROM (KSS)
 *   cd         compact disc      PlayStation (PSF), PlayStation 2 (PSF2),
 *                                Saturn (SSF), Dreamcast (DSF) — label side up
 *                                in an open tray, the pickup's sled beside it
 *
 * ``mediumFor(track)`` → { medium, variant, tone, platform, cap, tracks, first }
 * (one frozen object per kind, memoised on the track as artPlaceholderEmoji
 * is).  ``mediumMarkup(m)`` draws it (inline SVG for what stands still, plain
 * elements for what moves — css/mobile-visuals.css animates them);
 * ``mediumArtBox(m)`` is where the cover sits (the label), in % of the stage;
 * ``mediumCounter(medium, variant, pos)`` is the deck counter for a disk (the
 * head's track), a cartridge (a ROM bank) or a CD (its track; the pickup's
 * radius and the disc's speed) — null for the cassette, whose counter counts
 * tape.  The platform is printed as plain text only: no logo,
 * no trademark, generic shapes (as core/gen_cover.py).  The stage is the
 * cassette's: 160 × 100 units, the deck's 1.6 : 1 (mobile-visuals.css sizes it).
 */
import { TRACKER_FORMAT_NAMES, XMP_FORMAT_NAMES, ADLIB_FORMAT_NAMES, ZX_FORMAT_NAMES,
         GAME_MIDI_FORMAT_NAMES, isUadeAmigaTrack } from '../utils.js';

const K = (medium, variant, platform, extra = {}) =>
  Object.freeze({ medium, variant, tone: extra.tone || variant, platform,
                  cap: extra.cap || '', dens: extra.dens || 'DOUBLE DENSITY',
                  tracks: extra.tracks || 0, first: extra.first || 0 });

export const CASSETTE = K('cassette', '', '');
const C64    = K('floppy525', 'c64', 'C64', { cap: '170 KB', tracks: 35, first: 1 });
const ATARI8 = K('floppy525', 'atari8', 'ATARI 8-BIT', { cap: '130 KB', tracks: 40 });
const DOS525 = K('floppy525', 'dos', 'PC', { cap: '360 KB', tracks: 40 });
const X68K   = K('floppy525', 'x68000', 'X68000', { cap: '1.2 MB', tracks: 77, dens: 'HIGH DENSITY' });
const PC98   = K('floppy525', 'pc98', 'PC-98', { cap: '1.2 MB', tracks: 77, dens: 'HIGH DENSITY' });
const ZX3    = K('disk3', 'zx', 'ZX SPECTRUM', { cap: '173 KB', tracks: 40 });
const CPC3   = K('disk3', 'cpc', 'CPC', { cap: '178 KB', tracks: 40 });
const AMIGA  = K('floppy35', 'amiga', 'AMIGA', { cap: '880 KB', tracks: 80 });
const ST     = K('floppy35', 'st', 'ATARI ST', { cap: '720 KB', tracks: 80 });
const FALCON = K('floppy35', 'falcon', 'ATARI FALCON', { cap: '720 KB', tracks: 80 });
const PC35   = K('floppy35', 'pc', 'PC', { cap: '720 KB', tracks: 80 });
const MSX35  = K('floppy35', 'msx', 'MSX', { cap: '720 KB', tracks: 80 });
const SAM35  = K('floppy35', 'sam', 'SAM COUPE', { cap: '800 KB', tracks: 80 });
const ACORN  = K('floppy35', 'acorn', 'ARCHIMEDES', { cap: '800 KB', tracks: 80 });
const NES    = K('cart', 'tall8', 'NES', { tone: 'nes' });
const MSXROM = K('cart', 'tall8', 'MSX', { tone: 'msx' });
const SNES   = K('cart', 'round16', 'SNES', { tone: 'snes' });
const N64    = K('cart', 'round16', 'N64', { tone: 'n64' });
const MD     = K('cart', 'black16', 'MEGA DRIVE', { tone: 'md' });
const VGM    = K('cart', 'black16', 'VGM', { tone: 'md' });
const CHIP   = K('cart', 'black16', 'CHIP', { tone: 'chip' });
const GB     = K('cart', 'portable', 'GAME BOY', { tone: 'gb' });
const GBA    = K('cart', 'portable', 'GBA', { tone: 'gba' });
const NDS    = K('cart', 'portable', 'DS', { tone: 'nds' });
const PCE    = K('cart', 'card', 'PC ENGINE', { tone: 'pce' });
// (generic discs: a plain black one, plain silver ones — no system's printed
// trade dress, its logo or its label art)
const PSX    = K('cd', 'psx', 'PLAYSTATION', { tone: 'black' });
const PS2    = K('cd', 'ps2', 'PLAYSTATION 2', { tone: 'silver' });
const SATURN = K('cd', 'saturn', 'SATURN', { tone: 'silver' });
const DC     = K('cd', 'dreamcast', 'DREAMCAST', { tone: 'silver' });

// Format names (metadata.py FORMAT_NAMES, utils.js sets) → medium.
const BY_FORMAT = new Map([
  ['SID', C64], ['PSID', C64], ['RSID', C64], ['GoatTracker', C64], ['C64 Sidplayer', C64],
  ['SAP', ATARI8], ['MDX', X68K], ['S98', PC98],
  ['AY', ZX3], ['AYC (Amstrad CPC)', CPC3], ['E-Tracker (SAM Coupé)', SAM35],
  ['SNDH', ST], ['YM', ST], ['SC68', ST], ['MGSDRV', MSX35], ['V2M', PC35], ['Amiga', AMIGA],
  ['NSF', NES], ['NSFe', NES], ['FamiTracker', NES], ['KSS', MSXROM],
  ['SPC', SNES], ['USF', N64], ['GYM', MD], ['VGM', VGM], ['VGZ', VGM],
  ['DefleMask', CHIP], ['Furnace', CHIP],
  ['GBS', GB], ['GSF', GBA], ['2SF', NDS], ['NCSF', NDS], ['HES', PCE],
  ['PSF', PSX], ['PSF2', PS2], ['SSF', SATURN], ['DSF (Dreamcast)', DC],
]);
for (const f of ADLIB_FORMAT_NAMES) BY_FORMAT.set(f, DOS525);
for (const f of ZX_FORMAT_NAMES) if (!BY_FORMAT.has(f)) BY_FORMAT.set(f, ZX3);
for (const f of GAME_MIDI_FORMAT_NAMES) BY_FORMAT.set(f, PC35);
// The trackers: the Amiga's, the PC's (the DOS-era trackers), the Archimedes'.
const AMIGA_TRACKERS = new Set(['ProTracker', 'OctaMED', 'AHX', 'HivelyTracker', 'SoundFX', 'Oktalyzer',
  'DigiBooster Pro', 'Face The Music', 'ProTracker IFF', 'ChipTracker', 'Titanics Player', 'STIM',
  'The Dark Demon']);
const ACORN_TRACKERS = new Set(['Archimedes Tracker', 'Coconizer', 'Digital Symphony']);
const FALCON_TRACKERS = new Set(['Digital Tracker', 'Megatracker']);
const PC_XMP = new Set(['FlexTrax', 'Funktracker', 'Liquid Tracker']);
const _tracker = (f, other) => (AMIGA_TRACKERS.has(f) ? AMIGA : ACORN_TRACKERS.has(f) ? ACORN
  : FALCON_TRACKERS.has(f) ? FALCON : other);
for (const f of TRACKER_FORMAT_NAMES) BY_FORMAT.set(f, _tracker(f, PC35));
for (const f of XMP_FORMAT_NAMES) BY_FORMAT.set(f, _tracker(f, PC_XMP.has(f) ? PC35 : AMIGA));
// (a row without a format name: its suffix)
const BY_EXT = new Map([
  ['sid', C64], ['psid', C64], ['rsid', C64], ['sap', ATARI8], ['mdx', X68K], ['s98', PC98],
  ['ay', ZX3], ['pt3', ZX3], ['pt2', ZX3], ['stc', ZX3], ['ayc', CPC3],
  ['mod', AMIGA], ['med', AMIGA], ['ahx', AMIGA], ['hvl', AMIGA], ['okt', AMIGA],
  ['s3m', PC35], ['xm', PC35], ['it', PC35], ['mtm', PC35], ['669', PC35], ['ult', PC35], ['stm', PC35],
  ['far', PC35], ['dbm', AMIGA], ['sndh', ST], ['ym', ST], ['sc68', ST],
  ['nsf', NES], ['nsfe', NES], ['spc', SNES], ['gbs', GB], ['vgm', VGM], ['vgz', VGM], ['gym', MD],
  ['hes', PCE], ['kss', MSXROM], ['gsf', GBA], ['minigsf', GBA], ['usf', N64], ['miniusf', N64],
  ['2sf', NDS], ['mini2sf', NDS],
  // (not ".dsf": DSD audio's suffix too — metadata.py tells them apart by
  // content; ".psf" is Amiga SoundFactory's as well, but a row of either
  // has its format name: the suffix decides only a row without one)
  ['psf', PSX], ['minipsf', PSX], ['psf2', PS2], ['minipsf2', PS2], ['ssf', SATURN], ['minissf', SATURN],
  ['minidsf', DC],
]);
// uade players of Atari ST music (game_titles._ATARI_PLAYER_RE) and Sierra's AGI (PC).
const ST_PLAYER = /\bST\b|\bPSG\b|YM[- ]?2149/;
const AGI_PLAYER = /\bAGI\b/;

function _classify(t) {
  if (!t || typeof t !== 'object') return CASSETTE;
  const fmt = typeof t.format === 'string' ? t.format.trim() : '';
  const hit = BY_FORMAT.get(fmt);
  if (hit) return hit;
  if (isUadeAmigaTrack(t)) return ST_PLAYER.test(fmt) ? ST : AGI_PLAYER.test(fmt) ? DOS525 : AMIGA;
  if (fmt) return CASSETTE;             // a format of its own: ordinary audio
  const ext = (String(t.path || '').split('::').pop().match(/\.([a-z0-9]{1,8})$/i) || [])[1] || '';
  return BY_EXT.get(ext.toLowerCase()) || CASSETTE;
}

/** The medium for ``track`` (null / a station: the cassette).  Memoised on the
 *  track, keyed by what decides it (a re-read row may bring its real format). */
export function mediumFor(track) {
  if (!track || typeof track !== 'object') return CASSETTE;
  const key = `${track.format || ''}|${Array.isArray(track.genre) ? track.genre.join(',') : ''}|${track.format ? '' : track.path || ''}`;
  const memo = track._npMedium;
  if (memo && memo.k === key) return memo.v;
  const v = _classify(track);
  try {
    Object.defineProperty(track, '_npMedium', { value: { k: key, v }, enumerable: false, configurable: true, writable: true });
  } catch (_) { /* a frozen track: no memo */ }
  return v;
}

const CD_R0 = 25, CD_R1 = 58;         // a CD's program area: radius 25 … 58 mm

/** The deck's counter for a medium: a disk's head track (its number, and the
 *  head's place 0…1 across the read window — it steps, as a stepper does), a
 *  cartridge's ROM bank in hex, a CD's track (and its pickup's place 0…1
 *  across the program area as ``head``, the disc's rate as ``spin``); null
 *  for the cassette (the tape counter). */
export function mediumCounter(medium, variant, pos) {
  const p = Math.max(0, Math.min(1, Number(pos) || 0));
  if (medium === 'cd') {
    // One tune a file (the PSF family): track 1.  The pickup reads the spiral
    // outwards at constant linear velocity, so the radius squared grows with
    // the time and the disc turns slower as it goes (``spin``: the turning
    // layers' rate, inner radius / radius).
    const r = Math.sqrt(CD_R0 * CD_R0 + (CD_R1 * CD_R1 - CD_R0 * CD_R0) * p);
    return { unit: 'TRK', digits: '001', head: Math.round((r - CD_R0) / (CD_R1 - CD_R0) * 400) / 400,
             spin: +(CD_R0 / r).toFixed(2) };
  }
  if (medium === 'cart') {
    const bank = Math.min(31, Math.floor(p * 32));
    return { unit: 'BANK', digits: bank.toString(16).toUpperCase().padStart(3, '0'), head: p };
  }
  const m = KINDS[`${medium}/${variant}`];
  if (!m || !m.tracks) return null;
  const n = m.tracks;
  const trk = Math.min(n - 1, Math.floor(p * n));
  return { unit: 'TRK', digits: String(trk + m.first).padStart(3, '0'), head: n > 1 ? trk / (n - 1) : 0 };
}
const KINDS = {};
for (const m of [C64, ATARI8, DOS525, X68K, PC98, ZX3, CPC3, AMIGA, ST, FALCON, PC35, MSX35, SAM35, ACORN])
  KINDS[`${m.medium}/${m.variant}`] = m;

// ── Motion: CSS animations (css/np-medium.css); here only their rates ─────

/** The reels' rates at ``pos`` (0…1 of the tape; a station: 0.5): the tape
 *  runs at a constant speed, so the emptier reel turns faster (the packs are
 *  the CSS's --pack). */
export function reelRates(pos) {
  const packs = [0.4 + 0.6 * (1 - pos), 0.4 + 0.6 * pos];
  return packs.map((k) => +(0.7 / k).toFixed(2));
}

/** A CD turns at constant linear velocity: its turning layers (``layers``, a
 *  selector under ``root``: the disc, its rim band, the cover printed on it)
 *  at the rate the pickup's radius gives (mediumCounter's ``spin``), in one
 *  phase.  ``spin(rate)`` asks again only for a new rate or a new disc (a
 *  redrawn disc's layers start at 0 while the cover's turns on: it takes the
 *  disc's phase); ``reset()`` after the animations were made anew (a view
 *  shown again, reduced motion changed) — true when a disc was turning. */
export function createDiscSpin(root, layers) {
  let spinDisc = null, spinRate = NaN;
  return {
    spin(rate) {
      const disc = root.querySelector('.m-npd-cd');
      if (!disc || (disc === spinDisc && rate === spinRate)) return;
      const fresh = disc !== spinDisc;
      spinDisc = disc; spinRate = rate;
      const ref = disc.getAnimations ? disc.getAnimations()[0] : null;
      if (!ref) return;                                    // (reduced motion: no animations)
      const all = [];
      for (const el of root.querySelectorAll(layers)) all.push(...el.getAnimations());
      for (const a of all) { try { if (a.playbackRate !== rate) a.playbackRate = rate; } catch (_) {} }
      // (a new disc's animation starts on the next frame: the phase once it has)
      if (fresh) ref.ready.then(() => {
        for (const a of all) if (a !== ref) { try { a.currentTime = ref.currentTime; } catch (_) {} }
      }, () => {});
    },
    reset() { const had = spinDisc !== null; spinDisc = null; return had; },
  };
}

// ── Geometry (stage units: 160 × 100) ─────────────────────────────────────
// art: the cover on the label [x, y, w, h]; band: a cartridge label's printed
// strip; op: the cover's object-position; gs: the format glyph's size (cqw).
const GEO = {
  floppy525: { art: [39.2, 10.2, 49, 24.4], op: '50% 35%', gs: 9 },
  disk3:     { art: [50.2, 15.6, 59.6, 26.4], op: '50% 32%', gs: 9 },
  floppy35:  { art: [46.5, 53.5, 67, 37], op: '50% 32%', gs: 10 },
  'cart/tall8':    { art: [46, 12, 68, 39], band: [46, 51, 68, 8], op: '50% 30%', gs: 11 },
  'cart/round16':  { art: [42, 19, 76, 34], band: [42, 53, 76, 7.5], op: '50% 35%', gs: 10 },
  'cart/black16':  { art: [37, 14, 86, 42], band: [37, 56, 86, 7.5], op: '50% 30%', gs: 11 },
  'cart/portable': { art: [55, 36, 50, 36], band: [55, 72, 50, 7], op: '50% 30%', gs: 9 },
  'cart/card':     { art: [56, 10, 48, 58], band: [56, 68, 48, 7.5], op: '50% 30%', gs: 10 },
  // the disc's square (the cover is printed on it, a ring between hub and rim)
  cd:              { art: [16, 5, 90, 90], op: '50% 50%', gs: 6.5 },
};
const _geo = (m) => GEO[m.medium] || GEO[`${m.medium}/${m.variant}`] || null;
const pctX = (v) => `${+(v / 1.6).toFixed(3)}%`, pctY = (v) => `${+v.toFixed(3)}%`;

/** Where the cover sits, as CSS values on the stage (null: the cassette's own). */
export function mediumArtBox(m) {
  const g = m && _geo(m);
  if (!g) return null;
  const [x, y, w, h] = g.art;
  return { left: pctX(x), top: pctY(y), width: pctX(w), height: pctY(h), op: g.op, gs: `${g.gs}cqw` };
}

// ── Drawing ───────────────────────────────────────────────────────────────
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const box = (cls, [x, y, w, h], inner = '') =>
  `<span class="${cls}" style="left:${pctX(x)};top:${pctY(y)};width:${pctX(w)};height:${pctY(h)}">${inner}</span>`;
const FACE = `font-family="DIN Alternate, DIN Condensed, Bahnschrift, Arial Narrow, sans-serif" font-weight="700"`;
// a fine grain over a plastic or a jacket (once: the SVG does not move)
const GRAIN = (id, o) => `<filter id="${id}" x="0" y="0" width="100%" height="100%"><feTurbulence type="fractalNoise" baseFrequency="1.6" numOctaves="2" seed="7" result="n"/><feColorMatrix in="n" type="matrix" values="0 0 0 0 1  0 0 0 0 1  0 0 0 0 1  0 0 0 ${o} 0"/><feComposite in2="SourceGraphic" operator="in"/></filter>`;
const svg = (body) => `<svg class="m-npd-body" viewBox="0 0 160 100" preserveAspectRatio="none" aria-hidden="true" focusable="false">${body}</svg>`;

function _floppy525(m) {
  // 133 mm square jacket at 92 units: x 34…126, y 4…96; the hub at (80, 50).
  // A big stick-on label over the upper part, down to just above the hub ring:
  // the cover on its left, the header and the handwritten title beside it; with
  // no cover the title runs the label's width (css/mobile-visuals.css).
  const jacket = 'M36 4H124a2 2 0 0 1 2 2V22.5h-3.4v6.5H126V94a2 2 0 0 1-2 2H89.4a1.4 1.4 0 0 1-2.8 0H73.4a1.4 1.4 0 0 1-2.8 0H36a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z'
    + 'M66.9 50a13.1 13.1 0 1 0 26.2 0a13.1 13.1 0 1 0-26.2 0Z'                  // the hub opening
    + 'M75.6 69.4a4.4 4.4 0 0 1 8.8 0V86.6a4.4 4.4 0 0 1-8.8 0Z'                 // the head window
    + 'M101.8 63a2.2 2.2 0 1 0 4.4 0a2.2 2.2 0 1 0-4.4 0Z';                      // the index hole
  const head = `${esc(m.platform)} · ${esc(m.cap)}`;
  const fit = (w) => Math.min(4.2, w / ((m.platform.length + m.cap.length + 3) * 0.56)).toFixed(2);
  return svg(`<defs>
      <linearGradient id="npd-j" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#2a2a2e"/><stop offset=".55" stop-color="#18181b"/><stop offset="1" stop-color="#0e0e10"/></linearGradient>
      <linearGradient id="npd-sh" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".16"/><stop offset=".4" stop-color="#fff" stop-opacity="0"/></linearGradient>
      ${GRAIN('npd-gr', 0.10)}</defs>
    <path d="${jacket}" fill="url(#npd-j)" fill-rule="evenodd"/>
    <path d="${jacket}" fill="#000" fill-rule="evenodd" filter="url(#npd-gr)"/>
    <path d="${jacket}" fill="none" stroke="#6a6c73" stroke-opacity=".45" stroke-width=".45"/>
    <path d="M37.2 7.2H122.8V20.5M122.8 31V92.8H37.2V7.2" fill="none" stroke="#fff" stroke-opacity=".07" stroke-width=".45"/>
    <path d="M37.2 7.2H122.8M37.2 7.2V92.8" fill="none" stroke="#000" stroke-opacity=".5" stroke-width=".3" transform="translate(.5 .5)"/>
    <circle cx="80" cy="50" r="13.1" fill="none" stroke="#000" stroke-width=".9" stroke-opacity=".7"/>
    <circle cx="80" cy="50" r="13.9" fill="none" stroke="#fff" stroke-width=".35" stroke-opacity=".08"/>
    <rect x="75.6" y="65" width="8.8" height="26" rx="4.4" fill="none" stroke="#000" stroke-width=".8" stroke-opacity=".7"/>
    <rect x="37.6" y="6.6" width="84.8" height="28.8" rx=".9" fill="#000" fill-opacity=".45" transform="translate(.35 .6)"/>
    <rect x="37.6" y="6.6" width="84.8" height="28.8" rx=".9" fill="#f1ece0"/>
    <rect x="37.6" y="6.6" width="84.8" height="2.6" rx=".9" fill="#c9412e" fill-opacity=".9"/>
    <text x="121.2" y="8.55" ${FACE} font-size="1.9" letter-spacing=".35" fill="#fff" fill-opacity=".9" text-anchor="end">SIDE A</text>
    <g stroke="#3f63b8" stroke-opacity=".36" stroke-width=".3">${[21, 27, 33].map(y => `<line x1="39.2" y1="${y}" x2="121.2" y2="${y}"/>`).join('')}</g>
    <text class="npd-hc" x="90" y="14.2" ${FACE} font-size="${fit(31.2)}" letter-spacing=".2" fill="#4d535c">${head}</text>
    <text class="npd-hn" x="39.6" y="14.2" ${FACE} font-size="${fit(66)}" letter-spacing=".2" fill="#4d535c">${head}</text>
    <path d="${jacket}" fill="url(#npd-sh)" fill-rule="evenodd"/>
    <text x="118" y="93" ${FACE} font-size="2.5" letter-spacing=".4" fill="#fff" fill-opacity=".22" text-anchor="end">${esc(m.dens)}</text>`)
    + box('m-npd-title m-npd-scrawl', [90, 15.8, 31.4, 18.8]);
}

function _disk3(m) {
  // 80 × 100 mm at 92 units: x 43.2…116.8, y 4…96; the hub at (80, 58).  The
  // label above; below it only the hub, the head slot and its flat metal
  // shutter, which slides aside while it plays.
  const outline = 'M47.2 4H112.8a4 4 0 0 1 4 4V92a4 4 0 0 1-4 4H47.2a4 4 0 0 1-4-4V8a4 4 0 0 1 4-4Z';
  const holes = 'M71.5 58a8.5 8.5 0 1 0 17 0a8.5 8.5 0 1 0-17 0Z'                     // the hub opening
    + 'M76.5 73a3.5 3.5 0 0 1 7 0V88a3.5 3.5 0 0 1-7 0Z';                         // the head slot
  return svg(`<defs>
      <linearGradient id="npd-c" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#3a3d44"/><stop offset=".5" stop-color="#26282d"/><stop offset="1" stop-color="#18191c"/></linearGradient>
      <linearGradient id="npd-sh" x1="0" y1="0" x2=".9" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".18"/><stop offset=".45" stop-color="#fff" stop-opacity="0"/></linearGradient>
      <radialGradient id="npd-well" cx=".5" cy=".42" r=".6"><stop offset="0" stop-color="#16171a"/><stop offset="1" stop-color="#2c2e33"/></radialGradient>
      ${GRAIN('npd-gr', 0.08)}</defs>
    <path d="${outline + holes}" fill="url(#npd-c)" fill-rule="evenodd"/>
    <path d="${outline + holes}" fill="#000" fill-rule="evenodd" filter="url(#npd-gr)"/>
    <path d="${outline}" fill="none" stroke="#fff" stroke-opacity=".10" stroke-width=".5" transform="translate(0 .3)"/>
    <path d="M47 46H113V94H47Z${holes}" fill="url(#npd-well)" fill-opacity=".55" fill-rule="evenodd"/>
    <path d="M47 46H113" stroke="#000" stroke-opacity=".55" stroke-width=".5"/>
    <path d="M47 46.6H113" stroke="#fff" stroke-opacity=".07" stroke-width=".4"/>
    <circle cx="80" cy="58" r="8.5" fill="none" stroke="#000" stroke-width=".9" stroke-opacity=".75"/>
    <circle cx="80" cy="58" r="9.4" fill="none" stroke="#fff" stroke-width=".35" stroke-opacity=".10"/>
    <path d="M73.6 67.4H104.4a1.4 1.4 0 0 1 1.4 1.4V91.2a1.4 1.4 0 0 1-1.4 1.4H73.6a1.4 1.4 0 0 1-1.4-1.4V68.8a1.4 1.4 0 0 1 1.4-1.4Z${holes.slice(holes.indexOf('M76.5'))}" fill="#000" fill-opacity=".2" fill-rule="evenodd"/>
    <path d="M72.4 92.4H105.6" stroke="#fff" stroke-opacity=".08" stroke-width=".4"/>
    <rect x="48" y="8.5" width="64" height="35" rx="1.6" fill="#000" fill-opacity=".55"/>
    <rect x="48.6" y="9.1" width="62.8" height="33.8" rx="1.3" fill="#ece6d6"/>
    <path d="M48.6 14.6V10.4a1.3 1.3 0 0 1 1.3-1.3H110.1a1.3 1.3 0 0 1 1.3 1.3V14.6Z" fill="#ddd6c4"/>
    <text x="50.6" y="13.2" ${FACE} font-size="3.1" letter-spacing=".35" fill="#4d535c">${esc(m.platform)}</text>
    <text x="109.4" y="13.2" ${FACE} font-size="3.1" letter-spacing=".35" fill="#4d535c" text-anchor="end">SIDE A · ${esc(m.cap)}</text>
    <g stroke="#3f63b8" stroke-opacity=".30" stroke-width=".3">${[21, 26.5, 32, 37.5].map(y => `<line x1="52" y1="${y}" x2="108" y2="${y}"/>`).join('')}</g>
    <rect x="45.6" y="6" width="3" height="3" rx=".6" fill="#0b0b0c"/>
    <rect x="111.4" y="6" width="3" height="3" rx=".6" fill="#0b0b0c"/>
    <path d="${outline}" fill="url(#npd-sh)"/>`)
    + box('m-npd-title m-npd-scrawl m-npd-under', [52, 16.4, 56, 22])
    + '<span class="m-npd-shutter m-npd-shutter3" aria-hidden="true"><svg viewBox="0 0 14 24" preserveAspectRatio="none">'
    + '<defs><linearGradient id="npd-m3" x1="0" y1="0" x2="1" y2=".25"><stop offset="0" stop-color="#eef0f2"/><stop offset=".38" stop-color="#b3b8bf"/><stop offset=".64" stop-color="#dadee2"/><stop offset="1" stop-color="#8b9199"/></linearGradient></defs>'
    + '<rect x=".3" y=".3" width="13.4" height="23.4" rx=".9" fill="url(#npd-m3)" stroke="#4b5057" stroke-width=".5"/>'
    + `<g stroke="#fff" stroke-opacity=".28" stroke-width=".18">${[3, 5.2, 7.9, 10.4, 13.1, 15.6, 18.4, 20.8].map(y => `<line x1="1.2" y1="${y}" x2="12.8" y2="${y}"/>`).join('')}</g>`
    + '<rect x="10.6" y="9.5" width="1.4" height="5" rx=".6" fill="#3b4047" fill-opacity=".55"/>'
    + '<path d="M.8 .9H13.2" stroke="#fff" stroke-opacity=".6" stroke-width=".35"/></svg></span>';
}

function _floppy35(m) {
  // 90 × 94 mm at 92 units: x 36…124, y 4…96; the corner cut top right.
  const tone = { amiga: ['#2d4f8f', '#1d3768', '#132649'], st: ['#34373d', '#222428', '#16171a'],
                 pc: ['#3b3f46', '#2a2d33', '#1c1e22'], msx: ['#7a2c2a', '#5a1f1e', '#3e1514'],
                 sam: ['#2f5a4a', '#214235', '#162d24'], acorn: ['#45464b', '#303136', '#202125'] }[m.variant] || ['#34373d', '#222428', '#16171a'];
  const outline = 'M38.5 4H119.5L124 8.5V93.5a2.5 2.5 0 0 1-2.5 2.5H38.5a2.5 2.5 0 0 1-2.5-2.5V6.5a2.5 2.5 0 0 1 2.5-2.5Z';
  const holes = 'M73.5 13.5h13v24h-13Z'                                            // the head opening
    + 'M116 86.5h5.5v6h-5.5Z';                                                     // the write-protect window
  return svg(`<defs>
      <linearGradient id="npd-c" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${tone[0]}"/><stop offset=".55" stop-color="${tone[1]}"/><stop offset="1" stop-color="${tone[2]}"/></linearGradient>
      <linearGradient id="npd-sh" x1="0" y1="0" x2=".9" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".20"/><stop offset=".42" stop-color="#fff" stop-opacity="0"/></linearGradient>
      ${GRAIN('npd-gr', 0.07)}</defs>
    <path d="${outline + holes}" fill="url(#npd-c)" fill-rule="evenodd"/>
    <path d="${outline + holes}" fill="#000" fill-rule="evenodd" filter="url(#npd-gr)"/>
    <path d="${outline}" fill="none" stroke="#fff" stroke-opacity=".12" stroke-width=".5" transform="translate(0 .3)"/>
    <path d="M49 4V41.5H115V4" fill="#000" fill-opacity=".22"/>
    <path d="M49 41.5H115" stroke="#000" stroke-opacity=".5" stroke-width=".5"/>
    <path d="M49 42.1H115" stroke="#fff" stroke-opacity=".08" stroke-width=".4"/>
    <rect x="73.5" y="13.5" width="13" height="24" fill="none" stroke="#000" stroke-opacity=".6" stroke-width=".6"/>
    <rect x="116" y="86.5" width="5.5" height="6" fill="none" stroke="#000" stroke-opacity=".6" stroke-width=".5"/>
    <rect x="117" y="87.5" width="3.5" height="2.2" fill="#15161a"/>
    <path d="M40.5 11.5l2.4-4.2 2.4 4.2Z" fill="#000" fill-opacity=".35"/>
    <path d="M40.5 11.8l2.4-4.2 2.4 4.2Z" fill="#fff" fill-opacity=".08"/>
    <rect x="43" y="45.5" width="74" height="48" rx="1.6" fill="#000" fill-opacity=".38"/>
    <rect x="44" y="46.6" width="72" height="46" rx="1.1" fill="#f2eee4"/>
    <rect x="44" y="46.6" width="72" height="6.4" rx="1.1" fill="#e3ddcd"/>
    <g stroke="#3f63b8" stroke-opacity=".30" stroke-width=".3">${[62, 67.5, 73, 78.5, 84].map(y => `<line x1="48" y1="${y}" x2="112" y2="${y}"/>`).join('')}</g>
    <text x="46.5" y="51.4" ${FACE} font-size="3.1" letter-spacing=".35" fill="#4d535c">${esc(m.platform)}</text>
    <text x="113.5" y="51.4" ${FACE} font-size="3.1" letter-spacing=".35" fill="#4d535c" text-anchor="end">DD · ${esc(m.cap)}</text>
    <text x="38.6" y="94" ${FACE} font-size="2.4" letter-spacing=".3" fill="#fff" fill-opacity=".25">2DD</text>
    <path d="${outline}" fill="url(#npd-sh)"/>`)
    + box('m-npd-title m-npd-scrawl m-npd-under', [48, 57.1, 64, 25])
    + '<span class="m-npd-shutter m-npd-shutter35" aria-hidden="true"><svg viewBox="0 0 41 38" preserveAspectRatio="none"><defs><linearGradient id="npd-m" x1="0" y1="0" x2="1" y2=".35"><stop offset="0" stop-color="#eef0f2"/><stop offset=".35" stop-color="#b7bcc3"/><stop offset=".62" stop-color="#d9dde1"/><stop offset="1" stop-color="#8d939b"/></linearGradient></defs>'
    + '<path d="M0 0H41V37.5H0Z M5 9.5h13v24H5Z M2.4 1.8h4.2v1.6H2.4Z" fill="url(#npd-m)" fill-rule="evenodd"/>'
    + '<path d="M0 37.2H41" stroke="#4b5057" stroke-width=".8"/><path d="M5 9.5h13v24H5Z" fill="none" stroke="#5b6068" stroke-width=".5"/>'
    + '<path d="M22 4.5h16M22 6.2h16" stroke="#fff" stroke-opacity=".45" stroke-width=".35"/></svg></span>';
}

const CART_TONES = {
  nes:  { body: ['#a4a4a8', '#8b8b90', '#6f6f74'], rib: '#5d5d62', label: '#b8382c' },
  msx:  { body: ['#3e3f44', '#2c2d31', '#1f2023'], rib: '#141416', label: '#2a63b8' },
  snes: { body: ['#cfcfd5', '#b6b6be', '#9c9ca6'], rib: '#8a8a95', label: '#6a4fb0' },
  n64:  { body: ['#55575e', '#3f4147', '#2c2d32'], rib: '#24252a', label: '#c58a1c' },
  md:   { body: ['#2e2f33', '#1c1d20', '#111214'], rib: '#070708', label: '#2c6cc4' },
  chip: { body: ['#2e2f33', '#1c1d20', '#111214'], rib: '#070708', label: '#1f8a6a' },
  gb:   { body: ['#c9c8c2', '#b2b1aa', '#98978f'], rib: '#86857e', label: '#3f4a9e' },
  gba:  { body: ['#5a5b66', '#45464f', '#33343b'], rib: '#2a2b31', label: '#a8326e' },
  nds:  { body: ['#4c4d55', '#3a3b42', '#2a2b30'], rib: '#222328', label: '#2c8fb0' },
  pce:  { body: ['#efece2', '#dedad0', '#c9c5b9'], rib: '#b9b5a9', label: '#d3651f' },
};

function _cart(m) {
  const T = CART_TONES[m.tone] || CART_TONES.md;
  const g = _geo(m);
  const [lx, ly, lw] = g.art;
  const lh = g.art[3] + g.band[3];
  let shape, extra = '', contacts;
  const fingers = (x0, x1, y, h, n) => {
    const w = (x1 - x0) / n;
    let s = `<rect x="${x0 - 2}" y="${y - 1.4}" width="${x1 - x0 + 4}" height="${h + 3}" rx=".8" fill="#0a0b0c"/>`
      + `<rect x="${x0 - .8}" y="${y - .6}" width="${x1 - x0 + 1.6}" height="${h + 1.2}" fill="#1d4a26"/>`;
    for (let i = 0; i < n; i++) s += `<rect x="${(x0 + i * w + w * 0.18).toFixed(2)}" y="${y}" width="${(w * 0.64).toFixed(2)}" height="${h}" fill="url(#npd-au)"/>`;
    return s;
  };
  if (m.variant === 'tall8') {           // a tall 8-bit cart: label up top, grip ribs below
    shape = 'M41 4H119a2.5 2.5 0 0 1 2.5 2.5V96H38.5V6.5A2.5 2.5 0 0 1 41 4Z';
    for (let y = 66; y <= 84; y += 3) extra += `<rect x="46" y="${y}" width="68" height="1.3" rx=".6" fill="${T.rib}"/><rect x="46" y="${y + 1.3}" width="68" height=".5" fill="#fff" fill-opacity=".10"/>`;
    extra += '<circle cx="43.5" cy="90" r="1.3" fill="#000" fill-opacity=".45"/><circle cx="116.5" cy="90" r="1.3" fill="#000" fill-opacity=".45"/>';
    contacts = fingers(52, 108, 91.5, 4.5, 22);
  } else if (m.variant === 'round16') {  // a rounded 16-bit cart: grip grooves both sides
    shape = 'M38 12H122a14 14 0 0 1 14 14V96H24V26a14 14 0 0 1 14-14Z';
    for (const x of [27, 125]) for (let i = 0; i < 4; i++) extra += `<rect x="${x + i * 2.2}" y="30" width="1.1" height="54" rx=".55" fill="${T.rib}"/><rect x="${x + i * 2.2 + 1.1}" y="30" width=".45" height="54" fill="#fff" fill-opacity=".12"/>`;
    extra += '<path d="M74 66l6 4 6-4" fill="none" stroke="#000" stroke-opacity=".3" stroke-width="1"/><circle cx="40" cy="88" r="1.3" fill="#000" fill-opacity=".45"/><circle cx="120" cy="88" r="1.3" fill="#000" fill-opacity=".45"/>';
    contacts = fingers(44, 116, 91.5, 4.5, 28);
  } else if (m.variant === 'portable') { // a small portable cart: the corner notch, ribs on top
    shape = 'M50 18H106l6.5 6.5V96H47.5V20.5A2.5 2.5 0 0 1 50 18Z';
    for (let y = 21; y <= 30; y += 2.6) extra += `<rect x="54" y="${y}" width="46" height="1.1" rx=".5" fill="${T.rib}"/><rect x="54" y="${y + 1.1}" width="46" height=".4" fill="#fff" fill-opacity=".12"/>`;
    extra += '<path d="M101 26l3.2-2.6 3.2 2.6Z" fill="#000" fill-opacity=".35"/>';
    contacts = fingers(56, 104, 91.5, 4.5, 16);
  } else if (m.variant === 'card') {     // a thin card: contacts along its foot
    shape = 'M55 6H105a3 3 0 0 1 3 3V96H52V9a3 3 0 0 1 3-3Z';
    extra += '<rect x="54.2" y="8.2" width="51.6" height="69.6" rx="1.6" fill="none" stroke="#000" stroke-opacity=".18" stroke-width=".5"/>';
    contacts = fingers(57, 103, 88, 6, 20);
  } else {                               // a black 16-bit cart: the top lip, side grips
    shape = 'M32 6H128a4 4 0 0 1 4 4V96H28V10a4 4 0 0 1 4-4Z';
    extra += '<rect x="28" y="6" width="104" height="5.5" rx="4" fill="#fff" fill-opacity=".06"/><path d="M30 11.6H130" stroke="#000" stroke-opacity=".6" stroke-width=".6"/>';
    for (const x of [30.5, 125]) for (let y = 68; y <= 88; y += 2.6) extra += `<rect x="${x}" y="${y}" width="4.5" height="1.1" rx=".5" fill="${T.rib}"/><rect x="${x}" y="${y + 1.1}" width="4.5" height=".4" fill="#fff" fill-opacity=".10"/>`;
    extra += '<circle cx="44" cy="86" r="1.4" fill="#000" fill-opacity=".6"/><circle cx="116" cy="86" r="1.4" fill="#000" fill-opacity=".6"/><circle cx="44" cy="86" r=".6" fill="#555"/><circle cx="116" cy="86" r=".6" fill="#555"/>';
    contacts = fingers(48, 112, 91.5, 4.5, 26);
  }
  return svg(`<defs>
      <linearGradient id="npd-c" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${T.body[0]}"/><stop offset=".55" stop-color="${T.body[1]}"/><stop offset="1" stop-color="${T.body[2]}"/></linearGradient>
      <linearGradient id="npd-sh" x1="0" y1="0" x2=".85" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".22"/><stop offset=".4" stop-color="#fff" stop-opacity="0"/></linearGradient>
      <linearGradient id="npd-au" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f7dc8a"/><stop offset=".6" stop-color="#c99a32"/><stop offset="1" stop-color="#8a6516"/></linearGradient>
      ${GRAIN('npd-gr', 0.07)}</defs>
    <path d="${shape}" fill="url(#npd-c)"/>
    <path d="${shape}" fill="#000" filter="url(#npd-gr)"/>
    ${contacts}
    <path d="${shape}" fill="none" stroke="#fff" stroke-opacity=".14" stroke-width=".5" transform="translate(0 .35)"/>
    <path d="${shape}" fill="none" stroke="#000" stroke-opacity=".55" stroke-width=".45"/>
    ${extra}
    <rect x="${lx - 2}" y="${ly - 2}" width="${lw + 4}" height="${lh + 4}" rx="1.8" fill="#000" fill-opacity=".30"/>
    <rect x="${lx - 2}" y="${ly + lh + 1.6}" width="${lw + 4}" height=".5" fill="#fff" fill-opacity=".12"/>
    <rect x="${lx}" y="${ly}" width="${lw}" height="${lh}" rx=".8" fill="${T.label}"/>
    <path d="${shape}" fill="url(#npd-sh)"/>`)
    + box('m-npd-title m-npd-print', [lx + 2, ly + 2, lw - 4, g.art[3] - 4])
    + box('m-npd-band', g.band, `<b>${esc(m.platform)}</b><i class="m-npd-fill"></i>`);
}

function _cd(m) {
  // An open tray, seen from above: the disc label side up in its well, centre
  // (61, 50), 90 units across (0.75 units a mm); right of it the pickup's slot,
  // where the tail of the sled shows beyond the rim, its flex cable after it.
  // What turns (css/mobile-visuals.css, at np_visuals.js' rate): the disc (its
  // metal face and rainbow, the turntable through the clear hub, the title
  // printed on it with no cover), the cover printed on it (.m-np-art, a ring)
  // and the rim band with the platform's name.  The disc's own drawings are
  // in millimetres (120 × 120, the centre at 60, 60).
  const black = m.tone === 'black';
  const ink = black ? '#d5d8dc' : '#202328', print = black ? '#16171a' : '#f1f2f4';
  const tray = 'M8 2H152a4 4 0 0 1 4 4V94a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4V6a4 4 0 0 1 4-4Z';
  const ticks = Array.from({ length: 21 }, (_, i) => {
    const x = 109 + i * 2;
    return `<path d="M${x} ${i % 5 ? 40.6 : 39.6}V41.6"/>`;
  }).join('');
  const body = svg(`<defs>
      <linearGradient id="npd-t" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#34363c"/><stop offset=".55" stop-color="#222428"/><stop offset="1" stop-color="#16171a"/></linearGradient>
      <radialGradient id="npd-w" cx=".5" cy=".46" r=".55"><stop offset="0" stop-color="#08090a"/><stop offset=".86" stop-color="#121316"/><stop offset="1" stop-color="#1d1f23"/></radialGradient>
      <linearGradient id="npd-rail" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f2f4f6"/><stop offset=".5" stop-color="#9aa0a8"/><stop offset="1" stop-color="#5b6068"/></linearGradient>
      <linearGradient id="npd-sh" x1="0" y1="0" x2=".9" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".12"/><stop offset=".4" stop-color="#fff" stop-opacity="0"/></linearGradient>
      <filter id="npd-blur" x="-10%" y="-10%" width="120%" height="120%"><feGaussianBlur stdDeviation="1.3"/></filter>
      ${GRAIN('npd-gr', 0.08)}</defs>
    <path d="${tray}" fill="url(#npd-t)"/>
    <path d="${tray}" fill="#000" filter="url(#npd-gr)"/>
    <path d="${tray}" fill="none" stroke="#fff" stroke-opacity=".10" stroke-width=".5" transform="translate(0 .3)"/>
    <path d="${tray}" fill="none" stroke="#000" stroke-opacity=".6" stroke-width=".4"/>
    <circle cx="61" cy="50" r="46.6" fill="url(#npd-w)"/>
    <circle cx="61" cy="50" r="46.6" fill="none" stroke="#000" stroke-opacity=".75" stroke-width=".8"/>
    <circle cx="61" cy="50" r="47.3" fill="none" stroke="#fff" stroke-opacity=".08" stroke-width=".4"/>
    <path d="M61 42.5H149a3.5 3.5 0 0 1 3.5 3.5V54a3.5 3.5 0 0 1-3.5 3.5H61Z" fill="#050506"/>
    <path d="M106 42.5H149a3.5 3.5 0 0 1 3.5 3.5V54a3.5 3.5 0 0 1-3.5 3.5H106" fill="none" stroke="#fff" stroke-opacity=".09" stroke-width=".4" transform="translate(0 .35)"/>
    <rect x="61" y="43.1" width="89.5" height="1.2" rx=".6" fill="url(#npd-rail)"/>
    <rect x="61" y="55.7" width="89.5" height="1.2" rx=".6" fill="url(#npd-rail)"/>
    <path d="M61 56.3H150.5" stroke="#2b2e33" stroke-width="1.2" stroke-dasharray=".35 .45"/>
    <path d="M110 48.2H147a2 2 0 0 1 0 3.6H110Z" fill="#d48a22"/>
    <path d="M110 49.4H147M110 50.6H147" stroke="#7a4a0c" stroke-opacity=".7" stroke-width=".25"/>
    <g stroke="#fff" stroke-opacity=".28" stroke-width=".3">${ticks}</g>
    <text x="150" y="37.8" ${FACE} font-size="2.4" letter-spacing=".4" fill="#fff" fill-opacity=".32" text-anchor="end">OPTICAL PICKUP</text>
    <rect x="113.5" y="63" width="37" height="13" rx="1" fill="#000" fill-opacity=".45" transform="translate(.3 .5)"/>
    <rect x="113.5" y="63" width="37" height="13" rx="1" fill="#c9ccd1"/>
    <rect x="114.6" y="64.1" width="34.8" height="10.8" rx=".6" fill="none" stroke="#2a2d32" stroke-width=".35"/>
    <text x="132" y="68.6" ${FACE} font-size="3" letter-spacing=".35" fill="#24272c" text-anchor="middle">CLASS 1</text>
    <text x="132" y="72.8" ${FACE} font-size="3" letter-spacing=".35" fill="#24272c" text-anchor="middle">LASER PRODUCT</text>
    <circle cx="150.5" cy="7.5" r="1.4" fill="#000" fill-opacity=".55"/><circle cx="150.5" cy="7.5" r=".6" fill="#6a6e75"/>
    <circle cx="9.5" cy="7.5" r="1.4" fill="#000" fill-opacity=".55"/><circle cx="9.5" cy="7.5" r=".6" fill="#6a6e75"/>
    <circle cx="9.5" cy="92.5" r="1.4" fill="#000" fill-opacity=".55"/><circle cx="9.5" cy="92.5" r=".6" fill="#6a6e75"/>
    <path d="${tray}" fill="url(#npd-sh)"/>
    <circle cx="61.8" cy="51.4" r="45" fill="#000" fill-opacity=".6" filter="url(#npd-blur)"/>`);
  // the sled (its lens end under the disc): 44 × 10 units, at the inner radius
  const sled = '<span class="m-npd-sled" aria-hidden="true"><svg viewBox="0 0 44 10" preserveAspectRatio="none">'
    + '<defs><linearGradient id="npd-sl" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#e6e9ec"/><stop offset=".45" stop-color="#aeb3ba"/><stop offset="1" stop-color="#6d737b"/></linearGradient></defs>'
    + '<rect x="0" y="1.2" width="37" height="7.6" rx=".8" fill="url(#npd-sl)" stroke="#33363b" stroke-width=".35"/>'
    + '<circle cx="5" cy="5" r="2.6" fill="#1a1b1f"/><circle cx="5" cy="5" r="1.5" fill="#3b4a8f"/><circle cx="4.5" cy="4.5" r=".5" fill="#c9d3ff" fill-opacity=".8"/>'
    + '<rect x="27" y="0" width="5.5" height="10" rx=".6" fill="#3a3d43"/><rect x="27" y=".2" width="5.5" height=".7" fill="#fff" fill-opacity=".25"/>'
    + '<path d="M12 3.2H25M12 6.8H25" stroke="#fff" stroke-opacity=".45" stroke-width=".3"/>'
    + '<circle cx="21" cy="5" r=".75" fill="#4b5057"/>'
    + '<rect x="37" y="2.6" width="7" height="4.8" rx=".5" fill="#25272b"/><rect x="40" y="3.4" width="4" height="3.2" fill="#d48a22"/></svg></span>';
  // the disc: the metal face and its rainbow are the CSS's (::before, ::after);
  // here the turntable and spindle through the clear hub, the stacking ring,
  // the printed area's edges
  const balls = [-90, 30, 150].map((a) => {
    const r = a * Math.PI / 180;
    return `<circle cx="${(60 + 5.9 * Math.cos(r)).toFixed(2)}" cy="${(60 + 5.9 * Math.sin(r)).toFixed(2)}" r="1.05" fill="url(#npd-ball)"/>`;
  }).join('');
  const rubber = [9.5, 11, 12.5, 14, 15.5].map((r) => `<circle cx="60" cy="60" r="${r}"/>`).join('');
  const disc = `<span class="m-npd-cd m-npd-spin" data-tone="${black ? 'black' : 'silver'}">`
    + '<svg viewBox="0 0 120 120" aria-hidden="true" focusable="false"><defs>'
    + '<radialGradient id="npd-chr" cx=".38" cy=".34" r=".75"><stop offset="0" stop-color="#fbfcfd"/><stop offset=".45" stop-color="#a9afb7"/><stop offset=".8" stop-color="#555a62"/><stop offset="1" stop-color="#2c2f34"/></radialGradient>'
    + '<radialGradient id="npd-ball" cx=".35" cy=".3" r=".7"><stop offset="0" stop-color="#fff"/><stop offset=".5" stop-color="#9097a0"/><stop offset="1" stop-color="#3a3e44"/></radialGradient></defs>'
    + '<circle cx="60" cy="60" r="17.4" fill="#141518"/>'
    + `<g fill="none" stroke="#2a2c31" stroke-width=".45">${rubber}</g>`
    + '<circle cx="60" cy="60" r="7.35" fill="url(#npd-chr)"/>'
    + '<circle cx="60" cy="60" r="7.35" fill="none" stroke="#1d1f23" stroke-width=".4"/>'
    + balls
    + '<circle cx="60" cy="60" r="1.7" fill="#7d838b" stroke="#2a2d32" stroke-width=".35"/>'
    + '<path d="M60 43a17 17 0 1 0 0 34a17 17 0 1 0 0-34ZM60 52.5a7.5 7.5 0 1 1 0 15a7.5 7.5 0 1 1 0-15Z" fill="#dfe9f2" fill-opacity=".13" fill-rule="evenodd"/>'
    + '<circle cx="60" cy="60" r="7.5" fill="none" stroke="#fff" stroke-opacity=".38" stroke-width=".35"/>'
    + '<circle cx="60" cy="60" r="11.6" fill="none" stroke="#fff" stroke-opacity=".12" stroke-width=".25"/>'
    + '<circle cx="60" cy="60" r="16.8" fill="none" stroke="#fff" stroke-opacity=".5" stroke-width=".55"/>'
    + '<circle cx="60" cy="60" r="17.45" fill="none" stroke="#000" stroke-opacity=".35" stroke-width=".35"/>'
    + `<circle cx="60" cy="60" r="23" fill="none" stroke="${black ? '#fff' : '#000'}" stroke-opacity=".22" stroke-width=".3"/>`
    + '<circle cx="60" cy="60" r="58.1" fill="none" stroke="#fff" stroke-opacity=".3" stroke-width=".3"/>'
    + '<circle cx="60" cy="60" r="59.7" fill="none" stroke="#000" stroke-opacity=".55" stroke-width=".6"/>'
    + '</svg><span class="m-npd-title m-npd-cdt"></span></span>';
  // the rim band with the platform's name (over the cover): it turns with the disc
  const ring = '<span class="m-npd-cdring m-npd-spin"><svg viewBox="0 0 120 120" aria-hidden="true" focusable="false">'
    + '<defs><path id="npd-arc" d="M4.2 60A55.8 55.8 0 0 0 115.8 60"/></defs>'
    + `<circle cx="60" cy="60" r="54.3" fill="none" stroke="${ink}" stroke-opacity=".9" stroke-width="7.2"/>`
    + `<circle cx="60" cy="60" r="50.3" fill="none" stroke="${ink}" stroke-opacity=".55" stroke-width=".35"/>`
    + `<text ${FACE} font-size="5" letter-spacing="1.3" fill="${print}"><textPath href="#npd-arc" startOffset="50%" text-anchor="middle">${esc(m.platform)}</textPath></text>`
    + [-96, -90, -84].map((a) => `<circle cx="${(60 + 54.3 * Math.cos(a * Math.PI / 180)).toFixed(2)}" cy="${(60 + 54.3 * Math.sin(a * Math.PI / 180)).toFixed(2)}" r=".75" fill="${print}" fill-opacity=".85"/>`).join('')
    + '</svg></span>';
  return `${body}${sled}${disc}${ring}<span class="m-npd-cdglare"></span>`;
}

/** The format glyph on a medium's label (no cover): on a disk or a cartridge
 *  the generic glyphs give way to its medium's — a floppy for a disk, a game
 *  pad for a cartridge, a disc for a CD (a CD keeps a game's pad). */
export function mediumGlyph(medium, glyph) {
  return medium === 'cassette' ? glyph
    : medium === 'cart' ? (glyph === '\u{1F50A}' ? '\u{1F3AE}' : glyph)
    : medium === 'cd' ? (glyph === '\u{1F50A}' ? '\u{1F4BF}' : glyph)
    : (glyph === '\u{1F50A}' || glyph === '\u{1F3AE}' ? '\u{1F4BE}' : glyph);
}

/** The medium's drawing for the stage (the cassette: nothing — its own shell). */
export function mediumMarkup(m) {
  if (!m || m.medium === 'cassette') return '';
  if (m.medium === 'cd') return `${_cd(m)}<span class="m-npd-led"></span>`;
  const disk = m.medium !== 'cart'
    ? '<span class="m-npd-disk"></span><span class="m-npd-head"><i></i></span>' : '';
  const body = m.medium === 'floppy525' ? _floppy525(m) : m.medium === 'disk3' ? _disk3(m)
    : m.medium === 'floppy35' ? _floppy35(m) : _cart(m);
  return `${disk}${body}<span class="m-npd-led"></span>`;
}
