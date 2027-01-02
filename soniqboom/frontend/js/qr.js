// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * qr.js — a QR code for a short text (the phone card's address), with no DOM
 * and no dependency.  Written from the QR Code model 2 algorithm (ISO/IEC
 * 18004): byte mode (the text as UTF-8, no ECI), versions 1–10, error
 * correction L / M / Q / H, Reed–Solomon over GF(256) (x^8+x^4+x^3+x^2+1),
 * all eight masks scored with the four penalty rules (the lowest wins; a tie
 * goes to the lower mask number, so the same text always gives the same
 * symbol), and the BCH-coded format and version information.
 *
 *   encode(text, { ecc: 'M' }) → { size, modules, version, ecc, mask }
 *       (``mask``: 0–7 forces that mask, for tests; otherwise the best one)
 *       ``modules``: a Uint8Array of size × size, row by row (index
 *       y * size + x), 1 = dark.  The smallest version that holds the text
 *       at that level; RangeError when even version 10 doesn't.
 *   toSvg(qr, { quiet: 4, px, label }) → an SVG string: white background,
 *       the dark modules as one path, black on white in either theme (a QR
 *       code needs its contrast, so no theme colours).
 */

// ── GF(256) ──────────────────────────────────────────────────────────────────
const EXP = new Uint8Array(512);
const LOG = new Uint8Array(256);
(() => {
  let v = 1;
  for (let i = 0; i < 255; i++) {
    EXP[i] = v;
    LOG[v] = i;
    v <<= 1;
    if (v & 0x100) v ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) EXP[i] = EXP[i - 255];
})();

function gfMul(a, b) {
  return a === 0 || b === 0 ? 0 : EXP[LOG[a] + LOG[b]];
}

// The generator polynomial of ``n`` EC codewords, (x − α^0)…(x − α^(n−1)),
// highest power first, its leading 1 left out.
const _gens = new Map();
function generator(n) {
  let g = _gens.get(n);
  if (g) return g;
  let poly = [1];
  for (let i = 0; i < n; i++) {
    const next = new Array(poly.length + 1).fill(0);
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];                       // × x
      next[j + 1] ^= gfMul(poly[j], EXP[i]);    // × α^i (− is + in GF(2^8))
    }
    poly = next;
  }
  g = Uint8Array.from(poly.slice(1));
  _gens.set(n, g);
  return g;
}

/** The ``n`` Reed–Solomon EC codewords of ``data`` (an array of bytes). */
export function rsRemainder(data, n) {
  const g = generator(n);
  const rem = new Uint8Array(n);
  for (const byte of data) {
    const factor = byte ^ rem[0];
    rem.copyWithin(0, 1);
    rem[n - 1] = 0;
    if (factor) for (let i = 0; i < n; i++) rem[i] ^= gfMul(g[i], factor);
  }
  return rem;
}

// ── Capacity (ISO/IEC 18004 table 9, versions 1–10) ─────────────────────────
// Per version and level: [EC codewords per block, blocks of group 1, data
// codewords in each, blocks of group 2, data codewords in each].
const BLOCKS = {
  1:  { L: [7, 1, 19, 0, 0],   M: [10, 1, 16, 0, 0], Q: [13, 1, 13, 0, 0], H: [17, 1, 9, 0, 0] },
  2:  { L: [10, 1, 34, 0, 0],  M: [16, 1, 28, 0, 0], Q: [22, 1, 22, 0, 0], H: [28, 1, 16, 0, 0] },
  3:  { L: [15, 1, 55, 0, 0],  M: [26, 1, 44, 0, 0], Q: [18, 2, 17, 0, 0], H: [22, 2, 13, 0, 0] },
  4:  { L: [20, 1, 80, 0, 0],  M: [18, 2, 32, 0, 0], Q: [26, 2, 24, 0, 0], H: [16, 4, 9, 0, 0] },
  5:  { L: [26, 1, 108, 0, 0], M: [24, 2, 43, 0, 0], Q: [18, 2, 15, 2, 16], H: [22, 2, 11, 2, 12] },
  6:  { L: [18, 2, 68, 0, 0],  M: [16, 4, 27, 0, 0], Q: [24, 4, 19, 0, 0], H: [28, 4, 15, 0, 0] },
  7:  { L: [20, 2, 78, 0, 0],  M: [18, 4, 31, 0, 0], Q: [18, 2, 14, 4, 15], H: [26, 4, 13, 1, 14] },
  8:  { L: [24, 2, 97, 0, 0],  M: [22, 2, 38, 2, 39], Q: [22, 4, 18, 2, 19], H: [26, 4, 14, 2, 15] },
  9:  { L: [30, 2, 116, 0, 0], M: [22, 3, 36, 2, 37], Q: [20, 4, 16, 4, 17], H: [24, 4, 12, 4, 13] },
  10: { L: [18, 2, 68, 2, 69], M: [26, 4, 43, 1, 44], Q: [24, 6, 19, 2, 20], H: [28, 6, 15, 2, 16] },
};
export const MAX_VERSION = 10;
const ECC_BITS = { L: 1, M: 0, Q: 3, H: 2 };
const ALIGN = { 1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
                7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50] };

