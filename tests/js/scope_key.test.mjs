// SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The desktop View switch (scope_key.js): the scope the lists use (the saved
// one only while the account sees both kinds of music), the keys, the track
// params a scope adds, the search counts line — and the controller: one
// read of the prefs and the two sizes, a pick shown at once and saved (a
// failed save goes back), ``sb:view-scope`` only on a real change, the
// counts memo (cold / warm, another text), no prefs read while signed out.
// Run: node --test tests/js/scope_key.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  VIEW_KEYS, effectiveScope, keyStates, scopeTrackParams, searchCountQueries, searchCountsText, createViewScope,
} from '../../soniqboom/frontend/js/scope_key.js';

const BOTH = { mine: 12, online: 400 };

test('the keys: My music · Online · All', () => {
  assert.deepEqual(VIEW_KEYS.map((k) => k.label), ['My music', 'Online', 'All']);
  assert.deepEqual(VIEW_KEYS.map((k) => k.scope), ['mine', 'online', 'all']);
  assert.deepEqual(keyStates('online').map((k) => k.checked), [false, true, false]);
  assert.deepEqual(keyStates('bogus').map((k) => k.checked), [false, false, true]);
});

test('effectiveScope: the saved scope only beside music of both kinds', () => {
  assert.equal(effectiveScope('mine', BOTH), 'mine');
  assert.equal(effectiveScope(null, BOTH), 'all');              // (D21: never chose → All)
  assert.equal(effectiveScope('mine', { mine: 12, online: 0 }), 'all');
  assert.equal(effectiveScope('online', { mine: 0, online: 9 }), 'all');
  assert.equal(effectiveScope('mine', null), 'all');            // (not known yet)
  assert.equal(effectiveScope('x', BOTH), 'all');
});

test('scopeTrackParams: q AND-ed with the scope; Everything leaves the params', () => {
  assert.deepEqual(scopeTrackParams({}, 'mine'), { q: 'source:local,share' });
  assert.deepEqual(scopeTrackParams({ limit: 5 }, 'online'), { limit: 5, q: 'source:collection' });
  assert.deepEqual(scopeTrackParams({ q: 'chip:sid' }, 'online'), { q: 'source:collection chip:sid' });
  assert.deepEqual(scopeTrackParams({ limit: 5 }, 'all'), { limit: 5 });
  assert.deepEqual(scopeTrackParams({ q: '' }, 'all'), {});
  const src = { a: 1 };
  scopeTrackParams(src, 'mine');
  assert.deepEqual(src, { a: 1 });                              // (a new object)
});

test('the search counts line: two queries, none for a source: search or no text', () => {
  assert.deepEqual(searchCountQueries('hubbard'), { mine: 'source:local,share hubbard', online: 'source:collection hubbard' });
  assert.equal(searchCountQueries('  '), null);
  assert.equal(searchCountQueries('source:local hubbard'), null);
  assert.equal(searchCountQueries('hubbard -source:collection'), null);
  assert.equal(searchCountsText({ mine: 12, online: 31 }, BOTH), '12 in my music \u00b7 31 online');
  assert.equal(searchCountsText({ mine: 0, online: 31 }, BOTH), '31 online');
  assert.equal(searchCountsText({ mine: 12, online: 31 }, { mine: 5, online: 0 }), '');   // (one kind: no line)
});

// ── The controller ─────────────────────────────────────────────────────────
function fakeServer({ prefs = { view_scope: null, genre_names_web: false }, mine = 12, online = 400, putOk = true,
                      counts = {} } = {}) {
  const calls = [];
  const state = { prefs: { ...prefs } };
  const fetchImpl = async (url, opts = {}) => {
    calls.push({ url, method: opts.method || 'GET', body: opts.body });
    const ok = (j) => ({ ok: true, json: async () => j });
    if (url === '/api/me/prefs' && (opts.method || 'GET') === 'GET') return ok({ ...state.prefs });
    if (url === '/api/me/prefs' && opts.method === 'PUT') {
      if (!putOk) return { ok: false, json: async () => ({}) };
      Object.assign(state.prefs, JSON.parse(opts.body));
      return ok({ ...state.prefs });
    }
    const m = /^\/api\/tracks\/count\?q=(.*)$/.exec(url);
    if (m) {
      const q = decodeURIComponent(m[1]);
      if (q === 'source:local,share') return ok({ count: mine, visible: mine });
      if (q === 'source:collection') return ok({ count: online, visible: online });
      if (q in counts) return ok({ count: counts[q], visible: counts[q] });
      return ok({ count: 0, visible: 0 });
    }
    return { ok: false, json: async () => null };
  };
  return { fetchImpl, calls, state };
}
class FakeDoc { constructor() { this.events = []; } dispatchEvent(e) { this.events.push(e.detail); return true; } }

test('ready(): one read of the prefs and the two sizes; the first load announces no event', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'mine' } });
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc });
  const heard = [];
  vs.onChange((d) => heard.push(d));
  assert.equal(vs.scope(), 'all');                          // (before the load: Everything)
  assert.equal(await vs.ready(), 'mine');
  assert.equal(await vs.ready(), 'mine');                   // (warm: no new request)
  assert.equal(srv.calls.length, 3);
  assert.equal(vs.shown(), true);
  assert.deepEqual(vs.kinds, { mine: 12, online: 400 });
  assert.deepEqual(doc.events, []);                         // (the views waited for it)
  assert.equal(heard.length, 1);
  assert.equal(heard[0].changed, true);
});

