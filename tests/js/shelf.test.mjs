// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Home's shelf (js/shelf.js): the pure rules behind the owner's decisions —
// one arrow click pages about one screen, each arrow hidden at its end, the
// last visible card always cut (the peek), roving focus.  The DOM behaviour
// (hover arrows, snap, wheel, keys, drag) is checked in three browsers by the
// static harness (PLAN §4 P2).
// Run: node --test tests/js/shelf.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  pageStep, arrowState, peekWidth, rovingNext, nearestIndex, defaultCoverUrl,
  EDGE, PEEK_MIN_CUT, PEEK_MAX_GROW,
} from '../../soniqboom/frontend/js/shelf.js';

const here = dirname(fileURLToPath(import.meta.url));
const src = (p) => readFileSync(resolve(here, '../../soniqboom/frontend', p), 'utf8');

test('pageStep: one screen less one card and its gap, never under 200 px', () => {
  assert.equal(pageStep(1384, 154, 16), 1214);
  assert.equal(pageStep(800, 154, 16), 630);
  assert.equal(pageStep(300, 154, 16), 200);     // a narrow shelf still moves
  assert.equal(pageStep(0, 0, 0), 200);
  assert.equal(pageStep(1000.6, 154.2, 16), 830);
});

test('arrowState: start / middle / end / no overflow', () => {
  const start = arrowState(0, 2000, 1000);
  assert.deepEqual([start.overflow, start.left, start.right, start.atStart, start.scrolled, start.atEnd],
                   [true, false, true, true, false, false]);
  assert.equal(arrowState(EDGE, 2000, 1000).left, false);     // within the slack: still the start
  assert.equal(arrowState(EDGE + 1, 2000, 1000).left, true);
  const mid = arrowState(500, 2000, 1000);
  assert.deepEqual([mid.left, mid.right, mid.atStart, mid.scrolled, mid.atEnd], [true, true, false, true, false]);
  const end = arrowState(1000, 2000, 1000);
  assert.deepEqual([end.left, end.right, end.atStart, end.scrolled, end.atEnd], [true, false, false, false, true]);
  assert.equal(arrowState(1000 - EDGE, 2000, 1000).right, false);
  assert.equal(arrowState(1000 - EDGE - 1, 2000, 1000).right, true);
  const none = arrowState(0, 1000, 1000);
  assert.deepEqual([none.overflow, none.left, none.right, none.atStart, none.scrolled, none.atEnd],
                   [false, false, false, false, false, false]);
  // fractional sub-pixel overflow (zoomed pages) counts as none
  assert.equal(arrowState(0, 1003.5, 1000).overflow, false);
});

// Where the shelf ends at scroll 0 for cards ``w`` wide.
function ending(W, w, gap, pad, lead = 0) {
  const avail = W - pad - lead, unit = w + gap;
  const k = Math.floor(avail / unit), r = avail - k * unit;
  return r > w ? { show: 0, cut: 0 } : { show: r, cut: w - r };
}

test('peekWidth: never ends on a card edge and never more than 12 % wider (desktop cards)', () => {
  for (const [cw, gap, pad] of [[154, 16, 28], [116, 16, 28], [183, 16, 28], [240, 16, 28]]) {
    for (let W = 700; W <= 2600; W++) {
      const w = peekWidth(W, cw, gap, pad);
      assert.ok(w >= cw && w <= Math.floor(cw * (1 + PEEK_MAX_GROW)), `width ${w} for ${cw} at ${W}`);
      const e = ending(W, w, gap, pad);
      assert.ok(e.show > 0 && e.cut > 0, `ends on an edge: card ${cw} → ${w} at W=${W}`);
      assert.ok(e.cut >= PEEK_MIN_CUT, `cut ${e.cut} < 24 for card ${cw} → ${w} at W=${W}`);
    }
  }
});

test('peekWidth: natural layout kept when it already peeks; widened when it ends on an edge', () => {
  // 28 + 5×170 + 160: the 6th card would end 6 px before the edge, in its gap
  const W = 28 + 5 * 170 + 160;
  assert.equal(ending(W, 154, 16, 28).cut, 0);
  const w = peekWidth(W, 154, 16, 28);
  assert.ok(w > 154 && w <= 172, `widened to ${w}`);
  // 28 + 5×170 + 80 → card 6 shows 80 px, cut 74: already fine
  assert.equal(peekWidth(28 + 5 * 170 + 80, 154, 16, 28), 154);
});

