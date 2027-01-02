// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The QR encoder (soniqboom/frontend/js/qr.js) against the standard: a known
// Reed–Solomon block, the 32 format words from the BCH rule, the version
// words, byte capacities v1–v10, the symbol's fixed patterns, deterministic
// mask choice.  (That phones read it: the CoreImage decode in the P1 notes.)
// Run: node --test tests/js/qr.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { encode, toSvg, rsRemainder, formatBits, versionBits, byteCapacity,
         dataCodewords, codewords, penalty, MAX_VERSION } from '../../soniqboom/frontend/js/qr.js';

test('Reed–Solomon: the 1-M block of "HELLO WORLD" (ISO/IEC 18004 annex I)', () => {
  const data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17];
  assert.deepEqual([...rsRemainder(data, 10)], [196, 35, 39, 119, 235, 215, 231, 226, 93, 23]);
});

test('Reed–Solomon: data + EC is a codeword (divisible by the generator: every syndrome 0)', () => {
  // syndromes S_i = c(α^i), i = 0..n-1, over GF(256) / 0x11d
  const exp = [], log = [];
  let v = 1;
  for (let i = 0; i < 255; i++) { exp[i] = v; log[v] = i; v <<= 1; if (v & 256) v ^= 0x11d; }
  const mul = (a, b) => (a && b ? exp[(log[a] + log[b]) % 255] : 0);
  for (const n of [7, 10, 16, 18, 22, 26, 30]) {
    const data = Array.from({ length: 40 }, (_, i) => (i * 37 + n) & 255);
    const cw = [...data, ...rsRemainder(data, n)];
    for (let i = 0; i < n; i++) {
      let s = 0;
      for (const c of cw) s = mul(s, exp[i]) ^ c;
      assert.equal(s, 0, `n=${n} S${i}`);
    }
  }
});

test('format words: all 32 (level, mask) pairs from the BCH(15,5) rule, and the spec table spot values', () => {
  const ECC = { L: 1, M: 0, Q: 3, H: 2 };
  const seen = new Set();
  for (const [ecc, eb] of Object.entries(ECC)) {
    for (let mask = 0; mask < 8; mask++) {
      const data = (eb << 3) | mask;
      // long division by x^10+x^8+x^5+x^4+x^2+x+1, written out independently
      let r = data << 10;
      for (let i = 14; i >= 10; i--) if (r & (1 << i)) r ^= 0b10100110111 << (i - 10);
      const want = ((data << 10) | r) ^ 0b101010000010010;
      assert.equal(formatBits(ecc, mask), want, `${ecc}${mask}`);
      seen.add(want);
    }
  }
  assert.equal(seen.size, 32);
  // (ISO/IEC 18004 table C.1)
  assert.equal(formatBits('L', 0).toString(2).padStart(15, '0'), '111011111000100');
  assert.equal(formatBits('M', 0).toString(2).padStart(15, '0'), '101010000010010');
  assert.equal(formatBits('Q', 0).toString(2).padStart(15, '0'), '011010101011111');
  assert.equal(formatBits('H', 0).toString(2).padStart(15, '0'), '001011010001001');
  assert.equal(formatBits('M', 5).toString(2).padStart(15, '0'), '100000011001110');
});

test('version words 7–10 (ISO/IEC 18004 table D.1)', () => {
  assert.equal(versionBits(7), 0x07c94);
  assert.equal(versionBits(8), 0x085bc);
  assert.equal(versionBits(9), 0x09a99);
  assert.equal(versionBits(10), 0x0a4d3);
});

test('capacity: byte mode at M, v1–v10; every version/level fills the symbol exactly', () => {
  assert.deepEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((v) => byteCapacity(v, 'M')),
                   [14, 26, 42, 62, 84, 106, 122, 152, 180, 213]);
  assert.deepEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((v) => byteCapacity(v, 'L')),
                   [17, 32, 53, 78, 106, 134, 154, 192, 230, 271]);
  assert.deepEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((v) => byteCapacity(v, 'H')),
                   [7, 14, 24, 34, 44, 58, 64, 84, 98, 119]);
  const total = [0, 26, 44, 70, 100, 134, 172, 196, 242, 292, 346];
  for (let v = 1; v <= MAX_VERSION; v++) {
    for (const e of 'LMQH') {
      const cw = codewords(new Array(dataCodewords(v, e)).fill(0), v, e);
      assert.equal(cw.length, total[v], `v${v}-${e}`);
    }
  }
});

test('the edges at M: the most bytes a version holds pick it, one more the next', () => {
  for (let v = 1; v < MAX_VERSION; v++) {
    const cap = byteCapacity(v, 'M');
    assert.equal(encode('a'.repeat(cap)).version, v);
    assert.equal(encode('a'.repeat(cap + 1)).version, v + 1);
  }
  assert.equal(encode('a'.repeat(213)).version, 10);
  assert.throws(() => encode('a'.repeat(214)), RangeError);
  assert.throws(() => encode('x', { ecc: 'Z' }), RangeError);
});

