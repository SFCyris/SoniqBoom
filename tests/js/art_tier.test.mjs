// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// UX6 R12: the 64 px ``xs`` cover is asked only where the picture takes at most
// 64 device pixels (CSS size × devicePixelRatio): the 28 px list-row frame up
// to DPR 2.28, the 32 px search preview up to DPR 2.  Everything else keeps its
// size.  Plus source checks of which builders follow the tier.
// Run: node --test tests/js/art_tier.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import { artTier, XS_ART_PX } from '../../soniqboom/frontend/js/utils.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const JS = (f) => readFileSync(resolve(HERE, '../../soniqboom/frontend/js', f), 'utf8');

test('xs only while the picture takes at most 64 device pixels', () => {
  assert.equal(XS_ART_PX, 64);
  // a 28 px row
  assert.equal(artTier(28, 1), 'xs');
  assert.equal(artTier(28, 1.25), 'xs');
  assert.equal(artTier(28, 2), 'xs');
  assert.equal(artTier(28, 2.25), 'xs');
  assert.equal(artTier(28, 2.5), 'sm');
  assert.equal(artTier(28, 3), 'sm');
  // the 32 px search preview
  assert.equal(artTier(32, 2), 'xs');
  assert.equal(artTier(32, 2.01), 'sm');
  assert.equal(artTier(32, 3), 'sm');
  // the 36 px queue / playlist rows keep sm at DPR 2
  assert.equal(artTier(36, 2), 'sm');
});

test('the default ratio is the window\'s', () => {
  globalThis.window = { devicePixelRatio: 3 };
  try {
    assert.equal(artTier(28), 'sm');
    globalThis.window.devicePixelRatio = 2;
    assert.equal(artTier(28), 'xs');
  } finally {
    delete globalThis.window;
  }
});

test('the list row and the search preview ask the tier; their sizes match the CSS', () => {
  const lib = JS('library.js');
  assert.match(lib, /const ROW_ART_CSS_PX = 28;/);
  assert.match(lib, /const tier = artTier\(ROW_ART_CSS_PX\);\n\s*const wantedSrc = t\.id \? `\/api\/art\/\$\{t\.id\}\/\$\{tier\}\.jpg\?fallback=none`/);
  // (a tier change — zoom, another screen — asks again)
  assert.match(lib, /\|\| coverImg\.dataset\.tier !== tier\)/);
  // the hover warm-up asks the player bar's cover by the bar's own URL (app.js), not the row's
  const warm = /im\.src = (staticArtUrl\(t\.cover_art\) \|\| `\/api\/art\/\$\{t\.id\}\/sm\.jpg\?fallback=none`);/;
  assert.match(lib, warm);
  const bar = JS('app.js');
  assert.ok(bar.includes(`const artSrc = withT(${lib.match(warm)[1].replace(/\bt\./g, 'track.')});`), 'the bar asks the same URL');
  assert.match(lib, /^import \{[^}]*\bstaticArtUrl\b[^}]*\} from '\.\/utils\.js';/m);
  const css = readFileSync(resolve(HERE, '../../soniqboom/frontend/css/app.css'), 'utf8');
  const frame = css.match(/\.col-cover \.col-cover-frame \{[^}]*\}/)[0];
  assert.match(frame, /width: 28px;/);
  assert.match(frame, /height: 28px;/);
  const sp = css.match(/\n\.sp-art \{[^}]*\}/)[0];
  assert.match(sp, /width: 32px;/);
  const search = JS('search.js');
  assert.match(search, /const PREVIEW_ART_CSS_PX = 32;/);
  assert.equal((search.match(/artTier\(PREVIEW_ART_CSS_PX\)/g) || []).length, 2);
  assert.match(search, /staticArtUrl\(t\.cover_art, tier\) \|\| \(t\.id \? `\/api\/art\/\$\{t\.id\}\/\$\{tier\}\.jpg/);
  assert.doesNotMatch(search, /\/sm\.jpg/);
});

test('the bigger pictures keep their size', () => {
  // queue / playlist rows (36 px), playlist mosaic, album cards, phone lists
  for (const [f, re] of [['queue.js', /\/sm\.jpg\?fallback=none\$\{ep\}/], ['playlist.js', /\/sm\.jpg\?fallback=none\$\{ep\}/],
                         ['playlist/hero.js', /\/sm\.jpg/], ['mobile/views/library.js', /\/sm\.jpg/],
                         ['mobile/views/_common.js', /\/sm\.jpg/], ['mobile/views/search.js', /\/sm\.jpg/]]) {
    assert.match(JS(f), re, f);
    assert.doesNotMatch(JS(f), /artTier|xs\.jpg/, f);
  }
  assert.match(JS('library.js'), /img\.src = `\/api\/art\/\$\{encodeURIComponent\(trackId\)\}\/sm\.jpg\?fallback=none\$\{_e\}`/);
});

test('a pixel-ratio change re-asks the covers on screen in the size that fits now', () => {
  const lib = JS('library.js');
  const m = lib.match(/\/\/ \[art-tier:begin\][^\n]*\n([\s\S]*?)\/\/ \[art-tier:end\]/);
  assert.ok(m, 'art-tier region');
  const mk = (tier, src) => ({ dataset: { tier }, _src: src, src: undefined,
                               getAttribute(k) { return k === 'src' ? this._src : null; } });
  const shown = mk('xs', '/api/art/a/xs.jpg?fallback=none&_t=5');
  const waiting = mk('xs', null);                         // (no src yet: keeps its URL)
  const same = mk('sm', '/api/art/c/sm.jpg?fallback=none');
  const listeners = [];
  const mqs = [];
  const win = { devicePixelRatio: 2 };
  const api = new Function('artTier', 'ROW_ART_CSS_PX', 'document', 'matchMedia', 'window', `
    ${m[1]}
    return { _retierRowArt, _watchPixelRatio };`)(
    (px) => (px * win.devicePixelRatio <= 64 ? 'xs' : 'sm'), 28,
    { querySelectorAll: () => [shown, waiting, same] },
    (q) => { const mq = { q, live: 0, addEventListener(_e, f) { this.live++; listeners.push(f); },
                          removeEventListener() { this.live--; } }; mqs.push(mq); return mq; },
    win);
  api._watchPixelRatio();
  assert.equal(mqs[0].q, '(resolution: 2dppx)');
  win.devicePixelRatio = 3;
  listeners[0]();
  assert.equal(shown.src, '/api/art/a/sm.jpg?fallback=none&_t=5');
  assert.equal(shown.dataset.tier, 'sm');
  assert.equal(waiting.src, undefined);
  assert.equal(waiting.dataset.tier, 'xs');
  assert.equal(same.src, undefined);
  assert.equal(mqs[1].q, '(resolution: 3dppx)');           // (watches the new ratio)
  assert.deepEqual(mqs.map((q) => q.live), [0, 1]);        // (one listener at a time)
});