// With two or three cards in view, 12 % cannot always reach a 24 px cut: the
// width closest to it is used, and the shelf still never ends on a card edge.
test('peekWidth: phone cards (132 / 102 / 220 px, gap 11) never end on an edge', () => {
  for (const cw of [132, 102, 220]) {
    let reached = 0, all = 0;
    for (let W = 320; W <= 1366; W++) {
      const w = peekWidth(W, cw, 11, 11);
      assert.ok(w >= cw && w <= Math.floor(cw * 1.12));
      const e = ending(W, w, 11, 11);
      assert.ok(e.show > 0 && e.cut > 0, `phone: ends on an edge at W=${W} (w=${w})`);
      all++; if (e.cut >= PEEK_MIN_CUT && e.show >= 24) reached++;
    }
    assert.ok(reached / all > 0.9, `card ${cw}: 24 px peek reached at ${reached}/${all} widths`);
  }
  // the common phone widths get the full peek with the phone's card
  for (const W of [360, 375, 390, 393, 414, 430]) {
    const e = ending(W, peekWidth(W, 132, 11, 11), 11, 11);
    assert.ok(e.cut >= PEEK_MIN_CUT && e.show >= 24, `W=${W}: show ${e.show} cut ${e.cut}`);
  }
});

test('peekWidth: all cards fit → nothing to peek, width unchanged; a wide lead card is accounted for', () => {
  assert.equal(peekWidth(1440, 154, 16, 28, { count: 3 }), 154);
  // resume card 494 + gap in front of the minis (116 px): never on an edge
  for (let W = 760; W <= 2600; W++) {
    const w = peekWidth(W, 116, 16, 28, { lead: 494 + 16 });
    const e = ending(W, w, 16, 28, 494 + 16);
    assert.ok(e.show > 0 && e.cut > 0, `lead: ends on an edge at W=${W}`);
  }
  assert.equal(peekWidth(0, 154, 16, 28), 154);
  assert.equal(peekWidth(1000, 0, 16, 28), 0);
});

test('rovingNext: ← → clamp at the ends, Home / End, other keys are no move', () => {
  assert.equal(rovingNext('ArrowRight', 0, 5), 1);
  assert.equal(rovingNext('ArrowRight', 4, 5), 4);
  assert.equal(rovingNext('ArrowLeft', 0, 5), 0);
  assert.equal(rovingNext('ArrowLeft', 3, 5), 2);
  assert.equal(rovingNext('Home', 3, 5), 0);
  assert.equal(rovingNext('End', 1, 5), 4);
  assert.equal(rovingNext('Enter', 1, 5), null);
  assert.equal(rovingNext('ArrowUp', 1, 5), null);
  assert.equal(rovingNext('ArrowRight', 0, 0), null);
  assert.equal(rovingNext('ArrowRight', 9, 5), 4);     // a stale index is clamped first
});

test('nearestIndex: ↑ / ↓ keep the column', () => {
  assert.equal(nearestIndex([28, 198, 368, 538], 360), 2);
  assert.equal(nearestIndex([28, 198], 1000), 1);
  assert.equal(nearestIndex([], 10), -1);
});

test('defaultCoverUrl: small tier, no placeholder, art epoch', () => {
  assert.equal(defaultCoverUrl({ coverId: 'a b' }), '/api/art/a%20b/sm.jpg?fallback=none');
  assert.equal(defaultCoverUrl({ coverId: 7 }, 123), '/api/art/7/sm.jpg?fallback=none&_t=123');
  assert.equal(defaultCoverUrl({ coverId: null }), null);
  assert.equal(defaultCoverUrl({}), null);
});

test('no press-and-drag scrolling: shelf.js has no pointer-drag scroll handler', () => {
  const js = src('js/shelf.js');
  // no handler that moves scrollLeft from a pointer / mouse / touch move
  assert.doesNotMatch(js, /addEventListener\(\s*'(pointermove|mousemove|touchmove|pointerdown|mousedown|touchstart)'[^)]*\)\s*;?[^\n]*scrollLeft/);
  assert.doesNotMatch(js, /'(pointermove|mousemove|touchmove)'/);
  assert.doesNotMatch(js, /scrollLeft\s*[-+]?=/);
});

