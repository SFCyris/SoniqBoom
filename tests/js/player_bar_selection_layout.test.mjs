// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Desktop layout rules from the UX5 QA fixes:
// - the player bar's flanks (.player-art-info / .player-right) pass 420 px only
//   where the centre column keeps the seek row's full 720 px, so no window
//   width gets a narrower seek bar than v2.4.0 (flanks 32%, max 420, seek row
//   max 480);
// - the "Converting…" label stays whole in a narrow title column (the time
//   left and the bar give way, by container queries);
// - the selection bar floats over the foot of the list, clear of the column
//   header, with room below the last row that is given back only where that
//   moves nothing (library.js _placeSelectionBar / _releaseSelBarRoom, run as is).
// Run: node --test tests/js/player_bar_selection_layout.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const CSS = readFileSync(resolve(HERE, '../../soniqboom/frontend/css/app.css'), 'utf8');
const LIB = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const rule = (sel) => {
  const i = CSS.indexOf(`\n${sel} {`);
  assert.ok(i >= 0, `${sel} rule`);
  return CSS.slice(i, CSS.indexOf('\n}', i));
};

const FLANK = 'max-width: min(560px, max(420px, calc(50% - 376px)));';
test('both flanks share the seek-first max-width', () => {
  assert.ok(rule('.player-art-info').includes(FLANK));
  assert.ok(rule('.player-right').includes(FLANK));
  assert.match(rule('.player-progress'), /max-width: 720px;/);
});

test('modelled seek row: never narrower than v2.4.0, wider from about 1440 px', () => {
  const GAPS = 32;                      // #player-bar gap 16 px × 2
  const clamp = (lo, v, hi) => Math.max(lo, Math.min(v, hi));
  // (the shipped numbers, read from the rule)
  const m = rule('.player-art-info').match(/max-width: min\((\d+)px, max\((\d+)px, calc\(50% - (\d+)px\)\)\);/);
  assert.ok(m, 'flank max-width formula');
  const [hi, lo, off] = m.slice(1).map(Number);
  for (let win = 1024; win <= 2560; win += 8) {
    const bar = win - 32;               // #player-bar padding 0 16px
    const oldFlank = clamp(260, 0.32 * bar, 420);
    const newFlank = clamp(260, 0.32 * bar, Math.min(hi, Math.max(lo, bar / 2 - off)));
    const oldRow = Math.min(480, bar - 2 * oldFlank - GAPS);
    const newRow = Math.min(720, bar - 2 * newFlank - GAPS);
    assert.ok(newRow >= oldRow - 0.01, `${win}: ${newRow} < ${oldRow}`);
    if (win >= 1440) assert.ok(newRow > oldRow, `${win}: not wider`);
    assert.ok(newFlank >= oldFlank, `${win}: title column narrower`);
  }
});

