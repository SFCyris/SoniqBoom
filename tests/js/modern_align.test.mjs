// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// Modern's alignment pass: the type scale (nothing under 11 px in Modern, Retro
// keeps its sizes — the --fs-* tokens), the Type column's short badges
// (format_short.js), the light theme's pale cover wash in the player bar, the
// Voices tip on Modern's glass, the sidebar's edge fades (sidebar_fade.js), the
// oscilloscope kept to the empty part of the pane (viz/free_room.js) and the
// Pulse meter's 11 px labels.  Run: node --test tests/js/modern_align.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '../..');
const FE = resolve(ROOT, 'soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const APP_CSS = read('css/app.css');

// ── type scale ──────────────────────────────────────────────────────────────
const block = (css, sel) => {
  const i = css.indexOf(`${sel} {`);
  assert.ok(i >= 0, `${sel} block`);
  return css.slice(i, css.indexOf('\n}', i));
};
const tokens = (txt) => Object.fromEntries([...txt.matchAll(/(--fs-[\d-]+):\s*([\d.]+)px/g)].map((m) => [m[1], +m[2]]));

test('type scale: every --fs-N maps onto Modern\'s scale (≥ 11 px) and back to N px in Retro', () => {
  const modern = tokens(block(APP_CSS, ':root'));
  const retro = tokens(block(APP_CSS, ':root[data-ui-style="retro"]'));
  const SCALE = [11, 12, 13, 14, 16, 20, 24];
  assert.ok(Object.keys(modern).length >= 10);
  assert.deepEqual(Object.keys(retro).sort(), Object.keys(modern).sort());
  for (const [k, v] of Object.entries(modern)) {
    assert.ok(SCALE.includes(v), `${k}: ${v}px is on the scale`);
    assert.equal(retro[k], +k.slice(5).replace('-', '.'), `${k} in Retro is its own size`);
  }
  // every token a stylesheet (or a module's inline style) names is defined
  const used = new Set();
  const files = readdirSync(resolve(FE, 'css')).filter((f) => f.endsWith('.css') && !/^mobile/.test(f)).map((f) => read(`css/${f}`));
  files.push(read('js/app.js'), read('js/viz/signalchain.js'));
  for (const t of files) for (const m of t.matchAll(/var\((--fs-[\d-]+)/g)) used.add(m[1]);
  assert.ok(used.size >= 10);
  // the rem tokens (a 14 px root: 9.6 / 11.4 / 12.3 px) on the scale in Modern, as they were in Retro
  assert.match(block(APP_CSS, ':root'), /--text-xs: 11px;\s+--text-sm: 11px;\s+--text-base: 12px;\s+--fs-floor: 11px;/);
  assert.match(block(APP_CSS, ':root[data-ui-style="retro"]'), /--text-xs: 0\.6875rem;\s+--text-sm: 0\.8125rem;\s+--text-base: 0\.875rem;\s+--fs-floor: 0px;/);
  assert.equal((read('js/trackinfo.js').match(/font-size:0\.85em/g) || []).length, 0);
  for (const u of used) assert.ok(u in modern, `${u} defined`);
});

// a selector list's selectors (commas inside :is() / :not() don't split)
function splitTop(sel) {
  const out = []; let depth = 0, cur = '';
  for (const ch of sel) {
    if (ch === '(' || ch === '[') depth++;
    else if (ch === ')' || ch === ']') depth--;
    if (ch === ',' && depth === 0) { out.push(cur); cur = ''; } else cur += ch;
  }
  out.push(cur);
  return out.map((x) => x.trim()).filter(Boolean);
}
test('type scale: no shared rule names a text size under 11 px any more (icons aside)', () => {
  const ICON = /sec-fold::after|tree-chevron|th\[data-sort\]::after|queue-playing-icon|sq-icon|track-health-icon|track-offline-icon|galaxy-sort-caret|fmt-badge::after|dup-group-first td:first-child::before|vu-col-pan/;
  const RETRO = /\[data-(?:ui|eq|pl)-style="retro"\]/;
  for (const f of ['app.css', 'stations-styles.css', 'playlist-styles.css', 'player-styles.css', 'queue-styles.css',
    'trackinfo-styles.css', 'sidview.css', 'lyrics-styles.css', 'visualizer-styles.css', 'frame-styles.css', 'settings-styles.css']) {
    const css = read(`css/${f}`).replace(/\/\*[\s\S]*?\*\//g, '');
    for (const m of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      const sel = m[1].trim(), body = m[2];
      if (splitTop(sel).every((s) => RETRO.test(s) && !/:not\(\[data-ui-style="retro"\]\)/.test(s))) continue;
      if (ICON.test(sel)) continue;
      for (const d of body.matchAll(/(?:^|[;\s])font(?:-size)?\s*:\s*([^;]+)/g)) {
        const px = d[1].match(/(?<![\w.-])(\d+(?:\.\d+)?)px/);
        if (px && +px[1] < 11 && !/^\s*0/.test(d[1])) assert.fail(`${f}: ${sel.slice(-80)} { ${d[0].trim()} }`);
      }
    }
  }
});

// ── Type column badges ──────────────────────────────────────────────────────
test('format badges: a name too wide shows its short name, a fitting one stays whole', async () => {
  const { formatBadgeLabel, FORMAT_SHORT, FORMAT_SUFFIXES } = await import('../../soniqboom/frontend/js/format_short.js');
  assert.equal(formatBadgeLabel('Impulse Tracker'), 'IT');
  assert.equal(formatBadgeLabel('DSF (Dreamcast)'), 'DSF');
  assert.equal(formatBadgeLabel('Sound Tracker'), 'STC');
  assert.equal(formatBadgeLabel('Art And Magic'), 'AAM');
  assert.equal(formatBadgeLabel('Ogg Vorbis'), 'OGG');                // (10 letters, but wide)
  assert.equal(formatBadgeLabel('Art&Magic'), 'AAM');
  assert.equal(formatBadgeLabel('MPEG audio'), 'MPG');
  assert.equal(formatBadgeLabel('Oktalyzer'), 'OKT');
  assert.equal(formatBadgeLabel('SID'), 'SID');
  assert.equal(formatBadgeLabel(''), '');
  assert.equal(formatBadgeLabel(undefined), '');
  assert.equal(formatBadgeLabel('A Format Nobody Knows'), 'A Format Nobody Knows');
  assert.equal(formatBadgeLabel('constructor'), 'constructor');      // (no prototype keys)
  // a name with several suffixes / Amiga prefixes: the file's own
  assert.equal(formatBadgeLabel('Sound Tracker', '/m/zx/tune.st1'), 'ST1');
  assert.equal(formatBadgeLabel('Sound Tracker', '/m/zx/tune.stc'), 'STC');
  assert.equal(formatBadgeLabel('Sound Tracker', '/m/zx/tune.xyz'), 'STC');
  assert.equal(formatBadgeLabel('Future Composer', '/amiga/FC14.Some Song'), 'FC14');
  assert.equal(formatBadgeLabel('Future Composer', 'pack.lha::smod.tune'), 'SMOD');
  assert.equal(formatBadgeLabel('Impulse Tracker', '/x/a.it'), 'IT');
  for (const [name, short] of Object.entries(FORMAT_SHORT)) {
    assert.ok(name.length > 7, name);
    assert.match(short, /^[A-Z0-9]{1,6}$/, name);
  }
  for (const [name, own] of Object.entries(FORMAT_SUFFIXES)) {
    assert.ok(name in FORMAT_SHORT && own.includes(FORMAT_SHORT[name]), name);
  }
  const lib = read('js/library.js');
  assert.match(lib, /import \{ formatBadgeLabel \} from '\.\/format_short\.js';/);
  assert.match(lib, /formatBadgeLabel\(fmtFull, t\.path\)/);
  assert.match(lib, /short\.className = 'fmt-short';\s+short\.setAttribute\('aria-hidden', 'true'\);\s+short\.title = fmtFull;/);
  assert.match(APP_CSS, /\.fmt-badge \.fmt-short \{ display: none; \}/);
  assert.match(APP_CSS, /:root:not\(\[data-ui-style="retro"\]\) \.fmt-badge \.fmt-short \{ display: inline; user-select: none;/);
});

// ── light theme cover wash ──────────────────────────────────────────────────
test('light theme (Modern): the player bar\'s cover is a pale wash, not darkened', () => {
  assert.match(APP_CSS, /:root\[data-theme="light"\]:not\(\[data-ui-style="retro"\]\) #player-art-bg \{ filter: blur\(40px\) saturate\(140%\); \}/);
  assert.match(APP_CSS, /:root\[data-theme="light"\]:not\(\[data-ui-style="retro"\]\) #player-art-bg\.active \{ opacity: 0\.3; \}/);
  // the dark theme keeps its darkened cover
  assert.match(APP_CSS, /#player-art-bg \{[^}]*filter: blur\(40px\) saturate\(180%\) brightness\(0\.25\);/);
});

// ── the Voices tip ──────────────────────────────────────────────────────────
test('Voices tip: a tip toast (sb-toast-tip) on Modern\'s glass; Retro\'s toast rules untouched', () => {
  // (UX8 P10: the meter hint gave way to the bar's keys; the tip is now the
  // notice after the first tune with voices opened its view by itself)
  assert.match(read('js/app.js'), /Toast\.action\(openOnceText\(tab\), DONT_OPEN_LABEL, \(\) => \{[\s\S]{0,400}?\}, 9000, \{ className: 'sb-toast-tip' \}\)/);
  const utils = read('js/utils.js');
  assert.match(utils, /el\.className = 'sb-toast sb-toast-action' \+ \(extraCls \? ` \$\{extraCls\}` : ''\);/);
  const rule = block(APP_CSS, ':root:not([data-ui-style="retro"]) .sb-toast-host .sb-toast.sb-toast-tip');
  assert.match(rule, /background: var\(--glass-bg\) !important;/);
  assert.match(rule, /color: var\(--text0\) !important;/);
});

// ── sidebar fades ───────────────────────────────────────────────────────────
function fakeScroller({ sh, ch, st = 0 }) {
  const attrs = new Set();
  return { scrollHeight: sh, clientHeight: ch, scrollTop: st,
    hasAttribute: (a) => attrs.has(a),
    toggleAttribute: (a, on) => { if (on) attrs.add(a); else attrs.delete(a); return on; }, attrs };
}
test('sidebar fades: more below → fade-end, scrolled → fade-start, all shown → none', async () => {
  const { syncFade, FADE_SCROLLERS } = await import('../../soniqboom/frontend/js/sidebar_fade.js');
  assert.deepEqual(FADE_SCROLLERS, ['#section-library', '#section-smart', '#folder-tree-wrap', '#sidebar-playlist-list']);
  const a = fakeScroller({ sh: 300, ch: 230 });
  assert.deepEqual(syncFade(a), [false, true]);
  assert.deepEqual([...a.attrs], ['data-fade-end']);
  a.scrollTop = 30;
  assert.deepEqual(syncFade(a), [true, true]);
  a.scrollTop = 70;
  assert.deepEqual(syncFade(a), [true, false]);
  assert.deepEqual([...a.attrs], ['data-fade-start']);
  const b = fakeScroller({ sh: 200, ch: 200 });
  assert.deepEqual(syncFade(b), [false, false]);
  assert.equal(b.attrs.size, 0);
  assert.match(read('js/app.js'), /initSidebarFades\(document\);/);
  assert.match(APP_CSS, /:root:not\(\[data-ui-style="retro"\]\) #sidebar :is\(#section-library, #section-smart, #folder-tree-wrap, #sidebar-playlist-list\)\[data-fade-end\] \{/);
});

test('sidebar fades: a rebuilt list lets its old children go (no observer build-up)', async () => {
  const { initSidebarFades } = await import('../../soniqboom/frontend/js/sidebar_fade.js');
  const observed = new Set();
  let moCb = null;
  class RO { observe(n) { observed.add(n); } unobserve(n) { observed.delete(n); } disconnect() { observed.clear(); } }
  class MO { constructor(cb) { moCb = cb; } observe() {} disconnect() {} }
  const mk = (id) => ({ id, children: [], scrollHeight: 100, clientHeight: 100, scrollTop: 0, nodeType: 1,
    contains(n) { return n === this || this.children.includes(n); }, addEventListener() {}, removeEventListener() {},
    hasAttribute() { return false; }, toggleAttribute() {}, closest() { return this; } });
  const list = mk('sidebar-playlist-list');
  const kids = [1, 2, 3].map((i) => ({ nodeType: 1, i }));
  list.children.push(...kids);
  const win = { ResizeObserver: RO, MutationObserver: MO, requestAnimationFrame: () => 1, cancelAnimationFrame() {} };
  const doc = { defaultView: win, querySelector: (s) => (s === '#sidebar-playlist-list' ? list : null) };
  const stop = initSidebarFades(doc);
  assert.equal(observed.size, 4);
  const fresh = [4, 5].map((i) => ({ nodeType: 1, i }));
  moCb([{ target: list, removedNodes: kids, addedNodes: fresh }]);
  assert.equal(observed.size, 3);                       // the list + its 2 new rows
  for (const k of kids) assert.ok(!observed.has(k));
  stop();
});

// ── the oscilloscope's room ─────────────────────────────────────────────────
const box = (top, h, extra = {}) => ({ getBoundingClientRect: () => ({ top, bottom: top + h, width: 100, height: h }),
  children: [], scrollHeight: h, clientHeight: h, hidden: false, id: '', ...extra });
test('free room: the shown content\'s bottom — a short table in a pane-high wrapper, overlays skipped', async () => {
  const { contentBottom } = await import('../../soniqboom/frontend/js/viz/free_room.js');
  const canvas = box(100, 700);
  const header = box(100, 40);
  const table = box(140, 120);
  const empty = box(0, 0, { hidden: true });
  const wrap = box(140, 660, { children: [table, empty] });
  const art = box(100, 700, { id: 'now-playing-art' });
  const host = { children: [canvas, header, wrap, art] };
  assert.equal(contentBottom(host, canvas, ['now-playing-art']), 160);      // 140 + 120 − 100
  // a long list scrolls in its wrapper: the pane is full
  const long = box(140, 660, { children: [box(140, 5000)], scrollHeight: 5000 });
  assert.equal(contentBottom({ children: [canvas, header, long] }, canvas), 700);
  // nothing shown: no content below the top
  assert.equal(contentBottom({ children: [canvas] }, canvas), 0);
  const vis = read('js/visualizer.js');
  assert.match(vis, /if \(room < OSC_MIN_CSS \* _pxPerCss\) return;/);
  assert.match(vis, /\|\$\{_oscRoomKey\(drawn\)\}`;/);                // a reduced-motion still follows the room
  assert.match(vis, /_frozenKey = _freezeKeyNow\(true\); \/\/ a resize/);     // … keyed on the room it was drawn in
});

// ── Pulse labels ────────────────────────────────────────────────────────────
test('Pulse: labels at 11 px (the drawing: vu_pulse.test.mjs), the well has room for them', async () => {
  const { PULSE, pulseLayout } = await import('../../soniqboom/frontend/js/vu/pulse.js');
  assert.equal(PULSE.LABEL_PX, 11);
  assert.ok(pulseLayout(4, 248, 44).labelH > PULSE.LABEL_PX);
  // the wells: 52 px − 2 × 1 px border − 2 × 3 px padding = 44 px
  assert.match(APP_CSS, /height: 52px;\s+margin-top: 7px;\s+padding: 3px 6px;/);
});

// ── canvas / SVG labels ─────────────────────────────────────────────────────
test('canvas labels: Modern floors them at 11 px, Retro keeps its own; the signal chain draws 1:1 in Modern', async () => {
  globalThis.window ??= globalThis;
  const attrs = { 'data-ui-style': 'modern' };
  globalThis.document = { documentElement: { getAttribute: (k) => attrs[k] ?? null },
    addEventListener() {}, removeEventListener() {}, hidden: false, querySelector: () => null };
  globalThis.addEventListener ??= () => {};
  globalThis.matchMedia ??= () => ({ matches: false, addEventListener() {}, addListener() {} });
  const { textPx } = await import('../../soniqboom/frontend/js/viz/engine.js');
  assert.equal(textPx(9), 11); assert.equal(textPx(10.5), 11); assert.equal(textPx(12), 12);
  attrs['data-ui-style'] = 'retro';
  assert.equal(textPx(9), 9); assert.equal(textPx(10.5), 10.5);
  for (const f of ['galaxy', 'scanflow', 'ftplanes', 'cachecascade']) {
    const src = read(`js/viz/${f}.js`);
    assert.ok(!/\$\{(?:9|10|10\.5) \* dpr\}px/.test(src), `${f}: a bare small font`);
    assert.match(src, /textPx\(/);
  }
  const sc = read('js/viz/signalchain.js');
  assert.match(sc, /else if \(m\) tx\.setAttribute\('style', 'font-size:11px'\);/);
  assert.match(sc, /svg\.setAttribute\('viewBox', `0 0 \$\{vbW\} \$\{vbH\}`\);/);
});