/** Data codewords of ``version`` at ``ecc``. */
export function dataCodewords(version, ecc) {
  const [, b1, d1, b2, d2] = BLOCKS[version][ecc];
  return b1 * d1 + b2 * d2;
}

// Bits of the byte-mode character count.
const countBits = (version) => (version < 10 ? 8 : 16);

/** The most bytes ``version`` holds at ``ecc`` in byte mode. */
export function byteCapacity(version, ecc) {
  return Math.floor((dataCodewords(version, ecc) * 8 - 4 - countBits(version)) / 8);
}

// ── Format and version information (BCH) ────────────────────────────────────
function bchRemainder(value, poly, polyDegree) {
  let v = value << polyDegree;
  for (let bit = 31; bit >= polyDegree; bit--) {
    if ((v >>> bit) & 1) v ^= poly << (bit - polyDegree);
  }
  return v;
}

/** The 15 format bits of (``ecc``, ``mask``), the 0x5412 mask applied. */
export function formatBits(ecc, mask) {
  const data = (ECC_BITS[ecc] << 3) | mask;
  return ((data << 10) | bchRemainder(data, 0x537, 10)) ^ 0x5412;
}

/** The 18 version bits (versions 7 and up). */
export function versionBits(version) {
  return (version << 12) | bchRemainder(version, 0x1f25, 12);
}

// ── The symbol ───────────────────────────────────────────────────────────────
class Grid {
  constructor(version) {
    this.version = version;
    this.size = 17 + 4 * version;
    this.dark = new Uint8Array(this.size * this.size);
    this.fixed = new Uint8Array(this.size * this.size);   // function modules
  }
  set(x, y, on) {
    const i = y * this.size + x;
    this.dark[i] = on ? 1 : 0;
    this.fixed[i] = 1;
  }
  isFixed(x, y) { return this.fixed[y * this.size + x] === 1; }
}

function drawFinder(g, cx, cy) {
  // the 7×7 finder with its one-module light separator, centred at (cx, cy)
  for (let dy = -4; dy <= 4; dy++) {
    for (let dx = -4; dx <= 4; dx++) {
      const x = cx + dx, y = cy + dy;
      if (x < 0 || y < 0 || x >= g.size || y >= g.size) continue;
      const ring = Math.max(Math.abs(dx), Math.abs(dy));
      g.set(x, y, ring !== 2 && ring !== 4);
    }
  }
}

function drawAlignment(g, cx, cy) {
  for (let dy = -2; dy <= 2; dy++) {
    for (let dx = -2; dx <= 2; dx++) {
      g.set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
    }
  }
}

function drawFunctionPatterns(g) {
  const n = g.size;
  for (let i = 0; i < n; i++) {               // timing: dark on even modules
    g.set(6, i, i % 2 === 0);
    g.set(i, 6, i % 2 === 0);
  }
  drawFinder(g, 3, 3);
  drawFinder(g, n - 4, 3);
  drawFinder(g, 3, n - 4);
  const pos = ALIGN[g.version];
  for (const ay of pos) {
    for (const ax of pos) {
      // (not where a finder sits)
      if ((ax === 6 && ay === 6) || (ax === 6 && ay === pos[pos.length - 1])
          || (ax === pos[pos.length - 1] && ay === 6)) continue;
      drawAlignment(g, ax, ay);
    }
  }
  drawFormat(g, 0, 'M');                       // (reserves the areas; drawn again later)
  drawVersion(g);
}