test('pick(): shown at once, saved with PUT {view_scope}; one event per change', async () => {
  const srv = fakeServer();
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc });
  await vs.ready();
  const p = vs.pick('online');
  assert.equal(vs.scope(), 'online');                       // (at once)
  assert.equal(await p, true);
  const put = srv.calls.find((c) => c.method === 'PUT');
  assert.deepEqual(JSON.parse(put.body), { view_scope: 'online' });
  assert.deepEqual(doc.events, [{ scope: 'online', prev: 'all' }]);
  assert.equal(await vs.pick('online'), false);             // (already: nothing)
  assert.equal(await vs.pick('nope'), false);
  assert.equal(doc.events.length, 1);
  assert.equal(srv.state.prefs.view_scope, 'online');
});

test('a failed save goes back to the scope it left (and says so)', async () => {
  const srv = fakeServer({ putOk: false });
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc });
  await vs.ready();
  assert.equal(await vs.pick('mine'), false);
  assert.equal(vs.scope(), 'all');
  assert.deepEqual(doc.events, [{ scope: 'mine', prev: 'all' }, { scope: 'all', prev: 'mine' }]);
});

test('one kind of music: no switch, every list Everything, a pick does nothing', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'online' }, online: 0 });
  const vs = createViewScope({ fetchImpl: srv.fetchImpl });
  assert.equal(await vs.ready(), 'all');
  assert.equal(vs.shown(), false);
  assert.equal(await vs.pick('mine'), false);
  assert.ok(!srv.calls.some((c) => c.method === 'PUT'));
});

test('refreshKinds(): a collection gone → Everything, announced', async () => {
  let online = 400;
  const srv = fakeServer({ prefs: { view_scope: 'online' } });
  const fetchImpl = (url, o) => (url.includes('source%3Acollection') && online === 0
    ? Promise.resolve({ ok: true, json: async () => ({ count: 0, visible: 0 }) }) : srv.fetchImpl(url, o));
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl, doc });
  assert.equal(await vs.ready(), 'online');
  online = 0;
  assert.equal(await vs.refreshKinds(), 'all');
  assert.deepEqual(doc.events, [{ scope: 'all', prev: 'online' }]);
});

test('signed out (no account yet): no prefs read, no 401 asked for', async () => {
  const srv = fakeServer();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, signedIn: () => false });
  await vs.ready();
  assert.ok(!srv.calls.some((c) => c.url === '/api/me/prefs'));
  assert.equal(vs.prefs, null);
  assert.equal(vs.scope(), 'all');
});

test('a prefs read that fails: Everything, and ready() still resolves', async () => {
  const vs = createViewScope({ fetchImpl: () => Promise.reject(new Error('down')) });
  assert.equal(await vs.ready(50), 'all');
  assert.equal(vs.shown(), false);
});

test('searchCounts: cold reads two counts, warm reads none, another text reads again; a minute later anew', async () => {
  let t = 1000;
  const srv = fakeServer({ counts: { 'source:local,share hubbard': 3, 'source:collection hubbard': 31,
                                     'source:local,share galway': 1, 'source:collection galway': 0 } });
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, now: () => t });
  await vs.ready();
  const base = srv.calls.length;
  assert.equal(await vs.searchCounts('hubbard'), '3 in my music \u00b7 31 online');
  assert.equal(srv.calls.length, base + 2);                  // cold
  assert.equal(await vs.searchCounts('hubbard'), '3 in my music \u00b7 31 online');
  assert.equal(srv.calls.length, base + 2);                  // warm
  assert.equal(await vs.searchCounts('galway'), '1 in my music');
  assert.equal(srv.calls.length, base + 4);                  // another text: cold
  t += 61000;
  await vs.searchCounts('hubbard');
  assert.equal(srv.calls.length, base + 6);                  // stale: read again
  assert.equal(await vs.searchCounts('source:collection hubbard'), '');
  assert.equal(srv.calls.length, base + 6);                  // (no line: nothing asked)
});

test('putPrefs keeps what the server answers (the genre-names switch reads it)', async () => {
  const srv = fakeServer();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl });
  await vs.ready();
  assert.equal(vs.prefs.genre_names_web, false);
  assert.equal(await vs.putPrefs({ genre_names_web: true }), true);
  assert.equal(vs.prefs.genre_names_web, true);
  assert.equal(vs.scope(), 'all');                            // (the View untouched)
});