test('shelf.css: arrows only for a fine hovering pointer; hidden means hidden', () => {
  const css = src('css/shelf.css');
  assert.match(css, /\.sb-arrow\s*\{\s*display:\s*none;\s*\}/);
  const mq = css.indexOf('@media (hover: hover) and (pointer: fine)');
  assert.ok(mq > 0 && css.indexOf('display: grid', mq) > mq);
  assert.match(css, /\.sb-row\[hidden\][^{]*\.sb-arrow\[hidden\][^{]*#home-view\[hidden\][^{]*#lib-home\[hidden\][^{]*\{\s*display:\s*none\s*!important/);
  assert.match(css, /overscroll-behavior-x:\s*contain/);
  assert.match(css, /scroll-snap-type:\s*x proximity/);
  assert.match(css, /\[data-snap="mandatory"\]\s*\{\s*scroll-snap-type:\s*x mandatory/);
  assert.match(css, /@media \(hover: none\)\s*\{\s*\.sb-card-play\s*\{\s*opacity:\s*1/);
});

test('a card\'s other controls: F2 opens them to the Tab order (APG grid, "navigating inside a cell"), Esc / F2 / leaving closes', () => {
  const src = readFileSync(resolve(here, '../../soniqboom/frontend/js/shelf.js'), 'utf8');
  const fn = (name) => { const i = src.indexOf(`function ${name}(`); assert.ok(i > 0, name); return src.slice(i, src.indexOf('\n  }\n', i)); };
  // one tab stop: the roving card's main control; the others only while inside
  const rov = fn('setRoving');
  assert.match(rov, /if \(inside !== cards\[i\]\) inside = null;/);   // (the card element: a re-read that rebuilds or moves it ends inside)
  assert.match(rov, /m\.tabIndex = j === i \? 0 : -1;/);
  assert.match(rov, /for \(const b of others\) b\.tabIndex = c === inside \? 0 : -1;/);
  assert.match(rov, /m\.setAttribute\('aria-keyshortcuts', 'F2'\)/);
  assert.match(fn('enterCard'), /inside = c;\n\s+setRoving\(i\);\n\s+others\[0\]\.focus/);
  assert.match(fn('leaveCard'), /inside = null;\n\s+setRoving\(focusIdx\);/);
  // the keys
  assert.match(src, /if \(k === 'F2' && !e\.shiftKey\) \{ if \(inside === card\) leaveCard\(true\); else if \(!enterCard\(i\)\) handled = false; \}/);
  assert.match(src, /else if \(k === 'Escape' && inside === card\) leaveCard\(true\);/);
  // Enter / Space on another control press that control (Space never plays the card from the Queue key)
  assert.match(src, /else if \(other && \(k === 'Enter' \|\| k === ' ' \|\| k === 'Spacebar'\) && !e\.shiftKey\) \{ if \(!e\.repeat\) other\.click\(\); \}/);
  // focus leaving the card ends it
  assert.match(src, /shelf\.addEventListener\('focusout', \(e\) => \{\n\s+if \(!inside\) return;\n\s+if \(!e\.relatedTarget && typeof document\.hasFocus === 'function' && !document\.hasFocus\(\)\) return;[\s\S]{0,120}leaveCard\(false\);/);   // (a window blur is no leaving)
});

test('a live Style / theme switch lays every live shelf out again (the arrows\' height follows the cards)', () => {
  const s = readFileSync(resolve(here, '../../soniqboom/frontend/js/shelf.js'), 'utf8');
  assert.match(s, /document\.addEventListener\('sb:ui-style', _relayoutAll\);/);
  assert.match(s, /attributeFilter: \['data-ui-style', 'data-theme'\]/);
  assert.match(s, /for \(const c of _live\) \{ try \{ c\.layout\(\); \}/);
  assert.match(s, /_live\.add\(ctl\);\n\s+_watchRestyle\(\);/);
  assert.match(s, /_live\.delete\(ctl\);/);
  // the event name is ui_style.js's
  assert.match(readFileSync(resolve(here, '../../soniqboom/frontend/js/ui_style.js'), 'utf8'), /new CustomEvent\('sb:ui-style'/);
});
