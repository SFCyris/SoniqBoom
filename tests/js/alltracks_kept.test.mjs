// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The All Tracks list kept across visits (library.js), run outside a browser:
//   * ``[alltracks-kept:begin]`` — the kept list is put back only when it was
//     read at the same library generation (``X-SB-Lib-Gen``), availability
//     state, sort, total and account, and every chunk it holds was served at
//     that generation, read with an availability state answered before the
//     rows were, and nothing dropped while it was read; a live write while it
//     is off screen lands on its rows;
//   * ``[alltracks-kept-events:begin]`` — another account signing in, a
//     playback-problem mark and a library change off All Tracks drop it.
// The wiring in showAll / the store / patchTrack / refreshAvailability is
// checked on the source.
// Run: node --test tests/js/alltracks_kept.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const SRC = readFileSync(resolve(dirname(fileURLToPath(import.meta.url)),
  '../../soniqboom/frontend/js/library.js'), 'utf8');
const region = (name) => {
  const m = SRC.match(new RegExp(`// \\[${name}:begin\\][^\\n]*\\n([\\s\\S]*?)// \\[${name}:end\\]`));
  if (!m) throw new Error(`${name} region not found`);
  return m[1];
};

function core(env = {}) {
  const listeners = {};
  const document = { addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); } };
  const fire = (t) => (listeners[t] || []).forEach((fn) => fn({ type: t }));
  const window = { __sbAuth: env.auth || null };
  const fetch = env.fetch || (() => Promise.reject(new Error('no fetch')));
  const make = new Function('env', 'document', 'window', 'fetch', `
    let currentTracks = env.current || [];
    let _viewIsAllTracks = !!env.onAllTracks;
    let _ratingsCache = { a: 5 };
    const _fetchVisibleRatings = () => { env.ratingsAsked = (env.ratingsAsked || 0) + 1; };
    ${region('alltracks-kept')}
    ${region('alltracks-kept-events')}
    return {
      _noteChunkGen, _keepAllTracks, _keptAllTracksFor, _dropKeptAllTracks, _liveWriteToRows,
      _availKey, _accountKey,
      kept: () => _allKept,
      ratings: () => _ratingsCache,
      show(list, onAll = true) { currentTracks = list; _viewIsAllTracks = onAll; },
    };
  `);
  return { api: make(env, document, window, fetch), fire, env };
}

// A stand-in for a windowed store (the real one is a Proxy over this shape).
const store = () => ({ _isWindowedStore: true, _chunks: new Map() });
const KEY = { gen: 'g1', avail: 'mark|t1|mark|0|', total: 6000, sortBy: 'title', sortOrder: 'asc', user: 'u1' };

test('the kept store is put back for the same generation, availability, sort, total and account', () => {
  const { api } = core();
  const s = store();
  api._noteChunkGen(s, 'g1');
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  assert.equal(api._keptAllTracksFor({ ...KEY })?.list, s);
});

test('any other generation, availability, total, sort, order or account reads anew', () => {
  const { api } = core();
  const s = store();
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  for (const change of [{ gen: 'g2' }, { avail: 'mark|t2|mark|0|' }, { total: 5999 }, { sortBy: 'artist' },
                        { sortOrder: 'desc' }, { sortBy: null, sortOrder: null }, { user: 'u2' }]) {
    assert.equal(api._keptAllTracksFor({ ...KEY, ...change }), null, JSON.stringify(change));
  }
  assert.equal(api._keptAllTracksFor({ ...KEY })?.list, s);   // (still kept for its own key)
});

test('a chunk served at another generation makes the store a mix: read anew', () => {
  const { api } = core();
  const s = store();
  api._noteChunkGen(s, 'g1');
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  api._noteChunkGen(s, 'g2');                       // (a chunk loaded after a change)
  assert.equal(api._keptAllTracksFor({ ...KEY }), null);
  assert.equal(api._keptAllTracksFor({ ...KEY, gen: 'g2' }), null);
  // …and one without the header is no proof either.
  const t = store();
  api._noteChunkGen(t, null);
  api._keepAllTracks({ list: t, shown: t, ...KEY }, 0);
  assert.equal(api._keptAllTracksFor({ ...KEY }), null);
});

test('nothing is kept or reused without a known generation and availability state', () => {
  const { api } = core();
  api._keepAllTracks({ list: store(), ...KEY, gen: null }, 0);
  assert.equal(api.kept(), null);
  api._keepAllTracks({ list: store(), ...KEY, avail: null }, 0);
  assert.equal(api.kept(), null);
  const s = store();
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  assert.equal(api._keptAllTracksFor({ ...KEY, gen: null }), null);
  assert.equal(api._keptAllTracksFor({ ...KEY, avail: null }), null);
});