test('the Converting… label stays whole: time left, then the bar give way', () => {
  // (the container only where its width can't come from its content: the title
  // block fills its column while the notice shows — a short title can't shrink it)
  assert.match(CSS, /@supports selector\(:has\(\*\)\) \{\s*\.converting-badge\.has-progress \{ container-type: inline-size; \}\s*\.player-meta:has\(> \.converting-badge\.has-progress:not\(\[hidden\]\)\) \{ flex: 1 1 auto; \}/);
  assert.doesNotMatch(CSS, /\n\.converting-badge \{ container-type/);
  assert.match(CSS, /\.converting-badge\.has-progress \.progress-label \{ flex: none; \}/);
  assert.match(CSS, /@container \(max-width: 195px\) \{\s*\.converting-badge\.has-progress \.progress-eta \{ display: none; \}/);
  assert.match(CSS, /@container \(max-width: 139px\) \{\s*\.converting-badge\.has-progress \.progress-bar \{ display: none; \}/);
  assert.match(rule('.converting-badge.has-progress .progress-bar'), /min-width: 0;/);
});

// ── the selection bar, run as is with stub elements ──
function harness({ scrolledToEnd = false } = {}) {
  const src = LIB.match(/const SEL_BAR_GAP = 8;\nfunction _placeSelectionBar\(\) \{[\s\S]*?\n\}\nfunction _releaseSelBarRoom\(\) \{[\s\S]*?\n\}/);
  assert.ok(src, 'selection-bar placement functions');
  const cls = new Set();
  const wrap = {
    style: { display: '' }, offsetTop: 93, clientHeight: 655, offsetWidth: 1216, clientWidth: 1204,
    scrollHeight: 6000, scrollTop: scrolledToEnd ? 6000 - 655 : 400,
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c) },
  };
  const bar = { hidden: false, offsetHeight: 34, style: {} };
  const fn = new Function('selBar', '_listWrap', 'getComputedStyle',
    `${src[0]}\nreturn { _placeSelectionBar, _releaseSelBarRoom };`)(
    bar, wrap, () => ({ paddingBottom: cls.has('sel-bar-room') ? '52px' : '4px' }));
  return { fn, wrap, bar, cls };
}

test('the bar sits at the foot of the list, clear of the scrollbar and the A–Z rail', () => {
  const h = harness();
  h.fn._placeSelectionBar();
  assert.equal(h.bar.style.top, `${93 + 655 - 34 - 8}px`);      // over the foot, not the header (93)
  assert.equal(h.bar.style.right, `${12 + 8}px`);               // past a 12 px scrollbar
  assert.equal(h.bar.style.left, '8px');
  assert.ok(h.cls.has('sel-bar-room'));
  h.cls.add('az-padded');
  h.fn._placeSelectionBar();
  assert.equal(h.bar.style.left, '34px');
});

test('hiding gives the room back unless the list is scrolled to its end (no row moves)', () => {
  const a = harness();
  a.fn._placeSelectionBar(); a.bar.hidden = true; a.fn._placeSelectionBar();
  assert.equal(a.cls.has('sel-bar-room'), false);
  const b = harness({ scrolledToEnd: true });
  b.fn._placeSelectionBar(); b.bar.hidden = true; b.fn._placeSelectionBar();
  assert.equal(b.cls.has('sel-bar-room'), true);
});

test('the list keeps room for the bar below its last row; scrolling away gives it back', () => {
  assert.match(CSS, /#track-list-wrap\.sel-bar-room \{ padding-bottom: 52px; \}/);
  assert.match(LIB, /_listWrap\?\.addEventListener\('scroll', \(\) => \{\n  if \(selBar && selBar\.hidden && _listWrap\.classList\.contains\('sel-bar-room'\)\) _releaseSelBarRoom\(\);/);
});

test('J / K keep the focused row above the bar (the track list\'s bottom inset)', () => {
  const VL = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/vlist.js'), 'utf8');
  assert.match(VL, /const clear = Math\.max\(rowH, view - \(opts\.bottomInset \? opts\.bottomInset\(\) : 0\)\);/);
  assert.match(VL, /if \(v >= cur && v \+ rowH <= cur \+ clear\) \{ render\(false\); return; \}\n\s*wantV = v < cur \? v : v \+ rowH - clear;/);
  assert.match(LIB, /offset: \(\) => _theadH, topInset: \(\) => _theadH,\n  bottomInset: \(\) => _selBarInset\(\),/);
  assert.match(LIB, /function _selBarInset\(\) \{\n  return selBar && !selBar\.hidden \? selBar\.offsetHeight \+ 2 \* SEL_BAR_GAP : 0;\n\}/);
});

test('printing leaves the bar and its room out', () => {
  const pr = CSS.slice(CSS.indexOf('@media print {'));
  assert.match(pr.slice(0, 1200), /#selection-bar \{\s*display: none !important;/);
  assert.match(pr.slice(0, 1400), /#track-list-wrap\.sel-bar-room \{ padding-bottom: 0; \}/);
});
