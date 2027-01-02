// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Covers and ratings wait for a scroll to settle (library.js region
// ``[scroll-settle:begin]``, run as is against stubs): during a burst of
// scroll events nothing is asked; SCROLL_SETTLE_MS after the last one the
// rows / album-grid cards ON SCREEN ask their covers (rows of the buffer
// above / below wait for a later settle) and the ratings are fetched once.
// Plus source checks that a row fill and a grid card defer to the settle,
// that a recycled card drops its running image, and that the scroll
// listeners mark the lists unsettled.
// Run: node --test tests/js/scroll_settle_art.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(resolve(HERE, '../../soniqboom/frontend/js/library.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

// A viewport 0..400 px with a 30 px sticky header; rows 38 px tall.
function harness() {
  const timers = [];
  const env = { ratings: 0, started: [] };
  const rect = (top, h) => ({ top, bottom: top + h, height: h });
  const mkRow = (i, top) => {
    const img = { __artStart: null };
    const row = { i, top, cells: [null, { firstElementChild: { lastElementChild: img } }],
                  getBoundingClientRect: () => rect(row.top, 38) };
    return { row, img };
  };
  const rows = [];
  // rows -380 .. 760: a buffer above and below the viewport
  for (let k = -10; k < 20; k++) rows.push(mkRow(k + 10, k * 38));
  const cards = [];
  const mkCard = (top) => ({ __artStart: null, getBoundingClientRect: () => rect(top, 200) });
  for (const top of [-450, 10, 220, 430, 900]) cards.push(mkCard(top));
  const listWrap = { getBoundingClientRect: () => rect(0, 400) };
  const grid = { hidden: false, getBoundingClientRect: () => rect(0, 400),
                 querySelectorAll: () => cards };
  const api = new Function('env', 'setTimeout', 'clearTimeout', '_trackVL', '_listWrap', '_albumGridEl', `
    const _theadH = 30;
    function _fetchVisibleRatings() { env.ratings++; }
    ${region('scroll-settle')}
    return { _noteListScroll, _flushVisibleArt, _flushGridArt, settled: () => _scrollSettled, SCROLL_SETTLE_MS };
  `)(env,
    (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; },
    (id) => { if (id) timers[id - 1].live = false; },
    { rows: () => rows.map((r) => r.row) }, listWrap, grid);
  const fire = () => { for (const t of timers) if (t.live) { t.live = false; t.fn(); } };
  return { api, env, rows, cards, timers, fire };
}

test('nothing is asked during a scroll burst; the rows on screen ask once it settles', () => {
  const h = harness();
  for (let n = 0; n < 30; n++) h.api._noteListScroll();      // a fling
  assert.equal(h.api.settled(), false);
  // rows filled meanwhile only remember what to ask
  for (const { row, img } of h.rows) img.__artStart = () => h.env.started.push(row.i);
  h.api._flushVisibleArt();                                 // (a render during the scroll)
  assert.deepEqual(h.env.started, []);
  assert.equal(h.env.ratings, 0);
  assert.equal(h.timers.filter((t) => t.live).length, 1);   // one pending settle timer
  assert.equal(h.timers.find((t) => t.live).ms, h.api.SCROLL_SETTLE_MS);
  assert.equal(h.api.SCROLL_SETTLE_MS, 100);
  h.fire();
  assert.equal(h.api.settled(), true);
  assert.equal(h.env.ratings, 1);
  // only rows that intersect 30..400 (below the sticky header): tops -8 .. 380
  const expect = h.rows.filter(({ row }) => row.top + 38 > 30 && row.top < 400).map(({ row }) => row.i);
  assert.deepEqual(h.env.started, expect);
  assert.ok(expect.length >= 10 && expect.length <= 12, `visible rows ${expect.length}`);
  // buffer rows keep their pending start for a later settle
  const pending = h.rows.filter(({ img }) => img.__artStart).length;
  assert.equal(pending, h.rows.length - expect.length);
  h.api._flushVisibleArt();                                 // a second flush asks nothing twice
  assert.equal(h.env.started.length, expect.length);
});

test('album-grid cards: only the cards on screen ask when the grid settles', () => {
  const h = harness();
  h.api._noteListScroll();
  const asked = [];
  h.cards.forEach((c, k) => { c.__artStart = () => asked.push(k); });
  h.api._flushGridArt();
  assert.deepEqual(asked, []);
  h.fire();
  assert.deepEqual(asked, [1, 2]);                          // tops 10 and 220 (430 / 900 / -450 are off screen)
  assert.ok(h.cards[0].__artStart && h.cards[3].__artStart && h.cards[4].__artStart);
});

test('a row fill and a grid card defer to the settle; recycled cards drop their image', () => {
  assert.match(SRC, /if \(_scrollSettled\) start\(\); else coverImg\.__artStart = start;/);
  assert.match(SRC, /if \(_scrollSettled\) start\(\); else card\.__artStart = start;/);
  assert.match(SRC, /function _cancelCardArt\(card\) \{[\s\S]*?prev\.onload = null; prev\.src = '';/);
  assert.match(SRC, /const tok = card\.__artTok = \(card\.__artTok \|\| 0\) \+ 1;\n  _cancelCardArt\(card\);/);
  // both scrollers mark the lists unsettled
  assert.match(SRC, /addEventListener\('scroll', \(\) => \{\n  _noteListScroll\(\);/);
  assert.match(SRC, /_albumGridEl\.addEventListener\('scroll', _noteListScroll/);
  // ratings wait too
  assert.match(SRC, /async function _fetchVisibleRatings\(\) \{\n  if \(!_scrollSettled\) return;/);
});