test('a list read while the kept list was dropped is not kept', () => {
  const { api, fire } = core();
  const s = store(), t = store();
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  assert.ok(api.kept());
  const drops = 0;                                  // (_allDrops when the next read began)
  fire('soniqboom:marks-changed');                  // (lands while that read is in flight)
  api._keepAllTracks({ list: t, shown: t, ...KEY }, drops);
  assert.equal(api.kept(), null);
  api._keepAllTracks({ list: t, shown: t, ...KEY }, 1);   // (a read that began after it)
  assert.equal(api.kept()?.list, t);
  api._keepAllTracks(null);                         // (not keepable: no drop counted)
  api._keepAllTracks({ list: t, shown: t, ...KEY }, 1);
  assert.equal(api.kept()?.list, t);
});

test('an array (a library of up to 5,000 tracks) is kept and put back like a store', () => {
  const { api } = core();
  const rows = [{ id: 'a' }, { id: 'b' }];
  const key = { ...KEY, total: 2, sortBy: null, sortOrder: null };
  api._keepAllTracks({ list: rows, shown: rows.slice().reverse(), ...key }, 0);
  assert.equal(api._keptAllTracksFor(key)?.list, rows);
  assert.equal(api._keptAllTracksFor({ ...key, gen: 'g9' }), null);
});

test('a live write lands on the kept rows off screen and keeps the list; on screen its writer has it', () => {
  const s = store();
  s._chunks.set(0, [{ id: 'a', title: 'A' }, { id: 'b', title: 'B' }]);
  s._chunks.set(3, [{ id: 'a', title: 'A' }]);
  const { api } = core({ current: [{ id: 'x' }] });   // (another view on screen)
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  api._liveWriteToRows('a', (t) => Object.assign(t, { title: 'A2' }));
  assert.equal(api.kept()?.list, s);
  assert.deepEqual([...s._chunks.values()].flat().map((t) => t.title), ['A2', 'B', 'A2']);
  const rows = [{ id: 'a', duration: 180 }, { id: 'b', duration: 180 }], sorted = rows.slice().reverse();
  api._keepAllTracks({ list: rows, shown: sorted, ...KEY }, 0);
  api._liveWriteToRows('b', (t) => { t.duration = 61; });
  assert.deepEqual(sorted.map((t) => t.duration), [61, 180]);   // (the sorted array shares the rows)
  assert.equal(api.kept()?.list, rows);
  // On screen, the writer (patchTrack / patchTrackDuration) applies it: not twice.
  api.show(sorted);
  let calls = 0;
  api._liveWriteToRows('a', () => { calls++; });
  assert.equal(calls, 0);
  assert.equal(api.kept()?.list, rows);
});

test('the availability key follows mode, token, can\'t-play mode, marks and removals', async () => {
  const answers = [
    { ok: true, json: async () => ({ mode: 'mark', token: 'mark:1', unplayable_mode: 'mark', marks: 3, removing: null }) },
    { ok: true, json: async () => ({ mode: 'mark', token: 'mark:2', unplayable_mode: 'mark', marks: 3, removing: null }) },
    { ok: true, json: async () => ({ mode: 'mark', token: 'mark:2', unplayable_mode: 'mark', marks: 4, removing: null }) },
    { ok: false, json: async () => ({}) },
    { ok: true, json: async () => ({ detail: 'x' }) },
  ];
  const asked = [];
  const { api } = core({ fetch: (u) => { asked.push(u); return Promise.resolve(answers.shift()); } });
  const a = await api._availKey(), b = await api._availKey(), c = await api._availKey();
  assert.ok(a && b && c);
  assert.notEqual(a, b);
  assert.notEqual(b, c);
  assert.equal(await api._availKey(), null);        // (not answered: never reused)
  assert.equal(await api._availKey(), null);
  assert.deepEqual([...new Set(asked)], ['/api/library/availability']);
  const failing = core({ fetch: () => Promise.reject(new Error('offline')) });
  assert.equal(await failing.api._availKey(), null);
});

test('the account key tells accounts and roles apart', () => {
  const a = core({ auth: { user: { id: '1', username: 'ann', role: 'admin' } } }).api._accountKey();
  const b = core({ auth: { user: { id: '2', username: 'bob', role: 'readonly' } } }).api._accountKey();
  const c = core({ auth: { user: { id: '1', username: 'ann', role: 'edit' } } }).api._accountKey();
  assert.notEqual(a, b);
  assert.notEqual(a, c);
  assert.equal(core({ auth: { user: null } }).api._accountKey(), '');
});

