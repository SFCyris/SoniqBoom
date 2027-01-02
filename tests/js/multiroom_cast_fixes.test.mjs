// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later

// Three multi-room / Cast fixes (UX5 D18–D20):
//  - D18: the follower view's cover box is the containing block of its
//    absolutely placed placeholder and image (else the cover fills the view);
//  - D19: a smart playlist in the multi-room Playlists tab shows the count its
//    read resolves, not the list's stored-entry count (0);
//  - D20: the Cast keys hide while ui-config says this run serves no Cast, on
//    the desktop player bar and on the phone; the label keeps "(Beta)".
// Run: node --test tests/js/multiroom_cast_fixes.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import * as nodeModule from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const HERE = dirname(fileURLToPath(import.meta.url));
const FE = resolve(HERE, '../../soniqboom/frontend');
const read = (p) => readFileSync(resolve(FE, p), 'utf8');
const HOOKS = typeof nodeModule.registerHooks === 'function';
const skip = HOOKS ? false : 'needs node:module registerHooks (Node 22.15 or later)';

const STUBS = {
  '../player.js': 'export const Player = { on() {}, audio: {} };',
  './sync.js': 'export const Sync = {};',
};
if (HOOKS) nodeModule.registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL && context.parentURL.includes('/multiroom/master.js') && specifier in STUBS) {
      return { url: 'data:text/javascript,' + encodeURIComponent(STUBS[specifier]), shortCircuit: true };
    }
    return next(specifier, context);
  },
});
globalThis.localStorage ??= { getItem: () => null, setItem() {}, removeItem() {} };
const MR = HOOKS ? await import('../../soniqboom/frontend/js/multiroom/master.js') : null;
const C = await import('../../soniqboom/frontend/js/cast_entry.js');