function drawFormat(g, mask, ecc) {
  const bits = formatBits(ecc, mask);
  const n = g.size;
  const bit = (i) => ((bits >>> i) & 1) === 1;
  // first copy, around the top-left finder: bits 0–7 down column 8 (row 6,
  // the timing row, skipped), bits 8–14 leftwards along row 8 (column 6 skipped)
  for (let i = 0; i <= 5; i++) g.set(8, i, bit(i));
  g.set(8, 7, bit(6));
  g.set(8, 8, bit(7));
  g.set(7, 8, bit(8));
  for (let i = 9; i < 15; i++) g.set(14 - i, 8, bit(i));
  // second copy: bits 0–7 along row 8 from the right edge, bits 8–14 up
  // column 8 at the bottom
  for (let i = 0; i < 8; i++) g.set(n - 1 - i, 8, bit(i));
  for (let i = 8; i < 15; i++) g.set(8, n - 15 + i, bit(i));
  g.set(8, n - 8, true);                       // the dark module
}

function drawVersion(g) {
  if (g.version < 7) return;
  const bits = versionBits(g.version);
  const n = g.size;
  for (let i = 0; i < 18; i++) {
    const on = ((bits >>> i) & 1) === 1;
    const a = n - 11 + (i % 3), b = Math.floor(i / 3);
    g.set(a, b, on);                           // top right
    g.set(b, a, on);                           // bottom left
  }
}

// The codeword bits into the free modules: two-column strips from the right
// edge leftwards (the timing column skipped), up and down in turn.
function placeData(g, codewords) {
  const n = g.size;
  const total = codewords.length * 8;
  let k = 0;
  let upward = true;
  for (let right = n - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let step = 0; step < n; step++) {
      const y = upward ? n - 1 - step : step;
      for (let dx = 0; dx < 2; dx++) {
        const x = right - dx;
        if (g.isFixed(x, y)) continue;
        // (past the last codeword: the remainder bits, light)
        const on = k < total && ((codewords[k >>> 3] >>> (7 - (k & 7))) & 1) === 1;
        g.dark[y * n + x] = on ? 1 : 0;
        k++;
      }
    }
    upward = !upward;
  }
}

const MASKS = [
  (x, y) => (x + y) % 2 === 0,
  (x, y) => y % 2 === 0,
  (x, y) => x % 3 === 0,
  (x, y) => (x + y) % 3 === 0,
  (x, y) => (Math.floor(y / 2) + Math.floor(x / 3)) % 2 === 0,
  (x, y) => ((x * y) % 2) + ((x * y) % 3) === 0,
  (x, y) => (((x * y) % 2) + ((x * y) % 3)) % 2 === 0,
  (x, y) => (((x + y) % 2) + ((x * y) % 3)) % 2 === 0,
];

function applyMask(g, mask) {
  const n = g.size, fn = MASKS[mask];
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      if (!g.isFixed(x, y) && fn(x, y)) g.dark[y * n + x] ^= 1;
    }
  }
}

// The four penalty rules (ISO/IEC 18004 7.8.3).  Exported for the tests.
export function penalty(dark, n) {
  let score = 0;
  const at = (x, y) => dark[y * n + x];
  // N1: a run of 5 or more modules of one colour in a row or column: 3 + (run − 5)
  // N3: 1:1:3:1:1 (dark-light-dark×3-light-dark) with 4 light modules on
  //     either side (the area outside the symbol counts as light): 40 each
  const finderLike = (line) => {
    let hits = 0;
    const p = [1, 0, 1, 1, 1, 0, 1];
    const padded = [0, 0, 0, 0, ...line, 0, 0, 0, 0];
    for (let i = 0; i + 7 <= padded.length; i++) {
      let ok = true;
      for (let j = 0; j < 7; j++) if (padded[i + j] !== p[j]) { ok = false; break; }
      if (!ok) continue;
      const before = i >= 4 && padded.slice(i - 4, i).every((v) => v === 0);
      const after = i + 11 <= padded.length && padded.slice(i + 7, i + 11).every((v) => v === 0);
      if (before) hits++;
      if (after) hits++;
    }
    return hits;
  };
  for (let pass = 0; pass < 2; pass++) {
    for (let a = 0; a < n; a++) {
      const line = new Array(n);
      for (let b = 0; b < n; b++) line[b] = pass === 0 ? at(b, a) : at(a, b);
      let run = 1;
      for (let b = 1; b <= n; b++) {
        if (b < n && line[b] === line[b - 1]) { run++; continue; }
        if (run >= 5) score += 3 + (run - 5);
        run = 1;
      }
      score += 40 * finderLike(line);
    }
  }
  // N2: each 2×2 block of one colour: 3
  for (let y = 0; y < n - 1; y++) {
    for (let x = 0; x < n - 1; x++) {
      const v = at(x, y);
      if (v === at(x + 1, y) && v === at(x, y + 1) && v === at(x + 1, y + 1)) score += 3;
    }
  }
  // N4: 10 for each full 5 % the dark share is away from 50 %
  let darkCount = 0;
  for (let i = 0; i < dark.length; i++) darkCount += dark[i];
  score += 10 * Math.floor(Math.abs(darkCount * 100 / dark.length - 50) / 5);
  return score;
}