test('another account signing in drops the kept list and the ratings read for the old one', () => {
  const env = {};
  const { api, fire } = core(env);
  const s = store();
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  fire('sb:user-changed');
  assert.equal(api.kept(), null);
  assert.deepEqual(api.ratings(), {});
  assert.equal(env.ratingsAsked, 1);                // (the rows on screen ask theirs again)
});

test('a playback-problem mark drops it; a library change drops it only off All Tracks', () => {
  const s = store();
  const { api, fire } = core({ current: s, onAllTracks: true });
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  fire('soniqboom:library-changed');                // (All Tracks re-reads in place and keeps the new list)
  assert.ok(api.kept());
  fire('soniqboom:marks-changed');
  assert.equal(api.kept(), null);
  api._keepAllTracks({ list: s, shown: s, ...KEY }, 0);
  api.show([], false);
  fire('soniqboom:library-changed');
  assert.equal(api.kept(), null);
});

// ── Wiring (source) ───────────────────────────────────────────────────────────
const fn = (name) => {
  const at = SRC.search(new RegExp(`(?:async )?function ${name}\\(`));
  assert.ok(at >= 0, `${name} not found`);
  const next = SRC.slice(at + 10).search(/\n(?:async )?function /);
  return SRC.slice(at, next < 0 ? undefined : at + 10 + next);
};

test('showAll reads the generation and availability with the count and reuses only on a view entry', () => {
  const body = fn('showAll');
  // (the View's scope: ``sp`` — {} for Everything, the request as before)
  assert.match(body, /APIgen\('\/tracks\/count', sp\)/);
  assert.match(body, /_availKey\(\)/);
  assert.equal((body.match(/quiet \? null : _keptAllTracksFor\(key\)/g) || []).length, 2);   // (windowed + array)
  assert.match(body, /_installWindowedStore\(kept\.list, total, sortBy, sortOrder\)/);
  assert.match(body, /_keepAllTracks\(\{ list: currentTracks, shown: currentTracks, \.\.\.key \}, drops\)/);
  assert.match(body, /_keepAllTracks\(\{ list: tracks, shown: rows, \.\.\.key \}, drops\)/);
  // (the drop count is taken and the availability state asked before the
  // count, and answered before any row is read)
  assert.match(body, /const drops = _allDrops;\s*const availP = _availKey\(\);/);
  const answered = body.indexOf('const avail = await availP;');
  assert.ok(answered > 0);
  for (const read of ["APIgen('/tracks', { limit", '_rebuildWindowedStore(', '_newAllTracksStore(']) {
    assert.ok(body.indexOf(read) > answered, read);
  }
  assert.match(body, /read\.gen === libGen/);       // (an array is kept only when served at the count's generation)
});

test('every All Tracks chunk notes the generation it was served at', () => {
  const body = fn('_newAllTracksStore');
  assert.match(body, /APIgen\('\/tracks', params\)\.then\(\(\{ data, gen \}\) => \{ _noteChunkGen\(store, gen\); return data; \}\)/);
});

test('live writes and availability changes reach the kept list', () => {
  assert.match(fn('patchTrack'), /_liveWriteToRows\(id, \(t\) => Object\.assign\(t, fields\)\)/);
  assert.match(fn('patchTrackDuration'), /_liveWriteToRows\(id, \(k\) => \{[^\n]*\n\s*if \(isRenderOnlyDuration\(k\)/);
  assert.match(fn('refreshAvailability'), /_dropKeptAllTracks\(\)/);
});

test('a ratings answer read for the account before a sign-in is not kept for the next one', async () => {
  const src = fn('_fetchVisibleRatings');
  let answer;
  const env = { fetches: 0 };
  const run = new Function('env', `
    let _scrollSettled = true, _ratingsFetchPending = false, _ratingsFetchAgain = false;
    let _vsStart = 0, _vsEnd = 2;
    let currentTracks = [{ id: 'a' }, { id: 'b' }];
    let _ratingsCache = {};
    const _trackVL = { rows: () => [] };
    const _paintStars = () => {};
    const fetch = () => { env.fetches++; return new Promise((r) => { env.answer = r; }); };
    ${src}
    return { go: _fetchVisibleRatings, cache: () => _ratingsCache,
             signIn() { _ratingsCache = {}; } };
  `)(env);
  const p = run.go();
  run.signIn();                                       // (sb:user-changed while it is in flight)
  env.answer({ ok: true, json: async () => ({ a: 5 }) });
  await p;
  assert.deepEqual(run.cache(), {});                  // (the next ask reads them for this account)
  const q = run.go();
  env.answer({ ok: true, json: async () => ({ a: 3 }) });
  await q;
  assert.deepEqual(run.cache(), { a: 3, b: 0 });
});