function finderAt(q, x0, y0) {
  for (let y = 0; y < 7; y++) for (let x = 0; x < 7; x++) {
    const ring = Math.max(Math.abs(x - 3), Math.abs(y - 3));
    if (q.modules[(y0 + y) * q.size + x0 + x] !== (ring === 2 ? 0 : 1)) return false;
  }
  return true;
}

test('a 9-character and a 120-character URL: size, finders, timing, dark module, format copies agree', () => {
  for (const [text, version] of [['http://a/', 1], ['https://music.example.org/' + 'p'.repeat(94), 7]]) {
    const q = encode(text);
    assert.equal(q.version, version, text.length);
    assert.equal(q.size, 17 + 4 * version);
    const n = q.size, at = (x, y) => q.modules[y * n + x];
    assert.ok(finderAt(q, 0, 0) && finderAt(q, n - 7, 0) && finderAt(q, 0, n - 7));
    for (let i = 8; i < n - 8; i++) {
      assert.equal(at(i, 6), i % 2 === 0 ? 1 : 0);
      assert.equal(at(6, i), i % 2 === 0 ? 1 : 0);
    }
    assert.equal(at(8, n - 8), 1);
    // both copies of the format word read the same (level M, the chosen mask)
    const a = [], b = [];
    for (let i = 0; i <= 5; i++) a.push(at(8, i));
    a.push(at(8, 7), at(8, 8), at(7, 8));
    for (let i = 9; i < 15; i++) a.push(at(14 - i, 8));
    for (let i = 0; i < 8; i++) b.push(at(n - 1 - i, 8));
    for (let i = 8; i < 15; i++) b.push(at(8, n - 15 + i));
    assert.deepEqual(a, b);
    const word = a.reduce((w, bit, i) => w | (bit << i), 0);
    assert.equal(word, formatBits('M', q.mask));
  }
});

test('the mask choice is deterministic and is the lowest penalty', () => {
  const text = 'https://music.example.org/soniqboom';
  const q1 = encode(text), q2 = encode(text);
  assert.equal(q1.mask, q2.mask);
  assert.deepEqual([...q1.modules], [...q2.modules]);
  const scores = [0, 1, 2, 3, 4, 5, 6, 7].map((m) => penalty(encode(text, { mask: m }).modules, q1.size));
  assert.equal(scores[q1.mask], Math.min(...scores));
  assert.equal(scores.indexOf(Math.min(...scores)), q1.mask);           // (a tie: the lower mask)
  // a forced mask gives a different symbol with that mask in its format word
  const other = encode(text, { mask: (q1.mask + 1) % 8 });
  assert.equal(other.mask, (q1.mask + 1) % 8);
  assert.notDeepEqual([...other.modules], [...q1.modules]);
});

test('penalty rules on hand-made grids', () => {
  // all light 5×5: N1 5 rows + 5 columns of 5 → 10×3; N2 16 blocks → 48; N4 50 % off → 100
  assert.equal(penalty(new Uint8Array(25), 5), 30 + 48 + 100);
  // a checkerboard 4×4: no runs, no blocks, 50 % dark
  const cb = Uint8Array.from({ length: 16 }, (_, i) => ((i % 4) + Math.floor(i / 4)) % 2);
  assert.equal(penalty(cb, 4), 0);
});

test('penalty rule N3: a 1:1:3:1:1 finder look-alike with 4 light modules counts 40 each side', () => {
  // 11×11, all light but row 0 = 0000 1011101 (light padding beyond the edge):
  // N1 rows 10×9 + columns 4×9 + 5×8 + 2×9 = 184; N2 93 blocks × 3 = 279;
  // N3 2 × 40 = 80 (light before and after); N4 5/121 dark → 9 steps × 10 = 90
  const n = 11, g = new Uint8Array(n * n);
  [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1].forEach((v, i) => { g[i] = v; });
  assert.equal(penalty(g, n), 184 + 279 + 80 + 90);
});

test('toSvg: one path, black on white, the quiet zone, a label when asked', () => {
  const q = encode('http://a/');
  const svg = toSvg(q, { px: 4, label: 'QR code of <x>' });
  assert.match(svg, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg" viewBox="0 0 29 29" width="116" height="116"/);
  assert.equal((svg.match(/<path /g) || []).length, 1);
  assert.match(svg, /<rect width="29" height="29" fill="#fff"\/>/);
  assert.match(svg, /fill="#000"/);
  assert.match(svg, /aria-label="QR code of &lt;x&gt;"/);
  const dark = q.modules.reduce((s, v) => s + v, 0);
  assert.equal((svg.match(/h1v1h-1z/g) || []).length, dark);
  assert.match(toSvg(q, { quiet: 0 }), /viewBox="0 0 21 21"/);
  assert.match(toSvg(q), /aria-hidden="true"/);
});