function utf8(text) {
  if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(text);
  return Uint8Array.from(unescape(encodeURIComponent(text)), (c) => c.charCodeAt(0));
}

// The data codewords: mode, count, the bytes, terminator, padding.
function dataStream(bytes, version, ecc) {
  const cap = dataCodewords(version, ecc);
  const bits = [];
  const put = (value, len) => { for (let i = len - 1; i >= 0; i--) bits.push((value >>> i) & 1); };
  put(0b0100, 4);                              // byte mode
  put(bytes.length, countBits(version));
  for (const b of bytes) put(b, 8);
  put(0, Math.min(4, cap * 8 - bits.length));  // terminator
  while (bits.length % 8) bits.push(0);
  const out = [];
  for (let i = 0; i < bits.length; i += 8) {
    let v = 0;
    for (let j = 0; j < 8; j++) v = (v << 1) | bits[i + j];
    out.push(v);
  }
  for (let pad = 0xec; out.length < cap; pad ^= 0xec ^ 0x11) out.push(pad);
  return out;
}

// The final codeword sequence: data split into blocks, each block's EC,
// then interleaved (data column by column, then EC column by column).
export function codewords(data, version, ecc) {
  const [ecLen, b1, d1, b2, d2] = BLOCKS[version][ecc];
  const blocks = [];
  let off = 0;
  for (let i = 0; i < b1 + b2; i++) {
    const len = i < b1 ? d1 : d2;
    const d = data.slice(off, off + len);
    off += len;
    blocks.push({ d, ec: rsRemainder(d, ecLen) });
  }
  const out = [];
  const maxD = Math.max(d1, d2);
  for (let i = 0; i < maxD; i++) for (const b of blocks) if (i < b.d.length) out.push(b.d[i]);
  for (let i = 0; i < ecLen; i++) for (const b of blocks) out.push(b.ec[i]);
  return out;
}

export function encode(text, opts = {}) {
  const ecc = opts.ecc || 'M';
  if (!(ecc in ECC_BITS)) throw new RangeError(`unknown error correction level ${ecc}`);
  const bytes = utf8(String(text));
  let version = 0;
  for (let v = 1; v <= MAX_VERSION; v++) {
    if (bytes.length <= byteCapacity(v, ecc)) { version = v; break; }
  }
  if (!version) {
    throw new RangeError(`too long for a version ${MAX_VERSION} QR code at level ${ecc}: `
      + `${bytes.length} bytes (at most ${byteCapacity(MAX_VERSION, ecc)})`);
  }
  const cw = codewords(dataStream(bytes, version, ecc), version, ecc);
  // (``opts.mask``: that mask instead of the best-scoring one — for tests)
  const forced = Number.isInteger(opts.mask) && opts.mask >= 0 && opts.mask < 8 ? opts.mask : null;
  let best = null;
  for (let mask = 0; mask < 8; mask++) {
    if (forced !== null && mask !== forced) continue;
    const g = new Grid(version);
    drawFunctionPatterns(g);
    placeData(g, cw);
    applyMask(g, mask);
    drawFormat(g, mask, ecc);
    const score = penalty(g.dark, g.size);
    if (!best || score < best.score) best = { score, g, mask };
  }
  return { size: best.g.size, modules: best.g.dark, version, ecc, mask: best.mask };
}

const _escXml = (s) => String(s).replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export function toSvg(qr, opts = {}) {
  const quiet = Number.isInteger(opts.quiet) && opts.quiet >= 0 ? opts.quiet : 4;
  const n = qr.size, total = n + 2 * quiet;
  let d = '';
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      if (qr.modules[y * n + x]) d += `M${x + quiet} ${y + quiet}h1v1h-1z`;
    }
  }
  const dim = opts.px ? ` width="${total * opts.px}" height="${total * opts.px}"` : '';
  const label = opts.label ? ` role="img" aria-label="${_escXml(opts.label)}"` : ' aria-hidden="true"';
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}"${dim}`
    + ` shape-rendering="crispEdges"${label}>`
    + `<rect width="${total}" height="${total}" fill="#fff"/>`
    + `<path d="${d}" fill="#000"/></svg>`;
}
