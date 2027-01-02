// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// R1 P9 — one HTML escape (utils.esc) and one duration text (utils.fmtDur).
// The old per-module copies are kept here verbatim as references: every call
// site's options must give the text its own copy gave (the only changes:
// "'" is escaped everywhere, and an Infinity / negative length reads as
// unknown where a copy without the guards printed "Infinity:NaN" / "-1:-5").

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');

const U = await import(resolve(FE, 'js/utils.js'));
const LK = await import(resolve(FE, 'js/playlist/listkit.js'));
const { esc, fmtDur } = U;

// ── the old copies (verbatim) ────────────────────────────────────────────────
const old = {
  esc4: (s) => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'),
  esc5: (s) => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'),
  libDur(sec) {                       // library.js: '—'
    if (!sec) return '—';
    const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
    return `${m}:${s.toString().padStart(2, '0')}`;
  },
  blankDur(sec) {                     // search.js, playlist/listkit.js: ''
    if (!sec) return '';
    const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
    return `${m}:${s.toString().padStart(2, '0')}`;
  },
  mobileDur(sec) {                    // mobile/views/_common.js: '' + isFinite
    if (!sec || !isFinite(sec)) return '';
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60).toString().padStart(2, '0');
    return `${m}:${s}`;
  },
  tiDur(sec) {                        // trackinfo.js _fmt: '—' + hours
    if (!sec || !isFinite(sec)) return '—';
    const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = Math.floor(sec % 60);
    const ss = s.toString().padStart(2, '0');
    return h ? `${h}:${m.toString().padStart(2, '0')}:${ss}` : `${m}:${ss}`;
  },
  clock(sec) {                        // player.js, multiroom master/slave fmt: '0:00'
    if (!isFinite(sec) || sec < 0) return '0:00';
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60).toString().padStart(2, '0');
    return `${m}:${s}`;
  },
};

const FINITE = [0, null, undefined, '', 0.4, 1, 9.99, 59.99, 60, 61.5, 187.9, 599, 3599.9,
                3600, 3725.5, 36000, 86399, '125', '3725'];
const ODD = [NaN, Infinity, -Infinity, -5, -3725];

test('esc escapes & < > " \' and reads null / undefined as empty', () => {
  assert.equal(esc(`<a href="x" title='y'>&</a>`),
    '&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;');
  assert.equal(esc(null), '');
  assert.equal(esc(undefined), '');
  assert.equal(esc(0), '0');
  assert.equal(esc(false), 'false');
  assert.equal(esc('&amp;'), '&amp;amp;');          // (not idempotent: escape once)
});

test('esc equals every old copy, but for the apostrophe the 4-character copies left', () => {
  const samples = ['', 'plain', 'Tom & Jerry', '<b>x</b>', 'say "hi"', "it's", 42, null, undefined,
                   'éö — 🎵', 'a\nb'];
  for (const s of samples) {
    assert.equal(esc(s), old.esc5(s), String(s));
    if (!String(s ?? '').includes("'")) assert.equal(esc(s), old.esc4(s), String(s));
  }
  assert.equal(old.esc4("it's"), "it's");
  assert.equal(esc("it's"), 'it&#39;s');
});

test('fmtDur: "m:ss", an hours form, and an empty text for an unknown length', () => {
  assert.equal(fmtDur(187.9), '3:07');
  assert.equal(fmtDur(3725.5), '62:05');
  assert.equal(fmtDur(3725.5, { hours: true }), '1:02:05');
  assert.equal(fmtDur(59.99, { hours: true }), '0:59');
  for (const v of [0, null, undefined, NaN, Infinity, -Infinity, -5]) {
    assert.equal(fmtDur(v), '');
    assert.equal(fmtDur(v, { empty: '—' }), '—');
    assert.equal(fmtDur(v, { empty: '0:00' }), '0:00');
  }
});

test('each call site keeps its own copy\'s text', () => {
  const sites = [
    ['library.js', (v) => fmtDur(v, { empty: '—' }), old.libDur, false],
    ['search.js / listkit.js', (v) => fmtDur(v), old.blankDur, false],
    ['listkit re-export', (v) => LK.fmtDur(v), old.blankDur, false],
    ['mobile _common.js', (v) => fmtDur(v), old.mobileDur, true],
    ['trackinfo.js _fmt', (v) => fmtDur(v, { empty: '—', hours: true }), old.tiDur, true],
    ['player / multiroom fmt', (v) => fmtDur(v, { empty: '0:00' }), old.clock, true],
  ];
  for (const [name, now, was, guarded] of sites) {
    for (const v of FINITE) assert.equal(now(v), was(v), `${name}(${String(v)})`);
    // On the odd inputs a copy either agreed already or printed garbage
    // ("Infinity:NaN", "-1:-5"), which now reads as unknown (its empty text).
    for (const v of ODD) {
      const w = was(v);
      if (/NaN|Infinity|-/.test(w)) assert.equal(now(v), was(0), `${name}(${v}) was ${w}`);
      else assert.equal(now(v), w, `${name}(${v})`);
    }
    if (guarded) assert.equal(now(NaN), was(NaN), name);
  }
});

test('listkit re-exports the shared helpers (its importers keep working)', () => {
  assert.equal(LK.esc, esc);
  assert.equal(LK.fmtDur, fmtDur);
  assert.match(read('js/mobile/views/_common.js'), /^export \{ esc, fmtDur \} from '\.\.\/\.\.\/utils\.js';$/m);
});

test('no module keeps its own escape / duration copy (cast_picker.js is a classic script)', () => {
  const files = ['admin.js', 'csdb_view.js', 'foldertree.js', 'health.js', 'library.js', 'player.js',
                 'radio.js', 'search.js', 'stations.js', 'stations/dial.js', 'trackinfo.js',
                 'playlist/listkit.js', 'mobile/views/_common.js',
                 'multiroom/app.js', 'multiroom/master.js', 'multiroom/slave.js'];
  for (const f of files) {
    const src = read(`js/${f}`);
    assert.doesNotMatch(src, /'&amp;'|&#39;/, `${f} still spells an escape table`);
    assert.doesNotMatch(src, /Math\.floor\(sec % 60\)/, `${f} still formats m:ss itself`);
  }
  // Each call site passes its own copy's options (the table above checks those options).
  const wants = [
    ['library.js', /function fmtDur\(sec\) \{\n  return _fmtDur\(sec, \{ empty: '—' \}\);\n\}/],
    ['library.js', /^import \{ esc, fmtDur as _fmtDur \} from '\.\/utils\.js';$/m],
    ['search.js', /^import \{ esc as _esc, fmtDur as _fmtDur \} from '\.\/utils\.js';$/m],
    ['trackinfo.js', /function _fmt\(sec\) \{\n  return fmtDur\(sec, \{ empty: '—', hours: true \}\);/],
    ['player.js', /function fmt\(sec\) \{\n    return fmtDur\(sec, \{ empty: '0:00' \}\);/],
    ['multiroom/master.js', /function fmt\(sec\) \{\n  return fmtDur\(sec, \{ empty: '0:00' \}\);/],
    ['multiroom/slave.js', /function fmt\(sec\) \{\n  return fmtDur\(sec, \{ empty: '0:00' \}\);/],
  ];
  for (const [f, re] of wants) assert.match(read(`js/${f}`), re, f);
  // The one copy left: cast_picker.js loads as a classic <script> (mobile.html), not a module.
  assert.match(read('mobile.html'), /<script src="\/assets\/js\/cast_picker\.js\?v=\d+" defer><\/script>/);
});