/** The declarations of the first rule whose selector list is exactly ``sel``. */
function ruleBody(css, sel) {
  const re = new RegExp(`(^|\\})\\s*${sel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{([^}]*)\\}`, 'm');
  const m = re.exec(css.replace(/\/\*[\s\S]*?\*\//g, ''));
  return m ? m[2] : null;
}

// ── D18 ──────────────────────────────────────────────────────────────────────
test('D18: the follower cover box positions its placeholder and image, as the master one does', () => {
  const css = read('css/multiroom.css');
  for (const sel of ['.mr-slave-art', '.mr-now-art']) {
    const body = ruleBody(css, sel);
    assert.ok(body, `${sel} rule`);
    assert.match(body, /(^|;|\s)position:\s*relative\s*;/, `${sel} is the containing block`);
  }
  // (what it contains: the absolutely placed placeholder and cover)
  assert.match(css, /\.mr-slave-art \.mr-art-img \{[^}]*position:\s*absolute/);
});

// ── D19 ──────────────────────────────────────────────────────────────────────
function fakeFetch(answers, log) {
  return async (url) => {
    log.push(url);
    const id = decodeURIComponent(url.split('/').pop());
    const a = answers[id];
    if (a instanceof Error) throw a;
    if (a == null) return { ok: false, status: 404, json: async () => ({}) };
    await new Promise((r) => setTimeout(r, 5));
    return { ok: true, json: async () => a };
  };
}

test('D19: a smart playlist reads "Smart playlist" until its read resolves its count; an ordinary one its entries', { skip }, async () => {
  const counts = new Map(), pending = new Map(), log = [];
  const rows = [
    { id: 'p1', name: 'Mine', track_count: 4, smart: false },
    { id: 's1', name: 'All SID', track_count: 0, smart: true, query: 'format:SID' },
    { id: 's/2', name: 'Recent', track_count: 0, smart: true, query: 'added:<7d' },
    { id: 's3', name: 'Broken', track_count: 0, smart: true, query: 'x' },
  ];
  assert.equal(MR.playlistSubText(rows[0], counts), '4 track(s)');
  assert.equal(MR.playlistSubText(rows[1], counts), 'Smart playlist', 'never "0 track(s)"');
  const f = fakeFetch({ s1: { smart: true, tracks: [{}, {}, {}] }, 's/2': { smart: true, tracks: [] }, s3: new Error('net') }, log);
  // two lists asking at once (a filter typed while the first resolves): one read each
  await Promise.all([MR.resolveSmartCounts(rows, counts, f, pending),
                     MR.resolveSmartCounts(rows, counts, f, pending)]);
  assert.deepEqual(log.sort(), ['/api/playlists/s%2F2', '/api/playlists/s1', '/api/playlists/s3'],
    'only the smart ones, each once, the id encoded');
  assert.equal(MR.playlistSubText(rows[1], counts), '3 track(s) · smart');
  assert.equal(MR.playlistSubText(rows[2], counts), '0 track(s) · smart', 'a search that finds nothing: 0, read');
  assert.equal(MR.playlistSubText(rows[3], counts), 'Smart playlist', 'a failed read: no count');
  assert.equal(pending.size, 0);
  // warm: known ones are not read again; a new one is
  log.length = 0;
  const more = [...rows, { id: 's4', smart: true }];
  await MR.resolveSmartCounts(more, counts, fakeFetch({ s4: { tracks: [{}] } }, log), pending);
  assert.deepEqual(log, ['/api/playlists/s3', '/api/playlists/s4']);
  assert.equal(MR.playlistSubText(more[4], counts), '1 track(s) · smart');
  // a search past the read's cap (500 tracks): "500+"
  counts.set('big', 500);
  assert.equal(MR.playlistSubText({ id: 'big', smart: true }, counts), '500+ track(s) · smart');
  counts.set('big', 499);
  assert.equal(MR.playlistSubText({ id: 'big', smart: true }, counts), '499 track(s) · smart');
});

test('D19: at most three smart-playlist reads at a time', { skip }, async () => {
  const counts = new Map(), pending = new Map();
  let now = 0, peak = 0;
  const f = async () => {
    now++; peak = Math.max(peak, now);
    await new Promise((r) => setTimeout(r, 5));
    now--;
    return { ok: true, json: async () => ({ tracks: [] }) };
  };
  const rows = Array.from({ length: 10 }, (_, i) => ({ id: `q${i}`, smart: true }));
  await MR.resolveSmartCounts(rows, counts, f, pending);
  assert.equal(counts.size, 10);
  assert.equal(peak, 3);
});

test('D19: the Playlists tab renders through the helpers (not the list\'s track_count for a smart one)', () => {
  const src = read('js/multiroom/master.js');
  assert.doesNotMatch(src, /\$\{p\.track_count \|\| 0\} track\(s\)/);
  assert.match(src, /playlistSubText\(p\)/);
  assert.match(src, /resolveSmartCounts\(\[p\]\)/, 'each row painted as its own read resolves');
  // (the counts are kept a minute, not dropped on every Back from a playlist)
  assert.match(src, /Date\.now\(\) - _smartCountsAt > SMART_COUNTS_KEEP_MS/);
});

// ── D20 ──────────────────────────────────────────────────────────────────────
function fakeDoc(withBtn = true) {
  const attrs = new Set();
  const btn = { hidden: false };
  return {
    btn, attrs,
    documentElement: { toggleAttribute: (k, on) => { if (on) attrs.add(k); else attrs.delete(k); return on; } },
    getElementById: (id) => (id === 'btn-cast' && withBtn ? btn : null),
  };
}

test('D20: Cast keys show unless ui-config says cast is off', () => {
  assert.equal(C.castOn({ cast: true }), true);
  assert.equal(C.castOn({ cast: false }), false);
  assert.equal(C.castOn({}), true, 'no key: as the page has it');
  assert.equal(C.castOn(null), true, 'no answer: as the page has it');
  const d = fakeDoc();
  assert.equal(C.paintCastEntries(C.castOn({ cast: false }), d), false);
  assert.equal(d.btn.hidden, true);
  assert.ok(d.attrs.has('data-sb-cast-off'));
  C.paintCastEntries(true, d);
  assert.equal(d.btn.hidden, false);
  assert.ok(!d.attrs.has('data-sb-cast-off'));
  assert.equal(C.paintCastEntries(false, fakeDoc(false)), false, 'a page without the key');
});

test('D20: the desktop and the phone paint the Cast keys from ui-config; the phone CSS hides both its keys', () => {
  const app = read('js/app.js');
  assert.match(app, /from '\.\/cast_entry\.js'/);
  // (in the boot's ui-config block)
  assert.match(app, /const cfg = await window\.__sbConfigP;[\s\S]{0,600}paintCastEntries\(castOn\(cfg\)\)/);
  const mob = read('js/mobile/app.js');
  assert.match(mob, /from '\.\.\/cast_entry\.js'/);
  assert.match(mob, /window\.__sbConfigP\.catch\(\(\) => null\)\.then\(\(cfg\) => paintCastEntries\(castOn\(cfg\)\)\);/);   // the page's one [m-config] answer
  const css = read('css/mobile.css').replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(css, /:root\[data-sb-cast-off\] :is\(#btn-cast, #m-np-cast\) \{ display: none !important; \}/);
  assert.match(css, /:root\[data-sb-cast-off\] \.m-miniplayer \{ grid-template-columns: 48px minmax\(0, 1fr\) 48px 44px; \}/);
  // the desktop key hides by ``hidden`` (app.css's [hidden] rule; the ⋯ fold
  // menu leaves out the item of a hidden key)
  assert.match(read('css/app.css'), /\[hidden\], \.hidden \{ display: none !important; \}/);
  assert.match(app, /item\.hidden = !key \|\| key\.hidden/);
});

test('D20: the Cast label keeps "(Beta)" everywhere it shows', () => {
  const picker = read('js/cast_picker.js');
  const titles = [...picker.matchAll(/_btn\.title = (?:'([^']*)'|`([^`]*)`)/g)].map((m) => m[1] ?? m[2]);
  assert.equal(titles.length, 2, 'the idle and the casting title');
  for (const t of titles) assert.match(t, /\(Beta\)/, t);
  for (const f of ['index.html', 'mobile.html', 'js/mobile/views/nowplaying.js']) {
    const src = read(f);
    for (const m of src.matchAll(/Cast to device[^"<]*/g)) assert.match(m[0], /^Cast to device \(Beta\)/, `${f}: ${m[0]}`);
  }
});