test('a load slower than ready()\'s wait: the views drew Everything, so the late scope is announced', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'mine' } });
  const slow = (url, o) => new Promise((res) => setTimeout(() => res(srv.fetchImpl(url, o)), 60));
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: slow, doc });
  assert.equal(await vs.ready(5), 'all');                    // (gave up waiting)
  await new Promise((r) => setTimeout(r, 120));
  assert.equal(vs.scope(), 'mine');
  assert.deepEqual(doc.events, [{ scope: 'mine', prev: 'all' }]);   // (the views open again)
  // cold vs warm: a fast load announces nothing (the views waited for it)
  const doc2 = new FakeDoc();
  const vs2 = createViewScope({ fetchImpl: srv.fetchImpl, doc: doc2 });
  assert.equal(await vs2.ready(500), 'mine');
  assert.deepEqual(doc2.events, []);
});

test('another account signing in: read again, its scope announced', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'mine' } });
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc });
  assert.equal(await vs.ready(), 'mine');
  srv.state.prefs.view_scope = 'online';
  await vs.reset();
  assert.equal(vs.scope(), 'online');
  assert.deepEqual(doc.events, [{ scope: 'online', prev: 'mine' }]);
});

test('a page opened at the sign-in card: nothing read until the sign-in, then the account\'s prefs', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'online', genre_names_web: true } });
  let user = null, signIn;
  const authP = new Promise((r) => { signIn = r; });
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc, signedIn: () => !!user, authReady: () => authP });
  assert.equal(await vs.ready(20), 'all');                   // (the counts timer gave up waiting)
  assert.equal(srv.calls.length, 0);                         // (no request behind the sign-in card)
  user = { id: 'u' }; signIn();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(vs.scope(), 'online');
  assert.equal(vs.prefs.genre_names_web, true);
  assert.deepEqual(doc.events, [{ scope: 'online', prev: 'all' }]);
});

test('signed out at the first load (no account yet), signed in later: the next ready() reads the prefs', async () => {
  const srv = fakeServer({ prefs: { view_scope: 'mine' } });
  let user = null;
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: srv.fetchImpl, doc, signedIn: () => !!user });
  assert.equal(await vs.ready(), 'all');
  assert.equal(vs.prefs, null);
  user = { id: 'u' };
  assert.equal(await vs.ready(), 'all');                     // (the scope known now; the read goes on)
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(vs.scope(), 'mine');
  assert.deepEqual(doc.events, [{ scope: 'mine', prev: 'all' }]);
});

test('no choice saved: ready() answers Everything from the prefs, before the sizes', async () => {
  const srv = fakeServer({ prefs: { view_scope: null } });
  let release;
  const gate = new Promise((r) => { release = r; });
  const slowCounts = (url, o) => (url.startsWith('/api/tracks/count') ? gate.then(() => srv.fetchImpl(url, o)) : srv.fetchImpl(url, o));
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: slowCounts, doc });
  const t0 = Date.now();
  assert.equal(await vs.ready(1000), 'all');
  assert.ok(Date.now() - t0 < 500, 'answered without the sizes');
  assert.equal(vs.loaded, false);
  release();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(vs.shown(), true);                            // (the switch, once the sizes are in)
  assert.deepEqual(doc.events, []);                          // (still Everything: no re-entry)
  // a saved My music waits for the sizes (cold) — another input, the other branch
  let release2;
  const gate2 = new Promise((r) => { release2 = r; });
  const srv2 = fakeServer({ prefs: { view_scope: 'mine' } });
  const slow2 = (url, o) => (url.startsWith('/api/tracks/count') ? gate2.then(() => srv2.fetchImpl(url, o)) : srv2.fetchImpl(url, o));
  const vs2 = createViewScope({ fetchImpl: slow2 });
  const p2 = vs2.ready(1000);
  setTimeout(release2, 50);
  assert.equal(await p2, 'mine');
});

test('the sizes failed: read again after a pause, and the saved scope then applies', async () => {
  let t = 0, fail = true;
  const srv = fakeServer({ prefs: { view_scope: 'online' } });
  const flaky = (url, o) => (fail && url.startsWith('/api/tracks/count') ? Promise.resolve({ ok: false, json: async () => null }) : srv.fetchImpl(url, o));
  const doc = new FakeDoc();
  const vs = createViewScope({ fetchImpl: flaky, doc, now: () => t });
  assert.equal(await vs.ready(), 'all');
  assert.equal(vs.kinds, null);
  fail = false;
  t = 1000;
  await vs.ready();
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(vs.kinds, null);                              // (too soon: no new read)
  t = 6000;
  await vs.ready();
  await new Promise((r) => setTimeout(r, 5));
  assert.deepEqual(vs.kinds, { mine: 12, online: 400 });
  assert.equal(vs.scope(), 'online');
  assert.deepEqual(doc.events, [{ scope: 'online', prev: 'all' }]);
});

test('the early answer carries the prefs (the Genres names switch reads them before the sizes)', async () => {
  const srv = fakeServer({ prefs: { view_scope: null, genre_names_web: true } });
  let release;
  const gate = new Promise((r) => { release = r; });
  const slow = (url, o) => (url.startsWith('/api/tracks/count') ? gate.then(() => srv.fetchImpl(url, o)) : srv.fetchImpl(url, o));
  const vs = createViewScope({ fetchImpl: slow });
  assert.equal(await vs.ready(1000), 'all');
  assert.equal(vs.loaded, false);
  assert.equal(vs.prefs && vs.prefs.genre_names_web, true);
  release();
});
